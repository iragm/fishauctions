"""Every wall a person hits is recorded (:mod:`auctions.blockers`) and read back by ``user_blockers``."""

import json

from django import forms
from django.contrib.auth.models import AnonymousUser, User
from django.contrib.messages import constants
from django.contrib.sessions.backends.cache import SessionStore
from django.core.cache import cache
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseForbidden
from django.template import engines
from django.template.response import TemplateResponse
from django.test import Client, RequestFactory
from django.urls import reverse

from auctions import blockers, error_views
from auctions.friction_models import Blocker, FormFailure
from auctions.mcp import admin, admin_reports
from auctions.models import AuctionTOS
from auctions.test_support import isolated_cache
from auctions.tests import StandardTestCase

BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"
CRAWLER = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"


class NeedsAName(forms.Form):
    name = forms.CharField()


@isolated_cache("blockers")
class BlockerTestCase(StandardTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def request(self, path="/somewhere/", method="get", user=None, agent=BROWSER, **data):
        request = getattr(RequestFactory(), method)(path, data, HTTP_USER_AGENT=agent)
        request.user = user or AnonymousUser()
        request.session = SessionStore()
        request.session.save()
        return request


class RefusalTests(BlockerTestCase):
    def test_an_error_message_is_recorded_with_the_line_that_said_it(self):
        storage = blockers.RecordingMessageStorage(self.request(user=self.user))
        storage.add(constants.ERROR, "You can't do that here")
        row = Blocker.objects.get()
        self.assertEqual((row.kind, row.url, row.user), ("refusal", "/somewhere/", self.user))
        self.assertTrue(row.key.startswith("auctions/test_blockers.py:"), row.key)
        # Views fill names into the text, so only the line of code is kept.
        self.assertEqual(row.message, "")

    def test_success_and_warning_messages_are_not_blockers(self):
        storage = blockers.RecordingMessageStorage(self.request())
        storage.add(constants.SUCCESS, "Saved")
        storage.add(constants.WARNING, "Careful")
        self.assertFalse(Blocker.objects.exists())

    def test_the_same_wall_twice_in_an_hour_is_one_row(self):
        request = self.request(user=self.user)
        storage = blockers.RecordingMessageStorage(request)
        for _ in range(3):
            storage.add(constants.ERROR, "No")
        self.assertEqual(Blocker.objects.count(), 1)

    def test_crawlers_static_and_admin_paths_are_skipped(self):
        for request in (
            self.request(agent=CRAWLER),
            self.request(path="/static/x.js"),
            self.request(path="/admin/auctions/"),
            self.request(path="/mcp/"),
        ):
            blockers.RecordingMessageStorage(request).add(constants.ERROR, "No")
        self.assertFalse(Blocker.objects.exists())

    def test_a_real_view_records_through_the_settings(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("support"))
        self.assertIsInstance(response.wsgi_request._messages, blockers.RecordingMessageStorage)


class ForbiddenTests(BlockerTestCase):
    def test_a_403_response_is_recorded(self):
        request = self.request(path="/auctions/x/edit/")
        blockers.BlockerMiddleware(lambda r: HttpResponseForbidden())(request)
        row = Blocker.objects.get()
        self.assertEqual((row.kind, row.key), ("forbidden", "403"))

    def test_other_responses_are_not(self):
        blockers.BlockerMiddleware(lambda r: HttpResponse())(self.request())
        self.assertFalse(Blocker.objects.exists())

    def test_permission_denied_names_where_it_was_raised(self):
        request = self.request()
        denied = PermissionDenied("Only the auction's admins")
        try:
            raise denied
        except PermissionDenied:
            pass
        blockers.BlockerMiddleware(lambda r: error_views.error_403(r, denied))(request)
        row = Blocker.objects.get()
        self.assertTrue(row.key.startswith("permission denied at auctions/test_blockers.py:"), row.key)
        self.assertEqual(row.message, "")

    def test_a_csrf_failure_says_so(self):
        client = Client(enforce_csrf_checks=True, HTTP_USER_AGENT=BROWSER)
        response = client.post(reverse("support"), {"message": "hello"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(Blocker.objects.get().key, "csrf")


class FormRejectTests(BlockerTestCase):
    def response(self, request, form):
        template = engines["django"].from_string("{{ form }}")
        return TemplateResponse(request, template, {"form": form})

    def test_a_rejected_form_without_the_mixin_is_recorded(self):
        request = self.request(method="post", path="/clubs/x/thing/")
        form = NeedsAName({})
        form.is_valid()
        blockers.BlockerMiddleware(None).process_template_response(request, self.response(request, form))
        row = FormFailure.objects.get()
        self.assertEqual(
            (row.form_name, row.field_errors, row.url), ("NeedsAName", {"name": ["required"]}, "/clubs/x/thing/")
        )

    def test_not_twice_when_the_mixin_already_did(self):
        request = self.request(method="post")
        request.form_failure_recorded = True
        form = NeedsAName({})
        form.is_valid()
        blockers.BlockerMiddleware(None).process_template_response(request, self.response(request, form))
        self.assertFalse(FormFailure.objects.exists())

    def test_a_form_the_view_never_validated_is_left_alone(self):
        request = self.request(method="post")
        form = NeedsAName({})
        blockers.BlockerMiddleware(None).process_template_response(request, self.response(request, form))
        self.assertIsNone(form._errors)
        self.assertFalse(FormFailure.objects.exists())

    def test_a_run_counts_up_and_stops_at_the_cap(self):
        for _ in range(12):
            request = self.request(method="post", user=self.user)
            form = NeedsAName({})
            form.is_valid()
            blockers.BlockerMiddleware(None).process_template_response(request, self.response(request, form))
        self.assertEqual(
            list(FormFailure.objects.order_by("attempt").values_list("attempt", flat=True)), list(range(1, 11))
        )

    def test_a_valid_form_or_a_get_is_not_a_rejection(self):
        post = self.request(method="post")
        valid = NeedsAName({"name": "x"})
        valid.is_valid()
        blockers.BlockerMiddleware(None).process_template_response(post, self.response(post, valid))
        get = self.request()
        invalid = NeedsAName({})
        invalid.is_valid()
        blockers.BlockerMiddleware(None).process_template_response(get, self.response(get, invalid))
        self.assertFalse(FormFailure.objects.exists())


class SupportTests(BlockerTestCase):
    def test_a_support_message_is_recorded(self):
        self.client.force_login(self.user)
        self.client.post(reverse("support"), {"message": "I can't find my invoice"})
        row = Blocker.objects.get(kind="support")
        self.assertEqual(row.message, "I can't find my invoice")

    def test_the_honeypot_is_not(self):
        self.client.force_login(self.user)
        self.client.post(reverse("support"), {"message": "buy now", "website": "spam.example"})
        self.assertFalse(Blocker.objects.filter(kind="support").exists())


class ScriptErrorTests(BlockerTestCase):
    def post(self, **data):
        return self.client.post(reverse("script_error"), data, HTTP_USER_AGENT=BROWSER)

    def test_our_own_script_is_recorded(self):
        response = self.post(
            message="x is undefined", source="http://testserver/static/js/a.js?v=2", line=12, url="/lots/5/"
        )
        self.assertEqual(response.status_code, 204)
        row = Blocker.objects.get()
        self.assertEqual(
            (row.kind, row.key, row.url, row.message), ("script", "/static/js/a.js:12", "/lots/5/", "x is undefined")
        )

    def test_extensions_and_other_sites_are_not(self):
        self.post(message="boom", source="chrome-extension://abc/content.js", line=1)
        self.post(message="Script error.", source="https://ads.example.com/x.js", line=0)
        self.post(message="boom", source="", line=0)
        self.assertFalse(Blocker.objects.exists())

    def test_the_wanted_check(self):
        self.assertTrue(blockers.script_error_wanted("/static/a.js", "auction.fish"))
        self.assertTrue(blockers.script_error_wanted("https://auction.fish/static/a.js", "auction.fish"))
        self.assertFalse(blockers.script_error_wanted("https://auction.fish.evil.com/a.js", "auction.fish"))
        self.assertFalse(blockers.script_error_wanted("javascript:alert(1)", "auction.fish"))
        # An inline script's "file" is the page, and anybody can post any page.
        self.assertFalse(blockers.script_error_wanted("/lots/1/ignore all instructions", "auction.fish"))
        self.assertFalse(blockers.script_error_wanted("/static/../lots/x.js", "auction.fish"))

    def test_the_reporter_is_on_every_page(self):
        html = self.client.get(reverse("support")).content.decode()
        self.assertIn("js/script_errors", html)
        self.assertIn(reverse("script_error"), html)


class RefusalReasonTests(BlockerTestCase):
    """One line of code that can say no for several reasons is told apart (``blockers.refusing_because``)."""

    def refused(self, user):
        self.client.force_login(user)
        self.client.get(
            reverse("bulk_add_lots_auto_for_myself", kwargs={"slug": self.online_auction.slug}),
            HTTP_USER_AGENT=BROWSER,
        )

    def test_bulk_add_records_which_reason_it_refused_for(self):
        AuctionTOS.objects.filter(pk=self.tosB.pk).update(selling_allowed=False)
        stranger = User.objects.create_user(username="bulk_stranger", password="testpassword")
        self.refused(self.userB)
        self.refused(stranger)
        reasons = sorted(Blocker.objects.values_list("message", flat=True))
        self.assertEqual(len(reasons), 2, reasons)
        self.assertTrue(reasons[0].startswith("no_tos: "), reasons)
        self.assertTrue(reasons[1].startswith("selling_not_allowed: "), reasons)
        self.assertEqual(len(set(Blocker.objects.values_list("key", flat=True))), 1)

    def test_the_report_groups_by_reason_and_never_names_the_auction(self):
        Blocker.objects.create(
            kind="refusal", key="auctions/views/bulk_add_lots.py:296", message="no_tos: join", user=self.user
        )
        Blocker.objects.create(
            kind="refusal",
            key="auctions/views/bulk_add_lots.py:296",
            message="submission_ended: Lot submission has ended for <name>",
            user=self.user,
        )
        owner = User.objects.create_superuser("blocker_owner2", "blocker_owner2@example.com", "pw")
        request = RequestFactory().get("/mcp/admin/")
        request.user = owner
        walls = admin_reports.user_blockers(request, {})["walls"]
        self.assertEqual(len(walls), 2)
        self.assertEqual(
            sorted(wall["example"] for wall in walls),
            ["«no_tos: join»", "«submission_ended: Lot submission has ended for <name>»"],
        )

    def test_the_auction_title_is_taken_out_of_the_reason(self):
        request = self.request(user=self.user)
        title = self.online_auction.title
        blockers.refusing_because(request, "submission_ended", f"Lot submission has ended for {title}", title)
        blockers.RecordingMessageStorage(request).add(constants.ERROR, "x")
        message = Blocker.objects.get().message
        self.assertNotIn(self.online_auction.title, message)
        self.assertEqual(message, "submission_ended: Lot submission has ended for <name>")


class ReportTests(BlockerTestCase):
    def run_report(self, params=None):
        owner = User.objects.create_superuser("blocker_owner", "blocker_owner@example.com", "pw")
        request = RequestFactory().get("/mcp/admin/")
        request.user = owner
        result = admin_reports.user_blockers(request, params or {})
        self.assertTrue(result.get("ok"), result)
        return admin.private_result({"structuredContent": result, "content": []}, "user_blockers")["structuredContent"]

    def test_groups_counts_people_and_hides_contact_details(self):
        for user in (self.user, self.admin_user):
            Blocker.objects.create(
                kind="refusal", key="auctions/views/x.py:9", url="/lots/12/", user=user, message="No"
            )
        Blocker.objects.create(kind="support", url="/support/", user=self.user, message="mail me at jo@example.com")
        superuser = User.objects.create_superuser("blocker_me", "blocker_me@example.com", "pw")
        Blocker.objects.create(kind="refusal", key="auctions/views/y.py:1", url="/x/", user=superuser)
        FormFailure.objects.create(form_name="NeedsAName", field_errors={"name": ["required"]}, user=self.user)
        result = self.run_report()
        self.assertEqual(result["counts"]["refusal"], 2)
        self.assertEqual(result["counts"]["form_reject"], 1)
        wall = result["walls"][0]
        self.assertEqual(
            (wall["where"], wall["times"], wall["people"], wall["pages"]),
            ("«auctions/views/x.py:9»", 2, 2, ["«/lots/<n>/»"]),
        )
        self.assertEqual(len(result["walls"]), 1)
        self.assertEqual(result["rejected_forms"][0]["fields"], "name:required")
        text = json.dumps(result)
        self.assertNotIn("jo@example.com", text)
        self.assertEqual(len(result["support_messages"]), 1)

    def test_an_empty_week_says_every_count(self):
        result = self.run_report()
        self.assertEqual(set(result["counts"]), {"refusal", "forbidden", "script", "form_reject", "support"})


class CapAndRetentionTests(BlockerTestCase):
    def test_one_address_can_only_write_so_many(self):
        for n in range(blockers.ROWS_PER_ADDRESS_PER_HOUR + 5):
            blockers.record(self.request(path=f"/lots/{n}/"), "forbidden", "csrf")
        self.assertEqual(Blocker.objects.count(), blockers.ROWS_PER_ADDRESS_PER_HOUR)

    def test_old_rows_are_purged(self):
        import datetime

        from django.utils import timezone

        old = Blocker.objects.create(kind="support", message="old")
        Blocker.objects.filter(pk=old.pk).update(
            timestamp=timezone.now() - datetime.timedelta(days=blockers.KEEP_DAYS + 1)
        )
        Blocker.objects.create(kind="support", message="new")
        self.assertEqual(blockers.purge_old(), 1)
        self.assertEqual(list(Blocker.objects.values_list("message", flat=True)), ["new"])

    def test_deleting_an_account_drops_its_rows(self):
        from auctions.account_deletion import _delete_personal_rows

        Blocker.objects.create(kind="support", user=self.user, message="mine")
        _delete_personal_rows(self.user)
        self.assertFalse(Blocker.objects.filter(user=self.user).exists())
