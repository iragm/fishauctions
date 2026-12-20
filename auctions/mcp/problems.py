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
``redone``      the same write with the same arguments again within the conversation: the first didn't take
``reported``    the agent said so itself: ``request_feature`` with ``broken_tool``
============== ==========================================================================================

Each shape is one :class:`~auctions.models.MCPToolProblem` keyed by tool, kind and the detail with its
names and numbers taken out, so "couldn't find an auction called X" is one problem however many X.
:func:`collect` runs weekly (``mcp_tool_problems`` in ``tasks.py``): it updates the rows, and puts every
problem that is new or came back after its fix on one feature request for the week, which the owner
decides like any other. When that request is marked built, its problems count as fixed; one seen again
afterwards is ``came_back`` and goes on the next week's list. ``tool_problems`` on ``/mcp/admin/`` reads it.
"""

from __future__ import annotations

import hashlib
import json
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
    """*detail* with what varies taken out: quoted words, fenced text, slugs and numbers."""
    text = re.sub(r"«[^»]*»|“[^”]*”|\"[^\"]*\"", "…", detail or "")
    text = re.sub(r"\(slug: [^)]*\)", "", text)
    text = re.sub(r"\d+", "#", text)
    text = re.sub(r"\s+", " ", text).strip().lower()
    # The first sentence is the kind; the rest is closest-matches and advice.
    return text.split(". ")[0][:140]


def _signature(tool: str, kind: str, detail: str) -> str:
    return hashlib.sha256(f"{tool}\n{kind}\n{shape(detail)}".encode()).hexdigest()


def _is_write(tool: str) -> bool:
    from auctions import palette_actions

    from . import tools

    action = palette_actions.get_action(tool)
    return bool(action) and not tools.read_only(action)


def _broken_tool(arguments: str) -> str:
    try:
        parsed = json.loads(arguments or "{}")
    except ValueError:
        return ""
    return str(parsed.get("broken_tool") or "").strip()[:60] if isinstance(parsed, dict) else ""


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
                if tool == "request_feature" and _broken_tool(row["arguments"]):
                    add(row, _broken_tool(row["arguments"]), "reported", row["arguments"])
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
                    and _is_write(tool)
                ):
                    add(row, tool, "redone", row["arguments"])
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
            example = redact(str(group["detail"]))[:300]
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
        request = _file(to_file, days, now) if to_file else None
        if request:
            MCPToolProblem.objects.filter(pk__in=[problem.pk for problem in to_file]).update(feature_request=request)
    kinds = Counter(group["kind"] for group in grouped.values())
    return {
        "calls_read": len(calls),
        "problems_seen": len(grouped),
        "by_kind": dict(kinds),
        "filed": len(to_file),
        "feature_request": request.pk if request else None,
    }


def _file(problems: list, days: int, now):
    """One feature request listing this week's new and returning problems, most frequent first."""
    from auctions.models import AssistantSkillRequest

    problems = sorted(problems, key=lambda problem: (-problem.times, problem.tool))
    lines = []
    for problem in problems[:REQUEST_LIMIT]:
        again = " (came back after its fix)" if problem.came_back_on else ""
        lines.append(
            f"- {problem.tool}: {problem.kind}{again}, {problem.times}x, {problem.people} people. {problem.example}"
        )
    if len(problems) > REQUEST_LIMIT:
        lines.append(f"- and {len(problems) - REQUEST_LIMIT} more: tool_problems on /mcp/admin/ lists them all.")
    week = timezone.localtime(now).strftime("%Y-%m-%d")
    return AssistantSkillRequest.objects.create(
        user=None,
        skill=f"Fix MCP tool problems, week of {week}"[:100],
        reason=(
            f"What the server saw its own tools do wrong in the {days} days to {week}: errors, answers that "
            "didn't match what was asked, retries, workarounds and agents' own reports. Fix each, or say in "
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
    return _ok(summary, problems=listed, by_status=dict(counts))


READS: list[Action] = [
    Action(
        name="tool_problems",
        description=(
            "Where this site's own tools let agents down, collected weekly from every call: errors, answers "
            "that didn't match what was asked, the same tool retried, another tool used instead, conversations "
            "that ended on a failure, a write done twice, and agents' own reports. Each has its status: open, "
            "fixed (its weekly feature request was built), came_back (seen again after that) or declined."
        ),
        params={
            "status": "string, optional, default open (includes came_back). open, came_back, fixed, declined or all."
        },
        danger=DANGER_SAFE,
        resolver=tool_problems,
    ),
]
