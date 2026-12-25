import logging

from allauth.account.models import EmailAddress
from django.core.management.base import BaseCommand
from django.utils import timezone

from auctions.account_deletion import delete_account

logger = logging.getLogger(__name__)

#: A bot account is one that never came back, which a week is long enough to tell from a slow verifier.
MINIMUM_ACCOUNT_AGE = timezone.timedelta(days=7)


class Command(BaseCommand):
    help = "Remove users with no verified email who were only active on the day they joined"

    def handle(self, *args, **options):
        emails = EmailAddress.objects.filter(
            verified=False, primary=True, user__date_joined__lte=timezone.now() - MINIMUM_ACCOUNT_AGE
        ).select_related("user__userdata")
        for email in emails:
            time_difference = email.user.userdata.last_activity - email.user.date_joined
            if time_difference < timezone.timedelta(hours=24):
                user = email.user
                logger.info("Deleting bot user %s", user.pk)
                # The normal deletion first, which takes them off the clubs' mailing lists too; then the
                # empty shell goes, since a bot left nothing for other rows to point at.
                delete_account(user)
                user.delete()
