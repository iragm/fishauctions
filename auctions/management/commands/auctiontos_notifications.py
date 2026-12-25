"""The participant emails that follow joining an auction, run every few minutes by cron: welcome,
location checks, the day-before pickup email for online auctions, print reminders, and the reminder to
join an auction someone looked at.
"""

import datetime
import logging

from django.conf import settings
from django.contrib.sites.models import Site
from django.core.management.base import BaseCommand
from django.urls import reverse
from django.utils import timezone
from post_office import mail

from auctions import logistics
from auctions.email_routing import email_routing_enabled
from auctions.models import (
    Auction,
    AuctionCampaign,
    AuctionTOS,
    Lot,
    PushNotificationSent,
)
from auctions.notifications import CATEGORY_ACCOUNT, CATEGORY_AUCTION_REMINDER, CATEGORY_PROMO, notify_user

#: How long after an online auction ends its sellers can still be reminded to print their labels.
PRINT_REMINDER_WINDOW = datetime.timedelta(days=3)
#: Joined from further than this (miles) from their pickup location, and someone is asked to check their map marker.
LOCATION_CHECK_MILES = 100
#: How long after joining that question is asked, and after how long it's too late to bother.
LOCATION_CHECK_DELAY = datetime.timedelta(hours=1)
LOCATION_CHECK_WINDOW = datetime.timedelta(days=2)

logger = logging.getLogger(__name__)

_TOS_PUSH_TITLES = {
    "online_auction_welcome": "You're in — {auction}",
    "in_person_auction_welcome": "You're in — {auction}",
    "auction_print_reminder": "Print your labels for {auction}",
    "reprint_reminder": "Reprint your labels for {auction}",
    "online_pickup_tomorrow": "Pickup tomorrow — {auction}",
}


def send_tos_notification(template, tos, **extra):
    current_site = Site.objects.get_current()
    ctx = {
        "domain": current_site.domain,
        "tos": tos,
        "website_focus": settings.WEBSITE_FOCUS,
        **extra,
    }
    send_kwargs = {
        "sender": tos.auction.sender_email_with_name,
        "template": template,
        "context": ctx,
    }
    if not email_routing_enabled():
        send_kwargs["headers"] = {"Reply-to": tos.auction.created_by.email}
        ctx["reply_to_email"] = tos.auction.created_by.email

    # Push for opted-in app users, otherwise email exactly as before.
    title = _TOS_PUSH_TITLES.get(template, str(tos.auction)).format(auction=tos.auction)
    auction_url = f"https://{current_site.domain}{tos.auction.get_absolute_url()}"
    notify_user(
        tos.user,
        category="auction_confirm",
        title=title,
        body=f"Tap for details about {tos.auction}.",
        url=auction_url,
        send_email=lambda: mail.send(tos.user.email, **send_kwargs),
        auction_pk=tos.auction.pk,
    )


