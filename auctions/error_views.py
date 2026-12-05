"""Error handlers that surface otherwise-swallowed tracebacks.

When rendering the 404 page itself raises, Django's ``get_exception_response()``
falls back to the 500 page WITHOUT logging the exception -- admins then get a
traceback-less "Report at /path" / "Internal Server Error: /path" email from the
top-level handler and the real cause is lost (django/core/handlers/exception.py
sends ``got_request_exception`` but never logs). These wrappers log the real
exception before letting Django's fallback proceed.

A 500 caused by the database or Redis being unreachable is sent as a 503 instead: it is an outage, not
a bug on one page, and the 503 is what tells the emergency page's service worker (`offline/worker.js`)
to show `/offline/` in its place. The page itself is the same 500 page, which links there.

``error_403`` and ``csrf_failure`` only note on the request why it was refused, for
``blockers.BlockerMiddleware`` to record, and then serve Django's own response.

A 404 for anything other than a page (``/favicon.ico``, a missing image or script) is plain text.
The 404 page renders ``base.html`` and so ``{{ csrf_token }}``; for a first-time visitor, whose
favicon request goes out before the page's own response has set a cookie, that set a second
``csrftoken`` over the one the page was rendered with, and every POST from the page then 403'd.
"""

import logging
import sys

import redis
from django.db import InterfaceError, OperationalError
from django.http import HttpResponseNotFound, HttpResponseServerError
from django.views import csrf, defaults

logger = logging.getLogger("auctions.errorpages")

# Exceptions that mean a backing service is unreachable rather than a page being broken.
OUTAGE_ERRORS = (OperationalError, InterfaceError, redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)

# Sec-Fetch-Dest values for which a person sees the response as a page.
PAGE_DESTINATIONS = {"document", "iframe", "frame", "embed", "object"}


def wants_page(request):
    """False for a browser's subresource request (an image, a script, a fetch), which nobody reads as a page."""
    destination = request.headers.get("Sec-Fetch-Dest")
    if destination:
        return destination in PAGE_DESTINATIONS
    # Browsers too old to send Sec-Fetch-Dest still ask for an icon with an image-only Accept.
    return not request.headers.get("Accept", "").startswith("image/")


def error_404(request, exception=None):
    if not wants_page(request):
        return HttpResponseNotFound("Not Found", content_type="text/plain")
    try:
        return defaults.page_not_found(request, exception)
    except Exception:
        logger.exception("404 page render failed for %s; Django will fall back to the 500 page", request.path)
        # Re-raise so get_exception_response() still serves the 500 page.
        raise


def error_500(request):
    try:
        response = defaults.server_error(request)
        if isinstance(sys.exc_info()[1], OUTAGE_ERRORS):
            response.status_code = 503
        return response
    except Exception:
        logger.exception("500 page render failed for %s; serving plain-text fallback", request.path)
        # Raising here would leave the ASGI handler to emit its own bare
        # "Internal Server Error" -- return the same thing but with the cause logged.
        return HttpResponseServerError("Internal Server Error", content_type="text/plain")


def error_403(request, exception=None):
    try:
        from auctions.blockers import raising_site

        # Where it was raised, not its text: views put names in it.
        request.blocker_reason = "permission denied at " + (raising_site(exception) or "unknown")
    except Exception:
        logger.exception("could not tell where a 403 was raised")
    return defaults.permission_denied(request, exception)


def csrf_failure(request, reason=""):
    request.blocker_reason = "csrf"
    request.blocker_message = str(reason or "")[:300]
    return csrf.csrf_failure(request, reason=reason)
