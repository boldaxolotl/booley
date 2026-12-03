'use strict';
// node waveform_page_probe.cjs <waveform.js> <scenario.json>
// Modes: "parse" (URL contract), "drawing" (parseWindowJson + buildDrawing + optional render),
// "page" (full browser vm with fetch stand-in, resize/theme/release steps, recording 2D canvas).
const fs = require('fs');
const vm = require('vm');

const [jsPath, scenarioPath] = process.argv.slice(2);
const source = fs.readFileSync(jsPath, 'utf8');
const scenario = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));

function parseCssVars(block) {
  const vars = {};
  for (const [, k, v] of block.matchAll(/(--[a-z0-9-]+)\s*:\s*([^;]+);/gi)) vars[k] = v.trim();
  return vars;
}

function parseCssPalettes(css) {
  const darkRe = /@media\s*\(\s*prefers-color-scheme\s*:\s*dark\s*\)\s*\{([\s\S]*?)\n\}/;
  const darkMatch = darkRe.exec(css || '');
  const light = parseCssVars(darkMatch ? css.replace(darkMatch[0], '') : (css || ''));
  return { light, dark: { ...light, ...parseCssVars(darkMatch ? darkMatch[1] : '') } };
}

const PALETTES = parseCssPalettes(scenario.css);

function makeCanvasCtx(ops) {
  let dash = [];
  const ctx = { strokeStyle: '', fillStyle: '', lineWidth: 1, font: '', textAlign: 'start', textBaseline: 'alphabetic' };
  const rec = (op, args) => ops.push({ op, args, stroke: ctx.strokeStyle, fill: ctx.fillStyle, dash: [...dash] });
  for (const name of ['clearRect', 'fillRect', 'strokeRect', 'moveTo', 'lineTo', 'fillText', 'rect', 'setTransform']) {
    ctx[name] = (...args) => rec(name, args);
  }
  for (const name of ['beginPath', 'closePath', 'stroke', 'fill', 'save', 'restore', 'clip']) {
    ctx[name] = () => rec(name, []);
  }
  ctx.setLineDash = (d) => { dash = [...d]; rec('setLineDash', [dash]); };
  return ctx;
}

function loadExports(getStyle) {
  const mod = { exports: {} };
  vm.runInNewContext(source, {
    module: mod, exports: mod.exports,
    document: { documentElement: {} },
    getComputedStyle: getStyle || (() => ({ getPropertyValue: () => '' })),
    URL, URLSearchParams, BigInt, Math, Number, String, Array, Object, Error, SyntaxError, RegExp, JSON,
  });
  return mod.exports;
}

function dump(obj) {
  process.stdout.write(JSON.stringify(obj, (_, v) => (typeof v === 'bigint' ? v.toString() : v)));
}

if (scenario.mode === 'parse') {
  const { parseViewUrl } = loadExports();
  const results = scenario.urls.map((url) => {
    try { return { ok: true, value: parseViewUrl(url) }; }
    catch (err) { return { ok: false, error: err.message }; }
  });
  dump({ results });
  process.exit(0);
}

if (scenario.mode === 'drawing') {
  let activeTheme = 'light';
  const { parseWindowJson, buildDrawing, renderWaveform, readPalette } = loadExports(
    () => ({ getPropertyValue: (k) => PALETTES[activeTheme][k] || '' }),
  );
  const win = scenario.windowJson !== undefined ? parseWindowJson(scenario.windowJson) : scenario.windowData;
  const cursorWin = scenario.cursorWindowJson !== undefined ? parseWindowJson(scenario.cursorWindowJson) : (scenario.cursorWindow || null);
  const drawing = buildDrawing(scenario.info, win, scenario.width, scenario.selection || null, cursorWin);
  const renders = {};
  for (const theme of scenario.renderThemes || []) {
    activeTheme = theme;
    const ops = [];
    renderWaveform(makeCanvasCtx(ops), drawing, readPalette());
    renders[theme] = ops;
  }
  dump({ drawing, renders });
  process.exit(0);
}

function makeEl(id, hidden) {
  const el = { id, hidden: Boolean(hidden), textContent: '', className: '', title: '', style: {}, dataset: {}, children: [], clientWidth: 0, width: 0, height: 0 };
  el.appendChild = (c) => { el.children.push(c); return c; };
  el.replaceChildren = (...kids) => { el.children = [...kids]; };
  return el;
}

