"""One lot: its page, its photos, and creating or editing it.

``ViewLot`` is the most-visited page on the site. The page-view history helpers at the top are
shared with the seller's dashboard.
"""

import collections
import logging
import secrets
from datetime import timedelta
from random import randint
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.sites.models import Site
from django.core.cache import cache
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import (
    Count,
    Q,
)
from django.db.models.base import Model as Model
from django.db.models.functions import TruncDate
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect, render
from django.template.defaultfilters import date as date_format
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.generic import DetailView, TemplateView, View
from django.views.generic.edit import (
    CreateView,
    DeleteView,
    FormMixin,
    UpdateView,
)
from webpush.models import PushInformation

from auctions import species_flags
from auctions.form_friction import FormFrictionMixin
from auctions.forms import (
    IMAGE_PROCESSING_EXCEPTIONS,
    CreateImageForm,
    CreateLotForm,
    EditLot,
    validate_image_url,
)
from auctions.helper_functions import cookie_coordinates, static_html
from auctions.models import (
    Auction,
    AuctionTOS,
    Bid,
    Category,
    ChatSubscription,
    ClubMember,
    Invoice,
    Lot,
    LotHistory,
    LotImage,
    MobileDevice,
    PageView,
    Watch,
    distance_to,
)
from auctions.notifications import user_has_app_push
from auctions.services import (
    copy_gift_card_code,
    copy_lot_images,
    join_auction,
    missing_contact_info,
    readable_list,
    remove_bid,
    same_name_hint,
    user_can_clone_lot,
)
from auctions.species_matching import record_choice as record_species_choice
from auctions.species_matching import remember as remember_species

from .base import (
    AuctionViewMixin,
    _lot_invoices,
    _recalculate_invoices,
    check_club_permission,
    close_modal_response,
    safe_next_url,
)
from .selling import announce_lot_on_the_block, queue_has_reached, queue_lot_recorded

logger = logging.getLogger(__name__)
#: Page-view history window. Also what keeps it cheap: PageView is the largest table.
PAGE_VIEW_HISTORY_DAYS = 15

#: Off-site referrers listed; the column is free text with a long tail.
PAGE_VIEW_HISTORY_REFERRERS = 5

#: Chart bands before the rest are summed; ``?src=`` is open-ended (API key names go in it).
PAGE_VIEW_HISTORY_CHART_SOURCES = 6

#: The y axis is always this many whole-number steps and at least this many views tall, so one view
#: on a quiet lot doesn't draw as a full-height bar.
PAGE_VIEW_HISTORY_MIN_Y = 4
PAGE_VIEW_HISTORY_Y_TICKS = 4

#: How long the selling dashboard's history is reused before a click counts it again.
SELLING_PAGE_VIEW_HISTORY_SECONDS = 20 * 60


