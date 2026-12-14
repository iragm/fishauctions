"""Where people struggle, read out of what auctions already record: two reads on ``/mcp/admin/``.

``user_blockers`` (:mod:`auctions.blockers`) catches the moment the site says no. Most struggle here
never meets a "no": the site lets an organizer sell a lot, and then they undo it; it saves a rule, and
then they put it back; it takes a bid, and then the bid is removed. Each of those is already a row
(``AuctionHistory``, ``TapToPayAttempt``, ``RemotePrintJob``, ``VoiceCommandLog``, ``AbandonedBid``,
``Bid``, ``LotHistory``), so these reads mostly group what is there. Three history rows were added for
them: a single invoice's status change carries its old and new status in ``changed_fields``, and
``services.remove_bid`` writes a row saying whether the bidder or somebody else removed the bid.

=======================  ==========================================================================
``organizer_struggles``  people running an auction: sales undone or forced past an error, lots edited
                         over and over or deleted soon after being added, rules changed and changed
                         back, invoice adjustments removed, invoices sent back a step, the site owner
                         fixing somebody else's auction, Tap to Pay and phone printing that failed,
                         voice answers corrected or not understood
``buyer_struggles``      people bidding and selling: bids started and not placed (and whether they bid
                         later), bids removed, and chat questions on a lot nobody running it answered
=======================  ==========================================================================

A refused bid is a ``Blocker`` refusal keyed ``bid: <reason>`` (``views.PlaceBid`` and the palette's
``place_bid``), so it shows in
``user_blockers`` with the other refusals, not here.

Every signal comes back, a zero included, with a fixed paraphrase of what it means and one concrete
``step`` for the weekly blocker review (``routines/mcp-review.md`` in the project files) to copy into
its ledger. Its people and auctions are counts.

**Nobody is named, and nothing anybody typed comes back.** ``AuctionHistory.action`` is prose with
names in it (``"Checked in <name>"``), so it is only ever matched against the fixed wording our own
code writes (:data:`ACTION_PATTERNS`), and only the pattern's name and counts leave. Field names come
from ``changed_fields`` keys, which are model field names. Superusers' own actions are left out of
every signal except ``owner_fixed_it``, which is about them.

``rules_changed_back`` compares stored values, and ``history.changed_field_summary`` stores a foreign
key's "from" as its pk and its "to" as its name, so a related setting is caught only once it returns to
a value it was *set to* earlier in the window: the count is a floor. Redacted values never match.

**Every read is bounded** by ``days`` (on indexed timestamps) and :data:`MAX_ROWS` per table, and says
when it stopped early.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import timedelta
from typing import Any

from django.db.models import Q
from django.utils import timezone

from auctions.history import REDACTED
from auctions.palette_actions import DANGER_SAFE, Action, _error, _ok, _str

#: The most rows any one table is read for one answer.
MAX_ROWS = 20_000
#: A lot edited this many times in the window counts as edited over and over.
REEDIT_TIMES = 3
#: A lot deleted within this long of being added counts as added by mistake.
DELETED_SOON = timedelta(days=1)
#: Fields named per signal.
TOP_FIELDS = 8
#: A chat question younger than this hasn't had a fair chance to be answered.
ANSWER_GRACE = timedelta(days=1)
#: Abandoned-bid pairs looked up per query.
PAIRS_PER_QUERY = 500

#: What our own code writes into ``AuctionHistory.action``, matched from the start. Only the name of the
#: pattern, and a lot number used to pair rows, ever leave this module.
ACTION_PATTERNS = {
    "sale_undone": re.compile(r"^Cleared the winner on lot "),
    # selling.py writes two spaces here ("set " + " lot").
    "sale_forced": re.compile(r"^Ignored errors and set\s+lot "),
    "lot_edited": re.compile(r"^Edited lot (?P<lot>\S+?):?(?: |$)"),
    "lot_added": re.compile(r"^Added lot (?P<lot>\S+)"),
    "lot_deleted": re.compile(r"^Deleted lot (?P<lot>\S+)"),
    "adjustment_removed": re.compile(r"^Removed an adjustment from invoice"),
    # services.remove_bid's row, and the palette's ("Removed a bid of $5 on lot 12 ...").
    "bid_removed": re.compile(r"^Removed a bid (?:of \S+ )?on lot "),
}
#: Invoice stages in order. Moving left is sending an invoice back. The bulk actions only move forward;
#: ``InvoicePaid`` (the button and the palette) stores the move in ``changed_fields["status"]``.
INVOICE_STAGES = {"DRAFT": 0, "UNPAID": 1, "PAID": 2}
INVOICE_LABELS = {"DRAFT": "open", "UNPAID": "ready", "PAID": "paid"}

#: The paraphrase and the next step for every signal, so a quiet signal still says what it would mean.
ORGANIZER_SIGNALS: dict[str, tuple[str, str]] = {
    "sale_undone": (
        "A sale was recorded and then cleared to make the lot unsold.",
        "Open the set-winners flow (auctions/views/selling.py, the undo) and check what the page lets through "
        "before saving; suggest_feature for a check that would have caught the wrong sale.",
    ),
    "sale_forced": (
        "A sale was saved with 'ignore errors' past a warning the page showed.",
        "Read the warnings set-winners raises (auctions/views/selling.py, force_save); a warning people "
        "routinely override is either wrong or unclear: suggest_feature to fix or reword it.",
    ),
    "lot_reedited": (
        f"A lot was edited {REEDIT_TIMES} or more times in the window.",
        "Look at the fields below: the field edited most is the one the lot form gets wrong first; "
        "suggest_feature a better default or a clearer label for it.",
    ),
    "lot_deleted_soon": (
        "A lot was deleted within a day of being added.",
        "Check how lots get added twice or into the wrong auction (add_lot, bulk add); suggest_feature "
        "a duplicate warning or an auction picker if one is missing.",
    ),
    "rules_changed_back": (
        "An auction setting was changed and later set back to what it was.",
        "Each field below is a setting people try and undo: suggest_feature for help text or a preview "
        "on that field of the auction form.",
    ),
    "adjustment_removed": (
        "An invoice adjustment was added and then removed.",
        "Read the invoice adjustment form (auctions/views/invoices.py); suggest_feature if amount "
        "or discount-versus-charge is easy to get wrong.",
    ),
    "invoices_sent_back": (
        "An invoice was moved back a stage (paid to ready or open, ready to open).",
        "Check the invoice status buttons (invoice_buttons.html, views/ajax.py InvoicePaid): a paid invoice "
        "reopened usually means it was marked paid too early; suggest_feature a confirm or a clearer label.",
    ),
    "owner_fixed_it": (
        "A site owner changed an auction somebody else created: the organizer needed a hand.",
        "Each is a support case: find what the organizer couldn't do themselves (applies_to below) "
        "and suggest_feature so they can, or write help if they could and didn't know how.",
    ),
    "tap_to_pay_failed": (
        "A Tap to Pay attempt failed, was cancelled or expired.",
        "Read square_reconnects and read_logs around these days; a cluster on one auction is a setup "
        "problem for health.md, a spread is the app's payment flow (fishauctions-app).",
    ),
    "tap_to_pay_retried": (
        "An invoice needed more than one Tap to Pay attempt before it was paid.",
        "Compare with tap_to_pay_failed: retries that end in payment are friction at the table; "
        "suggest_feature on the app's payment screen if they are common.",
    ),
    "print_failed": (
        "Labels sent to a phone's printer failed or never reached the phone.",
        "Check list_app_crashes and the app's printer pairing; a line in health.md if it is the server "
        "side (push not delivered), suggest_feature on the app otherwise.",
    ),
    "voice_corrected": (
        "Voice filled in a field on set winners and the operator changed it.",
        "Read the auction's voice log page; recurring corrections are grammar to add (voice-set-winners "
        "skill, VoiceGrammar).",
    ),
    "voice_unmatched": (
        "Voice heard a sale it could not turn into a field.",
        "Read the auction's voice log page for what was heard; add the missing words to VoiceGrammar.",
    ),
}

BUYER_SIGNALS: dict[str, tuple[str, str]] = {
    "bid_typed_and_left": (
        "Somebody typed a bid on a lot page and left without pressing Place bid.",
        "If few of them bid later, the bid box or the price shown is the problem: suggest_feature on "
        "the lot page's bid controls (view_lot_images.html).",
    ),
    "bid_blocked": (
        "Somebody pressed Place bid and was told they can't bid.",
        "Read user_blockers for the bid: refusals behind it; a common reason that the person could fix "
        "(join, pick a location) wants a button right there: suggest_feature.",
    ),
    "bid_confirm_cancelled": (
        "Somebody opened the bid confirmation and cancelled it.",
        "Read what the confirmation says (lot page); if they rarely bid later it may be alarming or "
        "unclear: suggest_feature to reword it.",
    ),
    "bid_removed": (
        "A bid was removed after it was placed, by the bidder or by somebody running the auction.",
        "Removals by the bidder are usually a mistyped amount: suggest_feature for a clearer amount check "
        "before the bid is placed. Removals by somebody else are a seller or organizer fixing it for them.",
    ),
    "question_unanswered": (
        "Somebody asked about a lot in its chat and neither its seller nor anybody running the auction "
        "answered within a day.",
        "suggest_feature to make sure the seller is told (LotNotifications, chat email), or write help "
        "on how sellers see questions.",
    ),
}


NEXT_ACTION_WINDOW = timedelta(minutes=30)

#: Cancels whose half-hour windows one query ORs together.
WINDOWS_PER_QUERY = 100


def _next_actions(rows: list[tuple]) -> dict[str, int]:
    """What each cancelled bid confirmation was followed by, within ``NEXT_ACTION_WINDOW``, as counts.

    ``rows`` are ``(lot_id, auction_id, user_id, stage, when)``. Read off the person's own rows after the
    cancel: a bid, joining the auction, another page view; no row is the person leaving. The first thing
    they did counts. Cancels too recent for the window to have closed are left out. Signed-in people only,
    because the beacon is, so signing in is never the next step.
    """
    from auctions.models import AuctionTOS, Bid, PageView

    now = timezone.now()
    rows = [row for row in rows if row[4] + NEXT_ACTION_WINDOW <= now]
    events: dict[Any, list[tuple]] = defaultdict(list)

    def windows(field: str, chunk: list[tuple]) -> Q:
        # Only each cancel's own half hour, not everything its person did since their earliest cancel.
        found = Q(pk__in=[])
        for _lot, _auction, user_id, _stage, when in chunk:
            found |= Q(**{"user_id": user_id, f"{field}__gt": when, f"{field}__lte": when + NEXT_ACTION_WINDOW})
        return found

    for start in range(0, len(rows), WINDOWS_PER_QUERY):
        chunk = rows[start : start + WINDOWS_PER_QUERY]
        for user_id, lot_id, auction_id, when in Bid.objects.filter(windows("last_bid_time", chunk)).values_list(
            "user_id", "lot_number_id", "lot_number__auction_id", "last_bid_time"
        ):
            events[user_id].append((when, "bid", lot_id, auction_id))
        for user_id, auction_id, when in AuctionTOS.objects.filter(windows("createdon", chunk)).values_list(
            "user_id", "auction_id", "createdon"
        ):
            events[user_id].append((when, "join", None, auction_id))
        for user_id, lot_id, when in PageView.objects.filter(windows("date_start", chunk)).values_list(
            "user_id", "lot_number_id", "date_start"
        ):
            events[user_id].append((when, "page", lot_id, None))
    counts: Counter = Counter()
    for lot_id, auction_id, user_id, _stage, when in rows:
        later = sorted((e for e in events[user_id] if when < e[0] <= when + NEXT_ACTION_WINDOW), key=lambda e: e[0])
        # A bid or join in another auction isn't this cancel's follow-up; a page view of this lot is a reload.
        for _when, kind, event_lot, event_auction in later:
            if kind in ("join", "bid") and event_auction != auction_id:
                continue
            if kind == "bid":
                counts["bid on this lot" if event_lot == lot_id else "bid on another lot"] += 1
            elif kind == "join":
                counts["joined the auction"] += 1
            else:
                counts["reloaded this lot" if event_lot == lot_id else "viewed another page"] += 1
            break
        else:
            counts["nothing, left"] += 1
    return dict(counts)


def _days(params: dict[str, Any]) -> int:
    from .admin_reports import _days as days

    return days(params, default=7, most=90)


def _auction(params: dict[str, Any]):
    """``(auction or None, problem or None)`` for the optional ``auction`` slug."""
    from auctions.models import Auction

    slug = _str(params, "auction")
    if not slug:
        return None, None
    auction = Auction.objects.filter(slug=slug).first()
    if not auction:
        return None, "No auction has that slug. Leave auction out to read every auction."
    return auction, None


def _person(user_id) -> str:
    return f"u{user_id}" if user_id else "(system)"


def _signal(name: str, table: dict[str, tuple[str, str]], times: int, auctions, people, **detail) -> dict[str, Any]:
    what, step = table[name]
    row = {"signal": name, "what": what, "times": times, "auctions": len(auctions), "people": len(people)}
    row.update({key: value for key, value in detail.items() if value not in (None, "", [], {})})
    row["step"] = step
    return row


def _ranked(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[str]]:
    seen = sorted((row for row in rows if row["times"]), key=lambda r: (-r["people"], -r["times"], r["signal"]))
    return seen, [row["signal"] for row in rows if not row["times"]]


def _capped(queryset, fields: tuple[str, ...], order: str):
    rows = list(queryset.order_by(order).values_list(*fields)[: MAX_ROWS + 1])
    return rows[:MAX_ROWS], len(rows) > MAX_ROWS


def _history_signals(since, auction) -> tuple[list[dict[str, Any]], bool]:
    """Every signal read off ``AuctionHistory``."""
    from auctions.models import AuctionHistory

    history = AuctionHistory.objects.filter(timestamp__gte=since)
    if auction:
        history = history.filter(auction=auction)
    # Oldest first, so "changed back" and "added then deleted" read in order.
    rows, stopped = _capped(
        history,
        (
            "auction_id",
            "user_id",
            "user__is_superuser",
            "auction__created_by_id",
            "action",
            "applies_to",
            "changed_fields",
            "timestamp",
        ),
        "timestamp",
    )
    seen: dict[str, dict[str, Any]] = defaultdict(lambda: {"times": 0, "auctions": set(), "people": set()})

    def hit(name: str, auction_id, user_id) -> None:
        seen[name]["times"] += 1
        seen[name]["auctions"].add(auction_id)
        seen[name]["people"].add(_person(user_id))

    edits: Counter = Counter()
    edit_people: dict[tuple, set] = defaultdict(set)
    edit_fields: dict[tuple, Counter] = defaultdict(Counter)
    added: dict[tuple, Any] = {}
    values_seen: dict[tuple, list] = {}
    changed_back_fields: Counter = Counter()
    owner_areas: Counter = Counter()
    sent_back: Counter = Counter()
    for auction_id, user_id, is_superuser, creator_id, action, applies_to, changed, when in rows:
        action = action or ""
        if is_superuser:
            if user_id != creator_id:
                hit("owner_fixed_it", auction_id, user_id)
                owner_areas[(applies_to or "OTHER").lower()] += 1
            continue
        for name in ("sale_undone", "sale_forced", "adjustment_removed"):
            if ACTION_PATTERNS[name].match(action):
                hit(name, auction_id, user_id)
        if match := ACTION_PATTERNS["lot_edited"].match(action):
            key = (auction_id, match["lot"])
            edits[key] += 1
            edit_people[key].add(_person(user_id))
            for field in changed or {}:
                edit_fields[key][field] += 1
        elif match := ACTION_PATTERNS["lot_added"].match(action):
            added[(auction_id, match["lot"])] = when
        elif match := ACTION_PATTERNS["lot_deleted"].match(action):
            posted = added.pop((auction_id, match["lot"]), None)
            if posted and when - posted <= DELETED_SOON:
                hit("lot_deleted_soon", auction_id, user_id)
        status = changed.get("status") if applies_to == "INVOICES" and isinstance(changed, dict) else None
        if isinstance(status, dict):
            old, new = INVOICE_STAGES.get(status.get("from")), INVOICE_STAGES.get(status.get("to"))
            if old is not None and new is not None and new < old:
                hit("invoices_sent_back", auction_id, user_id)
                sent_back[f"{INVOICE_LABELS[status['from']]} to {INVOICE_LABELS[status['to']]}"] += 1
        if applies_to == "RULES" and isinstance(changed, dict):
            for field, change in changed.items():
                if not isinstance(change, dict):
                    continue
                key = (auction_id, field)
                to = change.get("to")
                earlier = values_seen.setdefault(key, [change.get("from")])
                if to != REDACTED and to in earlier:
                    hit("rules_changed_back", auction_id, user_id)
                    changed_back_fields[field] += 1
                    # Counted once per return; the trail starts again from here.
                    values_seen[key] = [to]
                else:
                    earlier.append(to)
    reedit_fields: Counter = Counter()
    for key, count in edits.items():
        if count >= REEDIT_TIMES:
            seen["lot_reedited"]["times"] += 1
            seen["lot_reedited"]["auctions"].add(key[0])
            seen["lot_reedited"]["people"].update(edit_people[key])
            reedit_fields.update(edit_fields[key])
    details = {
        "lot_reedited": {
            "unit": "lots",
            "fields": [name for name, _n in reedit_fields.most_common(TOP_FIELDS)],
        },
        "rules_changed_back": {"fields": [name for name, _n in changed_back_fields.most_common(TOP_FIELDS)]},
        "owner_fixed_it": {"areas": dict(owner_areas.most_common())},
        "invoices_sent_back": {"moves": dict(sent_back.most_common())},
    }
    names = (
        "sale_undone",
        "sale_forced",
        "lot_reedited",
        "lot_deleted_soon",
        "rules_changed_back",
        "adjustment_removed",
        "invoices_sent_back",
        "owner_fixed_it",
    )
    return [
        _signal(
            name,
            ORGANIZER_SIGNALS,
            seen[name]["times"],
            seen[name]["auctions"],
            seen[name]["people"],
            **details.get(name, {}),
        )
        for name in names
    ], stopped


def _device_signals(since, auction) -> tuple[list[dict[str, Any]], bool]:
    """Tap to Pay, phone printing and voice."""
    from auctions.models import RemotePrintJob, TapToPayAttempt, VoiceCommandLog

    stopped = False
    attempts = TapToPayAttempt.objects.filter(createdon__gte=since).exclude(created_by__is_superuser=True)
    if auction:
        attempts = attempts.filter(invoice__auction=auction)
    rows, cut = _capped(attempts, ("invoice_id", "invoice__auction_id", "created_by_id", "outcome"), "-createdon")
    stopped |= cut
    failed = {"times": 0, "auctions": set(), "people": set(), "outcomes": Counter()}
    per_invoice: dict[int, list[str]] = defaultdict(list)
    invoice_auction: dict[int, Any] = {}
    invoice_people: dict[int, set] = defaultdict(set)
    for invoice_id, auction_id, user_id, outcome in rows:
        per_invoice[invoice_id].append(outcome)
        invoice_auction[invoice_id] = auction_id
        invoice_people[invoice_id].add(_person(user_id))
        if outcome in (
            TapToPayAttempt.OUTCOME_FAILED,
            TapToPayAttempt.OUTCOME_CANCELED,
            TapToPayAttempt.OUTCOME_EXPIRED,
        ):
            failed["times"] += 1
            failed["auctions"].add(auction_id)
            failed["people"].add(_person(user_id))
            failed["outcomes"][outcome] += 1
    retried = [
        invoice_id
        for invoice_id, outcomes in per_invoice.items()
        if len(outcomes) > 1 and TapToPayAttempt.OUTCOME_CAPTURED in outcomes
    ]
    signals = [
        _signal(
            "tap_to_pay_failed",
            ORGANIZER_SIGNALS,
            failed["times"],
            failed["auctions"],
            failed["people"],
            outcomes=dict(failed["outcomes"]),
        ),
        _signal(
            "tap_to_pay_retried",
            ORGANIZER_SIGNALS,
            len(retried),
            {invoice_auction[i] for i in retried},
            set().union(*(invoice_people[i] for i in retried)) if retried else set(),
            unit="invoices",
        ),
    ]

    # A print job names no auction, so with one auction asked for it isn't measured at all, rather than
    # reported quiet.
    if not auction:
        jobs = RemotePrintJob.objects.filter(
            created_at__gte=since,
            status__in=(RemotePrintJob.STATUS_FAILED, RemotePrintJob.STATUS_UNREACHABLE),
        ).exclude(user__is_superuser=True)
        rows, cut = _capped(jobs, ("user_id", "status"), "-created_at")
        stopped |= cut
        signals.append(
            _signal(
                "print_failed",
                ORGANIZER_SIGNALS,
                len(rows),
                set(),
                {_person(user) for user, _status in rows},
                statuses=dict(Counter(status for _user, status in rows)),
                note="Print jobs name no auction." if rows else "",
            )
        )

    voice = VoiceCommandLog.objects.filter(createdon__gte=since).exclude(user__is_superuser=True)
    if auction:
        voice = voice.filter(auction=auction)
    rows, cut = _capped(voice, ("auction_id", "user_id", "slot", "corrected_to"), "-createdon")
    stopped |= cut
    corrected = [(a, u, slot) for a, u, slot, to in rows if slot and to]
    unmatched = [(a, u) for a, u, slot, _to in rows if not slot]
    signals.append(
        _signal(
            "voice_corrected",
            ORGANIZER_SIGNALS,
            len(corrected),
            {a for a, _u, _s in corrected},
            {_person(u) for _a, u, _s in corrected},
            fields=dict(Counter(slot for _a, _u, slot in corrected).most_common(TOP_FIELDS)),
        )
    )
    signals.append(
        _signal(
            "voice_unmatched",
            ORGANIZER_SIGNALS,
            len(unmatched),
            {a for a, _u in unmatched},
            {_person(u) for _a, u in unmatched},
        )
    )
    return signals, stopped


def _scope_note(auction) -> dict[str, Any]:
    from .admin_reports import fence

    return {"auction": fence(auction.title)} if auction else {}


def organizer_struggles(request, params: dict[str, Any]) -> dict[str, Any]:
    """Struggle signals from running an auction, out of the auction's own history and devices."""
    auction, problem = _auction(params)
    if problem:
        return _error(problem)
    days = _days(params)
    since = timezone.now() - timedelta(days=days)
    history, stopped_history = _history_signals(since, auction)
    devices, stopped_devices = _device_signals(since, auction)
    seen, quiet = _ranked(history + devices)
    stopped = stopped_history or stopped_devices
    summary = (
        f"In {days} days: {len(seen)} of {len(seen) + len(quiet)} organizer struggle signals showed up"
        + (f", the most people on {seen[0]['signal']} ({seen[0]['people']})." if seen else ".")
        + " Each one is a ledger entry with its step, even once."
    )
    if stopped:
        summary += f" Stopped at {MAX_ROWS:,} rows of one table: ask for fewer days."
    return _ok(
        summary,
        days=days,
        **_scope_note(auction),
        signals=seen,
        quiet=quiet,
        stopped_early=stopped,
        note=(
            "people and auctions are counts; superusers are left out except in owner_fixed_it. Fields are "
            "model field names. Paraphrase, never name anybody."
        ),
    )


