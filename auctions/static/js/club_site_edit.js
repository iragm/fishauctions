/*
 * Editing a club's site on the site itself, for its editors (auctions/templates/auctions/club_site/base.html).
 *
 * Edit turns the page's title and text into an editor in place (Summernote, without its picture
 * button: pictures go in through the full page editor, which checks them) and lets the menu be
 * dragged into a new order (club_site_sortable.js). Save posts the title and text as JSON to the
 * page's inline-save address (views/club_site.py: ClubSiteInlineSaveView), on this host through /a/.
 */
(function ($) {
  var tools = document.getElementById('site-tools');
  if (!tools) { return; }
  var toggle = tools.querySelector('[data-edit-toggle]');
  var saveButton = tools.querySelector('[data-edit-save]');
  var cancelButton = tools.querySelector('[data-edit-cancel]');
  var status = tools.querySelector('[data-edit-status]');
  var menuToggle = tools.querySelector('[data-menu-toggle]');
  var menuList = document.querySelector('#site-menu [data-sortable]');
  var title = document.querySelector('[data-edit-title]');
  var body = document.querySelector('[data-edit-body]');
  var original = null;

  function csrf() {
    var input = tools.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function say(text) { if (status) { status.textContent = text; } }

  if (menuList) {
    menuList.addEventListener('sorted', function (event) {
      say(event.detail.ok ? 'Menu saved.' : "The menu order couldn't be saved.");
    });
  }

  if (menuToggle && menuList) {
    menuToggle.addEventListener('click', function () {
      var on = menuList.classList.toggle('sorting-on');
      document.body.classList.toggle('site-editing', on);
      menuToggle.textContent = on ? 'Done' : 'Arrange the menu';
    });
  }

  if (!toggle || !body || !$ || !$.fn.summernote) { return; }

  function start() {
    original = { title: title ? title.textContent : '', body: body.innerHTML };
    document.body.classList.add('site-editing');
    if (menuList) { menuList.classList.add('sorting-on'); }
    if (title) { title.setAttribute('contenteditable', 'true'); }
    $(body).summernote({
      focus: true,
      disableDragAndDrop: true,
      toolbar: [
        ['style', ['style']],
        ['font', ['bold', 'italic', 'underline', 'clear']],
        ['para', ['ul', 'ol', 'paragraph']],
        ['insert', ['link', 'hr']],
        ['view', ['codeview']]
      ],
      callbacks: {
        // A pasted picture would be inlined here and then dropped on save, unseen: say where it goes.
        onImageUpload: function () { say('Pictures go in through "All of this page\'s settings".'); }
      }
    });
    toggle.hidden = true;
    saveButton.hidden = false;
    cancelButton.hidden = false;
    say('Click the text to change it, or drag the menu into a new order.');
  }

  function stop(restore) {
    if (restore && original) {
      $(body).summernote('code', original.body);
      if (title) { title.textContent = original.title; }
    }
    $(body).summernote('destroy');
    document.body.classList.remove('site-editing');
    if (menuList) { menuList.classList.remove('sorting-on'); }
    if (title) { title.removeAttribute('contenteditable'); }
    toggle.hidden = false;
    saveButton.hidden = true;
    cancelButton.hidden = true;
  }

  toggle.addEventListener('click', start);
  cancelButton.addEventListener('click', function () { stop(true); say(''); });
  saveButton.addEventListener('click', function () {
    saveButton.disabled = true;
    say('Saving…');
    fetch(body.getAttribute('data-save-url'), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: JSON.stringify({ title: title ? title.textContent.trim() : null, body: $(body).summernote('code') })
    }).then(function (response) {
      // Signed out meanwhile, the save is sent to the sign-in page, and a refusal is a page, not JSON.
      if (response.redirected || response.status === 403) {
        return { ok: false, data: { error: 'You may have been signed out. Copy your changes, reload the page and sign in again.' } };
      }
      return response.json().catch(function () { return {}; }).then(function (data) {
        return { ok: response.ok, data: data };
      });
    }).then(function (result) {
      saveButton.disabled = false;
      if (!result.ok) { say(result.data.error || "It couldn't be saved. Try again."); return; }
      // Reload, so the page shows the text as the site cleaned and saved it.
      window.location.reload();
    }).catch(function () {
      saveButton.disabled = false;
      // A lapsed session ends here too: its sign-in redirect leaves this host, which fetch refuses.
      say("It couldn't be saved. Check the connection, or copy your changes and reload in case you were signed out.");
    });
  });
})(window.jQuery);
