/*
 * Every visitor to a club's own site (auctions/templates/auctions/club_site/base.html).
 *
 * - The menu folds behind a button on a narrow screen.
 * - Someone signed in on the main site is signed in here too: once a visit, the page takes a quick
 *   trip there and back (views/club_site.py: club_site_sso_start with silent=1). Someone who isn't
 *   comes straight back, signed out, and is never asked to sign in. sessionStorage keeps it to once
 *   a visit, so a browser that keeps no cookies can't bounce forever.
 */
(function () {
  var toggle = document.querySelector('[data-menu-open]');
  var menu = document.getElementById('site-menu');
  if (toggle && menu) {
    toggle.addEventListener('click', function () {
      var open = menu.classList.toggle('open');
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
  }

  var silent = document.body.getAttribute('data-silent-sign-in');
  if (!silent || silent.charAt(0) !== '/' || silent.charAt(1) === '/' || navigator.webdriver || /bot|crawl|spider|slurp|preview/i.test(navigator.userAgent)) { return; }
  var key = 'club-site-sign-in-checked';
  try {
    if (window.sessionStorage.getItem(key)) { return; }
    window.sessionStorage.setItem(key, '1');
  } catch (e) {
    return;
  }
  // Only ever a path on this same site.
  var target = new URL(silent, window.location.href);
  if (target.origin !== window.location.origin) { return; }
  window.location.replace(target.href);
})();
