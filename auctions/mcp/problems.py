"""The server's own list of where its tools let agents down, built weekly from :class:`MCPCall` rows.

An agent that hits a broken tool works around it and moves on, and the note it leaves is in somebody's
chat, not here: "find_lot matched names", "set_my_auction doesn't stick", "update_person dropped the
number" were each noted in a different conversation and never reached a fix. So the server reads its
own calls for the shapes a workaround leaves behind:

============== ==========================================================================================
``error``       the tool refused or failed (``error``, ``unknown_tool``, ``bad_request``)
``mismatch``    it said it worked, and what it echoed isn't what it was asked to set (:func:`mismatch`)
``retried``     the same tool again straight after a failure, or after two misses (empty, a question) in a row
``worked_around`` a different tool straight after a failure: what the agent did instead
``gave_up``     the conversation's last call failed
``redone``      the same setting write (``idempotent``) with the same arguments again: the first didn't take
============== ==========================================================================================

An agent's own report (``request_feature`` with ``broken_tool``) is a feature request of its own, so it
isn't counted again here; ``tool_problems`` lists those requests beside the rows, by status only.

Each shape is one :class:`~auctions.models.MCPToolProblem` keyed by tool, kind and the detail with its
names and numbers taken out, so "couldn't find an auction called X" is one problem however many X. The
example kept is that shape too, never the words: those rows outlive the people whose calls they came
from, and the weekly request is what a build reads on its way to the public repository.
:func:`collect` runs weekly (``mcp_tool_problems`` in ``tasks.py``): it updates the rows, and puts every
problem that is new or came back after its fix on one feature request for the week, which the owner
decides like any other. When that request is marked built, its problems count as fixed; one seen again
afterwards is ``came_back`` and goes on the next week's list. ``tool_problems`` on ``/mcp/admin/`` reads it.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from django.db import transaction
from django.utils import timezone

from auctions.palette_actions import DANGER_SAFE, Action, _ok, _str

#: Outcomes that are a failure on their own.
FAILED = frozenset({"error", "unknown_tool", "bad_request", "mismatch"})

#: Outcomes that are a miss only when the same tool misses again right after.
MISSED = frozenset({"empty", "needs_info"})

#: Calls with no gap longer than this are one conversation (as ``usage.CONVERSATION_GAP``).
CONVERSATION_GAP = timedelta(minutes=15)

#: The most calls one week's collection reads.
MAX_CALLS = 20000

#: Problems listed on one week's feature request; the rest are counted.
REQUEST_LIMIT = 40

#: How ``request_feature`` marks an agent's report of a broken tool in ``AssistantSkillRequest.params``.
BROKEN_TOOL_PREFIX = "broken_tool: "

#: Who files the weekly request, as ``AssistantSkillRequest.surface`` shows it.
SURFACE = "auction.fish (weekly tool check)"

#: Echoed result keys a write's answer must agree with its arguments on. Only values that are set
#: verbatim: a name may be tidied and an auction hint is a title where the echo is a slug.
ECHOED = ("bidder_number", "quantity", "reserve_price", "buy_now_price", "email", "phone_number")


def _same(asked: Any, echoed: Any) -> bool:
    """Whether an argument and its echo say the same thing: numbers as numbers, text without case."""
    try:
        return Decimal(str(asked)) == Decimal(str(echoed))
    except (InvalidOperation, ValueError):
        pass
    if isinstance(asked, str) and isinstance(echoed, str) and "phone" in asked:
        return False
    return str(asked).strip().lower() == str(echoed).strip().lower()


def mismatch(arguments: Any, structured: Any) -> str:
    """For a write that said it worked: which :data:`ECHOED` value came back different, or ``""``."""
    if not isinstance(arguments, dict) or not isinstance(structured, dict):
        return ""
    for key in ECHOED:
        asked, echoed = arguments.get(key), structured.get(key)
        if asked in (None, "") or echoed is None or isinstance(echoed, dict | list):
            continue
        if key == "phone_number":
            if re.sub(r"\D", "", str(asked)) != re.sub(r"\D", "", str(echoed)):
                return f"asked for {key} {asked}, it says {echoed}"
            continue
        if not _same(asked, echoed):
            return f"asked for {key} {asked}, it says {echoed}"
    return ""


def shape(detail: str) -> str:
    """*detail* with what varies taken out: quoted words, fenced text, slugs and numbers. A refusal sent as
    JSON is its ``error_code``: its summary varies, and was cut at a different place each time, so one
    "result too large" became a dozen problems."""
    code = re.search(r'"error_code"\s*:\s*"(\w{1,40})"', detail or "")
    if code:
        return code.group(1)
    text = re.sub(r"«[^»]*»|“[^”]*”|\"[^\"]*\"", "…", detail or "")
    text = re.sub(r"\(slug: [^)]*\)", "", text)
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    # The first sentence is the kind; the rest is closest-matches and advice.
    return text.split(". ")[0][:140]


def _signature(tool: str, kind: str, detail: str) -> str:
    return hashlib.sha256(f"{tool}\n{kind}\n{shape(detail)}".encode()).hexdigest()


def _sets_rather_than_appends(tool: str) -> bool:
    """A write where a second identical call should change nothing: a repeat means the first didn't take.
    Not ``draw_door_prize`` or ``step_queue``, which are meant to be said again."""
    from auctions import palette_actions

    from . import tools

    action = palette_actions.get_action(tool)
    return bool(action) and not tools.read_only(action) and bool(tools.idempotent(action))


def _is_write(tool: str) -> bool:
    from auctions import palette_actions

    from . import tools

    action = palette_actions.get_action(tool)
    return bool(action) and not tools.read_only(action)


def signals(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every problem shape in *calls* (``MCPCall`` values, oldest first), one dict per occurrence:
    ``tool``, ``kind``, ``detail``, ``user_id``, ``at``.
    """
    conversations: dict[str, list[list[dict[str, Any]]]] = defaultdict(list)
    for row in calls:
        key = f"{row['user_id']}:{row['connection']}"
        runs = conversations[key]
        if not runs or row["createdon"] - runs[-1][-1]["createdon"] > CONVERSATION_GAP:
            runs.append([])
        runs[-1].append(row)
    found: list[dict[str, Any]] = []

    def add(row, tool, kind, detail):
        found.append({"tool": tool, "kind": kind, "detail": detail, "user_id": row["user_id"], "at": row["createdon"]})

    for runs in conversations.values():
        for run in runs:
            for index, row in enumerate(run):
                after = run[index + 1] if index + 1 < len(run) else None
                outcome, tool, detail = row["outcome"], row["tool"], row["detail"] or ""
                if outcome in FAILED:
                    add(row, tool, "error" if outcome != "mismatch" else "mismatch", detail or outcome)
                    if after is None:
                        add(row, tool, "gave_up", detail or outcome)
                    elif after["tool"] == tool:
                        add(row, tool, "retried", detail or outcome)
                    else:
                        add(row, tool, "worked_around", f"then {after['tool']}")
                elif outcome in MISSED and after is not None and after["tool"] == tool and after["outcome"] in MISSED:
                    add(row, tool, "retried", detail or outcome)
                elif (
                    outcome == "ok"
                    and after is not None
                    and after["tool"] == tool
                    and after["arguments"] == row["arguments"]
                    and row["arguments"]
                    and _sets_rather_than_appends(tool)
                ):
                    add(row, tool, "redone", "the same call again")
    return found


