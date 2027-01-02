"""A club's public page, the two links that identify a member on it, and the answer link in a club email.

``ClubDetailView`` is what a club hands out as its address here. The by-UUID and by-number views
below it are what a membership card's barcode resolves to.
"""

import logging
import re
import uuid
from urllib.parse import quote_plus

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import (
    Q,
)
from django.db.models.base import Model as Model
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.safestring import mark_safe
from django.views import View
from django.views.generic import TemplateView

from auctions import announcements, club_events
from auctions.crawlers import is_crawler
from auctions.filters import (
    ClubMemberFilter,
)
from auctions.forms import (
    ClubMemberSelfServiceForm,
)
from auctions.models import (
    Auction,
    BapAward,
    Club,
    ClubHistory,
    ClubMember,
    Invoice,
)
from auctions.services import (
    LEAVE_CLUB_REFUSALS,
    club_managed_auctions_for,
    leave_club,
    needs_email_reverification,
)
from auctions.tables import (
    ClubMemberHTMxTable,
)

from .base import (
    CLUB_DETAIL_EVENT_LIMIT,
    CLUB_DETAIL_PAST_EVENT_LIMIT,
    ClubViewMixin,
    HTMxTableView,
    _bap_leaderboard,
    _bap_past_years,
    _club_points_chart_data,
    _club_top10_chart_data,
    _get_or_create_membership_invoice,
    _last_n_month_starts,
    _membership_renewal_state,
    _process_invoice_membership_renewal,
    _ytd_month_starts,
    can_view_club_members,
    club_from_url,
    public_member_name,
    safe_next_url,
    with_levels,
)

logger = logging.getLogger(__name__)


def _is_uuid(value):
    """Whether ``value`` parses as a UUID: filtering a UUIDField on anything else raises."""
    try:
        uuid.UUID(str(value))
    except ValueError:
        return False
    return True


# Club management views

#: The leaderboards the club page's award tabs list, each (rank, member, is_current_user) rows.
_BOARD_KEYS = (
    "bap_leaderboard",
    "bap_leaderboard_ytd",
    "hap_leaderboard",
    "hap_leaderboard_ytd",
    "culture_leaderboard",
    "culture_leaderboard_ytd",
)


