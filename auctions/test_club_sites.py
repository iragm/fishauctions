"""Club websites (``auctions/club_sites.py``): routing by host, sign-in across, the editor and its skills."""

import datetime
import json
import uuid
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.files.storage import default_storage
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from auctions import club_sites, palette_actions
from auctions.models import (
    AgentProposal,
    Club,
    ClubHistory,
    ClubMember,
    ClubSite,
    SitePage,
    SitePageRedirect,
    SitePageRevision,
)
from auctions.test_mcp_admin import AdminEndpointCase
from auctions.test_support import isolated_cache
from auctions.tests import WritableMediaRoot

DOMAIN = "auction.test"


def _label():
    # Parallel workers share one cache, so every test gets hosts nobody else has looked up.
    return f"c{uuid.uuid4().hex[:12]}"


class RulesTests(TestCase):
    def test_paths(self):
        for raw, expected in (
            ("", ""),
            ("/", ""),
            ("/About/", "About"),
            ("events//2027/", "events/2027"),
            ("notes.html", "notes.html"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(club_sites.normalize_path(raw), (expected, ""))
        for raw in ("a/foo", "A", "sso/x", "static/x", "media", ".well-known/x", "robots.txt", "a b", "../x", "x/./y"):
            with self.subTest(raw=raw):
                self.assertTrue(club_sites.normalize_path(raw)[1])

    @override_settings(SITE_DOMAIN=DOMAIN)
    def test_hostnames(self):
        self.assertEqual(club_sites.normalize_hostname("https://WWW.Example.org:443/x?y"), ("www.example.org", ""))
        self.assertEqual(club_sites.normalize_hostname("bücher.example")[0], "xn--bcher-kva.example")
        for raw in ("1.2.3.4", "localhost", f"x.{DOMAIN}", DOMAIN, "-bad.example", "a..b"):
            with self.subTest(raw=raw):
                self.assertTrue(club_sites.normalize_hostname(raw)[1])

    def test_page_urls(self):
        self.assertEqual(club_sites.page_url(""), "/")
        self.assertEqual(club_sites.page_url("about"), "/about/")
        self.assertEqual(club_sites.page_url("old/notes.html"), "/old/notes.html")

    def test_text_on_a_colour(self):
        self.assertEqual(club_sites.text_on("#ffffff"), "#000000")
        self.assertEqual(club_sites.text_on("#1f5f8b"), "#ffffff")
        self.assertEqual(club_sites.text_on("nonsense"), "#ffffff")


@override_settings(SITE_DOMAIN=DOMAIN)
class ClubSiteCase(TestCase):
    def setUp(self):
        self.club = Club.objects.create(name=f"Tropical {_label()}", site_enabled=True)
        self.site = ClubSite.objects.create(club=self.club, subdomain=_label())
        self.host = f"{self.site.subdomain}.{DOMAIN}"
        self.admin = User.objects.create_user(username=_label(), password="pw", email="a@example.com")
        ClubMember.objects.create(club=self.club, user=self.admin, permission_admin=True)
        self.member = User.objects.create_user(username=_label(), password="pw", email="m@example.com")
        ClubMember.objects.create(club=self.club, user=self.member)
        self.outsider = User.objects.create_user(username=_label(), password="pw", email="o@example.com")
        self.home = club_sites.save_page(self.site, self.admin, title="Welcome", path="", body="<p>Hello fish</p>")

    def get(self, path, client=None, **extra):
        return (client or self.client).get(path, HTTP_HOST=self.host, **extra)


class PublicSiteTests(ClubSiteCase):
    def test_home_page_is_the_clubs_own(self):
        response = self.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Hello fish")
        self.assertContains(response, self.club.name)
        self.assertNotContains(response, settings.NAVBAR_BRAND)
        self.assertNotContains(response, "auction.fish")

    def test_a_club_whose_site_is_off_is_not_answered(self):
        club_sites.set_enabled(self.club, False)
        self.assertEqual(self.get("/").status_code, 400)

    def test_a_page_its_address_and_a_redirect_from_the_old_one(self):
        page = club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>We meet</p>")
        self.assertContains(self.get("/about/"), "We meet")
        self.assertRedirects(self.get("/about"), "/about/", fetch_redirect_response=False)
        club_sites.save_page(self.site, self.admin, page=page, title="About", path="about-us", body=page.body)
        self.assertRedirects(self.get("/about/"), "/about-us/", fetch_redirect_response=False)
        self.assertEqual(self.get("/nothing-here/").status_code, 404)
        # Moving back frees the address from its redirect.
        club_sites.save_page(self.site, self.admin, page=page, title="About", path="about", body=page.body)
        self.assertContains(self.get("/about/"), "We meet")
        self.assertFalse(SitePageRedirect.objects.filter(site=self.site, old_path="about").exists())

    def test_body_is_sanitised_on_save_and_again_when_shown(self):
        page = club_sites.save_page(
            self.site, self.admin, title="X", path="x", body='<p onclick="steal()">Hi</p><script>steal()</script>'
        )
        self.assertNotIn("script", page.body)
        SitePage.objects.filter(pk=page.pk).update(body="<script>steal()</script><p>Hi</p>")
        response = self.get("/x/")
        self.assertNotContains(response, "<script>steal")

    def test_pictures_and_known_embeds_survive_and_others_do_not(self):
        body = (
            '<p><img src="/media/django-summernote/fish.jpg" width="300" onerror="x()"></p>'
            '<img src="javascript:alert(1)"><img src="data:image/png;base64,AAAA">'
            '<iframe src="https://docs.google.com/forms/d/e/x/viewform?embedded=true" width="640" height="900">Loading</iframe>'
            '<iframe src="https://www.youtube.com/embed/abc"></iframe>'
            '<iframe src="https://evil.example/frame"></iframe><iframe src="http://docs.google.com/x"></iframe>'
        )
        cleaned = club_sites.clean_body(body)
        self.assertIn('src="/media/django-summernote/fish.jpg"', cleaned)
        self.assertIn("width:300px", cleaned)
        self.assertNotIn("onerror", cleaned)
        self.assertNotIn("javascript", cleaned)
        self.assertNotIn("data:", cleaned)
        self.assertIn("docs.google.com/forms", cleaned)
        self.assertIn("height:900px", cleaned)
        self.assertIn("youtube.com/embed", cleaned)
        self.assertNotIn("evil.example", cleaned)
        self.assertNotIn("http://docs", cleaned)
        self.assertNotIn("Loading", cleaned)
        self.assertEqual(club_sites.clean_body(cleaned), cleaned)

    def test_members_only_means_paid_up_where_the_club_charges_dues(self):
        club_sites.save_page(self.site, self.admin, title="Secret", path="secret", body="<p>s</p>", members_only=True)
        self.client.force_login(self.member)
        with mock.patch.object(Club, "charges_dues", new_callable=mock.PropertyMock, return_value=True):
            lapsed = self.get("/secret/")
            # Not a missing page: where to renew, without the page's words.
            self.assertContains(lapsed, "This page is for members.", status_code=403)
            self.assertNotContains(lapsed, "<p>s</p>", status_code=403)
            ClubMember.objects.filter(user=self.member).update(membership_last_paid=timezone.localdate())
            self.assertEqual(self.get("/secret/").status_code, 200)

    def test_an_old_address_does_not_reveal_where_a_hidden_page_went(self):
        page = club_sites.save_page(self.site, self.admin, title="Board", path="board", body="")
        club_sites.save_page(
            self.site, self.admin, page=page, title="Board", path="board-2027", body="", members_only=True
        )
        self.assertEqual(self.get("/board/").status_code, 404)

    def test_account_pages_live_on_this_site_only(self):
        response = self.get("/a/password/reset/?x=1")
        self.assertEqual(response["Location"], f"https://{DOMAIN}/password/reset/?x=1")
        self.assertEqual(urlsplit(self.get("/a/admin/")["Location"]).netloc, DOMAIN)
        self.assertEqual(urlsplit(self.get("/a/login/code/")["Location"]).netloc, DOMAIN)
        self.assertEqual(
            self.client.post("/a/password/reset/", {"email": "a@example.com"}, HTTP_HOST=self.host).status_code, 404
        )

    def test_drafts_and_members_only_pages(self):
        club_sites.save_page(self.site, self.admin, title="Draft", path="draft", body="<p>d</p>", published=False)
        club_sites.save_page(self.site, self.admin, title="Secret", path="secret", body="<p>s</p>", members_only=True)
        self.assertEqual(self.get("/draft/").status_code, 404)
        response = self.get("/secret/")
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/a/login/"))
        self.client.force_login(self.outsider)
        self.assertContains(self.get("/secret/"), "This page is for members.", status_code=403)
        self.assertNotContains(self.get("/"), "Secret")
        self.client.force_login(self.member)
        self.assertContains(self.get("/secret/"), "<p>s</p>")
        self.assertContains(self.get("/"), "Secret")
        self.client.force_login(self.admin)
        self.assertContains(self.get("/draft/"), "This is a draft")

    def test_another_clubs_page_is_not_served_here(self):
        other = Club.objects.create(name=f"Other {_label()}", site_enabled=True)
        other_site = ClubSite.objects.create(club=other, subdomain=_label())
        club_sites.save_page(other_site, self.admin, title="Theirs", path="theirs", body="<p>theirs</p>")
        self.assertEqual(self.get("/theirs/").status_code, 404)
        response = self.client.get("/theirs/", HTTP_HOST=f"{other_site.subdomain}.{DOMAIN}")
        self.assertContains(response, "theirs")
        # With no home page of its own, its home is the club's events and announcements, never ours.
        self.assertNotContains(self.client.get("/", HTTP_HOST=f"{other_site.subdomain}.{DOMAIN}"), "Hello fish")

    def test_this_site_is_under_a_on_a_club_host(self):
        response = self.get(f"/a/clubs/{self.club.slug}/")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'href="/a/')
        self.assertEqual(self.get("/robots.txt")["Content-Type"], "text/plain")

    def test_a_bare_link_to_our_own_machinery_goes_on_to_a(self):
        self.assertRedirects(
            self.get("/api/users/lot_notifications/?q=1"),
            "/a/api/users/lot_notifications/?q=1",
            fetch_redirect_response=False,
        )
        response = self.client.post("/lots/1/", HTTP_HOST=self.host)
        self.assertEqual((response.status_code, response["Location"]), (307, "/a/lots/1/"))
        # Words a club would use for a page of its own stay the club's, even where this site has a page.
        self.assertEqual(self.get("/about/").status_code, 404)
        self.assertEqual(self.get("/faq/").status_code, 404)
        club_sites.save_page(self.site, self.admin, title="Our lots", path="lots/1", body="<p>ours</p>")
        self.assertContains(self.get("/lots/1/"), "ours")

    def test_a_websocket_from_the_club_host_is_let_in_and_a_stranger_is_not(self):
        from asgiref.sync import async_to_sync, sync_to_async

        from fishauctions.asgi import ClubSiteOriginValidator

        reached = []

        async def app(scope, receive, send):
            reached.append("app")

        async def refused(scope, receive, send):
            reached.append("refused")

        def connect(origin, host):
            validator = ClubSiteOriginValidator(app)
            validator.fallback = refused
            scope = {"type": "websocket", "headers": [(b"origin", origin.encode()), (b"host", host.encode())]}
            async_to_sync(validator)(scope, None, None)

        # database_sync_to_async closes the connection, which a TestCase's transaction can't survive.
        with mock.patch("channels.db.database_sync_to_async", sync_to_async):
            connect(f"https://{self.host}", f"{self.host}:443")
            connect("https://evil.example", self.host)
            connect(f"https://{self.host}", "evil.example")
            connect("https://evil.example", "evil.example")
        self.assertEqual(reached, ["app", "refused", "refused", "refused"])

    def test_our_own_host_is_untouched(self):
        response = self.client.get("/about/")
        self.assertNotEqual(getattr(response.wsgi_request, "urlconf", None), "auctions.club_site_urls")


class BootstrapBodyTests(TestCase):
    def test_buttons_and_layout_classes_survive(self):
        html = (
            '<div class="row"><div class="col-md-6 card"><div class="card-body alert alert-info">'
            '<a class="btn btn-primary btn-lg" href="https://example.org/join">Join</a>'
            '<a class="btn btn-outline-success" href="/about/">About</a></div></div></div>'
        )
        self.assertEqual(club_sites.clean_body(html), html)

    def test_other_classes_and_dangerous_attributes_go(self):
        cleaned = club_sites.clean_body(
            '<div class="row position-fixed w-100 fixed-top z-3" onclick="x()" style="position:fixed">'
            '<a class="btn btn-primary" href="javascript:alert(1)" onmouseover="x()">Go</a>'
            '<div class="position-fixed">Hi</div></div>'
        )
        self.assertTrue(cleaned.startswith('<div class="row">'))
        for bad in ("position-fixed", "fixed-top", "w-100", "z-3", "onclick", "onmouseover", "javascript:", "position"):
            self.assertNotIn(bad, cleaned)
        self.assertIn('class="btn btn-primary"', cleaned)

    def test_other_sanitisers_still_refuse_bootstrap_classes(self):
        from auctions.html_sanitize import sanitize_summernote_html

        self.assertNotIn("btn", sanitize_summernote_html('<a class="btn btn-primary" href="/x/">Go</a>'))


class WwwRedirectTests(ClubSiteCase):
    def test_www_goes_to_the_apex_keeping_path_and_query(self):
        response = self.client.get("/lots/?q=fish", HTTP_HOST=f"www.{DOMAIN}")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], f"https://{DOMAIN}/lots/?q=fish")

    def test_the_main_domain_is_the_one_setting(self):
        with override_settings(SITE_DOMAIN="staging.example.org"):
            response = self.client.get("/", HTTP_HOST="www.staging.example.org")
        self.assertEqual(response["Location"], "https://staging.example.org/")

    def test_other_www_hosts_are_not_redirected(self):
        self.assertEqual(self.client.get("/", HTTP_HOST=f"www.{self.host}").status_code, 400)


class SignInTests(ClubSiteCase):
    def _start(self, club_client, next_url="/"):
        # First a page saying where they're going, so the trip to another site isn't a surprise.
        explained = self.get(f"/a/login/?next={next_url}", client=club_client)
        self.assertContains(explained, "Continue to sign in")
        response = self.get(f"/a/login/?next={next_url}&go=1", client=club_client)
        self.assertEqual(response.status_code, 302)
        location = urlsplit(response["Location"])
        self.assertEqual(location.netloc, DOMAIN)
        self.assertEqual(location.path, reverse("club_site_authorize"))
        return location

    def test_signing_in_hands_a_one_time_code_to_the_club_host(self):
        club_client, main_client = Client(), Client()
        main_client.force_login(self.member)
        start = self._start(club_client, "/about/")
        response = main_client.get(f"{start.path}?{start.query}")
        self.assertEqual(response.status_code, 302)
        back = urlsplit(response["Location"])
        self.assertEqual((back.netloc, back.path), (self.host, "/sso/callback/"))
        callback = self.get(f"{back.path}?{back.query}", client=club_client)
        self.assertRedirects(callback, "/about/", fetch_redirect_response=False)
        self.assertContains(self.get("/", client=club_client), "Sign out")
        # The code is spent.
        replay = Client()
        self.assertEqual(self.get(f"{back.path}?{back.query}", client=replay).status_code, 400)

    def test_a_code_needs_the_state_this_browser_started_with(self):
        attacker, victim, main_client = Client(), Client(), Client()
        main_client.force_login(self.outsider)
        start = self._start(attacker)
        back = urlsplit(main_client.get(f"{start.path}?{start.query}")["Location"])
        self._start(victim)
        # The victim is sent back to sign in again, still signed out.
        again = self.get(f"{back.path}?{back.query}", client=victim)
        self.assertEqual(again.status_code, 302)
        self.assertTrue(again["Location"].startswith("/a/login/"))
        self.assertNotIn("_auth_user_id", victim.session)

    def test_a_code_is_good_only_on_its_own_host(self):
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        code = club_sites.issue_code(self.member, self.host, "s")
        self.assertIsNone(club_sites.redeem_code(code, f"{other.subdomain}.{DOMAIN}", "s"))
        code = club_sites.issue_code(self.member, self.host, "s")
        self.assertIsNone(club_sites.redeem_code(code, self.host, "t"))
        code = club_sites.issue_code(self.member, self.host, "s")
        self.assertEqual(club_sites.redeem_code(code, self.host, "s"), self.member)

    def test_authorize_sends_codes_only_to_club_hosts(self):
        self.client.force_login(self.member)
        url = reverse("club_site_authorize")
        self.assertEqual(self.client.get(url, {"host": "evil.example", "state": "x"}).status_code, 404)
        # Only the subdomain exactly as stored: the collation's near matches never get a code.
        for near in (f"{self.site.subdomain} .{DOMAIN}", f"ç{self.site.subdomain[1:]}.{DOMAIN}"):
            with self.subTest(host=near):
                self.assertIsNone(club_sites.site_for_host(near))
                self.assertFalse(club_sites.signs_in_here(near))
                self.assertEqual(self.client.get(url, {"host": near, "state": "x"}).status_code, 404)
        club_sites.set_enabled(self.club, False)
        self.assertEqual(self.client.get(url, {"host": self.host, "state": "x"}).status_code, 404)

    def test_a_clubs_own_domain_gets_codes_only_while_it_points_here(self):
        from auctions import club_domains
        from auctions.models import ClubSiteDomain

        host = f"{_label()}.example"
        ClubSiteDomain.objects.create(site=self.site, hostname=host, verified=True)
        self.client.force_login(self.member)
        url = reverse("club_site_authorize")
        with mock.patch.object(club_domains, "points_here", return_value=False):
            self.assertEqual(self.client.get("/", HTTP_HOST=host).status_code, 200)
            # Signing in there moves to the club's address here, which always can.
            self.assertEqual(
                self.client.get("/a/login/?next=/about/", HTTP_HOST=host)["Location"],
                f"https://{self.host}/a/login/?next=/about/",
            )
            # The quiet check never moves a visitor off the club's domain.
            self.assertEqual(self.client.get("/a/login/?next=/about/&silent=1", HTTP_HOST=host)["Location"], "/about/")
            self.assertEqual(self.client.get(url, {"host": host, "state": "x"}).status_code, 404)
        with mock.patch.object(club_domains, "points_here", return_value=True):
            response = self.client.get(url, {"host": host, "state": "x"})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(urlsplit(response["Location"]).netloc, host)
            # Unverifying it stops it answering at once, cache or no cache.
            self.site.domains.update(verified=False)
            self.assertEqual(self.client.get("/", HTTP_HOST=host).status_code, 400)
            self.assertEqual(self.client.get(url, {"host": host, "state": "x"}).status_code, 404)

    def test_next_never_leaves_the_club_host(self):
        club_client = Client()
        self.get("/a/login/?next=https://evil.example/&go=1", client=club_client)
        self.assertEqual(club_client.session["club_site_sso"]["next"], "/")
        signed_in = Client()
        signed_in.force_login(self.member)
        for bad in ("https://evil.example/", "//evil.example/", "/\\evil.example/"):
            with self.subTest(next=bad):
                response = self.get("/a/login/", client=signed_in, data={"next": bad})
                self.assertRedirects(response, "/", fetch_redirect_response=False)
        response = self.get("/a/login/", client=signed_in, data={"next": "/about/"})
        self.assertRedirects(response, "/about/", fetch_redirect_response=False)


class EditorTests(ClubSiteCase):
    def test_only_settings_editors_reach_the_editor(self):
        url = reverse("club_site", kwargs={"slug": self.club.slug})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 200)
        club_sites.set_enabled(self.club, False)
        self.assertEqual(self.client.get(url).status_code, 404)

    def test_adding_changing_and_restoring_a_page(self):
        self.client.force_login(self.admin)
        add = reverse("club_site_page_add", kwargs={"slug": self.club.slug})
        data = {"title": "Meetings", "path": "/meetings/", "published": "on"}
        response = self.client.post(add, data)
        # A new page opens on the website itself, ready to be written.
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].endswith("/meetings/?edit=1"))
        page = SitePage.objects.get(site=self.site, path="meetings")
        club_sites.save_page(self.site, self.admin, page=page, title="Meetings", path="meetings", body="<p>One</p>")
        edit = reverse("club_site_page_edit", kwargs={"slug": self.club.slug, "pk": page.pk})
        # Its settings never touch its words.
        self.client.post(edit, {**data, "title": "Our meetings"})
        page.refresh_from_db()
        self.assertEqual((page.title, page.body), ("Our meetings", "<p>One</p>"))
        club_sites.save_page(self.site, self.admin, page=page, title="Our meetings", path="meetings", body="<p>Two</p>")
        first = page.revisions.filter(body="<p>One</p>").order_by("saved_on", "pk").first()
        history = reverse("club_site_page_history", kwargs={"slug": self.club.slug, "pk": page.pk})
        self.client.post(history, {"revision": first.pk})
        page.refresh_from_db()
        self.assertEqual(page.body, "<p>One</p>")
        # A deleted account leaves a revision with nobody who saved it.
        page.revisions.update(saved_by=None)
        self.assertEqual(self.client.get(history).status_code, 200)

    def test_an_address_the_site_uses_or_another_page_has_is_refused(self):
        self.client.force_login(self.admin)
        add = reverse("club_site_page_add", kwargs={"slug": self.club.slug})
        for path in ("a/clubs", ""):
            with self.subTest(path=path):
                response = self.client.post(add, {"title": "T", "path": path, "body": "", "menu_order": 0})
                self.assertEqual(response.status_code, 200)
        self.assertEqual(SitePage.objects.filter(site=self.site).count(), 1)

    def test_a_page_of_another_club_is_out_of_reach(self):
        other_site = ClubSite.objects.create(
            club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label()
        )
        theirs = club_sites.save_page(other_site, self.admin, title="Theirs", path="t", body="")
        self.client.force_login(self.admin)
        url = reverse("club_site_page_edit", kwargs={"slug": self.club.slug, "pk": theirs.pk})
        self.assertEqual(self.client.post(url, {"action": "delete"}).status_code, 404)
        self.assertTrue(SitePage.objects.filter(pk=theirs.pk).exists())

    def test_revisions_are_capped(self):
        with mock.patch.object(club_sites, "REVISIONS_KEPT", 3):
            for n in range(5):
                club_sites.save_page(
                    self.site, self.admin, page=self.home, title="Welcome", path="", body=f"<p>{n}</p>"
                )
        self.assertEqual(SitePageRevision.objects.filter(page=self.home).count(), 3)
        self.assertEqual(self.home.revisions.first().body, "<p>4</p>")

    def test_only_a_superuser_turns_a_site_on(self):
        club = Club.objects.create(name=_label())
        ClubMember.objects.create(club=club, user=self.admin, permission_admin=True)
        url = reverse("club_site_enable", kwargs={"slug": club.slug})
        self.client.force_login(self.admin)
        self.assertEqual(self.client.post(url, {"enabled": "1"}).status_code, 403)
        owner = User.objects.create_superuser(_label(), "s@example.com", "pw")
        self.client.force_login(owner)
        self.client.post(url, {"enabled": "1"})
        club.refresh_from_db()
        self.assertTrue(club.site_enabled)
        self.assertTrue(ClubSite.objects.filter(club=club).exists())


class SkillTests(ClubSiteCase):
    def run_skill(self, name, params, user=None):
        request = RequestFactory().post("/")
        request.user = user or self.admin
        request.palette_page = {}
        return palette_actions.run_action(request, name, {"club": self.club.name, **params})

    def test_an_agent_builds_a_page(self):
        result = self.run_skill(
            "save_site_page", {"title": "Bylaws", "path": "about/bylaws", "body_html": "<p>Rules</p>"}
        )
        self.assertNotIn("error", result, result)
        page = SitePage.objects.get(site=self.site, path="about/bylaws")
        result = self.run_skill("read_site_page", {"page": "/about/bylaws/"})
        self.assertEqual(result["body_html"], "<p>Rules</p>")
        self.run_skill("save_site_page", {"page": "Bylaws", "body_html": "<p>New rules</p>", "members_only": True})
        page.refresh_from_db()
        self.assertTrue(page.members_only)
        self.assertEqual(page.title, "Bylaws")
        version = self.run_skill("read_site_page", {"page": "Bylaws"})["versions"][-1]["version"]
        self.run_skill("restore_site_page", {"page": "Bylaws", "version": version})
        page.refresh_from_db()
        self.assertEqual(page.body, "<p>Rules</p>")
        listed = self.run_skill("club_site", {})
        self.assertIn("/about/bylaws/", [row["path"] for row in listed["pages"]])
        self.run_skill("remove_site_page", {"page": "Bylaws"})
        self.assertFalse(SitePage.objects.filter(pk=page.pk).exists())

    def test_colours_and_address(self):
        new = _label()
        result = self.run_skill("set_club_site", {"subdomain": new, "primary_color": "#00AA00"})
        self.assertNotIn("error", result, result)
        self.site.refresh_from_db()
        self.assertEqual((self.site.subdomain, self.site.primary_color), (new, "#00aa00"))
        # The old address stops answering at once.
        self.assertEqual(self.get("/").status_code, 400)
        self.assertEqual(self.client.get("/", HTTP_HOST=f"{new}.{DOMAIN}").status_code, 200)
        self.assertIn("error", self.run_skill("set_club_site", {"primary_color": "red"}))

    def test_members_and_strangers_cant(self):
        for user in (self.member, self.outsider):
            with self.subTest(user=user.username):
                result = self.run_skill("save_site_page", {"title": "Mine", "path": "mine"}, user=user)
                self.assertIn("error", result)
        self.assertFalse(SitePage.objects.filter(path="mine").exists())

    def test_a_site_that_is_off_has_no_skills(self):
        club_sites.set_enabled(self.club, False)
        self.assertIn("isn't turned on", self.run_skill("club_site", {})["error"])


class DeletedPageTests(SkillTests):
    """Deleting a page hides it everywhere and keeps it to restore for ``DELETED_PAGE_DAYS``."""

    def setUp(self):
        super().setUp()
        self.page = club_sites.save_page(self.site, self.admin, title="Swap", path="swap", body="<p>Fish</p>")
        club_sites.save_page(self.site, self.admin, page=self.page, title="Swap", path="swap-meet", body="<p>Fish</p>")
        self.client.force_login(self.admin)
        edit = reverse("club_site_page_edit", kwargs={"slug": self.club.slug, "pk": self.page.pk})
        self.client.post(edit, {"action": "delete"})
        self.pages_url = reverse("club_site_pages", kwargs={"slug": self.club.slug})

    def test_a_deleted_page_is_gone_from_the_site_and_the_editor(self):
        self.assertIsNotNone(SitePage.all_objects.get(pk=self.page.pk).deleted_at)
        self.assertEqual(self.get("/swap-meet/").status_code, 404)
        # Nor does its old address lead to it.
        self.assertEqual(self.get("/swap/").status_code, 404)
        self.assertNotIn("Swap", [item["label"] for item in club_sites.menu(self.site)])
        self.assertNotIn("/swap-meet/", [row["path"] for row in self.run_skill("club_site", {})["pages"]])
        self.assertIn("error", self.run_skill("read_site_page", {"page": "Swap"}))
        history = reverse("club_site_page_history", kwargs={"slug": self.club.slug, "pk": self.page.pk})
        self.assertEqual(self.client.get(history).status_code, 404)
        listing = self.client.get(self.pages_url).content.decode()
        self.assertIn("Deleted pages", listing)
        self.assertIn(f'name="restore" value="{self.page.pk}"', listing)

    def test_restoring_puts_it_back_with_its_history(self):
        self.client.post(self.pages_url, {"restore": self.page.pk})
        self.assertEqual(self.get("/swap-meet/").status_code, 200)
        self.assertEqual(self.get("/swap/")["Location"].rstrip("/").rsplit("/", 1)[-1], "swap-meet")
        self.assertEqual(SitePage.objects.get(pk=self.page.pk).revisions.count(), 2)
        self.assertNotIn("Deleted pages", self.client.get(self.pages_url).content.decode())
        self.assertTrue(
            ClubHistory.objects.filter(club=self.club, action__startswith="Restored the website page").exists()
        )

    def test_an_agent_deletes_and_restores_by_title(self):
        self.client.post(self.pages_url, {"restore": self.page.pk})
        result = self.run_skill("remove_site_page", {"page": "Swap"})
        self.assertIn(f"{club_sites.DELETED_PAGE_DAYS} days", result["summary"])
        self.assertEqual(self.run_skill("club_site", {})["deleted_pages"][0]["title"], "Swap")
        result = self.run_skill("restore_site_page", {"page": "Swap"})
        self.assertNotIn("error", result, result)
        self.assertTrue(SitePage.objects.filter(pk=self.page.pk).exists())

    def test_the_tools_say_how_long_a_page_waits(self):
        for name in ("remove_site_page", "restore_site_page"):
            self.assertIn(f"{club_sites.DELETED_PAGE_DAYS} days", palette_actions.ACTIONS[name].description)

    def test_another_page_at_its_address_replaces_it(self):
        club_sites.save_page(self.site, self.admin, title="New swap", path="swap-meet", body="")
        self.assertFalse(SitePage.all_objects.filter(pk=self.page.pk).exists())

    def test_old_deleted_pages_are_purged(self):
        later = timezone.now() + datetime.timedelta(days=club_sites.DELETED_PAGE_DAYS + 1)
        self.assertTrue(club_sites.deleted_pages(self.site).filter(pk=self.page.pk).exists())
        self.assertEqual(club_sites.purge_deleted_pages(now=later), 1)
        self.assertFalse(SitePage.all_objects.filter(pk=self.page.pk).exists())
        self.assertFalse(SitePageRevision.objects.filter(page_id=self.page.pk).exists())
        # And a page restored from too long ago can't be.
        self.assertEqual(self.client.post(self.pages_url, {"restore": self.page.pk}).status_code, 404)


