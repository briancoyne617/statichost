"""
A dynamic index for a folder of standalone HTML files.

Scans CONTENT_DIR for .html files, renders them as panels, and lets you curate that list from
the page itself — a discreet pencil, bottom right, toggles an editor where you set which files
show and what each is called.

Why this exists instead of plain nginx: nginx can serve the files but cannot *remember* anything,
so "which are visible" and "what is this called" have nowhere to live. That state is the whole
feature, so it needs somewhere to persist — `_manifest.json`, written next to the content.

Design rules that matter:
  - The FILESYSTEM is the source of truth for what exists; the manifest only decorates it. Drop a
    file in the folder and it appears on its own (visible by default). Delete one and it vanishes,
    leaving a harmless orphan entry rather than a broken tile.
  - Default titles come from each file's own <title>, so a curated name is an override, not a
    chore you must do before the page reads well.
  - Content is served read-only and never executed; this only ever reads the directory listing.
  - Hosted pages get their own persistence too, via `/api/storage/{their-own-path}` — a flat
    key/value store per page, namespaced by path so two pages can't collide on a key name, backed
    by `_storage.json` next to the manifest. This is for a page's own state (checkboxes, logs), not
    for anything the manifest already owns (title/visibility/order).
  - `sites/` (in this repo, git-tracked) mirrors into CONTENT_DIR on every startup — see
    `_sync_sites()`. That's how editing a hosted page becomes a normal part of "commit, push,
    deploy" instead of a separate manual copy step onto the server.
"""
import json
import os
import re
import hashlib
import hmac
import secrets
import shutil
import urllib.request as _urlreq
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

CONTENT_DIR = Path(os.environ.get("CONTENT_DIR", "./content")).resolve()
MANIFEST = CONTENT_DIR / "_manifest.json"
STORAGE = CONTENT_DIR / "_storage.json"
SITE_TITLE = os.environ.get("SITE_TITLE", "Library")
# The home runbook: served here (see `runbook()`), so Shell opens it in place and no browser keeps an old copy.
# Its file is put straight in CONTENT_DIR by ~/.local/share/ha-runbook/publish.sh on the t3code VM and must
# stay out of this repo: it describes the whole home network.
RUNBOOK_URL = "/runbook"
RUNBOOK_FILE = CONTENT_DIR / "_runbook.html"
_REPO_ROOT = Path(__file__).parent
DEPLOY_SCRIPT = _REPO_ROOT / "scripts" / "deploy.sh"
SITES_DIR = _REPO_ROOT / "sites"

# Buttons to other services on the home LAN — these aren't hosted content, they're just bookmarks
# to other apps, so they're a plain hardcoded list rather than anything filesystem/manifest-driven.
# Edit this list directly to add/remove/re-point one; there's no editor UI for it the way there is
# for the file grid.
#
# Top-level entries are physical *locations* ("Home network" — Brooklyn, "Millrock" — the New
# Paltz Proxmox host reached over WireGuard), each broken into groups: infra appliances (no
# heading — production-only, never get a dev badge, since there's no such thing as a "dev
# Pi-hole"; StaticHost lives here too even though it has a dev_url, since it's a deployed appliance
# of this LAN just like the others, not a separate "site" category) and dynamic sites (apps with
# real backends: AutoShopper, Plot Finder). A location with nothing in a given group just omits
# that group's dict. The actual hosted *static pages* (PT.html etc.) are the unrelated file-library
# grid at the top of the page — not represented in this list at all, see `_discover()`.
#
# `dev_url`, when set, gets a small "hammer" badge on the card that links to the dev instance —
# the template live-checks it from the viewer's own browser (fetch, no-cors) and only enables the
# badge if that dev server actually answers, since "is it running right now" isn't something the
# server can know either; the badge is omitted entirely when `dev_url` is absent, not just greyed
# out. Dev instances only ever run on Brian's own workstation, reachable only from a browser on
# that same machine (WSL2's automatic localhost port-forwarding is what makes `localhost:<port>`
# work there at all) — hence plain `localhost` URLs rather than the workstation's LAN IP; the live
# probe naturally leaves the badge off for anyone viewing from a different device.
#
# `url` (the prod link) is None for anything with no deployed prod instance at all (currently just
# Plot Finder) — the template renders that card as an empty/disabled placeholder and puts the real,
# working link on the hammer badge instead.
#
# Millrock currently only lists Proxmox + Home Assistant — the Millrock Proxmox MCP target
# (192.168.0.36) fails cert verification (SSLCertVerificationError) from this environment, unlike
# the Home target, so its VMs/containers couldn't be enumerated the way Home's were (which is how
# WireGuard/Pi-hole/AutoShopper were discovered there). Fix that target's cert trust and re-run the
# same discovery to fill this section in.
EXTERNAL_LINKS = [
    {"section": "Home network", "groups": [
        {"heading": None, "links": [
            {"name": "Proxmox", "host": "192.168.0.191:8006", "url": "https://192.168.0.191:8006"},
            {"name": "WireGuard", "host": "192.168.0.201:10086", "url": "http://192.168.0.201:10086/#/signin"},
            {"name": "Pi-hole", "host": "192.168.0.151/admin", "url": "http://192.168.0.151/admin"},
            {"name": "Home Assistant", "host": "192.168.0.227:8123", "url": "http://192.168.0.227:8123"},
            {"name": "StaticHost", "host": "192.168.0.222:8088", "url": "http://192.168.0.222:8088",
             "dev_url": "http://localhost:8001"},
        ]},
        {"heading": "Dynamic sites", "links": [
            {"name": "Plot Finder", "host": "localhost:8000", "url": None,
             "dev_url": "http://localhost:8000", "note": "no prod deployment — dev only"},
            {"name": "AutoShopper", "host": "192.168.0.224:8077", "url": "http://192.168.0.224:8077",
             "dev_url": "http://localhost:8077"},
        ]},
    ]},
    {"section": "Millrock", "groups": [
        {"heading": None, "links": [
            {"name": "Proxmox", "host": "192.168.0.36:8006", "url": "https://192.168.0.36:8006"},
            {"name": "Home Assistant", "host": "192.168.0.205:8123", "url": "http://192.168.0.205:8123"},
        ]},
    ]},
]