def page_view_history(page_views, days=PAGE_VIEW_HISTORY_DAYS):
    """A short traffic history: totals, a breakdown by ``?src=``, a daily stacked chart and top referrers.

    ``page_views`` must already be narrowed to what this reader may see; this adds the date bound. Four
    aggregate queries (five if a campaign link was used), no rows fetched. ``source`` is the primary breakdown because we label it;
    ``referrer`` is usually a bare origin (strict-origin-when-cross-origin), kept for "who linked here".
    """
    now = timezone.localtime()
    first_day = (now - timedelta(days=days - 1)).date()
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    recent = page_views.filter(date_start__gte=start)

    # Every view here is a lot page, so the lot page's labels apply.
    sources = PageView.source_breakdown(recent, Lot.PAGE_VIEW_SOURCE_LABELS)

    # One group-by gives both day totals and the per-source split.
    counted = collections.defaultdict(int)
    for row in recent.annotate(day=TruncDate("date_start")).values("day", "source").annotate(views=Count("pk")):
        counted[(row["day"], row["source"] or "")] += row["views"]

    # Every day gets a column, quiet ones included. Sources beyond the cap become "Everything else".
    window = [first_day + timedelta(days=offset) for offset in range(days)]
    bands = [row["label"] for row in sources[:PAGE_VIEW_HISTORY_CHART_SOURCES]]
    band_of = {
        source: min(index, PAGE_VIEW_HISTORY_CHART_SOURCES)
        for index, row in enumerate(sources)
        for source in row["sources"]
    }
    if len(sources) > PAGE_VIEW_HISTORY_CHART_SOURCES:
        bands.append("Everything else")
    chart_data = [[0] * days for _ in bands]
    for (day, source), views in counted.items():
        column = (day - first_day).days
        if 0 <= column < days and source in band_of:
            chart_data[band_of[source]][column] += views
    day_totals = [sum(band[column] for band in chart_data) for column in range(days)]
    busiest = max(day_totals, default=0)

    # Worked out here so a single view draws small on a whole-number axis.
    y_step = -(-max(busiest, PAGE_VIEW_HISTORY_MIN_Y) // PAGE_VIEW_HISTORY_Y_TICKS)

    # Off-site only: our own pages are the source breakdown.
    domain = Site.objects.get_current().domain
    referrers = list(
        recent.exclude(referrer__isnull=True)
        .exclude(referrer="")
        .exclude(referrer__startswith=domain)
        .exclude(referrer__startswith=f"https://{domain}")
        .exclude(referrer__startswith=f"http://{domain}")
        .values("referrer")
        .annotate(views=Count("pk"))
        .order_by("-views", "referrer")[:PAGE_VIEW_HISTORY_REFERRERS]
    )

    totals = recent.aggregate(
        views=Count("pk"),
        users=Count("user", distinct=True),
        sessions=Count("session_id", distinct=True, filter=Q(user__isnull=True)),
    )
    return {
        "days": days,
        "first_day": first_day,
        "last_day": now.date(),
        "total_views": totals["views"] or 0,
        "unique_viewers": (totals["users"] or 0) + (totals["sessions"] or 0),
        "chart": {
            "labels": [date_format(day, "M j") for day in window],
            "series": bands,
            "data": chart_data,
            "busiest": busiest,
            "y_max": y_step * PAGE_VIEW_HISTORY_Y_TICKS,
            "y_step": y_step,
        },
        "sources": sources,
        "referrers": referrers,
        "has_ar_rows": any(row["is_ar_event"] for row in sources),
    }


def page_view_history_context(request, history, *, title, subtitle):
    """The context both history modals render. The "How they got here" table is superuser-only; the chart
    and referrers are for everyone. Decided here so a new surface can't gate it differently.
    """
    return {
        "history": history,
        "modal_title": title,
        "modal_subtitle": subtitle,
        "show_source_table": request.user.is_superuser,
    }


def can_see_lot_page_view_history(user, lot):
    """Who gets the view-history button, and on which lots.

    The seller and the auction's admins. Only online or auction-less lots: in-person lots already show
    the per-source breakdown, and sealed-bid lots publish no views.
    """
    if not lot or lot.sealed_bid:
        return False
    if lot.auction_id and not lot.auction.is_online:
        return False
    if lot.is_owned_by(user):
        return True
    return bool(lot.auction_id and lot.auction.permission_check(user))


def seller_bap_level(lot):
    """The seller's breeder award level in the lot's club, for a badge by their name, or "".

    Only beside a name: a seller shown as a bare bidder number stays one, since a level next to the number
    and the club's public leaderboard together could say who they are.
    """
    club = lot.auction.club if lot.auction else None
    if not club or not club.enable_breeder_award_program or not lot.user_id:
        return ""
    tos = lot.auctiontos_seller
    member = tos.clubmember if tos and tos.clubmember_id else None
    if not member or member.club_id != club.pk or member.is_deleted:
        seller_user = lot.user or (tos.user if tos else None)
        if not seller_user:
            return ""
        member = ClubMember.objects.filter(club=club, user=seller_user, is_deleted=False).first()
    return member.bap_level if member else ""


class LotPageViewHistoryView(LoginRequiredMixin, View):
    """The last 15 days of traffic on one lot, as an HTMX modal. GET only, so no palette entry;
    ``palette_routes.EXCLUDED`` says why it isn't navigable.
    """

    def get(self, request, pk):
        lot = get_object_or_404(Lot.objects.exclude(is_deleted=True).select_related("auction"), pk=pk)
        # Checked here too: the URL is guessable.
        if not can_see_lot_page_view_history(request.user, lot):
            raise PermissionDenied
        return render(
            request,
            "auctions/page_view_history_modal.html",
            page_view_history_context(
                request,
                page_view_history(PageView.objects.filter(lot_number=lot)),
                title="How people found this lot",
                subtitle=lot.lot_name,
            ),
        )


def seller_lot_ids(user):
    """Pks of the lots ``user`` sells (matched as ``UserLotFilter`` does), as a list.

    A list, not a subquery: given ``lot_number__in=<subquery with an OR across a join>`` MariaDB drove
    the PageView side by ``date_start`` and probed every view on the site in the window, about a minute
    for a seller with a few hundred views. A literal list keeps it on the lot index. Two queries rather
    than the OR, which can't use an index either.
    """
    lots = Lot.objects.exclude(is_deleted=True).order_by()
    ids = set(lots.filter(user=user).values_list("pk", flat=True))
    ids.update(lots.filter(auctiontos_seller__user=user).values_list("pk", flat=True))
    return sorted(ids)


class MyLotsPageViewHistoryView(LoginRequiredMixin, View):
    """The same 15 days totalled over the requesting user's lots (:func:`seller_lot_ids`). Kept per user
    for :data:`SELLING_PAGE_VIEW_HISTORY_SECONDS`, so only the first click waits for it.
    """

    def get(self, request):
        key = f"selling_page_view_history:{request.user.pk}"
        history = cache.get(key)
        if history is None:
            history = page_view_history(PageView.objects.filter(lot_number_id__in=seller_lot_ids(request.user)))
            cache.set(key, history, SELLING_PAGE_VIEW_HISTORY_SECONDS)
        return render(
            request,
            "auctions/page_view_history_modal.html",
            page_view_history_context(
                request,
                history,
                title="How people found your lots",
                subtitle="Every lot you are selling",
            ),
        )


def _lot_distance_to(latitude, longitude):
    """``distance_to`` with the lot's columns named: bare names are ambiguous once userdata or club is joined."""
    return distance_to(
        latitude,
        longitude,
        lat_field_name="`auctions_lot`.`latitude`",
        lng_field_name="`auctions_lot`.`longitude`",
    )


def app_store_for_qr_scan(request):
    """The store to nudge a phone toward when it opened this lot from a label's QR code, or ``None``.

    Only for ``?src=qr`` outside the app, and only when that phone's store link is set
    (``APP_STORE_URL`` for iPhone/iPad, ``PLAY_STORE_URL`` for Android), so it stays off until the app is
    out. The page shows it from the second scan on, until "Don't show again"; that count is in the browser.
    """
    if request.GET.get("src") != "qr" or getattr(request, "is_mobile_app", False):
        return None
    user_agent = request.META.get("HTTP_USER_AGENT", "")
    if any(device in user_agent for device in ("iPhone", "iPad", "iPod")):
        name, url, platform = "App Store", settings.APP_STORE_URL, MobileDevice.PLATFORM_IOS
    elif "Android" in user_agent:
        name, url, platform = "Google Play", settings.PLAY_STORE_URL, MobileDevice.PLATFORM_ANDROID
    else:
        return None
    if not url:
        return None
    # A scanner app's own browser, or a link the app didn't catch, still means they have it.
    if request.user.is_authenticated and MobileDevice.objects.filter(user=request.user, platform=platform).exists():
        return None
    return {"name": name, "url": url}


class ViewLot(DetailView):
    """A lot's page: pictures, details and bidding."""

    template_name = "view_lot_images.html"
    model = Lot
    custom_lot_number = None
    auction_slug = None
    enable_404 = True
    missing_lot_redirect = None

    def dispatch(self, request, *args, **kwargs):
        self.auction_slug = kwargs.pop("slug", None)
        self.custom_lot_number = kwargs.pop("custom_lot_number", None)
        try:
            return super().dispatch(request, *args, **kwargs)
        except Http404:
            if self.missing_lot_redirect:
                messages.info(request, f"Lot {self.custom_lot_number} isn't in this auction any more.")
                return redirect(self.missing_lot_redirect)
            raise

    def get_object(self):
        """The lot, fetched once and memoized, so its cached properties aren't recomputed per caller."""
        if getattr(self, "object", None) is not None:
            return self.object
        obj = self.get_queryset().first()
        if not obj and self.enable_404:
            # A lot number in an auction that still exists: removed or renumbered after a page or a list
            # linked to it (feature request #119). The auction's public lot list, not a dead end.
            if self.custom_lot_number and self.request.method in ("GET", "HEAD"):
                auction = Auction.objects.exclude(is_deleted=True).filter(slug=self.auction_slug).first()
                if auction:
                    self.missing_lot_redirect = auction.view_lot_link
            raise Http404
        self.object = obj
        return obj

    def get_queryset(self):
        pk = self.kwargs.get(self.pk_url_kwarg)
        # Everything view_lot_images.html renders about who is involved.
        qs = Lot.objects.exclude(is_deleted=True).select_related(
            "auction",
            "auction__created_by__userdata",
            "auction__club",
            "species_category",
            "user__userdata",
            "auctiontos_seller__pickup_location",
            "auctiontos_winner__pickup_location",
            "winner__userdata",
        )
        latitude, longitude = cookie_coordinates(self.request)
        if latitude and longitude:
            qs = qs.annotate(distance=_lot_distance_to(latitude, longitude))
        elif self.request.user.is_authenticated:
            # UserData is auto-created when user is saved
            if self.request.user.userdata.latitude and self.request.user.userdata.longitude:
                latitude = self.request.user.userdata.latitude
                longitude = self.request.user.userdata.longitude
                if latitude and longitude:
                    qs = qs.annotate(distance=_lot_distance_to(latitude, longitude))
        if pk:
            qs = qs.filter(pk=pk)
        else:
            # we are probably here form the auction/custom lot number route
            filters = Q(
                # legacy lot numbers in auctions
                auction__isnull=False,
                auction__slug=self.auction_slug,
                auction__use_seller_dash_lot_numbering=True,
                custom_lot_number__isnull=False,
                custom_lot_number=self.custom_lot_number,
            )

            if self.custom_lot_number.isnumeric():
                filters |= Q(
                    # autogenerated int lot numbers in auctions
                    auction__isnull=False,
                    auction__slug=self.auction_slug,
                    auction__use_seller_dash_lot_numbering=False,
                    lot_number_int__isnull=False,
                    lot_number_int=self.custom_lot_number,
                )

            qs = qs.filter(filters)
        return qs

    def get_context_data(self, **kwargs):
        lot = self.get_object()
        context = super().get_context_data(**kwargs)
        context["domain"] = Site.objects.get_current().domain
        context["is_auction_admin"] = False
        context["page_view_lot"] = lot.pk
        context["app_store_nudge"] = app_store_for_qr_scan(self.request)
        # The auction too, so readers match on one indexed column; see base_page_view.html.
        context["page_view_auction"] = lot.auction_id
        if lot.auction:
            context["auction"] = lot.auction
            context["is_auction_admin"] = lot.auction.permission_check(self.request.user)
            if lot.auction.first_bid_payout and not lot.auction.invoiced:
                if (
                    not self.request.user.is_authenticated
                    or not Bid.objects.exclude(is_deleted=True)
                    .filter(user=self.request.user, lot_number__auction=lot.auction)
                    .exists()
                ):
                    messages.info(
                        self.request,
                        f"Bid on (and win) any lot in {lot.auction} and get ${lot.auction.first_bid_payout} back!",
                    )
        if self.request.user.is_authenticated:
            viewer_bid = (
                Bid.objects.exclude(is_deleted=True)
                .filter(user=self.request.user, lot_number=lot.pk)
                .order_by("-bid_time")
                .first()
            )
            if viewer_bid:
                context["viewer_bid_pk"] = viewer_bid.pk
                context["viewer_bid"] = viewer_bid.amount
            else:
                context["viewer_bid"] = None
            # App push replaces browser subscription; a WebView has no Push API either.
            context["has_app_push"] = user_has_app_push(self.request.user)
            context["can_subscribe_to_webpush"] = not context["has_app_push"] and not getattr(
                self.request, "is_mobile_app", False
            )
            context["has_push_subscription"] = (
                context["has_app_push"] or PushInformation.objects.filter(user=self.request.user).exists()
            )
        else:
            context["viewer_bid"] = None
            context["has_app_push"] = False
            context["can_subscribe_to_webpush"] = False
            context["has_push_subscription"] = False
        context["force_buy_now"] = bool(
            lot.auction and lot.auction.online_bidding == "buy_now_only" and lot.buy_now_price
        )
        context["viewer_pk"] = self.request.user.pk
        context["submitter_pk"] = getattr(lot.user, "pk", 0)
        context["user_specific_bidding_error"] = False
        # Signing in isn't a refusal, so it doesn't get the error styling. Only anonymous users reach it.
        context["bidding_error_is_sign_in"] = False
        if not self.request.user.is_authenticated:
            context["bidding_error_is_sign_in"] = True
            context["user_specific_bidding_error"] = format_html(
                "You have to <a href='/login/?next={}'>sign in</a> to place bids.", lot.lot_link
            )
        if context["viewer_pk"] == context["submitter_pk"]:
            context["user_specific_bidding_error"] = "You can't bid on your own lot"
        context["only_whole_dollar_bids"] = lot.only_whole_dollar_bids
        context["amount"] = lot.suggested_bid(context["viewer_bid"])
        context["watched"] = Watch.objects.filter(lot_number=lot.lot_number, user=self.request.user.id)
        context["category"] = lot.species_category
        context["user_tos"] = None
        context["user_tos_location"] = None
        if lot.auction and self.request.user.is_authenticated:
            # Same resolver as the bid gate (newest record wins), so UI and enforcement agree.
            tos = lot.auction.tos_for_user(self.request.user)
            if tos:
                context["user_tos"] = True
                context["user_tos_location"] = tos.pickup_location
                if not tos.can_bid_in_auction:
                    if tos.requires_check_in_before_bidding:
                        context["user_specific_bidding_error"] = "You must check in at the event before you can bid"
                    elif tos.needs_pickup_location:
                        context["user_specific_bidding_error"] = format_html(
                            "<a href='{}#join'>Pick your pickup location</a> before you bid",
                            tos.auction.get_absolute_url(),
                        )
                    else:
                        context["user_specific_bidding_error"] = (
                            "This auction requires admin approval before you can bid"
                        )
            else:
                context["user_specific_bidding_error"] = format_html(
                    "This lot is part of <b>{}</b>. Please <a href='/auctions/{}/?next={}#join'>read the auction's rules and join the auction</a> to bid<br>",
                    lot.auction,
                    lot.auction.slug,
                    lot.lot_link,
                )
            if not lot.auction.is_online and lot.auction.message_users_when_lots_sell:
                context["push_notifications_possible"] = True
                # Ask the app to offer notifications here: an in-person auction that pushes "selling
                # now", still running. The app handles at-most-once per device.
                context["offer_push_prompt"] = (
                    getattr(self.request, "is_mobile_app", False)
                    and not lot.auction.pretty_much_over
                    and not (
                        self.request.user.userdata.push_notifications_when_lots_sell
                        and self.request.user.userdata.has_push_device
                    )
                )
        if lot.within_dynamic_end_time and lot.minutes_to_end > 0 and not lot.sealed_bid:
            messages.info(
                self.request,
                "Bidding is ending soon.  Bids placed now will extend the end time of this lot.  This page will update automatically, you don't need to reload it",
            )
        if not context["user_tos"] and not lot.ended and lot.auction:
            if lot.auction.online_bidding != "disable":
                messages.info(
                    self.request,
                    format_html(
                        "Please <a href='/auctions/{}/?next=/lots/{}/'>read the auction's rules and join the auction</a> to bid",
                        lot.auction.slug,
                        lot.pk,
                    ),
                    extra_tags="safe",
                )
        if self.request.user.is_authenticated:
            userData = self.request.user.userdata
            userData.last_activity = timezone.now()
            userData.save(update_fields=["last_activity"])
            if userData.last_ip_address:
                if userData.last_ip_address != lot.seller_ip and lot.bidder_ip_same_as_seller:
                    messages.info(
                        self.request,
                        "Heads up: one of the bidders on this lot has the same IP address as the seller of this lot.  This can happen when someone is bidding on their own lots.  Never bid more than a lot is worth to you.",
                    )
        if lot.user:
            if lot.user.pk == self.request.user.pk:
                LotHistory.objects.filter(lot=lot.pk, seen=False).update(seen=True)
        context["bids"] = []
        if lot.auction:
            if context["is_auction_admin"]:
                context["bids"] = lot.bids
        context["debug"] = settings.DEBUG
        try:
            if lot.local_pickup:
                context["distance"] = f"{int(lot.distance)} miles away"
            else:
                distances = [25, 50, 100, 200, 300, 500, 1000, 2000, 3000]
                for distance in distances:
                    if lot.distance < distance:
                        context["distance"] = f"less than {distance} miles away"
                        break
                if lot.distance > 3000:
                    context["distance"] = "over 3000 miles away"
        except (AttributeError, TypeError):
            context["distance"] = 0
        # Exchange info for sold online lots, for admins and the seller only.
        if lot.auction and lot.auction.is_online and lot.sold:
            if context["is_auction_admin"] or lot.is_owned_by(self.request.user):
                context["show_exchange_info"] = True
        context["show_image_add_button"] = lot.image_permission_check(self.request.user)
        context["show_bap_badge"] = False
        context["bap_eligible_reason"] = None
        context["bap_eligible_reason_display"] = None
        if lot.auction and lot.auction.club:
            seller_user = lot.user or (lot.auctiontos_seller.user if lot.auctiontos_seller else None)
            viewer = self.request.user
            viewer_is_seller = viewer.is_authenticated and seller_user and viewer == seller_user
            viewer_has_bap = viewer.is_authenticated and check_club_permission(
                viewer, lot.auction.club, "permission_manage_bap"
            )
            if viewer_is_seller or viewer_has_bap:
                context["show_bap_badge"] = True
                if lot.ended and not lot.sold:
                    club = lot.auction.club if lot.auction else None
                    reason = "not_sold" if (not club or club.only_sold_lots) else lot.unsold_lot_no_bap_reason
                else:
                    reason = lot.unsold_lot_no_bap_reason
                context["bap_eligible_reason"] = reason
                if reason:
                    context["bap_eligible_reason_display"] = dict(lot.BAP_REASON_CHOICES).get(reason, reason)
            context["viewer_has_bap"] = viewer_has_bap
            if viewer_has_bap and lot.sold:
                club = lot.auction.club
                context["bap_club"] = club
                context["bap_default_points"] = lot.default_bap_points(club)
        context["seller_bap_level"] = seller_bap_level(lot)
        is_lot_creator = lot.is_owned_by(self.request.user)
        # Not lot.user, which is null for lots added through an unlinked TOS.
        context["is_lot_creator"] = is_lot_creator
        if lot.use_images_from and is_lot_creator:
            context["images_managed_from_lot"] = lot.use_images_from
        # In-person lots: per-source breakdown (AR sources) for the seller only.
        context["show_page_view_breakdown"] = bool(
            is_lot_creator and lot.auction and not lot.auction.is_online and not lot.sealed_bid
        )
        # The history modal button; LotPageViewHistoryView re-checks the same rule.
        context["show_page_view_history"] = can_see_lot_page_view_history(self.request.user, lot)
        context.update(species_flags.context(lot, self.request.user))
        # chat subscription stuff
        if self.request.user.is_authenticated:
            context["show_chat_subscriptions_checkbox"] = True
            context["autocheck_chat_subscriptions"] = "false"
            existing_subscription = ChatSubscription.objects.filter(lot=lot, user=self.request.user).first()
            if is_lot_creator and not self.request.user.userdata.email_me_when_people_comment_on_my_lots:
                context["show_chat_subscriptions_checkbox"] = False
            if not is_lot_creator and not self.request.user.userdata.email_me_about_new_chat_replies:
                context["show_chat_subscriptions_checkbox"] = False
            if self.request.user.userdata.email_me_about_new_chat_replies and not existing_subscription:
                context["autocheck_chat_subscriptions"] = "true"
            if existing_subscription:
                context["chat_subscriptions_is_checked"] = not existing_subscription.unsubscribed
                context["autocheck_chat_subscriptions"] = "false"
            else:
                context["chat_subscriptions_is_checked"] = False
        # "Mine" is the account, never an email (CLAUDE.md): rows are linked to a user when written.
        if lot.won_by(self.request.user):
            if lot.feedback_rating == 0 and lot.date_end and timezone.now() > lot.date_end + timedelta(days=2):
                context["show_feedback_dialog"] = True
        if lot.gift_card_code:
            context["is_gift_card"] = True
            if lot.won_by(self.request.user):
                context["gift_card_sent_on"] = lot.gift_card_code_sent_on
                context["gift_card_sent_to"] = lot.gift_card_code_sent_to
                context["gift_card_winner"] = True
        return context


class LotSpeciesFlagView(LoginRequiredMixin, View):
    """The lot page's species flag: a reader's "Report incorrect species", and the seller's "Fix" and
    "Label correct" (``auctions/species_flags.py`` has the rules). Answers htmx with the fragment again,
    or the whole page after a fix, since the name under the lot's title changed."""

    def post(self, request, pk):
        lot = get_object_or_404(Lot.objects.select_related("auction", "species"), pk=pk, is_deleted=False)
        what = request.POST.get("do", "")
        context = {}
        if what == "report":
            species_flags.report(lot, request.user)
        elif what == "correct":
            species_flags.confirm(request, lot)
        elif what in ("fix", "second"):
            if what == "second":
                result = species_flags.switch(request, lot)
            else:
                result = species_flags.fix(request, lot, request.POST.get("species", ""))
            if result.get("ok"):
                if request.headers.get("HX-Request"):
                    response = HttpResponse("")
                    response["HX-Refresh"] = "true"
                    return response
                return redirect(lot.lot_link)
            context["species_fix_error"] = result.get("error") or result.get("more_info_needed") or ""
            context["species_fix_choices"] = [option["value"] for option in result.get("options") or []]
        else:
            return HttpResponseBadRequest()
        if not request.headers.get("HX-Request"):
            return redirect(lot.lot_link)
        lot.refresh_from_db()
        context.update(species_flags.context(lot, request.user))
        return render(request, "lot_species_flag.html", context)


class ViewLotSimple(ViewLot, AuctionViewMixin):
    """Minimalist view of a lot, just image and description.  For htmx calls.

    An admin pulling a lot up on set winners announces it, unless it's ``?preview=1`` (a lot number still
    being typed) or the queue has already got to it: the queue announces its own lots, and a lot behind
    it is being recorded after the room sold it.
    """

    template_name = "view_lot_simple.html"
    enable_404 = False

    def get_context_data(self, **kwargs):
        context = DetailView.get_context_data(self, **kwargs)
        lot = self.get_object()
        context["lot"] = lot
        if lot and lot.auction:
            self.auction = lot.auction
            if (
                self.is_auction_admin
                and self.auction.message_users_when_lots_sell
                and not lot.sold
                and self.request.GET.get("preview") != "1"
                and not queue_has_reached(lot)
            ):
                announce_lot_on_the_block(lot, request_user=self.request.user)
        return context


class ImageCreateView(LoginRequiredMixin, CreateView):
    """Add an image to a lot"""

    model = LotImage
    template_name = "image_form.html"
    form_class = CreateImageForm

    def get_lot(self, request, *args, **kwargs):
        return get_object_or_404(Lot, pk=kwargs["lot"], is_deleted=False)

    @property
    def is_paste(self):
        """An image pasted onto the lot page, posted by fetch(): answered in JSON, not a page."""
        return self.request.headers.get("X-Requested-With") == "XMLHttpRequest"

    def refuse(self, message):
        if self.is_paste:
            return JsonResponse({"error": message}, status=400)
        messages.error(self.request, message)
        return redirect(self.get_success_url())

    def dispatch(self, request, *args, **kwargs):
        self.lot = self.get_lot(self, request, *args, **kwargs)
        if not self.lot:
            messages.info(
                request,
                f"All lots for {self.tos.bidder_number} already have an image",
            )
            return redirect(reverse("auction_tos_list", kwargs={"slug": self.auction.slug}))
        if not self.lot.image_permission_check(request.user):
            return self.refuse("You can't add an image to this lot")
        if self.lot.image_count > 5:
            return self.refuse("You can't add another image to this lot.  Delete one and try again")
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return safe_next_url(self.request, self.lot.lot_link)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"Add image to {self.lot.lot_name}"
        if self.lot.use_images_from:
            context["images_managed_from_lot"] = self.lot.use_images_from
        return context

    def form_valid(self, form, **kwargs):
        """A bit of cleanup"""
        image = form.save(commit=False)
        image.lot_number = self.lot
        if not self.lot.image_count:
            image.is_primary = True
        if not image.image_source:
            image.image_source = "RANDOM"
        # Formats Pillow can't write as JPEG were already converted (forms.jpeg_safe_upload).
        try:
            image.save()
        except IMAGE_PROCESSING_EXCEPTIONS as e:
            # An unusable image: a friendly error for the uploader.
            logger.info("Rejected lot image during save: %s", e)
            form.add_error(
                "image",
                "We couldn't process that image -- it may be corrupt or in an unsupported format. "
                "Please try a different photo.",
            )
            return self.form_invalid(form)
        # Anything else (permissions, disk, database) is ours: let it 500 so admins hear.
        response = super().form_valid(form)
        if self.is_paste:
            return JsonResponse({"ok": True})
        return response

    def form_invalid(self, form):
        if self.is_paste:
            errors = [error for field_errors in form.errors.values() for error in field_errors]
            return JsonResponse({"error": errors[0] if errors else "That image couldn't be added."}, status=400)
        return super().form_invalid(form)


class QuickBulkAddImages(ImageCreateView):
    """Add images to any lots that don't have one. Auction admins only: the page says whether a bidder
    number exists."""

    def get_lot(self, request, *args, **kwargs):
        # The URL is login_required, so the user is signed in here.
        self.auction = get_object_or_404(Auction, slug=kwargs.pop("slug"), is_deleted=False)
        if not self.auction.permission_check(self.request.user):
            raise PermissionDenied
        self.tos = get_object_or_404(AuctionTOS, bidder_number=kwargs.pop("bidder_number"), auction=self.auction)
        return (
            Lot.objects.filter(
                auctiontos_seller=self.tos, winning_price__isnull=True, is_deleted=False, use_images_from__isnull=True
            )
            .exclude(lotimage__isnull=False)
            .distinct()
            .order_by("date_posted")
            .first()
        )

    def refuse(self, message):
        # The success URL is this page again, which would pick the same lot: a redirect loop.
        if self.is_paste:
            return super().refuse(message)
        messages.error(self.request, message)
        return redirect(self.auction.get_absolute_url())

    def get_success_url(self):
        return reverse("bulk_add_image", kwargs={"slug": self.auction.slug, "bidder_number": self.tos.bidder_number})


class ImageUpdateView(UpdateView):
    """Edit an existing image"""

    model = LotImage
    template_name = "image_form.html"
    form_class = CreateImageForm

    def dispatch(self, request, *args, **kwargs):
        try:
            self.lot = self.get_object().lot_number
        except AttributeError:
            raise Http404
        if not self.lot.image_permission_check(request.user):
            messages.error(request, "You can't change this image")
            return redirect(self.get_success_url())
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return self.get_object().lot_number.lot_link

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"Editing image for {self.get_object().lot_number.lot_name}"
        if self.lot.use_images_from:
            context["images_managed_from_lot"] = self.lot.use_images_from
        return context

    def form_valid(self, form, **kwargs):
        """A bit of cleanup"""
        image = form.save(commit=False)
        image.lot_number = self.lot
        if not self.lot.image_count:
            image.is_primary = True
        if not image.image_source:
            image.image_source = "RANDOM"
        try:
            image.save()
        except IMAGE_PROCESSING_EXCEPTIONS as e:
            # As in ImageCreateView: bad file is inline, server errors 500.
            logger.info("Rejected lot image during save: %s", e)
            form.add_error(
                "image",
                "We couldn't process that image -- it may be corrupt or in an unsupported format. "
                "Please try a different photo.",
            )
            return self.form_invalid(form)
        messages.success(self.request, "Image updated")
        return super().form_valid(form)


class LotValidation(LoginRequiredMixin):
    """Base for adding or editing a lot: the validation rules."""

    auction = None  # used for specifying which auction via GET param

    def dispatch(self, request, *args, **kwargs):
        # Name and address, for the payout; no phone (see services.missing_contact_info).
        missing = missing_contact_info(request.user)
        if missing:
            messages.error(self.request, f"Please add your {readable_list(missing)} before creating a lot")
            return redirect(f"{reverse('contact_info')}?{urlencode({'next': request.get_full_path()})}")
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form, **kwargs):
        lot = form.save(commit=False)
        if lot.auction and lot.auction.user_banned_by_admins(self.request.user):
            # CreateUserBan removes their lots; without this they could resubmit.
            form.add_error(None, "You've been banned from selling lots in this auction")
            return self.form_invalid(form)
        lot.user = self.request.user
        lot.date_of_last_user_edit = timezone.now()
        if lot.buy_now_price:
            if lot.buy_now_price < lot.reserve_price:
                lot.buy_now_price = lot.reserve_price
                messages.error(
                    self.request,
                    "Buy now price can't be lower than the minimum bid.  Buy now price has been set to the minimum bid, but you should probably edit this lot and change the buy now price.",
                )
        if lot.auction:
            if lot.auction.reserve_price == "disable":
                lot.reserve_price = lot.auction.minimum_bid
            if lot.auction.buy_now == "disable" and lot.buy_now_price:
                lot.buy_now_price = None
            if (lot.auction.buy_now == "required") and not lot.buy_now_price:
                lot.buy_now_price = lot.auction.minimum_bid
                messages.error(self.request, "You need to set a buy now price for this lot!")
            lot.date_end = lot.auction.date_end
            userData = self.request.user.userdata
            userData.last_auction_used = lot.auction
            userData.last_activity = timezone.now()
            userData.save(update_fields=["last_auction_used", "last_activity"])
            auctiontos = AuctionTOS.objects.filter(user=self.request.user, auction=lot.auction).first()
            if not auctiontos:
                # Shouldn't happen: CreateLotForm.clean() checks for an auctiontos.
                messages.error(
                    self.request,
                    format_html(
                        "You need to <a href='/auctions/{}'>confirm your pickup location for this auction</a> before people can bid on this lot.",
                        lot.auction.slug,
                    ),
                    extra_tags="safe",
                )
            else:
                lot.auctiontos_seller = auctiontos
                Invoice.for_participant(auctiontos, lot.auction).recalculate()
        else:
            # this lot is NOT part of an auction
            try:
                run_duration = int(form.cleaned_data["run_duration"])
            except (ValueError, KeyError):
                run_duration = 10
            if not lot.date_posted:
                lot.date_posted = timezone.now()
            lot.date_end = lot.date_posted + timedelta(days=run_duration)
            lot.lot_run_duration = run_duration
            lot.donation = False
        # someday we may change this to be a field on the form, but for now we need to collect data
        lot.promotion_weight = randint(0, 20)
        is_new = not lot.pk
        if not is_new:
            # this is an existing lot
            lot.save()
        else:
            # this is a new lot
            lot.added_by = self.request.user
            lot.save()
            # if this was cloned from another lot, get the images from that lot
            if form.cleaned_data["cloned_from"]:
                try:
                    original_lot = Lot.objects.get(pk=form.cleaned_data["cloned_from"], is_deleted=False)
                    if user_can_clone_lot(self.request.user, original_lot):
                        copy_lot_images(original_lot, lot)
                        copy_gift_card_code(original_lot, lot)
                except Exception as e:
                    logger.exception(e)
        # if image_url is set, add an image to the lot using this URL, then clear the field
        image_url = form.cleaned_data.get("image_url")
        if image_url:
            try:
                validate_image_url(image_url, fetch="image_url" in form.changed_data)
                # check direct images on this lot (not delegated via use_images_from) for is_primary
                LotImage.objects.create(
                    lot_number=lot,
                    url=image_url,
                    is_primary=not LotImage.objects.filter(lot_number=lot).exists(),
                    image_source="RANDOM",
                )
            except ValidationError as error:
                if error.code == "image_link":
                    messages.error(self.request, error.messages[0])
                else:
                    messages.error(self.request, "The image URL provided was not valid and will not be used.")
            lot.image_url = None
            lot.save(update_fields=["image_url"])
        pasted_image = form.cleaned_data.get("pasted_image")
        if not pasted_image:
            pass
        elif not lot.image_permission_check(self.request.user):
            # ImageCreateView's rule, e.g. a sold lot showing this lot's pictures.
            messages.error(self.request, "The pasted image wasn't added: this lot's images can't be changed.")
        elif LotImage.objects.filter(lot_number=lot).count() > 5:
            # ImageCreateView's limit, counted fresh: images were just copied or added from a URL.
            messages.error(self.request, "The pasted image wasn't added: this lot already has the most images it can.")
        else:
            # A broken file is a message; anything else is ours to hear about.
            try:
                LotImage(
                    lot_number=lot,
                    image=pasted_image,
                    is_primary=not LotImage.objects.filter(lot_number=lot).exists(),
                    image_source="RANDOM",
                ).save()
            except IMAGE_PROCESSING_EXCEPTIONS as e:
                logger.info("Rejected pasted lot image: %s", e)
                messages.error(
                    self.request, "We couldn't process the pasted image.  Try adding it again from the lot page."
                )
        if is_new:
            msg = static_html(
                "Lot created. <a class='btn btn-sm btn-success text-dark ms-2' href='/lots/new'>Add another</a>"
            )
            messages.success(
                self.request,
                msg,
                extra_tags="safe",
            )
        # Record what the seller did with the offered species (never writes the cache). See
        # species_matching.record_choice.
        if lot.auction and lot.auction.use_scientific_name and lot.lot_name:
            record_species_choice(
                lot,
                previous=form.initial.get("species"),
                offered=form.cleaned_data.get("species_offered"),
                user=self.request.user,
            )
        return super().form_valid(form)

    def get_form_kwargs(self, *args, **kwargs):
        kwargs = super().get_form_kwargs(*args, **kwargs)
        kwargs["auction"] = self.auction
        kwargs["user"] = self.request.user
        data = self.request.GET.copy()
        kwargs["cloned_from"] = data.get("copy", None)
        return kwargs


