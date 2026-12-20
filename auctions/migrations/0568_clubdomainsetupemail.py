from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0567_mcp_tool_problems_and_auction_pin"),
    ]

    operations = [
        migrations.CreateModel(
            name="ClubDomainSetupEmail",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("hostname", models.CharField(max_length=253, unique=True)),
                ("sent_on", models.DateTimeField(auto_now_add=True)),
            ],
        ),
    ]
