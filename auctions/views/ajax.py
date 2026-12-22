"""The small endpoints pages call: POST targets, HTMx fragments and moderation actions.

``PageViewCreate`` writes every page-view record and is the busiest endpoint here.
"""

import logging
import re
from datetime import timedelta
from io import BytesIO
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.models import User
from django.contrib.sites.models import Site
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import (
    Q,
)
from django.db.models.base import Model as Model
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseBadRequest,
    JsonResponse,
)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from PIL import Image
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.exceptions import NotAuthenticated
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.views import APIView
from user_agents import parse
from webpush import send_user_notification
from webpush.models import PushInformation

from auctions import blockers, club_sites
from auctions.client_ip import client_ip
from auctions.crawlers import is_automated_browser, is_crawler, is_scraper_network
from auctions.filters import (
    AuctionTOSFilter,
)
from auctions.form_friction import (
    ABANDON_SESSION_KEY,
    MAX_ABANDONED_FIELDS,
    read_abandon_token,
)
from auctions.friction_models import BID_STAGE_ORDER
from auctions.lot_feedback import NEGATIVE_NEEDS_COMMENT, FeedbackRefused, clean_source, set_feedback
from auctions.models import (
    AbandonedBid,
    Auction,
    AuctionCampaign,
    AuctionTOS,
    Bid,
    ClubMember,
    FormFailure,
    Invoice,
    Lot,
    LotImage,
    PageView,
    UserBan,
    UserData,
    UserInterestCategory,
    Watch,
)
from auctions.notifications import CATEGORY_LOT_SELLING, user_has_app_push
from auctions.rate_limit import over_the_limit
from auctions.tasks import (
    cancel_invoice_notification,
    schedule_invoice_notification,
    send_push_to_user,
)

from .base import (
    INVOICE_NOTIFICATION_DELAY_SECONDS,
    UNASSIGNED_BIDDER_NUMBER_LABEL,
    AuctionViewMixin,
    _ensure_invoice_renewal_state,
    _process_invoice_membership_renewal,
    _sync_tos_alternate_split,
    auctions_available_for_contact_autofill,
    check_club_permission,
)

logger = logging.getLogger(__name__)


class CreateUserBan(APIView):
    """Ban a user - POST only"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        user = request.user
        bannedUser = get_object_or_404(User, pk=pk)
        if bannedUser.pk == user.pk:
            # Banning yourself removed your own lots from every auction you run.
            return redirect(reverse("userpage", kwargs={"slug": bannedUser.username}))
        obj, created = UserBan.objects.update_or_create(
            banned_user=bannedUser,
            user=user,
            defaults={},
        )
        # Every auction this user administers, matching Auction.user_banned_by_admins.
        auctionsList = (
            Auction.objects.exclude(is_deleted=True)
            .filter(Q(created_by=user.pk) | Q(auctiontos__user=user, auctiontos__is_admin=True))
            .distinct()
        )
        # Delete the banned user's bids on active lots or active auctions.
        bids = (
            Bid.objects.exclude(is_deleted=True)
            .filter(user=bannedUser, lot_number__is_deleted=False)
            .filter(Q(lot_number__user=user.pk) | Q(lot_number__auction__in=auctionsList))
            .select_related("lot_number__auction")
        )
        for bid in bids:
            if not bid.lot_number.ended:
                logger.info("Deleting bid %s", str(bid))
                bid.delete()
        # Undo their buy-now purchases, clearing auctiontos_winner too.
        buy_now_lots = Lot.objects.exclude(is_deleted=True).filter(winner=bannedUser, auction__in=auctionsList)
        for lot in buy_now_lots:
            lot.winner = None
            lot.auctiontos_winner = None
            lot.winning_price = None
            lot.save()
        # Remove (not delete) their lots from these auctions.
        lots = Lot.objects.exclude(is_deleted=True).filter(
            Q(user=bannedUser) | Q(auctiontos_seller__user=bannedUser), auction__in=auctionsList
        )
        for lot in lots:
            if not lot.ended:
                logger.info("User %s has banned lot %s", str(user), lot)
                lot.banned = True
                lot.ban_reason = "The seller of this lot has been banned from this auction"
                lot.save()
        return redirect(reverse("userpage", kwargs={"slug": bannedUser.username}))


class LotDeactivate(APIView):
    """Deactivate or activate a lot - POST only"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        lot = get_object_or_404(Lot, pk=pk, is_deleted=False)

        # Owner or superuser, and not lots in auctions.
        if lot.auction:
            messages.error(request, "Your account doesn't have permission to view this page")
            return redirect(reverse("home"))

        if not lot.is_owned_by(request.user) and not request.user.is_superuser:
            messages.error(request, "Your account doesn't have permission to view this page")
            return redirect(reverse("home"))

        if lot.deactivated:
            # Putting it back on sale is selling outside an auction.
            if not request.user.is_superuser and not request.user.userdata.can_sell_standalone_lots:
                return HttpResponse("Selling outside an auction isn't available", status=403)
            lot.deactivated = False
        else:
            bids = Bid.objects.exclude(is_deleted=True).filter(lot_number=lot.lot_number)
            for bid in bids:
                bid.delete()
            lot.deactivated = True
        lot.save()
        return HttpResponse("success")


