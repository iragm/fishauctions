"""/support/, and a way to reach a human that works with no account.

App Store Connect requires a Support URL and App Review opens it with no session. The only candidate
was ``/faq/``, which ended with the site owner's address for signed-in users and "(Sign in to see
email)" for everybody else -- the shape of a Guideline 1.5 metadata rejection.

Hiding the address from anonymous visitors is a real measure against scrapers, so these hold both
halves: the address stays hidden, and there is still a way to reach somebody.
"""

from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail as django_mail
from django.test import TestCase, override_settings
from django.urls import reverse

from auctions.forms import ContactForm
from auctions.test_support import isolated_cache
from auctions.tests import StandardTestCase


class SupportUrlWorksSignedOutTests(TestCase):
    """The FAQ is the Support URL; a reviewer arrives with no session."""

    def test_the_faq_offers_a_way_to_get_in_touch_when_signed_out(self):
        html = self.client.get(reverse("faq")).content.decode()
        self.assertIn(reverse("support"), html)

    def test_the_dead_text_is_gone(self):
        self.assertNotIn("(Sign in to see email)", self.client.get(reverse("faq")).content.decode())

    def test_the_address_is_still_hidden_from_anonymous_visitors(self):
        # The whole reason the FAQ hid it: a support page that leaks it solved the wrong half.
        html = self.client.get(reverse("faq")).content.decode()
        self.assertNotIn(settings.ADMINS[0][1], html)

    def test_the_support_page_itself_needs_no_account(self):
        response = self.client.get(reverse("support"))
        self.assertEqual(response.status_code, 200)
        self.assertNotIn(settings.ADMINS[0][1], response.content.decode())


class SupportPageIsTheHelpPageTests(TestCase):
    """/support/ is where somebody goes when stuck, and the message form is the last resort on it: an agent
    answers a question about their own auction in seconds, the help guides answer the common ones, and a
    bug or idea goes to the feature requests. All of it is on one page, so a reader with no session gets it.
    """

    def setUp(self):
        self.html = self.client.get(reverse("support")).content.decode()

    def test_it_leads_with_connecting_an_agent(self):
        self.assertIn(reverse("user_api_keys"), self.html)
        self.assertIn("connect an AI agent", self.html)

    def test_it_links_the_help(self):
        self.assertIn(reverse("help"), self.html)

    def test_it_links_feature_requests_instead_of_the_videos(self):
        self.assertIn(reverse("feature_requests"), self.html)
        self.assertNotIn(settings.ONLINE_TUTORIAL_YOUTUBE_ID, self.html)
        self.assertNotIn(settings.IN_PERSON_TUTORIAL_YOUTUBE_ID, self.html)

    def test_the_message_form_is_still_there(self):
        self.assertIn("Reach out, always happy to chat", self.html)
        self.assertIn('name="message"', self.html)


