"""Tests for the speaker directory: the NEC WordPress import, visibility, the list and map view,
tagging, comments, adding yourself, "This is me" claims, duplicates and the search-engine treatment.
"""

import datetime
import io
import tempfile
from io import StringIO
from unittest.mock import patch

import requests
from django.contrib.auth.models import AnonymousUser, User
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from auctions.management.commands.import_nec_speakers import clean_text
from auctions.models import (
    NEW_SPEAKER_DAYS,
    Club,
    ClubMember,
    Speaker,
    SpeakerClaim,
    SpeakerComment,
    SpeakerTag,
    SpeakerTopic,
)
from auctions.speaker_topics import (
    OTHER,
    STARTER_TOPICS,
    canonical_topic_name,
    ensure_speaker_topics,
    topic_needs_review,
)
from auctions.tests import WritableMediaRoot

# A trimmed WXR export with the shapes that matter: an entity inside CDATA, both spellings of
# cichlids, a discarded topic ("General"), a bio with a "Programs:" run-on, photos linked by
# _thumbnail_id and by post_parent, and a draft to skip.
SAMPLE_WXR = """<?xml version="1.0" encoding="UTF-8" ?>
<rss version="2.0"
    xmlns:content="http://purl.org/rss/1.0/modules/content/"
    xmlns:wp="http://wordpress.org/export/1.2/">
<channel>
<title>NEC</title>
<item>
    <title><![CDATA[Cumberton, Kevin]]></title>
    <link>https://northeastcouncil.org/speaker/cumberton-kevin/</link>
    <content:encoded><![CDATA[Kevin breeds Central &amp; South American cichlids. Programs: Cichlids of Costa Rica]]></content:encoded>
    <wp:post_id>672</wp:post_id>
    <wp:status><![CDATA[publish]]></wp:status>
    <wp:post_type><![CDATA[speaker]]></wp:post_type>
    <category domain="speaker_topics" nicename="cichlids"><![CDATA[CIchlids]]></category>
    <category domain="speaker_topics" nicename="reef"><![CDATA[Reef &amp; Brackish]]></category>
    <category domain="speaker_topics" nicename="rift-lakes"><![CDATA[Rift Lakes]]></category>
    <wp:postmeta>
        <wp:meta_key><![CDATA[_thumbnail_id]]></wp:meta_key>
        <wp:meta_value><![CDATA[674]]></wp:meta_value>
    </wp:postmeta>
</item>
<item>
    <title><![CDATA[Mous, Esther]]></title>
    <link>https://northeastcouncil.org/speaker/mous-esther/</link>
    <content:encoded><![CDATA[Esther operates Aquaflora in Amsterdam.]]></content:encoded>
    <wp:post_id>673</wp:post_id>
    <wp:status><![CDATA[publish]]></wp:status>
    <wp:post_type><![CDATA[speaker]]></wp:post_type>
    <category domain="speaker_topics" nicename="cichids"><![CDATA[Cichids]]></category>
    <category domain="speaker_topics" nicename="general"><![CDATA[General]]></category>
</item>
<item>
    <title><![CDATA[Draft, Never Published]]></title>
    <content:encoded><![CDATA[Should not be imported.]]></content:encoded>
    <wp:post_id>675</wp:post_id>
    <wp:status><![CDATA[draft]]></wp:status>
    <wp:post_type><![CDATA[speaker]]></wp:post_type>
</item>
<item>
    <title><![CDATA[kevin-photo]]></title>
    <wp:post_id>674</wp:post_id>
    <wp:post_parent>672</wp:post_parent>
    <wp:status><![CDATA[inherit]]></wp:status>
    <wp:post_type><![CDATA[attachment]]></wp:post_type>
    <wp:attachment_url><![CDATA[https://northeastcouncil.org/wp-content/uploads/kevin.jpg]]></wp:attachment_url>
</item>
<item>
    <title><![CDATA[esther-photo]]></title>
    <wp:post_id>676</wp:post_id>
    <wp:post_parent>673</wp:post_parent>
    <wp:status><![CDATA[inherit]]></wp:status>
    <wp:post_type><![CDATA[attachment]]></wp:post_type>
    <wp:attachment_url><![CDATA[https://northeastcouncil.org/wp-content/uploads/esther.jpg]]></wp:attachment_url>
</item>
</channel>
</rss>
"""


def tiny_jpeg():
    """Real JPEG bytes: the image field resizes on save, so fake bytes won't do."""
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), (80, 120, 160)).save(buffer, format="JPEG")
    return buffer.getvalue()


# The importer catches a failed photo save (one bad image out of 405 must not abort the import), so
# an unwritable MEDIA_ROOT leaves `speaker.image` empty rather than raising -- hence WritableMediaRoot.


def write_sample_export(bio_extra="", without=""):
    """Write SAMPLE_WXR to a temp file and return its path.

    `bio_extra` is appended to the first speaker's bio; `without` drops one line of the export.
    """
    body = SAMPLE_WXR
    if bio_extra:
        body = body.replace(
            "Kevin breeds Central &amp; South American cichlids.",
            f"Kevin breeds Central &amp; South American cichlids.{bio_extra}",
            1,
        )
    if without:
        body = body.replace(without, "")
    handle = tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False, encoding="utf-8")
    handle.write(body)
    handle.close()
    return handle.name


