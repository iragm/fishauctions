"""Regression tests for slices H and I of the 2026-12-25 fix list (MCP and AI; species, speakers, mobile)."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth.models import User
from django.template.loader import render_to_string
from django.test import RequestFactory, override_settings
from django.urls import NoReverseMatch, reverse
from rest_framework_simplejwt.tokens import RefreshToken

from auctions.models import (
    AgentProposal,
    Club,
    ClubMember,
    LotImage,
    MobileOfflineOp,
    Speaker,
    SpeakerClaim,
    SquareSeller,
    UserData,
)
from auctions.tests import StandardTestCase

TEMPLATES = Path(__file__).resolve().parent / "templates"


def _bearer(user):
    return {"HTTP_AUTHORIZATION": f"Bearer {RefreshToken.for_user(user).access_token}"}


class TriageHiCallLogTests(StandardTestCase):
    """r4: the MCP call log keeps argument keys but not people's names or addresses."""

    def test_personal_values_are_hidden_and_stable(self):
        from auctions.mcp.usage import loggable_arguments

        logged = loggable_arguments("find_person", {"query": "Somebody", "auction": "spring"})
        self.assertEqual(logged["auction"], "spring")
        self.assertNotIn("Somebody", logged["query"])
        self.assertTrue(logged["query"].startswith("[hidden "))
        # The same value gets the same stand-in, so a repeated call still reads as a repeat.
        self.assertEqual(logged, loggable_arguments("find_person", {"query": "Somebody", "auction": "spring"}))

    def test_personal_keys_on_any_tool_and_secrets_dropped(self):
        from auctions.mcp.usage import loggable_arguments

        logged = loggable_arguments("set_lot_winner", {"winner": "Somebody", "lot": "12"})
        self.assertNotIn("Somebody", logged["winner"])
        self.assertEqual(logged["lot"], "12")
        # ``name`` is only personal on the person tools.
        self.assertEqual(loggable_arguments("add_lot", {"name": "Guppy"})["name"], "Guppy")
        self.assertNotIn("code", loggable_arguments("set_gift_card_code", {"code": "secret"}))


class TriageHiRepeatWaitTests(StandardTestCase):
    """r79: a duplicate call holds a worker for seconds, not fifteen."""

    def test_wait_is_short(self):
        from auctions.mcp import tools

        self.assertLessEqual(tools.REPEAT_WAIT_SECONDS, 2)


class TriageHiPicturesTests(StandardTestCase):
    """r22: a non-ASCII digit in ``remove`` is not a 500, and Remove asks first."""

    def test_superscript_digit_is_not_a_crash(self):
        from auctions.views import DocumentPicturesView

        document = MagicMock(pk=1)
        document.get_absolute_url.return_value = "/library/1/"
        request = RequestFactory().post("/", {"remove": "²"})
        request.user = self.admin_user
        with patch.object(DocumentPicturesView, "_document", return_value=document):
            response = DocumentPicturesView.as_view()(request, pk=1, token="t")
        self.assertEqual(response.status_code, 400)
        document.pictures.filter.assert_not_called()

    def test_remove_asks_first(self):
        source = (TEMPLATES / "documents" / "pictures.html").read_text()
        self.assertIn('data-confirm="Remove this picture?"', source)
        self.assertIn('type="hidden" name="remove"', source)


class TriageHiProposalHistoryTests(StandardTestCase):
    """r119: the proposals history has a way back, and says when it's empty."""

    def test_empty_history(self):
        superuser = User.objects.create_superuser("triage_hi_super", "s@example.com", "pw")
        self.client.force_login(superuser)
        response = self.client.get(reverse("agent_proposals") + "?history=1")
        self.assertContains(response, "Hide history")
        self.assertContains(response, "Nothing decided yet.")
        response = self.client.get(reverse("agent_proposals"))
        self.assertNotContains(response, "Hide history")


class TriageHiAIUsageTests(StandardTestCase):
    """r120: no bar without a limit; the Ask button goes grey once the allowance is used up."""

    def test_no_bar_without_a_limit(self):
        html = render_to_string("ai/_usage.html", {"usage": {"limit": 0, "percent": 0, "over": False}})
        self.assertNotIn("progress", html)

    def test_bar_with_a_limit(self):
        html = render_to_string("ai/_usage.html", {"usage": {"limit": 100, "percent": 40, "over": False}})
        self.assertIn("progress", html)

    def test_used_up_swaps_in_a_disabled_button(self):
        html = render_to_string("ai/_usage.html", {"oob": True, "usage": {"limit": 100, "percent": 100, "over": True}})
        self.assertIn('id="ai-ask"', html)
        self.assertIn("disabled", html)


