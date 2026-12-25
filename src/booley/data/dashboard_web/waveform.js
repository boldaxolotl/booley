'use strict';

const VIEW_PATH = '/waveform';
const INLINE_ONLY_PARAMS = new Set(['trace', 'row', 'group', 'ticks', 'marker', 'bracket', 'cursor']);
const ALLOWED_PARAMS = new Set(['worktree', 'record', ...INLINE_ONLY_PARAMS]);
const RECORD_ID_RE = /^[0-9a-f]{32}$/;
const RADIXES = new Set(['h', 'd', 'b']), COLORS = new Set(['red', 'blue', 'green']);
const TICKS_RE = /^(0|[1-9][0-9]*):(0|[1-9][0-9]*)$/, TICK_RE = /^(0|[1-9][0-9]*)$/, NEG_RE = /^-[1-9][0-9]*$/;
const U64_KEYS = new Set(['start', 'end', 'tick', 'count', 'end_tick']), U64_MAX = 18446744073709551615n;
const AXIS_HEIGHT = 28, MARKER_HEIGHT = 20, GROUP_HEIGHT = 24, ROW_HEIGHT = 32, PAD_Y = 6, DRAG_THRESHOLD_PX = 4, CURSOR_GRAB_PX = 6;
const MAX_VIEW_ROWS = 256, MAX_INLINE_QUERY_LEN = 2000;
// Continuous wheel and drag events arrive well under this apart: one link request after they stop.
const LINK_REFRESH_DELAY_MS = 300;
const LAST_ROW_REASON = 'At least one signal row must remain in the view.';
// Column minimums in px; the plot's minimum also bounds the content-sized names column. NAMES_AUTO_MIN, PLOT_MIN and VALUES_DEFAULT must equal the grid fallbacks in waveform.css, and SCROLL_TICK_WIDTH the width of .wave-scroll-tick.
const NAMES_MIN = 80, VALUES_MIN = 48, PLOT_MIN = 160, NAMES_AUTO_MIN = 160, VALUES_DEFAULT = 128;
const COLUMNS_KEY = 'booley-waveform-columns';
const SCROLL_THUMB_MIN = 24, SCROLL_TICK_WIDTH = 2;
const MONO_FONT = '11px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace', AXIS_LABEL_GAP = 8;

function singleParam(pairs, key) {
  const values = pairs.filter(([k]) => k === key).map(([, v]) => v);
  if (values.length !== 1) throw new Error(`${key}: must appear exactly once`);
  if (!values[0]) throw new Error(`${key}: must not be empty`);
  return values[0];
}
const optParam = (pairs, key) => { const vs = pairs.filter(([k]) => k === key).map(([, v]) => v); if (vs.length > 1) throw new Error(`${key}: must appear at most once`); return vs[0] ?? null; };

// Fit the names and Value widths (px) into the view, leaving the plot its minimum. `keep` names the
// column that must not change (the other one yields first); with none, names yield before values.
function fitColumns(widths, viewWidth, keep = null) {
  const mins = { names: NAMES_MIN, values: VALUES_MIN };
  const out = { names: Math.max(NAMES_MIN, widths.names), values: Math.max(VALUES_MIN, widths.values) };
  let excess = out.names + out.values - Math.max(0, viewWidth - PLOT_MIN);
  for (const col of ['names', 'values']) {
    if (col === keep || excess <= 0) continue;
    const cut = Math.min(excess, out[col] - mins[col]);
    out[col] -= cut; excess -= cut;
  }
  return { names: Math.round(out.names), values: Math.round(out.values) };
}
// Stored widths: a throwing or malformed store gives no preference, so the defaults apply.
function readColumns() {
  try {
    const raw = JSON.parse(window.localStorage.getItem(COLUMNS_KEY) || '{}'), prefs = {};
    for (const col of ['names', 'values']) if (Number.isFinite(raw?.[col]) && raw[col] > 0) prefs[col] = raw[col];
    return prefs;
  } catch (_err) { return {}; }
}
function writeColumns(prefs) {
  try { window.localStorage.setItem(COLUMNS_KEY, JSON.stringify(prefs)); } catch (_err) { /* storage blocked: keep the widths for this page only */ }
}

function parseRow(value, recover, notices) {
  const split = value.lastIndexOf('%');
  if (split === -1) throw new Error('row: must be NAME%RADIX[@COLOR]');
  const [name, suffix] = [value.slice(0, split), value.slice(split + 1)];
  if (!name) throw new Error('row: the signal name must not be empty');
  const at = suffix.indexOf('@');
  let radix = at === -1 ? suffix : suffix.slice(0, at), color = at === -1 ? null : suffix.slice(at + 1);
  if (!RADIXES.has(radix)) { if (!recover) throw new Error('row: the radix must be one of h, d, b'); notices.push(`Row "${name}": unsupported radix "${radix}" (valid: h, d, b); using h.`); radix = 'h'; }
  if (color !== null && !COLORS.has(color)) { if (!recover) throw new Error('row: the color must be one of red, blue, green'); notices.push(`Row "${name}": unknown color "${color}" (valid: red, blue, green); using default color.`); color = null; }
  return { name, radix, color };
}
function parseTicks(value, label = 'ticks') {
  const m = TICKS_RE.exec(value);
  if (!m) throw new Error(`${label}: must be START:END in whole ticks`);
  if (m[1].length > 4300 || m[2].length > 4300) throw new Error(`${label}: too many digits`);
  const [start, end] = [BigInt(m[1]), BigInt(m[2])];
  if (!(start >= 0n && start < end)) throw new Error(`${label}: must be START:END with 0 <= START < END`);
  return [m[1], m[2]];
}
const parseTick = (v, l) => { if (!TICK_RE.test(v)) throw new Error(`${l}: must be a whole tick >= 0`); if (v.length > 4300) throw new Error(`${l}: too many digits`); return v; };
function parseUrl(url, recover) {
  const noHash = url.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/?#]*/, '').split('#', 1)[0];
  const qIdx = noHash.indexOf('?');
  if ((qIdx === -1 ? noHash : noHash.slice(0, qIdx)) !== VIEW_PATH) throw new Error(`path: must be ${VIEW_PATH}`);
  const pairs = Array.from(new URLSearchParams(qIdx === -1 ? '' : noHash.slice(qIdx + 1)).entries());
  const unknown = [...new Set(pairs.map(([k]) => k).filter((k) => !ALLOWED_PARAMS.has(k)))].sort();
  if (unknown.length > 0) throw new Error(`${unknown[0]}: not a view URL parameter`);
  if (pairs.some(([k]) => k === 'record')) {
    if (pairs.some(([k]) => INLINE_ONLY_PARAMS.has(k))) throw new Error('record: cannot be combined with inline selection parameters');
    const [worktree, record] = [singleParam(pairs, 'worktree'), singleParam(pairs, 'record')];
    if (!RECORD_ID_RE.test(record)) throw new Error('record: must be 32 lowercase hexadecimal characters');
    return { recordRef: { worktree, record }, notices: [] };
  }
  const [worktree, trace] = [singleParam(pairs, 'worktree'), singleParam(pairs, 'trace')];
  const [start, end] = parseTicks(singleParam(pairs, 'ticks'));
  const notices = [], rows = [], groups = [], markers = [];
  let g = null;
  const closeG = () => { if (g) { if (!g.rows.length) throw new Error('group: must contain at least one row'); groups.push(g); } };
  for (const [k, v] of pairs) {
    if (k === 'group') { closeG(); if (!v) throw new Error('group: the group name must not be empty'); g = { name: v, rows: [] }; }
    else if (k === 'row') (g ? g.rows : rows).push(parseRow(v, recover, notices));
    else if (k === 'marker') {
      const s = v.lastIndexOf(':'); if (s === -1) throw new Error('marker: must be NAME:TICK');
      const [name, raw] = [v.slice(0, s), v.slice(s + 1)]; if (!name) throw new Error('marker: the marker name must not be empty');
      if (recover && NEG_RE.test(raw)) notices.push(`Marker "${name}" at tick ${raw} is outside the trace.`);
      else markers.push({ name, tick: parseTick(raw, 'marker') });
    }
  }
  closeG();
  if (!rows.length && !groups.length) throw new Error('row: at least one row is required');
  const rawB = optParam(pairs, 'bracket'), rawC = optParam(pairs, 'cursor');
  const bracket = rawB === null ? null : (([s, e]) => ({ start: s, end: e }))(parseTicks(rawB, 'bracket'));
  const cursor = rawC === null ? null : (recover && NEG_RE.test(rawC) ? (notices.push(`Cursor at tick ${rawC} is outside the trace.`), null) : parseTick(rawC, 'cursor'));
  return { selection: { worktree, trace, rows, groups, start, end, markers, bracket, cursor }, notices };
}
const parseViewUrl = (url) => { const r = parseUrl(url, false); return r.recordRef || r.selection; };
const parsePageUrl = (url) => parseUrl(url, true);
const allRows = (sel) => [...(sel.rows || []), ...(sel.groups || []).flatMap((g) => g.rows)];
const buildRecordRequest = (worktree, recordId) => `/api/waveform/record?${new URLSearchParams({ worktree, record: recordId })}`;

function buildRequests(selection, columns, viewId, range, recordId = null) {
  const r = range || { start: selection.start, end: selection.end };
  const info = recordId
    ? new URLSearchParams({ worktree: selection.worktree, record: recordId })
    : new URLSearchParams({ worktree: selection.worktree, trace: selection.trace });
  const win = recordId
    ? new URLSearchParams({ worktree: selection.worktree, record: recordId, view: viewId })
    : new URLSearchParams({ worktree: selection.worktree, trace: selection.trace, view: viewId });
  if (!recordId) {
    const flat = allRows(selection);
    flat.forEach((row) => info.append('row', row.name));
    flat.forEach((row) => win.append('row', `${row.name}%${row.radix}`));
  }
  win.append('ticks', `${r.start}:${r.end}`);
  win.append('columns', String(Math.max(1, Math.floor(columns))));
  return { infoUrl: `/api/waveform/info?${info}`, windowUrl: `/api/waveform/window?${win}` };
}
const buildCursorRequest = (sel, tick, viewId, recordId = null) => {
  const c = BigInt(tick), [s, e] = c === U64_MAX ? [c - 1n, c] : [c, c + 1n];
  return buildRequests({ ...sel, start: s.toString(), end: e.toString() }, 1, viewId, null, recordId).windowUrl;
};

