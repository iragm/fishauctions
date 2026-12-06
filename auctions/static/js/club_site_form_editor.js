/*
 * A website form's editor (auctions/templates/auctions/club_site/form_form.html).
 *
 * - The event fields show only while "This form lets people sign up for an event" is ticked, and the
 *   "What it does" choice only while it isn't.
 * - Questions are dragged into order (club_site_sortable.js, with no address: nothing is sent until
 *   Save); on Save each filled-in question's hidden position is set from where it sits.
 * - Options show only for a question answered by picking.
 */
(function () {
  document.addEventListener('DOMContentLoaded', function () {
    var form = document.querySelector('[data-site-form-editor]');
    if (!form) { return; }
    var signUp = document.getElementById('id_sign_up');
    var eventFields = document.getElementById('sign-up-fields');
    var kindField = document.getElementById('kind-field');
    function showEvent() {
      if (!signUp) { return; }
      if (eventFields) { eventFields.hidden = !signUp.checked; }
      if (kindField) { kindField.hidden = signUp.checked; }
    }
    if (signUp) { signUp.addEventListener('change', showEvent); }
    showEvent();

    var list = form.querySelector('[data-questions]');
    function showChoices(card) {
      var kind = card.querySelector('select[name$="-kind"]');
      var choices = card.querySelector('[data-choices]');
      if (kind && choices) { choices.hidden = kind.value !== 'choice' && kind.value !== 'choices'; }
    }
    if (list) {
      Array.prototype.forEach.call(list.querySelectorAll(':scope > [data-key]'), function (card) {
        showChoices(card);
        var kind = card.querySelector('select[name$="-kind"]');
        if (kind) { kind.addEventListener('change', function () { showChoices(card); }); }
      });
    }

    form.addEventListener('submit', function () {
      if (!list) { return; }
      var position = 1;
      Array.prototype.forEach.call(list.querySelectorAll(':scope > [data-key]'), function (card) {
        var order = card.querySelector('[data-question-order]');
        var label = card.querySelector('input[name$="-label"]');
        // A blank extra question keeps its position untouched, so it still counts as left empty.
        if (order && label && label.value.trim()) { order.value = position++; }
      });
    });
  });
})();
