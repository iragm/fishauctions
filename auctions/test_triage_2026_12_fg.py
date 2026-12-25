"""Regression tests for the December 2026 fix list, slices F (accounts and site pages) and G (palette).

Each test names the item it pins (r1, r5, ...) and what was wrong before.
"""

import datetime
import inspect
from unittest.mock import patch

from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from django.conf import settings
from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.contrib.sites.models import Site
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from auctions import app_crashes, email_footer, palette_actions, source_code
from auctions.helper_functions import bin_data
from auctions.models import (
    AppCrash,
    Auction,
    AuctionHistory,
    BapAward,
    Club,
    ClubMember,
    Invoice,
    Lot,
    PickupLocation,
    SearchHistory,
    UserData,
    VolunteerJob,
)
from auctions.test_palette_skills import SkillTestCase
from auctions.test_source_code import SourceTestCase
from auctions.test_support import isolated_cache
from auctions.views.base import _club_points_chart_data

from .tests import StandardTestCase


class ConfirmEmailOnButtonTests(StandardTestCase):
    """r1: a mail scanner opening the confirmation link must not confirm the address."""

    def setUp(self):
        super().setUp()
        self.newcomer = User.objects.create_user(username="newcomer", password="x", email="new@example.com")
        self.address = EmailAddress.objects.create(
            user=self.newcomer, email="new@example.com", verified=False, primary=True
        )
        self.url = reverse("account_confirm_email", args=[EmailConfirmationHMAC(self.address).key])

    def test_opening_the_link_only_shows_the_button(self):
        self.assertFalse(settings.ACCOUNT_CONFIRM_EMAIL_ON_GET)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'type="submit"')
        self.address.refresh_from_db()
        self.assertFalse(self.address.verified)

    def test_pressing_the_button_confirms(self):
        self.client.post(self.url)
        self.address.refresh_from_db()
        self.assertTrue(self.address.verified)


