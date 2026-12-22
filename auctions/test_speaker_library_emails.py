"""The speaker directory and library emails (``auctions/speaker_library_emails.py``), the admin stamp they
count from, and the duplicate flag a new speaker gets."""

import datetime
import html
from unittest.mock import patch

from django.contrib.auth.models import User
from django.template import Context, Template
from django.test import RequestFactory, override_settings
from django.utils import timezone
from post_office.models import EmailTemplate

from auctions import feature_emails
from auctions import speaker_library_emails as emails
from auctions.models import (
    Auction,
    Club,
    ClubMember,
    FeatureEmail,
    FeatureEmailPause,
    Speaker,
    SpeakerClaim,
    UserData,
)
from auctions.tests import StandardTestCase

SEND = "auctions.feature_emails.mail.send"
ON = override_settings(
    SPEAKER_LIBRARY_EMAILS=True, FEATURE_EMAILS_START="2020-01-01", SPEAKER_LIBRARY_EMAILS_START="2020-01-01"
)


def _ago(**kwargs):
    return timezone.now() - datetime.timedelta(**kwargs)


class Helpers(StandardTestCase):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.creator = User.objects.create_user("sle_creator", "sle_creator@example.com", "pw", first_name="Pat")
        cls.club = Club.objects.create(name="Speaker email club")

    def auction(self, user, days_ago):
        auction = Auction.objects.create(title="Spring swap", created_by=user, date_start=timezone.now())
        Auction.objects.filter(pk=auction.pk).update(date_posted=_ago(days=days_ago))
        return auction

    def sent(self, send, user):
        return [call.kwargs["context"]["subject"] for call in send.call_args_list if call.args[0] == user.email]

    def send_due(self, now=None):
        with patch(SEND) as send:
            emails.send_speaker_library_emails(now=now)
        return send


class SwitchTests(Helpers):
    @override_settings(
        SPEAKER_LIBRARY_EMAILS=False, FEATURE_EMAILS_START="2020-01-01", SPEAKER_LIBRARY_EMAILS_START="2020-01-01"
    )
    def test_nothing_goes_or_is_marked_when_switched_off(self):
        self.auction(self.creator, days_ago=30)
        send = self.send_due()
        send.assert_not_called()
        self.assertFalse(FeatureEmail.objects.filter(user=self.creator).exists())

    def test_switched_on_they_wait_for_both_start_dates(self):
        from django.conf import settings

        self.assertEqual(settings.SPEAKER_LIBRARY_EMAILS_START, "2027-02-01")
        self.auction(self.creator, days_ago=30)
        for starts in (
            {"FEATURE_EMAILS_START": "2999-01-01", "SPEAKER_LIBRARY_EMAILS_START": "2020-01-01"},
            {"FEATURE_EMAILS_START": "2020-01-01", "SPEAKER_LIBRARY_EMAILS_START": "2999-01-01"},
            {"FEATURE_EMAILS_START": "2020-01-01", "SPEAKER_LIBRARY_EMAILS_START": ""},
        ):
            with self.subTest(**starts), override_settings(SPEAKER_LIBRARY_EMAILS=True, **starts):
                self.send_due().assert_not_called()
                self.assertFalse(FeatureEmail.objects.filter(user=self.creator).exists())


