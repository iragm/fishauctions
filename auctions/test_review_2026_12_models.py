"""Regression tests for the December 2026 review of models.py and queryset_annotations.py."""

import datetime
from decimal import Decimal

from django.contrib.auth.models import AnonymousUser, User
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from auctions.models import (
    Auction,
    AuctionTOS,
    Club,
    ClubHistory,
    ClubMoney,
    Invoice,
    Lot,
    PickupLocation,
    UserBan,
)
from auctions.queryset_annotations import add_tos_info, nearby_auctions
from auctions.tests import StandardTestCase


class AddTosInfoTests(StandardTestCase):
    """The users table's "sus" search (``add_tos_info``)."""

    def test_someone_banned_by_two_people_does_not_break_the_search(self):
        # Grouped by pk, the ban subquery returned one row per ban and MariaDB refused it.
        UserBan.objects.create(user=self.admin_user, banned_user=self.userB)
        UserBan.objects.create(user=self.user, banned_user=self.userB)
        row = add_tos_info(AuctionTOS.objects.filter(pk=self.tosB.pk)).get()
        self.assertEqual(row.other_user_bans_actual, 2)

    def test_a_blank_email_is_not_somebody_elses_auctions(self):
        first = AuctionTOS.objects.create(
            name="Walk-in one", email="", auction=self.online_auction, pickup_location=self.location
        )
        AuctionTOS.objects.create(
            name="Walk-in two", email="", auction=self.in_person_auction, pickup_location=self.in_person_location
        )
        row = add_tos_info(AuctionTOS.objects.filter(pk=first.pk)).get()
        self.assertEqual(row.other_auctions, 0)