class TriageHiClubSquareTokenTests(StandardTestCase):
    """r2: the club's own Square token goes to its admins and money people, not any auction creator."""

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Triage hi club")
        self.club_seller = SquareSeller.objects.create(
            user=self.admin_user, club=self.club, square_merchant_id="CLUB_MID", access_token="club-tok"
        )
        self.online_auction.club = self.club
        self.online_auction.save()
        self.invoice = SimpleNamespace(auction=self.online_auction, club=None)

    def _allowed(self, user, seller):
        from auctions.mobile.services.payments import PaymentService

        with patch.object(PaymentService, "_get_seller_for_invoice", return_value=seller):
            return PaymentService._check_admin_access(self.invoice, user)

    def test_in_single_club_mode_an_auction_runner_without_club_permission_is_refused(self):
        self.assertTrue(self.online_auction.permission_check(self.user))
        self.assertEqual(self.club.effective_square_seller, self.club_seller)
        with override_settings(SINGLE_CLUB_MODE=True):
            self.assertFalse(self._allowed(self.user, self.club_seller))

    # Outside single-club mode, running the auction is enough (inside it, see test_triage_2026_12_hi).
    @override_settings(SINGLE_CLUB_MODE=False)
    def test_otherwise_whoever_runs_the_auction_can_charge(self):
        """Only club staff can attach an auction to a club there, so running it is permission enough."""
        self.assertTrue(self._allowed(self.user, self.club_seller))
        self.assertFalse(self._allowed(self.userB, self.club_seller))

    def test_money_manager_gets_it(self):
        ClubMember.objects.create(club=self.club, user=self.user, name="Treasurer", permission_money=True)
        self.assertTrue(self._allowed(self.user, self.club_seller))

    def test_creator_keeps_their_own_account(self):
        own = SquareSeller.objects.create(user=self.user, square_merchant_id="OWN_MID", access_token="own-tok")
        self.assertTrue(self._allowed(self.user, own))


class TriageHiLegacyGoogleAuthTests(StandardTestCase):
    """r16: the old Google-only app sign-in is gone; auth/social/ is the one the app uses."""

    def test_endpoint_is_gone(self):
        with self.assertRaises(NoReverseMatch):
            reverse("mobile-auth-google")
        self.assertEqual(self.client.post("/api/mobile/auth/google/", {"id_token": "x"}).status_code, 404)
        reverse("mobile-auth-social")


class TriageHiArObservationTests(StandardTestCase):
    """r17: only people in the auction (and its admins) move the AR pins."""

    def _post(self, user):
        from auctions.mobile.services import ar as ar_service

        with patch.object(ar_service, "ingest_observations", return_value=0) as ingest:
            response = self.client.post(
                reverse("mobile-ar-observations"),
                {"auction": self.online_auction.slug, "session_id": "s1", "frames": []},
                content_type="application/json",
                **_bearer(user),
            )
        return response, ingest

    def test_outsider_is_dropped(self):
        response, ingest = self._post(self.user_who_does_not_join)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json()["accepted"], 0)
        ingest.assert_not_called()

    def test_participant_is_recorded(self):
        _response, ingest = self._post(self.userB)
        ingest.assert_called_once()


class TriageHiSpeciesPhotoTests(StandardTestCase):
    """r18: the species page's photo honours the seller's "don't reuse my images"."""

    def test_opted_out_seller_photo_is_skipped(self):
        from auctions import species_stats
        from auctions.models import Lot

        self.lot.user = self.user
        self.lot.save()
        LotImage.objects.create(lot_number=self.lot, image_source="ACTUAL", cloudflare_image_id="cf-hi")
        lots = Lot.objects.filter(pk=self.lot.pk)
        UserData.objects.get_or_create(user=self.user)
        with (
            patch.object(species_stats, "lots_for", return_value=lots),
            patch.object(species_stats.cloudflare_images, "image_url", return_value="https://img/x"),
        ):
            UserData.objects.filter(user=self.user).update(share_lot_images=True)
            self.assertEqual(species_stats.representative_photo(None), "https://img/x")
            UserData.objects.filter(user=self.user).update(share_lot_images=False)
            self.assertIsNone(species_stats.representative_photo(None))


class TriageHiOfflineReplayTests(StandardTestCase):
    """r41: a replayed op_id gives its numbers back only to this auction or to the person who sent it."""

    def setUp(self):
        super().setUp()
        MobileOfflineOp.objects.create(
            op_id="triage-hi-op",
            auction=self.in_person_auction,
            user=self.user,
            op_type="add_lot",
            result_data={"lot": 7},
        )

    def _replay(self, auction, user):
        from auctions.mobile.services.offline import _OpApplier

        return _OpApplier(auction, user)._replay("triage-hi-op", {"op_id": "triage-hi-op"})

    def test_same_auction_replays(self):
        result = self._replay(self.in_person_auction, self.admin_user)
        self.assertEqual(result["status"], "already_applied")
        self.assertEqual(result["lot"], 7)

    def test_sender_retrying_into_another_auction_still_clears(self):
        # The /offline/ page on a computer that never joined: a retry may name another auction.
        result = self._replay(self.online_auction, self.user)
        self.assertEqual(result["status"], "already_applied")

    def test_someone_else_in_another_auction_gets_nothing(self):
        result = self._replay(self.online_auction, self.admin_user)
        self.assertEqual(result["status"], "conflict")
        self.assertNotIn("lot", result)

    def test_unknown_op_is_not_a_replay(self):
        from auctions.mobile.services.offline import _OpApplier

        self.assertIsNone(_OpApplier(self.online_auction, self.user)._replay("nope", {}))


