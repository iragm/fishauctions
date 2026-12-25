"""Regression tests for the 2026-12-25 review of the background jobs, management commands and the admin."""

import datetime
from types import SimpleNamespace
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib import admin
from django.contrib.auth.models import User
from django.core.management import call_command
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from auctions.management.commands import endauctions
from auctions.models import Auction, Category, Lot, PageView, UserInterestCategory

from .tests import StandardTestCase


class EndauctionsQueriesTests(StandardTestCase):
    """endauctions runs every minute over every open lot on the site; a lot's auction is read with it."""

    def _queries(self):
        with CaptureQueriesContext(connection) as captured:
            call_command("endauctions")
        return len(captured)

    def test_more_open_in_person_lots_cost_no_more_queries(self):
        self._queries()  # settle anything the first run closes
        few = self._queries()
        for number in range(5):
            Lot.objects.create(
                lot_name=f"Extra lot {number}",
                auction=self.in_person_auction,
                auctiontos_seller=self.admin_in_person_tos,
                quantity=1,
            )
        self.assertEqual(self._queries(), few)


class EndauctionsSoftLimitTests(TestCase):
    """A per-lot guard must not swallow the soft time limit: the run would go on to the hard kill, which
    skips the task's ``finally`` and leaves the endauctions lock held for its full timeout."""

    def test_soft_limit_while_selling_a_lot_stops_the_run(self):
        lot = SimpleNamespace(pk=1, ended=True)
        with mock.patch.object(endauctions, "Lot") as fake_lot:
            fake_lot.objects.select_for_update.side_effect = SoftTimeLimitExceeded()
            with self.assertRaises(SoftTimeLimitExceeded):
                endauctions.declare_winners_on_lots([lot])

    def test_soft_limit_in_an_ending_soon_message_stops_the_run(self):
        later = mock.Mock()
        lots = [
            SimpleNamespace(ended=False, send_ending_very_soon_message=mock.Mock(side_effect=SoftTimeLimitExceeded())),
            SimpleNamespace(ended=False, send_ending_very_soon_message=later),
        ]
        with self.assertRaises(SoftTimeLimitExceeded):
            endauctions.declare_winners_on_lots(lots)
        later.assert_not_called()

    def test_an_ordinary_failure_still_moves_on_to_the_next_lot(self):
        later = mock.Mock()
        lots = [
            SimpleNamespace(ended=False, send_ending_very_soon_message=mock.Mock(side_effect=ValueError("boom"))),
            SimpleNamespace(ended=False, send_ending_very_soon_message=later),
        ]
        endauctions.declare_winners_on_lots(lots)
        later.assert_called_once()


class EmailUnseenChatsQueriesTests(TestCase):
    def test_accounts_with_no_subscription_cost_nothing(self):
        def queries():
            with CaptureQueriesContext(connection) as captured:
                call_command("email_unseen_chats")
            return len(captured)

        User.objects.create_user("reader0", email="reader0@example.com")
        few = queries()
        for number in range(1, 6):
            User.objects.create_user(f"reader{number}", email=f"reader{number}@example.com")
        self.assertEqual(queries(), few)


class UpdateUserInterestTests(TestCase):
    def test_page_views_that_are_not_of_a_lot_are_skipped(self):
        user = User.objects.create_user("browser", email="browser@example.com")
        category = Category.objects.create(name="Review killifish")
        lot = Lot.objects.create(
            lot_name="Review lot",
            user=user,
            quantity=1,
            reserve_price=5,
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        uncategorized = Lot.objects.create(
            lot_name="Review lot two",
            user=user,
            quantity=1,
            reserve_price=5,
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        Lot.objects.filter(pk=lot.pk).update(species_category=category)
        Lot.objects.filter(pk=uncategorized.pk).update(species_category=None)
        PageView.objects.create(user=user, url="/auctions/")
        PageView.objects.create(user=user, lot_number=uncategorized, url="/lots/2/")
        PageView.objects.create(user=user, lot_number=lot, url="/lots/1/")

        call_command("update_user_interest")

        self.assertTrue(UserInterestCategory.objects.filter(user=user, category=category).exists())


class AdminFixesTests(TestCase):
    def setUp(self):
        self.superuser = User.objects.create_superuser("review_admin", "review_admin@example.com", "pw")

    def test_auto_category_search_answers(self):
        self.client.force_login(self.superuser)
        response = self.client.get(reverse("admin:auctions_lotautocategory_changelist"), {"q": "fish"})
        self.assertEqual(response.status_code, 200)

    def test_creator_emails_skip_an_auction_whose_creator_is_gone(self):
        kept = Auction.objects.create(
            created_by=self.superuser,
            title="Kept auction",
            is_online=True,
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        orphan = Auction.objects.create(
            created_by=self.superuser,
            title="Orphan auction",
            is_online=True,
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        Auction.objects.filter(pk=orphan.pk).update(created_by=None)
        request = RequestFactory().get("/admin/")
        request.user = self.superuser
        model_admin = admin.site._registry[Auction]
        response = model_admin.export_user_emails(request, Auction.objects.filter(pk__in=[kept.pk, orphan.pk]))
        body = response.content.decode()
        self.assertIn("Kept auction", body)
        self.assertNotIn("Orphan auction", body)
