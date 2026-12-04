(function () {
  'use strict';

  var POLL_MS = 3000;
  var STORAGE_KEY = 'booley.dashboard.results-open';
  var FAILED = ['FAILED', 'ERROR'];
  var PASSED = 'PASSED';

  var headerEl = document.getElementById('worktree-header');
  var switchEl = document.getElementById('worktree-switch');
  var statusEl = document.getElementById('worktree-status');
  var statsEl = document.getElementById('worktree-stats');
  var live = document.getElementById('live');
  var results = document.getElementById('results');
  var worktree = new URLSearchParams(location.search).get('worktree') || '';
  var lastHeader = null;
  var lastStatus = null;
  var lastResultsKey = null;
  var openCards = Object.create(null);
  var resultsOpen = false;
  try {
    resultsOpen = localStorage.getItem(STORAGE_KEY) === 'true';
  } catch (e) {
    resultsOpen = false;
  }

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function pad(n) {
    return n < 10 ? '0' + n : String(n);
  }

  function formatBytes(n) {
    var gib = 1024 * 1024 * 1024;
    return n >= gib ? (n / gib).toFixed(1) + ' GiB' : (n / (1024 * 1024)).toFixed(1) + ' MiB';
  }

  // Mirrors `booley.runtime.timefmt.format_duration`; an unknown duration shows nothing.
  function formatDuration(seconds) {
    if (seconds === null) {
      return '';
    }
    if (seconds <= 0) {
      return '0s';
    }
    if (seconds < 1) {
      return seconds.toFixed(1) + 's';
    }
    var s = Math.floor(seconds);
    if (s >= 86400) {
      return Math.floor(s / 86400) + 'd ' + pad(Math.floor((s % 86400) / 3600)) + 'h';
    }
    if (s >= 3600) {
      return Math.floor(s / 3600) + 'h ' + pad(Math.floor((s % 3600) / 60)) + 'm';
    }
    if (s >= 60) {
      return Math.floor(s / 60) + 'm ' + pad(s % 60) + 's';
    }
    return s + 's';
  }

  // A value the record does not have (no target, no end time) leaves its part out.
  function part(text) {
    if (text === null || text === '') {
      return '';
    }
    return '<span>' + escapeHtml(text) + '</span>';
  }

  function memoryText(r) {
    if (r.memory_bytes === null) {
      return 'unknown';
    }
    if (r.memory_limit_bytes === null) {
      return formatBytes(r.memory_bytes) + ' (no limit)';
    }
    return formatBytes(r.memory_bytes) + ' of ' + formatBytes(r.memory_limit_bytes);
  }

  function admissionText(a) {
    if (a.memory_budget_bytes === null) {
      return 'Memory Budget unavailable: ' + (a.memory_budget_unavailable || 'unknown');
    }
    var text = 'Memory Budget ' + formatBytes(a.memory_budget_bytes) + ' · ' +
      formatBytes(a.reserved_bytes) + ' reserved · ' + a.running_jobs + ' running · ' +
      a.queued_jobs + ' queued';
    return a.running_alone ? text + ' · a Job runs alone' : text;
  }

  var STATUS_PILL = {
    measured: 'pill-success',
    measuring: 'pill-info',
    unmet: 'pill-warning',
    error: 'pill-destructive',
    unmeasured: 'pill-neutral',
    reviewed: 'pill-success',
  };

  function statusItemHtml(item, label) {
    var cls = STATUS_PILL[item.state] || 'pill-neutral';
    var link = item.report_url ?
      '<a class="status-link" href="' + escapeHtml(item.report_url) +
      '" aria-label="Open ' + label + '">Report</a>' : '';
    return '<span class="status-item"><span class="pill ' + cls + ' status-pill">' +
      escapeHtml(item.text) + '</span>' + link + '</span>';
  }

  function renderHeader(h) {
    var key = h.worktree + '\0' + (h.branch === null ? '' : h.branch);
    if (key !== lastHeader) {
      lastHeader = key;
      var branchCls = h.branch === null ? 'wt-branch muted' : 'wt-branch';
      var branchText = escapeHtml(h.branch === null ? 'detached HEAD' : h.branch);
      var pathText = escapeHtml(h.worktree);
      headerEl.innerHTML = '<span class="' + branchCls + '">' + branchText + '</span>' +
        '<span class="wt-path mono" title="' + pathText + '">' + pathText + '</span>';
    }
    switchEl.hidden = !(h.worktree_count > 1);
    var statusHtml = (h.measurement ? statusItemHtml(h.measurement, 'Measurement Report') : '') +
      (h.review ? statusItemHtml(h.review, 'Review Report') : '');
    if (statusHtml !== lastStatus) {
      lastStatus = statusHtml;
      statusEl.innerHTML = statusHtml;
      statusEl.hidden = statusHtml === '';
    }
    var r = h.resources;
    var cpu = r.cpu_percent === null ? 'measuring' : Math.round(r.cpu_percent) + '%';
    var disk = r.disk_free_bytes === null ? 'unknown' : formatBytes(r.disk_free_bytes) + ' free';
    statsEl.innerHTML = '<div class="stats-row">' + part('CPU ' + cpu) +
      part('Memory ' + memoryText(r)) + part('Disk ' + disk) + '</div>' +
      '<div class="stats-admission muted">' + escapeHtml(admissionText(h.admission)) + '</div>';
    statsEl.hidden = false;
  }

  var NOW_STYLE = {
    running: ['pill-info', ' is-running'],
    queued: ['pill-warning', ' is-queued'],
  };

  function hasVal(v) { return v !== null && v !== undefined && v !== ''; }
  function metaRow(label, value, mono) {
    if (!hasVal(value)) return '';
    return '<dt>' + escapeHtml(label) + '</dt><dd' + (mono ? ' class="mono"' : '') + '>' + escapeHtml(value) + '</dd>';
  }
  function argsText(args) {
    if (!args || !args.length) return '';
    return args.filter(function (a) { return a && a.label && a.value; })
      .map(function (a) { return a.label + ': ' + a.value; }).join(' · ');
  }
  function liveResText(r, full) {
    if (!r) return '';
    var parts = [];
    if (hasVal(r.cpu_percent)) {
      parts.push(full ? 'CPU ' + r.cpu_percent.toFixed(1) + '% (1 core)' : 'CPU ' + Math.round(r.cpu_percent) + '%');
    }
    if (hasVal(r.memory_bytes)) parts.push((full ? 'Memory ' : '') + formatBytes(r.memory_bytes));
    if (full && hasVal(r.peak_memory_bytes)) parts.push('Peak ' + formatBytes(r.peak_memory_bytes));
    return parts.join(' · ');
  }
  var SEMANTIC_CLASS = { fail: 'sem-fail', attention: 'sem-warn', warn: 'sem-warn', pass: 'sem-pass', unknown: 'sem-muted' };
  function semanticClass(s) { return typeof s === 'string' && Object.prototype.hasOwnProperty.call(SEMANTIC_CLASS, s) ? SEMANTIC_CLASS[s] : ''; }
  function metricText(v) { return v === null || v === undefined || (typeof v === 'number' && !Number.isFinite(v)) ? '' : String(v); }
  function metricsHtml(metrics) {
    if (!Array.isArray(metrics) || !metrics.length) return '';
    var items = metrics.map(function (m) {
      if (!m || typeof m !== 'object') return '';
      var label = metricText(m.label).trim(), value = metricText(m.value);
      if (!label || !value) return '';
      var sem = semanticClass(m.semantic);
      return '<span class="metric-chip' + (sem ? ' ' + sem : '') + '"><span class="metric-label">' +
        escapeHtml(label) + '</span><span class="metric-value mono">' + escapeHtml(value) + '</span></span>';
    }).filter(Boolean);
    return items.length ? '<div class="card-metrics">' + items.join('') + '</div>' : '';
  }
  function factsHtml(facts) {
    if (!Array.isArray(facts) || !facts.length) return '';
    var items = facts.map(function (f) {
      if (!f || typeof f !== 'object') return '';
      var raw = metricText(f.label), label = raw.trim(), value = metricText(f.value);
      if (!label || !value) return '';
      var indent = raw.length > raw.replace(/^\s+/, '').length, sem = semanticClass(f.semantic);
      var dtCls = (indent ? 'fact-indent' : '') + (sem ? (indent ? ' ' : '') + sem : '');
      return '<dt' + (dtCls ? ' class="' + dtCls + '"' : '') + '>' + escapeHtml(label) +
        '</dt><dd class="mono' + (sem ? ' ' + sem : '') + '">' + escapeHtml(value) + '</dd>';
    }).filter(Boolean);
    return items.length ? '<dl class="job-facts-grid">' + items.join('') + '</dl>' : '';
  }
  function cardKey(job) { return job.card_key || job.run_id || ''; }
  function detailsHtml(key, rowsHtml, factsSectionHtml) {
    var body = (factsSectionHtml || '') + (rowsHtml ? '<dl class="job-meta-grid">' + rowsHtml + '</dl>' : '');
    if (!body) return '';
    var openAttr = key && openCards[key] ? ' open' : '';
    var idAttr = key ? ' data-card-key="' + escapeHtml(key) + '"' : '';
    return '<details class="job-details"' + idAttr + openAttr + '><summary class="job-details-summary">' +
      '<span class="chev" aria-hidden="true">&#9656;</span>Details</summary>' + body + '</details>';
  }

  function queueHtml(row) {
    if (row.queue_position === null && !row.queue_detail) return '';
    var pos = row.queue_position === null ? '' : '<span class="queue-pos">position ' + escapeHtml(row.queue_position) + '</span>';
    var detail = row.queue_detail ? '<span class="queue-detail">' + escapeHtml(row.queue_detail) + '</span>' : '';
    return '<div class="card-queue">' + pos + detail + '</div>';
  }

  function nowHtml(rows) {
    return '<h2>Now</h2>' + rows.map(function (row) {
      var style = NOW_STYLE[row.state] || ['pill-neutral', ''];
      var target = row.target ? '<span class="mono target">' + escapeHtml(row.target) + '</span>' : '';
      var elapsed = formatDuration(row.elapsed_s);
      var when = elapsed ? '<span class="card-when mono muted">' + escapeHtml(elapsed) + '</span>' : '';
      var liveRes = row.state === 'running' ? liveResText(row.resources, false) : '';
      var resHtml = liveRes ? '<span class="live-res mono">' + escapeHtml(liveRes) + '</span>' : '';
      var meta = metaRow('Run ID', row.run_id, true) + metaRow('EDA tool', row.eda_tool, true) +
        metaRow('Arguments', argsText(row.args), true) + metaRow('Started', row.started_text, false) +
        metaRow('Resources', liveResText(row.resources, true), true);
      return '<article class="card job-card' + style[1] + '"><div class="card-hd"><span class="pill ' +
        style[0] + '">' + escapeHtml(row.state) + '</span><strong class="flow-name">' +
        escapeHtml(row.flow) + '</strong><span class="mono handle">' + escapeHtml(row.handle) +
        '</span>' + target + when + '</div>' + queueHtml(row) +
        '<div class="card-meta muted"><span class="owner">' + escapeHtml(row.owner) + '</span>' +
        part(row.stage) + resHtml + '</div>' + detailsHtml(cardKey(row), meta) + '</article>';
    }).join('');
  }

  function isSafeCardUrl(url) {
    if (typeof url !== 'string' || url.charAt(0) !== '/' || url.indexOf('//') === 0 || /[\x00-\x1f\x7f\\]/.test(url)) return false;
    if (typeof URL === 'function' && location && location.origin) {
      try { return new URL(url, location.origin).origin === location.origin; } catch (_err) { return false; }
    }
    return true;
  }

  function linkAnchor(cls, label, url) {
    if (!isSafeCardUrl(url) || !hasVal(label)) return '';
    return '<a class="' + cls + '" href="' + escapeHtml(url) + '">' + escapeHtml(label) + '</a>';
  }

  function cardLinksHtml(job) {
    var items = [];
    if (job.report_url) items.push(linkAnchor('card-link report-link', 'Report', job.report_url));
    if (Array.isArray(job.links)) {
      job.links.forEach(function (item) {
        if (!item || typeof item !== 'object') return;
        if (isSafeCardUrl(item.url) && typeof item.label === 'string' && item.label) {
          var kind = typeof item.kind === 'string' && /^[a-z0-9-]+$/.test(item.kind) ? ' card-link-' + item.kind : '';
          items.push('<a class="card-link' + kind + '" href="' + escapeHtml(item.url) + '">' + escapeHtml(item.label) + '</a>');
          return;
        }
        if (typeof item.note === 'string' && item.note) {
          items.push('<span class="card-link-note">' + escapeHtml(item.note) + '</span>');
        }
      });
    }
    items = items.filter(Boolean);
    return items.length ? '<div class="card-links">' + items.join('') + '</div>' : '';
  }

  function resultCardHtml(job) {
    var failed = FAILED.indexOf(job.result) !== -1;
    var passed = job.result.indexOf(PASSED) === 0;
    var pill = failed ? 'pill-destructive' :
      job.result === PASSED ? 'pill-success' :
      passed ? 'pill-warning' : 'pill-neutral';
    var cls = failed ? ' failed' : passed ? ' passed' : '';
    var target = job.target ? '<span class="mono target">' + escapeHtml(job.target) + '</span>' : '';
    var duration = formatDuration(job.duration_s);
    var when = duration ? '<span class="card-when mono muted">' + escapeHtml(duration) + '</span>' : '';
    var headline = job.headline ? '<div class="card-headline">' + escapeHtml(job.headline) + '</div>' : '';
    var ended = job.ended_text ? '<span class="ended">' + escapeHtml(job.ended_text) + '</span>' : '';
    var unread = job.unread ? '<span class="pill pill-neutral unread-pill">unread</span>' : '';
    var r = job.resources;
    var meta = metaRow('Run ID', job.run_id, true) +
      metaRow('Exit code', hasVal(job.exit_code) ? String(job.exit_code) : '', true) +
      metaRow('EDA tool', job.eda_tool, true) + metaRow('Arguments', argsText(job.args), true) +
      metaRow('Started', job.started_text, false) + metaRow('Ended', job.ended_text, false) +
      metaRow('Read', job.read_text, false) +
      metaRow('CPU time', r && hasVal(r.cpu_s) ? formatDuration(r.cpu_s) : '', true) +
      metaRow('Peak memory', r && hasVal(r.peak_rss_bytes) ? formatBytes(r.peak_rss_bytes) + ' (largest process)' : '', true);
    return '<article class="card job-card' + cls + '">' +
      '<div class="card-hd"><span class="pill ' + pill + ' result">' + escapeHtml(job.result) +
      '</span><strong class="flow-name">' + escapeHtml(job.flow) +
      '</strong><span class="mono handle">' + escapeHtml(job.handle) + '</span>' +
      target + when + '</div>' + headline + metricsHtml(job.metrics) +
      '<div class="card-meta muted"><span class="owner">' + escapeHtml(job.owner) + '</span>' +
      ended + unread + '</div>' + cardLinksHtml(job) + detailsHtml(cardKey(job), meta, factsHtml(job.facts)) + '</article>';
  }

  function resultsInner(r) {
    var passCls = r.passed > 0 ? 'pill-success' : 'pill-neutral';
    var failCls = r.failed > 0 ? 'pill-destructive' : 'pill-neutral';
    return '<summary class="results-summary"><span class="chev" aria-hidden="true">&#9656;</span>' +
      '<span>Results</span><span class="muted results-count">(' + r.jobs.length + ')</span>' +
      '<span class="results-pills"><span class="pill ' + passCls + '">' + r.passed + ' passed</span>' +
      '<span class="pill ' + failCls + '">' + r.failed + ' failed</span></span></summary>' +
      r.jobs.map(resultCardHtml).join('');
  }

  function writeResults(resultsData) {
    var key = resultsData && resultsData.jobs.length ? JSON.stringify(resultsData) : '';
    if (key === lastResultsKey) return;
    lastResultsKey = key;
    results.innerHTML = key === '' ? '' :
      '<details id="results-section"' + (resultsOpen ? ' open' : '') + '>' + resultsInner(resultsData) + '</details>';
  }

  function showSnapshot(s) {
    var alive = Object.create(null);
    s.now.concat(s.results.jobs).forEach(function (j) { var k = cardKey(j); if (k) alive[k] = true; });
    Object.keys(openCards).forEach(function (id) { if (!alive[id]) delete openCards[id]; });
    renderHeader(s.header);
    var empty = s.now.length === 0 && s.results.jobs.length === 0;
    live.innerHTML = empty ?
      '<p class="muted empty-state">No Jobs have run in this worktree yet.</p>' :
      (s.now.length ? nowHtml(s.now) : '');
    writeResults(s.results);
  }

  function showError(message) {
    lastHeader = null;
    lastStatus = null;
    headerEl.innerHTML = '<span class="brand">Booley Dashboard</span>';
    switchEl.hidden = true;
    statusEl.innerHTML = '';
    statusEl.hidden = true;
    statsEl.innerHTML = '';
    statsEl.hidden = true;
    live.innerHTML = '<div class="error">' + escapeHtml(message) + '</div>';
    writeResults(null);
  }

  function handleCardToggle(event) {
    var t = event.target;
    if (!t || !t.dataset || !t.dataset.cardKey) return;
    if (t.open) openCards[t.dataset.cardKey] = true;
    else delete openCards[t.dataset.cardKey];
  }
  live.addEventListener('toggle', handleCardToggle, true);
  results.addEventListener('toggle', function (event) {
    var target = event.target;
    if (!target) return;
    if (target.dataset && target.dataset.cardKey) { handleCardToggle(event); return; }
    if (target.id !== 'results-section') return;
    resultsOpen = Boolean(target.open);
    try {
      localStorage.setItem(STORAGE_KEY, resultsOpen ? 'true' : 'false');
    } catch (e) {
      // Storage is blocked: the state lasts until the page closes.
    }
  }, true);

  function poll() {
    fetch('/api/snapshot?' + new URLSearchParams({ worktree: worktree }), { cache: 'no-store' })
      .then(function (response) {
        return response.json().then(function (body) {
          if (response.ok) {
            showSnapshot(body);
          } else {
            showError(body.error);
          }
        }, function () {
          showError('The Dashboard server answered HTTP ' + response.status + ' without an error message.');
        });
      })
      .catch(function (err) {
        showError('The Dashboard server did not answer: ' + (err && err.message ? err.message : err));
      })
      .then(function () {
        setTimeout(poll, POLL_MS);
      });
  }

  poll();
})();
