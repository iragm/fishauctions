"""``usage_stats`` on ``/mcp/admin/``: what people actually use, to decide what to make simpler.

The site is stable, so the next work is taking things away and folding things together, and that needs
counts rather than feel. One read, four sections, each settling a kind of "keep, simplify or drop":

==============  ===========================================================================================
``ai``          who said "Not interested in AI features" on the connect-an-agent banner (by what they run),
                who has an agent connected, agent calls by client, and what the site's own model spent
                per surface (palette, ``/ai/``, background jobs)
``commands``    every registry skill by how often agents and the palette used it, split read / write /
                page, the skills nobody used in the window, palette searches by result, voice by slot
``mobile``      app devices by platform and version, active in the window, push, offline ops, remote
                printing, Tap to Pay, label print methods and crashes
``auctions``    auctions that ran in the window: each rule's share changed from its default (the rarely
                changed ones are the ones to hide), which on-the-day features they used, and which
                auction pages signed-in people opened
==============  ===========================================================================================

**Nobody is named**: everything is a count. Client names (an OAuth client names itself) and tool names
that aren't ours are fenced. Superusers are left out of the people counted, so the owner's own testing
doesn't read as adoption. Every read is bounded by ``days`` and by :data:`MAX_ROWS` per table, and says
when it stopped early.

"Not interested" is a flag on ``UserData`` with no date, so that count is all time, not the window.
``MobileDevice.last_seen`` moves when the app registers or refreshes its push token, so "active" means
"opened the app", not "used it for something". Chat is ``LotHistory`` rows a person wrote
(``changed_price=False``).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

from django.db.models import Case, CharField, Count, F, Q, Value, When
from django.utils import timezone

from auctions import palette_actions
from auctions.palette_actions import DANGER_CONFIRM, DANGER_NAVIGATE, DANGER_SAFE, Action, _error, _int, _ok, _str

#: The most rows of any one table a section reads; past it the section says it stopped early.
MAX_ROWS = 100_000

#: How many rows a ranked list shows.
TOP = 25

#: How many rows a ranked list shows when all four sections come at once.
ALL_TOP = 10

SECTIONS = ("ai", "commands", "mobile", "auctions")

#: Auction rules that aren't settings to simplify: dates, the description and which club.
NOT_A_RULE = frozenset(
    {
        "summernote_description",
        "date_start",
        "date_end",
        "lot_submission_start_date",
        "lot_submission_end_date",
        "date_online_bidding_ends",
        "date_online_bidding_starts",
        "club",
    }
)

fence = palette_actions.untrusted_short

#: The result types the palette's own script posts (``CommandPaletteSearch.result_type``).
SEARCH_RESULT_TYPES = frozenset({"auction", "lot", "club", "clubmember", "page", "default"})

#: What ``usage.outcome_of`` writes into ``MCPCall.outcome``, a field with no choices.
OUTCOMES = frozenset({"ok", "error", "needs_info", "empty", "unknown_tool", "bad_request", "mismatch"})


def _share(part: int, whole: int) -> int:
    return round(100 * part / whole) if whole else 0


def _capped(queryset, fields: tuple[str, ...]) -> tuple[list[tuple], bool]:
    rows = list(queryset.values_list(*fields)[: MAX_ROWS + 1])
    return rows[:MAX_ROWS], len(rows) > MAX_ROWS


def _superusers() -> set[int]:
    from django.contrib.auth.models import User

    return set(User.objects.filter(is_superuser=True).values_list("pk", flat=True))


def _kind(action: Action | None) -> str:
    if action is None:
        return "unknown"
    if action.danger == DANGER_CONFIRM:
        return "write"
    if action.danger == DANGER_NAVIGATE:
        return "page"
    return "read"


def _value(field, value, ours: frozenset = frozenset()) -> str:
    """A grouped value as it can leave: bare when it is one of the field's own choices, fenced and redacted
    when somebody's phone or browser sent it (``app_version``, an offline op's type, a search's result type)."""
    if value in (None, ""):
        return "unknown"
    if value in ours:
        return str(value)
    if field is not None and field.choices and value in {choice for choice, _label in field.flatchoices}:
        return str(value)
    from auctions.mcp.admin import redact

    return fence(redact(str(value)))


