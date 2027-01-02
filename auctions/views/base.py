"""Shared view machinery: the mixins that decide who may see a page.

:class:`AuctionViewMixin` and :class:`ClubViewMixin` resolve the URL's auction or club and the
viewer's role. Every views module imports from here, never from each other.
:func:`check_club_permission` is the one club permission gate. The membership-renewal helpers live
here because payments, webhooks, invoices and member pages all use them.
"""

import collections
import contextlib
import contextvars
import json
import logging
from datetime import date as date_type
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import ImproperlyConfigured, PermissionDenied
from django.db import transaction
from django.db.models import (
    Q,
    Sum,
)
from django.db.models.base import Model as Model
from django.db.models.functions import TruncMonth
from django.http import (
    Http404,
    HttpResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.cache import patch_cache_control
from django.utils.functional import cached_property
from django.utils.http import url_has_allowed_host_and_scheme
from django_filters.views import FilterView
from django_tables2 import SingleTableMixin
from rest_framework.permissions import BasePermission

from auctions import lot_feedback
from auctions.client_ip import visitor_coordinates
from auctions.crawlers import is_crawler
from auctions.helper_functions import cookie_coordinates
from auctions.models import (
    Auction,
    AuctionTOS,
    BapAward,
    Club,
    ClubHistory,
    ClubMember,
    ClubMoney,
    Invoice,
    InvoicePayment,
    PickupLocation,
    UserData,
)
from auctions.services import SHARED_MEMBER_FIELDS, clear_bidder_number_in
from auctions.tasks import (
    maybe_send_membership_renewal_confirmation,
)

# Distance conversion constant
MILES_TO_KM = 1.60934

# Delay before an invoice email, allowing undo.
INVOICE_NOTIFICATION_DELAY_SECONDS = 15

# Maximum length for feedback text fields
FEEDBACK_TEXT_MAX_LENGTH = lot_feedback.FEEDBACK_TEXT_MAX_LENGTH

UNASSIGNED_BIDDER_NUMBER_LABEL = "not assigned"

logger = logging.getLogger(__name__)


class HTMxTableView(SingleTableMixin, FilterView):
    """Shared behavior for list views that render a full page plus an HTMX table partial."""

    htmx_template_name = "tables/table_generic.html"
    filter_placeholder_text = None
    possible_filters = ()
    htmx_table_header_template = None

    def get_template_names(self):
        if self.request.htmx:
            return self.htmx_template_name
        template_name = getattr(self, "template_name", None)
        if not template_name:
            msg = f"{self.__class__.__name__} must define 'template_name' when not using htmx requests"
            raise ImproperlyConfigured(msg)
        return template_name

    def get_filter_placeholder_text(self):
        return self.filter_placeholder_text

    def get_possible_filters(self):
        return list(self.possible_filters)

    def get_htmx_table_header_template(self):
        return self.htmx_table_header_template

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        filter_placeholder_text = self.get_filter_placeholder_text()
        context["filter_placeholder_text"] = filter_placeholder_text
        context["possible_filters"] = self.get_possible_filters()
        context["htmx_table_header_template"] = self.get_htmx_table_header_template()
        filterset = context.get("filter")
        if filterset and filter_placeholder_text:
            query_field = filterset.form.fields.get("query")
            if query_field:
                query_field.widget.attrs["placeholder"] = filter_placeholder_text
        return context


def _sign_in_first(dispatch):
    """Wrap a view's dispatch so a signed-out visitor goes to sign in before any permission check runs."""

    def wrapped(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        return dispatch(self, request, *args, **kwargs)

    wrapped.signs_in_first = True
    wrapped.__name__ = dispatch.__name__
    wrapped.__doc__ = dispatch.__doc__
    wrapped.__wrapped__ = dispatch
    return wrapped


class AuctionViewMixin:
    """Sets self.auction from the URL slug and checks the user's permission.

    A view that is also a ``LoginRequiredMixin`` sends a signed-out visitor to sign in first. Many of these
    views check permission in their own ``dispatch()`` before ``super().dispatch()`` reaches the login check,
    or list this mixin ahead of ``LoginRequiredMixin``; either way a signed-out admin following a link used to
    get a bare 403. ``__init_subclass__`` wraps whichever ``dispatch`` the class ends up with.
    """

    # True for views shared by admins and others, which then branch on is_auction_admin.
    allow_non_admins = False

    # set automatically in dispatch, unless you manually set it
    auction = None

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if issubclass(cls, LoginRequiredMixin) and not getattr(cls.dispatch, "signs_in_first", False):
            cls.dispatch = _sign_in_first(cls.dispatch)

    def get_auction(self, slug):
        if not self.auction and slug:
            self.auction = get_object_or_404(Auction, slug=slug, is_deleted=False)
            self.require_auction_admin()

    def dispatch(self, request, *args, **kwargs):
        self.get_auction(kwargs.pop("slug", ""))
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def _auction_permission(self):
        """Whether this user may change this auction, once per request. The result is cached, not
        ``is_auction_admin``, which raises depending on ``allow_non_admins``.
        """
        return self.auction.permission_check(self.request.user)

    @property
    def is_auction_admin(self):
        """Whether request.user created or administers the auction."""
        if not self.auction:
            msg = "you must set self.auction (typically in dispatch) for self.is_auction_admin to be available"
            raise ImproperlyConfigured(msg)
        result = self._auction_permission
        if not result:
            if self.allow_non_admins:
                # logger.debug("non-admins allowed")
                pass
            else:
                raise PermissionDenied()
        else:
            pass
        return result

    def require_auction_admin(self):
        """Raise ``PermissionDenied`` unless the caller may change this auction; return whether they can.

        The same check as :attr:`is_auction_admin`, spelled as a call. Every dispatch() used to say
        ``self.is_auction_admin`` on a line of its own and rely on the property raising -- which
        works, but reads as a mistake, and any tidy-up that deleted the "useless expression" would
        have made the view public with no test failing.
        """
        return self.is_auction_admin

    @property
    def can_add_edit_people(self):
        """Club-managed auctions gate people management on the club's permission_add_edit; otherwise
        is_auction_admin. Raises PermissionDenied when neither grants it.
        """
        prev_allow_non_admins = self.allow_non_admins
        self.allow_non_admins = True
        try:
            is_admin = self.is_auction_admin
        finally:
            self.allow_non_admins = prev_allow_non_admins
        if is_admin:
            return True
        if user_can_add_edit_people(self.request.user, self.auction):
            return True
        raise PermissionDenied()

    @property
    def club_sidebar_club(self):
        """The club whose nav sidebar should render on this auction page (or None)."""
        return self.auction.club if self.auction else None

    @property
    def club_sidebar_can_view(self):
        """Whether the user may see the club sidebar on an auction page. Non-raising, for templates."""
        if not self.auction or not self.auction.club_id:
            return False
        return bool(self.auction.permission_check(self.request.user))


def club_from_url(slug):
    """The club a URL names: its number (``Club.url_key``, what links other systems keep use), its slug,
    or failing that its abbreviation (the oldest, if two share one).

    Slug before abbreviation, always: an abbreviation that happened to equal another club's slug used to
    win whenever its club was the older of the two, and every page and embed at that URL showed the
    wrong club.
    """
    if not slug:
        return None
    by_number = Club.objects.filter(number=int(slug)).first() if slug.isdigit() and len(slug) == 10 else None
    return (
        by_number
        or Club.objects.filter(slug=slug).first()
        or Club.objects.filter(abbreviation=slug).exclude(abbreviation="").order_by("pk").first()
    )


#: ``{(user pk, club pk): [ClubMember, ...]}`` while :func:`remembering_club_members` is open, else None.
_club_member_memo = contextvars.ContextVar("club_member_memo", default=None)


@contextlib.contextmanager
def remembering_club_members():
    """Look each (user, club) member row up once inside the block, not once per permission check.

    For read-only requests only (a club site's public GET runs the same lookup six to ten times): a
    row written inside the block is not seen by a later check in it.
    """
    token = _club_member_memo.set({})
    try:
        yield
    finally:
        _club_member_memo.reset(token)


def club_member_rows(user, club):
    """The user's active ``ClubMember`` rows in ``club`` (normally one), in the model's order."""
    if not getattr(user, "is_authenticated", False) or club is None:
        return []
    memo = _club_member_memo.get()
    key = (user.pk, club.pk)
    if memo is not None and key in memo:
        return memo[key]
    rows = list(
        ClubMember.objects.filter(club=club, user=user, is_deleted=False).select_related(
            "club", "membership_carried_by__club"
        )
    )
    if memo is not None:
        memo[key] = rows
    return rows


def club_member_for(user, club):
    """The user's active ``ClubMember`` row in ``club``, or None (the first, as ``.first()`` would pick)."""
    if _club_member_memo.get() is None:
        if not getattr(user, "is_authenticated", False) or club is None:
            return None
        return ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    rows = club_member_rows(user, club)
    return rows[0] if rows else None


def check_club_permission(user, club, permission_name):
    """Whether the user is a superuser or has the named club permission (permission_admin is a wildcard)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    member = club_member_for(user, club)
    if not member:
        return False
    if member.permission_admin:
        return True
    # A name that isn't a permission is a caller bug, not "no". getattr() alone would answer True
    # for any truthy attribute -- check_club_permission(user, club, "pk") granted everything.
    if permission_name not in CLUB_PERMISSION_FIELDS:
        msg = f"{permission_name!r} is not a club permission; expected one of {', '.join(CLUB_PERMISSION_FIELDS)}"
        raise ValueError(msg)
    return bool(getattr(member, permission_name, False))


#: Every ClubMember permission flag; "any permission" gates the speaker directory.
CLUB_PERMISSION_FIELDS = (
    "permission_admin",
    "permission_view",
    "permission_export",
    "permission_add_edit",
    "permission_edit_club",
    "permission_money",
    "permission_manage_auctions",
    "permission_manage_bap",
    "permission_manage_donations",
    "permission_send_announcements",
    "permission_edit_website",
)


#: Any one of these opens the club's member list (``ClubAdminView``); the sidebar's Members link uses the same set.
MEMBER_LIST_PERMISSIONS = (
    "permission_admin",
    "permission_view",
    "permission_export",
    "permission_add_edit",
    "permission_edit_club",
    "permission_manage_auctions",
    "permission_manage_bap",
)


def can_view_club_members(user, club):
    """Whether ``user`` may open ``club``'s member list. Reads the same row ``check_club_permission`` does."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    return bool(member) and any(getattr(member, field) for field in MEMBER_LIST_PERMISSIONS)


def clubs_with_any_permission(user, nec_only=True):
    """Clubs where this user holds at least one permission. One ``filter()`` call on purpose, so a single
    ClubMember row must satisfy all conditions.
    """
    if not user.is_authenticated:
        return Club.objects.none()
    base = Club.objects.filter(is_nec_club=True) if nec_only else Club.objects.all()
    if user.is_superuser:
        return base.order_by("name")
    any_permission = Q()
    for field in CLUB_PERMISSION_FIELDS:
        any_permission |= Q(**{f"members__{field}": True})
    return base.filter(any_permission, members__user=user, members__is_deleted=False).distinct().order_by("name")


def clubs_user_admins(user):
    """Clubs where this user holds ``permission_admin``, on one live ClubMember row. Superusers get no
    special rows here; callers that let them in check ``is_superuser`` themselves.
    """
    if not user.is_authenticated:
        return Club.objects.none()
    return (
        Club.objects.filter(members__user=user, members__permission_admin=True, members__is_deleted=False)
        .distinct()
        .order_by("name")
    )


def user_can_add_edit_people(user, auction):
    """Whether this user may manage participants in a club-managed auction (non-raising). Shared with the
    palette's ``check_in``; callers also allowing auction admins check ``permission_check`` first.
    """
    if not auction or not auction.is_club_managed:
        return False
    return check_club_permission(user, auction.club, "permission_add_edit")


_UNSET = object()


def _default_pickup_location_for_auction(auction):
    return PickupLocation.objects.filter(auction=auction).order_by("-is_default", "pk").first()


def _upsert_clubmember_shadow_tos(
    auction,
    member,
    *,
    pickup_location=None,
    is_club_member=_UNSET,
    bidding_allowed=_UNSET,
    selling_allowed=_UNSET,
    checked_in_at=_UNSET,
):
    if not member.bidder_number:
        member.generate_bidder_number(save=True)
    # Somebody's own pick stays put unless a location is given: only a new row lands on the first location,
    # and in an auction with several that one waits for the person to pick (AuctionTOS.needs_pickup_location).
    chosen = pickup_location
    pickup_location = pickup_location or _default_pickup_location_for_auction(auction)
    if not pickup_location:
        return None
    tos = AuctionTOS.objects.filter(auction=auction, clubmember=member).order_by("-createdon").first()
    if not tos:
        tos = AuctionTOS(
            user=member.user,
            auction=auction,
            pickup_location=pickup_location,
            clubmember=member,
            bidder_number=member.bidder_number,
            manually_added=True,
            pickup_location_confirmed=chosen is not None or not auction.multi_location,
        )
    elif chosen is not None:
        tos.pickup_location = chosen
        tos.pickup_location_confirmed = True
    if checked_in_at is not _UNSET and checked_in_at:
        # Checked in at the door: they are where they are.
        tos.pickup_location_confirmed = True
    tos.user = member.user
    tos.clubmember = member
    # One person, one number: a shared number made winner lookups pick either.
    if member.bidder_number:
        clear_bidder_number_in(auction, member.bidder_number, keep_tos=tos)
        tos.bidder_number = member.bidder_number
    for field in SHARED_MEMBER_FIELDS:
        setattr(tos, field, getattr(member, field, None) or "")
    if is_club_member is not _UNSET:
        tos.is_club_member = is_club_member
    if bidding_allowed is not _UNSET:
        tos.bidding_allowed = bidding_allowed
    if selling_allowed is not _UNSET:
        tos.selling_allowed = selling_allowed
    if checked_in_at is not _UNSET:
        tos.checked_in = checked_in_at
    tos.save()
    return tos


_SCRIPT_JSON_ESCAPES = {ord("<"): "\\u003C", ord(">"): "\\u003E", ord("&"): "\\u0026"}


def _lot_invoices(lot):
    """The lot's winner's and seller's invoices. Take them before a change moves the lot off them: only
    setting a winner recalculates, so whoever loses the lot would keep a stale total.
    """
    return [invoice for invoice in (lot.winner_invoice, lot.sellers_invoice) if invoice]


def _recalculate_invoices(invoices):
    for invoice in {invoice.pk: invoice for invoice in invoices}.values():
        invoice.recalculate()


def browser_timezone(request):
    """The zone forms read and write dates in: :func:`~auctions.context_processors.resolve_timezone`, else
    the site's. Forms activate it, and an unknown name raised ZoneInfoNotFoundError on every form that read it.
    """
    from auctions.context_processors import resolve_timezone

    return resolve_timezone(request, settings.TIME_ZONE)


def safe_next_url(request, default):
    """``?next=`` if it points at this site, else ``default``: never a way to send someone elsewhere."""
    next_url = request.GET.get("next")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        return next_url
    return default


def script_json(value):
    """``json.dumps`` safe inside an inline ``<script>``: escapes the characters Django's
    ``|json_script`` does, so ``</script>`` can't close the tag.
    """
    return json.dumps(value).translate(_SCRIPT_JSON_ESCAPES)


def close_modal_response(
    action=None,
    *,
    event_name=None,
    redirect_url=None,
    table_selector=None,
    extra_triggers=None,
    toast=None,
    toast_type="success",
):
    """Close the active HtmxModal after a successful POST, with an inline ``window.closeModal`` script.

    ``extra_triggers`` fires more HTMX events via ``HX-Trigger``; ``toast`` shows a message as it closes.
    """
    detail = {"action": action} if action else {}
    if event_name is not None:
        detail["eventName"] = event_name
    if redirect_url is not None:
        detail["redirectUrl"] = redirect_url
    if table_selector is not None:
        detail["tableSelector"] = table_selector
    body = ""
    if toast:
        # Text: the toast plugin (base.html) escapes it. script_json keeps it inside the script tag.
        toast_options = script_json({"title": toast, "type": toast_type, "delay": 8000})
        body += f"<script>window.jQuery && window.jQuery.toast({toast_options});</script>"
    body += f"<script>window.closeModal({script_json(detail)});</script>"
    headers = {}
    if extra_triggers:
        # A header, not markup: plain json.dumps.
        headers["HX-Trigger"] = json.dumps(extra_triggers)
    return HttpResponse(body, headers=headers)


class IsAuthenticatedOrAPIKey(BasePermission):
    """Allow requests authenticated either as a user or with a club API key."""

    def has_permission(self, request, view):
        return request.user.is_authenticated or hasattr(request, "api_key")


def _invoice_membership_lookup_email(invoice):
    """Return a usable lookup email for the buyer on this invoice, or empty string."""
    if not invoice:
        return ""
    tos = invoice.auctiontos_user
    candidates = []
    if tos:
        candidates.append(tos.email)
        if tos.user:
            candidates.append(tos.user.email)
    if invoice.buyer:
        candidates.append(invoice.buyer.email)
    for email in candidates:
        if email and email.strip():
            return email.strip()
    return ""


def _find_club_member(club, user, email):
    """Match an existing (non-deleted) ClubMember by user link first, then by email."""
    if not club:
        return None
    member = None
    if user:
        member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if not member and email:
        member = ClubMember.objects.filter(club=club, email__iexact=email, is_deleted=False).first()
    return member


def _invoice_membership_candidate(invoice):
    if not invoice or not invoice.auction or not invoice.auction.club or not invoice.auctiontos_user:
        return None
    if not invoice.auction.manage_users_through_club:
        return None
    user = invoice.auctiontos_user.user
    email = _invoice_membership_lookup_email(invoice)
    if not user and not email:
        # Else the ClubMember linked on the TOS.
        return getattr(invoice.auctiontos_user, "clubmember", None)
    return _find_club_member(invoice.auction.club, user, email)


def _compute_member_renewal_expiration(club, member, today):
    """The new expiration when renewing: one year from a future expiration, else from today. January-1st
    clubs always land on January 1.
    """
    import datetime as _dt

    current_exp = member.membership_expiration_date
    if club.membership_system == "rolling":
        if current_exp and current_exp > today:
            base = current_exp
        else:
            base = today
        try:
            return base.replace(year=base.year + 1)
        except ValueError:
            # Feb 29 → Feb 28 in a non-leap-year target
            return base.replace(month=2, day=28, year=base.year + 1)
    else:  # january_first
        if current_exp and current_exp > today:
            base = current_exp
        else:
            base = today
        return _dt.date(base.year + 1, 1, 1)


def _should_mark_invoice_renewal_needed(invoice):
    if not invoice or not invoice.auction or not invoice.auction.club:
        return False
    auction = invoice.auction
    club = auction.club
    if not auction.manage_users_through_club:
        return False
    if not auction.add_membership_fee_to_invoices_for_expired_members:
        return False
    if not club.charges_dues:
        return False
    # No email or user: don't auto-add the fee, unless the TOS already links a ClubMember.
    if not _invoice_membership_lookup_email(invoice) and not (invoice.auctiontos_user and invoice.auctiontos_user.user):
        if not (invoice.auctiontos_user and invoice.auctiontos_user.clubmember_id):
            return False
    member = _invoice_membership_candidate(invoice)
    if not member:
        return True
    if member.membership_carried_by_id:
        return False
    # PayPal subscriptions auto-renew.
    if member.paypal_subscription_id:
        return False
    expiration_date = member.membership_expiration_date
    if not expiration_date:
        return True
    return expiration_date <= timezone.localdate() + timedelta(days=30)


def _sync_tos_alternate_split(tos, invoice=None):
    """None-guarded ``AuctionTOS.update_alternate_split_from_membership``."""
    if tos:
        tos.update_alternate_split_from_membership(invoice)


def _get_or_create_membership_invoice(club, member):
    """Find or create an unpaid renewal invoice for this member's club."""
    # Match on club_member first: that is what the invoice below is created with, so it is the only
    # lookup guaranteed to find an existing renewal invoice. Without it, members with an email but
    # no account never match and a new UNPAID invoice is created on every page view.
    invoice = Invoice.objects.filter(
        club=club,
        auction=None,
        club_member=member,
        # An event sign-up's invoice is a club invoice too, but it isn't dues.
        renewal_needed=True,
        renewal_processed=False,
        status="UNPAID",
    ).first()
    if invoice is None and member.email:
        invoice = Invoice.objects.filter(
            club=club,
            auction=None,
            auctiontos_user__email__iexact=member.email,
            renewal_needed=True,
            renewal_processed=False,
            status="UNPAID",
        ).first()
    if invoice is None and member.user:
        invoice = Invoice.objects.filter(
            club=club,
            auction=None,
            buyer=member.user,
            renewal_needed=True,
            renewal_processed=False,
            status="UNPAID",
        ).first()
    if invoice is None:
        invoice = Invoice.objects.create(
            club=club,
            club_member=member,
            buyer=member.user or None,
            status="UNPAID",
            renewal_needed=True,
        )
    return invoice


def _membership_renewal_state(club, member):
    """Return (is_expired, expiring_soon, should_show_payment, can_pay). Somebody who never paid isn't
    expired, but is still offered payment: it's how they join.
    """
    today = timezone.localdate()
    expiration = member.membership_expiration_date
    is_expired = member.is_expired
    expiring_soon = bool(club.charges_dues and expiration and 0 <= (expiration - today).days <= 30)
    can_pay = bool(club.charges_dues and (club.can_accept_paypal or club.can_accept_square))
    should_show_payment = (
        can_pay and not member.membership_carried_by_id and (is_expired or expiring_soon or not member.is_paid_member)
    )
    return is_expired, expiring_soon, should_show_payment, can_pay


def _ensure_invoice_renewal_state(invoice):
    if not invoice:
        return
    if not invoice.auction:
        # Club-only renewal invoices set renewal_needed at creation.
        return
    if (
        invoice.renewal_needed
        and not invoice.renewal_processed
        and invoice.status != "PAID"
        and invoice.member_membership_carried_by
    ):
        # Carried since the box was ticked, by hand or not: it renews with the carrier now, and the
        # checkbox is disabled, so nobody could take the dues off this invoice.
        invoice.renewal_needed = False
        invoice.save(update_fields=["renewal_needed"])
        invoice.recalculate()
    # Skip processed renewals and admin-set checkboxes.
    elif not invoice.renewal_processed and not invoice.renewal_manually_set:
        should_need = _should_mark_invoice_renewal_needed(invoice)
        if invoice.renewal_needed != should_need:
            invoice.renewal_needed = should_need
            invoice.save(update_fields=["renewal_needed"])
    _sync_tos_alternate_split(invoice.auctiontos_user, invoice)


def _process_invoice_membership_renewal(invoice, acting_user=None, payment_method="Invoice", external_id=None):
    """Process a membership renewal from an invoice payment. Never raises into the caller that marked it paid."""
    if not invoice or not invoice.renewal_needed:
        return
    try:
        with transaction.atomic():
            # Locked, so concurrent webhooks can't double-process.
            locked = Invoice.objects.select_for_update().filter(pk=invoice.pk).first()
            if not locked or not locked.renewal_needed or locked.renewal_processed:
                return
            club = locked.club or (locked.auction.club if locked.auction else None)
            if not club:
                return
            # For membership invoices, prefer the direct club_member reference
            user = locked.buyer or (locked.auctiontos_user.user if locked.auctiontos_user else None)
            email = _invoice_membership_lookup_email(locked)
            tos_member = getattr(locked.auctiontos_user, "clubmember", None) if locked.auctiontos_user else None
            if locked.club_member:
                member = locked.club_member
            elif tos_member:
                member = tos_member
            elif not user and not email and not locked.auctiontos_user:
                # Nothing to identify the buyer; don't create a junk member.
                logger.warning(
                    "Skipping renewal on invoice %s: no linked user and no email available",
                    locked.pk,
                )
                return
            else:
                member = _find_club_member(club, user, email)
            if not member:
                if locked.auctiontos_user:
                    name = locked.auctiontos_user.name or (
                        f"{user.first_name} {user.last_name}".strip() if user else ""
                    )
                    member_email = locked.auctiontos_user.email or (user.email if user else "") or email
                    source = "auction_invoice"
                else:
                    name = f"{user.first_name} {user.last_name}".strip() if user else ""
                    member_email = (user.email if user else "") or email
                    source = "membership_payment"
                member = ClubMember.objects.create(
                    club=club,
                    user=user,
                    name=name,
                    email=member_email,
                    source=source,
                )
            elif user and not member.user:
                # Link the email-only member to the user.
                member.user = user
                member.save(update_fields=["user"])
            # Only reachable with dues taken before the membership was carried; they renew the carrier
            # rather than vanish.
            member = member.renews_through
            today = timezone.localdate()
            had_paid = member.has_ever_paid
            old_expiration = member.membership_expiration_date
            member.membership_expiration_date = _compute_member_renewal_expiration(club, member, today)
            new_expiration = member.membership_expiration_date
            member.membership_last_paid = today
            if member.email:
                member.email_address_status = "VALID"
            member.save(
                update_fields=[
                    "membership_last_paid",
                    "membership_expiration_date",
                    "membership_expiration_reminder_30_days_due",
                    "membership_expiration_reminder_due",
                    "email_address_status",
                ]
            )
            member.welcome_after_first_payment(had_paid)
            InvoicePayment.objects.create(
                invoice=None,
                club_member=member,
                payment_target="CLUB_MEMBER",
                amount=Decimal(club.membership_annual_fee or 0),
                amount_available_to_refund=Decimal("0.00"),
                currency=locked.currency,
                payment_method=payment_method,
                memo=f"Renewal via {payment_method} ({external_id})"
                if external_id
                else f"Renewal from invoice #{locked.pk}",
            )
            # Dues aren't booked here: Invoice.sync_club_money books and reverses them on status change.
            locked.renewal_processed = True
            locked.save(update_fields=["renewal_processed"])
            # Keep the in-memory invoice in sync for the caller.
            invoice.renewal_processed = True
            member.update_last_club_activity()
    except Exception:
        logger.exception("Failed to process membership renewal for invoice %s", invoice.pk)
        return
    # Best-effort; must not roll back the renewal.
    try:
        member.maybe_assign_discord_role()
    except Exception:
        logger.exception("Failed to assign Discord role for club member %s", getattr(member, "pk", None))
    old_exp_str = old_expiration.strftime("%-m/%-d/%Y") if old_expiration else "none"
    new_exp_str = new_expiration.strftime("%-m/%-d/%Y") if new_expiration else "unknown"
    auction = invoice.auction if invoice else None
    auction_suffix = f" for {auction}" if auction else ""
    id_suffix = f" (ID: {external_id})" if external_id else ""
    action = (
        f"{member.display_name} renewed via {payment_method}{auction_suffix}; "
        f"expiration {old_exp_str} → {new_exp_str}{id_suffix}"
    )
    try:
        ClubHistory.objects.create(
            club=club,
            user=acting_user,
            action=action,
            applies_to="MEMBERSHIP",
            member=member,
        )
    except Exception:
        logger.exception("Failed to record ClubHistory for renewal of invoice %s", invoice.pk)
    try:
        maybe_send_membership_renewal_confirmation(member)
    except Exception:
        logger.exception(
            "Failed to send membership renewal confirmation for club member %s", getattr(member, "pk", None)
        )


PAYMENT_OAUTH_CLUB_SESSION_KEY = "payment_oauth_club_slug"


def _user_can_manage_club_payments(user, club):
    """Mirror the dispatch-level permission gate used by ClubMembershipSettingsView."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return (
        ClubMember.objects.filter(
            user=user,
            club=club,
            is_deleted=False,
        )
        .filter(Q(permission_admin=True) | Q(permission_edit_club=True) | Q(permission_money=True))
        .exists()
    )


def _stash_club_for_payment_oauth(request):
    """With ``?club=<slug>`` and payment permission, store the club in the session so the OAuth callback
    can link the seller. Returns the Club or None.
    """
    slug = request.GET.get("club")
    if not slug:
        request.session.pop(PAYMENT_OAUTH_CLUB_SESSION_KEY, None)
        return None
    club = Club.objects.filter(slug=slug).first()
    if not club or not _user_can_manage_club_payments(request.user, club):
        request.session.pop(PAYMENT_OAUTH_CLUB_SESSION_KEY, None)
        return None
    request.session[PAYMENT_OAUTH_CLUB_SESSION_KEY] = slug
    return club


def _pop_club_for_payment_oauth(request):
    """Retrieve and clear the pending club context from session. Returns Club or None."""
    slug = request.session.pop(PAYMENT_OAUTH_CLUB_SESSION_KEY, None)
    if not slug:
        return None
    club = Club.objects.filter(slug=slug).first()
    if not club or not _user_can_manage_club_payments(request.user, club):
        return None
    return club


def club_ids_available_for_contact_autofill(user):
    """Return club IDs whose member and auction contact data may be used for autofill."""
    if not user.is_authenticated:
        return ClubMember.objects.none().values_list("club_id", flat=True)

    return (
        ClubMember.objects.filter(user=user, is_deleted=False)
        .filter(Q(permission_admin=True) | Q(permission_add_edit=True) | Q(permission_manage_auctions=True))
        .values_list("club_id", flat=True)
    )


def auctions_available_for_contact_autofill(user, extra_created_by=None):
    """Auctions whose participant history may autofill contact details. ``extra_created_by`` adds another
    user's auctions.
    """
    if not user.is_authenticated:
        return Auction.objects.none()

    club_ids = club_ids_available_for_contact_autofill(user)
    filters = Q(created_by=user) | Q(auctiontos__is_admin=True, auctiontos__user=user) | Q(club_id__in=club_ids)
    if extra_created_by:
        filters |= Q(created_by=extra_created_by)
    return Auction.objects.filter(filters).distinct()


def _bap_leaderboard(club, field, current_member):
    """Leaderboard ``(rank, member, is_current_user)`` tuples: top 10 with points, plus the current member
    at their rank if lower.
    """
    qs = ClubMember.objects.filter(club=club, is_deleted=False, **{f"{field}__gt": 0}).order_by(f"-{field}", "pk")
    top10 = list(qs[:10])
    result = [(i + 1, m, m == current_member) for i, m in enumerate(top10)]
    points = getattr(current_member, field, 0) if current_member else 0
    if current_member and current_member not in top10 and points > 0:
        # By position, ties broken by pk as the list is, so a rank is never shown twice.
        ahead = Q(**{f"{field}__gt": points}) | Q(**{field: points, "pk__lt": current_member.pk})
        result.append((qs.filter(ahead).count() + 1, current_member, True))
    return result


#: The all-time total each award's level is reached by; culture points have no levels.
_LEVEL_POINTS = {"bap": "bap_points", "hap": "hap_points"}


def with_levels(club, award, entries):
    """Leaderboard rows with the member's level for that award added on the end: the badge the lot
    page shows beside its seller. ``entries`` have the member second. One query per call."""
    levels = ClubMember.award_levels(club, award)
    field = _LEVEL_POINTS.get(award)
    return [(*entry, ClubMember.level_for(levels, getattr(entry[1], field, 0) if field else 0)) for entry in entries]


def public_member_name(member, is_viewer=False) -> str:
    """How a leaderboard names a member: never the email ``ClubMember.__str__`` falls back to, because
    leaderboards are public."""
    return member.name or ("You" if is_viewer else "A member")


#: The award a leaderboard counts, by the ClubMember total it ranks: BapAward column for each.
PAST_YEAR_AWARD_FIELDS = {"bap": "points", "hap": "hap_points", "culture": "cap_points"}


def _bap_past_years(club, current_member=None, limit=10):
    """Earlier calendar years' standings, ``{award: [{"year", "entries"}]}`` newest first, for the last
    ``club.bap_past_years`` years. ``entries`` are ``(rank, member, is_current_user, points)``: the top
    ``limit``, plus the current member at their rank if lower. A year nobody scored in is left out.

    Counted from BapAward the way ``recalculate_member_points`` counts, so a deleted or banned lot's
    points drop out here too.
    """
    years_back = min(club.bap_past_years or 0, 20)
    if not years_back:
        return {}
    this_year = timezone.localdate().year
    first_year = this_year - years_back
    sums = (
        BapAward.objects.filter(
            club_member__club=club,
            club_member__is_deleted=False,
            date__gte=date_type(first_year, 1, 1),
            date__lt=date_type(this_year, 1, 1),
        )
        .filter(Q(lot__isnull=True) | Q(lot__is_deleted=False, lot__banned=False))
        .values("club_member_id", "date__year")
        .annotate(**{award: Sum(column) for award, column in PAST_YEAR_AWARD_FIELDS.items()})
        .order_by()
    )
    by_award = collections.defaultdict(lambda: collections.defaultdict(list))
    for row in sums:
        for award in PAST_YEAR_AWARD_FIELDS:
            if row[award] and row[award] > 0:
                by_award[award][row["date__year"]].append((row["club_member_id"], row[award]))
    if not by_award:
        return {}
    member_ids = {pk for years in by_award.values() for rows in years.values() for pk, _points in rows}
    members = ClubMember.objects.in_bulk(member_ids)
    result = {}
    for award, years in by_award.items():
        boards = []
        for year in sorted(years, reverse=True):
            ranked = sorted(years[year], key=lambda row: (-row[1], row[0]))
            entries = []
            for rank, (pk, points) in enumerate(ranked, start=1):
                is_me = bool(current_member) and pk == current_member.pk
                if rank <= limit or is_me:
                    entries.append((rank, members[pk], is_me, points))
            boards.append({"year": year, "entries": entries})
        result[award] = boards
    return result


def _last_n_month_starts(count):
    month = timezone.localdate().replace(day=1)
    months = []
    for _ in range(count):
        months.append(month)
        if month.month == 1:
            month = month.replace(year=month.year - 1, month=12)
        else:
            month = month.replace(month=month.month - 1)
    return list(reversed(months))


def _ytd_month_starts():
    """Months from Jan 1 of the current year through the current month."""
    today = timezone.localdate()
    months = []
    month = today.replace(month=1, day=1)
    current = today.replace(day=1)
    while month <= current:
        months.append(month)
        if month.month == 12:
            month = month.replace(year=month.year + 1, month=1)
        else:
            month = month.replace(month=month.month + 1)
    return months


def _club_top10_chart_data(club, rank_field, award_field, current_member, months, is_ytd=False, label=str):
    """Cumulative points chart for the top 10 (green = you, red = first, blue = others), or None.

    ``label`` names a member in the legend: a public page passes one that never shows an email.
    """
    top10 = list(
        ClubMember.objects.filter(club=club, is_deleted=False, **{f"{rank_field}__gt": 0}).order_by(f"-{rank_field}")[
            :10
        ]
    )
    if not top10:
        return None

    start_month = months[0]
    member_ids = [m.pk for m in top10]

    # Skip awards on deleted or banned lots, as the leaderboard does.
    awards = (
        BapAward.objects.filter(club_member_id__in=member_ids).exclude(lot__is_deleted=True).exclude(lot__banned=True)
    )

    monthly_awards = (
        awards.filter(date__gte=start_month)
        .annotate(month=TruncMonth("date"))
        .values("club_member_id", "month")
        .annotate(total=Sum(award_field))
        .order_by("club_member_id", "month")
    )
    member_monthly = collections.defaultdict(dict)
    for item in monthly_awards:
        month_key = (item["month"] if isinstance(item["month"], date_type) else item["month"].date()).replace(day=1)
        member_monthly[item["club_member_id"]][month_key] = item["total"] or 0

    if is_ytd:
        initial_totals = {}
    else:
        initial_qs = awards.filter(date__lt=start_month).values("club_member_id").annotate(total=Sum(award_field))
        initial_totals = {item["club_member_id"]: item["total"] or 0 for item in initial_qs}

    first_place = top10[0]
    datasets = []
    for m in top10:
        is_current = m == current_member
        is_first = m == first_place
        if is_current:
            color, width = "#198754", 2.5
        elif is_first:
            color, width = "#dc3545", 1.5
        else:
            color, width = "#0d6efd", 1.0

        running = initial_totals.get(m.pk, 0)
        data = []
        for month in months:
            running += member_monthly[m.pk].get(month, 0)
            data.append(running)

        datasets.append(
            {
                "label": label(m),
                "borderColor": color,
                "backgroundColor": "transparent",
                "fill": False,
                "data": data,
                "borderWidth": width,
                "pointRadius": 0,
            }
        )

    return {"labels": [m.strftime("%b %Y") for m in months], "datasets": datasets}


def _club_points_chart_data(club, member):
    if not member:
        return None

    months = _last_n_month_starts(60)
    start_month = months[0]
    # Skip awards on deleted or banned lots, as the top-10 chart and the leaderboard do.
    awards = BapAward.objects.filter(club_member=member).exclude(lot__is_deleted=True).exclude(lot__banned=True)
    monthly_awards = (
        awards.filter(date__gte=start_month)
        .annotate(month=TruncMonth("date"))
        .values("month")
        .annotate(
            bap_total=Sum("points"),
            hap_total=Sum("hap_points"),
            culture_total=Sum("cap_points"),
        )
        .order_by("month")
    )
    monthly_totals = {
        (item["month"] if isinstance(item["month"], date_type) else item["month"].date()).replace(day=1): {
            "bap": item["bap_total"] or 0,
            "hap": item["hap_total"] or 0,
            "culture": item["culture_total"] or 0,
        }
        for item in monthly_awards
    }
    initial_totals = awards.filter(date__lt=start_month).aggregate(
        bap_total=Sum("points"),
        hap_total=Sum("hap_points"),
        culture_total=Sum("cap_points"),
    )

    running_bap = initial_totals["bap_total"] or 0
    running_hap = initial_totals["hap_total"] or 0
    running_culture = initial_totals["culture_total"] or 0
    bap_data = []
    hap_data = []
    culture_data = []

    for month in months:
        totals = monthly_totals.get(month, {})
        running_bap += totals.get("bap", 0)
        running_hap += totals.get("hap", 0)
        running_culture += totals.get("culture", 0)
        bap_data.append(running_bap)
        hap_data.append(running_hap)
        culture_data.append(running_culture)

    datasets = [
        {
            "label": "BAP",
            "borderColor": "#198754",
            "backgroundColor": "rgba(25, 135, 84, 0.15)",
            "fill": False,
            "data": bap_data,
        }
    ]
    if club.separate_hap:
        datasets.append(
            {
                "label": "HAP",
                "borderColor": "#0d6efd",
                "backgroundColor": "rgba(13, 110, 253, 0.15)",
                "fill": False,
                "data": hap_data,
            }
        )
    if club.separate_cap:
        datasets.append(
            {
                "label": "Culture",
                "borderColor": "#fd7e14",
                "backgroundColor": "rgba(253, 126, 20, 0.15)",
                "fill": False,
                "data": culture_data,
            }
        )

    return {"labels": [month.strftime("%b %Y") for month in months], "datasets": datasets}


CLUB_DETAIL_AUCTION_LIMIT = 10
CLUB_DETAIL_EVENT_LIMIT = 20
CLUB_DETAIL_PAST_EVENT_LIMIT = 5


class ClubViewMixin:
    """For club permissions, similar to AuctionViewMixin"""

    allow_non_admins = False
    club = None
    active_tab = None

    def get_club(self, slug):
        if not self.club and slug:
            self.club = club_from_url(slug)
            if not self.club:
                raise Http404

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        self.record_last_club_used(request)
        return super().dispatch(request, *args, **kwargs)

    def record_last_club_used(self, request):
        """Record the club a member last viewed, for palette club shortcuts. Writes only on change."""
        user = request.user
        if not user.is_authenticated or not self.club:
            return
        if not ClubMember.objects.filter(club=self.club, user=user, is_deleted=False).exists():
            return
        UserData.objects.filter(user=user).exclude(last_club_used=self.club).update(last_club_used=self.club)

    def user_has_club_permission(self, permission_name):
        """Check if the current user has a specific permission for self.club"""
        return check_club_permission(self.request.user, self.club, permission_name)

    @property
    def can_edit_settings(self):
        return self.user_has_club_permission("permission_edit_club")

    @property
    def email_routing_enabled(self):
        return settings.SES_ROUTE_EMAILS_ENABLED

    @property
    def can_manage_bap(self):
        return self.user_has_club_permission("permission_manage_bap")

    @property
    def can_manage_donations(self):
        return self.user_has_club_permission("permission_manage_donations")

    @property
    def can_manage_money(self):
        return self.user_has_club_permission("permission_money") or self.user_has_club_permission(
            "permission_edit_club"
        )

    @property
    def can_access_admin(self):
        return self.user_has_club_permission("permission_admin") or self.user_has_club_permission("permission_view")

    @property
    def can_manage_auctions(self):
        """Runs the club's public-facing calendar: events and website snippets."""
        return self.user_has_club_permission("permission_admin") or self.user_has_club_permission(
            "permission_manage_auctions"
        )

    @property
    def can_send_announcements(self):
        """Writes announcements (its own permission)."""
        return self.user_has_club_permission("permission_send_announcements")

    @property
    def can_add_edit(self):
        return self.user_has_club_permission("permission_add_edit")

    @property
    def club_sidebar_club(self):
        """The club whose nav sidebar should render on this page (or None)."""
        return self.club

    @property
    def club_sidebar_can_view(self):
        """Whether the user may see the club sidebar. The union of every sidebar page's permission, since the
        sidebar is the only way to those pages.
        """
        if not self.club:
            return False
        return bool(
            self.can_access_admin
            or can_view_club_members(self.request.user, self.club)
            or self.can_edit_settings
            or self.can_manage_bap
            or self.can_manage_money
            or self.can_manage_donations
            or self.can_manage_auctions
            or self.can_send_announcements
        )


class AdminOnlyViewMixin:
    """Superusers only. Not auction admins, despite the name."""

    permission_denied_message = "Only admins can view this page"
    redirect_url = "/"

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_superuser):
            messages.error(request, self.permission_denied_message)
            return redirect(self.redirect_url)
        return super().dispatch(request, *args, **kwargs)


class AuctionAdminAnywhereViewMixin:
    """Anyone who runs an auction (``UserData.runs_an_auction``), plus superusers. For adding species at a
    check-in table; what they add is private until approved.
    """

    permission_denied_message = "Only auction admins can view this page"
    redirect_url = "/"

    def dispatch(self, request, *args, **kwargs):
        if not (request.user.is_authenticated and request.user.userdata.runs_an_auction):
            messages.error(request, self.permission_denied_message)
            return redirect(self.redirect_url)
        return super().dispatch(request, *args, **kwargs)


def _cookie_location(request):
    """The browser's location cookies as floats, ``(0, 0)`` when missing or unreadable."""
    latitude, longitude = cookie_coordinates(request)
    return (latitude, longitude) if latitude is not None else (0, 0)


def visitor_location(request):
    """Where to measure "near" from, as ``(latitude, longitude)``, ``(0, 0)`` when nothing says.

    A location the browser gave (cookie), then the account's; then, never for a crawler, where
    Cloudflare places their address (``client_ip.visitor_coordinates``). That guess is only ever used
    for this one answer and never saved: on an account it would be copied onto their lots and read as
    a location they confirmed. A signed-in user measured from it is still asked for theirs.
    """
    latitude, longitude = _cookie_location(request)
    if latitude or longitude:
        return latitude, longitude
    if request.user.is_authenticated:
        userdata = request.user.userdata
        if userdata.latitude or userdata.longitude:
            return userdata.latitude, userdata.longitude
    if is_crawler(request):
        return 0, 0
    ip_latitude, ip_longitude = visitor_coordinates(request)
    if ip_latitude is None:
        return 0, 0
    # Each answer now depends on the caller's address: no shared cache may keep one.
    request.located_from_ip = True
    return ip_latitude, ip_longitude


class LocationMixin:
    """Location-aware views: ``get_coordinates()`` returns (latitude, longitude) from ``visitor_location``.
    Call it before get_context_data; set ``no_location_message``.
    """

    # Shown to users without a location they gave.
    no_location_message = "Click here to set your location"

    # Set automatically by get_coordinates().
    _location_message = None

    def get_coordinates(self):
        if _cookie_location(self.request) == (0, 0):
            self._location_message = self.no_location_message
        latitude, longitude = visitor_location(self.request)
        return latitude, longitude

    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        if getattr(request, "located_from_ip", False):
            patch_cache_control(response, private=True)
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["location_message"] = self._location_message
        return context


def renew_club_member(member, *, acting_user=None, actor="", money_description="", book_money=True, external_id=""):
    """Extend a membership by one period, record it, and return the member.

    Shared by the Renew button and the API-key renew endpoint: same expiration maths, club history,
    ledger entry and confirmation email. ``actor`` names a non-user actor, such as an API key. Callers
    refuse a carried membership first: it renews only through its carrier. ``book_money=False`` when the
    dues are already in the ledger (an off-site Square payment the treasurer report has); ``external_id``
    stamps the dues row with the Square payment it came from, so the webhook and refunds find it.
    """
    if member.membership_carried_by_id:
        msg = f"{member}'s membership is carried with {member.membership_carried_by}'s"
        raise ValueError(msg)
    today = timezone.localdate()
    had_paid = member.has_ever_paid
    member.membership_expiration_date = _compute_member_renewal_expiration(member.club, member, today)
    member.membership_last_paid = today
    member.save(
        update_fields=[
            "membership_last_paid",
            "membership_expiration_date",
            "membership_expiration_reminder_30_days_due",
            "membership_expiration_reminder_due",
        ]
    )
    member.welcome_after_first_payment(had_paid)
    member.update_last_club_activity()
    new_exp_str = (
        member.membership_expiration_date.strftime("%-m/%-d/%Y") if member.membership_expiration_date else "unknown"
    )
    via = f" via {actor}" if actor else ""
    ClubHistory.objects.create(
        club=member.club,
        user=acting_user,
        action=f"Renewed membership for {member}{via}; new expiration {new_exp_str}",
        applies_to="MEMBERSHIP",
        member=member,
    )
    if book_money and member.club.charges_dues:
        ClubMoney.objects.create(
            club=member.club,
            created_by=acting_user,
            date=today,
            amount=member.club.membership_annual_fee,
            description=money_description or f"Membership renewal for {member}{via}",
            category=ClubMoney.CATEGORY_MEMBERSHIP,
            external_id=external_id,
        )

    def _confirm():
        try:
            maybe_send_membership_renewal_confirmation(member)
        except Exception:
            logger.exception("Failed to send membership renewal confirmation for club member %s", member.pk)

    # A caller's transaction may still roll back; then nobody should hear they were renewed.
    transaction.on_commit(_confirm)
    return member
