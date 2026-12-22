"""Three emails about the speaker directory and the library, each once per person ever.

On unless ``SPEAKER_LIBRARY_EMAILS`` is false (wording approved 2026-12-20); none goes before ``SPEAKER_LIBRARY_EMAILS_START`` (February 2027) or ``FEATURE_EMAILS_START``.

* ``organizer_speakers``: :data:`SPEAKERS_AFTER` after someone first creates an auction or is made a
  club admin (``ClubMember.admin_since``): add yourself to the speaker directory, or find a speaker.
* ``organizer_library``: :data:`LIBRARY_AFTER` after the same moment, and at least :data:`GAP` after the
  first: the club's articles in the library, in the same words as the feature emails' ``library``; nobody
  gets both (``feature_emails.COVERED_BY``).
* ``speaker_name_match``: an account whose name matches a speaker in the directory that no account is
  linked to, :data:`NAME_MATCH_AFTER` after the account was made: add yourself. It never says the name is
  already there; it may be somebody else. Not to anyone the first email already asked.

Everybody already past those moments is due on the first run, so past auction creators and existing
admins are the one-time backfill, :data:`MOST_PER_RUN` a day and no more than half the feature emails'
shared daily cap (``feature_emails.daily_cap``, so nothing before ``FEATURE_EMAILS_START``), skipping anyone
another feature email reached in ``feature_emails.SPACING``, and stopping on ``check_reactions``. Each kind is a ``FeatureEmail`` row,
claimed by insert before sending (its unique constraint makes it once per person ever), and goes
through the ``feature_email`` template. Nobody unsubscribed, opted out of feature emails, bounced,
inactive or without a usable address; nothing while a ``FeatureEmailPause`` row exists.
"""

from __future__ import annotations

import datetime
import logging
import time

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.urls import reverse
from django.utils import timezone

from auctions import feature_emails

logger = logging.getLogger(__name__)

SPEAKERS_AFTER = datetime.timedelta(days=2)
LIBRARY_AFTER = datetime.timedelta(days=5)
#: The library email never lands within this of the speaker one (the backfill would send both at once).
GAP = datetime.timedelta(days=3)
NAME_MATCH_AFTER = datetime.timedelta(hours=24)
#: Emails one run sends, all kinds together: the backfill is spread over days.
MOST_PER_RUN = 300
RUN_SECONDS = 200


def enabled() -> bool:
    return bool(getattr(settings, "SPEAKER_LIBRARY_EMAILS", True))


def start_date() -> datetime.date | None:
    """``SPEAKER_LIBRARY_EMAILS_START``: none of these go before it (the owner, 2026-12-20: February).
    Blank or not a date keeps them off."""
    text = (getattr(settings, "SPEAKER_LIBRARY_EMAILS_START", "") or "").strip()
    try:
        return datetime.date.fromisoformat(text) if text else None
    except ValueError:
        logger.error("SPEAKER_LIBRARY_EMAILS_START %r isn't a date; these emails are off", text)
        return None


def _users(ids):
    return User.objects.filter(pk__in=ids, is_active=True).select_related("userdata").order_by("pk")


def organizers(due_before) -> set[int]:
    """Accounts that created an auction, or were made a club admin, before ``due_before``."""
    from auctions.models import Auction, ClubMember

    creators = Auction.objects.filter(is_deleted=False, created_by__isnull=False, date_posted__lte=due_before)
    admins = ClubMember.objects.filter(
        permission_admin=True, is_deleted=False, user__isnull=False, admin_since__lte=due_before
    )
    return set(creators.values_list("created_by_id", flat=True)) | set(admins.values_list("user_id", flat=True))


def _sent(kind: str, before=None) -> set[int]:
    from auctions.models import FeatureEmail

    rows = FeatureEmail.objects.filter(kind=kind)
    if before is not None:
        rows = rows.filter(sent_on__lte=before)
    return set(rows.values_list("user_id", flat=True))


def _organizer_speakers(now, run):
    for user in _users(organizers(now - SPEAKERS_AFTER) - _sent(SPEAKERS.key)):
        yield user, "", reverse("speaker_list")


def _organizer_library(now, run):
    ready = organizers(now - LIBRARY_AFTER) & _sent(SPEAKERS.key, before=now - GAP)
    for user in _users(ready - _sent(LIBRARY.key)):
        yield user, "", reverse("library")