class EnableThroughProposalTests(AdminEndpointCase):
    def test_the_owner_approves_turning_a_club_site_on(self):
        club = Club.objects.create(name=f"Proposed {_label()}")
        result = self.call(
            "propose_change",
            {"summary": "Turn the website on", "steps": [{"tool": "enable_club_site", "arguments": {"club": club.pk}}]},
        )
        self.assertFalse(result["isError"], result)
        club.refresh_from_db()
        self.assertFalse(club.site_enabled)
        proposal = AgentProposal.objects.get(status=AgentProposal.STATUS_PENDING)
        self.client.force_login(self.owner)
        self.client.post(reverse("agent_proposals"), {"pk": proposal.pk, "decision": "approve"})
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, AgentProposal.STATUS_APPLIED, proposal.results)
        club.refresh_from_db()
        self.assertTrue(club.site_enabled)

    def test_an_unknown_club_is_refused_when_proposed(self):
        result = self.call(
            "propose_change",
            {"summary": "x", "steps": [{"tool": "enable_club_site", "arguments": {"club": "No Such Club"}}]},
        )
        self.assertTrue(result["isError"] or "no one club" in str(result).lower(), result)


class SectionTests(ClubSiteCase):
    def test_each_theme_is_a_class_on_the_page(self):
        for theme, _label in ClubSite.THEME_CHOICES:
            ClubSite.objects.filter(pk=self.site.pk).update(theme=theme)
            self.assertContains(self.get("/"), f'class="theme-{theme}"')

    def test_news_lives_at_wordpress_addresses(self):
        import datetime

        club_sites.save_page(self.site, self.admin, title="News", path="news", body="", kind="news")
        post = club_sites.save_post(
            self.site, title="Fall swap!", body="<p>Swap</p>", published_on=datetime.date(2024, 9, 3)
        )
        hidden = club_sites.save_post(
            self.site,
            title="Fall swap!",
            body="<p>Directory</p>",
            published_on=datetime.date(2024, 9, 3),
            members_only=True,
        )
        self.assertEqual(club_sites.post_url(post), "/2024/09/03/fall-swap/")
        self.assertEqual(hidden.slug, "fall-swap-2")
        self.assertContains(self.get("/2024/09/03/fall-swap/"), "Swap")
        self.assertRedirects(self.get("/2024/09/03/fall-swap"), "/2024/09/03/fall-swap/", fetch_redirect_response=False)
        self.assertEqual(self.get("/2024/02/31/fall-swap/").status_code, 404)
        news = self.get("/news/")
        self.assertContains(news, "/2024/09/03/fall-swap/")
        self.assertNotContains(news, "fall-swap-2")
        self.assertEqual(self.get("/2024/09/03/fall-swap-2/").status_code, 302)

    def test_board_shows_an_email_only_when_the_club_says_so(self):
        from auctions.models import SiteOfficer

        club_sites.save_page(self.site, self.admin, title="Board", path="board", body="", kind="board")
        SiteOfficer.objects.create(site=self.site, title="President", name="Pat", email="pat@example.com")
        SiteOfficer.objects.create(
            site=self.site, title="Treasurer", name="Sam", email="sam@example.com", show_email=True
        )
        response = self.get("/board/")
        self.assertContains(response, "President")
        self.assertNotContains(response, "pat@example.com")
        self.assertContains(response, "sam@example.com")

    def test_sponsors_are_thanked_for_a_year_after_their_last_gift(self):
        import datetime

        from django.utils import timezone

        from auctions.models import DonationVendor

        club_sites.save_page(self.site, self.admin, title="Sponsors", path="sponsors", body="", kind="sponsors")
        today = timezone.localdate()
        DonationVendor.objects.create(
            club=self.club, name="Recent Fish", last_donated_on=today, website="javascript:x()"
        )
        DonationVendor.objects.create(
            club=self.club, name="Old Fish", last_donated_on=today - datetime.timedelta(days=400)
        )
        DonationVendor.objects.create(club=self.club, name="Shy Fish", last_donated_on=today, show_on_site=False)
        received = DonationVendor.objects.create(club=self.club, name="New Fish", status=DonationVendor.STATUS_RECEIVED)
        self.assertEqual(received.last_donated_on, today)
        response = self.get("/sponsors/")
        self.assertContains(response, "Recent Fish")
        self.assertContains(response, "New Fish")
        self.assertNotContains(response, "Old Fish")
        self.assertNotContains(response, "Shy Fish")
        self.assertNotContains(response, "javascript")

    def test_menu_links_are_web_addresses_only(self):
        from auctions.models import SiteMenuLink

        SiteMenuLink.objects.create(site=self.site, label="Facebook", url="https://facebook.com/groups/x", menu_order=5)
        SiteMenuLink.objects.create(site=self.site, label="Bad", url="javascript:alert(1)")
        response = self.get("/")
        self.assertContains(response, "https://facebook.com/groups/x")
        self.assertNotContains(response, "javascript:")
        self.assertEqual(club_sites.safe_link("example.org/shop"), "https://example.org/shop")
        self.assertEqual(club_sites.safe_link("//evil.example"), "")


