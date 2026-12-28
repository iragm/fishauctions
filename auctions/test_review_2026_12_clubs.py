"""Regression tests for the December 2026 review of the club pages (slice D_clubs)."""

from django.contrib.auth.models import User
from django.urls import reverse

from auctions import club_emails
from auctions.models import Club, ClubMember
from auctions.tests import StandardTestCase


class ClubReviewBase(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(name="Review Aquarium Society", active=True)
        ClubMember.objects.create(club=self.club, user=self.user, permission_admin=True)

    def club_url(self, name, **kwargs):
        return reverse(name, kwargs={"slug": self.club.slug, **kwargs})


class SignedOutGoesToSignInTests(ClubReviewBase):
    """These pages checked permission before LoginRequiredMixin, so a lapsed session got a bare 403."""

    def test_signed_out_is_sent_to_sign_in(self):
        for name in ("club_barcode_labels", "club_barcode_labels_pdf", "club_announcements"):
            with self.subTest(name=name):
                response = self.client.get(self.club_url(name))
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("account_login"), response["Location"])

    def test_a_member_without_permission_still_gets_403(self):
        plain = User.objects.create_user(username="review_plain", password="pw", email="rp@example.com")
        ClubMember.objects.create(club=self.club, user=plain)
        self.client.force_login(plain)
        for name in ("club_barcode_labels", "club_announcements"):
            with self.subTest(name=name):
                self.assertEqual(self.client.get(self.club_url(name)).status_code, 403)


class ImportMembersLinkTests(ClubReviewBase):
    """Every "Import members" link is a GET to the import URL; it has to arrive at an open upload form."""

    def test_get_opens_the_upload_form_on_the_members_page(self):
        self.client.login(username="my_lot", password="testpassword")
        response = self.client.get(self.club_url("club_member_import"), follow=True)
        self.assertEqual(response.redirect_chain[-1][0], self.club_url("club_admin") + "?import=1")
        self.assertContains(response, 'class="collapse mb-3 show" id="csvImportMembers"')

    def test_the_form_stays_closed_otherwise(self):
        self.client.login(username="my_lot", password="testpassword")
        response = self.client.get(self.club_url("club_admin"))
        self.assertContains(response, 'class="collapse mb-3" id="csvImportMembers"')

    def test_add_edit_alone_is_not_offered_an_import_it_cannot_open(self):
        # A club with nobody else in it, which is when the import button shows at all.
        new_club = Club.objects.create(name="Review Second Society", active=True)
        clerk = User.objects.create_user(username="review_clerk", password="pw", email="rc@example.com")
        ClubMember.objects.create(club=new_club, user=clerk, permission_add_edit=True)
        self.client.force_login(clerk)
        response = self.client.get(reverse("club_admin", kwargs={"slug": new_club.slug}))
        self.assertEqual(response.status_code, 200)
        import_url = reverse("club_member_import", kwargs={"slug": new_club.slug})
        self.assertNotContains(response, f'href="{import_url}"')
        self.assertEqual(self.client.get(import_url).status_code, 403)


class PostOnlyPagesAnswerAGetTests(ClubReviewBase):
    """The help guides and the palette link these as pages; a GET used to be a 405."""

    PAGES = {
        "club_money_add": "club_treasurer_report",
        "club_money_balance": "club_treasurer_report",
        "brevo_connect": "club_brevo_config",
        "brevo_select_list": "club_brevo_config",
        "brevo_sync_now": "club_brevo_config",
        "brevo_disconnect": "club_brevo_config",
        "mailchimp_select_audience": "club_mailchimp_config",
        "mailchimp_sync_now": "club_mailchimp_config",
        "mailchimp_disconnect": "club_mailchimp_config",
        "google_calendar_sync_now": "club_google_calendar_config",
        "google_calendar_disconnect": "club_google_calendar_config",
        "club_discord_fetch_roles": "club_discord_config",
        "club_discord_send_join_message": "club_discord_config",
        "club_link_payment_account": "club_membership_settings",
    }

    def test_a_get_goes_to_the_page_with_the_button(self):
        self.client.login(username="my_lot", password="testpassword")
        for name, target in self.PAGES.items():
            with self.subTest(name=name):
                response = self.client.get(self.club_url(name))
                self.assertRedirects(response, self.club_url(target), fetch_redirect_response=False)

    def test_a_get_writes_nothing(self):
        self.club.brevo_api_key = "xkeysib-test"
        self.club.save()
        self.client.login(username="my_lot", password="testpassword")
        self.client.get(self.club_url("brevo_disconnect"))
        self.club.refresh_from_db()
        self.assertEqual(self.club.brevo_api_key, "xkeysib-test")

    def test_the_permission_check_still_runs_first(self):
        plain = User.objects.create_user(username="review_plain2", password="pw", email="rp2@example.com")
        ClubMember.objects.create(club=self.club, user=plain)
        self.client.force_login(plain)
        self.assertEqual(self.client.get(self.club_url("club_money_add")).status_code, 403)
        self.assertEqual(self.client.get(self.club_url("brevo_disconnect")).status_code, 403)


class CadenceAnswerTests(ClubReviewBase):
    def test_a_token_for_a_deleted_account_is_a_404_not_a_500(self):
        gone = User.objects.create_user(username="review_gone", password="pw", email="rg@example.com")
        token = club_emails.answer_token(self.club, gone)
        gone.delete()
        url = self.club_url("club_cadence_answer", token=token)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.post(url, {"answer": "no_monthly"}).status_code, 404)


class MemberValidationTokenTests(ClubReviewBase):
    """The duplicate-member check returns a matching member's email, phone and address."""

    def test_a_token_caller_outside_the_club_is_refused(self):
        from rest_framework.authtoken.models import Token

        ClubMember.objects.create(club=self.club, name="Review Duplicate", email="dup@example.com")
        outsider = User.objects.create_user(username="review_outsider", password="pw", email="ro@example.com")
        token = Token.objects.create(user=outsider)
        response = self.client.post(
            self.club_url("clubmember_validation"),
            {"name": "Review Duplicate"},
            HTTP_AUTHORIZATION=f"Token {token.key}",
        )
        self.assertEqual(response.status_code, 403)
        self.assertNotIn(b"dup@example.com", response.content)

    def test_an_officer_still_gets_the_check(self):
        ClubMember.objects.create(club=self.club, name="Review Duplicate", email="dup@example.com")
        self.client.login(username="my_lot", password="testpassword")
        response = self.client.post(self.club_url("clubmember_validation"), {"name": "Review Duplicate"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["id_email"], "dup@example.com")
