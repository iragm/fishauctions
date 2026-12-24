"""``agent_checks`` on ``/mcp/admin/``: the one read the owner's hourly agent makes, and muting an item.

:mod:`auctions.agent_checks` does the looking in Celery. This reads what it found and writes nothing:
an item is new when it became listable after this tool's previous call, which the endpoint already
records as an :class:`~auctions.models.MCPCall`. The first read each day (the owner's time zone) also
lists what is still open, so an item whose hand-over was lost comes round again; a week's review, a
deploy or a request waiting on the owner's card is handed over once (``agent_checks.NOT_RELISTED``). Items are grouped
by the routine that deals with them, one hand-over per routine rather than one per item.

``mute_agent_check`` is an approval-only proposal step: an error kind that is known and harmless stops
being listed until the date it names.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from django.core.exceptions import PermissionDenied
from django.utils import timezone

from auctions import agent_checks
from auctions.palette_actions import DANGER_CONFIRM, DANGER_SAFE, Action, _error, _int, _ok, _str

#: Celery's last refresh this old means the checks aren't running, whatever the rows say.
REFRESH_STALE = timedelta(hours=2)
#: The longest a mute lasts.
MUTE_DAYS_MOST = 365


def _row(row) -> dict[str, Any]:
    return {
        "key": row.key,
        "what": row.what,
        **({"counts": row.counts} if row.counts else {}),
        "since": row.first_seen.isoformat(),
    }


def _grouped(rows) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        grouped.setdefault(row.routine, []).append(_row(row))
    return grouped


def _stale(now) -> str:
    refreshed = agent_checks.last_refresh()
    if not refreshed:
        return "The site's checks haven't run yet: Celery's agent_checks task has no recorded success."
    try:
        when = timezone.datetime.fromisoformat(refreshed)
    except ValueError:
        return ""
    if now - when > REFRESH_STALE:
        return f"The site's checks last ran at {refreshed[:16]} UTC: Celery or beat may be down."
    return ""


def read_agent_checks(request, params: dict[str, Any]) -> dict[str, Any]:
    """What is new for the hourly agent since its last read, by routine, or ``ok``."""
    if not request.user.is_superuser:
        raise PermissionDenied
    now = timezone.now()
    previous = agent_checks.previous_read()
    rows = agent_checks.open_items(now)
    zone = timezone.get_default_timezone()
    everything = params.get("all") is True or str(params.get("all", "")).strip().lower() in ("true", "1", "yes")
    relist = (
        everything
        or previous is None
        or (timezone.localtime(previous, zone).date() < timezone.localtime(now, zone).date())
    )
    new = [row for row in rows if previous is None or agent_checks.listable_at(row) > previous]
    told = [row for row in rows if row not in new]
    stale = _stale(now)
    result: dict[str, Any] = {"checked_at": now.isoformat(), "still_open": len(told)}
    if previous:
        result["previous_read"] = previous.isoformat()
    if stale:
        result["problem"] = stale
    if new:
        result["new"] = _grouped(new)
    told_again = told if everything else [row for row in told if row.routine not in agent_checks.NOT_RELISTED]
    if relist and told_again:
        result["still_open_items"] = _grouped(told_again)
    if not new and not stale and not result.get("still_open_items"):
        return _ok("ok", **result)
    parts = []
    if stale:
        parts.append(stale)
    if new:
        parts.append(f"{len(new)} new for " + ", ".join(sorted(result["new"])) + ".")
    if result.get("still_open_items"):
        parts.append(f"Daily list: {len(told_again)} still open from earlier reads.")
    return _ok(" ".join(parts), **result)


def _mute_problem(params: dict[str, Any]) -> str:
    from auctions.models import AgentCheck

    key = _str(params, "key")
    if not key:
        return "key is the item's key from agent_checks."
    if not AgentCheck.objects.filter(key=key).exists():
        return f"There is no agent check item {key[:120]!r}."
    days = _int(params, "days")
    if days is None or not 0 <= days <= MUTE_DAYS_MOST:
        return f"days is 0 (unmute) to {MUTE_DAYS_MOST}."
    return ""


def mute_agent_check(request, params: dict[str, Any]) -> dict[str, Any]:
    """Stop listing one item until ``days`` from now; 0 lists it again."""
    from auctions.models import AgentCheck

    if not request.user.is_superuser:
        raise PermissionDenied
    problem = _mute_problem(params)
    if problem:
        return _error(problem)
    key, days = _str(params, "key"), _int(params, "days")
    until = timezone.now() + timedelta(days=days) if days else None
    AgentCheck.objects.filter(key=key).update(
        muted_until=until, mute_reason=_str(params, "reason")[:200] if days else ""
    )
    if until is None:
        return _ok(f"{key} is listed again.")
    return _ok(f"{key} is muted until {until:%Y-%m-%d}.")


READS = [
    Action(
        name="agent_checks",
        description=(
            "The hourly check for the owner's scheduled agent: what the site found that needs an agent "
            "since this was last read (new errors, app crashes, server problems, planned or new feature "
            "requests, waiting library scans, unanswered contact messages, failed proposals, a new deploy, "
            "red CI nobody owns, the rolling PR, open issues, and the weekly species, blocker, outreach and "
            "scout reviews), grouped by the routine that handles each. Answers just ok when there is "
            "nothing. The first read of each day also lists what is still open from earlier reads."
        ),
        params={
            "all": (
                "boolean, optional, default false. List every open item. Any agent but the hourly one "
                "passes true, so it doesn't use up the hourly agent's news."
            )
        },
        danger=DANGER_SAFE,
        resolver=read_agent_checks,
    ),
]

APPROVAL_ONLY = [
    Action(
        name="mute_agent_check",
        description=(
            "Stop agent_checks listing one item, such as a known harmless error kind, for some days; "
            "0 days lists it again."
        ),
        params={
            "key": "string, required. The item's key as agent_checks gives it, e.g. error:1a2b3c4d.",
            "days": "integer, required. 1 to 365 days to mute it for, or 0 to unmute.",
            "reason": "string, optional. Why, at most 200 characters, for the owner.",
        },
        danger=DANGER_CONFIRM,
        idempotent=True,
        confirm_template="Mute an agent check",
        resolver=mute_agent_check,
    ),
]

PROPOSAL_CHECKS = {"mute_agent_check": _mute_problem}
