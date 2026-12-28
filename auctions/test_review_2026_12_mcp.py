"""Regression tests from the 2026-12 review of the MCP, palette and library slice."""

import datetime
import hashlib

from django.contrib.auth.models import User
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from auctions import command_palette
from auctions.mcp import auth as mcp_auth
from auctions.models import AuctionTOS, Club, ClubMember
from auctions.tests import StandardTestCase


class PeopleSearchStaysWithinWhoRunsTheAuctionTests(StandardTestCase):
    """The palette's people search shows bidders' emails, so it follows ``Auction.permission_check``:
    a club member who may only view the member list doesn't see the club's auctions' bidders."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.club = Club.objects.create(name="Review Club")
        cls.online_auction.club = cls.club
        cls.online_auction.save()
        cls.viewer = User.objects.create_user(username="club_viewer", password="testpassword")
        ClubMember.objects.create(club=cls.club, user=cls.viewer, permission_view=True)
        cls.runner = User.objects.create_user(username="club_runner", password="testpassword")
        ClubMember.objects.create(club=cls.club, user=cls.runner, permission_manage_auctions=True)
        AuctionTOS.objects.create(
            auction=cls.online_auction,
            pickup_location=cls.location,
            name="Zebedee Typed-In",
            email="zebedee@example.com",
            bidder_number="777",
        )

    def test_view_only_member_sees_no_bidders(self):
        self.assertEqual(command_palette._auctiontos_search_items(self.viewer, "Zebedee"), [])

    def test_someone_who_runs_the_clubs_auctions_does(self):
        found = command_palette._auctiontos_search_items(self.runner, "Zebedee")
        self.assertEqual([item["title"] for item in found], ["Zebedee Typed-In"])


class OAuthTokenLookupTests(StandardTestCase):
    """``/mcp/`` finds an OAuth token by its indexed checksum, and still refuses a wrong one."""

    def setUp(self):
        super().setUp()
        from oauth2_provider.models import get_access_token_model, get_application_model

        application = get_application_model().objects.create(
            name="Review client",
            client_type="public",
            authorization_grant_type="authorization-code",
            redirect_uris="https://example.com/callback",
        )
        self.token = get_access_token_model().objects.create(
            user=self.user,
            application=application,
            token="review-token-1",
            scope="read write",
            expires=timezone.now() + datetime.timedelta(hours=1),
        )

    def _request(self, raw):
        return RequestFactory().post("/mcp/", HTTP_AUTHORIZATION=f"Bearer {raw}")

    def test_checksum_is_what_is_stored(self):
        self.assertEqual(self.token.token_checksum, hashlib.sha256(b"review-token-1").hexdigest())

    def test_token_is_found(self):
        credential = mcp_auth.authenticate(self._request("review-token-1"))
        self.assertIsInstance(credential, mcp_auth.Credential)
        self.assertEqual(credential.user.pk, self.user.pk)
        self.assertTrue(credential.writes)

    def test_wrong_token_is_not(self):
        self.assertIsNone(mcp_auth.authenticate(self._request("review-token-2")))


class LibrarySearchWithNoMatchesTests(StandardTestCase):
    """No hits, no written-answer card: it could only repeat "nothing matches"."""

    def test_no_answer_card_without_hits(self):
        self.client.login(username=self.user.username, password="testpassword")
        response = self.client.get(reverse("library_search"), {"q": "nonexistentwordzzz"})
        self.assertContains(response, "Nothing in the library matches that.", count=1)
        self.assertNotContains(response, reverse("library_answer"))


class ConnectFormTakesOnlyNumbersTests(StandardTestCase):
    """A key or connection number that ``isdigit`` but isn't a number is ignored, not a 500."""

    def test_unicode_digit_is_ignored(self):
        self.client.login(username=self.user.username, password="testpassword")
        for field in ("revoke", "disconnect"):
            response = self.client.post(reverse("user_api_keys"), {field: "\u00b2"})
            self.assertEqual(response.status_code, 302, field)