function buildPointRequest(selection, tick, viewId, recordId = null) {
  const pt = recordId
    ? new URLSearchParams({ worktree: selection.worktree, record: recordId, view: viewId })
    : new URLSearchParams({ worktree: selection.worktree, trace: selection.trace, view: viewId });
  if (!recordId) allRows(selection).forEach((row) => pt.append('row', `${row.name}%${row.radix}`));
  pt.append('tick', BigInt(tick).toString());
  return `/api/waveform/point?${pt}`;
}
function buildJumpRequest(selection, row, tick, direction, viewId, match = 'change') {
  const jump = new URLSearchParams({ worktree: selection.worktree, trace: selection.trace, view: viewId });
  jump.append('row', `${row.name}%${row.radix}`);
  jump.append('tick', BigInt(tick).toString());
  jump.append('direction', direction);
  jump.append('match', match);
  return `/api/waveform/jump?${jump}`;
}
function buildScopeRequest(worktree, trace, scopePath = null) {
  const p = new URLSearchParams({ worktree, trace });
  if (scopePath) p.set('scope', scopePath);
  return `/api/waveform/scope?${p}`;
}
const buildLinkRequest = (worktree) => `/api/waveform/link?${new URLSearchParams({ worktree })}`;
function selectionPayload(sel, range = null, cursorOverride = undefined) {
  const r = range || { start: sel.start, end: sel.end }, mapRow = (row) => ({ name: row.name, radix: row.radix, color: row.color ?? null });
  const rawCursor = cursorOverride !== undefined ? cursorOverride : sel.cursor;
  return {
    worktree: sel.worktree, trace: sel.trace, rows: (sel.rows || []).map(mapRow),
    groups: (sel.groups || []).map((g) => ({ name: g.name, rows: g.rows.map(mapRow) })),
    start: String(r.start), end: String(r.end),
    markers: (sel.markers || []).map((m) => ({ name: m.name, tick: String(m.tick) })),
    bracket: sel.bracket ? { start: String(sel.bracket.start), end: String(sel.bracket.end) } : null,
    cursor: rawCursor != null ? String(rawCursor) : null,
  };
}
function toggleSignalInSelection(sel, signalName) {
  const flat = allRows(sel);
  if (flat.some((r) => r.name === signalName)) {
    const nextRows = (sel.rows || []).filter((r) => r.name !== signalName);
    const nextGroups = (sel.groups || []).map((g) => ({ ...g, rows: g.rows.filter((r) => r.name !== signalName) })).filter((g) => g.rows.length > 0);
    if (!nextRows.length && !nextGroups.length) return { ok: false, reason: LAST_ROW_REASON };
    return { ok: true, action: 'removed', selection: { ...sel, rows: nextRows, groups: nextGroups } };
  }
  if (flat.length >= MAX_VIEW_ROWS) return { ok: false, reason: `Cannot add more than ${MAX_VIEW_ROWS} signal rows to a view.` };
  return { ok: true, action: 'added', selection: { ...sel, rows: [...(sel.rows || []), { name: signalName, radix: 'h', color: null }] } };
}
// `picked` holds flat row indexes: one signal may fill two rows with different radixes.
function removeRowsFromSelection(sel, picked) {
  const flat = allRows(sel), drop = new Set(picked);
  let reason = '';
  if (drop.size >= flat.length) {
    if (flat.length === 1) return { ok: false, reason: LAST_ROW_REASON };
    const keep = Math.min(...drop);
    drop.delete(keep);
    reason = `Kept "${flat[keep].name}": at least one signal row must remain in the view.`;
  }
  let i = 0;
  const stays = () => !drop.has(i++);
  const rows = (sel.rows || []).filter(stays);
  const groups = (sel.groups || []).map((g) => ({ ...g, rows: g.rows.filter(stays) })).filter((g) => g.rows.length > 0);
  return { ok: true, reason, selection: { ...sel, rows, groups } };
}
// Sets `field` (radix or color) on the rows at the flat indexes in `picked`; order and groups stay.
function setRowsField(sel, picked, field, value) {
  let i = 0;
  const set = (r) => (picked.has(i++) ? { ...r, [field]: value } : r);
  return { ...sel, rows: (sel.rows || []).map(set), groups: (sel.groups || []).map((g) => ({ ...g, rows: g.rows.map(set) })) };
}
const ROW_CHOICES = [
  ['radix', [['h', 'Hex'], ['d', 'Decimal'], ['b', 'Binary']]],
  ['color', [[null, 'Default'], ['red', 'Red'], ['blue', 'Blue'], ['green', 'Green']]],
];
// Moves each picked row one line up (dir -1) or down (+1) in the view's lines: top-level rows, then each
// group's name line and rows. A row that swaps with a name line crosses that group's edge. Returns null at an edge.
function moveRowsInSelection(sel, picked, dir) {
  const lines = [];
  let flat = 0;
  for (const row of sel.rows || []) lines.push({ row, moved: picked.has(flat++) });
  for (const g of sel.groups || []) {
    lines.push({ group: g });
    for (const row of g.rows) lines.push({ row, moved: picked.has(flat++) });
  }
  const order = lines.flatMap((l, i) => (l.moved ? [i] : []));
  if (dir > 0) order.reverse();
  for (const i of order) {
    if (i + dir < 0 || i + dir >= lines.length) return null;
    [lines[i], lines[i + dir]] = [lines[i + dir], lines[i]];
  }
  const rows = [], groups = [], moved = new Set();
  let into = rows, n = 0;
  for (const l of lines) {
    if (l.group) { groups.push({ ...l.group, rows: (into = []) }); continue; }
    into.push(l.row);
    if (l.moved) moved.add(n);
    n += 1;
  }
  return { selection: { ...sel, rows, groups: groups.filter((g) => g.rows.length > 0) }, picked: moved };
}
const signalDisplayName = (signalName, scopePath) => (scopePath && signalName.startsWith(`${scopePath}.`) ? signalName.slice(scopePath.length + 1) : signalName);
function filterLoadedScopes(scopeCache, query) {
  const q = String(query || '').trim().toLowerCase();
  if (!q) return [];
  const visited = new Set(), seen = new Set(), out = [];
  const walk = (scopePath) => {
    if (visited.has(scopePath)) return;
    visited.add(scopePath);
    const listing = scopeCache instanceof Map ? scopeCache.get(scopePath) : scopeCache?.[scopePath];
    if (!listing) return;
    for (const sig of listing.signals || []) if (!seen.has(sig.name) && sig.name.toLowerCase().includes(q)) { seen.add(sig.name); out.push({ name: sig.name, width: sig.width }); }
    for (const child of listing.scopes || []) walk(child.path);
  };
  walk('');
  return out;
}
const traceBound = (traceEnd) => { const end = BigInt(traceEnd); return end > 1n ? end : 1n; };
const fitWindow = (traceEnd) => ({ start: 0n, end: traceBound(traceEnd) });
function zoomWindow(start, end, traceEnd, anchorRatio, factor) {
  const [s, e, maxEnd] = [BigInt(start), BigInt(end), traceBound(traceEnd)];
  const span = e > s ? e - s : 1n, SCALE = 1000000000n;
  const anchorNum = BigInt(Math.round(Math.min(1, Math.max(0, Number(anchorRatio) || 0)) * Number(SCALE)));
  const anchorTick = s + (span * anchorNum + SCALE / 2n) / SCALE;
  const factorNum = BigInt(Math.max(1, Math.round((Number(factor) || 1) * Number(SCALE))));
  let nextSpan = (span * factorNum + SCALE / 2n) / SCALE;
  if (factor < 1 && nextSpan >= span && span > 1n) nextSpan = span - 1n;
  if (factor > 1 && nextSpan <= span && span < maxEnd) nextSpan = span + 1n;
  nextSpan = nextSpan < 1n ? 1n : (nextSpan > maxEnd ? maxEnd : nextSpan);
  let nextStart = anchorTick - (nextSpan * anchorNum + SCALE / 2n) / SCALE;
  nextStart = nextStart < 0n ? 0n : (nextStart + nextSpan > maxEnd ? maxEnd - nextSpan : nextStart);
  return { start: nextStart, end: nextStart + nextSpan };
}
function panWindow(start, end, traceEnd, deltaTicks) {
  const [s, e, maxEnd, delta] = [BigInt(start), BigInt(end), traceBound(traceEnd), BigInt(deltaTicks)];
  const span = e > s ? e - s : 1n;
  if (span >= maxEnd) return { start: 0n, end: maxEnd };
  let nextStart = s + delta;
  nextStart = nextStart < 0n ? 0n : (nextStart > maxEnd - span ? maxEnd - span : nextStart);
  return { start: nextStart, end: nextStart + span };
}
// The dragged interval as a time window: in either drag direction, inside the trace, at least one tick.
function intervalWindow(a, b, traceEnd) {
  const maxEnd = traceBound(traceEnd), clamp = (t) => (t > maxEnd ? maxEnd : t);
  let [s, e] = [clamp(BigInt(a)), clamp(BigInt(b))];
  if (s > e) [s, e] = [e, s];
  if (e === s) { if (e < maxEnd) e += 1n; else s -= 1n; }
  return { start: s, end: e };
}
function xToTick(x, start, end, width) {
  const [s, e, w] = [BigInt(start), BigInt(end), Math.max(1, Number(width) || 1)];
  const denom = BigInt(Math.max(1, Math.round(w * 1024)));
  const numer = BigInt(Math.round(Math.min(w, Math.max(0, Number(x) || 0)) * 1024));
  return s + ((e - s) * numer + denom / 2n) / denom;
}
function dragDeltaTicks(dx, start, end, width) {
  const [s, e] = [BigInt(start), BigInt(end)];
  return (-BigInt(Math.round((Number(dx) || 0) * 1024)) * (e - s)) / BigInt(Math.max(1, Math.round((Number(width) || 1) * 1024)));
}

const LONG_INT_RE = /:\s*\d{16}/;
const NON_NEG_INT_STR_RE = /^\d+$/;
const toBigIntIfU64 = (v) => (
  typeof v === 'number' ? (Number.isInteger(v) && v >= 0 ? BigInt(v) : v)
    : (typeof v === 'string' && NON_NEG_INT_STR_RE.test(v) ? BigInt(v) : v)
);
function convertU64Fields(obj) {
  if (!obj || typeof obj !== 'object') return obj;
  if (Array.isArray(obj)) {
    for (let i = 0; i < obj.length; i += 1) convertU64Fields(obj[i]);
    return obj;
  }
  // Fast path for /api/waveform/window payloads: skip Object.keys allocation across tens of thousands of changes.
  if (obj.rows !== undefined && obj.start !== undefined && obj.end !== undefined && obj.columns !== undefined) {
    obj.start = toBigIntIfU64(obj.start);
    obj.end = toBigIntIfU64(obj.end);
    const rows = obj.rows;
    if (Array.isArray(rows)) {
      for (let i = 0; i < rows.length; i += 1) {
        const changes = rows[i]?.changes;
        if (!Array.isArray(changes)) continue;
        for (let j = 0; j < changes.length; j += 1) {
          const ch = changes[j];
          if (ch) { ch.tick = toBigIntIfU64(ch.tick); ch.count = toBigIntIfU64(ch.count); }
        }
      }
    }
    return obj;
  }
  for (const key of Object.keys(obj)) {
    const val = obj[key];
    if (U64_KEYS.has(key)) obj[key] = toBigIntIfU64(val);
    else if (val && typeof val === 'object') convertU64Fields(val);
  }
  return obj;
}
function parseWindowJson(text) {
  if (!LONG_INT_RE.test(text)) return convertU64Fields(JSON.parse(text));
  const quoted = text.replace(/"(?:\\.|[^"\\])*"(?:\s*:\s*(\d{16,})(?![.eE]))?/g, (m, digits) => (
    digits !== undefined && U64_KEYS.has(m.slice(1, m.indexOf('"', 1)))
      ? `${m.slice(0, m.indexOf(':') + 1)}"${digits}"` : m
  ));
  return convertU64Fields(JSON.parse(quoted));
}

function tickToX(tick, start, end, width) {
  return Number(((tick - start) * BigInt(Math.max(1, Math.round(width * 1024)))) / (end - start)) / 1024;
}
// The scroll bar's thumb, in px on a track `width` wide that stands for the whole trace. The window's start maps
// onto the track the thumb leaves free, so a thumb held at its minimum width still touches both ends.
function scrollThumb(start, end, traceEnd, width) {
  const total = traceBound(traceEnd), span = end - start, free = total - span;
  // A link may ask for a window past the trace's end.
  if (free <= 0n) return { left: 0, width };
  const size = Math.max(SCROLL_THUMB_MIN, tickToX(span, 0n, total, width));
  return { left: Math.min(width - size, tickToX(start, 0n, free, width - size)), width: size };
}
function niceStep(span, maxTicks) {
  const rough = (span + BigInt(maxTicks) - 1n) / BigInt(maxTicks);
  const pow = 10n ** BigInt(rough.toString().length - 1);
  for (const mult of [1n, 2n, 5n, 10n]) { if (mult * pow >= rough) return mult * pow; }
  return 10n * pow;
}
function parseTimeUnit(timeUnit) {
  const match = typeof timeUnit === 'string' && /^([1-9][0-9]*)([a-zA-Z]+)$/.exec(timeUnit.trim());
  return match ? [BigInt(match[1]), match[2]] : [1n, 't'];
}
// Powers of ten in femtoseconds: trace units, and the display units picked from the visible span.
const UNIT_EXP = { s: 15, ms: 12, us: 9, ns: 6, ps: 3, fs: 0 };
const DISPLAY_UNITS = [['s', 15], ['ms', 12], ['µs', 9], ['ns', 6], ['ps', 3]];
function timeScale(timeUnit, span) {
  const [factor, unit] = parseTimeUnit(timeUnit), exact = (t) => `${t * factor}${unit}`;
  if (!Object.hasOwn(UNIT_EXP, unit)) return { format: exact, exact, decimals: () => 0, readout: 0 };
  const tickFs = factor * 10n ** BigInt(UNIT_EXP[unit]);
  const [name, exp] = DISPLAY_UNITS.find(([, e]) => span * tickFs >= 10n ** BigInt(e)) || DISPLAY_UNITS.at(-1);
  const unitFs = 10n ** BigInt(exp);
  // Decimals that show `ticks` exactly in the display unit (at most `exp`, since unitFs = 10^exp).
  const decimals = (ticks) => { let d = 0; while ((ticks * tickFs * 10n ** BigInt(d)) % unitFs !== 0n) d += 1; return d; };
  const format = (t, d) => {
    const s = ((t * tickFs * 10n ** BigInt(d) + unitFs / 2n) / unitFs).toString().padStart(d + 1, '0');
    return `${d ? `${s.slice(0, -d)}.${s.slice(-d)}` : s} ${name}`;
  };
  return { format, exact, decimals, readout: Math.min(3, decimals(1n)) };
}
function buildTimeAxis(start, end, scale, width, measure) {
  // Labels only grow with the tick, so the end tick's label is the widest. A first pass without
  // decimals finds the finest step; its decimals bound every coarser step's.
  const ticksFor = (d) => Math.max(2, Math.floor(width / (measure(scale.format(end, d)) + AXIS_LABEL_GAP)));
  const maxTicks = ticksFor(scale.decimals(niceStep(end - start, ticksFor(0))));
  const step = niceStep(end - start, maxTicks);
  const first = start % step === 0n ? start : start + (step - (start % step));
  const ticks = [];
  for (let t = first, i = 0; t <= end && i <= maxTicks + 1; t += step, i += 1) ticks.push(t);
  // With no round tick in the window, the window's end ticks get the readout's precision.
  const digits = ticks.length === 0 ? scale.readout : scale.decimals(step), label = (t) => scale.format(t, digits);
  if (ticks.length === 0) ticks.push(start, end);
  let shownRight = -Infinity;
  return ticks.map((t, i) => {
    const text = label(t), x = tickToX(t, start, end, width), w = measure(text);
    const left = Math.max(2, Math.min(width - 2 - w, x - w / 2));
    const show = i === 0 || left >= shownRight + AXIS_LABEL_GAP;
    if (show) shownRight = left + w;
    return { tick: t.toString(), x, label: text, labelX: show ? left : null };
  });
}

const bitState = (b) => (b == null ? 'known' : (/x/i.test(b) ? 'x' : (/z/i.test(b) ? 'z' : 'known')));
function makeSegment(isBit, x0, x1, val) {
  const b = val.bits, state = bitState(b);
  if (!isBit) return { kind: 'bus', x0, x1, state, value: val.value };
  const raw = (b || 'x').toLowerCase();
  const level = raw === '0' || raw === '1' || raw === 'x' || raw === 'z' ? raw : state;
  return { kind: 'bit', x0, x1, level, state, value: val.value };
}

function valueAtTick(row, cTick, start, end, cols, cWin, idx) {
  const cr = cWin?.rows?.[idx];
  if (cr) { const v = BigInt(cWin.start) === cTick ? cr.initial : (cr.changes?.at(-1) || cr.initial); return { value: v.value, state: bitState(v.bits), exact: true }; }
  let cur = row.initial;
  const span = end - start, colsB = BigInt(cols), cCol = cTick > start ? ((cTick - start - 1n) * colsB) / span : -1n;
  for (const ch of row.changes || []) {
    const t = BigInt(ch.tick);
    if (t <= cTick) { cur = ch; continue; }
    if (cTick > start && BigInt(ch.count) > 1n && ((t - start - 1n) * colsB) / span === cCol) return { value: null, state: null, exact: false };
    break;
  }
  return { value: cur.value, state: bitState(cur.bits), exact: true };
}

function buildRowDrawing(row, start, end, columns, width) {
  const isBit = row.width === 1 && row.initial && row.initial.bits !== null;
  const [colsBig, span, segments] = [BigInt(columns), end - start, []];
  let cursorX = 0, current = row.initial;
  for (const ch of row.changes || []) {
    const [tick, count] = [BigInt(ch.tick), BigInt(ch.count)];
    if (count > 1n) {
      const col = Number(((tick - start - 1n) * colsBig) / span);
      let [tLeft, tRight] = [(col * width) / columns, ((col + 1) * width) / columns];
      if (colsBig >= span) {
        const gW = Math.max(1, width / columns);
        tLeft = Math.max(cursorX, Math.min(tickToX(tick, start, end, width), width - gW));
        tRight = Math.min(width, tLeft + gW);
      }
      if (tLeft > cursorX) segments.push(makeSegment(isBit, cursorX, tLeft, current));
      segments.push({ kind: 'transition', x0: Math.max(cursorX, tLeft), x1: tRight, count: Number(count), column: col });
      cursorX = tRight;
    } else {
      const x = tickToX(tick, start, end, width);
      if (x > cursorX) segments.push(makeSegment(isBit, cursorX, x, current));
      cursorX = x;
    }
    current = ch;
  }
  if (cursorX < width) segments.push(makeSegment(isBit, cursorX, width, current));
  return { name: row.name, width: row.width, segments };
}

