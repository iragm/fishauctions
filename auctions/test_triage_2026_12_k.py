"""Regression tests for slice K of the 2026-12-25 fix list (models.py and its two helper modules)."""

import datetime
from decimal import Decimal
from unittest.mock import MagicMock, PropertyMock, patch

from django.contrib.auth.models import User
from django.db.models import Sum
from django.test import RequestFactory
from django.utils import timezone

from auctions.models import (
    Auction,
    AuctionCampaign,
    AuctionDropdown,
    AuctionTOS,
    BapAward,
    ChatSubscription,
    ChunkedJobState,
    Club,
    ClubMember,
    ClubMoney,
    DonationUnsubscribe,
    DonationVendor,
    Invoice,
    Lot,
    PageView,
    PayPalSeller,
    PickupLocation,
    Species,
    SpeciesSearchCache,
    SquareSeller,
    UserData,
)
from auctions.queryset_annotations import add_tos_info
from auctions.tests import StandardTestCase


class MergeKeepsClubPaymentLinkTests(StandardTestCase):
    """r3: merging two accounts that both have PayPal must not turn off the club's online payments."""

    def test_the_club_link_moves_to_the_kept_record(self):
        club = Club.objects.create(name="Merge pay club")
        auction = Auction.objects.create(
            created_by=self.admin_user,
            title="Club pay auction",
            club=club,
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=2),
            enable_online_payments=True,
        )
        PayPalSeller.objects.create(user=self.userB, club=club, payer_email="source@example.com")
        PayPalSeller.objects.create(user=self.user_with_no_lots, payer_email="target@example.com")
        source, _ = UserData.objects.get_or_create(user=self.userB)
        source.merge_into(self.user_with_no_lots)
        kept = PayPalSeller.objects.get(user=self.user_with_no_lots)
        self.assertEqual(kept.club_id, club.pk)
        self.assertFalse(PayPalSeller.objects.filter(user=self.userB).exists())
        auction.refresh_from_db()
        self.assertTrue(auction.enable_online_payments)


class DropdownRenameTests(StandardTestCase):
    """r26: renaming a custom dropdown option renames it on the lots that picked it."""

    def test_lots_follow_the_rename(self):
        option = AuctionDropdown.objects.create(auction=self.online_auction, value="Red")
        Lot.objects.filter(pk=self.lot.pk).update(custom_dropdown="Red", label_printed=True, winning_price=None)
        sold = Lot.objects.filter(pk=self.lotC.pk)
        sold.update(custom_dropdown="Red", label_printed=True, winning_price=10)
        Lot.objects.filter(pk=self.lotB.pk).update(custom_dropdown="Blue")
        option.value = "Crimson"
        option.save()
        self.lot.refresh_from_db()
        self.lotB.refresh_from_db()
        self.assertEqual(self.lot.custom_dropdown, "Crimson")
        self.assertTrue(self.lot.label_needs_reprinting)
        self.assertEqual(self.lotB.custom_dropdown, "Blue")
        sold = Lot.objects.get(pk=self.lotC.pk)
        self.assertEqual(sold.custom_dropdown, "Crimson")
        self.assertFalse(sold.label_needs_reprinting, "a sold lot's label has done its job")


class AuctionMovesClubLedgerTests(StandardTestCase):
    """r28: moving an auction to another club re-books its paid invoices to the new club."""

    def test_paid_invoices_move_to_the_new_club(self):
        club_a = Club.objects.create(name="Ledger club A")
        club_b = Club.objects.create(name="Ledger club B")
        auction = Auction.objects.get(pk=self.online_auction.pk)
        auction.club = club_a
        auction.save()
        invoice = Invoice.objects.get(pk=self.invoiceB.pk)
        invoice.status = "PAID"
        invoice.save()
        booked_a = ClubMoney.objects.filter(club=club_a).aggregate(total=Sum("amount"))["total"]
        self.assertTrue(ClubMoney.objects.filter(club=club_a, invoice=invoice).exists())
        auction = Auction.objects.get(pk=self.online_auction.pk)
        auction.club = club_b
        auction.save()
        self.assertEqual(ClubMoney.objects.filter(club=club_a).aggregate(total=Sum("amount"))["total"], 0)
        self.assertEqual(ClubMoney.objects.filter(club=club_b).aggregate(total=Sum("amount"))["total"], booked_a)