@ON
class OrganizerTests(Helpers):
    def test_speakers_after_two_days_then_library_after_five(self):
        auction = self.auction(self.creator, days_ago=1)
        self.assertEqual(self.sent(self.send_due(), self.creator), [])
        Auction.objects.filter(pk=auction.pk).update(date_posted=_ago(days=2, minutes=1))
        self.assertEqual(self.sent(self.send_due(), self.creator), [emails.SPEAKERS.subject])
        # Five days in, but the speaker email went today: the library one waits for the gap.
        Auction.objects.filter(pk=auction.pk).update(date_posted=_ago(days=6))
        self.assertEqual(self.sent(self.send_due(), self.creator), [])
        later = timezone.now() + emails.GAP + datetime.timedelta(minutes=1)
        self.assertEqual(self.sent(self.send_due(now=later), self.creator), [emails.LIBRARY.subject])

    def test_each_goes_once_ever(self):
        self.auction(self.creator, days_ago=30)
        self.send_due()
        self.send_due(now=timezone.now() + datetime.timedelta(days=4))
        for _ in range(2):
            send = self.send_due(now=timezone.now() + datetime.timedelta(days=10))
            self.assertEqual(self.sent(send, self.creator), [])
        self.assertEqual(
            sorted(FeatureEmail.objects.filter(user=self.creator).values_list("kind", flat=True)),
            ["organizer_library", "organizer_speakers"],
        )

    def test_a_new_club_admin_counts_from_being_made_admin(self):
        admin = User.objects.create_user("sle_admin", "sle_admin@example.com", "pw")
        member = ClubMember.objects.create(club=self.club, user=admin, name="x")
        self.assertIsNone(member.admin_since)
        member.permission_admin = True
        member.save(update_fields=["permission_admin"])
        member.refresh_from_db()
        self.assertIsNotNone(member.admin_since)
        self.assertEqual(self.sent(self.send_due(), admin), [])
        send = self.send_due(now=timezone.now() + datetime.timedelta(days=2, minutes=1))
        self.assertEqual(self.sent(send, admin), [emails.SPEAKERS.subject])

    def test_an_admin_made_by_a_queryset_update_is_stamped_by_the_run(self):
        admin = User.objects.create_user("sle_admin2", "sle_admin2@example.com", "pw")
        member = ClubMember.objects.create(club=self.club, user=admin, name="x")
        ClubMember.objects.filter(pk=member.pk).update(permission_admin=True)
        self.send_due()
        member.refresh_from_db()
        self.assertIsNotNone(member.admin_since)

    def test_unsubscribed_opted_out_and_bounced_get_nothing(self):
        self.auction(self.creator, days_ago=30)
        data = UserData.objects.filter(user=self.creator)
        for change in (
            {"has_unsubscribed": True},
            {"email_me_about_new_features": False},
            {"email_bounced_on": _ago()},
        ):
            data.update(has_unsubscribed=False, email_me_about_new_features=True, email_bounced_on=None)
            data.update(**change)
            self.assertEqual(self.sent(self.send_due(), self.creator), [], change)
        self.assertFalse(FeatureEmail.objects.filter(user=self.creator).exists())

    def test_a_pause_stops_everything(self):
        self.auction(self.creator, days_ago=30)
        FeatureEmailPause.objects.create(reason="test")
        self.send_due().assert_not_called()

    def test_it_keeps_the_feature_emails_safeguards(self):
        self.auction(self.creator, days_ago=30)
        # Not before FEATURE_EMAILS_START.
        with override_settings(FEATURE_EMAILS_START=""):
            self.send_due().assert_not_called()
        # Not to someone another feature email reached inside the spacing.
        FeatureEmail.objects.create(user=self.creator, kind="dues", sent_on=_ago(days=3))
        self.send_due().assert_not_called()
        FeatureEmail.objects.filter(user=self.creator).delete()
        # Not past half the shared daily cap, which the regular emails keep the rest of.
        with patch.object(feature_emails, "daily_cap", return_value=1):
            self.send_due().assert_not_called()
        # Not once recent recipients complained.
        with patch.object(feature_emails, "check_reactions", return_value="too many opted out"):
            self.send_due().assert_not_called()
        self.assertEqual(self.sent(self.send_due(), self.creator), [emails.SPEAKERS.subject])

    def test_a_failed_send_is_tried_again(self):
        self.auction(self.creator, days_ago=30)
        with patch(SEND, side_effect=RuntimeError("smtp")):
            emails.send_speaker_library_emails()
        self.assertFalse(FeatureEmail.objects.filter(user=self.creator).exists())
        self.assertEqual(self.sent(self.send_due(), self.creator), [emails.SPEAKERS.subject])

    def test_a_run_is_capped(self):
        for number in range(3):
            self.auction(User.objects.create_user(f"sle_many{number}", f"sle_many{number}@example.com", "pw"), 30)
        with patch.object(emails, "MOST_PER_RUN", 2), patch(SEND) as send:
            self.assertEqual(emails.send_speaker_library_emails(), 2)
        self.assertEqual(send.call_count, 2)

    def test_the_button_counts_its_clicks(self):
        self.auction(self.creator, days_ago=30)
        send = self.send_due()
        context = next(call.kwargs["context"] for call in send.call_args_list if call.args[0] == self.creator.email)
        self.assertTrue(context["url"].endswith("/speakers/?src=email_organizer_speakers"))