class EditingOnTheSiteTests(ClubSiteCase):
    """Requests 59 to 65: editing in place, the menu dragged, the board from permissions, signing in quietly."""

    def _editor_client(self):
        client = Client()
        client.force_login(self.admin)
        return client

    def test_an_editor_changes_a_page_in_place_on_the_clubs_own_host(self):
        client = self._editor_client()
        page = self.get("/", client=client)
        self.assertContains(page, "data-edit-toggle")
        self.assertContains(page, "Add a page")
        # Phones get short labels so the tools fit one row; the full name stays for screen readers.
        self.assertContains(page, 'aria-label="Website settings"')
        self.assertContains(page, '<span class="site-tool-short" aria-hidden="true">Site</span>')
        url = reverse("club_site_page_inline", kwargs={"slug": self.club.slug, "pk": self.home.pk})
        response = client.post(
            "/a" + url,
            json.dumps({"title": "Hello", "body": "<p>New text</p><script>alert(1)</script>"}),
            content_type="application/json",
            HTTP_HOST=self.host,
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.home.refresh_from_db()
        self.assertEqual(self.home.title, "Hello")
        self.assertIn("New text", self.home.body)
        self.assertNotIn("script", self.home.body)
        self.assertEqual(self.home.revisions.count(), 2)
        blank = client.post(
            "/a" + url, json.dumps({"title": " "}), content_type="application/json", HTTP_HOST=self.host
        )
        self.assertEqual(blank.status_code, 400)
        # Nobody else: a member sees no tools and can't save.
        member = Client()
        member.force_login(self.member)
        self.assertNotContains(self.get("/", client=member), "data-edit-toggle")
        denied = member.post(
            "/a" + url, json.dumps({"title": "x"}), content_type="application/json", HTTP_HOST=self.host
        )
        self.assertEqual(denied.status_code, 403)
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        theirs = club_sites.save_page(other, self.admin, title="Theirs", path="t", body="")
        wrong = reverse("club_site_page_inline", kwargs={"slug": self.club.slug, "pk": theirs.pk})
        self.assertEqual(client.post(wrong, "{}", content_type="application/json").status_code, 404)

    def test_the_website_permission_is_enough_to_edit_it(self):
        editor = User.objects.create_user(username=_label(), password="pw")
        ClubMember.objects.create(club=self.club, user=editor, permission_edit_website=True)
        self.assertTrue(club_sites.can_edit(editor, self.club))
        self.client.force_login(editor)
        self.assertEqual(self.client.get(reverse("club_site", kwargs={"slug": self.club.slug})).status_code, 200)
        # Not the club's other settings.
        self.assertEqual(self.client.get(reverse("club_setup", kwargs={"slug": self.club.slug})).status_code, 403)
        # Nor the site's address, domains, imports or visitors' answers.
        self.assertFalse(club_sites.can_manage(editor, self.club))
        for name in ("club_site_domains", "club_site_import"):
            self.assertEqual(self.client.get(reverse(name, kwargs={"slug": self.club.slug})).status_code, 403)
        old = self.site.subdomain
        self.client.post(
            reverse("club_site_theme", kwargs={"slug": self.club.slug}),
            {
                "subdomain": "moved-" + old[:20],
                "theme": self.site.theme,
                "primary_color": "#123456",
                "accent_color": "#654321",
                "home_announcements": 3,
                "events_upcoming": 10,
                "events_past": 0,
            },
        )
        self.site.refresh_from_db()
        self.assertEqual(self.site.subdomain, old)
        self.assertEqual(self.site.primary_color, "#123456")

    def test_the_menu_and_board_are_dragged_into_order(self):
        from auctions.models import SiteMenuLink, SiteOfficer

        about = club_sites.save_page(self.site, self.admin, title="About", path="about", body="", menu_order=1)
        link = SiteMenuLink.objects.create(site=self.site, label="Facebook", url="https://facebook.com/x", menu_order=2)
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        theirs = club_sites.save_page(other, self.admin, title="Theirs", path="t", body="", menu_order=7)
        self.client.force_login(self.admin)
        url = reverse("club_site_order", kwargs={"slug": self.club.slug, "what": "menu"})
        keys = [f"link-{link.pk}", f"page-{theirs.pk}", f"page-{about.pk}", f"page-{self.home.pk}", "nonsense"]
        response = self.client.post(url, json.dumps({"items": keys}), content_type="application/json")
        self.assertEqual(response.json()["moved"], 3)
        labels = [item["label"] for item in club_sites.menu(self.site)]
        self.assertEqual(labels, ["Facebook", "About", "Welcome"])
        theirs.refresh_from_db()
        self.assertEqual(theirs.menu_order, 7)
        bad = self.client.post(url, "not json", content_type="application/json")
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(
            self.client.post(
                reverse("club_site_order", kwargs={"slug": self.club.slug, "what": "x"}),
                "{}",
                content_type="application/json",
            ).status_code,
            404,
        )
        first = SiteOfficer.objects.create(site=self.site, title="President", name="Pat", order=1)
        second = SiteOfficer.objects.create(site=self.site, title="Treasurer", name="Sam", order=2)
        board = reverse("club_site_order", kwargs={"slug": self.club.slug, "what": "board"})
        self.client.post(board, json.dumps({"items": [second.pk, first.pk]}), content_type="application/json")
        self.assertEqual(list(self.site.officers.values_list("name", flat=True)), ["Sam", "Pat"])
        # A new page or link goes on the end of the menu.
        self.client.post(
            reverse("club_site_page_add", kwargs={"slug": self.club.slug}),
            {"title": "Last", "path": "last", "body": "", "published": "on", "show_in_menu": "on"},
        )
        self.assertEqual(club_sites.menu(self.site)[-1]["label"], "Last")

    def test_every_club_permission_has_a_board_role(self):
        from auctions.views import CLUB_PERMISSION_FIELDS

        self.assertEqual({flag for flag, _role in club_sites.PERMISSION_ROLES}, set(CLUB_PERMISSION_FIELDS))

    def test_events_have_their_own_pages_on_the_site(self):
        import datetime

        from auctions.models import ClubEvent

        soon = timezone.now() + datetime.timedelta(days=3)
        event = ClubEvent.objects.create(club=self.club, title="Spring swap", date_start=soon, description="Bring fish")
        past = ClubEvent.objects.create(
            club=self.club, title="Old swap", date_start=timezone.now() - datetime.timedelta(days=30)
        )
        elsewhere = ClubEvent.objects.create(club=Club.objects.create(name=_label()), title="Theirs", date_start=soon)
        club_sites.save_page(self.site, self.admin, title="Events", path="events", body="", kind="events")
        listing = self.get("/events/")
        self.assertContains(listing, 'href="/events/spring-swap/"')
        self.assertContains(listing, "Bring fish")
        self.assertNotContains(listing, "Old swap")
        ClubSite.objects.filter(pk=self.site.pk).update(events_past=5)
        self.assertContains(self.get("/events/"), "Old swap")
        detail = self.get("/events/spring-swap/")
        self.assertContains(detail, "Bring fish")
        self.assertContains(detail, f'class="theme-{self.site.theme}"')
        # The number the address used to end in still finds it.
        self.assertRedirects(self.get(f"/events/{event.pk}/"), "/events/spring-swap/", fetch_redirect_response=False)
        self.assertEqual(self.get(f"/events/{past.slug}/").status_code, 200)
        self.assertEqual(self.get(f"/events/{elsewhere.slug}/").status_code, 404)
        self.assertEqual(self.get(f"/events/{elsewhere.pk}/").status_code, 404)
        self.assertEqual(self.get("/about/spring-swap/").status_code, 404)
        SitePage.objects.filter(site=self.site, path="events").update(published=False)
        self.assertEqual(self.get("/events/spring-swap/").status_code, 404)

    def test_an_event_page_has_its_links_picture_map_and_calendar(self):
        import datetime

        from auctions.models import ClubEvent

        soon = timezone.now() + datetime.timedelta(days=3)
        event = ClubEvent.objects.create(
            club=self.club,
            title="Fish expo",
            date_start=soon,
            location="1 Main St, Springfield",
            description="Flyer: https://example.com/flyer.jpg",
            facebook_event_url="https://www.facebook.com/events/123/",
            discord_event_id="555",
        )
        Club.objects.filter(pk=self.club.pk).update(discord_server_id="777")
        club_sites.save_page(self.site, self.admin, title="Events", path="events", body="", kind="events")
        page = self.get("/events/fish-expo/")
        self.assertContains(page, '<a href="https://example.com/flyer.jpg"')
        self.assertContains(page, 'href="https://www.facebook.com/events/123/"')
        self.assertContains(page, 'href="https://discord.com/events/777/555"')
        self.assertContains(page, "facebook.com/sharer/sharer.php?u=")
        self.assertContains(page, "maps.google.com/maps?output=embed&amp;q=1+Main+St")
        self.assertContains(page, "google.com/maps/dir/?api=1&amp;destination=")
        self.assertContains(page, "webcal://")
        self.assertNotContains(page, "site-event-image")
        import tempfile

        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            from auctions import club_events

            self.assertEqual(club_events.set_image(event, _png()), "")
            event.refresh_from_db()
            self.assertTrue(event.image.name.startswith("club_events/"))
            page = self.get("/events/fish-expo/")
            self.assertContains(page, "site-event-image")
            self.assertContains(page, f'property="og:image" content="http://{self.host}{event.image.url}"')
            self.assertTrue(club_events.set_image(event, b"not a picture"))
            self.assertEqual(club_events.set_image(event, None), "")
            event.refresh_from_db()
            self.assertFalse(event.image)

    def test_an_auctions_event_goes_to_the_auction(self):
        import datetime

        from auctions.models import Auction, ClubEvent

        Club.objects.filter(pk=self.club.pk).update(add_auctions_to_calendar=True)
        self.club.refresh_from_db()
        auction = Auction.objects.create(
            created_by=self.admin,
            title="January auction",
            date_start=timezone.now() + datetime.timedelta(days=5),
            club=self.club,
            is_online=False,
            promote_this_auction=True,
            summernote_description="<p>No sick fish</p>",
        )
        event = ClubEvent.objects.get(auction=auction)
        club_sites.save_page(self.site, self.admin, title="Meetings", path="meetings", body="", kind="events")
        listing = self.get("/meetings/")
        on_site = f"/a/auctions/{auction.slug}/"
        self.assertContains(listing, f'href="{on_site}"')
        self.assertNotContains(listing, "site-event-details")
        # The old numbered address goes to the auction too.
        self.assertRedirects(self.get(f"/meetings/{event.pk}/"), on_site, fetch_redirect_response=False)
        self.assertNotIn(f"/meetings/{event.slug}/", club_sites.sitemap_xml(self.site))
        # What the club wrote for it shows in the list and above the auction's rules.
        event.description = "Doors at 6:30, see https://example.com/map"
        event.description_is_custom = True
        event.save()
        self.assertContains(self.get("/meetings/"), "Doors at 6:30")
        page = self.client.get(reverse("auction_main", kwargs={"slug": auction.slug})).content.decode()
        self.assertIn('<a href="https://example.com/map"', page)
        self.assertLess(page.rindex("Doors at 6:30"), page.rindex("<p>No sick fish</p>"))

    def test_the_home_page_shows_the_latest_announcements(self):
        from auctions.models import ClubAnnouncement

        for n in range(4):
            ClubAnnouncement.objects.create(club=self.club, text=f"Notice {n}", sent_at=timezone.now())
        later = ClubAnnouncement.objects.create(club=self.club, text="Not yet")
        ClubAnnouncement.objects.filter(pk=later.pk).update(sent_at=None)
        ClubAnnouncement.objects.create(club=self.club, text="Not here", sent_at=timezone.now(), show_on_website=False)
        self.assertEqual(self.get("/").content.decode().count('class="site-announcement"'), 1)
        ClubSite.objects.filter(pk=self.site.pk).update(home_announcements=3)
        home = self.get("/")
        self.assertEqual(home.content.decode().count('class="site-announcement"'), 3)
        self.assertNotContains(home, "Not yet")
        self.assertNotContains(home, "Not here")
        ClubSite.objects.filter(pk=self.site.pk).update(home_announcements=0)
        self.assertNotContains(self.get("/"), "site-announcement")
        club_sites.save_page(self.site, self.admin, title="About", path="about", body="")
        ClubSite.objects.filter(pk=self.site.pk).update(home_announcements=3)
        self.assertNotContains(self.get("/about/"), "site-announcement")

    def test_settings_take_a_theme_and_counts(self):
        self.client.force_login(self.admin)
        url = reverse("club_site_theme", kwargs={"slug": self.club.slug})
        page = self.client.get(url)
        self.assertContains(page, "theme-picker")
        self.assertContains(page, 'value="dark"')
        data = {
            "subdomain": self.site.subdomain,
            "theme": "dark",
            "primary_color": "#112233",
            "accent_color": "#445566",
            "home_announcements": 5,
            "events_upcoming": 4,
            "events_past": 2,
        }
        self.client.post(url, data)
        self.site.refresh_from_db()
        self.assertEqual((self.site.theme, self.site.home_announcements, self.site.events_past), ("dark", 5, 2))
        self.client.post(url, {**data, "home_announcements": 500})
        self.site.refresh_from_db()
        self.assertEqual(self.site.home_announcements, 5)

    def test_the_page_form_explains_itself(self):
        self.client.force_login(self.admin)
        page = self.client.get(reverse("club_site_page_add", kwargs={"slug": self.club.slug}))
        self.assertContains(page, 'autocomplete="off"')
        self.assertContains(page, "data-suggest")
        # No forms yet: the form field can't be picked, and says why.
        self.assertContains(page, "Add a form</a> first.")
        edit = self.client.get(reverse("club_site_page_edit", kwargs={"slug": self.club.slug, "pk": self.home.pk}))
        self.assertContains(edit, 'form="delete-page"')
        history = self.client.get(
            reverse("club_site_page_history", kwargs={"slug": self.club.slug, "pk": self.home.pk})
        )
        self.assertNotContains(history, "data-confirm-title")  # Only one version: nothing to restore.
        club_sites.save_page(self.site, self.admin, page=self.home, title="Again", path="", body="")
        history = self.client.get(
            reverse("club_site_page_history", kwargs={"slug": self.club.slug, "pk": self.home.pk})
        )
        self.assertContains(history, "Restore this version?")

    def test_the_website_is_under_setup(self):
        self.client.force_login(self.admin)
        setup = self.client.get(reverse("club_setup", kwargs={"slug": self.club.slug}))
        self.assertContains(setup, reverse("club_site", kwargs={"slug": self.club.slug}))
        self.assertNotContains(setup, '<i class="bi bi-window me-1"></i> Website')

    def test_signing_in_happens_quietly_for_someone_signed_in_on_the_main_site(self):
        club_client, main_client = Client(), Client()
        page = self.get("/", client=club_client)
        self.assertContains(page, "data-silent-sign-in")
        start = self.get("/a/login/?next=/&silent=1", client=club_client)
        location = urlsplit(start["Location"])
        self.assertIn("silent=1", location.query)
        # Nobody signed in there: straight back, still signed out, never sent to a sign-in page.
        back = main_client.get(f"{location.path}?{location.query}")
        back_to = urlsplit(back["Location"])
        self.assertEqual((back_to.netloc, back_to.path), (self.host, "/sso/callback/"))
        self.assertIn("signed_in=0", back_to.query)
        landing = self.get(f"{back_to.path}?{back_to.query}", client=club_client)
        self.assertRedirects(landing, "/", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", club_client.session)
        # Without silent, someone not signed in is asked to sign in, as before.
        start = self.get("/a/login/?next=/&go=1", client=club_client)
        location = urlsplit(start["Location"])
        loud = main_client.get(f"{location.path}?{location.query}")
        self.assertIn(reverse("account_login"), loud["Location"])
        # signed_in=0 never signs anyone in, even with a code beside it.
        self.assertNotIn("_auth_user_id", club_client.session)
        # Someone signed in there is signed in here.
        main_client.force_login(self.member)
        start = self.get("/a/login/?next=/&silent=1", client=club_client)
        location = urlsplit(start["Location"])
        back_to = urlsplit(main_client.get(f"{location.path}?{location.query}")["Location"])
        self.get(f"{back_to.path}?{back_to.query}", client=club_client)
        self.assertEqual(str(club_client.session["_auth_user_id"]), str(self.member.pk))

    def test_signing_out_just_signs_out_and_stays_signed_out(self):
        club_client = Client()
        club_client.force_login(self.member)
        # A link to it signs nobody out: only the menu's button, which posts.
        self.assertEqual(self.get("/a/logout/", client=club_client).status_code, 302)
        self.assertIn("_auth_user_id", club_client.session)
        response = club_client.post("/a/logout/", HTTP_HOST=self.host)
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", club_client.session)
        # The quiet check doesn't sign them straight back in.
        self.assertNotContains(self.get("/", client=club_client), "data-silent-sign-in")
        self.assertContains(self.get("/", client=club_client), "Sign in")

    def test_the_menu_has_membership_and_sign_out_and_folds_on_a_phone(self):
        club_client = Client()
        club_client.force_login(self.member)
        page = self.get("/", client=club_client)
        self.assertContains(page, ">Membership<")
        self.assertContains(page, 'class="site-sign-out"')
        self.assertNotContains(page, ">Account<")
        self.assertContains(page, "data-menu-open")
        self.assertNotContains(page, "data-silent-sign-in")


class SectionSkillTests(SkillTests):
    def test_posts_board_and_menu_links_through_skills(self):
        from auctions.models import SiteMenuLink, SiteOfficer, SitePost

        self.assertNotIn("error", self.run_skill("save_site_post", {"title": "Meeting recap", "date": "2026-11-02"}))
        self.run_skill("save_site_post", {"post": "recap", "body_html": "<p>Great talk</p>"})
        self.assertEqual(SitePost.objects.get(site=self.site).body, "<p>Great talk</p>")
        self.run_skill("save_site_officer", {"name": "Pat", "role": "President", "email": "pat@example.com"})
        self.run_skill("save_site_officer", {"officer": "Pat", "show_email": True})
        self.assertTrue(SiteOfficer.objects.get(site=self.site).show_email)
        self.assertIn("error", self.run_skill("save_site_menu_link", {"label": "X", "link": "javascript:x()"}))
        self.run_skill("save_site_menu_link", {"label": "Auctions", "link": "/a/auctions/"})
        self.assertEqual(SiteMenuLink.objects.get(site=self.site).url, "/a/auctions/")
        self.run_skill("save_site_page", {"title": "Board", "path": "board", "shows": "board"})
        self.assertEqual(SitePage.objects.get(site=self.site, path="board").kind, "board")
        for name, params in (
            ("remove_site_post", {"post": "Meeting recap"}),
            ("remove_site_officer", {"officer": "Pat"}),
            ("remove_site_menu_link", {"menu_link": "Auctions"}),
        ):
            self.assertNotIn("error", self.run_skill(name, params))
        self.assertFalse(SitePost.objects.filter(site=self.site).exists())
        self.assertFalse(SiteOfficer.objects.filter(site=self.site).exists())

    def test_a_sponsor_through_the_donation_desk(self):
        from auctions.models import DonationVendor

        self.club.enable_donation_tracking = True
        self.club.save()
        vendor = DonationVendor.objects.create(club=self.club, name="Fish Store", last_donated_on="2026-10-01")
        result = self.run_skill(
            "update_donation_vendor", {"vendor": "Fish Store", "website": "fishstore.example", "show_on_site": False}
        )
        self.assertNotIn("error", result, result)
        vendor.refresh_from_db()
        self.assertEqual(vendor.website, "https://fishstore.example")
        self.assertFalse(vendor.show_on_site)
        self.assertEqual(str(vendor.last_donated_on), "2026-10-01")
        # A change that names none of them leaves them alone.
        self.run_skill("update_donation_vendor", {"vendor": "Fish Store", "context": "Sells plants"})
        vendor.refresh_from_db()
        self.assertFalse(vendor.show_on_site)
        self.assertEqual(vendor.website, "https://fishstore.example")


class SectionReviewTests(SkillTests):
    def test_a_post_keeps_its_address_and_an_old_one_follows_it(self):
        import datetime

        post = club_sites.save_post(self.site, title="Fall swap", body="", published_on=datetime.date(2024, 9, 3))
        club_sites.save_post(self.site, post=post, title="Fall swap!!", body="", published_on=post.published_on)
        self.assertEqual(club_sites.post_url(post), "/2024/09/03/fall-swap/")
        club_sites.save_post(self.site, post=post, title="Fall swap", body="", published_on=datetime.date(2024, 9, 4))
        self.assertRedirects(
            self.get("/2024/09/03/fall-swap/"), "/2024/09/04/fall-swap/", fetch_redirect_response=False
        )

    def test_two_posts_with_one_title_can_each_be_picked(self):
        import datetime

        from auctions.models import SitePost

        for day in (1, 2):
            club_sites.save_post(self.site, title="Recap", body="", published_on=datetime.date(2026, 10, day))
        asked = self.run_skill("remove_site_post", {"post": "Recap"})
        choice = asked["options"][0]["value"]
        self.assertNotIn("error", self.run_skill("remove_site_post", {"post": choice}))
        self.assertEqual(SitePost.objects.filter(site=self.site).count(), 1)

    def test_dated_page_addresses_and_backslash_links_are_refused(self):
        self.assertTrue(club_sites.normalize_path("2024/09/03/x")[1])
        self.assertEqual(club_sites.safe_link("/\\\\evil.example"), "")

    def test_an_old_received_vendor_is_not_put_on_the_website_by_an_unrelated_save(self):
        from auctions.models import DonationVendor

        vendor = DonationVendor.objects.create(club=self.club, name="Old Store")
        DonationVendor.objects.filter(pk=vendor.pk).update(status=DonationVendor.STATUS_RECEIVED, last_donated_on=None)
        vendor = DonationVendor.objects.get(pk=vendor.pk)
        vendor.context = "notes"
        vendor.save(update_fields=["context"])
        vendor.refresh_from_db()
        self.assertIsNone(vendor.last_donated_on)


class WebsiteFormTests(ClubSiteCase):
    """Forms on a club's website (``auctions/site_forms.py``)."""

    def setUp(self):
        super().setUp()
        from auctions.models import SiteForm, SiteFormField

        self.club.contact_email = "board@example.com"
        self.club.save()
        self.form = SiteForm.objects.create(site=self.site, title="Contact us", notify="board@example.com")
        self.question = SiteFormField.objects.create(form=self.form, label="Message", kind="long", required=True)
        self.page = club_sites.save_page(
            self.site, self.admin, title="Contact", path="contact", body="", form=self.form
        )
        # The send limit counts by address in a cache every run shares, and test databases reuse ids.
        number = uuid.uuid4().int
        self.address = f"10.{number % 250}.{number // 250 % 250}.{number // 62500 % 250}"

    def send(self, data=None, client=None, path="/contact/"):
        payload = {"name": "Sam", "email": "sam@example.com", f"q{self.question.pk}": "Hello there"}
        payload.update(data or {})
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.client).post(path, payload, HTTP_HOST=self.host, REMOTE_ADDR=self.address)

    def answers(self):
        from auctions.models import SiteFormSubmission

        return SiteFormSubmission.objects.filter(form=self.form)

    def test_a_visitor_sends_the_contact_form_and_the_club_hears(self):
        from post_office.models import Email

        page = self.get("/contact/")
        self.assertContains(page, "Contact us")
        self.assertContains(page, 'name="name"')
        response = self.send()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/contact/?sent={self.form.pk}")
        answer = self.answers().get()
        self.assertEqual(answer.answers, [{"label": "Message", "value": "Hello there"}])
        email = Email.objects.filter(to=["board@example.com"]).latest("pk")
        self.assertIn("Hello there", email.message)
        self.assertEqual(email.headers["Reply-To"], "sam@example.com")
        self.assertFalse(Email.objects.filter(to=["sam@example.com"]).exists())
        self.assertContains(self.get(f"/contact/?sent={self.form.pk}"), "Thanks")

    def test_bots_missing_answers_and_closed_forms(self):
        self.send({"website_address": "http://spam.example"})
        self.assertFalse(self.answers().exists())
        response = self.send({f"q{self.question.pk}": ""})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self.answers().exists())
        self.form.is_open = False
        self.form.save()
        self.assertContains(self.get("/contact/"), "This form is closed.")
        self.assertEqual(self.send().status_code, 200)
        self.assertFalse(self.answers().exists())

    def test_a_page_without_a_form_takes_no_posts(self):
        response = self.client.post("/", {"name": "x"}, HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 405)

    def test_too_many_sends_from_one_address(self):
        with mock.patch.object(site_forms_module(), "SENDS_PER_HOUR", 1):
            self.send()
            response = self.send({"email": "other@example.com"})
        self.assertContains(response, "Try again in an hour")
        self.assertEqual(self.answers().count(), 1)

    def test_event_sign_up_fills_up(self):
        self.form.kind = "event"
        self.form.capacity = 1
        self.form.save()
        self.send()
        self.assertEqual(self.send({"email": "late@example.com"}).status_code, 200)
        self.assertEqual(self.answers().count(), 1)
        self.assertContains(self.get("/contact/"), "It&#x27;s full.")

    def test_a_paid_event_sign_up_opens_an_invoice_that_isnt_dues(self):
        from auctions.models import ClubMember
        from auctions.views.club_pages import _get_or_create_membership_invoice

        self.form.kind = "event"
        self.form.price = 15
        self.form.save()
        self.client.force_login(self.member)
        with mock.patch("auctions.site_forms.takes_payment", return_value=True):
            response = self.send()
        invoice = self.answers().get().invoice
        self.assertEqual(response["Location"], f"/a/invoices/{invoice.no_login_link}/")
        self.assertEqual(invoice.status, "UNPAID")
        self.assertFalse(invoice.is_club_dues)
        self.assertEqual(invoice.net, -15)
        self.assertEqual(invoice.club_payment_description, f"{self.club.name}: Contact us")
        member = ClubMember.objects.get(club=self.club, user=self.member)
        self.assertNotEqual(_get_or_create_membership_invoice(self.club, member).pk, invoice.pk)
        page = self.client.get(response["Location"], HTTP_HOST=self.host)
        self.assertContains(page, "Contact us")
        self.assertNotContains(page, "Annual membership fee")

    def test_without_online_payment_a_price_is_paid_there(self):
        self.form.kind = "event"
        self.form.price = 15
        self.form.save()
        response = self.send()
        self.assertEqual(response["Location"], f"/contact/?sent={self.form.pk}")
        self.assertIsNone(self.answers().get().invoice)

    def test_joining_needs_a_signed_in_person_and_an_open_club(self):
        from auctions.models import ClubMember

        self.form.kind = "join"
        self.form.save()
        self.assertContains(self.get("/contact/"), "isn&#x27;t taking new members")
        self.client.force_login(self.outsider)
        self.assertContains(self.send(), "isn&#x27;t taking new members")
        self.client.logout()
        self.club.allow_joining = True
        self.club.save()
        # Signed out: the form itself, with a way in for an account, and joining waits on the emailed link.
        page = self.get("/contact/")
        self.assertContains(page, 'name="email"')
        self.assertContains(page, "Have an account?")
        self.assertEqual(self.send().status_code, 302)
        self.assertIsNone(self.answers().get().member)
        self.answers().delete()
        self.client.force_login(self.outsider)
        response = self.send()
        self.assertEqual(response.status_code, 302)
        member = ClubMember.objects.get(club=self.club, user=self.outsider)
        self.assertEqual(member.source, "website")
        self.assertEqual(self.answers().get().member, member)

    def test_a_mailing_list_sign_up_confirms_before_it_joins_the_list(self):
        import re

        from post_office.models import Email

        from auctions import site_forms

        self.form.kind = "mailing"
        self.form.save()
        self.send()
        self.send({"email": "SAM@example.com"})
        self.assertEqual(self.answers().count(), 1)
        # One email to the typed address, with nothing in it the visitor wrote.
        email = Email.objects.filter(to=["sam@example.com"]).latest("pk")
        self.assertNotIn("Hello there", email.message)
        self.assertNotIn("Sam", email.message.replace(self.club.name, ""))
        path = urlsplit(re.search(r"https?://\S+", email.message).group(0)).path
        self.assertTrue(path.startswith("/sso/confirm/"))
        # Opening the link confirms nothing: a mail scanner opens links too.
        self.assertContains(self.get(path), "Confirm")
        self.assertIsNone(self.answers().get().confirmed_on)
        with (
            mock.patch("auctions.tasks.add_site_signup_to_list.delay") as queued,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.assertContains(self.client.post(path, HTTP_HOST=self.host), "on the list")
        answer = self.answers().get()
        self.assertIsNotNone(answer.confirmed_on)
        queued.assert_called_once_with(answer.pk)
        # Only on its own site, and only a link this site signed.
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        self.assertEqual(self.client.post(path, HTTP_HOST=f"{other.subdomain}.{DOMAIN}").status_code, 404)
        self.assertContains(self.client.post("/sso/confirm/nonsense/", HTTP_HOST=self.host), "expired")
        self.assertEqual(site_forms.confirm(site_forms.confirm_token(answer)[:-2] + "xx"), None)

    def test_a_sign_up_can_ask_again_but_a_flood_stops(self):
        from post_office.models import Email

        from auctions import site_forms

        self.form.kind = "mailing"
        self.form.save()
        self.send()
        self.send()
        self.send()
        self.assertEqual(Email.objects.filter(to=["sam@example.com"]).count(), 2)
        cache.set(site_forms._confirms_key(self.site), site_forms.CONFIRMS_PER_DAY, 600)
        self.addCleanup(cache.delete, site_forms._confirms_key(self.site))
        self.assertContains(self.send({"email": "pat@example.com"}), "paused")
        self.assertFalse(self.answers().filter(email="pat@example.com").exists())

    def test_a_confirmed_sign_up_joins_mailchimp_or_brevo(self):
        from auctions import site_forms
        from auctions.models import SiteFormSubmission

        self.form.kind = "mailing"
        self.form.save()
        answer = SiteFormSubmission.objects.create(form=self.form, name="Sam Lee", email="sam@example.com")
        self.assertEqual(site_forms.add_to_list(answer), "")
        answer.confirmed_on = timezone.now()
        self.assertEqual(site_forms.add_to_list(answer), "")
        self.club.mailchimp_access_token = "token"
        self.club.mailchimp_server_prefix = "us1"
        self.club.mailchimp_audience_id = "list1"
        self.club.save()
        client = mock.MagicMock()
        with mock.patch("auctions.mailchimp.get_client", return_value=client):
            self.assertEqual(site_forms.add_to_list(answer), "mailchimp")
        body = client.lists.set_list_member.call_args.args[2]
        self.assertEqual(body["status_if_new"], "subscribed")
        # Someone already there keeps the name the club has for them.
        self.assertNotIn("merge_fields", body)
        # Someone on the list already keeps their status there: no "status" to overwrite an unsubscribe.
        self.assertNotIn("status", body)
        self.club.mailchimp_access_token = ""
        self.club.brevo_api_key = "key"
        self.club.brevo_list_id = "7"
        self.club.save()
        client = mock.MagicMock()
        with mock.patch("auctions.brevo.get_client", return_value=client):
            self.assertEqual(site_forms.add_to_list(answer), "brevo")
        self.assertEqual(client.request.call_args.kwargs["json_body"]["listIds"], [7])
        self.assertFalse(client.request.call_args.kwargs["json_body"]["updateEnabled"])
        # A member who asked not to be written to stays off the list.
        ClubMember.objects.create(club=self.club, email="sam@example.com", contact_status="do_not_contact")
        with mock.patch("auctions.brevo.get_client", return_value=client):
            self.assertEqual(site_forms.add_to_list(answer), "")

    def test_answers_page_and_spreadsheet(self):
        self.send({f"q{self.question.pk}": "=HYPERLINK(1)"})
        url = reverse("club_site_form_answers", kwargs={"slug": self.club.slug, "pk": self.form.pk})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        self.assertContains(self.client.get(url), "Sam")
        sheet = self.client.get(url + "?download=1").content.decode()
        self.assertIn("'=HYPERLINK(1)", sheet)
        answer = self.answers().get()
        self.client.post(url, {"action": "delete", "answer": answer.pk})
        self.assertFalse(self.answers().exists())

    def test_the_editor_builds_a_form_with_questions(self):
        from auctions.models import SiteForm

        self.client.force_login(self.admin)
        url = reverse("club_site_form_add", kwargs={"slug": self.club.slug})
        self.assertEqual(self.client.get(url).status_code, 200)
        base = {
            "title": "Swap sign-up",
            "sign_up": "on",
            "is_open": "on",
            "fields-TOTAL_FORMS": "1",
            "fields-INITIAL_FORMS": "0",
            "fields-MIN_NUM_FORMS": "0",
            "fields-MAX_NUM_FORMS": "1000",
            "fields-0-label": "Table size",
            "fields-0-kind": "choice",
            "fields-0-order": "0",
        }
        response = self.client.post(url, base)
        self.assertContains(response, "Add the options")
        response = self.client.post(url, {**base, "fields-0-choices": "Half\nFull", "notify": "nope"})
        self.assertContains(response, "isn&#x27;t an email address")
        # No PayPal or Square: a price is paid at the event, not refused.
        response = self.client.post(url, {**base, "fields-0-choices": "Half\nFull", "price": "10"})
        self.assertEqual(response.status_code, 302)
        made = SiteForm.objects.get(site=self.site, title="Swap sign-up")
        self.assertEqual(made.kind, SiteForm.KIND_EVENT)
        self.assertEqual(made.price, 10)
        self.assertEqual([field.label for field in made.fields.all()], ["Table size"])
        self.assertContains(
            self.client.get(reverse("club_site_forms", kwargs={"slug": self.club.slug})), "Swap sign-up"
        )
        # Unticked, it's an ordinary form again and keeps no price or places.
        edit = reverse("club_site_form_edit", kwargs={"slug": self.club.slug, "pk": made.pk})
        question = made.fields.get()
        self.client.post(
            edit,
            {
                **base,
                "sign_up": "",
                "kind": "general",
                "capacity": "5",
                "fields-INITIAL_FORMS": "1",
                "fields-0-id": question.pk,
                "fields-0-choices": "Half\nFull",
            },
        )
        made.refresh_from_db()
        self.assertEqual((made.kind, made.capacity), (SiteForm.KIND_GENERAL, None))

    def test_answers_go_only_to_the_clubs_own_addresses(self):
        from auctions import site_forms

        self.form.notify = "stranger@example.com, m@example.com"
        self.form.save()
        self.assertEqual(site_forms.notify_addresses(self.form), ["m@example.com"])
        self.form.notify = "stranger@example.com"
        self.form.save()
        fallback = self.club.contact_routing_email or self.club.contact_email
        self.assertEqual(site_forms.notify_addresses(self.form), [fallback])
        self.client.force_login(self.admin)
        url = reverse("club_site_form_edit", kwargs={"slug": self.club.slug, "pk": self.form.pk})
        response = self.client.post(
            url,
            {
                "title": "Contact us",
                "kind": "contact",
                "notify": "stranger@example.com",
                "fields-TOTAL_FORMS": "0",
                "fields-INITIAL_FORMS": "0",
            },
        )
        self.assertContains(response, "isn&#x27;t a member&#x27;s address")

    def test_unpaid_places_free_up_and_one_address_signs_up_once(self):
        from datetime import timedelta

        from auctions import site_forms

        self.form.kind = "event"
        self.form.capacity = 2
        self.form.price = 5
        self.form.save()
        with mock.patch("auctions.site_forms.takes_payment", return_value=True):
            self.send()
            self.assertContains(self.send({"email": "SAM@example.com"}), "already signed up")
            self.send({"email": "pat@example.com"})
            self.assertEqual(site_forms.spaces_left(self.form), 0)
            self.answers().update(created_on=timezone.now() - timedelta(minutes=site_forms.HOLD_MINUTES + 1))
            self.assertEqual(site_forms.spaces_left(self.form), 2)
            # Counted as places are: the abandoned unpaid ones aren't people signed up.
            self.assertEqual(site_forms.people_signed_up(self.form), 0)
            self.assertEqual(self.send({"email": "next@example.com"}).status_code, 302)
        self.assertEqual(self.answers().count(), 3)
        self.assertEqual(site_forms.people_signed_up(self.form), 1)

    def test_a_family_signs_up_together_under_one_email(self):
        from post_office.models import Email

        from auctions import site_forms

        self.form.kind = "event"
        self.form.capacity = 5
        self.form.save()
        page = self.get("/contact/")
        self.assertContains(page, "How many people")
        self.assertContains(page, f'max="{site_forms.MAX_PEOPLE}"')
        self.assertContains(self.send({"people": "6"}), "Only 5 places left.")
        self.assertContains(self.send({"people": str(site_forms.MAX_PEOPLE + 1)}), "less than or equal to")
        self.assertEqual(self.send({"people": "4"}).status_code, 302)
        self.assertEqual(self.answers().get().people, 4)
        self.assertEqual(site_forms.spaces_left(self.form), 1)
        self.assertIn("People: 4", Email.objects.filter(to=["board@example.com"]).latest("pk").message)
        # A second sign-up under the same email is still refused, pointing at the count.
        self.assertContains(self.send({"people": "1"}), "To change how many people are coming, ask the club.")
        self.assertContains(self.send({"email": "pat@example.com", "people": "2"}), "Only 1 place left.")
        # Left out, it's one person.
        self.assertEqual(self.send({"email": "pat@example.com", "people": ""}).status_code, 302)
        self.assertEqual(site_forms.spaces_left(self.form), 0)

        self.client.force_login(self.admin)
        url = reverse("club_site_form_answers", kwargs={"slug": self.club.slug, "pk": self.form.pk})
        listing = self.client.get(url)
        self.assertContains(listing, "2 answers for 5 people")
        self.assertContains(listing, "4 people")
        csv_rows = self.client.get(url, {"download": 1}).content.decode().splitlines()
        self.assertEqual(csv_rows[0].split(",")[:4], ["Sent", "Name", "Email", "People"])
        self.assertIn(",4,", csv_rows[2] if "sam@" in csv_rows[2] else csv_rows[1])

    def test_a_paid_family_sign_up_pays_for_everyone(self):
        self.form.kind = "event"
        self.form.price = 15
        self.form.save()
        with mock.patch("auctions.site_forms.takes_payment", return_value=True):
            self.send({"people": "3"})
        self.assertEqual(self.answers().get().invoice.net, -45)

    def test_other_forms_ask_no_count(self):
        self.assertNotContains(self.get("/contact/"), "How many people")
        self.send({"people": "4"})
        self.assertEqual(self.answers().get().people, 1)

    def test_a_paid_sign_up_reaches_the_clubs_books(self):
        from auctions.models import ClubMoney

        self.form.kind = "event"
        self.form.price = 12
        self.form.save()
        with mock.patch("auctions.site_forms.takes_payment", return_value=True):
            self.send()
        invoice = self.answers().get().invoice
        self.assertEqual(invoice.memo, "Sam <sam@example.com>")
        invoice.status = "PAID"
        invoice.save()
        row = ClubMoney.objects.get(invoice=invoice)
        self.assertEqual(row.amount, 12)
        self.assertEqual(row.category, ClubMoney.CATEGORY_REGISTRATION_FEE)
        self.assertIn("Sam <sam@example.com>", row.description)

    def test_two_questions_with_one_name_stay_two_columns(self):
        from auctions.models import SiteFormField

        second = SiteFormField.objects.create(form=self.form, label="Message", kind="text", order=1)
        self.send({f"q{second.pk}": "Second"})
        self.client.force_login(self.admin)
        url = reverse("club_site_form_answers", kwargs={"slug": self.club.slug, "pk": self.form.pk})
        sheet = self.client.get(url + "?download=1").content.decode()
        self.assertIn("Hello there,Second", sheet)

    def test_deleting_an_account_deletes_what_it_sent(self):
        from auctions.account_deletion import _delete_personal_rows

        self.client.force_login(self.member)
        self.send()
        _delete_personal_rows(self.member)
        self.assertFalse(self.answers().exists())

    def test_old_answers_are_forgotten(self):
        from datetime import timedelta

        from auctions import site_forms

        self.send()
        self.answers().update(created_on=timezone.now() - timedelta(days=site_forms.KEEP_DAYS + 1))
        self.send({"email": "new@example.com"})
        self.assertEqual(site_forms.purge_old(), 1)
        self.assertEqual(self.answers().get().email, "new@example.com")


def site_forms_module():
    from auctions import site_forms

    return site_forms


class WebsiteFormSkillTests(SkillTests):
    def test_an_agent_builds_a_form_and_puts_it_on_a_page(self):
        from auctions.models import SiteForm

        result = self.run_skill(
            "save_site_form",
            {
                "title": "Join us",
                "kind": "general",
                "questions": [
                    {"question": "Tanks you keep", "answer": "number"},
                    {"question": "Interests", "answer": "choices", "options": ["Cichlids", "Plants"], "required": True},
                ],
            },
        )
        self.assertNotIn("error", result, result)
        made = SiteForm.objects.get(site=self.site)
        self.assertEqual([field.kind for field in made.fields.all()], ["number", "choices"])
        self.assertIn(
            "error", self.run_skill("save_site_form", {"form": "Join us", "questions": [{"answer": "choice"}]})
        )
        self.assertEqual(made.fields.count(), 2)
        self.run_skill("save_site_form", {"form": "Join us", "open": False})
        made.refresh_from_db()
        self.assertFalse(made.is_open)
        self.assertNotIn(
            "error", self.run_skill("save_site_page", {"title": "Join", "path": "join", "form": "Join us"})
        )
        self.assertEqual(SitePage.objects.get(site=self.site, path="join").form, made)
        self.run_skill("save_site_page", {"page": "Join", "body_html": "<p>Hi</p>"})
        self.assertEqual(SitePage.objects.get(site=self.site, path="join").form, made)
        read = self.run_skill("read_site_form", {"form": "Join us"})
        self.assertEqual(read["on_pages"], ["/join/"])
        self.assertEqual(read["questions"][1]["options"], ["Cichlids", "Plants"])
        self.assertEqual(self.run_skill("read_site_form_answers", {"form": "Join us"})["total"], 0)
        self.assertIn("error", self.run_skill("read_site_form", {"form": "Join us"}, user=self.member))
        self.run_skill("save_site_page", {"page": "Join", "form": "none"})
        self.assertIsNone(SitePage.objects.get(site=self.site, path="join").form)
        self.assertNotIn("error", self.run_skill("remove_site_form", {"form": "Join us"}))
        self.assertFalse(SiteForm.objects.filter(site=self.site).exists())

    def test_an_agent_reads_how_many_people_signed_up(self):
        from auctions.models import SiteForm, SiteFormSubmission

        event = SiteForm.objects.create(site=self.site, title="Picnic", kind=SiteForm.KIND_EVENT, capacity=20)
        SiteFormSubmission.objects.create(form=event, name="A", email="a@example.com", people=3)
        SiteFormSubmission.objects.create(form=event, name="B", email="b@example.com")
        read = self.run_skill("read_site_form_answers", {"form": "Picnic"})
        self.assertEqual(read["people"], 4)
        self.assertEqual(sorted(row["people"] for row in read["answers"]), [1, 3])
        self.assertEqual(self.run_skill("read_site_form", {"form": "Picnic"})["places_left"], 16)


def _png() -> bytes:
    from io import BytesIO

    from PIL import Image

    out = BytesIO()
    Image.new("RGB", (2, 2), "red").save(out, "PNG")
    return out.getvalue()


_WPFORM = (
    '<div class="wpforms-container" id="wpforms-1"><form><div class="wpforms-head-container">'
    '<div class="wpforms-title">Contact Us</div></div>'
    '<div class="wpforms-field wpforms-field-name"><legend class="wpforms-field-label">Name '
    '<span class="wpforms-required-label">*</span></legend></div>'
    '<div class="wpforms-field wpforms-field-email"><label class="wpforms-field-label">Email</label></div>'
    '<div class="wpforms-field wpforms-field-textarea"><label class="wpforms-field-label">Message '
    '<span class="wpforms-required-label">*</span></label><textarea></textarea></div>'
    '<div class="wpforms-field wpforms-field-select"><label class="wpforms-field-label">Topic</label>'
    '<select><option value="">Pick</option><option value="a">Fish</option><option value="b">Plants</option></select></div>'
    '<div class="wpforms-field wpforms-field-payment-single"><label class="wpforms-field-label">Fee</label></div>'
    "</form></div>"
)


class _OldSite:
    """A WordPress site's public answers, for the importer, without the network."""

    def __init__(self, host="old.example"):
        self.host = host
        self.base = f"https://{host}"
        self.fetched = []
        self.pages = [
            {
                "slug": "contact-us",
                "link": f"{self.base}/contact-us/",
                "title": {"rendered": "Contact &amp; more"},
                "content": {"rendered": "<p>Write to us</p>" + _WPFORM},
            },
            {
                "slug": "history",
                "link": f"{self.base}/about/history/",
                "title": {"rendered": "Our history"},
                "content": {
                    "rendered": (
                        f'<p><img src="{self.base}/wp-content/uploads/2020/01/tank.png" srcset="x 2x">'
                        f'<a href="{self.base}/contact-us/">Contact</a> '
                        f'<a href="https://{DOMAIN}/auctions/spring/">Auction</a> '
                        f'<a href="{self.base}/wp-content/uploads/bylaws.pdf">Bylaws</a> '
                        f'<img src="{self.base}/wp-content/uploads/broken.png"><script>x()</script></p>'
                    )
                },
            },
        ]
        self.posts = [
            {
                "slug": "spring-swap",
                "date": "2024-03-05T10:00:00",
                "title": {"rendered": "Spring swap"},
                "content": {"rendered": "<p>See you there</p>"},
            }
        ]
        self.home = (
            '<html><body class="home blog"><nav><ul>'
            f'<li><a href="{self.base}/about/history/">History</a></li>'
            '<li><a href="https://www.facebook.com/club/">Facebook</a></li>'
            '<li><a href="/#meetings">Meetings</a></li></ul></nav>'
            "<main><h2>Welcome to the club</h2><p>Meetings monthly.</p></main></body></html>"
        )

    def __call__(self, url, max_bytes=None):
        from auctions.site_import import ImportProblem

        self.fetched.append(url)
        if "/wp-json/wp/v2/pages" in url:
            return json.dumps(self.pages if "page=1" in url else []).encode(), "application/json", url
        if "/wp-json/wp/v2/posts" in url:
            return json.dumps(self.posts if "page=1" in url else []).encode(), "application/json", url
        if url == self.base + "/":
            return self.home.encode(), "text/html", url
        if url.endswith("tank.png"):
            return _png(), "image/png", url
        if url.endswith("bylaws.pdf"):
            return b"%PDF-1.4 fake", "application/pdf", url
        if url.endswith("broken.png"):
            return b"<html>not a picture</html>", "image/png", url
        msg = f"unexpected {url}"
        raise ImportProblem(msg)


@isolated_cache("site-import")
class SiteImportTests(WritableMediaRoot, ClubSiteCase):
    def test_a_wordpress_site_comes_over_as_it_was(self):
        from auctions import site_import
        from auctions.models import SiteForm, SiteMedia, SiteMenuLink, SitePost

        old = _OldSite()
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["state"], "copying", report)
        self.assertEqual((report["pages"], report["posts"], report["forms"]), (3, 1, 1))

        contact = SitePage.objects.get(site=self.site, path="contact-us")
        self.assertEqual(contact.title, "Contact & more")
        self.assertNotIn("wpforms", contact.body)
        form = contact.form
        self.assertEqual(form.kind, SiteForm.KIND_CONTACT)
        self.assertEqual(form.title, "Contact Us")
        self.assertEqual(
            [(field.label, field.kind, field.required) for field in form.fields.all()],
            [("Message", "long", True), ("Topic", "choice", False)],
        )
        self.assertEqual(form.fields.get(label="Topic").choices, "Fish\nPlants")
        self.assertTrue(any("payment" in problem for problem in report["problems"]))

        history = SitePage.objects.get(site=self.site, path="about/history")
        self.assertNotIn("old.example", history.body)
        self.assertNotIn("script", history.body)
        self.assertNotIn("srcset", history.body)
        self.assertIn('href="/contact-us/"', history.body)
        self.assertIn('href="/a/auctions/spring/"', history.body)
        self.assertIn("/media/club_sites/", history.body)
        self.assertTrue(history.show_in_menu)
        self.assertFalse(contact.show_in_menu)
        self.assertEqual(
            set(SiteMenuLink.objects.filter(site=self.site).values_list("label", "url")),
            {("Facebook", "https://www.facebook.com/club/"), ("Meetings", "/#meetings")},
        )
        home = SitePage.objects.get(site=self.site, path="")
        self.assertIn("Welcome to the club", home.body)
        post = SitePost.objects.get(site=self.site)
        self.assertEqual(club_sites.post_url(post), "/2024/03/05/spring-swap/")

        self.assertEqual(site_import.copy_media(self.site, fetch=old), 0)
        media = SiteMedia.objects.filter(site=self.site)
        self.assertEqual(media.filter(copied=True).count(), 2)
        self.assertEqual(media.filter(failed=True).count(), 1)
        picture = media.get(source_url__endswith="tank.png")
        self.assertIn(default_storage.url(picture.name), history.body)
        self.assertTrue(default_storage.exists(picture.name))

        # Again, after the club made changes: pages update in place keeping what the club decided, posts
        # and the club's own forms are left alone, and a file that failed is tried again.
        SitePage.objects.filter(pk=history.pk).update(published=False)
        SitePost.objects.filter(pk=post.pk).update(body="<p>Edited here</p>")
        own = SiteForm.objects.create(site=self.site, title="Contact Us")
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(SitePage.objects.filter(site=self.site).count(), 3)
        self.assertFalse(SitePage.objects.get(pk=history.pk).published)
        self.assertEqual(SitePost.objects.get(site=self.site).body, "<p>Edited here</p>")
        self.assertEqual(report["posts_kept"], 1)
        self.assertEqual(SiteForm.objects.filter(site=self.site).count(), 2)
        self.assertFalse(own.fields.exists())
        self.assertEqual(SiteMedia.objects.filter(site=self.site).count(), 3)
        self.assertEqual(report["files"], 1)

    def test_a_static_front_page_becomes_the_home_page(self):
        from auctions import site_import

        old = _OldSite()
        old.pages.append(
            {
                "slug": "home",
                "link": f"{old.base}/",
                "title": {"rendered": "Home"},
                "content": {"rendered": "<p>Front</p>"},
            }
        )
        old.home = old.home.replace('class="home blog"', 'class="home page-id-9"')
        site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(SitePage.objects.get(site=self.site, path="").body, "<p>Front</p>")

    def test_one_copy_chain_at_a_time_and_a_dead_one_restarts(self):
        from auctions import site_import

        old = _OldSite()
        site_import.run(self.site, old.base, self.admin, fetch=old)
        with mock.patch("auctions.tasks.copy_club_site_media.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                token = site_import.start_copying(self.site)
                self.assertIsNone(site_import.start_copying(self.site))
            self.assertEqual(queued.call_count, 1)
            self.assertEqual(
                site_import.start(self.site, "old.example", self.admin),
                "Still copying files from the last import. Try again once it's done.",
            )
            self.assertFalse(site_import.copy_batch(self.site, "someone-else", fetch=old))
            self.assertFalse(site_import.copy_batch(self.site, token, fetch=old))
            self.assertEqual(site_import.last_report(self.site)["state"], "done")
            # A report still copying with nobody copying: reading the import page starts a chain.
            site_import.save_report(self.site, {"state": "copying", "source": old.base})
            self.client.force_login(self.admin)
            with self.captureOnCommitCallbacks(execute=True):
                self.client.get(reverse("club_site_import", kwargs={"slug": self.club.slug}))
            self.assertEqual(queued.call_count, 2)
        cache.delete(site_import._copying_key(self.site))

    def test_only_public_addresses_are_fetched(self):
        from auctions import site_import

        for url in ("http://127.0.0.1/x", "http://localhost/x", "ftp://example.org/", "http://10.1.2.3/"):
            with self.subTest(url=url), self.assertRaises(site_import.ImportProblem):
                site_import.fetch(url)
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.168.1.5", 0))]):
            with self.assertRaises(site_import.ImportProblem):
                site_import.fetch("https://sneaky.example/")
        for address in ("64:ff9b::a00:1", "::ffff:10.0.0.1", "::10.0.0.1", "fe80::1", "169.254.169.254", "100.64.0.1"):
            with self.subTest(address=address):
                self.assertFalse(site_import._is_public(address))
        self.assertTrue(site_import._is_public("8.8.8.8"))
        self.assertTrue(site_import._is_public("2606:4700::1111"))
        self.assertEqual(site_import.wordpress_base("Old.Example/about"), ("https://old.example", ""))
        self.assertTrue(site_import.wordpress_base("https://user:pw@old.example")[1])

    def test_media_only_from_the_old_sites_uploads(self):
        from auctions import site_import

        old = _OldSite()
        old.pages = [
            {
                "slug": "x",
                "link": f"{old.base}/x/",
                "title": {"rendered": "X"},
                "content": {
                    "rendered": (
                        '<img src="https://elsewhere.example/wp-content/uploads/a.png">'
                        f'<img src="{old.base}/wp-content/uploads/evil.svg">'
                    )
                },
            }
        ]
        site_import.run(self.site, old.base, self.admin, fetch=old)
        # An upload on another address is still a WordPress upload; an SVG never is.
        self.assertEqual(
            list(self.site.media.values_list("source_url", flat=True)),
            ["https://elsewhere.example/wp-content/uploads/a.png"],
        )

    def test_the_editor_starts_an_import_and_shows_how_it_went(self):
        from auctions import site_import

        url = reverse("club_site_import", kwargs={"slug": self.club.slug})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.force_login(self.admin)
        # Before any import there is no report.
        cache.delete(site_import._report_key(self.site))
        self.assertEqual(self.client.get(url).status_code, 200)
        self.assertContains(self.client.get(url + "?from=old.example"), 'value="old.example"')
        with mock.patch("auctions.tasks.import_club_site.delay") as queued:
            with self.captureOnCommitCallbacks(execute=True):
                self.client.post(url, {"source": "old.example"})
            self.assertEqual(queued.call_args.args[1], "https://old.example")
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, {"source": "old.example"}, follow=True)
            self.assertContains(response, "already running")
            self.assertEqual(queued.call_count, 1)
        cache.delete(site_import._lock_key(self.site))
        site_import.save_report(
            self.site,
            {
                "state": "done",
                "source": "https://old.example",
                "pages": 2,
                "posts": 1,
                "forms": 0,
                "menu": 0,
                "files": 0,
                "problems": ["One thing"],
            },
        )
        response = self.client.get(url)
        self.assertContains(response, "2 pages")
        self.assertContains(response, "One thing")
        self.assertContains(response, 'value="https://old.example"')

    def test_through_a_skill(self):
        from auctions import site_import

        request = RequestFactory().post("/")
        request.user = self.admin
        request.palette_page = {}
        with mock.patch("auctions.tasks.import_club_site.delay"):
            result = palette_actions.run_action(
                request, "import_club_site", {"club": self.club.name, "source": "old.example"}
            )
        self.assertNotIn("error", result, result)
        self.assertEqual(site_import.last_report(self.site)["state"], "running")
        cache.delete(site_import._lock_key(self.site))


