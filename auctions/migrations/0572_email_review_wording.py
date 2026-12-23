"""Wording from the December 2026 review of every email the site sends.

Each edit replaces one exact passage in a stored template, so a template someone has since changed by
hand keeps their change. Backwards puts the old passages back.
"""

from django.db import migrations, models

#: (template, field, old, new)
EDITS = [
    # The distance and the pickup location read as a puzzle; say it plainly.
    (
        "location_check",
        "content",
        "You joined {{ tos.auction }} from about {{ tos.distance_traveled_for_user }} away from "
        "{{ tos.pickup_location }}; if that's not where you are, fix your map marker here: ",
        "You joined {{ tos.auction }}.\n\nIt looks like you're coming a long way to this auction - please "
        "verify that your location is correct here: ",
    ),
    (
        "location_check",
        "html_content",
        "You joined {{ tos.auction }} from about {{ tos.distance_traveled_for_user }} away from "
        "{{ tos.pickup_location }}; if that's not where you are, fix your map marker.<br>",
        "You joined {{ tos.auction }}.<br>\n<br>\nIt looks like you're coming a long way to this auction - "
        "please verify that your location is correct here.<br>",
    ),
    # A single bullet point on its own.
    (
        "online_pickup_tomorrow",
        "content",
        "{{ tos.pickup_time_as_localized_string }}.\n* This is a multi-location auction",
        "{{ tos.pickup_time_as_localized_string }}.  This is a multi-location auction",
    ),
    (
        "online_pickup_tomorrow",
        "html_content",
        "<b>{{ tos.pickup_time_as_localized_string }}</b>.<ul>\n<li>This is a multi-location auction",
        "<b>{{ tos.pickup_time_as_localized_string }}</b>.  This is a multi-location auction",
    ),
    (
        "online_pickup_tomorrow",
        "html_content",
        "<b>{{ tos.second_pickup_time_as_localized_string }}</b>.</li></ul>",
        "<b>{{ tos.second_pickup_time_as_localized_string }}</b>.<br>",
    ),
    ("gift_card_code", "content", "Thanks for paying. Here is", "Here is"),
    ("gift_card_code", "html_content", "Thanks for paying. Here is", "Here is"),
    # trying_to_avoid_ban is now the banned account, not a string of markup.
    (
        "user_joined_auction_despite_ban",
        "content",
        "a user you have banned in the past, {{ tos.trying_to_avoid_ban }}.",
        "a user you have banned in the past, {{ tos.trying_to_avoid_ban.username }}.",
    ),
    (
        "user_joined_auction_despite_ban",
        "html_content",
        "a user you have banned in the past, {{ tos.trying_to_avoid_ban }}.",
        'a user you have banned in the past, <a href="https://{{ domain }}/users/{{ tos.trying_to_avoid_ban.username|urlencode }}/">{{ tos.trying_to_avoid_ban.username }}</a>.',
    ),
    (
        "next_auction",
        "content",
        "Create a new auction, or if things aren't working as you want, let us know: features are added "
        "quickly and feedback improves the site for everyone.\n\nCreate a new auction: "
        "https://{{ domain }}/auctions/new/?copy={{ auction.slug }}\nLet us know: https://{{ domain }}/requests/",
        "Ready to create your club's next auction?\n\nCreate a new auction: "
        "https://{{ domain }}/auctions/new/?copy={{ auction.slug }}\n\nOr, if things aren't working as you'd "
        "like, let us know: features are added quickly and feedback improves the site for everyone.\n"
        "https://{{ domain }}/requests/",
    ),
    (
        "next_auction",
        "html_content",
        'Create a new auction, or if things aren\'t working as you want, <a href="https://{{ domain }}/requests/">let '
        "us know</a>: features are added quickly and feedback improves the site for everyone.<br>\n"
        '{% email_button %}<a href="https://{{ domain }}/auctions/new/?copy={{ auction.slug }}">Create a new '
        "auction</a>{% endemail_button %}",
        "Ready to create your club's next auction?<br>\n"
        '{% email_button %}<a href="https://{{ domain }}/auctions/new/?copy={{ auction.slug }}">Create a new '
        "auction</a>{% endemail_button %}\nOr, if things aren't working as you'd like, "
        '<a href="https://{{ domain }}/requests/">let us know</a>: features are added quickly and feedback '
        "improves the site for everyone.<br>",
    ),
    (
        "club_email_club_tools",
        "content",
        "{{ club.name }} runs its auctions here,",
        "Did you know auction.fish also offers a full suite of tools to manage every part of your club?\n\n"
        "{{ club.name }} runs its auctions here,",
    ),
    (
        "club_email_club_tools",
        "html_content",
        "{{ club.name }} runs its auctions here,",
        "Did you know auction.fish also offers a full suite of tools to manage every part of your club?<br>\n"
        "<br>\n{{ club.name }} runs its auctions here,",
    ),
    (
        "club_email_add_icon",
        "content",
        "{{ club.name }} doesn't have an icon yet;",
        "Put your club's logo on your club's pages!  {{ club.name }} doesn't have an icon yet;",
    ),
    (
        "club_email_add_icon",
        "html_content",
        "{{ club.name }} doesn't have an icon yet.<br>",
        "Put your club's logo on your club's pages!  {{ club.name }} doesn't have an icon yet.<br>",
    ),
    (
        "club_email_second_auction",
        "content",
        "there hasn't been another one since",
        "there hasn't been another auction since",
    ),
    (
        "club_email_second_auction",
        "html_content",
        "there hasn't been another one since",
        "there hasn't been another auction since",
    ),
    (
        "account_merge_suggestion",
        "content",
        "If you have more than one account, you can merge them: https://{{ domain }}/account/merge/",
        "Do you have more than one account on auction.fish?\n\nSimplify things so all your lots, invoices and "
        "information appear in one place by merging them: https://{{ domain }}/account/merge/",
    ),
    (
        "account_merge_suggestion",
        "html_content",
        "If you have more than one account, you can merge them.<br>",
        "Do you have more than one account on auction.fish?<br>\n<br>\nSimplify things so all your lots, "
        "invoices and information appear in one place by merging them.<br>",
    ),
    (
        "android_testers_invite",
        "content",
        "The Android app needs a few testers",
        "auction.fish is adding a mobile app.  This opens up some new features that aren't possible on a web "
        "site, like augmented reality viewing of lots on a table and tap to pay at the end of auctions.\n\n"
        "The Android app needs a few testers",
    ),
    (
        "android_testers_invite",
        "html_content",
        "The Android app needs a few testers",
        "auction.fish is adding a mobile app.  This opens up some new features that aren't possible on a web "
        "site, like augmented reality viewing of lots on a table and tap to pay at the end of auctions.<br><br>\n\n"
        "The Android app needs a few testers",
    ),
    # Feature emails: a sentence may run to two paragraphs, a second button, and small print.
    (
        "feature_email",
        "content",
        "{{ button }}: {{ url }}\n",
        "{{ button }}: {{ url }}\n{% if second_button %}{{ second_button }}: {{ second_url }}\n{% endif %}"
        "{% if fine_print %}\n{{ fine_print }}\n{% endif %}",
    ),
    ("feature_email", "html_content", "{{ sentence }}<br>", "{{ sentence|linebreaksbr }}<br>"),
    (
        "feature_email",
        "html_content",
        '{% email_button %}<a href="{{ url }}">{{ button }}</a>{% endemail_button %}',
        '{% email_button %}<a href="{{ url }}">{{ button }}</a>{% endemail_button %}'
        '{% if second_button %}{% email_button %}<a href="{{ second_url }}">{{ second_button }}</a>'
        "{% endemail_button %}{% endif %}"
        '{% if fine_print %}<p style="font-size: small; color: #6c757d;">{{ fine_print }}</p>{% endif %}',
    ),
    (
        "invoice_ready",
        "content",
        "${{ invoice.absolute_amount|floatformat:2}}{% if location %}",
        "${{ invoice.absolute_amount|floatformat:2}}.{% if location %}",
    ),
    (
        "invoice_ready",
        "html_content",
        "${{ invoice.absolute_amount|floatformat:2}}{% if location %}",
        "${{ invoice.absolute_amount|floatformat:2}}.{% if location %}",
    ),
]
SUBJECTS = [("lot_ended_relist", "Lot ended", "Your lot has ended")]