class UserUnban(APIView):
    """Unban a user - POST only"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        user = request.user
        bannedUser = get_object_or_404(User, pk=pk)
        obj, created = UserBan.objects.update_or_create(
            banned_user=bannedUser,
            user=user,
            defaults={},
        )
        obj.delete()
        return redirect(reverse("userpage", kwargs={"slug": bannedUser.username}))


class ImagesPrimary(APIView):
    """Make an image the lot's primary image. Doesn't check lot.can_add_images."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            lotImage = LotImage.objects.get(pk=int(request.POST["pk"]))
        except (LotImage.DoesNotExist, ValueError, KeyError):
            return HttpResponse("Image not found, specify a valid pk")
        if not lotImage.lot_number.image_permission_check(request.user):
            messages.error(request, "Only the lot creator can change images")
            return redirect(reverse("home"))
        LotImage.objects.filter(lot_number=lotImage.lot_number.pk).update(is_primary=False)
        lotImage.is_primary = True
        lotImage.save()
        return HttpResponse("Success")


class ImagesRotate(APIView):
    """Rotate a lot image by the posted angle."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            pk = int(request.POST["pk"])
            angle = int(request.POST["angle"])
        except (KeyError, ValueError):
            return HttpResponse("user, pk, and angle are required")
        try:
            lotImage = LotImage.objects.get(pk=pk)
        except LotImage.DoesNotExist:
            return HttpResponse(f"Image {pk} not found")
        if not lotImage.lot_number.image_permission_check(request.user):
            messages.error(request, "Only the lot creator can rotate images")
            return redirect(reverse("home"))
        if not lotImage.image:
            return HttpResponse("No image")
        temp_image = Image.open(BytesIO(lotImage.image.read()))
        temp_image = temp_image.rotate(angle, expand=True)
        if temp_image.mode in ("RGBA", "P"):
            temp_image = temp_image.convert("RGB")
        output = BytesIO()
        temp_image.save(output, format="JPEG", quality=85)
        output.seek(0)
        # Overwrite the original image
        lotImage.image.save(
            lotImage.image.name.replace("images/", ""),
            ContentFile(output.read()),
            save=True,
        )
        return HttpResponse("Success")


#: The ratings a lot's feedback can hold. "0" clears one.
FEEDBACK_RATINGS = ("-1", "0", "1")


class Feedback(APIView):
    """Leave buyer or seller feedback on a lot: api/feedback/<lot_number>/<buyer|seller>."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk, leave_as):
        data = request.POST
        try:
            lot = Lot.objects.get(pk=pk, is_deleted=False)
        except Lot.DoesNotExist:
            msg = f"No lot found with key {pk}"
            raise Http404(msg)
        if leave_as == "winner":
            allowed = lot.won_by(request.user)
        elif leave_as == "seller":
            allowed = bool(lot.is_owned_by(request.user))
        else:
            allowed = False
        if not allowed:
            messages.error(request, "Only the seller or winner of a lot can leave feedback")
            return redirect(reverse("home"))
        # Anything else was a DataError 500, or a stored rating of 7 that no count reads.
        rating = data.get("rating")
        if rating not in FEEDBACK_RATINGS:
            rating = None
        source = clean_source(data.get("source"))
        if isinstance(request.successful_authenticator, TokenAuthentication):
            source = "mobile_app"
        try:
            set_feedback(
                lot,
                leave_as,
                user=request.user,
                source=source,
                rating=None if rating is None else int(rating),
                text=data.get("text"),
            )
        except FeedbackRefused:
            # The only refusal; its fixed wording, never the exception's text.
            return HttpResponse(NEGATIVE_NEEDS_COMMENT, status=400)
        return HttpResponse("Success")


