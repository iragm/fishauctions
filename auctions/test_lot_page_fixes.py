"""The lot page and label fixes: the SOLD stamp, online labels only once sold, pasted images, the upload
size page, what a copied lot starts with, where watched lots are, the share button, outbid tab title and win
burst, and the seller's breeder level badge.
"""

import datetime
import io
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from auctions.forms import CreateLotForm
from auctions.models import Auction, AuctionTOS, Club, ClubDiscordRole, ClubMember, Lot, LotImage, PickupLocation
from auctions.services import clone_lot_values

from .tests import StandardTestCase, WritableMediaRoot, give_contact_info


def image_bytes():
    from PIL import Image as PILImage

    buffer = io.BytesIO()
    PILImage.new("RGB", (10, 10), "blue").save(buffer, format="JPEG")
    return buffer.getvalue()


class SoldStampTests(StandardTestCase):
    def test_lot_page_stamps_a_sold_lot(self):
        LotImage.objects.create(lot_number=self.lot, url="https://example.com/fish.jpg", is_primary=True)
        response = self.client.get(self.lot.lot_link)
        self.assertContains(response, 'class="sold-stamp"')

    def test_lot_page_leaves_an_unsold_lot_alone(self):
        LotImage.objects.create(lot_number=self.unsoldLot, url="https://example.com/fish.jpg", is_primary=True)
        response = self.client.get(self.unsoldLot.lot_link)
        self.assertNotContains(response, 'class="sold-stamp"')


class OnlineLabelsOnlyOnceSoldTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_property(self):
        self.assertTrue(self.lot.label_can_be_printed)
        self.assertFalse(self.unsoldLot.label_can_be_printed)
        self.assertTrue(self.in_person_lot.label_can_be_printed)

    def test_unsold_online_lot_label_is_refused(self):
        response = self.client.get(reverse("single_lot_label", kwargs={"pk": self.unsoldLot.pk}))
        self.assertRedirects(response, self.unsoldLot.lot_link, fetch_redirect_response=False)

    def test_unsold_online_lot_label_is_refused_for_an_admin_too(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("single_lot_label", kwargs={"pk": self.unsoldLot.pk}))
        self.assertEqual(response.status_code, 302)

    def test_sold_online_lot_label_prints(self):
        response = self.client.get(reverse("single_lot_label", kwargs={"pk": self.lot.pk}), {"pdf": 1})
        self.assertEqual(response.status_code, 200)

    def test_lot_page_offers_no_label_until_sold(self):
        self.unsoldLot.user = self.user
        self.unsoldLot.save()
        label_url = reverse("single_lot_label", kwargs={"pk": self.unsoldLot.pk})
        self.assertNotContains(self.client.get(self.unsoldLot.lot_link), label_url)
        self.lot.user = self.user
        self.lot.save()
        self.assertContains(self.client.get(self.lot.lot_link), reverse("single_lot_label", kwargs={"pk": self.lot.pk}))

    def test_admin_bulk_print_of_everything_still_skips_unsold_online_lots(self):
        self.client.force_login(self.admin_user)
        response = self.client.get(
            reverse("auction_printing_pdf", kwargs={"slug": self.online_auction.slug}),
            {"selected_tos": f"[{self.online_tos.pk}]", "print_only_unprinted": "False", "pdf": 1},
        )
        self.assertEqual(response.status_code, 200)
        printed = [label for label in response.context_data["labels"] if label != "empty"]
        self.assertIn(self.lot, printed)
        self.assertNotIn(self.unsoldLot, printed)

    def test_mobile_label_is_refused(self):
        from .test_mobile_features import _bearer

        response = self.client.get(
            reverse("mobile-label-lot", kwargs={"pk": self.unsoldLot.pk}), {"fmt": "png"}, **_bearer(self.user)
        )
        self.assertEqual(response.status_code, 400)
        sold = self.client.get(
            reverse("mobile-label-lot", kwargs={"pk": self.lot.pk}), {"fmt": "png"}, **_bearer(self.user)
        )
        self.assertEqual(sold.status_code, 200)


