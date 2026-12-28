/* A club website's award leaderboards: tabs for each award, and a "Year to date only" switch. Chart.js v2
   can't size a hidden canvas, so each chart is drawn the first time it is on screen (buildBapChart). */
(function () {
  document.querySelectorAll('[data-awards]').forEach(function (box) {
    var ytd = box.querySelector('[data-ytd]');
    function draw() {
      box.querySelectorAll('canvas[data-palette]').forEach(function (canvas) {
        if (!canvas.dataset.chartReady && canvas.offsetParent !== null && typeof buildBapChart === 'function') {
          buildBapChart(canvas);
        }
      });
    }
    function showPeriod() {
      box.querySelectorAll('[data-period]').forEach(function (part) {
        part.hidden = (part.dataset.period === 'ytd') !== ytd.checked;
      });
      draw();
    }
    box.querySelectorAll('[data-award-tab]').forEach(function (tab) {
      tab.addEventListener('click', function () {
        box.querySelectorAll('[data-award-tab]').forEach(function (other) {
          var on = other === tab;
          other.classList.toggle('active', on);
          other.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        box.querySelectorAll('[data-award]').forEach(function (section) {
          section.hidden = section.dataset.award !== tab.dataset.awardTab;
        });
        draw();
      });
    });
    ytd.addEventListener('change', showPeriod);
    draw();
  });
})();
