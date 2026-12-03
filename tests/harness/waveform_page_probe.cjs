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
  const selOrCursor = scenario.selection !== undefined ? scenario.selection : (scenario.cursorTick !== undefined && scenario.cursorTick !== null ? BigInt(scenario.cursorTick) : null);
  const drawing = buildDrawing(scenario.info, win, scenario.width, selOrCursor, cursorWin);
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

if (scenario.mode === 'nav') {
  const exp = loadExports();
  const results = scenario.calls.map((c) => {
    const fn = exp[c.fn];
    if (typeof fn !== 'function') return { ok: false, error: `missing export ${c.fn}` };
    const args = c.args.map((a) => (a && typeof a === 'object' && a.$big !== undefined ? BigInt(a.$big) : a));
    return { ok: true, value: fn(...args) };
  });
  dump({ results });
  process.exit(0);
}

class FakeAbortController {
  constructor() {
    this.signal = {
      aborted: false,
      _listeners: [],
      addEventListener(t, fn) { if (t === 'abort') this._listeners.push(fn); },
    };
  }
  abort() {
    if (this.signal.aborted) return;
    this.signal.aborted = true;
    for (const fn of this.signal._listeners) fn();
  }
}

function makeEl(id, hidden) {
  const listeners = [];
  const captured = new Set();
  const el = {
    id, hidden: Boolean(hidden), disabled: false, textContent: '', className: '', title: '',
    style: {}, dataset: {}, children: [], clientWidth: 0, width: 0, height: 0,
    addEventListener: (t, fn) => listeners.push({ t, fn }),
    _emit: (t, evt) => listeners.filter((l) => l.t === t).forEach((l) => l.fn(evt)),
    setPointerCapture: (pid) => captured.add(pid),
    releasePointerCapture: (pid) => captured.delete(pid),
    hasPointerCapture: (pid) => captured.has(pid),
  };
  el.appendChild = (c) => { el.children.push(c); return c; };
  el.replaceChildren = (...kids) => { el.children = [...kids]; };
  return el;
}

const hiddenDefaults = new Set(['wave-header', 'wave-error', 'wave-notice']);
const disabledDefaults = new Set(['wave-zoom-in', 'wave-zoom-out', 'wave-fit']);
const els = {};
const byId = (id) => {
  if (!els[id]) {
    els[id] = makeEl(id, hiddenDefaults.has(id));
    if (disabledDefaults.has(id)) els[id].disabled = true;
  }
  return els[id];
};
const plot = byId('wave-plot');
plot.clientWidth = scenario.width || 600;
if (scenario.shrinkPlotOnValues !== undefined) {
  const valuesNode = byId('wave-values');
  const origReplace = valuesNode.replaceChildren;
  valuesNode.replaceChildren = (...kids) => {
    origReplace(...kids);
    if (kids.some((k) => k && k.textContent && k.textContent.length > 1)) {
      plot.clientWidth = scenario.shrinkPlotOnValues;
    }
  };
}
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
canvas.getBoundingClientRect = () => ({
  left: 0, top: 0, width: plot.clientWidth, height: canvas.height / (scenario.dpr || 2),
});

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
  const signal = options && options.signal;
  const entry = { url, cache: options && options.cache, aborted: Boolean(signal && signal.aborted) };
  fetches.push(entry);
  const path = url.split('?')[0];
  const res = (routes[path] || []).shift() || { status: 404, body: { error: 'Not Found' } };
  if (!res.held) {
    if (signal) signal.addEventListener('abort', () => { entry.aborted = true; });
    return replyWith(res);
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const finish = () => { if (!settled) { settled = true; resolve(replyWith(res)); } };
    (held[path] = held[path] || []).push(finish);
    if (signal) {
      signal.addEventListener('abort', () => {
        entry.aborted = true;
        if (!res.ignoreAbort && !settled) {
          settled = true;
          reject(Object.assign(new Error('Aborted'), { name: 'AbortError' }));
        }
      });
    }
  });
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
  URL, URLSearchParams, AbortController: FakeAbortController, fetch: fetchStandIn,
  BigInt, Math, Number, String, Array, Object, Error, SyntaxError, RegExp, JSON,
};

const emitWin = (t, evt) => winListeners.filter((l) => l.t === t).forEach((l) => l.fn(evt));
const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise((r) => setImmediate(r)); };
const snap = () => ({
  url: context.location.pathname + context.location.search,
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
  range: byId('wave-range').textContent,
  cursorText: byId('wave-cursor').textContent,
  cornerHeight: byId('wave-corner').style.height || '',
  labels: byId('wave-names').children.map((c) => ({
    className: c.className,
    text: c.textContent || c.children.map((k) => k.textContent).join(' '),
    title: c.title,
    color: c.dataset.color || null,
    parts: c.children.map((k) => ({ className: k.className, text: k.textContent, state: k.dataset.state || null })),
  })),
  values: byId('wave-values').children.map((c) => ({ text: c.textContent, title: c.title, state: c.dataset.state || '' })),
  header: byId('wave-header').children.length
    ? byId('wave-header').children.map((c) => c.textContent)
    : [byId('wave-trace').textContent, byId('wave-range').textContent, byId('wave-cursor').textContent].filter(Boolean),
  headerHidden: byId('wave-header').hidden,
  dragging: canvas.dataset.dragging || '',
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
      emitWin('resize', {});
    } else if (s.theme !== undefined) {
      theme = s.theme;
      mediaListeners.forEach((fn) => fn({ matches: theme === 'dark' }));
    } else if (s.release !== undefined) {
      const fn = (held[s.release] || []).shift();
      if (fn) fn();
    } else if (s.wheel !== undefined) {
      canvas._emit('wheel', { clientX: s.wheel.x, deltaY: s.wheel.deltaY, preventDefault() {} });
    } else if (s.clickButton !== undefined) {
      const btn = byId(s.clickButton);
      if (!btn.disabled) btn._emit('click', { preventDefault() {} });
    } else if (s.clickCanvas !== undefined) {
      canvas._emit('pointerdown', { button: 0, pointerId: 1, clientX: s.clickCanvas.x, preventDefault() {} });
      emitWin('pointerup', { button: 0, pointerId: 1, clientX: s.clickCanvas.x });
    } else if (s.drag !== undefined) {
      const d = s.drag;
      canvas._emit('pointerdown', { button: 0, pointerId: 1, clientX: d.fromX, preventDefault() {} });
      emitWin('pointermove', { pointerId: 1, clientX: d.toX });
      if (d.loseCapture) {
        canvas._emit('lostpointercapture', { pointerId: 1 });
      } else {
        const upX = d.releaseOutside ? d.toX + 200 : d.toX;
        emitWin('pointerup', { button: 0, pointerId: 1, clientX: upX });
      }
      if (d.afterMoveX !== undefined) emitWin('pointermove', { pointerId: 1, clientX: d.afterMoveX });
    } else if (s.key !== undefined) {
      emitWin('keydown', {
        key: s.key, shiftKey: Boolean(s.shiftKey), ctrlKey: false, metaKey: false, altKey: false,
        target: { tagName: s.targetTag || 'BODY', isContentEditable: false }, preventDefault() {},
      });
    }
    await settle();
    views.push(snap());
  }
  dump({ fetches, views, ...views[views.length - 1], ops });
})();
