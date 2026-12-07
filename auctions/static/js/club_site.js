/*
 * Every visitor to a club's own site (auctions/templates/auctions/club_site/base.html), and this site's
 * pages under /a/ on it (base.html draws the same header).
 *
 * - The menu stays on one line. What doesn't fit goes behind the menu button, in the order it was in;
 *   on a phone the whole menu is behind it. In edit mode everything shows, so it can all be dragged.
 * - On a phone a long club name gets smaller to fit, then gives way to the club's short name; its editors
 *   are told, with a link to change the short name.
 * - On this site's pages under /a/, the club's own tools (club_sidebar.html) are reached from this menu,
 *   as "Club tools", instead of from a button of their own.
 * - Someone signed in on the main site is signed in here too: once a visit, the page takes a quick
 *   trip there and back (views/club_site.py: club_site_sso_start with silent=1). Someone who isn't
 *   comes straight back, signed out, and is never asked to sign in. sessionStorage keeps it to once
 *   a visit, so a browser that keeps no cookies can't bounce forever.
 */
(function () {
  var header = document.querySelector('.site-header');
  var toggle = document.querySelector('[data-menu-open]');
  var menu = document.getElementById('site-menu');
  var more = document.querySelector('[data-menu-more]');
  var phone = window.matchMedia('(max-width: 48rem)');
  var name = document.querySelector('.site-name-text');

  // The club's tools, on this site's pages, open from the menu (the sidebar is a drawer below 992px).
  var sidebar = document.getElementById('clubSidebar');
  var account = menu && menu.querySelector('.site-menu-account');
  if (sidebar && account) {
    var tools = document.createElement('li');
    tools.className = 'site-club-tools';
    var open = document.createElement('button');
    open.type = 'button';
    open.textContent = 'Club tools';
    open.setAttribute('data-bs-toggle', 'offcanvas');
    open.setAttribute('data-bs-target', '#clubSidebar');
    open.setAttribute('aria-controls', 'clubSidebar');
    tools.appendChild(open);
    account.insertBefore(tools, account.firstChild);
    document.body.classList.add('site-has-club-tools');
  }

  function nameFits() {
    return name.scrollWidth <= name.clientWidth + 1;
  }

  // On a phone: smaller until it fits, down to 1rem; then the short name.
  function fitName() {
    if (!name) { return; }
    var full = name.getAttribute('data-full') || name.textContent;
    var short = name.getAttribute('data-short');
    name.textContent = full;
    name.style.fontSize = '';
    name.removeAttribute('title');
    var note = document.querySelector('[data-short-name-note]');
    if (note) { note.remove(); }
    if (!phone.matches || nameFits()) { return; }
    for (var size = 1.3; size >= 1; size -= 0.1) {
      name.style.fontSize = size.toFixed(1) + 'rem';
      if (nameFits()) { return; }
    }
    if (short && short !== full) {
      name.textContent = short;
      name.setAttribute('title', full);
      for (var bigger = 1.4; bigger >= 1; bigger -= 0.1) {
        name.style.fontSize = bigger.toFixed(1) + 'rem';
        if (nameFits()) { break; }
      }
    }
    var url = name.getAttribute('data-short-name-url');
    var status = document.querySelector('.site-tools .site-wrap');
    if (url && status) {
      note = document.createElement('a');
      note.className = 'site-tool';
      note.href = url;
      note.setAttribute('data-short-name-note', '');
      note.textContent = name.textContent === full ? 'Your name is too long for phones: add a short name' : 'Phones show your short name: change it';
      status.appendChild(note);
    }
  }

  function items() {
    return Array.prototype.slice.call(menu.querySelectorAll('.site-menu-main > li:not(.site-edit-only), .site-menu-account > li'));
  }

  function overflowing() {
    return menu.scrollWidth > menu.clientWidth + 1;
  }

  // Hide what doesn't fit, from the end, and copy it behind the menu button.
  function fit() {
    fitName();
    if (!header || !menu || !more) { return; }
    var all = items();
    all.forEach(function (item) { item.classList.remove('site-menu-hidden'); });
    more.innerHTML = '';
    more.hidden = true;
    header.classList.remove('site-menu-overflows');
    if (phone.matches || document.body.classList.contains('site-editing')) { return; }
    if (!overflowing()) { return; }
    header.classList.add('site-menu-overflows');
    var hidden = [];
    for (var i = all.length - 1; i >= 0 && overflowing(); i--) {
      all[i].classList.add('site-menu-hidden');
      hidden.unshift(all[i]);
    }
    hidden.forEach(function (item) {
      var copy = item.cloneNode(true);
      copy.classList.remove('site-menu-hidden');
      copy.removeAttribute('data-key');
      Array.prototype.forEach.call(copy.querySelectorAll('.site-edit-button'), function (button) { button.remove(); });
      more.appendChild(copy);
    });
  }

  if (toggle && menu) {
    toggle.addEventListener('click', function () {
      var open;
      if (phone.matches) {
        open = menu.classList.toggle('open');
      } else {
        open = more.hidden;
        more.hidden = !open;
      }
      toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    });
    document.addEventListener('click', function (event) {
      if (more && !more.hidden && !more.contains(event.target) && !toggle.contains(event.target)) {
        more.hidden = true;
        toggle.setAttribute('aria-expanded', 'false');
      }
    });
    var waiting = null;
    window.addEventListener('resize', function () {
      clearTimeout(waiting);
      waiting = setTimeout(fit, 100);
    });
    // Edit mode turns on and off by a class on the body (club_site_edit.js).
    new MutationObserver(fit).observe(document.body, { attributes: true, attributeFilter: ['class'] });
    fit();
    if (document.fonts && document.fonts.ready) { document.fonts.ready.then(fit); }
    window.addEventListener('load', fit);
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
