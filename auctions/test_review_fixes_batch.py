"""Fixes from the adversarial review of the queued batch: paging, the one-reach rule, and small leaks."""

import json
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from auctions.mcp import admin, auth, tools
from auctions.tests import StandardTestCase


def rows(count, size=100):
    return [{"name": f"row {n}", "pad": "x" * size} for n in range(count)]


class PagingTests(TestCase):
    def payload(self):
        return {
            "count": 400,
            "offset": 0,
            "showing": 200,
            "people": rows(200),
            "summary": "Found 400. Showing 1-200 of 400. Ask again with offset=200 for the rest.",
        }

    def test_a_cut_page_keeps_only_its_own_range_sentence(self):
        paged = tools.first_page_that_fits(self.payload())
        self.assertLess(paged["showing"], 200)
        self.assertEqual(paged["summary"].count("Showing"), 1)
        self.assertNotIn("Showing 1-200", paged["summary"])
        self.assertNotIn("offset=200", paged["summary"])
        self.assertIn(f"offset={paged['next_offset']}", paged["summary"])

    def test_the_admin_endpoint_sizes_the_page_against_what_it_sends(self):
        payload = self.payload()
        paged = tools.first_page_that_fits(payload)
        self.assertLessEqual(len(json.dumps(paged, separators=(",", ":"))), tools.MAX_RESULT_CHARS)
        fitted, text = admin._fit_admin_text(paged)
        self.assertLessEqual(len(text), tools.MAX_RESULT_CHARS)
        self.assertEqual(json.loads(text), fitted)
        self.assertLess(fitted["showing"], paged["showing"])
        self.assertEqual(fitted["summary"].count("Showing"), 1)

    def test_a_result_nothing_can_cut_is_an_error_on_the_admin_endpoint_too(self):
        fitted, text = admin._fit_admin_text({"summary": "s", "blob": "x" * 30000})
        self.assertEqual(fitted["error_code"], "result_too_large")
        self.assertLessEqual(len(text), tools.MAX_RESULT_CHARS)


class OrdinaryUserTests(TestCase):
    def test_no_permission_set_is_left_to_read(self):
        owner = User.objects.create_superuser("review_owner", "review_owner@example.com", "pw")
        user = auth.ordinary_user(owner)
        self.assertFalse(user.is_superuser)
        self.assertEqual(user.get_all_permissions(), set())
        self.assertEqual(user.get_user_permissions(), set())
        self.assertEqual(user.get_group_permissions(), set())


class PaletteEntryPointsTests(StandardTestCase):
    def test_the_search_box_and_cancel_run_as_an_ordinary_member(self):
        User.objects.filter(pk=self.user.pk).update(is_superuser=True, is_staff=True)
        self.client.force_login(self.user)
        seen = []

        def search(request, q, path=""):
            seen.append(request.user.is_superuser)
            return []

        with mock.patch("auctions.command_palette.search", search):
            self.client.get(reverse("command_palette"), {"q": "x"})

        def cancelled(user, usage_id, **kwargs):
            seen.append(user.is_superuser)
            return False

        with mock.patch("auctions.palette_assist.mark_cancelled", cancelled):
            self.client.post(reverse("command_palette_cancel"), {"usage_id": 1}, content_type="application/json")
        self.assertEqual(seen, [False, False])


class TemplateHygieneTests(TestCase):
    def test_only_the_guarded_header_loads_webpush(self):
        root = Path(__file__).parent / "templates"
        for path in root.rglob("*.html"):
            if path.name == "webpush_guarded_header.html":
                continue
            self.assertNotIn("{% webpush_header %}", path.read_text(), path.name)


@override_settings(SITE_DOMAIN="example.com")
class ContactMessageAdminTests(TestCase):
    def test_only_a_superuser_reaches_it_and_only_handled_is_editable(self):
        from django.contrib import admin as django_admin

        from auctions.models import ContactMessage

        model_admin = django_admin.site._registry[ContactMessage]
        request = RequestFactory().get("/admin/")
        request.user = User.objects.create_user("staff_review", "staff_review@example.com", "pw", is_staff=True)
        self.assertFalse(model_admin.has_view_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))
        self.assertFalse(model_admin.has_delete_permission(request))
        request.user = User.objects.create_superuser("super_review", "super_review@example.com", "pw")
        self.assertTrue(model_admin.has_change_permission(request))
        for field in ("name", "email", "message"):
            self.assertIn(field, model_admin.readonly_fields)
        self.assertNotIn("handled", model_admin.readonly_fields)
