"""Regression tests for the 2026-12-25 triage fixes in the auctions (A) and lots (B) slices."""

import datetime
from importlib import import_module

from django.apps import apps
from django.contrib.auth.models import User
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from post_office.models import EmailTemplate

from auctions.models import Auction, AuctionTOS, Club, ClubHistory, ClubMember, Lot
from auctions.tests import StandardTestCase, WritableMediaRoot


class AuctionFirstEmailLinkTests(StandardTestCase):
    """r6: the "auction created" email linked /locations/new/, a 404."""

    def test_seeded_template_links_the_real_route(self):
        template = EmailTemplate.objects.get(name="auction_first", language="")
        for body in (template.content, template.html_content):
            self.assertNotIn("/locations/new/?next=", body)
            self.assertIn("/auctions/{{auction.slug}}/locations/new/", body)

    def test_a_respaced_copy_is_fixed_too(self):
        EmailTemplate.objects.create(
            name="auction_first",
            language="",
            content="https://{{ domain }}/locations/new/?next=/auctions/{{ auction.slug }}",
            html_content='<a href="https://{{ domain }}/locations/new/?next=/auctions/{{auction.slug}}">here</a>',
        )
        import_module("auctions.migrations.0579_auction_first_location_link").forwards(apps, None)
        for template in EmailTemplate.objects.filter(name="auction_first"):
            self.assertNotIn("/locations/new/?next=", template.content)
            self.assertNotIn("/locations/new/?next=", template.html_content)

    def test_the_new_link_resolves(self):
        self.assertEqual(
            reverse("create_auction_pickup_location", kwargs={"slug": "abc"}), "/auctions/abc/locations/new/"
        )


