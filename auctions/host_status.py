"""A warning before the hosting company restarts the server.

The host announces maintenance on a public status page (Atlassian Statuspage) and nowhere else, so a
restart could arrive unannounced. ``watch()`` reads the page's open incidents and upcoming maintenance
windows and emails the owner once for each one that names this kind of server.

Off unless ``HOST_STATUS_URL`` is set. ``HOST_STATUS_MATCH`` is the regular expression an announcement
has to match (the default, ``VPS``, skips the shared-hosting servers that fill the page).

Only a notice ahead of time is worth an email: nothing here reports a restart that already happened.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime

import httpx
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

FEEDS = ("incidents/unresolved.json", "scheduled-maintenances/upcoming.json")
REMEMBER_SECONDS = 60 * 60 * 24 * 60  # an announcement stays on the page for weeks before its window
MAX_BYTES = 2_000_000
MAX_EMAILS_PER_RUN = 5  # a pattern that matches everything must not send a page's worth of mail
_SEEN_KEY = "host_status:told:{}"
# Not "verifying" or "monitoring": by then the work is done, and a first sighting would be news of a
# restart that already happened.
_AHEAD = {"scheduled", "investigating", "identified", "in_progress"}


def _pattern() -> re.Pattern | None:
    raw = settings.HOST_STATUS_MATCH or "VPS"
    # A double-quoted .env value turns \b into a backspace, which compiles and then matches nothing.
    if any(not ch.isprintable() for ch in raw):
        logger.error("HOST_STATUS_MATCH holds a control character (single-quote it in .env); host status not watched")
        return None
    try:
        return re.compile(raw, re.IGNORECASE)
    except re.error:
        logger.error("HOST_STATUS_MATCH is not a valid regular expression; host status not watched")
        return None


def _fetch(base: str, feed: str) -> list[dict]:
    """One feed's announcements. A page that is down or changed shape is an empty list and a log line."""
    url = f"{base.rstrip('/')}/api/v2/{feed}"
    try:
        with httpx.Client(timeout=10, follow_redirects=False) as client, client.stream("GET", url) as response:
            response.raise_for_status()
            body = b""
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_BYTES:
                    raise ValueError
        data = json.loads(body)
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Host status page %s not read: %s", feed, type(exc).__name__)
        return []
    if not isinstance(data, dict):
        return []
    rows = data.get("incidents") or data.get("scheduled_maintenances") or []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _text(value, limit: int) -> str:
    """Somebody else's words, as one plain line: no control characters, nothing a header could split on."""
    return re.sub(r"\s+", " ", "".join(ch for ch in str(value or "") if ch.isprintable() or ch.isspace())).strip()[
        :limit
    ]


def _when(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def _matches(row: dict, pattern: re.Pattern) -> bool:
    updates = row.get("incident_updates") if isinstance(row.get("incident_updates"), list) else []
    components = row.get("components") if isinstance(row.get("components"), list) else []
    parts = [row.get("name")]
    parts += [update.get("body") for update in updates if isinstance(update, dict)]
    parts += [component.get("name") for component in components if isinstance(component, dict)]
    return bool(pattern.search(" ".join(_text(part, 2000) for part in parts)))


def _message(row: dict) -> tuple[str, str]:
    name = _text(row.get("name"), 120) or "Maintenance"
    updates = row.get("incident_updates") if isinstance(row.get("incident_updates"), list) else []
    updates = [u for u in updates if isinstance(u, dict)]
    lines = [name]
    start, end = _when(row.get("scheduled_for")), _when(row.get("scheduled_until"))
    zone = timezone.get_default_timezone()
    if start:
        window = f"Planned for {timezone.localtime(start, zone):%a %Y-%m-%d %H:%M %Z}"
        if end:
            window += f" to {timezone.localtime(end, zone):%a %Y-%m-%d %H:%M %Z}"
        lines.append(window + ".")
    if updates:
        lines.append(_text(updates[0].get("body"), 600))
    link = _text(row.get("shortlink"), 200)
    if link.startswith("https://"):
        lines.append(link)
    return f"Server host: {name}", "\n\n".join(line for line in lines if line)


def watch() -> int:
    """Email the owner about each matching announcement not yet told. Returns how many were sent."""
    from post_office import mail

    base = getattr(settings, "HOST_STATUS_URL", "")
    if not base or not settings.ADMINS:
        return 0
    if not base.startswith("https://"):
        logger.error("HOST_STATUS_URL must start with https://; host status not watched")
        return 0
    pattern = _pattern()
    if pattern is None:
        return 0
    sent = 0
    for feed in FEEDS:
        for row in _fetch(base, feed):
            identifier = _text(row.get("id"), 64)
            status = row.get("status")
            if not identifier or not isinstance(status, str) or status not in _AHEAD or not _matches(row, pattern):
                continue
            try:
                subject, message = _message(row)
            except (TypeError, ValueError, OverflowError):
                subject, message = "Server host: maintenance announced", _text(row.get("name"), 120)
            # The window is part of what was told: one moved to another day is told again.
            window = _text(row.get("scheduled_for"), 40) + _text(row.get("scheduled_until"), 40)
            key = _SEEN_KEY.format(hashlib.sha256(f"{identifier}|{window}".encode()).hexdigest())
            try:
                # add() is the claim: two workers can't both send, and a cache that is down sends nothing
                # rather than the same email every run.
                if not cache.add(key, "1", timeout=REMEMBER_SECONDS):
                    continue
            except Exception:
                return sent
            if sent >= MAX_EMAILS_PER_RUN:
                cache.delete(key)
                return sent
            try:
                # Queued, not priority "now": a send that fails at once is swallowed and never retried,
                # while the queue goes out within the minute and retries.
                mail.send([settings.ADMINS[0][1]], settings.DEFAULT_FROM_EMAIL, subject=subject, message=message)
            except Exception:
                cache.delete(key)  # not told after all; the next run tries again
                raise
            sent += 1
    return sent