def clean_referrer(url):
    """Make a URL more human readable"""
    if not url:
        url = ""
    url = re.sub(r"^https?://", "", url)  # no http/s at the beginning
    if Site.objects.get_current().domain not in url:
        url = re.sub(r"\?.*", "", url)  # remove get params
    url = re.sub(r"^www\.", "", url)  # www
    url = re.sub(r"/+$", "", url)  # trailing /
    if re.search(r"(facebook)\.", url):
        url = "Facebook"
    if re.search(r"(google)\.", url):
        url = "Google"
    return url


def page_view_path(url, host=""):
    """The stored form of ``PageView.url``: a site-relative path without query or fragment.

    This endpoint is ``AllowAny``, so it normalizes rather than trusts. Other hosts are stored whole.
    Only http/https survive, since the admin dashboard renders this as a link.
    """
    if not url:
        return ""
    parts = urlsplit(url)
    if parts.scheme and parts.scheme not in ("http", "https"):
        return ""
    if parts.netloc and parts.netloc.lower() != (host or "").lower():
        return url[:600]
    return (parts.path or "/")[:600]


#: Beacon writes one address may make in a minute. Both beacons are ``AllowAny`` and a cookieless
#: caller costs a session row as well as the row itself -- a PageView, which is kept forever. Set
#: well above a busy venue's shared wifi, where every phone is one address.
PAGE_VIEWS_PER_ADDRESS_PER_MINUTE = 300
ABANDONED_FORMS_PER_ADDRESS_PER_MINUTE = 30


def beacon_over_the_limit(request, bucket, limit):
    """Count one write against the caller's address; True once this minute's ``limit`` is spent."""
    return over_the_limit(request, bucket, limit, 60)


class FormAbandonedBeacon(APIView):
    """Record a form someone edited and left without saving, posted by ``unsaved_changes.js`` via sendBeacon.

    Unauthenticated, so: the form name comes from a server-signed token
    (``form_friction.abandon_token``); only field names are stored, never values; one row per form
    per session.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        form_name = read_abandon_token(request.POST.get("token", ""))
        if not form_name:
            return JsonResponse({"recorded": False}, status=200)
        session = request.session
        already = session.get(ABANDON_SESSION_KEY) or []
        if form_name in already:
            return JsonResponse({"recorded": False}, status=200)
        fields = [
            str(name)[:100]
            for name in str(request.POST.get("fields", "")).split(",")[:MAX_ABANDONED_FIELDS]
            if name.strip()
        ]
        try:
            # Clamped: out-of-range values would be a DataError 500.
            seconds = max(0, min(int(request.POST.get("seconds", 0) or 0), 60 * 60 * 24))
        except (TypeError, ValueError):
            seconds = None
        if beacon_over_the_limit(request, "form-abandoned", ABANDONED_FORMS_PER_ADDRESS_PER_MINUTE):
            return JsonResponse({"recorded": False}, status=200)
        user = request.user if request.user.is_authenticated else None
        if not user and not request.session.session_key:
            request.session.save()
        FormFailure.objects.create(
            kind="abandoned",
            form_name=form_name,
            url=page_view_path(request.POST.get("url", ""), request.get_host()),
            user=user,
            session_id=(request.session.session_key or "")[:100],
            field_errors={name: ["edited"] for name in fields},
            seconds_on_page=seconds,
        )
        session[ABANDON_SESSION_KEY] = [*already, form_name][-40:]
        return JsonResponse({"recorded": True}, status=201)


#: Script errors one address may report in a minute; the page itself sends at most a few per load.
SCRIPT_ERRORS_PER_ADDRESS_PER_MINUTE = 20


class ScriptErrorBeacon(APIView):
    """Record a browser script error on one of our pages, posted by ``script_errors.js``.

    Unauthenticated, like the form beacon, so it trusts nothing: only errors from our own scripts are
    kept (``blockers.script_error_wanted``), every field is cut short, and the address is rate limited
    before ``blockers.record`` drops repeats. 204 either way.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        source = str(request.POST.get("source", ""))[:300]
        if not blockers.script_error_wanted(source, request.get_host()):
            return HttpResponse(status=204)
        if beacon_over_the_limit(request, "script-error", SCRIPT_ERRORS_PER_ADDRESS_PER_MINUTE):
            return HttpResponse(status=204)
        message = str(request.POST.get("message", ""))[:300]
        try:
            line = max(0, min(int(request.POST.get("line", 0) or 0), 10_000_000))
        except (TypeError, ValueError):
            line = 0
        script = page_view_path(source, request.get_host())
        blockers.record(
            request,
            "script",
            f"{script}:{line}",
            message,
            url=page_view_path(str(request.POST.get("url", ""))[:600], request.get_host()),
        )
        return HttpResponse(status=204)


