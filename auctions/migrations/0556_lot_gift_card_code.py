from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0555_club_site_round5"),
    ]

    operations = [
        migrations.AddField(
            model_name="lot",
            name="gift_card_code",
            field=models.CharField(blank=True, default="", editable=False, max_length=200),
        ),
        migrations.AddField(
            model_name="lot",
            name="gift_card_code_sent_on",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name="lot",
            name="gift_card_code_sent_to",
            field=models.EmailField(blank=True, default="", editable=False, max_length=254),
        ),
    ]