# Machines on the home page (layout "B: by machine"): every service link lives in the card of the machine it
# runs on, with a health lamp taken from the deploy-board snapshot where the collector checks it ("check"
# names a snapshot row label). EXTERNAL_LINKS above stays the source for the dev-instance hammer badges.
MACHINES = [
    {"name": "Docker VM", "where": "192.168.0.222", "services": [
        {"name": "Library", "url": "http://192.168.0.222:8088", "check": "Library", "dev_url": "http://localhost:8001"},
        {"name": "Stacks", "url": "http://192.168.0.222:8080", "check": "Stacks"},
        {"name": "Jellyfin", "url": "http://192.168.0.222:8096", "check": "Jellyfin"},
        {"name": "Media pipeline", "url": "/view/pipeline.html"},
    ]},
    {"name": "t3code VM", "where": "t3code.lan", "services": [
        {"name": "T3 Code", "url": "http://t3code.lan:3773", "check": "Live web client (:3773)"},
        {"name": "Preview", "url": "http://t3code.lan:3774", "check": "Preview (:3774)"},
    ]},
    {"name": "Home Assistant", "where": "192.168.0.227", "services": [
        {"name": "Home Assistant", "url": "http://192.168.0.227:8123", "check": "Home Assistant"},
    ]},
    {"name": "AutoShopper VM", "where": "192.168.0.224", "services": [
        {"name": "AutoShopper", "url": "http://192.168.0.224:8077", "check": "AutoShopper", "dev_url": "http://localhost:8077"},
    ]},
    {"name": "Network", "where": "Proxmox · WireGuard · Pi-hole", "services": [
        {"name": "Proxmox", "url": "https://192.168.0.191:8006"},
        {"name": "WireGuard", "url": "http://192.168.0.201:10086/#/signin"},
        {"name": "Pi-hole", "url": "http://192.168.0.151/admin"},
    ]},
    {"name": "PC", "where": "192.168.0.184", "services": [
        {"name": "T3 Code (PC)", "url": "http://192.168.0.184:3773", "check": "PC instance (:3773)"},
        {"name": "Plot Finder", "url": None, "dev_url": "http://localhost:8000", "note": "dev only"},
    ]},
    {"name": "Millrock", "where": "second site", "services": [
        {"name": "Proxmox", "url": "https://192.168.0.36:8006"},
        {"name": "Home Assistant", "url": "http://192.168.0.205:8123"},
    ]},
]


def _short_version(text: str) -> str:
    """'0.1.32 (33)' stays; 'feat/phone-ui-2 d032f40' becomes 'd032f40'; empty stays empty."""
    m = re.search(r"\b([0-9a-f]{7,})\b", text or "")
    if m and not re.match(r"^\d+\.\d+", text or ""):
        return m.group(1)[:7]
    return (text or "").split(" ")[0]


def _machines_and_matrix(deploys: dict | None):
    """Machine cards with per-service lamps, and the one-glance matrix of things that live in more than one
    place (Shell: source on the VM, installed on the phone; T3 Code: VM and PC). Single-place things such as
    the media pipeline stay out of the matrix and only appear in their machine's card."""
    rows = {}
    if deploys:
        for pr in deploys["projects"]:
            for it in pr["rows"]:
                rows.setdefault(it["label"], it)
    worst = {st: i for i, st in enumerate(_DEPLOY_ORDER)}
    machines = []
    for m in MACHINES:
        services, states = [], []
        for sv in m["services"]:
            row = rows.get(sv.get("check", ""))
            st = row["state"] if row else None
            if st:
                states.append(st)
            services.append({**sv, "state": st, "version": _short_version(row["version"]) if row else ""})
        overall = min(states, key=lambda s: worst[s]) if states else None
        machines.append({**m, "services": services, "overall": overall})

    def cell(label, text=None):
        row = rows.get(label)
        if not row:
            return None
        return {"state": row["state"], "text": text or _short_version(row["version"]) or row["state"], "label": label}

    matrix = []
    shell_live = next((it for label, it in rows.items() if label.startswith("Release ") and it["state"] == "live"), None)
    shell_phone = {"state": "live", "text": _short_version(shell_live["version"]), "label": shell_live["label"]} if shell_live else cell("Installed on phone")
    if shell_phone or rows.get("Source (release worktree)"):
        source = rows.get("Source (release worktree)")
        source_cell = cell("Source (release worktree)", "newer source") if source and source["state"] != "live" else None
        matrix.append({"name": "Shell", "cells": [shell_phone, source_cell, None]})
    t3_vm = cell("Newest release (not live)", "new build") if rows.get("Newest release (not live)", {}).get("state") == "waiting" else cell("Live web client (:3773)")
    if t3_vm or rows.get("PC instance (:3773)"):
        matrix.append({"name": "T3 Code", "cells": [None, t3_vm, cell("PC instance (:3773)", "up")]})
    return machines, matrix