class TriageHiSpeakerClaimSummaryTests(StandardTestCase):
    """r42: a claim's proposal summary keeps the speaker's name and the username, fenced."""

    def test_summary_names_both_fenced(self):
        from auctions.palette_actions import untrusted_short
        from auctions.speaker_duplicates import propose_open_claims

        speaker = Speaker.objects.create(name="Triage Speaker")
        SpeakerClaim.objects.create(speaker=speaker, user=self.userB)
        propose_open_claims()
        proposal = AgentProposal.objects.order_by("-pk").first()
        self.assertIn(untrusted_short(speaker.display_name), proposal.summary)
        self.assertIn(untrusted_short(self.userB.username), proposal.summary)
        self.assertLessEqual(len(proposal.summary), 200)


class TriageHiSpeciesAutocompleteTests(StandardTestCase):
    """r54: each suggestion's former names come prefetched, not one query per result."""

    def test_synonyms_prefetched(self):
        from auctions.views import SpeciesAutocomplete

        view = SpeciesAutocomplete()
        view.request = RequestFactory().get("/", {"q": "guppy"})
        view.request.user = self.user
        view.q = "guppy"
        queryset = view.get_queryset()
        self.assertIn("synonyms", queryset._prefetch_related_lookups)
        self.assertIn("parent__synonyms", queryset._prefetch_related_lookups)


class TriageHiUnlistedMembersTests(StandardTestCase):
    """r55: the "unlisted club members" check asks the database for just the members' names."""

    def _view(self, club):
        from auctions.views import SpeakerListView

        view = SpeakerListView()
        view.request = SimpleNamespace(user=self.admin_user)
        view.__dict__["admin_clubs"] = [club]
        return view

    def test_name_forms(self):
        from auctions.views.speakers import _speaker_name_forms

        forms = _speaker_name_forms("Ann  Marie Lee")
        self.assertIn("ann marie lee", forms)
        self.assertIn("lee, ann marie", forms)
        self.assertIn("marie lee, ann", forms)

    def test_listed_under_last_first(self):
        club = Club.objects.create(name="Speaker club hi")
        ClubMember.objects.create(club=club, name="Ann Lee")
        Speaker.objects.create(name="Lee, Ann")
        self.assertFalse(self._view(club).has_unlisted_club_members())
        ClubMember.objects.create(club=club, name="Bob Ray")
        self.assertTrue(self._view(club).has_unlisted_club_members())


class TriageHiLastAdminAuctionTests(StandardTestCase):
    """r57: an officer's last auction comes from one query that already is the permission check."""

    def test_admin_and_outsider(self):
        from auctions.mobile.services.offline import get_last_admin_auction

        self.assertIn(get_last_admin_auction(self.admin_user), {self.online_auction, self.in_person_auction})
        self.assertIsNone(get_last_admin_auction(self.user_who_does_not_join))


class TriageHiSpeakerClaimButtonTests(StandardTestCase):
    """r121: no "This is me" on a speaker you typed in yourself."""

    def test_typist_is_not_offered_it(self):
        speaker = Speaker.objects.create(
            name="Typed Speaker", created_by=self.user, visibility=Speaker.VISIBILITY_PUBLIC
        )
        url = reverse("speaker_panel", kwargs={"slug": speaker.slug})
        self.client.force_login(self.user)
        self.assertFalse(self.client.get(url).context["can_claim"])
        self.client.force_login(self.userB)
        self.assertTrue(self.client.get(url).context["can_claim"])


class TriageHiSpeciesFormTests(StandardTestCase):
    """r122 and r123: "add a name instead" only for a lot name, and admin links by URL name."""

    def test_alert_only_with_a_lot_name(self):
        superuser = User.objects.create_superuser("triage_hi_species", "sp@example.com", "pw")
        self.client.force_login(superuser)
        url = reverse("species_create")
        response = self.client.get(url)
        self.assertNotContains(response, "add a name</a> to it instead")
        self.assertContains(response, reverse("admin:auctions_species_changelist"))
        response = self.client.get(url, {"lot_name": "mystery tetra"})
        self.assertContains(response, "add a name</a> to it instead")

    def test_no_hard_coded_admin_paths(self):
        for name in ("species_form.html", "species_gaps.html"):
            self.assertNotIn("/admin/auctions/species", (TEMPLATES / name).read_text(), name)