class ImportNecSpeakersTests(WritableMediaRoot, TestCase):
    """The WordPress importer."""

    def setUp(self):
        super().setUp()
        self.path = write_sample_export()
        # Everything the importer didn't raise about, so a photo assertion can say why it failed.
        self.warnings = StringIO()

    def run_import(self, *args):
        out = StringIO()
        call_command("import_nec_speakers", self.path, "--skip-images", *args, stdout=out, stderr=self.warnings)
        return out.getvalue()

    def test_imports_published_speakers_only(self):
        self.run_import()
        self.assertEqual(Speaker.objects.count(), 2)
        self.assertFalse(Speaker.objects.filter(name__startswith="Draft").exists())

    def test_unescapes_entities_inside_cdata(self):
        """WordPress double-escapes and CDATA leaves `&amp;` alone, so the topic mapping is the symptom."""
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertIn("Central & South American", speaker.bio)
        self.assertIn("Reef & Invertebrates", list(speaker.topics.values_list("name", flat=True)))

    def test_the_retired_cichlids_topic_is_not_recreated_by_an_import(self):
        """Both of the export's spellings of it; neither may put the row back."""
        self.run_import()
        self.assertEqual(SpeakerTopic.objects.filter(name__iexact="cichlids").count(), 0)
        self.assertEqual(SpeakerTopic.objects.get(name=OTHER).speakers.count(), 2)

    def test_a_speaker_on_a_retired_topic_is_flagged_for_a_human(self):
        """A speaker on a retired topic is flagged for a human rather than guessed at."""
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertTrue(speaker.topics_need_review)
        self.assertEqual(speaker.topic_review_note, "Was on: CIchlids")

    def test_the_flag_keeps_the_exports_own_spelling(self):
        """The flag keeps the export's own spelling ("Cichids"), which makes the fix easier."""
        self.run_import()
        self.assertEqual(Speaker.objects.get(wordpress_post_id=673).topic_review_note, "Was on: Cichids")

    def test_a_speaker_on_no_retired_topic_is_not_flagged(self):
        self.run_import()
        Speaker.objects.update(topics_need_review=True, topic_review_note="stale")
        # Re-importing without the cichlids category must clear the flag.
        self.path = write_sample_export(
            without='<category domain="speaker_topics" nicename="cichlids"><![CDATA[CIchlids]]></category>'
        )

        self.run_import()

        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertFalse(speaker.topics_need_review)
        self.assertEqual(speaker.topic_review_note, "")

    def test_the_import_says_how_many_speakers_need_a_look(self):
        self.assertIn("2 speakers were filed under a retired topic", self.run_import())

    def test_rift_lakes_imports_onto_the_one_rift_lake_topic(self):
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertIn("Rift Lake Cichlids", speaker.topics.values_list("name", flat=True))

    def test_a_discarded_topic_is_dropped_rather_than_imported_as_other(self):
        """A discarded topic contributes no topic at all; Esther is left with Other from her retired one."""
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=673)
        self.assertEqual(list(speaker.topics.values_list("name", flat=True)), [OTHER])

    def test_topics_only_re_tags_and_touches_nothing_else(self):
        """--topics-only re-tags and touches nothing else, for re-applying the vocabulary."""
        self.run_import()
        Speaker.objects.filter(wordpress_post_id=672).update(bio="hand edited", programs="Talk one\nTalk two")
        speaker = Speaker.objects.get(wordpress_post_id=672)
        speaker.topics.set([SpeakerTopic.objects.get(name="Killifish")])

        self.run_import("--topics-only")

        speaker.refresh_from_db()
        # A full re-import would undo split_speaker_talks.
        self.assertEqual(speaker.bio, "hand edited")
        self.assertEqual(speaker.programs, "Talk one\nTalk two")
        names = list(speaker.topics.values_list("name", flat=True))
        self.assertIn("Rift Lake Cichlids", names)
        self.assertNotIn("Killifish", names)

    def test_topics_only_re_applies_the_review_flag(self):
        """The path that exists for exactly this: a vocabulary change after an import."""
        self.run_import()
        Speaker.objects.update(topics_need_review=False, topic_review_note="")
        self.run_import("--topics-only")
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertTrue(speaker.topics_need_review)
        self.assertEqual(speaker.topic_review_note, "Was on: CIchlids")

    def test_topics_only_never_creates_a_speaker(self):
        out = self.run_import("--topics-only")
        self.assertEqual(Speaker.objects.count(), 0)
        self.assertIn("0 speakers re-tagged", out)

    def test_splits_the_bio_from_the_programs_list(self):
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertEqual(speaker.bio, "Kevin breeds Central & South American cichlids.")
        self.assertEqual(speaker.programs, "Cichlids of Costa Rica")

    def test_speaker_with_no_programs_keeps_the_whole_bio(self):
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=673)
        self.assertEqual(speaker.bio, "Esther operates Aquaflora in Amsterdam.")
        self.assertEqual(speaker.programs, "")

    def test_imported_rows_are_public_and_unattributed(self):
        self.run_import()
        speaker = Speaker.objects.get(wordpress_post_id=672)
        self.assertEqual(speaker.visibility, Speaker.VISIBILITY_PUBLIC)
        self.assertTrue(speaker.imported_from_nec)
        self.assertIsNone(speaker.created_by)
        self.assertEqual(speaker.attribution, "Added from the NEC speaker database")

    def test_rerunning_updates_instead_of_duplicating(self):
        self.run_import()
        Speaker.objects.filter(wordpress_post_id=672).update(bio="edited")
        self.run_import()
        self.assertEqual(Speaker.objects.count(), 2)
        self.assertNotEqual(Speaker.objects.get(wordpress_post_id=672).bio, "edited")

    def test_dry_run_writes_nothing(self):
        self.run_import("--dry-run")
        self.assertEqual(Speaker.objects.count(), 0)

    def test_topics_outside_the_vocabulary_with_no_speakers_are_pruned(self):
        orphan = SpeakerTopic.objects.create(name="Nobody Talks About This")
        self.run_import()
        self.assertFalse(SpeakerTopic.objects.filter(pk=orphan.pk).exists())

    def test_unused_vocabulary_topics_are_kept(self):
        """They still have to appear in the add-speaker dropdown."""
        self.run_import()
        unused = SpeakerTopic.objects.get(name="Goldfish & Koi")
        self.assertEqual(unused.speakers.count(), 0)
        self.assertEqual(SpeakerTopic.objects.filter(name__in=STARTER_TOPICS).count(), len(STARTER_TOPICS))

    def test_the_import_never_widens_the_vocabulary(self):
        self.run_import()
        self.assertEqual(list(SpeakerTopic.objects.exclude(name__in=STARTER_TOPICS)), [])

    @patch("auctions.management.commands.import_nec_speakers.requests.get")
    def test_downloads_photos_by_thumbnail_id_and_by_parent(self, mock_get):
        """Kevin's photo is linked by _thumbnail_id, Esther's only by post_parent."""
        mock_get.return_value.content = tiny_jpeg()
        mock_get.return_value.raise_for_status.return_value = None
        call_command("import_nec_speakers", self.path, stdout=StringIO(), stderr=self.warnings)
        fetched = sorted(call.args[0] for call in mock_get.call_args_list)
        self.assertEqual(
            fetched,
            [
                "https://northeastcouncil.org/wp-content/uploads/esther.jpg",
                "https://northeastcouncil.org/wp-content/uploads/kevin.jpg",
            ],
        )
        # The importer swallows a failed save, so without the warnings this reads as "None is not true".
        why = self.warnings.getvalue()
        self.assertTrue(Speaker.objects.get(wordpress_post_id=672).image, why)
        self.assertTrue(Speaker.objects.get(wordpress_post_id=673).image, why)

    @patch("auctions.management.commands.import_nec_speakers.requests.get")
    def test_an_unreachable_photo_does_not_abort_the_import(self, mock_get):
        mock_get.side_effect = requests.RequestException("connection reset")
        call_command("import_nec_speakers", self.path, stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Speaker.objects.count(), 2)
        self.assertFalse(Speaker.objects.get(wordpress_post_id=672).image)

    @patch("auctions.management.commands.import_nec_speakers.requests.get")
    def test_a_photo_that_is_not_an_image_does_not_abort_the_import(self, mock_get):
        """A 200 carrying an HTML error page is the realistic version of this."""
        mock_get.return_value.content = b"<html>404 not found</html>"
        mock_get.return_value.raise_for_status.return_value = None
        out = StringIO()
        call_command("import_nec_speakers", self.path, stdout=out, stderr=StringIO())
        self.assertEqual(Speaker.objects.count(), 2)
        self.assertFalse(Speaker.objects.get(wordpress_post_id=672).image)
        self.assertIn("2 failed", out.getvalue())

    def test_a_speaker_is_linked_to_a_site_account_by_email(self):
        """The NEC export has no emails, so this is exercised with one that does."""
        user = User.objects.create_user("kevin", "kevin@example.com", "pw")
        path = write_sample_export(bio_extra=" Reach me at kevin@example.com")
        call_command("import_nec_speakers", path, "--skip-images", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Speaker.objects.get(wordpress_post_id=672).user, user)

    def test_no_account_means_no_link(self):
        self.run_import()
        self.assertIsNone(Speaker.objects.get(wordpress_post_id=672).user)

    def test_an_ambiguous_email_links_to_nobody(self):
        """Two accounts on one address link to nobody: guessing would hand a record to the wrong person."""
        User.objects.create_user("kevin1", "kevin@example.com", "pw")
        User.objects.create_user("kevin2", "kevin@example.com", "pw")
        path = write_sample_export(bio_extra=" Reach me at kevin@example.com")
        call_command("import_nec_speakers", path, "--skip-images", stdout=StringIO(), stderr=StringIO())
        self.assertIsNone(Speaker.objects.get(wordpress_post_id=672).user)

    def test_clean_text_collapses_nbsp_runs(self):
        self.assertEqual(clean_text("a\xa0\xa0 b\n\nc"), "a b c")

    def test_canonical_topic_name_folds_aliases_onto_the_vocabulary(self):
        self.assertEqual(canonical_topic_name("Africa"), "African Cichlids")
        self.assertEqual(canonical_topic_name("Reef & Brackish"), "Reef & Invertebrates")
        self.assertIsNone(canonical_topic_name("   "))

    def test_a_retired_topic_lands_on_other_and_asks_for_a_human(self):
        """Both spellings of the old cichlids topic, and the invertebrates one, land on Other and ask for review."""
        for name in ("CIchlids", "Cichids", "Invertebrates", "Freshwater Invertebrates"):
            self.assertEqual(canonical_topic_name(name), OTHER, name)
            self.assertTrue(topic_needs_review(name), name)

    def test_a_topic_still_in_the_vocabulary_is_not_flagged(self):
        for name in ("Africa", "Shrimp", "Plants", "Underwater Basket Weaving", ""):
            self.assertFalse(topic_needs_review(name), name)

    def test_shrimp_is_its_own_topic_and_snails_are_not(self):
        """The invertebrates split: shrimp got a row of their own, snails go to Other."""
        self.assertIn("Shrimp", STARTER_TOPICS)
        self.assertEqual(canonical_topic_name("Shrimp"), "Shrimp")
        self.assertEqual(canonical_topic_name("Snails"), OTHER)

    def test_every_lake_lands_on_the_one_rift_lake_topic(self):
        """One topic for all three lakes: the export's "Rift Lakes" doesn't say which."""
        for name in ("Rift Lakes", "Lake Malawi", "Tanganyika", "Lake Victoria Region"):
            self.assertEqual(canonical_topic_name(name), "Rift Lake Cichlids", name)

    def test_the_meaningless_old_topics_are_dropped_rather_than_becoming_other(self):
        """The meaningless old topics are dropped rather than becoming Other: 112 of 405 speakers carried one."""
        self.assertIsNone(canonical_topic_name("Freshwater species"))
        self.assertIsNone(canonical_topic_name("General"))

    def test_an_unrecognised_topic_becomes_other_rather_than_a_new_row(self):
        self.assertEqual(canonical_topic_name("Underwater Basket Weaving"), OTHER)

    def test_every_alias_points_at_a_real_vocabulary_entry(self):
        """A typo in the alias table would quietly send a whole topic into Other."""
        from auctions.speaker_topics import TOPIC_ALIASES

        self.assertEqual(sorted(set(TOPIC_ALIASES.values()) - set(STARTER_TOPICS)), [])

    def test_no_name_is_both_discarded_and_mapped(self):
        """No name is both discarded and mapped, which would be a silent dead alias."""
        from auctions.speaker_topics import DISCARDED_TOPICS, TOPIC_ALIASES

        self.assertEqual(sorted(DISCARDED_TOPICS & set(TOPIC_ALIASES)), [])
        self.assertEqual(sorted(DISCARDED_TOPICS & {name.casefold() for name in STARTER_TOPICS}), [])

    def test_a_review_name_is_not_also_an_alias_or_a_topic(self):
        """A review name isn't also an alias or a topic, which would silence the flag."""
        from auctions.speaker_topics import DISCARDED_TOPICS, REVIEW_TOPICS, TOPIC_ALIASES

        self.assertEqual(sorted(REVIEW_TOPICS & set(TOPIC_ALIASES)), [])
        self.assertEqual(sorted(REVIEW_TOPICS & DISCARDED_TOPICS), [])
        self.assertEqual(sorted(REVIEW_TOPICS & {name.casefold() for name in STARTER_TOPICS}), [])


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerAccessTests(TestCase):
    """Who can see the directory at all."""

    def setUp(self):
        self.nec_club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.other_club = Club.objects.create(name="Ordinary Club", is_nec_club=False)
        self.officer = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.nec_club, user=self.officer, name="Officer", permission_view=True)
        self.plain_member = User.objects.create_user("plain", "plain@example.com", "pw")
        # A member of the NEC club with no permission at all.
        ClubMember.objects.create(club=self.nec_club, user=self.plain_member, name="Plain")
        self.outsider = User.objects.create_user("outsider", "outsider@example.com", "pw")
        ClubMember.objects.create(club=self.other_club, user=self.outsider, name="Outsider", permission_admin=True)
        self.superuser = User.objects.create_superuser("root", "root@example.com", "pw")
        self.speaker = Speaker.objects.create(name="Talker, Terry")

    def get(self, user, url=None):
        client = Client()
        client.force_login(user)
        return client.get(url or reverse("speaker_list"))

    def test_club_officer_can_see_the_directory(self):
        self.assertEqual(self.get(self.officer).status_code, 200)

    def test_superuser_can_see_the_directory(self):
        self.assertEqual(self.get(self.superuser).status_code, 200)

    def test_the_directory_is_public(self):
        """Anyone, signed in or not, sees the list and a public speaker's page."""
        slug = self.speaker.slug
        for client in (Client(), None):
            for url in (
                reverse("speaker_list"),
                reverse("speaker_detail", kwargs={"slug": slug}),
                reverse("speaker_panel", kwargs={"slug": slug}),
            ):
                with self.subTest(url=url, signed_in=client is None):
                    response = client.get(url) if client else self.get(self.outsider, url)
                    self.assertEqual(response.status_code, 200)
                    self.assertContains(response, "Terry Talker")

    def test_adding_somebody_else_takes_admin_permission_in_any_club(self):
        """Membership, or a lesser permission, isn't the bar: admin in some club is, NEC or not."""
        for user in (self.plain_member, self.officer):
            with self.subTest(user=user.username):
                response = self.get(user, reverse("speaker_add"))
                self.assertEqual(response.status_code, 403)
                self.assertContains(response, reverse("speaker_add_self"), status_code=403)
        self.assertEqual(self.get(self.outsider, reverse("speaker_add")).status_code, 200)
        self.assertEqual(self.get(self.superuser, reverse("speaker_add")).status_code, 200)

    def test_writing_still_needs_an_account(self):
        anonymous = Client()
        slug = self.speaker.slug
        for url in (
            reverse("speaker_add"),
            reverse("speaker_add_self"),
            reverse("speaker_edit", kwargs={"slug": slug}),
        ):
            with self.subTest(url=url):
                response = anonymous.get(url)
                self.assertEqual(response.status_code, 302, f"{url} did not redirect")
                self.assertIn("/login", response.url)

    def test_no_speaker_url_is_writable_while_logged_out(self):
        anonymous = Client()
        slug = self.speaker.slug
        posts = [
            (reverse("speaker_add"), {"name": "Sneaky, Sam", "location": "x"}),
            (reverse("speaker_add_self"), {"name": "Sneaky, Sam", "location": "x"}),
            (reverse("speaker_delete", kwargs={"slug": slug}), {}),
            (reverse("speaker_tag", kwargs={"slug": slug}), {"tag": "engaging"}),
            (reverse("speaker_comment", kwargs={"slug": slug}), {"body": "hello"}),
            (reverse("speaker_claim", kwargs={"slug": slug}), {}),
        ]
        for url, payload in posts:
            with self.subTest(url=url):
                response = anonymous.post(url, payload)
                self.assertEqual(response.status_code, 302, f"{url} did not redirect")
                self.assertIn("/login", response.url)
        self.assertFalse(Speaker.objects.filter(name="Sneaky, Sam").exists())
        self.assertEqual(SpeakerTag.objects.count(), 0)
        self.assertEqual(SpeakerComment.objects.count(), 0)
        self.assertEqual(SpeakerClaim.objects.count(), 0)
        self.speaker.refresh_from_db()
        self.assertFalse(self.speaker.is_deleted)

    def test_anyone_signed_in_reads_and_comments_and_nec_clubs_tag(self):
        url = reverse("speaker_detail", kwargs={"slug": self.speaker.slug})
        SpeakerComment.objects.create(speaker=self.speaker, user=self.officer, body="Brought great fish")
        SpeakerTag.objects.create(speaker=self.speaker, user=self.officer, tag="funny")
        outsider_page = self.get(self.outsider, url)
        self.assertContains(outsider_page, "Brought great fish")
        self.assertContains(outsider_page, "Funny")
        self.assertContains(outsider_page, "Post comment")
        self.assertContains(outsider_page, "Tag this speaker")
        self.assertNotContains(Client().get(url), "Brought great fish")
        officer_page = self.get(self.officer, url)
        self.assertContains(officer_page, "Post comment")
        self.assertContains(officer_page, "Tag this speaker")
        # Tagging is open to anyone signed in, NEC club or not.
        client = Client()
        client.force_login(self.outsider)
        response = client.post(reverse("speaker_tag", kwargs={"slug": self.speaker.slug}), {"tag": "funny"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(SpeakerTag.objects.filter(speaker=self.speaker, user=self.outsider, tag="funny").exists())

    def test_an_nec_only_speaker_is_hidden_from_everyone_else(self):
        Speaker.objects.filter(pk=self.speaker.pk).update(visibility=Speaker.VISIBILITY_NEC)
        url = reverse("speaker_detail", kwargs={"slug": self.speaker.slug})
        self.assertEqual(self.get(self.outsider, url).status_code, 404)
        self.assertEqual(Client().get(url).status_code, 404)
        self.assertEqual(self.get(self.officer, url).status_code, 200)
        self.assertNotContains(self.get(self.outsider), "Terry Talker")
        self.assertContains(self.get(self.officer), "Terry Talker")

    def test_any_single_club_permission_is_enough_to_tag(self):
        """Every permission flag in an NEC club opens tagging and comments, not just permission_view."""
        for field in ("permission_export", "permission_money", "permission_manage_bap", "permission_admin"):
            with self.subTest(field=field):
                user = User.objects.create_user(f"user_{field}", f"{field}@example.com", "pw")
                ClubMember.objects.create(club=self.nec_club, user=user, name=field, **{field: True})
                client = Client()
                client.force_login(user)
                response = client.post(reverse("speaker_tag", kwargs={"slug": self.speaker.slug}), {"tag": "funny"})
                self.assertEqual(response.status_code, 200)

    def test_permission_in_someone_elses_row_does_not_count(self):
        """The permission and the user have to be on the same ClubMember row."""
        lurker = User.objects.create_user("lurker", "lurker@example.com", "pw")
        ClubMember.objects.create(club=self.nec_club, user=lurker, name="Lurker")
        ClubMember.objects.create(club=self.nec_club, user=None, name="Someone Else", permission_admin=True)
        self.assertEqual(self.get(lurker, reverse("speaker_add")).status_code, 403)


class SpeakerListTests(TestCase):
    """Filtering, distance, and the map payload."""

    def setUp(self):
        # Providence, RI
        self.club = Club.objects.create(
            name="NEC Club", is_nec_club=True, latitude=41.8240, longitude=-71.4128, location="Providence, RI"
        )
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.user, name="Officer", permission_admin=True)
        self.client = Client()
        self.client.force_login(self.user)

        # get_or_create: migration 0374 seeds these, but a --keepdb run after a flush starts without them.
        self.catfish, _ = SpeakerTopic.objects.get_or_create(name="Catfish")
        self.plants, _ = SpeakerTopic.objects.get_or_create(name="Plants")
        # ~40 miles from Providence
        self.nearby = Speaker.objects.create(
            name="Boston, Bob", location="Boston, MA", latitude=42.3601, longitude=-71.0589
        )
        self.nearby.topics.add(self.catfish)
        # ~2500 miles away
        self.faraway = Speaker.objects.create(
            name="Angeles, Los", location="Los Angeles, CA", latitude=34.0522, longitude=-118.2437
        )
        self.faraway.topics.add(self.plants)
        self.unlocated = Speaker.objects.create(name="Nowhere, Nora")
        self.unlocated.topics.add(self.catfish)

    def list_url(self, **params):
        query = "&".join(f"{key}={value}" for key, value in params.items())
        return reverse("speaker_list") + (f"?{query}" if query else "")

    def names_in(self, response):
        body = response.content.decode()
        return {speaker.display_name for speaker in Speaker.objects.all() if speaker.display_name in body}

    def test_lists_every_speaker_by_default(self):
        response = self.client.get(self.list_url())
        self.assertEqual(self.names_in(response), {"Bob Boston", "Los Angeles", "Nora Nowhere"})

    def test_club_param_sets_the_distance_origin(self):
        response = self.client.get(self.list_url(club=self.club.slug))
        self.assertContains(response, "miles")
        self.assertContains(response, self.club.name)

    def test_the_list_is_newest_first(self):
        """Sorting by `name` sorted "Last, First" under a column showing "First Last"."""
        body = self.client.get(self.list_url()).content.decode()
        self.assertLess(body.index("Nora Nowhere"), body.index("Los Angeles"))
        self.assertLess(body.index("Los Angeles"), body.index("Bob Boston"))

    def test_newest_first_wins_even_with_an_origin(self):
        """Distance used to take over the moment a club had coordinates."""
        body = self.client.get(self.list_url(club=self.club.slug)).content.decode()
        self.assertLess(body.index("Nora Nowhere"), body.index("Bob Boston"))

    def test_sorting_by_location_puts_the_nearest_first(self):
        """Distance didn't go away, it moved to the column header."""
        body = self.client.get(self.list_url(club=self.club.slug, sort="location")).content.decode()
        self.assertLess(body.index("Bob Boston"), body.index("Los Angeles"))

    def test_speakers_without_coordinates_sort_last(self):
        """A plain ascending sort on a NULL distance would fill page one with them."""
        body = self.client.get(self.list_url(club=self.club.slug, sort="location")).content.decode()
        self.assertLess(body.index("Bob Boston"), body.index("Nora Nowhere"))
        self.assertLess(body.index("Los Angeles"), body.index("Nora Nowhere"))

    def test_sorting_by_location_without_an_origin_sorts_by_the_text(self):
        """There is nothing to measure from, but the column still has to do something."""
        body = self.client.get(self.list_url(sort="location")).content.decode()
        self.assertLess(body.index("Bob Boston"), body.index("Los Angeles"))

    def test_a_speaker_added_today_gets_a_new_badge(self):
        body = self.client.get(self.list_url()).content.decode()
        self.assertIn("New</span>", body)

    def test_an_old_speaker_does_not(self):
        old = timezone.now() - datetime.timedelta(days=NEW_SPEAKER_DAYS + 1)
        Speaker.objects.update(createdon=old)
        self.assertNotIn("New</span>", self.client.get(self.list_url()).content.decode())

    def test_the_imported_batch_does_not_badge_the_whole_directory(self):
        Speaker.objects.update(imported_from_nec=True)
        self.assertNotIn("New</span>", self.client.get(self.list_url()).content.decode())

    def test_the_page_controls_are_styled(self):
        """The django-tables2 default template renders them as unstyled bare <li><a>."""
        for index in range(30):
            Speaker.objects.create(name=f"Filler, Number {index}", location="Providence, RI")
        body = self.client.get(self.list_url()).content.decode()
        self.assertIn("page-item", body)
        self.assertIn("page-link", body)

    def test_distance_filter_excludes_speakers_that_are_too_far(self):
        response = self.client.get(self.list_url(club=self.club.slug, distance=100))
        names = self.names_in(response)
        self.assertIn("Bob Boston", names)
        self.assertNotIn("Los Angeles", names)

    def test_distance_filter_excludes_speakers_with_no_location(self):
        """An unknown location can't be claimed to be nearby."""
        response = self.client.get(self.list_url(club=self.club.slug, distance=5000))
        self.assertNotIn("Nora Nowhere", self.names_in(response))

    def test_distance_filter_is_ignored_without_an_origin(self):
        response = self.client.get(self.list_url(distance=10))
        self.assertEqual(len(self.names_in(response)), 3)

    def test_a_club_the_user_has_no_permission_in_is_not_used_as_the_origin(self):
        stranger_club = Club.objects.create(
            name="Stranger Club", is_nec_club=True, latitude=34.0522, longitude=-118.2437
        )
        response = self.client.get(self.list_url(club=stranger_club.slug))
        self.assertNotContains(response, "Stranger Club")

    def test_falls_back_to_the_users_own_location(self):
        self.user.userdata.latitude = 41.8240
        self.user.userdata.longitude = -71.4128
        self.user.userdata.save()
        response = self.client.get(self.list_url())
        self.assertContains(response, "your location")
        self.assertContains(response, "miles")

    def test_topic_filter(self):
        response = self.client.get(self.list_url(topic=self.catfish.slug))
        names = self.names_in(response)
        self.assertEqual(names, {"Bob Boston", "Nora Nowhere"})

    def test_text_search_covers_name_bio_and_location(self):
        Speaker.objects.filter(pk=self.faraway.pk).update(bio="An expert on driftwood")
        self.assertIn("Los Angeles", self.names_in(self.client.get(self.list_url(query="driftwood"))))
        self.assertIn("Bob Boston", self.names_in(self.client.get(self.list_url(query="boston"))))

    def test_mapped_keyword_filters_to_speakers_with_coordinates(self):
        names = self.names_in(self.client.get(self.list_url(query="mapped")))
        self.assertNotIn("Nora Nowhere", names)
        self.assertIn("Bob Boston", names)

    def test_tag_keyword_filters_by_tag(self):
        SpeakerTag.objects.create(speaker=self.nearby, user=self.user, tag="remote")
        names = self.names_in(self.client.get(self.list_url(query="remote")))
        self.assertEqual(names, {"Bob Boston"})

    def test_untagged_keyword(self):
        SpeakerTag.objects.create(speaker=self.nearby, user=self.user, tag="remote")
        self.assertNotIn("Bob Boston", self.names_in(self.client.get(self.list_url(query="untagged"))))

    def test_deleted_speakers_never_appear(self):
        Speaker.objects.filter(pk=self.nearby.pk).update(is_deleted=True)
        self.assertNotIn("Bob Boston", self.names_in(self.client.get(self.list_url())))

    def test_map_payload_only_holds_speakers_with_coordinates(self):
        response = self.client.get(self.list_url())
        payload = response.context["speakers_json"]
        self.assertEqual({row["name"] for row in payload}, {"Bob Boston", "Los Angeles"})
        self.assertEqual(response.context["unmapped_count"], 1)

    def test_map_payload_follows_the_filters(self):
        response = self.client.get(self.list_url(topic=self.plants.slug))
        self.assertEqual({row["name"] for row in response.context["speakers_json"]}, {"Los Angeles"})

    def test_a_search_that_finds_nobody_offers_to_add_them(self):
        response = self.client.get(self.list_url(query="Wanda Missing"))
        self.assertContains(response, "Add a speaker")
        self.assertContains(response, "name=Wanda+Missing")

    def test_the_empty_state_does_not_prefill_a_keyword_as_a_name(self):
        response = self.client.get(self.list_url(query="untagged", topic=self.plants.slug))
        self.assertContains(response, "Add a speaker")
        self.assertNotContains(response, "name=untagged")

    def test_the_unlisted_member_check_is_skipped_on_htmx_requests(self):
        """The unlisted-member check is skipped on htmx requests: it reads every speaker name."""
        ClubMember.objects.create(club=self.club, name="Sally Speaker")
        response = self.client.get(self.list_url(), headers={"hx-request": "true"})
        self.assertFalse(response.context["has_unlisted_members"])

    def test_htmx_response_carries_the_map_payload_out_of_band(self):
        """The htmx response carries the map payload out of band, keeping the map in sync with the table."""
        response = self.client.get(self.list_url(query="boston"), headers={"hx-request": "true"})
        self.assertContains(response, 'id="speaker-map-payload" hx-swap-oob="true"')
        self.assertNotContains(response, "<html")

    def test_the_topic_menu_lists_every_topic_in_use(self):
        response = self.client.get(self.list_url())
        self.assertContains(response, f'value="{self.catfish.slug}"')
        self.assertContains(response, f'value="{self.plants.slug}"')
        self.assertContains(response, "Any topic")

    def test_the_topic_menu_button_names_the_topic_being_filtered_by(self):
        response = self.client.get(self.list_url(topic=self.catfish.slug))
        self.assertEqual(response.context["selected_topic_label"], "Catfish")
        self.assertEqual(self.client.get(self.list_url()).context["selected_topic_label"], "")

    def test_keywords_without_a_menu_entry_still_filter(self):
        """photo/mapped/myclub were dropped from the Filters menu, not from the search box."""
        self.assertNotContains(self.client.get(self.list_url()), 'data-filter-key="photo"')
        names = self.names_in(self.client.get(self.list_url(query="mapped")))
        self.assertNotIn("Nora Nowhere", names)

    def test_a_radius_typed_into_the_search_box_filters_by_distance(self):
        names = self.names_in(self.client.get(self.list_url(club=self.club.slug, query="within 100 miles")))
        self.assertIn("Bob Boston", names)
        self.assertNotIn("Los Angeles", names)

    def test_the_radius_phrase_is_not_also_searched_for_as_text(self):
        """The radius phrase isn't also searched as text, which would match nobody's bio."""
        for phrase in ("within 100 miles", "100 miles", "100mi"):
            names = self.names_in(self.client.get(self.list_url(club=self.club.slug, query=phrase)))
            self.assertIn("Bob Boston", names, msg=f"{phrase} found nobody")

    def test_the_word_miles_on_its_own_is_still_a_text_search(self):
        Speaker.objects.filter(pk=self.faraway.pk).update(bio="Ships fish miles from home")
        names = self.names_in(self.client.get(self.list_url(query="miles")))
        self.assertEqual(names, {"Los Angeles"})


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerTaggingTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.user, name="Officer", permission_view=True)
        self.other = User.objects.create_user("other", "other@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.other, name="Other", permission_view=True)
        self.speaker = Speaker.objects.create(name="Talker, Terry")
        self.client = Client()
        self.client.force_login(self.user)
        self.url = reverse("speaker_tag", kwargs={"slug": self.speaker.slug})

    def test_posting_a_tag_adds_it(self):
        response = self.client.post(self.url, {"tag": "engaging"})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(SpeakerTag.objects.filter(speaker=self.speaker, user=self.user, tag="engaging").exists())

    def test_posting_the_same_tag_again_removes_it(self):
        self.client.post(self.url, {"tag": "engaging"})
        self.client.post(self.url, {"tag": "engaging"})
        self.assertEqual(SpeakerTag.objects.filter(speaker=self.speaker).count(), 0)

    def test_an_unknown_tag_is_rejected(self):
        self.assertEqual(self.client.post(self.url, {"tag": "smells_nice"}).status_code, 404)
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_tag_counts_are_per_tag_across_users(self):
        self.client.post(self.url, {"tag": "engaging"})
        other_client = Client()
        other_client.force_login(self.other)
        other_client.post(self.url, {"tag": "engaging"})
        other_client.post(self.url, {"tag": "funny"})
        counts = {value: count for value, _label, _group, count in self.speaker.tag_counts()}
        self.assertEqual(counts, {"engaging": 2, "funny": 1})

    def test_one_user_cannot_stack_the_same_tag(self):
        SpeakerTag.objects.create(speaker=self.speaker, user=self.user, tag="funny")
        # get_or_create in the view, plus a unique constraint underneath it.
        SpeakerTag.objects.get_or_create(speaker=self.speaker, user=self.user, tag="funny")
        self.assertEqual(SpeakerTag.objects.filter(speaker=self.speaker, tag="funny").count(), 1)

    def test_the_panel_shows_tag_counts(self):
        self.client.post(self.url, {"tag": "book_again"})
        response = self.client.get(reverse("speaker_panel", kwargs={"slug": self.speaker.slug}))
        self.assertContains(response, "Would book again")

    def test_an_imported_speaker_says_it_came_from_the_nec(self):
        Speaker.objects.filter(pk=self.speaker.pk).update(
            imported_from_nec=True, source_url="https://northeastcouncil.org/speaker/someone/"
        )
        response = Client().get(reverse("speaker_panel", kwargs={"slug": self.speaker.slug}))
        self.assertContains(response, "Originally from the")
        self.assertContains(response, 'href="https://northeastcouncil.org/speaker/someone/"')

    def test_no_longer_speaking_is_available(self):
        response = self.client.post(self.url, {"tag": "no_longer_speaking"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No longer speaking")
        self.assertTrue(SpeakerTag.objects.filter(speaker=self.speaker, tag="no_longer_speaking").exists())

    def test_the_retired_tags_are_gone(self):
        """The retired tags are gone: what a speaker charges isn't a badge, and "responsive" was a fact about
        one club's emails.
        """
        for tag in ("donates_fee", "no_fee", "responsive"):
            with self.subTest(tag=tag):
                self.assertNotIn(tag, SpeakerTag.TAG_LABELS)
                self.assertEqual(self.client.post(self.url, {"tag": tag}).status_code, 404)

    def test_the_retired_tags_are_not_offered_as_filters(self):
        from auctions.filters import SpeakerFilter

        self.assertNotIn("nofee", SpeakerFilter.TAG_TOKENS)

    def test_every_tag_definition_has_a_group(self):
        groups = dict(SpeakerTag.grouped_definitions())
        self.assertEqual(sum(len(tags) for tags in groups.values()), len(SpeakerTag.TAG_DEFINITIONS))
        self.assertEqual(set(groups), {SpeakerTag.GROUP_TALK, SpeakerTag.GROUP_LOGISTICS})


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerCommentTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.user, name="Officer", permission_view=True)
        self.other = User.objects.create_user("other", "other@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.other, name="Other", permission_view=True)
        self.speaker = Speaker.objects.create(name="Talker, Terry")
        self.client = Client()
        self.client.force_login(self.user)
        self.url = reverse("speaker_comment", kwargs={"slug": self.speaker.slug})

    def test_posting_a_comment(self):
        response = self.client.post(self.url, {"body": "Excellent talk on plecos."})
        self.assertEqual(response.status_code, 200)
        comment = SpeakerComment.objects.get()
        self.assertEqual(comment.body, "Excellent talk on plecos.")
        self.assertEqual(comment.user, self.user)

    def test_a_comment_records_the_users_only_nec_club_without_showing_it(self):
        """The club is kept for the admin, but readers see the person, not the club."""
        response = self.client.post(self.url, {"body": "Good stuff"})
        comment = SpeakerComment.objects.get()
        self.assertEqual(comment.club, self.club)
        self.assertNotIn(self.club.name, comment.author_username)
        self.assertNotContains(response, self.club.name)

    def test_an_empty_comment_is_rejected(self):
        self.client.post(self.url, {"body": "   "})
        self.assertEqual(SpeakerComment.objects.count(), 0)

    def test_deleting_your_own_comment(self):
        self.client.post(self.url, {"body": "Mistake"})
        comment = SpeakerComment.objects.get()
        response = self.client.post(
            reverse("speaker_comment_delete", kwargs={"slug": self.speaker.slug, "pk": comment.pk})
        )
        self.assertEqual(response.status_code, 200)
        comment.refresh_from_db()
        self.assertTrue(comment.is_deleted)

    def test_you_cannot_delete_someone_elses_comment(self):
        self.client.post(self.url, {"body": "Mine"})
        comment = SpeakerComment.objects.get()
        other_client = Client()
        other_client.force_login(self.other)
        response = other_client.post(
            reverse("speaker_comment_delete", kwargs={"slug": self.speaker.slug, "pk": comment.pk})
        )
        self.assertEqual(response.status_code, 403)
        comment.refresh_from_db()
        self.assertFalse(comment.is_deleted)

    def test_deleted_comments_are_hidden_from_the_panel(self):
        self.client.post(self.url, {"body": "Gone soon"})
        SpeakerComment.objects.update(is_deleted=True)
        response = self.client.get(reverse("speaker_panel", kwargs={"slug": self.speaker.slug}))
        self.assertNotContains(response, "Gone soon")


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerCreateDeleteTests(TestCase):
    def setUp(self):
        self.club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        self.user.first_name = "Ada"
        self.user.last_name = "Officer"
        self.user.save()
        ClubMember.objects.create(club=self.club, user=self.user, name="Ada Officer", permission_admin=True)
        self.other = User.objects.create_user("other", "other@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.other, name="Other", permission_view=True)
        self.client = Client()
        self.client.force_login(self.user)

    def payload(self, **extra):
        payload = {"name": "Nobody, Ned", "bio": "", "programs": "", "location": "Providence, RI"}
        payload.update(extra)
        return payload

    def add(self, **extra):
        return self.client.post(reverse("speaker_add"), self.payload(**extra))

    def test_anyone_with_access_can_add_a_speaker_who_has_no_account(self):
        response = self.add()
        self.assertEqual(response.status_code, 302)
        speaker = Speaker.objects.get(name="Nobody, Ned")
        self.assertEqual(speaker.created_by, self.user)

    def test_location_is_required_when_adding(self):
        """Without one the speaker is invisible on the map and in the distance filter."""
        response = self.add(location="")
        self.assertEqual(response.status_code, 200)
        self.assertFormError(response.context["form"], "location", "This field is required.")
        self.assertFalse(Speaker.objects.filter(name="Nobody, Ned").exists())

    def test_location_is_not_forced_when_editing_an_imported_speaker(self):
        """Location isn't required when editing an imported speaker: 405 of them have none."""
        from auctions.forms import SpeakerForm

        speaker = Speaker.objects.create(name="Imported, Ivy", imported_from_nec=True)
        form = SpeakerForm(instance=speaker)
        self.assertFalse(form.fields["location"].required)

    def test_new_speakers_default_to_public(self):
        self.add()
        self.assertEqual(Speaker.objects.get(name="Nobody, Ned").visibility, Speaker.VISIBILITY_PUBLIC)

    def test_visibility_is_picked_on_the_form(self):
        self.add(visibility=Speaker.VISIBILITY_LINK)
        self.assertEqual(Speaker.objects.get(name="Nobody, Ned").visibility, Speaker.VISIBILITY_LINK)

    def test_an_unknown_visibility_is_refused(self):
        response = self.add(visibility="everyone")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Speaker.objects.filter(name="Nobody, Ned").exists())

    def test_users_cannot_invent_topics(self):
        """The vocabulary is closed; the form offers no way to add to it."""
        from auctions.forms import SpeakerForm

        self.assertNotIn("new_topics", SpeakerForm().fields)
        before = set(SpeakerTopic.objects.values_list("name", flat=True))
        self.add()
        self.assertEqual(set(SpeakerTopic.objects.values_list("name", flat=True)), before)

    def test_a_topic_from_the_vocabulary_can_be_picked(self):
        ensure_speaker_topics()
        topic = SpeakerTopic.objects.get(name="Killifish")
        self.add(topics=[topic.pk])
        self.assertEqual(list(Speaker.objects.get(name="Nobody, Ned").topics.all()), [topic])

    def test_the_form_does_not_ask_which_club(self):
        """It's worked out from where they came from, not asked for."""
        from auctions.forms import SpeakerForm

        self.assertNotIn("club", SpeakerForm().fields)
        response = self.client.get(reverse("speaker_add"))
        self.assertNotContains(response, "Adding on behalf of")

    def test_attribution_names_the_user_and_their_only_club(self):
        self.add()
        speaker = Speaker.objects.get(name="Nobody, Ned")
        self.assertEqual(speaker.attribution, "Added by Ada Officer (NEC Club)")

    def test_the_club_the_page_was_opened_from_wins(self):
        second = Club.objects.create(name="Second Club", is_nec_club=True)
        ClubMember.objects.create(club=second, user=self.user, name="Ada Officer", permission_admin=True)
        self.client.post(f"{reverse('speaker_add')}?club={second.slug}", self.payload())
        self.assertEqual(Speaker.objects.get(name="Nobody, Ned").club, second)

    def test_no_club_is_recorded_when_the_user_is_in_several(self):
        """No club is recorded when the user is in several: a wrong attribution is worse than none."""
        second = Club.objects.create(name="Second Club", is_nec_club=True)
        ClubMember.objects.create(club=second, user=self.user, name="Ada Officer", permission_admin=True)
        self.add()
        speaker = Speaker.objects.get(name="Nobody, Ned")
        self.assertIsNone(speaker.club)
        self.assertEqual(speaker.attribution, "Added by Ada Officer")

    def test_attribution_without_a_club(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", created_by=self.user)
        self.assertEqual(speaker.attribution, "Added by Ada Officer")

    def test_the_creator_can_delete_their_speaker(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", created_by=self.user)
        response = self.client.post(reverse("speaker_delete", kwargs={"slug": speaker.slug}))
        self.assertEqual(response.status_code, 302)
        speaker.refresh_from_db()
        self.assertTrue(speaker.is_deleted)

    def test_someone_else_cannot_delete_it(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", created_by=self.user)
        other_client = Client()
        other_client.force_login(self.other)
        response = other_client.post(reverse("speaker_delete", kwargs={"slug": speaker.slug}))
        self.assertEqual(response.status_code, 403)
        speaker.refresh_from_db()
        self.assertFalse(speaker.is_deleted)

    def test_imported_speakers_cannot_be_deleted_by_ordinary_users(self):
        """Nobody "added" them, so nobody but a superuser owns them."""
        speaker = Speaker.objects.create(name="Imported, Ivy", imported_from_nec=True, created_by=None)
        response = self.client.post(reverse("speaker_delete", kwargs={"slug": speaker.slug}))
        self.assertEqual(response.status_code, 403)

    def test_the_delete_button_only_renders_for_the_creator(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", created_by=self.user)
        url = reverse("speaker_panel", kwargs={"slug": speaker.slug})
        self.assertContains(self.client.get(url), "Delete")
        other_client = Client()
        other_client.force_login(self.other)
        self.assertNotContains(other_client.get(url), "Remove this speaker?")

    def test_editing_is_restricted_to_the_creator(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", created_by=self.user)
        url = reverse("speaker_edit", kwargs={"slug": speaker.slug})
        self.assertEqual(self.client.get(url).status_code, 200)
        other_client = Client()
        other_client.force_login(self.other)
        self.assertEqual(other_client.get(url).status_code, 403)

    def test_add_form_prefills_from_the_club_member_prompt(self):
        response = self.client.get(reverse("speaker_add") + "?name=Jane+Aquarist&email=jane@example.com")
        self.assertEqual(response.context["form"].initial["name"], "Jane Aquarist")
        self.assertEqual(response.context["form"].initial["email"], "jane@example.com")

    def test_the_banner_shows_when_a_club_member_is_not_in_the_directory(self):
        ClubMember.objects.create(club=self.club, name="Sally Speaker", email="sally@example.com")
        response = self.client.get(reverse("speaker_list"))
        self.assertTrue(response.context["has_unlisted_members"])
        self.assertContains(response, "Do any of your club members give talks?")
        self.assertContains(response, "Add them</a>")

    def test_the_banner_names_nobody(self):
        """It's a nudge, not an accusation that a particular member gives talks."""
        ClubMember.objects.create(club=self.club, name="Sally Speaker", email="sally@example.com")
        response = self.client.get(reverse("speaker_list"))
        self.assertNotContains(response, "Sally Speaker")

    def test_a_member_already_in_the_directory_does_not_count_as_unlisted(self):
        """A member already in the directory isn't unlisted: "Speaker, Sally" and "Sally Speaker" are one person."""
        ClubMember.objects.filter(club=self.club).delete()
        ClubMember.objects.create(club=self.club, user=self.user, name="Sally Speaker", permission_admin=True)
        Speaker.objects.create(name="Speaker, Sally")
        response = self.client.get(reverse("speaker_list"))
        self.assertFalse(response.context["has_unlisted_members"])
        self.assertNotContains(response, "Do any of your club members give talks?")


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerModelTests(TestCase):
    def test_display_name_reverses_last_comma_first(self):
        self.assertEqual(Speaker(name="Cumberton, Kevin").display_name, "Kevin Cumberton")

    def test_display_name_leaves_other_shapes_alone(self):
        self.assertEqual(Speaker(name="Jungle Bob").display_name, "Jungle Bob")
        self.assertEqual(Speaker(name="McKeighen, Jr., Ken").display_name, "McKeighen, Jr., Ken")

    def test_who_each_visibility_is_listed_for(self):
        officer = User.objects.create_user("lister", "lister@example.com", "pw")
        superuser = User.objects.create_superuser("root2", "root2@example.com", "pw")
        for name, visibility in (
            ("Public, Paula", Speaker.VISIBILITY_PUBLIC),
            ("Members, Mo", Speaker.VISIBILITY_SIGNED_IN),
            ("Club, Cleo", Speaker.VISIBILITY_NEC),
            ("Link, Lou", Speaker.VISIBILITY_LINK),
            ("Hidden, Hal", Speaker.VISIBILITY_HIDDEN),
        ):
            Speaker.objects.create(name=name, visibility=visibility)

        def names(user, nec_member):
            return set(Speaker.listed_for(user, nec_member).values_list("name", flat=True))

        self.assertEqual(names(AnonymousUser(), False), {"Public, Paula"})
        self.assertEqual(names(officer, False), {"Public, Paula", "Members, Mo"})
        self.assertEqual(names(officer, True), {"Public, Paula", "Members, Mo", "Club, Cleo"})
        self.assertEqual(len(names(superuser, False)), 5)

    def test_a_signed_in_only_page_is_for_anyone_signed_in(self):
        speaker = Speaker.objects.create(name="Members, Mo", visibility=Speaker.VISIBILITY_SIGNED_IN)
        stranger = User.objects.create_user("stranger", "stranger@example.com", "pw")
        self.assertTrue(speaker.can_be_viewed_by(stranger, False))
        self.assertFalse(speaker.can_be_viewed_by(AnonymousUser(), True, speaker.link_key))
        self.assertFalse(speaker.is_indexable)

    def test_a_link_only_page_needs_its_key(self):
        speaker = Speaker.objects.create(name="Link, Lou", visibility=Speaker.VISIBILITY_LINK)
        self.assertTrue(speaker.link_key)
        stranger = User.objects.create_user("stranger", "stranger@example.com", "pw")
        self.assertFalse(speaker.can_be_viewed_by(stranger, True))
        self.assertFalse(speaker.can_be_viewed_by(stranger, True, "wrong"))
        self.assertTrue(speaker.can_be_viewed_by(stranger, False, speaker.link_key))
        self.assertIn(speaker.link_key, speaker.share_url)

    def test_a_hidden_page_is_only_for_its_owner(self):
        owner = User.objects.create_user("owner", "owner@example.com", "pw")
        stranger = User.objects.create_user("stranger", "stranger@example.com", "pw")
        speaker = Speaker.objects.create(name="Hidden, Hal", visibility=Speaker.VISIBILITY_HIDDEN, user=owner)
        self.assertTrue(speaker.can_be_viewed_by(owner, False))
        self.assertFalse(speaker.can_be_viewed_by(stranger, True, speaker.link_key))

    def test_a_speaker_added_today_is_recently_added(self):
        self.assertTrue(Speaker.objects.create(name="Fresh, Fred").is_recently_added)

    def test_a_speaker_added_last_year_is_not(self):
        Speaker.objects.create(name="Old, Ollie")
        Speaker.objects.update(createdon=timezone.now() - datetime.timedelta(days=NEW_SPEAKER_DAYS + 1))
        self.assertFalse(Speaker.objects.get(name="Old, Ollie").is_recently_added)

    def test_the_imported_batch_is_never_new(self):
        """All 405 landed at once; badging them all would make the badge mean nothing."""
        self.assertFalse(Speaker.objects.create(name="Seeded, Sam", imported_from_nec=True).is_recently_added)

    def test_an_unsaved_speaker_has_no_created_date_to_go_on(self):
        """`createdon` is auto_now_add, so it's None until the first save."""
        self.assertFalse(Speaker(name="Unsaved, Uma").is_recently_added)


class SplitSpeakerTalksTests(TestCase):
    """The talk-list splitter, and above all its refusal to accept a rewritten split."""

    RUN_ON = (
        "Killifish of Madagascar Filtration: Making a Debruyn Filter and a Working Mattenfilter "
        "Demo (Workshop) Seahorses, Pipefish, and Seadragons This Is the Golden Age of Aquarium Fish"
    )
    GOOD_SPLIT = [
        "Killifish of Madagascar",
        "Filtration: Making a Debruyn Filter and a Working Mattenfilter Demo (Workshop)",
        "Seahorses, Pipefish, and Seadragons",
        "This Is the Golden Age of Aquarium Fish",
    ]

    def setUp(self):
        self.speaker = Speaker.objects.create(name="Pierce, Richard", programs=self.RUN_ON)

    def faithful(self, talks):
        from auctions.management.commands.split_speaker_talks import split_is_faithful

        return split_is_faithful(self.RUN_ON, talks)

    def test_a_clean_split_is_accepted(self):
        self.assertTrue(self.faithful(self.GOOD_SPLIT))

    def test_whitespace_differences_are_tolerated(self):
        self.assertTrue(self.faithful([talk.replace(" ", "  ") for talk in self.GOOD_SPLIT]))

    def test_a_reworded_title_is_rejected(self):
        """A reworded talk title is rejected: a club could book a talk the speaker doesn't give."""
        reworded = list(self.GOOD_SPLIT)
        reworded[0] = "Killifishes of Madagascar"
        self.assertFalse(self.faithful(reworded))

    def test_a_dropped_title_is_rejected(self):
        self.assertFalse(self.faithful(self.GOOD_SPLIT[:-1]))

    def test_an_invented_title_is_rejected(self):
        self.assertFalse(self.faithful([*self.GOOD_SPLIT, "Cichlids of Lake Malawi"]))

    def test_reordered_titles_are_rejected(self):
        self.assertFalse(self.faithful(list(reversed(self.GOOD_SPLIT))))

    def test_an_empty_split_is_rejected(self):
        self.assertFalse(self.faithful([]))
        self.assertFalse(self.faithful(["", "   "]))

    @patch("auctions.management.commands.split_speaker_talks.get_provider")
    def test_a_faithful_split_is_written_one_per_line(self, mock_provider):
        mock_provider.return_value = self._fake_provider({"talks": self.GOOD_SPLIT})
        call_command("split_speaker_talks", stdout=StringIO(), stderr=StringIO())
        self.speaker.refresh_from_db()
        self.assertEqual(self.speaker.programs, "\n".join(self.GOOD_SPLIT))

    @patch("auctions.management.commands.split_speaker_talks.get_provider")
    def test_an_unfaithful_split_leaves_the_speaker_untouched(self, mock_provider):
        mock_provider.return_value = self._fake_provider({"talks": ["Something Else Entirely"]})
        out = StringIO()
        call_command("split_speaker_talks", stdout=out, stderr=StringIO())
        self.speaker.refresh_from_db()
        self.assertEqual(self.speaker.programs, self.RUN_ON)
        self.assertIn("1 rejected", out.getvalue())

    @patch("auctions.management.commands.split_speaker_talks.get_provider")
    def test_dry_run_writes_nothing(self, mock_provider):
        mock_provider.return_value = self._fake_provider({"talks": self.GOOD_SPLIT})
        call_command("split_speaker_talks", "--dry-run", stdout=StringIO(), stderr=StringIO())
        self.speaker.refresh_from_db()
        self.assertEqual(self.speaker.programs, self.RUN_ON)

    @patch("auctions.management.commands.split_speaker_talks.get_provider")
    def test_already_split_speakers_are_skipped(self, mock_provider):
        provider = self._fake_provider({"talks": self.GOOD_SPLIT})
        mock_provider.return_value = provider
        Speaker.objects.filter(pk=self.speaker.pk).update(programs="One talk\nAnother talk")
        call_command("split_speaker_talks", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(provider.calls, 0)

    def _fake_provider(self, data):
        from auctions.llm import LLMResult

        class FakeProvider:
            model = "fake"
            name = "fake"

            def __init__(self):
                self.calls = 0

            def is_configured(self):
                return True

            def complete_json(self, system, messages, max_tokens=None):
                self.calls += 1
                return LLMResult(data=data, model="fake")

        return FakeProvider()


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerPhotoTests(WritableMediaRoot, TestCase):
    """The photo field reuses LotImage's handling: upload or URL, with the same validation."""

    def setUp(self):
        self.club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.user, name="Officer", permission_view=True)
        self.client = Client()
        self.client.force_login(self.user)

    def form(self, **data):
        from auctions.forms import SpeakerForm

        payload = {"name": "Nobody, Ned", "bio": "", "programs": "", "url": "", "location": "Providence, RI"}
        payload.update(data)
        return SpeakerForm(payload)

    def test_a_photo_url_is_accepted(self):
        form = self.form(url="https://example.com/photo.jpg")
        self.assertTrue(form.is_valid(), form.errors)

    def test_a_url_that_is_not_an_image_is_rejected(self):
        form = self.form(url="https://example.com/not-a-photo")
        self.assertFalse(form.is_valid())
        self.assertIn("url", form.errors)

    def test_a_corrupt_upload_is_a_field_error_not_a_500(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from auctions.forms import SpeakerForm

        broken = SimpleUploadedFile("photo.jpg", b"this is not a jpeg", content_type="image/jpeg")
        form = SpeakerForm(
            {"name": "Nobody, Ned", "bio": "", "programs": "", "url": "", "location": "Providence, RI"},
            {"image": broken},
        )
        self.assertFalse(form.is_valid())
        self.assertIn("image", form.errors)

    def test_a_real_upload_is_accepted_and_thumbnailed(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from auctions.forms import SpeakerForm

        good = SimpleUploadedFile("photo.jpg", tiny_jpeg(), content_type="image/jpeg")
        form = SpeakerForm(
            {"name": "Nobody, Ned", "bio": "", "programs": "", "url": "", "location": "Providence, RI"},
            {"image": good},
        )
        self.assertTrue(form.is_valid(), form.errors)
        speaker = form.save()
        self.assertTrue(speaker.image)
        self.assertTrue(speaker.thumbnail_url)

    def test_the_url_is_used_when_there_is_no_upload(self):
        speaker = Speaker.objects.create(name="Nobody, Ned", url="https://example.com/photo.jpg")
        self.assertEqual(speaker.thumbnail_url, "https://example.com/photo.jpg")
        self.assertEqual(speaker.display_url, "https://example.com/photo.jpg")

    def test_no_photo_at_all_is_none(self):
        speaker = Speaker.objects.create(name="Nobody, Ned")
        self.assertIsNone(speaker.thumbnail_url)
        self.assertIsNone(speaker.display_url)


@override_settings(SINGLE_CLUB_MODE=False)
class SpeakerPaletteRouteTests(TestCase):
    """The command palette's speaker scope, including its access rule."""

    def setUp(self):
        from django.test import RequestFactory

        from auctions import palette_routes

        self.palette_routes = palette_routes
        self.factory = RequestFactory()
        self.club = Club.objects.create(name="NEC Club", is_nec_club=True)
        self.officer = User.objects.create_user("officer", "officer@example.com", "pw")
        ClubMember.objects.create(club=self.club, user=self.officer, name="Officer", permission_view=True)
        self.outsider = User.objects.create_user("outsider", "outsider@example.com", "pw")
        self.speaker = Speaker.objects.create(name="O'Leary, Rachel", visibility=Speaker.VISIBILITY_NEC)
        self.route = palette_routes.ROUTES["speaker_detail"]

    def resolve(self, user, target):
        request = self.factory.get("/")
        request.user = user
        request.palette_page = None
        return self.palette_routes.resolve_route(request, self.route, {"target": target})

    def test_finds_a_speaker_by_their_spoken_name(self):
        """The directory stores "O'Leary, Rachel"; people say "Rachel O'Leary"."""
        result = self.resolve(self.officer, "Rachel O'Leary")
        self.assertEqual(result.get("url"), self.speaker.get_absolute_url())

    def test_finds_a_speaker_by_last_name(self):
        self.assertEqual(self.resolve(self.officer, "O'Leary").get("url"), self.speaker.get_absolute_url())

    def test_an_unknown_name_is_an_error_not_a_wrong_page(self):
        self.assertIn("error", self.resolve(self.officer, "Nobody At All"))

    def test_the_nec_rule_holds_in_the_palette_too(self):
        """The NEC rule holds in the palette too, or it would confirm a speaker exists to someone who can't
        open them.
        """
        result = self.resolve(self.outsider, "Rachel O'Leary")
        self.assertIn("error", result)
        self.assertNotIn("url", result)

    def test_a_public_speaker_is_reachable_by_anyone(self):
        public = Speaker.objects.create(name="Public, Paula")
        self.assertEqual(self.resolve(self.outsider, "Paula Public").get("url"), public.get_absolute_url())

    def test_a_deleted_speaker_is_not_reachable(self):
        Speaker.objects.filter(pk=self.speaker.pk).update(is_deleted=True)
        self.assertIn("error", self.resolve(self.officer, "Rachel O'Leary"))


@override_settings(SINGLE_CLUB_MODE=False, ENABLE_CLUB_FINDER=True)
class SpeakerNavigationTests(TestCase):
    """The directory is in the Clubs menu, under Find a club, and no longer in the club sidebar."""

    def setUp(self):
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        self.client = Client()
        self.client.force_login(self.user)

    def club_page(self, is_nec_club):
        club = Club.objects.create(name="A Club", is_nec_club=is_nec_club)
        ClubMember.objects.create(club=club, user=self.user, name="Officer", permission_admin=True)
        return self.client.get(reverse("club_admin", kwargs={"slug": club.slug}))

    def test_the_clubs_menu_has_find_a_speaker_under_find_a_club(self):
        for is_nec_club in (True, False):
            with self.subTest(is_nec_club=is_nec_club):
                body = self.club_page(is_nec_club).content.decode()
                link = f'href="{reverse("speaker_list")}">Find a speaker</a>'
                self.assertIn(link, body)
                self.assertLess(body.index(">Find a club</a>"), body.index(link))

    def test_the_club_sidebar_has_no_speakers_link(self):
        self.assertNotContains(self.club_page(is_nec_club=True), "Find speakers")


@override_settings(SINGLE_CLUB_MODE=False)
class ClubSidebarAuctionLinkTests(TestCase):
    """Running-the-room links belong to in-person auctions only."""

    IN_PERSON_ONLY = ("Set lot winners", "Checkout", "Print labels")

    def setUp(self):
        self.user = User.objects.create_user("officer", "officer@example.com", "pw")
        self.club = Club.objects.create(name="A Club")
        ClubMember.objects.create(club=self.club, user=self.user, name="Officer", permission_admin=True)
        self.client = Client()
        self.client.force_login(self.user)

    def sidebar_for(self, is_online):
        import datetime

        from django.utils import timezone

        from auctions.models import Auction

        auction = Auction.objects.create(
            created_by=self.user,
            title="An auction",
            is_online=is_online,
            club=self.club,
            date_start=timezone.now() - datetime.timedelta(days=1),
            date_end=timezone.now() + datetime.timedelta(days=1),
        )
        Club.objects.filter(pk=self.club.pk).update(current_auction=auction)
        return self.client.get(reverse("club_admin", kwargs={"slug": self.club.slug}))

    def test_in_person_auctions_keep_the_room_links(self):
        response = self.sidebar_for(is_online=False)
        for label in self.IN_PERSON_ONLY:
            self.assertContains(response, label)

    def test_online_auctions_do_not_show_them(self):
        response = self.sidebar_for(is_online=True)
        for label in self.IN_PERSON_ONLY:
            self.assertNotContains(response, label)

    def test_online_auctions_keep_the_links_that_do_apply(self):
        """A guard against gating too much away along with the in-person links."""
        response = self.sidebar_for(is_online=True)
        for label in ("Rules", "Lots", "Add user"):
            self.assertContains(response, label)


class SoundAlikeSearchTests(TestCase):
    """A misspelled or nicknamed name still finds the speaker (``SpeakerFilter.speaker_search``)."""

    @classmethod
    def setUpTestData(cls):
        cls.smith = Speaker.objects.create(name="Smith, Robert", bio="Keeps killifish.")
        cls.other = Speaker.objects.create(name="Jones, Alice", bio="Keeps plants.")

    def search(self, text):
        from auctions.filters import SpeakerFilter

        return list(SpeakerFilter({"query": text}, queryset=Speaker.objects.all()).qs)

    def test_soundex(self):
        from auctions.filters import soundex

        self.assertEqual(soundex("Smith"), "S530")
        self.assertEqual(soundex("Smyth"), "S530")
        self.assertEqual(soundex("Robert"), soundex("Rupert"))
        self.assertEqual(soundex(""), "")

    def test_a_misspelled_surname_finds_the_speaker(self):
        self.assertEqual(self.search("Smyth"), [self.smith])
        self.assertEqual(self.search("Robert Smythe"), [self.smith])

    def test_a_nickname_finds_the_speaker(self):
        Speaker.objects.create(name="Robert Fry")
        self.assertEqual([speaker.name for speaker in self.search("Bob Fry")], ["Robert Fry"])

    def test_it_doesnt_match_everyone(self):
        self.assertEqual(self.search("Smyth Alice"), [])
        self.assertEqual(self.search("plants"), [self.other])


class TagSpeakerToolTests(TestCase):
    """``tag_speaker``: the page's tag buttons for an agent, on the same pages, setting rather than toggling."""

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user("tagger", "tagger@example.com", "pw")
        cls.other = User.objects.create_user("other", "other@example.com", "pw")
        cls.speaker = Speaker.objects.create(name="Talker, Terry")
        cls.twin_a = Speaker.objects.create(name="Smith, Sam", location="Ohio")
        cls.twin_b = Speaker.objects.create(name="Smith, Sam", location="Maine")
        cls.hidden = Speaker.objects.create(name="Hidden, Hank", visibility=Speaker.VISIBILITY_HIDDEN)
        cls.nec_only = Speaker.objects.create(name="Nec, Nora", visibility=Speaker.VISIBILITY_NEC)
        cls.link_only = Speaker.objects.create(name="Link, Lou", visibility=Speaker.VISIBILITY_LINK)

    def tag(self, user=None, **params):
        from django.test import RequestFactory

        from auctions import palette_actions

        request = RequestFactory().post("/")
        request.user = user or self.user
        return palette_actions.tag_speaker(request, params)

    def tags(self, speaker, user=None):
        return set(SpeakerTag.objects.filter(speaker=speaker, user=user or self.user).values_list("tag", flat=True))

    def test_it_is_an_mcp_write_for_anyone_signed_in(self):
        from auctions import palette_actions
        from auctions.mcp import tools

        action = palette_actions.get_action("tag_speaker")
        self.assertTrue(action.mcp_only)
        self.assertTrue(action.idempotent)
        self.assertIn("tag_speaker", {tool["name"] for tool in tools.tool_descriptors(self.user)})
        self.assertNotIn("tag_speaker", {tool["name"] for tool in tools.tool_descriptors(self.user, writes=False)})

    def test_tagging_by_link_value_or_label(self):
        result = self.tag(speaker=f"https://auction.fish{self.speaker.get_absolute_url()}", tag="no_longer_speaking")
        self.assertTrue(result["ok"], result)
        self.tag(speaker=self.speaker.slug, tag="Would book again")
        self.tag(speaker="Terry Talker", tag="presents-remotely")
        self.assertEqual(self.tags(self.speaker), {"no_longer_speaking", "book_again", "remote"})

    def test_tagging_twice_keeps_one_tag_and_false_takes_it_off(self):
        self.tag(speaker=self.speaker.slug, tag="funny")
        self.tag(speaker=self.speaker.slug, tag="funny")
        self.assertEqual(SpeakerTag.objects.filter(speaker=self.speaker, tag="funny").count(), 1)
        result = self.tag(speaker=self.speaker.slug, tag="funny", tagged="false")
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.tags(self.speaker), set())
        # Taking off a tag you never gave is not an error, and nobody else's goes.
        SpeakerTag.objects.create(speaker=self.speaker, user=self.other, tag="funny")
        self.assertTrue(self.tag(speaker=self.speaker.slug, tag="funny", tagged=False)["ok"])
        self.assertEqual(self.tags(self.speaker, self.other), {"funny"})

    def test_the_undo_flips_it_back(self):
        result = self.tag(speaker=self.speaker.slug, tag="engaging")
        self.tag(**result["undo"]["params"])
        self.assertEqual(self.tags(self.speaker), set())

    def test_an_unknown_tag_or_missing_speaker_is_refused(self):
        self.assertIn("error", self.tag(speaker=self.speaker.slug, tag="smells_nice"))
        self.assertIn("error", self.tag(tag="funny"))
        self.assertIn("error", self.tag(speaker="Nobody Atall Xyzzy", tag="funny"))
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_two_speakers_with_one_name_asks_which(self):
        result = self.tag(speaker="Sam Smith", tag="funny")
        self.assertIn("more_info_needed", result)
        self.assertEqual(len(result["options"]), 2)
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_pages_the_web_page_wont_tag_are_refused(self):
        for speaker in (self.hidden, self.nec_only, self.link_only):
            self.assertIn("error", self.tag(speaker=speaker.slug, tag="funny"), speaker)
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_a_superuser_and_an_nec_club_can_tag_nec_pages_but_not_hidden_ones(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "pw")
        self.assertTrue(self.tag(user=admin, speaker=self.nec_only.slug, tag="funny")["ok"])
        self.assertIn("error", self.tag(user=admin, speaker=self.hidden.slug, tag="funny"))
        club = Club.objects.create(name="NEC Club", is_nec_club=True)
        ClubMember.objects.create(club=club, user=self.other, name="Other", permission_view=True)
        self.assertTrue(self.tag(user=self.other, speaker=self.nec_only.slug, tag="funny")["ok"])

    def test_a_deleted_speaker_is_not_found(self):
        Speaker.objects.filter(pk=self.speaker.pk).update(is_deleted=True)
        self.assertIn("error", self.tag(speaker=self.speaker.slug, tag="funny"))

    def test_a_name_that_only_sounds_alike_asks_instead_of_tagging(self):
        self.assertNotIn("ok", self.tag(speaker="Terri Taker", tag="no_longer_speaking"))
        self.assertNotIn("ok", self.tag(speaker="Terry", tag="no_longer_speaking"))
        Speaker.objects.create(name="Mentor, Mia", bio="Studied under Terry Talker for years.")
        self.assertIn("more_info_needed", self.tag(speaker="Studied under", tag="funny"))
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_a_tagged_value_it_cant_read_is_refused(self):
        self.assertIn("error", self.tag(speaker=self.speaker.slug, tag="funny", tagged="remove"))
        self.assertEqual(SpeakerTag.objects.count(), 0)

    def test_a_call_that_changes_nothing_has_no_undo(self):
        SpeakerTag.objects.create(speaker=self.speaker, user=self.user, tag="book_again")
        self.assertNotIn("undo", self.tag(speaker=self.speaker.slug, tag="book_again"))
        self.assertNotIn("undo", self.tag(speaker=self.speaker.slug, tag="funny", tagged=False))

    def test_a_superuser_never_matches_a_page_that_cant_be_tagged(self):
        admin = User.objects.create_superuser("boss", "boss@example.com", "pw")
        Speaker.objects.create(name="Smith, Sam", visibility=Speaker.VISIBILITY_HIDDEN)
        result = self.tag(user=admin, speaker="Sam Smith", tag="funny")
        self.assertEqual(
            {row["speaker"] for row in result["options"]},
            {self.twin_a.get_absolute_url(), self.twin_b.get_absolute_url()},
        )
        self.assertIn("error", self.tag(user=admin, speaker="Hank Hidden", tag="funny"))