def _sync_sites():
    """Mirror sites/ (tracked in git — the pages you actually edit) into CONTENT_DIR (the live
    serving dir, which also holds _manifest.json/_storage.json — never touched here, only page
    files are copied). Runs once at import time, so it fires on every app start: local `--reload`,
    and on the VM every `docker compose up -d --build` after a deploy. sites/ is the source of
    truth for a page's *content*; CONTENT_DIR's copy is a deployed artifact, always overwritten —
    don't hand-edit a page there and expect it to survive a restart."""
    if not SITES_DIR.is_dir():
        return
    CONTENT_DIR.mkdir(parents=True, exist_ok=True)
    for src in SITES_DIR.rglob("*"):
        if src.is_file():
            dest = CONTENT_DIR / src.relative_to(SITES_DIR)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)


_sync_sites()

app = FastAPI(title="statichost")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
# The Library inlines its icon sprite: Shell serves the page through its own proxy and cache, where an
# external <use href="/static/...svg#id"> came up blank (the settings cog).
templates.env.globals["icon_sprite"] = (Path(__file__).parent / "static" / "library-icons.svg").read_text(encoding="utf-8")
# App-level assets (favicon etc) — distinct from /raw, which is hosted CONTENT, not app chrome.
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


def _load_manifest() -> dict:
    try:
        return json.loads(MANIFEST.read_text())
    except Exception:
        return {}


def _save_manifest(data: dict):
    MANIFEST.write_text(json.dumps(data, indent=2, sort_keys=True))


def _load_storage() -> dict:
    try:
        return json.loads(STORAGE.read_text())
    except Exception:
        return {}


def _save_storage(data: dict):
    STORAGE.write_text(json.dumps(data, indent=2, sort_keys=True))


def _is_local(request: Request) -> bool:
    """The deploy button only makes sense — and is only safe — on the dev box, never on the
    deployed VM (which is reachable by anything else on the LAN). `LOCAL_DEV=1` is the explicit,
    reliable signal (set by the dev-run command, never set in docker-compose.yml on the VM); the
    loopback check is a convenience fallback for whenever that wasn't set. Checked again, not just
    trusted from the button's visibility, inside the /api/deploy handler itself — a hidden button
    is not a security boundary."""
    if os.environ.get("LOCAL_DEV") == "1":
        return True
    client = request.client
    return bool(client) and client.host in ("127.0.0.1", "::1")


def _clean_ns(content_path: str) -> str:
    """The hosted page's own path, used purely as a namespace key (never touches the filesystem) —
    so two unrelated pages using the same key name (e.g. both calling something 'log') can't clobber
    each other."""
    p = content_path.strip("/")
    if not p or ".." in p.split("/"):
        raise ValueError("bad content path")
    return p[:200]


def _title_of(path: Path) -> str:
    """The file's own <title>, else a readable form of its filename.

    Read a bounded prefix — <title> lives in the head, and some of these pages are large.
    """
    try:
        m = _TITLE_RE.search(path.read_text(errors="ignore")[:4000])
        if m:
            t = re.sub(r"\s+", " ", m.group(1)).strip()
            if t:
                return t[:120]
    except Exception:
        pass
    return path.stem.replace("-", " ").replace("_", " ").title()