class _BuiltSite:
    """A site made with a site builder, for the importer, without the network: ``pages`` by address, and
    ``redirects`` from one address to another."""

    def __init__(self, host, pages, redirects=None):
        self.base = f"https://{host}"
        self.pages = {self.base + path: body for path, body in pages.items()}
        self.redirects = {self.base + old: self.base + new for old, new in (redirects or {}).items()}
        self.fetched = []

    def __call__(self, url, max_bytes=None, html_only=False):
        from auctions.site_import import ImportProblem, NotAPage

        self.fetched.append(url)
        final = self.redirects.get(url, url)
        if final in self.pages:
            return self.pages[final].encode(), "text/html; charset=utf-8", final
        if urlsplit(url).path.endswith((".png", ".jpg")):
            if html_only:
                msg = f"{url} isn't a page."
                raise NotAPage(msg)
            return _png(), "image/png", url
        msg = f"{url} answered 404."
        raise ImportProblem(msg, status=404)

    def pages_read(self):
        return [url for url in self.fetched if url in self.pages]


def _page(title, body, head=""):
    return f"<html><head><title>{title}</title>{head}</head><body>{body}</body></html>"


_WIX_HOME = _page(
    "Home | Fish Club",
    '<div id="SITE_CONTAINER"><header id="SITE_HEADER"><nav>'
    '<a href="https://wix.example/about">About</a><a href="/events">Events</a>'
    '<a href="https://www.facebook.com/club">Facebook</a><a href="https://elsewhere.example/page">Friends</a>'
    "</nav></header>"
    '<main id="PAGES_CONTAINER"><h1>Welcome fish keepers</h1><p>We meet monthly at the library.</p>'
    '<img src="https://static.wixstatic.com/media/abc~mv2.png/v1/fill/w_640,h_480/abc.png"></main>'
    '<footer id="SITE_FOOTER"><p>Footer words</p></footer><div id="WIX_ADS">Made with a site builder</div>'
    "<script>window.wix = 1</script></div>",
)
_WIX_ABOUT = _page(
    "About | Fish Club",
    '<header id="SITE_HEADER"><nav><a href="/about">About</a></nav></header>'
    '<main id="PAGES_CONTAINER"><h2>About us</h2><p>Founded long ago by people who liked fish.</p>'
    '<a href="https://wix.example/events">Our events</a></main>',
)
#: All a browser-drawn page gives a server: an empty frame and its scripts.
_WIX_EVENTS = _page("Events | Fish Club", '<div id="SITE_CONTAINER"></div><script src="/app.js"></script>')

_GODADDY_HOME = _page(
    "Fish Club",
    '<div id="layout-1"><div data-ux="Header"><nav data-ux="Nav">'
    '<a href="/about-us">About Us</a><a href="/contact">Contact</a></nav></div>'
    '<div data-ux="Section"><h1>Fish Club</h1><p>Aquarium hobbyists sharing fish and plants.</p>'
    '<img src="//img1.wsimg.com/isteam/ip/1234/tank.png/:/rs=w:1200,h:600"></div>'
    '<div data-ux="Section"><p>Monthly auctions with plenty of rare fish.</p></div>'
    '<div data-ux="Footer"><p>Powered by the builder</p></div></div>'
    '<div id="cookie-banner">This website uses cookies.</div>',
)
_GODADDY_ABOUT = _page(
    "About Us",
    '<div data-ux="Header"><nav><a href="/">Home</a></nav></div>'
    '<div data-ux="Section"><p>We have kept fish together for decades.</p></div>',
)
_GODADDY_CONTACT = _page(
    "Contact",
    '<div data-ux="Section"><p>Write to us with any question about fish.</p>'
    '<form><input name="email"><button>Send</button></form></div>',
)

_SQUARESPACE_HOME = _page(
    "Our Club \u2014 Fish",
    '<div class="sqs-announcement-bar-dropzone">Big announcement</div>'
    '<header id="header"><nav><a href="/meetings">Meetings</a><a href="/s/newsletter.pdf">Newsletter</a>'
    '<a href="/cart">Cart</a></nav></header>'
    '<main id="page"><article><header><h1>Welcome</h1></header><div class="sqs-block-content">'
    "<p>Squarespace club page words here.</p>"
    '<img data-image="https://images.squarespace-cdn.com/content/v1/5f/aa/fish.png?format=1500w" src="data:,">'
    '</div></article></main><footer id="footer-sections"><p>Footer words</p></footer>'
    '<div class="sqs-cookie-banner-v2">We use cookies</div>',
    head='<meta property="og:title" content="Home">',
)
_SQUARESPACE_MEETINGS = _page(
    "Meetings \u2014 Our Club", "<main><p>Second Tuesday of every month, seven o'clock.</p></main>"
)


@isolated_cache("site-import-other-builders")
class SiteImportOtherBuildersTests(WritableMediaRoot, ClubSiteCase):
    """Sites that aren't WordPress come over page by page from the HTML their server sends."""

    def test_a_wix_site_and_its_empty_browser_drawn_page(self):
        from auctions import site_import
        from auctions.models import SiteMedia, SiteMenuLink

        old = _BuiltSite("wix.example", {"/": _WIX_HOME, "/about": _WIX_ABOUT, "/events": _WIX_EVENTS})
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["state"], "copying", report)
        self.assertEqual(report["pages"], 2)
        # Links to other hosts are never read; each page is read once.
        self.assertFalse([url for url in old.fetched if "elsewhere" in url or "facebook" in url])
        self.assertEqual(sorted(old.pages_read()), sorted(old.pages))
        self.assertTrue(any("“Events” came out empty" in problem for problem in report["problems"]), report)
        self.assertFalse(SitePage.objects.filter(site=self.site, path="events").exists())

        home = SitePage.objects.get(site=self.site, path="")
        self.assertEqual(home.title, "Welcome")
        self.assertIn("We meet monthly", home.body)
        for chrome in ("Footer words", "Made with", "window.wix", "Friends", "<main"):
            self.assertNotIn(chrome, home.body)
        about = SitePage.objects.get(site=self.site, path="about")
        self.assertEqual(about.title, "About")
        self.assertTrue(about.show_in_menu)
        self.assertIn('href="/events"', about.body)
        self.assertIn(("Facebook", "https://www.facebook.com/club"), SiteMenuLink.objects.values_list("label", "url"))
        # The picture as uploaded, not the resized copy, and copied like a WordPress one.
        picture = SiteMedia.objects.get(site=self.site)
        self.assertEqual(picture.source_url, "https://static.wixstatic.com/media/abc~mv2.png")
        self.assertIn(default_storage.url(picture.name), home.body)
        self.assertEqual(site_import.copy_media(self.site, fetch=old), 0)
        self.assertTrue(SiteMedia.objects.get(pk=picture.pk).copied)

    def test_a_godaddy_site_without_a_main_element(self):
        from auctions import site_import
        from auctions.models import SiteMedia

        old = _BuiltSite(
            "godaddy.example", {"/": _GODADDY_HOME, "/about-us": _GODADDY_ABOUT, "/contact": _GODADDY_CONTACT}
        )
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 3, report)
        home = SitePage.objects.get(site=self.site, path="")
        self.assertIn("Aquarium hobbyists", home.body)
        self.assertIn("plenty of rare fish", home.body)
        for chrome in ("Powered by", "uses cookies", "About Us"):
            self.assertNotIn(chrome, home.body)
        contact = SitePage.objects.get(site=self.site, path="contact")
        self.assertNotIn("<form", contact.body)
        self.assertTrue(any("form on “Contact”" in problem for problem in report["problems"]), report)
        self.assertEqual(
            list(SiteMedia.objects.filter(site=self.site).values_list("source_url", flat=True)),
            ["https://img1.wsimg.com/isteam/ip/1234/tank.png"],
        )

    def test_a_squarespace_site_skips_files_and_the_shop(self):
        from auctions import site_import
        from auctions.models import SiteMedia

        old = _BuiltSite("squarespace.example", {"/": _SQUARESPACE_HOME, "/meetings": _SQUARESPACE_MEETINGS})
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 2, report)
        self.assertFalse([url for url in old.fetched if "cart" in url or url.endswith(".pdf")])
        home = SitePage.objects.get(site=self.site, path="")
        self.assertIn("<h1>Welcome</h1>", home.body)
        for chrome in ("Big announcement", "We use cookies", "Footer words"):
            self.assertNotIn(chrome, home.body)
        self.assertEqual(SitePage.objects.get(site=self.site, path="meetings").title, "Meetings")
        # The newsletter in the menu is copied as a file, never read as a page.
        self.assertEqual(
            list(SiteMedia.objects.filter(site=self.site).order_by("pk").values_list("source_url", flat=True)),
            ["https://images.squarespace-cdn.com/content/v1/5f/aa/fish.png", f"{old.base}/s/newsletter.pdf"],
        )

    def test_at_most_forty_pages_are_read(self):
        from auctions import site_import

        links = "".join(f'<a href="/page-{number}">Page {number}</a>' for number in range(60))
        pages = {"/": _page("Club", f"<nav>{links}</nav><main><p>The home page of the club.</p></main>")}
        for number in range(60):
            pages[f"/page-{number}"] = _page(f"Page {number}", f"<main><p>Words of page number {number}.</p></main>")
        old = _BuiltSite("big.example", pages)
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(len(old.pages_read()), site_import.MAX_HTML_PAGES)
        self.assertEqual(report["pages"], site_import.MAX_HTML_PAGES)
        self.assertIn(
            f"Only the first {site_import.MAX_HTML_PAGES} pages were read; 21 more weren't copied.", report["problems"]
        )

    def test_a_home_page_that_sends_visitors_elsewhere_is_refused(self):
        from auctions import site_import

        def fetch(url, max_bytes=None, html_only=False):
            if "/wp-json/" in url:
                msg = "404"
                raise site_import.ImportProblem(msg, status=404)
            return (
                b"<html><body><main>Our page elsewhere</main></body></html>",
                "text/html",
                "https://social.example/club",
            )

        report = site_import.run(self.site, "https://moved.example", self.admin, fetch=fetch)
        self.assertEqual(report["state"], "failed")
        self.assertIn("social.example", report["error"])


@isolated_cache("site-import-review")
class SiteImportLimitsTests(WritableMediaRoot, ClubSiteCase):
    """What a crawl of a site that isn't WordPress may cost, and what it may take out of a page."""

    def test_dead_links_count_against_the_cap(self):
        from auctions import site_import

        links = "".join(f'<a href="/gone-{number}">Gone {number}</a>' for number in range(500))
        old = _BuiltSite(
            "dead.example", {"/": _page("Club", f"<nav>{links}</nav><main><p>The home page words.</p></main>")}
        )
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        tried = [url for url in old.fetched if "/wp-json/" not in url]
        self.assertEqual(len(tried), site_import.MAX_HTML_FETCHES)
        self.assertEqual(report["pages"], 1, report)
        self.assertTrue(any(problem.startswith("Only the first 80 addresses") for problem in report["problems"]))

    def test_what_was_read_is_saved_when_time_runs_out(self):
        from auctions import site_import

        links = "".join(f'<a href="/page-{number}">Page {number}</a>' for number in range(20))
        pages = {"/": _page("Club", f"<nav>{links}</nav><main><p>The home page of the club.</p></main>")}
        for number in range(20):
            pages[f"/page-{number}"] = _page(f"Page {number}", f"<main><p>Words of page number {number}.</p></main>")
        old = _BuiltSite("slow.example", pages)
        clock = [0.0]

        def slow(url, **kwargs):
            clock[0] += 100
            return old(url, **kwargs)

        with mock.patch("auctions.site_import._now", side_effect=lambda: clock[0]):
            report = site_import.run(self.site, old.base, self.admin, fetch=slow)
        self.assertEqual(report["state"], "done", report)
        self.assertGreater(report["pages"], 1)
        self.assertLess(report["pages"], 21)
        self.assertEqual(SitePage.objects.filter(site=self.site, path__startswith="page-").count(), report["pages"] - 1)
        self.assertTrue(any(problem.startswith("Time ran out") for problem in report["problems"]), report)

    def test_each_page_is_parsed_once_and_files_are_never_read_as_pages(self):
        from bs4 import BeautifulSoup

        from auctions import site_import

        old = _BuiltSite(
            "once.example",
            {
                "/": _page(
                    "Club",
                    '<nav><a href="/about">About</a><a href="/flyer.png">Flyer</a></nav><main><p>The words of the home page of the club.</p></main>',
                ),
                "/about": _page("About", "<main><p>About the club and its fish.</p></main>"),
            },
        )
        with mock.patch("auctions.site_import.BeautifulSoup", wraps=BeautifulSoup) as parse:
            report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 2, report)
        self.assertEqual(len([call for call in parse.call_args_list if isinstance(call.args[0], bytes)]), 2)

    def test_fetch_checks_the_content_type_before_reading(self):
        from auctions import site_import

        class Response:
            status = 200
            headers = {"Content-Type": "application/pdf"}

            def stream(self, size):
                msg = "the body was read"
                raise AssertionError(msg)
                yield b""

            def close(self):
                pass

        with (
            mock.patch("auctions.site_import._public_address", return_value="93.184.216.34"),
            mock.patch("auctions.site_import._through_proxy", return_value=False),
            mock.patch("auctions.site_import._open", return_value=Response()),
        ):
            with self.assertRaises(site_import.NotAPage):
                site_import.fetch("https://files.example/flyer", html_only=True)

    def test_a_cookie_class_or_hidden_wrapper_never_takes_the_page(self):
        from bs4 import BeautifulSoup

        from auctions import site_import

        body = (
            '<div id="wrapper" class="cookie-consent-active"><div id="cookie-notice">We use cookies here</div>'
            '<div class="cookiesaver-box">Saver words stay</div>'
            '<div aria-hidden="true"><main><p>The real words of the page are right here.</p>'
            '<iframe src="https://www.youtube.com/embed/abc"></iframe></main></div></div>'
        )
        old = _BuiltSite("cookies.example", {"/": _page("Club", body)})
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 1, report)
        home = SitePage.objects.get(site=self.site, path="")
        self.assertIn("The real words", home.body)
        self.assertNotIn("We use cookies", home.body)
        # An embed is kept as WordPress's are, for clean_body to judge.
        self.assertIn("youtube.com/embed/abc", home.body)
        # Whole words only: a class merely containing "cookie" isn't a banner.
        wrapper = _page(
            "Club",
            '<div class="cookiesaver-box"><p>Saver words stay on the page.</p></div><div><p>Other words.</p></div>',
        )
        content = site_import._HtmlImporter.content_of(BeautifulSoup(wrapper, "html.parser"))
        self.assertIn("Saver words", content.get_text())

    def test_the_menu_comes_from_the_same_menus_as_the_pages(self):
        from auctions import site_import

        old = _BuiltSite(
            "nav.example",
            {
                "/": _page(
                    "Club",
                    '<div data-ux="Nav"><a href="/about-us">About Us</a><a href="https://www.facebook.com/club">Facebook</a></div>'
                    '<div data-ux="NavigationDrawer"><a href="/about-us">About Us</a></div>'
                    "<main><p>The home page of the club, with words.</p></main>",
                ),
                "/about-us": _page("About Us", "<main><p>We have kept fish together for decades.</p></main>"),
            },
        )
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 2, report)
        self.assertTrue(SitePage.objects.get(site=self.site, path="about-us").show_in_menu)
        self.assertEqual(report["menu"], 2)

    def test_srcset_spares_are_kept_for_copying(self):
        from django.core.cache import cache as the_cache

        from auctions import site_import

        picture = (
            '<img src="https://static.wixstatic.com/media/a.png/v1/fill/w_10/a.png" '
            'srcset="https://static.wixstatic.com/media/b.png 2x">'
        )
        old = _BuiltSite(
            "spares.example", {"/": _page("Club", f"<main><p>Words of the home page.</p>{picture}</main>")}
        )
        site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(
            the_cache.get(site_import._alternates_key(self.site)),
            {"https://static.wixstatic.com/media/a.png": ["https://static.wixstatic.com/media/b.png"]},
        )

    def test_a_free_wix_site_is_read_from_its_own_folder(self):
        from auctions import site_import

        self.assertEqual(
            site_import.wordpress_base("someone.wixsite.com/fishclub/about")[0], "https://someone.wixsite.com/fishclub"
        )
        self.assertEqual(site_import.wordpress_base("club.example/about")[0], "https://club.example")
        old = _BuiltSite(
            "someone.wixsite.com",
            {
                "/fishclub/": _page(
                    "Fish Club",
                    '<nav><a href="/fishclub/about">About</a><a href="/otherclub/page">Theirs</a></nav>'
                    '<main><p>Welcome to the fish club home page.</p><a href="/fishclub/about">Read about us</a></main>',
                ),
                "/fishclub/about": _page("About", "<main><p>About the fish club and its people.</p></main>"),
                "/otherclub/page": _page("Theirs", "<main><p>Somebody else's site entirely.</p></main>"),
            },
        )
        base, _problem = site_import.wordpress_base("someone.wixsite.com/fishclub")
        report = site_import.run(self.site, base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 2, report)
        self.assertNotIn(f"{old.base}/otherclub/page", old.fetched)
        self.assertTrue(SitePage.objects.get(site=self.site, path="about").show_in_menu)
        home = SitePage.objects.get(site=self.site, path="")
        self.assertIn('href="/about"', home.body)
        self.assertFalse(SitePage.objects.filter(site=self.site, path__startswith="fishclub").exists())

    def test_a_redirect_never_reads_a_page_twice(self):
        from auctions import site_import

        old = _BuiltSite(
            "moved.example",
            {
                "/": _page(
                    "Club",
                    '<nav><a href="/about-us">About</a><a href="/about">About too</a></nav><main><p>The words of the home page of the club.</p></main>',
                ),
                "/about": _page("About", "<main><p>About the club and its fish.</p></main>"),
            },
            redirects={"/about-us": "/about"},
        )
        report = site_import.run(self.site, old.base, self.admin, fetch=old)
        self.assertEqual(report["pages"], 2, report)
        self.assertNotIn(f"{old.base}/about", old.fetched)
        self.assertEqual(SitePage.objects.get(site=self.site, path="about").revisions.count(), 1)

    def test_a_wordpress_that_fails_or_refuses_is_never_crawled(self):
        from auctions import site_import

        for status in (None, 403):

            def fetch(url, max_bytes=None, html_only=False, status=status):
                if "/wp-json/" in url:
                    msg = "Couldn't reach wp.example." if status is None else f"{url} answered {status}."
                    raise site_import.ImportProblem(msg, status=status)
                msg = f"crawled {url}"
                raise AssertionError(msg)

            report = site_import.run(self.site, "https://wp.example", self.admin, fetch=fetch)
            self.assertEqual(report["state"], "failed", report)
            self.assertIn("nothing was imported", report["error"])
        self.assertEqual(SitePage.objects.get(site=self.site, path="").body, "<p>Hello fish</p>")


class SiteReviewFixTests(SkillTests):
    """Restoring pages and the nightly purge, as the review of feature requests #121-#123 left them."""

    def setUp(self):
        super().setUp()
        self.pages_url = reverse("club_site_pages", kwargs={"slug": self.club.slug})
        self.client.force_login(self.admin)

    def test_a_bad_version_restores_nothing(self):
        page = club_sites.save_page(self.site, self.admin, title="Swap", path="swap", body="<p>Fish</p>")
        club_sites.delete_page(page)
        result = self.run_skill("restore_site_page", {"page": "Swap", "version": 999999})
        self.assertIn("error", result)
        self.assertIsNotNone(SitePage.all_objects.get(pk=page.pk).deleted_at)

    def test_which_page_is_asked_before_a_deleted_one_is_restored(self):
        for title, path in (("Spring show", "spring-show"), ("Spring sale", "spring-sale"), ("Spring", "spring")):
            club_sites.save_page(self.site, self.admin, title=title, path=path, body="")
        deleted = SitePage.objects.get(site=self.site, path="spring")
        club_sites.delete_page(deleted)
        result = self.run_skill("restore_site_page", {"page": "Spring"})
        self.assertIn("more_info_needed", result)
        self.assertIsNotNone(SitePage.all_objects.get(pk=deleted.pk).deleted_at)

    def test_a_second_board_page_comes_back_as_an_ordinary_page(self):
        board = club_sites.save_page(self.site, self.admin, title="Board", path="board", body="")
        SitePage.objects.filter(pk=board.pk).update(kind=SitePage.KIND_BOARD)
        club_sites.delete_page(SitePage.objects.get(pk=board.pk))
        other = club_sites.save_page(self.site, self.admin, title="Officers", path="officers", body="")
        SitePage.objects.filter(pk=other.pk).update(kind=SitePage.KIND_BOARD)
        response = self.client.post(self.pages_url, {"restore": board.pk}, follow=True)
        self.assertContains(response, "came back as an ordinary page")
        self.assertEqual(SitePage.objects.get(pk=board.pk).kind, SitePage.KIND_PAGE)
        self.assertEqual(SitePage.objects.filter(site=self.site, kind=SitePage.KIND_BOARD).count(), 1)

    def test_a_restore_that_isnt_a_number_is_not_found(self):
        self.assertEqual(self.client.post(self.pages_url, {"restore": "abc"}).status_code, 404)

    def test_one_purge_failing_doesnt_skip_the_other(self):
        from auctions import tasks

        with (
            mock.patch("auctions.site_forms.purge_old", side_effect=RuntimeError("down")),
            mock.patch("auctions.club_sites.purge_deleted_pages") as purge_pages,
            self.assertLogs("auctions.tasks", level="ERROR"),
        ):
            tasks.purge_site_form_answers.apply()
        purge_pages.assert_called_once()

    def test_a_price_is_per_person(self):
        from auctions.club_site_forms import SiteFormForm

        self.assertIn("Per person", str(SiteFormForm(site=self.site).fields["price"].help_text))
        self.assertIn("per person", palette_actions.ACTIONS["save_site_form"].params["price"])


TARGET = "sites.auction.test"
CLOUDFLARE = {"CLOUDFLARE_ZONE_ID": "zone", "CLOUDFLARE_SAAS_API_TOKEN": "token", "CLUB_SITE_CNAME_TARGET": TARGET}


class _Cloudflare:
    """Cloudflare's custom hostnames and public DNS, as ``club_domains`` asks them."""

    def __init__(self):
        self.hostnames = {}
        self.status = "pending"
        self.dns = {
            (TARGET, "A"): [{"type": 1, "data": "104.0.0.1"}, {"type": 1, "data": "172.0.0.1"}],
            (TARGET, "AAAA"): [{"type": 28, "data": "2606:4700::1"}],
        }
        self.deleted = []

    def api(self, method, path="", **kwargs):
        if method == "POST":
            hostname = kwargs["json"]["hostname"]
            self.hostnames[f"cf{len(self.hostnames) + 1}"] = hostname
            return {"id": f"cf{len(self.hostnames)}"}, "", set(), 200
        cloudflare_id = path.strip("/")
        if method == "DELETE":
            self.deleted.append(self.hostnames.pop(cloudflare_id, None))
            return {}, "", set(), 200
        if cloudflare_id not in self.hostnames:
            return None, "Custom hostname not found", {1436}, 404
        return {"status": self.status, "ssl": {"status": self.status}}, "", set(), 200

    def lookup(self, name, record_type):
        return self.dns.get((name, record_type), [])

    def point(self, host, site=None):
        from auctions import club_domains

        self.dns[(host, "A")] = [{"type": 5, "data": TARGET + "."}, *self.dns[(TARGET, "A")]]
        if site:
            token = club_domains.ownership_token(site)
            self.dns[(club_domains.txt_name(host), "TXT")] = [{"type": 16, "data": f'"{token}"'}]


