"""A member leaving their club from the club page: who may, and what happens to the auction rows."""

import datetime

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from auctions import palette_actions
from auctions.models import Auction, AuctionTOS, Club, ClubHistory, ClubMember, Invoice, PickupLocation
from auctions.services import leave_club, leave_club_problem
from auctions.views.base import _upsert_clubmember_shadow_tos


@override_settings(SINGLE_CLUB_MODE=False)
class LeaveClubTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("lc_admin", "lc_admin@example.com", "pw")
        self.user = User.objects.create_user("lc_member", "lc_member@example.com", "pw")
        self.club = Club.objects.create(name="Leaving Club", allow_joining=True)
        self.admin_member = ClubMember.objects.create(
            club=self.club, user=self.admin, name="Admin", permission_admin=True
        )
        self.member = ClubMember.objects.create(club=self.club, user=self.user, name="Member", email=self.user.email)
        self.url = reverse("club_leave", kwargs={"slug": self.club.slug})
        self.page = reverse("club_detail", kwargs={"slug": self.club.slug})
        self.client.force_login(self.user)

    def make_managed_auction(self, title="Managed"):
        now = timezone.now()
        auction = Auction.objects.create(
            created_by=self.admin,
            title=title,
            club=self.club,
            manage_users_through_club="all",
            date_start=now + datetime.timedelta(days=3),
            date_end=now + datetime.timedelta(days=4),
        )
        auction.save()
        if not auction.location_qs.exists():
            PickupLocation.objects.create(auction=auction, name="Hall", pickup_time=auction.date_start)
        return auction

    def copied_auction(self, title="Copied"):
        now = timezone.now()
        auction = Auction.objects.create(
            created_by=self.admin,
            title=title,
            club=self.club,
            date_start=now + datetime.timedelta(days=3),
            date_end=now + datetime.timedelta(days=4),
        )
        auction.save()
        return auction

    def row_in(self, auction, manually_added):
        location = PickupLocation.objects.filter(auction=auction).first() or PickupLocation.objects.create(
            auction=auction, name="Hall", pickup_time=auction.date_start
        )
        return AuctionTOS.objects.create(
            auction=auction,
            user=self.user,
            pickup_location=location,
            name="Member",
            email=self.user.email,
            manually_added=manually_added,
        )

    def shadow(self, auction):
        return AuctionTOS.objects.filter(auction=auction, clubmember=self.member).first()

    def messages_of(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    # --- the page ------------------------------------------------------------------------

    def test_the_member_sees_a_leave_button_beside_their_membership(self):
        self.assertContains(self.client.get(self.page), "Leave club")

    def test_a_visitor_and_somebody_viewing_by_link_do_not(self):
        self.client.logout()
        self.assertNotContains(self.client.get(self.page), "Leave club")
        self.client.force_login(self.admin)
        response = self.client.get(self.page, {"user": str(self.member.uuid)})
        self.assertNotContains(response, "Leave club")

    # --- leaving -------------------------------------------------------------------------

    def test_leaving_removes_the_membership(self):
        response = self.client.post(self.url)
        self.assertRedirects(response, self.page, fetch_redirect_response=False)
        self.member.refresh_from_db()
        self.assertTrue(self.member.is_deleted)
        self.assertTrue(ClubHistory.objects.filter(club=self.club, action__contains="left the club").exists())
        self.assertNotContains(self.client.get(self.page), "Leave club")

    def test_a_paid_up_member_cannot_leave(self):
        self.member.membership_expiration_date = timezone.localdate() + datetime.timedelta(days=30)
        self.member.save()
        response = self.client.post(self.url)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_deleted)
        self.assertIn("paid up", self.messages_of(response)[0])

    def test_an_expired_membership_can_leave(self):
        self.member.membership_expiration_date = timezone.localdate() - datetime.timedelta(days=1)
        self.member.save()
        self.client.post(self.url)
        self.member.refresh_from_db()
        self.assertTrue(self.member.is_deleted)

    def test_the_only_admin_check_locks_the_other_admins(self):
        from django.db import transaction

        with transaction.atomic():
            self.assertEqual(leave_club_problem(self.admin_member, lock=True), "only_admin")
            self.assertEqual(leave_club_problem(self.member, lock=True), "")
            ClubMember.objects.create(club=self.club, name="Second", permission_admin=True)
            self.assertEqual(leave_club_problem(self.admin_member, lock=True), "")

    def test_the_only_admin_cannot_leave(self):
        self.client.force_login(self.admin)
        response = self.client.post(self.url)
        self.admin_member.refresh_from_db()
        self.assertFalse(self.admin_member.is_deleted)
        self.assertIn("only admin", self.messages_of(response)[0])
        self.assertEqual(leave_club_problem(self.admin_member), "only_admin")

    def test_it_only_ever_leaves_the_signed_in_users_own_club_and_membership(self):
        other = Club.objects.create(name="Other Club")
        ClubMember.objects.create(club=other, user=self.admin, name="Admin elsewhere")
        self.client.post(reverse("club_leave", kwargs={"slug": other.slug}))
        self.assertFalse(ClubMember.objects.get(club=other, user=self.admin).is_deleted)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_deleted)

    def test_it_is_post_only_and_needs_a_login(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        self.assertEqual(self.client.post(self.url).status_code, 302)
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_deleted)

    def test_leaving_twice_is_harmless(self):
        self.assertEqual(leave_club(self.member), "")
        self.assertEqual(leave_club(self.member), "")

    # --- the rows in club-managed auctions -------------------------------------------------

    def test_the_rows_the_membership_made_go(self):
        auction = self.make_managed_auction()
        _upsert_clubmember_shadow_tos(auction, self.member)
        self.assertIsNotNone(self.shadow(auction))
        self.client.post(self.url)
        self.assertIsNone(self.shadow(auction))

    def test_a_shadow_row_goes_even_though_it_says_it_was_added_by_hand(self):
        auction = self.make_managed_auction()
        _upsert_clubmember_shadow_tos(auction, self.member)
        self.assertTrue(self.shadow(auction).manually_added)
        leave_club(self.member)
        self.assertIsNone(self.shadow(auction))

    def test_a_row_the_club_added_by_hand_stays_and_so_does_one_they_joined_themselves(self):
        auction = self.copied_auction()
        by_hand = self.row_in(auction, manually_added=True)
        auction2 = self.copied_auction("Second")
        joined = self.row_in(auction2, manually_added=False)
        AuctionTOS.objects.filter(pk__in=[by_hand.pk, joined.pk]).update(clubmember=None)
        leave_club(self.member)
        self.assertTrue(AuctionTOS.objects.filter(pk=by_hand.pk).exists())
        # Their own sign-up is theirs, not the membership's.
        self.assertTrue(AuctionTOS.objects.filter(pk=joined.pk).exists())

    def test_a_linked_row_that_nobody_added_by_hand_goes(self):
        auction = self.copied_auction()
        linked = self.row_in(auction, manually_added=False)
        AuctionTOS.objects.filter(pk=linked.pk).update(clubmember=self.member)
        leave_club(self.member)
        self.assertFalse(AuctionTOS.objects.filter(pk=linked.pk).exists())

    def test_a_row_with_an_invoice_stays(self):
        auction = self.make_managed_auction()
        _upsert_clubmember_shadow_tos(auction, self.member)
        tos = self.shadow(auction)
        Invoice.objects.get_or_create(auction=auction, auctiontos_user=tos)
        self.client.post(self.url)
        self.assertIsNotNone(self.shadow(auction))

    def test_a_sign_up_the_person_made_themselves_stays_even_in_a_managed_auction(self):
        auction = self.make_managed_auction()
        location = PickupLocation.objects.filter(auction=auction).first()
        row = AuctionTOS.objects.create(
            auction=auction, user=self.user, pickup_location=location, name="Member", email=self.user.email
        )
        AuctionTOS.objects.filter(pk=row.pk).update(clubmember=None)
        leave_club(self.member)
        self.assertTrue(AuctionTOS.objects.filter(pk=row.pk).exists())

    def test_other_people_and_other_clubs_rows_are_untouched(self):
        auction = self.make_managed_auction()
        _upsert_clubmember_shadow_tos(auction, self.member)
        AuctionTOS.objects.create(
            auction=auction,
            user=self.admin,
            clubmember=self.admin_member,
            pickup_location=auction.location_qs.first(),
            name="Admin",
            manually_added=True,
        )
        self.client.post(self.url)
        self.assertTrue(AuctionTOS.objects.filter(auction=auction, clubmember=self.admin_member).exists())
        self.assertFalse(AuctionTOS.objects.filter(auction=auction, clubmember=self.member).exists())

    def test_a_row_with_activity_stays_whoever_made_it(self):
        auction = self.copied_auction()
        row = self.row_in(auction, manually_added=False)
        AuctionTOS.objects.filter(pk=row.pk).update(checked_in=timezone.now())
        leave_club(self.member)
        self.assertTrue(AuctionTOS.objects.filter(pk=row.pk).exists())

    def test_rows_in_other_clubs_auctions_are_not_touched(self):
        other_club = Club.objects.create(name="Elsewhere")
        now = timezone.now()
        auction = Auction.objects.create(
            created_by=self.admin,
            title="Elsewhere auction",
            club=other_club,
            date_start=now + datetime.timedelta(days=3),
            date_end=now + datetime.timedelta(days=4),
        )
        row = self.row_in(auction, manually_added=False)
        leave_club(self.member)
        self.assertTrue(AuctionTOS.objects.filter(pk=row.pk).exists())

    # --- the assistant -------------------------------------------------------------------------

    def run_action(self, params=None, user=None):
        request = RequestFactory().post("/")
        request.user = user or self.user
        request.palette_page = {}
        return palette_actions.run_action(request, "leave_club", params or {})

    def test_the_assistant_can_leave_for_the_user(self):
        result = self.run_action({"club": "Leaving Club"})
        self.assertTrue(result["ok"], result)
        self.member.refresh_from_db()
        self.assertTrue(self.member.is_deleted)

    def test_the_assistant_gets_the_same_refusal(self):
        self.member.membership_expiration_date = timezone.localdate() + datetime.timedelta(days=30)
        self.member.save()
        result = self.run_action({"club": "Leaving Club"})
        self.assertIn("paid up", result["error"])

    def test_the_assistant_asks_which_club_when_there_are_several(self):
        other = Club.objects.create(name="Second Club")
        ClubMember.objects.create(club=other, user=self.user, name="Member")
        result = self.run_action()
        self.assertTrue(result.get("needs_input") or result.get("options") or "Which club" in str(result))
        self.member.refresh_from_db()
        self.assertFalse(self.member.is_deleted)

    def test_somebody_with_no_membership_is_told_so(self):
        stranger = User.objects.create_user("lc_stranger", "lc_stranger@example.com", "pw")
        self.assertIn("error", self.run_action({"club": "Leaving Club"}, user=stranger))