class AuctionTOSCreateRouteTests(StandardTestCase):
    """r7: adding a participant has its own route, so a digit on auctiontosadmin is always a participant."""

    def test_create_route_opens_the_add_form(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("auctiontos_create", kwargs={"slug": self.in_person_auction.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add new user")
        self.assertContains(response, reverse("auctiontos_create", kwargs={"slug": self.in_person_auction.slug}))

    def test_create_route_posts_a_new_participant(self):
        self.client.force_login(self.user)
        before = AuctionTOS.objects.filter(auction=self.in_person_auction).count()
        self.client.post(
            reverse("auctiontos_create", kwargs={"slug": self.in_person_auction.slug}),
            {
                "name": "Walk In",
                "email": "walk.in@example.com",
                "pickup_location": self.in_person_location.pk,
                "bidder_number": "777",
                "phone_number": "",
                "address": "",
                "is_admin": False,
                "bidding_allowed": True,
                "selling_allowed": True,
                "is_club_member": False,
                "memo": "",
            },
        )
        self.assertEqual(AuctionTOS.objects.filter(auction=self.in_person_auction).count(), before + 1)

    def test_digit_slug_on_the_edit_route_never_means_the_auction(self):
        mine = Auction.objects.create(
            created_by=self.user,
            title="Digits",
            is_online=False,
            date_start=timezone.now() + datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=3),
        )
        Auction.objects.filter(pk=mine.pk).update(slug="999999")
        self.client.force_login(self.user)
        response = self.client.get(reverse("auctiontosadmin", kwargs={"pk": "999999"}))
        self.assertEqual(response.status_code, 404)

    def test_old_slug_link_still_opens_the_add_form(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("auctiontosadmin", kwargs={"pk": self.in_person_auction.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Add new user")

    def test_users_page_button_uses_the_create_route(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("auction_tos_list", kwargs={"slug": self.in_person_auction.slug}))
        self.assertContains(response, reverse("auctiontos_create", kwargs={"slug": self.in_person_auction.slug}))


class UsersPageButtonsForHelpersTests(StandardTestCase):
    """r9: a club helper who adds people but isn't an auction admin saw buttons that answer 403."""

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Helper Club")
        Auction.objects.filter(pk=self.in_person_auction.pk).update(club=self.club, manage_users_through_club="all")
        self.helper = User.objects.create_user(username="door_helper", password="testpassword")
        ClubMember.objects.create(club=self.club, user=self.helper, name="Helper", permission_add_edit=True)
        self.url = reverse("auction_tos_list", kwargs={"slug": self.in_person_auction.slug})

    def test_helper_sees_no_admin_only_buttons(self):
        self.client.force_login(self.helper)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        slug = self.in_person_auction.slug
        self.assertNotContains(response, reverse("user_list", kwargs={"slug": slug}))
        self.assertNotContains(response, reverse("auction_quick_checkout", kwargs={"slug": slug}))
        self.assertNotContains(response, reverse("auction_invoices_ready", kwargs={"slug": slug}))

    def test_admin_still_sees_export(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertContains(response, reverse("user_list", kwargs={"slug": self.in_person_auction.slug}))


class SignedOutAdminGoesToSignInTests(StandardTestCase):
    """r12: admin pages that check permission before the login check gave a signed-out admin a bare 403."""

    def assert_sign_in(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302, url)
        self.assertIn("login", response["Location"], url)

    def test_pages_send_a_signed_out_visitor_to_sign_in(self):
        slug = self.in_person_auction.slug
        for name in (
            "auction_door_prizes",
            "auction_quick_check_in",
            "auction_quick_checkout",
            "auction_chat",
            "auction_printing",
        ):
            with self.subTest(name=name):
                self.assert_sign_in(reverse(name, kwargs={"slug": slug}))
        self.assert_sign_in(reverse("auctiontosadmin", kwargs={"pk": self.in_person_tos.pk}))
        self.assert_sign_in(reverse("auctiontos_create", kwargs={"slug": slug}))

    def test_a_signed_in_non_admin_still_gets_403(self):
        self.client.force_login(self.user_who_does_not_join)
        response = self.client.get(reverse("auction_door_prizes", kwargs={"slug": self.in_person_auction.slug}))
        self.assertEqual(response.status_code, 403)


class AddEveryoneToClubTests(StandardTestCase):
    """r25: "add everyone to the club" counted deactivated members as members and skipped them."""

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Bulk Club")
        Auction.objects.filter(pk=self.in_person_auction.pk).update(club=self.club)
        ClubMember.objects.create(club=self.club, user=self.user, name="Runner", permission_manage_auctions=True)
        self.tos = AuctionTOS.objects.create(
            auction=self.in_person_auction,
            pickup_location=self.in_person_location,
            name="Came Back",
            email="came.back@example.com",
            bidder_number="808",
        )
        self.removed = ClubMember.objects.create(
            club=self.club, name="Came Back", email="came.back@example.com", is_deleted=True
        )

    def test_bulk_add_leaves_a_removed_member_out_and_says_so(self):
        """A removal was deliberate: one bulk click mustn't undo it (or count them as in the club)."""
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("auction_add_users_to_club", kwargs={"slug": self.in_person_auction.slug}), follow=True
        )
        self.removed.refresh_from_db()
        self.assertTrue(self.removed.is_deleted)
        self.assertEqual(ClubMember.objects.filter(club=self.club, email__iexact="came.back@example.com").count(), 1)
        self.assertIn("1 no longer in the club left out", " ".join(str(m) for m in response.context["messages"]))

    def test_single_add_reactivates_instead_of_duplicating(self):
        self.client.force_login(self.user)
        self.client.post(reverse("add_single_auctiontos_to_club", kwargs={"pk": self.tos.pk}))
        self.removed.refresh_from_db()
        self.assertFalse(self.removed.is_deleted)
        self.assertEqual(ClubMember.objects.filter(club=self.club, email__iexact="came.back@example.com").count(), 1)


class RevealMaxBidIsAPostTests(StandardTestCase):
    """r29: revealing the max bid writes lot history, so a GET (a prefetch, a pasted link) mustn't do it."""

    def setUp(self):
        super().setUp()
        Lot.objects.filter(pk=self.lot.pk).update(winning_price=None, auctiontos_winner=None, active=True)
        self.url = reverse("auction_show_high_bidder", kwargs={"pk": self.lot.pk})

    def test_get_is_refused_and_records_nothing(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 405)
        self.assertIsNone(Lot.objects.get(pk=self.lot.pk).max_bid_revealed_by)

    def test_post_reveals_and_records(self):
        self.client.force_login(self.user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Lot.objects.get(pk=self.lot.pk).max_bid_revealed_by, self.user)


class PickupLocationFetchOnceTests(StandardTestCase):
    """r60: the pickup location views fetch their row once; the pages still behave the same."""

    def test_edit_page_warns_when_people_chose_the_location(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("edit_pickup", kwargs={"pk": self.in_person_location.pk}), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "have already selected this as a pickup location")

    def test_the_only_location_still_cannot_be_deleted(self):
        self.client.force_login(self.user)
        response = self.client.post(reverse("delete_pickup", kwargs={"pk": self.in_person_location.pk}))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(type(self.in_person_location).objects.filter(pk=self.in_person_location.pk).exists())


class PointsDeskBlankSearchTests(StandardTestCase):
    """r85: a cleared points-desk search (``?query=``) showed every lot; it means "pending" like a first load."""

    def test_blank_query_is_pending(self):
        from django.http import QueryDict

        from auctions.filters import ClubBapLotFilter

        Lot.objects.filter(pk=self.lot.pk).update(i_bred_this_fish=False)
        Lot.objects.filter(pk=self.lotB.pk).update(i_bred_this_fish=True)
        blank = ClubBapLotFilter(QueryDict("query="), queryset=Lot.objects.all()).qs
        first_load = ClubBapLotFilter(None, queryset=Lot.objects.all()).qs
        self.assertEqual(set(blank.values_list("pk", flat=True)), set(first_load.values_list("pk", flat=True)))
        self.assertNotIn(self.lot.pk, blank.values_list("pk", flat=True))


class PayPalCsvWithoutCreatorTests(StandardTestCase):
    """r87: the PayPal CSV read the creator's currency; a deleted creator account (SET_NULL) was a 500."""

    def test_export_falls_back_when_the_creator_is_gone(self):
        import csv
        import io

        from auctions.models import Invoice

        tos = AuctionTOS.objects.create(
            auction=self.online_auction, pickup_location=self.location, name="Owes Money", email="owes@example.com"
        )
        Lot.objects.create(
            lot_name="Owed lot",
            auction=self.online_auction,
            auctiontos_seller=self.online_tos,
            quantity=1,
            winning_price=50,
            auctiontos_winner=tos,
            active=False,
        )
        invoice, _ = Invoice.objects.get_or_create(auctiontos_user=tos)
        invoice.status = "UNPAID"
        invoice.save()
        Auction.objects.filter(pk=self.online_auction.pk).update(created_by=None)
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("paypal_csv", kwargs={"slug": self.online_auction.slug, "chunk": 1}))
        self.assertEqual(response.status_code, 200)
        rows = [row for row in csv.reader(io.StringIO(response.content.decode())) if row and row[0] == tos.email]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][11], "USD")


class AuctionChatAdminPagesTests(StandardTestCase):
    """r88: the auction chat admin page listed every message on one page."""

    def test_chat_page_is_paginated(self):
        from auctions.models import LotHistory

        LotHistory.objects.filter(lot__auction=self.online_auction, changed_price=False).delete()
        LotHistory.objects.bulk_create(
            [LotHistory(lot=self.lot, user=self.userB, message=f"chat {i}") for i in range(101)]
        )
        self.client.force_login(self.user)
        url = reverse("auction_chat", kwargs={"slug": self.online_auction.slug})
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(len(first.context["object_list"]), 100)
        self.assertContains(first, "?page=2")
        second = self.client.get(url + "?page=2")
        self.assertEqual(len(second.context["object_list"]), 1)


class CalendarLinkWithoutAuctionTests(StandardTestCase):
    """r89: a calendar link for a pickup location with no auction was a 500."""

    def test_location_without_auction_is_404(self):
        from auctions.models import PickupLocation

        orphan = PickupLocation.objects.create(name="Nowhere", pickup_time=timezone.now())
        self.client.force_login(self.user)
        response = self.client.get(reverse("add_to_calendar") + f"?location={orphan.pk}")
        self.assertEqual(response.status_code, 404)


class CardScanAdjustmentFailureTests(StandardTestCase):
    """r90: a card scan whose adjustment hit a closed invoice answered "ok: false" but kept the check-in.
    Now it says what happened: checked in (a prepaid member mustn't stall the door), adjustment refused."""

    def test_closed_invoice_scan_checks_in_and_reports_the_adjustment(self):
        from auctions.models import Invoice, InvoiceAdjustment

        club = Club.objects.create(name="Scan Club")
        Auction.objects.filter(pk=self.in_person_auction.pk).update(club=club, manage_users_through_club="checkin")
        member = ClubMember.objects.create(club=club, name="Card Holder", bidder_number="")
        url = reverse("auction_barcode_scan", kwargs={"slug": self.in_person_auction.slug})
        self.client.force_login(self.user)
        self.assertTrue(self.client.post(url, {"barcode": str(member.membership_number)}).json()["ok"])
        tos = AuctionTOS.objects.get(auction=self.in_person_auction, clubmember=member)
        AuctionTOS.objects.filter(pk=tos.pk).update(checked_in=None)
        invoice, _ = Invoice.objects.get_or_create(auctiontos_user=tos)
        Invoice.objects.filter(pk=invoice.pk).update(status="PAID")
        response = self.client.post(
            url,
            {
                "barcode": str(member.membership_number),
                "adjustment_type": "ADD",
                "adjustment_amount": "5",
                "adjustment_label": "Table fee",
            },
        )
        body = response.json()
        self.assertTrue(body["ok"])
        self.assertIn("cannot be adjusted", body["adjustment_error"])
        self.assertEqual(body["adjustment_desc"], "")
        tos.refresh_from_db()
        self.assertIsNotNone(tos.checked_in)
        self.assertFalse(InvoiceAdjustment.objects.filter(invoice=invoice).exists())


class DeadTemplatesGoneTests(StandardTestCase):
    """r92/r96: dead templates were deleted; the pages that used to carry stray form.media still render."""

    def test_deleted_templates_are_gone(self):
        from django.template import TemplateDoesNotExist
        from django.template.loader import get_template

        for name in (
            "location_fragment.html",
            "location_fragment_short.html",
            "tables/base.html",
            "tables/bootstrap_htmx_full.html",
            "tables/product_table_htmx.html",
            "tables/product_table_partial.html",
            "submit_bid.html",
            "invoice_labels.html",
            "invoice_popup.html",
            "auctions/club_discord_config.html",
            "auctions/club_member_merge.html",
        ):
            with self.assertRaises(TemplateDoesNotExist):
                get_template(name)

    def test_auction_edit_and_location_pages_render(self):
        self.client.force_login(self.user)
        self.assertEqual(
            self.client.get(reverse("edit_auction", kwargs={"slug": self.in_person_auction.slug})).status_code, 200
        )
        self.assertEqual(
            self.client.get(reverse("edit_pickup", kwargs={"pk": self.in_person_location.pk})).status_code, 200
        )


class LocationTabsOpenTests(StandardTestCase):
    """r11: the multi-location tabs showed an empty box until one was clicked."""

    def setUp(self):
        super().setUp()
        from auctions.models import PickupLocation

        # Ordered by name: "location" (the fixture's) comes before "z second".
        self.second = PickupLocation.objects.create(
            name="z second", auction=self.online_auction, pickup_time=timezone.now() + datetime.timedelta(days=3)
        )
        self.url = reverse("auction_main", kwargs={"slug": self.online_auction.slug})

    def test_viewer_with_no_location_gets_the_first_tab(self):
        self.client.force_login(self.user_who_does_not_join)
        response = self.client.get(self.url)
        self.assertEqual(response.context["open_location_pk"], self.location.pk)
        self.assertContains(response, 'class="tab-pane fade active show"')

    def test_viewer_sees_their_own_location_tab(self):
        AuctionTOS.objects.filter(pk=self.online_tos.pk).update(pickup_location=self.second)
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertEqual(response.context["open_location_pk"], self.second.pk)


class QuickAddImagesAdminOnlyTests(StandardTestCase):
    """r30: any signed-in user could probe quick-add-images to learn which bidder numbers exist."""

    def test_non_admin_is_refused_for_real_and_made_up_numbers(self):
        self.client.force_login(self.userB)
        for number in ("504", "99999"):
            url = reverse("bulk_add_image", kwargs={"slug": self.in_person_auction.slug, "bidder_number": number})
            self.assertEqual(self.client.get(url).status_code, 403)

    def test_admin_still_reaches_it(self):
        self.client.force_login(self.admin_user)
        url = reverse("bulk_add_image", kwargs={"slug": self.in_person_auction.slug, "bidder_number": "99999"})
        self.assertEqual(self.client.get(url).status_code, 404)


class YouTubeScriptOnceTests(StandardTestCase):
    """r62: the in-person guide includes two tutorials; the YouTube API script is now guarded to load once."""

    def test_embed_is_guarded(self):
        from django.template.loader import render_to_string

        html = render_to_string("youtube_embed.html", {"videoId": "abc", "chapters": []})
        self.assertIn("if (!window.fishYouTubeEmbed)", html)
        self.assertIn('id="player_abc"', html)


@override_settings(
    CLOUDFLARE_IMAGES_ENABLED=True,
    CLOUDFLARE_IMAGES_ACCOUNT_ID="test-account",
    CLOUDFLARE_IMAGES_API_TOKEN="test-token",
    CLOUDFLARE_IMAGES_ACCOUNT_HASH="test-hash",
)
class CloudflareOrphanCleanupTests(WritableMediaRoot, StandardTestCase):
    """r130: an image deleted while its Cloudflare upload was in flight left the uploaded copy behind."""

    def test_upload_for_a_deleted_image_is_deleted_from_cloudflare(self):
        import io
        from unittest.mock import MagicMock, patch

        from django.core.cache import cache
        from django.core.files.uploadedfile import SimpleUploadedFile
        from django.core.management import call_command
        from PIL import Image as PILImage

        from auctions.models import LotImage

        buffer = io.BytesIO()
        PILImage.new("RGB", (20, 20), "blue").save(buffer, format="JPEG")
        lot = Lot.objects.create(lot_name="Orphan lot", user=self.user, quantity=1, active=False)
        image = LotImage.objects.create(
            lot_number=lot, image=SimpleUploadedFile("gone.jpg", buffer.getvalue(), content_type="image/jpeg")
        )

        def upload_then_vanish(*args, **kwargs):
            LotImage.objects.filter(pk=image.pk).delete()
            response = MagicMock()
            response.json.return_value = {"success": True, "result": {"id": "orphan-id"}}
            return response

        cache.delete("migrate_to_cloudflare_images_lock")
        with (
            patch("auctions.cloudflare_images.requests.post", side_effect=upload_then_vanish),
            patch("auctions.cloudflare_images.requests.delete") as mock_delete,
        ):
            call_command("migrate_to_cloudflare_images")
        self.assertTrue(any("orphan-id" in str(call.args[0]) for call in mock_delete.call_args_list))


class AddEveryoneSkipsPeopleWhoLeftTests(StandardTestCase):
    """Adversarial review: someone who pressed Leave club isn't put back by "add everyone"."""

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Left Club")
        Auction.objects.filter(pk=self.in_person_auction.pk).update(club=self.club)
        ClubMember.objects.create(club=self.club, user=self.user, name="Runner", permission_manage_auctions=True)
        self.tos = AuctionTOS.objects.create(
            auction=self.in_person_auction,
            pickup_location=self.in_person_location,
            name="Walked Away",
            email="walked.away@example.com",
            bidder_number="809",
        )
        self.left = ClubMember.objects.create(
            club=self.club, name="Walked Away", email="walked.away@example.com", is_deleted=True
        )
        ClubHistory.objects.create(
            club=self.club, action="Walked Away left the club", applies_to="MEMBERS", member=self.left
        )
        self.client.force_login(self.user)

    def test_bulk_add_leaves_them_out(self):
        self.client.post(reverse("auction_add_users_to_club", kwargs={"slug": self.in_person_auction.slug}))
        self.left.refresh_from_db()
        self.assertTrue(self.left.is_deleted)
        self.assertEqual(ClubMember.objects.filter(club=self.club, email__iexact="walked.away@example.com").count(), 1)

    def test_single_add_leaves_them_out(self):
        self.client.post(reverse("add_single_auctiontos_to_club", kwargs={"pk": self.tos.pk}))
        self.left.refresh_from_db()
        self.assertTrue(self.left.is_deleted)
