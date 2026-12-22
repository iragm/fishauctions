"""The club emails (``auctions/club_emails.py``), the page that takes a club's
answer, and ``outreach_queue(lapsed=true)``."""

import datetime
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import RequestFactory, override_settings
from django.urls import reverse
from django.utils import timezone
from post_office.models import Email

from auctions import club_emails
from auctions.club_health import ClubHealth
from auctions.mcp import admin_reports
from auctions.models import (
    Auction,
    AuctionTOS,
    Club,
    ClubEmail,
    ClubHistory,
    ClubMember,
    FeatureEmail,
    PickupLocation,
    UserData,
)
from auctions.tests import StandardTestCase

SEND = "auctions.club_emails.mail.send"
DAY = datetime.timedelta(days=1)


class Helpers(StandardTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.creator = User.objects.create_user("ce_creator", "ce_creator@example.com", "pw")
        cls.helper = User.objects.create_user("ce_helper", "ce_helper@example.com", "pw")
        cls.owner = User.objects.create_superuser("ce_owner", "ce_owner@example.com", "pw")

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Cichlid society")
        # Club staff only get club emails (club_emails._send_to_club), so the fixtures are members.
        ClubMember.objects.create(club=self.club, user=self.creator, name="Ce Creator", permission_admin=True)
        ClubMember.objects.create(club=self.club, user=self.helper, name="Ce Helper", permission_edit_club=True)
        # The icon email has its own tests (IconEmailTests); here it would claim the creator first.
        ClubEmail.objects.create(club=self.club, kind="add_icon")

    def auction(self, title="Spring auction", ended_days_ago=30, posted_days_ago=None, creator=None):
        now = timezone.now()
        auction = Auction.objects.create(
            title=title,
            created_by=creator or self.creator,
            club=self.club,
            is_online=True,
            date_start=now - (ended_days_ago + 1) * DAY,
            date_end=now - ended_days_ago * DAY,
        )
        if posted_days_ago is not None:
            Auction.objects.filter(pk=auction.pk).update(date_posted=now - posted_days_ago * DAY)
        return auction

    def sent(self, send):
        return [(call.args[0], call.kwargs["template"]) for call in send.call_args_list]


@patch(SEND)
class MonthlyInviteTests(Helpers):
    def test_goes_to_the_creator_three_weeks_after_an_annual_auction(self, send):
        self.auction("Annual auction 2026", ended_days_ago=30)
        self.assertEqual(club_emails.send_club_emails(), 1)
        self.assertEqual(self.sent(send), [(self.creator.email, "club_email_monthly_invite")])
        self.assertTrue(ClubEmail.objects.filter(club=self.club, kind="monthly_invite").exists())
        self.assertTrue(FeatureEmail.objects.filter(user=self.creator, kind="monthly_invite").exists())
        send.reset_mock()
        self.assertEqual(club_emails.send_club_emails(), 0)

    def test_waits_three_weeks(self, send):
        self.auction("Annual auction", ended_days_ago=10)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_big_gross_counts_without_annual_in_the_title(self, send):
        self.auction("Fall swap", ended_days_ago=30)
        with patch.object(Auction, "gross", 3500):
            club_emails.send_club_emails()
        self.assertEqual(len(self.sent(send)), 1)

    def test_a_small_auction_without_annual_doesnt(self, send):
        self.auction("Fall swap", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_annual_is_a_whole_word(self, send):
        self.auction("Semiannualish swap", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_club_that_answered_isnt_asked(self, send):
        Club.objects.filter(pk=self.club.pk).update(auction_cadence="no_monthly")
        self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_nobody_who_opted_out(self, send):
        UserData.objects.filter(user=self.creator).update(email_me_about_new_features=False)
        self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        self.assertFalse(
            ClubEmail.objects.filter(club=self.club).exclude(kind="add_icon").exists(),
            "the club can still be asked later",
        )

    def test_someone_who_just_had_a_feature_email_waits(self, send):
        FeatureEmail.objects.create(user=self.creator, kind="dues")
        self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        FeatureEmail.objects.filter(user=self.creator).update(sent_on=timezone.now() - 8 * DAY)
        club_emails.send_club_emails()
        self.assertEqual(len(self.sent(send)), 1)

    @override_settings(CLUB_EMAILS_START="2099-01-01")
    def test_nothing_before_the_start(self, send):
        self.auction("Annual auction", ended_days_ago=30)
        self.assertEqual(club_emails.send_club_emails(), 0)

    def test_a_failed_send_frees_the_person_and_the_club(self, send):
        send.side_effect = RuntimeError("smtp down")
        self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertFalse(FeatureEmail.objects.filter(user=self.creator, kind="monthly_invite").exists())
        self.assertFalse(ClubEmail.objects.filter(club=self.club).exclude(kind="add_icon").exists())

    def test_the_buttons_carry_the_answer_and_the_source(self, send):
        auction = self.auction("Annual auction", ended_days_ago=30)
        context = club_emails.monthly_invite_context(self.club, auction, self.creator, "example.com")
        urls = [button["url"] for button in context["buttons"]]
        self.assertEqual(len(urls), 3)
        self.assertIn("?answer=monthly&src=email_monthly_invite", urls[0])
        self.assertIn("?answer=not_interested&src=email_monthly_invite", urls[2])
        self.assertNotIn("add_club_url", context)


@patch(SEND)
class ClubToolsTests(Helpers):
    def monthly_club(self):
        for n in range(3):
            latest = self.auction(f"Meeting auction {n}", ended_days_ago=40 - 30 * n // 2, posted_days_ago=80 - 30 * n)
        location = PickupLocation.objects.create(name="Hall", auction=latest)
        AuctionTOS.objects.create(auction=latest, pickup_location=location, user=self.helper, is_admin=True)
        return latest

    def test_three_auctions_in_three_months_get_the_list(self, send):
        self.monthly_club()
        club_emails.send_club_emails()
        self.assertEqual(
            sorted(self.sent(send)),
            sorted([(self.creator.email, "club_email_club_tools"), (self.helper.email, "club_email_club_tools")]),
        )
        send.reset_mock()
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_monthly_club_isnt_asked_about_monthly_auctions(self, send):
        self.monthly_club()
        self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        self.assertNotIn("club_email_monthly_invite", [template for _to, template in self.sent(send)])

    def test_a_club_that_said_no_monthly_still_gets_it_once_it_runs_three(self, send):
        Club.objects.filter(pk=self.club.pk).update(auction_cadence="no_monthly")
        self.monthly_club()
        club_emails.send_club_emails()
        self.assertIn("club_email_club_tools", [template for _to, template in self.sent(send)])

    def test_three_auctions_spread_over_a_year_dont_count(self, send):
        for n in range(3):
            self.auction(f"Meeting auction {n}", ended_days_ago=30, posted_days_ago=40 + 120 * n)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_every_feature_links_its_help_and_the_clubs_setup(self, send):
        latest = self.monthly_club()
        context = club_emails.club_tools_context(self.club, latest, self.creator, "example.com")
        self.assertEqual(len(context["features"]), len(club_emails.FEATURES))
        for feature in context["features"]:
            self.assertIn("/help/", feature["help_url"])
            self.assertIn(f"/clubs/{self.club.slug}/", feature["setup_url"])
            self.assertTrue(feature["setup_url"].endswith("src=email_club_tools"))


class TemplateTests(Helpers):
    def test_both_templates_render(self):
        auction = self.auction("Annual auction", ended_days_ago=30)
        club_emails.send_club_emails()
        email = Email.objects.filter(to=self.creator.email).latest("id")
        self.assertIn("Monthly auctions for Cichlid society", email.subject)
        self.assertIn("doesn&#x27;t have monthly auctions", email.html_message)
        self.assertNotIn("Know another club", email.message)
        self.assertNotIn("{%", email.message)
        FeatureEmail.objects.filter(user=self.creator).update(sent_on=timezone.now() - 8 * DAY)
        for n in range(3):
            self.auction(f"Meeting {n}", ended_days_ago=20, posted_days_ago=10 + 20 * n)
        club_emails.send_club_emails()
        self.assertIsNotNone(auction)
        self.assertTrue(Email.objects.filter(to=self.creator.email, subject__startswith="Club tools").exists())


class AnswerPageTests(Helpers):
    def url(self, token=None, answer="", auction=None):
        token = token or club_emails.answer_token(self.club, self.creator, auction)
        path = reverse("club_cadence_answer", kwargs={"slug": self.club.slug, "token": token})
        return f"{path}?answer={answer}" if answer else path

    def test_get_shows_the_answers_and_changes_nothing(self):
        response = self.client.get(self.url(answer="no_monthly"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "My club doesn&#x27;t have monthly auctions")
        self.club.refresh_from_db()
        self.assertEqual(self.club.auction_cadence, "")

    def test_post_stores_the_answer(self):
        response = self.client.post(self.url(), {"answer": "no_monthly"})
        self.assertContains(response, "saved")
        self.club.refresh_from_db()
        self.assertEqual(self.club.auction_cadence, "no_monthly")
        self.assertTrue(ClubHistory.objects.filter(club=self.club, user=self.creator).exists())

    def test_im_in_goes_on_to_copy_the_latest_auction(self):
        auction = self.auction("Annual auction")
        self.auction("test auction", ended_days_ago=1)
        response = self.client.post(self.url(auction=auction), {"answer": "monthly"})
        self.assertRedirects(
            response, f"{reverse('create_auction')}?copy={auction.slug}", fetch_redirect_response=False
        )
        self.club.refresh_from_db()
        self.assertEqual(self.club.auction_cadence, "monthly")

    def test_another_clubs_token_is_refused(self):
        other = Club.objects.create(name="Killifish club")
        token = club_emails.answer_token(other, self.creator)
        self.assertEqual(self.client.get(self.url(token=token)).status_code, 404)
        self.assertEqual(self.client.get(self.url(token="nonsense")).status_code, 404)

    def test_a_made_up_answer_stores_nothing(self):
        self.client.post(self.url(), {"answer": "weekly"})
        self.club.refresh_from_db()
        self.assertEqual(self.club.auction_cadence, "")


class LapsedQueueTests(Helpers):
    def run_report(self, params):
        request = RequestFactory().get("/mcp/admin/")
        request.user = self.owner
        return admin_reports.outreach_queue(request, params)

    def test_lapsed_lists_clubs_that_stopped(self):
        ClubHealth.objects.update_or_create(
            club=self.club, defaults={"stage": "slipping", "real_auctions": 4, "days_since_last_auction": 90}
        )
        never = Club.objects.create(name="Never started", contact_email="x@example.com")
        ClubHealth.objects.update_or_create(club=never, defaults={"stage": "aware"})
        lapsed = [row["club"] for row in self.run_report({"lapsed": True})["clubs"]]
        cold = [row["club"] for row in self.run_report({})["clubs"]]
        self.assertIn(self.club.pk, lapsed)
        self.assertNotIn(never.pk, lapsed)
        self.assertNotIn(self.club.pk, cold)


class AwaitingReplyTests(LapsedQueueTests):
    def test_emailed_clubs_wait_for_a_reply_until_one_is_recorded(self):
        from auctions.mcp import admin

        Club.objects.filter(pk=self.club.pk).update(date_contacted=timezone.now() - 10 * DAY)
        waiting = [row["club"] for row in self.run_report({"awaiting_reply": True})["clubs"]]
        self.assertEqual(waiting, [self.club.pk])
        request = RequestFactory().post("/mcp/admin/")
        request.user = self.owner
        admin.record_outreach(request, {"club": str(self.club.pk), "replied": True, "stall_reason": "cost"})
        self.club.refresh_from_db()
        self.assertEqual(self.club.stall_reason, "cost")
        self.assertIsNotNone(self.club.outreach_replied_on)
        self.assertEqual(self.run_report({"awaiting_reply": True})["clubs"], [])


@patch(SEND)
class ThanksTests(Helpers):
    def setUp(self):
        super().setUp()
        # Monthly auctions earn the club-tools email first; that one is tested above.
        ClubEmail.objects.create(club=self.club, kind="club_tools")

    def test_ten_auctions_get_one_thank_you(self, send):
        for n in range(club_emails.THANKS_AFTER):
            self.auction(f"Meeting {n}", ended_days_ago=10 + 30 * n, posted_days_ago=10 + 30 * n)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [(self.creator.email, "club_email_thanks")])
        send.reset_mock()
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_test_auctions_dont_count(self, send):
        for n in range(club_emails.THANKS_AFTER - 1):
            self.auction(f"Meeting {n}", ended_days_ago=10 + 30 * n, posted_days_ago=10 + 30 * n)
        self.auction("test auction", ended_days_ago=5)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_club_that_stopped_years_ago_isnt_thanked(self, send):
        for n in range(club_emails.THANKS_AFTER):
            self.auction(f"Meeting {n}", ended_days_ago=400 + 40 * n, posted_days_ago=400 + 40 * n)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_an_unfinished_auction_doesnt_count(self, send):
        for n in range(club_emails.THANKS_AFTER - 1):
            self.auction(f"Meeting {n}", ended_days_ago=10 + 30 * n, posted_days_ago=10 + 30 * n)
        self.auction("Next month", ended_days_ago=-30)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])


class ThanksTemplateTests(Helpers):
    def setUp(self):
        super().setUp()
        # Monthly auctions earn the club-tools email first; that one is tested above.
        ClubEmail.objects.create(club=self.club, kind="club_tools")

    def test_it_renders(self):
        for n in range(club_emails.THANKS_AFTER):
            self.auction(f"Meeting {n}", ended_days_ago=10 + 30 * n, posted_days_ago=10 + 30 * n)
        club_emails.send_club_emails()
        email = Email.objects.get(to=self.creator.email, subject="Thanks, Cichlid society")
        self.assertIn("Know of another club", email.message)
        self.assertNotIn("{%", email.message)


@patch(SEND)
class IconEmailTests(Helpers):
    def setUp(self):
        super().setUp()
        ClubEmail.objects.filter(club=self.club, kind="add_icon").delete()
        # Big or monthly auctions earn the other emails; these tests are about the icon alone.
        for kind in ("monthly_invite", "club_tools", "thanks"):
            ClubEmail.objects.create(club=self.club, kind=kind)

    def test_waits_until_the_second_auction_is_over(self, send):
        self.auction("Spring auction", posted_days_ago=40)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [], "one auction isn't enough")
        self.auction("Fall auction", posted_days_ago=5, ended_days_ago=-3)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [], "the second hasn't ended")
        Auction.objects.filter(title="Fall auction").update(date_end=timezone.now() - DAY)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [(self.creator.email, "club_email_add_icon")])

    def test_goes_once_to_the_latest_auctions_creator(self, send):
        self.auction("Spring auction", posted_days_ago=400)
        self.auction("Fall auction", posted_days_ago=3, creator=self.helper)
        self.assertEqual(club_emails.send_club_emails(), 1)
        self.assertEqual(self.sent(send), [(self.helper.email, "club_email_add_icon")])
        self.assertTrue(ClubEmail.objects.filter(club=self.club, kind="add_icon").exists())
        context = send.call_args.kwargs["context"]
        self.assertIn(reverse("club_edit", kwargs={"slug": self.club.slug}), context["edit_url"])
        send.reset_mock()
        FeatureEmail.objects.all().update(sent_on=timezone.now() - 30 * DAY)
        self.auction("Winter auction", posted_days_ago=2)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_club_with_an_icon_isnt_asked(self, send):
        Club.objects.filter(pk=self.club.pk).update(icon="club_icons/icon.png")
        self.auction("Winter auction", posted_days_ago=40)
        self.auction("Winter auction", posted_days_ago=40)
        self.auction("Spring auction", posted_days_ago=5)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_nobody_who_opted_out(self, send):
        UserData.objects.filter(user=self.creator).update(email_me_about_new_features=False)
        self.auction("Spring auction", posted_days_ago=5)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        self.assertFalse(ClubEmail.objects.filter(club=self.club, kind="add_icon").exists())

    def test_a_dormant_club_isnt_asked(self, send):
        self.auction("Spring auction", posted_days_ago=400)
        self.auction("Fall auction", posted_days_ago=100)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_test_auctions_dont_count(self, send):
        # A recent tryout doesn't make a dormant club active, nor an old one start the clock.
        self.auction("Spring auction", posted_days_ago=100)
        self.auction("Test auction", posted_days_ago=2)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        self.auction("Test auction", posted_days_ago=30)
        self.auction("Summer auction", posted_days_ago=0)
        Auction.objects.filter(title="Spring auction").delete()
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [], "only one real auction")

    def test_a_creator_who_cant_edit_the_club_hands_it_to_one_who_can(self, send):
        viewer = User.objects.create_user("ce_viewer", "ce_viewer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=viewer, name="Ce Viewer", permission_view=True)
        self.auction("Winter auction", posted_days_ago=40)
        self.auction("Spring auction", posted_days_ago=5, creator=viewer)
        club_emails.send_club_emails()
        self.assertEqual(
            sorted(self.sent(send)),
            sorted([(self.creator.email, "club_email_add_icon"), (self.helper.email, "club_email_add_icon")]),
        )

    def test_nobody_who_can_edit_leaves_the_club_unclaimed(self, send):
        ClubMember.objects.filter(club=self.club).update(permission_admin=False, permission_edit_club=False)
        ClubMember.objects.filter(club=self.club).update(permission_view=True)
        self.auction("Winter auction", posted_days_ago=40)
        self.auction("Spring auction", posted_days_ago=5)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        self.assertFalse(ClubEmail.objects.filter(club=self.club, kind="add_icon").exists())


class IconTemplateTests(Helpers):
    def test_it_renders(self):
        ClubEmail.objects.filter(club=self.club, kind="add_icon").delete()
        for kind in ("monthly_invite", "club_tools", "thanks"):
            ClubEmail.objects.create(club=self.club, kind=kind)
        self.auction("Winter auction", posted_days_ago=40)
        self.auction("Spring auction", posted_days_ago=5)
        club_emails.send_club_emails()
        email = Email.objects.filter(to=self.creator.email).latest("id")
        self.assertEqual(email.subject, "An icon for Cichlid society")
        self.assertIn("/edit/", email.message)
        self.assertNotIn("{%", email.message)


@patch(SEND)
@override_settings(ADMINS=[("Owner", "owner@example.com")])
class SecondAuctionTests(Helpers):
    def setUp(self):
        super().setUp()
        for kind in ("monthly_invite", "club_tools", "thanks"):
            ClubEmail.objects.create(club=self.club, kind=kind)

    def test_asks_once_about_75_days_after_the_only_auction(self, send):
        self.auction("Spring auction", ended_days_ago=80)
        self.assertEqual(club_emails.send_club_emails(), 1)
        self.assertEqual(self.sent(send), [(self.creator.email, "club_email_second_auction")])
        self.assertEqual(send.call_args.kwargs["headers"], {"Reply-To": "owner@example.com"})
        self.assertTrue(ClubEmail.objects.filter(club=self.club, kind="second_auction").exists())
        send.reset_mock()
        FeatureEmail.objects.all().update(sent_on=timezone.now() - 30 * DAY)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_too_soon_or_too_long_ago(self, send):
        auction = self.auction("Spring auction", ended_days_ago=60)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])
        Auction.objects.filter(pk=auction.pk).update(
            date_start=timezone.now() - 201 * DAY, date_end=timezone.now() - 200 * DAY
        )
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_a_second_auction_stops_it_but_a_test_one_doesnt(self, send):
        self.auction("Spring auction", ended_days_ago=80)
        self.auction("Test auction", ended_days_ago=10)
        club_emails.send_club_emails()
        self.assertEqual(len(self.sent(send)), 1)
        ClubEmail.objects.filter(kind="second_auction").delete()
        FeatureEmail.objects.all().delete()
        send.reset_mock()
        self.auction("Fall auction", ended_days_ago=-10)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_clubs_that_wont_be_back_arent_asked(self, send):
        self.auction("Annual auction", ended_days_ago=80)
        club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [], "an annual auction comes back next year")
        Auction.objects.filter(club=self.club).update(title="Spring auction")
        changes = (
            {"stall_reason": "folded"},
            {"stall_reason": "may_be_closed"},
            {"active": False},
            {"auction_cadence": "no_monthly"},
            {"auction_cadence": "not_interested"},
        )
        for change in changes:
            Club.objects.filter(pk=self.club.pk).update(stall_reason="", active=True, auction_cadence="")
            Club.objects.filter(pk=self.club.pk).update(**change)
            club_emails.send_club_emails()
            self.assertEqual(self.sent(send), [], change)
        Club.objects.filter(pk=self.club.pk).update(stall_reason="", active=True, auction_cadence="")
        club_emails.send_club_emails()
        self.assertEqual(len(self.sent(send)), 1, "the same club, with nothing stopping it, is asked")

    def test_a_big_auction_isnt_a_first_try(self, send):
        with patch.object(Auction, "gross", new=club_emails.BIG_GROSS + 1, create=True):
            self.auction("Fall swap", ended_days_ago=80)
            club_emails.send_club_emails()
        self.assertEqual(self.sent(send), [])

    def test_no_owner_address_means_no_reply_to(self, send):
        self.auction("Spring auction", ended_days_ago=80)
        with override_settings(ADMINS=[]):
            club_emails.send_club_emails()
        self.assertNotIn("headers", send.call_args.kwargs)


@override_settings(ADMINS=[("Owner", "owner@example.com")])
class SecondAuctionTemplateTests(Helpers):
    def test_it_renders(self):
        for kind in ("monthly_invite", "club_tools", "thanks"):
            ClubEmail.objects.create(club=self.club, kind=kind)
        self.auction("Bob's Fish & Frags", ended_days_ago=80)
        club_emails.send_club_emails()
        email = Email.objects.filter(to=self.creator.email).latest("id")
        self.assertEqual(email.subject, "How did Cichlid society's auction go?")
        self.assertIn("Bob's Fish & Frags", email.message)
        self.assertIn("get in the way", email.message)
        self.assertEqual(email.headers, {"Reply-To": "owner@example.com"})
        self.assertNotIn("{%", email.message)
