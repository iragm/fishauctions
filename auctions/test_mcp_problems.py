"""The server's own list of tool problems (``auctions/mcp/problems.py``): what counts, the weekly
feature request, and whether a fix held."""

import datetime
import json
from types import SimpleNamespace
from unittest.mock import patch

from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone

from auctions.mcp import admin, problems, tools, usage
from auctions.models import AssistantSkillRequest, MCPCall, MCPToolProblem, User
from auctions.test_support import isolated_cache


def _row(tool, outcome="ok", minutes=0, arguments="", detail="", user_id=1, connection="key-1"):
    return {
        "user_id": user_id,
        "connection": connection,
        "tool": tool,
        "arguments": arguments,
        "outcome": outcome,
        "detail": detail,
        "createdon": timezone.now() - datetime.timedelta(hours=2) + datetime.timedelta(minutes=minutes),
    }


class SignalTests(SimpleTestCase):
    def kinds(self, rows):
        return sorted((signal["tool"], signal["kind"]) for signal in problems.signals(rows))

    def test_a_failure_then_another_tool_is_a_workaround(self):
        rows = [_row("edit_lot", "error", 0, detail="No."), _row("go_to_page", "ok", 1)]
        self.assertEqual(self.kinds(rows), [("edit_lot", "error"), ("edit_lot", "worked_around")])

    def test_a_failure_then_the_same_tool_is_a_retry_and_a_last_failure_is_giving_up(self):
        rows = [_row("find_lot", "error", 0), _row("find_lot", "error", 1)]
        self.assertEqual(
            self.kinds(rows),
            [("find_lot", "error"), ("find_lot", "error"), ("find_lot", "gave_up"), ("find_lot", "retried")],
        )

    def test_one_empty_search_is_not_a_problem_but_two_in_a_row_are(self):
        self.assertEqual(self.kinds([_row("find_lot", "empty", 0), _row("describe_lot", "ok", 1)]), [])
        self.assertEqual(
            self.kinds([_row("find_lot", "empty", 0), _row("find_lot", "empty", 1)]), [("find_lot", "retried")]
        )

    def test_the_same_write_twice_is_redone_and_the_same_read_twice_isnt(self):
        args = '{"person": "5", "bidder_number": "12"}'
        rows = [_row("update_person", "ok", 0, args), _row("update_person", "ok", 1, args)]
        self.assertEqual(self.kinds(rows), [("update_person", "redone")])
        self.assertEqual(self.kinds([_row("my_context", "ok", 0, "{}"), _row("my_context", "ok", 1, "{}")]), [])

    def test_a_gap_starts_a_new_conversation(self):
        rows = [_row("edit_lot", "error", 0), _row("go_to_page", "ok", 30)]
        self.assertIn(("edit_lot", "gave_up"), self.kinds(rows))

    def test_a_write_meant_to_be_repeated_isnt_redone(self):
        args = '{"auction": "spring"}'
        rows = [_row("draw_door_prize", "ok", 0, args), _row("draw_door_prize", "ok", 1, args)]
        self.assertEqual(self.kinds(rows), [])

    def test_shapes_ignore_names_and_numbers(self):
        self.assertEqual(
            problems.shape("I couldn't find an auction called “Fall 2026”. Closest: A (slug: a)."),
            problems.shape("I couldn't find an auction called “pizza-party”. Closest: B (slug: b)."),
        )


