"""Record every wall a person hits that no other table sees, so the weekly blocker review can act on it.

The owner's rule (2026-11-30): anything a user runs into counts, even once. Some sources already
existed (``MCPCall`` failures, help and palette misses, survey comments, 404s in ``PageView``,
``FormFailure`` on the forms with ``FormFrictionMixin``). This module adds the rest, as
:class:`auctions.friction_models.Blocker` rows, read on ``/mcp/admin/`` with ``user_blockers``:

- **Refusals.** :class:`RecordingMessageStorage` is ``MESSAGE_STORAGE``, so every
  ``messages.error()`` on the site is recorded without touching its call site. ``key`` is the line of
  code that said it, which groups the same "no" however its text was filled in. The text itself is
  not kept: views fill names into it, and the line of code says what it was. Where one line can say no
  for several reasons, the view calls :func:`refusing_because` first and the reason (a code and our own
  redacted wording) is kept as the row's message; ``user_blockers`` groups by line and reason.
- **403s.** :class:`BlockerMiddleware` records every 403 response. ``error_views.error_403`` and
  ``error_views.csrf_failure`` leave the reason on the request: where ``PermissionDenied`` was raised,
  or that the CSRF check failed (with Django's fixed reason).
- **Form rejects on class-based views.** The same middleware writes a ``FormFailure`` for a POST
  answered with a ``TemplateResponse`` whose form the view validated and found wanting, unless
  ``FormFrictionMixin`` already did. A function view's ``render()`` is out of its reach. Those rows
  are never marked resolved (only the mixin sees the success), and ``attempt`` counts this person's
  rejects of that form in the last :data:`FORM_RUN_SECONDS`.
- **Browser script errors** from files under ``STATIC_URL``, posted by ``static/js/script_errors.js``
  to ``ScriptErrorBeacon``.
- **Refused bids.** ``views.PlaceBid`` answers a refused bid with a 200 and a message, so neither
  of the above sees it: :func:`record_refused_bid` keys it ``bid: <reason>``, the reason being our
  own wording with amounts and anything after a colon (a ban reason somebody typed) taken out.
- **Support messages**: ``SupportView`` records each real one (not the honeypot, a blocked sender or
  one over the hourly limit).

Recording never breaks the page: all of it is inside ``try``. Crawlers, ``/static/``, ``/media/``,
Django's own admin and ``/mcp`` (``MCPCall`` covers it) are skipped. One person repeating the same thing
on the same page is one row an hour, one address writes at most :data:`ROWS_PER_ADDRESS_PER_HOUR`, and
the whole site at most :data:`ROWS_PER_HOUR`, so nobody can fill the table. ``purge_blockers`` in the
daily cleanup drops rows after :data:`KEEP_DAYS`.
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from pathlib import Path

from django.contrib.messages import constants
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.forms import BaseForm
from django.template.response import SimpleTemplateResponse

logger = logging.getLogger(__name__)

#: Paths nobody reads as a page of ours, or that something else already records.
SKIPPED_PREFIXES = ("/static/", "/media/", "/admin/", "/mcp", "/favicon")
#: One row per person, kind, key and page in this many seconds.
REPEAT_SECONDS = 60 * 60
ROWS_PER_ADDRESS_PER_HOUR = 60
ROWS_PER_HOUR = 2000
KEEP_DAYS = 400
#: A middleware-recorded form reject counts as part of the same run for this long.
FORM_RUN_SECONDS = 30 * 60
MESSAGE_CHARS = 2000
#: Where the code that said no lives; anything outside it (Django, a library) is the messenger.
_THIS_FILE = Path(__file__).resolve()
_PROJECT_DIR = _THIS_FILE.parent.parent


def _who(request) -> tuple:
    user = getattr(request, "user", None)
    user = user if (user is not None and user.is_authenticated) else None
    session = getattr(request, "session", None)
    session_id = (getattr(session, "session_key", "") or "") if session is not None else ""
    return user, session_id[:100]


def skipped(request) -> bool:
    from auctions.crawlers import is_crawler

    path = getattr(request, "path", "") or ""
    return path.startswith(SKIPPED_PREFIXES) or is_crawler(request)


def _site_wide_cap_reached() -> bool:
    key = "blocker:site-hour"
    if cache.add(key, 1, timeout=60 * 60):
        return False
    try:
        return cache.incr(key) > ROWS_PER_HOUR
    except ValueError:
        return False


def record(request, kind: str, key, message: str = "", url: str | None = None):
    """One ``Blocker`` row, or ``None`` when it is skipped, a repeat, over a cap, or the write failed.

    ``key`` may be a callable, so working it out (walking the stack) is inside the ``try`` too.
    """
    try:
        if request is None or skipped(request):
            return None
        from auctions.friction_models import Blocker
        from auctions.rate_limit import over_the_limit, rate_limit_address

        key = (key() if callable(key) else key) or ""
        user, session_id = _who(request)
        path = (url if url is not None else request.path or "")[:600]
        who = f"u{user.pk}" if user else (session_id or rate_limit_address(request))
        # sha256, not hash(): str hashes differ between worker processes.
        # One line of code can say no for several reasons: a refusal's reason is part of what repeats.
        why = str(message)[:200] if kind == "refusal" else ""
        digest = hashlib.sha256(f"{kind}\n{key}\n{why}\n{path}\n{who}".encode()).hexdigest()
        if not cache.add(f"blocker:{digest}", 1, timeout=REPEAT_SECONDS):
            return None
        if over_the_limit(request, "blocker", ROWS_PER_ADDRESS_PER_HOUR, 60 * 60) or _site_wide_cap_reached():
            return None
        return Blocker.objects.create(
            kind=kind,
            key=key[:200],
            url=path,
            message=str(message or "")[:MESSAGE_CHARS],
            user=user,
            session_id=session_id,
        )
    except Exception:
        logger.exception("could not record a %s blocker", kind)
        return None


_AMOUNT = re.compile(r"[$]?\d[\d,]*(?:\.\d+)?")


def bid_reason(message: str) -> str:
    """``"You have to bid at least $12"`` -> ``"You have to bid at least <n>"``: our wording, nothing typed."""
    text = str(message or "").split(":", 1)[0]
    text = _AMOUNT.sub("<n>", text)
    # "1 minute" and "5 minutes" are the same refusal.
    text = re.sub(r"(<n> (?:second|minute|hour|day|week|bid|lot))s\b", r"\1", text)
    return " ".join(text.split())[:150]


def record_refused_bid(request, message: str):
    """A bid the site refused, as a refusal keyed by its reason. The message itself is not kept."""
    return record(request, "refusal", lambda: "bid: " + bid_reason(message))


def refusing_because(request, code: str, message: str = "", *names) -> None:
    """Say why the ``messages.error()`` this request is about to add says no, for a line of code that can
    refuse for several reasons. The reason is the refusal's *code* and our own wording with each of *names*
    (an auction's title, anything a member typed) taken out, kept with the row and shown by ``user_blockers``."""
    text = str(message or "")
    for name in names:
        if name:
            text = text.replace(str(name), "<name>")
    try:
        request.blocker_reason = (f"{code}: {text}" if text else str(code))[:300]
    except AttributeError:
        pass


def purge_old() -> int:
    """Drop rows older than :data:`KEEP_DAYS`; the daily cleanup calls it."""
    from datetime import timedelta

    from django.utils import timezone

    from auctions.friction_models import Blocker

    return Blocker.objects.filter(timestamp__lt=timezone.now() - timedelta(days=KEEP_DAYS)).delete()[0]


def code_site(frames) -> str:
    """``auctions/views/printing.py:95`` for the innermost project frame among ``frames`` (outermost
    first), skipping this module; "" if none."""
    site = ""
    for filename, lineno in frames:
        path = Path(filename).resolve()
        if path == _THIS_FILE or not path.is_relative_to(_PROJECT_DIR) or "site-packages" in path.parts:
            continue
        site = f"{path.relative_to(_PROJECT_DIR)}:{lineno}"
    return site


def calling_site() -> str:
    """The project line that called into the code running now."""
    frames = []
    frame = sys._getframe(1)
    while frame is not None:
        frames.append((frame.f_code.co_filename, frame.f_lineno))
        frame = frame.f_back
    frames.reverse()
    return code_site(frames)


def raising_site(exception) -> str:
    """The project line that raised ``exception``."""
    frames = []
    tb = getattr(exception, "__traceback__", None)
    while tb is not None:
        frames.append((tb.tb_frame.f_code.co_filename, tb.tb_lineno))
        tb = tb.tb_next
    return code_site(frames)


class RecordingMessageStorage(FallbackStorage):
    """Django's default message storage, recording each error-level message as a refusal."""

    def add(self, level, message, extra_tags=""):
        super().add(level, message, extra_tags)
        if level >= constants.ERROR:
            # No text: views fill names into it. The line of code says what it was, and a view that can say
            # no for several reasons leaves its own (refusing_because), which is already redacted.
            reason = getattr(self.request, "blocker_reason", "")
            self.request.blocker_reason = ""
            record(self.request, "refusal", calling_site, reason)


def _rejected_forms(response):
    context = getattr(response, "context_data", None) or {}
    seen = set()
    for value in context.values():
        # _errors is None until the view validates: reading .errors then would validate it here,
        # adding queries and errors to a form the view only meant to show.
        if isinstance(value, BaseForm) and value.is_bound and value._errors is not None and id(value) not in seen:
            seen.add(id(value))
            if value._errors:
                yield value


class BlockerMiddleware:
    """Records 403 responses, and rejected forms on views without ``FormFrictionMixin``."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if response.status_code == 403:
            reason = getattr(request, "blocker_reason", "") or "403"
            record(request, "forbidden", reason, getattr(request, "blocker_message", ""))
        return response

    def process_template_response(self, request, response):
        if request.method != "POST" or getattr(request, "form_failure_recorded", False):
            return response
        if not isinstance(response, SimpleTemplateResponse):
            return response
        try:
            if skipped(request):
                return response
            for form in _rejected_forms(response):
                _record_reject(request, type(form).__name__[:100], form)
                request.form_failure_recorded = True
        except Exception:
            logger.exception("could not record a rejected form on %s", request.path)
        return response


def _record_reject(request, form_name, form):
    """A ``FormFailure`` like the mixin's, but counting the run in the cache for
    :data:`FORM_RUN_SECONDS`: with no success to see, a session counter would only ever grow."""
    from auctions.form_friction import MAX_ATTEMPTS_RECORDED, _who, error_codes
    from auctions.friction_models import FormFailure

    user, session_id = _who(request, create_session=True)
    who = f"u{user.pk}" if user else session_id
    if not who:
        return None
    digest = hashlib.sha256(f"{form_name}\n{who}".encode()).hexdigest()
    run = f"blocker:form-run:{digest}"
    if cache.add(run, 1, timeout=FORM_RUN_SECONDS):
        attempt = 1
    else:
        try:
            attempt = cache.incr(run)
        except ValueError:
            attempt = 1
    if attempt > MAX_ATTEMPTS_RECORDED:
        return None
    return FormFailure.objects.create(
        form_name=form_name,
        url=(request.path or "")[:600],
        user=user,
        session_id=session_id,
        field_errors=error_codes(form),
        attempt=attempt,
    )


def script_error_wanted(source: str, host: str) -> bool:
    """Whether a browser error came from one of our own script files under ``STATIC_URL``: not an
    extension, not another site's script (whose errors a browser hides as "Script error."), not an
    inline script, whose "file" is a page URL anybody can make up."""
    from urllib.parse import urlsplit

    from django.conf import settings

    static = "/" + urlsplit(settings.STATIC_URL or "static/").path.lstrip("/")
    if not source:
        return False
    parts = urlsplit(source)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return False
    if parts.netloc and parts.netloc.split(":")[0].lower() != host.split(":")[0].lower():
        return False
    path = parts.path
    return path.startswith(static) and path.endswith(".js") and ".." not in path
