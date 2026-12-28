"""Regression tests for slices D (clubs) and E (club websites) of the 2026-12-25 fix list."""

import datetime
import uuid
from unittest import mock

from django.contrib.auth.models import User
from django.contrib.messages import get_messages
from django.test import RequestFactory, override_settings
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from auctions import club_sites
from auctions.models import (
    Club,
    ClubAnnouncement,
    ClubLadderSnapshot,
    ClubMember,
    ClubSite,
    ClubSiteDomain,
    DonationVendor,
    SiteForm,
)
from auctions.tests import StandardTestCase

DOMAIN = "auction.test"


def _label():
    return f"c{uuid.uuid4().hex[:12]}"


class _ClubCase(StandardTestCase):
    """A club run by ``admin_user``, with ``user`` as a plain member."""

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name=f"Triage {_label()}")
        self.officer = ClubMember.objects.create(club=self.club, user=self.admin_user, permission_admin=True)
        self.plain = ClubMember.objects.create(club=self.club, user=self.user, name="Plain member")


class BarcodeLengthTests(_ClubCase):
    """r33: the public barcode routes refuse a number longer than a membership number can be."""

    def test_a_long_number_is_not_rendered(self):
        for name in ("club_barcode", "club_barcode_png"):
            with self.subTest(name=name):
                url = reverse(name, kwargs={"slug": self.club.slug, "value": 10**25})
                self.assertEqual(self.client.get(url).status_code, 404)


class MergeIntoDeactivatedMemberTests(_ClubCase):
    """r34: a crafted review POST can't merge into a deactivated member."""

    def test_a_deactivated_target_is_a_404(self):
        source = ClubMember.objects.create(club=self.club, name="Source")
        target = ClubMember.objects.create(club=self.club, name="Gone", is_deleted=True)
        self.client.force_login(self.admin_user)
        url = reverse("club_member_merge", kwargs={"slug": self.club.slug, "pk": source.pk})
        response = self.client.post(url, {"step": "review", "target": target.pk})
        self.assertEqual(response.status_code, 404)
        source.refresh_from_db()
        self.assertFalse(source.is_deleted)


class GrowthChartStartTests(_ClubCase):
    """r66: the membership chart starts at the club's first member, not always ten years back."""

    def test_a_young_club_gets_a_short_chart(self):
        ClubMember.objects.filter(club=self.club).update(createdon=timezone.now() - datetime.timedelta(days=30))
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("club_stats", kwargs={"slug": self.club.slug}))
        self.assertEqual(response.status_code, 200)
        chart = response.context["club_membership_growth"]
        self.assertLessEqual(len(chart["labels"]), 32)
        members = chart["datasets"][0]["data"]
        self.assertEqual(members[-1], 2)


class LadderHistoryTests(StandardTestCase):
    """r70: the ladder history's months come from a distinct query, newest kept."""

    def test_months_are_distinct_and_sorted(self):
        from auctions import club_health

        for month in (datetime.date(2026, 10, 1), datetime.date(2026, 11, 1), datetime.date(2026, 12, 1)):
            for stage in ("a", "b"):
                ClubLadderSnapshot.objects.create(month=month, stage=stage, clubs=1)
        history = club_health.ladder_history(months=2)
        self.assertEqual(history["months"], [datetime.date(2026, 11, 1), datetime.date(2026, 12, 1)])


class ImportMatchColumnsTests(StandardTestCase):
    """r68: matching an import loads only the columns the comparison reads."""

    def test_candidates_defer_everything_else(self):
        from auctions import club_import

        Club.objects.create(name=f"Match {_label()}", homepage="https://example.org")
        club = club_import.match_candidates().first()
        deferred = club.get_deferred_fields()
        self.assertIn("description", deferred)
        self.assertNotIn("name", deferred)


class SelfServiceEditErrorTests(_ClubCase):
    """r102: an invalid self-service edit says why instead of vanishing."""

    def test_the_error_is_shown(self):
        self.client.force_login(self.user)
        url = reverse("club_detail", kwargs={"slug": self.club.slug})
        response = self.client.post(url, {"action": "update", "name": "x" * 300})
        self.assertEqual(response.status_code, 302)
        texts = [str(message) for message in get_messages(response.wsgi_request)]
        self.assertTrue(any(text.startswith("Not saved") for text in texts), texts)
        self.plain.refresh_from_db()
        self.assertEqual(self.plain.name, "Plain member")


class SquareSuccessPageGoneTests(StandardTestCase):
    """r103: the unused Square success page is gone; payment links return to square_payment_success."""

    def test_the_route_is_gone(self):
        with self.assertRaises(NoReverseMatch):
            reverse("square_success")


class AnnouncementEmbedOfficerViewsTests(_ClubCase):
    """r104: the club's own officers loading the announcements embed don't count as website views."""

    def setUp(self):
        super().setUp()
        self.announcement = ClubAnnouncement.objects.create(
            club=self.club, text="Swap meet Sunday", show_on_website=True, sent_at=timezone.now()
        )
        self.url = reverse("club_announcements_embed", kwargs={"slug": self.club.slug})

    def views(self):
        self.announcement.refresh_from_db()
        return self.announcement.website_views

    def test_an_officer_is_not_counted(self):
        self.client.force_login(self.admin_user)
        self.client.get(self.url)
        self.assertEqual(self.views(), 0)

    def test_a_visitor_is_counted(self):
        self.client.get(self.url)
        self.assertEqual(self.views(), 1)


