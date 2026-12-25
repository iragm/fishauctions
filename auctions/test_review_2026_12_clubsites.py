"""Regression tests for the club-website fixes from the December 2026 review (slice E_clubsites)."""

import datetime

from django.urls import reverse

from auctions import club_sites
from auctions.models import SiteForm, SitePageRedirect, SitePost, SitePostRedirect
from auctions.test_club_sites import ClubSiteCase


class RenamedThroughAFormTests(ClubSiteCase):
    """A ModelForm writes the new address onto the instance before the save, so the old one is read as stored."""

    def setUp(self):
        super().setUp()
        self.page = club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>We meet</p>")
        self.client.force_login(self.admin)

    def test_page_settings_leave_a_redirect_from_the_old_address(self):
        url = reverse("club_site_page_edit", kwargs={"slug": self.club.slug, "pk": self.page.pk})
        data = {"title": "About", "path": "about-us", "kind": "page", "published": "on", "show_in_menu": "on"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        self.assertTrue(SitePageRedirect.objects.filter(site=self.site, old_path="about", page=self.page).exists())
        self.assertRedirects(self.get("/about/"), "/about-us/", fetch_redirect_response=False)

    def test_the_dialog_goes_to_the_new_address_and_the_old_one_redirects(self):
        response = self.client.post(
            f"/a/clubs/{self.club.slug}/site/dialog/page/{self.page.pk}/",
            {"title": "About", "path": "about-us", "kind": "page", "published": "on", "show_in_menu": "on"},
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.json(), {"saved": True, "go": "/about-us/"})
        self.assertRedirects(self.get("/about/"), "/about-us/", fetch_redirect_response=False)

    def test_a_post_moved_to_another_day_leaves_a_redirect(self):
        post = club_sites.save_post(
            self.site, title="Swap recap", body="<p>Fish</p>", published_on=datetime.date(2026, 3, 1)
        )
        url = reverse("club_site_post_edit", kwargs={"slug": self.club.slug, "pk": post.pk})
        data = {"title": "Swap recap", "published_on": "2026-03-02", "body": "<p>Fish</p>", "published": "on"}
        self.assertEqual(self.client.post(url, data).status_code, 302)
        post = SitePost.objects.get(pk=post.pk)
        self.assertEqual(post.published_on, datetime.date(2026, 3, 2))
        self.assertTrue(SitePostRedirect.objects.filter(site=self.site, old_path="2026/03/01/swap-recap").exists())
        self.assertRedirects(
            self.get("/2026/03/01/swap-recap/"), "/2026/03/02/swap-recap/", fetch_redirect_response=False
        )


class NotANumberTests(ClubSiteCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)

    def test_restoring_a_revision_that_isnt_a_number_is_a_404(self):
        url = reverse("club_site_page_history", kwargs={"slug": self.club.slug, "pk": self.home.pk})
        self.assertEqual(self.client.post(url, {"revision": "abc"}).status_code, 404)

    def test_deleting_an_answer_that_isnt_a_number_is_a_404(self):
        site_form = SiteForm.objects.create(site=self.site, title="Contact us")
        url = reverse("club_site_form_answers", kwargs={"slug": self.club.slug, "pk": site_form.pk})
        self.assertEqual(self.client.post(url, {"action": "delete", "answer": "abc"}).status_code, 404)
