"""Fixes from the December 2026 review of every email: nothing sent twice, nothing at the wrong moment, and
the wording changes that need code (the push fallback, the banned-account link, the membership order)."""

import datetime
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from post_office import mail as post_office_mail
from post_office.models import Email, EmailTemplate

from auctions import feature_emails, next_auction, notifications, tasks
from auctions.management.commands import auction_emails
from auctions.models import (
    Auction,
    AuctionCampaign,
    AuctionTOS,
    Club,
    ClubMember,
    FeatureEmail,
    MobileDevice,
    PayPalSeller,
    UserBan,
)
from auctions.tests import StandardTestCase

FAKE_FIREBASE = '{"type": "service_account", "project_id": "x"}'
DAY = datetime.timedelta(days=1)


class MembershipReminderTests(TestCase):
    """Paying a few weeks before a fixed expiry no longer gets "30 days" and "tomorrow" the same night."""

    def setUp(self):
        self.club = Club.objects.create(
            mailing_address="PO Box 1, Springfield IL 62701",
            name="Reminder Club",
            membership_system="rolling",
            membership_annual_fee=Decimal("25.00"),
            send_membership_expiration_reminders=True,
            send_membership_expiration_reminders_30_days=True,
        )
        payer = User.objects.create_user("rf_payer", "rf_payer@example.com", "pw")
        PayPalSeller.objects.create(user=payer, club=self.club, paypal_merchant_id="merchant_rf")

    def member(self, days_left):
        return ClubMember.objects.create(
            club=self.club,
            name="Reminder Member",
            email="rf_member@example.com",
            membership_expiration_date=timezone.localdate() + datetime.timedelta(days=days_left),
            membership_last_paid=timezone.localdate(),
        )

    def test_too_late_for_thirty_days_sends_only_the_last_reminder(self):
        member = self.member(31)
        self.assertIsNone(member.membership_expiration_reminder_30_days_due)
        self.assertIsNotNone(member.membership_expiration_reminder_due)

    def test_six_weeks_out_gets_thirty_days_on_its_real_date(self):
        member = self.member(45)
        due = member.membership_expiration_reminder_30_days_due
        self.assertEqual(
            timezone.localtime(due).date(), member.membership_expiration_date - datetime.timedelta(days=30)
        )

    def test_a_year_out_gets_both(self):
        member = self.member(365)
        self.assertIsNotNone(member.membership_expiration_reminder_30_days_due)
        self.assertLess(member.membership_expiration_reminder_30_days_due, member.membership_expiration_reminder_due)

    @patch("auctions.tasks.mail.send")
    def test_the_expiry_line_comes_before_the_clubs_opening(self, send):
        member = self.member(30)
        tasks.send_club_member_email(member, "Expiring", "Your membership expires in 30 days.", "expiring_soon")
        body = send.call_args.kwargs["message"]
        html = send.call_args.kwargs["html_message"]
        for text in (body, html):
            self.assertLess(text.index("Your membership expires in 30 days."), text.index("You can pay at this link"))


class AuctionEmailClaimTests(StandardTestCase):
    def test_only_the_run_that_sets_the_flag_sends(self):
        Auction.objects.filter(pk=self.online_auction.pk).update(welcome_email_sent=False)
        first = Auction.objects.get(pk=self.online_auction.pk)
        second = Auction.objects.get(pk=self.online_auction.pk)
        self.assertTrue(auction_emails._claim(first, "welcome_email_sent"))
        self.assertFalse(auction_emails._claim(second, "welcome_email_sent"))
        self.assertTrue(Auction.objects.get(pk=self.online_auction.pk).welcome_email_sent)

    def test_a_failed_send_gives_the_claim_back(self):
        Auction.objects.filter(pk=self.online_auction.pk).update(welcome_email_sent=False)
        auction = Auction.objects.get(pk=self.online_auction.pk)
        self.assertTrue(auction_emails._claim(auction, "welcome_email_sent"))
        with patch.object(auction_emails, "notify_user", side_effect=RuntimeError("smtp down")):
            with self.assertRaises(RuntimeError):
                auction_emails._send_claimed(auction, "welcome_email_sent", category="auction_admin")
        self.assertFalse(Auction.objects.get(pk=auction.pk).welcome_email_sent)


