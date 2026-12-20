from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0567_mcp_tool_problems_and_auction_pin"),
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
