"""Tools that said they did one thing and did another, each one found in an agent's workaround notes.

- ``find_lot`` given a number ("lot 12", "#12", "12") finds that lot, says when it fell back to
  names, and nothing acts on a name match for a number.
- ``edit_lot`` acts on the lot in the auction it was told, when two auctions share a lot number.
- ``set_my_auction`` holds for later calls: an auction that is over, another call naming a different
  auction, or browsing elsewhere doesn't move it.
- ``update_person`` reports a bidder number that didn't take as a failure, never as saved.
"""

import datetime

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from auctions import palette_actions
from auctions.models import Auction, AuctionTOS, Club, ClubMember, Lot, PickupLocation
from auctions.test_support import isolated_cache
from auctions.tests import StandardTestCase


@isolated_cache("mcp-tool-bugs")
@override_settings(SINGLE_CLUB_MODE=False)
class ToolBugTestCase(StandardTestCase):
    def setUp(self):
        super().setUp()
        cache.delete(palette_actions._undo_key(self.user))
        now = timezone.now()
        # A second auction the same seller runs, live, with lot numbers that repeat the first's.
        self.live = Auction.objects.create(
            created_by=self.user,
            title="Winter swap meet",
            is_online=True,
            date_start=now - datetime.timedelta(hours=2),
            date_end=now + datetime.timedelta(days=2),
            promote_this_auction=True,
        )
        location = PickupLocation.objects.create(
            name="hall", auction=self.live, pickup_time=now + datetime.timedelta(days=3)
        )
        self.live_tos = AuctionTOS.objects.create(
            user=self.user, auction=self.live, pickup_location=location, bidder_number="77", is_admin=True
        )

    def _run(self, name, params, user=None):
        request = self.client.request().wsgi_request
        request.user = user or self.user
        request.palette_page = {}
        return palette_actions.run_action(request, name, params)

    def _lot(self, auction, tos, name, number):
        lot = Lot.objects.create(lot_name=name, auction=auction, auctiontos_seller=tos, quantity=1)
        Lot.objects.filter(pk=lot.pk).update(lot_number_int=number)
        lot.refresh_from_db()
        return lot


class FindLotByNumberTests(ToolBugTestCase):
    def setUp(self):
        super().setUp()
        self.wanted = self._lot(self.online_auction, self.online_tos, "Red cherry shrimp", 12)
        self.decoy = self._lot(self.live, self.live_tos, "12 inch pleco", 3)

    def test_lot_spelled_with_a_word_or_a_hash_is_a_number(self):
        for spoken in ("lot 12", "Lot #12", "#12", "12", " 12. "):
            with self.subTest(spoken=spoken):
                found = self._run("find_lot", {"lot": spoken, "auction": self.online_auction.slug})
                self.assertTrue(found["found"], found)
                self.assertEqual([lot["lot_id"] for lot in found["lots"]], [self.wanted.pk])
                self.assertEqual(found["matched_by"], "number")

    def test_a_number_missing_here_is_looked_for_as_a_number_elsewhere_before_names(self):
        # The live auction is the default; lot 12 isn't in it but a lot named "12 inch pleco" is.
        self._run("set_my_auction", {"auction": self.live.slug})
        found = self._run("find_lot", {"lot": "12"})
        self.assertEqual([lot["lot_id"] for lot in found["lots"]], [self.wanted.pk], found)
        self.assertEqual(found["matched_by"], "number")
        self.assertIn(self.live.title, found["summary"])

    def test_a_write_never_lands_in_another_auction_unasked(self):
        self._run("set_my_auction", {"auction": self.live.slug})
        result = self._run("edit_lot", {"lot": "12", "quantity": 7})
        self.assertIn("more_info_needed", result)
        self.assertEqual(result["options"][0]["params"], {"lot": "12", "auction": self.online_auction.slug})
        self.wanted.refresh_from_db()
        self.assertEqual(self.wanted.quantity, 1)
        done = self._run("edit_lot", {**result["options"][0]["params"], "quantity": 7})
        self.assertTrue(done.get("ok"), done)

    def test_a_name_fallback_says_so(self):
        found = self._run("find_lot", {"lot": "12", "auction": self.live.slug})
        self.assertEqual(found["matched_by"], "name")
        self.assertIn("No lot numbered 12", found["summary"])

    def test_nothing_acts_on_a_name_match_for_a_number(self):
        before = self.decoy.reserve_price
        result = self._run("edit_lot", {"lot": "12", "auction": self.live.slug, "reserve_price": 9})
        self.assertNotIn("ok", result)
        self.decoy.refresh_from_db()
        self.assertEqual(self.decoy.reserve_price, before)


class EditLotAuctionTests(ToolBugTestCase):
    def test_the_auction_named_picks_between_two_lots_with_one_number(self):
        here = self._lot(self.online_auction, self.online_tos, "Amano shrimp", 5)
        there = self._lot(self.live, self.live_tos, "Java fern", 5)
        result = self._run("edit_lot", {"lot": "5", "auction": self.online_auction.slug, "quantity": 4})
        self.assertTrue(result.get("ok"), result)
        here.refresh_from_db()
        there.refresh_from_db()
        self.assertEqual((here.quantity, there.quantity), (4, 1))
        self.assertEqual(result["auction"], self.online_auction.slug)

    def test_an_auction_that_cant_be_found_is_an_error_not_another_auction(self):
        self._lot(self.live, self.live_tos, "Java fern", 5)
        result = self._run("edit_lot", {"lot": "5", "auction": "no such auction anywhere", "quantity": 4})
        self.assertIn("error", result)


