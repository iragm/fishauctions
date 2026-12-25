import logging

from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth.models import User
from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand
from django.db.models import Exists, OuterRef, Q
from django.urls import reverse
from post_office import mail

from auctions.models import ChatSubscription

logger = logging.getLogger(__name__)


# import csv
class Command(BaseCommand):
    help = "Send emails to lot creators about activity on their lots"

    def handle(self, *args, **options):
        current_site = Site.objects.get_current()
        # Only people with a live subscription: both counts below are zero without one, and asking
        # every account on the site for them cost three queries an account, daily.
        users = (
            User.objects.filter(
                Q(userdata__email_me_when_people_comment_on_my_lots=True)
                | Q(userdata__email_me_about_new_chat_replies=True)
            )
            .filter(Exists(ChatSubscription.objects.filter(user=OuterRef("pk"), unsubscribed=False)))
            .select_related("userdata")
        )
        for user in users:
            try:
                if (
                    user.userdata.email_me_when_people_comment_on_my_lots and user.userdata.my_lot_subscriptions_count
                ) or (user.userdata.email_me_about_new_chat_replies and user.userdata.other_lot_subscriptions_count):
                    # collapse_key folds repeated chat pushes so a phone that was off shows one
                    # notification, not a backlog. Non-push users are emailed exactly as before.
                    from auctions.notifications import notify_user

                    notify_user(
                        user,
                        category="chat",
                        title="New replies on your lots",
                        body="You have unread comments on lots you're watching.",
                        url=f"https://{current_site.domain}{reverse('watched')}",
                        send_email=lambda user=user: mail.send(
                            user.email,
                            template="unread_chat_messages",
                            context={
                                "name": user.first_name,
                                "domain": current_site.domain,
                                "data": user.userdata,
                                "unsubscribe": user.userdata.unsubscribe_link,
                            },
                        ),
                        collapse_key="chat",
                    )
                    user.userdata.mark_all_subscriptions_notified()
            except SoftTimeLimitExceeded:
                # An Exception subclass: swallowing it ran the loop on to the hard kill.
                raise
            except Exception:
                logger.exception("email_unseen_chats failed for user %s", user.pk)
                continue
