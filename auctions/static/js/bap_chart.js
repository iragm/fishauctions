/* The breeder award points-over-time line charts (Chart.js v2), on the club page and on a club's website.
   buildBapChart(canvas) reads <canvas id>-data, a JSON script next to it, and draws into the canvas, which
   sits in a box with a height of its own so a phone gets a plot and not a flat line. */
(function () {
  // Blue, orange, purple, teal, pink, brown, gold, cyan, grey, navy: no green or red, which mean "you" and "first".
  var PALETTE = ['#0d6efd', '#fd7e14', '#6f42c1', '#20c997', '#d63384', '#8d6e63', '#b8860b', '#0dcaf0', '#6c757d', '#1f3a93'];
  // The same colours made light, for a dark page: a line or a name in the legend has to stand out from it.
  var PALETTE_ON_DARK = ['#6ea8fe', '#feb272', '#c29ffa', '#79dfc1', '#efadce', '#c4a484', '#ffda6a', '#6edff6', '#adb5bd', '#9ec5fe'];
  var NARROW = 576;

  function darkPage(canvas) {
    for (var node = canvas; node && node.nodeType === 1; node = node.parentElement) {
      var m = getComputedStyle(node).backgroundColor.match(/[\d.]+/g);
      if (m && (m.length < 4 || Number(m[3]) > 0)) { return (0.299 * m[0] + 0.587 * m[1] + 0.114 * m[2]) < 128; }
    }
    return false;
  }
  var NARROW_SERIES = 5;

  function compact(value) {
    return Math.abs(value) >= 1000 ? (value / 1000).toFixed(value % 1000 ? 1 : 0) + 'k' : value;
  }

  window.buildBapChart = function (canvas) {
    var dataEl = document.getElementById(canvas.id + '-data');
    if (!dataEl || typeof Chart === 'undefined') return null;
    canvas.dataset.chartReady = '1';
    var data = JSON.parse(dataEl.textContent);
    var narrow = window.innerWidth < NARROW;
    var spread = canvas.hasAttribute('data-palette');
    var dark = darkPage(canvas);
    var palette = dark ? PALETTE_ON_DARK : PALETTE;
    var ink = getComputedStyle(canvas).color;
    if (spread) {
      // Others come from the server all one blue; give each its own colour. Green (you) and red (first) stay.
      var next = 0;
      data.datasets.forEach(function (set) {
        if (set.borderColor === '#0d6efd') { set.borderColor = palette[next++ % palette.length]; }
      });
      // On a phone only the leaders are drawn, so the legend stays short enough to read.
      if (narrow) { data.datasets = data.datasets.slice(0, NARROW_SERIES); }
    }
    return new Chart(canvas.getContext('2d'), {
      type: 'line',
      data: data,
      options: {
        responsive: true,
        maintainAspectRatio: false,
        legend: {
          position: 'bottom',
          labels: { boxWidth: 10, padding: narrow ? 8 : 12, fontSize: narrow ? 11 : 12, fontColor: ink },
        },
        tooltips: { mode: 'nearest', intersect: false },
        scales: {
          xAxes: [{ ticks: { fontColor: ink, autoSkip: true, maxTicksLimit: narrow ? 5 : 8, maxRotation: 0, minRotation: 0 } }],
          yAxes: [{ ticks: { fontColor: ink, beginAtZero: true, maxTicksLimit: 6, callback: compact } }],
        },
      },
    });
  };
})();
