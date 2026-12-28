"""Regression tests for the December 2026 review of the lot pages and lot forms (slice B_lots).

Each test names the page and what was broken on it.
"""

import datetime
import io
import json
from unittest.mock import patch

import requests
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from auctions.forms import AuctionTOSMergeTargetForm, ClubMemberMergeTargetForm, CreateLotForm
from auctions.models import Auction, AuctionTOS, Club, ClubMember, Lot, LotImage, PickupLocation, UserBan, UserData
from auctions.views.bulk_add_lots import BANNED_SELLER
from auctions.views.selling import DynamicSetLotWinner

from .tests import StandardTestCase, WritableMediaRoot


def _messages(response):
    return " ".join(str(m) for m in get_messages(response.wsgi_request))


class OpenAuctionMixin:
    """An in-person auction taking lots now, with ``self.user_with_no_lots`` joined as a seller."""

    def make_open_auction(self, **extra):
        now = timezone.now()
        auction = Auction.objects.create(
            created_by=self.user,
            title="Review open auction",
            is_online=False,
            date_start=now + datetime.timedelta(days=2),
            date_end=now + datetime.timedelta(days=3),
            lot_submission_start_date=now - datetime.timedelta(days=1),
            lot_submission_end_date=now + datetime.timedelta(days=1),
            **extra,
        )
        location = PickupLocation.objects.create(
            name="Hall", auction=auction, pickup_time=now + datetime.timedelta(days=2)
        )
        tos = AuctionTOS.objects.create(
            user=self.user_with_no_lots, auction=auction, pickup_location=location, bidder_number="901"
        )
        return auction, location, tos


class LotPageFeedbackTests(StandardTestCase):
    def test_feedback_dialog_goes_to_the_winning_account_not_a_matching_email(self):
        """The lot page offered "leave feedback" to anyone whose email matched the winning TOS's email."""
        other = User.objects.create_user(
            username="review_same_email", password="testpassword", email="same@example.com"
        )
        AuctionTOS.objects.filter(pk=self.tosB.pk).update(email="same@example.com")
        Lot.objects.filter(pk=self.lot.pk).update(
            date_end=timezone.now() - datetime.timedelta(days=3), feedback_rating=0
        )
        url = reverse("lot_by_pk", kwargs={"pk": self.lot.pk})
        self.client.force_login(other)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context.get("show_feedback_dialog"))
        self.client.force_login(self.userB)
        response = self.client.get(url)
        self.assertTrue(response.context.get("show_feedback_dialog"))


class LotDeleteCancelTests(StandardTestCase):
    def _lot(self):
        return Lot.objects.create(lot_name="Review standalone lot", user=self.user, quantity=1)

    def test_cancel_ignores_a_javascript_next(self):
        lot = self._lot()
        self.client.force_login(self.user)
        response = self.client.get(reverse("delete_lot", kwargs={"pk": lot.pk}) + "?next=javascript:alert(1)")
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "javascript:alert")
        self.assertEqual(response.context["cancel_url"], lot.lot_link)

    def test_cancel_follows_a_local_next(self):
        lot = self._lot()
        self.client.force_login(self.user)
        response = self.client.get(reverse("delete_lot", kwargs={"pk": lot.pk}) + "?next=/selling/")
        self.assertEqual(response.context["cancel_url"], "/selling/")