class MismatchTests(SimpleTestCase):
    def test_an_echo_that_differs_from_what_was_asked(self):
        self.assertIn("bidder_number", problems.mismatch({"bidder_number": "12"}, {"bidder_number": "5"}))
        self.assertEqual(problems.mismatch({"bidder_number": "12"}, {"bidder_number": "12"}), "")
        self.assertEqual(problems.mismatch({"reserve_price": "5"}, {"reserve_price": "5.00"}), "")
        self.assertEqual(problems.mismatch({"phone_number": "555-1212"}, {"phone_number": "(555) 1212"}), "")
        self.assertEqual(problems.mismatch({"quantity": 3}, {}), "")

    def test_recorded_as_a_mismatch(self):
        request = RequestFactory().post("/mcp/")
        credential = SimpleNamespace(user=None, label="Claude", kind="key", token=SimpleNamespace(pk=3))
        message = {
            "method": "tools/call",
            "params": {"name": "update_person", "arguments": {"person": "5", "bidder_number": "12"}},
        }
        answer = {"result": {"content": [], "structuredContent": {"ok": True, "bidder_number": "5"}}}
        with patch.object(MCPCall.objects, "create") as create:
            usage.record(request, credential, message, answer, 0)
        self.assertEqual(create.call_args.kwargs["outcome"], "mismatch")


@isolated_cache("mcp-problems")
class CollectTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="agent_owner", password="x")

    def call(self, tool, outcome="ok", minutes=0, detail="", arguments="", when=None):
        row = MCPCall.objects.create(
            user=self.user,
            connection="key-1",
            method="tools/call",
            tool=tool,
            outcome=outcome,
            detail=detail,
            arguments=arguments,
        )
        at = (when or timezone.now() - datetime.timedelta(hours=3)) + datetime.timedelta(minutes=minutes)
        MCPCall.objects.filter(pk=row.pk).update(createdon=at)

    def test_one_request_a_week_listing_new_problems_and_running_it_twice_counts_once(self):
        self.call("edit_lot", "error", 0, detail="I couldn't find a lot called “x”.")
        self.call("go_to_page", "ok", 1)
        first = problems.collect()
        self.assertEqual(first["filed"], 2)  # the error, and the workaround after it
        request = AssistantSkillRequest.objects.get(pk=first["feature_request"])
        self.assertEqual(request.status, "new")
        self.assertIn("edit_lot", request.reason)
        self.assertIsNone(request.user)
        again = problems.collect()
        self.assertEqual(again["filed"], 0)
        self.assertEqual(AssistantSkillRequest.objects.count(), 1)
        self.assertEqual(MCPToolProblem.objects.get(kind="error").times, 1)

    def test_a_built_fix_is_fixed_until_it_happens_again(self):
        self.call("edit_lot", "error", 0, detail="Broken.", when=timezone.now() - datetime.timedelta(days=10))
        problems.collect(now=timezone.now() - datetime.timedelta(days=7))
        problem = MCPToolProblem.objects.get(kind="error")
        AssistantSkillRequest.objects.filter(pk=problem.feature_request_id).update(
            status="done", updatedon=timezone.now() - datetime.timedelta(days=6)
        )
        problem.refresh_from_db()
        self.assertEqual(problem.status, "fixed")
        self.assertEqual(problems.collect()["filed"], 0)  # quiet week
        self.call("edit_lot", "error", 0, detail="Broken.")
        result = problems.collect()
        problem.refresh_from_db()
        self.assertEqual(problem.status, "came_back")
        self.assertNotEqual(problem.feature_request_id, None)
        self.assertIn("came back", AssistantSkillRequest.objects.get(pk=result["feature_request"]).reason)

    def test_only_the_problems_on_the_request_are_tied_to_it(self):
        self.call("edit_lot", "error", 0, detail="One.")
        self.call("edit_lot", "error", 1, detail="One.")
        self.call("club_site", "error", 20, detail="Two.")
        with patch.object(problems, "REQUEST_LIMIT", 1):
            result = problems.collect()
        self.assertEqual((result["filed"], result["left_for_next_week"]), (1, 4))
        self.assertEqual(MCPToolProblem.objects.filter(feature_request__isnull=False).count(), 1)
        self.assertEqual(MCPToolProblem.objects.get(feature_request__isnull=False).tool, "edit_lot")

    def test_the_example_keeps_no_names(self):
        self.call("update_person", "error", 0, detail="I couldn't find a person called “Jane Doe”.")
        problems.collect()
        self.assertNotIn("jane", " ".join(MCPToolProblem.objects.values_list("example", flat=True)).lower())

    def test_declined_stays_declined(self):
        self.call("club_site", "error", 0, detail="Its website isn't turned on.")
        filed = problems.collect()
        AssistantSkillRequest.objects.filter(pk=filed["feature_request"]).update(status="declined")
        self.call("club_site", "error", 30, detail="Its website isn't turned on.")
        self.assertEqual(problems.collect()["filed"], 0)
        self.assertEqual(MCPToolProblem.objects.get(kind="error").status, "declined")

    def test_tool_problems_reads_the_list(self):
        self.call("edit_lot", "error", 0, detail="Broken.")
        problems.collect()
        superuser = User.objects.create_superuser(username="owner", password="x", email="o@example.com")
        request = RequestFactory().get("/mcp/admin/")
        request.user = superuser
        found = problems.tool_problems(request, {})
        self.assertTrue(found["ok"])
        self.assertEqual({row["tool"] for row in found["problems"]}, {"edit_lot"})
        self.assertIn("tool_problems", admin.ADMIN_TOOLS)

    def test_request_feature_takes_a_broken_tool(self):
        from auctions import palette_actions

        request = RequestFactory().post("/mcp/")
        request.user = self.user
        result = palette_actions.run_action(
            request, "request_feature", {"broken_tool": "update_person", "reason": "said saved, wasn't"}
        )
        self.assertTrue(result.get("ok"), result)
        row = AssistantSkillRequest.objects.get(user=self.user)
        self.assertEqual(row.skill, "Fix update_person")
        self.assertIn("broken_tool: update_person", row.params)
        # Broken again after the fix: a new report, not "already built".
        AssistantSkillRequest.objects.filter(pk=row.pk).update(status="done")
        again = palette_actions.run_action(
            request, "request_feature", {"broken_tool": "update_person", "reason": "dropped it again"}
        )
        self.assertNotIn("already", again["summary"])
        self.assertEqual(AssistantSkillRequest.objects.filter(user=self.user, status="new").count(), 1)
        superuser = User.objects.create_superuser(username="owner2", password="x", email="o2@example.com")
        reader = RequestFactory().get("/mcp/admin/")
        reader.user = superuser
        listed = problems.tool_problems(reader, {})["reported_by_agents"]
        self.assertEqual({row["tool"] for row in listed}, {"update_person"})
        self.assertNotIn("dropped", str(listed))


