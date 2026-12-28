"""Regression tests for the 2026-12-25 review of the species pages, the speaker directory and the mobile API."""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from rest_framework_simplejwt.tokens import RefreshToken

from auctions import species_admin
from auctions.models import Auction, Club, ClubMember, Speaker, Species
from auctions.tests import StandardTestCase

CONTACT_HEADING = 'small">Contact</h6>'


def _bearer(user):
    return {"HTTP_AUTHORIZATION": f"Bearer {RefreshToken.for_user(user).access_token}"}


class SpeakerContactHeadingTests(TestCase):
    """A signed-in viewer who may not see a typed-in speaker's email and phone gets no empty Contact heading."""

    def setUp(self):
        nec_club = Club.objects.create(name="Council Club", is_nec_club=True)
        self.officer = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=nec_club, user=self.officer, name="Officer", permission_view=True)
        self.outsider = User.objects.create_user("outsider", "outsider@example.com", "pw")
        adder = User.objects.create_user("adder", "adder@example.com", "pw")
        self.speaker = Speaker.objects.create(name="Talker, Terry", email="terry@example.com", created_by=adder)
        self.url = reverse("speaker_detail", kwargs={"slug": self.speaker.slug})

    def _get(self, user=None):
        client = Client()
        if user:
            client.force_login(user)
        return client.get(self.url)

    def test_a_signed_in_viewer_kept_from_the_email_sees_no_heading(self):
        response = self._get(self.outsider)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, CONTACT_HEADING)
        self.assertNotContains(response, "terry@example.com")

    def test_a_signed_out_viewer_is_offered_sign_in(self):
        response = self._get()
        self.assertContains(response, CONTACT_HEADING)
        self.assertContains(response, "Sign in to see how to reach them.")

    def test_an_nec_officer_sees_the_email(self):
        response = self._get(self.officer)
        self.assertContains(response, CONTACT_HEADING)
        self.assertContains(response, "terry@example.com")

    def test_a_website_still_shows_the_heading(self):
        Speaker.objects.filter(pk=self.speaker.pk).update(website="https://example.com/")
        response = self._get(self.outsider)
        self.assertContains(response, CONTACT_HEADING)
        self.assertContains(response, "https://example.com/")


class SpeakerNoAccessWordingTests(TestCase):
    def test_tagging_is_not_said_to_be_for_nec_clubs(self):
        """Tagging is open to anyone signed in, so the no-access page doesn't say otherwise."""
        user = User.objects.create_user("plain", "plain@example.com", "pw")
        client = Client()
        client.force_login(user)
        response = client.get(reverse("speaker_add"))
        self.assertEqual(response.status_code, 403)
        self.assertNotContains(response, "Northeast Council", status_code=403)
        self.assertContains(response, reverse("speaker_add_self"), status_code=403)


class MobileLabelPermissionMemoTests(StandardTestCase):
    """A print run checks the caller's admin rights once per auction, not once per lot."""

    def test_labels_printed_checks_each_auction_once(self):
        lots = [self.lot.pk, self.lotB.pk, self.lotC.pk]
        original = Auction.permission_check
        with patch.object(Auction, "permission_check", autospec=True, side_effect=original) as check:
            response = self.client.post(
                reverse("mobile-labels-printed"),
                {"lots": lots},
                content_type="application/json",
                **_bearer(self.admin_user),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"marked": 3, "failed": 0})
        self.assertEqual(check.call_count, 1)

    def test_a_stranger_is_still_refused_every_lot(self):
        stranger = User.objects.create_user(username="stranger", password="x")
        response = self.client.post(
            reverse("mobile-labels-printed"),
            {"lots": [self.lot.pk, self.lotB.pk]},
            content_type="application/json",
            **_bearer(stranger),
        )
        self.assertEqual(response.json(), {"marked": 0, "failed": 0})


class SpeciesDuplicatePairsQueryTests(TestCase):
    def test_the_other_half_comes_with_who_added_it(self):
        first_adder = User.objects.create_user("first", "first@example.com", "pw")
        second_adder = User.objects.create_user("second", "second@example.com", "pw")
        one = Species.objects.create(genus="Testgenus", species="alpha", source="admin", added_by=first_adder)
        other = Species.objects.create(genus="Testgenus", species="beta", source="admin", added_by=second_adder)
        Species.objects.filter(pk=one.pk).update(possible_duplicate=other)
        Species.objects.filter(pk=other.pk).update(possible_duplicate=one)
        pairs = species_admin.duplicate_pairs()
        self.assertEqual(len(pairs), 1)
        with self.assertNumQueries(0):
            names = {pairs[0]["species"].added_by.username, pairs[0]["other"].added_by.username}
        self.assertEqual(names, {"first", "second"})
