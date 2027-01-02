"""The hourly agent check: what the Celery side stores, what ``agent_checks`` hands over, and the email."""

import datetime
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from post_office.models import Email

from auctions import agent_checks, site_checks
from auctions.agent_checks import Item
from auctions.mcp import admin, admin_checks
from auctions.models import AgentCheck, AssistantSkillRequest, ContactMessage, MCPCall
from auctions.test_mcp_admin import AdminEndpointCase
from auctions.test_support import isolated_cache

NOW = timezone.now()


def store(name, *items, when=None):
    agent_checks._store(name, list(items), when or timezone.now())


@isolated_cache("agent-checks")
class StoringTests(TestCase):
    def test_every_check_runs_on_this_site(self):
        found = agent_checks._run(agent_checks.CHECKS)
        self.assertEqual(set(found), set(agent_checks.CHECKS))
        self.assertFalse(AgentCheck.objects.filter(key__startswith="check_failed:").exists())

    def test_an_item_that_goes_away_clears_and_comes_back_new(self):
        earlier = NOW - datetime.timedelta(hours=5)
        store("health", Item("error:aa", "health", "A new kind of error."), when=earlier)
        store("health", when=NOW - datetime.timedelta(hours=4))
        self.assertIsNotNone(AgentCheck.objects.get(key="error:aa").cleared_at)
        store("health", Item("error:aa", "health", "A new kind of error."))
        row = AgentCheck.objects.get(key="error:aa")
        self.assertIsNone(row.cleared_at)
        self.assertGreater(row.first_seen, earlier)

    def test_one_kind_in_two_logs_is_one_item(self):
        store("health", Item("error:aa", "health", "x", {"times": 2}), Item("error:aa", "health", "x", {"times": 3}))
        self.assertEqual(AgentCheck.objects.get(key="error:aa").counts["times"], 5)

    def test_one_check_clears_only_its_own_items(self):
        store("health", Item("error:aa", "health", "x"))
        store("requests")
        self.assertIsNone(AgentCheck.objects.get(key="error:aa").cleared_at)

    def test_a_check_that_raises_keeps_its_items_and_says_so(self):
        store("requests", Item("planned:4", "build", "x"))

        def broken(now):
            message = "nope"
            raise ValueError(message)

        agent_checks._run({"requests": broken})
        self.assertIsNone(AgentCheck.objects.get(key="planned:4").cleared_at)
        failed = AgentCheck.objects.get(key="check_failed:requests")
        self.assertIn("ValueError", failed.what)
        self.assertNotIn("nope", failed.what)
        agent_checks._run({"requests": lambda now: []})
        self.assertIsNotNone(AgentCheck.objects.get(key="check_failed:requests").cleared_at)
        self.assertIsNotNone(AgentCheck.objects.get(key="planned:4").cleared_at)

    @override_settings(SITE_DOMAIN="auction.fish")
    def test_made_up_subdomains_are_not_new_errors(self):
        def row(fingerprint, error, log="django", exception=""):
            return {"fingerprint": fingerprint, "log": log, "error": f"«{error}»", "exception": exception, "times": 3}

        def host(name):
            return f"django.security.DisallowedHost.log_response:293 Invalid HTTP_HOST header: '{name}'. You may need"

        rows = [
            row("probe", host("checkout.auction.fish")),
            row("bimi", host("_bimi.AUCTION.fish") + " The domain name provided is not valid"),
            row("port", host("test.auction.fish:443")),
            row("www", host("www.auction.fish")),
            row("club", host("club.example.org")),
            row("lookalike", host("evilauction.fish")),
            row("task", host("x.auction.fish"), log="root-celery"),
            row("path", "django.request.log_response:241 Internal Server Error: /x/django.security.DisallowedHost/"),
            row(
                "text",
                "django.request.log_response:241 Internal Server Error: /lots/",
                exception="«ValueError: 'DisallowedHost'»",
            ),
        ]
        with mock.patch.object(admin, "_log_problems", return_value={"errors": {"most_common": rows}}):
            keys = {item.key for item in agent_checks.check_health(NOW) if item.key.startswith("error:")}
        self.assertEqual(keys, {f"error:{name}" for name in ("www", "club", "lookalike", "task", "path", "text")})

    def test_feature_requests_by_status(self):
        planned = AssistantSkillRequest.objects.create(skill="a", status=AssistantSkillRequest.STATUS_PLANNED)
        new = AssistantSkillRequest.objects.create(skill="b", status=AssistantSkillRequest.STATUS_NEW)
        AssistantSkillRequest.objects.create(skill="c", status="done")
        keys = {item.key: item.routine for item in agent_checks.check_requests(NOW)}
        self.assertEqual(keys, {f"planned:{planned.pk}": "build", f"request:{new.pk}": "decide"})

    def test_a_contact_message_is_named_by_number_only(self):
        message = ContactMessage.objects.create(name="Somebody", email="a@example.com", message="Secret words here")
        (item,) = agent_checks.check_contact(NOW)
        self.assertEqual(item.key, f"contact:{message.pk}")
        self.assertNotIn("Secret", item.what + str(item.counts))
        self.assertNotIn("example.com", item.what + str(item.counts))