class AbandonedBidBeacon(APIView):
    """Record a bid somebody started on a lot page and didn't place, posted by the page via sendBeacon.

    Signed-in people only: nobody else can bid. One row per person per lot, moved on to a further stage
    (``friction_models.BID_STAGES``) but never back. 204 for anything not worth a row.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request, pk):
        stage = request.POST.get("stage", "")
        if not request.user.is_authenticated or stage not in BID_STAGE_ORDER:
            return HttpResponse(status=204)
        if beacon_over_the_limit(request, "bid-abandoned", ABANDONED_FORMS_PER_ADDRESS_PER_MINUTE):
            return HttpResponse(status=204)
        lot = beacon_subject(Lot, pk, is_deleted=False)
        if lot is None:
            return HttpResponse(status=204)
        row, created = AbandonedBid.objects.get_or_create(lot=lot, user=request.user, defaults={"stage": stage})
        if not created and BID_STAGE_ORDER.index(stage) > BID_STAGE_ORDER.index(row.stage):
            row.stage = stage
            row.save(update_fields=["stage", "updatedon"])
        return HttpResponse(status=204)


def another_clubs_auction_on_club_host(request, auction, referrer: str) -> bool:
    """A view, on one club's website, of an auction some other club (or nobody's club) runs, that
    the visitor didn't reach from a page of that same website.

    A club's site links to its own auctions (``club_sites.share_origin``), and the rest of this site
    under its ``/a/`` is reached by clicking through from one of its pages. Landing straight on another
    club's lot there is a crawler walking the whole site through it: the December 2026 residential-proxy
    scraper did exactly that, on a current Chrome no other check could tell apart.
    """
    site = getattr(request, "club_site", None)
    if not (site and auction and auction.club_id != site.club_id):
        return False
    came_from = (urlsplit(referrer).hostname or "").lower()
    return came_from != club_sites.host_of(request)


def beacon_subject(model, pk, **extra):
    """The lot or auction a page view names, or None. Empty or junk pks mean not given, not a 500."""
    if not pk:
        return None
    try:
        return model.objects.filter(pk=pk, **extra).first()
    except (ValueError, TypeError):
        return None


class PageViewCreate(APIView):
    """Record page views"""

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def post(self, request):
        if is_crawler(request) or beacon_over_the_limit(request, "pageview", PAGE_VIEWS_PER_ADDRESS_PER_MINUTE):
            return HttpResponse(status=204)
        data = request.POST
        auction = beacon_subject(Auction, data.get("auction"))
        lot_number = beacon_subject(Lot, data.get("lot"), is_deleted=False)
        url = page_view_path(data.get("url"), request.get_host())
        first_view = data.get("first_view", False)
        if request.user.is_authenticated:
            user = request.user
            session_id = None
        else:
            # anonymous users go by session
            user = None
            # saving the session will force key generation
            if not request.session.session_key:
                request.session.save()
            session_id = request.session.session_key
        if first_view == "true":  # good ol Javascript
            user_agent = request.META.get("HTTP_USER_AGENT", "")
            # platform = 'UNKNOWN'
            os = "UNKNOWN"
            parsed_ua = parse(user_agent)
            user_agent = user_agent[:200]
            # .get() with no default: an absent referrer is an ordinary beacon, not a 500. This
            # endpoint is AllowAny, so a missing field must never raise.
            referrer = clean_referrer(data.get("referrer") or "")[:600]
            # PageView.source is 200 characters, and STRICT mode refuses a longer one.
            source = data.get("src", None)
            if source:
                source = source[:200]
            uid = data.get("uid", None)
            # mark auction campaign results if applicable present
            ip = client_ip(request)
            if uid:  # and not request.user.is_authenticated:
                UserData.objects.filter(unsubscribe_link=uid).update(last_activity=timezone.now())
            if source:
                campaign = AuctionCampaign.objects.filter(uuid=source).first()
                if campaign and campaign.result == "NONE":
                    campaign.result = "VIEWED"
                    campaign.save()
                if campaign and campaign.result != "ERR" and campaign.user is not None and campaign.auction is not None:
                    tos = AuctionTOS.objects.filter(user=campaign.user, auction=campaign.auction).first()
                    if tos:
                        campaign.result = "JOINED"
                        campaign.save()
            # A scraper's view is not counted, but a person caught by mistake still gets the rest.
            if user or not (
                is_automated_browser(request.META.get("HTTP_USER_AGENT", ""))
                or is_scraper_network(ip)
                or another_clubs_auction_on_club_host(request, auction, data.get("referrer") or "")
            ):
                PageView.objects.create(
                    lot_number=lot_number,
                    url=url,
                    auction=auction,
                    session_id=session_id,
                    user=user,
                    user_agent=user_agent,
                    ip_address=ip[:100],
                    platform=parsed_ua.os.family,
                    os=os,
                    referrer=referrer[:600],
                    title=data.get("title", "")[:600],
                    source=source,
                )
            if user:
                UserData.objects.filter(user=user).update(last_activity=timezone.now())
            if user and lot_number and lot_number.species_category:
                # create/increment interest in this category for this view
                UserInterestCategory.add_interest(user, lot_number.species_category, settings.VIEW_WEIGHT)
            if auction and user:
                if not source:
                    source = referrer
                try:
                    with transaction.atomic():
                        campaign = AuctionCampaign.objects.create(
                            auction=auction,
                            user=user,
                            email=user.email,
                            source=source[:200],
                            promo_key=AuctionCampaign.view_key_for(auction, user),
                        )
                except (ValidationError, IntegrityError):
                    # campaign already exists
                    pass
        return HttpResponse("Success")


class InvoicePaid(APIView):
    """Mark an invoice paid, ready or open. POST, auction admins only (club admins for renewal-only invoices).

    It books ClubMoney and can trigger renewals, so it's never reachable via the emailed no-login UUID.
    """

    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [AllowAny]  # Auth is enforced manually in post()

    def post(self, request, *args, **kwargs):
        # Only real model choices.
        new_status = kwargs["status"]
        valid_statuses = {value for value, _label in Invoice._meta.get_field("status").choices}
        if new_status not in valid_statuses:
            msg = "Invalid invoice status"
            raise Http404(msg)
        if not request.user.is_authenticated:
            raise NotAuthenticated()
        invoice = get_object_or_404(Invoice, pk=kwargs["pk"])
        auction = invoice.auction
        if auction:
            if not auction.permission_check(request.user):
                raise PermissionDenied()
        elif invoice.club:
            # Renewal-only invoice (no auction): check club permission
            if not check_club_permission(request.user, invoice.club, "permission_add_edit"):
                raise PermissionDenied()
        else:
            raise PermissionDenied()
        if new_status in ("PAID", "UNPAID") and not invoice.renewal_needed:
            _ensure_invoice_renewal_state(invoice)
        # Save the status first; nothing after it may block the change.
        run_at = None
        if new_status in ("UNPAID", "PAID"):
            run_at = timezone.now() + timedelta(seconds=INVOICE_NOTIFICATION_DELAY_SECONDS)
        # Lock the row, so an adjustment saved meanwhile waits for this change. The total is recalculated
        # first, so entering PAID freezes it with that adjustment included. Only the columns that change
        # are written: a full-row save would write back the total read before the lock.
        with transaction.atomic():
            invoice = get_object_or_404(Invoice.objects.select_for_update(), pk=invoice.pk)
            invoice.recalculate()
            old_status = invoice.status
            invoice.status = new_status
            if run_at:
                invoice.invoice_notification_due = run_at
            elif new_status == "DRAFT":
                invoice.invoice_notification_due = None
            invoice.save(update_fields=["status", "invoice_notification_due", "auction"])
        try:
            if run_at:
                schedule_invoice_notification(invoice.pk, run_at)
            elif new_status == "DRAFT":
                cancel_invoice_notification(invoice.pk)
        except Exception:
            logger.exception("schedule/cancel invoice notification failed for invoice %s", invoice.pk)
        if new_status == "PAID":
            try:
                _process_invoice_membership_renewal(
                    invoice, acting_user=request.user if request.user.is_authenticated else None
                )
            except Exception:
                logger.exception("invoice membership renewal failed for invoice %s", invoice.pk)
            try:
                buyer_tos = getattr(invoice, "auctiontos_user", None)
                if buyer_tos and buyer_tos.clubmember_id:
                    buyer_tos.clubmember.update_last_club_activity()
            except Exception:
                logger.exception("last_club_activity update failed for invoice %s buyer", invoice.pk)
        user = request.user if request.user.is_authenticated else None
        # Club-only renewal invoices have no auction.
        if auction and invoice.auctiontos_user:
            try:
                auction.create_history(
                    applies_to="INVOICES",
                    action=f"Set invoice for {invoice.auctiontos_user.name} to {invoice.get_status_display()}",
                    user=user,
                    # Codes, not labels: organizer_struggles reads moves back a stage off this.
                    changed_fields={"status": {"from": old_status, "to": new_status}},
                )
            except Exception:
                logger.exception("create_history failed for invoice %s", invoice.pk)
        is_admin = True  # This endpoint is now admin-only (no UUID/member-facing access)
        buttons_html = render_to_string("invoice_buttons.html", {"invoice": invoice})
        renewal_ctx = {"invoice": invoice, "is_admin": is_admin}
        renewal_html = render_to_string("auctions/partials/invoice_membership_renewal.html", renewal_ctx)
        # OOB swap of the renewal section so its state updates without a reload.
        renewal_oob = ""
        if 'id="invoice-membership-renewal"' in renewal_html:
            renewal_oob = renewal_html.replace(
                '<div id="invoice-membership-renewal"',
                '<div hx-swap-oob="outerHTML" id="invoice-membership-renewal"',
                1,
            )
        return HttpResponse(buttons_html + renewal_oob, status=200)


class APIPostView(APIView):
    """POST only method to do stuff, logged in users only"""

    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        raise NotImplementedError()


class InvoiceRenewalNeededToggleView(APIView):
    authentication_classes = [TokenAuthentication, SessionAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        invoice = get_object_or_404(Invoice, pk=pk)
        if invoice.auction:
            if not invoice.auction.permission_check(request.user):
                raise PermissionDenied()
        elif invoice.club:
            if not check_club_permission(request.user, invoice.club, "permission_add_edit"):
                raise PermissionDenied()
        else:
            raise PermissionDenied()
        if invoice.renewal_processed:
            return HttpResponseBadRequest("Renewal already processed for this invoice.")
        renewal_needed = str(request.POST.get("renewal_needed", "")).lower() in ("1", "true", "on", "yes")
        if renewal_needed and invoice.member_membership_carried_by:
            return HttpResponseBadRequest("This membership is carried with another member's.")
        invoice.renewal_needed = renewal_needed
        invoice.renewal_manually_set = True
        invoice.save(update_fields=["renewal_needed", "renewal_manually_set"])
        # A club member gets the club member discount and alternate split.
        _sync_tos_alternate_split(invoice.auctiontos_user, invoice)
        invoice.recalculate()
        ctx = {"invoice": invoice, "is_admin": True, "csrf_token": get_token(request)}
        body = render_to_string("auctions/partials/invoice_membership_renewal.html", ctx, request=request)
        # OOB swaps for the fee, discount, tax, total and quick-checkout summary.
        fee_row = render_to_string("auctions/partials/invoice_membership_fee_row.html", ctx, request=request)
        discount_row = render_to_string("auctions/partials/invoice_club_member_discount_row.html", ctx, request=request)
        tax_row = render_to_string("auctions/partials/invoice_tax_row.html", ctx, request=request)
        total_row = render_to_string("auctions/partials/invoice_final_total_row.html", ctx, request=request)
        oob_fee = fee_row.replace("<tr id=", '<tr hx-swap-oob="outerHTML" id=', 1)
        oob_discount = discount_row.replace("<tr id=", '<tr hx-swap-oob="outerHTML" id=', 1)
        oob_tax = tax_row.replace("<tr id=", '<tr hx-swap-oob="outerHTML" id=', 1)
        oob_total = total_row.replace("<tr id=", '<tr hx-swap-oob="outerHTML" id=', 1)
        # <tr> OOB swaps inside <table> so the parser keeps them (a <template> is inert to htmx).
        oob_fee = f"<table>{oob_fee}</table>"
        oob_discount = f"<table>{oob_discount}</table>"
        oob_tax = f"<table>{oob_tax}</table>"
        oob_total = f"<table>{oob_total}</table>"
        oob_summary_checkout = format_html(
            '<span id="quick-checkout-invoice-summary" hx-swap-oob="outerHTML">{}</span>',
            invoice.invoice_summary_short,
        )
        oob_summary_invoice = format_html(
            '<span id="invoice-summary-short" hx-swap-oob="outerHTML">{}</span>', invoice.invoice_summary_short
        )
        # The auctiontos/clubmember admin modal's title. It carries the person's name, which they typed.
        oob_modal_title = format_html(
            '<h5 class="modal-title" id="modal-invoice-title" hx-swap-oob="outerHTML">{}</h5>', invoice.invoice_summary
        )
        response = HttpResponse(
            body
            + oob_fee
            + oob_discount
            + oob_tax
            + oob_total
            + oob_summary_checkout
            + oob_summary_invoice
            + oob_modal_title
        )
        # Quick checkout regenerates its QR codes.
        response["HX-Trigger"] = "renewalToggled"
        return response


class UpdateLotPushNotificationsView(APIPostView):
    def post(self, request, *args, **kwargs):
        userdata = request.user.userdata
        userdata.push_notifications_when_lots_sell = True
        userdata.save(update_fields=["push_notifications_when_lots_sell"])
        return JsonResponse({"result": "success"})


def _send_test_push(user, *, title, body, url, tag, icon=None, auction_pk=None):
    """A test push by the channel the real one will use: the app, else this account's browsers. False if neither."""
    if user_has_app_push(user):
        transaction.on_commit(
            lambda: send_push_to_user.delay(
                user.pk,
                title=title,
                body=body,
                url=url,
                category=CATEGORY_LOT_SELLING,
                collapse_key=tag,
                auction_pk=auction_pk,
            )
        )
        return True
    if not PushInformation.objects.filter(user=user).exists():
        return False
    payload = {"head": title, "body": body, "url": url, "tag": tag}
    if icon:
        payload["icon"] = icon
    send_user_notification(user=user, payload=payload, ttl=10000)
    return True