@ON
class NameMatchTests(Helpers):
    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        Speaker.objects.create(name="Quill, Morgan")
        cls.match = User.objects.create_user(
            "sle_match", "sle_match@example.com", "pw", first_name="Morgan", last_name="Quill"
        )
        User.objects.filter(pk=cls.match.pk).update(date_joined=_ago(days=2))

    def test_a_matching_name_is_asked_once_to_add_themselves(self):
        send = self.send_due()
        self.assertEqual(self.sent(send, self.match), [emails.NAME_MATCH.subject])
        context = next(call.kwargs["context"] for call in send.call_args_list if call.args[0] == self.match.email)
        self.assertIn("/speakers/add/me/", context["url"])
        # It never claims the name is already listed.
        self.assertNotIn("already", (context["subject"] + context["sentence"]).lower())
        self.assertEqual(self.sent(self.send_due(), self.match), [])

    def test_not_asked_again_after_the_organizer_email(self):
        self.auction(self.match, days_ago=30)
        self.assertEqual(self.sent(self.send_due(), self.match), [emails.SPEAKERS.subject])

    def test_a_new_account_waits_a_day(self):
        User.objects.filter(pk=self.match.pk).update(date_joined=_ago(hours=2))
        self.assertEqual(self.sent(self.send_due(), self.match), [])

    def test_no_match_for_another_name_or_a_linked_profile_or_a_claim(self):
        other = User.objects.create_user(
            "sle_other", "sle_other@example.com", "pw", first_name="Morgan", last_name="Lee"
        )
        User.objects.filter(pk=other.pk).update(date_joined=_ago(days=2))
        self.assertEqual(self.sent(self.send_due(), other), [])
        FeatureEmail.objects.all().delete()
        SpeakerClaim.objects.create(speaker=Speaker.objects.get(name="Quill, Morgan"), user=self.match)
        self.assertEqual(self.sent(self.send_due(), self.match), [])

    def test_a_speaker_linked_to_an_account_is_not_matched(self):
        Speaker.objects.filter(name="Quill, Morgan").update(user=self.creator)
        self.assertNotIn(self.match, emails.name_matches(timezone.now()))


class WordingTests(Helpers):
    """The exact text, through the real ``feature_email`` template, for the owner to approve."""

    def test_each_renders_as_plain_text(self):
        template = EmailTemplate.objects.get(name="feature_email", language="")
        for kind in emails.KINDS:
            context = Context(
                {
                    "subject": kind.subject,
                    "sentence": kind.sentence,
                    "button": kind.button,
                    "url": "https://example.com/x",
                    "user": self.creator,
                    "domain": "example.com",
                    "unsubscribe": "u",
                }
            )
            # The plain-text part is escaped like every feature email's (a quote reads &#x27;), so unescape it.
            text = html.unescape(Template(template.content).render(context))
            self.assertIn("Hey Pat,", text)
            self.assertIn(kind.sentence, text)
            self.assertIn(f"{kind.button}: https://example.com/x", text)
            self.assertIn("Stop emails about features", text)
            self.assertLessEqual(len(kind.sentence), 120)


class SpeakerDuplicateFlagTests(StandardTestCase):
    def test_a_new_speaker_with_a_listed_name_is_flagged(self):
        older = Speaker.objects.create(name="Smith, Jordan")
        newer = Speaker.objects.create(name="Jordan Smith")
        self.assertEqual(newer.possible_duplicate_of, older)
        newer.refresh_from_db()
        self.assertEqual(newer.possible_duplicate_of, older)
        older.refresh_from_db()
        self.assertIsNone(older.possible_duplicate_of)

    def test_a_new_name_is_not_flagged(self):
        Speaker.objects.create(name="Jordan Smith")
        self.assertIsNone(Speaker.objects.create(name="Casey Rivers").possible_duplicate_of)

    def test_flagged_pairs_come_first_in_find_duplicate_speakers(self):
        from auctions.mcp import admin

        # An unflagged pair with more reasons, which would otherwise sort first.
        Speaker.objects.create(name="Taylor Reed", website="https://reed.example")
        renamed = Speaker.objects.create(name="Riley Moss", website="https://reed.example")
        Speaker.objects.filter(pk=renamed.pk).update(name="Reed, Taylor")
        older = Speaker.objects.create(name="Smith, Jordan")
        Speaker.objects.create(name="Jordan Smith")
        request = RequestFactory().get("/")
        request.user = User.objects.create_superuser("sle_owner", "sle_owner@example.com", "pw")
        pairs = admin.find_duplicate_speakers(request, {})["pairs"]
        self.assertTrue(pairs[0].get("flagged_when_added"))
        self.assertEqual(pairs[0]["keep"]["slug"], older.slug)
        self.assertFalse(pairs[1].get("flagged_when_added"))