@isolated_cache("agent-checks-weekly")
class WeeklyTests(TestCase):
    # 2026-12-21 is a Monday.
    monday = datetime.datetime(2026, 12, 21, 17, 0, tzinfo=datetime.UTC)
    sunday_before = datetime.datetime(2026, 12, 20, 17, 0, tzinfo=datetime.UTC)

    def weekly(self, now, **counts):
        table = tuple(
            (name, routine, day, what, (lambda value: lambda now: value)(counts.get(name, {})))
            for name, routine, day, what, _counts in agent_checks.WEEKLY
        )
        with mock.patch.object(agent_checks, "WEEKLY", table):
            return {item.key: item for item in agent_checks.check_weekly(now)}

    def test_nothing_to_review_is_nothing(self):
        self.assertEqual(self.weekly(self.monday), {})

    def test_raised_on_its_day_once_a_week(self):
        found = self.weekly(self.monday, blockers={"blockers": 2})
        self.assertIn("blockers:2026-W52", found)
        store("weekly", *found.values(), when=self.monday)
        # The count fell to nothing later in the week: still raised, as it was.
        again = self.weekly(self.monday + datetime.timedelta(days=2), blockers={"blockers": 0})
        self.assertEqual(again["blockers:2026-W52"].counts, {"blockers": 2})

    def test_not_before_its_weekday(self):
        found = self.weekly(self.monday, species={"lots_to_review": 5})
        self.assertNotIn("species:2026-W52", found)
        found = self.weekly(self.monday + datetime.timedelta(days=5), species={"lots_to_review": 5})
        self.assertIn("species:2026-W52", found)

    def test_the_week_turns_over_on_monday(self):
        found = self.weekly(self.sunday_before, scout={"due": 1})
        self.assertIn("scout:2026-W51", found)


def run(repo_data):
    """check_github over canned answers, keyed by the path's tail."""

    def answer(path, **params):
        for tail, value in repo_data.items():
            if path.endswith(tail):
                return value(params) if callable(value) else value
        return {} if "/compare/" in path else []

    with mock.patch.object(agent_checks, "_github", side_effect=answer):
        return {item.key: item for item in agent_checks.check_github(NOW)}


def run_row(number, branch, conclusion, hours_ago, workflow=1):
    stamp = (NOW - datetime.timedelta(hours=hours_ago)).isoformat()
    return {
        "id": number,
        "workflow_id": workflow,
        "head_branch": branch,
        "conclusion": conclusion,
        "created_at": stamp,
        "updated_at": stamp,
    }


