"""Regression tests for the December 2026 triage, slices C (money) and J (background jobs)."""

import datetime
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import requests
from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth.models import User
from django.core.management import call_command
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from auctions import account_deletion, tasks
from auctions.models import (
    AppleDeviceRegistration,
    Auction,
    AuctionHistory,
    AuctionTOS,
    Club,
    ClubMember,
    DonationEmail,
    DonationVendor,
    Invoice,
    Lot,
    UserData,
)
from auctions.tests import StandardTestCase
from auctions.views import QuickCheckoutHTMX

TEMPLATES = Path(settings.BASE_DIR) / "auctions" / "templates"

PAYPAL_SETTINGS = {
    "PAYPAL_WEBHOOK_ID": "WH-TESTID",
    "PAYPAL_API_BASE": "https://api-m.sandbox.paypal.com",
    "PAYPAL_CLIENT_ID": "site-client-id",
    "PAYPAL_SECRET": "site-secret",
    "PAYPAL_PLATFORM_FEE": Decimal(0),
}
PAYPAL_HEADERS = {
    "HTTP_PAYPAL_TRANSMISSION_ID": "trans-id-123",
    "HTTP_PAYPAL_TRANSMISSION_TIME": "2024-01-01T00:00:00Z",
    "HTTP_PAYPAL_CERT_URL": "https://api.paypal.com/v1/notifications/certs/cert123",
    "HTTP_PAYPAL_AUTH_ALGO": "SHA256withRSA",
    "HTTP_PAYPAL_TRANSMISSION_SIG": "sig-abc123",
}
FAKE_WALLET_SETTINGS = {
    "APPLE_WALLET_CERT_FILE": "cert.p12",
    "APPLE_WALLET_CERT_PASSWORD": "",
    "APPLE_WALLET_WWDR_FILE": "wwdr.pem",
    "APPLE_WALLET_PASS_TYPE_IDENTIFIER": "pass.com.example.membership",
    "APPLE_WALLET_TEAM_IDENTIFIER": "ABCDE12345",
}


def _ok(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    response.headers = {}
    return response


# -- Slice C --------------------------------------------------------------------------------------


class QuickCheckoutReusesPaymentLinksTests(StandardTestCase):
    def test_a_second_search_for_the_same_invoice_makes_no_new_order_or_link(self):
        """r10: each search keystroke re-rendered the partial and made a new PayPal order and Square link."""
        self.in_person_tos.bidder_number = "RE1"
        self.in_person_tos.save()
        Invoice.objects.get_or_create(auctiontos_user=self.in_person_tos)
        self.client.force_login(self.admin_user)
        url = reverse("auction_quick_checkout_htmx", kwargs={"slug": self.in_person_auction.slug, "filter": "RE1"})
        with (
            patch.object(Invoice, "show_paypal_button", new_callable=PropertyMock, return_value=True),
            patch.object(Invoice, "show_square_button", new_callable=PropertyMock, return_value=True),
            patch.object(Invoice, "reason_for_payment_not_available", new_callable=PropertyMock, return_value=""),
            patch.object(QuickCheckoutHTMX, "create_order", return_value="https://paypal.example/approve") as order,
            patch.object(
                QuickCheckoutHTMX, "create_payment_link", return_value=("https://squareup.com/pay/x", None)
            ) as link,
        ):
            first = self.client.get(url)
            second = self.client.get(url)
        order.assert_called_once()
        link.assert_called_once()
        self.assertContains(second, "https://squareup.com/pay/x")
        self.assertEqual(first.status_code, 200)

    def test_a_new_payee_gets_a_new_link(self):
        """Adversarial review: reconnecting another PayPal account mustn't reuse a link paying the old one."""
        invoice = self.invoice
        with patch.object(QuickCheckoutHTMX, "paypal_merchant_for", return_value="OLD"):
            old = QuickCheckoutHTMX._checkout_link_cache_key("paypal", invoice)
        with patch.object(QuickCheckoutHTMX, "paypal_merchant_for", return_value="NEW"):
            new = QuickCheckoutHTMX._checkout_link_cache_key("paypal", invoice)
        self.assertNotEqual(old, new)

    def test_the_page_has_no_github_feedback_link(self):
        """r101: a dead end for organizers with no GitHub account."""
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("auction_quick_checkout", kwargs={"slug": self.in_person_auction.slug}))
        self.assertNotContains(response, "issues/292")