@override_settings(**CLOUDFLARE)
class _DomainCase(ClubSiteCase):
    def setUp(self):
        super().setUp()
        from auctions import club_domains

        self.cloudflare = _Cloudflare()
        for name, fake in (("_api", self.cloudflare.api), ("_lookup", self.cloudflare.lookup)):
            patcher = mock.patch.object(club_domains, name, side_effect=fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.domain = f"www.{_label()}.example"
        self.url = reverse("club_site_domains", kwargs={"slug": self.club.slug})


class DomainTests(_DomainCase):
    def test_a_domain_works_once_dns_and_its_certificate_do(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, {"action": "add", "hostname": f"https://{self.domain.upper()}/"})
        domain = self.site.domains.get()
        self.assertEqual((domain.hostname, domain.cloudflare_id, domain.verified), (self.domain, "cf1", False))
        page = self.client.get(self.url)
        self.assertContains(page, TARGET)
        # The badge says it; the same words aren't said again under it.
        self.assertContains(page, "Not pointed here yet")
        self.assertNotContains(page, "doesn&#x27;t point here yet")
        self.assertContains(page, "Copy setup instructions")
        self.assertEqual(self.client.get("/", HTTP_HOST=self.domain).status_code, 400)

        self.cloudflare.point(self.domain)
        self.client.post(self.url, {"action": "check", "domain": domain.pk})
        domain.refresh_from_db()
        self.assertFalse(domain.verified)
        self.assertIn("TXT record", domain.problem)

        self.cloudflare.point(self.domain, self.site)
        self.client.post(self.url, {"action": "check", "domain": domain.pk})
        domain.refresh_from_db()
        self.assertFalse(domain.verified)
        self.assertIn("certificate", domain.problem)

        self.cloudflare.status = "active"
        self.client.post(self.url, {"action": "check", "domain": domain.pk})
        domain.refresh_from_db()
        self.assertTrue(domain.verified and domain.is_primary)
        scheme = "http" if settings.DEBUG else "https"
        self.assertEqual(club_sites.site_url(self.site), f"{scheme}://{self.domain}/")
        self.assertContains(self.client.get("/", HTTP_HOST=self.domain), "Hello fish")
        # Its subdomain sends visitors over; sign-in finishes where it started.
        self.assertRedirects(
            self.get("/about/?x=1"),
            f"{scheme}://{self.domain}/about/?x=1",
            status_code=301,
            fetch_redirect_response=False,
        )
        self.assertNotIn(self.domain, self.get("/sso/callback/").get("Location", ""))
        self.assertEqual(self.client.post(self.url, {"action": "check", "domain": "abc"}).status_code, 404)
        # Once the domain points elsewhere, the subdomain stops sending visitors there.
        from auctions import club_domains

        self.cloudflare.dns[(self.domain, "A")] = [{"type": 1, "data": "203.0.113.9"}]
        cache.delete(club_domains._points_key(self.domain))
        self.assertEqual(self.get("/about/").status_code, 404)
        self.assertEqual(self.get("/").status_code, 200)

        self.client.post(self.url, {"action": "remove", "domain": domain.pk})
        self.assertFalse(self.site.domains.exists())
        self.assertEqual(self.cloudflare.deleted, [self.domain])
        self.assertEqual(self.get("/").status_code, 200)

    def test_a_flattened_bare_domain_shows_only_our_addresses(self):
        from auctions import club_domains

        bare = self.domain.removeprefix("www.")
        self.cloudflare.dns[(bare, "A")] = list(self.cloudflare.dns[(TARGET, "A")])
        self.assertTrue(club_domains.points_here(bare, fresh=True))
        self.cloudflare.dns[(bare, "A")] = [{"type": 1, "data": "203.0.113.9"}]
        self.assertFalse(club_domains.points_here(bare, fresh=True))
        self.cloudflare.dns[(bare, "A")] = []
        self.assertFalse(club_domains.points_here(bare, fresh=True))
        # One IPv6 address elsewhere sends IPv6 browsers, and their sign-in codes, elsewhere.
        self.cloudflare.dns[(bare, "A")] = list(self.cloudflare.dns[(TARGET, "A")])
        self.cloudflare.dns[(bare, "AAAA")] = [{"type": 28, "data": "2001:db8::9"}]
        self.assertFalse(club_domains.points_here(bare, fresh=True))
        with mock.patch.object(club_domains, "_lookup", return_value=None):
            self.assertIsNone(club_domains.points_here(bare, fresh=True))
            self.assertIsNone(club_domains.points_here(bare))

    def test_the_steps_fit_the_clubs_dns_host(self):
        from auctions import club_domains

        bare = self.domain.removeprefix("www.")
        proof = {"type": "TXT", "name": "_club-site", "value": club_domains.ownership_token(self.site)}
        self.cloudflare.dns[(bare, "NS")] = [{"type": 2, "data": "ns51.domaincontrol.com."}]
        found = club_domains.steps(self.site, bare)
        self.assertEqual((found["provider"], found["records"]), ("GoDaddy", [proof]))
        self.assertIn(f"www.{bare}", found["note"])
        found = club_domains.steps(self.site, self.domain)
        self.assertEqual(
            found["records"],
            [{"type": "CNAME", "name": "www", "value": TARGET}, {**proof, "name": "_club-site.www"}],
        )
        self.assertIn(TARGET, club_domains.steps_text(self.domain, found))
        other = f"{_label()}.example"
        self.cloudflare.dns[(other, "NS")] = [{"type": 2, "data": "ns1.someone.example."}]
        self.assertEqual(club_domains.steps(self.site, other)["records"][0]["type"], "ALIAS")
        third = f"{_label()}.example"
        self.cloudflare.dns[(third, "NS")] = [{"type": 2, "data": "kim.ns.cloudflare.com."}]
        found = club_domains.steps(self.site, f"www.{third}")
        self.assertEqual((found["provider"], found["records"][0]["name"]), ("Cloudflare", "www"))
        self.assertIn("DNS only", found["note"])
        # A link straight to the DNS settings where the address is predictable, and none where it isn't.
        self.assertIn(third, found["dns_url"])
        self.assertTrue(found["dns_url"].startswith("https://dash.cloudflare.com/"))
        self.assertEqual(club_domains.steps(self.site, other)["dns_url"], "")

    def test_a_domain_is_its_owners(self):
        from auctions import club_domains

        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        self.assertNotEqual(club_domains.ownership_token(other), club_domains.ownership_token(self.site))
        # Another club claimed it first but never proved it: the owner takes it over.
        squatted, problem = club_domains.add(other, self.domain)
        self.assertFalse(problem)
        self.cloudflare.point(self.domain, self.site)
        self.cloudflare.status = "active"
        self.assertEqual(club_domains.check(squatted), "failed")
        domain, problem = club_domains.add(self.site, self.domain)
        self.assertFalse(problem)
        self.assertEqual((domain.pk, domain.site_id), (squatted.pk, self.site.pk))
        self.assertEqual(club_domains.check(domain), "ok")
        self.assertTrue(domain.is_primary)
        # Once proved, nobody else can have it.
        self.assertIn("Another club", club_domains.add(other, self.domain)[1])
        self.assertFalse(club_domains.make_primary(club_domains.add(self.site, self.domain.removeprefix("www."))[0]))
        with override_settings(CLOUDFLARE_SAAS_API_TOKEN=""):
            self.assertIn("aren't set up", club_domains.add(self.site, f"{_label()}.example")[1])
        with mock.patch("auctions.club_mail.enabled", return_value=True):
            for n in range(club_domains.MAX_DOMAINS):
                club_domains.add(self.site, f"{_label()}.example", mail_only=True)
            self.assertIn("Remove one", club_domains.add(self.site, f"{_label()}.example", mail_only=True)[1])

    def test_a_club_gets_one_website_domain_and_its_www(self):
        from auctions import club_domains

        base = f"{_label()}.example"
        self.assertFalse(club_domains.add(self.site, base)[1])
        self.assertFalse(club_domains.add(self.site, f"www.{base}")[1])
        self.assertIn("one website domain", club_domains.add(self.site, f"{_label()}.example")[1])
        self.assertIn("one website domain", club_domains.add(self.site, f"www.{_label()}.example")[1])
        self.assertEqual(self.site.domains.count(), 2)

    def test_the_www_variant_may_come_first(self):
        from auctions import club_domains

        base = f"{_label()}.example"
        self.assertFalse(club_domains.add(self.site, f"www.{base}")[1])
        self.assertFalse(club_domains.add(self.site, base)[1])

    def test_email_only_domains_do_not_count_against_the_limit(self):
        from auctions import club_domains

        self.assertFalse(club_domains.add(self.site, f"{_label()}.example")[1])
        with mock.patch("auctions.club_mail.enabled", return_value=True):
            self.assertFalse(club_domains.add(self.site, f"{_label()}.example", mail_only=True)[1])

    def test_an_unconnected_domain_says_it_is_removed_after_a_month_once_a_day_old(self):
        from datetime import timedelta

        from auctions import club_domains

        self.client.force_login(self.admin)
        self.client.post(self.url, {"action": "add", "hostname": self.domain})
        note = f"removed after {club_domains.FORGET_DAYS} days."
        self.assertNotContains(self.client.get(self.url), note)
        self.site.domains.update(created_on=timezone.now() - timedelta(hours=25))
        self.assertContains(self.client.get(self.url), note)

    def test_only_settings_editors_reach_domains(self):
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, {"action": "add", "hostname": self.domain}).status_code, 403)
        self.assertFalse(self.site.domains.exists())

    def test_the_watch_takes_a_moved_domain_off_after_two_failed_checks(self):
        from datetime import timedelta

        from post_office.models import Email

        from auctions import club_domains
        from auctions.models import ClubSiteDomain

        domain, _ = club_domains.add(self.site, self.domain)
        self.cloudflare.point(self.domain, self.site)
        self.cloudflare.status = "active"
        self.assertEqual(club_domains.check(domain), "ok")
        # It worked for a long time before it moved.
        ClubSiteDomain.objects.filter(pk=domain.pk).update(created_on=timezone.now() - timedelta(days=400))
        domain.refresh_from_db()
        later = timezone.now() + timedelta(days=club_domains.RECHECK_DAYS + 1)
        self.cloudflare.dns[(self.domain, "A")] = [{"type": 1, "data": "203.0.113.9"}]
        club_domains.watch(later)
        domain.refresh_from_db()
        self.assertTrue(domain.verified)
        self.assertIn("no longer points here", domain.problem)
        self.assertFalse(Email.objects.filter(subject__contains=self.domain).exists())
        club_domains.watch(later + timedelta(days=1))
        domain.refresh_from_db()
        self.assertFalse(domain.verified)
        self.assertEqual(Email.objects.filter(subject__contains=self.domain).get().to, ["a@example.com"])
        self.assertFalse(club_sites.signs_in_here(self.domain))
        # A month to fix it, counted from when it last worked, not from when it was added.
        club_domains.watch(later + timedelta(days=2))
        self.assertTrue(self.site.domains.exists())

    def test_the_watch_nudges_an_unpointed_domain_then_forgets_it(self):
        from datetime import timedelta

        from post_office.models import Email

        from auctions import club_domains

        domain, _ = club_domains.add(self.site, self.domain)
        now = timezone.now()
        club_domains.watch(now)
        self.assertFalse(Email.objects.filter(subject__contains=self.domain).exists())
        for day in (3, 4, 5):
            club_domains.watch(now + timedelta(days=day))
        nudge = Email.objects.filter(subject__contains=self.domain).get()
        self.assertIn(TARGET, nudge.message)
        club_domains.watch(now + timedelta(days=club_domains.FORGET_DAYS + 1))
        self.assertFalse(self.site.domains.exists())
        self.assertEqual(self.cloudflare.deleted, [self.domain])
        self.assertIsNotNone(domain.pk)

    def test_the_unpointed_email_goes_once_per_domain_ever(self):
        from datetime import timedelta

        from post_office.models import Email

        from auctions import club_domains
        from auctions.models import ClubDomainSetupEmail

        club_domains.add(self.site, self.domain)
        now = timezone.now()
        for day in (3, 4, 12, 20):
            club_domains.watch(now + timedelta(days=day))
        self.assertEqual(Email.objects.filter(subject__contains="isn't set up").count(), 1)
        # Removing and adding the same hostname again doesn't send it again.
        club_domains.remove(self.site.domains.get())
        club_domains.add(self.site, self.domain)
        club_domains.watch(now + timedelta(days=10))
        club_domains.watch(now + timedelta(days=17))
        self.assertEqual(Email.objects.filter(subject__contains="isn't set up").count(), 1)
        self.assertEqual(ClubDomainSetupEmail.objects.filter(hostname=self.domain).count(), 1)

    def test_a_failed_or_unsent_nudge_is_released_and_tried_again(self):
        from datetime import timedelta
        from unittest import mock

        from post_office.models import Email

        from auctions import club_domains
        from auctions.models import ClubDomainSetupEmail

        club_domains.add(self.site, self.domain)
        now = timezone.now()
        with mock.patch.object(club_domains, "steps", side_effect=RuntimeError("boom")):
            club_domains.watch(now + timedelta(days=3))
        self.assertFalse(ClubDomainSetupEmail.objects.filter(hostname=self.domain).exists())
        club_domains.watch(now + timedelta(days=4))
        self.assertEqual(Email.objects.filter(subject__contains="isn't set up").count(), 1)
        self.assertTrue(ClubDomainSetupEmail.objects.filter(hostname=self.domain).exists())

    def test_the_claim_is_per_club(self):
        from auctions import club_domains
        from auctions.models import Club, ClubSite

        domain, _ = club_domains.add(self.site, self.domain)
        self.assertTrue(club_domains._claim_setup_email(domain))
        other = Club.objects.create(name=f"Other {_label()}", site_enabled=True)
        other_site = ClubSite.objects.create(club=other, subdomain=_label())
        domain.site = other_site
        self.assertTrue(club_domains._claim_setup_email(domain))

    def test_a_second_worker_cannot_claim_the_same_email(self):
        from auctions import club_domains

        domain, _ = club_domains.add(self.site, self.domain)
        self.assertTrue(club_domains._claim_setup_email(domain))
        self.assertFalse(club_domains._claim_setup_email(domain))

    def test_an_agent_adds_checks_and_removes_a_domain(self):
        result = SkillTests.run_skill(self, "add_site_domain", {"domain": self.domain})
        self.assertNotIn("error", result, result)
        self.assertEqual(result["records_to_add"][0]["value"], TARGET)
        self.assertFalse(result["working"])
        self.cloudflare.point(self.domain, self.site)
        self.cloudflare.status = "active"
        result = SkillTests.run_skill(self, "add_site_domain", {"domain": self.domain})
        self.assertTrue(result["working"] and result["main"], result)
        listed = SkillTests.run_skill(self, "club_site", {})
        self.assertEqual(listed["domains"][0]["domain"], self.domain)
        self.assertIn("error", SkillTests.run_skill(self, "add_site_domain", {"domain": self.domain}, user=self.member))
        result = SkillTests.run_skill(self, "remove_site_domain", {"domain": self.domain})
        self.assertNotIn("error", result, result)
        self.assertFalse(self.site.domains.exists())


@override_settings(
    **CLOUDFLARE, CLUB_MAIL_REGION="us-east-2", SES_ROUTE_EMAILS_ENABLED=True, EMAIL_ROUTING_DOMAIN=DOMAIN
)
class ClubMailTests(_DomainCase):
    """Forwarding email sent to a club's own domain (``auctions/club_mail.py``)."""

    def setUp(self):
        super().setUp()
        from auctions import club_domains, club_mail

        self.club.contact_email = "board@example.com"
        self.club.save()
        domain, _ = club_domains.add(self.site, self.domain)
        self.cloudflare.point(self.domain, self.site)
        self.cloudflare.status = "active"
        club_domains.check(domain)
        self.record = domain
        self.bare = self.domain.removeprefix("www.")
        self.cloudflare.dns[(self.bare, "NS")] = [{"type": 2, "data": "ns1.someone.example."}]
        self.ses = mock.MagicMock()
        self.ses.exceptions.NotFoundException = KeyError
        self.ses.get_email_identity.return_value = {
            "DkimAttributes": {"Tokens": ["t1", "t2", "t3"], "Status": "PENDING"},
            "VerifiedForSendingStatus": False,
        }
        patcher = mock.patch.object(club_mail, "_ses", return_value=self.ses)
        patcher.start()
        self.addCleanup(patcher.stop)

    def resolve(self, address):
        from rest_framework.test import APIClient

        with override_settings(INBOUND_ROUTING_SECRET="s3cret"):
            return APIClient().get(
                reverse("inbound_email_routing"),
                {"address": address},
                HTTP_X_ROUTING_SECRET="s3cret",
                HTTP_X_ROUTER_VERSION="2",
            )

    def test_forwarding_works_once_mx_and_dkim_are_in(self):
        from auctions import club_mail

        self.assertIn("contact address", club_mail.start(self.record, "stranger@example.net"))
        self.assertEqual(club_mail.start(self.record, "board@example.com"), "")
        self.record.refresh_from_db()
        self.assertTrue(self.record.forward_email)
        self.assertEqual(self.record.mail_hostname, self.bare)
        self.assertFalse(self.record.mail_ready)
        steps = club_mail.steps(self.record)
        # At the bare domain: www is a CNAME, which can't also have an MX.
        self.assertEqual(steps[0], {"type": "MX", "name": "@", "value": "10 inbound-smtp.us-east-2.amazonaws.com"})
        self.assertEqual(steps[1]["name"], "t1._domainkey")
        self.assertEqual(self.resolve(f"anything@{self.bare}").status_code, 404)

        self.cloudflare.dns[(self.bare, "MX")] = [
            {"name": self.bare, "type": 15, "data": "10 inbound-smtp.us-east-2.amazonaws.com."}
        ]
        self.ses.get_email_identity.return_value = {"DkimAttributes": {"Status": "SUCCESS"}}
        self.assertTrue(club_mail.check(self.record))
        response = self.resolve(f"Treasurer@{self.bare.upper()}")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json(), {"recipient": "board@example.com", "display_name": self.club.name})
        self.assertEqual(self.resolve(f"x@{self.domain}").status_code, 404)
        # This site's own aliases still resolve the old way.
        self.assertEqual(self.resolve(f"info@{DOMAIN}").status_code, 200)
        # Once the address leaves the club, mail stops going to it.
        self.club.contact_email = "new@example.com"
        self.club.save()
        self.assertEqual(self.resolve(f"x@{self.bare}").status_code, 404)

        from auctions import club_domains

        club_domains.remove(self.record)
        self.ses.delete_email_identity.assert_called_once_with(EmailIdentity=self.bare)

    def test_a_domain_with_its_own_mail_keeps_it(self):
        from auctions import club_mail

        self.cloudflare.dns[(self.bare, "MX")] = [{"name": self.bare, "type": 15, "data": "1 aspmx.l.google.com."}]
        self.assertIn("aspmx.l.google.com", club_mail.start(self.record, "board@example.com"))
        # And when DNS can't say, it waits rather than guess.
        self.cloudflare.dns[(self.bare, "MX")] = []
        with mock.patch.object(club_mail, "mx_hosts", return_value=None):
            self.assertIn("Try again", club_mail.start(self.record, "board@example.com"))
        self.record.refresh_from_db()
        self.assertFalse(self.record.forward_email)
        self.ses.create_email_identity.assert_not_called()

    def test_forwarding_never_loops_or_outlives_the_club(self):
        from auctions import club_domains, club_mail

        self.club.contact_email = f"info@{self.bare}"
        self.club.save()
        self.assertIn("isn't at", club_mail.start(self.record, f"info@{self.bare}"))
        self.club.contact_email = "board@example.com"
        self.club.save()
        self.assertEqual(club_mail.start(self.record, "board@example.com"), "")
        club_mail.stop(self.record)
        self.ses.delete_email_identity.assert_called_once_with(EmailIdentity=self.bare)
        # Another club taking over the domain gets none of this club's forwarding.
        club_mail.start(self.record, "board@example.com")
        club_domains.unverify(self.record)
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        taken, _ = club_domains.add(other, self.domain)
        self.assertEqual((taken.forward_email, taken.forward_to, taken.mail_hostname), (False, "", ""))

    def test_the_editor_and_an_agent_turn_it_on_and_off(self):
        self.client.force_login(self.admin)
        self.client.post(self.url, {"action": "forward", "domain": self.record.pk, "forward_to": "board@example.com"})
        self.record.refresh_from_db()
        self.assertTrue(self.record.forward_email)
        # Where its email goes is set on the club's Emails page.
        emails = reverse("club_email_settings", kwargs={"slug": self.club.slug})
        self.assertContains(self.client.get(emails), "inbound-smtp.us-east-2.amazonaws.com")
        self.client.post(self.url, {"action": "stop_forward", "domain": self.record.pk})
        self.record.refresh_from_db()
        self.assertFalse(self.record.forward_email)
        result = SkillTests.run_skill(
            self, "forward_site_email", {"domain": self.domain, "forward_to": "board@example.com"}
        )
        self.assertNotIn("error", result, result)
        self.assertEqual(result["records_to_add"][0]["type"], "MX")
        self.assertEqual(result["email_forwarded_to"], "board@example.com")
        result = SkillTests.run_skill(self, "forward_site_email", {"domain": self.domain, "forward_to": "off"})
        self.assertNotIn("error", result, result)
        self.record.refresh_from_db()
        self.assertFalse(self.record.forward_email)


def _png(size=(2400, 1200)):
    import io

    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