def _counted(
    queryset, field: str, limit: int | None = None, ours: frozenset = frozenset(), trusted: bool = False
) -> list[dict[str, Any]]:
    """``[{"value": ..., "n": ...}]``, most first. Rows, not a dict keyed by the value: ``private_result``
    scrubs values, never keys."""
    model_field = queryset.model._meta.get_field(field)
    pairs = queryset.values_list(field).annotate(n=Count("pk")).order_by("-n").values_list(field, "n")
    if limit:
        pairs = pairs[:limit]
    return [
        {"value": (value or "unknown") if trusted else _value(model_field, value, ours), "n": n} for value, n in pairs
    ]


# ---------------------------------------------------------------------------------------------- ai


def _people_with_an_agent() -> tuple[set[int], set[int]]:
    """``(live API key, OAuth sign-in)`` user ids: what :func:`auctions.mcp.auth.has_ai_agent` checks, in bulk."""
    from auctions.mcp import auth as mcp_auth
    from auctions.models import UserAPIKey

    now = timezone.now()
    keys = set(
        UserAPIKey.objects.filter(is_active=True)
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
        .values_list("user_id", flat=True)
    )
    signed_in: set[int] = set()
    if mcp_auth.oauth_enabled():
        from oauth2_provider.models import get_refresh_token_model

        signed_in = set(
            get_refresh_token_model().objects.filter(revoked__isnull=True).values_list("user_id", flat=True)
        )
    return keys, signed_in


def _admins() -> tuple[set[int], set[int]]:
    """``(auction admins, club admins)``: everyone the banner is shown to, on one ribbon or the other."""
    from auctions.models import Auction, AuctionTOS, ClubMember

    auction = set(
        Auction.objects.filter(is_deleted=False, created_by__isnull=False).values_list("created_by_id", flat=True)
    )
    auction |= set(AuctionTOS.objects.filter(is_admin=True, user__isnull=False).values_list("user_id", flat=True))
    runs_auctions = Q(permission_admin=True) | Q(permission_manage_auctions=True)
    clubs_with_auctions = Auction.objects.filter(is_deleted=False, club__isnull=False).values("club_id")
    auction |= set(
        ClubMember.objects.filter(
            runs_auctions, club_id__in=clubs_with_auctions, is_deleted=False, user__isnull=False
        ).values_list("user_id", flat=True)
    )
    any_permission = Q()
    for field in ClubMember._meta.fields:
        if field.name.startswith("permission_"):
            any_permission |= Q(**{field.name: True})
    club = set(
        ClubMember.objects.filter(any_permission, is_deleted=False, user__isnull=False).values_list(
            "user_id", flat=True
        )
    )
    return auction, club


def _surface(tools_offered: str, request_id: str, response_kind: str) -> str:
    if tools_offered == "ai":
        return "ai_page"
    if request_id:
        return "palette"
    return "background"


