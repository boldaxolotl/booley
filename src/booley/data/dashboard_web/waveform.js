'use strict';

const VIEW_PATH = '/waveform';
const INLINE_ONLY_PARAMS = new Set(['trace', 'row', 'group', 'ticks', 'marker', 'bracket', 'cursor']);
const ALLOWED_PARAMS = new Set(['worktree', 'record', ...INLINE_ONLY_PARAMS]);
const RECORD_ID_RE = /^[0-9a-f]{32}$/;
const RADIXES = new Set(['h', 'd', 'b']), COLORS = new Set(['red', 'blue', 'green']);
const TICKS_RE = /^(0|[1-9][0-9]*):(0|[1-9][0-9]*)$/, TICK_RE = /^(0|[1-9][0-9]*)$/, NEG_RE = /^-[1-9][0-9]*$/;
const U64_KEYS = new Set(['start', 'end', 'tick', 'count', 'end_tick']), U64_MAX = 18446744073709551615n;
const AXIS_HEIGHT = 28, MARKER_HEIGHT = 20, GROUP_HEIGHT = 24, ROW_HEIGHT = 32, PAD_Y = 6, DRAG_THRESHOLD_PX = 4;
const MONO_FONT = '11px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';

function singleParam(pairs, key) {
  const values = pairs.filter(([k]) => k === key).map(([, v]) => v);
  if (values.length !== 1) throw new Error(`${key}: must appear exactly once`);
  if (!values[0]) throw new Error(`${key}: must not be empty`);
  return values[0];
}
const optParam = (pairs, key) => { const vs = pairs.filter(([k]) => k === key).map(([, v]) => v); if (vs.length > 1) throw new Error(`${key}: must appear at most once`); return vs[0] ?? null; };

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
const traceBound = (traceEnd) => { const end = BigInt(traceEnd); return end > 1n ? end : 1n; };
const fitWindow = (traceEnd) => ({ start: 0n, end: traceBound(traceEnd) });
function zoomWindow(start, end, traceEnd, anchorRatio, factor) {
  const [s, e, maxEnd] = [BigInt(start), BigInt(end), traceBound(traceEnd)];
  const span = e > s ? e - s : 1n, SCALE = 10000n;
  const anchorNum = BigInt(Math.round(Math.min(1, Math.max(0, Number(anchorRatio) || 0)) * 10000));
  const anchorTick = s + (span * anchorNum + SCALE / 2n) / SCALE;
  const factorNum = BigInt(Math.max(1, Math.round((Number(factor) || 1) * 10000)));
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

function parseWindowJson(text) {
  const quoted = text.replace(/"(?:\\.|[^"\\])*"(?:\s*:\s*(\d+)(?![.eE]))?/g, (m, digits) => (
    digits !== undefined && U64_KEYS.has(m.slice(1, m.indexOf('"', 1)))
      ? `${m.slice(0, m.indexOf(':') + 1)}"${digits}"` : m
  ));
  return JSON.parse(quoted, (key, val) => (
    U64_KEYS.has(key) && typeof val === 'string' && /^\d+$/.test(val) ? BigInt(val) : val
  ));
}

