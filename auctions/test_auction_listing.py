"""Club-managed auctions: a roster row alone lists the auction only once it's promoted (auction_listing)."""

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.db import transaction
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from auctions import command_palette, palette_actions
from auctions.auction_listing import listed_rows, roster_only_q
from auctions.filters import LotFilter
from auctions.forms import CreateLotForm
from auctions.models import Auction, AuctionTOS, Bid, Club, ClubMember, Invoice, Lot, PickupLocation
from auctions.views.browse import _recent_auctions


class RosterOnlyListingTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.creator = User.objects.create_user(username="creator", password="pw", email="creator@example.com")
        self.member = User.objects.create_user(username="member", password="pw", email="member@example.com")
        self.officer = User.objects.create_user(username="officer", password="pw", email="officer@example.com")
        self.club = Club.objects.create(name="Fish Club")
        self.auction = Auction.objects.create(
            created_by=self.creator,
            title="January meeting",
            is_online=False,
            date_start=now + datetime.timedelta(days=3),
            date_end=now + datetime.timedelta(days=4),
            lot_submission_start_date=now - datetime.timedelta(days=1),
            lot_submission_end_date=now + datetime.timedelta(days=3),
            club=self.club,
        )
        self.location = PickupLocation.objects.filter(auction=self.auction).first() or PickupLocation.objects.create(
            name="Hall", auction=self.auction, pickup_time=now + datetime.timedelta(days=3)
        )
        self.auction.manage_users_through_club = "all"
        self.auction.save()
        ClubMember.objects.create(club=self.club, user=self.member, name="Member", email="member@example.com")
        ClubMember.objects.create(
            club=self.club,
            user=self.officer,
            name="Officer",
            email="officer@example.com",
            permission_manage_auctions=True,
        )
        self.row = AuctionTOS.objects.get(auction=self.auction, user=self.member)

    def promote(self):
        self.auction.promote_this_auction = True
        self.auction.save()

    def listed(self, user):
        self.client.force_login(user)
        response = self.client.get(reverse("auctions"))
        self.assertEqual(response.status_code, 200)
        return self.auction in list(response.context["object_list"])

    def test_roster_row_is_roster_only(self):
        self.assertTrue(self.row.manually_added)
        self.assertTrue(AuctionTOS.objects.filter(pk=self.row.pk).filter(roster_only_q()).exists())

    def test_roster_member_sees_it_once_promoted(self):
        self.assertFalse(self.listed(self.member))
        self.promote()
        self.assertTrue(self.listed(self.member))

    def test_creator_and_officer_see_it_unpromoted(self):
        self.assertTrue(self.listed(self.creator))
        self.assertTrue(self.listed(self.officer))

    def test_only_joining_lists_it(self):
        """Joined, checked in or invoiced: lots or bids an admin enters for a member don't list a test
        auction for them."""
        counts = {
            "joined": lambda: AuctionTOS.objects.filter(pk=self.row.pk).update(manually_added=False),
            "null flag": lambda: AuctionTOS.objects.filter(pk=self.row.pk).update(manually_added=None),
            "admin": lambda: AuctionTOS.objects.filter(pk=self.row.pk).update(is_admin=True),
            "checked in": lambda: AuctionTOS.objects.filter(pk=self.row.pk).update(checked_in=timezone.now()),
            "invoice": lambda: Invoice.objects.create(auction=self.auction, auctiontos_user=self.row),
        }
        doesnt = {
            "selling": lambda: Lot.objects.create(
                lot_name="Guppy", auction=self.auction, auctiontos_seller=self.row, quantity=1
            ),
            "bidding": lambda: Bid.objects.create(
                user=self.member,
                amount=Decimal(5),
                lot_number=Lot.objects.create(lot_name="Tetra", auction=self.auction, quantity=1),
            ),
        }
        for expected, actions in ((True, counts), (False, doesnt)):
            for name, act in actions.items():
                with self.subTest(name), transaction.atomic():
                    act()
                    self.assertEqual(listed_rows(self.member).exists(), expected)
                    transaction.set_rollback(True)

    def test_a_join_lists_it_on_the_page(self):
        AuctionTOS.objects.filter(pk=self.row.pk).update(manually_added=False)
        self.assertTrue(self.listed(self.member))

    def test_still_in_the_auction(self):
        """Direct links and naming the auction work: resolution keeps any row."""
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.auction.get_absolute_url()).status_code, 200)
        self.assertIn(self.auction, command_palette._joined_auctions(self.member))
        auction, problem = palette_actions.resolve_auction(self.member, self.auction.slug)
        self.assertEqual(auction, self.auction)
        self.assertFalse(problem)
        self.assertIn(self.auction, self.member.userdata.available_auctions_to_submit_lots)

    def test_palette_lists_follow_promotion(self):
        self.assertNotIn(self.auction, palette_actions.live_auctions(self.member))
        self.assertNotIn(self.auction, palette_actions._my_auctions(self.member))
        self.assertIn(self.auction, palette_actions._my_auctions(self.officer))
        self.promote()
        self.assertIn(self.auction, palette_actions.live_auctions(self.member))
        self.assertIn(self.auction, palette_actions._my_auctions(self.member))

    def test_auctions_not_managed_through_the_club_are_unchanged(self):
        self.auction.manage_users_through_club = ""
        self.auction.save()
        AuctionTOS.objects.filter(auction=self.auction).delete()
        hand_added = AuctionTOS.objects.create(
            auction=self.auction, user=self.member, pickup_location=self.location, manually_added=True
        )
        self.assertTrue(listed_rows(self.member).filter(pk=hand_added.pk).exists())
        self.assertTrue(self.listed(self.member))
        # Club members' lists include their club's auctions, as before.
        hand_added.delete()
        self.assertIn(self.auction, palette_actions._my_auctions(self.member))
        # Officers aren't handed a club auction on /auctions/ they have no part in.
        self.assertFalse(self.listed(self.officer))

    def test_buying_default_and_lot_filter(self):
        self.assertNotIn(self.auction, _recent_auctions(self.member))
        self.assertNotIn(self.auction, LotFilter(user=self.member).possibleAuctions)
        self.promote()
        self.assertIn(self.auction, _recent_auctions(self.member))
        self.assertIn(self.auction, LotFilter(user=self.member).possibleAuctions)

    def test_lot_form_dropdown_hides_it_but_page_and_post_still_work(self):
        form = CreateLotForm(user=self.member, auction=None, cloned_from=None)
        self.assertNotIn(self.auction, form.fields["auction"].queryset)
        from_page = CreateLotForm(user=self.member, auction=self.auction, cloned_from=None)
        self.assertIn(self.auction, from_page.fields["auction"].queryset)
        bound = CreateLotForm({"auction": self.auction.pk}, user=self.member, auction=None, cloned_from=None)
        self.assertIn(self.auction, bound.fields["auction"].queryset)

    def test_listed_rows(self):
        self.assertFalse(listed_rows(self.member).exists())
        self.assertTrue(listed_rows(self.officer).exists())

    def test_merge_keeps_a_join(self):
        joined = AuctionTOS.objects.create(
            auction=self.auction,
            pickup_location=self.location,
            name="Member again",
            email="member-two@example.com",
            manually_added=False,
        )
        self.row.merge_duplicate(joined)
        self.row.refresh_from_db()
        self.assertFalse(self.row.manually_added)

    def test_page_offers_join_and_joining_lists_it(self):
        self.client.force_login(self.member)
        response = self.client.get(self.auction.get_absolute_url())
        self.assertContains(response, "Join auction")
        self.assertFalse(response.context.get("joined"))

    def test_assistant_still_finds_the_only_meeting(self):
        auction, problem = palette_actions.resolve_auction(self.member, "")
        self.assertEqual(auction, self.auction)
        self.assertFalse(problem)

    def test_a_win_puts_it_on_buying(self):
        Lot.objects.create(lot_name="Pleco", auction=self.auction, auctiontos_winner=self.row, quantity=1)
        Invoice.objects.filter(auctiontos_user=self.row).delete()
        self.assertIn(self.auction, _recent_auctions(self.member))
        self.assertFalse(listed_rows(self.member).exists())

    def test_rebuilding_from_the_club_keeps_joins(self):
        from auctions.forms import AuctionEditForm

        AuctionTOS.objects.filter(pk=self.row.pk).update(manually_added=False, confirm_email_sent=True)
        AuctionEditForm._rebuild_auctiontos_from_club(self.auction)
        row = AuctionTOS.objects.get(auction=self.auction, user=self.member)
        self.assertFalse(row.manually_added)
        self.assertTrue(row.confirm_email_sent)
        self.assertTrue(AuctionTOS.objects.get(auction=self.auction, user=self.officer).manually_added)

    def test_palette_search_finds_the_exact_title(self):
        from django.test import RequestFactory

        def found(q):
            request = RequestFactory().get("/")
            request.user = self.member
            return [
                item["title"]
                for group in command_palette.search(request, q)
                if group["label"] == "Auctions"
                for item in group["items"]
            ]

        self.assertIn("January meeting", found("january meeting"))
        self.assertNotIn("January meeting", found("January"))
