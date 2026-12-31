"""What the owner's hourly agent is told: the "is there anything to do?" half of every scheduled routine.

The project's agents used to wake on a timer, each to look for its own kind of work: a new error, a
feature request marked planned, a scan waiting to be transcribed, a red CI run nobody owns. Most runs
found nothing and paid for a whole agent to say so. The site does the looking now, for nothing, and an
agent wakes only when something is there.

- :func:`refresh` (Celery, every 30 minutes) runs every check in :data:`CHECKS`, and :func:`refresh_github`
  (hourly, its own beat entry so a slow GitHub can't hold up the rest) the ones that read GitHub's public
  API. Each finds the items open now; :func:`_store` writes them as :class:`~auctions.models.AgentCheck`
  rows, clears the ones that went away (one that comes back later is new again), and leaves a check's
  rows alone when the check itself failed, so a broken check can't make everything look new. A check that
  raised is an item of its own (``check_failed:<name>``).
- ``agent_checks`` on ``/mcp/admin/`` (:mod:`auctions.mcp.admin_checks`) reads them and writes nothing.
  What is new is what became listable since that tool's previous call, which :class:`~auctions.models.MCPCall`
  already records.
- :func:`watchdog`: when the hourly agent has read before and has now been silent for
  :data:`READ_LATE`, the owner gets one email per silence. Scheduled agents have stopped firing without
  a word, and the admin connector has dropped out of threads; either way the reads stop.

``what`` and ``counts`` are the site's own words and numbers. Member text, log lines, issue titles and
commenters never go in: the agent reading this also pushes to a public repository, and it looks the
details up with the tool the item names.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

#: The hourly agent's read, as :class:`~auctions.models.MCPCall` records it.
READ_TOOL = "agent_checks"
#: Silence from the hourly agent this long after a read gets the owner an email. Two days, not a few
#: hours: the agent stops whenever the owner's plan runs out of usage, and that alone needs no email.
READ_LATE = timedelta(hours=48)
#: The watchdog's note of the read it already emailed about, so one silence is one email.
_ALERTED_KEY = "agent_checks:alerted_after_read"
#: An item listed only once it has been found this long without a break. A day's emails against the
#: usual dips for an hour in a holiday week; only a dip that stays is worth an agent.
SETTLE = {"health:rates_vs_usual": timedelta(hours=6)}
#: Errors and crashes are looked for this far back; one that stops for this long clears.
ERROR_WINDOW = timedelta(hours=24)
#: A failed CI run this old, still the newest of its workflow on its branch, has nobody watching it.
CI_ORPHAN_AFTER = timedelta(hours=2)
#: CI runs read back this far.
CI_WINDOW = timedelta(days=3)
#: A failed proposal is worth a look for this long after it stopped.
PROPOSAL_WINDOW = timedelta(days=14)
GITHUB_TIMEOUT = 15
#: Comments on the rolling PR read back this far; one older has been handed over already.
COMMENT_WINDOW = timedelta(days=7)
#: Issues the github-issues routine already took (``queued``) or set aside (``not-queued``) stay open.
ISSUE_LABELS_HANDLED = {"queued", "not-queued"}
#: The routine takes issues opened from this date on.
ISSUES_SINCE = "2026-10-09"
#: Routines whose items the daily relist leaves out: each is handed over once and stays open on purpose
#: (a week's review, a deploy, a request waiting on the owner's own decision card).
NOT_RELISTED = {"blockers", "outreach", "scout", "species", "after_deploy", "liveness", "decide"}


@dataclass
class Item:
    key: str
    routine: str
    what: str
    counts: dict[str, Any] = field(default_factory=dict)


# --- the checks -------------------------------------------------------------------------------------


def _week(now: datetime, weekday: int) -> str:
    """The ISO week, once ``weekday`` (Monday 0) has come in the owner's time zone; blank before it."""
    local = timezone.localtime(now, timezone.get_default_timezone())
    if local.weekday() < weekday:
        return ""
    year, week, _day = local.isocalendar()
    return f"{year}-W{week:02d}"


