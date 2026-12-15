"""``organizer_struggles`` and ``buyer_struggles`` (:mod:`auctions.mcp.admin_struggles`), and refused bids as blockers."""

import json
from datetime import timedelta

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from auctions import blockers
from auctions.friction_models import AbandonedBid, Blocker
from auctions.mcp import admin, admin_struggles
from auctions.models import AuctionHistory, AuctionTOS, Bid, Lot, LotHistory, TapToPayAttempt, VoiceCommandLog
from auctions.services import remove_bid
from auctions.test_support import isolated_cache
from auctions.tests import StandardTestCase


class StruggleTestCase(StandardTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.owner = User.objects.create_superuser("struggle_owner", "struggle_owner@example.com", "pw")

    def run_read(self, resolver, params=None):
        request = RequestFactory().get("/mcp/admin/")
        request.user = self.owner
        result = resolver(request, params or {})
        self.assertTrue(result.get("ok"), result)
        name = resolver.__name__
        return admin.private_result({"structuredContent": result, "content": []}, name)["structuredContent"]

    def signal(self, result, name):
        return next((row for row in result["signals"] if row["signal"] == name), None)

    def history(self, action, user=None, auction=None, applies_to="LOTS", changed_fields=None, ago=None):
        row = AuctionHistory.objects.create(
            auction=auction or self.online_auction,
            user=user or self.user,
            action=action,
            applies_to=applies_to,
            changed_fields=changed_fields or {},
        )
        if ago is not None:
            AuctionHistory.objects.filter(pk=row.pk).update(timestamp=timezone.now() - ago)
        return row


class OrganizerTests(StruggleTestCase):
    def test_an_empty_week_lists_every_signal_as_quiet(self):
        AuctionHistory.objects.all().delete()
        result = self.run_read(admin_struggles.organizer_struggles)
        self.assertEqual(result["signals"], [])
        self.assertEqual(set(result["quiet"]), set(admin_struggles.ORGANIZER_SIGNALS))

    def test_history_signals_are_counted_with_nobody_named(self):
        self.history("Cleared the winner on lot 12 to make it unsold")
        self.history("Cleared the winner on lot 13 to make it unsold", user=self.admin_user)
        # What selling.py writes, two spaces and all.
        self.history("Ignored errors and set  lot 14 as sold")
        for _ in range(admin_struggles.REEDIT_TIMES):
            self.history("Edited lot 7: Winner", changed_fields={"auctiontos_winner": {"from": "a", "to": "b"}})
        self.history("Edited lot 8 Lot name", changed_fields={"lot_name": {"from": "a", "to": "b"}})
        self.history("Added lot 9 Secret Fish Name")
        self.history("Deleted lot 9")
        self.history("Removed an adjustment from invoice for Jo Bloggs", applies_to="INVOICES")
        result = self.run_read(admin_struggles.organizer_struggles)
        undone = self.signal(result, "sale_undone")
        self.assertEqual((undone["times"], undone["people"], undone["auctions"]), (2, 2, 1))
        self.assertTrue(undone["step"])
        self.assertEqual(self.signal(result, "sale_forced")["times"], 1)
        reedited = self.signal(result, "lot_reedited")
        self.assertEqual((reedited["times"], reedited["fields"]), (1, ["auctiontos_winner"]))
        self.assertEqual(self.signal(result, "lot_deleted_soon")["times"], 1)
        self.assertEqual(self.signal(result, "adjustment_removed")["times"], 1)
        text = json.dumps(result)
        for secret in ("Jo Bloggs", "Secret Fish", self.user.username, self.online_auction.title):
            self.assertNotIn(secret, text)

    def test_an_invoice_sent_back_through_the_real_button(self):
        self.client.force_login(self.admin_user)
        for status in ("PAID", "DRAFT", "UNPAID"):
            response = self.client.post(f"/api/payinvoice/{self.invoiceB.pk}/{status}")
            self.assertEqual(response.status_code, 200)
        sent_back = self.signal(self.run_read(admin_struggles.organizer_struggles), "invoices_sent_back")
        self.assertEqual((sent_back["times"], sent_back["moves"]), (1, {"paid to open": 1}))

    def test_a_lot_deleted_long_after_adding_is_not_a_mistake(self):
        self.history("Added lot 9 Fish", ago=timedelta(days=3))
        self.history("Deleted lot 9")
        self.assertIsNone(self.signal(self.run_read(admin_struggles.organizer_struggles), "lot_deleted_soon"))

    def test_a_setting_changed_back(self):
        self.history("Edited", applies_to="RULES", changed_fields={"is_online": {"from": True, "to": False}})
        self.history("Edited", applies_to="RULES", changed_fields={"lot_entry_fee": {"from": 1, "to": 2}})
        self.history("Edited", applies_to="RULES", changed_fields={"is_online": {"from": False, "to": True}})
        # A foreign key: "from" is a pk, "to" a name, so only a return to an earlier "to" is caught.
        for before, after in ((5, "Hall"), (7, "Barn"), (9, "Hall")):
            self.history("Edited", applies_to="RULES", changed_fields={"location": {"from": before, "to": after}})
        for _ in range(2):
            self.history(
                "Edited",
                applies_to="RULES",
                changed_fields={"paypal_secret": {"from": "[redacted]", "to": "[redacted]"}},
            )
        changed_back = self.signal(self.run_read(admin_struggles.organizer_struggles), "rules_changed_back")
        self.assertEqual((changed_back["times"], sorted(changed_back["fields"])), (2, ["is_online", "location"]))

    def test_superusers_count_only_as_the_owner_fixing_it(self):
        self.history("Cleared the winner on lot 12 to make it unsold", user=self.owner, applies_to="LOTS")
        result = self.run_read(admin_struggles.organizer_struggles)
        self.assertIsNone(self.signal(result, "sale_undone"))
        fixed = self.signal(result, "owner_fixed_it")
        self.assertEqual((fixed["times"], fixed["areas"]), (1, {"lots": 1}))

    def test_one_auction(self):
        self.history("Cleared the winner on lot 12 to make it unsold")
        self.history("Cleared the winner on lot 12 to make it unsold", auction=self.in_person_auction)
        result = self.run_read(admin_struggles.organizer_struggles, {"auction": self.in_person_auction.slug})
        self.assertEqual(self.signal(result, "sale_undone")["times"], 1)
        request = RequestFactory().get("/mcp/admin/")
        request.user = self.owner
        self.assertIn("error", admin_struggles.organizer_struggles(request, {"auction": "no-such-auction"}))

    def test_tap_to_pay_and_voice(self):
        TapToPayAttempt.objects.create(attempt_id="a1", invoice=self.invoice, created_by=self.user, outcome="failed")
        TapToPayAttempt.objects.create(attempt_id="a2", invoice=self.invoice, created_by=self.user, outcome="captured")
        VoiceCommandLog.objects.create(auction=self.online_auction, user=self.user, slot="winner", corrected_to="12")
        VoiceCommandLog.objects.create(auction=self.online_auction, user=self.user, heard="something")
        result = self.run_read(admin_struggles.organizer_struggles)
        self.assertEqual(self.signal(result, "tap_to_pay_failed")["outcomes"], {"failed": 1})
        self.assertEqual(self.signal(result, "tap_to_pay_retried")["times"], 1)
        self.assertEqual(self.signal(result, "voice_corrected")["fields"], {"winner": 1})
        self.assertEqual(self.signal(result, "voice_unmatched")["times"], 1)
        self.assertNotIn("something", json.dumps(result))

    def test_printing_isnt_reported_quiet_for_one_auction(self):
        result = self.run_read(admin_struggles.organizer_struggles, {"auction": self.online_auction.slug})
        self.assertNotIn("print_failed", result["quiet"])
        self.assertIn("print_failed", self.run_read(admin_struggles.organizer_struggles)["quiet"])


class BuyerTests(StruggleTestCase):
    def test_an_empty_week_lists_every_signal_as_quiet(self):
        LotHistory.objects.all().delete()
        Bid.objects.all().delete()
        result = self.run_read(admin_struggles.buyer_struggles)
        self.assertEqual(result["signals"], [])
        self.assertEqual(set(result["quiet"]), set(admin_struggles.BUYER_SIGNALS))

    def test_abandoned_bids_and_who_bid_later(self):
        AbandonedBid.objects.create(lot=self.lot, user=self.user, stage="typed")
        AbandonedBid.objects.create(lot=self.lotB, user=self.user, stage="typed")
        AbandonedBid.objects.create(lot=self.lot, user=self.admin_user, stage="confirm")
        later = Bid.objects.create(user=self.user, lot_number=self.lot, amount=5)
        Bid.objects.filter(pk=later.pk).update(last_bid_time=timezone.now() + timedelta(minutes=5))
        result = self.run_read(admin_struggles.buyer_struggles)
        typed = self.signal(result, "bid_typed_and_left")
        self.assertEqual((typed["times"], typed["people"], typed["bid_later"]), (2, 1, 1))
        self.assertEqual(self.signal(result, "bid_confirm_cancelled")["bid_later"], 0)

    def test_what_a_cancelled_confirmation_was_followed_by(self):
        from auctions.models import PageView

        long_ago = timezone.now() - timedelta(hours=2)
        people = [self.user, self.userB, self.user_with_no_lots, self.admin_user]
        for person in people:
            AbandonedBid.objects.create(lot=self.lot, user=person, stage="confirm")
        AbandonedBid.objects.filter(stage="confirm").update(updatedon=long_ago)
        # The first of them bids on another lot, the second views a page of the site, the third reloads the lot.
        other = Bid.objects.create(user=self.user, lot_number=self.lotB, amount=5)
        Bid.objects.filter(pk=other.pk).update(last_bid_time=long_ago + timedelta(minutes=5))
        for person, lot in ((self.userB, self.lotC), (self.user_with_no_lots, self.lot)):
            view = PageView.objects.create(user=person, lot_number=lot)
            PageView.objects.filter(pk=view.pk).update(date_start=long_ago + timedelta(minutes=2))
        # A page view after the window is not a next action, so the fourth person is counted as leaving.
        late = PageView.objects.create(user=self.admin_user)
        PageView.objects.filter(pk=late.pk).update(date_start=long_ago + timedelta(minutes=45))
        # A cancel too recent for the window to close is left out.
        AbandonedBid.objects.filter(user=self.admin_user).update(updatedon=timezone.now())
        result = self.run_read(admin_struggles.buyer_struggles)
        row = self.signal(result, "bid_confirm_cancelled")
        self.assertEqual(
            row["next_action"], {"bid on another lot": 1, "viewed another page": 1, "reloaded this lot": 1}
        )
        self.assertNotIn(self.userB.username, json.dumps(result))

    def test_joining_the_auction_and_bidding_after_a_cancel(self):
        long_ago = timezone.now() - timedelta(hours=2)
        AbandonedBid.objects.create(lot=self.lot, user=self.user_with_no_lots, stage="confirm")
        AbandonedBid.objects.create(lot=self.lot, user=self.userB, stage="confirm")
        AbandonedBid.objects.update(updatedon=long_ago)
        AuctionTOS.objects.filter(user=self.user_with_no_lots, auction=self.lot.auction).update(
            createdon=long_ago + timedelta(minutes=3)
        )
        again = Bid.objects.create(user=self.userB, lot_number=self.lot, amount=7)
        Bid.objects.filter(pk=again.pk).update(last_bid_time=long_ago + timedelta(minutes=1))
        row = self.signal(self.run_read(admin_struggles.buyer_struggles), "bid_confirm_cancelled")
        self.assertEqual(row["next_action"], {"joined the auction": 1, "bid on this lot": 1})

    def test_a_bid_in_another_auction_is_not_the_follow_up(self):
        long_ago = timezone.now() - timedelta(hours=2)
        AbandonedBid.objects.create(lot=self.lot, user=self.userB, stage="confirm")
        AbandonedBid.objects.update(updatedon=long_ago)
        elsewhere = Lot.objects.exclude(auction=self.lot.auction).filter(is_deleted=False).first()
        self.assertIsNotNone(elsewhere)
        other = Bid.objects.create(user=self.userB, lot_number=elsewhere, amount=7)
        Bid.objects.filter(pk=other.pk).update(last_bid_time=long_ago + timedelta(minutes=1))
        row = self.signal(self.run_read(admin_struggles.buyer_struggles), "bid_confirm_cancelled")
        self.assertEqual(row["next_action"], {"nothing, left": 1})

    def test_removed_bids_count_only_real_removals(self):
        own = Bid.objects.create(user=self.user_with_no_lots, lot_number=self.unsoldLot, amount=5)
        other = Bid.objects.create(user=self.userB, lot_number=self.unsoldLot, amount=6)
        remove_bid(own, by=self.user_with_no_lots)
        remove_bid(other, by=self.admin_user)
        # A ban or a merge soft-deletes bids too; that isn't anybody struggling.
        Bid.objects.create(user=self.userB, lot_number=self.lot, amount=5, is_deleted=True)
        removed = self.signal(self.run_read(admin_struggles.buyer_struggles), "bid_removed")
        self.assertEqual((removed["times"], removed["removed_by"]), (2, {"bidder": 1, "someone else": 1}))

    def test_unanswered_questions(self):
        old = timezone.now() - timedelta(days=2)

        def say(lot, user, message, when=old):
            row = LotHistory.objects.create(lot=lot, user=user, message=message)
            LotHistory.objects.filter(pk=row.pk).update(timestamp=when)

        say(self.lot, self.user_with_no_lots, "Is it healthy? call 555-0100")
        say(self.lotB, self.user_with_no_lots, "How big?")
        # The seller has no account on the lot, only through the auction's record of them.
        Lot.objects.filter(pk=self.lotB.pk).update(auctiontos_seller=self.tosB, user=None)
        say(self.lotB, self.userB, "2 inches", when=old + timedelta(hours=1))
        say(self.lotC, self.user_with_no_lots, "Any more?")
        say(self.lotC, self.admin_user, "Yes", when=old + timedelta(hours=1))
        say(self.unsoldLot, self.user_with_no_lots, "Still there?", when=timezone.now())
        result = self.run_read(admin_struggles.buyer_struggles)
        self.assertEqual(self.signal(result, "question_unanswered")["times"], 1)
        self.assertNotIn("healthy", json.dumps(result))


@isolated_cache("struggles")
class RefusedBidTests(StruggleTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def test_reason_drops_amounts_and_typed_text(self):
        self.assertEqual(blockers.bid_reason("You have to bid at least $1,012.50"), "You have to bid at least <n>")
        self.assertEqual(blockers.bid_reason("This lot has been removed: sold to Jo"), "This lot has been removed")
        self.assertEqual(blockers.bid_reason("Wait 1 minute"), blockers.bid_reason("Wait 5 minutes"))

    def test_a_refused_bid_is_a_refusal(self):
        self.client.force_login(self.user_with_no_lots)
        self.client.post(reverse("lot_bid", kwargs={"pk": self.lot.pk}), {"bid": "15"}, HTTP_USER_AGENT="Mozilla/5.0")
        row = Blocker.objects.get()
        self.assertEqual(row.kind, "refusal")
        self.assertTrue(row.key.startswith("bid: "), row.key)
        self.assertEqual(row.message, "")
