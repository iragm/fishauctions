from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0555_club_site_round5"),
    ]

    operations = [
        migrations.AddField(
            model_name="userapikey",
            name="for_admin",
            field=models.BooleanField(
                default=False,
                help_text="A superuser's read-only key for /mcp/admin/. It opens nothing else, and stops working if its owner stops being a superuser.",
            ),
        ),
    ]
