'use strict';
// node dashboard_page_probe.cjs <page.js> <scenario.json>
// Runs the page script (or the page's scripts joined) in a vm with stand-ins for the browser and prints what they did.
// `scenario.steps` then drives the page: {click: id}, {change|input: id, target: {...}},
// {key} (on the document), {key, on: id, altKey} (on an element, then the document unless it stops
// propagation; reported in `keys`), {wait: ms} (move `Date.now()` on), {pick: value} (a mouse choice
// in the Run form's entry picker), {poll: true}, {focus: dest, at} (a field in focus) and
// {release: path} (answer a route answer marked `held`); `views[0]` is
// the page after loading and `views[i + 1]` after step `i`.
const fs = require('fs');
const vm = require('vm');

const [jsPath, scenarioPath] = process.argv.slice(2);
const scenario = JSON.parse(fs.readFileSync(scenarioPath, 'utf8'));

function element(id) {
  const el = { id, html: '', textContent: '', hidden: false, disabled: false, open: false, value: '', writes: 0, listeners: [] };
  Object.defineProperty(el, 'innerHTML', {
    get() { return el.html; },
    set(value) { el.html = value; el.writes += 1; },
  });
  el.addEventListener = (type, fn, capture) => el.listeners.push({ type, fn, capture });
  el.querySelector = (selector) => {
    const dest = /\[data-dest="([^"]*)"\]/.exec(selector)[1];
    if (!el.html.includes(`data-dest="${dest}"`)) return null;
    return {
      focus: () => focused.push(`field:${dest}`),
      setSelectionRange: (start, end) => selections.push([dest, start, end]),
    };
  };
  return el;
}

const elements = {};
const focused = [];
const selections = [];
const clipboard = [];
const hiddenIds = new Set(scenario.hidden || []);
const documentListeners = [];
function byId(id) {
  if (!elements[id]) {
    const el = element(id);
    el.hidden = hiddenIds.has(id);
    el.attributes = {};
    el.setAttribute = (name, value) => { el.attributes[name] = value; };
    el.removeAttribute = (name) => { delete el.attributes[name]; };
    el.scrollIntoView = () => {};
    el.focus = () => focused.push(id);
    elements[id] = el;
  }
  return elements[id];
}
byId('live');
byId('results');
const store = {};
const blocked = scenario.storage === 'blocked';
const localStorage = {
  getItem(key) {
    if (blocked) throw new Error('storage blocked');
    return Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null;
  },
  setItem(key, value) {
    if (blocked) throw new Error('storage blocked');
    store[key] = String(value);
  },
};

const keys = [];
let clockOffset = 0;
class ProbeDate extends Date {
  static now() { return Date.now() + clockOffset; }
}

const fetches = [];
const held = {};
const delays = [];
const timers = [];
let nextTimerId = 1;
let next = 0;
function replyWith(response) {
  if (response.reject !== undefined) {
    return Promise.reject(new Error(response.reject));
  }
  return Promise.resolve({
    ok: response.status < 400,
    status: response.status,
    json: () => (response.text !== undefined
      ? Promise.reject(new SyntaxError('not JSON'))
      : Promise.resolve(response.body)),
  });
}

function runNextTimer() {
  while (timers.length) {
    const entry = timers.shift();
    if (!entry.cancelled) {
      entry.fn();
      return;
    }
  }
}

const routes = scenario.routes || {};
function fetchStandIn(url, options) {
  const { cache, method, body } = options || {};
  fetches.push({ url, cache, method, body: body && JSON.parse(body) });
  const path = url.split('?')[0];
  const response = path === '/api/snapshot'
    ? scenario.responses[next++]
    : ((routes[path] || []).shift() || { status: 404, text: 'Not Found' });
  if (!response.held) return replyWith(response);
  return new Promise((resolve) => {
    (held[path] = held[path] || []).push(() => resolve(replyWith(response)));
  });
}

const context = {
  document: {
    getElementById: byId,
    activeElement: null,
    addEventListener: (type, fn) => documentListeners.push({ type, fn }),
  },
  navigator: { clipboard: { writeText: (text) => {
    if (scenario.copyFails) return Promise.reject(new Error('denied'));
    clipboard.push(text);
    return Promise.resolve();
  } } },
  location: { origin: 'http://127.0.0.1:8090', search: scenario.search },
  localStorage,
  URL,
  URLSearchParams,
  fetch: fetchStandIn,
  setTimeout: (fn, ms) => {
    const id = nextTimerId++;
    delays.push(ms);
    timers.push({ id, fn, cancelled: false });
    return id;
  },
  clearTimeout: (id) => {
    const entry = timers.find((t) => t.id === id);
    if (entry) entry.cancelled = true;
  },
  Date: ProbeDate,
  String,
  Math,
  Boolean,
  isNaN,
};

async function settle() {
  for (let i = 0; i < 50; i += 1) await new Promise((r) => setImmediate(r));
}

function fire(listeners, type, event) {
  listeners.filter((l) => l.type === type).forEach((l) => l.fn(event));
}