def ai_section(since, staff: set[int], top: int = TOP) -> dict[str, Any]:
    from auctions.mcp.usage import FAILURE_OUTCOMES
    from auctions.models import LLMUsage, MCPCall, UserData

    hidden = set(UserData.objects.filter(hide_ai_agent_banner=True).values_list("user_id", flat=True)) - staff
    auction_admins, club_admins = (people - staff for people in _admins())
    admins = auction_admins | club_admins
    keys, signed_in = _people_with_an_agent()
    agents = (keys | signed_in) - staff
    banner = {
        "not_interested": len(hidden),
        "not_interested_auction_admins": len(hidden & auction_admins),
        "not_interested_club_admins": len(hidden & club_admins),
        "not_interested_who_run_nothing": len(hidden - admins),
        "admins": len(admins),
        "admins_with_an_agent": len(admins & agents),
        "admins_still_shown_it": len(admins - agents - hidden),
        "note": "Not interested has no date: these are all time.",
    }

    calls = MCPCall.objects.filter(createdon__gte=since, admin=False, method="tools/call").exclude(user__in=staff)
    # A key's client is the name its owner gave it, which can be their own name: all keys are one row.
    labelled = calls.annotate(
        label=Case(
            When(connection__startswith="key-", then=Value("API key")),
            default=F("client"),
            output_field=CharField(),
        )
    )
    by_client = [
        {
            "client": "API key" if row["label"] == "API key" else fence(row["label"] or "unknown"),
            "calls": row["calls"],
            "people": row["people"],
            "failed": row["failed"],
        }
        for row in labelled.values("label")
        .annotate(
            calls=Count("pk"),
            people=Count("user", distinct=True),
            failed=Count("pk", filter=Q(outcome__in=FAILURE_OUTCOMES)),
        )
        .order_by("-calls")[:top]
    ]
    agent_calls = {
        "calls": calls.count(),
        "people": calls.exclude(user=None).values("user").distinct().order_by().count(),
        "by_client": by_client,
        "by_outcome": _counted(calls, "outcome", ours=OUTCOMES),
    }

    rows, stopped = _capped(
        LLMUsage.objects.filter(createdon__gte=since).exclude(user__in=staff).order_by("-createdon"),
        (
            "tools_offered",
            "request_id",
            "response_kind",
            "user_id",
            "prompt_tokens",
            "cached_prompt_tokens",
            "completion_tokens",
            "success",
            "cancelled",
            "reported",
        ),
    )
    surfaces: dict[str, dict[str, Any]] = defaultdict(
        lambda: {
            "rounds": 0,
            "asks": set(),
            "people": set(),
            "prompt_tokens": 0,
            "cached_prompt_tokens": 0,
            "completion_tokens": 0,
            "failed": 0,
            "cancelled": 0,
            "reported": 0,
            "kinds": Counter(),
        }
    )
    for offered, request_id, kind, user_id, prompt, cached, completion, success, cancelled, reported in rows:
        bucket = surfaces[_surface(offered or "", request_id or "", kind or "")]
        bucket["rounds"] += 1
        if not request_id and offered != "ai":
            # Species matching, the speaker commands: server-chosen names, one row for all of them.
            bucket["kinds"][kind or "other"] += 1
        if request_id:
            bucket["asks"].add(request_id)
        if user_id:
            bucket["people"].add(user_id)
        bucket["prompt_tokens"] += prompt or 0
        bucket["cached_prompt_tokens"] += cached or 0
        bucket["completion_tokens"] += completion or 0
        bucket["failed"] += 0 if success else 1
        bucket["cancelled"] += 1 if cancelled else 0
        bucket["reported"] += 1 if reported else 0
    model_use = []
    for name, bucket in sorted(surfaces.items(), key=lambda item: -item[1]["rounds"]):
        model_use.append(
            {
                "surface": name,
                **{key: value for key, value in bucket.items() if key not in ("asks", "people", "kinds")},
                "asks": len(bucket["asks"]) or bucket["rounds"],
                "people": len(bucket["people"]),
                **({"by_job": dict(bucket["kinds"].most_common(top))} if bucket["kinds"] else {}),
            }
        )
    found = {
        "banner": banner,
        "agents_connected": {"api_key": len(keys - staff), "oauth": len(signed_in - staff), "either": len(agents)},
        "agent_calls": agent_calls,
        "site_model_use": model_use,
    }
    if stopped:
        found["site_model_use_stopped_after_rows"] = MAX_ROWS
    return found


# ---------------------------------------------------------------------------------------- commands


