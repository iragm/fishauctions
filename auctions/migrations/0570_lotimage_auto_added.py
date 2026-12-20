from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0569_club_show_contact_email_publicly"),
    ]

    operations = [
        migrations.AddField(
            model_name="lotimage",
            name="auto_added",
            field=models.BooleanField(
                blank=True,
                default=False,
                help_text="Put here by the site from another lot of the same species (auctions.species_images), not by the seller.  It shares that picture's file, is marked representative, and goes when the seller adds their own.",
            ),
        ),
    ]