class ClubMemberSaveLookupTests(StandardTestCase):
    """r47: the duplicate-name search only runs when the name is new or changed."""

    def test_an_unchanged_name_skips_the_search(self):
        club = Club.objects.create(name="Lookup club")
        member = ClubMember.objects.create(club=club, name="Pat Example")
        with patch.object(Club, "find_member", return_value=None) as find:
            member.phone_number = "555-0100"
            member.save()
            find.assert_not_called()
            member.name = "Pat Other"
            member.save()
            find.assert_called_once()

    def test_an_unchanged_email_skips_the_status_lookup(self):
        club = Club.objects.create(name="Email lookup club")
        first = ClubMember.objects.create(club=club, name="First", email="same@example.com")
        ClubMember.objects.filter(pk=first.pk).update(email_address_status="BAD")
        member = ClubMember.objects.create(club=club, name="Second", email="same@example.com")
        self.assertEqual(member.email_address_status, "BAD")
        ClubMember.objects.filter(pk=member.pk).update(email_address_status="UNKNOWN")
        member.refresh_from_db()
        member.save()
        self.assertEqual(member.email_address_status, "UNKNOWN")


class ClubInterestsReadOnceTests(StandardTestCase):
    """r48: keeps_aquatic and kept_noun share one read of the club's interests."""

    def test_interests_are_read_once(self):
        club = Club.objects.get(pk=Club.objects.create(name="Interest club").pk)
        with self.assertNumQueries(1):
            self.assertTrue(club.keeps_aquatic)
            self.assertEqual(club.kept_noun, "fish")
            self.assertTrue(club.keeps_aquatic)


class DonationVendorUnsubscribeAnnotationTests(StandardTestCase):
    """r49: an annotated vendor list answers the unsubscribe checks without a query per row."""

    def test_annotated_rows_need_no_query(self):
        club = Club.objects.create(name="Donation club")
        DonationVendor.objects.create(club=club, name="Gone", email="gone@example.com")
        DonationVendor.objects.create(club=club, name="Here", email="here@example.com")
        DonationUnsubscribe.objects.create(email="gone@example.com")
        vendors = list(DonationVendor.annotate_unsubscribed(DonationVendor.objects.filter(club=club)).order_by("name"))
        with self.assertNumQueries(0):
            self.assertFalse(vendors[0].can_be_contacted)
            self.assertEqual(vendors[0].cannot_contact_reason, "This email address unsubscribed from donation requests")
            self.assertTrue(vendors[1].can_be_contacted)
        plain = DonationVendor.objects.get(club=club, name="Gone")
        self.assertFalse(plain.can_be_contacted)


class PickupLocationCountsTests(StandardTestCase):
    """r50: the annotated counts match the per-row properties."""

    def test_annotations_match_the_properties(self):
        annotated = PickupLocation.annotate_counts(PickupLocation.objects.filter(pk=self.location.pk)).get()
        plain = PickupLocation.objects.get(pk=self.location.pk)
        for name in ("number_of_users", "number_of_incoming_lots", "number_of_outgoing_lots"):
            self.assertEqual(getattr(annotated, name), getattr(plain, name), name)
        for name in ("total_sold", "total_bought"):
            self.assertEqual(Decimal(getattr(annotated, name)), Decimal(getattr(plain, name)), name)
        self.assertEqual(annotated.number_of_users, 4)
        self.assertEqual(annotated.number_of_incoming_lots, 3)

    def test_an_empty_location_counts_zero(self):
        empty = PickupLocation.objects.create(name="empty", auction=self.online_auction)
        annotated = PickupLocation.annotate_counts(PickupLocation.objects.filter(pk=empty.pk)).get()
        self.assertEqual(annotated.number_of_users, 0)
        self.assertEqual(annotated.total_sold, 0)


