'use strict';
(function () {
  var STORAGE_KEY = 'booley-dashboard-theme';

  function readTheme() {
    try {
      return window.localStorage.getItem(STORAGE_KEY) === 'light' ? 'light' : 'dark';
    } catch (_err) {
      return 'dark';
    }
  }

  function writeTheme(theme) {
    try {
      window.localStorage.setItem(STORAGE_KEY, theme);
    } catch (_err) {
      // Ignore storage errors (private browsing, restricted storage).
    }
  }

  function currentTheme() {
    var root = document.documentElement;
    return root && root.getAttribute('data-theme') === 'light' ? 'light' : 'dark';
  }

  function toggleButtons() {
    if (typeof document.querySelectorAll !== 'function') return [];
    return document.querySelectorAll('[data-theme-toggle]');
  }

  function syncButtons(theme) {
    var nextLabel = theme === 'light' ? 'Dark' : 'Light';
    var nextTitle = theme === 'light' ? 'Switch to dark theme' : 'Switch to light theme';
    var buttons = toggleButtons();
    for (var i = 0; i < buttons.length; i += 1) {
      var btn = buttons[i];
      btn.textContent = nextLabel;
      btn.setAttribute('title', nextTitle);
      btn.setAttribute('aria-label', nextTitle);
      btn.setAttribute('aria-pressed', theme === 'light' ? 'true' : 'false');
    }
  }

  function applyTheme(theme) {
    var root = document.documentElement;
    if (root) {
      if (theme === 'light') {
        root.setAttribute('data-theme', 'light');
      } else {
        root.removeAttribute('data-theme');
      }
    }
    syncButtons(theme);
  }

  function notify(theme) {
    if (typeof window === 'undefined' || typeof window.dispatchEvent !== 'function') return;
    var evt = typeof CustomEvent === 'function'
      ? new CustomEvent('booley-theme-change', { detail: { theme: theme } })
      : { type: 'booley-theme-change', detail: { theme: theme } };
    window.dispatchEvent(evt);
  }

  function toggleTheme() {
    var next = currentTheme() === 'light' ? 'dark' : 'light';
    writeTheme(next);
    applyTheme(next);
    notify(next);
  }

  function wireButtons() {
    var theme = currentTheme();
    syncButtons(theme);
    var buttons = toggleButtons();
    for (var i = 0; i < buttons.length; i += 1) {
      buttons[i].addEventListener('click', toggleTheme);
    }
  }

  applyTheme(readTheme());
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', wireButtons);
  } else {
    wireButtons();
  }
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    window.addEventListener('storage', function (event) {
      if (!event || event.key !== STORAGE_KEY) return;
      var next = event.newValue === 'light' ? 'light' : 'dark';
      applyTheme(next);
      notify(next);
    });
  }
})();
