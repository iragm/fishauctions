/*
 * The club website editor on this site (auctions/views/club_site.py).
 *
 * - A new page's address is suggested from its title when the address is still blank.
 * - The theme picker's little pages take the colours as they're picked.
 * - The website's address is checked against other clubs' as it's typed (ClubSiteAddressCheckView).
 */
(function () {
  function slug(text) {
    return (text || '').toLowerCase().normalize('NFKD').replace(/[̀-ͯ]/g, '')
      .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
  }

  // Readable text on a colour: the same rule as club_sites.text_on.
  function textOn(hex) {
    var match = /^#([0-9a-f]{6})$/i.exec(hex || '');
    if (!match) { return '#ffffff'; }
    var n = parseInt(match[1], 16);
    var channels = [(n >> 16) & 255, (n >> 8) & 255, n & 255].map(function (c) {
      c = c / 255;
      return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4);
    });
    var luminance = 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2];
    return luminance > 0.179 ? '#000000' : '#ffffff';
  }

  document.addEventListener('DOMContentLoaded', function () {
    var title = document.getElementById('id_title');
    var path = document.getElementById('id_path');
    if (title && path && path.hasAttribute('data-suggest')) {
      title.addEventListener('blur', function () {
        if (!path.value.trim()) { path.value = slug(title.value); }
      });
    }

    var picker = document.querySelector('.theme-picker');
    var primary = document.getElementById('id_primary_color');
    var accent = document.getElementById('id_accent_color');
    function paint() {
      if (!picker) { return; }
      if (primary) {
        picker.style.setProperty('--site-primary', primary.value);
        picker.style.setProperty('--site-on-primary', textOn(primary.value));
      }
      if (accent) {
        picker.style.setProperty('--site-accent', accent.value);
        picker.style.setProperty('--site-on-accent', textOn(accent.value));
      }
    }
    [primary, accent].forEach(function (input) { if (input) { input.addEventListener('input', paint); } });
    paint();

    var address = document.querySelector('[data-address-check]');
    if (address) {
      var note = document.createElement('div');
      note.className = 'small';
      note.setAttribute('role', 'status');
      address.insertAdjacentElement('afterend', note);
      var timer = null;
      var asked = 0;
      address.addEventListener('input', function () {
        clearTimeout(timer);
        note.textContent = '';
        timer = setTimeout(function () {
          var mine = ++asked;
          var url = address.getAttribute('data-address-check') + '?subdomain=' + encodeURIComponent(address.value);
          fetch(url, { credentials: 'same-origin' }).then(function (response) { return response.json(); }).then(function (data) {
            if (mine !== asked) { return; }
            note.className = 'small ' + (data.ok ? 'text-success' : 'text-danger');
            note.textContent = data.ok ? data.address + ' is free.' : data.problem;
          }).catch(function () {});
        }, 400);
      });
    }
  });
})();