@override_settings(**PAYPAL_SETTINGS)
class PayPalWebhookTimeoutTests(StandardTestCase):
    def test_a_timeout_verifying_the_signature_is_a_503_not_a_500(self):
        """r31: PayPal retries a non-2xx delivery, so an unreachable verify endpoint loses nothing."""
        event = {"id": "WH-1", "event_type": "PAYMENT.CAPTURE.COMPLETED", "resource": {}}
        with patch("requests.post", side_effect=[_ok({"access_token": "t"}), requests.Timeout("slow")]):
            response = self.client.post(
                reverse("paypal-webhook"), data=json.dumps(event), content_type="application/json", **PAYPAL_HEADERS
            )
        self.assertEqual(response.status_code, 503)


@override_settings(**FAKE_WALLET_SETTINGS)
class PassKitRegistrationValidationTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        from auctions.apple_wallet import ensure_apple_pass_auth_token

        club = Club.objects.create(name="PassKit Triage Club")
        self.member = ClubMember.objects.create(club=club, name="Pass Holder")
        self.token = ensure_apple_pass_auth_token(self.member)

    def _register(self, push_token, device="device1"):
        url = reverse(
            "passkit_registration",
            kwargs={
                "device_library_id": device,
                "pass_type_id": FAKE_WALLET_SETTINGS["APPLE_WALLET_PASS_TYPE_IDENTIFIER"],
                "serial_number": f"member-{self.member.pk}",
            },
        )
        return self.client.post(
            url,
            data=json.dumps({"pushToken": push_token}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"ApplePass {self.token}",
        )

    def test_a_hex_token_registers(self):
        self.assertEqual(self._register("ab" * 32).status_code, 201)

    def test_a_long_or_non_hex_token_is_a_400(self):
        """r32: a token past 255 characters was a DataError 500, and it goes raw into the APNs URL."""
        self.assertEqual(self._register("a" * 300).status_code, 400)
        self.assertEqual(self._register("../../3/device").status_code, 400)
        self.assertFalse(AppleDeviceRegistration.objects.exists())

    def test_a_long_device_id_is_a_400(self):
        self.assertEqual(self._register("ab" * 32, device="d" * 300).status_code, 400)
        self.assertFalse(AppleDeviceRegistration.objects.exists())


class InvoiceTotalsRedrawTests(StandardTestCase):
    def test_the_htmx_totals_redraw_does_not_recalculate_again(self):
        """r63: InvoiceAdjustmentSave has just recalculated; the redraw it triggers did it a second time."""
        self.client.force_login(self.admin_user)
        url = reverse("invoice_by_pk", kwargs={"pk": self.invoiceB.pk})
        with patch.object(Invoice, "recalculate") as recalculate:
            self.assertEqual(self.client.get(url, HTTP_HX_REQUEST="true").status_code, 200)
            recalculate.assert_not_called()
            self.client.get(url)
            recalculate.assert_called_once()


class DonationVendorPanelTests(StandardTestCase):
    def test_the_panel_does_not_load_email_bodies(self):
        """r64: the panel lists date, subject and summary; each body can be 20,000 characters."""
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        club = Club.objects.create(name="Panel Club", enable_donation_tracking=True)
        admin = User.objects.create_user(username="panel_admin", password="pw")
        ClubMember.objects.create(club=club, user=admin, permission_admin=True)
        vendor = DonationVendor.objects.create(club=club, name="Vendor")
        DonationEmail.objects.create(
            vendor=vendor, direction=DonationEmail.DIRECTION_INCOMING, subject="Hello there", body="x" * 5000
        )
        self.client.force_login(admin)
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(reverse("club_donation_vendor", kwargs={"pk": vendor.pk}))
        self.assertContains(response, "Hello there")
        email_queries = [q["sql"] for q in queries.captured_queries if "donationemail" in q["sql"].lower()]
        self.assertTrue(email_queries)
        for sql in email_queries:
            self.assertNotIn("`body`", sql)
            self.assertNotIn('"body"', sql)


class ChartLibraryLoadedOnceTests(StandardTestCase):
    def test_the_online_auctions_guide_loads_chart_js_once(self):
        """r65: each of its three chart partials loaded the library again."""
        for name in ("lot_timing_chart", "categories_chart", "bid_amounts_chart"):
            self.assertNotIn("Chart.min.js", (TEMPLATES / "help" / "partials" / f"{name}.html").read_text())
        guide = (TEMPLATES / "help" / "guides" / "online-auctions.html").read_text()
        self.assertEqual(guide.count("Chart.min.js"), 1)


class ScanningGuideButtonNamesTests(StandardTestCase):
    def test_checkout_is_called_scan(self):
        """r100: Checkout's camera button is "Scan", not "Activate camera"."""
        guide = (TEMPLATES / "help" / "guides" / "scanning.html").read_text()
        checkout_line = next(line for line in guide.splitlines() if "auction_quick_checkout" in line)
        self.assertIn('{% ui "Scan" %}', checkout_line)


# -- Slice J --------------------------------------------------------------------------------------


class InvoiceEmailToABadAddressTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.user.userdata.is_trusted = True
        self.user.userdata.save()
        Auction.objects.filter(pk=self.online_auction.pk).update(email_users_when_invoices_ready=True)
        AuctionTOS.objects.filter(pk=self.tosC.pk).update(email="not an address")
        self.invoice = Invoice.objects.create(
            auctiontos_user=self.tosC, auction=self.online_auction, status="UNPAID", email_sent=False
        )

    @patch("auctions.tasks.mail.send")
    def test_a_malformed_address_is_noted_in_the_history_and_not_retried(self, send):
        """r8: post_office refused the send, the task failed, and nothing said so."""
        tasks.send_invoice_notification(self.invoice.pk)
        send.assert_not_called()
        self.invoice.refresh_from_db()
        self.assertTrue(self.invoice.email_sent)
        self.tosC.refresh_from_db()
        self.assertEqual(self.tosC.email_address_status, "BAD")
        self.assertTrue(
            AuctionHistory.objects.filter(
                auction=self.online_auction, applies_to="INVOICES", action__startswith="Invoice email not sent"
            ).exists()
        )

    def test_a_bounce_is_noted_in_the_auctions_history(self):
        """r8: a mistyped but well-formed address sends, bounces, and is flagged; the history now says so."""
        from auctions.signals import bounce_handler

        AuctionTOS.objects.filter(pk=self.tosC.pk).update(email="typo@example.com")
        bounce = {"bounceType": "Permanent", "bouncedRecipients": [{"emailAddress": "typo@example.com"}]}
        for _ in range(2):
            bounce_handler(
                sender=None, mail_obj={"destination": ["typo@example.com"]}, bounce_obj=bounce, raw_message=None
            )
        rows = AuctionHistory.objects.filter(auction=self.online_auction, action__contains="bounced")
        # Once: the second bounce finds the address already marked.
        self.assertEqual(rows.count(), 1)
        self.tosC.refresh_from_db()
        self.assertEqual(self.tosC.email_address_status, "BAD")


class EndauctionsSkipsUnsoldInPersonLotsTests(StandardTestCase):
    def test_unsold_in_person_lots_are_not_loaded(self):
        """r13: they never end here and get no ending-soon message, but every tick loaded them all."""
        sold_in_person = Lot.objects.create(
            lot_name="sold in person",
            auction=self.in_person_auction,
            auctiontos_seller=self.admin_in_person_tos,
            auctiontos_winner=self.in_person_tos,
            winning_price=5,
            quantity=1,
        )
        Lot.objects.filter(pk__in=[sold_in_person.pk, self.in_person_lot.pk]).update(active=True)
        seen = []
        with patch(
            "auctions.management.commands.endauctions.declare_winners_on_lots",
            side_effect=lambda lots: seen.extend(lot.pk for lot in lots),
        ):
            call_command("endauctions")
        self.assertNotIn(self.in_person_lot.pk, seen)
        self.assertIn(sold_in_person.pk, seen)


class PurgeBotUsersTests(StandardTestCase):
    def test_a_bot_goes_through_the_normal_account_deletion(self):
        """r44: a bare delete skipped the clubs' mailing lists and the rest of what delete_account scrubs."""
        bot = User.objects.create_user(username="bot_like", password="pw", email="bot@example.com")
        joined = timezone.now() - datetime.timedelta(days=30)
        User.objects.filter(pk=bot.pk).update(date_joined=joined)
        UserData.objects.filter(user=bot).update(last_activity=joined)
        EmailAddress.objects.create(user=bot, email=bot.email, verified=False, primary=True)
        with patch(
            "auctions.management.commands.purge_bot_users.delete_account",
            wraps=account_deletion.delete_account,
        ) as delete_account:
            call_command("purge_bot_users")
        delete_account.assert_called_once()
        self.assertFalse(User.objects.filter(pk=bot.pk).exists())


class DiscordWindowPassedTests(StandardTestCase):
    def test_an_ended_promoted_auction_is_marked_and_not_posted(self):
        """r81: its second post never went out, so it was reread every four minutes, forever."""
        from auctions.management.commands import auction_emails

        club = Club.objects.create(name="Discord club", discord_server_id="guild", auction_channel_id="chan")
        Auction.objects.filter(pk=self.online_auction.pk).update(
            club=club, promote_this_auction=True, first_discord_sent=False, second_discord_sent=False
        )
        with patch.object(auction_emails, "_send_discord_channel_message", return_value=True) as send:
            auction_emails.Command()._send_discord_notifications(timezone.now(), "x.test")
        send.assert_not_called()
        self.online_auction.refresh_from_db()
        self.assertTrue(self.online_auction.first_discord_sent)
        self.assertTrue(self.online_auction.second_discord_sent)


class DiscordRoleSyncChunksTests(StandardTestCase):
    def test_a_big_club_is_split_into_small_tasks(self):
        """r82: one task over every member stopped at the time limit partway through a big club."""
        club = Club.objects.create(name="Big Discord club", discord_server_id="guild")
        for n in range(25):
            ClubMember.objects.create(club=club, name=f"Member {n}", discord_id=str(1000 + n))
        with patch.object(tasks.sync_discord_member_roles_chunk, "delay") as delay:
            tasks.sync_discord_member_roles_for_club(club.pk)
        self.assertEqual(delay.call_count, 3)
        sent = [pk for call in delay.call_args_list for pk in call.args[1]]
        self.assertEqual(len(sent), 25)
        self.assertTrue(all(len(call.args[1]) <= tasks.DISCORD_ROLE_SYNC_CHUNK for call in delay.call_args_list))


class BapRecalculationChainRemovedTests(StandardTestCase):
    def test_nothing_bootstraps_a_chain_nothing_arms(self):
        """r83: Club.next_bap_recalculation is set by no code, so the chain behind it never ran."""
        import fishauctions.celery as celery_module

        self.assertFalse(hasattr(tasks, "bootstrap_bap_recalculation_tasks"))
        self.assertFalse(hasattr(tasks, "schedule_bap_recalculation"))
        self.assertFalse(hasattr(celery_module, "start_bap_recalculation_tasks"))


class HealthCheckSkipsQuietStretchesTests(StandardTestCase):
    def test_restarts_do_not_read_a_day_of_page_views(self):
        """r84: the half-hourly check wanted only start times, but streamed 24 h of page views too."""
        from auctions import agent_checks, uptime

        with patch.object(uptime, "longest_quiet") as quiet:
            agent_checks._restarts()
        quiet.assert_not_called()
        self.assertIn("longest_without_page_views_24h", uptime.uptime())


class CurrencyAndFooterTests(StandardTestCase):
    def test_yuan_keeps_two_decimals(self):
        """r124: only the yen has no minor unit."""
        from auctions.templatetags.currency_filters import format_price

        self.assertEqual(format_price(12.5, "CNY"), "¥12.50")
        self.assertEqual(format_price(1500.75, "JPY"), "¥1500")

    def test_the_plain_text_footer_prints_an_ampersand(self):
        """r125: the text part of every email printed &amp; for a brand with an &."""
        text = render_to_string("email/footer.txt", {"site_name": "Fish & Friends", "mailing_address": "O'Hare"})
        self.assertIn("Fish & Friends", text)
        self.assertIn("O'Hare", text)
        self.assertNotIn("&amp;", text)
