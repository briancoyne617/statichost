#!/usr/bin/env bash
#
# Deploy the current committed tree to the VM. Run from the DEV box (WSL).
#
#   scripts/deploy.sh [user@vm-host]
#
# Host resolution order: $1  →  $STATICHOST_VM  →  the default below. Set STATICHOST_VM in your
# shell (export STATICHOST_VM=bc@192.168.0.222) so you can just run `scripts/deploy.sh`.
#
# What it does, and why each step:
#   - push main first, so the VM can only ever receive committed, pushed code (no dirty-tree deploy).
#   - on the VM, `fetch` + `reset --hard origin/main` rather than `pull`: the VM MIRRORS main, it
#     never has its own commits, so reset can't hit a merge conflict and survives a force-push.
#     content/ and _manifest.json live outside the repo entirely (on the docker-compose volume
#     mount), so reset --hard never touches your hosted files or their curation.
#   - `docker compose up -d --build` picks up any Dockerfile/dependency changes; it's a no-op
#     rebuild (fast, cached layers) when only app.py/templates changed.
set -euo pipefail

VM="${1:-${STATICHOST_VM:-CHANGE-ME}}"
APP="/home/bc/statichost"

if [[ "$VM" == *CHANGE-ME* ]]; then
  echo "Set the VM host: scripts/deploy.sh user@<vm-ip>   (or export STATICHOST_VM)" >&2
  exit 2
fi

echo "→ pushing main…"
git push origin main

echo "→ deploying to $VM…"
ssh "$VM" APP="$APP" bash -s <<'REMOTE'
set -euo pipefail
cd "$APP"
git fetch --prune origin
git reset --hard origin/main
# The HTTPS front (library-https, port 8447) needs a certificate: made once, here on the VM, and
# kept out of git. Self-signed, 10 years, marked as a server certificate (not an authority), so
# browsers can trust it once; Shell remembers it by fingerprint, so it must not change needlessly.
CERTS=/home/bc/statichost-https
if [ ! -s "$CERTS/cert.pem" ] || [ ! -s "$CERTS/key.pem" ]; then
  mkdir -p "$CERTS" && chmod 700 "$CERTS"
  printf '%s\n' '[req]' 'distinguished_name = dn' 'x509_extensions = ext' 'prompt = no' \
    '[dn]' 'CN = Library (statichost)' \
    '[ext]' 'basicConstraints = critical, CA:FALSE' 'keyUsage = critical, digitalSignature' \
    'extendedKeyUsage = serverAuth' 'subjectAltName = IP:192.168.0.222, DNS:statichost-vm' 'subjectKeyIdentifier = hash' > "$CERTS/openssl.cnf"
  openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 3650 \
    -config "$CERTS/openssl.cnf" -keyout "$CERTS/key.pem" -out "$CERTS/cert.pem" 2>/dev/null
  chmod 600 "$CERTS/key.pem"
  echo "→ made the Library's HTTPS certificate, $(openssl x509 -in "$CERTS/cert.pem" -noout -fingerprint -sha256)"
fi
docker compose up -d --build
sleep 2
running=$(docker compose ps --status running --services)
if grep -qx library <<<"$running"; then
  echo "✓ deployed $(git rev-parse --short HEAD) — container running"
else
  echo "✗ container NOT running after deploy — docker compose logs --tail 40" >&2
  exit 1
fi
grep -qx library-https <<<"$running" || echo "! library-https (port 8447) is not running — docker compose logs library-https" >&2
REMOTE