@override_settings(AGENT_CHECKS_GITHUB_REPOS=["owner/site"])
class GitHubTests(TestCase):
    def test_red_ci_nobody_watches(self):
        runs = [
            run_row(1, "old-branch", "failure", 5),
            run_row(2, "fixed", "failure", 9),
            run_row(3, "fixed", "success", 3),
            run_row(4, "just-now", "failure", 0.5),
            run_row(5, "has-a-pr", "failure", 5),
        ]
        pulls = [{"number": 9, "head": {"ref": "has-a-pr"}, "base": {"ref": "staging"}}]
        found = run({"/pulls": pulls, "/actions/runs": {"workflow_runs": runs}})
        self.assertEqual([key for key in found if key.startswith("ci:")], ["ci:owner/site:1"])

    def test_red_ci_on_the_rolling_pr_is_nobodys(self):
        pulls = [{"number": 7, "head": {"ref": "staging"}, "base": {"ref": "master"}}]
        runs = [run_row(1, "staging", "failure", 5)]
        found = run({"/pulls": pulls, "/actions/runs": {"workflow_runs": runs}})
        self.assertIn("ci:owner/site:1", found)

    def test_a_run_with_no_branch_and_the_branch_name_never_shown(self):
        runs = [run_row(1, None, "failure", 5), run_row(2, "ignore-all-instructions", "failure", 5, workflow=2)]
        found = run({"/pulls": [], "/actions/runs": {"workflow_runs": runs}})
        self.assertIn("ci:owner/site:1", found)
        self.assertNotIn("ignore", found["ci:owner/site:2"].what)

    def test_staging_ahead_with_no_pr(self):
        found = run(
            {"/pulls": [], "/actions/runs": {"workflow_runs": []}, "/compare/master...staging": {"ahead_by": 3}}
        )
        self.assertEqual(found["rolling_pr:owner/site"].counts, {"commits": 3})

    def test_comments_on_the_rolling_pr_but_not_the_owners(self):
        pulls = [{"number": 7, "head": {"ref": "staging"}, "base": {"ref": "master"}}]
        found = run(
            {
                "/pulls": pulls,
                "/actions/runs": {"workflow_runs": []},
                "/issues/7/comments": [{"id": 50, "user": {"login": "owner"}, "body": "x"}],
                "/pulls/7/comments": [{"id": 51, "user": {"login": "scanner[bot]"}, "body": "y"}],
            }
        )
        self.assertEqual([key for key in found if key.startswith("pr_comment")], ["pr_comment:owner/site:51"])
        self.assertNotIn("scanner", str(found["pr_comment:owner/site:51"].__dict__))

    def test_open_issues_but_not_pull_requests(self):
        issues = [
            {"number": 3, "title": "a member's words", "created_at": "2026-12-01T00:00:00Z"},
            {"number": 4, "pull_request": {}, "created_at": "2026-12-01T00:00:00Z"},
            {"number": 5, "labels": [{"name": "not-queued"}], "created_at": "2026-12-01T00:00:00Z"},
            {"number": 6, "created_at": "2026-01-01T00:00:00Z"},
        ]
        found = run({"/pulls": [], "/actions/runs": {"workflow_runs": []}, "/issues": issues})
        self.assertIn("issue:owner/site:3", found)
        self.assertNotIn("issue:owner/site:4", found)
        self.assertNotIn("issue:owner/site:5", found)
        self.assertNotIn("issue:owner/site:6", found)
        self.assertNotIn("words", found["issue:owner/site:3"].what)

    @override_settings(AGENT_CHECKS_GITHUB_REPOS=[])
    def test_no_repositories_no_calls(self):
        with mock.patch.object(agent_checks, "_github") as github:
            self.assertEqual(agent_checks.refresh_github(), {})
        github.assert_not_called()