class NearbyAuctionsTests(StandardTestCase):
    def test_one_query_however_many_locations(self):
        def count():
            with CaptureQueriesContext(connection) as queries:
                nearby_auctions(40.7128, -74.0060, distance=100)
            return len(queries)

        Auction.objects.filter(pk=self.online_auction.pk).update(
            date_start=timezone.now() - datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        PickupLocation.objects.filter(pk=self.location.pk).update(latitude=40.7128, longitude=-74.0060)
        one = count()
        for n in range(3):
            PickupLocation.objects.create(
                name=f"Nearby {n}", auction=self.online_auction, latitude=40.71, longitude=-74.0
            )
        self.assertEqual(count(), one)

    def test_a_signed_out_visitor_is_shown_nearby_auctions(self):
        # AnonymousUser in the ignore lookup raised TypeError, and the caller swallowed it.
        Auction.objects.filter(pk=self.online_auction.pk).update(
            date_start=timezone.now() - datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        PickupLocation.objects.filter(pk=self.location.pk).update(latitude=40.7128, longitude=-74.0060)
        auctions, _ = nearby_auctions(40.7128, -74.0060, distance=100, user=AnonymousUser())
        self.assertIn(self.online_auction.pk, [auction.pk for auction in auctions])


class AuctionAdminsTests(StandardTestCase):
    def test_no_creator_does_not_make_walk_ins_admins(self):
        walk_in = AuctionTOS.objects.create(
            name="No account", auction=self.in_person_auction, pickup_location=self.in_person_location
        )
        Auction.objects.filter(pk=self.in_person_auction.pk).update(created_by=None)
        auction = Auction.objects.get(pk=self.in_person_auction.pk)
        admins = set(auction.auction_admins_qs.values_list("pk", flat=True))
        self.assertNotIn(walk_in.pk, admins)
        self.assertIn(self.admin_in_person_tos.pk, admins)


class CanSubmitLotsTests(StandardTestCase):
    def _auction(self, **dates):
        Auction.objects.filter(pk=self.online_auction.pk).update(**dates)
        return Auction.objects.get(pk=self.online_auction.pk)

    def test_online_without_an_end_takes_lots_until_bidding_ends(self):
        running = self._auction(
            lot_submission_start_date=timezone.now() - datetime.timedelta(days=1),
            lot_submission_end_date=None,
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        self.assertTrue(running.can_submit_lots)
        ended = self._auction(date_end=timezone.now() - datetime.timedelta(days=1))
        self.assertFalse(ended.can_submit_lots)

    def test_no_start_date_does_not_raise(self):
        auction = self._auction(
            lot_submission_start_date=None, lot_submission_end_date=timezone.now() + datetime.timedelta(days=1)
        )
        self.assertTrue(auction.can_submit_lots)


class MedianLotPriceTests(StandardTestCase):
    def test_median_of_sold_lots(self):
        auction = Auction.objects.get(pk=self.online_auction.pk)
        prices = sorted(
            auction.lots_qs.filter(winning_price__isnull=False)
            .exclude(banned=True)
            .values_list("winning_price", flat=True)
        )
        self.assertTrue(prices)
        self.assertIsNotNone(auction.median_lot_price)


class SyncClubMoneyLockTests(TestCase):
    def setUp(self):
        self.creator = User.objects.create_user("review_ledger", "review_ledger@example.com", "pw")
        self.club = Club.objects.create(name="Review Ledger Club")
        self.auction = Auction.objects.create(
            created_by=self.creator,
            title="Review ledger auction",
            is_online=True,
            date_start=timezone.now() - datetime.timedelta(days=3),
            date_end=timezone.now() - datetime.timedelta(days=2),
            club=self.club,
            winning_bid_percent_to_club=20,
            lot_entry_fee=0,
            unsold_lot_fee=0,
            invoice_rounding=False,
        )
        location = PickupLocation.objects.create(name="Here", auction=self.auction, pickup_time=timezone.now())
        self.seller = AuctionTOS.objects.create(name="Seller", auction=self.auction, pickup_location=location)
        self.buyer = AuctionTOS.objects.create(name="Buyer", auction=self.auction, pickup_location=location)
        Lot.objects.create(
            lot_name="Ledger lot",
            auction=self.auction,
            auctiontos_seller=self.seller,
            auctiontos_winner=self.buyer,
            winning_price=Decimal(40),
            active=False,
            quantity=1,
        )

    def test_the_ledger_is_read_under_the_invoice_lock_and_booked_once(self):
        invoice = Invoice.for_participant(self.buyer)
        invoice.status = "PAID"
        with CaptureQueriesContext(connection) as queries:
            invoice.save()
        self.assertTrue(any("FOR UPDATE" in query["sql"] for query in queries.captured_queries))
        # A second sync (the racing save) finds the first one's rows and books nothing more.
        self.assertEqual(Invoice.objects.get(pk=invoice.pk).sync_club_money(), [])
        sale = ClubMoney.objects.filter(invoice=invoice, category=ClubMoney.CATEGORY_AUCTION_SALE)
        self.assertEqual(sum(row.amount for row in sale), Decimal("40.00"))


class LotNullUserLookupTests(StandardTestCase):
    """Fallback lookups that ran ``user=None`` (``user IS NULL``) and matched any walk-in."""

    def setUp(self):
        super().setUp()
        AuctionTOS.objects.create(
            name="Walk-in", auction=self.online_auction, pickup_location=self.location, bidder_number="777"
        )

    def test_an_unsold_lot_has_no_winner_location(self):
        lot = Lot.objects.create(
            lot_name="Unsold lot", auction=self.online_auction, auctiontos_seller=self.online_tos, quantity=1
        )
        lot = Lot.objects.get(pk=lot.pk)
        self.assertEqual(lot.winner_location, "")

    def test_a_lot_with_no_seller_account_has_no_borrowed_location(self):
        lot = Lot.objects.create(lot_name="Orphan lot", auction=self.online_auction, quantity=1)
        lot = Lot.objects.get(pk=lot.pk)
        self.assertIsNone(lot.location_as_object)
        self.assertFalse(lot.tos_needed)


class InvoiceContactEmailTests(StandardTestCase):
    def test_an_auction_whose_creator_is_gone(self):
        invoice = Invoice.for_participant(self.tosB)
        Auction.objects.filter(pk=self.online_auction.pk).update(created_by=None, enable_online_payments=True)
        invoice = Invoice.objects.get(pk=invoice.pk)
        self.assertIsNone(invoice.contact_email)
        self.assertFalse(invoice.show_payment_button)
        self.assertFalse(invoice.show_paypal_button)
        self.assertFalse(invoice.show_square_button)


class ClubHistoryTruncationTests(TestCase):
    def test_an_overlong_action_is_cut_not_refused(self):
        club = Club.objects.create(name="Review History Club")
        row = ClubHistory.objects.create(club=club, action="x" * 900, applies_to="MEMBERS")
        self.assertEqual(len(ClubHistory.objects.get(pk=row.pk).action), 800)