def buyer_struggles(request, params: dict[str, Any]) -> dict[str, Any]:
    """Struggle signals from bidding and selling: bids not placed, bids removed, questions unanswered."""
    from auctions.friction_models import AbandonedBid
    from auctions.models import AuctionHistory, AuctionTOS, Bid, LotHistory

    auction, problem = _auction(params)
    if problem:
        return _error(problem)
    days = _days(params)
    since = timezone.now() - timedelta(days=days)
    stopped = False
    signals = []

    abandoned = AbandonedBid.objects.filter(updatedon__gte=since).exclude(user__is_superuser=True)
    if auction:
        abandoned = abandoned.filter(lot__auction=auction)
    rows, cut = _capped(abandoned, ("lot_id", "lot__auction_id", "user_id", "stage", "updatedon"), "-updatedon")
    stopped |= cut
    last_bid: dict[tuple, Any] = {}
    pairs = sorted({(row[0], row[2]) for row in rows})
    for start in range(0, len(pairs), PAIRS_PER_QUERY):
        # Only the (lot, person) pairs that gave up, live bids or removed ones.
        match = Q()
        for lot_id, user_id in pairs[start : start + PAIRS_PER_QUERY]:
            match |= Q(lot_number_id=lot_id, user_id=user_id)
        bids = Bid.objects.filter(match, last_bid_time__gte=since).values_list(
            "lot_number_id", "user_id", "last_bid_time"
        )
        for lot_id, user_id, when in bids:
            key = (lot_id, user_id)
            last_bid[key] = max(when, last_bid.get(key, when))
    for stage, name in (
        ("typed", "bid_typed_and_left"),
        ("blocked", "bid_blocked"),
        ("confirm", "bid_confirm_cancelled"),
    ):
        stage_rows = [row for row in rows if row[3] == stage]
        came_back = sum(
            1 for lot_id, _a, user_id, _s, when in stage_rows if last_bid.get((lot_id, user_id), when) > when
        )
        signals.append(
            _signal(
                name,
                BUYER_SIGNALS,
                len(stage_rows),
                {a for _l, a, *_r in stage_rows},
                {_person(u) for _l, _a, u, *_r in stage_rows},
                bid_later=came_back if stage_rows else None,
                next_action=_next_actions(stage_rows) if name == "bid_confirm_cancelled" else None,
                unit="lots",
            )
        )

    # Read off the auction's history, not Bid.is_deleted: bans, deactivated lots and account merges also
    # set that, and none of them is somebody struggling.
    removals = AuctionHistory.objects.filter(
        timestamp__gte=since, applies_to="LOTS", action__startswith="Removed a bid "
    ).exclude(user__is_superuser=True)
    if auction:
        removals = removals.filter(auction=auction)
    rows, cut = _capped(removals, ("auction_id", "user_id", "action", "changed_fields"), "-timestamp")
    stopped |= cut
    rows = [row for row in rows if ACTION_PATTERNS["bid_removed"].match(row[2] or "")]
    by = Counter(
        ((fields or {}).get("bid") or {}).get("from", "someone else") if isinstance(fields, dict) else "someone else"
        for _a, _u, _action, fields in rows
    )
    signals.append(
        _signal(
            "bid_removed",
            BUYER_SIGNALS,
            len(rows),
            {a for a, *_r in rows},
            {_person(u) for _a, u, *_r in rows},
            removed_by=dict(by),
        )
    )

    chat = LotHistory.objects.filter(timestamp__gte=since, changed_price=False, removed=False, lot__isnull=False)
    if auction:
        chat = chat.filter(lot__auction=auction)
    rows, cut = _capped(
        chat,
        (
            "lot_id",
            "lot__auction_id",
            "lot__user_id",
            "lot__auctiontos_seller__user_id",
            "lot__auction__created_by_id",
            "user_id",
            "user__is_superuser",
            "timestamp",
        ),
        "timestamp",
    )
    stopped |= cut
    running: dict[Any, set] = defaultdict(set)
    for auction_id, user_id in AuctionTOS.objects.filter(
        auction_id__in={row[1] for row in rows if row[1]}, is_admin=True, user__isnull=False
    ).values_list("auction_id", "user_id"):
        running[auction_id].add(user_id)
    waiting: dict[int, tuple] = {}
    for lot_id, auction_id, seller_id, tos_seller_id, organizer_id, user_id, is_superuser, when in rows:
        if not user_id:
            continue
        # The seller (by account or by the auction's own record of them), the organizer, an auction admin
        # or the site owner saying anything answers it.
        if is_superuser or user_id in (seller_id, tos_seller_id, organizer_id) or user_id in running[auction_id]:
            waiting.pop(lot_id, None)
        elif lot_id not in waiting:
            waiting[lot_id] = (auction_id, user_id, when)
    cutoff = timezone.now() - ANSWER_GRACE
    waiting = {lot: row for lot, row in waiting.items() if row[2] <= cutoff}
    signals.append(
        _signal(
            "question_unanswered",
            BUYER_SIGNALS,
            len(waiting),
            {a for a, _u, _w in waiting.values() if a},
            {_person(u) for _a, u, _w in waiting.values()},
            unit="lots",
        )
    )
    seen, quiet = _ranked(signals)
    summary = (
        f"In {days} days: {len(seen)} of {len(seen) + len(quiet)} bidder and seller struggle signals showed up"
        + (f", the most people on {seen[0]['signal']} ({seen[0]['people']})." if seen else ".")
        + " Refused bids are in user_blockers (where: bid: ...)."
    )
    if stopped:
        summary += f" Stopped at {MAX_ROWS:,} rows of one table: ask for fewer days."
    return _ok(
        summary,
        days=days,
        **_scope_note(auction),
        signals=seen,
        quiet=quiet,
        stopped_early=stopped,
        note="people and auctions are counts; superusers left out. Paraphrase, never name anybody.",
    )


_PARAMS = {
    "days": "integer, optional, default 7, at most 90. How far back to look.",
    "auction": "string, optional. One auction's slug, to read only its history.",
}

READS: list[Action] = [
    Action(
        name="organizer_struggles",
        description=(
            "Where people running an auction struggle, read from its history: sales undone or forced past "
            "a warning, lots edited over and over or deleted right after adding, settings changed and "
            "changed back, invoice adjustments removed, invoices sent back a stage, the site owner fixing "
            "somebody's auction, Tap to Pay and phone printing failures, voice corrections. Each signal "
            "with counts and one next step for the blocker ledger. Nobody is named."
        ),
        params=_PARAMS,
        danger=DANGER_SAFE,
        resolver=organizer_struggles,
    ),
    Action(
        name="buyer_struggles",
        description=(
            "Where bidders and sellers struggle: bids typed and left, blocked or cancelled at the "
            "confirmation (and how many bid later), bids removed after placing, and lot chat questions "
            "the seller never answered. Each signal with counts and one next step for the blocker "
            "ledger. Nobody is named."
        ),
        params=_PARAMS,
        danger=DANGER_SAFE,
        resolver=buyer_struggles,
    ),
]