class LotPushTestNotificationView(APIPostView):
    def post(self, request, *args, **kwargs):
        lot = get_object_or_404(Lot, pk=kwargs["pk"], is_deleted=False)
        if not Watch.objects.filter(lot_number=lot, user=request.user).exists():
            return JsonResponse({"result": "error", "message": "You must watch this lot first."}, status=403)
        sent = _send_test_push(
            request.user,
            title=f"{lot.lot_name} test notification",
            body=f"Lot {lot.lot_number_display} test notification for this watched lot.",
            url=f"https://{lot.full_lot_link}",
            tag=f"lot_sell_notification_test_{lot.pk}",
            icon=lot.thumbnail.display_url if lot.thumbnail else None,
            auction_pk=lot.auction_id,
        )
        if not sent:
            return JsonResponse({"result": "error", "message": "No push subscription found."}, status=400)
        return JsonResponse({"result": "success"})


class PushTestNotificationView(APIPostView):
    """The help's Test notification button: no lot needed."""

    def post(self, request, *args, **kwargs):
        sent = _send_test_push(
            request.user,
            title="Test notification",
            body="This is what you'll get when a lot you watch is about to sell.",
            url=request.build_absolute_uri(reverse("help_guide", kwargs={"slug": "in-person-auctions"}) + "#coming-up"),
            tag="lot_sell_notification_test",
        )
        if not sent:
            return JsonResponse({"result": "error", "message": "No push subscription found."}, status=400)
        return JsonResponse({"result": "success"})


