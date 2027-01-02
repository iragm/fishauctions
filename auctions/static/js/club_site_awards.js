/* A club website's award leaderboards: tabs for each award, and a "Year to date only" switch. Both are kept
   in the address (?award=hap&period=all) so a link or a reload opens the same board. Chart.js v2 can't size
   a hidden canvas, so each chart is drawn the first time it is on screen (buildBapChart). */
(function () {
  document.querySelectorAll('[data-awards]').forEach(function (box) {
    var ytd = box.querySelector('[data-ytd]');
    var tabs = box.querySelectorAll('[data-award-tab]');
    function draw() {
      box.querySelectorAll('canvas[data-palette]').forEach(function (canvas) {
        if (!canvas.dataset.chartReady && canvas.offsetParent !== null && typeof buildBapChart === 'function') {
          buildBapChart(canvas);
        }
      });
    }
    function remember(name, value) {
      var url = new URL(window.location.href);
      if (value) url.searchParams.set(name, value);
      else url.searchParams.delete(name);
      history.replaceState(history.state, '', url.pathname + url.search + url.hash);
    }
    function showPeriod() {
      box.querySelectorAll('[data-period]').forEach(function (part) {
        part.hidden = (part.dataset.period === 'ytd') !== ytd.checked;
      });
      draw();
    }
    function showAward(tab) {
      tabs.forEach(function (other) {
        var on = other === tab;
        other.classList.toggle('active', on);
        other.setAttribute('aria-selected', on ? 'true' : 'false');
      });
      box.querySelectorAll('[data-award]').forEach(function (section) {
        section.hidden = section.dataset.award !== tab.dataset.awardTab;
      });
      draw();
    }
    tabs.forEach(function (tab, index) {
      tab.addEventListener('click', function () {
        showAward(tab);
        remember('award', index ? tab.dataset.awardTab : '');
      });
    });
    ytd.addEventListener('change', function () {
      showPeriod();
      remember('period', ytd.checked ? '' : 'all');
    });
    var params = new URLSearchParams(window.location.search);
    tabs.forEach(function (tab) {
      if (tab.dataset.awardTab === params.get('award')) showAward(tab);
    });
    if (params.get('period') === 'all') {
      ytd.checked = false;
      showPeriod();
    }
    draw();
  });
})();