class SetMyAuctionHoldsTests(ToolBugTestCase):
    def test_a_finished_auction_stays_set(self):
        long_ago = timezone.now() - datetime.timedelta(days=20)
        Auction.objects.filter(pk=self.online_auction.pk).update(date_start=long_ago, date_end=long_ago)
        PickupLocation.objects.filter(auction=self.online_auction).update(pickup_time=long_ago)
        self.assertTrue(Auction.objects.get(pk=self.online_auction.pk).pretty_much_over)
        set_it = self._run("set_my_auction", {"auction": self.online_auction.slug})
        self.assertTrue(set_it.get("ok"), set_it)
        context = self._run("describe_auction", {})
        self.assertEqual(context["_about"]["auction"], self.online_auction.slug, context)

    def test_naming_another_auction_once_doesnt_move_it(self):
        self._run("set_my_auction", {"auction": self.online_auction.slug})
        self._run("describe_auction", {"auction": self.live.slug})
        palette_actions.remember_auction(self._request(), self.live)  # browsing the other one
        again = self._run("describe_auction", {})
        self.assertEqual(again["_about"]["auction"], self.online_auction.slug, again)

    def test_my_context_says_which_is_set(self):
        self._run("set_my_auction", {"auction": self.online_auction.slug})
        context = self._run("my_context", {})
        self.assertIn(self.online_auction.title, str(context))

    def _request(self):
        request = self.client.request().wsgi_request
        request.user = self.user
        return request


class UpdatePersonBidderNumberTests(ToolBugTestCase):
    def test_a_new_bidder_number_is_saved(self):
        result = self._run(
            "update_person",
            {"person": "503", "auction": self.online_auction.slug, "bidder_number": "612"},
            user=self.user,
        )
        self.assertTrue(result.get("ok"), result)
        self.online_tos.refresh_from_db()
        self.assertEqual(self.online_tos.bidder_number, "612")
        self.assertEqual(result["bidder_number"], "612")

    def test_club_managed_bidder_number_is_saved_or_refused(self):
        club = Club.objects.create(name="Tool bug aquarium society", active=True)
        self.live.club = club
        self.live.manage_users_through_club = True
        self.live.save()
        ClubMember.objects.create(
            club=club, user=self.user, name="Owner", email="owner@example.com", permission_admin=True
        )
        member = ClubMember.objects.create(club=club, name="Barb Tetra", email="barb@example.com")
        tos = AuctionTOS.objects.filter(auction=self.live, clubmember=member).first()
        if tos is None:
            tos = AuctionTOS.objects.create(
                auction=self.live, name="Barb Tetra", clubmember=member, pickup_location=self.live_tos.pickup_location
            )
        result = self._run("update_person", {"person": "Barb Tetra", "auction": self.live.slug, "bidder_number": "431"})
        tos.refresh_from_db()
        member.refresh_from_db()
        self.assertTrue(result.get("ok"), result)
        self.assertEqual((tos.bidder_number, member.bidder_number, result["bidder_number"]), ("431",) * 3)

    def test_a_taken_bidder_number_isnt_reported_as_saved(self):
        result = self._run(
            "update_person", {"person": "503", "auction": self.online_auction.slug, "bidder_number": "505"}
        )
        self.online_tos.refresh_from_db()
        if result.get("ok"):
            self.assertEqual(self.online_tos.bidder_number, "505", result)
        else:
            self.assertNotEqual(self.online_tos.bidder_number, "505")


class EventNamedAsAnAuctionTests(ToolBugTestCase):
    def test_describe_auction_says_a_club_event_is_an_event(self):
        from auctions.models import ClubEvent

        club = Club.objects.create(name="Event aquarium society", active=True)
        ClubMember.objects.create(club=club, user=self.user, name="Member", email="member@example.com")
        ClubEvent.objects.create(club=club, title="Conservation of wild bettas", date_start=timezone.now())
        result = self._run("describe_auction", {"auction": "Conservation of Wild Bettas"})
        self.assertIn("error", result)
        self.assertIn("list_club_events", result["error"])

    def test_another_clubs_event_isnt_offered(self):
        from auctions.models import ClubEvent

        club = Club.objects.create(name="Faraway aquarium society", active=True)
        ClubEvent.objects.create(club=club, title="Monthly swap meet", date_start=timezone.now())
        result = self._run("describe_auction", {"auction": "Monthly swap meet"})
        self.assertNotIn("list_club_events", result["error"])


class PinStaysWithTheAssistantTests(ToolBugTestCase):
    def test_the_palettes_own_shortcuts_follow_browsing(self):
        from auctions import command_palette

        self._run("set_my_auction", {"auction": self.online_auction.slug})
        request = self.client.request().wsgi_request
        request.user = self.user
        palette_actions.remember_auction(request, self.live)
        self.user.userdata.refresh_from_db()
        self.assertEqual(command_palette._last_auction(self.user).pk, self.live.pk)
        self.assertEqual(command_palette._last_auction(self.user, pinned=True).pk, self.online_auction.pk)

    def test_a_deleted_auction_isnt_pinned(self):
        from auctions import command_palette

        self._run("set_my_auction", {"auction": self.online_auction.slug})
        Auction.objects.filter(pk=self.online_auction.pk).update(is_deleted=True)
        self.user.userdata.refresh_from_db()
        self.assertIsNone(command_palette._pinned_auction(self.user))
