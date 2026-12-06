/*
 * Drag to reorder, for the club website's menu, footer, board and form questions (auctions/views/club_site.py).
 *
 * A list marked data-sortable="<url>" has children with data-key; grab one by its [data-drag] handle,
 * or the item itself when it has none, and drop it where it goes. The new order is POSTed to the URL
 * as JSON {items: [keys...]}, unless the URL is blank. Pointer events, so a finger works as well as a mouse.
 * Used on both this site and a club's own site, so it needs no jQuery or Bootstrap.
 */
(function () {
  function csrf() {
    var match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
    if (match) { return decodeURIComponent(match[1]); }
    var input = document.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function save(list) {
    var keys = Array.prototype.map.call(list.querySelectorAll(':scope > [data-key]'), function (item) {
      return item.getAttribute('data-key');
    });
    // No address: the page sends the order itself, with the rest of its form.
    if (!list.getAttribute('data-sortable')) {
      list.dispatchEvent(new CustomEvent('sorted', { detail: { ok: true } }));
      return Promise.resolve();
    }
    return fetch(list.getAttribute('data-sortable'), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: JSON.stringify({ items: keys })
    }).then(function (response) {
      list.dispatchEvent(new CustomEvent('sorted', { detail: { ok: response.ok } }));
    });
  }

  function start(list, item, event) {
    if (!list.classList.contains('sorting-on') && list.hasAttribute('data-sort-needs-edit')) { return; }
    event.preventDefault();
    item.classList.add('sorting');
    var moved = false;
    function onMove(e) {
      var over = document.elementFromPoint(e.clientX, e.clientY);
      var target = over && over.closest('[data-key]');
      if (!target || target === item || target.parentNode !== list) { return; }
      var box = target.getBoundingClientRect();
      var style = getComputedStyle(list);
      var after;
      if (style.display.indexOf('grid') !== -1) {
        // Cards in rows: below the card, or level with it and past its middle.
        after = e.clientY > box.bottom || (e.clientY >= box.top && e.clientX > box.left + box.width / 2);
      } else {
        var horizontal = style.display.indexOf('flex') !== -1 && style.flexDirection.indexOf('row') === 0;
        after = horizontal ? e.clientX > box.left + box.width / 2 : e.clientY > box.top + box.height / 2;
      }
      list.insertBefore(item, after ? target.nextSibling : target);
      moved = true;
    }
    function onUp() {
      item.classList.remove('sorting');
      document.removeEventListener('pointermove', onMove);
      document.removeEventListener('pointerup', onUp);
      document.removeEventListener('pointercancel', onUp);
      if (moved) { save(list); }
    }
    document.addEventListener('pointermove', onMove);
    document.addEventListener('pointerup', onUp);
    document.addEventListener('pointercancel', onUp);
  }

  function wire(list) {
    list.addEventListener('pointerdown', function (event) {
      var item = event.target.closest('[data-key]');
      if (!item || item.parentNode !== list) { return; }
      // A pencil on an item opens it; it never starts a drag.
      if (event.target.closest('[data-dialog]')) { return; }
      var handle = item.querySelector('[data-drag]');
      if (handle && !handle.contains(event.target)) { return; }
      if (!handle && event.target.closest('a, button, input')) {
        // A link in an item that is itself the handle: only a drag, not a click, moves it.
        if (!list.classList.contains('sorting-on')) { return; }
      }
      start(list, item, event);
    });
    // In edit mode a click on a menu link is the start of a drag, not a trip to the page.
    list.addEventListener('click', function (event) {
      if (list.classList.contains('sorting-on') && event.target.closest('a') && !event.target.closest('[data-dialog]')) {
        event.preventDefault();
      }
    });
  }

  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('[data-sortable]').forEach(wire);
  });
})();
