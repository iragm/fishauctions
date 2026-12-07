"""The club Discord link: straight into the server for a visitor who has joined, the invite otherwise."""

import secrets
import time
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from auctions import club_discord
from auctions.models import Club, ClubSite

DOMAIN = "auction.test"
INVITE = "https://discord.gg/exampleinvite"
ON = {"DISCORD_OAUTH_CLIENT_SECRET": "secret", "DISCORD_BOT_CLIENT_ID": "12345", "SITE_DOMAIN": DOMAIN}


def _response(payload, status=200):
    fake = mock.Mock(status_code=status)
    fake.json.return_value = payload
    return fake


@override_settings(**ON)
class ClubDiscordTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(
            name="Example Discord Club", discord_server_id="987", discord_invite_link=INVITE, site_enabled=True
        )
        self.url = reverse("club_discord_go", kwargs={"slug": self.club.slug})

    def _connect_with(self, guilds, next_url=None):
        next_url = next_url or self.url
        response = self.client.get(reverse("discord_connect"), {"next": next_url})
        state = parse_qs(urlsplit(response["Location"]).query)["state"][0]
        with (
            mock.patch("auctions.club_discord.requests.post", return_value=_response({"access_token": "t"})),
            mock.patch(
                "auctions.club_discord.requests.get",
                side_effect=[_response({"id": "55"}), _response([{"id": g} for g in guilds])],
            ),
        ):
            return self.client.get(reverse("discord_callback"), {"code": "c", "state": state})

    def test_feature_off_goes_to_raw_invite(self):
        with override_settings(DISCORD_OAUTH_CLIENT_SECRET=""):
            self.assertRedirects(self.client.get(self.url), INVITE, fetch_redirect_response=False)
            self.assertEqual(club_discord.site_link(self.club), INVITE)

    def test_club_without_server_id_is_off(self):
        Club.objects.filter(pk=self.club.pk).update(discord_server_id="")
        self.club.refresh_from_db()
        self.assertFalse(club_discord.enabled_for(self.club))
        self.assertRedirects(self.client.get(self.url), INVITE, fetch_redirect_response=False)

    def test_connect_stores_state_and_goes_to_discord(self):
        response = self.client.get(reverse("discord_connect"), {"next": self.url})
        parts = urlsplit(response["Location"])
        self.assertEqual(parts.netloc, "discord.com")
        query = parse_qs(parts.query)
        self.assertEqual(query["scope"], ["identify guilds"])
        self.assertEqual(query["state"][0], self.client.session[club_discord.STATE_KEY]["state"])
        self.assertNotIn("secret", response["Location"])

    def test_unknown_visitor_is_sent_to_connect(self):
        response = self.client.get(self.url)
        self.assertEqual(urlsplit(response["Location"]).path, reverse("discord_connect"))

    def test_callback_with_bad_state_is_rejected(self):
        self.client.get(reverse("discord_connect"), {"next": self.url})
        with mock.patch("auctions.club_discord.requests.post") as post:
            response = self.client.get(reverse("discord_callback"), {"code": "c", "state": "wrong"})
        self.assertEqual(response.status_code, 400)
        post.assert_not_called()
        self.assertNotIn(club_discord.SESSION_KEY, self.client.session)

    def test_callback_without_state_is_rejected(self):
        self.assertEqual(self.client.get(reverse("discord_callback"), {"code": "c"}).status_code, 400)

    def test_joined_visitor_goes_to_the_server(self):
        response = self._connect_with(["1", "987"])
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertRedirects(
            self.client.get(self.url), "https://discord.com/channels/987", fetch_redirect_response=False
        )
        stored = self.client.session[club_discord.SESSION_KEY]
        self.assertEqual(stored["guilds"], ["1", "987"])
        self.assertNotIn("t", stored)

    def test_not_joined_gets_invite_and_banner_flag(self):
        self._connect_with(["1"])
        self.assertRedirects(self.client.get(self.url), INVITE, fetch_redirect_response=False)
        request = RequestFactory().get("/")
        request.session = self.client.session
        self.assertFalse(club_discord.joined(request, self.club))
        self.assertEqual(club_discord.banner_for(request, self.club)["url"], INVITE)

    def test_no_banner_when_joined_or_unknown(self):
        request = RequestFactory().get("/")
        request.session = {}
        self.assertIsNone(club_discord.banner_for(request, self.club))
        club_discord.remember(request, "55", ["987"])
        self.assertIsNone(club_discord.banner_for(request, self.club))

    def test_stale_list_is_ignored(self):
        request = RequestFactory().get("/")
        request.session = {
            club_discord.SESSION_KEY: {"user": "1", "guilds": ["987"], "at": int(time.time()) - 13 * 3600}
        }
        self.assertIsNone(club_discord.joined(request, self.club))

    def test_discord_error_falls_back_to_invite_without_looping(self):
        response = self.client.get(reverse("discord_connect"), {"next": self.url})
        state = parse_qs(urlsplit(response["Location"]).query)["state"][0]
        with mock.patch("auctions.club_discord.requests.post", return_value=_response({}, 500)):
            self.client.get(reverse("discord_callback"), {"code": "c", "state": state})
        self.assertRedirects(self.client.get(self.url), INVITE, fetch_redirect_response=False)

    def test_next_rejects_foreign_hosts(self):
        request = RequestFactory().get("/")
        for bad in ("https://evil.example.org/x", "//evil.example.org", "/\\evil.example.org", "javascript:alert(1)"):
            self.assertEqual(club_discord.safe_next(request, bad), "/", bad)
        self.assertEqual(club_discord.safe_next(request, "/clubs/x/"), "/clubs/x/")

    def test_next_allows_a_club_site_host(self):
        # A fresh name each run: the host lookup is cached, and the cache outlives the test database.
        site = ClubSite.objects.create(club=self.club, subdomain=f"discord{secrets.token_hex(4)}")
        request = RequestFactory().get("/")
        url = f"https://{site.subdomain}.{DOMAIN}/page/"
        self.assertEqual(club_discord.safe_next(request, url), url)

    def test_an_invite_off_discord_is_never_a_redirect(self):
        Club.objects.filter(pk=self.club.pk).update(discord_invite_link="https://example.org/join")
        self.club.refresh_from_db()
        self.assertEqual(club_discord.site_link(self.club), "https://example.org/join")
        self.assertEqual(urlsplit(self.client.get(self.url)["Location"]).path, f"/clubs/{self.club.slug}/")
        for invite in ("/accounts/logout/", "https://discord.gg.example.org/x", "https://user@discord.gg/x"):
            self.assertEqual(club_discord.on_discord(invite), "", invite)
        for invite in ("https://Discord.gg/abc", "http://discord.gg/abc", "https://discord.gg:443/abc"):
            self.assertEqual(club_discord.on_discord(invite), "https://discord.gg/abc", invite)

    def test_site_link_points_at_main_site_when_on(self):
        self.assertIn(f"/clubs/{self.club.slug}/discord/go/", club_discord.site_link(self.club))
        self.assertTrue(club_discord.site_link(self.club).startswith("http"))