class CheckUsernameAvailability(APIView):
    """GET /check-username/?username=foo for signup validation. No authentication."""

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        username = request.GET.get("username", "").strip()
        if not username:
            return JsonResponse({"available": False, "error": "No username provided"})
        taken = User.objects.filter(username__iexact=username).exists()
        return JsonResponse({"available": not taken})


class AuctionTOSValidation(AuctionViewMixin, APIPostView):
    """Real-time validation for the auctiontos admin create form. See views.AuctionTOSAdmin."""

    def post(self, request, *args, **kwargs):
        pk = request.POST.get("pk", None)
        try:
            pk = int(pk) if pk is not None else None
        except ValueError:
            pk = None
        name = request.POST.get("name", None)
        bidder_number = request.POST.get("bidder_number", None)
        email = request.POST.get("email", None)
        # JavaScript fills every matching id on the form from this.
        result = {
            "id_bidder_number": "",
            "id_name": "",
            "id_email": "",
            "id_address": "",
            "id_is_club_member": "",
            "id_phone_number": "",
            "id_memo": "",
            "name_tooltip": "",
            "bidder_number_tooltip": "",
            "email_tooltip": "",
        }
        base_qs = self.auction.tos_qs
        if pk:
            base_qs = base_qs.exclude(pk=pk)
        if name and not email and not pk:
            old_auctions = auctions_available_for_contact_autofill(
                self.request.user, extra_created_by=self.auction.created_by
            )
            qs = AuctionTOS.objects.filter(auction__in=old_auctions, email__isnull=False).order_by("-createdon")
            old_tos = AuctionTOSFilter.generic(self, qs, name, match_names_only=True).first()
            if old_tos:
                result["id_name"] = old_tos.name
                result["id_email"] = old_tos.email
                result["id_address"] = old_tos.address
                result["id_is_club_member"] = old_tos.is_club_member
                result["id_phone_number"] = old_tos.phone_number
                result["id_memo"] = old_tos.memo
            else:
                logger.info("no user found in older auctions with name %s", name)
        if name:
            existing_tos_in_this_auction = AuctionTOSFilter.generic(self, base_qs, name, match_names_only=True).first()
            if existing_tos_in_this_auction:
                existing_bidder_number = existing_tos_in_this_auction.bidder_number or UNASSIGNED_BIDDER_NUMBER_LABEL
                result["name_tooltip"] = (
                    f"There's already a user in this auction named {existing_tos_in_this_auction.name} "
                    f"(bidder number: {existing_bidder_number})"
                )
            else:
                logger.info("no user found in older auctions with name %s", name)
        if email:
            existing_tos_in_this_auction = base_qs.filter(email=email).first()
            if existing_tos_in_this_auction:
                result["email_tooltip"] = "Email is already in this auction"
            else:
                logger.info("no user found in this auction with email %s", email)
        if bidder_number:
            existing_tos_in_this_auction = base_qs.filter(bidder_number=bidder_number).first()
            if existing_tos_in_this_auction:
                result["bidder_number_tooltip"] = "Bidder number in use"
            elif self.auction.is_club_managed:
                clash = ClubMember.objects.filter(
                    club=self.auction.club, bidder_number=bidder_number, is_deleted=False
                ).first()
                if clash:
                    result["bidder_number_tooltip"] = f"Bidder number in use by {clash.name}"
            else:
                logger.info("no user found in this auction with email %s", email)
        return JsonResponse(result)
