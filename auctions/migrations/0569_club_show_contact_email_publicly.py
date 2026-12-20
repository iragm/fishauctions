from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0568_clubdomainsetupemail"),
    ]

    operations = [
        migrations.AddField(
            model_name="club",
            name="show_contact_email_publicly",
            field=models.BooleanField(
                default=False,
                help_text="Off: only the club's admins see it. Replies still reach it.",
                verbose_name="Show email address publicly",
            ),
        ),
    ]