function tickToX(tick, start, end, width) {
  return Number(((tick - start) * BigInt(Math.max(1, Math.round(width * 1024)))) / (end - start)) / 1024;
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
function buildTimeAxis(start, end, timeUnit, width) {
  const [factor, unit] = parseTimeUnit(timeUnit);
  const maxTicks = Math.max(2, Math.floor(width / 90));
  const step = niceStep(end - start, maxTicks);
  const first = start % step === 0n ? start : start + (step - (start % step));
  const ticks = [];
  for (let t = first, i = 0; t <= end && i <= maxTicks + 1; t += step, i += 1) {
    ticks.push({ tick: t.toString(), x: tickToX(t, start, end, width), label: `${t * factor}${unit}` });
  }
  if (ticks.length === 0) {
    for (const t of [start, end]) {
      ticks.push({ tick: t.toString(), x: tickToX(t, start, end, width), label: `${t * factor}${unit}` });
    }
  }
  return ticks;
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

function buildDrawing(info, windowData, width, selection = null, cursorWindow = null) {
  if (selection !== null && typeof selection !== 'object') selection = { cursor: String(selection) };
  const [start, end] = [BigInt(windowData.start), BigInt(windowData.end)];
  if (!(end > start)) throw new Error('window: end tick must exceed start tick');
  const [columns, w] = [Math.max(1, Number(windowData.columns)), Math.max(1, Math.floor(width))];
  const endTick = info?.end_tick != null ? BigInt(info.end_tick) : null;
  const [factor, unit] = parseTimeUnit(info?.time_unit);
  const notices = [], markers = [], groups = [], meta = [];
  for (const m of selection?.markers || []) {
    const t = BigInt(m.tick);
    if (endTick !== null && t > endTick) notices.push(`Marker "${m.name}" at tick ${m.tick} is outside the trace (0–${endTick}).`);
    else if (t >= start && t <= end) markers.push({ name: m.name, tick: t.toString(), x: tickToX(t, start, end, w) });
  }
  const markerHeight = markers.length ? MARKER_HEIGHT : 0, headerHeight = markerHeight + AXIS_HEIGHT;
  let bracket = null, cursor = null, y = headerHeight;
  if (selection?.bracket) { const [bS, bE] = [BigInt(selection.bracket.start), BigInt(selection.bracket.end)], vis = bE > start && bS < end; bracket = { start: bS.toString(), end: bE.toString(), visible: vis, x0: vis ? tickToX(bS < start ? start : bS, start, end, w) : null, x1: vis ? tickToX(bE > end ? end : bE, start, end, w) : null, leftEdge: vis && bS >= start, rightEdge: vis && bE <= end }; }
  if (selection?.cursor != null) { const cT = BigInt(selection.cursor); if (endTick !== null && cT > endTick) notices.push(`Cursor at tick ${selection.cursor} is outside the trace (0–${endTick}).`); else { const vis = cT >= start && cT <= end; cursor = { tick: cT.toString(), label: `${cT * factor}${unit}`, visible: vis, x: vis ? tickToX(cT, start, end, w) : null, needsExact: false }; } }
  for (const r of selection?.rows || []) { meta.push({ y, color: r.color || null, group: null }); y += ROW_HEIGHT; }
  for (const g of selection?.groups || []) { groups.push({ name: g.name, y, height: GROUP_HEIGHT, rowCount: g.rows.length }); y += GROUP_HEIGHT; for (const r of g.rows) { meta.push({ y, color: r.color || null, group: g.name }); y += ROW_HEIGHT; } }
  const rows = (windowData.rows || []).map((r, idx) => {
    const m = meta[idx] || { y: headerHeight + idx * ROW_HEIGHT, color: null, group: null };
    const cv = cursor?.visible ? valueAtTick(r, BigInt(cursor.tick), start, end, columns, cursorWindow, idx) : null;
    if (cv && !cv.exact) cursor.needsExact = true;
    return { ...buildRowDrawing(r, start, end, columns, w), ...m, height: ROW_HEIGHT, cursorValue: cv?.exact ? cv.value : null, cursorState: cv?.exact ? cv.state : null };
  });
  return {
    width: w, height: headerHeight + groups.length * GROUP_HEIGHT + rows.length * ROW_HEIGHT,
    axisHeight: AXIS_HEIGHT, markerHeight, headerHeight, groupHeight: GROUP_HEIGHT, rowHeight: ROW_HEIGHT,
    axis: buildTimeAxis(start, end, info && info.time_unit, w), markers, bracket, cursor, groups, rows, notices,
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

function drawTransitionSegment(ctx, seg, yTop, yBot, p) {
  const w = Math.max(1, seg.x1 - seg.x0);
  ctx.fillStyle = w <= 2 ? p.transition : p.transitionFill;
  ctx.fillRect(seg.x0, yTop, w, yBot - yTop);
  if (w > 2) { ctx.strokeStyle = p.transition; ctx.lineWidth = 1; ctx.strokeRect(seg.x0 + 0.5, yTop + 0.5, w - 1, yBot - yTop - 1); }
}

const strokeX = (x, width) => Math.max(0.5, Math.min(width - 0.5, Math.round(x) + 0.5));
function renderWaveform(ctx, drawing, p) {
  const { width, height, axisHeight, rowHeight, axis, rows } = drawing;
  const mh = drawing.markerHeight || 0, hh = drawing.headerHeight || axisHeight;
  ctx.fillStyle = p.bg; ctx.fillRect(0, 0, width, height);
  if (drawing.bracket?.visible) {
    const b = drawing.bracket;
    ctx.fillStyle = p.bracketFill; ctx.fillRect(b.x0, hh, Math.max(1, b.x1 - b.x0), height - hh);
    ctx.strokeStyle = p.bracketEdge; ctx.lineWidth = 1;
    for (const [edge, ex] of [[b.leftEdge, b.x0], [b.rightEdge, b.x1]]) if (edge) { const lx = strokeX(ex, width); ctx.beginPath(); ctx.moveTo(lx, hh); ctx.lineTo(lx, height); ctx.stroke(); }
  }
  for (const g of drawing.groups || []) { ctx.fillStyle = p.groupBg; ctx.fillRect(0, g.y, width, g.height); ctx.strokeStyle = p.grid; ctx.lineWidth = 1; ctx.beginPath(); ctx.moveTo(0, g.y + g.height - 0.5); ctx.lineTo(width, g.y + g.height - 0.5); ctx.stroke(); }
  ctx.strokeStyle = p.grid; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, hh - 0.5); ctx.lineTo(width, hh - 0.5); ctx.stroke();
  ctx.font = MONO_FONT; ctx.textBaseline = 'middle';
  for (const tick of axis) {
    const x = Math.round(tick.x) + 0.5;
    ctx.strokeStyle = p.grid; ctx.beginPath(); ctx.moveTo(x, hh); ctx.lineTo(x, height); ctx.stroke();
    ctx.strokeStyle = p.axis; ctx.beginPath(); ctx.moveTo(x, hh - 5); ctx.lineTo(x, hh); ctx.stroke();
    ctx.fillStyle = p.axis;
    ctx.textAlign = tick.x < 30 ? 'left' : (tick.x > width - 30 ? 'right' : 'center');
    const tx = tick.x < 30 ? Math.max(2, tick.x) : (tick.x > width - 30 ? Math.min(width - 2, tick.x) : tick.x);
    ctx.fillText(tick.label, tx, mh + axisHeight / 2 - 1);
  }
  rows.forEach((row, idx) => {
    const rowTop = row.y ?? hh + idx * rowHeight, rowBot = rowTop + (row.height || rowHeight);
    ctx.strokeStyle = p.grid; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(0, rowBot - 0.5); ctx.lineTo(width, rowBot - 0.5); ctx.stroke();
    const [yTop, yBot] = [rowTop + PAD_Y, rowBot - PAD_Y], rc = p.colors?.[row.color], rp = rc?.stroke ? { ...p, known: rc.stroke, knownFill: rc.fill } : p;
    row.segments.forEach((seg, i) => {
      if (seg.kind === 'bit') drawBitSegment(ctx, seg, row.segments[i - 1], yTop, yBot, rp);
      else if (seg.kind === 'bus') drawBusSegment(ctx, seg, yTop, yBot, width, rp);
      else drawTransitionSegment(ctx, seg, yTop, yBot, p);
    });
  });
  const byTick = new Map();
  for (const m of drawing.markers || []) (byTick.get(m.tick) || byTick.set(m.tick, { x: m.x, names: [] }).get(m.tick)).names.push(m.name);
  for (const { x, names } of byTick.values()) {
    const lx = strokeX(x, width), label = names.join(', ');
    ctx.save(); ctx.strokeStyle = p.marker; ctx.lineWidth = 1; ctx.setLineDash([4, 3]); ctx.beginPath(); ctx.moveTo(lx, mh); ctx.lineTo(lx, height); ctx.stroke(); ctx.restore();
    const pw = Math.min(width - 4, (ctx.measureText ? ctx.measureText(label).width : label.length * 6.6) + 8), px = Math.max(2, Math.min(width - pw - 2, x - pw / 2));
    ctx.fillStyle = p.markerBg; ctx.fillRect(px, 2, pw, mh - 4); ctx.fillStyle = p.marker; ctx.textAlign = 'center'; ctx.fillText(label, px + pw / 2, mh / 2);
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
    bg: g('--wave-bg'), grid: g('--wave-grid'), axis: g('--wave-axis'), text: g('--wave-text'),
    known: g('--wave-known'), knownFill: g('--wave-known-fill'), x: g('--wave-x'),
    xFill: g('--wave-x-fill'), xText: g('--wave-x-text'), z: g('--wave-z'),
    zFill: g('--wave-z-fill'), transition: g('--wave-transition'), transitionFill: g('--wave-transition-fill'),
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
    if (spec.color) el.dataset.color = spec.color;
    const kids = [Object.assign(document.createElement('span'), { className: 'wave-name', textContent: name })];
    if (drawn?.cursorValue != null) { const v = Object.assign(document.createElement('span'), { className: 'wave-value', textContent: drawn.cursorValue }); if (drawn.cursorState) v.dataset.state = drawn.cursorState; kids.push(v); }
    el.replaceChildren(...kids); return el;
  };
  let i = 0;
  for (const r of sel.rows || []) items.push(rowEl(r, drawnRows?.[i++]));
  for (const g of sel.groups || []) { items.push(Object.assign(document.createElement('div'), { className: 'wave-group', textContent: g.name, title: g.name })); for (const r of g.rows) items.push(rowEl(r, drawnRows?.[i++])); }
  return items;
}
function formatCursorLabel(tick, timeUnit) {
  const t = BigInt(tick);
  const m = typeof timeUnit === 'string' && /^([1-9][0-9]*)([a-zA-Z]+)$/.exec(timeUnit.trim());
  return m ? `Cursor: ${t}t (${t * BigInt(m[1])}${m[2]})` : `Cursor: ${t}t`;
}
function valueState(bits) {
  return bits == null ? 'known' : (/x/i.test(bits) ? 'x' : (/z/i.test(bits) ? 'z' : 'known'));
}
function errorMessage(err) {
  const msg = err && err.message ? err.message : String(err);
  return err && err.isHttpError ? msg : `The Dashboard server did not answer: ${msg}`;
}
function boot() {
  const byId = (id) => document.getElementById(id);
  const [headerEl, statusEl, errorEl, noticeEl, viewEl] = ['wave-header', 'wave-status', 'wave-error', 'wave-notice', 'wave-view'].map(byId);
  const [traceEl, rangeEl, cursorEl] = ['wave-trace', 'wave-range', 'wave-cursor'].map(byId);
  const [zoomInBtn, zoomOutBtn, fitBtn] = ['wave-zoom-in', 'wave-zoom-out', 'wave-fit'].map(byId);
  const [cornerEl, valuesHeadEl, namesEl, valuesEl, plotEl, canvasEl] = ['wave-corner', 'wave-values-head', 'wave-names', 'wave-values', 'wave-plot', 'wave-canvas'].map(byId);
  let fatal = false, latestInfo = null, latestWindow = null, cursorWindow = null, cursorBusy = false, cursorErr = null;
  let requestedWidth = 0, windowSeq = 0, windowBusy = false, windowController = null, selection = null, parseNotices = [], recordId = null;
  let viewStart = 0n, viewEnd = 1n, pointSeq = 0, pointController = null, cursorTick = null, cursorData = null, cursorPending = false, drag = null;
  const viewId = `w-${Math.random().toString(36).slice(2, 10)}`;
  const isReady = () => !fatal && latestInfo !== null && latestWindow !== null;
  const showNotices = (ms) => { noticeEl.hidden = !ms.length; noticeEl.replaceChildren(...ms.map((m) => Object.assign(document.createElement('p'), { textContent: m }))); };
  const clearTransientError = () => { errorEl.textContent = ''; errorEl.hidden = true; };
  const showTransientError = (err) => { errorEl.textContent = errorMessage(err); errorEl.hidden = false; };
  const showError = (message) => {
    fatal = true; statusEl.hidden = true; viewEl.hidden = true; headerEl.hidden = true; noticeEl.hidden = true;
    namesEl.replaceChildren(); valuesEl.replaceChildren(); errorEl.textContent = message; errorEl.hidden = false;
  };
  const populateValues = (drawnRows) => {
    const items = [], rowVal = (idx) => {
      const row = cursorData?.rows?.[idx], drawn = drawnRows?.[idx];
      const text = cursorPending ? '…' : (row ? row.value : (drawn?.cursorValue != null ? drawn.cursorValue : '—'));
      const el = Object.assign(document.createElement('div'), { className: 'wave-value', textContent: text, title: text });
      if (row) el.dataset.state = valueState(row.bits);
      else if (drawn?.cursorState) el.dataset.state = drawn.cursorState;
      return el;
    };
    let i = 0;
    for (const _ of selection?.rows || []) items.push(rowVal(i++));
    for (const g of selection?.groups || []) { items.push(Object.assign(document.createElement('div'), { className: 'wave-group', textContent: '' })); for (const _ of g.rows) items.push(rowVal(i++)); }
    valuesEl.replaceChildren(...items);
  };
  const onFail = (err) => showError(errorMessage(err));
  const currentWidth = () => Math.max(1, Math.floor(plotEl.clientWidth));
  function fetchCursor(tick) {
    cursorBusy = true;
    fetch(buildCursorRequest(selection, tick, `${viewId}-cursor`, recordId), { cache: 'no-store' }).then((r) => readResponse(r, parseWindowJson))
      .then((d) => { cursorBusy = false; if (!fatal) { cursorWindow = d; redraw(); } })
      .catch((e) => { cursorBusy = false; if (fatal) return; if (e?.status !== 409) cursorErr = `Cursor at tick ${tick}: could not read exact values (${e?.message || e}).`; redraw(); });
  }
  function redraw() {
    if (!isReady()) return;
    const effSel = cursorTick !== null ? { ...selection, cursor: cursorTick.toString() } : selection;
    const cWin = cursorTick !== null ? null : cursorWindow;
    let width = currentWidth();
    let drawing = buildDrawing(latestInfo, latestWindow, width, effSel, cWin);
    cornerEl.textContent = latestInfo.time_unit || 'ticks'; cornerEl.style.height = `${drawing.headerHeight}px`;
    if (valuesHeadEl) valuesHeadEl.style.height = `${drawing.headerHeight}px`;
    namesEl.replaceChildren(...labelElements(effSel, drawing.rows));
    populateValues(drawing.rows);
    traceEl.textContent = selection.trace;
    rangeEl.textContent = `${latestWindow.start}:${latestWindow.end}`;
    cursorEl.textContent = cursorTick !== null ? formatCursorLabel(cursorTick, latestInfo.time_unit) : (drawing.cursor ? `cursor: ${drawing.cursor.label}` : '');
    zoomInBtn.disabled = false; zoomOutBtn.disabled = false; fitBtn.disabled = false;
    showNotices([...parseNotices, ...drawing.notices, ...(cursorErr ? [cursorErr] : [])]);
    headerEl.hidden = false; statusEl.hidden = true; viewEl.dataset.state = 'ready';
    const postWidth = currentWidth();
    if (postWidth !== width) { width = postWidth; drawing = buildDrawing(latestInfo, latestWindow, width, effSel, cWin); }
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    canvasEl.width = Math.round(drawing.width * dpr); canvasEl.height = Math.round(drawing.height * dpr);
    canvasEl.style.width = `${drawing.width}px`; canvasEl.style.height = `${drawing.height}px`;
    const ctx = canvasEl.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    renderWaveform(ctx, drawing, readPalette());
    if (cursorTick === null && drawing.cursor?.needsExact && !cursorWindow && !cursorBusy && !cursorErr && !windowBusy) fetchCursor(drawing.cursor.tick);
  }
  function fetchWindow(width) {
    if (windowController) windowController.abort();
    const ctrl = (windowController = new AbortController()), seq = ++windowSeq;
    requestedWidth = width; windowBusy = true;
    fetch(buildRequests(selection, width, viewId, { start: viewStart, end: viewEnd }, recordId).windowUrl, { cache: 'no-store', signal: ctrl.signal })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => {
        if (fatal || seq !== windowSeq) return;
        windowBusy = false; latestWindow = data; viewStart = BigInt(data.start); viewEnd = BigInt(data.end);
        clearTransientError(); redraw();
      })
      .catch((err) => {
        if (fatal || seq !== windowSeq || (err && err.name === 'AbortError')) return;
        windowBusy = false;
        if (isReady()) { viewStart = BigInt(latestWindow.start); viewEnd = BigInt(latestWindow.end); showTransientError(err); }
        else onFail(err);
      })
      .finally(() => { if (windowController === ctrl) windowController = null; });
  }
  const navigateTo = (next) => {
    if (!isReady() || (next.start === viewStart && next.end === viewEnd)) return;
    viewStart = next.start; viewEnd = next.end; fetchWindow(currentWidth());
  };
  function placeCursor(tick) {
    if (!isReady()) return;
    cursorTick = tick; cursorData = null; cursorPending = true; redraw();
    if (pointController) pointController.abort();
    const ctrl = (pointController = new AbortController()), seq = ++pointSeq;
    fetch(buildPointRequest(selection, tick, viewId, recordId), { cache: 'no-store', signal: ctrl.signal })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => { if (!fatal && seq === pointSeq) { cursorPending = false; cursorData = data; clearTransientError(); redraw(); } })
      .catch((err) => {
        if (fatal || seq !== pointSeq || (err && err.name === 'AbortError')) return;
        cursorPending = false; cursorData = null; populateValues(); showTransientError(err);
      })
      .finally(() => { if (pointController === ctrl) pointController = null; });
  }
  const endDrag = (pid) => {
    if (canvasEl.hasPointerCapture && canvasEl.hasPointerCapture(pid)) canvasEl.releasePointerCapture(pid);
    drag = null; delete canvasEl.dataset.dragging;
  };
  const canvasX = (clientX) => clientX - (canvasEl.getBoundingClientRect ? canvasEl.getBoundingClientRect().left : 0);

  function startSelection(sel, notices) {
    selection = sel; parseNotices = notices;
    viewStart = BigInt(selection.start); viewEnd = BigInt(selection.end);
    showNotices(parseNotices); namesEl.replaceChildren(...labelElements(selection, null));
    populateValues(null);
    const initialWidth = currentWidth();
    fetch(buildRequests(selection, initialWidth, viewId, null, recordId).infoUrl, { cache: 'no-store' })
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
    const w = currentWidth();
    navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, canvasX(e.clientX) / w, e.deltaY < 0 ? 0.5 : 2));
  }, { passive: false });
  zoomInBtn.addEventListener('click', () => { if (isReady()) navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, 0.5, 0.5)); });
  zoomOutBtn.addEventListener('click', () => { if (isReady()) navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, 0.5, 2)); });
  fitBtn.addEventListener('click', () => { if (isReady()) navigateTo(fitWindow(latestInfo.end_tick)); });
  canvasEl.addEventListener('pointerdown', (e) => {
    if (!isReady() || e.button !== 0) return;
    drag = { pointerId: e.pointerId, startX: e.clientX, startRange: { start: viewStart, end: viewEnd }, width: currentWidth(), moved: false };
    if (canvasEl.setPointerCapture) canvasEl.setPointerCapture(e.pointerId);
  });
  window.addEventListener('pointermove', (e) => {
    if (!drag || e.pointerId !== drag.pointerId) return;
    const dx = e.clientX - drag.startX;
    if (!drag.moved && Math.abs(dx) < DRAG_THRESHOLD_PX) return;
    drag.moved = true; canvasEl.dataset.dragging = 'true';
    navigateTo(panWindow(drag.startRange.start, drag.startRange.end, latestInfo.end_tick, dragDeltaTicks(dx, drag.startRange.start, drag.startRange.end, drag.width)));
  });
  window.addEventListener('pointerup', (e) => {
    if (!drag || e.pointerId !== drag.pointerId) return;
    const wasDrag = drag.moved;
    endDrag(e.pointerId);
    if (!wasDrag && isReady()) {
      const raw = xToTick(canvasX(e.clientX), latestWindow.start, latestWindow.end, currentWidth());
      const maxTick = BigInt(latestInfo.end_tick);
      placeCursor(raw < 0n ? 0n : (raw > maxTick ? maxTick : raw));
    }
  });
  window.addEventListener('pointercancel', (e) => { if (drag && e.pointerId === drag.pointerId) endDrag(e.pointerId); });
  canvasEl.addEventListener('lostpointercapture', (e) => { if (drag && e.pointerId === drag.pointerId) endDrag(e.pointerId); });
  window.addEventListener('keydown', (e) => {
    if (!isReady() || e.ctrlKey || e.metaKey || e.altKey) return;
    const tag = e.target && e.target.tagName ? e.target.tagName.toUpperCase() : '';
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || (e.target && e.target.isContentEditable)) return;
    const span = viewEnd - viewStart;
    const step = span / (e.shiftKey ? 2n : 5n) || 1n;
    if (e.key === 'ArrowLeft') { e.preventDefault(); navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, -step)); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, step)); }
    else if (e.key === 'Home') { e.preventDefault(); navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, -viewStart)); }
    else if (e.key === 'End') { e.preventDefault(); navigateTo(panWindow(viewStart, viewEnd, latestInfo.end_tick, traceBound(latestInfo.end_tick))); }
    else if (e.key === '+' || e.key === '=') { e.preventDefault(); navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, 0.5, 0.5)); }
    else if (e.key === '-' || e.key === '_') { e.preventDefault(); navigateTo(zoomWindow(viewStart, viewEnd, latestInfo.end_tick, 0.5, 2)); }
    else if (e.key === '0' || e.key === 'f' || e.key === 'F') { e.preventDefault(); navigateTo(fitWindow(latestInfo.end_tick)); }
  });

  const media = matchMedia('(prefers-color-scheme: dark)');
  if (media && media.addEventListener) media.addEventListener('change', () => redraw());
  window.addEventListener('resize', () => {
    if (fatal || !selection) return;
    const nextWidth = currentWidth();
    if (nextWidth !== requestedWidth) fetchWindow(nextWidth);
  });
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = {
    parseViewUrl, parsePageUrl, buildRecordRequest, buildRequests, buildCursorRequest, buildPointRequest, parseWindowJson,
    zoomWindow, panWindow, fitWindow, xToTick, buildDrawing, renderWaveform, readPalette,
  };
} else { boot(); }
