/* Library-owned appearance, shared by every Library page that includes this script.
 *
 * Including it opts the page out of the Omarchy Web restyle (the Firefox extension and, before
 * Shell 0.1.24, Shell's own copy of it) and gives it one light/dark/desktop switch that works the
 * same everywhere, inside Shell and in a normal browser.
 *
 * Modes (localStorage "lib-appearance-mode"): "desktop" (default: follow the desktop theme), "light",
 * "dark". The desktop theme is a snapshot of the PC's Omarchy palette ("lib-desktop-snapshot"),
 * seeded by Shell at document start or fetched by the Sync button from /raw/_appearance/desktop.json.
 * The desktop palette is used whenever the effective mode matches the desktop theme's own mode, so
 * with a dark desktop theme the toggle flips between the desktop palette and the Library's light
 * palette, and back. Without a snapshot the Library's built-in palettes apply (system preference first).
 *
 * Contract for pages: html[data-theme=light|dark], html[data-palette=desktop] while the desktop
 * palette is on, --library-desktop-* custom properties (bg, surface, fg, border, accent, live, queued,
 * warn, held, down, info, accent2, font), window.LibraryAppearance, and a "library-appearance-change"
 * event. Markup hooks: [data-library-theme] (toggle), [data-library-sync] (sync button),
 * [data-library-status] (live region), [data-library-theme-name], [data-library-swatches],
 * [data-library-tools] (<details> menu).
 */