class UsageFitsTests(SimpleTestCase):
    def test_a_busy_week_is_shortened_rather_than_refused(self):
        found = {
            # Words, not one long run: redact takes a run of letters for a credential and shortens it.
            "recent_searches": [{"arguments": "blue shrimp " * 33} for _ in range(40)],
            "recent_conversations": [{"calls": ["find_lot(red cherry) " * 15] * 10} for _ in range(40)],
            "by_tool": [{"tool": f"t{n}"} for n in range(40)],
            "what_went_wrong": [{"detail": "no lot like that " * 9} for _ in range(30)],
        }
        # A club name in the rows is fenced on the way out, and the fit counts it.
        with patch("auctions.mcp.admin.club_names", return_value=["Tool Club"]):
            found["by_tool"] = [{"tool": f"Tool Club t{n}"} for n in range(40)]
            admin._fit_the_answer(found)
        self.assertLess(
            len(admin._admin_text(admin.private(admin.fence_club_names(found, ["Tool Club"])))),
            tools.MAX_RESULT_CHARS - admin._USAGE_HEADROOM,
        )
        self.assertIn("recent_searches", found["shortened_to_fit"])


class ShapeTests(SimpleTestCase):
    def test_a_refusal_sent_as_json_is_one_problem_however_it_was_cut(self):
        from auctions.mcp.problems import shape

        details = [
            '{"status":"error","error_code":"result_too_large","error":"That result was too big","summary":"%s'
            % ("x" * n)
            for n in (3, 40, 120)
        ]
        self.assertEqual({shape(detail) for detail in details}, {"result_too_large"})
        self.assertEqual(shape("I couldn't find “Shop 4”. Try again"), "i couldn't find …")
