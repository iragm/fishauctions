"""Point the "auction created" email's add-a-pickup-location link at the real route.

The stored template linked ``/locations/new/?next=/auctions/<slug>``, which is no URL (a 404); the page is
``/auctions/<slug>/locations/new/``.
"""

import re

from django.db import migrations

#: Also matches a copy re-spaced in the admin (``{{ auction.slug }}``).
OLD = re.compile(r"/locations/new/\?next=/auctions/\{\{\s*auction\.slug\s*\}\}/?")
NEW = "/auctions/{{auction.slug}}/locations/new/"


def forwards(apps, schema_editor):
    EmailTemplate = apps.get_model("post_office", "EmailTemplate")
    for template in EmailTemplate.objects.all():
        changed = []
        for field in ("content", "html_content"):
            body = getattr(template, field) or ""
            new_body = OLD.sub(NEW, body)
            if new_body != body:
                setattr(template, field, new_body)
                changed.append(field)
        if changed:
            template.save(update_fields=changed)


def backwards(apps, schema_editor):
    # Nothing to undo: the new link is right on every version of the site that has this route.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0578_club_links_in_text_emails"),
        ("post_office", "0011_models_help_text"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
