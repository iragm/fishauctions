from django.core.management.base import BaseCommand
from django.db.models import Count, Max
from webpush.models import SubscriptionInfo


class Command(BaseCommand):
    help = "Duplicate subscriptions can be created, this removes them.  See https://github.com/safwanrahman/django-webpush/issues/135"

    def handle(self, *args, **options):
        # Each group of identical auth and p256dh keeps its newest row, as before; every older copy goes in one run, not one a run.
        duplicates = (
            SubscriptionInfo.objects.values("auth", "p256dh")
            .annotate(newest_id=Max("id"), count_id=Count("id"))
            .filter(count_id__gt=1)
        )
        for entry in duplicates:
            SubscriptionInfo.objects.filter(
                auth=entry["auth"], p256dh=entry["p256dh"], id__lt=entry["newest_id"]
            ).delete()
