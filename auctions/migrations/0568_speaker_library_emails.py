"""``ClubMember.admin_since``, when the speaker and library emails (``auctions/speaker_library_emails.py``)
count from, and ``Speaker.possible_duplicate_of``, the name match found when a speaker is added.

Existing admins count from when they joined the club, so they are in the one-time backfill.
"""

import django.db.models.deletion
from django.db import migrations, models
from django.db.models import F


def stamp_admins(apps, schema_editor):
    apps.get_model("auctions", "ClubMember").objects.filter(permission_admin=True, admin_since__isnull=True).update(
        admin_since=F("createdon")
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0567_mcp_tool_problems_and_auction_pin"),
    ]

    operations = [
        migrations.AddField(
            model_name="clubmember",
            name="admin_since",
            field=models.DateTimeField(
                blank=True,
                editable=False,
                help_text="When this member was first made a club admin; set on save.  The speaker and library emails (auctions/speaker_library_emails.py) go a few days after.",
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="speaker",
            name="possible_duplicate_of",
            field=models.ForeignKey(
                blank=True,
                editable=False,
                help_text="An older speaker with the same name, found when this one was added. find_duplicate_speakers lists the pair first.",
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="possible_duplicates",
                to="auctions.speaker",
            ),
        ),
        migrations.RunPython(stamp_admins, migrations.RunPython.noop),
    ]