class SuggestClubWordingTests(StandardTestCase):
    """r105: "the organizer's other auction is filed here", not "auction (1) are"."""

    def test_the_source_has_no_one_plural(self):
        import inspect

        from auctions import club_matching

        self.assertNotIn("auction{'s' if count > 1", inspect.getsource(club_matching.suggest_clubs))


class MemberRowLookedUpOnceTests(_ClubCase):
    """r14: inside remembering_club_members, every permission check shares one ClubMember lookup."""

    def test_one_query_for_many_checks(self):
        from auctions.views.base import check_club_permission, club_member_for, remembering_club_members

        with remembering_club_members():
            with self.assertNumQueries(1):
                self.assertTrue(check_club_permission(self.admin_user, self.club, "permission_edit_club"))
                self.assertTrue(check_club_permission(self.admin_user, self.club, "permission_view"))
                self.assertEqual(club_member_for(self.admin_user, self.club), self.officer)
        # Outside the block each check looks again, so a write is never missed.
        with self.assertNumQueries(2):
            check_club_permission(self.admin_user, self.club, "permission_edit_club")
            check_club_permission(self.admin_user, self.club, "permission_view")


@override_settings(SITE_DOMAIN=DOMAIN)
class _SiteCase(_ClubCase):
    def setUp(self):
        super().setUp()
        Club.objects.filter(pk=self.club.pk).update(site_enabled=True)
        self.club.refresh_from_db()
        self.site = ClubSite.objects.create(club=self.club, subdomain=_label())
        self.client.force_login(self.admin_user)


class SponsorLogoLimitTests(_SiteCase):
    """r19: a website editor can change the logo only of a sponsor the site shows."""

    def test_a_hidden_vendor_is_a_404(self):
        hidden = DonationVendor.objects.create(
            club=self.club, name="Shy Fish", last_donated_on=timezone.localdate(), show_on_site=False
        )
        url = reverse("club_site_sponsor_logo", kwargs={"slug": self.club.slug, "pk": hidden.pk})
        self.assertEqual(self.client.post(url).status_code, 404)


class PayAtTheEventTests(_SiteCase):
    """r20: a priced event form saves without PayPal or Square; it's paid at the event."""

    def test_the_price_is_kept(self):
        from auctions.club_site_forms import SiteFormForm

        with mock.patch("auctions.site_forms.takes_payment", return_value=False):
            form = SiteFormForm(
                {"title": "Swap", "sign_up": "on", "is_open": "on", "price": "10"},
                site=self.site,
            )
            form.is_valid()
        self.assertNotIn("price", form.errors)


class DomainCheckOffTheRequestTests(_SiteCase):
    """r71: adding a domain queues its first Cloudflare and DNS check instead of running it in the request."""

    def test_the_check_is_queued(self):
        domain = ClubSiteDomain.objects.create(site=self.site, hostname=f"www.{_label()}.example")
        url = reverse("club_site_domains", kwargs={"slug": self.club.slug})
        with (
            mock.patch("auctions.club_domains.add", return_value=(domain, "")),
            mock.patch("auctions.club_domains.check") as check,
            mock.patch("auctions.tasks.check_club_domain.delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(url, {"action": "add", "hostname": domain.hostname})
        self.assertEqual(response.status_code, 302)
        check.assert_not_called()
        delay.assert_called_once_with(domain.pk)


class PaletteOnlyWhenDrawnTests(_SiteCase):
    """r72: chrome() hands the template the palette to call, not the computed CSS."""

    def test_palette_is_lazy(self):
        from django.contrib.auth.models import AnonymousUser

        request = RequestFactory().get("/")
        request.user = AnonymousUser()
        with mock.patch("auctions.club_sites.palette_css", return_value="/* css */") as palette:
            data = club_sites.chrome(request, self.site)
            palette.assert_not_called()
            self.assertEqual(data["palette_css"](), "/* css */")


class FormsPageTests(_SiteCase):
    """r109: no Google Forms paragraph on the website's forms page."""

    def test_no_google_forms_how_to(self):
        response = self.client.get(reverse("club_site_forms", kwargs={"slug": self.club.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "Google Form")


class SettingsHelpNoteTests(_SiteCase):
    """r107: the website settings page has no "we offer free websites" note."""

    def test_no_note(self):
        response = self.client.get(reverse("club_site", kwargs={"slug": self.club.slug}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "We offer free websites")


class AlreadyOnTheListTests(_SiteCase):
    """r110: a confirmed subscriber who signs up again is told they're on the list; nobody else is."""

    def test_the_thanks(self):
        from auctions.views.club_site import _thanks

        mailing = SiteForm.objects.create(site=self.site, title="News", kind=SiteForm.KIND_MAILING)
        factory = RequestFactory()
        listed = factory.get("/", {"sent": mailing.pk, "listed": "1"})
        listed.user = self.user
        fresh = factory.get("/", {"sent": mailing.pk})
        fresh.user = self.user
        self.assertEqual(_thanks(listed, mailing, None), "You're on the list.")
        self.assertEqual(_thanks(fresh, mailing, None), "Check your email to confirm.")

    def test_only_a_verified_owner_counts(self):
        from allauth.account.models import EmailAddress

        from auctions.views.club_site import _owns_verified_email

        someone = User.objects.create_user(username=_label(), password="pw", email="owner@example.com")
        EmailAddress.objects.create(user=someone, email="owner@example.com", verified=True, primary=True)
        self.assertTrue(_owns_verified_email(someone, "OWNER@example.com"))
        self.assertFalse(_owns_verified_email(someone, "stranger@example.com"))
        self.assertFalse(_owns_verified_email(self.user, "owner@example.com"))
