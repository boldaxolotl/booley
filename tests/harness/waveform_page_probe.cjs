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
  const lightRe = /:root\[data-theme=["']light["']\]\s*\{([\s\S]*?)\n\}/;
  const lightMatch = lightRe.exec(css || '');
  const dark = parseCssVars(lightMatch ? css.replace(lightMatch[0], '') : (css || ''));
  return { dark, light: { ...dark, ...parseCssVars(lightMatch ? lightMatch[1] : '') } };
}

const PALETTES = parseCssPalettes(scenario.css);
// Fixed monospace advance in px, so label widths are deterministic.
const CHAR_WIDTH = 6.6;
const measure = (text) => text.length * CHAR_WIDTH;

function makeCanvasCtx(ops) {
  let dash = [];
  const ctx = { strokeStyle: '', fillStyle: '', lineWidth: 1, font: '', textAlign: 'start', textBaseline: 'alphabetic' };
  const rec = (op, args) => ops.push({ op, args, stroke: ctx.strokeStyle, fill: ctx.fillStyle, dash: [...dash], align: ctx.textAlign });
  for (const name of ['clearRect', 'fillRect', 'strokeRect', 'moveTo', 'lineTo', 'fillText', 'rect', 'setTransform']) {
    ctx[name] = (...args) => rec(name, args);
  }
  for (const name of ['beginPath', 'closePath', 'stroke', 'fill', 'save', 'restore', 'clip']) {
    ctx[name] = () => rec(name, []);
  }
  ctx.setLineDash = (d) => { dash = [...d]; rec('setLineDash', [dash]); };
  ctx.measureText = (text) => ({ width: measure(text) });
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
  return; // Exit naturally: process.exit() can cut off a large piped dump.
}

if (scenario.mode === 'drawing') {
  let activeTheme = 'dark';
  const { parseWindowJson, buildDrawing, renderWaveform, readPalette } = loadExports(
    () => ({ getPropertyValue: (k) => PALETTES[activeTheme][k] || '' }),
  );
  const win = scenario.windowJson !== undefined ? parseWindowJson(scenario.windowJson) : scenario.windowData;
  const cursorWin = scenario.cursorWindowJson !== undefined ? parseWindowJson(scenario.cursorWindowJson) : (scenario.cursorWindow || null);
  const selOrCursor = scenario.selection !== undefined ? scenario.selection : (scenario.cursorTick !== undefined && scenario.cursorTick !== null ? BigInt(scenario.cursorTick) : null);
  const drawing = buildDrawing(scenario.info, win, scenario.width, selOrCursor, cursorWin, measure);
  const renders = {};
  for (const theme of scenario.renderThemes || []) {
    activeTheme = theme;
    const ops = [];
    renderWaveform(makeCanvasCtx(ops), drawing, readPalette());
    renders[theme] = ops;
  }
  dump({ drawing, renders });
  return; // Exit naturally: process.exit() can cut off a large piped dump.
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
  return; // Exit naturally: process.exit() can cut off a large piped dump.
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

let focusedId = '';
function makeEl(tag, hidden, id = '') {
  const listeners = [];
  const captured = new Set();
  let elId = id;
  const el = {
    tagName: String(tag || 'DIV').toUpperCase(),
    hidden: Boolean(hidden), disabled: false, textContent: '', className: '', title: '',
    value: '', href: '', type: '', placeholder: '', parentNode: null,
    style: {
      vars: {},
      setProperty(k, v) { this.vars[k] = String(v); if (el.onStyleVar) el.onStyleVar(); },
      getPropertyValue(k) { return this.vars[k] || ''; },
      removeProperty(k) { delete this.vars[k]; },
    },
    dataset: {}, attributes: {}, children: [], clientWidth: 0, width: 0, height: 0, offsetWidth: 0, offsetHeight: 0,
    get id() { return elId; },
    set id(v) { elId = String(v || ''); if (elId) els[elId] = el; },
    setAttribute(k, v) { el.attributes[k] = String(v); if (k === 'id') el.id = v; },
    removeAttribute(k) { delete el.attributes[k]; if (k === 'href') el.href = ''; },
    getAttribute(k) { return Object.prototype.hasOwnProperty.call(el.attributes, k) ? el.attributes[k] : null; },
    addEventListener: (t, fn) => listeners.push({ t, fn }),
    _emit: (t, evt) => listeners.filter((l) => l.t === t).forEach((l) => l.fn(evt)),
    setPointerCapture: (pid) => captured.add(pid),
    releasePointerCapture: (pid) => captured.delete(pid),
    hasPointerCapture: (pid) => captured.has(pid),
    focus() { focusedId = elId; },
  };
  el.appendChild = (c) => { c.parentNode = el; el.children.push(c); return c; };
  el.insertBefore = (c, ref) => {
    c.parentNode = el;
    const i = el.children.indexOf(ref);
    if (i === -1) el.children.push(c); else el.children.splice(i, 0, c);
    return c;
  };
  el.replaceChildren = (...kids) => { for (const k of kids) k.parentNode = el; el.children = [...kids]; };
  el.closest = (selector) => {
    const parts = selector.split(',').map((p) => p.trim());
    const hit = (n) => parts.some((p) => {
      if (p[0] === '.') return n.className.split(' ').includes(p.slice(1));
      return p[0] === '#' ? n.id === p.slice(1) : n.tagName === p.toUpperCase();
    });
    let node = el;
    while (node && !hit(node)) node = node.parentNode;
    return node;
  };
  if (elId) els[elId] = el;
  return el;
}

const staticIds = new Set([
  'wave-header', 'wave-trace', 'wave-trace-copy', 'wave-range', 'wave-cursor',
  'wave-zoom-in', 'wave-zoom-out', 'wave-fit', 'wave-status', 'wave-marker-times',
  'wave-error', 'wave-notice', 'wave-view', 'wave-corner',
  'wave-values-head', 'wave-names', 'wave-values', 'wave-plot', 'wave-canvas',
  'wave-names-splitter', 'wave-values-splitter',
]);
const hiddenDefaults = new Set(['wave-header', 'wave-error', 'wave-notice']);
const disabledDefaults = new Set(['wave-zoom-in', 'wave-zoom-out', 'wave-fit']);
const els = {};
const byId = (id) => {
  if (!els[id] && staticIds.has(id)) {
    const el = makeEl('div', hiddenDefaults.has(id), id);
    if (disabledDefaults.has(id)) el.disabled = true;
  }
  return els[id] || null;
};
const mainEl = makeEl('main', false);
mainEl.className = 'wave-main';
const controlsEl = makeEl('div', false);
controlsEl.className = 'wave-controls';
for (const id of ['wave-header', 'wave-status', 'wave-error', 'wave-notice', 'wave-view']) mainEl.appendChild(byId(id));
for (const id of ['wave-zoom-in', 'wave-zoom-out', 'wave-fit']) controlsEl.appendChild(byId(id));
for (const id of ['wave-trace', 'wave-trace-copy']) byId('wave-header').appendChild(byId(id));
for (const id of ['wave-range', 'wave-cursor', 'wave-marker-times']) byId('wave-view').appendChild(byId(id));
byId('wave-header').appendChild(controlsEl);
const plot = byId('wave-plot');
plot.clientWidth = scenario.width || 600;
// The names and Value panes hold their splitters, as in waveform.html.
const panes = {};
for (const col of ['names', 'values']) {
  panes[col] = makeEl('div', false);
  panes[col].className = col === 'names' ? 'wave-labels' : 'wave-values';
  panes[col].appendChild(byId(`wave-${col}-splitter`));
  byId('wave-view').appendChild(panes[col]);
}
if (scenario.layout) {
  // One-line grid model: a pane is its CSS variable (else its default); the plot gets the rest.
  const view = byId('wave-view');
  view.clientWidth = scenario.layout.view;
  const width = (col, dflt) => parseFloat(view.style.getPropertyValue(`--wave-${col}-width`)) || dflt;
  const relayout = () => {
    panes.names.offsetWidth = width('names', scenario.layout.names);
    panes.values.offsetWidth = width('values', 128);
    plot.clientWidth = view.clientWidth - panes.names.offsetWidth - panes.values.offsetWidth;
  };
  relayout();
  view.onStyleVar = relayout;
}
if (scenario.shrinkPlotOnValues !== undefined) {
  const valuesNode = byId('wave-values');
  const checkShrink = () => {
    if (valuesNode.children.some((k) => k && k.textContent && k.textContent.length > 1)) {
      plot.clientWidth = scenario.shrinkPlotOnValues;
    }
  };
  const origReplace = valuesNode.replaceChildren;
  valuesNode.replaceChildren = (...kids) => {
    origReplace(...kids);
    for (const k of kids) {
      if (!k || k._shrinkObserved) continue;
      k._shrinkObserved = true;
      let val = k.textContent;
      Object.defineProperty(k, 'textContent', {
        get: () => val,
        set: (v) => { val = String(v); checkShrink(); },
        configurable: true,
        enumerable: true,
      });
    }
    checkShrink();
  };
}
const canvas = byId('wave-canvas');
canvas.tagName = 'CANVAS';
const ops = [];
const ctx = makeCanvasCtx(ops);
canvas.getContext = (kind) => (kind === '2d' ? ctx : null);
canvas.getBoundingClientRect = () => ({
  left: 0, top: 0, width: plot.clientWidth, height: canvas.height / (scenario.dpr || 2),
});

let theme = scenario.theme || 'dark';
const winListeners = [];
const mediaListeners = [];
const fetches = [];
const held = {};
const holdNext = {}, failNext = {};
const routes = scenario.routes || {};
// Manual clock for the page's setTimeout: nothing fires until an {"advance": ms} step.
let clockNow = 0, timerSeq = 0;
const timers = [];
const fakeSetTimeout = (fn, ms) => { timerSeq += 1; timers.push({ id: timerSeq, at: clockNow + (ms || 0), fn }); return timerSeq; };
const fakeClearTimeout = (id) => { const i = timers.findIndex((t) => t.id === id); if (i !== -1) timers.splice(i, 1); };
function advanceClock(ms) {
  const target = clockNow + ms;
  for (let n = 0; n < 1000; n += 1) {
    const due = timers.filter((t) => t.at <= target).sort((a, b) => a.at - b.at || a.id - b.id)[0];
    if (!due) break;
    timers.splice(timers.indexOf(due), 1);
    clockNow = due.at;
    due.fn();
  }
  clockNow = target;
}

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
  const entry = {
    url,
    method: (options && options.method) || 'GET',
    headers: (options && options.headers) || {},
    body: options && options.body !== undefined ? options.body : null,
    cache: options && options.cache,
    aborted: Boolean(signal && signal.aborted),
  };
  fetches.push(entry);
  const path = url.split('?')[0];
  const list = routes[path] || [];
  let res = (list[0] && list[0].echoTicks ? list[0] : list.shift()) || { status: 404, body: { error: 'Not Found' } };
  if (res.echoTicks) {
    // The window answered is the one asked for: start/end come from the request's `ticks`.
    const [start, end] = (new URL(url, 'http://127.0.0.1:8090').searchParams.get('ticks') || '').split(':').map(Number);
    if (Number.isFinite(start) && Number.isFinite(end)) res = { ...res, body: { ...res.body, start, end } };
  }
  if (failNext[path]) { failNext[path] = false; res = { status: 500, body: { error: 'window failed' } }; }
  if (holdNext[path]) { holdNext[path] = false; res = { ...res, held: true }; }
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
const STORE_KEY = 'booley-waveform-columns';
const store = new Map();
if (scenario.storage && scenario.storage !== 'throws') store.set(STORE_KEY, JSON.stringify(scenario.storage));
const blocked = () => { throw new Error('storage blocked'); };
const winObj = {
  localStorage: scenario.storage === 'throws'
    ? { getItem: blocked, setItem: blocked }
    : { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => { store.set(k, String(v)); } },
  innerWidth: 1280,
  devicePixelRatio: scenario.dpr || 2,
  innerHeight: scenario.innerHeight || 800,
  addEventListener: (t, fn) => winListeners.push({ t, fn }),
  getComputedStyle: () => ({ getPropertyValue: (k) => PALETTES[theme][k] || '' }),
  matchMedia: () => mediaQuery,
};

const copied = [];
const docEl = {};
const querySelector = (sel) => {
  if (sel === '.wave-main') return mainEl;
  if (sel === '.wave-controls') return controlsEl;
  if (sel && sel.startsWith('#')) return byId(sel.slice(1));
  return null;
};

const docListeners = [];
const emitDoc = (t, evt) => docListeners.filter((l) => l.t === t).forEach((l) => l.fn({ preventDefault() {}, ...evt }));
const addDocListener = (t, fn) => docListeners.push({ t, fn });

const context = {
  document: { addEventListener: addDocListener, getElementById: byId, querySelector, createElement: (tag) => makeEl(tag, false), documentElement: docEl },
  window: winObj,
  navigator: {
    clipboard: {
      writeText: (text) => {
        copied.push(String(text));
        return Promise.resolve();
      },
    },
  },
  location: { pathname: parsedUrl.pathname, search: parsedUrl.search, href: parsedUrl.href },
  getComputedStyle: winObj.getComputedStyle,
  matchMedia: winObj.matchMedia,
  devicePixelRatio: winObj.devicePixelRatio,
  URL, URLSearchParams, AbortController: FakeAbortController, fetch: fetchStandIn,
  setTimeout: fakeSetTimeout, clearTimeout: fakeClearTimeout,
  BigInt, Math, Number, String, Array, Object, Error, SyntaxError, RegExp, JSON,
};

const emitWin = (t, evt) => winListeners.filter((l) => l.t === t).forEach((l) => l.fn(evt));
const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise((r) => setImmediate(r)); };
const walkEls = (root, out = []) => {
  if (!root) return out;
  out.push(root);
  for (const c of root.children || []) walkEls(c, out);
  return out;
};
// Tops of the full-width selection fills painted right after the last frame's background, so under everything else.
const selectedTops = () => {
  const frame = ops.slice(ops.findLastIndex((o) => o.op === 'fillRect' && o.args[0] === 0 && o.args[1] === 0) + 1);
  const end = frame.findIndex((o) => o.op !== 'fillRect' || o.fill !== PALETTES[theme]['--wave-selected-bg']);
  return frame.slice(0, end).filter((o) => o.args[0] === 0 && o.args[2] === parseFloat(canvas.style.width)).map((o) => o.args[1]);
};
const treeBtns = (cls) => walkEls(els['wave-picker-tree']).filter((e) => e.className === cls);
const helpRows = (root) => walkEls(root).filter((e) => e.className === 'wave-help-row').map((row) => {
  const [how, does] = row.children;
  return { keys: how.children.map((k) => k.dataset.key), text: how.children.map((k) => k.textContent), how: how.children.length ? '' : how.textContent, does: does.textContent };
});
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
  cursorTitle: byId('wave-cursor').title,
  markerTimes: byId('wave-marker-times').children.map((c) => ({ text: c.textContent, title: c.title })),
  markerMenu: els['wave-marker-menu'] ? { hidden: els['wave-marker-menu'].hidden, items: els['wave-marker-menu'].children.map((c) => c.textContent) } : null,
  cornerHeight: byId('wave-corner').style.height || '',
  labels: byId('wave-names').children.map((c) => ({
    className: c.className,
    text: c.textContent || c.children.map((k) => k.textContent).join(' '),
    title: c.title,
    color: c.dataset.color || null,
    selected: c.dataset.selected === 'true',
    parts: c.children.map((k) => ({ className: k.className, text: k.textContent, state: k.dataset.state || null })),
  })),
  values: byId('wave-values').children.map((c) => ({ text: c.textContent, title: c.title, state: c.dataset.state || '' })),
  selectedValues: byId('wave-values').children.map((c) => c.dataset.selected === 'true'),
  selectedTops: selectedTops(),
  traceText: byId('wave-trace').textContent,
  traceTitle: byId('wave-trace').title,
  traceCopyText: byId('wave-trace-copy').textContent,
  headerText: walkEls(byId('wave-header')).map((e) => e.textContent).join(' '),
  headerHidden: byId('wave-header').hidden,
  dragging: canvas.dataset.dragging || '',
  scroll: els['wave-scroll'] ? {
    thumb: [els['wave-scroll'].children[0]?.style.left, els['wave-scroll'].children[0]?.style.width],
    ticks: els['wave-scroll'].children.slice(1).map((c) => `${c.dataset.kind} ${c.style.left}`),
  } : null,
  grab: canvas.dataset.grab === 'true',
  zoomBand: els['wave-zoom-band'] ? { hidden: els['wave-zoom-band'].hidden, left: els['wave-zoom-band'].style.left, width: els['wave-zoom-band'].style.width } : null,
  zoomReadout: els['wave-zoom-readout'] ? { hidden: els['wave-zoom-readout'].hidden, text: els['wave-zoom-readout'].textContent } : null,
  tip: els['wave-tip'] ? { hidden: els['wave-tip'].hidden, text: els['wave-tip'].textContent, top: els['wave-tip'].style.top } : null,
  canvas: { width: canvas.width, height: canvas.height, styleWidth: canvas.style.width, styleHeight: canvas.style.height },
  opCount: ops.length,
  fetchCount: fetches.length,
  lastBg: [...ops].reverse().find((o) => o.op === 'fillRect' && o.args[0] === 0 && o.args[1] === 0)?.fill || '',
  pickerPresent: Boolean(els['wave-picker']),
  pickerOpen: mainEl.dataset.pickerOpen === 'true',
  pickerToggle: { text: els['wave-picker-toggle'].textContent, expanded: els['wave-picker-toggle'].getAttribute('aria-expanded') },
  pickerCount: els['wave-picker-count'] ? els['wave-picker-count'].textContent : '',
  pickerScopes: treeBtns('wave-picker-scope').map((b) => ({
    path: b.dataset.scope || '',
    text: b.textContent || b.children.map((k) => k.textContent).join(' '),
    expanded: b.dataset.expanded === 'true',
    disabled: Boolean(b.disabled),
  })),
  pickerSignals: treeBtns('wave-picker-signal').map((b) => ({
    name: b.dataset.signal || '',
    text: b.textContent || b.children.map((k) => k.textContent).join(' '),
    selected: b.dataset.selected === 'true',
    width: b.children.find((k) => k.className === 'wave-picker-width')?.textContent || '',
  })),
  pickerErrors: walkEls(els['wave-picker-tree']).filter((e) => e.className === 'wave-picker-error').map((e) => e.textContent || e.children.map((k) => k.textContent).join(' ')),
  pickerMsg: els['wave-picker-msg'] && !els['wave-picker-msg'].hidden ? els['wave-picker-msg'].textContent : '',
  linkBarPresent: Boolean(els['wave-link-bar']),
  linkBarHidden: els['wave-link-bar'] ? els['wave-link-bar'].hidden : true,
  linkState: els['wave-link-bar']?.dataset.state || '',
  linkHref: els['wave-link-anchor'] ? els['wave-link-anchor'].href : '',
  linkText: els['wave-link-anchor'] ? els['wave-link-anchor'].textContent : '',
  linkStatus: els['wave-link-status'] ? els['wave-link-status'].textContent : '',
  linkCopyDisabled: els['wave-link-copy'] ? Boolean(els['wave-link-copy'].disabled) : true,
  copied: [...copied],
  columns: { names: byId('wave-view').style.getPropertyValue('--wave-names-width'), values: byId('wave-view').style.getPropertyValue('--wave-values-width') },
  storage: store.has(STORE_KEY) ? JSON.parse(store.get(STORE_KEY)) : null,
  rowMenuHidden: els['wave-row-menu'] ? els['wave-row-menu'].hidden : true,
  rowMenuChecked: els['wave-row-menu'] ? walkEls(els['wave-row-menu']).filter((e) => e.getAttribute('aria-checked') === 'true').map((e) => e.id) : [],
  keyPrevented: lastKeyPrevented,
  focusedId,
  findButtonDisabled: els['wave-find-open'] ? Boolean(els['wave-find-open'].disabled) : null,
  mousePrevented: lastMousePrevented,
  find: els['wave-find'] ? {
    hidden: els['wave-find'].hidden, row: els['wave-find-row'].textContent, value: els['wave-find-input'].value,
    message: els['wave-find-msg'].textContent, messageHidden: els['wave-find-msg'].hidden,
  } : null,
  help: els['wave-help-popover'] ? {
    hidden: els['wave-help-popover'].hidden,
    expanded: els['wave-help'] ? els['wave-help'].getAttribute('aria-expanded') : null,
    rows: helpRows(els['wave-help-popover']),
    groups: els['wave-help-popover'].children.filter((g) => g.getAttribute('role') === 'group').map((g) => ({
      title: g.children[0].textContent, titleTag: g.children[0].tagName,
      labelled: g.getAttribute('aria-labelledby') === g.children[0].id, rows: helpRows(g),
    })),
  } : null,
});