def _restarts() -> list[datetime]:
    """Container, database and Redis start times, the web container's included, read from a worker."""
    from auctions import uptime
    from auctions.mcp.admin import _start_times

    started = uptime.uptime(quiet=False)
    try:
        web = cache.get(uptime._CACHE_KEY.format("web"))
    except Exception:
        web = None
    if web:
        started.setdefault("containers_started", {})["web"] = web
    return _start_times(started)


_PROBED_HOST = re.compile(r"^django\.security\.DisallowedHost\.[^ ]* Invalid HTTP_HOST header: '([^']*)'")


def _is_host_probe(row: dict) -> bool:
    """A request for a made-up subdomain of this site: bots scan them all day.

    Each new name is a new fingerprint, so muting can't keep up, and the answer is a 400 with nothing
    to fix; site_health still lists them. Only Django's own DisallowedHost logger counts (the start of
    the line is the logger's name, which no visitor writes), and only for a subdomain of SITE_DOMAIN
    other than www: a club's own domain or the main one failing is an outage, not a probe.
    """
    if row.get("log") != "django":
        return False
    found = _PROBED_HOST.match(row.get("error", "").strip("«» "))
    if not found:
        return False
    host = found.group(1).lower().rsplit(":", 1)[0]
    domain = settings.SITE_DOMAIN.lower()
    return host.endswith("." + domain) and host != "www." + domain


def check_health(now: datetime) -> list[Item]:
    """What the weekly server health run treated as a problem, found within the hour instead."""
    from auctions import app_crashes, backups, site_checks
    from auctions.mcp import admin

    items = []

    def problem(name: str, what: str, **counts):
        items.append(Item(f"health:{name}", "health", what, counts))

    pending = admin._pending_migrations()
    if pending:
        problem("pending_migrations", f"{len(pending)} migration(s) not applied.", migrations=len(pending))
    queues = admin._queue_depths()
    if "error" in queues:
        problem("broker", "The Celery broker didn't answer.")
    else:
        for queue, depth in queues.items():
            if isinstance(depth, int) and depth > admin.QUEUE_WARN:
                problem(f"queue:{queue}", f"Celery queue {queue} is backed up.", waiting=depth)
    beat = site_checks.periodic_tasks()
    for row in beat.get("overdue", []):
        problem(f"overdue:{row['task']}", f"Periodic task {row['task']} is overdue.")
    for row in beat.get("failing", []):
        problem(f"failing:{row['task']}", f"Periodic task {row['task']}'s last run failed.")
    host = admin._host()
    for name in ("disk", "memory"):
        used = host[name].get("used_percent", 0)
        if "error" in host[name] or used >= admin.HOST_WARN_PERCENT:
            problem(name, f"Server {name} {used}% used.", used_percent=used)
    database = admin._database()
    if "error" in database:
        problem("database", "The database couldn't be read.")
    elif database.get("longest_seconds", 0) >= admin.SLOW_QUERY_WARN_SECONDS:
        problem("slow_query", "A database query has been running a long time.", seconds=database["longest_seconds"])
    if backups.warning():
        problem("backups_configured", "Offsite backups aren't set up.")
    elif admin._backup_outcome().get("failing"):
        problem("backups", "The last offsite backup failed.")
    os_state = admin._os_patches()
    for name, text in zip(os_state["problem_keys"], os_state["problems"]):
        problem(
            f"os:{name}", f"Server OS: {text[:189]}"
        )  # AgentCheck.what holds 200; _os_patches fits its command in that
    stuck = site_checks.invariants(now - ERROR_WINDOW)
    if stuck.get("problems"):
        problem("stuck", "Rows stuck in a state they shouldn't stay in.", kinds=len(stuck["problems"]))
    rates = site_checks.rates()
    if rates.get("unusual"):
        problem(
            "rates_vs_usual", "Page views, signups or emails are far from a normal day.", kinds=len(rates["unusual"])
        )

    # Every kind, not site_health's ten commonest: a new 500 seen twice ranks below ten noisy ones.
    found = admin._log_problems(now - ERROR_WINDOW, set(), restarts=_restarts(), kinds=None)["errors"]
    for row in found["most_common"]:
        if _is_host_probe(row):
            continue
        test = "ZeroDivisionError" in row.get("exception", "") and "admin-error" in row.get("error", "")
        items.append(
            Item(
                f"error:{row['fingerprint']}",
                "health",
                "The owner's deliberate test error was logged." if test else f"A new kind of error in {row['log']}.",
                {"times": row["times"], "fingerprint": row["fingerprint"]},
            )
        )
    for group in app_crashes.groups(days=1, limit=50):
        fingerprint = group["fingerprint"][:12]
        items.append(
            Item(
                f"crash:{fingerprint}",
                "app_crash",
                "The app reported a crash.",
                {"times": group["times"], "people": group["people"], "fingerprint": fingerprint},
            )
        )
    return items