def collect(days: int = 7, now=None) -> dict[str, Any]:
    """Fold the last *days* of calls into :class:`MCPToolProblem` rows and file the week's feature request.

    Idempotent for one window: occurrences are counted from the window, not added on each run.
    """
    from auctions.models import MCPCall, MCPToolProblem

    from .admin import redact

    now = now or timezone.now()
    since = now - timedelta(days=days)
    calls = list(
        MCPCall.objects.filter(createdon__gte=since, createdon__lt=now, method="tools/call")
        .order_by("createdon")
        .values("user_id", "connection", "tool", "arguments", "outcome", "detail", "createdon")[:MAX_CALLS]
    )
    grouped: dict[str, dict[str, Any]] = {}
    for signal in signals(calls):
        key = _signature(signal["tool"], signal["kind"], signal["detail"])
        group = grouped.setdefault(
            key,
            {**signal, "ats": [], "people": set(), "first": signal["at"], "last": signal["at"]},
        )
        group["ats"].append(signal["at"])
        group["people"].add(signal["user_id"])
        group["first"] = min(group["first"], signal["at"])
        group["last"] = max(group["last"], signal["at"])
    to_file: list[MCPToolProblem] = []
    with transaction.atomic():
        for key, group in grouped.items():
            problem = MCPToolProblem.objects.select_for_update().filter(signature=key).first()
            example = redact(shape(str(group["detail"])))[:300]
            if problem is None:
                problem = MCPToolProblem(
                    signature=key, tool=group["tool"][:60], kind=group["kind"], first_seen=group["first"], times=0
                )
                to_file.append(problem)
            else:
                request = problem.feature_request
                fixed_on = request.updatedon if request and request.status == request.STATUS_DONE else None
                if fixed_on and group["last"] > fixed_on:
                    problem.came_back_on = group["last"]
                    to_file.append(problem)
                elif request is None:
                    to_file.append(problem)
            # Only what happened since the last count: a second run over the same week counts nothing twice.
            problem.times += sum(1 for at in group["ats"] if not problem.last_seen or at > problem.last_seen)
            problem.last_seen = max(problem.last_seen or group["last"], group["last"])
            problem.people = len(group["people"])
            problem.example = example
            problem.save()
        listed = sorted(to_file, key=lambda problem: (-problem.times, problem.tool))[:REQUEST_LIMIT]
        request = _file(listed, len(to_file) - len(listed), days, now) if listed else None
        if request:
            # Only the ones the request shows: marking it built mustn't call unseen problems fixed.
            # The rest stay unfiled and come first next week.
            MCPToolProblem.objects.filter(pk__in=[problem.pk for problem in listed]).update(feature_request=request)
    kinds = Counter(group["kind"] for group in grouped.values())
    return {
        "calls_read": len(calls),
        "problems_seen": len(grouped),
        "by_kind": dict(kinds),
        "filed": len(listed) if to_file else 0,
        "left_for_next_week": len(to_file) - (len(listed) if to_file else 0),
        "feature_request": request.pk if request else None,
    }