class PastedImageTests(WritableMediaRoot, StandardTestCase):
    def setUp(self):
        super().setUp()
        give_contact_info(self.user)
        self.client.force_login(self.user)
        self.open_auction = Auction.objects.create(
            created_by=self.admin_user,
            title="Open for lots",
            is_online=True,
            date_start=timezone.now() - datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=5),
            lot_submission_start_date=timezone.now() - datetime.timedelta(days=1),
            lot_submission_end_date=timezone.now() + datetime.timedelta(days=2),
        )
        location = PickupLocation.objects.create(
            name="here", auction=self.open_auction, pickup_time=timezone.now() + datetime.timedelta(days=6)
        )
        AuctionTOS.objects.create(user=self.user, auction=self.open_auction, pickup_location=location)

    def test_pasted_image_on_the_lot_page_is_added(self):
        lot = Lot.objects.create(
            lot_name="unsold", auction=self.open_auction, auctiontos_seller=self.online_tos, quantity=1, user=self.user
        )
        response = self.client.post(
            reverse("add_image", kwargs={"lot": lot.pk}),
            {"image": SimpleUploadedFile("p.jpg", image_bytes(), content_type="image/jpeg"), "image_source": "RANDOM"},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.json(), {"ok": True})
        self.assertTrue(LotImage.objects.get(lot_number=lot).is_primary)

    def test_a_bad_paste_is_an_error_not_a_page(self):
        lot = Lot.objects.create(
            lot_name="unsold", auction=self.open_auction, auctiontos_seller=self.online_tos, quantity=1, user=self.user
        )
        response = self.client.post(
            reverse("add_image", kwargs={"lot": lot.pk}),
            {"image": SimpleUploadedFile("p.jpg", b"not an image", content_type="image/jpeg")},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("error", response.json())

    def test_pasting_on_someone_elses_lot_is_refused(self):
        self.client.force_login(self.user_with_no_lots)
        response = self.client.post(
            reverse("add_image", kwargs={"lot": self.unsoldLot.pk}),
            {"image": SimpleUploadedFile("p.jpg", image_bytes(), content_type="image/jpeg")},
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(LotImage.objects.filter(lot_number=self.unsoldLot).exists())

    def test_pasted_image_on_the_new_lot_form_is_added(self):
        response = self.client.post(
            f"{reverse('new_lot')}?auction={self.open_auction.slug}",
            {
                "lot_name": "Pasted lot",
                "auction": self.open_auction.pk,
                "quantity": 1,
                "reserve_price": "5",
                "part_of_auction": "True",
                "run_duration": "10",
                "pasted_image": SimpleUploadedFile("p.jpg", image_bytes(), content_type="image/jpeg"),
            },
        )
        self.assertEqual(response.status_code, 302)
        lot = Lot.objects.get(lot_name="Pasted lot")
        self.assertEqual(LotImage.objects.filter(lot_number=lot, is_primary=True).count(), 1)

    def _post_new_lot(self, pasted):
        return self.client.post(
            f"{reverse('new_lot')}?auction={self.open_auction.slug}",
            {
                "lot_name": "Pasted lot",
                "auction": self.open_auction.pk,
                "quantity": 1,
                "reserve_price": "5",
                "part_of_auction": "True",
                "run_duration": "10",
                "pasted_image": pasted,
            },
        )

    def test_a_bad_paste_on_the_form_says_so(self):
        response = self._post_new_lot(SimpleUploadedFile("p.jpg", b"not an image", content_type="image/jpeg"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The pasted image:")

    def test_a_paste_is_not_added_to_a_lot_whose_images_are_borrowed(self):
        lot = Lot.objects.create(
            lot_name="source", auction=self.open_auction, auctiontos_seller=self.online_tos, quantity=1, user=self.user
        )
        Lot.objects.create(
            lot_name="sold copy",
            auction=self.open_auction,
            auctiontos_seller=self.online_tos,
            quantity=1,
            use_images_from=lot,
            winning_price=5,
            auctiontos_winner=self.online_tos,
        )
        self.assertTrue(lot.can_be_edited, lot.cannot_be_edited_reason)
        self.client.post(
            reverse("edit_lot", kwargs={"pk": lot.pk}),
            {
                "lot_name": "source",
                "auction": self.open_auction.pk,
                "quantity": 1,
                "reserve_price": "5",
                "part_of_auction": "True",
                "run_duration": "10",
                "pasted_image": SimpleUploadedFile("p.jpg", image_bytes(), content_type="image/jpeg"),
            },
        )
        self.assertFalse(LotImage.objects.filter(lot_number=lot).exists())

    def test_the_lot_page_listens_for_pastes_only_for_who_can_add_images(self):
        lot = Lot.objects.create(
            lot_name="unsold", auction=self.open_auction, auctiontos_seller=self.online_tos, quantity=1, user=self.user
        )
        self.assertContains(self.client.get(lot.lot_link), "lotImages.fromPaste")
        self.client.force_login(self.user_with_no_lots)
        self.assertNotContains(self.client.get(lot.lot_link), "lotImages.fromPaste")


class UploadTooLargeTests(TestCase):
    def test_page_keeps_the_413(self):
        response = self.client.get(reverse("upload_too_large"))
        self.assertEqual(response.status_code, 413)
        self.assertContains(response, "too large", status_code=413)


class CopiedLotTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.online_auction.minimum_bid = 2
        self.online_auction.custom_field_1 = "allow"
        self.online_auction.custom_field_1_name = "Tank size"
        self.online_auction.save()
        self.new_auction = Auction.objects.create(
            created_by=self.user,
            title="Next one",
            is_online=True,
            minimum_bid=5,
            custom_field_1="allow",
            custom_field_1_name="tank size ",
            custom_checkbox_name="Something else",
            date_start=timezone.now() - datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=5),
        )
        self.old = Lot.objects.get(pk=self.unsoldLot.pk)
        self.old.reserve_price = 2
        self.old.custom_field_1 = "20 gallon"
        self.old.custom_checkbox = True
        self.old.save()

    def test_the_old_auctions_minimum_becomes_the_new_one(self):
        self.assertEqual(clone_lot_values(self.old, self.new_auction)["reserve_price"], 5)

    def test_a_chosen_minimum_is_kept(self):
        self.old.reserve_price = 12
        self.old.save()
        self.assertEqual(clone_lot_values(self.old, self.new_auction)["reserve_price"], 12)

    def test_custom_fields_follow_their_names(self):
        values = clone_lot_values(self.old, self.new_auction)
        self.assertEqual(values["custom_field_1"], "20 gallon")
        self.assertFalse(values["custom_checkbox"])

    def test_the_copy_form_starts_from_the_auction_it_goes_into(self):
        AuctionTOS.objects.create(user=self.user, auction=self.new_auction, pickup_location=self.location)
        self.old.user = self.user
        self.old.save()
        form = CreateLotForm(user=self.user, cloned_from=self.old.pk, auction=self.new_auction)
        self.assertEqual(form.fields["reserve_price"].initial, 5)
        self.assertFalse(form.fields["custom_checkbox"].initial)
        self.assertTrue(form.clone_hints["minimum_follows_auction"])


class WatchNoteTests(StandardTestCase):
    def test_lot_page_points_at_the_buying_page(self):
        self.client.force_login(self.user_with_no_lots)
        response = self.client.get(self.unsoldLot.lot_link)
        self.assertContains(response, "You can view your watched lots from the")
        self.assertContains(response, reverse("buying"))


class ShareOutbidAndWinBurstTests(StandardTestCase):
    def test_signed_in_lot_page_has_share_and_the_win_burst(self):
        self.client.force_login(self.user)
        response = self.client.get(self.unsoldLot.lot_link)
        self.assertContains(response, 'id="share-lot"')
        self.assertContains(response, "js/fish_burst")
        self.assertContains(response, "window.fishBurst(")
        self.assertContains(response, "Outbid · ")

    def test_signed_out_page_has_no_per_user_bits(self):
        response = self.client.get(self.unsoldLot.lot_link)
        self.assertNotContains(response, 'id="share-lot"')
        self.assertNotContains(response, "window.fishBurst(")
        self.assertNotContains(response, "js/fish_burst")
        self.assertNotContains(response, "outbid = true")

    def test_sealed_bid_lot_never_says_outbid(self):
        self.unsoldLot.auction.sealed_bid = True
        self.unsoldLot.auction.save()
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(self.unsoldLot.lot_link), "outbid = true")


class WinnerBroadcastAnonymityTests(StandardTestCase):
    def test_setting_a_winner_broadcasts_anonymous_for_a_hidden_username(self):
        self.online_tos.user.userdata.username_visible = False
        self.online_tos.user.userdata.save()
        tos = AuctionTOS.objects.get(pk=self.online_tos.pk)
        with mock.patch.object(Lot, "send_websocket_message") as send:
            self.unsoldLot.add_winner_message(self.admin_user, tos, 10)
        self.assertEqual(send.call_args[0][0]["high_bidder_name"], "Anonymous")


class SellerBapLevelBadgeTests(StandardTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.club = Club.objects.create(name="Badge Club", enable_breeder_award_program=True)
        cls.online_auction.club = cls.club
        cls.online_auction.save()
        ClubDiscordRole.objects.create(club=cls.club, role_name="Fry Wrangler", bap_points_for_role=10)
        ClubDiscordRole.objects.create(club=cls.club, role_name="Master Breeder", bap_points_for_role=100)
        ClubDiscordRole.objects.create(club=cls.club, role_name="Members", is_paid_role=True)
        cls.member = ClubMember.objects.create(club=cls.club, user=cls.user, name="Seller", bap_points=40)
        cls.unsoldLot.user = cls.user
        cls.unsoldLot.save()

    def badge(self):
        return self.client.get(self.unsoldLot.lot_link)

    def test_shows_the_highest_level_reached(self):
        response = self.badge()
        self.assertContains(response, "bi-award")
        self.assertContains(response, "Fry Wrangler")
        self.assertNotContains(response, "Master Breeder")

    def test_no_badge_without_points(self):
        ClubMember.objects.filter(pk=self.member.pk).update(bap_points=0)
        self.assertNotContains(self.badge(), "bi-award")

    def test_no_badge_below_the_first_level(self):
        ClubMember.objects.filter(pk=self.member.pk).update(bap_points=5)
        self.assertNotContains(self.badge(), "bi-award")

    def test_no_badge_when_the_club_has_no_bap(self):
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=False)
        self.assertNotContains(self.badge(), "bi-award")

    def test_no_badge_for_a_deleted_member(self):
        ClubMember.objects.filter(pk=self.member.pk).update(is_deleted=True)
        self.assertNotContains(self.badge(), "bi-award")

    def test_another_clubs_levels_never_count(self):
        other = Club.objects.create(name="Other Badge Club", enable_breeder_award_program=True)
        ClubDiscordRole.objects.create(club=other, role_name="Elsewhere Legend", bap_points_for_role=1)
        ClubMember.objects.create(club=other, user=self.user, name="Seller", bap_points=500)
        ClubMember.objects.filter(pk=self.member.pk).update(bap_points=0)
        self.assertNotContains(self.badge(), "Elsewhere Legend")

    def test_no_badge_beside_a_bare_bidder_number(self):
        Lot.objects.filter(pk=self.unsoldLot.pk).update(user=None)
        self.assertNotContains(self.badge(), "bi-award")