def check_requests(now: datetime) -> list[Item]:
    """Feature requests the owner marked planned (to build), and new ones (for the owner to decide)."""
    from auctions.models import AssistantSkillRequest

    items = []
    rows = AssistantSkillRequest.objects.filter(
        status__in=(AssistantSkillRequest.STATUS_PLANNED, AssistantSkillRequest.STATUS_NEW)
    ).values_list("pk", "status")
    for pk, status in rows:
        if status == AssistantSkillRequest.STATUS_PLANNED:
            items.append(Item(f"planned:{pk}", "build", f"Feature request {pk} is marked planned.", {"request": pk}))
        else:
            items.append(Item(f"request:{pk}", "decide", f"Feature request {pk} is new.", {"request": pk}))
    return items


def check_library(now: datetime) -> list[Item]:
    """Library scans waiting for an agent to transcribe them, other people's only."""
    from auctions.documents.transcribe import reference, waiting

    owners = set(_superusers().values_list("pk", flat=True))
    return [
        Item(
            f"article:{reference(item).replace(' ', ':')}",
            "transcribe",
            f"Library {reference(item)} is waiting to be transcribed.",
            {"item": reference(item)},
        )
        for item in waiting(None, reach=True)
        if item.owner_id not in owners
    ]


def check_contact(now: datetime) -> list[Item]:
    """Contact form messages nobody has handled."""
    from auctions.models import ContactMessage

    return [
        Item(f"contact:{pk}", "contact", f"Contact message {pk} hasn't been answered.", {"message_number": pk})
        for pk in ContactMessage.objects.filter(handled=False).values_list("pk", flat=True)
    ]


def check_proposals(now: datetime) -> list[Item]:
    """Approved proposals that stopped on an error."""
    from auctions.models import AgentProposal

    rows = AgentProposal.objects.filter(status=AgentProposal.STATUS_FAILED, decided_on__gte=now - PROPOSAL_WINDOW)
    return [
        Item(
            f"proposal:{pk}",
            "proposal_failed",
            f"Proposal {pk} was approved and stopped on an error.",
            {"proposal": pk},
        )
        for pk in rows.values_list("pk", flat=True)
    ]


def check_deploy(now: datetime) -> list[Item]:
    """A new commit deployed: requests built into it can be marked done."""
    from auctions.mcp.admin import _deployed_commit

    deployed = _deployed_commit()
    commit = (deployed.get("commit") or "")[:12]
    if not commit or commit == "unknown":
        return []
    return [Item(f"deploy:{commit}", "after_deploy", f"The site now runs {commit}.", {"commit": commit})]


def _blocker_counts(now: datetime) -> dict[str, int]:
    from auctions.friction_models import Blocker, FormFailure
    from auctions.models import MCPToolProblem

    since = now - timedelta(days=7)
    return {
        "blockers": Blocker.objects.filter(timestamp__gte=since).exclude(user__is_superuser=True).count(),
        "rejected_forms": FormFailure.objects.filter(timestamp__gte=since, kind="rejected")
        .exclude(user__is_superuser=True)
        .count(),
        # ``status`` is worked out from the row and its feature request, not stored.
        "open_tool_problems": sum(
            1
            for row in MCPToolProblem.objects.select_related("feature_request").order_by("-last_seen")[:500]
            if row.status in (row.OPEN, row.CAME_BACK)
        ),
    }


def _species_counts(now: datetime) -> dict[str, int]:
    from auctions import species_admin
    from auctions.models import Species

    settled = ("not_a_species_by_a_person", "no_species_words")
    return {
        "lots_to_review": sum(row["lots"] for kind, row in species_admin.backlog().items() if kind not in settled),
        "pending_species": Species.objects.filter(approved=False).count(),
        "duplicate_pairs": len(species_admin.duplicate_pairs(limit=1000)),
    }