class EditModeTests(WritableMediaRoot, ClubSiteCase):
    """Edit mode on the club's own site: the pencils' small forms, pictures, and the footer."""

    def setUp(self):
        super().setUp()
        self.editor = Client()
        self.editor.force_login(self.admin)

    def dialog(self, what, data=None, **extra):
        url = f"/a/clubs/{self.club.slug}/site/dialog/{what}"
        if data is None:
            return self.editor.get(url, HTTP_HOST=self.host)
        return self.editor.post(url, data, HTTP_HOST=self.host, **extra)

    def test_links_go_in_the_menu_or_the_footer_and_into_order(self):
        from auctions.models import SiteMenuLink

        self.assertContains(self.dialog("link/?place=footer"), "Add a link to the footer")
        response = self.dialog("link/?place=footer", {"label": "Rules", "url": "/about/"})
        self.assertEqual(response.json(), {"saved": True, "go": ""})
        self.dialog("link/?place=footer", {"label": "Swap", "url": "https://example.org/swap"})
        self.dialog("link/?place=menu", {"label": "Shop", "url": "https://example.org/shop"})
        rules, swap = SiteMenuLink.objects.filter(site=self.site, place="footer").order_by("menu_order")
        self.assertEqual((rules.label, swap.label), ("Rules", "Swap"))
        self.assertEqual([item["label"] for item in club_sites.menu(self.site)], ["Welcome", "Shop"])
        bad = self.dialog("link/?place=menu", {"label": "X", "url": "javascript:alert(1)"})
        self.assertEqual(bad.status_code, 400)
        self.assertContains(bad, "data-dialog-form", status_code=400)
        order = f"/a/clubs/{self.club.slug}/site/order/footer/"
        self.editor.post(
            order,
            json.dumps({"items": [f"link-{swap.pk}", f"link-{rules.pk}"]}),
            "application/json",
            HTTP_HOST=self.host,
        )
        page = self.get("/")
        self.assertLess(page.content.decode().index(">Swap<"), page.content.decode().index(">Rules<"))
        self.dialog(f"link/{rules.pk}/", {"action": "delete"})
        self.assertFalse(SiteMenuLink.objects.filter(pk=rules.pk).exists())

    def test_the_footer_has_the_clubs_words_links_and_calendar(self):
        self.club.facebook_page = "https://facebook.com/x"
        self.club.save()
        form = self.dialog("footer/")
        self.assertContains(form, "Edit footer")
        self.assertContains(form, "Calendar links")
        # Discord isn't set on the club: its box can't be ticked, and says where to set it.
        self.assertContains(form, "club setup</a>")
        self.dialog("footer/", {"footer_text": "We meet monthly", "footer_calendar": "on", "footer_facebook": "on"})
        page = self.get("/")
        self.assertContains(page, "We meet monthly")
        self.assertContains(page, "https://facebook.com/x")
        self.assertContains(page, "bi-facebook")
        self.assertContains(page, "Google Calendar")
        self.dialog("footer/", {"footer_text": "", "footer_discord": "on"})
        self.site.refresh_from_db()
        self.assertFalse(self.site.footer_facebook or self.site.footer_calendar)
        # Discord had nothing to show, so its box stayed as it was.
        self.assertTrue(self.site.footer_discord)
        self.assertNotContains(self.get("/"), "https://facebook.com/x")

    def test_anyone_on_the_board_gets_the_same_details(self):
        from auctions.models import SiteOfficer

        treasurer = ClubMember.objects.create(
            club=self.club, name="Robin", email="robin@example.com", permission_money=True
        )
        plain = ClubMember.objects.create(club=self.club, name="Plain", email="plain@example.com")
        stranger = ClubMember.objects.create(
            club=Club.objects.create(name=_label()), name="Elsewhere", permission_admin=True
        )
        self.assertNotContains(self.dialog("officer/"), "Plain")
        self.assertEqual(self.dialog("officer/", {"member": plain.pk}).status_code, 400)
        self.assertEqual(self.dialog("officer/", {"member": stranger.pk}).status_code, 400)
        from django.core.files.uploadedfile import SimpleUploadedFile

        photo = SimpleUploadedFile("me.png", _png(), content_type="image/png")
        response = self.dialog(
            "officer/", {"member": treasurer.pk, "email": "t@example.com", "show_email": "on", "photo": photo}
        )
        self.assertEqual(response.status_code, 200, response.content)
        officer = SiteOfficer.objects.get(site=self.site)
        self.assertEqual((officer.name, officer.title, officer.email), ("Robin", "Treasurer", "t@example.com"))
        from PIL import Image

        with default_storage.open(officer.photo.name) as handle:
            self.assertLessEqual(max(Image.open(handle).size), 800)
        # Nobody else can be named on the board without a name and a role.
        self.assertEqual(self.dialog("officer/", {"name": "", "title": ""}).status_code, 400)

    def test_a_picture_in_a_page_is_shrunk_and_kept_here(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        url = f"/a/clubs/{self.club.slug}/site/picture/"
        upload = SimpleUploadedFile("tank.png", _png(), content_type="image/png")
        response = self.editor.post(url, {"picture": upload}, HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn("/pictures/", response.json()["url"])
        bad = self.editor.post(url, {"picture": SimpleUploadedFile("x.png", b"nope")}, HTTP_HOST=self.host)
        self.assertEqual(bad.status_code, 400)
        member = Client()
        member.force_login(self.member)
        upload = SimpleUploadedFile("tank.png", _png(), content_type="image/png")
        self.assertEqual(member.post(url, {"picture": upload}, HTTP_HOST=self.host).status_code, 403)

    def test_a_new_page_opens_ready_to_write_and_one_board_page_only(self):
        response = self.dialog("newpage/", {"title": "Our board", "path": "board", "kind": "board"})
        self.assertEqual(response.json()["go"], "/board/?edit=1")
        second = self.dialog("newpage/", {"title": "Board again", "path": "board-2", "kind": "board"})
        self.assertContains(second, "already shows the board", status_code=400)
        page = self.get("/board/?edit=1", client=self.editor)
        self.assertContains(page, "data-start-editing")
        self.assertContains(page, "+ Add someone to the board")
        self.assertNotContains(self.get("/board/?edit=1"), "data-start-editing")

    def test_the_settings_page_is_a_list_of_steps(self):
        cache.delete(f"club-site-import:{self.site.pk}")
        url = reverse("club_site", kwargs={"slug": self.club.slug})
        page = self.editor.get(url)
        # The rows say it all: no help note repeating the address and the import.
        self.assertNotContains(page, "We offer free websites for clubs.")
        self.assertContains(page, "Import a website")
        self.assertContains(page, "Domain and email")
        self.assertContains(page, "?kind=board")
        self.assertNotContains(page, "list-group-numbered")
        for name in ("club_site_pages", "club_site_posts", "club_site_sponsors", "club_site_theme"):
            self.assertContains(page, reverse(name, kwargs={"slug": self.club.slug}))
            self.assertEqual(self.editor.get(reverse(name, kwargs={"slug": self.club.slug})).status_code, 200)
        self.assertContains(
            self.editor.get(reverse("club_site_sponsors", kwargs={"slug": self.club.slug})), "Add a sponsor"
        )
        check = reverse("club_site_address_check", kwargs={"slug": self.club.slug})
        other = ClubSite.objects.create(club=Club.objects.create(name=_label()), subdomain=_label())
        self.assertEqual(self.editor.get(check, {"subdomain": other.subdomain}).json()["ok"], False)
        self.assertEqual(self.editor.get(check, {"subdomain": f"free{_label()}"[:30]}).json()["ok"], True)

    def test_a_sponsor_added_by_hand_shows_on_the_sponsors_page(self):
        url = reverse("club_site_sponsor_add", kwargs={"slug": self.club.slug})
        response = self.editor.post(url, {"name": "Fish Barn", "website": "https://fishbarn.example"})
        self.assertEqual(response.status_code, 302)
        club_sites.save_page(self.site, self.admin, title="Thanks", path="thanks", body="", kind="sponsors")
        self.assertContains(self.get("/thanks/"), "Fish Barn")

    def test_the_forms_page_says_where_each_form_shows(self):
        from auctions.models import SiteForm

        SiteForm.objects.create(site=self.site, title="Join us", kind="join")
        page = self.editor.get(reverse("club_site_forms", kwargs={"slug": self.club.slug}))
        self.assertContains(page, "Join us")
        self.assertContains(page, "Not on a page yet")
        events = reverse("club-event-autocomplete")
        from auctions.models import ClubEvent

        ClubEvent.objects.create(club=self.club, title="Spring swap", date_start=timezone.now())
        forward = json.dumps({"club_slug": self.club.slug})
        self.assertContains(self.editor.get(events, {"forward": forward}), "Spring swap")
        member = Client()
        member.force_login(self.member)
        self.assertNotContains(member.get(events, {"forward": forward}), "Spring swap")


class ClubLookEverywhereTests(ClubSiteCase):
    def test_auction_pages_and_the_404_wear_the_clubs_header_and_footer(self):
        ClubSite.objects.filter(pk=self.site.pk).update(theme="dark", footer_text="Fins up")
        club_sites.forget_site(self.site)
        missing = self.get("/a/nothing-here-at-all/")
        self.assertEqual(missing.status_code, 404)
        self.assertContains(missing, 'class="site-header"', status_code=404)
        self.assertContains(missing, "Fins up", status_code=404)
        self.assertContains(missing, "theme-dark", status_code=404)

    def test_the_club_page_sends_visitors_to_the_website(self):
        url = reverse("club_detail", kwargs={"slug": self.club.slug})
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(self.host, response["Location"])
        # A tab stays here; so does the app. Those who run the club go too (Ira, 2026-12-24): their tools
        # are under Club tools on the website, which links back to the tab.
        self.assertEqual(self.client.get(url + "?tab=auctions").status_code, 200)
        self.client.force_login(self.admin)
        self.assertEqual(self.client.get(url).status_code, 302)
        self.assertEqual(self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0 FishAuctionsApp/1.0").status_code, 200)
        club_sites.set_enabled(self.club, False)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_a_site_with_no_home_page_shows_the_clubs_own(self):
        self.home.delete()
        self.club.description = "<p>We keep fish</p>"
        self.club.save()
        self.assertContains(self.get("/"), "We keep fish")

    def test_the_membership_card_links_to_contact_info_for_its_owner(self):
        self.client.force_login(self.member)
        page = self.client.get(reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")
        if b"Member since" in page.content:
            self.assertContains(page, reverse("contact_info"))


class MailOnlyAndRoutesTests(ClubMailTests):
    def _mx(self, host):
        self.cloudflare.dns[(host, "MX")] = [
            {"name": host, "type": 15, "data": "10 inbound-smtp.us-east-2.amazonaws.com."}
        ]
        self.ses.get_email_identity.return_value = {"DkimAttributes": {"Status": "SUCCESS"}}

    def test_a_mail_only_domain_needs_only_its_txt_record(self):
        from datetime import timedelta

        from auctions import club_domains, club_mail

        host = f"{_label()}.example"
        self.cloudflare.dns[(host, "NS")] = [{"type": 2, "data": "ns1.someone.example."}]
        domain, problem = club_domains.add(self.site, host, mail_only=True)
        self.assertEqual((problem, domain.cloudflare_id, domain.owned_on), ("", "", None))
        self.assertIn("TXT record", club_mail.start(domain, "board@example.com"))
        token = club_domains.ownership_token(self.site)
        self.cloudflare.dns[(club_domains.txt_name(host), "TXT")] = [{"type": 16, "data": f'"{token}"'}]
        self.assertEqual(club_domains.check(domain), "ok")
        domain.refresh_from_db()
        # Never a website: only its email comes here.
        self.assertFalse(domain.verified)
        self.assertFalse(club_domains.make_primary(domain))
        self.assertEqual(self.client.get("/", HTTP_HOST=host).status_code, 400)
        self.assertEqual(club_mail.start(domain, "board@example.com"), "")
        self._mx(host)
        self.assertTrue(club_mail.check(domain))
        self.assertEqual(self.resolve(f"hi@{host}").json()["recipient"], "board@example.com")
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        self.assertIn("Another club", club_domains.add(other, host, mail_only=True)[1])
        # A name inside someone else's zone can't take the zone's email.
        inner = f"mail.{_label()}.example"
        self.cloudflare.dns[(inner.split(".", 1)[1], "NS")] = [{"type": 2, "data": "ns1.someone.example."}]
        inner_domain, _ = club_domains.add(self.site, inner, mail_only=True)
        self.cloudflare.dns[(club_domains.txt_name(inner), "TXT")] = [{"type": 16, "data": f'"{token}"'}]
        club_domains.check(inner_domain)
        inner_domain.refresh_from_db()
        self.assertIn("itself", club_mail.start(inner_domain, "board@example.com"))
        # Its TXT record gone at two checks in a row, its email stops.
        del self.cloudflare.dns[(club_domains.txt_name(host), "TXT")]
        later = timezone.now() + timedelta(days=club_domains.RECHECK_DAYS + 1)
        club_domains.watch(now=later)
        club_domains.watch(now=later)
        domain.refresh_from_db()
        self.assertEqual((domain.owned_on, domain.forward_email), (None, False))
        self.assertEqual(self.resolve(f"hi@{host}").status_code, 404)

    def test_one_address_goes_to_someone_with_a_role(self):
        from auctions import club_mail

        club_mail.start(self.record, "board@example.com")
        self._mx(self.bare)
        club_mail.check(self.record)
        president = ClubMember.objects.get(club=self.club, user=self.admin)
        plain = ClubMember.objects.get(club=self.club, user=self.member)
        self.client.force_login(self.admin)
        add = {"action": "route_add", "domain": self.record.pk, "local_part": "President"}
        self.client.post(self.url, {**add, "member": plain.pk})
        self.client.post(self.url, {**add, "local_part": "bad address!", "member": president.pk})
        self.assertFalse(self.record.mail_routes.exists())
        self.client.post(self.url, {**add, "member": president.pk})
        route = self.record.mail_routes.get()
        self.assertEqual(route.local_part, "president")
        emails = reverse("club_email_settings", kwargs={"slug": self.club.slug})
        self.assertContains(self.client.get(emails), f"president@{self.bare}")
        self.assertEqual(self.resolve(f"President@{self.bare}").json()["recipient"], "a@example.com")
        self.assertEqual(self.resolve(f"other@{self.bare}").json()["recipient"], "board@example.com")
        # Once they give up their role, it goes where everything else does.
        ClubMember.objects.filter(pk=president.pk).update(permission_admin=False)
        self.assertEqual(self.resolve(f"president@{self.bare}").json()["recipient"], "board@example.com")
        ClubMember.objects.filter(pk=president.pk).update(permission_admin=True)
        self.client.post(self.url, {"action": "route_remove", "domain": self.record.pk, "route": route.pk})
        self.assertFalse(self.record.mail_routes.exists())
        self.client.post(self.url, {"action": "route_remove", "domain": self.record.pk, "route": "x"})


class ReviewFixTests(ClubSiteCase):
    """What the adversarial review of the third round found."""

    def test_the_footer_opens_with_what_is_there_and_only_club_editors_change_the_clubs_links(self):
        self.club.facebook_page = "https://facebook.com/ours"
        self.club.save()
        editor = Client()
        editor.force_login(self.admin)
        url = f"/a/clubs/{self.club.slug}/site/dialog/footer/"
        self.assertContains(editor.get(url, HTTP_HOST=self.host), 'name="footer_facebook"')
        web_only = User.objects.create_user(username=_label(), password="pw", email="w@example.com")
        ClubMember.objects.create(club=self.club, user=web_only, permission_edit_website=True)
        volunteer = Client()
        volunteer.force_login(web_only)
        # The footer only shows or hides the club's own links; nobody changes them from here.
        volunteer.post(url, {"footer_text": "Hi", "facebook_page": "https://evil.example"}, HTTP_HOST=self.host)
        self.club.refresh_from_db()
        self.assertEqual(self.club.facebook_page, "https://facebook.com/ours")
        sponsor = reverse("club_site_sponsor_add", kwargs={"slug": self.club.slug})
        self.assertEqual(volunteer.post(sponsor, {"name": "Sneaky"}).status_code, 403)

    def test_a_leaderboard_never_shows_an_email(self):
        ClubMember.objects.create(club=self.club, email="nameless@example.com", bap_points=40)
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=True)
        self.club.refresh_from_db()
        rows = [
            row for award in club_sites.leaderboards(self.club) for board in award["boards"] for row in board["rows"]
        ]
        self.assertTrue(rows)
        self.assertNotIn("nameless@example.com", str(rows))

    def test_members_go_to_the_website_too_once_its_home_page_is_published(self):
        url = reverse("club_detail", kwargs={"slug": self.club.slug})
        self.client.force_login(self.member)
        self.assertEqual(self.client.get(url).status_code, 302)
        # Their points stay a tab away.
        self.assertEqual(
            self.client.get(
                reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "my-points"})
            ).status_code,
            200,
        )
        SitePage.objects.filter(pk=self.home.pk).update(published=False)
        self.assertEqual(self.client.get(url).status_code, 200)

    def test_the_membership_page_has_points_leave_and_the_website(self):
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=True)
        member = ClubMember.objects.get(club=self.club, user=self.member)
        card = reverse("club_member_by_uuid", kwargs={"slug": self.club.slug, "uuid": member.uuid})
        self.client.force_login(self.member)
        page = self.client.get(card)
        self.assertContains(page, "Leave club")
        self.assertContains(page, "My points")
        self.assertContains(page, self.host)
        # Joining from the club page lands on the new member's own page, not bounced to the website.
        Club.objects.filter(pk=self.club.pk).update(allow_joining=True)
        self.client.force_login(self.outsider)
        joined = self.client.post(reverse("club_detail", kwargs={"slug": self.club.slug}), {"action": "join"})
        self.assertIn("/member/", joined["Location"])
        ClubMember.objects.filter(club=self.club, user=self.outsider).delete()
        # A member's event link opens the event, not the website's home page.
        from auctions.models import ClubEvent

        event = ClubEvent.objects.create(club=self.club, title="Swap", date_start=timezone.now())
        self.assertIn("?tab=", event.get_absolute_url())
        # Anyone else holding the link sees the card, not the member's own buttons.
        self.client.force_login(self.outsider)
        page = self.client.get(card)
        self.assertNotContains(page, "Leave club")
        self.assertNotContains(page, "My points")

    def test_a_site_with_two_board_pages_can_still_change_them(self):
        from auctions.club_site_forms import SitePageForm

        first = club_sites.save_page(self.site, self.admin, title="Board", path="board", body="", kind="board")
        SitePage.objects.create(site=self.site, title="Officers", path="officers", body="", kind="board")
        form = SitePageForm(
            {"title": "Our board", "path": "board", "kind": "board", "published": "on"}, instance=first, site=self.site
        )
        self.assertTrue(form.is_valid(), form.errors)

    def test_a_picture_too_big_to_open_safely_is_refused(self):
        with mock.patch.object(club_sites, "MAX_PICTURE_PIXELS", 100):
            self.assertIsNone(club_sites.shrink_picture(_png((20, 20))))
        self.assertIsNotNone(club_sites.shrink_picture(_png((20, 20))))


class RoundFourTests(ClubSiteCase):
    """The fourth round: settings as rows, visits, the club's own analytics, the header and the footer."""

    BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Firefox/140.0"

    def setUp(self):
        super().setUp()
        self.editor = Client()
        self.editor.force_login(self.admin)

    def test_every_dialog_posts_to_its_own_address(self):
        # A form whose Delete button is named "action" has form.action pointing at the button, not the URL.
        from pathlib import Path

        script = (Path(settings.BASE_DIR) / "auctions/static/js/club_site_edit.js").read_text()
        self.assertIn("fetch(form.getAttribute('action')", script)
        self.assertNotIn("fetch(form.action", script)
        dialog = self.editor.get(f"/a/clubs/{self.club.slug}/site/dialog/page/{self.home.pk}/", HTTP_HOST=self.host)
        self.assertContains(dialog, "Delete this page")
        self.assertContains(dialog, "No form")

    def test_a_new_site_starts_with_its_auctions_and_events(self):
        club = Club.objects.create(name=_label(), site_enabled=True)
        site = club_sites.site_for_club(club)
        events = site.pages.get()
        self.assertEqual((events.kind, events.title, events.path), ("events", "Auctions and Events", "events"))
        self.assertNotIn("No page shows your auctions", str(club_sites.missing_pages(site)))

    def test_the_settings_page_says_what_most_sites_have(self):
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=True)
        self.club.refresh_from_db()
        missing = " ".join(note["text"] for note in club_sites.missing_pages(self.site))
        for words in ("auctions and events", "board", "Breeder Award", "contact you"):
            self.assertIn(words, missing)
        self.assertNotIn("No home page", missing)
        page = self.editor.get(reverse("club_site", kwargs={"slug": self.club.slug}))
        self.assertContains(page, "?kind=events")
        self.assertContains(page, "?kind=bap")
        add_home = self.editor.get(reverse("club_site_page_add", kwargs={"slug": self.club.slug}) + "?kind=home")
        self.assertContains(add_home, 'value="Home"')

    def test_visits_are_counted_for_visitors_only(self):
        from auctions.models import ClubSiteVisit

        visitor = Client(HTTP_USER_AGENT=self.BROWSER)
        first = self.get("/", client=visitor, HTTP_REFERER="https://www.facebook.com/groups/x")
        self.assertIn(club_sites.VISITOR_COOKIE, first.cookies)
        self.get("/", client=visitor)
        Client(HTTP_USER_AGENT="Googlebot/2.1").get("/", HTTP_HOST=self.host)
        self.get("/", client=self.editor)
        counts = {(row.kind, row.key): row.count for row in ClubSiteVisit.objects.filter(site=self.site)}
        self.assertEqual(counts, {("page", "/"): 2, ("from", "www.facebook.com"): 1, ("visitors", ""): 1})
        numbers = club_sites.visit_numbers(self.site)
        self.assertEqual((numbers["visitors"], numbers["views"]), (1, 2))
        stats = reverse("club_stats", kwargs={"slug": self.club.slug})
        self.assertContains(self.editor.get(stats), "Website visits")
        helper = User.objects.create_user(username=_label(), password="pw")
        ClubMember.objects.create(club=self.club, user=helper, permission_view=True)
        self.client.force_login(helper)
        self.assertNotContains(self.client.get(stats), "Website visits")

    def test_the_clubs_own_google_analytics(self):
        url = reverse("club_site_theme", kwargs={"slug": self.club.slug})
        data = {
            "subdomain": self.site.subdomain,
            "theme": "app",
            "primary_color": "#112233",
            "accent_color": "#445566",
            "home_announcements": 1,
            "events_upcoming": 4,
            "events_past": 0,
        }
        self.editor.post(url, {**data, "google_analytics_id": "G-X'); alert(1);//"})
        self.site.refresh_from_db()
        self.assertEqual(self.site.google_analytics_id, "")
        self.editor.post(url, {**data, "google_analytics_id": "g-abc1234"})
        self.site.refresh_from_db()
        self.assertEqual((self.site.google_analytics_id, self.site.theme), ("G-ABC1234", "app"))
        visitor = self.get("/", client=Client(HTTP_USER_AGENT=self.BROWSER))
        self.assertContains(visitor, "gtag/js?id=G-ABC1234")
        self.assertContains(visitor, "css/vendor/bootstrap.min")
        self.assertNotContains(self.get("/", client=self.editor), "gtag/js?id=G-ABC1234")
        self.assertTrue(ClubHistory.objects.filter(club=self.club, action__icontains="google analytics").exists())

    def test_the_logo_is_dragged_bigger_or_smaller(self):
        url = f"/a/clubs/{self.club.slug}/site/logo/"
        response = self.editor.post(
            url, json.dumps({"height": 999}), content_type="application/json", HTTP_HOST=self.host
        )
        self.assertEqual(response.json(), {"height": club_sites.LOGO_MAX})
        self.assertEqual(
            self.editor.post(url, "x", content_type="application/json", HTTP_HOST=self.host).status_code, 400
        )
        self.client.force_login(self.member)
        self.client.post(url, json.dumps({"height": 30}), content_type="application/json", HTTP_HOST=self.host)
        self.site.refresh_from_db()
        self.assertEqual(self.site.logo_height, club_sites.LOGO_MAX)
        self.assertContains(self.get("/"), f"--site-logo-height: {club_sites.LOGO_MAX}px")

    def test_links_from_the_site_stay_on_it(self):
        page = self.get("/", client=self.editor)
        self.assertContains(page, f'href="/a/clubs/{self.club.slug}/site/"')
        self.assertContains(page, f"/a/clubs/{self.club.slug}/member/")
        member = ClubMember.objects.get(club=self.club, user=self.admin)
        self.assertEqual(
            club_sites.membership_url(self.club, self.admin),
            reverse("club_member_by_uuid", kwargs={"slug": self.club.slug, "uuid": member.uuid}),
        )
        self.assertEqual(
            club_sites.membership_url(self.club, self.outsider), reverse("club_detail", kwargs={"slug": self.club.slug})
        )

    def test_the_clubs_website_field_follows_the_site(self):
        club_sites.sync_homepage(self.site)
        self.club.refresh_from_db()
        self.assertEqual(self.club.homepage, club_sites.site_url(self.site).rstrip("/"))
        self.club.homepage = "https://ourclub.org"
        self.club.save()
        club_sites.sync_homepage(self.site)
        self.club.refresh_from_db()
        self.assertEqual(self.club.homepage, "https://ourclub.org")

    def test_a_homepage_elsewhere_survives_a_domain_for_email_or_not_yet_pointed(self):
        from auctions.models import ClubSiteDomain

        self.club.homepage = "https://ourclub.org"
        self.club.save()
        for mail_only, verified in ((True, False), (False, False)):
            ClubSiteDomain.objects.filter(site=self.site).delete()
            ClubSiteDomain.objects.create(
                site=self.site, hostname="ourclub.org", mail_only=mail_only, verified=verified
            )
            club_sites.sync_homepage(self.site)
            self.club.refresh_from_db()
            self.assertEqual(self.club.homepage, "https://ourclub.org")

    def test_the_homepage_moves_with_a_new_address(self):
        club_sites.sync_homepage(self.site)
        theme = reverse("club_site_theme", kwargs={"slug": self.club.slug})
        form = self.editor.get(theme).context["form"]
        data = {name: value for name, value in form.initial.items() if value is not None}
        data["subdomain"] = "movedclub"
        self.editor.post(theme, data)
        self.club.refresh_from_db()
        self.assertIn("movedclub.", self.club.homepage)

    def test_website_changes_are_in_the_club_history(self):
        logo = reverse("club_site_logo", kwargs={"slug": self.club.slug})
        self.editor.post(logo, '{"height": 1e999}', content_type="application/json")
        self.editor.post(logo, '{"height": 80}', content_type="application/json")
        footer = f"/a/clubs/{self.club.slug}/site/dialog/footer/"
        before = ClubHistory.objects.filter(club=self.club).count()
        data = {
            "footer_text": self.site.footer_text,
            "footer_calendar": "on" if self.site.footer_calendar else "",
        }
        self.editor.post(footer, {k: v for k, v in data.items() if v}, HTTP_HOST=self.host)
        self.assertEqual(ClubHistory.objects.filter(club=self.club).count(), before)
        page = self.editor.post(
            f"/a/clubs/{self.club.slug}/site/dialog/page/{self.home.pk}/", {"action": "delete"}, HTTP_HOST=self.host
        )
        self.assertEqual(page.status_code, 200)
        actions = list(ClubHistory.objects.filter(club=self.club).values_list("action", flat=True))
        self.assertTrue(any("80 pixels" in action for action in actions))
        self.assertTrue(any(action.startswith("Deleted a website page") for action in actions))

    def test_no_analytics_where_the_address_holds_a_token(self):
        self.site.google_analytics_id = "G-ABC12345"
        self.site.save()
        club_sites.forget_site(self.site)
        page = Client().get("/sso/confirm/sometoken/", HTTP_HOST=self.host)
        self.assertNotContains(page, "googletagmanager", status_code=page.status_code)

    def test_email_at_the_domain_is_on_the_emails_page(self):
        emails = reverse("club_email_settings", kwargs={"slug": self.club.slug})
        with self.settings(CLUB_MAIL_REGION="us-east-2", SES_ROUTE_EMAILS_ENABLED=True, EMAIL_ROUTING_DOMAIN=DOMAIN):
            page = self.editor.get(emails)
        self.assertContains(page, "Email at your domain")
        self.assertContains(page, "Connect your domain")
        self.assertContains(page, "<fieldset disabled")


class SearchEngineTests(ClubSiteCase):
    """Descriptions, canonical addresses, sitemap, structured data and the notes on the home page's words."""

    def _ld(self, response):
        import re

        found = re.findall(r'<script type="application/ld\+json">(.*?)</script>', response.content.decode(), re.DOTALL)
        return [json.loads(item) for item in found]

    def test_a_page_carries_a_description_a_canonical_address_and_link_preview_tags(self):
        body = "<p>" + "We meet on the first Friday of each month. " * 10 + "</p>"
        club_sites.save_page(self.site, self.admin, title="About", path="about", body=body)
        response = self.get("/about/")
        description = club_sites.describe(body)
        self.assertLessEqual(len(description), 156)
        self.assertTrue(description.endswith("…"))
        self.assertContains(response, f'<meta name="description" content="{description}">')
        self.assertContains(response, f'<link rel="canonical" href="https://{self.host}/about/">')
        self.assertContains(response, '<meta property="og:title" content="About">')
        self.assertContains(response, '<meta property="og:type" content="website">')
        self.assertContains(response, '<meta name="twitter:card"')
        self.assertNotContains(response, 'content="noindex"')

    def test_the_canonical_address_is_on_the_primary_domain(self):
        from auctions.models import ClubSiteDomain

        host = f"{_label()}.example.org"
        ClubSiteDomain.objects.create(site=self.site, hostname=host, verified=True, is_primary=True)
        club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>Hi</p>")
        response = self.get("/about/")
        self.assertContains(response, f'<link rel="canonical" href="https://{host}/about/">')

    def test_the_picture_is_the_first_one_in_the_text(self):
        club_sites.save_page(
            self.site,
            self.admin,
            title="Pics",
            path="pics",
            body='<p>Look</p><img src="/media/django-summernote/fish.jpg">',
        )
        self.assertContains(
            self.get("/pics/"),
            f'<meta property="og:image" content="https://{self.host}/media/django-summernote/fish.jpg">',
        )

    def test_a_description_is_escaped_and_cut_on_a_word(self):
        text = club_sites.describe('<p>Fish &amp; "tanks" <b>galore</b> ' + "word " * 60 + "</p>")
        self.assertTrue(text.startswith('Fish & "tanks" galore word'))
        self.assertTrue(text.endswith("word…"))
        club_sites.save_page(self.site, self.admin, title="Q", path="q", body='<p>Say "hi" &amp; <i>bye</i></p>')
        self.assertContains(self.get("/q/"), '<meta name="description" content="Say &quot;hi&quot; &amp; bye">')

    def test_members_only_and_draft_pages_are_not_indexed(self):
        club_sites.save_page(
            self.site, self.admin, title="Members", path="members", body="<p>Secret</p>", members_only=True
        )
        club_sites.save_page(self.site, self.admin, title="Draft", path="draft", body="<p>Soon</p>", published=False)
        member = Client()
        member.force_login(self.member)
        self.assertContains(self.get("/members/", client=member), '<meta name="robots" content="noindex">')
        editor = Client()
        editor.force_login(self.admin)
        self.assertContains(self.get("/draft/", client=editor), '<meta name="robots" content="noindex">')

    def test_the_home_page_has_a_hidden_heading_and_the_clubs_structured_data(self):
        response = self.get("/")
        self.assertContains(response, f'<h1 class="visually-hidden">{self.club.name}</h1>')
        data = self._ld(response)
        self.assertEqual(len(data), 1)
        self.assertEqual((data[0]["@type"], data[0]["name"]), ("Organization", self.club.name))
        self.assertEqual(data[0]["url"], f"https://{self.host}/")
        self.assertNotIn("sameAs", data[0])
        Club.objects.filter(pk=self.club.pk).update(instagram="https://instagram.com/example_club")
        self.assertEqual(self._ld(self.get("/"))[0]["sameAs"], ["https://instagram.com/example_club"])
        # Other pages have none, and the heading is the page's own.
        club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>Hi</p>")
        self.assertEqual(self._ld(self.get("/about/")), [])

    def test_an_event_has_structured_data_that_cannot_close_the_script(self):
        import datetime

        from auctions.models import ClubEvent

        club_sites.save_page(self.site, self.admin, title="Events", path="events", body="", kind="events")
        start = timezone.now() + datetime.timedelta(days=3)
        event = ClubEvent.objects.create(
            club=self.club,
            title="Swap </script><b>x</b> & more",
            date_start=start,
            date_end=start + datetime.timedelta(hours=3),
            location="Example Hall, 1 Main St",
        )
        response = self.get(f"/events/{event.slug}/")
        self.assertNotContains(response, "</script><b>x")
        data = self._ld(response)
        self.assertEqual(len(data), 1)
        event_data = data[0]
        self.assertEqual(event_data["@type"], "Event")
        self.assertEqual(event_data["name"], "Swap </script><b>x</b> & more")
        self.assertEqual(event_data["url"], f"https://{self.host}/events/{event.slug}/")
        self.assertEqual(event_data["location"]["name"], "Example Hall, 1 Main St")
        self.assertEqual(event_data["organizer"]["name"], self.club.name)
        self.assertEqual(event_data["eventStatus"], "https://schema.org/EventScheduled")
        self.assertEqual(
            datetime.datetime.fromisoformat(event_data["startDate"]), start.replace(microsecond=start.microsecond)
        )
        self.assertIsNotNone(datetime.datetime.fromisoformat(event_data["endDate"]).tzinfo)
        ClubEvent.objects.filter(pk=event.pk).update(cancelled=True)
        self.assertEqual(
            self._ld(self.get(f"/events/{event.slug}/"))[0]["eventStatus"], "https://schema.org/EventCancelled"
        )

    def test_the_sitemap_lists_what_visitors_may_read(self):
        import datetime

        from auctions.models import ClubEvent

        club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>Hi</p>")
        club_sites.save_page(
            self.site, self.admin, title="Members", path="members", body="<p>Hi</p>", members_only=True
        )
        club_sites.save_page(self.site, self.admin, title="Draft", path="draft", body="<p>Hi</p>", published=False)
        club_sites.save_page(self.site, self.admin, title="Events", path="events", body="", kind="events")
        post = club_sites.save_post(self.site, title="News", body="<p>Hi</p>", published_on=datetime.date(2025, 3, 4))
        club_sites.save_post(
            self.site, title="Hidden", body="<p>Hi</p>", published_on=datetime.date(2025, 3, 4), members_only=True
        )
        ClubEvent.objects.create(club=self.club, title="Swap", date_start=timezone.now() + datetime.timedelta(days=2))
        response = self.get("/sitemap.xml")
        self.assertEqual(response.status_code, 200)
        self.assertIn("xml", response["Content-Type"])
        text = response.content.decode()
        base = f"https://{self.host}"
        for path in ("/", "/about/", "/events/", "/events/swap/", club_sites.post_url(post)):
            self.assertIn(f"<loc>{base}{path}</loc>", text)
        self.assertNotIn("/members/", text)
        self.assertNotIn("/draft/", text)
        self.assertEqual(text.count("<url>"), 5)
        self.assertIn("<lastmod>", text)
        robots = self.get("/robots.txt").content.decode()
        self.assertIn(f"Sitemap: {base}/sitemap.xml", robots)
        self.assertIn("Disallow: /a/", robots)

    def test_another_host_is_sent_to_the_primary_domain_for_good(self):
        from auctions import club_domains
        from auctions.models import ClubSiteDomain

        host = f"{_label()}.example.org"
        ClubSiteDomain.objects.create(site=self.site, hostname=host, verified=True, is_primary=True)
        with mock.patch.object(club_domains, "points_here", return_value=True):
            response = self.get("/about/?x=1")
            self.assertEqual(response.status_code, 301)
            self.assertEqual(response["Location"], f"https://{host}/about/?x=1")

    def test_the_settings_page_notes_a_thin_home_page_and_a_missing_town(self):
        Club.objects.filter(pk=self.club.pk).update(location="1 Main St, Springfield, IL 62701, USA")
        self.club.refresh_from_db()
        notes = [n for n in club_sites.missing_pages(self.site) if n.get("url")]
        texts = [n["text"] for n in notes]
        self.assertEqual(len(notes), 2)
        self.assertIn("Your home page has 2 words. Pages with 300 or more do better in search.", texts)
        self.assertIn("Say where you meet: your home page doesn't mention Springfield, IL.", texts)
        self.assertTrue(all(n["url"] == f"https://{self.host}/?edit=1" for n in notes))
        editor = Client()
        editor.force_login(self.admin)
        page = editor.get(reverse("club_site", kwargs={"slug": self.club.slug}))
        self.assertContains(page, f'href="https://{self.host}/?edit=1"')
        # Enough words, mentioning the town (whole word, any case): neither note.
        body = "<p>" + "Welcome to springfield fish club. " * 80 + "</p>"
        club_sites.save_page(self.site, self.admin, page=self.home, title="Welcome", path="", body=body)
        self.assertEqual([n for n in club_sites.missing_pages(self.site) if n.get("url")], [])
        # No location: only the word count is checked.
        Club.objects.filter(pk=self.club.pk).update(location="")
        self.club.refresh_from_db()
        club_sites.save_page(self.site, self.admin, page=self.home, title="Welcome", path="", body="<p>Short</p>")
        self.assertEqual(len([n for n in club_sites.missing_pages(self.site) if n.get("url")]), 1)


