'use strict';
// node waveform_page_probe.cjs <waveform.js> <scenario.json>
// Modes: "parse" (URL contract), "drawing" (parseWindowJson + buildDrawing + optional render),
// "page" (full browser vm with fetch stand-in, resize/theme/release steps, recording 2D canvas).
const fs = require('fs');
const vm = require('vm');

const [jsPath, scenarioPath] = process.argv.slice(2);
const source = fs.readFileSync(jsPath, 'utf8');
const scenario = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));

const PALETTES = {
  light: {
    '--wave-bg': 'oklch(99.2% 0 0)', '--wave-grid': 'oklch(92% 0.004 286.32)',
    '--wave-axis': 'oklch(55.2% 0.016 285.938)', '--wave-text': 'oklch(21% 0.006 285.885)',
    '--wave-known': 'oklch(50.8% 0.118 165.612)', '--wave-known-fill': 'oklch(50.8% 0.118 165.612 / 0.10)',
    '--wave-x': 'oklch(63.7% 0.237 25.331)', '--wave-x-fill': 'oklch(63.7% 0.237 25.331 / 0.14)',
    '--wave-x-text': 'oklch(50.5% 0.213 27.518)', '--wave-z': 'oklch(58% 0.16 70)',
    '--wave-z-fill': 'oklch(58% 0.16 70 / 0.14)', '--wave-transition': 'oklch(48.8% 0.217 264)',
    '--wave-transition-fill': 'oklch(48.8% 0.217 264 / 0.35)',
  },
  dark: {
    '--wave-bg': '#000', '--wave-grid': '#ffffff14',
    '--wave-axis': 'oklch(70.8% 0 0)', '--wave-text': 'oklch(97% 0 0)',
    '--wave-known': 'oklch(76.5% 0.177 163.223)', '--wave-known-fill': 'oklch(76.5% 0.177 163.223 / 0.14)',
    '--wave-x': '#fb414a', '--wave-x-fill': 'oklch(63.7% 0.237 25.331 / 0.24)',
    '--wave-x-text': 'oklch(70.4% 0.191 22.216)', '--wave-z': 'oklch(78% 0.16 80)',
    '--wave-z-fill': 'oklch(78% 0.16 80 / 0.18)', '--wave-transition': 'oklch(57.1% 0.21 264)',
    '--wave-transition-fill': 'oklch(57.1% 0.21 264 / 0.45)',
  },
};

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

function loadExports() {
  const mod = { exports: {} };
  vm.runInNewContext(source, { module: mod, exports: mod.exports, URL, URLSearchParams, BigInt, Math, Number, String, Array, Object, Error, SyntaxError, RegExp, JSON });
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
  const { parseWindowJson, buildDrawing, renderWaveform } = loadExports();
  const win = scenario.windowJson !== undefined ? parseWindowJson(scenario.windowJson) : scenario.windowData;
  const drawing = buildDrawing(scenario.info, win, scenario.width);
  const renders = {};
  for (const theme of scenario.renderThemes || []) {
    const ops = [];
    const tokens = PALETTES[theme];
    const palette = {
      bg: tokens['--wave-bg'], grid: tokens['--wave-grid'], axis: tokens['--wave-axis'],
      text: tokens['--wave-text'], known: tokens['--wave-known'], knownFill: tokens['--wave-known-fill'],
      x: tokens['--wave-x'], xFill: tokens['--wave-x-fill'], xText: tokens['--wave-x-text'],
      z: tokens['--wave-z'], zFill: tokens['--wave-z-fill'],
      transition: tokens['--wave-transition'], transitionFill: tokens['--wave-transition-fill'],
    };
    renderWaveform(makeCanvasCtx(ops), drawing, palette);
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

const hiddenDefaults = new Set(['wave-header', 'wave-error']);
const els = {};
const byId = (id) => (els[id] = els[id] || makeEl(id, hiddenDefaults.has(id)));
const plot = byId('wave-plot');
plot.clientWidth = scenario.width || 600;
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
  viewHidden: byId('wave-view').hidden,
  viewState: byId('wave-view').dataset.state || '',
  statusHidden: byId('wave-status').hidden,
  corner: byId('wave-corner').textContent,
  labels: byId('wave-names').children.map((c) => ({ text: c.textContent, title: c.title })),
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