class OldContactUrlStillWorksTests(TestCase):
    """The App Store metadata, older emails and the app all point at /contact/. Moving the page without
    leaving the old address working is how a Support URL becomes a 404 between releases.
    """

    def test_contact_redirects_to_support(self):
        response = self.client.get("/contact/")
        self.assertEqual(response.status_code, 301)
        self.assertEqual(response["Location"], reverse("support"))

    def test_it_lands_on_the_real_page(self):
        response = self.client.get("/contact/", follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Need help?", response.content.decode())


class VideoEmbedFitsItsContainerTests(TestCase):
    """The player was built at a fixed 583px below 1024px wide, which is wider than every phone -- so every
    page carrying a tutorial scrolled sideways, and an iframe is out of flow's reach. Sized in CSS now.
    """

    #: The one width in the file, in both places it is written down.
    MAX_WIDTH = 875

    def _embed_html(self):
        from django.template.loader import render_to_string

        return render_to_string("youtube_embed.html", {"videoId": "abc123", "chapters": []})

    def _stylesheet(self):
        from pathlib import Path

        from django.conf import settings as django_settings

        return Path(django_settings.BASE_DIR, "auctions/static/css/auction_site.css").read_text()

    def test_the_phone_hostile_width_is_gone(self):
        # 583px was the old "small screens" size, wider than every phone in use.
        self.assertNotIn("583", self._embed_html())
        self.assertIn("video-container", self._embed_html())

    def test_the_stylesheet_caps_it_at_the_page_width(self):
        block = self._stylesheet().split(".video-container {", 1)[1].split("}", 1)[0]
        self.assertIn("width: 100%", block)
        self.assertIn("aspect-ratio", block)
        self.assertIn(f"max-width: {self.MAX_WIDTH}px", block)

    def test_the_script_measures_rather_than_hardcoding_a_screen_size(self):
        # It also passes real pixels to YouTube, because /static/ is served with no Cache-Control: a
        # visitor holding an older auction_site.css would otherwise get a 150px sliver.
        html = self._embed_html()
        self.assertIn("availableWidth", html)
        self.assertIn("clientWidth", html)

    def test_the_script_and_the_stylesheet_agree_on_the_cap(self):
        """Two files have to say 875 and the comment in each points at the other."""
        self.assertIn(f"MAX_PLAYER_WIDTH = {self.MAX_WIDTH}", self._embed_html())
        self.assertIn(f"max-width: {self.MAX_WIDTH}px", self._stylesheet())


@isolated_cache("contact-form")
class SupportFormDeliveryTests(TestCase):
    """What the form does with a message.

    The rate limit is keyed on the client IP, which is 127.0.0.1 in every worker, so this class needs a
    cache of its own or ``--parallel`` runs count each other's messages.
    """

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.url = reverse("support")
        self.body = {"name": "Ada", "email": "ada@example.com", "message": "How do I join an auction?"}

    def test_a_signed_out_visitor_is_queued_and_not_emailed(self):
        from post_office.models import Email

        from auctions.models import ContactMessage

        response = self.client.post(self.url, self.body, follow=True)
        self.assertContains(response, "your message is on its way")
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists(), "a stranger's text was emailed")
        queued = ContactMessage.objects.get()
        self.assertEqual((queued.name, queued.email), ("Ada", "ada@example.com"))
        self.assertIn("How do I join an auction?", queued.message)
        self.assertFalse(queued.handled)

    def test_a_signed_in_member_is_still_emailed_with_the_reply_to(self):
        from post_office.models import Email

        from auctions.models import ContactMessage

        member = User.objects.create_user("writer", "writer@example.com", "pw")
        self.client.force_login(member)
        self.client.post(self.url, {"message": "How do I join an auction?"})
        sent = Email.objects.filter(to=[settings.ADMINS[0][1]]).first()
        self.assertIsNotNone(sent, "the message never reached the site owner")
        self.assertIn("How do I join an auction?", sent.message)
        self.assertEqual(sent.headers.get("Reply-To"), "writer@example.com")
        self.assertFalse(ContactMessage.objects.exists())

    def test_an_incomplete_message_is_not_sent(self):
        from post_office.models import Email

        response = self.client.post(self.url, {"name": "Ada", "email": "not an address", "message": ""})
        self.assertEqual(response.status_code, 200)  # redisplayed with errors, not delivered
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())

    def test_nothing_is_sent_through_the_regular_mail_backend(self):
        # Everything queues through post_office; a direct send would bypass the sender routing.
        self.client.post(self.url, self.body)
        self.assertEqual(len(django_mail.outbox), 0)

    @override_settings(RECAPTCHA_ENABLED=False)
    def test_the_captcha_is_dropped_when_the_site_has_no_keys(self):
        # Same rule as signup and password reset, so local and CI runs don't have to solve one.
        self.assertNotIn("captcha", ContactForm().fields)

    @override_settings(RECAPTCHA_ENABLED=True)
    def test_the_captcha_is_required_when_the_site_has_keys(self):
        self.assertIn("captcha", ContactForm().fields)

    @override_settings(RECAPTCHA_ENABLED=True)
    def test_the_captcha_can_submit_a_form_whose_button_is_named_submit(self):
        # The Send button is named "submit", which shadows form.submit(); django_recaptcha's own
        # callback calls exactly that, so the check passed and the message was never sent.
        html = self.client.get(self.url).content.decode()
        self.assertIn('name="submit"', html)
        self.assertIn("HTMLFormElement.prototype.submit.call(form)", html)
        self.assertNotIn(".closest('form').submit()", html)

    def test_one_address_cannot_fill_the_inbox(self):
        """The floor under reCAPTCHA: a site with no keys has no captcha, and a solved one is not a promise
        about the next thousand messages.
        """
        from auctions.models import ContactMessage
        from auctions.views import SupportView

        for _ in range(SupportView.MESSAGES_PER_HOUR + 3):
            self.client.post(self.url, self.body)
        self.assertEqual(ContactMessage.objects.count(), SupportView.MESSAGES_PER_HOUR)

    def test_a_filled_honeypot_looks_sent_but_sends_nothing(self):
        from post_office.models import Email

        response = self.client.post(self.url, {**self.body, "website": "http://spam.example"}, follow=True)
        self.assertContains(response, "your message is on its way")
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())

    def test_a_blocked_domain_looks_sent_but_sends_nothing(self):
        from post_office.models import Email

        from auctions.models import BlockedEmailDomain

        BlockedEmailDomain.objects.create(domain=" @Spam.Example ")
        for email in ("bob@spam.example", "BOB@SPAM.EXAMPLE", "bob@mail.spam.example", "bob@ｓpam.example"):
            response = self.client.post(self.url, {**self.body, "email": email}, follow=True)
            self.assertContains(response, "your message is on its way")
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())
        from auctions.models import ContactMessage

        self.assertFalse(ContactMessage.objects.exists(), "a blocked domain was queued")

    def test_a_blocked_sender_looks_sent_but_sends_nothing(self):
        from post_office.models import Email

        from auctions.models import BlockedEmailAddress

        BlockedEmailAddress.objects.create(email=" Pest@Example.org ")
        response = self.client.post(self.url, {**self.body, "email": "PEST@example.ORG"}, follow=True)
        self.assertContains(response, "your message is on its way")
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())
        from auctions.models import ContactMessage

        self.assertFalse(ContactMessage.objects.exists())
        self.client.post(self.url, {**self.body, "email": "other@example.org"})
        self.assertTrue(ContactMessage.objects.filter(email="other@example.org").exists())

    def test_a_lookalike_domain_is_not_blocked(self):
        from post_office.models import Email

        from auctions.models import BlockedEmailDomain

        from auctions.models import ContactMessage

        BlockedEmailDomain.objects.create(domain="spam.example")
        self.client.post(self.url, {**self.body, "email": "bob@notspam.example"})
        self.assertTrue(ContactMessage.objects.exists())

    def test_the_admin_rejects_something_that_is_not_a_domain(self):
        from django.core.exceptions import ValidationError

        from auctions.models import BlockedEmailDomain

        for bad in ("@", "com", "http://spam.example", "*.spam.example"):
            with self.assertRaises(ValidationError):
                BlockedEmailDomain(domain=bad).full_clean()
        entry = BlockedEmailDomain(domain=" @Spam.Example. ")
        entry.full_clean()
        self.assertEqual(entry.domain, "spam.example")

    def test_the_migration_seeds_the_list(self):
        # Called directly: a TransactionTestCase's flush elsewhere in a parallel run can wipe seed rows.
        from importlib import import_module

        from django.apps import apps

        from auctions.models import BlockedEmailDomain

        migration = import_module("auctions.migrations.0534_blockedemaildomain")
        BlockedEmailDomain.objects.all().delete()
        migration.seed(apps, None)
        for domain in migration.SEED:
            self.assertTrue(BlockedEmailDomain.blocks(f"someone@{domain}"))

    def test_the_honeypot_is_on_the_page_and_off_the_screen(self):
        html = self.client.get(self.url).content.decode()
        self.assertIn('id="div_id_website"', html)
        self.assertIn('tabindex="-1"', html)
        css = (Path(settings.BASE_DIR) / "auctions/static/css/auction_site.css").read_text()
        self.assertIn("#div_id_website { position: absolute; left: -10000px;", css)

    def test_being_over_the_limit_says_so(self):
        # Not a silent drop: somebody who has written five messages needs to know the sixth isn't
        # on its way.
        from auctions.views import SupportView

        for _ in range(SupportView.MESSAGES_PER_HOUR):
            self.client.post(self.url, self.body)
        response = self.client.post(self.url, self.body, follow=True)
        self.assertContains(response, "give us a little while")


