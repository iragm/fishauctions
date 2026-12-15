"""The ``gift_card_code`` email (``tasks.send_gift_card_codes``): a gift card lot's code, sent to its winner."""

from django.db import migrations

TEXT = """{% load email_tags %}Hey {{ first_name|default:"there" }},

{% autoescape off %}Thanks for paying. Here is the gift card code for {{ lot_name }}:

{{ code }}

The lot: {{ lot_url }}{% endautoescape %}
{% email_footer_text %}
"""
HTML = """{% extends "email/base.html" %}{% load email_tags %}
{% block content %}
Hey {{ first_name|default:"there" }},<br>
<br>
Thanks for paying. Here is the gift card code for <a href="{{ lot_url }}">{{ lot_name }}</a>:<br>
<p style="font-size: 18px;"><b>{{ code }}</b></p>
{% endblock %}
"""


def forwards(apps, schema_editor):
    apps.get_model("post_office", "EmailTemplate").objects.update_or_create(
        name="gift_card_code",
        language="",
        defaults={
            "subject": "{% autoescape off %}Your gift card code for {{ lot_name }}{% endautoescape %}",
            "content": TEXT,
            "html_content": HTML,
        },
    )


def backwards(apps, schema_editor):
    apps.get_model("post_office", "EmailTemplate").objects.filter(name="gift_card_code").delete()


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0556_lot_gift_card_code"),
        ("post_office", "0011_models_help_text"),
    ]

    operations = [migrations.RunPython(forwards, backwards)]