class BreederPointsSumTests(StandardTestCase):
    """r51: member totals are summed in the database, year to date included."""

    def test_totals_and_ytd(self):
        club = Club.objects.create(name="Points club")
        member = ClubMember.objects.create(club=club, name="Breeder")
        today = timezone.localdate()
        BapAward.objects.create(club_member=member, date=today, points=3, hap_points=1)
        BapAward.objects.create(club_member=member, date=today.replace(year=today.year - 1), points=5, cap_points=2)
        member.refresh_from_db()
        self.assertEqual((member.bap_points, member.hap_points, member.culture_points), (8, 1, 2))
        self.assertEqual((member.bap_points_ytd, member.hap_points_ytd, member.culture_points_ytd), (3, 1, 0))


class MarkSubscriptionsNotifiedTests(StandardTestCase):
    """r52: one update marks every subscription notified."""

    def test_all_are_marked(self):
        old = timezone.now() - datetime.timedelta(days=5)
        subscription, _ = ChatSubscription.objects.get_or_create(user=self.userB, lot=self.lot)
        ChatSubscription.objects.filter(pk=subscription.pk).update(last_notification_sent=old, last_seen=None)
        userdata, _ = UserData.objects.get_or_create(user=self.userB)
        userdata.mark_all_subscriptions_notified()
        subscription.refresh_from_db()
        self.assertGreater(subscription.last_notification_sent, old)
        self.assertIsNotNone(subscription.last_seen)


class LotsViewedIndexedColumnTests(StandardTestCase):
    """r53: once the page-view backfill has finished, lots viewed counts on PageView.auction."""

    def test_counts_after_the_backfill(self):
        from auctions.tasks import PAGE_VIEW_BACKFILL_JOB

        PageView.objects.create(user=self.userB, lot_number=self.lot, auction=self.online_auction)
        PageView.objects.create(user=self.userB, lot_number=self.lotB, auction=self.online_auction)
        before = add_tos_info(AuctionTOS.objects.filter(pk=self.tosB.pk)).get().lots_viewed_actual
        ChunkedJobState.objects.update_or_create(name=PAGE_VIEW_BACKFILL_JOB, defaults={"finished": timezone.now()})
        after = add_tos_info(AuctionTOS.objects.filter(pk=self.tosB.pk)).get().lots_viewed_actual
        self.assertEqual(before, 2)
        self.assertEqual(after, 2)


class SquareLinkRoundingTests(StandardTestCase):
    """r126: the Square link charges the balance rounded half-up, not truncated."""

    def test_half_a_cent_rounds_up(self):
        seller = SquareSeller(user=self.admin_user, currency="USD")
        client = MagicMock()
        client.checkout.payment_links.create.return_value = MagicMock(payment_link=MagicMock(url="https://sq/x"))
        request = RequestFactory().post("/")
        request.user = self.userB
        with (
            patch.object(SquareSeller, "get_square_client", return_value=client),
            patch.object(SquareSeller, "get_location_id", return_value="LOC"),
            patch.object(
                Invoice, "rounded_net_after_payments", new_callable=PropertyMock, return_value=Decimal("-10.005")
            ),
        ):
            seller.create_payment_link(self.invoiceB, request)
        order = client.checkout.payment_links.create.call_args.kwargs["order"]
        self.assertEqual(order["line_items"][0]["base_price_money"]["amount"], 1001)


class CampaignUpdateIsAMethodTests(StandardTestCase):
    """r127: reading a campaign attribute can't save; the update is a method templates won't call."""

    def test_update_result_is_a_method_that_alters_data(self):
        self.assertFalse(isinstance(AuctionCampaign.__dict__.get("update_result"), property))
        self.assertTrue(AuctionCampaign.update_result.alters_data)
        self.assertNotIn("update", AuctionCampaign.__dict__)


