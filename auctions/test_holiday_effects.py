from unittest import mock

from django.template import loader
from django.urls import reverse

from auctions.models import Auction, Club
from auctions.test_club_sites import ClubSiteCase
from auctions.tests import StandardTestCase

SCRIPT = "js/holiday_effects"


class HolidayEffectsOnOurPagesTests(StandardTestCase):
    def test_our_pages_load_it(self):
        self.assertContains(self.client.get(reverse("home")), SCRIPT)

    def test_not_in_the_app(self):
        response = self.client.get(reverse("home"), HTTP_USER_AGENT="Mozilla/5.0 FishAuctionsApp/1.0 (Flutter; iOS)")
        self.assertNotContains(response, SCRIPT)

    @mock.patch.object(Auction, "use_check_in_mode", new_callable=mock.PropertyMock, return_value=True)
    def test_not_on_the_auctioneers_live_pages(self, *_):
        # Quick check-in is for an in-person auction that belongs to a club.
        self.in_person_auction.club = Club.objects.create(name="Holiday test club")
        self.in_person_auction.save()
        self.client.login(username=self.admin_user.username, password="testpassword")
        for name in (
            "auction_lot_winners_dynamic",
            "auction_lot_queue",
            "auction_lot_queue_current_lot",
            "auction_self_check_in",
            "auction_quick_check_in",
            "auction_door_prizes",
        ):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, kwargs={"slug": self.in_person_auction.slug}))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, SCRIPT)


    def test_not_on_the_error_page(self):
        # Rendered with no request, so it can't tell a club's host or the app from ours.
        self.assertNotIn(SCRIPT, loader.get_template("500.html").render())


class HolidayEffectsOnClubSitesTests(ClubSiteCase):
    def test_not_on_a_clubs_own_site(self):
        response = self.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, SCRIPT)