class _MovedSite(_OldSite):
    """An old site that moved: pages and uploads are named on another address, and some answers are missing."""

    def __init__(self):
        super().__init__("old.example")
        self.moved = "https://new.example"
        self.live = {}
        self.gone = ("https://gone.example/",)

    def __call__(self, url, max_bytes=None):
        from auctions.site_import import ImportProblem

        if url == self.base + "/wp-json/":
            self.fetched.append(url)
            return json.dumps({"url": self.moved, "home": self.moved}).encode(), "application/json", url
        if url.startswith(self.gone):
            self.fetched.append(url)
            msg = f"{url} answered 404."
            raise ImportProblem(msg)
        if url in self.live:
            self.fetched.append(url)
            return self.live[url].encode(), "text/html", url
        if url.endswith((".png", "file.pdf")) and not url.startswith(self.base):
            self.fetched.append(url)
            return (_png(), "image/png", url) if url.endswith(".png") else (b"%PDF-1.4 x", "application/pdf", url)
        if url.endswith("file.pdf"):
            self.fetched.append(url)
            return b"%PDF-1.4 x", "application/pdf", url
        return super().__call__(url, max_bytes)


def _page_row(old, slug, content, link=None):
    return {
        "slug": slug,
        "link": link or f"{old.base}/{slug}/",
        "title": {"rendered": slug.title()},
        "content": {"rendered": content},
    }


class SiteImportRoundFiveTests(WritableMediaRoot, ClubSiteCase):
    def _run(self, old):
        from auctions import site_import

        return site_import.run(self.site, old.base, self.admin, fetch=old)

    def test_a_second_address_is_the_same_site_and_srcset_is_the_fallback(self):
        from auctions import site_import
        from auctions.models import SiteMedia

        old = _MovedSite()
        old.pages = [
            _page_row(
                old,
                "moved",
                '<p><img src="https://gone.example/wp-content/uploads/2020/a.png" '
                'srcset="https://new.example/wp-content/uploads/2020/a-300.png 300w, '
                'https://new.example/wp-content/uploads/2020/a-1024.png 1024w"></p>'
                '<a href="https://new.example/wp-content/uploads/2020/bylaws.pdf">Doc</a>'
                '<a href="https://new.example/other/">Other</a>',
                link="https://new.example/moved/",
            )
        ]
        self._run(old)
        page = SitePage.objects.get(site=self.site, path="moved")
        self.assertNotIn("gone.example", page.body)
        self.assertNotIn("new.example", page.body)
        self.assertIn('href="/other/"', page.body)
        self.assertEqual(SiteMedia.objects.filter(site=self.site).count(), 2)
        self.assertEqual(site_import.copy_media(self.site, fetch=old), 0)
        self.assertFalse(SiteMedia.objects.filter(site=self.site, failed=True).exists())
        self.assertIn("https://new.example/wp-content/uploads/2020/a-1024.png", old.fetched)
        self.assertNotIn("https://new.example/wp-content/uploads/2020/a-300.png", old.fetched)

    def test_srcset_stands_in_for_a_src_that_is_not_a_copyable_file(self):
        from auctions.models import SiteMedia

        old = _MovedSite()
        old.pages = [
            _page_row(
                old,
                "pic",
                '<img src="https://old.example/image.php?id=3" srcset="https://old.example/wp-content/uploads/b-2x.png 2x">',
            )
        ]
        self._run(old)
        self.assertEqual(
            list(SiteMedia.objects.filter(site=self.site).values_list("source_url", flat=True)),
            ["https://old.example/wp-content/uploads/b-2x.png"],
        )

    def test_a_form_named_by_shortcode_or_drawn_by_the_browser_lands_on_its_page(self):
        from auctions.models import SiteForm

        field = (
            '<div class="wpforms-field wpforms-field-text"><label class="wpforms-field-label">Your name</label></div>'
        )
        old = _MovedSite()
        old.pages = [
            _page_row(old, "contact-us", "<p>Write</p>" + _WPFORM),
            _page_row(old, "join", '<p>Join us</p>[wpforms id="55" title="false"]'),
            _page_row(old, "member-sign-up", '<div class="wpforms-container" id="wpforms-56"></div>'),
            _page_row(old, "newsletter", f'<form id="wpforms-form-57" class="wpforms-form">{field}</form>'),
        ]
        live = f'<html><body><div class="wpforms-container" id="wpforms-%s"><form>{field}</form></div></body></html>'
        old.live = {f"{old.base}/join/": live % "55", f"{old.base}/member-sign-up/": live % "56"}
        report = self._run(old)
        self.assertEqual(report["forms"], 4, report)
        for path in ("contact-us", "join", "member-sign-up", "newsletter"):
            page = SitePage.objects.get(site=self.site, path=path)
            self.assertIsNotNone(page.form, path)
            self.assertNotIn("wpforms", page.body, path)
        join = SitePage.objects.get(site=self.site, path="join")
        self.assertEqual(join.form.kind, SiteForm.KIND_JOIN)
        self.assertEqual([f.label for f in join.form.fields.all()], ["Your name"])
        self.assertEqual(SiteForm.objects.filter(site=self.site).count(), 4)

    def test_shortcodes_are_removed_and_payment_buttons_counted(self):
        old = _MovedSite()
        old.pages = [
            _page_row(
                old,
                "pay",
                '<p>Pay [wp_paypal item_name="Dues" amount="20"] or [wp_paypal item_name="Raffle"]</p>'
                '<p>[caption id="a" width="3"]Fish tank[/caption] [other_code x="1"] [sic] stays</p>',
            )
        ]
        report = self._run(old)
        body = SitePage.objects.get(site=self.site, path="pay").body
        for gone in ("wp_paypal", "[caption", "[/caption]", "other_code"):
            self.assertNotIn(gone, body)
        self.assertIn("Fish tank", body)
        self.assertIn("[sic]", body)
        self.assertTrue(any("Payment buttons not copied: 2" in problem for problem in report["problems"]), report)

    def test_files_outside_the_uploads_folder_are_copied_not_dangled(self):
        from auctions.models import SiteMedia

        old = _MovedSite()
        old.pages = [
            _page_row(
                old,
                "docs",
                f'<a href="{old.base}/SomeFolder/file.pdf">F</a><a href="{old.base}/SomeFolder/page.html">P</a>',
            )
        ]
        self._run(old)
        body = SitePage.objects.get(site=self.site, path="docs").body
        self.assertNotIn("/SomeFolder/file.pdf", body)
        self.assertIn("/media/club_sites/", body)
        self.assertIn('href="/SomeFolder/page.html"', body)
        self.assertEqual(SiteMedia.objects.get(site=self.site).source_url, f"{old.base}/SomeFolder/file.pdf")

    def test_the_report_names_the_files_that_failed(self):
        from auctions import site_import

        old = _OldSite()
        self._run(old)
        cache.set(site_import._copying_key(self.site), "t", 100)
        self.assertFalse(site_import.copy_batch(self.site, "t", fetch=old))
        report = site_import.last_report(self.site)
        self.assertEqual(report["failed_files"], 1)
        self.assertEqual(report["failed_urls"], [f"{old.base}/wp-content/uploads/broken.png"])

    def test_ids_survive_for_the_club_site_only_and_only_the_safe_ones(self):
        from auctions.html_sanitize import sanitize_summernote_html

        text = (
            '<h2 id="meetings">M</h2><p id="content">a</p><p id="site-dialog">b</p><p id="1x">c</p>'
            f'<p id="a b">d</p><p id="{"x" * 65}">e</p><p id="form-3">f</p><p id="ok_1-b">g</p>'
        )
        self.assertNotIn("id=", sanitize_summernote_html(text))
        kept = sanitize_summernote_html(text, keep_ids=True)
        self.assertIn('<h2 id="meetings">', kept)
        self.assertIn('<p id="ok_1-b">', kept)
        for rejected in ('id="content"', 'id="site-dialog"', 'id="1x"', 'id="a b"', 'id="form-3"', "x" * 65):
            self.assertNotIn(rejected, kept)
        page = club_sites.save_page(
            self.site, self.admin, title="Meet", path="meet", body='<h2 id="meetings">M</h2><a href="/#meetings">to</a>'
        )
        self.assertIn('<h2 id="meetings">', page.body)


class AddSitePictureSkillTests(WritableMediaRoot, ClubSiteCase):
    def run_skill(self, params, user=None):
        request = RequestFactory().post("/")
        request.user = user or self.admin
        request.palette_page = {}
        return palette_actions.run_action(request, "add_site_picture", {"club": self.club.name, **params})

    def test_a_picture_by_bytes_comes_back_as_an_address_for_a_page(self):
        import base64

        result = self.run_skill({"image_data": base64.b64encode(_png()).decode()})
        self.assertNotIn("error", result, result)
        self.assertTrue(default_storage.exists(result["url"].removeprefix(settings.MEDIA_URL)))
        page = club_sites.save_page(
            self.site, self.admin, title="Pics", path="pics", body=f'<img src="{result["url"]}">'
        )
        self.assertIn(result["url"], page.body)

    def test_a_picture_by_address_uses_the_importers_safe_fetch(self):
        with mock.patch("auctions.site_import.fetch", return_value=(_png(), "image/png", "x")) as fetched:
            result = self.run_skill({"image_url": "https://pics.example.org/a.png"})
        self.assertNotIn("error", result, result)
        self.assertEqual(fetched.call_args.args[0], "https://pics.example.org/a.png")
        self.assertIn("error", self.run_skill({"image_url": "http://127.0.0.1/a.png"}))

    def test_bad_input_and_the_wrong_person_are_refused(self):
        import base64

        self.assertIn("more_info_needed", self.run_skill({}))
        self.assertIn("error", self.run_skill({"image_data": "not a picture!"}))
        self.assertIn("error", self.run_skill({"image_data": base64.b64encode(b"x" * (8 * 1024 * 1024 + 10)).decode()}))
        refused = self.run_skill({"image_data": base64.b64encode(_png()).decode()}, user=self.outsider)
        self.assertNotEqual(refused.get("ok"), True, refused)


class RoundFiveSiteTests(ClubSiteCase):
    """The fifth round: the library page, charts, buttons, the account note, the member card, pictures, columns."""

    def setUp(self):
        super().setUp()
        self.editor = Client()
        self.editor.force_login(self.admin)

    def _article(self, title, visibility="web", club=True):
        from auctions.models import Document

        return Document.objects.create(
            club=self.club if club else None,
            title=title,
            original_name=f"{title}.pdf",
            visibility=visibility,
            status=Document.READY,
        )

    def test_a_library_page_lists_the_clubs_public_articles_only(self):
        self._article("Keeping killifish")
        self._article("Members only notes", visibility="club")
        self._article("Someone else's", club=False)
        club_sites.save_page(self.site, self.admin, title="Library", path="library", body="", kind="library")
        page = self.get("/library/")
        self.assertContains(page, "Keeping killifish")
        self.assertNotContains(page, "Members only notes")
        self.assertNotContains(page, "Someone else's")
        # On a club's host an article's own page is under /a/.
        self.assertContains(page, 'href="/a/library/')

    def test_the_settings_page_nudges_toward_a_library_page_once(self):
        self.assertNotIn("Library", " ".join(note["text"] for note in club_sites.missing_pages(self.site)))
        self._article("One")
        self._article("Two")
        notes = [note for note in club_sites.missing_pages(self.site) if note["kind"] == "library"]
        self.assertEqual(notes[0]["text"], "You have 2 articles; add a Library page to show them.")
        add = self.editor.get(reverse("club_site_page_add", kwargs={"slug": self.club.slug}) + "?kind=library")
        self.assertContains(add, 'value="Library"')
        club_sites.save_page(self.site, self.admin, title="Library", path="library", body="", kind="library")
        self.assertFalse([note for note in club_sites.missing_pages(self.site) if note["kind"] == "library"])

    def test_the_breeder_award_page_draws_the_points_chart(self):
        ClubMember.objects.create(club=self.club, name="Top Breeder", bap_points=40, bap_points_ytd=10)
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=True)
        club_sites.save_page(self.site, self.admin, title="Awards", path="awards", body="", kind="bap")
        page = self.get("/awards/")
        self.assertContains(page, 'id="bap-chart-ytd"')
        self.assertContains(page, 'id="bap-chart-ytd-data"')
        self.assertContains(page, 'id="bap-chart-all"')
        self.assertContains(page, "js/bap_chart")
        self.assertContains(page, "js/club_site_awards")
        self.assertContains(page, "Year to date only")
        self.assertContains(page, "Top Breeder")
        # One award: no tabs. Culture counted apart, with points: a tab each.
        self.assertNotContains(page, "data-award-tab")
        Club.objects.filter(pk=self.club.pk).update(separate_cap=True)
        ClubMember.objects.filter(club=self.club, name="Top Breeder").update(culture_points=5)
        page = self.get("/awards/")
        self.assertContains(page, 'data-award-tab="culture"')
        self.assertContains(page, 'id="culture-chart-all"')
        # No culture points this year: the year-to-date side says so, rather than an empty chart.
        self.assertContains(page, "No points yet this year.")
        # Never an address in the legend: a member without a name is "A member".
        ClubMember.objects.create(club=self.club, email="nameless@example.com", bap_points=30)
        self.assertNotContains(self.get("/awards/"), "nameless@example.com")

    def test_the_chart_script_fits_a_phone(self):
        from pathlib import Path

        script = (Path(settings.BASE_DIR) / "auctions/static/js/bap_chart.js").read_text()
        for needle in ("maintainAspectRatio: false", "maxTicksLimit", "maxRotation: 0", "boxWidth"):
            self.assertIn(needle, script)

    def test_the_events_page_offers_a_new_auction_and_event_to_those_who_may(self):
        club_sites.save_page(self.site, self.admin, title="Events", path="whats-on", body="", kind="events")
        self.assertNotContains(self.get("/whats-on/"), "New event")
        page = self.get("/whats-on/", client=self.editor)
        self.assertContains(page, f'href="/a/clubs/{self.club.slug}/events/add/"')
        self.assertContains(page, "New event")
        self.assertContains(page, "has no upcoming auction")
        self.assertContains(page, f"/a/auctions/new/?club={self.club.slug}")
        member = Client()
        member.force_login(self.member)
        page = self.get("/whats-on/", client=member)
        self.assertNotContains(page, "New event")
        self.assertNotContains(page, "Create a new club auction")

    def test_announcements_come_before_the_page_text(self):
        from types import SimpleNamespace

        news = SimpleNamespace(sent_at=timezone.now(), text="Auction on Saturday")
        with mock.patch.object(club_sites, "home_announcements", return_value=[news]):
            html = self.get("/").content.decode()
        main = html[html.index("<main") :]
        self.assertLess(main.index("Auction on Saturday"), main.index("Hello fish"))

    def test_a_join_form_page_says_where_accounts_live_for_signed_out_visitors(self):
        from auctions.models import SiteForm

        Club.objects.filter(pk=self.club.pk).update(allow_joining=True)
        join = SiteForm.objects.create(site=self.site, kind=SiteForm.KIND_JOIN, title="Join us")
        club_sites.save_page(self.site, self.admin, title="Join", path="join-us", body="", form=join)
        contact = SiteForm.objects.create(site=self.site, kind=SiteForm.KIND_CONTACT, title="Write to us")
        club_sites.save_page(self.site, self.admin, title="Contact", path="contact", body="", form=contact)
        note = f"{self.club.name} uses {DOMAIN} for accounts."
        self.assertContains(self.get("/join-us/"), note)
        self.assertNotContains(self.get("/join-us/", client=self.editor), note)
        # A contact form never asks anyone to sign in, so it doesn't say where accounts live.
        self.assertNotContains(self.get("/contact/"), note)
        self.assertContains(self.get("/a/login/"), note)

    def test_the_member_card_is_in_the_club_websites_look_with_a_barcode_on_the_main_site(self):
        from django.urls import set_urlconf

        club = Club.objects.get(pk=self.club.pk)
        member = ClubMember.objects.get(club=club, user=self.member)
        member.membership_number = 4242
        member.save()
        Club.objects.filter(pk=club.pk).update(show_member_barcode=True)
        client = Client()
        client.force_login(self.member)
        card = self.get(f"/a/clubs/{club.slug}/member/{member.uuid}/", client=client)
        self.assertEqual(card.status_code, 200)
        self.assertContains(card, 'class="site-header"')
        # The website's menu is the menu: no club sidebar beside the card.
        self.assertNotContains(card, "clubSidebar")
        self.assertContains(card, f"/clubs/{club.url_key}/barcode/4242/")
        self.assertNotContains(card, f"/a/clubs/{club.url_key}/barcode")
        set_urlconf("auctions.club_site_urls")
        try:
            link = ClubMember.objects.get(pk=member.pk).barcode_image_link
        finally:
            set_urlconf(None)
        self.assertEqual(link, f"https://{link.split('/')[2]}/clubs/{club.url_key}/barcode/4242/")

    def test_pictures_keep_their_shape(self):
        body = '<p><img src="/media/django-summernote/fish.jpg" width="300" height="900" style="height: 800px; width: 300px"></p>'
        cleaned = club_sites.clean_body(body)
        self.assertIn("width:300px", cleaned.replace(" ", ""))
        self.assertNotIn("height", cleaned)

    def test_columns_survive_cleaning_and_the_editor_can_add_them(self):
        from pathlib import Path

        cleaned = club_sites.clean_body(
            '<div class="site-columns evil"><div><p>One</p></div><div><p>Two</p></div></div>'
        )
        self.assertIn('class="site-columns"', cleaned)
        self.assertNotIn("evil", cleaned)
        script = (Path(settings.BASE_DIR) / "auctions/static/js/club_site_edit.js").read_text()
        self.assertIn("site-columns", script)
        css = (Path(settings.BASE_DIR) / "auctions/static/css/club_site.css").read_text()
        self.assertIn(".site-columns", css)

    def test_the_current_auction_can_be_a_menu_link(self):
        address = club_sites.current_auction_address(self.club)
        self.assertEqual(address, f"/a/clubs/{self.club.slug}/auction/")
        dialog = self.editor.get(f"/a/clubs/{self.club.slug}/site/dialog/link/", HTTP_HOST=self.host)
        self.assertContains(dialog, f'value="{address}"')
        self.assertContains(dialog, "Current auction")
        from auctions.models import SiteMenuLink

        SiteMenuLink.objects.create(site=self.site, label="Auction", url=address, menu_order=5)
        # No auction at all: the link is left out; the club's page is where it would have gone.
        self.assertNotIn(address, [item["url"] for item in club_sites.menu(self.site)])
        with mock.patch.object(club_sites, "current_auction", return_value=object()):
            self.assertIn(address, [item["url"] for item in club_sites.menu(self.site)])
        self.assertRedirects(
            self.get(address, client=self.editor), f"/a/clubs/{self.club.slug}/", fetch_redirect_response=False
        )


class CanonicalAddressTests(ClubSiteCase):
    """Every page names one address to index: this site's pages on the main domain, a club's own on its host."""

    def _canonicals(self, response):
        import re

        return re.findall(r'<link rel="canonical" href="([^"]*)"', response.content.decode())

    def test_a_page_of_this_site_seen_on_a_club_host_points_at_the_main_site(self):
        response = self.get("/a/help/")
        self.assertEqual(self._canonicals(response), [f"https://{DOMAIN}/help/"])

    def test_a_help_guide_on_the_club_host_ignores_the_query(self):
        from auctions import help_guides

        guide = next(g for g in help_guides.GUIDES.values() if g.shown)
        response = self.get(f"/a{guide.url}?auction=x")
        self.assertEqual(self._canonicals(response), [f"https://{DOMAIN}{guide.url}"])

    def test_the_main_host_is_https_without_www_or_query(self):
        response = self.client.get("/help/?x=1")
        self.assertEqual(self._canonicals(response), [f"https://{DOMAIN}/help/"])

    def test_the_clubs_own_page_still_points_at_its_host(self):
        club_sites.save_page(self.site, self.admin, title="About", path="about", body="<p>Hi</p>")
        self.assertEqual(self._canonicals(self.get("/about/")), [f"https://{self.host}/about/"])

    def test_the_main_sitemap_lists_main_domain_addresses_only(self):
        response = self.client.get("/sitemap.xml")
        self.assertContains(response, f"<loc>https://{DOMAIN}/help/</loc>")
        self.assertNotContains(response, "<loc>http://")


class PaletteContrastTests(TestCase):
    """Whatever colours a club picks, every pair the site draws with reads (WCAG AA). The browser check
    of what is actually drawn is tests_selenium.ClubSiteContrastTests."""

    def test_every_pair_reads_for_any_colour_on_any_theme(self):
        import itertools

        steps = ("00", "33", "77", "99", "cc", "ff")
        colours = ["#" + "".join(rgb) for rgb in itertools.product(steps, repeat=3)] + ["#777777", "#e07a1f", "#fff3a0"]
        for theme, _ in ClubSite.THEME_CHOICES:
            for colour in colours:
                site = ClubSite(theme=theme, primary_color=colour, accent_color=colour)
                for kind in club_sites.BUTTON_KINDS[1:]:
                    setattr(site, f"{kind}_color", colour)
                page = club_sites.THEME_BACKGROUNDS[theme]
                panel = club_sites.PANEL_BACKGROUNDS[theme]
                pairs = [(club_sites.link_color(site), page), (club_sites.link_color(site), panel)]
                pairs.append((club_sites.text_on(site.primary_color), site.primary_color))
                for c in club_sites.palette(site).values():
                    pairs += [
                        (c["on"], c["fill"]),
                        (c["on_hover"], c["hover"]),
                        (c["text"], page),
                        (c["text"], panel),
                        (c["on_tint"], c["tint"]),
                    ]
                for text, background in pairs:
                    self.assertGreaterEqual(
                        club_sites.contrast(text, background), 4.5, f"{theme} {colour}: {text} on {background}"
                    )

    def test_a_default_button_colour_is_kept_blank_and_follows_the_theme(self):
        from auctions.club_site_forms import ClubSiteForm

        club = Club.objects.create(name=_label(), site_enabled=True)
        site = ClubSite.objects.create(club=club, subdomain=_label())
        data = {
            "theme": "dark",
            "primary_color": "#1f5f8b",
            "accent_color": "#e07a1f",
            "home_announcements": 1,
            "events_upcoming": 10,
            "events_past": 0,
            "subdomain": site.subdomain,
            "secondary_color": club_sites.BUTTON_DEFAULTS["secondary"],
            "success_color": "#123456",
            "info_color": "",
            "warning_color": "not a colour",
            "danger_color": "",
        }
        form = ClubSiteForm(data, instance=site)
        self.assertFalse(form.is_valid())
        self.assertIn("warning_color", form.errors)
        data["warning_color"] = ""
        form = ClubSiteForm(data, instance=site)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        site.refresh_from_db()
        self.assertEqual((site.secondary_color, site.success_color), ("", "#123456"))
        self.assertEqual(club_sites.button_colors(site)["secondary"], club_sites.BUTTON_DEFAULTS_DARK["secondary"])
        self.assertIn(".btn-success { --bs-btn-color: #ffffff; --bs-btn-bg: #123456", club_sites.palette_css(site))


class RoundFiveHeaderAndShareTests(ClubSiteCase):
    def test_the_short_name_is_set_on_the_general_page_and_the_header_carries_it(self):
        from auctions.forms import ClubEditForm

        form = ClubEditForm(instance=self.club)
        self.assertEqual(form.fields["abbreviation"].label, "Short name")
        Club.objects.filter(pk=self.club.pk).update(abbreviation="TC")
        page = self.get("/").content.decode()
        self.assertIn('data-short="TC"', page)
        self.assertNotIn("data-short-name-note", page)
        editor = Client()
        editor.force_login(self.admin)
        own = self.get("/", client=editor).content.decode()
        self.assertIn(f'href="/a/clubs/{self.club.slug}/edit/#id_abbreviation" data-short-name-note hidden', own)
        # A website-only editor can't open the club's General page, so gets no link to it.
        web_only = User.objects.create_user(username=_label(), password="pw", email="sn@example.com")
        ClubMember.objects.create(club=self.club, user=web_only, permission_edit_website=True)
        volunteer = Client()
        volunteer.force_login(web_only)
        page = self.get("/", client=volunteer).content.decode()
        self.assertIn("site-tools", page)
        self.assertNotIn("data-short-name-note", page)

    def test_a_shared_auction_link_starts_at_the_clubs_website(self):
        from django.contrib.sites.models import Site

        self.assertEqual(club_sites.share_origin(self.club), club_sites.site_url(self.site).rstrip("/") + "/a")
        other = Club.objects.create(name=_label())
        self.assertEqual(club_sites.share_origin(other), f"https://{Site.objects.get_current().domain}")
        self.assertEqual(club_sites.share_origin(None), f"https://{Site.objects.get_current().domain}")


class RoundFiveReviewTests(ClubSiteCase):
    def test_shared_paths_are_open_to_link_previews_and_the_rest_of_the_app_is_not(self):
        robots = self.get("/robots.txt").content.decode()
        self.assertIn("Allow: /a/auctions/", robots)
        self.assertIn("Disallow: /a/", robots)

    def test_a_domain_that_went_elsewhere_is_not_shared(self):
        from auctions.models import ClubSiteDomain

        ClubSiteDomain.objects.create(site=self.site, hostname="club.example.org", verified=True, is_primary=True)
        with mock.patch("auctions.club_domains.points_here", return_value=False):
            self.assertIn(f"{self.site.subdomain}.{DOMAIN}/a", club_sites.share_origin(self.club))
        with mock.patch("auctions.club_domains.points_here", return_value=True):
            self.assertIn("club.example.org/a", club_sites.share_origin(self.club))

    def test_alerts_that_say_text_dark_still_read_on_dark_themes(self):
        self.site.theme = "dark"
        css = club_sites.palette_css(self.site)
        self.assertIn(".alert-warning.text-dark", css)

    def test_page_ids_cannot_take_the_charts_or_the_tools(self):
        from auctions.html_sanitize import sanitize_summernote_html

        html = sanitize_summernote_html(
            '<p id="bap-chart-1-data">x</p><div id="clubSidebar">y</div><p id="meetings">z</p>', keep_ids=True
        )
        self.assertNotIn("bap-chart", html)
        self.assertNotIn("clubSidebar", html)
        self.assertIn('id="meetings"', html)