class JoinReminderKeyTests(StandardTestCase):
    def test_a_page_view_claims_its_reminder_row_by_key(self):
        self.client.force_login(self.user_with_no_lots)
        for _ in range(2):
            self.client.post(
                reverse("pageview"),
                {"first_view": "true", "url": "/lots/", "auction": self.online_auction.pk},
                HTTP_USER_AGENT="Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/145.0.0.0 Safari/537.36",
            )
        rows = AuctionCampaign.objects.filter(auction=self.online_auction, user=self.user_with_no_lots)
        self.assertEqual(
            list(rows.values_list("promo_key", flat=True)),
            [AuctionCampaign.view_key_for(self.online_auction, self.user_with_no_lots)],
        )


class NextAuctionSpacingTests(StandardTestCase):
    def test_another_email_this_week_holds_it_back(self):
        FeatureEmail.objects.create(user=self.online_auction.created_by, kind="club_tools")
        self.assertTrue(next_auction._told_lately(self.online_auction, timezone.now()))
        FeatureEmail.objects.filter(user=self.online_auction.created_by).update(sent_on=timezone.now() - 8 * DAY)
        self.assertFalse(next_auction._told_lately(self.online_auction, timezone.now()))


class CoveredByTests(TestCase):
    def test_club_tools_covers_the_single_feature_emails(self):
        user = User.objects.create_user("rf_covered", "rf_covered@example.com", "pw")
        self.assertFalse(feature_emails.already_said(user, "dues"))
        FeatureEmail.objects.create(user=user, kind="club_tools")
        for key in ("dues", "discord_calendar", "website_embed", "breeder_awards"):
            self.assertTrue(feature_emails.already_said(user, key), key)
        self.assertFalse(feature_emails.already_said(user, "card_checkout"))

    def test_no_iphone_or_palette_email(self):
        self.assertNotIn("iphone_app", feature_emails.BY_KEY)
        self.assertNotIn("palette", feature_emails.BY_KEY)

    def test_both_library_emails_say_the_same_thing(self):
        from auctions import speaker_library_emails

        for kind in (feature_emails.BY_KEY["library"], speaker_library_emails.LIBRARY):
            self.assertEqual(kind.sentence, feature_emails.LIBRARY_SENTENCE)
            self.assertEqual(kind.second_path, "/ai/")


class FeatureEmailTemplateTests(TestCase):
    def test_second_button_and_fine_print_render(self):
        user = User.objects.create_user("rf_reader", "rf_reader@example.com", "pw")
        with patch("auctions.feature_emails.mail.send") as send:
            feature_emails._send(user, feature_emails.BY_KEY["who_runs_your_auction"], "/help/")
        context = send.call_args.kwargs["context"]
        self.assertIn("You're getting this because", context["fine_print"])
        template = EmailTemplate.objects.get(name="feature_email", language="")
        from django.template import Context, Template

        html = Template(template.html_content).render(
            Context({**context, "second_button": "Second", "second_url": "https://x/ai/"})
        )
        self.assertIn("Second", html)
        self.assertIn("getting this because", html)
        self.assertIn("<br><br>Forward this", html)