def commands_section(since, staff: set[int], top: int = TOP) -> dict[str, Any]:
    from auctions.mcp.usage import FAILURE_OUTCOMES
    from auctions.models import CommandPaletteSearch, LLMUsage, MCPCall, VoiceCommandLog

    used: dict[str, dict[str, int]] = defaultdict(
        lambda: {
            "agent_calls": 0,
            "agent_people": 0,
            "agent_failed": 0,
            "palette_asks": 0,
            "palette_people": 0,
            "palette_cancelled": 0,
        }
    )
    for row in (
        MCPCall.objects.filter(createdon__gte=since, admin=False)
        .exclude(tool="")
        .exclude(user__in=staff)
        .values("tool")
        .annotate(
            calls=Count("pk"),
            people=Count("user", distinct=True),
            failed=Count("pk", filter=Q(outcome__in=FAILURE_OUTCOMES)),
        )
        .order_by()
    ):
        name = palette_actions.RENAMED.get(row["tool"], row["tool"])
        used[name]["agent_calls"] += row["calls"]
        used[name]["agent_people"] += row["people"]
        used[name]["agent_failed"] += row["failed"]

    rows, stopped = _capped(
        LLMUsage.objects.filter(createdon__gte=since)
        .exclude(request_id="")
        .exclude(tools_offered="ai")
        .exclude(user__in=staff)
        .order_by("-createdon"),
        ("request_id", "action", "response_kind", "user_id", "cancelled", "createdon"),
    )
    asks: dict[str, dict[str, Any]] = {}
    for request_id, action, kind, user_id, cancelled, when in rows:
        ask = asks.setdefault(
            request_id, {"actions": set(), "user": user_id, "last": None, "kind": "", "cancelled": False}
        )
        if action:
            ask["actions"].add(action)
        if ask["last"] is None or when >= ask["last"]:
            ask["last"], ask["kind"] = when, kind or ""
        ask["cancelled"] = ask["cancelled"] or bool(cancelled)
    palette_people: dict[str, set] = defaultdict(set)
    palette_endings: Counter = Counter()
    for ask in asks.values():
        palette_endings[ask["kind"] or "unknown"] += 1
        for action in ask["actions"]:
            used[action]["palette_asks"] += 1
            used[action]["palette_cancelled"] += 1 if ask["cancelled"] else 0
            if ask["user"]:
                palette_people[action].add(ask["user"])
    for action, people in palette_people.items():
        used[action]["palette_people"] = len(people)

    by_kind: dict[str, Counter] = defaultdict(Counter)
    skills = []
    for name, counts in used.items():
        action = palette_actions.get_action(name)
        kind = _kind(action)
        by_kind[kind]["agent_calls"] += counts["agent_calls"]
        by_kind[kind]["palette_asks"] += counts["palette_asks"]
        skills.append({"skill": name if action else fence(name), "kind": kind, **counts})
    skills.sort(key=lambda row: -(row["agent_calls"] + row["palette_asks"]))
    unused = sorted(name for name, action in palette_actions.ACTIONS.items() if name not in used)

    searches = CommandPaletteSearch.objects.filter(createdon__gte=since).exclude(user__in=staff)
    voice = VoiceCommandLog.objects.filter(createdon__gte=since).exclude(user__in=staff)
    found = {
        "by_kind": {kind: dict(counts) for kind, counts in sorted(by_kind.items())},
        "skills": skills[: top * 2],
        "skills_listed": min(len(skills), top * 2),
        "skills_used": len(skills),
        "unused_skills": ", ".join(unused),
        "unused_skill_count": len(unused),
        "palette_asks": len(asks),
        "palette_asks_ended_as": dict(palette_endings.most_common()),
        "palette_searches": {
            "searches": searches.count(),
            "people": searches.exclude(user=None).values("user").distinct().order_by().count(),
            "by_result": _counted(searches, "result"),
            # The page posts the type of what was clicked, so it is fenced unless it is one we know.
            "clicked_by_type": _counted(
                searches.filter(result=CommandPaletteSearch.RESULT_CLICKED).exclude(result_type=""),
                "result_type",
                ours=SEARCH_RESULT_TYPES,
            ),
        },
        "voice": {
            "heard": voice.count(),
            "corrected": voice.exclude(corrected_to="").count(),
            "auctions": voice.values("auction").distinct().order_by().count(),
            "by_slot": _counted(voice, "slot"),
        },
    }
    if stopped:
        found["palette_stopped_after_rows"] = MAX_ROWS
    return found


# ------------------------------------------------------------------------------------------ mobile


def mobile_section(since, staff: set[int], top: int = TOP) -> dict[str, Any]:
    from auctions.models import (
        AppCrash,
        MobileDevice,
        MobileOfflineOp,
        PushNotificationSent,
        RemotePrintJob,
        TapToPayAttempt,
        UserLabelPrefs,
    )

    devices = MobileDevice.objects.exclude(user__in=staff)
    active = devices.filter(last_seen__gte=since)
    crashes = AppCrash.objects.filter(createdon__gte=since).exclude(user__in=staff)
    return {
        "devices": {
            "all_time": devices.count(),
            "people_all_time": devices.values("user").distinct().order_by().count(),
            "by_platform": _counted(devices, "platform"),
        },
        "active": {
            "devices": active.count(),
            "people": active.values("user").distinct().order_by().count(),
            "by_platform": _counted(active, "platform"),
            "by_version": _counted(active, "app_version", limit=top),
            "push_ready": active.filter(push_enabled=True).exclude(fcm_token="").count(),
        },
        "push_sent_by_category": _counted(
            PushNotificationSent.objects.filter(sent_at__gte=since).exclude(user__in=staff), "category", trusted=True
        ),
        "offline_ops_by_type": _counted(
            MobileOfflineOp.objects.filter(created_at__gte=since).exclude(user__in=staff), "op_type"
        ),
        "remote_print_jobs_by_status": _counted(
            RemotePrintJob.objects.filter(created_at__gte=since).exclude(user__in=staff), "status"
        ),
        "tap_to_pay_by_outcome": _counted(
            TapToPayAttempt.objects.filter(createdon__gte=since).exclude(created_by__in=staff), "outcome"
        ),
        "label_print_method_all_time": _counted(UserLabelPrefs.objects.exclude(user__in=staff), "print_method"),
        "crashes": {
            "reports": crashes.count(),
            "bugs": crashes.values("fingerprint").distinct().order_by().count(),
            "fatal": crashes.filter(fatal=True).count(),
            "by_platform": _counted(crashes, "platform"),
        },
    }