const hiddenDefaults = new Set(['wave-header', 'wave-error', 'wave-notice']);
const els = {};
const byId = (id) => (els[id] = els[id] || makeEl(id, hiddenDefaults.has(id)));
const plot = byId('wave-plot');
plot.clientWidth = scenario.width || 600;
const namesEl = byId('wave-names');
if (scenario.valueShrinkWidth !== undefined) {
  const origReplace = namesEl.replaceChildren;
  namesEl.replaceChildren = (...kids) => {
    origReplace(...kids);
    if (kids.some((k) => k.children?.some((c) => c.className === 'wave-value'))) {
      plot.clientWidth = scenario.valueShrinkWidth;
    }
  };
}
const canvas = byId('wave-canvas');
const ops = [];
const ctx = makeCanvasCtx(ops);
canvas.getContext = (kind) => (kind === '2d' ? ctx : null);

let theme = scenario.theme || 'light';
const winListeners = [];
const mediaListeners = [];
const fetches = [];
const held = {};
const routes = scenario.routes || {};

function replyWith(res) {
  if (res.reject !== undefined) return Promise.reject(new Error(res.reject));
  const raw = res.raw !== undefined ? res.raw : (res.text !== undefined ? res.text : JSON.stringify(res.body));
  return Promise.resolve({
    ok: res.status < 400,
    status: res.status,
    text: () => Promise.resolve(raw),
    json: () => (res.text !== undefined ? Promise.reject(new SyntaxError('not JSON')) : Promise.resolve(res.raw !== undefined ? JSON.parse(res.raw) : res.body)),
  });
}

function fetchStandIn(url, options) {
  fetches.push({ url, cache: options && options.cache });
  const path = url.split('?')[0];
  const res = (routes[path] || []).shift() || { status: 404, body: { error: 'Not Found' } };
  if (!res.held) return replyWith(res);
  return new Promise((resolve) => { (held[path] = held[path] || []).push(() => resolve(replyWith(res))); });
}

const parsedUrl = new URL(scenario.url, 'http://127.0.0.1:8090');
const mediaQuery = {
  get matches() { return theme === 'dark'; },
  addEventListener: (t, fn) => { if (t === 'change') mediaListeners.push(fn); },
};
const winObj = {
  devicePixelRatio: scenario.dpr || 2,
  addEventListener: (t, fn) => winListeners.push({ t, fn }),
  getComputedStyle: () => ({ getPropertyValue: (k) => PALETTES[theme][k] || '' }),
  matchMedia: () => mediaQuery,
};

const context = {
  document: { getElementById: byId, createElement: (tag) => makeEl(tag, false), documentElement: {} },
  window: winObj,
  location: { pathname: parsedUrl.pathname, search: parsedUrl.search, href: parsedUrl.href },
  getComputedStyle: winObj.getComputedStyle,
  matchMedia: winObj.matchMedia,
  devicePixelRatio: winObj.devicePixelRatio,
  URL, URLSearchParams, fetch: fetchStandIn,
  BigInt, Math, Number, String, Array, Object, Error, SyntaxError, RegExp, JSON,
};

const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise((r) => setImmediate(r)); };
const snap = () => ({
  error: byId('wave-error').textContent,
  errorHidden: byId('wave-error').hidden,
  notices: byId('wave-notice').children.length
    ? byId('wave-notice').children.map((c) => c.textContent)
    : (byId('wave-notice').textContent ? [byId('wave-notice').textContent] : []),
  noticeHidden: byId('wave-notice').hidden,
  viewHidden: byId('wave-view').hidden,
  viewState: byId('wave-view').dataset.state || '',
  statusHidden: byId('wave-status').hidden,
  corner: byId('wave-corner').textContent,
  cornerHeight: byId('wave-corner').style.height || '',
  labels: byId('wave-names').children.map((c) => ({
    className: c.className,
    text: c.textContent || c.children.map((k) => k.textContent).join(' '),
    title: c.title,
    color: c.dataset.color || null,
    parts: c.children.map((k) => ({ className: k.className, text: k.textContent, state: k.dataset.state || null })),
  })),
  header: byId('wave-header').children.map((c) => c.textContent),
  headerHidden: byId('wave-header').hidden,
  canvas: { width: canvas.width, height: canvas.height, styleWidth: canvas.style.width, styleHeight: canvas.style.height },
  opCount: ops.length,
  lastBg: [...ops].reverse().find((o) => o.op === 'fillRect' && o.args[0] === 0 && o.args[1] === 0)?.fill || '',
});

(async () => {
  vm.runInNewContext(source, context);
  await settle();
  const views = [snap()];
  for (const s of scenario.steps || []) {
    if (s.resize !== undefined) {
      plot.clientWidth = s.resize;
      winListeners.filter((l) => l.t === 'resize').forEach((l) => l.fn());
    } else if (s.theme !== undefined) {
      theme = s.theme;
      mediaListeners.forEach((fn) => fn({ matches: theme === 'dark' }));
    } else if (s.release !== undefined) {
      const fn = (held[s.release] || []).shift();
      if (fn) fn();
    }
    await settle();
    views.push(snap());
  }
  dump({ fetches, views, ...views[views.length - 1], ops });
})();