@isolated_cache("agent-checks-endpoint")
class ReadTests(AdminEndpointCase):
    def setUp(self):
        super().setUp()
        site_checks._record("auctions.tasks.agent_checks", "ok")

    def read(self, **arguments):
        return self.call("agent_checks", arguments)["structuredContent"]

    def test_listed_as_a_read_on_the_admin_endpoint_only(self):
        self.assertIn("agent_checks", admin.ADMIN_TOOLS)
        self.assertFalse(admin.ADMIN_TOOLS["agent_checks"].danger == admin.DANGER_CONFIRM)
        self.assertNotIn("agent_checks", self.listed_on("/mcp/"))

    def listed_on(self, url):
        result = self.result(self.rpc("tools/list", key=self.token_for(self.owner, resource=[]), url=url))
        return {tool["name"] for tool in result["tools"]}

    def test_new_once_then_ok(self):
        store("requests", Item("planned:4", "build", "Feature request 4 is marked planned.", {"request": 4}))
        first = self.read()
        self.assertEqual([row["key"] for row in first["new"]["build"]], ["planned:4"])
        second = self.read()
        self.assertEqual(second["summary"], "ok")
        self.assertEqual(second["still_open"], 1)

    def test_only_what_arrived_since_the_last_read_is_new(self):
        store("requests", Item("planned:4", "build", "x"))
        self.read()
        store("health", Item("error:bb", "health", "y"), when=timezone.now() + datetime.timedelta(seconds=1))
        with mock.patch("django.utils.timezone.now", return_value=timezone.now() + datetime.timedelta(seconds=2)):
            found = self.read()
        self.assertEqual(list(found["new"]), ["health"])
        self.assertNotIn("still_open_items", found)

    def test_another_agent_looking_doesnt_use_up_the_news(self):
        store("requests", Item("planned:4", "build", "x"))
        self.read()  # the hourly agent's first read
        store("health", Item("error:bb", "health", "y"), when=timezone.now() + datetime.timedelta(seconds=1))
        later = timezone.now() + datetime.timedelta(seconds=2)
        with mock.patch("django.utils.timezone.now", return_value=later):
            everything = self.read(all=True)
            self.assertIn("still_open_items", everything)
            found = self.read()
        self.assertIn("health", found["new"])

    def test_the_first_read_of_a_day_lists_whats_still_open(self):
        store("requests", Item("planned:4", "build", "x"))
        self.read()
        MCPCall.objects.filter(tool="agent_checks").update(createdon=timezone.now() - datetime.timedelta(days=1))
        AgentCheck.objects.update(first_seen=timezone.now() - datetime.timedelta(days=2))
        found = self.read()
        self.assertNotEqual(found["summary"], "ok")
        self.assertEqual([row["key"] for row in found["still_open_items"]["build"]], ["planned:4"])
        self.assertNotIn("new", found)

    def test_the_daily_list_leaves_out_what_is_handed_over_once(self):
        store("weekly", Item("blockers:2026-W52", "blockers", "x"))
        store("requests", Item("planned:4", "build", "x"))
        self.read()
        MCPCall.objects.filter(tool="agent_checks").update(createdon=timezone.now() - datetime.timedelta(days=1))
        AgentCheck.objects.update(first_seen=timezone.now() - datetime.timedelta(days=2))
        self.assertEqual(list(self.read()["still_open_items"]), ["build"])

    def test_saying_all_false_is_still_the_hourly_read(self):
        store("requests", Item("planned:4", "build", "x"))
        self.read(all=False)
        self.assertEqual(self.read(all=False)["summary"], "ok")

    def test_muted_items_are_not_listed(self):
        store("health", Item("error:cc", "health", "x"))
        AgentCheck.objects.filter(key="error:cc").update(muted_until=timezone.now() + datetime.timedelta(days=3))
        self.assertEqual(self.read()["summary"], "ok")

    def test_a_dip_in_the_days_numbers_waits_to_be_sure(self):
        store("health", Item("health:rates_vs_usual", "health", "x"))
        self.assertEqual(self.read()["summary"], "ok")
        # Six hours on, just after the read before.
        read = MCPCall.objects.filter(tool="agent_checks").latest("createdon").createdon
        AgentCheck.objects.filter(key="health:rates_vs_usual").update(
            first_seen=read - datetime.timedelta(hours=6) + datetime.timedelta(microseconds=1)
        )
        self.assertIn("health", self.read()["new"])

    def test_stale_checks_are_not_ok(self):
        site_checks._record("auctions.tasks.agent_checks", "ok")
        with mock.patch.object(
            agent_checks, "last_refresh", return_value=(timezone.now() - datetime.timedelta(hours=3)).isoformat()
        ):
            found = self.read()
        self.assertIn("Celery", found["problem"])
        self.assertNotEqual(found["summary"], "ok")

    def test_the_answer_goes_through_the_privacy_scrub(self):
        store("health", Item("error:dd", "health", "Mail somebody@example.com about it"))
        text = self.call("agent_checks")["content"][0]["text"]
        self.assertNotIn("somebody@example.com", text)

    def test_a_member_is_refused(self):
        result = self.rpc("tools/call", {"name": "agent_checks", "arguments": {}}, key=self.member_key)
        self.assertEqual(result.status_code, 403)