// One flag per tick, laid out as it is drawn. Each name owns its text plus half of each adjoining ", ".
function buildFlags(markers, width, measure) {
  const byTick = new Map();
  for (const m of markers) (byTick.get(m.tick) || byTick.set(m.tick, []).get(m.tick)).push(m);
  return [...byTick.values()].map((group) => {
    const label = group.map((m) => m.name).join(', '), textW = measure(label), boxW = Math.min(width - 4, textW + 8);
    const x0 = Math.max(2, Math.min(width - boxW - 2, group[0].x - boxW / 2)), fit = Math.min(1, (boxW - 8) / textW), textX = x0 + (boxW - textW * fit) / 2;
    // A label wider than the canvas shrinks its parts in proportion, so every name keeps a share of the flag to grab.
    const cuts = group.slice(1).map((_, i) => textX + (measure(group.slice(0, i + 1).map((m) => m.name).join(', ')) + measure(', ') / 2) * fit);
    const edges = [x0, ...cuts, x0 + boxW];
    return { tick: group[0].tick, x: group[0].x, label, x0, x1: x0 + boxW, parts: group.map((m, i) => ({ index: m.index, name: m.name, x0: edges[i], x1: edges[i + 1] })) };
  });
}
// The flags under a point of the marker band, in drawing order, each with the name part under it.
function flagsAt(drawing, x, y) {
  if (!(y >= 0 && y < (drawing.markerHeight || 0))) return [];
  return drawing.flags.filter((f) => x >= f.x0 && x < f.x1).map((flag) => ({ flag, part: flag.parts.find((p) => x >= p.x0 && x < p.x1) }));
}
// What a plain drag from this point moves. A Marker flag wins; the Cursor's line and triangle start below the flags.
function grabAt(drawing, x, y) {
  if (flagsAt(drawing, x, y).length) return 'marker';
  const onCursor = drawing.cursor?.visible && y >= drawing.markerHeight && Math.abs(x - drawing.cursor.x) <= CURSOR_GRAB_PX;
  return onCursor ? 'cursor' : null;
}
const nextMarkerName = (markers) => {
  const used = new Set(markers.map((m) => m.name));
  let n = 1;
  while (used.has(`M${n}`)) n += 1;
  return `M${n}`;
};

// Project cached base segments from [dataStart, dataEnd] into a moved viewport [start, end].
function projectSegments(baseSegs, width, d0, scale) {
  const out = [];
  for (let i = 0; i < baseSegs.length; i += 1) {
    const s = baseSegs[i];
    const x0 = d0 + s.x0 * scale, x1 = d0 + s.x1 * scale;
    if (x1 <= 0 || x0 >= width) continue;
    out.push({ ...s, x0: x0 < 0 ? 0 : x0, x1: x1 > width ? width : x1 });
  }
  return out;
}

function buildDrawing(info, windowData, width, selection = null, cursorWindow = null, measure, viewport = null, rowCache = null) {
  if (selection !== null && typeof selection !== 'object') selection = { cursor: String(selection) };
  const [dataStart, dataEnd] = [BigInt(windowData.start), BigInt(windowData.end)];
  if (!(dataEnd > dataStart)) throw new Error('window: end tick must exceed start tick');
  const [start, end] = viewport ? [BigInt(viewport.start), BigInt(viewport.end)] : [dataStart, dataEnd];
  if (!(end > start)) throw new Error('window: end tick must exceed start tick');
  const [columns, w] = [Math.max(1, Number(windowData.columns)), Math.max(1, Math.floor(width))];
  const endTick = info?.end_tick != null ? BigInt(info.end_tick) : null;
  const scale = timeScale(info?.time_unit, end - start), readout = (t) => scale.format(t, scale.readout);
  const notices = [], markers = [], groups = [], meta = [];
  (selection?.markers || []).forEach((m, index) => {
    const t = BigInt(m.tick);
    if (endTick !== null && t > endTick) notices.push(`Marker "${m.name}" at tick ${m.tick} is outside the trace (0–${endTick}).`);
    else if (t >= start && t <= end) markers.push({ name: m.name, tick: t.toString(), x: tickToX(t, start, end, w), index });
  });
  const markerHeight = markers.length ? MARKER_HEIGHT : 0, headerHeight = markerHeight + AXIS_HEIGHT;
  let bracket = null, cursor = null, y = headerHeight;
  if (selection?.bracket) { const [bS, bE] = [BigInt(selection.bracket.start), BigInt(selection.bracket.end)], vis = bE > start && bS < end; bracket = { start: bS.toString(), end: bE.toString(), visible: vis, x0: vis ? tickToX(bS < start ? start : bS, start, end, w) : null, x1: vis ? tickToX(bE > end ? end : bE, start, end, w) : null, leftEdge: vis && bS >= start, rightEdge: vis && bE <= end }; }
  if (selection?.cursor != null) { const cT = BigInt(selection.cursor); if (endTick !== null && cT > endTick) notices.push(`Cursor at tick ${selection.cursor} is outside the trace (0–${endTick}).`); else { const vis = cT >= start && cT <= end; cursor = { tick: cT.toString(), label: readout(cT), exact: scale.exact(cT), visible: vis, x: vis ? tickToX(cT, start, end, w) : null, needsExact: false }; } }
  const markerTimes = [];
  for (const m of cursor ? selection.markers || [] : []) {
    const d = BigInt(m.tick) - BigInt(cursor.tick), ticks = d < 0n ? -d : d, sign = d < 0n ? '-' : '+';
    if (endTick === null || BigInt(m.tick) <= endTick) markerTimes.push({ name: m.name, text: `${m.name} ${sign}${scale.format(ticks, scale.readout)}`, title: `${sign}${ticks} ticks (${sign}${scale.exact(ticks)})` });
  }
  for (const r of selection?.rows || []) { meta.push({ y, color: r.color || null, group: null }); y += ROW_HEIGHT; }
  for (const g of selection?.groups || []) { groups.push({ name: g.name, y, height: GROUP_HEIGHT, rowCount: g.rows.length }); y += GROUP_HEIGHT; for (const r of g.rows) { meta.push({ y, color: r.color || null, group: g.name }); y += ROW_HEIGHT; } }
  const rawRows = windowData.rows || [];
  let baseRows;
  if (rowCache && rowCache.window === windowData && rowCache.width === w) {
    baseRows = rowCache.rows;
  } else {
    baseRows = rawRows.map((r) => buildRowDrawing(r, dataStart, dataEnd, columns, w));
    if (rowCache) { rowCache.window = windowData; rowCache.width = w; rowCache.rows = baseRows; }
  }
  const projected = start !== dataStart || end !== dataEnd;
  const d0 = projected ? tickToX(dataStart, start, end, w) : 0;
  const xScale = projected ? (tickToX(dataEnd, start, end, w) - d0) / w : 1;
  const cursorTickBig = cursor?.visible ? BigInt(cursor.tick) : null;
  const cursorInData = cursorTickBig !== null && cursorTickBig >= dataStart && cursorTickBig <= dataEnd;
  const rows = rawRows.map((r, idx) => {
    const m = meta[idx] || { y: headerHeight + idx * ROW_HEIGHT, color: null, group: null };
    const cv = cursorInData ? valueAtTick(r, cursorTickBig, dataStart, dataEnd, columns, cursorWindow, idx) : null;
    if (cv && !cv.exact) cursor.needsExact = true;
    const base = baseRows[idx];
    const segments = projected ? projectSegments(base.segments, w, d0, xScale) : base.segments;
    return { name: base.name, width: base.width, segments, ...m, height: ROW_HEIGHT, cursorValue: cv?.exact ? cv.value : null, cursorState: cv?.exact ? cv.state : null };
  });
  return {
    width: w, height: headerHeight + groups.length * GROUP_HEIGHT + rows.length * ROW_HEIGHT,
    start, end,
    axisHeight: AXIS_HEIGHT, markerHeight, headerHeight, groupHeight: GROUP_HEIGHT, rowHeight: ROW_HEIGHT,
    range: `${readout(start)} – ${readout(end)}`, axis: buildTimeAxis(start, end, scale, w, measure), markers, flags: buildFlags(markers, w, measure), markerTimes, bracket, cursor, groups, rows, notices,
  };
}

function drawBitSegment(ctx, seg, prev, yTop, yBot, p) {
  const yMid = (yTop + yBot) / 2;
  ctx.lineWidth = 1.5;
  if (seg.level === 'x') {
    ctx.fillStyle = p.xFill; ctx.fillRect(seg.x0, yTop, seg.x1 - seg.x0, yBot - yTop);
    ctx.strokeStyle = p.x; ctx.beginPath();
    ctx.moveTo(seg.x0, yTop); ctx.lineTo(seg.x1, yTop);
    ctx.moveTo(seg.x0, yBot); ctx.lineTo(seg.x1, yBot);
    ctx.stroke();
    return;
  }
  if (seg.level === 'z') {
    ctx.save(); ctx.strokeStyle = p.z; ctx.setLineDash([4, 3]);
    ctx.beginPath(); ctx.moveTo(seg.x0, yMid); ctx.lineTo(seg.x1, yMid); ctx.stroke();
    ctx.restore();
    return;
  }
  const y = seg.level === '1' ? yTop : yBot;
  ctx.strokeStyle = p.known; ctx.beginPath();
  if (prev && prev.kind === 'bit' && (prev.level === '0' || prev.level === '1') && prev.level !== seg.level) {
    ctx.moveTo(seg.x0, prev.level === '1' ? yTop : yBot); ctx.lineTo(seg.x0, y);
  } else { ctx.moveTo(seg.x0, y); }
  ctx.lineTo(seg.x1, y); ctx.stroke();
}

function drawBusSegment(ctx, seg, yTop, yBot, width, p) {
  const yMid = (yTop + yBot) / 2, segW = seg.x1 - seg.x0, c = Math.min(4, segW / 3);
  const lf = seg.x0 <= 0.5, rf = seg.x1 >= width - 0.5;
  ctx.fillStyle = seg.state === 'x' ? p.xFill : (seg.state === 'z' ? p.zFill : p.knownFill);
  ctx.strokeStyle = seg.state === 'x' ? p.x : (seg.state === 'z' ? p.z : p.known);
  ctx.lineWidth = 1.25; ctx.beginPath();
  if (lf) ctx.moveTo(seg.x0, yTop); else { ctx.moveTo(seg.x0, yMid); ctx.lineTo(seg.x0 + c, yTop); }
  if (rf) { ctx.lineTo(seg.x1, yTop); ctx.lineTo(seg.x1, yBot); }
  else { ctx.lineTo(seg.x1 - c, yTop); ctx.lineTo(seg.x1, yMid); ctx.lineTo(seg.x1 - c, yBot); }
  ctx.lineTo(lf ? seg.x0 : seg.x0 + c, yBot); ctx.closePath(); ctx.fill(); ctx.stroke();
  const inner = segW - (lf ? 0 : c) - (rf ? 0 : c) - 4;
  if (inner >= 14) {
    ctx.save(); ctx.beginPath(); ctx.rect(seg.x0 + (lf ? 2 : c + 2), yTop, inner, yBot - yTop); ctx.clip();
    ctx.fillStyle = seg.state === 'x' ? p.xText : p.text;
    ctx.font = MONO_FONT; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillText(seg.value, (seg.x0 + seg.x1) / 2, yMid);
    ctx.restore();
  }
}

const HATCH_GAP = 5;
// The diagonals sit on a grid anchored to the canvas, not to each segment, so a
// run of one-pixel dense columns reads as one hatched stretch. Adjacent spans are
// merged so a full-width dense row emits one clip rect instead of thousands.
function drawDenseHatch(ctx, segs, yTop, yBot, p) {
  if (!segs.length) return;
  const h = yBot - yTop;
  ctx.save(); ctx.beginPath();
  let rx0 = segs[0].x0, rx1 = Math.max(segs[0].x1, rx0 + 1);
  for (let i = 1; i < segs.length; i += 1) {
    const sx0 = segs[i].x0, sx1 = Math.max(segs[i].x1, sx0 + 1);
    if (sx0 <= rx1 + 0.5) { if (sx1 > rx1) rx1 = sx1; }
    else { ctx.rect(rx0, yTop, rx1 - rx0, h); rx0 = sx0; rx1 = sx1; }
  }
  ctx.rect(rx0, yTop, rx1 - rx0, h);
  ctx.clip();
  ctx.strokeStyle = p.known; ctx.lineWidth = 1; ctx.beginPath();
  for (let x = Math.floor((segs[0].x0 - h) / HATCH_GAP) * HATCH_GAP; x < rx1; x += HATCH_GAP) {
    ctx.moveTo(x, yBot); ctx.lineTo(x + h, yTop);
  }
  ctx.stroke(); ctx.restore();
}

function denseTipAt(drawing, x, y) {
  const row = drawing.rows.find((r) => y >= r.y && y < r.y + r.height);
  const segs = row?.segments;
  if (!segs?.length) return null;
  let lo = 0, hi = segs.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1, s = segs[mid];
    if (x < s.x0) hi = mid - 1;
    else if (x >= Math.max(s.x1, s.x0 + 1)) lo = mid + 1;
    else return s.kind === 'transition' ? `${s.count} changes here; zoom in to see them` : null;
  }
  return null;
}