class QuickBulkAddImagesTests(StandardTestCase):
    def test_a_lot_borrowing_images_is_skipped_rather_than_looping(self):
        """A seller whose only imageless lot borrows another lot's images sent the page back to itself."""
        tos = AuctionTOS.objects.create(
            user=self.user_who_does_not_join,
            auction=self.in_person_auction,
            pickup_location=self.in_person_location,
            bidder_number="907",
        )
        Lot.objects.create(
            lot_name="Borrows images",
            auction=self.in_person_auction,
            auctiontos_seller=tos,
            quantity=1,
            use_images_from=self.in_person_lot,
        )
        url = reverse("bulk_add_image", kwargs={"slug": self.in_person_auction.slug, "bidder_number": "907"})
        self.client.force_login(self.admin_user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertNotEqual(response.url, url)


class NullSubmissionDateTests(OpenAuctionMixin, StandardTestCase):
    """Lot submission dates are nullable; pre_save fills them, but a queryset update skips it."""

    def setUp(self):
        super().setUp()
        self.auction, _location, _tos = self.make_open_auction()
        Auction.objects.filter(pk=self.auction.pk).update(lot_submission_start_date=None, lot_submission_end_date=None)
        UserData.objects.filter(user=self.user_with_no_lots).update(last_auction_used=self.auction)
        self.client.force_login(self.user_with_no_lots)

    def test_new_lot_banner(self):
        response = self.client.post("/api/lots/new_lot_last_auction/")
        self.assertEqual(response.status_code, 200)

    def test_new_lot_form_for_that_auction(self):
        response = self.client.get(reverse("new_lot") + f"?auction={self.auction.slug}")
        self.assertIn(response.status_code, (200, 302))

    def test_new_lot_form_defaulting_to_the_last_auction(self):
        response = self.client.get(reverse("new_lot"))
        self.assertIn(response.status_code, (200, 302))


class AutocompleteForwardTests(StandardTestCase):
    def test_a_non_numeric_auction_is_an_empty_list(self):
        self.client.force_login(self.admin_user)
        forward = json.dumps({"auction": "not-a-number"})
        for name in ("lot-autocomplete", "auctiontos-autocomplete"):
            response = self.client.get(reverse(name), {"forward": forward, "q": "a"})
            self.assertEqual(response.status_code, 200, name)
            self.assertEqual(response.json()["results"], [], name)


class BannedSellerBulkAddTests(OpenAuctionMixin, StandardTestCase):
    """A seller the auction's admins banned was refused by the single-lot form only."""

    def setUp(self):
        super().setUp()
        self.auction, _location, self.tos = self.make_open_auction()
        UserBan.objects.create(user=self.user, banned_user=self.user_with_no_lots)
        self.client.force_login(self.user_with_no_lots)

    def test_bulk_add_pages_refuse(self):
        for name in ("bulk_add_lots_for_myself", "bulk_add_lots_auto_for_myself"):
            response = self.client.get(reverse(name, kwargs={"slug": self.auction.slug}))
            self.assertEqual(response.status_code, 302, name)
            self.assertIn(BANNED_SELLER, _messages(response), name)

    def test_save_lot_ajax_refuses(self):
        response = self.client.post(
            reverse("save_lot_ajax", kwargs={"slug": self.auction.slug}),
            data=json.dumps({"lot_name": "Comes back"}),
            content_type="application/json",
        )
        self.assertEqual(response.json(), {"success": False, "error": BANNED_SELLER})
        self.assertFalse(Lot.objects.filter(auction=self.auction, lot_name="Comes back").exists())

    def test_the_palette_and_mcp_gate_refuses(self):
        from auctions.services import lot_add_block

        block = lot_add_block(self.auction, self.tos, False, bulk=False)
        self.assertIsNotNone(block)
        self.assertIn("banned", block[1])
        self.assertIsNone(lot_add_block(self.auction, self.tos, True, bulk=False))

    def test_an_unbanned_seller_still_gets_the_page(self):
        UserBan.objects.all().delete()
        response = self.client.get(reverse("bulk_add_lots_for_myself", kwargs={"slug": self.auction.slug}))
        self.assertEqual(response.status_code, 200)


class SetLotWinnerValidateTests(StandardTestCase):
    def test_validate_without_a_lot_is_not_a_type_error(self):
        view = DynamicSetLotWinner()
        view.auction = self.online_auction
        self.assertFalse(self.online_auction.use_seller_dash_lot_numbering)
        lot, error = view.validate_lot(None, "validate")
        self.assertIsNone(lot)
        self.assertFalse(error)


class CSVFieldLimitTests(StandardTestCase):
    def test_an_oversized_cell_is_a_message_not_a_500(self):
        """csv.Error (a cell over the csv module's field limit) escaped the importer's except clause."""
        body = 'lot name,description\nGuppies,"' + ("x" * 140000) + '"\n'
        upload = SimpleUploadedFile("lots.csv", body.encode("utf-8"), content_type="text/csv")
        self.client.force_login(self.admin_user)
        response = self.client.post(
            reverse("import_lots_from_csv", kwargs={"slug": self.in_person_auction.slug}), {"csv_file": upload}
        )
        self.assertIn(response.status_code, (200, 302))
        self.assertIn("Unable to read file", _messages(response))


class MergeTargetFormTests(StandardTestCase):
    def test_auction_merge_target_that_is_not_a_number_is_a_field_error(self):
        form = AuctionTOSMergeTargetForm(
            self.tosC,
            self.online_auction,
            data={"target": "somebody", "auction": self.online_auction.pk, "exclude_auctiontos": self.tosC.pk},
        )
        self.assertFalse(form.is_valid())
        self.assertIn("target", form.errors)

    def test_club_member_merge_target_that_is_not_a_number_is_a_field_error(self):
        club = Club.objects.create(name="Review merge club")
        source = ClubMember.objects.create(club=club, name="Review member")
        form = ClubMemberMergeTargetForm(
            club, source, data={"target": "somebody", "club_slug": club.slug, "exclude_member": source.pk}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("target", form.errors)


class CreateLotFormTests(OpenAuctionMixin, StandardTestCase):
    def _form(self, auction, **data):
        return CreateLotForm(
            data={"part_of_auction": "True", "auction": auction.pk, "lot_name": "Review lot", "quantity": 1, **data},
            user=self.user_with_no_lots,
            cloned_from=None,
            auction=None,
        )

    def test_an_auction_whose_creator_is_gone_still_takes_lots(self):
        """The ban check read auction.created_by.pk; created_by is SET_NULL when the account is deleted."""
        auction, _location, _tos = self.make_open_auction()
        Auction.objects.filter(pk=auction.pk).update(created_by=None)
        form = self._form(auction)
        form.is_valid()
        self.assertNotIn("You've been banned from selling lots in this auction", form.errors.get("auction", []))

    def test_a_ban_by_any_admin_is_refused(self):
        auction, _location, _tos = self.make_open_auction()
        AuctionTOS.objects.create(
            user=self.admin_user,
            auction=auction,
            pickup_location=auction.pickuplocation_set.first(),
            is_admin=True,
            bidder_number="902",
        )
        UserBan.objects.create(user=self.admin_user, banned_user=self.user_with_no_lots)
        form = self._form(auction)
        self.assertFalse(form.is_valid())
        self.assertIn("You've been banned from selling lots in this auction", form.errors.get("auction", []))


class AuctionPageLocationTabsTests(StandardTestCase):
    def test_tab_ids_are_the_pk_alone_and_tweet_carries_the_link(self):
        """A location name starting with punctuation made an invalid tab selector; the Tweet link shared nothing."""
        second = PickupLocation.objects.create(
            name="(North) Hall",
            auction=self.online_auction,
            pickup_time=timezone.now() + datetime.timedelta(days=3),
        )
        self.client.force_login(self.user_with_no_lots)
        response = self.client.get(reverse("auction_main", kwargs={"slug": self.online_auction.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="#location_{second.pk}"')
        self.assertContains(response, f'id="location-{second.pk}-tab"')
        self.assertNotContains(response, f"location_{second.pk}(")
        self.assertContains(response, "twitter.com/intent/tweet?text=")
        self.assertNotContains(response, "twitter.com/share?")


@override_settings(
    CLOUDFLARE_IMAGES_ENABLED=True,
    CLOUDFLARE_IMAGES_ACCOUNT_ID="test-account",
    CLOUDFLARE_IMAGES_API_TOKEN="test-token",
    CLOUDFLARE_IMAGES_ACCOUNT_HASH="test-hash",
)
class CloudflareMigrationOutageTests(WritableMediaRoot, StandardTestCase):
    def test_a_network_error_stops_the_run(self):
        """requests' errors subclass OSError, so an outage was logged as "cannot read" and every image tried."""
        from PIL import Image as PILImage

        buffer = io.BytesIO()
        PILImage.new("RGB", (20, 20), "blue").save(buffer, format="JPEG")
        lot = Lot.objects.create(lot_name="Review cloudflare lot", user=self.user, quantity=1, active=False)
        for name in ("one.jpg", "two.jpg"):
            LotImage.objects.create(
                lot_number=lot, image=SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")
            )
        cache.delete("migrate_to_cloudflare_images_lock")
        with patch(
            "auctions.cloudflare_images.requests.post", side_effect=requests.ConnectionError("down")
        ) as mock_post:
            with self.assertRaises(CommandError):
                call_command("migrate_to_cloudflare_images")
        self.assertEqual(mock_post.call_count, 1)
        self.assertFalse(LotImage.objects.filter(lot_number=lot).exclude(cloudflare_image_id="").exists())