class Command(BaseCommand):
    help = "Reminder emails confirming the auction time and location after people join"

    def handle(self, *args, **options):
        # Fixes: https://github.com/iragm/fishauctions/issues/100
        # there are currently two confirmation emails sent.  A field for an additional one (second_confirm_email_sent) exists, but isn't used.
        # we will only send these when people join through the website, not when you manually add them to the auction
        # Auction.delete() is a soft delete that leaves its AuctionTOS rows: nobody is welcomed to, or
        # reminded about, a deleted auction.
        # Each row's email reads its auction, user and pickup location: joined, not a query apiece.
        base_qs = (
            AuctionTOS.objects.filter(manually_added=False, user__isnull=False, auction__is_deleted=False)
            .exclude(pickup_location__pickup_by_mail=True)
            .select_related("auction", "user", "pickup_location")
        )
        welcome_email_qs = base_qs.filter(confirm_email_sent=False)
        # there's an additional filter to make sure the tos is 24 hours old here -- this is to give a better chance of the user's location being set
        online_auction_welcome = welcome_email_qs.filter(
            auction__is_online=True,
            auction__lot_submission_start_date__lte=timezone.now(),
            createdon__lte=timezone.now() - datetime.timedelta(hours=24),
        )
        for tos in online_auction_welcome:
            tos.confirm_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["confirm_email_sent"])
            if not tos.auction.closed:
                send_tos_notification("online_auction_welcome", tos)
                if tos.closer_location_savings > 9:
                    current_site = Site.objects.get_current()
                    mail.send(
                        tos.auction.created_by.email,
                        template="wrong_location_selected",
                        context={
                            "domain": current_site.domain,
                            "tos": tos,
                        },
                    )
                if tos.trying_to_avoid_ban:
                    current_site = Site.objects.get_current()
                    mail.send(
                        tos.auction.created_by.email,
                        template="user_joined_auction_despite_ban",
                        context={
                            "domain": current_site.domain,
                            "tos": tos,
                        },
                    )
        in_person_auction_welcome = welcome_email_qs.filter(
            auction__is_online=False,
            auction__lot_submission_start_date__lte=timezone.now(),
            auction__date_start__gte=timezone.now(),
        )
        for tos in in_person_auction_welcome:
            tos.confirm_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["confirm_email_sent"])
            send_tos_notification("in_person_auction_welcome", tos)
        self.send_location_checks(base_qs)
        # The day before an online auction's pickup, once bidding is over: which pickup times to come to.
        # second_confirm_email_sent is this email's flag. Only those who won or sold lots get one.
        pickup_tomorrow = base_qs.filter(
            second_confirm_email_sent=False,
            auction__is_online=True,
            auction__is_deleted=False,
            pickup_location__users_must_coordinate_pickup=False,
            pickup_location__pickup_time__gt=timezone.now(),
            pickup_location__pickup_time__lte=timezone.now() + datetime.timedelta(hours=24),
        ).select_related("auction", "pickup_location")
        for tos in pickup_tomorrow:
            if not logistics.bidding_over(tos.auction):
                # Lots are still in overtime; the next run sends it.
                continue
            tos.second_confirm_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["second_confirm_email_sent"])
            plan = tos.pickup_plan
            if plan:
                send_tos_notification("online_pickup_tomorrow", tos, plan=plan)
        print_reminder_qs = base_qs.filter(print_reminder_email_sent=False)
        online_auction_print_reminder = print_reminder_qs.filter(
            auction__is_online=True,
            auction__date_end__lte=timezone.now() - datetime.timedelta(hours=1),
            # A row linked to its account long after the auction (link_accounts, a sign-in) has the flag
            # unset too, and a reminder for an auction that ended weeks ago is only noise.
            auction__date_end__gte=timezone.now() - PRINT_REMINDER_WINDOW,
        )
        for tos in online_auction_print_reminder:
            tos.print_reminder_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["print_reminder_email_sent"])
            if tos.unbanned_lot_count:
                send_tos_notification("auction_print_reminder", tos)
        # For in-person auctions, include manually added users who have added lots themselves
        in_person_auction_print_reminder = (
            AuctionTOS.objects.filter(user__isnull=False, auction__is_deleted=False)
            .exclude(pickup_location__pickup_by_mail=True)
            .filter(
                print_reminder_email_sent=False,
                auction__is_online=False,
                auction__date_start__gte=timezone.now() + datetime.timedelta(hours=24),
                auction__date_start__lte=timezone.now() + datetime.timedelta(hours=28),
            )
            .select_related("auction", "user", "pickup_location")
        )
        for tos in in_person_auction_print_reminder:
            tos.print_reminder_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["print_reminder_email_sent"])
            if tos.self_submitted_unbanned_lot_count:
                send_tos_notification("auction_print_reminder", tos)

        # for auctions that allow buy now, we need to send a reminder email to sellers to print their lot labels
        auctions_that_need_print_reminder = Auction.objects.filter(
            is_deleted=False, is_online=False, date_online_bidding_ends__lt=timezone.now(), reprint_reminder_sent=False
        )
        for auction in auctions_that_need_print_reminder:
            auction.reprint_reminder_sent = True
            auction.save(update_fields=["reprint_reminder_sent"])
            if auction.date_start > timezone.now() + datetime.timedelta(hours=4):
                sellers_to_remind = base_qs.filter(auction=auction)
                for seller in sellers_to_remind:
                    if seller.unprinted_labels_qs.filter(label_needs_reprinting=True).count():
                        send_tos_notification("reprint_reminder", seller)

        # this is a quick reminder to join auctions that you've viewed but haven't joined.  Fixes #134
        join_auction_reminder = AuctionCampaign.objects.filter(
            kind=AuctionCampaign.KIND_VIEW,
            timestamp__lte=timezone.now() - datetime.timedelta(hours=24),
            user__isnull=False,
            email_sent=False,
            auction__isnull=False,
            auction__is_deleted=False,
            user__userdata__send_reminder_emails_about_joining_auctions=True,
        ).select_related("user", "auction")
        for campaign in join_auction_reminder:
            try:
                self.remind_to_join(campaign)
            except Exception:
                # One bad row mustn't stop everyone else's reminders, or the rest of this run.
                logger.exception("Join reminder for campaign %s failed", campaign.pk)
                AuctionCampaign.objects.filter(pk=campaign.pk).update(email_sent=True, result="ERR")

    def remind_to_join(self, campaign):
        """One "you looked but didn't join" reminder, if it's still worth sending."""
        email = campaign.user.email
        lots = Lot.objects.filter(pageview__user=campaign.user, auction=campaign.auction).distinct()
        campaign.email_sent = True
        campaign.save()
        send_email = True
        # don't send these emails if it's too late to join, such as an online auction that's ended or an in-person auction that's started
        userData = campaign.user.userdata
        latitude = userData.latitude
        longitude = userData.longitude
        if latitude and longitude:
            qs = Auction.objects.filter(pk=campaign.auction.pk)
            qs = qs.annotate(distance=Auction.get_closest_location_distance_subquery(latitude, longitude))
            auction = qs.first()
            if auction:
                limit = (
                    userData.email_me_about_new_auctions_distance
                    if auction.is_online
                    else userData.email_me_about_new_in_person_auctions_distance
                )
                if auction.distance is None:
                    # No placed pickup location: an in-person auction can't be shown to be near, so it
                    # isn't sent; an online one (mail, unplaced spots) skips the check.
                    if not auction.is_online:
                        send_email = False
                elif limit is not None and auction.distance > limit:
                    # No distance setting: no check.
                    send_email = False
        else:  # user has no location:
            send_email = False
        if campaign.auction.closed:
            send_email = False
        if not campaign.auction.is_online and campaign.auction.started:
            send_email = False
        if (
            AuctionCampaign.objects.filter(
                kind=AuctionCampaign.KIND_PROMO, user=campaign.user, auction=campaign.auction, email_sent=True
            ).exists()
            or PushNotificationSent.objects.filter(
                user=campaign.user, auction=campaign.auction, category=CATEGORY_PROMO
            ).exists()
        ):
            # The promotion already told them about this auction (a promo push that reached no phone didn't).
            send_email = False
        user_has_already_joined = AuctionTOS.objects.filter(user=campaign.user, auction=campaign.auction).first()
        # A row the club added still has a location to pick, which is what the reminder asks for.
        if user_has_already_joined and not user_has_already_joined.needs_pickup_location:
            send_email = False
        if not send_email:
            campaign.result = "ERR"
            campaign.save()
        else:
            current_site = Site.objects.get_current()
            ctx = {
                "domain": current_site.domain,
                "auction": campaign.auction,
                "uuid": campaign.uuid,
                "lots": lots,
                "user": campaign.user,
                "unsubscribe": userData.unsubscribe_link,
                "mailing_address": settings.MAILING_ADDRESS,
            }
            campaign_kwargs = {
                "sender": campaign.auction.sender_email_with_name,
                "template": "join_auction_reminder",
                "context": ctx,
            }
            if not email_routing_enabled():
                campaign_kwargs["headers"] = {"Reply-to": campaign.auction.created_by.email}
                ctx["reply_to_email"] = campaign.auction.created_by.email
            # A good push: short, time-limited (the auction is about to start or close), and it
            # only has one thing to say. The URL is the campaign's tracked link, so a tap still
            # marks the campaign VIEWED exactly like clicking the email would.
            notify_user(
                campaign.user,
                category=CATEGORY_AUCTION_REMINDER,
                title="Don't miss this auction",
                body=f"You looked at lots in {campaign.auction.title} but haven't joined yet.",
                url=f"https://{campaign.link}",
                # Bound by default argument: both names are loop variables, and a deferred
                # call would otherwise mail the last campaign of the loop to everybody.
                send_email=lambda email=email, campaign_kwargs=campaign_kwargs: mail.send(email, **campaign_kwargs),
                auction_pk=campaign.auction.pk,
            )

    def send_location_checks(self, base_qs):
        """Ask someone who joined from far away whether their map marker is right, until they say it is."""
        due = (
            base_qs.filter(
                location_check_email_sent=False,
                createdon__lte=timezone.now() - LOCATION_CHECK_DELAY,
                # A row the organizer added weeks ago and the person later joined through is old news.
                createdon__gte=timezone.now() - LOCATION_CHECK_WINDOW,
                user__userdata__location_confirmed=False,
            )
            # A pickup location without a map marker would put everyone thousands of miles away.
            .exclude(pickup_location__latitude=0, pickup_location__longitude=0)
            .select_related("auction", "pickup_location", "user__userdata")
        )
        asked = set()
        current_site = Site.objects.get_current()
        for tos in due:
            tos.location_check_email_sent = True
            # Only the flag: a full save pushes this row's contact fields up to its ClubMember.
            tos.save(update_fields=["location_check_email_sent"])
            if tos.user_id in asked or tos.auction.closed or not tos.user.email:
                continue
            if not tos.auction.is_online and tos.auction.date_start < timezone.now():
                continue
            if tos.distance_traveled <= LOCATION_CHECK_MILES:
                continue
            asked.add(tos.user_id)
            notify_user(
                tos.user,
                category=CATEGORY_ACCOUNT,
                title="Is your location right?",
                body=f"You joined {tos.auction} from a long way away. Tap to check your map marker.",
                url=f"https://{current_site.domain}{reverse('contact_info')}",
                send_email=lambda tos=tos: mail.send(
                    tos.user.email,
                    template="location_check",
                    context={"domain": current_site.domain, "tos": tos},
                ),
            )