const strokeX = (x, width) => Math.max(0.5, Math.min(width - 0.5, Math.round(x) + 0.5));
function renderWaveform(ctx, drawing, p, picked = new Set()) {
  const { width, height, axisHeight, rowHeight, axis, rows } = drawing;
  const mh = drawing.markerHeight || 0, hh = drawing.headerHeight || axisHeight;
  ctx.fillStyle = p.bg; ctx.fillRect(0, 0, width, height);
  ctx.fillStyle = p.selectedBg;
  for (let i = 0; i < rows.length; i += 1) if (picked.has(i)) ctx.fillRect(0, rows[i].y, width, rows[i].height);
  if (drawing.bracket?.visible) {
    const b = drawing.bracket;
    ctx.fillStyle = p.bracketFill; ctx.fillRect(b.x0, hh, Math.max(1, b.x1 - b.x0), height - hh);
    ctx.strokeStyle = p.bracketEdge; ctx.lineWidth = 1;
    for (const [edge, ex] of [[b.leftEdge, b.x0], [b.rightEdge, b.x1]]) if (edge) { const lx = strokeX(ex, width); ctx.beginPath(); ctx.moveTo(lx, hh); ctx.lineTo(lx, height); ctx.stroke(); }
  }
  const groups = drawing.groups || [];
  if (groups.length) {
    ctx.fillStyle = p.groupBg;
    for (let i = 0; i < groups.length; i += 1) ctx.fillRect(0, groups[i].y, width, groups[i].height);
  }
  // Batch all horizontal & vertical grid lines into a single stroke.
  ctx.strokeStyle = p.grid; ctx.lineWidth = 1; ctx.beginPath();
  ctx.moveTo(0, hh - 0.5); ctx.lineTo(width, hh - 0.5);
  for (let i = 0; i < groups.length; i += 1) { const gy = groups[i].y + groups[i].height - 0.5; ctx.moveTo(0, gy); ctx.lineTo(width, gy); }
  for (let i = 0; i < axis.length; i += 1) { const x = Math.round(axis[i].x) + 0.5; ctx.moveTo(x, hh); ctx.lineTo(x, height); }
  for (let i = 0; i < rows.length; i += 1) { const rowBot = (rows[i].y ?? hh + i * rowHeight) + (rows[i].height || rowHeight); ctx.moveTo(0, rowBot - 0.5); ctx.lineTo(width, rowBot - 0.5); }
  ctx.stroke();
  ctx.strokeStyle = p.axis; ctx.beginPath();
  for (let i = 0; i < axis.length; i += 1) { const x = Math.round(axis[i].x) + 0.5; ctx.moveTo(x, hh - 5); ctx.lineTo(x, hh); }
  ctx.stroke();
  ctx.font = MONO_FONT; ctx.textBaseline = 'middle'; ctx.fillStyle = p.axis; ctx.textAlign = 'left';
  for (let i = 0; i < axis.length; i += 1) {
    const tick = axis[i];
    if (tick.labelX !== null) ctx.fillText(tick.label, tick.labelX, mh + axisHeight / 2 - 1);
  }
  for (let idx = 0; idx < rows.length; idx += 1) {
    const row = rows[idx], rowTop = row.y ?? hh + idx * rowHeight, rowBot = rowTop + (row.height || rowHeight);
    const [yTop, yBot] = [rowTop + PAD_Y, rowBot - PAD_Y], rc = p.colors?.[row.color], rp = rc?.stroke ? { ...p, known: rc.stroke, knownFill: rc.fill } : p;
    const segs = row.segments, transitions = [];
    let knownOpen = false;
    const flushKnown = () => { if (knownOpen) { ctx.stroke(); knownOpen = false; } };
    for (let i = 0; i < segs.length; i += 1) {
      const seg = segs[i];
      if (seg.kind === 'bit') {
        if (seg.level === '0' || seg.level === '1') {
          if (!knownOpen) { ctx.strokeStyle = rp.known; ctx.lineWidth = 1.5; ctx.beginPath(); knownOpen = true; }
          const y = seg.level === '1' ? yTop : yBot, prev = segs[i - 1];
          if (prev && prev.kind === 'bit' && (prev.level === '0' || prev.level === '1') && prev.level !== seg.level) {
            ctx.moveTo(seg.x0, prev.level === '1' ? yTop : yBot); ctx.lineTo(seg.x0, y);
          } else { ctx.moveTo(seg.x0, y); }
          ctx.lineTo(seg.x1, y);
        } else {
          flushKnown();
          drawBitSegment(ctx, seg, segs[i - 1], yTop, yBot, rp);
        }
      } else if (seg.kind === 'bus') {
        flushKnown();
        drawBusSegment(ctx, seg, yTop, yBot, width, rp);
      } else if (seg.kind === 'transition') {
        flushKnown();
        transitions.push(seg);
      }
    }
    flushKnown();
    if (transitions.length) drawDenseHatch(ctx, transitions, yTop, yBot, rp);
  }
  for (const f of drawing.flags || []) {
    const lx = strokeX(f.x, width);
    ctx.save(); ctx.strokeStyle = p.marker; ctx.lineWidth = 1; ctx.setLineDash([4, 3]); ctx.beginPath(); ctx.moveTo(lx, mh); ctx.lineTo(lx, height); ctx.stroke(); ctx.restore();
    ctx.fillStyle = p.markerBg; ctx.fillRect(f.x0, 2, f.x1 - f.x0, mh - 4); ctx.fillStyle = p.marker; ctx.textAlign = 'center'; ctx.fillText(f.label, (f.x0 + f.x1) / 2, mh / 2);
  }
  if (drawing.cursor?.visible) {
    const cx = strokeX(drawing.cursor.x, width);
    ctx.strokeStyle = p.cursor; ctx.lineWidth = 1.5; ctx.beginPath(); ctx.moveTo(cx, mh); ctx.lineTo(cx, height); ctx.stroke();
    ctx.fillStyle = p.cursor; ctx.beginPath(); ctx.moveTo(Math.max(0, cx - 4), hh - 6); ctx.lineTo(Math.min(width, cx + 4), hh - 6); ctx.lineTo(cx, hh); ctx.closePath(); ctx.fill();
  }
}

function readPalette() {
  const s = getComputedStyle(document.documentElement), g = (n) => s.getPropertyValue(n).trim();
  const c = (n) => ({ stroke: g(`--wave-color-${n}`), fill: g(`--wave-color-${n}-fill`) });
  return {
    bg: g('--wave-bg'), selectedBg: g('--wave-selected-bg'), grid: g('--wave-grid'), axis: g('--wave-axis'), text: g('--wave-text'),
    known: g('--wave-known'), knownFill: g('--wave-known-fill'), x: g('--wave-x'),
    xFill: g('--wave-x-fill'), xText: g('--wave-x-text'), z: g('--wave-z'),
    zFill: g('--wave-z-fill'),
    colors: { red: c('red'), blue: c('blue'), green: c('green') }, groupBg: g('--wave-group-bg'),
    bracketFill: g('--wave-bracket-fill'), bracketEdge: g('--wave-bracket-edge'), marker: g('--wave-marker'),
    markerBg: g('--wave-marker-bg'), cursor: g('--wave-cursor'),
  };
}
async function readResponse(response, parseBody) {
  const raw = await response.text();
  if (!response.ok) {
    let msg = `The Dashboard server answered HTTP ${response.status} without an error message.`;
    try { const parsed = JSON.parse(raw); if (parsed && typeof parsed.error === 'string' && parsed.error) msg = parsed.error; } catch (_) {}
    throw Object.assign(new Error(msg), { isHttpError: true, status: response.status });
  }
  try { return parseBody(raw); }
  catch (_) { throw Object.assign(new Error('The Dashboard server answered with unreadable JSON.'), { isHttpError: true, status: response.status }); }
}
function labelElements(sel, drawnRows) {
  const items = [], rowEl = (spec, drawn) => {
    const name = drawn ? drawn.name : spec.name, el = Object.assign(document.createElement('div'), { className: 'wave-label', title: name });
    el.dataset.row = String(i);
    if (spec.color) el.dataset.color = spec.color;
    el.replaceChildren(Object.assign(document.createElement('span'), { className: 'wave-name', textContent: name }));
    return el;
  };
  let i = 0;
  for (const r of sel.rows || []) { items.push(rowEl(r, drawnRows?.[i])); i += 1; }
  for (const g of sel.groups || []) { items.push(Object.assign(document.createElement('div'), { className: 'wave-group', textContent: g.name, title: g.name })); for (const r of g.rows) { items.push(rowEl(r, drawnRows?.[i])); i += 1; } }
  return items;
}
function valueState(bits) {
  return bits == null ? 'known' : (/x/i.test(bits) ? 'x' : (/z/i.test(bits) ? 'z' : 'known'));
}
function errorMessage(err) {
  const msg = err && err.message ? err.message : String(err);
  return err && err.isHttpError ? msg : `The Dashboard server did not answer: ${msg}`;
}
function copyText(text) {
  return Promise.resolve().then(() => navigator.clipboard.writeText(text)).then(() => 'Copied').catch(() => 'Copy failed');
}
// The one shortcut list: the keydown handler in boot acts only on the `keys` of these entries, and the help
// shows the entries with a `group`, in this order. An entry without `keys` is a mouse gesture, listed for help
// only. One without a `group` works unlisted. `shows` replaces `keys` in the help, for a line that covers
// several entries or leaves out a key's alternatives.
const SHORTCUTS = [
  { group: 'Navigate', gesture: 'Scroll wheel', does: 'Zoom in or out around the cursor' },
  { group: 'Navigate', keys: ['+', '='], shows: ['+', '-'], does: 'Zoom in or out', run: (act) => act.zoom(0.5) },
  { keys: ['-', '_'], run: (act) => act.zoom(2) },
  { group: 'Navigate', gesture: 'Drag the time ruler', does: 'Zoom to that time span' },
  { group: 'Navigate', keys: ['0', 'f', 'F'], shows: ['f'], does: 'Show the whole trace', run: (act) => act.fit() },
  { group: 'Navigate', keys: ['ArrowLeft', 'ArrowRight'], does: 'Pan left or right', run: (act, e) => act.pan(e.key === 'ArrowLeft' ? -1n : 1n, e.shiftKey) },
  { group: 'Navigate', gesture: 'Drag the waveform', does: 'Pan' },
  { group: 'Navigate', keys: ['Home', 'End'], does: 'Go to the start or the end', run: (act, e) => act.panToEnd(e.key === 'End') },
  { group: 'Cursor and markers', gesture: 'Click the waveform', does: 'Place the cursor' },
  { group: 'Cursor and markers', gesture: 'Drag the cursor', does: 'Move the cursor' },
  { group: 'Cursor and markers', keys: ['.'], shows: ['.', ','], does: 'Next or previous change on the selected signal', run: (act) => act.jump('next') },
  { keys: [','], run: (act) => act.jump('previous') },
  { group: 'Cursor and markers', gesture: 'Find value in the header', does: 'Find a value on the selected signal' },
  { group: 'Cursor and markers', gesture: 'Shift-click the waveform', does: 'Add a marker' },
  { group: 'Cursor and markers', gesture: 'Drag a marker flag', does: 'Move the marker' },
  { group: 'Cursor and markers', gesture: 'Right-click a marker flag', does: 'Remove the marker' },
  { group: 'Signals', gesture: 'Right-click a name', does: 'Change its radix or color, or remove it' },
  { group: 'Signals', keys: ['ArrowUp', 'ArrowDown'], alt: true, does: 'Move the selected signals', run: (act, e) => act.moveRows(e.key === 'ArrowUp' ? -1 : 1) },
  { group: 'Signals', keys: ['Delete', 'Backspace'], shows: ['Delete'], does: 'Remove the selected signals', run: (act) => act.removeRows() },
  { group: 'Other', keys: ['Escape'], does: 'Cancel or close', run: (act) => act.escape(), whileTyping: true },
  { group: 'Other', keys: ['?'], does: 'Show or hide this list', run: (act) => act.toggleHelp() },
];
const JUMP_ONE_ROW_NOTICE = 'Select exactly one row to jump to its previous or next change.';
const FIND_ONE_ROW_NOTICE = 'Select exactly one row to find a value on it.';
const KEY_LABELS = { ArrowLeft: '←', ArrowRight: '→', ArrowUp: '↑', ArrowDown: '↓' };
function createShortcutHelp(controlsEl) {
  const mk = (tag, props = {}) => Object.assign(document.createElement(tag), props);
  const label = 'Keyboard and mouse shortcuts';
  const btn = mk('button', { id: 'wave-help', type: 'button', textContent: '?', title: `${label} (?)` });
  btn.setAttribute('aria-label', label); btn.setAttribute('aria-controls', 'wave-help-popover'); btn.setAttribute('aria-expanded', 'false');
  const pop = mk('div', { id: 'wave-help-popover', className: 'wave-help', hidden: true });
  pop.setAttribute('role', 'dialog'); pop.setAttribute('aria-label', label);
  const helpRow = (entry) => {
    const how = mk('span', { className: 'wave-help-how' });
    if (entry.keys) how.replaceChildren(...(entry.shows || entry.keys).map((k) => { const kbd = mk('kbd', { textContent: (entry.alt ? 'Alt+' : '') + (KEY_LABELS[k] || k) }); kbd.dataset.key = k; return kbd; }));
    else how.textContent = entry.gesture;
    const row = mk('div', { className: 'wave-help-row' });
    row.replaceChildren(how, mk('span', { className: 'wave-help-does', textContent: entry.does }));
    return row;
  };
  const listed = SHORTCUTS.filter((entry) => entry.group);
  pop.replaceChildren(...[...new Set(listed.map((entry) => entry.group))].map((title, i) => {
    const head = mk('h2', { id: `wave-help-group-${i}`, className: 'wave-help-title', textContent: title });
    const group = mk('div', { className: 'wave-help-group' });
    group.setAttribute('role', 'group'); group.setAttribute('aria-labelledby', head.id);
    group.replaceChildren(head, ...listed.filter((entry) => entry.group === title).map(helpRow));
    return group;
  }));
  const setOpen = (open) => { pop.hidden = !open; btn.setAttribute('aria-expanded', String(open)); };
  const api = { isOpen: () => !pop.hidden, close: () => setOpen(false), toggle: () => setOpen(pop.hidden) };
  btn.addEventListener('click', api.toggle);
  if (controlsEl) { controlsEl.appendChild(btn); controlsEl.appendChild(pop); }
  return api;
}
function createHierarchyPicker(deps) {
  const { mainEl, headerEl, viewEl, controlsEl, getSelection, isFatal, onToggleSignal, onToggleVisibility } = deps;
  const mk = (tag, props = {}) => Object.assign(document.createElement(tag), props);
  const toggleBtn = mk('button', { id: 'wave-picker-toggle', type: 'button', textContent: 'Add signals', title: 'Toggle signal hierarchy browser' });
  toggleBtn.setAttribute('aria-controls', 'wave-picker'); toggleBtn.setAttribute('aria-expanded', 'false');
  if (controlsEl) controlsEl.appendChild(toggleBtn);
  const linkBarEl = mk('span', { id: 'wave-link-bar', className: 'wave-link-bar', hidden: true });
  linkBarEl.setAttribute('role', 'region'); linkBarEl.setAttribute('aria-label', 'Updated waveform link');
  const linkAnchor = mk('a', { id: 'wave-link-anchor', className: 'wave-link-anchor', textContent: 'View changed' });
  const linkStatusEl = mk('span', { id: 'wave-link-status', className: 'wave-link-status', textContent: '' });
  const copyBtn = mk('button', { id: 'wave-link-copy', className: 'wave-copy', type: 'button', textContent: '⧉', title: 'Copy link', disabled: true });
  copyBtn.setAttribute('aria-label', 'Copy link');
  linkBarEl.replaceChildren(linkAnchor, linkStatusEl, copyBtn);
  const pickerEl = mk('aside', { id: 'wave-picker', className: 'wave-picker', hidden: true });
  pickerEl.setAttribute('aria-label', 'Signal hierarchy');
  const countEl = mk('span', { id: 'wave-picker-count', className: 'wave-picker-count', textContent: `0/${MAX_VIEW_ROWS}` });
  const headEl = mk('div', { className: 'wave-picker-head' });
  headEl.replaceChildren(mk('span', { textContent: 'Signals' }), countEl);
  const searchInput = mk('input', { id: 'wave-picker-search', className: 'wave-picker-search', type: 'search', placeholder: 'Filter loaded scopes…' });
  searchInput.setAttribute('aria-label', 'Filter loaded scopes');
  const msgEl = mk('div', { id: 'wave-picker-msg', className: 'wave-picker-msg', hidden: true });
  msgEl.setAttribute('role', 'status');
  const treeEl = mk('div', { id: 'wave-picker-tree', className: 'wave-picker-tree' });
  pickerEl.replaceChildren(headEl, searchInput, msgEl, treeEl);
  if (headerEl && controlsEl) headerEl.insertBefore(linkBarEl, controlsEl);
  if (mainEl && viewEl) mainEl.insertBefore(pickerEl, viewEl);
  const scopeCache = new Map(), expanded = new Set(), scopeLoading = new Set(), scopeErrors = new Map();
  let activeTrace = null;
  const showMsg = (text) => { msgEl.textContent = text || ''; msgEl.hidden = !text; };
  const renderLink = (info) => {
    linkBarEl.hidden = !info; delete linkBarEl.dataset.state;
    if (info) linkAnchor.href = info.fullUrl; else linkAnchor.removeAttribute('href');
    linkStatusEl.textContent = ''; copyBtn.disabled = !info;
  };
  const renderLinkPending = () => {
    if (linkBarEl.hidden) return;
    linkAnchor.removeAttribute('href'); delete linkBarEl.dataset.state;
    linkStatusEl.textContent = 'Updating link…'; copyBtn.disabled = true;
  };
  const renderLinkError = (err) => {
    linkBarEl.hidden = false; linkAnchor.removeAttribute('href'); linkBarEl.dataset.state = 'error';
    linkStatusEl.textContent = `Could not build updated link: ${errorMessage(err)}`; copyBtn.disabled = true;
  };
  function makeSignalBtn(sig, label, depth) {
    const selSet = new Set(allRows(getSelection() || { rows: [], groups: [] }).map((r) => r.name));
    const isSel = selSet.has(sig.name);
    const btn = mk('button', { type: 'button', className: 'wave-picker-signal', title: sig.name });
    btn.dataset.signal = sig.name; btn.dataset.selected = isSel ? 'true' : 'false';
    if (depth > 0) btn.style.paddingLeft = `${0.35 + depth * 0.75}rem`;
    btn.replaceChildren(
      mk('span', { className: 'wave-picker-item-name', textContent: `${isSel ? '✓ ' : '+ '}${label}` }),
      mk('span', { className: 'wave-picker-width', textContent: `${sig.width}b` }),
    );
    btn.addEventListener('click', () => onToggleSignal(sig.name));
    return btn;
  }
  function makeErrorRow(scopePath, msg, depth) {
    const row = mk('div', { className: 'wave-picker-error' });
    if (depth > 0) row.style.paddingLeft = `${0.35 + depth * 0.75}rem`;
    const retry = mk('button', { type: 'button', className: 'wave-picker-retry', textContent: 'Retry' });
    retry.dataset.retryScope = scopePath;
    retry.addEventListener('click', () => loadScope(scopePath));
    row.replaceChildren(mk('span', { textContent: msg }), retry);
    return row;
  }
  function renderScopeChildren(scopePath, depth, nodes) {
    const listing = scopeCache.get(scopePath);
    if (!listing) return;
    for (const sc of listing.scopes || []) {
      const isExp = expanded.has(sc.path);
      const btn = mk('button', {
        type: 'button', className: 'wave-picker-scope', disabled: !sc.has_children, title: sc.path,
      });
      btn.replaceChildren(mk('span', {
        className: 'wave-picker-item-name',
        textContent: `${sc.has_children ? (isExp ? '▾ ' : '▸ ') : '· '}${sc.name}`,
      }));
      btn.dataset.scope = sc.path; btn.dataset.expanded = isExp ? 'true' : 'false';
      if (depth > 0) btn.style.paddingLeft = `${0.35 + depth * 0.75}rem`;
      btn.addEventListener('click', () => {
        if (!sc.has_children) return;
        if (expanded.has(sc.path)) { expanded.delete(sc.path); renderTree(); return; }
        expanded.add(sc.path);
        if (scopeCache.has(sc.path)) renderTree(); else loadScope(sc.path);
      });
      nodes.push(btn);
      if (isExp) {
        if (scopeLoading.has(sc.path)) nodes.push(mk('div', { className: 'wave-picker-empty', textContent: 'Loading…' }));
        else if (scopeErrors.has(sc.path)) nodes.push(makeErrorRow(sc.path, scopeErrors.get(sc.path), depth + 1));
        else renderScopeChildren(sc.path, depth + 1, nodes);
      }
    }
    for (const sig of listing.signals || []) nodes.push(makeSignalBtn(sig, signalDisplayName(sig.name, scopePath), depth));
  }
  function renderTree() {
    const sel = getSelection(), q = searchInput.value.trim(), nodes = [];
    countEl.textContent = `${sel ? allRows(sel).length : 0}/${MAX_VIEW_ROWS}`;
    if (q) {
      const matches = filterLoadedScopes(scopeCache, q);
      if (!matches.length) nodes.push(mk('div', { className: 'wave-picker-empty', textContent: 'No matching signals in loaded scopes.' }));
      else for (const sig of matches) nodes.push(makeSignalBtn(sig, sig.name, 0));
    } else if (scopeLoading.has('')) nodes.push(mk('div', { className: 'wave-picker-empty', textContent: 'Loading hierarchy…' }));
    else if (scopeErrors.has('')) nodes.push(makeErrorRow('', scopeErrors.get(''), 0));
    else renderScopeChildren('', 0, nodes);
    treeEl.replaceChildren(...nodes);
  }
  function loadScope(scopePath) {
    if (!activeTrace || scopeLoading.has(scopePath)) return;
    scopeLoading.add(scopePath); scopeErrors.delete(scopePath); renderTree();
    fetch(buildScopeRequest(activeTrace.worktree, activeTrace.trace, scopePath || null), { cache: 'no-store' })
      .then((res) => readResponse(res, JSON.parse))
      .then((data) => { if (!isFatal()) { scopeLoading.delete(scopePath); scopeCache.set(scopePath, data); renderTree(); } })
      .catch((err) => { if (!isFatal()) { scopeLoading.delete(scopePath); scopeErrors.set(scopePath, errorMessage(err)); renderTree(); } });
  }
  searchInput.addEventListener('input', () => renderTree());
  copyBtn.addEventListener('click', () => {
    const text = linkAnchor.href;
    if (!text || copyBtn.disabled) return;
    copyText(text).then((outcome) => { linkStatusEl.textContent = outcome; });
  });
  toggleBtn.addEventListener('click', () => {
    const open = pickerEl.hidden; pickerEl.hidden = !open;
    toggleBtn.setAttribute('aria-expanded', String(open));
    if (mainEl) { if (open) mainEl.dataset.pickerOpen = 'true'; else delete mainEl.dataset.pickerOpen; }
    if (open && !scopeCache.has('')) loadScope('');
    onToggleVisibility();
  });
  return {
    start(sel) { activeTrace = { worktree: sel.worktree, trace: sel.trace }; },
    refresh: renderTree, showMsg, renderLink, renderLinkPending, renderLinkError,
    hideAll() { pickerEl.hidden = true; linkBarEl.hidden = true; if (mainEl) delete mainEl.dataset.pickerOpen; },
  };
}