#: The weekly reviews: name, routine, weekday it comes due (Monday 0), what it says, and its numbers.
#: An empty set of numbers means nothing to review that week.
WEEKLY = (
    ("blockers", "blockers", 0, "This week's blockers are ready to review.", _blocker_counts),
    ("outreach", "outreach", 0, "Clubs are due for outreach.", lambda now: {"clubs": _outreach_count()}),
    ("scout", "scout", 3, "The weekly scout is due.", lambda now: {"due": 1}),
    ("species", "species", 5, "The species list has work waiting.", _species_counts),
)


def check_weekly(now: datetime) -> list[Item]:
    """The weekly reviews, each once its weekday has come and only when there is something for it.

    Counted once a week: a review raised this week stays raised for the week as it was, so the species
    backlog isn't recounted every half hour all weekend, and a count that dips and recovers can't hand
    the same review over twice.
    """
    from auctions.models import AgentCheck

    items = []
    for name, routine, weekday, what, counts in WEEKLY:
        week = _week(now, weekday)
        if not week:
            continue
        key = f"{name}:{week}"
        row = AgentCheck.objects.filter(key=key).first()
        if row is not None:
            items.append(Item(row.key, row.routine, row.what, row.counts))
            continue
        found = counts(now)
        if any(found.values()):
            items.append(Item(key, routine, what, found))
    return items


def _outreach_count() -> int:
    from auctions.mcp import admin_reports

    request = _owner_request()
    if request is None:
        return 0
    return int(admin_reports.outreach_queue(request, {"limit": 1}).get("due") or 0)


def check_daily(now: datetime) -> list[Item]:
    """Once a day, the hourly agent's own look at the scheduled tasks the site can't see."""
    local = timezone.localtime(now, timezone.get_default_timezone()).date()
    return [Item(f"liveness:{local.isoformat()}", "liveness", "Daily look at the scheduled tasks.", {})]


# --- GitHub -----------------------------------------------------------------------------------------


def _github(path: str, **params) -> Any:
    response = requests.get(
        f"https://api.github.com/{path}",
        params=params,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "auction-site-agent-checks"},
        timeout=GITHUB_TIMEOUT,
    )
    response.raise_for_status()
    return response.json()


def _when(stamp: str) -> datetime:
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


def check_github(now: datetime) -> list[Item]:
    """Red CI nobody watches, the rolling staging -> master PR and its comments, and open issues."""
    items = []
    for repo in settings.AGENT_CHECKS_GITHUB_REPOS:
        owner = repo.split("/")[0]
        pulls = _github(f"repos/{repo}/pulls", state="open", per_page=100)
        watched = {pull["head"]["ref"] for pull in pulls if pull["head"]["ref"] != "staging"}
        runs = _github(
            f"repos/{repo}/actions/runs",
            per_page=100,
            created=f">={(now - CI_WINDOW).date().isoformat()}",
            status="completed",
        )["workflow_runs"]
        newest: dict[tuple, dict] = {}
        for run in runs:
            slot = (run["workflow_id"], run.get("head_branch") or "")
            if slot not in newest or run["created_at"] > newest[slot]["created_at"]:
                newest[slot] = run
        for run in newest.values():
            if run["conclusion"] != "failure" or (run.get("head_branch") or "") in watched:
                continue
            if now - _when(run["updated_at"]) < CI_ORPHAN_AFTER:
                continue
            items.append(
                Item(
                    f"ci:{repo}:{run['id']}",
                    "orphan_ci",
                    # Not the branch: whoever opens a PR names it, so it is somebody else's text.
                    f"CI failed on {repo} and nobody picked it up.",
                    {"repo": repo, "run": run["id"]},
                )
            )
        for issue in _github(f"repos/{repo}/issues", state="open", per_page=100):
            labels = {label.get("name") for label in issue.get("labels") or []}
            if "pull_request" in issue or labels & ISSUE_LABELS_HANDLED or issue.get("created_at", "") < ISSUES_SINCE:
                continue
            number = issue["number"]
            items.append(
                Item(
                    f"issue:{repo}:{number}",
                    "scout",
                    f"Issue {number} is open on {repo}.",
                    {"repo": repo, "issue": number},
                )
            )
        rolling = [pull for pull in pulls if pull["head"]["ref"] == "staging" and pull["base"]["ref"] == "master"]
        if not rolling:
            items.extend(_staging_ahead(repo))
        # Oldest first, a page at a time: only the recent ones, so a long-lived PR's newest aren't past page one.
        since = (now - COMMENT_WINDOW).isoformat()
        for pull in rolling:
            number = pull["number"]
            comments = [
                *_github(f"repos/{repo}/issues/{number}/comments", per_page=100, since=since),
                *_github(f"repos/{repo}/pulls/{number}/comments", per_page=100, since=since),
            ]
            for comment in comments:
                if (comment.get("user") or {}).get("login") != owner:
                    items.append(
                        Item(
                            f"pr_comment:{repo}:{comment['id']}",
                            "rolling_pr",
                            f"A comment on the rolling PR {number} on {repo}.",
                            {"repo": repo, "pull": number, "comment": comment["id"]},
                        )
                    )
    return items


