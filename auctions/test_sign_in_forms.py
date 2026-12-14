"""What each sign-in box tells a browser to fill in or remember (auctions/sign_in_forms.py)."""

import re

from django.contrib.auth.models import User
from django.core import mail
from django.test import TestCase
from django.urls import reverse


def inputs(response):
    """``{name: tag}`` for every visible input on the page."""
    html = response.content.decode()
    found = {}
    for tag in re.findall(r"<input\b[^>]*>", html):
        if 'type="hidden"' in tag:
            continue
        name = re.search(r'name="([^"]+)"', tag)
        if name:
            found[name.group(1)] = tag
    return found


class SignInAutocompleteTests(TestCase):
    def assertAttr(self, tag, attr, value):
        self.assertIn(f'{attr}="{value}"', tag)

    def test_email_boxes_offer_saved_addresses(self):
        for url in ["account_login", "account_signup", "account_request_login_code", "account_reset_password"]:
            email = inputs(self.client.get(reverse(url)))["email"]
            self.assertAttr(email, "autocomplete", "email")
            self.assertAttr(email, "placeholder", "you@example.com")
            self.assertAttr(email, "autocapitalize", "none")

    def test_password_sign_in_pairs_username_with_current_password(self):
        boxes = inputs(self.client.get(reverse("account_login")))
        self.assertAttr(boxes["login"], "autocomplete", "username")
        self.assertNotIn("placeholder", boxes["login"])
        self.assertAttr(boxes["password"], "autocomplete", "current-password")
        self.assertNotIn("placeholder", boxes["password"])

    def test_password_signup_uses_new_password_and_names(self):
        response = self.client.get(reverse("account_signup") + "?password=1")
        boxes = inputs(response)
        self.assertAttr(boxes["first_name"], "autocomplete", "given-name")
        self.assertAttr(boxes["last_name"], "autocomplete", "family-name")
        self.assertAttr(boxes["username"], "autocomplete", "username")
        for name in ("password1", "password2"):
            self.assertAttr(boxes[name], "autocomplete", "new-password")
            self.assertNotIn("placeholder", boxes[name])
        self.assertContains(response, "At least 8 characters")
        self.assertNotContains(response, "can’t be entirely numeric")

    def test_the_code_box_is_a_one_time_code(self):
        self.client.post(reverse("account_request_login_code"), {"email": "box@example.com"})
        code = inputs(self.client.get(reverse("account_confirm_login_code")))["code"]
        self.assertAttr(code, "autocomplete", "one-time-code")
        self.assertAttr(code, "autocorrect", "off")
        self.assertNotIn("placeholder", code)
        self.assertEqual(len(mail.outbox), 1)

    def test_changing_a_password_names_the_account_for_password_managers(self):
        user = User.objects.create_user("changer", "changer@example.com", "old-pass-123456")
        self.client.force_login(user)
        response = self.client.get(reverse("account_change_password"))
        self.assertContains(response, 'value="changer@example.com" autocomplete="username" hidden')
        boxes = inputs(response)
        self.assertAttr(boxes["oldpassword"], "autocomplete", "current-password")
        self.assertAttr(boxes["password1"], "autocomplete", "new-password")

    def test_a_code_account_setting_a_password_names_the_account_too(self):
        user = User.objects.create_user("member77", "coded@example.com")
        user.set_unusable_password()
        user.save()
        self.client.force_login(user)
        response = self.client.get(reverse("account_set_password"))
        self.assertContains(response, 'value="coded@example.com" autocomplete="username" hidden')
        self.assertEqual(inputs(response)["password1"].count('autocomplete="new-password"'), 1)
