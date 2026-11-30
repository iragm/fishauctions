"""Record every wall a person hits that no other table sees, so the weekly blocker review can act on it.

The owner's rule (2026-11-30): anything a user runs into counts, even once. Some sources already
existed (``MCPCall`` failures, help and palette misses, survey comments, 404s in ``PageView``,
``FormFailure`` on the forms with ``FormFrictionMixin``). This module adds the rest, as
:class:`auctions.friction_models.Blocker` rows, read on ``/mcp/admin/`` with ``user_blockers``:

- **Refusals.** :class:`RecordingMessageStorage` is ``MESSAGE_STORAGE``, so every
  ``messages.error()`` on the site is recorded without touching its call site. ``key`` is the line of
  code that said it, which groups the same "no" however its text was filled in.
- **403s.** :class:`BlockerMiddleware` records every 403 response. ``error_views.error_403`` and
  ``error_views.csrf_failure`` leave the reason on the request: where ``PermissionDenied`` was raised,
  or that the CSRF check failed.
- **Form rejects everywhere.** The same middleware writes a ``FormFailure`` for a POST answered with a
  ``TemplateResponse`` whose form has errors, unless ``FormFrictionMixin`` already did. Those runs are
  never marked resolved: only the mixin sees the success.
- **Browser script errors**, posted by ``static/js/script_errors.js`` to ``ScriptErrorBeacon``.
- **Support messages**: ``SupportView`` records each real one (not the honeypot, a blocked sender or
  one over the hourly limit).

Recording never breaks the page: every write is inside ``try``. Crawlers, ``/static/``, ``/media/``,
Django's own admin and ``/mcp/`` (``MCPCall`` covers it) are skipped, and one person repeating the same
thing on the same page is one row an hour.
"""

from __future__ import annotations

import hashlib
import logging
import sys
from pathlib import Path

from django.contrib.messages import constants
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.cache import cache
from django.forms import BaseForm
from django.template.response import SimpleTemplateResponse

logger = logging.getLogger(__name__)

#: Paths nobody reads as a page of ours, or that something else already records.
SKIPPED_PREFIXES = ("/static/", "/media/", "/admin/", "/mcp/", "/favicon")
#: One row per person, kind, key and page in this many seconds.
REPEAT_SECONDS = 60 * 60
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


def record(request, kind: str, key: str, message: str = "", url: str | None = None):
    """One ``Blocker`` row, or ``None`` when it is skipped, a repeat, or the write failed."""
    try:
        if request is None or skipped(request):
            return None
        from auctions.friction_models import Blocker
        from auctions.rate_limit import rate_limit_address

        user, session_id = _who(request)
        path = (url if url is not None else request.path or "")[:600]
        who = f"u{user.pk}" if user else (session_id or rate_limit_address(request))
        # md5, not hash(): str hashes differ between worker processes.
        digest = hashlib.md5(f"{kind}\n{key}\n{path}\n{who}".encode(), usedforsecurity=False).hexdigest()
        if not cache.add(f"blocker:{digest}", 1, timeout=REPEAT_SECONDS):
            return None
        return Blocker.objects.create(
            kind=kind,
            key=(key or "")[:200],
            url=path,
            message=str(message or "")[:MESSAGE_CHARS],
            user=user,
            session_id=session_id,
        )
    except Exception:
        logger.exception("could not record a %s blocker", kind)
        return None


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
            record(self.request, "refusal", calling_site(), str(message))


def _rejected_forms(response):
    context = getattr(response, "context_data", None) or {}
    seen = set()
    for value in context.values():
        if isinstance(value, BaseForm) and value.is_bound and id(value) not in seen:
            seen.add(id(value))
            if value.errors:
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
            from auctions.form_friction import record_form_failure

            for form in _rejected_forms(response):
                record_form_failure(request, type(form).__name__[:100], form)
                request.form_failure_recorded = True
        except Exception:
            logger.exception("could not record a rejected form on %s", request.path)
        return response


def script_error_wanted(source: str, host: str) -> bool:
    """Whether a browser error came from our own scripts: not an extension, not another site's
    script (whose errors a browser hides as "Script error."), not a page served from elsewhere."""
    if not source:
        return False
    if source.startswith("/"):
        return True
    for scheme in ("https://", "http://"):
        if source.startswith(scheme):
            return source[len(scheme) :].split("/")[0].split(":")[0] == host.split(":")[0]
    return False