def _discover() -> list[dict]:
    """Every .html under CONTENT_DIR, decorated with its manifest entry.

    Sorted by the manifest's `order` when set, then by newest-modified — so a fresh drop surfaces
    at the top without needing to be curated first.
    """
    man = _load_manifest()
    out = []
    for p in sorted(CONTENT_DIR.rglob("*.html")):
        rel = p.relative_to(CONTENT_DIR).as_posix()
        if rel == "index.html" or p.name.startswith("_"):
            continue
        entry = man.get(rel, {})
        st = p.stat()
        out.append({
            "path": rel,
            "title": entry.get("title") or _title_of(p),
            "note": entry.get("note", ""),
            "visible": entry.get("visible", True),
            "order": entry.get("order", 9999),
            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d"),
            "kb": max(1, st.st_size // 1024),
        })
    out.sort(key=lambda e: (e["order"], -datetime.strptime(e["modified"], "%Y-%m-%d").timestamp()))
    return out


# --- Releases ("deploy board") ------------------------------------------------------------------
# A collector on the t3code VM (`~/.local/bin/deploy-board-collect`, every 5 minutes) POSTs one JSON
# snapshot of what is deployed where into the per-page storage API: namespace `_deploys`, key
# `snapshot` (`_clean_ns` accepts any non-empty path without `..`, so the underscore name can never
# collide with a hosted page). The homepage renders it as the "Releases" section. This is display
# data from an untrusted-ish writer (anything on the LAN can POST to storage), so it is parsed
# defensively: anything malformed degrades to "no Releases section", never a 500.
DEPLOY_NS, DEPLOY_KEY = "_deploys", "snapshot"
DEPLOY_STALE_MIN = 20
_DEPLOY_STATES = {"live", "queued", "waiting", "held", "down", "unknown"}
_DEPLOY_WHERE = {"phone", "vm", "pc", "docker-server", "queue"}
# Worst first: a project's lamp takes the most pressing state among its rows.
_DEPLOY_ORDER = ["down", "held", "waiting", "unknown", "queued", "live"]


def _s(v, limit: int) -> str:
    return "" if v is None else str(v).strip()[:limit]


def _age_text(minutes: int | None) -> str:
    if minutes is None:
        return "update time unknown"
    if minutes < 1:
        return "updated just now"
    if minutes < 120:
        return f"updated {minutes} min ago"
    if minutes < 48 * 60:
        return f"updated {minutes // 60} h ago"
    return f"updated {minutes // (24 * 60)} days ago"


def _load_deploys() -> dict | None:
    """The sanitised snapshot for the template, or None when missing/unusable."""
    try:
        raw = _load_storage().get(DEPLOY_NS, {}).get(DEPLOY_KEY)
        snap = json.loads(raw)
        if not isinstance(snap, dict) or not isinstance(snap.get("projects"), list):
            return None
        projects = []
        for pr in snap["projects"]:
            if not isinstance(pr, dict) or not isinstance(pr.get("items"), list):
                continue
            items = []
            for it in pr["items"]:
                if not isinstance(it, dict):
                    continue
                state = _s(it.get("state"), 20).lower()
                where = _s(it.get("where"), 20).lower()
                url = _s(it.get("url"), 300)
                items.append({
                    "label": _s(it.get("label"), 80) or "(unnamed)",
                    "where": where if where in _DEPLOY_WHERE else (where or "?"),
                    "version": _s(it.get("version"), 60),
                    "state": state if state in _DEPLOY_STATES else "unknown",
                    "detail": _s(it.get("detail"), 300),
                    # only plain web links; never javascript:/data: from stored data
                    "url": url if url.lower().startswith(("http://", "https://")) else "",
                })
            if items:
                name = _s(pr.get("name"), 80) or "(unnamed)"
                short = re.sub(r"\s*\(.*$", "", name).strip() or name
                short = {"Homelab services": "Homelab"}.get(short, short)
                counts: dict[str, int] = {}
                for it in items:
                    counts[it["state"]] = counts.get(it["state"], 0) + 1
                summary = [(st, counts[st]) for st in _DEPLOY_ORDER if st in counts]
                projects.append({
                    "name": name, "short": short, "slug": re.sub(r"[^a-z0-9]+", "-", short.lower()).strip("-") or "project",
                    "summary": summary, "overall": summary[0][0],
                    "rows": items,  # not "items": Jinja resolves dict.items first
                })
        if not projects:
            return None
        minutes = None
        try:
            gen = datetime.fromisoformat(_s(snap.get("generated"), 40).replace("Z", "+00:00"))
            if gen.tzinfo is None:
                gen = gen.replace(tzinfo=timezone.utc)
            minutes = max(0, int((datetime.now(timezone.utc) - gen).total_seconds() // 60))
        except Exception:
            pass
        return {
            "projects": projects,
            "age_text": _age_text(minutes),
            "stale": minutes is None or minutes > DEPLOY_STALE_MIN,
            "stale_minutes": minutes,
            "collector": _s(snap.get("collector"), 40),
        }
    except Exception:
        return None


def _is_shell(request: Request) -> bool:
    # Shell (the Android launcher) adds `ShellPhone/<version>` to its home view's user agent
    return "ShellPhone" in request.headers.get("user-agent", "")


def _shell_version(request: Request) -> tuple:
    """Shell's version from that user agent token, e.g. (0, 1, 65); () when it isn't Shell. The home page
    links a Shell screen only for builds that have it, so an older phone never gets a dead link."""
    m = re.search(r"ShellPhone/(\d+(?:\.\d+)*)", request.headers.get("user-agent", ""))
    return tuple(int(x) for x in m.group(1).split(".")) if m else ()


@app.get("/")
async def index(request: Request, edit: int = 0):
    items = _discover()
    local = _is_local(request)
    return templates.TemplateResponse("index.html", {
        "request": request,
        "site_title": SITE_TITLE,
        "page_title": SITE_TITLE,
        "runbook_url": RUNBOOK_URL,
        "items": items if not edit else items,          # editor shows hidden ones too
        "visible_items": [i for i in items if i["visible"]],
        "edit": bool(edit),
        "show_deploy": local,
        "git_dirty": _git_dirty() if local else False,
        "is_shell": _is_shell(request),
        "shell_version": _shell_version(request),
    })



@app.get("/servers")
async def servers(request: Request):
    """Where things are deployed: the matrix of multi-place deployments, machine cards and release details."""
    deploys = _load_deploys()
    machines, matrix = _machines_and_matrix(deploys)
    return templates.TemplateResponse("servers.html", {
        "request": request,
        "site_title": SITE_TITLE,
        "page_title": f"Servers · {SITE_TITLE}",
        "deploys": deploys,
        "machines": machines,
        "matrix": matrix,
        "is_shell": _is_shell(request),
    })


def _git_dirty() -> bool:
    """True if the working tree has anything `git add -A` would pick up. Best-effort — a git
    failure here just means the dirty-indicator/commit-prompt doesn't show; it does NOT gate the
    deploy route itself, which re-decides for real from the commit_message it's actually given."""
    try:
        status = subprocess.run(["git", "status", "--porcelain"], cwd=str(_REPO_ROOT),
                                capture_output=True, text=True, timeout=10)
        return bool(status.stdout.strip())
    except Exception:
        return False


def _find_difft() -> str | None:
    """difftastic, if installed — structural diff, much easier to skim before a deploy than a
    raw unified diff. This dev box has it via `winget install difftastic` (a Windows install
    reached from WSL through the kernel's binfmt interop, since it's not in apt and there's no
    passwordless sudo here to add it) rather than a native Linux binary — so PATH alone won't
    find it even once installed, and the winget package path is versioned, so it's globbed
    rather than hardcoded. Re-checked on every call, not cached at import time, so
    installing/upgrading it doesn't need an app restart to take effect. Returns None (never
    raises) when it's missing — callers fall back to plain `git diff`."""
    import shutil, glob
    for name in ("difft", "difft.exe"):
        found = shutil.which(name)
        if found:
            return found
    matches = glob.glob("/mnt/c/Users/*/AppData/Local/Microsoft/WinGet/Packages/"
                        "Wilfred.difftastic_*/difft.exe")
    return matches[0] if matches else None


_DIFFT_WRAP = _REPO_ROOT / "scripts" / "difft_wrap.sh"

# Buckets for the deploy sheet's file checklist — first match wins, "Other" is the catch-all.
# Matches this repo's own top-level layout (see CLAUDE.md): sites/ is hosted-page content,
# distinct from the app's own backend/template code even though both are just "code" to git.
_FILE_CATEGORIES = [
    ("Backend code",       lambda p: p.endswith(".py")),
    ("Hosted pages",       lambda p: p.startswith("sites/")),
    ("Templates / static", lambda p: p.startswith("templates/") or p.startswith("static/")),
    ("Scripts",            lambda p: p.startswith("scripts/")),
    ("Docs",               lambda p: p.startswith("docs/") or p.endswith(".md")),
]


def _categorize_file(path: str) -> str:
    for name, test in _FILE_CATEGORIES:
        if test(path):
            return name
    return "Other"


def _git_status_files() -> list:
    """Parsed `git status --porcelain`, one entry per changed path, with the category the deploy
    sheet groups it under. Renames ("R  old -> new") collapse to just the new path — good enough
    for a checklist that's about what changes, not full rename tracking."""
    out = subprocess.run(["git", "status", "--porcelain"], cwd=str(_REPO_ROOT),
                         capture_output=True, text=True, timeout=10).stdout
    files = []
    for line in out.splitlines():
        if not line.strip():
            continue
        code, rel = line[:2].strip() or "??", line[3:].strip()
        if " -> " in rel:
            rel = rel.split(" -> ", 1)[1]
        files.append({"path": rel, "status": code, "category": _categorize_file(rel)})
    return files


@app.get("/api/git-status")
def git_status(request: Request):
    """File checklist for the deploy sheet — see templates/index.html. Separate from
    /api/git-diff because the checklist needs to render before anyone asks for the (slower,
    difftastic-shelling-out) diff, and populating it shouldn't wait on that."""
    if not _is_local(request):
        return JSONResponse({"error": "not available"}, status_code=403)
    try:
        return JSONResponse({"files": _git_status_files()})
    except Exception as e:
        return JSONResponse({"error": str(e)}, status_code=500)


def _to_win_path(posix_path: str) -> str:
    """Windows-style path for a POSIX one — required before handing ANY path to difft.exe (see
    _find_difft): WSL's binfmt interop lets you exec a Windows binary from a Linux shell but
    does not translate its argv, so a raw /mnt/c/... or /tmp/... path is meaningless to it.
    wslpath handles both (a real drive path for /mnt/c, a \\\\wsl.localhost\\...\\ UNC path for
    anything WSL-internal — verified difft.exe can read a /tmp file through that). Falls back to
    the original path on any failure, which just means that one diff comes back empty rather
    than the whole preview failing."""
    try:
        r = subprocess.run(["wslpath", "-w", posix_path], capture_output=True, text=True, timeout=5)
        return r.stdout.strip() or posix_path
    except Exception:
        return posix_path


def _git_diff_preview() -> str:
    """Everything `git add -A` would pick up, as one readable diff — tracked changes vs HEAD
    plus untracked files (each diffed against an empty file so a brand-new file shows as a full
    addition instead of being silently skipped, which plain `git diff` does for anything not yet
    in the index). Read-only: never runs `git add`, so previewing the diff can't itself change
    what a later commit picks up.

    Tracked changes go through git's own --ext-diff machinery (scripts/difft_wrap.sh), because
    git already handles extracting the HEAD blob into a temp file per changed path —
    reimplementing that with `git show HEAD:path` here would just be a worse copy of what git
    already does correctly, including renames/deletes."""
    difft = _find_difft()
    status = subprocess.run(["git", "status", "--porcelain"], cwd=str(_REPO_ROOT),
                            capture_output=True, text=True, timeout=10).stdout
    if not status.strip():
        return "Working tree is clean — nothing to diff."
    parts = []
    if difft:
        env = dict(os.environ, DIFFT_EXE=difft, GIT_EXTERNAL_DIFF=f"bash {_DIFFT_WRAP}")
        tracked = subprocess.run(["git", "diff", "--ext-diff", "HEAD", "--"],
                                 cwd=str(_REPO_ROOT), capture_output=True, text=True,
                                 timeout=60, env=env)
    else:
        tracked = subprocess.run(["git", "diff", "--color=always", "HEAD", "--"],
                                 cwd=str(_REPO_ROOT), capture_output=True, text=True, timeout=30)
    if tracked.stdout.strip():
        parts.append(tracked.stdout.strip())
    elif tracked.stderr.strip():
        parts.append(f"[git diff stderr]\n{tracked.stderr.strip()}")

    for line in status.splitlines():
        if not line.startswith("??"):
            continue
        rel = line[3:].strip()
        full = str(_REPO_ROOT / rel)
        if difft:
            import tempfile
            fd, empty_path = tempfile.mkstemp(prefix="statichost_diff_empty_")
            os.close(fd)
            try:
                d = subprocess.run([difft, "--color=always", "--display=side-by-side",
                                    "--width=220", _to_win_path(empty_path), _to_win_path(full)],
                                   capture_output=True, text=True, timeout=20)
                body = d.stdout or d.stderr
            finally:
                os.unlink(empty_path)
        else:
            d = subprocess.run(["git", "diff", "--color=always", "--no-index", "--",
                                os.devnull, rel], cwd=str(_REPO_ROOT), capture_output=True,
                               text=True, timeout=20)
            body = d.stdout or d.stderr
        parts.append(f"+++ new file: {rel} +++\n{body.strip()}")
    return "\n\n".join(parts) or "Working tree is clean — nothing to diff."


@app.get("/api/git-diff", response_class=PlainTextResponse)
def git_diff(request: Request):
    """Diff preview behind the deploy sheet's "Show diff" toggle — see templates/index.html.
    Same local-only gate as the deploy button itself; this is read access to source code, not a
    new capability, but it's still dev-box-only like everything else the deploy button gates."""
    if not _is_local(request):
        return PlainTextResponse("not available", status_code=403)
    try:
        return PlainTextResponse(_git_diff_preview())
    except Exception as e:
        return PlainTextResponse(f"Could not build diff: {e}", status_code=500)


@app.post("/api/deploy")
def deploy(request: Request, commit_message: str = Form(""), files: list[str] = Form([])):
    """Runs scripts/deploy.sh (push + remote reset + rebuild) so 'ship what I'm looking at' is a
    button instead of a terminal round-trip. Same script, same blast radius as running it by hand
    — this is convenience, not a new capability. Declared `def`, not `async def`, so FastAPI runs
    the (blocking, tens-of-seconds) subprocess in its worker threadpool rather than freezing the
    event loop for every other request while a deploy is in flight.

    deploy.sh's own push step is deliberately the ONLY way committed code reaches the VM (reset
    --hard there, never a merge) — but "Everything up-to-date" while the tree sits full of
    uncommitted work is confusing enough to hit for real: the button says "deployed" and the VM
    genuinely is, just not with what's on screen (this bit us during the favicon work this same
    session — the fix that time was committing by hand first). `commit_message`, when non-blank,
    stages exactly `files` (the checked rows from the deploy sheet's checklist, see
    templates/index.html) and commits before deploying — never `git add -A` blindly, so
    unchecking something in the sheet actually leaves it out."""
    if not _is_local(request):
        return JSONResponse({"error": "not available"}, status_code=403)
    vm = os.environ.get("STATICHOST_VM")
    if not vm:
        return JSONResponse(
            {"error": "STATICHOST_VM isn't set in this server's environment — export it and restart."},
            status_code=400,
        )
    commit_message = commit_message.strip()
    if commit_message:
        if not files:
            return JSONResponse({"ok": False,
                "output": "No files selected to commit."}, status_code=400)
        try:
            subprocess.run(["git", "add", "--"] + files, cwd=str(_REPO_ROOT), check=True,
                            capture_output=True, text=True, timeout=30)
            commit = subprocess.run(
                ["git", "commit", "-m", commit_message],
                cwd=str(_REPO_ROOT), capture_output=True, text=True, timeout=30,
            )
            if commit.returncode != 0:
                return JSONResponse({"ok": False, "output":
                    "git commit failed:\n" + commit.stdout + commit.stderr}, status_code=500)
        except subprocess.CalledProcessError as e:
            return JSONResponse({"ok": False, "output":
                "git add failed:\n" + (e.stdout or "") + (e.stderr or "")}, status_code=500)
        except subprocess.TimeoutExpired:
            return JSONResponse({"ok": False,
                "output": "git add/commit timed out"}, status_code=504)
    try:
        proc = subprocess.run(
            ["bash", str(DEPLOY_SCRIPT), vm],
            cwd=str(DEPLOY_SCRIPT.parent.parent),
            capture_output=True, text=True, timeout=180,
        )
    except subprocess.TimeoutExpired as e:
        out = ((e.stdout or "") + (e.stderr or ""))[-4000:]
        return JSONResponse({"ok": False, "output": out + "\n[timed out after 180s]"}, status_code=504)
    output = (proc.stdout + proc.stderr)[-4000:]
    prefix = f"Committed as {commit_message!r}\n\n" if commit_message else ""
    return JSONResponse({"ok": proc.returncode == 0, "output": prefix + output},
                        status_code=200 if proc.returncode == 0 else 500)


@app.post("/api/manifest")
async def save(request: Request):
    """Persist the curated list. Only ever writes decoration — never touches the HTML itself."""
    body = await request.json()
    man = _load_manifest()
    for row in body.get("items", []):
        path = row.get("path")
        if not path:
            continue
        man[path] = {
            "title": (row.get("title") or "").strip()[:120],
            "note": (row.get("note") or "").strip()[:200],
            "visible": bool(row.get("visible", True)),
            "order": int(row.get("order", 9999)),
        }
    _save_manifest(man)
    return JSONResponse({"ok": True, "count": len(body.get("items", []))})


@app.get("/api/storage/{content_path:path}")
async def storage_get(content_path: str, key: str):
    """A hosted page's own persistence — the piece the manifest never covered. Namespaced by the
    page's path so `PT.html`'s 'log' key can never collide with some other page's 'log' key."""
    try:
        ns = _clean_ns(content_path)
    except ValueError:
        return JSONResponse({"error": "bad path"}, status_code=400)
    data = _load_storage()
    return JSONResponse({"value": data.get(ns, {}).get(key[:200])})


@app.post("/api/storage/{content_path:path}")
async def storage_set(content_path: str, request: Request):
    try:
        ns = _clean_ns(content_path)
    except ValueError:
        return JSONResponse({"error": "bad path"}, status_code=400)
    body = await request.json()
    key = str(body.get("key", ""))[:200]
    value = body.get("value")
    if not key or not isinstance(value, str) or len(value) > 200_000:
        return JSONResponse({"error": "bad key/value"}, status_code=400)
    data = _load_storage()
    data.setdefault(ns, {})[key] = value
    _save_storage(data)
    return JSONResponse({"ok": True})


@app.post("/api/storage-bulk/{content_path:path}")
async def storage_bulk_get(content_path: str, request: Request):
    """One round trip for many keys — a page that needs a lot of small pieces of its own history
    at once (PT.html's month-wall background can span hundreds of days) shouldn't have to make
    one HTTP request per day to build it."""
    try:
        ns = _clean_ns(content_path)
    except ValueError:
        return JSONResponse({"error": "bad path"}, status_code=400)
    body = await request.json()
    keys = body.get("keys", [])
    if not isinstance(keys, list) or len(keys) > 3000:
        return JSONResponse({"error": "bad keys"}, status_code=400)
    ns_data = _load_storage().get(ns, {})
    return JSONResponse({"values": {str(k)[:200]: ns_data.get(str(k)[:200]) for k in keys}})


# --- Media downloads: serve files straight off the library tree so any device
# --- that can open the dashboard can save a copy of the media itself.
# --- Read-only, path-contained to the library root; LAN-only by nature.
MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", "/srv/media/library")).resolve()


@app.get("/media/{media_path:path}")
async def media_download(media_path: str):
    target = (MEDIA_DIR / media_path).resolve()
    if not target.is_relative_to(MEDIA_DIR):
        return PlainTextResponse("forbidden", status_code=403)
    if not target.is_file():
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(target, filename=target.name)


# --- Sign-in for destructive actions. The pipeline dashboard signs in with a JELLYFIN
# --- ADMINISTRATOR account: the password goes straight to Jellyfin (this app only relays it
# --- and never stores it) and comes back as an access token that stays in the browser.
# --- Every destructive call re-verifies that token against Jellyfin, and the command this
# --- app then queues for the pipeline carries an HMAC over a secret only the two of them
# --- hold — so a command posted straight to the open command channel is refused.
# --- This app still cannot touch media itself: the library mount stays read-only.
JELLYFIN_URL = os.environ.get("JELLYFIN_URL", "http://192.168.0.222:8096").rstrip("/")
PIPELINE_KEY_FILE = os.environ.get("PIPELINE_ADMIN_KEY", "/run/pipeline-admin/key")
_JF_CLIENT = ('MediaBrowser Client="Media Library", Device="Pipeline dashboard", '
              'DeviceId="library-pipeline-dashboard", Version="1.0"')


def _jf(method, path, token=None, body=None):
    """One call to the Jellyfin server. Returns (status, parsed-json-or-None)."""
    headers = {"Content-Type": "application/json", "X-Emby-Authorization": _JF_CLIENT}
    if token:
        headers["Authorization"] = 'MediaBrowser Token="%s"' % token
    req = _urlreq.Request(JELLYFIN_URL + path, method=method,
                   data=json.dumps(body).encode() if body is not None else None, headers=headers)
    try:
        with _urlreq.urlopen(req, timeout=8) as r:
            raw = r.read().decode("utf-8-sig")
            try:
                return r.status, (json.loads(raw) if raw else {})
            except ValueError:
                return r.status, {}
    except Exception as e:                      # HTTPError, URLError, timeout
        return getattr(e, "code", 0) or 0, None


def _jf_who(token):
    """(username, is_admin) for an access token, or (None, False) if Jellyfin rejects it."""
    if not token or len(token) > 400:
        return None, False
    st, me = _jf("GET", "/Users/Me", token)
    if st != 200 or not isinstance(me, dict):
        return None, False
    return me.get("Name"), bool((me.get("Policy") or {}).get("IsAdministrator"))


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
        return b if isinstance(b, dict) else {}
    except Exception:
        return {}


@app.post("/api/auth/login")
async def auth_login(request: Request):
    b = await _body(request)
    user, pw = str(b.get("username", "")), str(b.get("password", ""))
    if not user or not pw or len(user) > 80 or len(pw) > 1000:
        return JSONResponse({"ok": False, "error": "username and password required"}, status_code=400)
    st, r = await run_in_threadpool(_jf, "POST", "/Users/AuthenticateByName", None,
                                    {"Username": user, "Pw": pw})
    if st != 200 or not isinstance(r, dict) or not r.get("AccessToken"):
        return JSONResponse({"ok": False, "error": "Jellyfin rejected that username/password"}, status_code=401)
    u = r.get("User") or {}
    return JSONResponse({"ok": True, "token": r["AccessToken"], "user": u.get("Name") or user,
                         "admin": bool((u.get("Policy") or {}).get("IsAdministrator"))})


@app.post("/api/auth/check")
async def auth_check(request: Request):
    b = await _body(request)
    user, admin = await run_in_threadpool(_jf_who, str(b.get("token", "")))
    if not user:
        return JSONResponse({"ok": False}, status_code=401)
    return JSONResponse({"ok": True, "user": user, "admin": admin})


@app.post("/api/auth/logout")
async def auth_logout(request: Request):
    b = await _body(request)
    await run_in_threadpool(_jf, "POST", "/Sessions/Logout", str(b.get("token", "")))
    return JSONResponse({"ok": True})


def _trash_name_ok(s: str) -> bool:
    return bool(s) and len(s) <= 240 and "/" not in s and "\\" not in s and not s.startswith(".") \
        and not any(ord(c) < 32 for c in s)


@app.post("/api/pipeline/trash")
async def pipeline_trash(request: Request):
    """Trash a library entry. Needs a signed-in Jellyfin ADMINISTRATOR. Queues the
    pipeline's own trash command — nothing is deleted; the entry moves to
    /srv/media/torrents/trash — stamped with a short-lived HMAC proof the pipeline
    verifies before acting. Returns the command id to poll for the result."""
    b = await _body(request)
    user, admin = await run_in_threadpool(_jf_who, str(b.get("token", "")))
    if not user:
        return JSONResponse({"ok": False, "error": "sign in required — open Sign in (top right)"}, status_code=401)
    if not admin:
        return JSONResponse({"ok": False, "error": "only a Jellyfin administrator can trash library files"}, status_code=403)
    shelf, name = str(b.get("shelf", "")), str(b.get("name", ""))
    if not _trash_name_ok(shelf) or not _trash_name_ok(name):
        return JSONResponse({"ok": False, "error": "bad shelf/name"}, status_code=400)
    try:
        key = Path(PIPELINE_KEY_FILE).read_text().strip()
    except OSError:
        key = ""
    if len(key) < 32:
        return JSONResponse({"ok": False, "error": "pipeline admin key not provisioned on the server"}, status_code=503)
    cid = "t" + secrets.token_hex(10)
    exp = int(time.time()) + 120
    cmd = {"type": "library", "id": cid, "args": {"clear": True, "shelf": shelf, "name": name}}
    cmd["proof"] = {"exp": exp, "sig": hmac.new(key.encode(), "|".join(
        [cid, shelf, name, str(exp)]).encode(), hashlib.sha256).hexdigest()}
    ns = _clean_ns("pipeline.html")
    data = _load_storage()
    page = data.setdefault(ns, {})
    page["cmd"] = json.dumps(cmd)
    try:
        log = json.loads(page.get("trash-log") or "[]")
        if not isinstance(log, list):
            log = []
    except ValueError:
        log = []
    log.insert(0, {"ts": int(time.time()), "user": user, "shelf": shelf, "name": name})
    page["trash-log"] = json.dumps(log[:200])       # who trashed what, newest first
    _save_storage(data)
    return JSONResponse({"ok": True, "id": cid})


@app.get("/runbook")
async def runbook():
    """The home runbook. `no-cache`: every open checks for a newer one (Brian, 2026-12-31: the phone kept
    showing an old copy); Shell's own offline copy still works."""
    if not RUNBOOK_FILE.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(RUNBOOK_FILE, headers={"Cache-Control": "no-cache"})


@app.get("/view/{path:path}")
async def view(path: str):
    """Serve a content file. Resolves inside CONTENT_DIR or 404s — no traversal out of the folder."""
    target = (CONTENT_DIR / path).resolve()
    if not str(target).startswith(str(CONTENT_DIR)) or not target.is_file():
        return JSONResponse({"error": "not found"}, status_code=404)
    return FileResponse(target)


# Assets referenced *by* the hosted pages (images, css) resolve relative to /view/.
if CONTENT_DIR.is_dir():
    app.mount("/raw", StaticFiles(directory=str(CONTENT_DIR)), name="raw")