# ---------------------------------------------------------------------------------------- auctions


def _rule_fields() -> list:
    """Every auction rule a person can set on the rules and lot-field pages, as model fields."""
    from auctions.forms import AuctionCustomFieldsForm, AuctionEditForm
    from auctions.models import Auction

    names: list[str] = []
    for form in (AuctionEditForm, AuctionCustomFieldsForm):
        for name in form._meta.fields:
            if name not in NOT_A_RULE and name not in names:
                names.append(name)
    fields = []
    for name in names:
        # A form field the model doesn't have (a form-only input) isn't a stored rule.
        field = next((f for f in Auction._meta.concrete_fields if f.name == name), None)
        if field is not None and not field.is_relation:
            fields.append(field)
    return fields


def _changed(value, default) -> bool:
    if value in (None, "") and default in (None, ""):
        return False
    return value != default


def auctions_section(since, staff: set[int], top: int = TOP) -> dict[str, Any]:
    from auctions.club_health import is_test_auction
    from auctions.mcp.admin_reports import family_label, path_family
    from auctions.models import (
        Auction,
        AuctionTOS,
        InvoicePayment,
        Lot,
        LotHistory,
        MobileOfflineOp,
        PageView,
        TapToPayAttempt,
        VoiceCommandLog,
    )

    fields = _rule_fields()
    ran = list(
        Auction.objects.filter(is_deleted=False, date_start__gte=since, date_start__lte=timezone.now())
        .exclude(created_by__in=staff)
        .values("pk", "slug", "title", "is_online", *[field.name for field in fields])[:MAX_ROWS]
    )
    ran = [row for row in ran if not is_test_auction(SimpleNamespace(slug=row["slug"], title=row["title"]))]
    ids = [row["pk"] for row in ran]
    total = len(ids)

    rules = []
    # Changed means from what a new auction starts with, which isn't always the model's default.
    starts = {online: Auction.starting_values(online) for online in (True, False)}
    for field in fields:
        default = field.get_default()
        changed = sum(
            1 for row in ran if _changed(row[field.name], starts[bool(row["is_online"])].get(field.name, default))
        )
        rules.append({"rule": field.name, "changed": changed, "percent": _share(changed, total)})
    rules.sort(key=lambda row: (row["changed"], row["rule"]))

    def auctions_with(queryset, field: str = "auction") -> int:
        return queryset.values(field).distinct().order_by().count()

    lots = Lot.objects.filter(auction__in=ids, is_deleted=False)
    used = {
        "chat": auctions_with(
            LotHistory.objects.filter(lot__auction__in=ids, changed_price=False, user__isnull=False),
            "lot__auction",
        ),
        "voice_set_winners": auctions_with(VoiceCommandLog.objects.filter(auction__in=ids)),
        "people_checked_in": auctions_with(AuctionTOS.objects.filter(auction__in=ids, checked_in__isnull=False)),
        "lots_checked_in": auctions_with(lots.filter(checked_in__isnull=False)),
        "labels_printed": auctions_with(lots.filter(label_printed=True)),
        "buy_now_used": auctions_with(lots.filter(buy_now_used=True)),
        "tap_to_pay": auctions_with(TapToPayAttempt.objects.filter(invoice__auction__in=ids), "invoice__auction"),
        "app_offline_ops": auctions_with(MobileOfflineOp.objects.filter(auction__in=ids)),
    }
    payment_field = InvoicePayment._meta.get_field("payment_method")
    payments = [
        {"value": _value(payment_field, method), "auctions": n}
        for method, n in InvoicePayment.objects.filter(invoice__auction__in=ids)
        .values_list("payment_method")
        .annotate(n=Count("invoice__auction", distinct=True))
        .order_by("-n")
        .values_list("payment_method", "n")
    ]

    views, stopped = _capped(
        PageView.objects.filter(date_start__gte=since, auction__in=ids, user__isnull=False)
        .exclude(user__in=staff)
        .order_by("-date_start"),
        ("url", "user_id"),
    )
    page_views: Counter = Counter()
    page_people: dict[str, set] = defaultdict(set)
    for url, user_id in views:
        if not path_family(url or "").startswith("/auctions/"):
            continue
        # A visitor's browser asked for the path, so a segment that isn't one of ours comes back fenced.
        family = family_label(url or "")
        page_views[family] += 1
        page_people[family].add(user_id)
    pages = [
        {"page": family, "views": n, "people": len(page_people[family])} for family, n in page_views.most_common(top)
    ]
    least = [
        {"page": family, "views": n, "people": len(page_people[family])}
        for family, n in sorted(page_views.items(), key=lambda item: item[1])[:top]
        if family not in {row["page"] for row in pages}
    ]
    found = {
        "auctions": total,
        "online": sum(1 for row in ran if row["is_online"]),
        "in_person": sum(1 for row in ran if not row["is_online"]),
        "rules_changed_from_default": rules if top >= TOP else rules[:top],
        "rules_listed": len(rules) if top >= TOP else min(len(rules), top),
        "rules": len(rules),
        "auctions_that_used": dict(sorted(used.items(), key=lambda item: -item[1])),
        "auctions_paid_by_method": payments,
        "auction_pages_opened": pages,
        "auction_pages_least_opened": least,
    }
    if stopped:
        found["page_views_stopped_after_rows"] = MAX_ROWS
    return found


