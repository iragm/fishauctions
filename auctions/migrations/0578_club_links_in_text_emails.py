"""Wrap every stored email's text part in ``{% club_links %}``, as ``email/base.html`` wraps the HTML part,
so a text email about a club with a live website links to that website too
(:func:`auctions.club_sites.on_club_site`)."""

from django.db import migrations

OPEN = "{% load email_tags %}{% club_links %}"
CLOSE = "{% endclub_links %}"


def forwards(apps, schema_editor):
    EmailTemplate = apps.get_model("post_office", "EmailTemplate")
    for template in EmailTemplate.objects.all():
        body = template.content or ""
        if body.strip() and OPEN not in body:
            template.content = OPEN + body + CLOSE
            template.save(update_fields=["content"])


def backwards(apps, schema_editor):
    EmailTemplate = apps.get_model("post_office", "EmailTemplate")
    for template in EmailTemplate.objects.all():
        body = template.content or ""
        if body.startswith(OPEN) and body.endswith(CLOSE):
            template.content = body[len(OPEN) : -len(CLOSE)]
            template.save(update_fields=["content"])


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0577_club_site_layout"),
        ("post_office", "0011_models_help_text"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
