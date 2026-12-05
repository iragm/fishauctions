"""The ``second_auction`` club email (``auctions/club_emails.py``): a check-in with a club that ran one
auction here and no second."""

from django.db import migrations

SECOND_TEXT = """{% load email_tags %}Hey {{ user.first_name|default:"there" }},

{% autoescape off %}{{ club.name }} ran {{ auction.title }} on auction.fish a couple of months ago, and there hasn't been another one since. Did something get in the way? Just reply to this email; I read every answer.{% endautoescape %}

Stop emails about features: https://{{ domain }}/notifications/
{% email_footer_text %}
"""
SECOND_HTML = """{% extends "email/base.html" %}{% load email_tags %}
{% block content %}
Hey {{ user.first_name|default:"there" }},<br>
<br>
{{ club.name }} ran {{ auction.title }} on auction.fish a couple of months ago, and there hasn't been another one since. Did something get in the way? Just reply to this email; I read every answer.<br>
<p style="font-size: small;"><a href="https://{{ domain }}/notifications/">Stop emails about features</a></p>
{% endblock %}
"""


def forwards(apps, schema_editor):
    apps.get_model("post_office", "EmailTemplate").objects.update_or_create(
        name="club_email_second_auction",
        language="",
        defaults={
            "subject": "{% autoescape off %}{{ subject }}{% endautoescape %}",
            "content": SECOND_TEXT,
            "html_content": SECOND_HTML,
        },
    )


def backwards(apps, schema_editor):
    apps.get_model("post_office", "EmailTemplate").objects.filter(name="club_email_second_auction").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0548_club_site_domain_checks"),
        ("post_office", "0011_models_help_text"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
