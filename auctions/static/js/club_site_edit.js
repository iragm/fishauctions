/*
 * Editing a club's site on the site itself, for its editors (auctions/templates/auctions/club_site/base.html).
 *
 * Edit turns the page's title and text into an editor in place (Summernote; a picture is uploaded,
 * shrunk and kept as the site's own file), shows a pencil on everything else, and lets the menu, the
 * footer links and the board be dragged into a new order (club_site_sortable.js). A pencil opens a
 * small form in a <dialog> (views/club_site.py: ClubSiteDialogView): it answers JSON when it saved,
 * or the form again with its problems. Save posts the title and text as JSON to the page's
 * inline-save address (ClubSiteInlineSaveView), on this host through /a/. The logo has a handle that
 * drags it bigger or smaller (ClubSiteLogoView).
 */
(function ($) {
  var tools = document.getElementById('site-tools');
  if (!tools) { return; }
  var toggle = tools.querySelector('[data-edit-toggle]');
  var saveButton = tools.querySelector('[data-edit-save]');
  var cancelButton = tools.querySelector('[data-edit-cancel]');
  var status = tools.querySelector('[data-edit-status]');
  var arrange = tools.querySelector('[data-menu-toggle]');
  var dialog = document.getElementById('site-dialog');
  var dialogBody = dialog ? dialog.querySelector('[data-dialog-body]') : null;
  var dialogUrl = tools.getAttribute('data-dialog-url');
  var pictureUrl = tools.getAttribute('data-picture-url');
  var title = document.querySelector('[data-edit-title]');
  var body = document.querySelector('[data-edit-body]');
  var lists = document.querySelectorAll('[data-sortable][data-sort-needs-edit]');
  var canWrite = !!(toggle && body && $ && $.fn.summernote);
  var writing = false;
  var original = null;

  function csrf() {
    var input = tools.querySelector('input[name="csrfmiddlewaretoken"]');
    return input ? input.value : '';
  }

  function say(text) { if (status) { status.textContent = text; } }

  var signedOut = 'You may have been signed out. Copy your changes, reload the page and sign in again.';

  // A response as {ok, status, data, html}: signed out meanwhile, a request is sent to the sign-in
  // page, and a refusal is a page, not JSON.
  function read(response) {
    if (response.redirected || response.status === 403) {
      return { ok: false, data: { error: signedOut } };
    }
    var type = response.headers.get('Content-Type') || '';
    if (type.indexOf('json') !== -1) {
      return response.json().then(function (data) { return { ok: response.ok, status: response.status, data: data }; });
    }
    return response.text().then(function (html) { return { ok: response.ok, status: response.status, data: {}, html: html }; });
  }

  Array.prototype.forEach.call(document.querySelectorAll('[data-sortable]'), function (list) {
    list.addEventListener('sorted', function (event) {
      say(event.detail.ok ? 'The new order is saved.' : "The new order couldn't be saved.");
    });
  });

  function editing(on) {
    document.body.classList.toggle('site-editing', on);
    Array.prototype.forEach.call(lists, function (list) { list.classList.toggle('sorting-on', on); });
  }

  // ---------------------------------------------------------------- the page's own words, in place

  function uploadPicture(file) {
    var data = new FormData();
    data.append('picture', file);
    say('Adding the picture…');
    return fetch(pictureUrl, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf() },
      body: data
    }).then(read).then(function (result) {
      if (!result.ok || !result.data.url) { say(result.data.error || "The picture couldn't be added."); return; }
      $(body).summernote('insertImage', result.data.url);
      say('');
    }).catch(function () { say("The picture couldn't be added. Check the connection and try again."); });
  }

  // A button that puts in two columns side by side, stacked on a phone (.site-columns in club_site.css).
  function columnsButton(context) {
    return $.summernote.ui.button({
      contents: 'Columns',
      tooltip: 'Add two columns',
      click: function () {
        context.invoke('editor.pasteHTML', '<div class="site-columns"><div><p>First column</p></div><div><p>Second column</p></div></div><p><br></p>');
      }
    }).render();
  }

  function start() {
    if (writing) { return; }
    writing = true;
    original = { title: title ? title.textContent : '', body: body.innerHTML };
    editing(true);
    if (title) { title.setAttribute('contenteditable', 'true'); }
    $(body).summernote({
      focus: true,
      toolbar: [
        ['style', ['style']],
        ['font', ['bold', 'italic', 'underline', 'clear']],
        ['para', ['ul', 'ol', 'paragraph']],
        ['insert', ['link', 'picture', 'hr', 'columns']],
        ['view', ['codeview']]
      ],
      buttons: { columns: columnsButton },
      callbacks: {
        onImageUpload: function (files) {
          Array.prototype.reduce.call(files, function (chain, file) {
            return chain.then(function () { return uploadPicture(file); });
          }, Promise.resolve());
        }
      }
    });
    toggle.hidden = true;
    saveButton.hidden = false;
    cancelButton.hidden = false;
    say('Click any text to change it, a pencil to change the rest, or drag things into a new order.');
  }

  function stop(restore) {
    if (restore && original) {
      $(body).summernote('code', original.body);
      if (title) { title.textContent = original.title; }
    }
    $(body).summernote('destroy');
    writing = false;
    editing(false);
    if (title) { title.removeAttribute('contenteditable'); }
    toggle.hidden = false;
    saveButton.hidden = true;
    cancelButton.hidden = true;
  }

  function changed() {
    if (!writing || !original) { return false; }
    return $(body).summernote('code') !== original.body || (title && title.textContent !== original.title);
  }

  // The title and text, saved: resolves true when they were, or nothing needed saving.
  function saveWords() {
    if (!changed()) { return Promise.resolve(true); }
    return fetch(body.getAttribute('data-save-url'), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
      body: JSON.stringify({ title: title ? title.textContent.trim() : null, body: $(body).summernote('code') })
    }).then(read).then(function (result) {
      if (!result.ok) { say(result.data.error || "It couldn't be saved. Try again."); }
      return result.ok;
    }).catch(function () {
      // A lapsed session ends here too: its sign-in redirect leaves this host, which fetch refuses.
      say("It couldn't be saved. Check the connection, or copy your changes and reload in case you were signed out.");
      return false;
    });
  }

  if (canWrite) {
    toggle.addEventListener('click', start);
    cancelButton.addEventListener('click', function () { stop(true); say(''); });
    saveButton.addEventListener('click', function () {
      saveButton.disabled = true;
      say('Saving…');
      saveWords().then(function (ok) {
        saveButton.disabled = false;
        // Reload, so the page shows the text as the site cleaned and saved it.
        if (ok) { window.location.reload(); }
      });
    });
  }

  if (arrange) {
    arrange.addEventListener('click', function () {
      var on = !document.body.classList.contains('site-editing');
      editing(on);
      arrange.textContent = on ? 'Done' : 'Arrange';
      say(on ? 'Click a pencil to change something, or drag things into a new order.' : '');
    });
  }

  // ---------------------------------------------------------------- the logo, dragged bigger or smaller

  var handle = document.querySelector('[data-logo-resize]');
  if (handle) {
    var logo = handle.parentNode.querySelector('.site-logo');
    var root = document.documentElement;
    var height = function (value) {
      var px = Math.max(20, Math.min(160, Math.round(value)));
      root.style.setProperty('--site-logo-height', px + 'px');
      handle.setAttribute('aria-valuenow', px);
      return px;
    };
    var saveLogo = function (px) {
      fetch(handle.getAttribute('data-logo-resize'), {
        method: 'POST',
        credentials: 'same-origin',
        headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf() },
        body: JSON.stringify({ height: px })
      }).then(read).then(function (result) {
        say(result.ok ? 'The logo size is saved.' : (result.data.error || "The logo size couldn't be saved."));
      }).catch(function () { say("The logo size couldn't be saved. Check the connection and try again."); });
    };
    var drag = null;
    // The handle sits inside the link to the home page: a drag is not a click.
    handle.addEventListener('click', function (event) { event.preventDefault(); event.stopPropagation(); });
    handle.addEventListener('pointerdown', function (event) {
      event.preventDefault();
      drag = { x: event.clientX, y: event.clientY, h: logo.getBoundingClientRect().height };
      handle.setPointerCapture(event.pointerId);
    });
    handle.addEventListener('pointermove', function (event) {
      if (!drag) { return; }
      var moved = Math.max(event.clientX - drag.x, event.clientY - drag.y);
      height(drag.h + moved);
    });
    var done = function () {
      if (!drag) { return; }
      drag = null;
      saveLogo(parseInt(handle.getAttribute('aria-valuenow'), 10));
    };
    handle.addEventListener('pointerup', done);
    handle.addEventListener('pointercancel', done);
    handle.addEventListener('keydown', function (event) {
      var step = { ArrowUp: 4, ArrowRight: 4, ArrowDown: -4, ArrowLeft: -4 }[event.key];
      if (!step) { return; }
      event.preventDefault();
      saveLogo(height(logo.getBoundingClientRect().height + step));
    });
  }

  // ---------------------------------------------------------------- the small forms

  // A new page's address follows its title until it is typed in.
  function suggestAddress(form) {
    var name = form.querySelector('input[name="title"]');
    var path = form.querySelector('input[name="path"]');
    if (!name || !path || path.value) { return; }
    var typed = false;
    path.addEventListener('input', function () { typed = true; });
    name.addEventListener('input', function () {
      if (typed) { return; }
      path.value = name.value.toLowerCase().normalize('NFKD').replace(/[̀-ͯ]/g, '')
        .replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 60);
    });
  }

  function show(html) {
    dialogBody.innerHTML = html;
    var form = dialogBody.querySelector('[data-dialog-form]');
    if (form) { suggestAddress(form); }
    if (!dialog.open) { dialog.showModal(); }
    var first = dialogBody.querySelector('.site-form-error') ? dialogBody.querySelector('[aria-invalid], input:not([type=hidden]), select, textarea') : dialogBody.querySelector('input:not([type=hidden]), select, textarea');
    if (first) { first.focus(); }
  }

  function open(what) {
    if (!dialog || !dialogUrl) { return; }
    say('');
    fetch(dialogUrl + what, { credentials: 'same-origin' }).then(read).then(function (result) {
      if (!result.ok || result.html === undefined) { say(result.data.error || "That couldn't be opened. Reload the page and try again."); return; }
      show(result.html);
    }).catch(function () { say("That couldn't be opened. Check the connection and try again."); });
  }

  document.addEventListener('click', function (event) {
    var opener = event.target.closest('[data-dialog]');
    if (opener && !(dialog && dialog.contains(opener))) {
      event.preventDefault();
      open(opener.getAttribute('data-dialog'));
      return;
    }
    if (event.target.closest('[data-dialog-close]')) { dialog.close(); }
  });

  if (dialog) {
    // A click on the backdrop closes it, as Escape does.
    dialog.addEventListener('click', function (event) { if (event.target === dialog) { dialog.close(); } });
    dialog.addEventListener('close', function () { dialogBody.innerHTML = ''; });

    dialog.addEventListener('submit', function (event) {
      var form = event.target.closest('[data-dialog-form]');
      if (!form) { return; }
      event.preventDefault();
      var submitter = event.submitter;
      // Delete asks twice: the first click only says what a second one does.
      if (submitter && submitter.hasAttribute('data-confirm-text') && !submitter.hasAttribute('data-confirmed')) {
        submitter.setAttribute('data-confirmed', '');
        submitter.textContent = submitter.getAttribute('data-confirm-text');
        return;
      }
      var data = new FormData(form);
      if (submitter && submitter.name) { data.append(submitter.name, submitter.value); }
      Array.prototype.forEach.call(form.querySelectorAll('button'), function (button) { button.disabled = true; });
      // The page's own unsaved words go first, so the reload after this doesn't lose them.
      saveWords().then(function (ok) {
        if (!ok) { throw new Error('unsaved'); }
        // getAttribute: form.action is the Delete button, which is named action.
        return fetch(form.getAttribute('action'), {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'X-CSRFToken': csrf() },
          body: data
        });
      }).then(read).then(function (result) {
        if (result.ok && result.data.saved) {
          if (result.data.go) { window.location.href = result.data.go; } else { window.location.reload(); }
          return;
        }
        if (result.html !== undefined && result.status === 400) { show(result.html); return; }
        dialog.close();
        say(result.data.error || "It couldn't be saved. Try again.");
      }).catch(function (error) {
        Array.prototype.forEach.call(form.querySelectorAll('button'), function (button) { button.disabled = false; });
        if (error && error.message === 'unsaved') { dialog.close(); return; }
        say("It couldn't be saved. Check the connection and try again.");
      });
    });
  }

  if (document.body.hasAttribute('data-start-editing')) {
    if (canWrite) { start(); } else if (arrange) { arrange.click(); }
  }
})(window.jQuery);
