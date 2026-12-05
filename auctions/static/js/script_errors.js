// Reports a script error on our pages to /api/script-error/, for the weekly blocker review
// (auctions/blockers.py). Loaded first and not deferred so it hears every later script.
// At most MAX_REPORTS per page load, each error once; the server keeps only our own scripts'.
(function () {
  "use strict";
  var me = document.currentScript;
  if (!me || !window.FormData) { return; }
  var url = me.getAttribute("data-url");
  var csrf = me.getAttribute("data-csrf") || "";
  var MAX_REPORTS = 3;
  var sent = [];

  function report(message, source, line) {
    var key = message + "|" + source + "|" + line;
    if (!url || sent.length >= MAX_REPORTS || sent.indexOf(key) !== -1) { return; }
    sent.push(key);
    var payload = new FormData();
    payload.append("csrfmiddlewaretoken", csrf);
    payload.append("message", String(message || "").slice(0, 300));
    payload.append("source", String(source || "").slice(0, 300));
    payload.append("line", String(line || 0));
    payload.append("url", window.location.pathname);
    try {
      fetch(url, { method: "POST", body: payload, credentials: "same-origin", keepalive: true }).catch(function () {});
    } catch (e) { /* never let the reporter throw */ }
  }

  window.addEventListener("error", function (event) {
    // Resource load failures (an <img> 404) bubble here too, with no message; those are dead_ends'.
    if (!event || !event.message) { return; }
    report(event.message, event.filename, event.lineno);
  });

  window.addEventListener("unhandledrejection", function (event) {
    var reason = event && event.reason;
    var stack = reason && reason.stack ? String(reason.stack) : "";
    // The first of our own script URLs in the stack says whose promise it was.
    var match = stack.match(/(https?:\/\/[^\s)]+?\.js)(?::(\d+))?/);
    report(reason && reason.message ? reason.message : String(reason), match ? match[1] : "", match && match[2] ? match[2] : 0);
  });
})();
