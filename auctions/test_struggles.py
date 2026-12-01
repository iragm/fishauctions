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
from auctions.models import AuctionHistory, Bid, LotHistory, TapToPayAttempt, VoiceCommandLog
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
        self.history("Ignored errors and set lot 14 as sold")
        for _ in range(admin_struggles.REEDIT_TIMES):
            self.history("Edited lot 7: Winner", changed_fields={"auctiontos_winner": {"from": "a", "to": "b"}})
        self.history("Edited lot 8 Lot name", changed_fields={"lot_name": {"from": "a", "to": "b"}})
        self.history("Added lot 9 Secret Fish Name")
        self.history("Deleted lot 9")
        self.history("Removed an adjustment from invoice for Jo Bloggs", applies_to="INVOICES")
        self.history("Set 3 invoices from paid to open", applies_to="INVOICES")
        self.history("Set 3 invoices from open to ready", applies_to="INVOICES")
        result = self.run_read(admin_struggles.organizer_struggles)
        undone = self.signal(result, "sale_undone")
        self.assertEqual((undone["times"], undone["people"], undone["auctions"]), (2, 2, 1))
        self.assertTrue(undone["step"])
        self.assertEqual(self.signal(result, "sale_forced")["times"], 1)
        reedited = self.signal(result, "lot_reedited")
        self.assertEqual((reedited["times"], reedited["fields"]), (1, ["auctiontos_winner"]))
        self.assertEqual(self.signal(result, "lot_deleted_soon")["times"], 1)
        self.assertEqual(self.signal(result, "adjustment_removed")["times"], 1)
        sent_back = self.signal(result, "invoices_sent_back")
        self.assertEqual((sent_back["times"], sent_back["moves"]), (1, {"paid to open": 1}))
        text = json.dumps(result)
        for secret in ("Jo Bloggs", "Secret Fish", self.user.username, self.online_auction.title):
            self.assertNotIn(secret, text)

    def test_a_lot_deleted_long_after_adding_is_not_a_mistake(self):
        self.history("Added lot 9 Fish", ago=timedelta(days=3))
        self.history("Deleted lot 9")
        self.assertIsNone(self.signal(self.run_read(admin_struggles.organizer_struggles), "lot_deleted_soon"))

    def test_a_setting_changed_back(self):
        self.history("Edited", applies_to="RULES", changed_fields={"is_online": {"from": True, "to": False}})
        self.history("Edited", applies_to="RULES", changed_fields={"lot_entry_fee": {"from": 1, "to": 2}})
        self.history("Edited", applies_to="RULES", changed_fields={"is_online": {"from": False, "to": True}})
        changed_back = self.signal(self.run_read(admin_struggles.organizer_struggles), "rules_changed_back")
        self.assertEqual((changed_back["times"], changed_back["fields"]), (1, ["is_online"]))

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

    def test_removed_bids_and_unanswered_questions(self):
        Bid.objects.create(user=self.user, lot_number=self.lot, amount=5, is_deleted=True)
        self.lot.user = self.admin_user
        self.lot.save()
        LotHistory.objects.create(lot=self.lot, user=self.user_with_no_lots, message="Is it healthy? call 555-0100")
        LotHistory.objects.create(lot=self.lotB, user=self.user_with_no_lots, message="How big?")
        LotHistory.objects.create(lot=self.lotB, user=self.online_auction.created_by, message="2 inches")
        result = self.run_read(admin_struggles.buyer_struggles)
        self.assertEqual(self.signal(result, "bid_removed")["times"], 1)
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

    def test_a_refused_bid_is_a_refusal(self):
        self.client.force_login(self.user_with_no_lots)
        self.client.post(reverse("lot_bid", kwargs={"pk": self.lot.pk}), {"bid": "15"}, HTTP_USER_AGENT="Mozilla/5.0")
        row = Blocker.objects.get()
        self.assertEqual(row.kind, "refusal")
        self.assertTrue(row.key.startswith("bid: "), row.key)
        self.assertEqual(row.message, "")