let lastKeyPrevented = false, lastMousePrevented = false;
const liveShortcuts = (code) => vm.runInContext(code, context);

// The cell a row step hits: the name, or the Value cell when the scenario says so.
const rowCell = (index) => (scenario.rowCell === 'value'
  ? byId('wave-values').children.filter((c) => c.className === 'wave-value')[index]
  : byId('wave-names').children.filter((c) => c.className === 'wave-label')[index].children[0]);

(async () => {
  vm.runInNewContext(source, context);
  await settle();
  // Pages open with the panel collapsed; a scenario presses Add signals first unless it says `collapsed` or the view failed to load.
  if (!scenario.collapsed && byId('wave-error').hidden && els['wave-picker-toggle']) els['wave-picker-toggle']._emit('click', { preventDefault() {} });
  await settle();
  const views = [snap()];
  // The page's own SHORTCUTS list, read live (a top-level const of the page script).
  const shortcuts = JSON.parse(JSON.stringify(liveShortcuts("typeof SHORTCUTS === 'undefined' ? null : SHORTCUTS")));
  for (const s of scenario.steps || []) {
    if (s.resize !== undefined) {
      plot.clientWidth = s.resize;
      emitWin('resize', {});
    } else if (s.theme !== undefined) {
      theme = s.theme;
      emitWin('booley-theme-change', { detail: { theme } });
    } else if (s.advance !== undefined) {
      advanceClock(s.advance);
    } else if (s.failNext !== undefined) {
      failNext[s.failNext] = true;
    } else if (s.holdNext !== undefined) {
      holdNext[s.holdNext] = true;
    } else if (s.release !== undefined) {
      const fn = (held[s.release] || []).shift();
      if (fn) fn();
    } else if (s.wheel !== undefined) {
      canvas._emit('wheel', { clientX: s.wheel.x, deltaY: s.wheel.deltaY, preventDefault() {} });
    } else if (s.clickButton !== undefined) {
      const btn = byId(s.clickButton);
      if (btn && !btn.disabled) { btn.focus(); btn._emit('click', { preventDefault() {} }); emitDoc('click', { target: btn }); }
    } else if (s.clickRow !== undefined) {
      const { index, ...keys } = s.clickRow;
      lastMousePrevented = false;
      emitDoc('mousedown', { target: rowCell(index), ...keys, preventDefault() { lastMousePrevented = true; } });
      emitDoc('click', { target: rowCell(index), ...keys });
    } else if (s.contextRow !== undefined) {
      emitDoc('contextmenu', { target: rowCell(s.contextRow), clientX: 10, clientY: 10 });
    } else if (s.contextCanvas !== undefined) {
      emitDoc('contextmenu', { target: canvas, clientX: s.contextCanvas.x, clientY: s.contextCanvas.y });
    } else if (s.clickMenuItem !== undefined) {
      const item = (els['wave-marker-menu']?.children || []).find((b) => b.textContent === s.clickMenuItem);
      if (item) { item._emit('click', { preventDefault() {} }); emitDoc('click', { target: item }); }
    } else if (s.clickEmpty) {
      emitDoc('click', { target: mainEl });
    } else if (s.hover !== undefined) {
      canvas._emit('pointermove', { pointerId: 1, clientX: s.hover.x, clientY: s.hover.y });
    } else if (s.leave !== undefined) {
      canvas._emit('pointerleave', { pointerId: 1 });
    } else if (s.clickCanvas !== undefined) {
      const at = { clientX: s.clickCanvas.x, clientY: s.clickCanvas.y, shiftKey: Boolean(s.clickCanvas.shiftKey) };
      canvas._emit('pointerdown', { button: 0, pointerId: 1, ...at, preventDefault() {} });
      emitWin('pointerup', { button: 0, pointerId: 1, ...at });
      emitDoc('click', { target: canvas });
    } else if (s.drag !== undefined) {
      const d = s.drag, keys = { clientY: d.y ?? d.fromY, shiftKey: Boolean(d.shiftKey) };
      canvas._emit('pointerdown', { button: 0, pointerId: 1, clientX: d.fromX, ...keys, preventDefault() {} });
      for (const x of d.moves || [d.toX]) emitWin('pointermove', { pointerId: 1, clientX: x, ...keys });
      if (d.loseCapture) {
        canvas._emit('lostpointercapture', { pointerId: 1 });
      } else {
        const upX = d.releaseOutside ? d.toX + 200 : d.toX;
        emitWin('pointerup', { button: 0, pointerId: 1, clientX: upX, ...keys });
      }
      if (d.afterMoveX !== undefined) emitWin('pointermove', { pointerId: 1, clientX: d.afterMoveX });
    } else if (s.pointer !== undefined) {
      const { type, x, y, shiftKey, id } = s.pointer, evt = { button: 0, pointerId: id ?? 1, clientX: x, clientY: y, shiftKey: Boolean(shiftKey), preventDefault() {} };
      if (type !== 'up') canvas._emit(`pointer${type}`, evt); // a move reaches the canvas, then the window
      if (type !== 'down') emitWin(`pointer${type}`, evt);
    } else if (s.scroll !== undefined) {
      // [down, ...moves] in track px; `up: false` keeps the button held.
      const [down, ...moves] = s.scroll, evt = (x) => ({ button: 0, pointerId: 1, clientX: x, clientY: 0, preventDefault() {} });
      if (down !== null) els['wave-scroll']?._emit('pointerdown', evt(down));
      for (const x of moves) emitWin('pointermove', evt(x));
      if (s.up !== false) { emitWin('pointerup', evt(moves.at(-1) ?? down)); if (els['wave-scroll']) emitDoc('click', { target: els['wave-scroll'] }); }
    } else if (s.splitter !== undefined) {
      byId(s.splitter.id)._emit('pointerdown', { button: 0, pointerId: 1, clientX: 0, preventDefault() {} });
      for (const x of s.splitter.moves) emitWin('pointermove', { pointerId: 1, clientX: x });
      if (s.splitter.release !== false) emitWin('pointerup', { pointerId: 1, clientX: 0 });
    } else if (s.splitterUp !== undefined) {
      emitWin('pointerup', { pointerId: 1, clientX: 0 });
    } else if (s.clickIn !== undefined) {
      const inside = byId(s.clickIn)?.children[0];
      if (inside) emitDoc('click', { target: inside });
    } else if (s.rebind !== undefined) {
      liveShortcuts(`(() => { const e = SHORTCUTS.find((x) => x.keys && x.keys.includes(${JSON.stringify(s.rebind.from)})); e.keys = e.keys.map((k) => (k === ${JSON.stringify(s.rebind.from)} ? ${JSON.stringify(s.rebind.to)} : k)); })()`);
    } else if (s.unbindAll) {
      liveShortcuts('SHORTCUTS.forEach((e) => { if (e.keys) e.keys = []; })');
    } else if (s.key !== undefined) {
      lastKeyPrevented = false;
      emitWin('keydown', {
        key: s.key, shiftKey: Boolean(s.shiftKey), ctrlKey: false, metaKey: false, altKey: Boolean(s.altKey),
        target: { tagName: s.targetTag || 'BODY', isContentEditable: false }, preventDefault() { lastKeyPrevented = true; },
      });
    } else if (s.findType !== undefined) {
      if (els['wave-find-input']) els['wave-find-input'].value = s.findType;
    } else if (s.findKey !== undefined && els['wave-find']) {
      // The bar's own listener runs first; the key reaches the window handler only if the bar lets it bubble.
      let stopped = false;
      lastKeyPrevented = false;
      const evt = { key: s.findKey.key, shiftKey: Boolean(s.findKey.shiftKey), ctrlKey: false, metaKey: false, altKey: false,
        target: els['wave-find-input'], preventDefault() { lastKeyPrevented = true; }, stopPropagation() { stopped = true; } };
      els['wave-find']._emit('keydown', evt);
      if (!stopped) emitWin('keydown', evt);
    } else if (s.clickScope !== undefined) {
      const btn = treeBtns('wave-picker-scope').find((b) => b.dataset.scope === s.clickScope);
      if (btn && !btn.disabled) btn._emit('click', { preventDefault() {} });
    } else if (s.clickRetry !== undefined) {
      const btn = treeBtns('wave-picker-retry').find((b) => b.dataset.retryScope === s.clickRetry);
      if (btn && !btn.disabled) btn._emit('click', { preventDefault() {} });
    } else if (s.clickSignal !== undefined) {
      const btn = treeBtns('wave-picker-signal').find((b) => b.dataset.signal === s.clickSignal);
      if (btn && !btn.disabled) btn._emit('click', { preventDefault() {} });
    } else if (s.search !== undefined) {
      const inp = els['wave-picker-search'];
      if (inp) { inp.value = s.search; inp._emit('input', { target: inp }); }
    } else if (s.clickCopy) {
      const btn = els['wave-link-copy'];
      if (btn && !btn.disabled) btn._emit('click', { preventDefault() {} });
    } else if (s.clickTogglePicker !== undefined) {
      if (typeof s.clickTogglePicker === 'object' && s.clickTogglePicker && s.clickTogglePicker.nextWidth !== undefined) {
        plot.clientWidth = s.clickTogglePicker.nextWidth;
      }
      const btn = els['wave-picker-toggle'];
      if (btn && !btn.disabled) btn._emit('click', { preventDefault() {} });
    }
    await settle();
    views.push(snap());
  }
  dump({ fetches, views, shortcuts, ...views[views.length - 1], ops });
})();