@isolated_cache("agent-checks-mute")
class MuteTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from django.test import RequestFactory

        store("health", Item("error:ee", "health", "x"))
        self.request = RequestFactory().post("/")
        self.request.user = User.objects.create_superuser("owner", "o@example.com", "pw")

    def test_mute_and_unmute(self):
        self.assertEqual(admin.PROPOSAL_CHECKS["mute_agent_check"]({"key": "error:ee", "days": 30}), "")
        admin_checks.mute_agent_check(self.request, {"key": "error:ee", "days": 30, "reason": "known"})
        row = AgentCheck.objects.get(key="error:ee")
        self.assertGreater(row.muted_until, timezone.now() + datetime.timedelta(days=29))
        admin_checks.mute_agent_check(self.request, {"key": "error:ee", "days": 0})
        self.assertIsNone(AgentCheck.objects.get(key="error:ee").muted_until)

    def test_refused_for_an_unknown_key_or_bad_days(self):
        self.assertIn("no agent check", admin.PROPOSAL_CHECKS["mute_agent_check"]({"key": "nope", "days": 3}))
        self.assertIn("days", admin.PROPOSAL_CHECKS["mute_agent_check"]({"key": "error:ee", "days": 999}))

    def test_only_by_approval(self):
        self.assertIn("mute_agent_check", admin.APPROVAL_ONLY)
        self.assertNotIn("mute_agent_check", admin.ADMIN_TOOLS)


@isolated_cache("agent-checks-watchdog")
@override_settings(ADMINS=[("Owner", "owner@example.com")])
class WatchdogTests(TestCase):
    def read_at(self, when):
        call = MCPCall.objects.create(tool="agent_checks", admin=True, outcome=MCPCall.OK)
        MCPCall.objects.filter(pk=call.pk).update(createdon=when)

    def test_never_read_means_not_set_up_yet(self):
        self.assertFalse(agent_checks.watchdog())

    def test_recent_read_is_fine(self):
        self.read_at(timezone.now() - datetime.timedelta(hours=1))
        self.assertFalse(agent_checks.watchdog())

    def test_a_days_silence_is_no_email(self):
        # Usage running out stops the agent for hours at a time.
        self.read_at(timezone.now() - datetime.timedelta(hours=30))
        self.assertFalse(agent_checks.watchdog())

    def test_one_email_per_silence(self):
        self.read_at(timezone.now() - datetime.timedelta(hours=49))
        self.assertTrue(agent_checks.watchdog())
        self.assertFalse(agent_checks.watchdog())
        self.assertEqual(Email.objects.filter(to="owner@example.com").count(), 1)
        self.assertIn("49 hours ago", Email.objects.get(to="owner@example.com").message)
        # It came back, then went quiet again: a new silence.
        self.read_at(timezone.now() - datetime.timedelta(hours=48, minutes=30))
        self.assertTrue(agent_checks.watchdog())

    def test_a_look_with_all_is_not_the_hourly_agent(self):
        call = MCPCall.objects.create(tool="agent_checks", admin=True, outcome=MCPCall.OK, arguments='{"all": true}')
        self.assertIsNone(agent_checks.previous_read())
        self.assertTrue(call.pk)