class UnsubscribeOnButtonTests(StandardTestCase):
    """r5: the footer's opt-out link unsubscribed on GET, so link scanners unsubscribed people."""

    def setUp(self):
        super().setUp()
        self.userdata = UserData.objects.get(user=self.user)
        self.url = f"/unsubscribe/{self.userdata.unsubscribe_link}/"

    def test_opening_the_link_changes_nothing(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "<form")
        self.userdata.refresh_from_db()
        self.assertFalse(self.userdata.has_unsubscribed)

    def test_a_one_click_post_without_cookies_unsubscribes(self):
        """RFC 8058: a mail client POSTs ``List-Unsubscribe=One-Click`` with no session or CSRF token."""
        response = Client(enforce_csrf_checks=True).post(self.url, {"List-Unsubscribe": "One-Click"})
        self.assertEqual(response.status_code, 200)
        self.userdata.refresh_from_db()
        self.assertTrue(self.userdata.has_unsubscribed)
        self.assertFalse(self.userdata.email_me_about_new_auctions)

    def test_an_unknown_token_is_not_found(self):
        self.assertEqual(self.client.get("/unsubscribe/not-a-real-token/").status_code, 404)

    def test_an_email_with_the_footer_link_gets_one_click_headers(self):
        from post_office.models import Email

        token = self.userdata.unsubscribe_link
        email = Email.objects.create(
            from_email="site@example.com",
            to=[self.user.email],
            subject="New lots",
            message=f"Unsubscribe: https://club.example.org/a/unsubscribe/{token}/",
            html_message="",
        )
        email.refresh_from_db()
        domain = Site.objects.get_current().domain
        self.assertEqual(email.headers["List-Unsubscribe"], f"<https://{domain}/unsubscribe/{token}/>")
        self.assertEqual(email.headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")

    def test_someone_elses_link_gets_no_headers(self):
        """Only the recipient's own link: a quoted link must not let one click opt out somebody else."""
        token = self.userdata.unsubscribe_link
        body = f"https://example.com/unsubscribe/{token}/"
        self.assertEqual(email_footer.one_click_unsubscribe_headers(body, recipients=["other@example.org"]), {})
        self.assertEqual(email_footer.one_click_unsubscribe_headers("/unsubscribe/not-a-real-token/"), {})

    def test_a_donation_vendor_link_is_not_the_site_opt_out(self):
        self.assertEqual(
            email_footer.one_click_unsubscribe_headers("https://example.com/donations/unsubscribe/abc-123/"), {}
        )


class InvoiceToastWindowTests(StandardTestCase):
    """r23: `/` said "X has ended, view your invoice" on every visit for as long as that was the last
    auction; now only until 10 days after the auction is pretty_much_over."""

    def setUp(self):
        super().setUp()
        UserData.objects.filter(user=self.user).update(last_auction_used=self.online_auction)
        Invoice.objects.filter(pk=self.invoice.pk).update(status="UNPAID")
        self.client.force_login(self.user)

    def _over_since(self, days):
        when = timezone.now() - datetime.timedelta(days=days)
        Auction.objects.filter(pk=self.online_auction.pk).update(date_end=when)
        PickupLocation.objects.filter(auction=self.online_auction).update(pickup_time=when, second_pickup_time=None)

    def _toasts(self):
        response = self.client.get(reverse("home"))
        self.assertEqual(response.status_code, 302)
        return [str(message) for message in get_messages(response.wsgi_request) if "has ended" in str(message)]

    def test_shown_a_few_days_after_the_auction_wound_down(self):
        self._over_since(5)
        self.assertEqual(len(self._toasts()), 1)

    def test_gone_once_ten_days_have_passed(self):
        self._over_since(20)
        self.assertEqual(self._toasts(), [])


class LotSearchHistoryTests(StandardTestCase):
    """r74: "Show more" on a search wrote a SearchHistory row for every further page."""

    def test_only_the_first_page_is_recorded(self):
        before = SearchHistory.objects.count()
        self.client.get(reverse("allLots"), {"q": "guppy"})
        self.client.get(reverse("allLots"), {"q": "guppy", "page": "2"})
        self.assertEqual(SearchHistory.objects.count(), before + 1)


class CrashGroupQueriesTests(StandardTestCase):
    """r76: app_crashes.groups ran three queries for every crash group."""

    def test_groups_take_three_queries_however_many_there_are(self):
        for fingerprint in ("a" * 40, "b" * 40, "c" * 40):
            AppCrash.objects.create(fingerprint=fingerprint, kind="js", platform="android", app_version="1.0")
            AppCrash.objects.create(fingerprint=fingerprint, kind="js", platform="ios", app_version="")
        newest = AppCrash.objects.create(fingerprint="a" * 40, kind="js", platform="ios", app_version="1.1")
        AppCrash.objects.filter(pk=newest.pk).update(createdon=timezone.now() + datetime.timedelta(seconds=5))
        with self.assertNumQueries(3):
            found = app_crashes.groups()
        by_fingerprint = {group["fingerprint"]: group for group in found}
        self.assertEqual(by_fingerprint["a" * 40]["newest"].pk, newest.pk)
        self.assertEqual(by_fingerprint["a" * 40]["platforms"], ["android", "ios"])
        self.assertEqual(by_fingerprint["a" * 40]["app_versions"], ["1.0", "1.1"])
        self.assertEqual(by_fingerprint["b" * 40]["times"], 2)


class BinDataEmptyTests(StandardTestCase):
    """r115: bin_data on an empty queryset with no start bin raised UnboundLocalError."""

    def test_empty_queryset_without_bins_is_all_zero(self):
        self.assertEqual(bin_data(Lot.objects.none(), "winning_price", 4), [0, 0, 0, 0])
        labels, counts = bin_data(
            Lot.objects.none(), "winning_price", 2, add_column_for_high_overflow=True, generate_labels=True
        )
        self.assertEqual(counts, [0, 0, 0])
        self.assertEqual(len(labels), 3)


class OwnPointsChartTests(StandardTestCase):
    """r114: a member's own points chart counted awards on deleted and banned lots; the top-10 chart didn't."""

    def test_banned_and_deleted_lots_are_left_out(self):
        club = Club.objects.create(name="Chart Club", active=True)
        member = ClubMember.objects.create(club=club, user=self.user, name="Chart member")
        today = timezone.localdate()
        banned = Lot.objects.create(
            lot_name="Banned", auction=self.online_auction, auctiontos_seller=self.online_tos, quantity=1, banned=True
        )
        deleted = Lot.objects.create(
            lot_name="Gone", auction=self.online_auction, auctiontos_seller=self.online_tos, quantity=1
        )
        Lot.objects.filter(pk=deleted.pk).update(is_deleted=True)
        BapAward.objects.create(club_member=member, date=today, points=7)
        BapAward.objects.create(club_member=member, date=today, lot=banned, points=100)
        BapAward.objects.create(club_member=member, date=today, lot=deleted, points=100)
        chart = _club_points_chart_data(club, member)
        self.assertEqual(chart["datasets"][0]["data"][-1], 7)


class PaletteFixTests(SkillTestCase):
    """Slice G: r37, r38, r78, r116, r117."""

    def _request(self, user=None):
        request = self.client.request().wsgi_request
        request.user = user or self.user
        request.palette_page = {}
        return request

    def test_a_document_number_past_a_bigint_is_no_such_document(self):
        """r37: the database raised, and the caller got a generic "something went wrong"."""
        document, problem = palette_actions._document_or_problem(self._request(), {"document": "9" * 30})
        self.assertIsNone(document)
        self.assertIn("There's no document", problem["error"])

    def test_which_one_labels_fence_what_other_people_typed(self):
        """r38: option labels carried volunteers' and members' text unfenced."""
        for description in ("Carry tanks", "Carry bags"):
            VolunteerJob.objects.create(
                auction=self.in_person_auction, created_by=self.user, description=description, people_needed=1
            )
        result = self._run("cancel_volunteer_request", {"auction": self.in_person_auction.slug})
        labels = [option["label"] for option in result["options"]]
        self.assertEqual(sorted(labels), ["«Carry bags»", "«Carry tanks»"])
        # The value still matches the request it names.
        self.assertIn("Carry tanks", [option["value"] for option in result["options"]])

    def test_starting_prices_share_one_query_across_a_species(self):
        """r78: one comparables query per lot; lots with a species now share one."""
        from auctions.models import Species

        species = Species.objects.create(common_name="Triage guppy", scientific_name="Poecilia triagei")
        for price in (4, 6, 12):
            Lot.objects.create(
                lot_name="Old guppies",
                auction=self.online_auction,
                auctiontos_seller=self.online_tos,
                auctiontos_winner=self.tosB,
                quantity=1,
                winning_price=price,
                species=species,
                active=False,
            )
        for number in ("502-30", "502-31"):
            Lot.objects.create(
                lot_name=f"Guppies {number}",
                auction=self.in_person_auction,
                auctiontos_seller=self.admin_in_person_tos,
                quantity=1,
                reserve_price=self.in_person_auction.minimum_bid,
                custom_lot_number=number,
                species=species,
            )
        prices = palette_actions._prices_by_species(self.admin_user, {species.pk})
        self.assertEqual(sorted(prices[species.pk]), [4, 6, 12])
        result = self._run("suggest_starting_prices", {"auction": self.in_person_auction.slug}, user=self.admin_user)
        rows = {row["lot_number"]: row for row in result["lots"]}
        self.assertEqual(rows["502-30"]["suggested_start"], "4.00")
        self.assertEqual(rows["502-31"]["sales"], 3)

    def test_library_summaries_do_not_end_in_the_surface(self):
        """r116: "Deleted “X” from the library. (command palette)"."""
        for function in (
            palette_actions.add_document,
            palette_actions.update_document,
            palette_actions.save_transcription,
            palette_actions.delete_document_action,
        ):
            self.assertNotIn("via(request)", inspect.getsource(function), function.__name__)

    def test_volunteer_history_uses_the_auctions_currency(self):
        """r117: the bounty was always written with a dollar sign."""
        UserData.objects.filter(user=self.in_person_auction.created_by).update(preferred_currency="GBP")
        result = self._run(
            "request_volunteers",
            {"auction": self.in_person_auction.slug, "description": "Run the till", "people_needed": 1, "bounty": 5},
        )
        self.assertTrue(result.get("ok"), result)
        line = AuctionHistory.objects.filter(auction=self.in_person_auction, action__startswith="Asked for").latest(
            "pk"
        )
        self.assertIn("(bounty £5)", line.action)


@isolated_cache("triage-fg-source")
@override_settings(SOURCE_CODE_URL="https://github.com/example/fishauctions", SOURCE_CODE_BRANCH="master")
class SourceArchiveCapTests(SourceTestCase):
    """r75: the whole source tarball was read into memory before its size cap was checked."""

    def test_an_oversized_archive_stops_downloading_at_the_cap(self):
        read = []

        class Endless:
            status_code = 200

            def iter_content(self, chunk_size=1):
                while True:
                    read.append(chunk_size)
                    yield b"x" * chunk_size

            def close(self):
                pass

        with (
            patch("auctions.source_code.MAX_ARCHIVE_BYTES", 1 << 17),
            patch("auctions.source_code.requests.get", return_value=Endless()),
            self.assertRaises(source_code.SourceUnavailable),
        ):
            source_code.tree()
        self.assertLessEqual(len(read), 3)


class TOSValidationLoggingTests(StandardTestCase):
    """r36: each keystroke check logged the typed name or email at INFO."""

    def test_typed_names_and_emails_are_not_logged(self):
        self.client.force_login(self.user)
        url = reverse("auctiontos_validation", kwargs={"slug": self.online_auction.slug})
        with self.assertNoLogs("auctions.views.ajax", level="INFO"):
            for data in ({"name": "Nobody Typed"}, {"email": "typed@example.com"}, {"bidder_number": "999"}):
                self.assertEqual(self.client.post(url, data).status_code, 200)