class SupportFormSignedInTests(StandardTestCase):
    """Signed in, the form is one box: the site knows who they are and where to write back."""

    def test_a_signed_in_person_is_not_asked_for_their_name_and_address(self):
        form = ContactForm(user=self.user)
        self.assertNotIn("name", form.fields)
        self.assertNotIn("email", form.fields)
        self.assertIn("message", form.fields)

    def test_the_page_only_shows_them_the_message_box(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse("support")).content.decode()
        self.assertIn('name="message"', html)
        self.assertNotIn('name="email"', html)

    def test_the_reply_goes_to_the_account_not_to_whatever_was_posted(self):
        from post_office.models import Email

        self.client.force_login(self.user)
        self.client.post(
            reverse("support"),
            {"message": "hello", "name": "Somebody Else", "email": "attacker@example.com"},
        )
        sent = Email.objects.filter(to=[settings.ADMINS[0][1]]).first()
        self.assertIsNotNone(sent)
        self.assertEqual(sent.headers.get("Reply-To"), self.user.email)
        self.assertNotIn("attacker@example.com", sent.message)

    def test_a_signed_in_person_is_never_blocked_by_domain(self):
        from post_office.models import Email

        from auctions.models import BlockedEmailDomain

        BlockedEmailDomain.objects.create(domain=self.user.email.rpartition("@")[2])
        self.client.force_login(self.user)
        self.client.post(reverse("support"), {"message": "hello"})
        self.assertTrue(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())

    def test_a_blocked_sender_is_blocked_signed_in_too(self):
        from post_office.models import Email

        from auctions.models import BlockedEmailAddress

        BlockedEmailAddress.objects.create(email=self.user.email.upper())
        self.client.force_login(self.user)
        response = self.client.post(reverse("support"), {"message": "hello"}, follow=True)
        self.assertContains(response, "your message is on its way")
        self.assertFalse(Email.objects.filter(to=[settings.ADMINS[0][1]]).exists())

    def test_a_signed_in_account_with_no_email_is_still_asked_for_one(self):
        # There is nothing to reply to otherwise, which is the point of the form.
        self.user.email = ""
        form = ContactForm(user=self.user)
        self.assertIn("email", form.fields)

    def test_the_faq_no_longer_shows_the_address_to_anybody(self):
        # It used to print the address to every signed-in account, which is one scraped session away
        # from publishing it.
        self.client.force_login(self.user)
        html = self.client.get(reverse("faq")).content.decode()
        self.assertNotIn(settings.ADMINS[0][1], html)
        self.assertIn(reverse("support"), html)

    def test_the_auction_help_page_sends_them_here_instead(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("auction_help", kwargs={"slug": self.online_auction.slug}), follow=True)
        html = response.content.decode()
        self.assertNotIn(settings.ADMINS[0][1], html)
        self.assertIn(reverse("support"), html)
