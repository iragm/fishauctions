"""Regression tests for the December 2026 review of the auction pages (slice A_auctions).

Each test names the page and what was broken on it.
"""

import datetime

from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils import timezone

from auctions.models import Auction, AuctionHistory, Bid, Lot, PickupLocation

from .tests import StandardTestCase


class AuctionPagesReviewTests(StandardTestCase):
    def test_no_location_message_links_to_the_create_location_page(self):
        """The auction page's "add a pickup location" message linked to /locations/new/, which 404s."""
        auction = Auction.objects.create(
            created_by=self.user,
            title="No locations yet",
            is_online=True,
            date_start=timezone.now() + datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(reverse("auction_main", kwargs={"slug": auction.slug}))
        text = " ".join(str(m) for m in get_messages(response.wsgi_request))
        self.assertIn(reverse("create_auction_pickup_location", kwargs={"slug": auction.slug}), text)
        self.assertNotIn("'/locations/new/'", text)

    def test_signed_out_create_auction_goes_to_login_not_support(self):
        response = self.client.get(reverse("create_auction"))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("account_login"), response.url)


class LocationCSVReviewTests(StandardTestCase):
    def test_missing_location_is_a_404_not_a_500(self):
        self.client.login(username=self.user.username, password="testpassword")
        missing = (PickupLocation.objects.order_by("-pk").values_list("pk", flat=True).first() or 0) + 1000
        for name in ("location_incoming", "location_outgoing"):
            response = self.client.get(reverse(name, kwargs={"pk": missing}))
            self.assertEqual(response.status_code, 404, name)


class BulkSellReviewTests(StandardTestCase):
    def test_history_counts_the_lots_that_sold(self):
        """The history line counted the unsold-lots queryset after the sale, so it always said 0."""
        lot = Lot.objects.create(
            lot_name="Review guppies",
            auction=self.in_person_auction,
            auctiontos_seller=self.admin_in_person_tos,
            quantity=1,
        )
        Bid.objects.create(user=self.user_with_no_lots, lot_number=lot, amount=30)
        self.client.force_login(self.admin_user)
        self.client.post(
            reverse("bulk_set_lots_won", kwargs={"slug": self.in_person_auction.slug}),
            {"got_it": "on", "query": "Review guppies"},
        )
        self.assertIsNotNone(Lot.objects.get(pk=lot.pk).winning_price)
        actions = list(
            AuctionHistory.objects.filter(auction=self.in_person_auction, action__startswith="Sold ").values_list(
                "action", flat=True
            )
        )
        self.assertIn("Sold 1 lots to online high bidder", actions)


class ChatSubscriptionsReviewTests(StandardTestCase):
    def test_checkbox_sends_unsubscribed_as_the_opposite_of_ticked(self):
        """Ticked means notifications on; the page used to send unsubscribed=<ticked>."""
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(reverse("messages"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "chat_subscribe(event.target, !event.target.checked)")


class LotTableReviewTests(StandardTestCase):
    def test_seller_dash_numbering_does_not_leak_into_other_auctions_tables(self):
        """LotHTMxTable wrote the seller-dash column into the class's base_columns, so it stuck for every auction."""
        from auctions.tables import LotHTMxTable

        self.assertTrue(self.in_person_auction.use_seller_dash_lot_numbering)
        self.assertFalse(self.online_auction.use_seller_dash_lot_numbering)
        dashed = LotHTMxTable(Lot.objects.none(), auction=self.in_person_auction)
        self.assertEqual(str(dashed.columns["lot_number"].accessor), "lot_number_display")
        plain = LotHTMxTable(Lot.objects.none(), auction=self.online_auction)
        self.assertEqual(str(plain.columns["lot_number"].accessor), "lot_number_int")
        self.assertEqual(str(LotHTMxTable.base_columns["lot_number"].accessor), "lot_number_int")


class AuctionTOSAdminSlugReviewTests(StandardTestCase):
    def test_all_digit_auction_slug_gets_the_add_user_form(self):
        """api/auctiontos/<pk>/ tried the pk as a participant id first, so an auction slugged "2026" whose
        slug matched some other auction's participant got a 403 instead of its add-user form.
        """
        mine = Auction.objects.create(
            created_by=self.user_who_does_not_join,
            title="Digits",
            is_online=False,
            date_start=timezone.now() + datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        Auction.objects.filter(pk=mine.pk).update(slug=str(self.in_person_tos.pk))
        self.client.force_login(self.user_who_does_not_join)
        # Adding has its own route now (triage r7); a digit on auctiontosadmin is always a participant.
        response = self.client.get(reverse("auctiontos_create", kwargs={"slug": str(self.in_person_tos.pk)}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add new user")
        response = self.client.get(reverse("auctiontosadmin", kwargs={"pk": str(self.in_person_tos.pk)}))
        self.assertEqual(response.status_code, 403)

    def test_participant_id_still_opens_the_participant_for_its_admin(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("auctiontosadmin", kwargs={"pk": str(self.in_person_tos.pk)}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Add new user")


class TosMemoReviewTests(StandardTestCase):
    def test_non_numeric_pk_is_a_404_not_a_500(self):
        """api/auctiontos/<str:pk>/memo ran filter(pk=<text>), which raises ValueError."""
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("auctiontosmemo", kwargs={"pk": self.in_person_auction.slug}), {"memo": "x"}
        )
        self.assertEqual(response.status_code, 404)


class FilterInputReviewTests(StandardTestCase):
    def test_superscript_year_or_species_does_not_raise(self):
        """DocumentFilter tested isdigit(), which "²" passes, then int("²") raised: /library/?year=² was a 500."""
        from auctions.filters import DocumentFilter
        from auctions.models import Document

        for data in ({"year": "²"}, {"species": "²"}, {"query": "²"}):
            list(DocumentFilter(data, queryset=Document.objects.all()).qs)

    def test_non_numeric_interest_is_ignored(self):
        """The public club finder's ?interest=abc raised ValueError in the pk lookup."""
        from auctions.filters import ClubFilter
        from auctions.models import Club

        list(ClubFilter({"interest": "abc"}, queryset=Club.objects.all()).qs)
