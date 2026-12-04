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
  var lastResults = null;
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

  function nowHtml(rows) {
    return '<h2>Now</h2>' + rows.map(function (row) {
      var style = NOW_STYLE[row.state] || ['pill-neutral', ''];
      var target = row.target ? '<span class="mono target">' + escapeHtml(row.target) + '</span>' : '';
      var elapsed = formatDuration(row.elapsed_s);
      var when = elapsed ? '<span class="card-when mono muted">' + escapeHtml(elapsed) + '</span>' : '';
      var position = row.queue_position === null ? '' : part('position ' + row.queue_position);
      return '<article class="card job-card' + style[1] + '"><div class="card-hd"><span class="pill ' +
        style[0] + '">' + escapeHtml(row.state) + '</span><strong class="flow-name">' +
        escapeHtml(row.flow) + '</strong><span class="mono handle">' + escapeHtml(row.handle) +
        '</span>' + target + when + '</div><div class="card-meta muted"><span class="owner">' +
        escapeHtml(row.owner) + '</span>' + part(row.stage) + position + '</div></article>';
    }).join('');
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
    var ended = job.ended_text ? '<span class="ended">' + escapeHtml(job.ended_text) + '</span>' : '';
    var report = job.report_url ?
      '<a class="report-link" href="' + escapeHtml(job.report_url) + '">Report</a>' : '';
    return '<article class="card job-card' + cls + '">' +
      '<div class="card-hd"><span class="pill ' + pill + ' result">' + escapeHtml(job.result) +
      '</span><strong class="flow-name">' + escapeHtml(job.flow) +
      '</strong><span class="mono handle">' + escapeHtml(job.handle) + '</span>' +
      target + when + '</div>' +
      '<div class="card-meta muted"><span class="owner">' + escapeHtml(job.owner) + '</span>' +
      ended + report + '</div></article>';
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

  function writeResults(inner) {
    if (inner === lastResults) {
      return;
    }
    lastResults = inner;
    results.innerHTML = inner === '' ? '' :
      '<details id="results-section"' + (resultsOpen ? ' open' : '') + '>' + inner + '</details>';
  }

  function showSnapshot(s) {
    renderHeader(s.header);
    var empty = s.now.length === 0 && s.results.jobs.length === 0;
    live.innerHTML = empty ?
      '<p class="muted empty-state">No Jobs have run in this worktree yet.</p>' :
      (s.now.length ? nowHtml(s.now) : '');
    writeResults(s.results.jobs.length ? resultsInner(s.results) : '');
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
    writeResults('');
  }

  results.addEventListener('toggle', function (event) {
    var target = event.target;
    if (!target || target.id !== 'results-section') {
      return;
    }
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