def _apply(apps, pairs, subjects):
    EmailTemplate = apps.get_model("post_office", "EmailTemplate")
    for name, field, old, new in pairs:
        for template in EmailTemplate.objects.filter(name=name):
            value = getattr(template, field) or ""
            if old in value:
                setattr(template, field, value.replace(old, new, 1))
                template.save(update_fields=[field])
    for name, old, new in subjects:
        EmailTemplate.objects.filter(name=name, subject=old).update(subject=new)


def forwards(apps, schema_editor):
    _apply(apps, EDITS, SUBJECTS)


def backwards(apps, schema_editor):
    _apply(
        apps,
        [(name, field, new, old) for name, field, old, new in reversed(EDITS)],
        [(name, new, old) for name, old, new in SUBJECTS],
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0571_speaker_library_emails"),
        ("post_office", "0011_models_help_text"),
    ]

    operations = [
        migrations.AlterField(
            model_name="auctioncampaign",
            name="promo_key",
            field=models.CharField(
                blank=True,
                editable=False,
                help_text="auction:user on promo rows and view:auction:user on join-reminder rows: the database, not a read-then-write, is what stops two runs (or two page views) making a second email.",
                max_length=50,
                null=True,
                unique=True,
            ),
        ),
        migrations.RunPython(forwards, backwards),
    ]