class SpeciesMergeAndAwardGuardTests(StandardTestCase):
    """r128: a species merge that fails midway leaves nothing moved; a second auto-award is harmless."""

    def test_a_failed_merge_rolls_back(self):
        keep = Species.objects.create(scientific_name="Testus keepus")
        duplicate = Species.objects.create(scientific_name="Testus duplicatus")
        Lot.objects.filter(pk=self.lot.pk).update(species=duplicate)
        with (
            patch.object(SpeciesSearchCache.objects, "filter", side_effect=RuntimeError("boom")),
            self.assertRaises(RuntimeError),
        ):
            keep.merge_duplicate(duplicate)
        self.lot.refresh_from_db()
        self.assertEqual(self.lot.species_id, duplicate.pk)

    def test_a_concurrent_award_does_not_raise(self):
        club = Club.objects.create(name="Award race club", auto_add_points=True)
        Auction.objects.filter(pk=self.online_auction.pk).update(club=club)
        member = ClubMember.objects.create(club=club, name="Seller", user=self.user)
        lot = Lot.objects.get(pk=self.lot.pk)
        BapAward.objects.create(club_member=member, date=timezone.localdate(), points=1, lot=lot)
        not_yet = MagicMock()
        not_yet.exists.return_value = False
        with (
            patch.object(BapAward.objects, "filter", return_value=not_yet),
            patch.object(Lot, "sold_lot_no_bap_reason", new_callable=PropertyMock, return_value=""),
        ):
            lot.auto_award_bap_points()
        self.assertEqual(BapAward.objects.filter(lot=lot).count(), 1)


class CreatorJoinedChecklistTests(StandardTestCase):
    """r129: with the creator gone, a walk-in doesn't tick "creator joined"."""

    def test_a_walk_in_is_not_the_creator(self):
        auction = Auction.objects.create(
            created_by=self.user,
            title="Creator gone",
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=2),
        )
        location = PickupLocation.objects.create(name="Hall", auction=auction, pickup_time=timezone.now())
        AuctionTOS.objects.create(auction=auction, name="Walk in", bidder_number="901", pickup_location=location)
        Auction.objects.filter(pk=auction.pk).update(created_by=None)
        self.assertFalse(Auction.objects.get(pk=auction.pk).admin_checklist_joined)
        creator = User.objects.create_user(username="creator_k", password="pw")
        Auction.objects.filter(pk=auction.pk).update(created_by=creator)
        AuctionTOS.objects.create(auction=auction, user=creator, bidder_number="902", pickup_location=location)
        self.assertTrue(Auction.objects.get(pk=auction.pk).admin_checklist_joined)


class MergeLeavesAnotherMerchantsClubAloneTests(StandardTestCase):
    """Adversarial review: the club link moves only when the kept record pays into the club's merchant."""

    def test_a_different_merchant_does_not_take_the_club(self):
        club = Club.objects.create(name="Two merchant club")
        PayPalSeller.objects.create(user=self.userB, club=club, paypal_merchant_id="CLUBMERCHANT")
        PayPalSeller.objects.create(user=self.user_with_no_lots, paypal_merchant_id="SOMEONEELSE")
        UserData.objects.get_or_create(user=self.userB)[0].merge_into(self.user_with_no_lots)
        self.assertIsNone(PayPalSeller.objects.get(user=self.user_with_no_lots).club_id)


class AuctionMoveIsAtomicTests(StandardTestCase):
    """Adversarial review: a failed ledger move rolls back the club change with it."""

    def test_a_failed_move_keeps_the_old_club(self):
        club_a = Club.objects.create(name="Atomic club A")
        club_b = Club.objects.create(name="Atomic club B")
        Auction.objects.filter(pk=self.online_auction.pk).update(club=club_a)
        auction = Auction.objects.get(pk=self.online_auction.pk)
        auction.club = club_b
        with patch.object(Auction, "move_club_money", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                auction.save()
        self.assertEqual(Auction.objects.get(pk=auction.pk).club_id, club_a.pk)