function view() {
  const seen = {};
  for (const [id, el] of Object.entries(elements)) {
    seen[id] = {
      html: el.html,
      text: el.textContent,
      hidden: el.hidden,
      disabled: el.disabled,
      open: el.open,
      value: el.value,
      writes: el.writes,
      attributes: { ...el.attributes },
    };
  }
  if (elements['results-section'] && seen.results) {
    seen.results.html = renderResultsHtml();
  }
  return seen;
}

function renderResultsHtml() {
  const section = elements['results-section'];
  if (!section) return elements.results.html;
  if (section.hidden) return '';
  const summary = elements['results-summary'] ? elements['results-summary'].html : '';
  const list = elements['results-list'] ? elements['results-list'].html : '';
  const footer = elements['results-footer'] && !elements['results-footer'].hidden
    ? elements['results-footer'].html : '';
  return '<details id="results-section"' + (section.open ? ' open' : '') + '>' +
    '<summary class="results-summary">' + summary + '</summary>' + list + footer + '</details>';
}

function pressKey({ key, on, altKey }) {
  const el = byId(on);
  const record = { key, prevented: false, stopped: false };
  const event = {
    key,
    altKey: Boolean(altKey),
    target: el,
    preventDefault: () => { record.prevented = true; },
    stopPropagation: () => { record.stopped = true; },
  };
  keys.push(record);
  fire(el.listeners, 'keydown', event);
  if (!record.stopped) fire(documentListeners, 'keydown', event);
}

// What a mouse user does: open the picker, then click the option.
async function pick(value) {
  const control = byId('run-entry');
  fire(control.listeners, 'click', { type: 'click', target: control });
  await settle();
  const list = byId('run-entry-list');
  if (list.hidden || !list.html.includes(`data-value="${value}"`)) {
    throw new Error(`the entry picker does not offer ${value}`);
  }
  const option = { dataset: { value } };
  const target = { closest: (selector) => (selector === '[role="option"]' ? option : null) };
  fire(list.listeners, 'click', { type: 'click', target });
}

async function step(one) {
  const [kind] = Object.keys(one);
  if (kind === 'poll') runNextTimer();
  else if (kind === 'release') {
    const list = held[one.release] || [];
    held[one.release] = [];
    list.forEach((release) => release());
  } else if (kind === 'focus') context.document.activeElement = { dataset: { dest: one.focus }, selectionStart: one.at };
  else if (kind === 'focus_id') {
    const el = byId(one.focus_id);
    context.document.activeElement = el;
    fire(el.listeners, 'focus', { type: 'focus', target: el });
  } else if (kind === 'blur') {
    const el = byId(one.blur);
    if (context.document.activeElement === el) context.document.activeElement = null;
    fire(el.listeners, 'blur', { type: 'blur', target: el });
  } else if (kind === 'toggle') {
    const el = byId(one.toggle);
    if (one.target) {
      fire(el.listeners, 'toggle', { type: 'toggle', target: one.target });
    } else {
      el.open = Boolean(one.open);
      fire(el.listeners, 'toggle', { type: 'toggle', target: el });
    }
  } else if (kind === 'key' && one.on) pressKey(one);
  else if (kind === 'key') fire(documentListeners, 'keydown', { key: one.key });
  else if (kind === 'wait') clockOffset += one.wait;
  else if (kind === 'pick') await pick(one.pick);
  else {
    const el = byId(one[kind]);
    if ((kind === 'input' || kind === 'change') && !one.target && one.value !== undefined) {
      el.value = String(one.value);
    }
    const target = one.target || el;
    if ((kind === 'input' || kind === 'change') && one.target && one.target.value !== undefined && !one.target.dataset) {
      el.value = String(one.target.value);
    }
    fire(el.listeners, kind, { type: kind, target });
  }
  await settle();
}

(async () => {
  vm.runInNewContext(fs.readFileSync(jsPath, 'utf8'), context);
  const views = [];
  const renders = [];
  await settle();
  if (scenario.steps) views.push(view());
  for (const one of scenario.steps || []) {
    await step(one);
    views.push(view());
  }
  for (let i = 0; !scenario.steps && i < scenario.responses.length; i += 1) {
    await settle();
    const headerHtml = (elements['worktree-header'] ? elements['worktree-header'].html : '') +
      (elements['worktree-status'] ? elements['worktree-status'].html : '') +
      (elements['worktree-stats'] ? elements['worktree-stats'].html : '');
    renders.push(headerHtml + elements.live.html + renderResultsHtml());
    if (scenario.toggle_after === i) {
      const section = elements['results-section'];
      if (section && section.listeners.some((l) => l.type === 'toggle')) {
        section.open = true;
        fire(section.listeners, 'toggle', { type: 'toggle', target: section });
      } else {
        const details = { id: 'results-section', open: true };
        fire(elements.results.listeners, 'toggle', { type: 'toggle', target: details });
      }
    }
    if (i + 1 < scenario.responses.length) runNextTimer();
  }
  process.stdout.write(JSON.stringify({
    fetches,
    delays,
    renders,
    views,
    focused,
    keys,
    selections,
    clipboard,
    writes: {
      live: elements.live.writes,
      results: elements['results-list'] ? elements['results-list'].writes : elements.results.writes,
    },
    storage: store,
  }));
})();