def _staging_ahead(repo: str) -> list[Item]:
    """Staging ahead of master with no PR carrying it. A repository with no staging branch has none."""
    try:
        ahead = _github(f"repos/{repo}/compare/master...staging").get("ahead_by", 0)
    except requests.HTTPError as exc:
        if exc.response is not None and exc.response.status_code == 404:
            return []
        raise
    if not ahead:
        return []
    return [
        Item(
            f"rolling_pr:{repo}", "rolling_pr", f"Staging is ahead of master on {repo} with no PR.", {"commits": ahead}
        )
    ]


# --- storing ----------------------------------------------------------------------------------------

CHECKS: dict[str, Callable[[datetime], list[Item]]] = {
    "health": check_health,
    "requests": check_requests,
    "library": check_library,
    "contact": check_contact,
    "proposals": check_proposals,
    "deploy": check_deploy,
    "weekly": check_weekly,
    "daily": check_daily,
}
GITHUB_CHECKS: dict[str, Callable[[datetime], list[Item]]] = {"github": check_github}


def _superusers():
    from django.contrib.auth.models import User

    return User.objects.filter(is_superuser=True, is_active=True)


def _owner_request():
    """A request as the first superuser, for the few reads that only exist as admin tools."""
    from django.test import RequestFactory

    owner = _superusers().order_by("pk").first()
    if owner is None:
        return None
    request = RequestFactory().get("/mcp/admin/")
    request.user = owner
    request.owner_reach = True
    return request


def _dedupe(items: list[Item]) -> list[Item]:
    """One item per key: an error kind logged to two logs is one kind, its ``times`` added up."""
    merged: dict[str, Item] = {}
    for item in items:
        if item.key not in merged:
            merged[item.key] = item
        elif "times" in item.counts:
            merged[item.key].counts["times"] = merged[item.key].counts.get("times", 0) + item.counts["times"]
    return list(merged.values())


def _store(name: str, items: list[Item], now: datetime | None = None) -> None:
    """Write one check's open items, clearing the ones it no longer found.

    Stamped when written, not when the run began: a read between the two would otherwise see a row
    dated before it that it never saw, and never call it new.
    """
    from auctions.models import AgentCheck

    items = _dedupe(items)
    keys = {item.key for item in items}
    with transaction.atomic():
        now = now or timezone.now()
        AgentCheck.objects.filter(check_name=name, cleared_at__isnull=True).exclude(key__in=keys).update(cleared_at=now)
        existing = {row.key: row for row in AgentCheck.objects.select_for_update().filter(key__in=keys)}
        for item in items:
            row = existing.get(item.key)
            if row is None:
                AgentCheck.objects.create(
                    key=item.key[:120],
                    check_name=name,
                    routine=item.routine,
                    what=item.what[:200],
                    counts=item.counts,
                    first_seen=now,
                    last_seen=now,
                )
                continue
            if row.cleared_at is not None:
                # Gone and back again: new, from now.
                row.first_seen, row.cleared_at = now, None
            row.check_name, row.routine, row.what, row.counts, row.last_seen = (
                name,
                item.routine,
                item.what[:200],
                item.counts,
                now,
            )
            row.save()