class LotCreateView(FormFrictionMixin, LotValidation, CreateView):
    """Create a lot."""

    model = Lot
    template_name = "lot_form.html"
    form_class = CreateLotForm
    auction = None

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"New lot in {self.auction.title}" if self.auction else "New lot"
        context["new"] = True
        # From an auction's Add Lot the auction is already chosen, so "Put into an auction?" isn't asked.
        context["auction_chosen"] = bool(
            self.auction and context["form"].fields["auction"].queryset.filter(pk=self.auction.pk).exists()
        )

        # Check if user needs to see the modal about joining an auction
        userData = self.request.user.userdata
        can_sell_independently = userData.can_sell_standalone_lots

        # Get available auctions for this user
        available_auctions = userData.available_auctions_to_submit_lots

        # Show modal if user can't sell independently and has no available auctions
        context["show_no_auction_modal"] = not can_sell_independently and not available_auctions.exists()
        context["last_auction_name"] = None
        context["lot_submission_ended_message"] = None

        # If they have a last used auction, check if lot submission has ended
        if userData.last_auction_used and context["show_no_auction_modal"]:
            last_auction = userData.last_auction_used
            context["last_auction_name"] = last_auction.title
            if last_auction.lot_submission_end_date and last_auction.lot_submission_end_date < timezone.now():
                context["lot_submission_ended_message"] = (
                    f"Lot submission has ended for the {last_auction.title} auction"
                )

        return context

    def get_initial(self):
        """Pre-fill form fields from GET params. ``auction`` and ``cloned_from`` are handled elsewhere."""
        initial = super().get_initial()
        exclude = {"auction", "cloned_from"}
        form_fields = set(self.form_class.Meta.fields) | set(self.form_class.declared_fields)
        field_objects = getattr(self.form_class, "base_fields", {})
        # Identify checkbox-like fields so we can coerce their initial values properly
        checkbox_fields = {
            name
            for name, field in field_objects.items()
            if getattr(getattr(field, "widget", None), "input_type", None) == "checkbox"
        }
        true_values = {"1", "true", "yes", "on"}
        false_values = {"0", "false", "no", "off"}
        for key, values in self.request.GET.lists():
            if key in form_fields and key not in exclude:
                field = field_objects.get(key)
                if field is not None and getattr(field.widget, "allow_multiple_selected", False):
                    initial[key] = values
                elif key in checkbox_fields:
                    # For checkbox fields, use the last value (multiple values shouldn't occur)
                    normalized = values[-1].strip().lower() if values else ""
                    if normalized in true_values:
                        initial[key] = True
                    elif normalized in false_values:
                        initial[key] = False
                    else:
                        initial[key] = values[-1] if values else ""
                else:
                    # For single-value fields, last value wins (mirrors QueryDict.items() behavior)
                    if values:
                        initial[key] = values[-1]
        return initial

    def form_valid(self, form, **kwargs):
        """When a new lot is created, make sure to create an invoice for the seller"""
        lot = form.save(commit=False)
        if lot.auction and lot.auctiontos_seller:
            Invoice.for_participant(lot.auctiontos_seller, lot.auction).recalculate()
        # Checked before the save so the new lot isn't its own duplicate. A hint, never a block.
        hint = ""
        if lot.auction:
            seller = AuctionTOS.objects.filter(user=self.request.user, auction=lot.auction).first()
            hint = same_name_hint(lot.auction, seller, lot.lot_name)
        result = super().form_valid(form, **kwargs)
        if hint:
            messages.info(self.request, hint)
        # Create history after lot is saved and has a lot_number_display
        if lot.auction and lot.auctiontos_seller:
            lot.auction.create_history(
                applies_to="LOTS",
                action=f"Added lot {lot.lot_number_display} {lot.lot_name}",
                user=self.request.user,
            )
        return result

    def dispatch(self, request, *args, **kwargs):
        userData = self.request.user.userdata
        if userData.last_auction_used:
            if (
                userData.last_auction_used.can_submit_lots
                and not userData.last_auction_used.is_online
                and userData.last_auction_used.allow_bulk_adding_lots
            ):
                messages.info(
                    request,
                    format_html(
                        "Sick of adding lots one at a time?  <a href='{}'>Add lots of lots to {}</a>",
                        reverse("bulk_add_lots_auto_for_myself", kwargs={"slug": userData.last_auction_used.slug}),
                        userData.last_auction_used,
                    ),
                    extra_tags="safe",
                )
        data = self.request.GET.copy()
        auction_slug = data.get("auction", None)
        if auction_slug:
            self.auction = Auction.objects.exclude(is_deleted=True).filter(slug=auction_slug).first()
            if self.auction:
                error = None
                if self.auction.lot_submission_start_date and timezone.now() < self.auction.lot_submission_start_date:
                    error = "Lot submission has not opened yet for this auction."
                if self.auction.lot_submission_end_date:
                    if self.auction.lot_submission_end_date < timezone.now():
                        error = "Lot submission has ended for this auction."
                tos = AuctionTOS.objects.filter(user=self.request.user, auction=self.auction).first()
                if not tos and not error:
                    tos = self._join_silently(request)
                if not tos:
                    error = "You haven't joined this auction yet.  Click the green button at the bottom of this page to join the auction."
                if error:
                    messages.error(request, error)
                    return redirect(self.auction.get_absolute_url())
        return super().dispatch(request, *args, **kwargs)

    def _join_silently(self, request):
        """Join ``self.auction`` for someone who clicked Add Lot on its own page, or None where the Join
        button must ask.

        Only from that auction's page or its lots (a link anywhere else, a lot description included,
        can't join you to anything), and only where there's nothing to choose or approve: exactly one
        pickup location, sellers not vetted, no detail missing from the account.
        """
        from urllib.parse import parse_qs, urlsplit

        auction = self.auction
        referer = request.headers.get("Referer", "")
        if not referer or not url_has_allowed_host_and_scheme(
            referer, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            return None
        parts = urlsplit(referer)
        from_lots = parts.path == reverse("allLots") and parse_qs(parts.query).get("auction") == [auction.slug]
        if not (parts.path.startswith(auction.get_absolute_url()) or from_lots):
            return None
        if auction.closed or auction.pretty_much_over or auction.only_approved_sellers:
            return None
        locations = list(auction.location_qs[:2])
        if len(locations) != 1:
            return None
        tos, _created, problem = join_auction(request.user, auction, locations[0])
        return None if problem else tos


class LotUpdate(FormFrictionMixin, LotValidation, UpdateView):
    """Edit a lot; like create, plus the edit permission check."""

    model = Lot
    template_name = "lot_form.html"
    form_class = CreateLotForm

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_superuser or self.get_object().is_owned_by(request.user)):
            messages.error(request, "Only the lot creator can edit a lot")
            return redirect(reverse("home"))
        if not self.get_object().can_be_edited:
            messages.error(request, self.get_object().cannot_be_edited_reason)
            return redirect(reverse("home"))
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return reverse("selling")
        # return f"/lots/{self.kwargs['pk']}"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = f"Edit {self.get_object().lot_name}"
        return context

    def form_valid(self, form):
        """Track history when a lot is edited"""
        lot = self.get_object()
        # Check if we should create history before saving
        should_create_history = lot.auction and form.has_changed()
        # Save the form
        result = super().form_valid(form)
        # Create history after successful update
        if should_create_history:
            lot.auction.create_history(
                applies_to="LOTS",
                action=f"Edited lot {lot.lot_number_display}",
                user=self.request.user,
                form=form,
            )
            self.object.reroll_custom_random_on_edit(self.request.user)
        return result