# ------------------------------------------------------------------------------------------- tool


BUILDERS = {"ai": ai_section, "commands": commands_section, "mobile": mobile_section, "auctions": auctions_section}


def usage_stats(request, params: dict[str, Any]) -> dict[str, Any]:
    """The read behind ``usage_stats``: one section, or all four."""
    section = _str(params, "section", "all").lower() or "all"
    if section != "all" and section not in SECTIONS:
        return _error(f"section is one of all, {', '.join(SECTIONS)}.")
    days = max(1, min(_int(params, "days", 30) or 30, 365))
    since = timezone.now() - timedelta(days=days)
    staff = _superusers()
    wanted = SECTIONS if section == "all" else (section,)
    # Indented, all four sections together would pass the connector's ceiling: ``all`` lists less.
    top = TOP if section != "all" else ALL_TOP
    found = {name: BUILDERS[name](since, staff, top) for name in wanted}

    parts = []
    if "ai" in found:
        banner = found["ai"]["banner"]
        parts.append(
            f"{banner['not_interested']} said Not interested in AI features "
            f"({banner['not_interested_auction_admins']} auction admins, {banner['not_interested_club_admins']} club admins)"
        )
    if "commands" in found:
        commands = found["commands"]
        parts.append(f"{commands['skills_used']} skills used, {commands['unused_skill_count']} unused")
    if "mobile" in found:
        parts.append(f"{found['mobile']['active']['people']} people opened the app")
    if "auctions" in found:
        parts.append(f"{found['auctions']['auctions']} auctions ran")
    summary = f"Last {days} days, superusers left out: " + "; ".join(parts) + "."
    return _ok(summary, days=days, **found)


READS: list[Action] = [
    Action(
        name="usage_stats",
        description=(
            "What people use, to decide what to simplify. ai: how many said Not interested in AI features "
            "on the connect-an-agent banner (auction and club admins apart), agents connected, agent calls by "
            "client, and the site's own model use and tokens per surface. commands: every skill by agent calls "
            "and palette asks, read, write or page, the skills nobody used, palette searches by result, voice "
            "by slot. mobile: app devices by platform and version, active, push, offline ops, remote printing, "
            "Tap to Pay, crashes. auctions: each rule's share changed from its default, on-the-day features "
            "used, and which auction pages people opened. Counts only; superusers left out."
        ),
        params={
            "section": "string, optional, default all. all, ai, commands, mobile or auctions. One section lists more rows than all.",
            "days": "integer, optional, default 30, at most 365. How far back to look.",
        },
        danger=DANGER_SAFE,
        resolver=usage_stats,
    ),
]