@override_settings(**ON)
class ClubDiscordAcrossHostsTests(TestCase):
    def test_a_club_website_knows_what_the_main_site_learned_for_the_same_account(self):
        from django.contrib.auth.models import User
        from django.contrib.sessions.backends.db import SessionStore

        club = Club.objects.create(name="Example Hosts Club", discord_server_id="987", discord_invite_link=INVITE)
        user = User.objects.create_user(username="hosts_member", password="x", email="hm@example.com")
        main = RequestFactory().get("/")
        main.user, main.session = user, SessionStore()
        club_discord.remember(main, "55", ["111"])
        elsewhere = RequestFactory().get("/", HTTP_HOST=f"club.{DOMAIN}")
        elsewhere.user, elsewhere.session = user, SessionStore()
        self.assertIs(club_discord.joined(elsewhere, club), False)
        self.assertEqual(club_discord.banner_for(elsewhere, club)["url"], INVITE)
        club_discord.remember(main, "55", ["987"])
        self.assertIs(club_discord.joined(elsewhere, club), True)


@override_settings(**ON)
class ClubDiscordCrawlerTests(TestCase):
    def test_a_crawler_is_sent_to_the_invite_and_starts_no_sign_in(self):
        club = Club.objects.create(name="Example Crawled Club", discord_server_id="987", discord_invite_link=INVITE)
        response = self.client.get(
            reverse("club_discord_go", kwargs={"slug": club.slug}), HTTP_USER_AGENT="Googlebot/2.1"
        )
        self.assertEqual(response["Location"], INVITE)