class ClubDetailView(ClubViewMixin, TemplateView):
    """User self-service page for a club"""

    active_tab = "home"
    template_name = "auctions/club_detail.html"
    allow_non_admins = True

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        moved = self._website_instead(request, kwargs)
        if moved:
            return redirect(moved)
        return super().dispatch(request, *args, **kwargs)

    def _website_instead(self, request, kwargs):
        """A club with its own website, once its home page is published, shows that instead of this page,
        to everyone (Ira, 2026-12-24): a member's card, renewal, points and Leave club are on their
        Membership page, and the club's tools are under Club tools in the website's menu
        (``club_sites.club_tools``), which reaches this page's Events tab through ``?tab=``. A link to a
        tab goes on working, and the app keeps this page."""
        if (
            not self.club.site_enabled
            or getattr(request, "club_site", None)
            or getattr(request, "is_mobile_app", False)
        ):
            return ""
        if request.method != "GET" or kwargs.get("tab") or request.GET:
            return ""
        # Someone sent back here after a change (a saved form, a new event) reads what happened here: the
        # club's website is another host, which wouldn't show it. len() doesn't use the messages up.
        if len(messages.get_messages(request)):
            return ""
        address = club_website(self.club)
        if address and self.club_sidebar_can_view:
            # Those who run the club need to be signed in there for their tools: a custom domain that
            # can't take a sign-in now (``signs_in_here``) gives way to the club's subdomain, which can.
            from urllib.parse import urlsplit

            from auctions import club_sites

            if not club_sites.signs_in_here(urlsplit(address).hostname or ""):
                site = club_sites.live_site(self.club)
                address = (club_sites.link_base(site) + "/") if site is not None else address
        return address

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["club"] = self.club
        from auctions import club_discord

        context["discord_href"] = (
            club_discord.go_url(self.club, absolute=True)
            if club_discord.site_link(self.club) != club_discord.invite_url(self.club)
            else ""
        )
        member = None
        if self.request.user.is_authenticated:
            member = ClubMember.objects.filter(club=self.club, user=self.request.user, is_deleted=False).first()
        requested_member_uuid = self.request.GET.get("user", "")
        if requested_member_uuid and _is_uuid(requested_member_uuid):
            member = ClubMember.objects.filter(club=self.club, uuid=requested_member_uuid, is_deleted=False).first()
        context["member"] = member
        # Only the owner -- not a holder of the UUID renewal link -- sees the Google Wallet save
        # button: adding to a wallet should never be done on somebody's behalf.
        context["is_membership_owner"] = bool(
            member and self.request.user.is_authenticated and member.user_id == self.request.user.id
        )
        from auctions.apple_wallet import is_configured as _apple_configured

        context["apple_wallet_enabled"] = _apple_configured()
        if member:
            context["update_form"] = ClubMemberSelfServiceForm(instance=member)
        club = self.club
        requested_tab = (self.kwargs.get("tab") or self.request.GET.get("tab") or "auctions").lower()
        available_tabs = {"auctions"}
        if club.enable_breeder_award_program:
            context["show_bap_tabs"] = True
            context["bap_leaderboard"] = _bap_leaderboard(club, "bap_points", member)
            context["bap_leaderboard_ytd"] = _bap_leaderboard(club, "bap_points_ytd", member)
            available_tabs.add("bap")
            context["hap_leaderboard"] = _bap_leaderboard(club, "hap_points", member) if club.separate_hap else []
            context["hap_leaderboard_ytd"] = (
                _bap_leaderboard(club, "hap_points_ytd", member) if club.separate_hap else []
            )
            if club.separate_hap:
                available_tabs.add("hap")
            context["culture_leaderboard"] = (
                _bap_leaderboard(club, "culture_points", member) if club.separate_cap else []
            )
            context["culture_leaderboard_ytd"] = (
                _bap_leaderboard(club, "culture_points_ytd", member) if club.separate_cap else []
            )
            if club.separate_cap:
                available_tabs.add("culture")
            context["bap_past_years"] = _bap_past_years(club, member)
            for key in _BOARD_KEYS:
                if context.get(key):
                    context[key] = with_levels(club, key.split("_")[0], context[key])
            for award, boards in context["bap_past_years"].items():
                for board in boards:
                    board["entries"] = with_levels(club, award, board["entries"])
            context["can_manage_bap"] = self.user_has_club_permission("permission_manage_bap")
            context["my_bap_awards"] = None
            context["my_points_chart_data"] = None
            if member:
                context["my_bap_awards"] = BapAward.objects.filter(club_member=member).order_by("-date", "-pk")[:25]
                context["my_points_chart_data"] = _club_points_chart_data(club, member)
                available_tabs.add("my-points")
            alltime_months = _last_n_month_starts(60)
            ytd_months = _ytd_month_starts()

            def public_label(m, viewer=member):
                return public_member_name(m, viewer is not None and m.pk == viewer.pk)

            context["bap_top10_chart"] = _club_top10_chart_data(
                club, "bap_points", "points", member, alltime_months, label=public_label
            )
            context["bap_top10_chart_ytd"] = _club_top10_chart_data(
                club, "bap_points_ytd", "points", member, ytd_months, is_ytd=True, label=public_label
            )
            if club.separate_hap:
                context["hap_top10_chart"] = _club_top10_chart_data(
                    club, "hap_points", "hap_points", member, alltime_months, label=public_label
                )
                context["hap_top10_chart_ytd"] = _club_top10_chart_data(
                    club, "hap_points_ytd", "hap_points", member, ytd_months, is_ytd=True, label=public_label
                )
            if club.separate_cap:
                context["cap_top10_chart"] = _club_top10_chart_data(
                    club, "culture_points", "cap_points", member, alltime_months, label=public_label
                )
                context["cap_top10_chart_ytd"] = _club_top10_chart_data(
                    club, "culture_points_ytd", "cap_points", member, ytd_months, is_ytd=True, label=public_label
                )
        else:
            context["show_bap_tabs"] = False
            # Legacy flat leaderboard for clubs without BAP enabled
            has_points = (
                ClubMember.objects.filter(club=club, is_deleted=False)
                .filter(Q(bap_points__gt=0) | Q(hap_points__gt=0))
                .exists()
            )
            context["has_points"] = has_points
            if has_points:
                context["bap_leaderboard"] = ClubMember.objects.filter(
                    club=club, is_deleted=False, bap_points__gt=0
                ).order_by("-bap_points")[:10]
                context["hap_leaderboard"] = ClubMember.objects.filter(
                    club=club, is_deleted=False, hap_points__gt=0
                ).order_by("-hap_points")[:10]
        context["active_club_tab"] = requested_tab if requested_tab in available_tabs else "auctions"
        # Four or more tabs run off the side of a phone, so everything past BAP moves into a More
        # menu. Three still fit, and a More menu holding one item is worse than the tab.
        context["club_tabs_overflow"] = len(available_tabs) > 3
        context["can_access_admin"] = self.user_has_club_permission(
            "permission_admin"
        ) or self.user_has_club_permission("permission_view")
        context["can_edit_settings"] = self.user_has_club_permission("permission_edit_club")
        can_manage_auctions = self.user_has_club_permission("permission_admin") or self.user_has_club_permission(
            "permission_manage_auctions"
        )
        context["can_manage_auctions"] = can_manage_auctions
        context["now"] = timezone.now()
        context["current_auction_id"] = self.club.current_auction_id
        membership_expiration_date = member.membership_expiration_date if member else None
        context["membership_expiration_date"] = membership_expiration_date
        membership_invoice = None
        show_membership_payment_button = False
        is_expired = False
        expiring_soon = False
        is_paid_member = False
        if member:
            _process_pending_membership_renewal_for_member(self.club, member)
            member.refresh_from_db()
            is_expired, expiring_soon, should_show_payment, _ = _membership_renewal_state(self.club, member)
            is_paid_member = member.is_paid_member
            if should_show_payment:
                membership_invoice = _get_or_create_membership_invoice(self.club, member)
                show_membership_payment_button = True
        context["membership_invoice"] = membership_invoice
        context["show_membership_payment_button"] = show_membership_payment_button
        context["membership_is_expired"] = is_expired
        context["membership_expiring_soon"] = expiring_soon
        context["membership_is_paid_member"] = is_paid_member
        show_club_map = self.club.latitude is not None and self.club.longitude is not None
        context["show_club_map"] = show_club_map
        if show_club_map:
            context["google_maps_api_key"] = settings.LOCATION_FIELD["provider.google.api_key"]
            directions_query = self.club.location or f"{self.club.latitude},{self.club.longitude}"
            context["club_map_directions_url"] = "https://www.google.com/maps/search/?api=1&query=" + quote_plus(
                directions_query
            )
        # The club page shows a calendar: auctions are mirrored into ClubEvents alongside meetings,
        # swaps and anything from the club's Google Calendar.
        upcoming, past = club_events.upcoming_events(
            self.club, limit=CLUB_DETAIL_EVENT_LIMIT, include_past=True, past_limit=CLUB_DETAIL_PAST_EVENT_LIMIT
        )
        context["upcoming_events"] = upcoming
        context["past_events"] = past
        # Only "show on website" announcements are eligible; see announcements.latest_for_website.
        latest = announcements.latest_for_website(self.club, 1)
        context["latest_announcement"] = latest[0] if latest else None
        # The club's own page counts as "on your website". Admins aren't counted: somebody
        # reloading the page they posted from would otherwise be most of the number.
        if latest and not self.club_sidebar_can_view:
            announcements.record_website_views(latest)
        context["has_any_events"] = bool(upcoming or past)
        # Both of these subscribe, so the calendar keeps updating. There's deliberately no plain
        # link to the .ics: that only downloads a one-time import.
        absolute_ical_url = self.request.build_absolute_uri(
            reverse("club_events_ical", kwargs={"slug": self.club.url_key})
        )
        context["club_ical_subscribe_url"] = re.sub(r"^https?://", "webcal://", absolute_ical_url)
        context["club_ical_google_url"] = "https://calendar.google.com/calendar/r?cid=" + quote_plus(absolute_ical_url)
        if can_manage_auctions:
            # Admins still get the unpromoted auctions, which never become calendar events.
            context["unpromoted_auctions"] = Auction.objects.filter(
                club=self.club, is_deleted=False, promote_this_auction=False
            ).order_by("-date_start")[:CLUB_DETAIL_EVENT_LIMIT]
        # Email button: visible to authenticated users when someone can be reached at this club.
        from auctions.email_routing import email_routing_enabled

        if email_routing_enabled():
            # SES routing active: only show the button when a real recipient is configured.
            contact_recipient = self.club.contact_email_recipient
            has_club_contact = bool(contact_recipient)
            context["club_contact_email"] = self.club.contact_sender_email if has_club_contact else None
        else:
            # No SES: rely on the plain contact_email address field.
            shown = self.club.contact_email_for(self.request.user)
            has_club_contact = bool(shown)
            context["club_contact_email"] = shown
        context["has_club_contact"] = has_club_contact
        return context

    def post(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path())
        action = request.POST.get("action", "join")
        if action == "make_current":
            can_manage_auctions = self.user_has_club_permission("permission_admin") or self.user_has_club_permission(
                "permission_manage_auctions"
            )
            if can_manage_auctions:
                auction_pk = str(request.POST.get("auction") or "")
                auction = (
                    Auction.objects.filter(pk=auction_pk, club=self.club, is_deleted=False).first()
                    if auction_pk.isdigit()
                    else None
                )
                if auction:
                    self.club.current_auction = auction
                    self.club.save(update_fields=["current_auction"])
                    messages.success(request, f"{auction} is now the current auction.")
            # The auction's own page posts here too, and asks to go back to it.
            # ?tab= keeps those who run the club on this page, rather than sent on to the club's website.
            return redirect(
                safe_next_url(request, reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")
            )
        if action == "update":
            member = ClubMember.objects.filter(club=self.club, user=request.user, is_deleted=False).first()
            if member:
                form = ClubMemberSelfServiceForm(request.POST, instance=member)
                if form.is_valid():
                    form.save()
                    messages.success(request, "Your info has been updated.")
                else:
                    # The form isn't redrawn after the redirect, so say what was wrong or the edit just vanishes.
                    field, errors = next(iter(form.errors.items()))
                    label = form.fields[field].label if field in form.fields else ""
                    messages.error(request, f"Not saved: {label + ': ' if label else ''}{errors[0]}")
            # ?tab= keeps a member here to see that, rather than sent on to the club's website.
            return redirect(reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")
        # join logic
        if not self.club.allow_joining:
            messages.error(request, "This club is not accepting new members right now.")
            return redirect(reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")
        existing = ClubMember.objects.filter(club=self.club, user=request.user, is_deleted=False).first()
        if existing:
            messages.info(request, "You are already a member of this club.")
        elif (
            needs_email_reverification(request.user)
            and club_managed_auctions_for(self.club)
            .filter(Q(date_end__isnull=True) | Q(date_end__gte=timezone.now()))
            .exists()
        ):
            # A new member gets a row in every club-managed auction, so this is joining the live ones too.
            club_url = reverse("club_detail", kwargs={"slug": self.club.slug})
            return redirect(f"{reverse('reverify_email')}?next={quote_plus(club_url)}")
        else:
            member = ClubMember.objects.create(
                club=self.club,
                user=request.user,
                name=f"{request.user.first_name} {request.user.last_name}".strip(),
                email=request.user.email,
                source="joined",
                # The member made this row about themselves, so until an admin edits it, it goes
                # with their account.
                admin_edited=False,
            )
            ClubHistory.objects.create(
                club=self.club,
                user=request.user,
                action=f"{request.user.get_full_name()} joined the club",
                applies_to="MEMBERS",
                member=member,
            )
            messages.success(request, f"You have joined {self.club.name}!")
            # Their own page, with their card and any dues: the club page sends members to the website.
            return redirect(member.member_page_url)
        return redirect(reverse("club_detail", kwargs={"slug": self.club.slug}) + "?tab=auctions")


class ClubLeave(LoginRequiredMixin, View):
    """The Leave club button beside your own membership: ends your membership, and only yours."""

    def post(self, request, slug):
        club = club_from_url(slug)
        if not club:
            raise Http404
        member = ClubMember.objects.filter(club=club, user=request.user, is_deleted=False).first()
        if member:
            problem = leave_club(member)
            if problem:
                messages.error(request, LEAVE_CLUB_REFUSALS[problem])
                # Back where they pressed it, to read why: the club page sends members to the website.
                return redirect(
                    safe_next_url(request, reverse("club_detail", kwargs={"slug": club.slug}) + "?tab=auctions")
                )
            else:
                messages.success(request, f"You've left {club.name}.")
        return redirect(reverse("club_detail", kwargs={"slug": club.slug}))


def _process_pending_membership_renewal_for_member(club, member):
    """Process any PAID-but-unprocessed renewal invoice for this member, on member page load, so a Square
    payment whose webhook arrives after the redirect is picked up.
    """
    if not member.user:
        return
    paid_invoice = Invoice.objects.filter(
        club=club,
        buyer=member.user,
        renewal_needed=True,
        renewal_processed=False,
        status="PAID",
    ).first()
    if paid_invoice:
        _process_invoice_membership_renewal(paid_invoice)


def club_website(club) -> str:
    """The club's own website, once it's on and its home page is published; else blank."""
    from auctions import club_sites

    site = club_sites.live_site(club)
    return club_sites.site_url(site) if site is not None else ""


class ClubMemberByUUIDView(ClubViewMixin, TemplateView):
    """Public, UUID-keyed page showing a member's name and wallet-add buttons; the UUID is the token."""

    private_page = True
    # On the club's own website its header and footer are the menu; the card has its own links.
    club_sidebar_on_club_site = False

    template_name = "auctions/club_member_by_uuid.html"
    allow_non_admins = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        member = get_object_or_404(ClubMember, club=self.club, uuid=kwargs["uuid"], is_deleted=False)
        _process_pending_membership_renewal_for_member(self.club, member)
        member.refresh_from_db()
        # Crawlers that say so in their User-Agent aren't member activity.
        crawler = is_crawler(self.request)
        if not crawler:
            member.update_last_club_activity()
        from auctions.apple_wallet import is_configured as _apple_configured

        context["club"] = self.club
        context["member"] = member
        context["apple_wallet_enabled"] = _apple_configured()

        is_expired, expiring_soon, should_show_payment, _ = _membership_renewal_state(self.club, member)
        context["membership_invoice"] = (
            _get_or_create_membership_invoice(self.club, member) if should_show_payment and not crawler else None
        )
        context["is_expired"] = is_expired
        context["expiring_soon"] = expiring_soon
        context["is_paid_member"] = member.is_paid_member
        context["post_member_uuid"] = True
        # The member's own things, only for them: this page also opens for anyone holding its link.
        owner = self.request.user.is_authenticated and member.user_id == self.request.user.id
        context["is_membership_owner"] = owner
        context["my_points_url"] = (
            reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "my-points"})
            if owner and self.club.enable_breeder_award_program
            else ""
        )
        if getattr(self.request, "club_site", None):
            context["club_home_url"] = "/"
        elif getattr(self.request, "is_mobile_app", False):
            # The app stays on this site: another host leaves the app, signed out.
            context["club_home_url"] = reverse("club_detail", kwargs={"slug": self.club.slug})
        else:
            context["club_home_url"] = club_website(self.club) or reverse(
                "club_detail", kwargs={"slug": self.club.slug}
            )
        return context


class ClubMemberByNumberView(ClubViewMixin, TemplateView):
    """Public, number-keyed page a shop checks a membership card against: the member's name, number and
    expiration, and a payment button where it applies. Linked from Discord.
    """

    private_page = True

    template_name = "auctions/club_member_by_number.html"
    allow_non_admins = True

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        member = get_object_or_404(ClubMember, club=self.club, membership_number=kwargs["number"], is_deleted=False)
        _process_pending_membership_renewal_for_member(self.club, member)
        member.refresh_from_db()
        is_expired, expiring_soon, should_show_payment, _ = _membership_renewal_state(self.club, member)
        context["club"] = self.club
        context["member"] = member
        context["expiration"] = member.membership_expiration_date
        context["is_expired"] = is_expired
        context["expiring_soon"] = expiring_soon
        context["is_paid_member"] = member.is_paid_member
        context["membership_invoice"] = (
            _get_or_create_membership_invoice(self.club, member)
            if should_show_payment and not is_crawler(self.request)
            else None
        )
        return context


class ClubAdminView(LoginRequiredMixin, ClubViewMixin, HTMxTableView):
    """Admin panel for a club"""

    active_tab = "members"
    model = ClubMember
    table_class = ClubMemberHTMxTable
    filterset_class = ClubMemberFilter
    template_name = "auctions/club_admin.html"
    htmx_table_header_template = "auctions/partials/club_admin_table_header.html"

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        if request.user.is_authenticated and not can_view_club_members(request.user, self.club):
            raise PermissionDenied()
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        # ClubMemberFilter.filter_queryset hides deactivated members by default. Every row reads its
        # club's membership fee, and prefetch rather than join so the rows share one instance of it.
        return (
            ClubMember.objects.filter(club=self.club)
            .select_related("user", "membership_carried_by")
            .prefetch_related("club")
            .order_by("name")
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["club"] = self.club
        context["can_edit"] = self.user_has_club_permission("permission_edit_club")
        context["can_export"] = self.user_has_club_permission("permission_export")
        context["can_add_edit"] = self.user_has_club_permission("permission_add_edit")
        context["can_edit_bap"] = self.user_has_club_permission("permission_manage_bap")
        # A brand-new club has no members but its creator: point at the import instead of an empty table.
        # The import is permission_export's (ClubMemberCSVImportView), and so is the form this opens.
        context["show_import_members"] = context["can_export"] and not (
            ClubMember.objects.filter(club=self.club, is_deleted=False).exclude(user=self.request.user).exists()
        )
        query = (self.request.GET.get("query") or "").strip()
        filterset = context.get("filter")
        filtered_empty = filterset is not None and query and not filterset.qs.exists()
        if filtered_empty and "deactivated" not in query.lower().split():
            context["no_results"] = self._build_no_results_html(query, context["can_add_edit"])
        return context

    def _build_no_results_html(self, query, can_add_edit):
        """Empty state with a link to include deactivated members and, optionally, an Add member button
        prefilled from the search.
        """
        from urllib.parse import urlencode

        from django.utils.html import format_html

        deactivated_query = f"{query} deactivated"
        deactivated_qs = ClubMemberFilter({"query": deactivated_query}, queryset=self.get_queryset()).qs
        deactivated_count = deactivated_qs.count()

        bits = [
            format_html(
                '<p class="text-muted mb-2">No active members match <strong>{}</strong>.</p>',
                query,
            )
        ]
        if deactivated_count:
            link_params = self.request.GET.copy()
            link_params["query"] = deactivated_query
            link_href = f"?{urlencode(link_params)}"
            bits.append(
                format_html(
                    '<a href="{}" class="btn btn-sm btn-danger me-2">'
                    '<i class="bi bi-archive"></i> Show {} deactivated</a>',
                    link_href,
                    deactivated_count,
                )
            )
        if can_add_edit:
            import re as _re

            params = {}
            digits_only = _re.sub(r"\D", "", query)
            if len(digits_only) >= 7:
                params["phone"] = query
            elif "@" in query:
                params["email"] = query
            elif _re.fullmatch(r"[A-Za-z\s\-'.]+", query) and len(query) >= 2:
                params["name"] = query
            create_url = reverse("clubmember_create", kwargs={"slug": self.club.slug})
            if params:
                create_url += f"?{urlencode(params)}"
            bits.append(
                format_html(
                    '<button class="btn btn-info btn-sm" '
                    'hx-get="{}" hx-target="#modals-here" hx-trigger="click" '
                    '_="on htmx:afterOnLoad wait 10ms then add .show to #modal then add .show to #modal-backdrop">'
                    '<i class="bi bi-person-fill-add"></i> Add member</button>',
                    create_url,
                )
            )
        body = "".join(str(b) for b in bits)
        # S308: body is the join of format_html() results built just above.
        return format_html('<div class="text-center py-3">{}</div>', mark_safe(body))  # noqa: S308

    def get_table_kwargs(self, **kwargs):
        kwargs = super().get_table_kwargs(**kwargs)
        kwargs["can_add_edit"] = self.user_has_club_permission("permission_add_edit")
        kwargs["can_manage_permissions"] = self.user_has_club_permission("permission_admin")
        kwargs["can_view_history"] = self.user_has_club_permission("permission_view")
        kwargs["club_has_fee"] = self.club.charges_dues
        kwargs["can_manage_discord"] = bool(
            self.club.discord_server_id
            and (
                self.user_has_club_permission("permission_admin")
                or self.user_has_club_permission("permission_edit_club")
            )
        )
        # Column visibility uses direct field checks: permission_admin alone doesn't reveal all.
        if self.request.user.is_superuser:
            kwargs["can_manage_bap"] = True
            kwargs["can_manage_membership"] = True
            kwargs["can_manage_auctions"] = True
            kwargs["can_manage_discord"] = bool(self.club.discord_server_id)
        else:
            member = ClubMember.objects.filter(club=self.club, user=self.request.user, is_deleted=False).first()
            kwargs["can_manage_bap"] = bool(member and member.permission_manage_bap)
            kwargs["can_manage_membership"] = bool(member and member.permission_add_edit)
            kwargs["can_manage_auctions"] = bool(member and member.permission_manage_auctions)
        return kwargs

    def get_possible_filters(self):
        """Clickable chips that inject ClubMemberFilter search tokens, modelled on the auction users page. Each
        key is normalized (underscores to spaces) into a token.
        """
        filters = []
        # Membership status only exists when the club charges dues.
        if self.club.charges_dues:
            filters.extend(
                [
                    ("<small class='text-muted'>Membership:</small>", ""),
                    ("<i class='bi bi-person-badge'></i> Paid", "current"),
                    ("<i class='bi bi-hourglass-split'></i> Expiring soon", "expiring"),
                    ("<i class='bi bi-person'></i> Lapsed", "expired"),
                    ("<i class='bi bi-person-x'></i> Never paid", "never"),
                ]
            )
        filters.append(("<small class='text-muted'>Source:</small>", ""))
        filters.extend(
            [
                ("<i class='bi bi-globe'></i> Website signup", "joined"),
                ("<i class='bi bi-pencil'></i> Manually added", "manual"),
            ]
        )
        if self.club.discord_server_id:
            filters.append(("<i class='bi bi-discord'></i> Discord", "discord"))
        filters.append(("<small class='text-muted'>Other:</small>", ""))
        filters.append(("<i class='bi bi-people-fill'></i> Possible duplicate", "duplicate"))
        if self.club.mailchimp_connected:
            filters.append(("<i class='bi bi-envelope-exclamation'></i> Not in Mailchimp", "nonmailchimp"))
        if self.club.brevo_connected:
            filters.append(("<i class='bi bi-envelope-exclamation'></i> Not in Brevo", "nonbrevo"))
        filters.append(("<i class='bi bi-archive'></i> Deactivated", "deactivated"))
        return filters


class ClubCadenceAnswerView(TemplateView):
    """The answer to the monthly-auction email (auctions/club_emails.py), from a signed link in it.

    GET only shows the three answers, the emailed one highlighted; POST stores it. Mail clients fetch
    every link in a message. "I'm in" goes on to copying the auction the email was about.
    """

    private_page = True
    template_name = "auctions/club_cadence_answer.html"

    def dispatch(self, request, *args, **kwargs):
        from auctions import club_emails

        self.club = get_object_or_404(Club, slug=kwargs["slug"])
        data = club_emails.read_token(kwargs["token"]) or {}
        if data.get("club") != self.club.pk:
            raise Http404
        self.answerer = User.objects.filter(pk=data.get("user")).first()
        if self.answerer is None:
            # The account the email went to is gone; check_club_permission(None, ...) would raise.
            raise Http404
        self.emailed_auction = Auction.objects.filter(pk=data.get("auction"), club=self.club, is_deleted=False).first()
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from auctions import club_emails

        context = super().get_context_data(**kwargs)
        context["club"] = self.club
        context["answers"] = list(club_emails.ANSWERS.items())
        context["answer"] = self.request.GET.get("answer", "")
        return context

    def post(self, request, *args, **kwargs):
        from auctions import club_emails

        answer = request.POST.get("answer", "")
        if not club_emails.record_answer(self.club, self.answerer, answer):
            messages.error(request, "Only this club's staff can answer.")
            return self.get(request, *args, **kwargs)
        if answer == "monthly":
            auction = self.emailed_auction
            return redirect(
                f"{reverse('create_auction')}?copy={auction.slug}" if auction else reverse("create_auction")
            )
        return self.render_to_response({**self.get_context_data(**kwargs), "saved": True})
