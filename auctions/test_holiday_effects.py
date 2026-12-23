from django.urls import reverse

from auctions.test_club_sites import ClubSiteCase
from auctions.tests import StandardTestCase

SCRIPT = "js/holiday_effects"


class HolidayEffectsOnOurPagesTests(StandardTestCase):
    def test_our_pages_load_it(self):
        self.assertContains(self.client.get(reverse("home")), SCRIPT)

    def test_not_in_the_app(self):
        response = self.client.get(reverse("home"), HTTP_USER_AGENT="Mozilla/5.0 FishAuctionsApp/1.0 (Flutter; iOS)")
        self.assertNotContains(response, SCRIPT)

    def test_not_on_the_auctioneers_live_pages(self):
        self.client.login(username=self.admin_user.username, password="testpassword")
        for name in ("auction_lot_winners_dynamic", "auction_lot_queue", "auction_self_check_in"):
            with self.subTest(name=name):
                response = self.client.get(reverse(name, kwargs={"slug": self.in_person_auction.slug}))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, SCRIPT)


class HolidayEffectsOnClubSitesTests(ClubSiteCase):
    def test_not_on_a_clubs_own_site(self):
        response = self.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, SCRIPT)
