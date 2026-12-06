/*
 * The import page (auctions/templates/auctions/club_site/import.html) while an import runs: every two
 * seconds it asks how it's going (ClubSiteImportProgressView) and lists what has come over, newest last,
 * then reloads for the summary once it's done.
 */
(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var report = document.getElementById('import-report');
    var url = report && report.getAttribute('data-progress-url');
    if (!url) { return; }
    var list = report.querySelector('[data-steps]');
    var files = report.querySelector('[data-files]');
    var lastState = null;
    function tick() {
      fetch(url, { credentials: 'same-origin' }).then(function (response) {
        return response.ok ? response.json() : null;
      }).then(function (data) {
        if (!data) { return; }
        if (list) {
          list.textContent = '';
          data.steps.slice(-15).forEach(function (step) {
            var item = document.createElement('li');
            item.textContent = step;
            list.appendChild(item);
          });
        }
        if (files) { files.textContent = data.files; }
        if (lastState && data.state !== lastState) { window.location.reload(); return; }
        lastState = data.state;
        if (data.done) { window.location.reload(); return; }
        window.setTimeout(tick, 2000);
      }).catch(function () { window.setTimeout(tick, 5000); });
    }
    window.setTimeout(tick, 1500);
  });
})();