class SupportProofTests(ClubSiteCase):
    """The problems a club would otherwise write in about, said where they happen."""

    def setUp(self):
        super().setUp()
        self.editor = Client()
        self.editor.force_login(self.admin)

    def test_a_form_says_what_elsewhere_stops_it_working(self):
        from auctions import site_forms
        from auctions.models import SiteForm

        join = SiteForm.objects.create(site=self.site, title="Join us", kind="join")
        contact = SiteForm.objects.create(site=self.site, title="Contact", kind="contact")
        mailing = SiteForm.objects.create(site=self.site, title="News", kind="mailing")
        self.assertIn("Joining is turned off", site_forms.warnings(join)[0][0])
        self.assertIn("Mailchimp or Brevo", site_forms.warnings(mailing)[0][0])
        listing = self.editor.get(reverse("club_site_forms", kwargs={"slug": self.club.slug}))
        self.assertContains(listing, "Joining is turned off")
        self.assertContains(listing, reverse("club_edit", kwargs={"slug": self.club.slug}))
        edit = self.editor.get(reverse("club_site_form_edit", kwargs={"slug": self.club.slug, "pk": mailing.pk}))
        self.assertContains(edit, "Mailchimp or Brevo")
        self.assertEqual(site_forms.warnings(contact), [])
        Club.objects.filter(pk=self.club.pk).update(allow_joining=True)
        join.refresh_from_db()
        self.assertEqual(site_forms.warnings(join), [])

    def test_a_form_not_on_a_page_can_start_one(self):
        from auctions.models import SiteForm

        site_form = SiteForm.objects.create(site=self.site, title="Spring Swap Sign-up", kind="contact")
        add = reverse("club_site_page_add", kwargs={"slug": self.club.slug})
        self.assertContains(
            self.editor.get(reverse("club_site_forms", kwargs={"slug": self.club.slug})), f"{add}?form={site_form.pk}"
        )
        form = self.editor.get(add, {"form": site_form.pk}).context["form"]
        self.assertEqual(form.initial["path"], "spring-swap-sign-up")
        self.assertEqual(form.initial["form"], site_form)
        # Another club's form is never offered.
        other = ClubSite.objects.create(club=Club.objects.create(name=_label(), site_enabled=True), subdomain=_label())
        theirs = SiteForm.objects.create(site=other, title="Theirs", kind="contact")
        self.assertNotIn("form", self.editor.get(add, {"form": theirs.pk}).context["form"].initial)
        self.assertEqual(self.editor.get(add, {"form": "²"}).status_code, 200)

    def test_a_stale_sign_in_without_cookies_says_so(self):
        response = self.get("/sso/callback/?state=x&code=y", client=Client())
        self.assertContains(response, "cookies", status_code=400)


class JoinAndMembersTests(SkillTests):
    """Join goes to the club's own join page, and knows who's in already."""

    def setUp(self):
        super().setUp()
        from auctions.models import SiteForm

        Club.objects.filter(pk=self.club.pk).update(allow_joining=True, enable_membership=True)
        self.club.refresh_from_db()
        self.form = SiteForm.objects.create(site=self.site, title="Join", kind="join")
        self.join = club_sites.save_page(self.site, self.admin, title="Join", path="join", body="", form=self.form)
        number = uuid.uuid4().int
        self.address = f"10.{number % 250}.{number // 250 % 250}.{number // 62500 % 250}"

    def home_join(self, user=None):
        client = Client()
        if user:
            client.force_login(user)
        return self.get("/", client=client).context.get("join_url")

    def test_home_join_goes_to_the_sites_join_page_and_not_for_members(self):
        self.assertEqual(self.home_join(), "/join/")
        self.assertEqual(self.home_join(self.outsider), "/join/")
        self.assertEqual(self.home_join(self.member), "")
        # A closed form, a draft page or joining turned off: the club page's Join instead.
        self.form.is_open = False
        self.form.save()
        club_page = "/a" + reverse("club_detail", kwargs={"slug": self.club.slug})
        self.assertEqual(self.home_join(), club_page)
        self.form.is_open = True
        self.form.save()
        Club.objects.filter(pk=self.club.pk).update(allow_joining=False)
        self.assertEqual(self.home_join(), club_page)
        Club.objects.filter(pk=self.club.pk).update(enable_membership=False)
        self.assertEqual(self.home_join(), "")

    def test_a_member_sees_their_membership_not_the_form(self):
        client = Client()
        client.force_login(self.member)
        page = self.get("/join/", client=client)
        self.assertContains(page, "You're a member")
        self.assertContains(page, "Your membership")
        self.assertNotContains(page, 'name="email"')
        self.assertNotContains(page, "Sign in")
        # Even with self-joining off, a member still sees where they stand.
        Club.objects.filter(pk=self.club.pk).update(allow_joining=False)
        self.assertNotContains(self.get("/join/", client=client), "taking new members")
        # In a club that charges dues, someone who never paid isn't told they're a member.
        Club.objects.filter(pk=self.club.pk).update(membership_system="january_first", membership_annual_fee=10)
        self.assertContains(self.get("/join/", client=client), "dues are due")

    def test_joining_signed_in_asks_no_name_or_email_and_tells_the_club_once(self):
        from post_office.models import Email

        from auctions.models import ClubMember, SiteFormSubmission

        Club.objects.filter(pk=self.club.pk).update(contact_email="board@example.com")
        self.form.notify = "board@example.com"
        self.form.save()
        client = Client()
        client.force_login(self.outsider)
        page = self.get("/join/", client=client)
        self.assertNotContains(page, 'name="email"')
        self.assertNotContains(page, "Sign in")
        # No name on the account: asked for it, rather than putting the username on the member list.
        self.assertContains(page, 'name="name"')
        self.outsider.first_name, self.outsider.last_name = "Pat", "Smith"
        self.outsider.save()
        self.assertNotContains(self.get("/join/", client=client), 'name="name"')
        before = Email.objects.filter(to=["board@example.com"]).count()
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post("/join/", {}, HTTP_HOST=self.host, REMOTE_ADDR=self.address)
        self.assertEqual(response.status_code, 302)
        answer = SiteFormSubmission.objects.get(form=self.form)
        self.assertEqual(answer.email, "o@example.com")
        self.assertEqual(answer.member, ClubMember.objects.get(club=self.club, user=self.outsider))
        sent = Email.objects.filter(to=["board@example.com"])
        self.assertEqual(sent.count(), before + 1)
        self.assertIn("member list", sent.latest("pk").message)

    def test_the_form_editor_can_add_a_question(self):
        editor = Client()
        editor.force_login(self.admin)
        page = editor.get(reverse("club_site_form_edit", kwargs={"slug": self.club.slug, "pk": self.form.pk}))
        self.assertContains(page, "data-add-question")
        self.assertContains(page, "fields-__prefix__-label")

    def test_the_library_lists_by_year_with_author(self):
        from auctions.documents.models import Document

        old = Document.objects.create(
            club=self.club,
            title="Old one",
            author="A. Writer",
            year=1999,
            visibility="web",
            status=Document.READY,
            original_name="old.pdf",
        )
        new = Document.objects.create(
            club=self.club,
            title="New one",
            author="B. Writer",
            year=2020,
            visibility="web",
            status=Document.READY,
            original_name="new.pdf",
        )
        self.assertEqual(list(club_sites.public_articles(self.club)), [new, old])
        page = club_sites.save_page(self.site, self.admin, title="Articles", path="articles", body="", kind="library")
        response = self.get(club_sites.page_url(page.path))
        self.assertContains(response, "A. Writer, 1999")

    def test_mcp_says_what_a_page_shows_and_how_many_posts(self):
        self.assertEqual(self.run_skill("read_site_page", {"page": "/join/"})["shows"], "page")
        self.assertEqual(self.run_skill("club_site", {})["post_count"], 0)


class JoinByEmailTests(ClubSiteCase):
    """A club taking new members here: a newcomer only confirms their email; an account joins in a click."""

    def setUp(self):
        super().setUp()
        from auctions.models import SiteForm, SiteFormField

        Club.objects.filter(pk=self.club.pk).update(allow_joining=True, enable_membership=True)
        self.club.refresh_from_db()
        self.form = SiteForm.objects.create(site=self.site, title="Join", kind="join")
        SiteFormField.objects.create(form=self.form, label="Tanks", kind="text", required=True)
        club_sites.save_page(self.site, self.admin, title="Join", path="join", body="", form=self.form)
        number = uuid.uuid4().int
        self.address = f"10.{number % 250}.{number // 250 % 250}.{number // 62500 % 250}"

    def ask(self, email, client):
        import re

        from post_office.models import Email

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                "/join/", {"name": "Pat Smith", "email": email}, HTTP_HOST=self.host, REMOTE_ADDR=self.address
            )
        self.assertEqual(response.status_code, 302)
        message = Email.objects.filter(to=[email]).latest("pk")
        self.assertIn(self.club.name, message.subject)
        return urlsplit(re.search(r"https?://\S+", message.message).group(0)).path

    def test_a_newcomer_joins_by_confirming_their_email(self):
        from allauth.account.models import EmailAddress

        from auctions.models import ClubMember

        client = Client()
        self.assertContains(self.get(f"/join/?sent={self.form.pk}", client=client), "Check your email")
        link = self.ask("new.person@example.com", client)
        # Asking makes no account; opening the link (a mail scanner) joins nobody.
        self.assertFalse(User.objects.filter(email="new.person@example.com").exists())
        self.assertContains(self.get(link, client=client), "Confirm")
        self.assertFalse(User.objects.filter(email="new.person@example.com").exists())
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(link, HTTP_HOST=self.host)
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(email="new.person@example.com")
        self.assertEqual(user.get_full_name(), "Pat Smith")
        self.assertTrue(EmailAddress.objects.get(user=user).verified)
        member = ClubMember.objects.get(club=self.club, user=user)
        self.assertEqual(member.source, "website")
        self.assertContains(self.get(response["Location"], client=client), "Welcome to the club")
        # A second tap by the person it signed in just carries on.
        self.assertEqual(client.post(link, HTTP_HOST=self.host).status_code, 302)
        # Good once: the same link again signs nobody in.
        other = Client()
        self.assertContains(other.post(link, HTTP_HOST=self.host), "used already")
        self.assertNotIn("_auth_user_id", other.session)

    def test_the_link_signs_in_to_an_account_the_address_already_has(self):
        from allauth.account.models import EmailAddress

        from auctions.models import ClubMember

        client = Client()
        link = self.ask("o@example.com", client)
        EmailAddress.objects.create(user=self.outsider, email="o@example.com", verified=True, primary=True)
        client.post(link, HTTP_HOST=self.host)
        self.assertEqual(int(client.session["_auth_user_id"]), self.outsider.pk)
        self.assertTrue(ClubMember.objects.filter(club=self.club, user=self.outsider).exists())
        self.assertEqual(User.objects.filter(email="o@example.com").count(), 1)

    def test_a_signed_in_person_joins_in_one_click(self):
        from auctions.models import ClubMember

        client = Client()
        client.force_login(self.outsider)
        with self.captureOnCommitCallbacks(execute=True):
            response = client.post("/join/", {"name": ""}, HTTP_HOST=self.host, REMOTE_ADDR=self.address)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(ClubMember.objects.filter(club=self.club, user=self.outsider).exists())

    def test_a_mailing_link_cant_join_anyone(self):
        from django.core import signing

        from auctions import site_forms
        from auctions.models import SiteFormSubmission

        answer = SiteFormSubmission.objects.create(form=self.form, name="", email="x@example.com", answers=[])
        forged = signing.dumps(answer.pk, salt=site_forms.CONFIRM_SALT)
        self.assertIsNone(site_forms.confirm(forged))

    def test_members_arent_offered_join_but_editors_still_see_it(self):
        member = Client()
        member.force_login(self.member)
        self.site.menu_links.create(label="Become a member", url="/join/", place="footer")
        SitePage.objects.filter(site=self.site, path="join").update(show_in_menu=True)
        chrome = self.get("/", client=member).context
        self.assertNotIn("/join/", [item["url"] for item in chrome["menu"]])
        self.assertNotIn("/join/", [link["url"] for link in chrome["footer_links"]])
        visitor = self.get("/", client=Client()).context
        self.assertIn("/join/", [item["url"] for item in visitor["menu"]])
        self.assertIn("/join/", [link["url"] for link in visitor["footer_links"]])

    def test_home_page_puts_join_and_coming_up_first_and_boxes_announcements(self):
        html = self.get("/", client=Client()).content.decode()
        self.assertLess(html.index("Join the club"), html.index("data-edit-body"))

    def test_a_link_never_swaps_the_account_a_browser_is_signed_in_to(self):
        from auctions.models import ClubMember

        link = self.ask("someone.else@example.com", Client())
        signed_in = Client()
        signed_in.force_login(self.outsider)
        self.assertContains(signed_in.post(link, HTTP_HOST=self.host), "another account")
        self.assertEqual(int(signed_in.session["_auth_user_id"]), self.outsider.pk)
        self.assertFalse(User.objects.filter(email="someone.else@example.com").exists())
        # Not used up: the address's owner can still follow it.
        fresh = Client()
        self.assertEqual(fresh.post(link, HTTP_HOST=self.host).status_code, 302)
        self.assertTrue(ClubMember.objects.filter(club=self.club, user__email="someone.else@example.com").exists())

    def test_a_join_form_on_the_home_page_keeps_home_in_the_menu(self):
        from auctions.models import SitePage

        SitePage.objects.filter(pk=self.home.pk).update(form=self.form)
        self.assertNotIn("/", club_sites.join_paths(self.site))
        self.assertIn("/join", club_sites.join_paths(self.site))


class LayoutSettingsTests(SkillTests):
    """How a club's pages are laid out is a setting, live once saved: common ones in the editor, rare ones over MCP."""

    def test_the_home_page_block_moves_and_its_buttons_go(self):
        Club.objects.filter(pk=self.club.pk).update(enable_membership=True)
        html = self.get("/", client=Client()).content.decode()
        self.assertLess(html.index("Join the club"), html.index("data-edit-body"))
        result = self.run_skill("set_club_site", {"home_events_first": False})
        self.assertNotIn("error", result, result)
        html = self.get("/", client=Client()).content.decode()
        self.assertGreater(html.index("Join the club"), html.index("data-edit-body"))
        self.run_skill("set_club_site", {"home_buttons": False})
        self.assertNotContains(self.get("/", client=Client()), "Join the club")
        self.site.refresh_from_db()
        self.assertFalse(self.site.home_events_first)

    def test_the_editor_shows_the_common_ones_only(self):
        editor = Client()
        editor.force_login(self.admin)
        page = editor.get(reverse("club_site_theme", kwargs={"slug": self.club.slug}))
        for shown in ("home_events", "home_events_first", "home_buttons"):
            self.assertContains(page, f'name="{shown}"')
        for hidden in ("lists_first", "page_titles", "footer_copyright", "announcement_dates", "header_name"):
            self.assertNotContains(page, f'name="{hidden}"')

    def test_the_rare_ones_over_mcp(self):
        about = club_sites.save_page(self.site, self.admin, title="About us", path="about", body="<p>Hi</p>")
        result = self.run_skill(
            "set_club_site",
            {"page_titles": False, "footer_copyright": False, "footer_text": "A non-profit club.", "home_events": 0},
        )
        self.assertNotIn("error", result, result)
        html = self.get(club_sites.page_url(about.path), client=Client()).content.decode()
        self.assertIn('class="visually-hidden">About us</h1>', html)
        self.assertNotIn("&copy;", html)
        self.assertIn("A non-profit club.", html)
        layout = self.run_skill("club_site", {})["layout"]
        self.assertFalse(layout["page_titles"])
        self.assertEqual(layout["home_events"], 0)
        self.assertTrue(ClubHistory.objects.filter(club=self.club, action__contains="page titles").exists())
        # Saying nothing about one leaves it as it was.
        self.run_skill("set_club_site", {"theme": "dark"})
        self.site.refresh_from_db()
        self.assertFalse(self.site.page_titles)
        self.assertTrue(self.site.home_buttons)

    def test_a_theme_page_from_before_keeps_the_home_page_as_it_was(self):
        from auctions.club_site_forms import ClubSiteForm

        data = {name: getattr(self.site, name) for name in ClubSiteForm.Meta.fields}
        data = {k: v for k, v in data.items() if k not in ("home_events", "home_events_first", "home_buttons")}
        form = ClubSiteForm(data, instance=self.site)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.site.refresh_from_db()
        self.assertTrue(self.site.home_events_first and self.site.home_buttons)


@isolated_cache("club-links-in-email")
class ClubLinksInEmailTests(ClubSiteCase):
    """Emails about a club with a live website, and its lot labels, use the club's address."""

    def setUp(self):
        super().setUp()
        cache.clear()  # this class's own cache (isolated_cache), so a QR host from another test can't stick
        self.base = club_sites.site_url(self.site).rstrip("/")

    def test_links_to_this_site_move_onto_the_clubs_website(self):
        html = (
            f'<a href="https://{DOMAIN}/">home</a> <a href="https://www.{DOMAIN}/auctions/spring/?x=1">a</a> '
            f'<img src="https://{DOMAIN}/static/icon.png"> <a href="https://{DOMAIN}/login/">in</a> '
            f"https://{DOMAIN}.example.net/ https://{DOMAIN}/lots/5/."
        )
        out = club_sites.on_club_site(html, self.site)
        self.assertIn(f'href="{self.base}/"', out)
        self.assertIn(f'href="{self.base}/a/auctions/spring/?x=1"', out)
        # Files and account pages stay here; another host that merely starts with ours is left alone.
        self.assertIn(f"https://{DOMAIN}/static/icon.png", out)
        self.assertIn(f"https://{DOMAIN}/login/", out)
        self.assertIn(f"https://{DOMAIN}.example.net/", out)
        self.assertIn(f"{self.base}/a/lots/5/.", out)

    def test_an_email_about_the_club_names_the_club_and_links_to_its_website(self):
        from django.template import Context, Template

        source = (
            '{% extends "email/base.html" %}{% block content %}'
            '<a href="https://{{ domain }}/auctions/x/">See it</a>{% endblock %}'
        )
        out = Template(source).render(Context({"club": self.club, "domain": DOMAIN, "unsubscribe": "tok"}))
        self.assertIn(f"{self.base}/a/auctions/x/", out)
        self.assertIn(f"{self.base}/a/unsubscribe/tok/", out)
        self.assertIn(f'href="{self.base}/"', out)
        self.assertNotIn("icon-footer.png", out)
        # Before the home page is published, nothing changes.
        SitePage.objects.filter(pk=self.home.pk).update(published=False)
        out = Template(source).render(Context({"club": self.club, "domain": DOMAIN}))
        self.assertIn(f"https://{DOMAIN}/auctions/x/", out)
        self.assertIn("icon-footer.png", out)

    def test_a_label_qr_code_names_the_clubs_subdomain_and_still_opens_the_lot(self):
        from auctions.models import Auction, Lot

        auction = Auction.objects.create(
            title="Spring",
            created_by=self.admin,
            club=self.club,
            is_online=False,
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        lot = Lot.objects.create(lot_name="Guppy", auction=auction, user=self.admin, quantity=1)
        self.assertEqual(lot.qr_code, f"https://{self.host}/qr/{lot.pk}/")
        response = self.get(f"/qr/{lot.pk}/")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], f"/a/qr/{lot.pk}/")
        no_club = Lot.objects.create(lot_name="Tetra", user=self.admin, quantity=1)
        self.assertNotIn(self.host, no_club.qr_code)

    def test_the_text_part_moves_too_and_every_stored_template_is_wrapped(self):
        from django.template import Context, Template
        from post_office.models import EmailTemplate

        unwrapped = [
            t.name
            for t in EmailTemplate.objects.all()
            if (t.content or "").strip() and not t.content.startswith("{% load email_tags %}{% club_links %}")
        ]
        self.assertEqual(unwrapped, [], "Wrap a new template's text part in {% club_links %}, as 0578 did.")
        text = "{% load email_tags %}{% club_links %}See https://{{ domain }}/lots/3/{% endclub_links %}"
        out = Template(text).render(Context({"club": self.club, "domain": DOMAIN}))
        self.assertEqual(out, f"See {self.base}/a/lots/3/")

    def test_a_qr_code_printed_on_the_club_host_keeps_the_path_the_app_reads(self):
        from django.urls import set_urlconf

        from auctions.models import Lot

        lot = Lot.objects.create(lot_name="Pleco", user=self.admin, quantity=1)
        set_urlconf("auctions.club_site_urls")
        try:
            self.assertTrue(lot.qr_code.endswith(f"/qr/{lot.pk}/"))
            self.assertNotIn("/a/qr/", lot.qr_code)
        finally:
            set_urlconf(None)


class ClubToolsTests(ClubSiteCase):
    """The club page's sidebar, as Club tools in the club website's menu, by permission."""

    def labels(self, user):
        return [label for group in club_sites.club_tools(user, self.club) for label, _url in group["links"]]

    def test_each_tool_shows_only_with_its_permission(self):
        self.assertEqual(club_sites.club_tools(self.member, self.club), [])
        self.assertEqual(club_sites.club_tools(self.outsider, self.club), [])
        admin = self.labels(self.admin)
        for label in ("Auctions and events", "Members", "Announcements", "Setup", "Club history"):
            self.assertIn(label, admin)
        ClubMember.objects.filter(club=self.club, user=self.member).update(permission_send_announcements=True)
        labels = self.labels(self.member)
        self.assertEqual(labels[:2], ["Auctions and events", "Announcements"])
        for label in ("Members", "Map", "Setup", "Club history", "Treasurer's report"):
            self.assertNotIn(label, labels)

    def test_the_menu_has_them_and_replaces_the_sidebar_on_the_club_host(self):
        self.client.force_login(self.admin)
        home = self.get("/")
        self.assertContains(home, "Club tools")
        self.assertContains(home, "/a/clubs/")
        page = self.get("/a" + reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")
        self.assertContains(page, "Club tools")
        self.assertNotContains(page, 'id="clubSidebar"')
        # Off the club host, the club page keeps its sidebar.
        self.assertContains(
            self.client.get(reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions"),
            'id="clubSidebar"',
        )
        self.client.force_login(self.member)
        self.assertNotContains(self.get("/"), "Club tools")

    def test_a_change_made_on_the_club_page_is_shown_there_not_lost_on_the_website(self):
        from django.contrib.messages import constants
        from django.contrib.messages.storage.base import Message
        from django.contrib.messages.storage.cookie import CookieStorage

        self.client.force_login(self.admin)
        url = reverse("club_detail", kwargs={"slug": self.club.slug})
        self.assertEqual(self.client.get(url).status_code, 302)
        storage = CookieStorage(RequestFactory().get("/"))
        self.client.cookies["messages"] = storage._encode([Message(constants.SUCCESS, "Saved the club.")])
        self.assertContains(self.client.get(url), "Saved the club.")

    def test_an_auction_page_on_the_club_host_keeps_its_own_sidebar(self):
        from auctions.models import Auction

        auction = Auction.objects.create(
            title="Spring swap",
            created_by=self.admin,
            club=self.club,
            is_online=False,
            date_start=timezone.now(),
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        self.client.force_login(self.admin)
        page = self.get("/a" + reverse("auction_main", kwargs={"slug": auction.slug}))
        self.assertContains(page, 'id="clubSidebar"')
        self.assertContains(page, "Club tools")
        # Library and the BAP lots waiting on the current auction are in Club tools too.
        Club.objects.filter(pk=self.club.pk).update(enable_breeder_award_program=True, current_auction=auction)
        self.club.refresh_from_db()
        urls = [url for group in club_sites.club_tools(self.admin, self.club) for _label, url in group["links"]]
        self.assertTrue(any("pending" in url for url in urls))


class ClubEventDetailsTests(ClubSiteCase):
    """An event's address, picture, Facebook and Discord links, wherever they are set and shown."""

    def _event(self, **fields):
        from auctions.models import ClubEvent

        defaults = {
            "club": self.club,
            "title": "Monthly meeting",
            "date_start": timezone.now() + datetime.timedelta(days=2),
        }
        return ClubEvent.objects.create(**{**defaults, **fields})

    def test_slugs_are_kept_unique_and_never_a_number(self):
        first = self._event()
        second = self._event()
        self.assertEqual((first.slug, second.slug), ("monthly-meeting", "monthly-meeting-2"))
        second.title = "Renamed"
        second.save()
        self.assertEqual(second.slug, "monthly-meeting-2")
        self.assertEqual(self._event(title="2027").slug, "event-2027")
        self.assertEqual(self._event(title="!!!").slug, "event")
        self.assertEqual(self._event(title="Fry_Swap").slug, "fry-swap")
        # Never the address of a page under the events page, which would be found first.
        club_sites.save_page(self.site, self.admin, title="Meetings", path="meetings", body="", kind="events")
        club_sites.save_page(self.site, self.admin, title="Photos", path="meetings/photos", body="")
        self.assertEqual(self._event(title="Photos").slug, "photos-2")
        other = self._event(club=Club.objects.create(name=_label()))
        self.assertEqual(other.slug, "monthly-meeting")

    def test_the_form_takes_only_a_facebook_address(self):
        from auctions.forms import ClubEventForm

        data = {
            "title": "Swap",
            "date_start": timezone.now() + datetime.timedelta(days=2),
            "location": "",
            "description": "",
        }
        for bad in (
            "https://evil.example/events/1",
            "javascript:alert(1)",
            "https://facebook.com.evil.example/events/1",
            "https://l.facebook.com/l.php?u=https://evil.example/",
            "https://www.facebook.com/somebody",
        ):
            form = ClubEventForm({**data, "facebook_event_url": bad})
            self.assertFalse(form.is_valid(), bad)
        form = ClubEventForm({**data, "facebook_event_url": "http://www.facebook.com/events/9/"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data["facebook_event_url"], "https://www.facebook.com/events/9/")

    def test_the_skill_sets_and_clears_the_facebook_event_and_picture(self):
        import base64
        import tempfile

        event = self._event()
        request = RequestFactory().post("/mcp/")
        request.user = self.admin
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            answer = palette_actions.update_club_event(
                request,
                {
                    "club": self.club.name,
                    "event": "Monthly",
                    "facebook_event": "https://www.facebook.com/events/42/",
                    "image_data": base64.b64encode(_png()).decode(),
                },
            )
            self.assertNotIn("error", answer, answer)
            event.refresh_from_db()
            self.assertEqual(event.facebook_event_url, "https://www.facebook.com/events/42/")
            self.assertTrue(event.image)
            # Changing something else leaves both alone.
            palette_actions.update_club_event(request, {"club": self.club.name, "event": "Monthly", "location": "Hall"})
            event.refresh_from_db()
            self.assertEqual(event.facebook_event_url, "https://www.facebook.com/events/42/")
            self.assertTrue(event.image)
            palette_actions.update_club_event(
                request,
                {"club": self.club.name, "event": "Monthly", "remove_facebook_event": True, "remove_image": True},
            )
            event.refresh_from_db()
            self.assertEqual(event.facebook_event_url, "")
            self.assertFalse(event.image)
        listed = palette_actions.list_club_events(request, {"club": self.club.name})
        self.assertTrue(listed["events"][0]["url"].startswith("http"))

    def test_discord_gets_the_picture(self):
        import tempfile

        from auctions import club_events, discord_events

        event = self._event()
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            club_events.set_image(event, _png())
            event.refresh_from_db()
            self.assertTrue(event.needs_discord_sync)
            payload = discord_events._event_payload(
                "x", event.date_start, event.effective_end, "here", image=club_events.image_data_uri(event)
            )
            self.assertTrue(payload["image"].startswith("data:image/"))
        self.assertNotIn(
            "image", discord_events._event_payload("x", event.date_start, event.effective_end, "here", creating=True)
        )
        # A patch without one takes the old cover off.
        self.assertIsNone(discord_events._event_payload("x", event.date_start, event.effective_end, "here")["image"])

    def test_the_events_embed_shows_pictures_when_asked(self):
        import tempfile

        from auctions import club_events

        event = self._event()
        url = reverse("club_events_embed", kwargs={"slug": self.club.url_key})
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            club_events.set_image(event, _png())
            self.assertNotContains(self.client.get(url + "?format=unstyledhtml"), "club-event-image")
            self.assertContains(self.client.get(url + "?format=unstyledhtml&images=1"), "club-event-image")
            self.assertTrue(self.client.get(url).json()["events"][0]["image"])
