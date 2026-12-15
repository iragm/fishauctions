"""``/ai/`` (auctions/ai_page.py): the question box, the reads-only tool loop, the daily allowance."""

import json
from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from django.urls import reverse

from auctions import ai_page, command_palette, llm
from auctions.documents import search as library_search
from auctions.llm import LLMResult, ToolCall
from auctions.models import Club, ClubMember, LLMUsage, UserData
from auctions.palette_actions import DANGER_CONFIRM, get_action
from auctions.test_palette_assist import FakeProvider
from auctions.test_support import isolated_cache
from auctions.tests import StandardTestCase


def answer(text, prompt=100, completion=20, cached=0):
    return LLMResult(
        text=text, model="fake-model", prompt_tokens=prompt, completion_tokens=completion, cached_prompt_tokens=cached
    )


def lookup(name, **arguments):
    return LLMResult(
        tool_calls=[ToolCall(id="call_1", name=name, arguments=arguments)],
        model="fake-model",
        prompt_tokens=100,
        completion_tokens=10,
    )


@isolated_cache("ai-page")
class AIPageTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.provider = FakeProvider()
        llm.set_provider_override(self.provider)
        self.addCleanup(llm.set_provider_override, None)
        UserData.objects.filter(user=self.user).update(use_llm_search=True)
        self.user.userdata.refresh_from_db()
        self.client.force_login(self.user)

    def ask(self, question, conversation="c1"):
        return self.client.post(reverse("ai_ask"), {"q": question, "conversation": conversation})

    def test_the_assistant_gives_a_superuser_no_extra_reach(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.filter(pk=self.user.pk).update(is_superuser=True, is_staff=True)
        seen = []

        def fake_call(request, name, arguments, writes=False):
            seen.append((request.user.is_superuser, request.user.is_staff))
            return {"content": [{"type": "text", "text": "ok"}], "isError": False}

        self.provider.replies = [lookup("my_context"), answer("Done.")]
        with mock.patch("auctions.mcp.tools.call_tool", fake_call):
            self.ask("who am I?")
        self.assertEqual(seen, [(False, False)])

    def test_the_page_they_came_from_is_what_this_auction_means(self):
        """Asked "mark him paid in this auction" with no page, the model went looking in the club."""
        path = reverse("auction_main", kwargs={"slug": self.online_auction.slug})
        response = self.client.get(reverse("ai"), {"q": "who has not paid in this auction?", "from": path})
        self.assertContains(response, f'name="from" value="{path}"')
        self.provider.replies = [answer("Nobody.")]
        self.client.post(
            reverse("ai_ask"), {"q": "who has not paid in this auction?", "conversation": "c1", "from": path}
        )
        facts = self.provider.calls[-1]["messages"][0]["content"]
        self.assertIn("looking_at_right_now", facts)
        self.assertIn(self.online_auction.slug, facts)
        # A title is a member's words, and the path is the visitor's to choose.
        self.assertIn(
            "\u00ab" + self.online_auction.title + "\u00bb",
            json.loads(facts.split("\n", 1)[1])["looking_at_right_now"]["auction_title"],
        )

    def test_the_tools_default_to_the_page_they_came_from(self):
        """``_call_tool`` clears the page for agents, which have none; here it has to survive."""
        from auctions import palette_actions

        path = reverse("auction_main", kwargs={"slug": self.online_auction.slug})
        seen = []
        real = palette_actions.run_action

        def spy(request, name, params):
            seen.append(dict(getattr(request, "palette_page", None) or {}))
            return real(request, name, params)

        self.provider.replies = [lookup("describe_auction"), answer("It starts soon.")]
        with mock.patch.object(palette_actions, "run_action", spy):
            self.client.post(
                reverse("ai_ask"), {"q": "when does this auction start?", "conversation": "c1", "from": path}
            )
        self.assertEqual(seen[0].get("auction"), self.online_auction.slug)

    def test_with_no_page_nothing_is_being_looked_at(self):
        self.provider.replies = [answer("Nobody.")]
        self.ask("who has not paid?")
        self.assertNotIn("looking_at_right_now", self.provider.calls[-1]["messages"][0]["content"])

    def test_only_this_sites_own_paths_are_a_page_to_come_from(self):
        for bad in (
            "https://example.com/auctions/x/",
            "//example.com/",
            "auctions/x/",
            "",
            None,
            "/" + "a" * 600,
            reverse("ai"),
        ):
            self.assertEqual(ai_page.came_from(bad), "", bad)
        self.assertEqual(ai_page.came_from("/auctions/x/?a=1#b"), "/auctions/x/")

    def test_the_palettes_ask_ai_link_carries_the_page(self):
        path = reverse("auction_main", kwargs={"slug": self.online_auction.slug})
        groups = command_palette.with_ask_ai([], "who has not paid", self.user, path)
        self.assertIn("from=", groups[-1]["items"][0]["url"])
        self.assertNotIn("from=", command_palette.with_ask_ai([], "who has not paid", self.user)[-1]["items"][0]["url"])

    def test_it_is_told_it_cannot_change_anything(self):
        self.assertIn("never", ai_page.SYSTEM_PROMPT)
        self.assertIn("cannot change anything", ai_page.SYSTEM_PROMPT)

    def test_signed_out_is_sent_to_sign_in(self):
        self.client.logout()
        self.assertEqual(self.client.get(reverse("ai")).status_code, 302)
        self.assertEqual(self.ask("hi").status_code, 302)

    def test_the_query_is_filled_in_and_not_sent(self):
        response = self.client.get(reverse("ai") + "?q=when+is+my+next+auction")
        self.assertContains(response, "when is my next auction</textarea>")
        self.assertEqual(self.provider.call_count, 0)
        self.assertFalse(LLMUsage.objects.filter(user=self.user).exists())

    def test_the_page_links_to_connecting_an_agent_and_shows_the_bar(self):
        response = self.client.get(reverse("ai"))
        self.assertContains(response, reverse("user_api_keys"))
        self.assertContains(response, 'role="progressbar"')

    def test_an_answer_is_shown_as_markdown_and_counted(self):
        self.provider.replies = [answer("Your next auction is **Saturday**.")]
        response = self.ask("when is my next auction?")
        self.assertContains(response, "<strong>Saturday</strong>")
        self.assertContains(response, 'hx-swap-oob="true"')
        row = LLMUsage.objects.get(user=self.user)
        self.assertEqual(row.tools_offered, ai_page.SURFACE)
        self.assertEqual(ai_page.tokens_used(self.user), 120)

    def test_a_reply_cannot_put_html_on_the_page(self):
        self.provider.replies = [answer('<script>alert(1)</script><img src="https://example.com/x.png">')]
        response = self.ask("hi")
        self.assertNotContains(response, "<script>")
        self.assertNotContains(response, "example.com/x.png")

    def test_a_lookup_runs_through_the_mcp_tools_and_the_result_reaches_the_model(self):
        self.provider.replies = [lookup("my_context"), answer("Done.")]
        self.assertContains(self.ask("what auction am I in?"), "Done.")
        second = self.provider.calls[1]["messages"]
        self.assertTrue(any(message.get("role") == "tool" for message in second))
        self.assertEqual(LLMUsage.objects.filter(user=self.user, tools_offered=ai_page.SURFACE).count(), 2)

    def test_no_write_is_offered(self):
        self.provider.replies = [answer("Hello.")]
        self.ask("hi")
        names = [tool["name"] for tool in self.provider.calls[0]["tools"]]
        self.assertIn("my_context", names)
        for name in names:
            action = get_action(name)
            self.assertFalse(action and action.danger == DANGER_CONFIRM, name)

    def test_the_conversation_carries_on(self):
        self.provider.replies = [answer("First."), answer("Second.")]
        self.ask("one", conversation="abc")
        self.ask("two", conversation="abc")
        # The fake keeps the list it was handed, which the answer is appended to afterwards.
        contents = [message.get("content") for message in self.provider.calls[1]["messages"]]
        self.assertEqual(contents[1:4], ["one", "First.", "two"])

    def test_a_new_conversation_starts_empty(self):
        self.provider.replies = [answer("First."), answer("Second.")]
        self.ask("one", conversation="abc")
        self.ask("two", conversation="xyz")
        self.assertEqual(self.provider.calls[1]["messages"][1]["content"], "two")

    def test_lookups_are_not_kept_for_the_next_question(self):
        """A lookup's result would be sent again with every later round, spending the allowance."""
        self.provider.replies = [lookup("my_context"), answer("First."), answer("Second.")]
        self.ask("one", conversation="abc")
        self.ask("two", conversation="abc")
        roles = [message.get("role") for message in self.provider.calls[2]["messages"]][1:4]
        self.assertEqual(roles, ["user", "assistant", "user"])

    def test_someone_cut_off_from_the_model_is_cut_off_here(self):
        UserData.objects.filter(user=self.user).update(use_llm_search=False)
        self.assertContains(self.client.get(reverse("ai")), "turned on for you here")
        self.assertContains(self.ask("hi"), "turned on for you here")
        self.assertEqual(self.provider.call_count, 0)
        groups = self.client.get(reverse("command_palette"), {"q": "pickup times"}).json()["groups"]
        self.assertNotIn("Ask AI", [group["label"] for group in groups])

    def test_one_question_at_a_time(self):
        cache.set(f"ai-page-asking:{self.user.pk}", 1)
        self.assertContains(self.ask("hi"), "Still answering")
        self.assertEqual(self.provider.call_count, 0)

    @override_settings(AI_PAGE_TOKENS_PER_DAY=150)
    def test_running_out_partway_says_so(self):
        self.provider.replies = [lookup("my_context"), answer("never")]
        self.provider.replies[0].prompt_tokens = 200
        self.assertContains(self.ask("hi"), "allowance used up")

    def test_too_many_lookups_stop(self):
        self.provider.replies = [lookup("my_context") for _ in range(ai_page.MAX_ROUNDS)]
        self.assertContains(self.ask("loop"), "more looking up than one question gets")
        self.assertEqual(self.provider.call_count, ai_page.MAX_ROUNDS)
        self.assertIsNone(cache.get(f"ai-page-asking:{self.user.pk}"))

    @override_settings(AI_PAGE_TOKENS_PER_DAY=100)
    def test_the_allowance_used_up_stops_asking(self):
        self.provider.replies = [answer("First.", prompt=100), answer("never")]
        self.ask("one")
        self.assertTrue(ai_page.usage(self.user)["over"])
        response = self.ask("two")
        self.assertContains(response, "allowance used up")
        self.assertEqual(self.provider.call_count, 1)
        self.assertContains(self.client.get(reverse("ai")), 'disabled><i class="bi bi-send">')

    def test_cached_prompt_tokens_count_at_a_tenth(self):
        self.provider.replies = [answer("Hi.", prompt=1000, completion=0, cached=1000)]
        self.ask("hi")
        self.assertEqual(ai_page.tokens_used(self.user), 100)

    def test_other_surfaces_do_not_count(self):
        LLMUsage.objects.create(user=self.user, model="m", prompt_tokens=5000, completion_tokens=0, tools_offered="")
        self.assertEqual(ai_page.tokens_used(self.user), 0)

    def test_the_palette_offers_to_ask(self):
        groups = self.client.get(reverse("command_palette"), {"q": "pickup times"}).json()["groups"]
        (group,) = [group for group in groups if group["label"] == "Ask AI"]
        self.assertEqual(group["items"][0]["url"], reverse("ai") + "?q=pickup+times")

    def test_the_offer_is_not_a_search_result(self):
        """Inside search() it would match everything, and the assist would never reach the model."""
        request = self.client.get("/").wsgi_request
        request.user = self.user
        labels = [group["label"] for group in command_palette.search(request, "pickup times")]
        self.assertNotIn("Ask AI", labels)


@isolated_cache("ai-page")
class AIPageLinkTests(StandardTestCase):
    """Asked "bap setup", it described the page, linked nothing, and wrote a tool name as an address."""

    def setUp(self):
        super().setUp()
        self.provider = FakeProvider()
        llm.set_provider_override(self.provider)
        self.addCleanup(llm.set_provider_override, None)
        UserData.objects.filter(user=self.user).update(use_llm_search=True)
        self.club = Club.objects.create(name="Linked Page Aquarium Society", active=True)
        ClubMember.objects.create(club=self.club, user=self.user, permission_admin=True)
        self.user.userdata.refresh_from_db()
        self.user.userdata.last_club_used = self.club
        self.user.userdata.save()
        self.client.force_login(self.user)
        self.settings_url = reverse("club_bap_settings", kwargs={"slug": self.club.slug})

    def ask(self, question):
        return self.client.post(reverse("ai_ask"), {"q": question, "conversation": "c1"})

    def test_the_page_a_question_names_is_a_link_above_the_answer(self):
        self.provider.replies = [answer("It's where the points rules live.")]
        self.assertContains(self.ask("bap setup"), f'href="{self.settings_url}"')

    def test_their_clubs_go_with_the_question(self):
        self.provider.replies = [answer("Hi.")]
        self.ask("bap setup")
        first = self.provider.calls[0]["messages"][0]["content"]
        self.assertIn(self.club.name, first)

    def test_an_invented_address_is_not_linked(self):
        self.provider.replies = [
            answer(
                "Club overview: https://testserver/api/describe_club?club=x and "
                "[the settings](https://testserver/api/club_bap_settings) and [elsewhere](https://evil.example/x)."
            )
        ]
        response = self.ask("hello there")
        self.assertNotContains(response, "/api/describe_club")
        self.assertNotContains(response, 'href="https://testserver/api/')
        self.assertNotContains(response, "evil.example")
        self.assertContains(response, "the settings")

    def test_a_real_page_is_linked_even_when_written_bare(self):
        self.provider.replies = [answer(f"Open http://testserver{self.settings_url} to change it.")]
        self.assertContains(self.ask("hello there"), f'href="http://testserver{self.settings_url}"')

    def test_no_kind_of_link_gets_an_outside_address_past(self):
        self.provider.replies = [
            answer(
                '[titled](https://evil.example/a "x") <https://evil.example/b> [ref][1] '
                '<a href="//evil.example/c">raw</a> [rel](//evil.example/d)\n\n[1]: https://evil.example/e'
            )
        ]
        response = self.ask("hello there")
        self.assertNotContains(response, 'href="https://evil.example')
        self.assertNotContains(response, 'href="//evil.example')

    def test_an_address_a_member_planted_in_a_lot_is_not_a_tool_link(self):
        self.assertEqual(
            ai_page.tool_links(
                {
                    "summary": "«pay at https://evil.example/pay»",
                    "url": "https://fishbase.se/x",
                    "lots": [{"image_url": "i"}],
                }
            ),
            {"https://fishbase.se/x", "i"},
        )

    def test_the_pay_page_is_not_offered_by_name(self):
        self.provider.replies = [answer("Hi.")]
        response = self.ask("renew dues")
        self.assertNotContains(response, reverse("club_membership_pay", kwargs={"slug": self.club.slug}))

    def test_an_answer_can_be_marked_not_helpful(self):
        self.provider.replies = [answer("Hi.")]
        response = self.ask("hello there")
        row = LLMUsage.objects.get(user=self.user, tools_offered=ai_page.SURFACE)
        self.assertContains(response, f'data-usage-id="{row.pk}"')
        self.client.post(reverse("command_palette_report"), {"usage_id": row.pk}, content_type="application/json")
        row.refresh_from_db()
        self.assertTrue(row.reported)


@isolated_cache("library-allowance")
class LibraryAllowanceTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    @override_settings(LIBRARY_SEARCHES_PER_DAY=1)
    def test_searches_past_the_allowance_skip_the_vector(self):
        calls = []
        original = library_search._nearest
        library_search._nearest = lambda chunks, query: calls.append(query) or []
        self.addCleanup(setattr, library_search, "_nearest", original)
        library_search.search(self.user, "betta")
        library_search.search(self.user, "betta")
        self.assertEqual(calls, ["betta"])

    def test_the_answer_under_a_search_is_not_a_second_search(self):
        self.client.force_login(self.user)
        library_search.search(self.user, "betta")
        library_search.search(self.user, "betta", counted=False)
        self.assertEqual(library_search.used_today(self.user, "searches"), 1)

    def test_a_cache_failure_never_breaks_a_search(self):
        from unittest.mock import patch

        with patch("django.core.cache.cache.add", side_effect=ConnectionError):
            self.assertEqual(library_search.used_today(self.user, "searches", add=1), 0)

    def test_counts_are_per_person(self):
        library_search.used_today(self.user, "answers", add=1)
        self.assertEqual(library_search.used_today(self.user, "answers"), 1)
        self.assertEqual(library_search.used_today(self.userB, "answers"), 0)


class AskWhereSearchFailsTests(StandardTestCase):
    """A help or lot search that finds nothing offers ``/ai/`` with the words filled in, and only then."""

    def setUp(self):
        super().setUp()
        llm.set_provider_override(FakeProvider())
        self.addCleanup(llm.set_provider_override, None)
        UserData.objects.filter(user=self.user).update(use_llm_search=True)
        self.user.userdata.refresh_from_db()
        self.client.force_login(self.user)
        self.ask_url = reverse("ai") + "?q=zorblax+quuxing"

    def test_an_empty_help_search_offers_the_ai(self):
        response = self.client.get(reverse("help"), {"q": "zorblax quuxing"})
        self.assertContains(response, self.ask_url)

    def test_a_help_search_that_finds_something_does_not(self):
        response = self.client.get(reverse("help"), {"q": "preregistration discount"})
        self.assertNotContains(response, reverse("ai") + "?q=")

    def test_an_empty_lot_search_offers_the_ai(self):
        response = self.client.get(reverse("allLots"), {"q": "zorblax quuxing"})
        self.assertContains(response, self.ask_url)

    def test_nobody_without_the_page_is_offered_it(self):
        UserData.objects.filter(user=self.user).update(use_llm_search=False)
        self.assertNotContains(self.client.get(reverse("help"), {"q": "zorblax quuxing"}), reverse("ai") + "?q=")
        self.assertNotContains(self.client.get(reverse("allLots"), {"q": "zorblax quuxing"}), reverse("ai") + "?q=")
        self.client.logout()
        self.assertNotContains(self.client.get(reverse("help"), {"q": "zorblax quuxing"}), reverse("ai") + "?q=")

    def test_a_lot_search_that_finds_something_does_not(self):
        response = self.client.get(reverse("allLots"), {"q": self.lot.lot_name, "auction": self.lot.auction.slug})
        self.assertTrue(response.context["object_list"], "the fixture's lot should be found")
        self.assertNotContains(response, reverse("ai") + "?q=")

    @override_settings(AI_PAGE_TOKENS_PER_DAY=1)
    def test_nobody_over_the_allowance_is_offered_it(self):
        LLMUsage.objects.create(
            user=self.user, prompt_tokens=50, completion_tokens=50, total_tokens=100, tools_offered=ai_page.SURFACE
        )
        self.assertEqual(ai_page.ask_url(self.user, "zorblax"), "")

    def test_ask_url_is_blank_without_words(self):
        self.assertEqual(ai_page.ask_url(self.user, "  "), "")