@override_settings(FIREBASE_CREDENTIALS_JSON=FAKE_FIREBASE)
class PushFallbackTests(TestCase):
    """A push that reaches no phone arrives as the regular email; one that does, sends no email."""

    def setUp(self):
        self.user = User.objects.create_user("rf_push", "rf_push@example.com", "pw")
        self.user.userdata.push_notifications_instead_of_email = True
        self.user.userdata.save()
        MobileDevice.objects.create(
            user=self.user, device_uuid="00000000-0000-0000-0000-00000000f00d", fcm_token="t", push_enabled=True
        )

    def notify(self):
        with patch("auctions.tasks.send_push_to_user.delay") as delay, self.captureOnCommitCallbacks(execute=True):
            pushed = notifications.notify_user(
                self.user,
                category="auction_confirm",
                title="Your invoice is ready",
                body="b",
                url="https://x/y",
                send_email=lambda: post_office_mail.send(
                    self.user.email, subject="Your invoice is ready", message="the regular email"
                ),
            )
        self.assertTrue(pushed)
        return delay.call_args.kwargs["held_email_ids"]

    def test_the_regular_email_is_held_while_the_push_goes(self):
        held = self.notify()
        email = Email.objects.get(pk__in=held)
        self.assertEqual(email.message, "the regular email")
        self.assertGreater(email.scheduled_time, timezone.now() + datetime.timedelta(minutes=50))

    def test_a_delivered_push_drops_the_email(self):
        held = self.notify()
        with patch("auctions.notifications.send_fcm_message", return_value=notifications.SEND_OK):
            tasks.send_push_to_user(
                self.user.pk, title="t", body="b", url="u", category="auction_confirm", held_email_ids=held
            )
        self.assertFalse(Email.objects.filter(pk__in=held).exists())

    def test_an_undelivered_push_sends_the_regular_email_now(self):
        held = self.notify()
        with (
            patch("auctions.notifications.send_fcm_message", return_value=notifications.SEND_INVALID_TOKEN),
            patch("auctions.tasks.mail.send") as plain,
            patch("post_office.tasks.send_queued_mail.delay") as deliver,
            self.captureOnCommitCallbacks(execute=True),
        ):
            tasks.send_push_to_user(
                self.user.pk, title="t", body="b", url="u", category="auction_confirm", held_email_ids=held
            )
        plain.assert_not_called()
        deliver.assert_called_once()
        self.assertLessEqual(Email.objects.get(pk__in=held).scheduled_time, timezone.now())

    def test_a_push_that_comes_after_its_email_went_is_not_sent(self):
        held = self.notify()
        Email.objects.filter(pk__in=held).update(status=0)  # post_office STATUS.sent
        with patch("auctions.notifications.send_fcm_message") as fcm:
            sent = tasks.send_push_to_user(
                self.user.pk, title="t", body="b", url="u", category="auction_confirm", held_email_ids=held
            )
        self.assertEqual(sent, 0)
        fcm.assert_not_called()

    def test_an_email_that_cant_be_written_doesnt_stop_the_push(self):
        def broken():
            message = "bad address"
            raise ValueError(message)

        with patch("auctions.tasks.send_push_to_user.delay") as delay, self.captureOnCommitCallbacks(execute=True):
            pushed = notifications.notify_user(
                self.user, category="auction_confirm", title="t", body="b", url="u", send_email=broken
            )
        self.assertTrue(pushed)
        self.assertIsNone(delay.call_args.kwargs["held_email_ids"])


class BannedUserEmailTests(StandardTestCase):
    def test_the_banned_account_is_a_link_not_markup(self):
        banned = User.objects.create_user("rf_banned", "rf_banned@example.com", "pw")
        UserBan.objects.create(user=self.online_auction.created_by, banned_user=banned)
        banned.userdata.last_ip_address = "10.0.0.9"
        banned.userdata.save()
        self.user_with_no_lots.userdata.last_ip_address = "10.0.0.9"
        self.user_with_no_lots.userdata.save()
        tos = AuctionTOS.objects.create(
            user=self.user_with_no_lots, auction=self.online_auction, pickup_location=self.location
        )
        self.assertEqual(tos.trying_to_avoid_ban, banned)
        post_office_mail.send(
            "admin@example.com",
            template="user_joined_auction_despite_ban",
            context={"domain": "example.com", "tos": tos},
        )
        email = Email.objects.latest("id")
        self.assertIn(
            f'<a href="https://example.com/users/{banned.username}/">{banned.username}</a>', email.html_message
        )
        self.assertNotIn("&lt;a", email.html_message)
        self.assertNotIn("<a", email.message)