class AuctionDelete(LoginRequiredMixin, AuctionViewMixin, DeleteView):
    model = Auction

    def dispatch(self, request, *args, **kwargs):
        result = super().dispatch(request, *args, **kwargs)
        # self.auction may not be set if LoginRequiredMixin redirected
        if hasattr(self, "auction") and self.auction and not self.auction.can_be_deleted:
            messages.error(request, "There are already lots in this auction, it can't be deleted")
            return redirect(reverse("home"))
        return result

    def get_success_url(self):
        return reverse("auctions")


class LotDelete(LoginRequiredMixin, DeleteView):
    model = Lot

    def dispatch(self, request, *args, **kwargs):
        if not self.get_object().can_be_deleted:
            messages.error(request, self.get_object().cannot_be_deleted_reason)
            return redirect(reverse("home"))
        if not (request.user.is_superuser or self.get_object().is_owned_by(request.user)):
            messages.error(request, "Only the creator of a lot can delete it")
            return redirect(reverse("home"))
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return safe_next_url(self.request, reverse("selling"))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Cancel follows ?next= too, checked like the success URL: a raw ?next= in an href ran javascript: URLs.
        context["cancel_url"] = safe_next_url(self.request, self.object.lot_link)
        return context

    def form_valid(self, form):
        """Track history when a lot is deleted"""
        lot = self.get_object()
        if lot.auction:
            lot.auction.create_history(
                applies_to="LOTS",
                action=f"Deleted lot {lot.lot_number_display}",
                user=self.request.user,
            )
        messages.info(self.request, f"Successfully deleted lot {lot.lot_number_display} {lot.lot_name}")
        return super().form_valid(form)