def _file(problems: list, more: int, days: int, now):
    """One feature request listing this week's new and returning problems, most frequent first."""
    from auctions.models import AssistantSkillRequest

    lines = []
    for problem in problems:
        again = " (came back after its fix)" if problem.came_back_on else ""
        lines.append(
            f"- {problem.tool}: {problem.kind}{again}, {problem.times}x, {problem.people} people. {problem.example}"
        )
    if more:
        lines.append(f"- {more} more go on next week's list (tool_problems on /mcp/admin/ shows them now).")
    week = timezone.localtime(now).strftime("%Y-%m-%d")
    return AssistantSkillRequest.objects.create(
        user=None,
        skill=f"Fix MCP tool problems, week of {week}"[:100],
        reason=(
            f"What the server saw its own tools do wrong in the {days} days to {week}: errors, answers that "
            "didn't match what was asked, retries and workarounds. Fix each, or say in "
            "the notes why it's right as it is. Marking this built marks them fixed; any that recur come back "
            "on a later list.\n" + "\n".join(lines)
        ),
        surface=SURFACE,
    )


# --- reading it on /mcp/admin/ -----------------------------------------------

STATUSES = ("open", "came_back", "fixed", "declined", "all")


def tool_problems(request, params: dict[str, Any]) -> dict[str, Any]:
    """The problem list with each one's fix state: which feature request it is on and whether it held."""
    from auctions.models import MCPToolProblem

    from .admin import ADMIN_TOOLS

    wanted = _str(params, "status").lower() or "open"
    if wanted not in STATUSES:
        wanted = "open"
    rows = list(MCPToolProblem.objects.select_related("feature_request").order_by("-last_seen")[:500])
    if wanted == "open":
        rows = [row for row in rows if row.status in (row.OPEN, row.CAME_BACK)]
    elif wanted != "all":
        rows = [row for row in rows if row.status == wanted]
    from auctions import palette_actions

    fence = palette_actions.untrusted_short

    def tool_name(name: str) -> str:
        # The tool an agent names in a report is its words until it's one of ours.
        return name if palette_actions.get_action(name) or name in ADMIN_TOOLS else fence(name)

    counts = Counter(row.status for row in MCPToolProblem.objects.select_related("feature_request")[:5000])
    from auctions.models import AssistantSkillRequest

    # Agents' own reports, by tool and status only: the reason is the member's words.
    reported = [
        {"request": pk, "tool": tool_name(params.split("\n", 1)[0].removeprefix(BROKEN_TOOL_PREFIX)), "status": status}
        for pk, params, status in AssistantSkillRequest.objects.filter(params__startswith=BROKEN_TOOL_PREFIX)
        .order_by("-createdon")
        .values_list("pk", "params", "status")[:50]
    ]
    listed = [
        {
            "tool": tool_name(row.tool),
            "kind": row.kind,
            "status": row.status,
            "times": row.times,
            "people_last_week_seen": row.people,
            "first_seen": row.first_seen.date().isoformat(),
            "last_seen": row.last_seen.date().isoformat(),
            "came_back_on": row.came_back_on.date().isoformat() if row.came_back_on else None,
            "feature_request": row.feature_request_id,
            "example": fence(row.example),
        }
        for row in rows[:100]
    ]
    summary = (
        f"{len(rows)} {wanted.replace('_', ' ')} tool problem(s). All time: "
        + ", ".join(f"{count} {status.replace('_', ' ')}" for status, count in sorted(counts.items()))
        + "."
        if counts
        else "No tool problems recorded yet; the weekly check fills this in."
    )
    return _ok(summary, problems=listed, by_status=dict(counts), reported_by_agents=reported)


READS: list[Action] = [
    Action(
        name="tool_problems",
        description=(
            "Where this site's own tools let agents down, collected weekly from every call: errors, answers "
            "that didn't match what was asked, the same tool retried, another tool used instead, conversations "
            "that ended on a failure, and a setting written twice. Each has its status: open, fixed (its weekly "
            "feature request was built), came_back (seen again after that) or declined. Agents' own broken_tool "
            "reports are their own feature requests, listed beside these by number and status."
        ),
        params={
            "status": "string, optional, default open (includes came_back). open, came_back, fixed, declined or all."
        },
        danger=DANGER_SAFE,
        resolver=tool_problems,
    ),
]
