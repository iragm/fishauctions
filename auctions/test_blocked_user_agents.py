"""BlockedUserAgent's 403, and the page view beacon on a club website for another club's auction."""

from django.contrib.auth.models import User
from django.core.cache import cache
from django.test import Client
from django.utils import timezone

from auctions.crawlers import current_chrome_major
from auctions.models import Auction, BlockedUserAgent, Club, PageView
from auctions.test_club_sites import ClubSiteCase

SCRAPER = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{current_chrome_major()}.0.0.0 Safari/537.36"
)


class BlockedUserAgentTests(ClubSiteCase):
    def setUp(self):
        super().setUp()
        cache.delete(BlockedUserAgent.CACHE_KEY)
        self.addCleanup(cache.delete, BlockedUserAgent.CACHE_KEY)

    def main(self, path, client=None):
        return (client or self.client).get(path, HTTP_USER_AGENT=SCRAPER)

    def on_club(self, path, client=None):
        return self.get(path, client, HTTP_USER_AGENT=SCRAPER)

    def test_nothing_is_blocked_until_a_row_says_so_and_a_delete_lifts_it(self):
        self.assertNotEqual(self.main("/about/").status_code, 403)
        row = BlockedUserAgent.objects.create(user_agent=f" {SCRAPER} ")
        self.assertEqual(self.main("/about/").status_code, 403)
        self.assertEqual(self.on_club("/").status_code, 403)
        # A different string, even one letter, is somebody else.
        self.assertNotEqual(self.client.get("/about/", HTTP_USER_AGENT=SCRAPER + "x").status_code, 403)
        row.delete()
        self.assertNotEqual(self.main("/about/").status_code, 403)

    def test_a_club_sites_block_leaves_the_main_site_alone(self):
        BlockedUserAgent.objects.create(user_agent=SCRAPER, club_sites_only=True)
        self.assertEqual(self.on_club("/").status_code, 403)
        self.assertEqual(self.on_club("/a/api/pageview/").status_code, 403)
        self.assertNotEqual(self.main("/about/").status_code, 403)

    def test_members_and_the_sign_in_page_are_never_turned_away(self):
        BlockedUserAgent.objects.create(user_agent=SCRAPER)
        self.assertNotEqual(self.main("/login/").status_code, 403)
        member = Client()
        member.force_login(self.member)
        self.assertNotEqual(self.main("/about/", member).status_code, 403)
        self.assertNotEqual(self.on_club("/", member).status_code, 403)


class ClubHostPageViewTests(ClubSiteCase):
    def beacon(self, auction, client=None):
        return (client or self.client).post(
            "/a/api/pageview/",
            {"first_view": "true", "url": "/a/auctions/", "auction": auction.pk},
            HTTP_HOST=self.host,
            HTTP_USER_AGENT=SCRAPER,
        )

    def auction(self, club):
        creator = User.objects.create_user(username=f"c{Auction.objects.count()}", password="pw")
        return Auction.objects.create(created_by=creator, title="Swap", club=club, date_start=timezone.now())

    def test_this_clubs_auction_counts_and_another_clubs_does_not(self):
        own = self.auction(self.club)
        other = self.auction(Club.objects.create(name="Elsewhere Aquarium Society"))
        self.assertEqual(self.beacon(own).status_code, 200)
        self.assertEqual(PageView.objects.filter(auction=own).count(), 1)
        self.assertEqual(self.beacon(other).status_code, 200)
        self.assertFalse(PageView.objects.filter(auction=other).exists())

    def test_a_signed_in_member_on_another_clubs_auction_still_counts(self):
        other = self.auction(None)
        member = Client()
        member.force_login(self.member)
        self.beacon(other, member)
        self.assertTrue(PageView.objects.filter(auction=other, user=self.member).exists())