function boot() {
  const byId = (id) => document.getElementById(id);
  const [headerEl, statusEl, errorEl, noticeEl, viewEl] = ['wave-header', 'wave-status', 'wave-error', 'wave-notice', 'wave-view'].map(byId);
  const [traceEl, traceCopyEl, rangeEl, cursorEl, markerTimesEl] = ['wave-trace', 'wave-trace-copy', 'wave-range', 'wave-cursor', 'wave-marker-times'].map(byId);
  const [zoomInBtn, zoomOutBtn, fitBtn] = ['wave-zoom-in', 'wave-zoom-out', 'wave-fit'].map(byId);
  const [cornerEl, valuesHeadEl, namesEl, valuesEl, plotEl, canvasEl] = ['wave-corner', 'wave-values-head', 'wave-names', 'wave-values', 'wave-plot', 'wave-canvas'].map(byId);
  let fatal = false, latestInfo = null, latestWindow = null, cursorWindow = null, cursorBusy = false, cursorErr = null;
  let requestedWidth = 0, requestedSeq = 0, windowSeq = 0, windowBusy = false, windowController = null, selection = null, parseNotices = [], recordId = null;
  let viewStart = 0n, viewEnd = 1n, pointSeq = 0, pointController = null, cursorTick = null, cursorData = null, cursorPending = false, drag = null;
  let columnPrefs = readColumns(), colDrag = null, scrollDrag = null;
  let committed = null, selSeq = 0, activeRecordId = null, pendingRecordForSeq = null;
  let linkTimer = null, linkDue = false, refreshOwed = false;
  let offeredLink = null, offeredLinkSelSeq = 0, linkSeq = 0, linkController = null, cursorDataSelSeq = 0, cursorWindowSelSeq = 0, cursorSeq = 0;
  let rowPick = { seq: 0, rows: new Set(), anchor: null }, rowNotice = '', markers = [];
  let jumpController = null, jumpSeq = 0, jumpLanding = null, findRow = null;
  let cachedPalette = null, lastNamesKey = '', lastValuesKey = '', lastNoticesKey = '', lastMarkerTimesKey = '', lastScrollKey = '', lastTipText = null, lastTipDims = null;
  let valueCells = [], rafId = null;
  const rowCache = { window: null, width: 0, rows: null };
  const getPalette = () => (cachedPalette || (cachedPalette = readPalette()));
  const viewId = `w-${Math.random().toString(36).slice(2, 10)}`;
  const isReady = () => !fatal && latestInfo !== null && latestWindow !== null;
  const queryTarget = () => (
    pendingRecordForSeq === selSeq && committed
      ? { sel: committed.sel, seq: committed.seq, recordId: committed.recordId }
      : { sel: selection, seq: selSeq, recordId: activeRecordId }
  );
  const showNotices = (ms) => {
    const key = ms.join('\0');
    if (key === lastNoticesKey) return;
    lastNoticesKey = key;
    noticeEl.hidden = !ms.length;
    noticeEl.replaceChildren(...ms.map((m) => Object.assign(document.createElement('p'), { textContent: m })));
  };
  const clearTransientError = () => { errorEl.textContent = ''; errorEl.hidden = true; };
  const showTransientError = (err) => { errorEl.textContent = errorMessage(err); errorEl.hidden = false; };
  const controlsEl = document.querySelector?.('.wave-controls') || null;
  const findBtn = document.createElement('button');
  findBtn.id = 'wave-find-open'; findBtn.type = 'button'; findBtn.disabled = true;
  findBtn.setAttribute('aria-label', 'Find value'); findBtn.title = 'Find a value, x or z on the selected row';
  findBtn.replaceChildren(
    Object.assign(document.createElement('span'), { textContent: 'Find' }),
    Object.assign(document.createElement('span'), { className: 'wave-wide-only', textContent: '\u00a0value' }),
  );
  if (controlsEl) controlsEl.appendChild(findBtn);
  const picker = createHierarchyPicker({
    mainEl: document.querySelector?.('.wave-main') || null, headerEl, viewEl, controlsEl,
    getSelection: () => selection, isFatal: () => fatal, onToggleSignal: (name) => handleToggleSignal(name),
    onToggleVisibility: () => { applyColumns(); if (isReady() && currentWidth() !== requestedWidth) fetchWindow(currentWidth()); },
  });
  const help = createShortcutHelp(controlsEl);
  // Row indexes are valid only while the drawn rows are the pending selection's rows.
  const rowsEditable = () => Boolean(committed) && committed.seq === selSeq;
  const pickedRows = () => (rowsEditable() && rowPick.seq === committed.seq ? rowPick.rows : new Set());
  const markRows = () => {
    const picked = pickedRows();
    for (const el of [...namesEl.children, ...valuesEl.children]) {
      if (el.dataset.row === undefined) continue;
      const sel = String(picked.has(Number(el.dataset.row)));
      if (el.dataset.selected !== sel) {
        el.dataset.selected = sel;
        el.setAttribute('aria-selected', sel);
      }
    }
    if (shown) renderWaveform(canvasEl.getContext('2d'), shown, getPalette(), picked);
  };
  const menuEl = Object.assign(document.createElement('div'), { id: 'wave-row-menu', className: 'wave-row-menu', hidden: true });
  menuEl.setAttribute('role', 'menu');
  const choiceBtns = [];
  for (const [field, choices] of ROW_CHOICES) {
    const head = Object.assign(document.createElement('div'), { className: 'wave-row-menu-head', textContent: field === 'radix' ? 'Radix' : 'Color' });
    head.setAttribute('role', 'presentation');
    menuEl.appendChild(head);
    for (const [value, label] of choices) {
      const btn = Object.assign(document.createElement('button'), { id: `wave-row-${field}-${value ?? 'default'}`, type: 'button', textContent: label });
      btn.setAttribute('role', 'menuitemradio');
      btn.addEventListener('click', () => setPickedRows(field, value));
      menuEl.appendChild(btn);
      choiceBtns.push({ btn, field, value });
    }
  }
  const menuItem = (id, text, onClick) => {
    const btn = Object.assign(document.createElement('button'), { id, type: 'button', textContent: text });
    btn.setAttribute('role', 'menuitem');
    btn.addEventListener('click', onClick);
    menuEl.appendChild(btn);
  };
  menuItem('wave-row-previous', 'Previous edge', () => jumpToChange('previous'));
  menuItem('wave-row-next', 'Next edge', () => jumpToChange('next'));
  menuItem('wave-row-find', 'Find value…', () => openFind());
  menuItem('wave-row-move-up', 'Move up', () => movePickedRows(-1));
  menuItem('wave-row-move-down', 'Move down', () => movePickedRows(1));
  menuItem('wave-row-remove', 'Remove', () => removePickedRows());
  document.querySelector('.wave-main').appendChild(menuEl);
  const mk = (tag, props, label = {}) => {
    const el = Object.assign(document.createElement(tag), props);
    for (const [k, v] of Object.entries(label)) el.setAttribute(k, v);
    return el;
  };
  const findEl = mk('div', { id: 'wave-find', className: 'wave-find', hidden: true }, { role: 'search', 'aria-label': 'Find a value on a row' });
  const findRowEl = mk('span', { id: 'wave-find-row', className: 'wave-find-row' });
  const findInputEl = mk('input', { id: 'wave-find-input', className: 'wave-find-input', type: 'text', placeholder: "'hFF, 8'd255, x, z" }, { 'aria-label': 'Value, x or z to find' });
  const findPrevEl = mk('button', { id: 'wave-find-previous', type: 'button', textContent: 'Previous', title: 'Previous (Shift+Enter)' });
  const findNextEl = mk('button', { id: 'wave-find-next', type: 'button', textContent: 'Next', title: 'Next (Enter)' });
  const findCloseEl = mk('button', { id: 'wave-find-close', type: 'button', textContent: '×', title: 'Close (Escape)' }, { 'aria-label': 'Close (Escape)' });
  const findMsgEl = mk('span', { id: 'wave-find-msg', className: 'wave-find-msg', hidden: true }, { role: 'alert' });
  for (const child of [findRowEl, findInputEl, findPrevEl, findNextEl, findCloseEl, findMsgEl]) findEl.appendChild(child);
  document.querySelector('.wave-main').insertBefore(findEl, noticeEl);
  const showFindMsg = (text) => { findMsgEl.textContent = text; findMsgEl.hidden = !text; };
  const closeFind = () => { findEl.hidden = true; showFindMsg(''); findRow = null; };
  // Markers are page state, not part of the selection, so an edit made while a window request is in flight survives its answer.
  const markerMenuEl = Object.assign(document.createElement('div'), { id: 'wave-marker-menu', className: 'wave-marker-menu', hidden: true });
  markerMenuEl.setAttribute('role', 'menu');
  document.querySelector('.wave-main').appendChild(markerMenuEl);
  const setMarkers = (next) => { markers = next; markerMenuEl.hidden = true; redraw(); viewChanged(); };
  const clearRows = () => { rowPick = { seq: 0, rows: new Set(), anchor: null }; menuEl.hidden = true; markRows(); };
  function pickRow(idx, keys) {
    const same = rowPick.seq === committed.seq;
    let rows = new Set(same ? rowPick.rows : []), anchor = same ? rowPick.anchor : null;
    if (keys.shiftKey && anchor !== null) {
      const first = Math.min(anchor, idx);
      rows = new Set(Array.from({ length: Math.abs(idx - anchor) + 1 }, (_, k) => first + k));
    } else {
      if (!keys.ctrlKey && !keys.metaKey) rows = new Set([idx]);
      else if (!rows.delete(idx)) rows.add(idx);
      anchor = idx;
    }
    rowPick = { seq: committed.seq, rows, anchor };
    markRows();
  }
  function removePickedRows() {
    const picked = pickedRows();
    if (!picked.size) return;
    const res = removeRowsFromSelection(selection, picked);
    clearRows();
    if (!res.ok) { rowNotice = res.reason; redraw(); return; }
    picker.showMsg('');
    applySelection(res.selection);
    rowNotice = res.reason; // after applySelection, which clears the previous notice
  }
  // The value every picked row has for `field`, or undefined when they differ.
  function sharedValue(field) {
    const flat = allRows(selection), values = new Set([...pickedRows()].map((i) => flat[i][field] ?? null));
    return values.size === 1 ? [...values][0] : undefined;
  }
  function setPickedRows(field, value) {
    const picked = pickedRows();
    if (!picked.size) return;
    const same = sharedValue(field) === value;
    clearRows();
    if (same) return;
    picker.showMsg('');
    applySelection(setRowsField(selection, picked, field, value));
  }
  function movePickedRows(dir) {
    const picked = pickedRows();
    menuEl.hidden = true;
    const res = picked.size ? moveRowsInSelection(selection, picked, dir) : null;
    if (!res) return;
    applySelection(res.selection);
    rowPick = { seq: selSeq, rows: res.picked, anchor: null };
  }
  const showError = (message) => {
    fatal = true; closeFind(); statusEl.hidden = true; viewEl.hidden = true; headerEl.hidden = true; noticeEl.hidden = true;
    picker.hideAll();
    namesEl.replaceChildren(); valuesEl.replaceChildren(); errorEl.textContent = message; errorEl.hidden = false;
  };
  function rollbackPendingSelection() {
    if (linkController) linkController.abort();
    if (pointController) pointController.abort();
    linkSeq += 1; pointSeq += 1; selSeq += 1; pendingRecordForSeq = null; cursorPending = false;
    if (committed) {
      const oldCommittedSeq = committed.seq;
      selection = committed.sel; activeRecordId = committed.recordId;
      offeredLink = committed.link; offeredLinkSelSeq = offeredLink ? selSeq : 0;
      cursorData = committed.cursorData || null; rowNotice = '';
      cursorDataSelSeq = cursorData ? selSeq : 0;
      if (cursorWindowSelSeq === oldCommittedSeq) cursorWindowSelSeq = selSeq;
      committed = { ...committed, seq: selSeq };
    }
    const owed = refreshOwed; refreshOwed = false;
    if (!owed && (!committed?.link || committed.link.viewKey === shownViewKey())) picker.renderLink(committed?.link || null);
    else viewChanged();
    picker.refresh();
    redraw();
  }
  const viewPayload = (sel) => selectionPayload({ ...sel, markers },  { start: viewStart, end: viewEnd }, cursorTick !== null ? cursorTick : sel.cursor);
  function shownViewKey() { return JSON.stringify(viewPayload(selection)); }
  // The offered link was built from an older view: mark it pending and ask for a fresh one once changes stop.
  function viewChanged() {
    picker.renderLinkPending();
    clearTimeout(linkTimer); linkDue = false;
    linkTimer = setTimeout(() => { linkTimer = null; linkDue = true; flushLinkRefresh(); }, LINK_REFRESH_DELAY_MS);
  }
  // Runs once a refresh is due and the window on screen is final; a mint in flight must not be aborted.
  function flushLinkRefresh() {
    if (!linkDue || fatal || windowBusy || pendingRecordForSeq === selSeq) return;
    linkDue = false;
    if (offeredLink && offeredLink.viewKey === shownViewKey()) picker.renderLink(offeredLink);
    else requestUpdatedLink(selection, selSeq);
  }
  function refreshLinkWhenIdle() { if (linkTimer === null) { linkDue = true; flushLinkRefresh(); } }
  // While it is dragged, the Cursor is drawn under the pointer; the placed tick changes only on release.
  const draggingCursor = () => drag?.mode === 'cursor' && drag.moved;
  const selectionStructureKey = (sel, drawnRows) => {
    if (!sel) return '';
    let i = 0;
    const parts = [];
    for (const r of sel.rows || []) { parts.push(`r:${drawnRows?.[i]?.name ?? r.name}:${r.color || ''}`); i += 1; }
    for (const g of sel.groups || []) {
      parts.push(`g:${g.name}`);
      for (const r of g.rows) { parts.push(`r:${drawnRows?.[i]?.name ?? r.name}:${r.color || ''}`); i += 1; }
    }
    return parts.join('\0');
  };
  const syncNames = (sel, drawnRows) => {
    const key = selectionStructureKey(sel, drawnRows);
    if (key === lastNamesKey) return;
    lastNamesKey = key;
    namesEl.replaceChildren(...labelElements(sel, drawnRows));
  };
  const populateValues = (drawnRows) => {
    const activeSel = committed ? committed.sel : selection;
    const activeCursor = !draggingCursor() && committed && cursorDataSelSeq === committed.seq ? cursorData : null;
    const structKey = selectionStructureKey(activeSel, null);
    if (structKey !== lastValuesKey) {
      lastValuesKey = structKey;
      valueCells = [];
      const items = [];
      let i = 0;
      const makeCell = (idx) => {
        const el = Object.assign(document.createElement('div'), { className: 'wave-value' });
        el.dataset.row = String(idx);
        valueCells.push(el);
        return el;
      };
      for (const _ of activeSel?.rows || []) items.push(makeCell(i++));
      for (const g of activeSel?.groups || []) {
        items.push(Object.assign(document.createElement('div'), { className: 'wave-group', textContent: '' }));
        for (const _ of g.rows) items.push(makeCell(i++));
      }
      valuesEl.replaceChildren(...items);
    }
    for (let idx = 0; idx < valueCells.length; idx += 1) {
      const el = valueCells[idx], row = activeCursor?.rows?.[idx], drawn = drawnRows?.[idx];
      const text = cursorPending ? '…' : (row ? row.value : (drawn?.cursorValue != null ? drawn.cursorValue : '—'));
      const state = row ? valueState(row.bits) : (drawn?.cursorState || '');
      if (el.textContent !== text) { el.textContent = text; el.title = text; }
      if (state) { if (el.dataset.state !== state) el.dataset.state = state; }
      else if (el.dataset.state !== undefined) delete el.dataset.state;
    }
  };
  const onFail = (err) => showError(errorMessage(err));
  const currentWidth = () => Math.max(1, Math.floor(plotEl.clientWidth));
  const splitters = { names: byId('wave-names-splitter'), values: byId('wave-values-splitter') };
  const setColumn = (col, px) => viewEl.style.setProperty(`--wave-${col}-width`, `${px}px`);
  // Apply the stored widths, clamped to this view; the stored preference itself is left as the user set it.
  function applyColumns() {
    const stored = Object.keys(columnPrefs);
    if (!stored.length || !viewEl.clientWidth) return;
    const keep = stored.length === 2 ? null : (columnPrefs.names === undefined ? 'names' : 'values');
    const fit = fitColumns({ names: columnPrefs.names ?? NAMES_AUTO_MIN, values: columnPrefs.values ?? VALUES_DEFAULT }, viewEl.clientWidth, keep);
    for (const col of stored) setColumn(col, fit[col]);
  }
  const tipEl = Object.assign(document.createElement('div'), { id: 'wave-tip', className: 'wave-tip', hidden: true });
  tipEl.setAttribute('role', 'tooltip');
  plotEl.appendChild(tipEl);
  const bandEl = Object.assign(document.createElement('div'), { id: 'wave-zoom-band', className: 'wave-zoom-band', hidden: true });
  const readoutEl = Object.assign(document.createElement('div'), { id: 'wave-zoom-readout', className: 'wave-tip wave-zoom-readout', hidden: true });
  plotEl.appendChild(bandEl); plotEl.appendChild(readoutEl);
  const scrollEl = Object.assign(document.createElement('div'), { id: 'wave-scroll', className: 'wave-scroll' });
  const thumbEl = Object.assign(document.createElement('div'), { className: 'wave-scroll-thumb' });
  plotEl.appendChild(scrollEl);
  let shown = null;
  const hideTip = () => { if (!tipEl.hidden) tipEl.hidden = true; };
  function fetchCursor(tick) {
    const target = committed || { sel: selection, seq: selSeq, recordId: activeRecordId };
    const cSeq = ++cursorSeq;
    cursorBusy = true;
    fetch(buildCursorRequest(target.sel, tick, `${viewId}-cursor`, target.recordId), { cache: 'no-store' }).then((r) => readResponse(r, parseWindowJson))
      .then((d) => { if (cSeq !== cursorSeq || (committed && target.seq !== committed.seq)) return; cursorBusy = false; if (!fatal) { cursorWindow = d; cursorWindowSelSeq = target.seq; redraw(); } })
      .catch((e) => { if (cSeq !== cursorSeq || (committed && target.seq !== committed.seq)) return; cursorBusy = false; if (fatal) return; if (e?.status !== 409) cursorErr = `Cursor at tick ${tick}: could not read exact values (${e?.message || e}).`; redraw(); });
  }
  // Follows the wanted window, not the drawn one, so the thumb keeps up with the pointer.
  function drawScroll() {
    if (!shown) return;
    const w = currentWidth(), total = traceBound(latestInfo.end_tick), thumb = scrollThumb(viewStart, viewEnd, latestInfo.end_tick, w);
    thumbEl.style.left = `${thumb.left}px`; thumbEl.style.width = `${thumb.width}px`;
    const inside = markers.filter((m) => BigInt(m.tick) <= BigInt(latestInfo.end_tick));
    const scrollKey = `${w}|${total}|${shown.cursor ? shown.cursor.tick : ''}|${inside.map((m) => m.tick).join(',')}`;
    if (scrollKey === lastScrollKey) return;
    lastScrollKey = scrollKey;
    const tickEl = (kind, tick) => {
      const el = Object.assign(document.createElement('div'), { className: 'wave-scroll-tick' });
      el.dataset.kind = kind;
      el.style.left = `${Math.max(0, Math.min(w - SCROLL_TICK_WIDTH, tickToX(BigInt(tick), 0n, total, w) - SCROLL_TICK_WIDTH / 2))}px`;
      return el;
    };
    scrollEl.replaceChildren(thumbEl, ...inside.map((m) => tickEl('marker', m.tick)), ...(shown.cursor ? [tickEl('cursor', shown.cursor.tick)] : []));
  }
  const cancelScheduledRedraw = () => {
    if (rafId !== null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(rafId);
    rafId = null;
  };
  const scheduleRedraw = () => {
    if (!isReady()) return;
    if (typeof requestAnimationFrame !== 'function') { redraw(); return; }
    if (rafId !== null) return;
    rafId = requestAnimationFrame(() => { rafId = null; redraw(); });
  };
  function redraw() {
    cancelScheduledRedraw();
    if (!isReady()) return;
    const activeSel = committed ? committed.sel : selection;
    const placed = draggingCursor() ? tickAt(drag.at) : cursorTick;
    const effSel = { ...activeSel, markers, ...(placed !== null ? { cursor: placed.toString() } : {}) };
    const validCursorWindow = committed && cursorWindowSelSeq === committed.seq ? cursorWindow : null;
    const cWin = placed !== null ? null : validCursorWindow;
    const viewport = { start: viewStart, end: viewEnd };
    const ctx = canvasEl.getContext('2d');
    ctx.font = MONO_FONT;
    const measure = (text) => ctx.measureText(text).width;
    let width = currentWidth();
    let drawing = buildDrawing(latestInfo, latestWindow, width, effSel, cWin, measure, viewport, rowCache);
    cornerEl.textContent = latestInfo.time_unit || 'ticks'; cornerEl.style.height = `${drawing.headerHeight}px`;
    if (valuesHeadEl) valuesHeadEl.style.height = `${drawing.headerHeight}px`;
    syncNames(effSel, drawing.rows);
    populateValues(drawing.rows);
    traceEl.textContent = latestInfo.trace_name || activeSel.trace.split(/[\\/]/).pop();
    traceEl.title = activeSel.trace;
    traceCopyEl.textContent = '⧉';
    rangeEl.textContent = drawing.range;
    cursorEl.textContent = drawing.cursor ? `Cursor: ${drawing.cursor.label}` : '';
    cursorEl.title = drawing.cursor ? `Tick ${drawing.cursor.tick} (${drawing.cursor.exact})` : '';
    const mtKey = drawing.markerTimes.map((t) => `${t.text}\t${t.title}`).join('\0');
    if (mtKey !== lastMarkerTimesKey) {
      lastMarkerTimesKey = mtKey;
      markerTimesEl.replaceChildren(...drawing.markerTimes.map((t) => Object.assign(document.createElement('span'), { className: 'wave-marker-time', textContent: t.text, title: t.title })));
    }
    zoomInBtn.disabled = false; zoomOutBtn.disabled = false; fitBtn.disabled = false; findBtn.disabled = false;
    showNotices([...parseNotices, ...drawing.notices, ...(cursorErr ? [cursorErr] : []), ...(rowNotice ? [rowNotice] : [])]);
    headerEl.hidden = false; statusEl.hidden = true; viewEl.dataset.state = 'ready';
    const postWidth = currentWidth();
    // The page changed the plot's width itself (wider names, a released splitter): ask for that width once.
    if (postWidth !== requestedWidth && !windowBusy && !colDrag) fetchWindow(postWidth);
    if (postWidth !== width) { width = postWidth; drawing = buildDrawing(latestInfo, latestWindow, width, effSel, cWin, measure, viewport, rowCache); }
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    const pw = Math.round(drawing.width * dpr), ph = Math.round(drawing.height * dpr);
    if (canvasEl.width !== pw || canvasEl.height !== ph) {
      canvasEl.width = pw; canvasEl.height = ph;
      canvasEl.style.width = `${drawing.width}px`; canvasEl.style.height = `${drawing.height}px`;
    }
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    shown = drawing;
    markRows();
    drawScroll();
    hideTip();
    if (drag?.interval) showZoom();
    if (placed === null && drawing.cursor?.needsExact && !validCursorWindow && !cursorBusy && !cursorErr && !windowBusy) fetchCursor(drawing.cursor.tick);
  }
  traceCopyEl?.addEventListener('click', () => {
    const activeSel = committed ? committed.sel : selection;
    copyText(activeSel.trace).then((outcome) => { traceCopyEl.textContent = outcome; });
  });
  // Asks for the newest wanted window, viewStart to viewEnd. One request runs per selection: while it does, a
  // pan, zoom or resize only moves what is wanted, and the answer (or the failure) then asks for that.
  function fetchWindow(width) {
    drawScroll();
    const target = queryTarget();
    if (windowBusy && target.seq === requestedSeq) return;
    if (windowBusy) windowController.abort();
    const ctrl = (windowController = new AbortController()), seq = ++windowSeq, asked = { start: viewStart, end: viewEnd };
    const moved = () => viewStart !== asked.start || viewEnd !== asked.end;
    // A width still being dragged is fetched once, on release.
    const outdated = () => moved() || (!colDrag && currentWidth() !== width);
    requestedWidth = width; requestedSeq = target.seq; windowBusy = true;
    fetch(buildRequests(target.sel, width, viewId, asked, target.recordId).windowUrl, { cache: 'no-store', signal: ctrl.signal })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => {
        if (fatal || seq !== windowSeq) return;
        const more = outdated();
        if (!moved()) { viewStart = BigInt(data.start); viewEnd = BigInt(data.end); }
        windowBusy = false; latestWindow = data;
        const sameCommit = Boolean(committed && committed.seq === target.seq);
        if (!sameCommit) { cursorWindow = null; cursorWindowSelSeq = 0; cursorErr = null; cursorBusy = false; cursorSeq += 1; }
        const nextRec = target.seq === selSeq ? activeRecordId : target.recordId;
        const nextLink = target.seq === selSeq && offeredLinkSelSeq === selSeq ? offeredLink : (sameCommit ? committed.link : null);
        const nextCursorData = cursorDataSelSeq === target.seq ? cursorData : (sameCommit ? committed.cursorData : null);
        committed = { sel: target.sel, seq: target.seq, recordId: nextRec, link: nextLink, cursorData: nextCursorData };
        // Before the drawing, which asks for more only when no window request runs.
        if (more) fetchWindow(currentWidth());
        clearTransientError(); redraw();
        if (jumpLanding && !more) { const { tick } = jumpLanding; jumpLanding = null; placeJumpCursor(tick); }
        flushLinkRefresh();
      })
      .catch((err) => {
        if (fatal || seq !== windowSeq || (err && err.name === 'AbortError')) return;
        windowBusy = false;
        if (outdated()) { fetchWindow(currentWidth()); return; }
        jumpLanding = null;
        if (isReady()) {
          viewStart = BigInt(latestWindow.start); viewEnd = BigInt(latestWindow.end);
          if (committed && target.seq !== committed.seq) rollbackPendingSelection();
          else redraw();
          showTransientError(err); flushLinkRefresh();
        } else onFail(err);
      })
      .finally(() => { if (windowController === ctrl) windowController = null; });
  }
  const navigateTo = (next) => {
    if (!isReady() || (next.start === viewStart && next.end === viewEnd)) return;
    jumpLanding = null;
    viewStart = next.start; viewEnd = next.end; fetchWindow(currentWidth()); scheduleRedraw(); viewChanged();
  };
  // Zooms around the Cursor while the wanted window holds it, else around `ratio` of the plot's width.
  const zoomView = (ratio, factor) => {
    const cursor = shown.cursor && BigInt(shown.cursor.tick), inView = cursor !== null && cursor >= viewStart && cursor <= viewEnd;
    const anchor = inView ? Number(cursor - viewStart) / Number(viewEnd - viewStart) : ratio;
    navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, anchor, factor));
  };
  const keyActions = {
    pan: (dir, big) => navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, dir * ((viewEnd - viewStart) / (big ? 2n : 5n) || 1n))),
    panToEnd: (toEnd) => navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, toEnd ? traceBound(latestInfo.end_tick) : -viewStart)),
    zoom: (factor) => zoomView(0.5, factor),
    fit: () => navigateTo(fitWindow(latestInfo.end_tick)),
    removeRows: () => removePickedRows(),
    jump: (direction) => jumpToChange(direction),
    moveRows: (dir) => movePickedRows(dir),
    // Escape closes the topmost layer only: a zoom or Cursor drag first, then the help, then the Marker menu, then the find bar, then the row selection.
    escape: () => {
      if (drag?.mode === 'zoom' || drag?.mode === 'cursor') { const undone = drag; endDrag(undone.pointerId); showUndone(undone); } else if (help.isOpen()) help.close(); else if (!markerMenuEl.hidden) markerMenuEl.hidden = true;
      else if (findRow !== null) closeFind(); else clearRows();
    },
    toggleHelp: () => help.toggle(),
  };
  function placeCursor(tick) {
    if (!isReady()) return;
    const target = queryTarget();
    cursorTick = tick; cursorData = null; cursorPending = true; redraw();
    if (pointController) pointController.abort();
    const ctrl = (pointController = new AbortController()), seq = ++pointSeq;
    fetch(buildPointRequest(target.sel, tick, viewId, target.recordId), { cache: 'no-store', signal: ctrl.signal })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => {
        if (fatal || seq !== pointSeq || (target.seq !== selSeq && (!committed || target.seq !== committed.seq))) return;
        cursorPending = false; cursorData = data; cursorDataSelSeq = target.seq;
        if (committed && committed.seq === target.seq) committed = { ...committed, cursorData: data };
        clearTransientError(); redraw();
      })
      .catch((err) => {
        if (fatal || seq !== pointSeq || (err && err.name === 'AbortError') || (target.seq !== selSeq && (!committed || target.seq !== committed.seq))) return;
        cursorPending = false; cursorData = null; populateValues(); markRows(); showTransientError(err);
      })
      .finally(() => { if (pointController === ctrl) pointController = null; });
  }
  function placeJumpCursor(tick) {
    const before = shownViewKey();
    placeCursor(tick);
    if (shownViewKey() !== before) viewChanged();
  }
  function jumpToChange(direction) {
    if (!isReady()) return;
    const picked = [...pickedRows()];
    if (picked.length !== 1) { rowNotice = JUMP_ONE_ROW_NOTICE; redraw(); return; }
    const row = allRows(committed.sel)[picked[0]];
    seekRow(row, direction, 'change', `${direction} change of "${row.name}"`);
  }
  function openFind() {
    menuEl.hidden = true;
    if (!isReady()) return;
    const picked = [...pickedRows()];
    if (picked.length !== 1) { rowNotice = FIND_ONE_ROW_NOTICE; redraw(); return; }
    if (rowNotice) { rowNotice = ''; redraw(); }
    findRow = allRows(committed.sel)[picked[0]].name;
    findRowEl.textContent = findRow; findEl.hidden = false; showFindMsg(''); findInputEl.focus();
  }
  function findValue(direction) {
    const text = findInputEl.value.trim(), row = isReady() ? allRows(committed.sel).find((r) => r.name === findRow) : null;
    if (!text || !row) return;
    // A row edit still loading answers the old selection, which seekRow would drop without a word.
    if (committed.seq !== selSeq) { showFindMsg('The view is still updating; try again in a moment.'); return; }
    showFindMsg('');
    // The answer shows only while the bar still names this row: a delayed refusal must not land on another row's search.
    const refused = (msg) => { if (findRow === row.name) showFindMsg(msg); };
    // A bare x or z is not a B-Wave literal; 'hx and 'hz match any value with an X or Z bit.
    seekRow(row, direction, /^[xz]$/i.test(text) ? `'h${text}` : text, `${direction} occurrence of ${text} on "${row.name}"`, refused);
  }
  findEl.addEventListener('keydown', (e) => {
    e.stopPropagation();
    if (e.key === 'Escape') closeFind();
    else if (e.key === 'Enter' && e.target === findInputEl) { e.preventDefault(); findValue(e.shiftKey ? 'previous' : 'next'); }
  });
  findPrevEl.addEventListener('click', () => findValue('previous'));
  findNextEl.addEventListener('click', () => findValue('next'));
  findCloseEl.addEventListener('click', () => closeFind());
  function seekRow(row, direction, match, what, refused = null) {
    if (draggingCursor()) return; // the drag is the newer placement
    const target = committed;
    // The cursor the last drawing placed, else the window's edge the jump moves away from.
    const from = shown && shown.cursor ? BigInt(shown.cursor.tick) : (direction === 'next' ? viewStart : viewEnd);
    if (jumpController) jumpController.abort();
    const ctrl = (jumpController = new AbortController()), seq = ++jumpSeq;
    jumpLanding = null;
    if (rowNotice) { rowNotice = ''; redraw(); }
    fetch(buildJumpRequest(target.sel, row, from, direction, viewId, match), { cache: 'no-store', signal: ctrl.signal })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => {
        if (fatal || seq !== jumpSeq || !committed || committed.seq !== target.seq || target.seq !== selSeq) return;
        if (!data.change) {
          rowNotice = `No ${what} ${direction === 'next' ? 'after' : 'before'} tick ${from}.`;
          redraw();
        } else if (data.change.tick >= viewStart && data.change.tick <= viewEnd) {
          // A window still answering (an earlier jump's pan) may fail and roll back: land after it answers.
          if (windowBusy) jumpLanding = { tick: data.change.tick }; else placeJumpCursor(data.change.tick);
        } else {
          const tick = data.change.tick, span = viewEnd - viewStart;
          navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, tick - span / 2n - viewStart));
          jumpLanding = { tick };
        }
      })
      .catch((err) => {
        if (fatal || seq !== jumpSeq || (err && err.name === 'AbortError')) return;
        if (refused && err && err.status === 400) refused(errorMessage(err)); else showTransientError(err);
      })
      .finally(() => { if (jumpController === ctrl) jumpController = null; });
  }
  function requestUpdatedLink(targetSel, targetSelSeq) {
    if (linkController) linkController.abort();
    const ctrl = (linkController = new AbortController()), seq = ++linkSeq;
    const body = viewPayload(targetSel), viewKey = JSON.stringify(body);
    fetch(buildLinkRequest(targetSel.worktree), {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), cache: 'no-store', signal: ctrl.signal,
    })
      .then((res) => readResponse(res, JSON.parse))
      .then((data) => {
        if (fatal || seq !== linkSeq || targetSelSeq !== selSeq) return;
        if (!data || typeof data.url !== 'string' || !data.url.startsWith('/waveform?')) {
          throw new Error('The Dashboard server answered with an invalid waveform link.');
        }
        const fullUrl = new URL(data.url, location.href).href;
        const link = { url: data.url, fullUrl, record: data.record || null, viewKey };
        const current = viewKey === shownViewKey(), showNow = current && !windowBusy;
        if (current) { offeredLink = link; offeredLinkSelSeq = targetSelSeq; refreshOwed = false; }
        if (showNow) picker.renderLink(link);
        if (pendingRecordForSeq === targetSelSeq) {
          pendingRecordForSeq = null; activeRecordId = data.record || null;
          fetchWindow(currentWidth());
          if (cursorTick !== null) placeCursor(cursorTick);
        } else {
          if (data.record) activeRecordId = data.record;
          if (committed && committed.seq === targetSelSeq) {
            committed = { ...committed, link, recordId: data.record || committed.recordId };
          }
        }
        if (!showNow) refreshLinkWhenIdle();
      })
      .catch((err) => {
        if (fatal || seq !== linkSeq || targetSelSeq !== selSeq || (err && err.name === 'AbortError')) return;
        if (pendingRecordForSeq === targetSelSeq) {
          rollbackPendingSelection(); showTransientError(err);
        } else if (viewKey === shownViewKey()) {
          offeredLink = null; offeredLinkSelSeq = 0;
          picker.renderLinkError(err);
        } else refreshLinkWhenIdle();
      })
      .finally(() => { if (linkController === ctrl) linkController = null; });
  }
  function handleToggleSignal(signalName) {
    if (!isReady()) return;
    const res = toggleSignalInSelection(selection, signalName);
    if (!res.ok) { picker.showMsg(res.reason); return; }
    picker.showMsg('');
    applySelection(res.selection);
  }
  function applySelection(next) {
    selection = next; selSeq += 1; rowNotice = ''; jumpLanding = null; clearRows();
    if (findRow !== null && !allRows(next).some((r) => r.name === findRow)) closeFind();
    cursorWindow = null; cursorWindowSelSeq = 0; cursorErr = null; cursorBusy = false; cursorSeq += 1;
    picker.renderLinkPending();
    refreshOwed = linkTimer !== null || linkDue || refreshOwed;
    clearTimeout(linkTimer); linkTimer = null; linkDue = false;
    picker.refresh();
    const targetSelSeq = selSeq;
    const inlineUrl = buildRequests(selection, currentWidth(), viewId, { start: viewStart, end: viewEnd }, null).windowUrl;
    if (inlineUrl.length > MAX_INLINE_QUERY_LEN) {
      if (windowController) windowController.abort();
      if (pointController) pointController.abort();
      windowSeq += 1; windowBusy = false; pointSeq += 1; cursorPending = false;
      if (committed) { cursorData = committed.cursorData || null; cursorDataSelSeq = cursorData ? committed.seq : 0; redraw(); }
      pendingRecordForSeq = targetSelSeq;
      requestUpdatedLink(selection, targetSelSeq);
    } else {
      pendingRecordForSeq = null; activeRecordId = null;
      fetchWindow(currentWidth());
      if (cursorTick !== null) placeCursor(cursorTick);
      requestUpdatedLink(selection, targetSelSeq);
    }
  }
  const endDrag = (pid) => {
    // Clear the drag first: releasing capture can fire lostpointercapture synchronously, which must not finish it again.
    drag = null; delete canvasEl.dataset.dragging; bandEl.hidden = true; readoutEl.hidden = true;
    if (canvasEl.hasPointerCapture && canvasEl.hasPointerCapture(pid)) canvasEl.releasePointerCapture(pid);
  };
  // Draws the dragged interval (held in ticks) against the window drawn now, in the ruler's display unit.
  function showZoom() {
    const [ws, we, w] = [BigInt(shown ? shown.start : latestWindow.start), BigInt(shown ? shown.end : latestWindow.end), shown.width];
    const { start, end } = drag.interval, edge = (t) => tickToX(t < ws ? ws : (t > we ? we : t), ws, we, w);
    const [x0, x1] = [edge(start), edge(end)], bandW = Math.max(1, x1 - x0);
    const scale = timeScale(latestInfo.time_unit, we - ws), f = (t) => scale.format(t, scale.readout);
    Object.assign(bandEl.style, { left: `${x0}px`, width: `${bandW}px`, height: `${shown.height}px` });
    // Measured shown and at the left edge, so its width is neither zero nor squeezed by the right edge.
    readoutEl.textContent = `${f(start)} – ${f(end)} (length ${f(end - start)})`;
    readoutEl.style.left = '0px'; readoutEl.hidden = false; bandEl.hidden = false;
    readoutEl.style.left = `${Math.max(0, Math.min(x0, w - (Number(readoutEl.offsetWidth) || 0)))}px`;
    readoutEl.style.top = `${shown.headerHeight + 2}px`;
  }
  const canvasPoint = (e) => {
    const box = canvasEl.getBoundingClientRect ? canvasEl.getBoundingClientRect() : { left: 0, top: 0 };
    return { x: e.clientX - box.left, y: e.clientY - box.top };
  };
  function showTip(e) {
    const { x, y } = canvasPoint(e);
    const grab = drag ? drag.mode : (shown && grabAt(shown, x, y));
    const grabVal = String(grab === 'marker' || grab === 'cursor');
    if (canvasEl.dataset.grab !== grabVal) canvasEl.dataset.grab = grabVal;
    const text = !drag && shown ? denseTipAt(shown, x, y) : null;
    if (text === null) { hideTip(); return; }
    if (text !== lastTipText || tipEl.hidden) {
      // Measured at the left edge so its width is not squeezed by the right one.
      tipEl.textContent = text; tipEl.style.left = '0px'; tipEl.hidden = false;
      lastTipText = text;
      lastTipDims = [Number(tipEl.offsetWidth) || 0, Number(tipEl.offsetHeight) || 0];
    }
    const [tw, th] = lastTipDims;
    tipEl.style.left = `${Math.max(0, Math.min(x + 12, shown.width - tw))}px`;
    // Below the pointer only when it fits both the canvas and the visible window.
    const fits = y + 12 + th <= shown.height && e.clientY + 12 + th <= window.innerHeight;
    tipEl.style.top = `${fits ? y + 12 : Math.max(0, y - 12 - th)}px`;
  }

  // An undone Cursor drag leaves the pointer where it was: refresh the shape shown there.
  const showUndone = ({ at }) => { redraw(); if (at) showTip(at); };
  function startSelection(sel, notices) {
    selection = sel; parseNotices = notices; selSeq += 1; activeRecordId = recordId; committed = null; pendingRecordForSeq = null;
    viewStart = BigInt(selection.start); viewEnd = BigInt(selection.end);
    markers = (selection.markers || []).map((m) => ({ name: m.name, tick: String(m.tick) }));
    showNotices(parseNotices); syncNames(selection, null);
    populateValues(null);
    picker.start(selection);
    applyColumns();
    const initialWidth = currentWidth();
    fetch(buildRequests(selection, initialWidth, viewId, null, activeRecordId).infoUrl, { cache: 'no-store' })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => { if (!fatal) { latestInfo = data; redraw(); } })
      .catch((err) => { if (!fatal) onFail(err); });
    fetchWindow(initialWidth);
  }
  let parsed;
  try { parsed = parsePageUrl(location.pathname + location.search); } catch (err) { showError(err.message); return; }
  if (parsed.recordRef) {
    recordId = parsed.recordRef.record;
    fetch(buildRecordRequest(parsed.recordRef.worktree, recordId), { cache: 'no-store' })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => {
        if (fatal) return;
        if (!data || !data.selection) { showError('View record response was incomplete.'); return; }
        const notices = data.trace_changed ? ['The trace changed since this view was made.'] : [];
        startSelection(data.selection, notices);
      })
      .catch((err) => { if (!fatal) onFail(err); });
  } else {
    startSelection(parsed.selection, parsed.notices);
  }

  canvasEl.addEventListener('wheel', (e) => {
    if (!isReady() || !e.deltaY) return;
    e.preventDefault();
    zoomView(canvasPoint(e).x / currentWidth(), e.deltaY < 0 ? 0.5 : 2);
  }, { passive: false });
  zoomInBtn.addEventListener('click', () => { if (isReady()) keyActions.zoom(0.5); });
  zoomOutBtn.addEventListener('click', () => { if (isReady()) keyActions.zoom(2); });
  fitBtn.addEventListener('click', () => { if (isReady()) keyActions.fit(); });
  findBtn.addEventListener('click', openFind);
  canvasEl.addEventListener('pointermove', showTip);
  canvasEl.addEventListener('pointerleave', hideTip);
  const clampTick = (raw) => { const max = BigInt(latestInfo.end_tick); return raw < 0n ? 0n : (raw > max ? max : raw); };
  const drawnBounds = () => (shown ? [shown.start, shown.end] : [latestWindow.start, latestWindow.end]);
  const tickAt = (e) => { const [s, en] = drawnBounds(); return clampTick(xToTick(canvasPoint(e).x, s, en, currentWidth())); };
  // A click or a Cursor drag is the newer placement: a jump still answering or waiting for its pan must not overwrite it.
  const dropJump = () => { if (jumpController) jumpController.abort(); jumpSeq += 1; jumpLanding = null; };
  canvasEl.addEventListener('pointerdown', (e) => {
    if (!isReady() || e.button !== 0 || drag) return; // a second contact cannot replace the drag in progress
    markerMenuEl.hidden = true;
    const { x, y } = canvasPoint(e), top = flagsAt(shown, x, y).at(-1), onRuler = y >= shown.markerHeight && y < shown.headerHeight;
    const grab = e.shiftKey ? null : grabAt(shown, x, y), zoom = !grab && (onRuler || e.shiftKey), w = currentWidth();
    const [ds, de] = drawnBounds();
    drag = {
      pointerId: e.pointerId, startX: e.clientX, startRange: { start: viewStart, end: viewEnd }, width: w, moved: false,
      mode: grab || (zoom ? 'zoom' : 'pan'), index: top ? top.part.index : -1, onFlag: Boolean(top),
      shift: Boolean(e.shiftKey), interval: null,
      startTick: zoom ? xToTick(x, ds, de, w) : null,
    };
    if (canvasEl.setPointerCapture) canvasEl.setPointerCapture(e.pointerId);
  });
  window.addEventListener('pointermove', (e) => {
    if (!drag || e.pointerId !== drag.pointerId) return;
    const dx = e.clientX - drag.startX;
    if (!drag.moved && Math.abs(dx) < DRAG_THRESHOLD_PX) return;
    if (drag.mode === 'cursor' && !drag.moved) dropJump();
    drag.moved = true; canvasEl.dataset.dragging = drag.mode === 'zoom' ? 'zoom' : 'true';
    hideTip();
    if (drag.mode === 'marker') { const at = tickAt(e).toString(); markers = markers.map((m, i) => (i === drag.index ? { ...m, tick: at } : m)); scheduleRedraw(); return; }
    if (drag.mode === 'cursor') { drag.at = e; scheduleRedraw(); return; }
    if (drag.mode === 'zoom') {
      const [ds, de] = drawnBounds();
      const tick = xToTick(canvasPoint(e).x, ds, de, currentWidth());
      drag.interval = intervalWindow(drag.startTick, tick, latestInfo.end_tick);
      showZoom();
      return;
    }
    navigateTo(panWindow(drag.startRange.start, drag.startRange.end, latestInfo.end_tick, dragDeltaTicks(dx, drag.startRange.start, drag.startRange.end, drag.width)));
  });
  // A moved Marker drag stays where it was dropped, and the link follows; an interrupted Cursor drag is undone.
  const finishDrag = (e, ended) => {
    if (!drag || e.pointerId !== drag.pointerId) return;
    const done = drag;
    endDrag(e.pointerId);
    if (done.mode === 'marker') { if (done.moved) viewChanged(); return; }
    if (!ended) { showUndone(done); return; }
    if (done.interval) { navigateTo(done.interval); return; }
    if ((done.moved && done.mode !== 'cursor') || done.onFlag || !isReady()) return;
    const tick = tickAt(e);
    if (done.shift) { setMarkers([...markers, { name: nextMarkerName(markers), tick: tick.toString() }]); return; }
    dropJump();
    placeJumpCursor(tick);
  };
  window.addEventListener('pointerup', (e) => finishDrag(e, true));
  window.addEventListener('pointercancel', (e) => finishDrag(e, false));
  canvasEl.addEventListener('lostpointercapture', (e) => finishDrag(e, false));
  // Ticks are display only: a press is placed by where it lands on the track, not by the element under it.
  scrollEl.addEventListener('pointerdown', (e) => {
    if (!isReady() || e.button !== 0) return;
    const w = currentWidth(), x = canvasPoint(e).x, end = latestInfo.end_tick, thumb = scrollThumb(viewStart, viewEnd, end, w);
    if (thumb.width === w) return; // the whole trace is in view: nowhere to pan
    if (x < thumb.left || x >= thumb.left + thumb.width) navigateTo(panWindow(viewStart, viewEnd, end, xToTick(x, 0n, traceBound(end), w) - (viewEnd - viewStart) / 2n - viewStart));
    scrollDrag = { pointerId: e.pointerId, startX: e.clientX, start: viewStart, end: viewEnd, free: w - thumb.width, moved: false };
    if (scrollEl.setPointerCapture) scrollEl.setPointerCapture(e.pointerId);
  });
  window.addEventListener('pointermove', (e) => {
    if (!scrollDrag || e.pointerId !== scrollDrag.pointerId) return;
    const { start, end, free } = scrollDrag, dx = e.clientX - scrollDrag.startX;
    if (!scrollDrag.moved && Math.abs(dx) < DRAG_THRESHOLD_PX) return;
    scrollDrag.moved = true;
    navigateTo(panWindow(start, end, latestInfo.end_tick, dragDeltaTicks(-dx, end - start, traceBound(latestInfo.end_tick), free)));
  });
  const finishScroll = (e) => { if (e.pointerId === scrollDrag?.pointerId) scrollDrag = null; };
  window.addEventListener('pointerup', finishScroll);
  window.addEventListener('pointercancel', finishScroll);
  scrollEl.addEventListener('lostpointercapture', finishScroll);
  function finishColumnDrag(pointerId) {
    if (!colDrag || pointerId !== colDrag.pointerId) return;
    const { col, width } = colDrag;
    delete splitters[col].dataset.dragging; delete viewEl.dataset.resizing;
    colDrag = null;
    if (width !== undefined) { columnPrefs[col] = width; writeColumns(columnPrefs); }
    redraw(); // fetches once at the final plot width; the view and its link are unchanged
  }
  for (const col of ['names', 'values']) {
    const handle = splitters[col], other = col === 'names' ? 'values' : 'names';
    handle.addEventListener('pointerdown', (e) => {
      if (e.button !== 0 || colDrag) return;
      e.preventDefault();
      colDrag = { col, other, pointerId: e.pointerId, startX: e.clientX, startWidth: handle.parentNode.offsetWidth, otherWidth: splitters[other].parentNode.offsetWidth, width: undefined };
      if (handle.setPointerCapture) handle.setPointerCapture(e.pointerId);
      handle.dataset.dragging = 'true'; viewEl.dataset.resizing = 'true';
    });
    handle.addEventListener('lostpointercapture', (e) => finishColumnDrag(e.pointerId));
  }
  window.addEventListener('pointermove', (e) => {
    if (!colDrag || e.pointerId !== colDrag.pointerId) return;
    const { col, other } = colDrag;
    colDrag.width = fitColumns({ [col]: colDrag.startWidth + e.clientX - colDrag.startX, [other]: colDrag.otherWidth }, viewEl.clientWidth, other)[col];
    setColumn(col, colDrag.width);
    hideTip(); scheduleRedraw();
  });
  window.addEventListener('pointerup', (e) => finishColumnDrag(e.pointerId));
  window.addEventListener('pointercancel', (e) => finishColumnDrag(e.pointerId));
  const rowCell = (e) => e.target.closest('.wave-label, .wave-value');
  // Shift-click extends the row selection; the browser would extend its text selection over the values.
  document.addEventListener('mousedown', (e) => { if (e.shiftKey && rowCell(e)) e.preventDefault(); });
  document.addEventListener('click', (e) => {
    if (!e.target.closest('#wave-help, #wave-help-popover')) help.close();
    const cell = rowCell(e);
    if (!e.target.closest('.wave-row-menu')) menuEl.hidden = true;
    if (!e.target.closest('.wave-marker-menu')) markerMenuEl.hidden = true;
    if (cell) { if (rowsEditable()) pickRow(Number(cell.dataset.row), e); }
    // A canvas click places the cursor and a scroll bar click pans, so both keep the selection.
    else if (!e.target.closest('.wave-row-menu, .wave-help, .wave-find, .wave-splitter, .wave-scroll, button, input, a, canvas')) clearRows();
  });
  function openMarkerMenu(hits, e) {
    const items = hits.flatMap(({ flag }) => flag.parts).map((part) => {
      const item = Object.assign(document.createElement('button'), { type: 'button', textContent: `Remove Marker ${part.name}` });
      item.setAttribute('role', 'menuitem');
      item.addEventListener('click', () => setMarkers(markers.filter((_, i) => i !== part.index)));
      return item;
    });
    menuEl.hidden = true;
    markerMenuEl.replaceChildren(...items); markerMenuEl.hidden = false;
    markerMenuEl.style.left = `${Math.max(0, Math.min(e.clientX, window.innerWidth - markerMenuEl.offsetWidth))}px`;
    markerMenuEl.style.top = `${Math.max(0, Math.min(e.clientY, window.innerHeight - markerMenuEl.offsetHeight))}px`;
  }
  document.addEventListener('contextmenu', (e) => {
    const { x, y } = canvasPoint(e), hits = e.target === canvasEl && shown ? flagsAt(shown, x, y) : [];
    markerMenuEl.hidden = true;
    if (hits.length) { e.preventDefault(); openMarkerMenu(hits, e); return; }
    const cell = rowCell(e);
    if (!cell || !rowsEditable()) { menuEl.hidden = true; return; }
    e.preventDefault();
    const idx = Number(cell.dataset.row);
    if (!pickedRows().has(idx)) pickRow(idx, {});
    for (const { btn, field, value } of choiceBtns) btn.setAttribute('aria-checked', String(sharedValue(field) === value));
    menuEl.hidden = false;
    menuEl.style.left = `${Math.max(0, Math.min(e.clientX, window.innerWidth - menuEl.offsetWidth))}px`;
    menuEl.style.top = `${Math.max(0, Math.min(e.clientY, window.innerHeight - menuEl.offsetHeight))}px`;
  });
  const isTyping = (t) => {
    const tag = t && t.tagName ? t.tagName.toUpperCase() : '';
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(t && t.isContentEditable);
  };
  window.addEventListener('keydown', (e) => {
    if (!isReady() || e.ctrlKey || e.metaKey) return;
    const entry = SHORTCUTS.find((x) => x.keys?.includes(e.key) && Boolean(x.alt) === e.altKey);
    if (!entry || (!entry.whileTyping && isTyping(e.target))) return;
    // A key that also works while typing keeps the browser's own handling (Escape clears a search box).
    if (!entry.whileTyping) e.preventDefault();
    entry.run(keyActions, e);
  });

  window.addEventListener('booley-theme-change', () => { cachedPalette = null; redraw(); });
  window.addEventListener('resize', () => {
    if (fatal || !selection) return;
    applyColumns();
    const nextWidth = currentWidth();
    if (nextWidth !== requestedWidth) fetchWindow(nextWidth);
    scheduleRedraw();
  });
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    parseViewUrl, parsePageUrl, buildRecordRequest, buildRequests, buildCursorRequest, buildPointRequest, parseWindowJson,
    zoomWindow, panWindow, fitWindow, intervalWindow, xToTick, fitColumns, buildDrawing, renderWaveform, readPalette,
    MAX_VIEW_ROWS, MAX_INLINE_QUERY_LEN, buildJumpRequest, buildScopeRequest, buildLinkRequest,
    selectionPayload, toggleSignalInSelection, signalDisplayName, filterLoadedScopes,
  };
} else { boot(); }
