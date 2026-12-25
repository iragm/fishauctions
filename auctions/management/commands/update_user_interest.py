from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand

from auctions.models import Bid, PageView, UserInterestCategory


def updateInterest(category, user, weight):
    UserInterestCategory.add_interest(user, category, weight)
    return


class Command(BaseCommand):
    help = "Update how interested a given user is in all categories. \
        This will reset all user data.  It needs to be run only if the BID_WEIGHT or VIEW_WEIGHT settings change"

    def handle(self, *args, **options):
        self.stdout.write("Creating userdata")
        users = User.objects.all()
        for user in users:
            # Only rows with a category to credit: most page views aren't of a lot, and a lot may have no
            # category. Either one crashed the run after this user's interests were already deleted.
            allBids = (
                Bid.objects.exclude(is_deleted=True)
                .filter(user=user, lot_number__species_category__isnull=False)
                .select_related("lot_number__species_category")
            )
            pageViews = PageView.objects.filter(user=user, lot_number__species_category__isnull=False).select_related(
                "lot_number__species_category"
            )
            # remove all user interests
            UserInterestCategory.objects.filter(user=user).delete()
            # regenerate them
            for item in allBids:
                # bids weigh more than views
                updateInterest(item.lot_number.species_category, user, settings.BID_WEIGHT)
            for item in pageViews:
                updateInterest(item.lot_number.species_category, user, settings.VIEW_WEIGHT)