class ImageDelete(LoginRequiredMixin, DeleteView):
    model = LotImage

    def dispatch(self, request, *args, **kwargs):
        auth = False
        if self.get_object().lot_number.is_owned_by(request.user):
            auth = True
        if not self.get_object().lot_number.can_be_edited:
            auth = False
        if request.user.is_superuser:
            auth = True
        if not auth:
            messages.error(request, "You can't change this image")
            return redirect(self.get_object().lot_number.get_absolute_url())
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        if self.get_object().is_primary:
            # in this case, we need to set a new primary image
            try:
                newImage = (
                    LotImage.objects.filter(lot_number=self.get_object().lot_number)
                    .exclude(pk=self.get_object().pk)
                    .order_by("createdon")[0]
                )
                newImage.is_primary = True
                newImage.save()
            except IndexError:
                pass
        return self.get_object().lot_number.get_absolute_url()


class BidDelete(LoginRequiredMixin, DeleteView):
    model = Bid
    removing_own_bid = False

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["removing_own_bid"] = self.removing_own_bid
        return context

    def dispatch(self, request, *args, **kwargs):
        auth = False
        if not self.get_object().lot_number.bids_can_be_removed:
            messages.error(request, "You can no longer remove bids from this lot.")
            return redirect(self.get_success_url())
        if self.get_object().lot_number.auction:
            if self.get_object().lot_number.auction.allow_deleting_bids and request.user == self.get_object().user:
                if request.user == self.get_object().user:
                    self.removing_own_bid = True
                    auth = True
            if self.get_object().lot_number.auction.permission_check(self.request.user):
                auth = True
        if not auth:
            messages.error(
                request,
                "Your account doesn't have permission to remove bids from this lot",
            )
            return redirect(self.get_success_url())
        return super().dispatch(request, *args, **kwargs)

    def form_valid(self, form):
        bid = self.get_object()
        lot = bid.lot_number
        success_url = self.get_success_url()
        if self.removing_own_bid:
            own_bid_removal_messages = [
                "{user} got cold feet and withdrew their bid!",
                "{user} has bravely retreated from the bidding war!",
                "And just like that, {user}'s bid vanished into thin air!",
                "The elusive {user} has chickened out and removed their bid!",
                "Looks like {user} couldn't handle the heat and pulled their bid!",
                "{user} just remembered they haven't paid rent this month and removed their bid!",
            ]
            history_message = secrets.choice(own_bid_removal_messages).format(user=self.request.user)
        else:
            history_message = f"{self.request.user} has removed {bid.user}'s bid"
        remove_bid(bid, by=self.request.user)
        LotHistory.objects.create(lot=lot, user=self.request.user, message=history_message, changed_price=True)
        return HttpResponseRedirect(success_url)

    def get_success_url(self):
        return self.get_object().lot_number.get_absolute_url()


