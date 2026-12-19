(function () {
  var button = document.getElementById('copy-json-btn');
  var source = document.getElementById('raw-json-text');
  var status = document.getElementById('copy-status');
  if (!button || !source) return;
  button.addEventListener('click', function () {
    Promise.resolve().then(function () {
      return navigator.clipboard.writeText(source.textContent || '');
    }).then(function () {
      if (status) status.textContent = 'Copied';
    }).catch(function () {
      if (status) status.textContent = 'Copy failed: select the text below';
    });
  });
})();
