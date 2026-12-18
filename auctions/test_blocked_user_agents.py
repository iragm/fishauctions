"""BlockedUserAgent's 403, and the page view beacon on a club website for another club's auction."""

from unittest import mock

from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from auctions.models import Auction, BlockedUserAgent, Club, PageView
from auctions.test_club_sites import ClubSiteCase

# Its own string: parallel workers share one Redis, so a stock browser's would leak into their tests.
SCRAPER = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) BlockedUserAgentTests/1.0"


class BlockedUserAgentTests(ClubSiteCase):
    def setUp(self):
        super().setUp()
        BlockedUserAgent.forget()
        self.addCleanup(BlockedUserAgent.forget)

    def main(self, path, client=None, **extra):
        return (client or self.client).get(path, HTTP_USER_AGENT=SCRAPER, **extra)

    def on_club(self, path, client=None, **extra):
        return self.get(path, client, HTTP_USER_AGENT=SCRAPER, **extra)

    def test_nothing_is_blocked_until_a_row_says_so_and_a_delete_lifts_it(self):
        self.assertNotEqual(self.main("/about/").status_code, 403)
        row = BlockedUserAgent.objects.create(user_agent=f" {SCRAPER} ")
        response = self.main("/about/")
        self.assertEqual(response.status_code, 403)
        self.assertContains(response, 'href="/login/"', status_code=403)
        self.assertContains(self.on_club("/"), 'href="/a/login/"', status_code=403)
        # A different string, even one letter, is somebody else.
        self.assertNotEqual(self.client.get("/about/", HTTP_USER_AGENT=SCRAPER + "x").status_code, 403)
        row.delete()
        self.assertNotEqual(self.main("/about/").status_code, 403)

    def test_a_club_sites_block_leaves_the_main_site_alone(self):
        BlockedUserAgent.objects.create(user_agent=SCRAPER, club_sites_only=True)
        self.assertEqual(self.on_club("/").status_code, 403)
        self.assertEqual(self.on_club("/a/api/lots/get_recommended/").status_code, 403)
        self.assertNotEqual(self.main("/about/").status_code, 403)

    def test_members_sign_in_pages_posts_and_token_clients_are_never_turned_away(self):
        BlockedUserAgent.objects.create(user_agent=SCRAPER)
        for path in ("/login/", "/login", "/signup/", "/3rdparty/signup/", "/mcp/", "/api/v1/clubs/x/"):
            with self.subTest(path=path):
                self.assertNotEqual(self.main(path).status_code, 403)
        for path in ("/a/login/", "/sso/callback/"):
            with self.subTest(path=path):
                self.assertNotEqual(self.on_club(path).status_code, 403)
        self.assertNotEqual(self.main("/about/", HTTP_AUTHORIZATION="Bearer x").status_code, 403)
        self.assertNotEqual(self.client.post("/about/", HTTP_USER_AGENT=SCRAPER).status_code, 403)
        member = Client()
        member.force_login(self.member)
        self.assertNotEqual(self.main("/about/", member).status_code, 403)
        self.assertNotEqual(self.on_club("/", member).status_code, 403)

    def test_redis_and_the_database_being_down_block_nobody(self):
        BlockedUserAgent.objects.create(user_agent=SCRAPER)
        BlockedUserAgent.forget()
        with (
            mock.patch("auctions.models.cache.get", side_effect=ConnectionError),
            mock.patch("auctions.models.cache.set", side_effect=ConnectionError),
        ):
            self.assertEqual(self.main("/about/").status_code, 403)
        BlockedUserAgent.forget()
        with (
            mock.patch("auctions.models.cache.get", side_effect=ConnectionError),
            mock.patch.object(BlockedUserAgent.objects, "values_list", side_effect=RuntimeError),
        ):
            self.assertEqual(BlockedUserAgent.blocked(), {})


class ClubHostPageViewTests(ClubSiteCase):
    def beacon(self, auction, client=None, referrer=""):
        return (client or self.client).post(
            "/a/api/pageview/",
            {"first_view": "true", "url": "/a/auctions/", "auction": auction.pk, "referrer": referrer},
            HTTP_HOST=self.host,
            HTTP_USER_AGENT=SCRAPER,
        )

    def auction(self, club):
        creator = User.objects.create_user(username=f"c{Auction.objects.count()}", password="pw")
        return Auction.objects.create(created_by=creator, title="Swap", club=club, date_start=timezone.now())

    def test_this_clubs_auction_counts_and_landing_on_another_clubs_does_not(self):
        own = self.auction(self.club)
        other = self.auction(Club.objects.create(name="Elsewhere Aquarium Society"))
        self.assertEqual(self.beacon(own).status_code, 200)
        self.assertEqual(PageView.objects.filter(auction=own).count(), 1)
        self.assertEqual(self.beacon(other).status_code, 200)
        self.assertEqual(self.beacon(other, referrer="https://search.example/").status_code, 200)
        self.assertFalse(PageView.objects.filter(auction=other).exists())

    def test_clicking_through_to_another_clubs_auction_from_the_clubs_site_counts(self):
        other = self.auction(None)
        self.beacon(other, referrer=f"https://{self.host}/a/auctions/")
        self.assertTrue(PageView.objects.filter(auction=other).exists())

    def test_a_signed_in_member_on_another_clubs_auction_still_counts(self):
        other = self.auction(None)
        member = Client()
        member.force_login(self.member)
        self.beacon(other, member)
        self.assertTrue(PageView.objects.filter(auction=other, user=self.member).exists())