(() => {
  'use strict';
  const root = document.documentElement;
  const MODE = 'lib-appearance-mode', SNAPSHOT = 'lib-desktop-snapshot', SYNCED = 'lib-desktop-synced-at';
  const IN_SHELL = /\bShellPhone\//.test(navigator.userAgent);
  const read = key => { try { return localStorage.getItem(key); } catch { return null; } };
  const write = (key, value) => { try { localStorage.setItem(key, value); return true; } catch { return false; } };
  const color = value => typeof value === 'string' && /^#[\da-f]{6}$/i.test(value);

  function validate(value) {
    if (!value || !['light', 'dark'].includes(value.mode) || typeof value.theme !== 'string' || !value.theme.trim() || value.theme.length > 160 || !Number.isFinite(value.updated) || value.updated < 0 || !value.colors || typeof value.colors !== 'object') throw Error('Invalid snapshot');
    const colors = {};
    for (const [key, val] of Object.entries(value.colors)) {
      if (!/^[a-z_]{1,40}$/.test(key) || !color(val)) throw Error('Invalid colors');
      colors[key] = val;
    }
    for (const key of ['background', 'foreground', 'lighter_background', 'accent']) if (!colors[key]) throw Error('Missing colors');
    if (value.font !== undefined && (typeof value.font !== 'string' || !/^[\w -]{1,100}$/.test(value.font))) throw Error('Invalid font');
    return {mode: value.mode, theme: value.theme, updated: value.updated, colors, ...(value.font ? {font: value.font} : {})};
  }

  const rgb = hex => hex.slice(1).match(/../g).map(x => parseInt(x, 16));
  const hex = parts => '#' + parts.map(x => Math.round(Math.max(0, Math.min(255, x))).toString(16).padStart(2, '0')).join('');
  const mix = (a, b, t) => { const [p, q] = [rgb(a), rgb(b)]; return hex(p.map((x, i) => x + (q[i] - x) * t)); };
  const luminance = h => {
    const lin = rgb(h).map(x => x / 255).map(x => x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4);
    return lin[0] * .2126 + lin[1] * .7152 + lin[2] * .0722;
  };
  const contrast = (a, b) => (Math.max(luminance(a), luminance(b)) + .05) / (Math.min(luminance(a), luminance(b)) + .05);
  /* Moves [ink] toward black or white, whichever the backgrounds call for, until it reaches [min] contrast. */
  const ensure = (ink, backgrounds, min) => {
    const target = backgrounds.reduce((n, b) => n + luminance(b), 0) / backgrounds.length > .179 ? '#000000' : '#ffffff';
    for (let t = 0; t <= 1.0001; t += .1) {
      const candidate = mix(ink, target, Math.min(1, t));
      if (backgrounds.every(b => contrast(candidate, b) >= min)) return candidate;
    }
    return target;
  };
  const pretty = name => String(name).replace(/[-_]+/g, ' ').replace(/\b\w/g, c => c.toUpperCase());

  let snapshot = null;
  try { snapshot = validate(JSON.parse(read(SNAPSHOT))); } catch { /* no usable cache */ }
  let mode = read(MODE);
  if (!['light', 'dark', 'desktop'].includes(mode)) mode = ['light', 'dark'].includes(read('lib-theme')) ? read('lib-theme') : 'desktop';
  const api = window.LibraryAppearance = {desktopSnapshot: null, mode, theme: null, palette: false};

  /* The Omarchy Web restyle marks <html> with data-omw*; this page styles itself, so keep them off. */
  const ownAppearance = () => { root.removeAttribute('data-omw'); root.removeAttribute('data-omw-media'); };
  ownAppearance();
  new MutationObserver(ownAppearance).observe(root, {attributes: true, attributeFilter: ['data-omw', 'data-omw-media']});

  function apply() {
    const omw = getComputedStyle(root);
    const omwScheme = omw.getPropertyValue('--omw-scheme').trim();
    const desktopMode = snapshot ? snapshot.mode : omwScheme === 'light' ? 'light' : omwScheme === 'dark' ? 'dark' : null;
    const system = matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light';
    const theme = mode === 'desktop' ? desktopMode || system : mode;
    const palette = desktopMode !== null && theme === desktopMode;   // a desktop theme we can follow, and it is the mode in use
    root.dataset.theme = theme;
    root.style.colorScheme = theme;
    if (palette) root.dataset.palette = 'desktop'; else delete root.dataset.palette;
    api.desktopSnapshot = palette ? snapshot : null;
    Object.assign(api, {mode, theme, palette});

    const names = ['bg', 'surface', 'fg', 'border', 'accent', 'live', 'queued', 'warn', 'held', 'down', 'info', 'accent2'];
    if (palette) {
      const c = snapshot?.colors || {};
      const fb = (name, value) => { const v = omw.getPropertyValue('--omw-' + name).trim(); return color(v) ? v : value; };
      const bg = c.background || fb('bg', theme === 'dark' ? '#121820' : '#f5f7fa');
      const surface = c.lighter_background || fb('surface', theme === 'dark' ? '#202b38' : '#ffffff');
      const fg = ensure(c.foreground || fb('fg', theme === 'dark' ? '#ffffff' : '#111111'), [bg, surface], 4.5);
      const ink = (value, min = 3) => ensure(value, [bg, surface], min);
      const props = {
        bg, surface, fg, border: c.muted || fb('border', fg), accent: ink(c.accent || fb('accent', fg)),
        // Status colors: blue-teal vs yellow vs magenta vs vermilion, separated by lightness and the
        // blue-yellow axis; every status also has its own shape (see library-icons.svg).
        live: ink(c.cyan || c.bright_cyan || c.blue || fb('accent', fg)), queued: ink(c.blue || c.bright_blue || c.cyan || fb('accent', fg)),
        warn: ink(c.yellow || c.orange || c.bright_yellow || fb('accent', fg)), held: ink(c.magenta || c.bright_magenta || fb('accent', fg)),
        down: ink(c.red || c.bright_red || c.orange || fb('accent', fg)), info: ink(c.blue || c.bright_blue || fb('accent', fg)),
        accent2: ink(c.magenta || c.orange || c.accent || fb('accent', fg)),
      };
      for (const [key, value] of Object.entries(props)) root.style.setProperty('--library-desktop-' + key, value);
      if (snapshot?.font) root.style.setProperty('--library-desktop-font', '"' + snapshot.font + '", ui-monospace, monospace');
      else root.style.removeProperty('--library-desktop-font');
    } else {
      for (const key of [...names, 'font']) root.style.removeProperty('--library-desktop-' + key);
    }

    const next = theme === 'dark' ? 'light' : 'dark';
    document.querySelectorAll('[data-library-theme]').forEach(button => {
      button.setAttribute('aria-label', 'Switch to ' + next + ' theme');
      button.setAttribute('title', 'Switch to ' + next + ' theme');
      const label = button.querySelector('[data-theme-label]');
      if (label) label.textContent = next === 'dark' ? 'Dark' : 'Light';
      button.querySelector('use')?.setAttribute('href', '/static/library-icons.svg#i-' + (next === 'dark' ? 'moon' : 'sun'));
    });
    document.querySelectorAll('[data-library-theme-name]').forEach(el => {
      el.textContent = palette && snapshot ? pretty(snapshot.theme) + (mode === 'desktop' ? ' · desktop' : '') : 'Library ' + theme;
    });
    document.querySelectorAll('[data-library-swatches]').forEach(el => {
      const c = palette ? snapshot?.colors : null;
      const picks = c ? [c.accent, c.cyan || c.blue, c.yellow, c.magenta, c.red].filter(Boolean) : [];
      el.replaceChildren(...picks.map(value => Object.assign(document.createElement('i'), {style: 'background:' + value})));
      el.hidden = picks.length === 0;
    });
    window.dispatchEvent(new CustomEvent('library-appearance-change', {detail: {mode, theme, palette, snapshot: api.desktopSnapshot}}));
  }
  apply();

  function notifyShell() {
    // Shell turns shell://sync-theme into its own sync (native screens and system bars) without navigating.
    const link = Object.assign(document.createElement('a'), {href: 'shell://sync-theme'});
    link.style.display = 'none';
    document.body.appendChild(link); link.click(); link.remove();
  }

  async function syncDesktop() {
    const previous = snapshot;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 8000);
    try {
      const response = await fetch('/raw/_appearance/desktop.json', {method: 'GET', credentials: 'omit', mode: 'same-origin', redirect: 'error', cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw Error('Unavailable');
      const next = validate(await response.json());
      const cached = write(SNAPSHOT, JSON.stringify(next));
      write(SYNCED, String(Date.now()));
      snapshot = next; mode = 'desktop';
      const remembered = write(MODE, mode);
      apply();
      if (IN_SHELL && (!previous || next.updated > previous.updated)) notifyShell();
      const same = previous && next.updated === previous.updated && next.theme === previous.theme;
      return {ok: true, text: (same ? pretty(next.theme) + ' is already the newest' : 'Synced ' + pretty(next.theme)) + (cached && remembered ? '' : ' · this visit only')};
    } catch {
      return {ok: false, text: 'Desktop theme unavailable · appearance unchanged'};
    } finally { clearTimeout(timer); }
  }
  api.sync = syncDesktop;

  function setup() {
    apply();
    const say = text => document.querySelectorAll('[data-library-status]').forEach(el => { el.textContent = text; });
    document.querySelectorAll('[data-library-theme]').forEach(button => button.addEventListener('click', () => {
      const next = root.dataset.theme === 'dark' ? 'light' : 'dark';
      // Back to the desktop theme's own mode means "follow the desktop" again.
      mode = snapshot && next === snapshot.mode ? 'desktop' : next;
      write(MODE, mode); write('lib-theme', next); apply();
      say('Using ' + (api.palette ? pretty(snapshot.theme) : 'the Library ' + next + ' palette'));
    }));
    document.querySelectorAll('[data-library-sync]').forEach(button => button.addEventListener('click', async () => {
      button.disabled = true; button.setAttribute('aria-busy', 'true'); say('Syncing desktop theme…');
      const result = await syncDesktop();
      say(result.text);
      button.disabled = false; button.removeAttribute('aria-busy');
    }));
    const tools = document.querySelector('[data-library-tools]');
    document.addEventListener('keydown', event => { if (event.key === 'Escape' && tools?.open) { tools.open = false; tools.querySelector('summary').focus(); } });
    document.addEventListener('pointerdown', event => { if (tools?.open && !tools.contains(event.target)) tools.open = false; });
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', setup, {once: true}); else setup();

  matchMedia('(prefers-color-scheme: dark)').addEventListener?.('change', () => { if (mode === 'desktop' && !snapshot) apply(); });
  window.addEventListener('storage', event => {
    if (![MODE, SNAPSHOT, 'lib-theme', null].includes(event.key)) return;
    try { snapshot = validate(JSON.parse(read(SNAPSHOT))); } catch { snapshot = null; }
    const saved = read(MODE); if (['light', 'dark', 'desktop'].includes(saved)) mode = saved;
    apply();
  });
})();
