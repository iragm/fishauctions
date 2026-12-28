"""Regression tests for the December 2026 review of the site and account pages (slice F_accounts).

Each test names the page or job and what was broken in it.
"""

import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.core.management import call_command
from django.template import TemplateDoesNotExist
from django.template.loader import render_to_string
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from auctions.models import FAQ, Auction, AuctionTOS, SearchHistory
from auctions.views.site_pages import AdsTxt

from .tests import StandardTestCase

MAIL_SEND = "auctions.management.commands.auctiontos_notifications.mail.send"


class SitePagesReviewTests(StandardTestCase):
    def test_faq_questions_keep_the_order_they_were_written_in(self):
        """Within a category the FAQ had no ordering at all, so questions came back in whatever order
        the database chose."""
        later_category = FAQ.objects.create(category_text="Selling", question="How do I sell?")
        first = FAQ.objects.create(category_text="Buying", question="How do I bid?")
        second = FAQ.objects.create(category_text="Buying", question="How do I pay?")
        response = self.client.get(reverse("faq"))
        # A migration seeds the real FAQ too; only these three are this test's.
        ours = {first.pk, second.pk, later_category.pk}
        shown = [faq for faq in response.context["object_list"] if faq.pk in ours]
        self.assertEqual(shown, [first, second, later_category])
        self.assertEqual(list(response.context["object_list"].query.order_by), ["category_text", "pk"])

    def test_ads_txt_without_the_deployment_file_is_not_found(self):
        """ads.txt is a gitignored per-deployment template; without it every crawler request was a 500."""
        with patch("auctions.views.site_pages.get_template", side_effect=TemplateDoesNotExist("ads.txt")):
            response = self.client.get("/ads.txt")
        self.assertEqual(response.status_code, 404)

    def test_ads_txt_with_the_file_is_served_as_text(self):
        with patch.object(AdsTxt, "template_name", "robots.txt"):
            response = self.client.get("/ads.txt")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))

    def test_a_lot_search_longer_than_the_history_column_still_loads(self):
        """Every search is written to SearchHistory.search (600 characters); a longer ?q= was a
        DataError under STRICT_TRANS_TABLES, so /lots/ answered with a 500."""
        longest = SearchHistory._meta.get_field("search").max_length
        response = self.client.get(reverse("allLots"), {"q": "x" * (longest + 100)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(SearchHistory.objects.latest("pk").search), longest)


class MembershipFeeRowTests(StandardTestCase):
    def test_a_dues_invoice_with_no_auction_names_its_club(self):
        """The fee row read the club off the auction, so a club-only renewal invoice said
        " membership fee" with no club name."""
        invoice = SimpleNamespace(
            membership_fee_amount=Decimal(20),
            currency_symbol="$",
            club=SimpleNamespace(name="Example Aquarium Society"),
            auction=None,
        )
        html = render_to_string("auctions/partials/invoice_membership_fee_row.html", {"invoice": invoice})
        self.assertIn("Example Aquarium Society membership fee", html)


@override_settings(FIREBASE_CREDENTIALS_JSON="")
class DeletedAuctionNotificationTests(StandardTestCase):
    """auctiontos_notifications welcomed and reminded people about auctions their organizer had deleted:
    Auction.delete() is a soft delete and leaves the AuctionTOS rows behind."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        # Starts in 26 hours: inside both the welcome window and the day-before print reminder's.
        Auction.objects.filter(pk=self.in_person_auction.pk).update(
            date_start=now + datetime.timedelta(hours=26),
            date_end=now + datetime.timedelta(hours=30),
            lot_submission_start_date=now - datetime.timedelta(days=1),
        )
        # Only this row is due; the fixture's others are someone else's business.
        AuctionTOS.objects.update(confirm_email_sent=True, print_reminder_email_sent=True)
        AuctionTOS.objects.filter(pk=self.in_person_tos.pk).update(
            confirm_email_sent=False, print_reminder_email_sent=False, manually_added=False
        )

    def run_job(self):
        with patch(MAIL_SEND):
            call_command("auctiontos_notifications")
        return AuctionTOS.objects.get(pk=self.in_person_tos.pk)

    def test_a_live_auction_is_welcomed_and_reminded(self):
        tos = self.run_job()
        self.assertTrue(tos.confirm_email_sent)
        self.assertTrue(tos.print_reminder_email_sent)

    def test_a_deleted_auction_is_neither(self):
        Auction.objects.filter(pk=self.in_person_auction.pk).update(is_deleted=True)
        tos = self.run_job()
        self.assertFalse(tos.confirm_email_sent)
        self.assertFalse(tos.print_reminder_email_sent)