def _run(checks: dict[str, Callable[[datetime], list[Item]]]) -> dict[str, int]:
    """Each check in turn; one that raises keeps its rows as they were and becomes an item itself."""
    from celery.exceptions import SoftTimeLimitExceeded

    found = {}
    for name, check in checks.items():
        try:
            items = check(timezone.now())
            _store(name, items)
        except SoftTimeLimitExceeded:
            raise
        except Exception as exc:
            logger.warning("agent check %s failed", name, exc_info=True)
            _store(
                f"failed:{name}",
                [Item(f"check_failed:{name}", "health", f"The site's {name} check failed ({type(exc).__name__}).")],
            )
            continue
        _store(f"failed:{name}", [])
        found[name] = len(items)
    return found


def refresh() -> dict[str, int]:
    """Every check but GitHub's, then the watchdog. Every 30 minutes."""
    found = _run(CHECKS)
    watchdog()
    return found


def refresh_github() -> dict[str, int]:
    """The GitHub checks, hourly, when repositories are configured."""
    if not settings.AGENT_CHECKS_GITHUB_REPOS:
        return {}
    return _run(GITHUB_CHECKS)


# --- reading ----------------------------------------------------------------------------------------


def listable_at(row) -> datetime:
    return row.first_seen + SETTLE.get(row.key, timedelta(0))


def open_items(now: datetime):
    """Open, unmuted and settled rows, oldest first."""
    from django.db.models import Q

    from auctions.models import AgentCheck

    rows = AgentCheck.objects.filter(cleared_at__isnull=True).filter(
        Q(muted_until__isnull=True) | Q(muted_until__lte=now)
    )
    return [row for row in rows if listable_at(row) <= now]


def _hourly(arguments: str) -> bool:
    """Whether a recorded call's arguments are the hourly agent's: anything but a true ``all``."""
    import json

    if not arguments.strip():
        return True
    try:
        said = json.loads(arguments)
    except ValueError:
        return False  # cut short at 600 characters: not the hourly agent's empty call
    value = said.get("all") if isinstance(said, dict) else None
    return not (value is True or str(value or "").strip().lower() in ("true", "1", "yes"))


def previous_read():
    """When the hourly agent's last read began, or None.

    Only the hourly agent's calls count: anyone else looks with ``all=true``, which would otherwise use up
    its news. A call is recorded once answered; its start is that less its own time, so a row written
    while it was being answered is still new next time.
    """
    from auctions.models import MCPCall

    rows = (
        MCPCall.objects.filter(tool=READ_TOOL, admin=True, outcome__in=(MCPCall.OK, MCPCall.EMPTY))
        .order_by("-createdon")
        .values_list("createdon", "elapsed_ms", "arguments")[:50]
    )
    for createdon, elapsed_ms, arguments in rows:
        if _hourly(arguments):
            return createdon - timedelta(milliseconds=elapsed_ms)
    return None


def last_refresh() -> str:
    from auctions import site_checks

    return site_checks.task_outcome("auctions.tasks.agent_checks").get("ok", "")


# --- the watchdog -----------------------------------------------------------------------------------


def watchdog() -> bool:
    """Email the owner once when the hourly agent, having read before, stops reading. True when sent."""
    from post_office import mail

    read = previous_read()
    now = timezone.now()
    if read is None or now - read < READ_LATE or not settings.ADMINS:
        return False
    stamp = read.isoformat()
    try:
        if cache.get(_ALERTED_KEY) == stamp:
            return False
    except Exception:
        return False  # can't tell whether it was sent; a duplicate each run is worse than a late one
    local = timezone.localtime(read, timezone.get_default_timezone())
    mail.send(
        [settings.ADMINS[0][1]],
        settings.DEFAULT_FROM_EMAIL,
        subject="The hourly agent check has stopped",
        message=(
            f"Nothing has read agent_checks on /mcp/admin/ since {local:%Y-%m-%d %H:%M %Z}, {int((now - read).total_seconds() // 3600)} hours ago. "
            "The scheduled agent task may have stopped firing, or lost the admin connector."
        ),
        priority="now",
    )
    cache.set(_ALERTED_KEY, stamp, timeout=None)
    return True