def name_matches(now) -> list[User]:
    """Accounts at least :data:`NAME_MATCH_AFTER` old whose first and last name match an unlinked speaker's,
    and who have no speaker profile or claim of their own."""
    from auctions.models import Speaker
    from auctions.speaker_duplicates import name_key

    speakers = set()
    for name in Speaker.objects.filter(is_deleted=False, user__isnull=True).values_list("name", flat=True):
        words = name_key(name).split()
        if len(words) > 1:
            speakers.add((words[0], words[-1]))
    if not speakers:
        return []
    found = []
    accounts = (
        User.objects.filter(is_active=True, date_joined__lte=now - NAME_MATCH_AFTER)
        .exclude(last_name="")
        .exclude(pk__in=_sent(NAME_MATCH.key) | _sent(SPEAKERS.key))
        .exclude(speaker_profiles__isnull=False)
        .exclude(speaker_claims__isnull=False)
        .only("pk", "first_name", "last_name")
        .order_by("pk")
    )
    for account in accounts.iterator():
        words = name_key(f"{account.first_name} {account.last_name}").split()
        if len(words) > 1 and (words[0], words[-1]) in speakers:
            found.append(account.pk)
    return list(_users(found))


def _name_match(now, run):
    for user in name_matches(now):
        yield user, "", reverse("speaker_add_self")


SPEAKERS = feature_emails.Kind(
    "organizer_speakers",
    "Speakers for your club",
    "If you give talks, add yourself to the speaker directory so clubs can find you. Need a speaker? Find one there.",
    "Open the speaker directory",
    _organizer_speakers,
)
LIBRARY = feature_emails.Kind(
    "organizer_library",
    "Your club's articles, searchable",
    feature_emails.LIBRARY_SENTENCE,
    "Search the library",
    _organizer_library,
    second_button=feature_emails.LIBRARY_AI_BUTTON,
    second_path="/ai/",
)
NAME_MATCH = feature_emails.Kind(
    "speaker_name_match",
    "Do you give talks?",
    "If you speak at aquarium clubs, add yourself to the speaker directory so clubs can find you.",
    "Add yourself",
    _name_match,
)
KINDS = (SPEAKERS, LIBRARY, NAME_MATCH)


def _eligible(user, now, recently) -> bool:
    return feature_emails._eligible(user, now, recently)


def send_speaker_library_emails(now=None) -> int:
    """Send what's due, up to :data:`MOST_PER_RUN`. Returns how many went; 0 while switched off."""
    from django.db.models import Q

    from auctions.models import ClubMember, FeatureEmail

    if not enabled() or feature_emails.paused():
        return 0
    now = now or timezone.now()
    start = start_date()
    if start is None or timezone.localdate(now) < start:
        return 0
    # The feature emails' own safeguards: nothing before FEATURE_EMAILS_START (the daily cap is 0), a
    # complaint pause, and the shared daily cap, of which this backfill takes at most half so that the
    # regular feature emails are never starved by it.
    cap = feature_emails.daily_cap(timezone.localdate(now))
    if not cap or feature_emails.check_reactions(now):
        return 0
    today = timezone.localtime(now).replace(hour=0, minute=0, second=0, microsecond=0)
    ours = [kind.key for kind in KINDS]
    cap = min(MOST_PER_RUN, cap // 2 - FeatureEmail.objects.filter(sent_on__gte=today, kind__in=ours).count())
    if cap <= 0:
        return 0
    # Spacing against everyone else's feature emails; our own follow-ups are spaced by GAP.
    recently = set(
        FeatureEmail.objects.filter(sent_on__gte=now - feature_emails.SPACING)
        .filter(~Q(kind__in=ours))
        .values_list("user_id", flat=True)
    )
    # Made admin by a queryset update, which skips ClubMember.save: counts from now.
    ClubMember.objects.filter(permission_admin=True, admin_since__isnull=True).update(admin_since=now)
    sent = 0
    began = time.monotonic()
    for kind in KINDS:
        for user, about, path in kind.recipients(now, {}):
            if sent >= cap or time.monotonic() - began > RUN_SECONDS:
                return sent
            if not _eligible(user, now, recently) or feature_emails.already_said(user, kind.key):
                continue
            try:
                with transaction.atomic():
                    row = FeatureEmail.objects.create(user=user, kind=kind.key, about=about[:100])
            except IntegrityError:
                continue
            try:
                feature_emails._send(user, kind, path)
            except SoftTimeLimitExceeded:
                row.delete()
                raise
            except Exception:
                row.delete()
                logger.exception("%s email failed for user %s", kind.key, user.pk)
                continue
            sent += 1
    return sent