class LotAdmin(LoginRequiredMixin, TemplateView, FormMixin, AuctionViewMixin):
    """Creation and management for Lots that are part of an auction"""

    template_name = "auctions/generic_admin_form.html"
    form_class = EditLot
    model = Lot

    def get_queryset(self):
        return Lot.objects.all()

    def dispatch(self, request, *args, **kwargs):
        # An int when updating, an auction slug when creating.
        pk = kwargs.pop("pk")
        try:
            self.lot = Lot.objects.get(pk=pk, is_deleted=False)
        except Exception:
            raise Http404
        if self.lot.auction:
            self.auction = self.lot.auction
        else:
            raise Http404
        self.require_auction_admin()
        self.lot_initial_winner = self.lot.auctiontos_winner
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["auction"] = self.auction
        form_kwargs["lot"] = self.lot
        form_kwargs["user"] = self.request.user
        return form_kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["tooltip"] = ""
        context["modal_title"] = f"Edit lot {self.lot.lot_number_display}"
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        # EditLot has no minimum on it, and a negative price would pay the buyer.
        if form.is_valid() and (form.cleaned_data.get("winning_price") or 0) < 0:
            form.add_error("winning_price", "The sell price can't be negative")
        if form.is_valid():
            # Taken before the change: a winner or price change otherwise leaves these stale.
            stale_invoices = _lot_invoices(self.lot)
            if form.has_changed():
                self.lot.auction.create_history(
                    applies_to="LOTS",
                    action=f"Edited lot {self.lot.lot_number_display}:",
                    user=self.request.user,
                    form=form,
                )
                # Check if only winner and winning_price were changed
                changed_fields = set(form.changed_data)
                winner_fields = {"auctiontos_winner", "winning_price"}
                if changed_fields and changed_fields.issubset(winner_fields):
                    quick_set_url = reverse("auction_lot_winners_dynamic", kwargs={"slug": self.auction.slug})
                    messages.info(
                        self.request,
                        format_html(
                            "You're doing things the hard way - <a href='{}'>quick set lot winners</a> page lets you mark lots sold much more quickly.",
                            quick_set_url,
                        ),
                        extra_tags="safe",
                    )
            obj = self.lot
            # obj.custom_lot_number = form.cleaned_data["custom_lot_number"]
            obj.lot_name = form.cleaned_data["lot_name"] or "Unknown lot"
            category = form.cleaned_data["species_category"]
            if not category:
                category = Category.objects.filter(name="Uncategorized").first()
            obj.species_category = category
            obj.summernote_description = form.cleaned_data["summernote_description"]
            obj.quantity = form.cleaned_data["quantity"] or 1
            obj.donation = form.cleaned_data["donation"]
            obj.i_bred_this_fish = form.cleaned_data["i_bred_this_fish"]
            obj.reserve_price = form.cleaned_data["reserve_price"]
            obj.buy_now_price = form.cleaned_data["buy_now_price"]
            obj.banned = form.cleaned_data["banned"]
            obj.auctiontos_winner = form.cleaned_data["auctiontos_winner"]
            obj.winning_price = form.cleaned_data["winning_price"]
            obj.custom_checkbox = form.cleaned_data["custom_checkbox"]
            obj.custom_field_1 = form.cleaned_data["custom_field_1"]
            obj.custom_dropdown = form.cleaned_data["custom_dropdown"]
            # Assigned field by field (no form.save()), and species was once missing from the list.
            # Guarded on the auction setting: EditLot has no instance, so with the field off
            # cleaned_data holds a blank and would wipe the column.
            species = form.cleaned_data.get("species") if self.auction.use_scientific_name else None
            previous_species = obj.species_id
            species_changed = bool(self.auction.use_scientific_name) and obj.species_id != getattr(species, "pk", None)
            if self.auction.use_scientific_name:
                obj.species = species
            # need to make sure the winner matches the auctiontos_winner
            if obj.pk and obj.winner:
                if not obj.auctiontos_winner:
                    obj.winner = None
                elif obj.auctiontos_winner.user:
                    obj.winner = obj.auctiontos_winner.user
                # winner isn't set when auctiontos_winner is first set; winner is rarely used in auctions.
            obj.save()
            if obj.sold and {"auctiontos_winner", "winning_price"} & set(form.changed_data):
                queue_lot_recorded(self.auction, obj)
            # Teach the cache only here, on a real change: auction admins correcting a lot, revertible
            # on the gaps page. Seller forms don't. The vote first, so it is about the old answer.
            if self.auction.use_scientific_name and obj.lot_name:
                record_species_choice(obj, previous=previous_species, user=self.request.user)
            if species_changed and obj.lot_name:
                Lot.objects.filter(pk=obj.pk).update(species_reviewed_on=timezone.now())
            if species_changed and species and obj.lot_name:
                remember_species(obj.lot_name, species, source="user", user=self.request.user)
            # add message if the winner or price changed
            if obj.auctiontos_winner:
                if self.lot_initial_winner != obj.auctiontos_winner or "winning_price" in form.changed_data:
                    try:
                        obj.add_winner_message(self.request.user, obj.auctiontos_winner, obj.winning_price)
                    except Exception:
                        logger.exception("add_winner_message failed for lot %s", obj.pk)
                    if not obj.date_end:
                        obj.date_end = timezone.now()
                        obj.active = False
                        obj.save()
                    if obj.auction and obj.auction.club and not obj.bap_points_awarded and not obj.manually_approved:
                        try:
                            obj.auto_award_bap_points()
                        except Exception:
                            logger.exception("auto_award_bap_points failed for lot %s", obj.pk)
            _recalculate_invoices(stale_invoices)
            return close_modal_response("reload-page")
        else:
            return self.form_invalid(form)
