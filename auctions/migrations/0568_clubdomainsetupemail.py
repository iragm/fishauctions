import django.db.models.deletion
from django.db import migrations, models


def backfill(apps, schema_editor):
    """A domain already emailed before this table existed isn't emailed again."""
    Domain = apps.get_model("auctions", "ClubSiteDomain")
    Sent = apps.get_model("auctions", "ClubDomainSetupEmail")
    seen = set()
    for hostname, club_id in Domain.objects.filter(emailed_on__isnull=False).values_list("hostname", "site__club_id"):
        key = (club_id, hostname.lower())
        if key not in seen:
            seen.add(key)
            Sent.objects.create(club_id=club_id, hostname=hostname.lower())


class Migration(migrations.Migration):
    dependencies = [
        ("auctions", "0567_mcp_tool_problems_and_auction_pin"),
    ]

    operations = [
        migrations.CreateModel(
            name="ClubDomainSetupEmail",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("hostname", models.CharField(max_length=253)),
                ("sent_on", models.DateTimeField(auto_now_add=True)),
                (
                    "club",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="domain_setup_emails",
                        to="auctions.club",
                    ),
                ),
            ],
            options={"unique_together": {("club", "hostname")}},
        ),
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
