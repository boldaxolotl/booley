'use strict';

const VIEW_PATH = '/waveform';
const ALLOWED_PARAMS = new Set(['worktree', 'trace', 'row', 'ticks']);
const RADIXES = new Set(['h', 'd', 'b']);
const TICKS_RE = /^(0|[1-9][0-9]*):(0|[1-9][0-9]*)$/;
const U64_KEYS = new Set(['start', 'end', 'tick', 'count']);
const AXIS_HEIGHT = 28, ROW_HEIGHT = 32, PAD_Y = 6;
const MONO_FONT = '11px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace';

function singleParam(pairs, key) {
  const values = pairs.filter(([k]) => k === key).map(([, v]) => v);
  if (values.length !== 1) throw new Error(`${key}: must appear exactly once`);
  if (!values[0]) throw new Error(`${key}: must not be empty`);
  return values[0];
}

function parseRow(value) {
  const split = value.lastIndexOf('%');
  if (split === -1) throw new Error('row: must be NAME%RADIX');
  const [name, radix] = [value.slice(0, split), value.slice(split + 1)];
  if (!name) throw new Error('row: the signal name must not be empty');
  if (!RADIXES.has(radix)) throw new Error('row: the radix must be one of h, d, b');
  return { name, radix };
}
function parseTicks(value) {
  const m = TICKS_RE.exec(value);
  if (!m) throw new Error('ticks: must be START:END in whole ticks');
  if (m[1].length > 4300 || m[2].length > 4300) throw new Error('ticks: too many digits');
  const [start, end] = [BigInt(m[1]), BigInt(m[2])];
  if (!(start >= 0n && start < end)) throw new Error('ticks: must be START:END with 0 <= START < END');
  return [m[1], m[2]];
}
function parseViewUrl(url) {
  const noHash = url.replace(/^[a-zA-Z][a-zA-Z0-9+.-]*:\/\/[^/?#]*/, '').split('#', 1)[0];
  const qIdx = noHash.indexOf('?');
  if ((qIdx === -1 ? noHash : noHash.slice(0, qIdx)) !== VIEW_PATH) throw new Error(`path: must be ${VIEW_PATH}`);
  const pairs = Array.from(new URLSearchParams(qIdx === -1 ? '' : noHash.slice(qIdx + 1)).entries());
  const unknown = [...new Set(pairs.map(([k]) => k).filter((k) => !ALLOWED_PARAMS.has(k)))].sort();
  if (unknown.length > 0) throw new Error(`${unknown[0]}: not a view URL parameter`);
  const [worktree, trace] = [singleParam(pairs, 'worktree'), singleParam(pairs, 'trace')];
  const [start, end] = parseTicks(singleParam(pairs, 'ticks'));
  const rows = pairs.filter(([k]) => k === 'row').map(([, v]) => parseRow(v));
  if (rows.length === 0) throw new Error('row: at least one row is required');
  return { worktree, trace, rows, start, end };
}

function buildRequests(selection, columns, viewId) {
  const info = new URLSearchParams({ worktree: selection.worktree, trace: selection.trace });
  selection.rows.forEach((r) => info.append('row', r.name));
  const win = new URLSearchParams({ worktree: selection.worktree, trace: selection.trace, view: viewId });
  selection.rows.forEach((r) => win.append('row', `${r.name}%${r.radix}`));
  win.append('ticks', `${selection.start}:${selection.end}`);
  win.append('columns', String(Math.max(1, Math.floor(columns))));
  return { infoUrl: `/api/waveform/info?${info}`, windowUrl: `/api/waveform/window?${win}` };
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
function buildTimeAxis(start, end, timeUnit, width) {
  const match = typeof timeUnit === 'string' && /^([1-9][0-9]*)([a-zA-Z]+)$/.exec(timeUnit.trim());
  const [factor, unit] = match ? [BigInt(match[1]), match[2]] : [1n, 't'];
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

function makeSegment(isBit, x0, x1, val) {
  const b = val.bits;
  const state = b == null ? 'known' : (/x/i.test(b) ? 'x' : (/z/i.test(b) ? 'z' : 'known'));
  if (!isBit) return { kind: 'bus', x0, x1, state, value: val.value };
  const raw = (b || 'x').toLowerCase();
  const level = raw === '0' || raw === '1' || raw === 'x' || raw === 'z' ? raw : state;
  return { kind: 'bit', x0, x1, level, state, value: val.value };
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

function buildDrawing(info, windowData, width) {
  const [start, end] = [BigInt(windowData.start), BigInt(windowData.end)];
  if (!(end > start)) throw new Error('window: end tick must exceed start tick');
  const [columns, w] = [Math.max(1, Number(windowData.columns)), Math.max(1, Math.floor(width))];
  const rows = (windowData.rows || []).map((r) => buildRowDrawing(r, start, end, columns, w));
  return {
    width: w, height: AXIS_HEIGHT + rows.length * ROW_HEIGHT,
    axisHeight: AXIS_HEIGHT, rowHeight: ROW_HEIGHT,
    axis: buildTimeAxis(start, end, info && info.time_unit, w), rows,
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

function renderWaveform(ctx, drawing, p) {
  const { width, height, axisHeight, rowHeight, axis, rows } = drawing;
  ctx.fillStyle = p.bg; ctx.fillRect(0, 0, width, height);
  ctx.strokeStyle = p.grid; ctx.lineWidth = 1;
  ctx.beginPath(); ctx.moveTo(0, axisHeight - 0.5); ctx.lineTo(width, axisHeight - 0.5); ctx.stroke();
  ctx.font = MONO_FONT; ctx.textBaseline = 'middle';
  for (const tick of axis) {
    const x = Math.round(tick.x) + 0.5;
    ctx.strokeStyle = p.grid; ctx.beginPath(); ctx.moveTo(x, axisHeight); ctx.lineTo(x, height); ctx.stroke();
    ctx.strokeStyle = p.axis; ctx.beginPath(); ctx.moveTo(x, axisHeight - 5); ctx.lineTo(x, axisHeight); ctx.stroke();
    ctx.fillStyle = p.axis;
    ctx.textAlign = tick.x < 30 ? 'left' : (tick.x > width - 30 ? 'right' : 'center');
    const tx = tick.x < 30 ? Math.max(2, tick.x) : (tick.x > width - 30 ? Math.min(width - 2, tick.x) : tick.x);
    ctx.fillText(tick.label, tx, axisHeight / 2 - 1);
  }
  rows.forEach((row, idx) => {
    const rowTop = axisHeight + idx * rowHeight, rowBot = rowTop + rowHeight;
    ctx.strokeStyle = p.grid; ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(0, rowBot - 0.5); ctx.lineTo(width, rowBot - 0.5); ctx.stroke();
    const [yTop, yBot] = [rowTop + PAD_Y, rowBot - PAD_Y];
    row.segments.forEach((seg, i) => {
      if (seg.kind === 'bit') drawBitSegment(ctx, seg, row.segments[i - 1], yTop, yBot, p);
      else if (seg.kind === 'bus') drawBusSegment(ctx, seg, yTop, yBot, width, p);
      else drawTransitionSegment(ctx, seg, yTop, yBot, p);
    });
  });
}

function readPalette() {
  const s = getComputedStyle(document.documentElement), g = (n) => s.getPropertyValue(n).trim();
  return {
    bg: g('--wave-bg'), grid: g('--wave-grid'), axis: g('--wave-axis'), text: g('--wave-text'),
    known: g('--wave-known'), knownFill: g('--wave-known-fill'), x: g('--wave-x'),
    xFill: g('--wave-x-fill'), xText: g('--wave-x-text'), z: g('--wave-z'),
    zFill: g('--wave-z-fill'), transition: g('--wave-transition'), transitionFill: g('--wave-transition-fill'),
  };
}
async function readResponse(response, parseBody) {
  const raw = await response.text();
  if (!response.ok) {
    let msg = `The Dashboard server answered HTTP ${response.status} without an error message.`;
    try { const parsed = JSON.parse(raw); if (parsed && typeof parsed.error === 'string' && parsed.error) msg = parsed.error; } catch (_) {}
    throw Object.assign(new Error(msg), { isHttpError: true });
  }
  try { return parseBody(raw); }
  catch (_) { throw Object.assign(new Error('The Dashboard server answered with unreadable JSON.'), { isHttpError: true }); }
}
function boot() {
  const byId = (id) => document.getElementById(id);
  const [headerEl, statusEl, errorEl, viewEl] = ['wave-header', 'wave-status', 'wave-error', 'wave-view'].map(byId);
  const [cornerEl, namesEl, plotEl, canvasEl] = ['wave-corner', 'wave-names', 'wave-plot', 'wave-canvas'].map(byId);
  let fatal = false, latestInfo = null, latestWindow = null, requestedWidth = 0, windowSeq = 0, selection = null;
  const viewId = `w-${Math.random().toString(36).slice(2, 10)}`;
  const showError = (message) => {
    fatal = true; statusEl.hidden = true; viewEl.hidden = true; headerEl.hidden = true;
    namesEl.replaceChildren(); errorEl.textContent = message; errorEl.hidden = false;
  };
  const populateLabels = (names) => {
    namesEl.replaceChildren(...names.map((name) => Object.assign(document.createElement('div'), { className: 'wave-label', textContent: name, title: name })));
  };
  const onFail = (err) => {
    const msg = err && err.message ? err.message : String(err);
    showError(err && err.isHttpError ? msg : `The Dashboard server did not answer: ${msg}`);
  };
  function redraw() {
    if (fatal || !latestInfo || !latestWindow) return;
    const width = Math.max(1, Math.floor(plotEl.clientWidth));
    const drawing = buildDrawing(latestInfo, latestWindow, width);
    const dpr = Math.max(1, window.devicePixelRatio || 1);
    canvasEl.width = Math.round(drawing.width * dpr); canvasEl.height = Math.round(drawing.height * dpr);
    canvasEl.style.width = `${drawing.width}px`; canvasEl.style.height = `${drawing.height}px`;
    const ctx = canvasEl.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    renderWaveform(ctx, drawing, readPalette());
    cornerEl.textContent = latestInfo.time_unit || 'ticks';
    populateLabels(latestWindow.rows.map((r) => r.name));
    headerEl.replaceChildren(
      Object.assign(document.createElement('span'), { className: 'path', textContent: selection.trace }),
      Object.assign(document.createElement('span'), { className: 'muted', textContent: `${selection.start}:${selection.end}` }),
    );
    headerEl.hidden = false; statusEl.hidden = true; viewEl.dataset.state = 'ready';
  }
  function fetchWindow(width) {
    const seq = ++windowSeq; requestedWidth = width;
    fetch(buildRequests(selection, width, viewId).windowUrl, { cache: 'no-store' })
      .then((res) => readResponse(res, parseWindowJson))
      .then((data) => { if (!fatal && seq === windowSeq) { latestWindow = data; redraw(); } })
      .catch((err) => { if (!fatal && seq === windowSeq) onFail(err); });
  }

  try { selection = parseViewUrl(location.pathname + location.search); } catch (err) { showError(err.message); return; }
  populateLabels(selection.rows.map((r) => r.name));
  const initialWidth = Math.max(1, Math.floor(plotEl.clientWidth));
  fetch(buildRequests(selection, initialWidth, viewId).infoUrl, { cache: 'no-store' })
    .then((res) => readResponse(res, JSON.parse))
    .then((data) => { if (!fatal) { latestInfo = data; redraw(); } })
    .catch((err) => { if (!fatal) onFail(err); });
  fetchWindow(initialWidth);

  const media = matchMedia('(prefers-color-scheme: dark)');
  if (media && media.addEventListener) media.addEventListener('change', () => redraw());
  window.addEventListener('resize', () => {
    if (fatal) return;
    const nextWidth = Math.max(1, Math.floor(plotEl.clientWidth));
    if (nextWidth !== requestedWidth) fetchWindow(nextWidth);
  });
}

if (typeof module !== 'undefined' && module.exports) {
  module.exports = { parseViewUrl, buildRequests, parseWindowJson, buildDrawing, renderWaveform, readPalette };
} else { boot(); }
