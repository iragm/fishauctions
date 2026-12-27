"""Shared logic for the command palette, behind the JSON views.

  * ``default_items(request)``     -> groups shown with no query
  * ``search(request, q)``         -> grouped results for a query
  * ``resolve_page(page, user)``   -> a ``CommandPalettePage`` row as item(s)
  * ``log_search(...)``            -> upsert a ``CommandPaletteSearch`` row and bump page hits

Resolvers return lists, since a target may fan out. Club shortcuts resolve against one "palette
club" (the last used). Permissions reuse ``check_club_permission`` and the model helpers.
"""

import hashlib
import re
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

from django.db.models import F, Q
from django.urls import reverse
from django.utils import timezone

from .auction_listing import listed_q
from .auction_survey import survey_url, wants_answer
from .models import (
    Auction,
    AuctionTOS,
    Club,
    ClubMember,
    CommandPalettePage,
    CommandPaletteSearch,
    Invoice,
    Lot,
)

# Max results returned per group for live search.
RESULT_LIMIT = 6
# Page shortcuts can fan out per club, so allow a few more.
PAGE_LIMIT = 10
# Number of distinct recent searches shown in the default view.
RECENT_SEARCH_LIMIT = 3


def _perm(user, club, name):
    """Wrapper around views.check_club_permission (lazy import avoids a circular import)."""
    from .views import check_club_permission

    return check_club_permission(user, club, name)


def _rhyming_name_q(value, name_field="name"):
    from .filters import rhyming_name_q

    return rhyming_name_q(value, name_field=name_field)


def _last_auction(user, pinned: bool = False):
    """The last auction used; with *pinned*, what ``set_my_auction`` pinned first, while it holds.

    Only the assistant's resolution passes *pinned*: the palette's own shortcuts follow what was browsed.
    """
    held = _pinned_auction(user) if pinned else None
    if held:
        return held
    try:
        return user.userdata.last_auction_used
    except AttributeError:
        return None


#: How long ``set_my_auction`` holds. Long enough to settle a finished auction's invoices; short enough
#: that next season's "add a lot" doesn't land in last season's auction.
PIN_DAYS = 30


def _pinned_auction(user):
    """The auction ``set_my_auction`` named, for :data:`PIN_DAYS`, over or not.

    It used to give way once ``pretty_much_over``, so "work on December's auction" while January's was
    running held for exactly one call -- settling a finished auction is most of why anyone sets one.
    """
    try:
        userdata = user.userdata
    except AttributeError:
        return None
    pinned_on = userdata.pinned_auction_on
    if not userdata.pinned_auction_id or not pinned_on:
        return None
    if pinned_on < timezone.now() - timedelta(days=PIN_DAYS):
        return None
    auction = userdata.pinned_auction
    return None if auction is None or auction.is_deleted else auction


def _last_auction_active(user, pinned: bool = False):
    """The user's most recent auction, unless ``pretty_much_over``; a pinned one even then. The invoice
    shortcut doesn't use this."""
    held = _pinned_auction(user) if pinned else None
    if held:
        return held
    auction = _last_auction(user)
    if auction and auction.pretty_much_over:
        return None
    return auction


def _last_club(user):
    try:
        return user.userdata.last_club_used
    except AttributeError:
        return None


def _palette_club(user):
    """The one club the palette's club shortcuts target: the last club viewed, else the latest auction's
    club. One club, so shortcuts aren't repeated per membership.
    """
    club = _last_club(user)
    if club:
        return club
    auction = _last_auction(user)
    if auction and auction.club:
        return auction.club
    return None


def _can_manage_members(user, club):
    """Permission to see or manage the club's members."""
    return _perm(user, club, "permission_view") or _perm(user, club, "permission_add_edit")


def _is_mobile(request):
    try:
        from user_agents import parse

        return bool(parse(request.META.get("HTTP_USER_AGENT", "")).is_mobile)
    except Exception:
        return False


def _auction_visibility_filter(user):
    next_90_days = timezone.now() + timedelta(days=90)
    two_years_ago = timezone.now() - timedelta(days=365 * 2)
    promoted_filter = Q(promote_this_auction=True, date_start__lte=next_90_days, date_posted__gte=two_years_ago)
    if not user.is_authenticated:
        return promoted_filter
    return Q(auctiontos__user=user) | Q(created_by=user) | promoted_filter


def _visible_auctions(user):
    qs = Auction.objects.exclude(is_deleted=True)
    if user.is_superuser:
        return qs
    return qs.filter(_auction_visibility_filter(user)).distinct()


def _auction_membership_filter(user):
    """The relationships that make an auction one of this user's: joined it, created it, or runs the club."""
    club_admin = Q(club__members__user=user, club__members__is_deleted=False) & (
        Q(club__members__permission_admin=True) | Q(club__members__permission_manage_auctions=True)
    )
    return Q(auctiontos__user=user) | Q(created_by=user) | club_admin


def _joined_auctions(user):
    """Auctions the user has a real relationship with, never merely promoted ones: created, joined, or run
    by a club they help run (club officers who never joined as bidders). Lot search is scoped to these.
    """
    qs = Auction.objects.exclude(is_deleted=True)
    if user.is_superuser:
        return qs
    if not user.is_authenticated:
        return qs.none()
    return qs.filter(_auction_membership_filter(user)).distinct()


def _listed(auctions, user):
    """Narrow ``auctions`` to the ones that belong in the user's lists (``auction_listing``): in a
    club-managed auction, a roster row alone counts only once it's promoted. Resolving an auction the
    user names never goes through this."""
    if user.is_superuser or not user.is_authenticated:
        return auctions
    return auctions.filter(listed_q(user) | Q(promote_this_auction=True) | Q(manage_users_through_club=""))


def _own_auctions(user):
    """``_joined_auctions`` without the superuser shortcut: the auctions this person is actually in.

    A superuser naming an auction gets the whole site, which is right for a name they typed and wrong
    for a name read out of a sentence -- every club's auction becomes a candidate for a word somebody
    happened to say. See :func:`auctions.palette_actions.auction_named_in`.
    """
    qs = Auction.objects.exclude(is_deleted=True)
    if not getattr(user, "is_authenticated", False):
        return qs.none()
    return qs.filter(_auction_membership_filter(user)).distinct()


def _use_bulk_add_lots(auction):
    return bool(auction and not auction.is_online and auction.allow_bulk_adding_lots)


def _admin_clubs(user):
    """Clubs the user can administer, plus the last auction's club for creators and superusers."""
    clubs = list(
        Club.objects.filter(members__user=user, members__is_deleted=False)
        .filter(Q(members__permission_admin=True) | Q(members__permission_view=True))
        .distinct()
        .order_by("name")
    )
    auction = _last_auction(user)
    if auction and auction.club and auction.club not in clubs and _perm(user, auction.club, "permission_view"):
        clubs.append(auction.club)
    return clubs


def _admin_auction_ids(user):
    """Auctions the user administers: created, admin TOS, or club-managed by a club they administer."""
    ids = set(
        Auction.objects.filter(
            Q(created_by=user) | Q(auctiontos__user=user, auctiontos__is_admin=True),
            is_deleted=False,
        ).values_list("id", flat=True)
    )
    club_ids = [c.id for c in _admin_clubs(user)]
    if club_ids:
        ids.update(Auction.objects.filter(club_id__in=club_ids, is_deleted=False).values_list("id", flat=True))
    return ids


def _item(type_, title, url, icon, subtitle="", obj_id=None):
    return {"type": type_, "title": title, "subtitle": subtitle, "url": url, "icon": icon, "id": obj_id}


def _auction_ended(auction):
    return auction.closed if auction.is_online else auction.in_person_closed


def _bap_url(club, auction):
    return (
        reverse("club_bap_lots", kwargs={"slug": club.slug})
        + "?"
        + urlencode({"query": f"auction:{auction.slug} pending"})
    )


def _with_query(url, term):
    """Append ?query=<term> so the destination's filter preselects the record."""
    return url + "?" + urlencode({"query": term}) if term else url


def _invoice_status_label(invoice):
    return dict(invoice._meta.get_field("status").choices).get(invoice.status, invoice.status)


# --- Dynamic target resolvers ------------------------------------------------
# Each takes the user and returns a list of {url, title, description, icon} dicts.


def _last_auction_admin(user, *, include_over=False):
    """The user's most recent auction if they can administer it; hidden once ``pretty_much_over`` unless
    ``include_over=True`` (e.g. stats).
    """
    auction = _last_auction(user) if include_over else _last_auction_active(user)
    if auction and auction.permission_check(user):
        return auction
    return None


def _t_view_lots(user):
    auction = _last_auction_active(user)
    if not auction:
        return []
    return [
        {
            "url": auction.view_lot_link,
            "title": f"View lots — {auction.title}",
            "description": "Browse all lots in your most recent auction",
            "icon": "bi-grid",
        }
    ]


def _t_auction_self(user):
    auction = _last_auction_active(user)
    if not auction:
        return []
    return [
        {
            "url": auction.url,
            "title": auction.title,
            "description": "Your most recent auction",
            "icon": "bi-hammer",
        }
    ]


def _t_view_users(user):
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": auction.user_admin_link,
            "title": f"View users — {auction.title}",
            "description": "Manage participants in your most recent auction",
            "icon": "bi-people-fill",
        }
    ]


def _t_set_winners(user):
    auction = _last_auction_admin(user)
    # Online auctions pick winners from bids; only open in-person auctions apply.
    if not auction or auction.is_online or _auction_ended(auction):
        return []
    return [
        {
            "url": auction.set_lot_winners_link,
            "title": f"Set lot winners — {auction.title}",
            "description": "Record who won each lot",
            "icon": "bi-calendar-check",
        }
    ]


def _t_quick_checkout(user):
    auction = _last_auction_admin(user)
    # Online auctions have no checkout table.
    if not auction or auction.is_online:
        return []
    return [
        {
            "url": reverse("auction_quick_checkout", kwargs={"slug": auction.slug}),
            "title": f"Quick checkout — {auction.title}",
            "description": "Check buyers out and take payment",
            "icon": "bi-bag-heart",
        }
    ]


def _t_add_lot(user):
    auction = _last_auction_active(user)
    if not auction or _use_bulk_add_lots(auction):
        return []
    return [
        {
            "url": f"{reverse('new_lot')}?auction={auction.slug}",
            "title": f"Add a lot — {auction.title}",
            "description": "Sell a single lot in your most recent auction",
            "icon": "bi-plus-circle",
        }
    ]


def _t_bulk_add_lots(user):
    auction = _last_auction_active(user)
    if not _use_bulk_add_lots(auction):
        return []
    return [
        {
            "url": reverse("bulk_add_lots_auto_for_myself", kwargs={"slug": auction.slug}),
            "title": f"Bulk add lots — {auction.title}",
            "description": "Add several of your lots at once",
            "icon": "bi-card-list",
        }
    ]


def _t_auction_edit(user):
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("edit_auction", kwargs={"slug": auction.slug}),
            "title": f"Auction rules & settings — {auction.title}",
            "description": "Edit rules, fees, dates and other settings",
            "icon": "bi-gear",
        }
    ]


def _t_auction_custom_fields(user):
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("edit_auction_custom_fields", kwargs={"slug": auction.slug}),
            "title": f"Custom fields — {auction.title}",
            "description": "Configure the custom fields shown when adding lots",
            "icon": "bi-input-cursor-text",
        }
    ]


def _t_print_labels(user):
    auction = _last_auction_active(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("print_my_labels", kwargs={"slug": auction.slug}),
            "title": f"Print labels — {auction.title}",
            "description": "Print labels for your lots in your most recent auction",
            "icon": "bi-printer",
        }
    ]


def _t_label_setup(user):
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("auction_label_config", kwargs={"slug": auction.slug}),
            "title": f"Label setup — {auction.title}",
            "description": "Choose what prints on your auction's lot labels",
            "icon": "bi-tags",
        }
    ]


def _t_auction_printing(user):
    """The label printing hub for the user's most recent admin auction."""
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("auction_printing", kwargs={"slug": auction.slug}),
            "title": f"Print labels (whole auction) — {auction.title}",
            "description": "Print or reprint lot labels for everyone in your auction",
            "icon": "bi-printer",
        }
    ]


def _t_auction_paddles(user):
    """Bidder paddles for the user's most recent admin auction, when it's in person."""
    auction = _last_auction_admin(user)
    if not auction or auction.is_online:
        return []
    return [
        {
            "url": reverse("auction_paddles", kwargs={"slug": auction.slug}),
            "title": f"Print paddles — {auction.title}",
            "description": "A sheet of paper per person with their bidder number, folded in half",
            "icon": "bi-123",
        }
    ]


def _t_print_unprinted_labels(user):
    """Print the user's own unprinted labels in their most recent auction."""
    auction = _last_auction_active(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("print_my_unprinted_labels", kwargs={"slug": auction.slug}),
            "title": f"Print unprinted labels — {auction.title}",
            "description": "Print only the labels you haven't printed yet",
            "icon": "bi-printer",
        }
    ]


def _t_club_barcode_labels(user):
    """Print membership-card, paddle-sticker and item barcode labels for the user's club."""
    return _clubs_items(
        user,
        "club_barcode_labels",
        "Print barcodes",
        "bi-upc-scan",
        "permission_view",
        "Print membership cards, paddle stickers and item barcodes",
    )


def _t_bap(user):
    auction = _last_auction_active(user)
    if not auction or not auction.club:
        return []
    club = auction.club
    if not club.enable_breeder_award_program or not _perm(user, club, "permission_manage_bap"):
        return []
    return [
        {
            "url": _bap_url(club, auction),
            "title": f"BAP — {club.name}",
            "description": "Breeder Award Program points for your most recent auction",
            "icon": "bi-award",
        }
    ]


def _t_auction_help(user):
    """In-auction help for the most recent admin auction, when help is enabled."""
    from django.conf import settings

    if not settings.ENABLE_HELP:
        return []
    auction = _last_auction_admin(user)
    if not auction:
        return []
    return [
        {
            "url": reverse("auction_help", kwargs={"slug": auction.slug}),
            "title": f"Auction help — {auction.title}",
            "description": "Help and tutorials for your most recent auction",
            "icon": "bi-life-preserver",
        }
    ]


def _t_auction_stats(user):
    """Stats for the most recent admin auction, including after it's over."""
    auction = _last_auction_admin(user, include_over=True)
    if not auction:
        return []
    return [
        {
            "url": reverse("auction_stats", kwargs={"slug": auction.slug}),
            "title": f"Auction stats — {auction.title}",
            "description": "Charts and numbers for your most recent auction",
            "icon": "bi-graph-up",
        }
    ]


def _t_club_stats(user):
    return _clubs_items(
        user, "club_stats", "Club stats", "bi-graph-up", "permission_view", "Auction and membership trends"
    )


def _t_auction_set_location(user):
    """Set the most recent admin auction's location: edit its first physical pickup location (which has
    the map), or create one.
    """
    auction = _last_auction_admin(user, include_over=True)
    if not auction:
        return []
    location = auction.physical_location_qs.first()
    if location:
        url = reverse("edit_pickup", kwargs={"pk": location.pk})
    else:
        url = reverse("create_auction_pickup_location", kwargs={"slug": auction.slug})
    return [
        {
            "url": url,
            "title": f"Set auction location — {auction.title}",
            "description": "Set where your most recent auction takes place",
            "icon": "bi-geo-alt",
        }
    ]


def _recent_invoices(user, limit=3):
    return list(Invoice.objects.filter(auctiontos_user__user=user).exclude(status="DRAFT").order_by("-pk")[:limit])


def _t_invoice(user):
    auction = _last_auction(user)
    items = []
    seen = set()
    if auction:
        invoice = (
            Invoice.objects.filter(auctiontos_user__user=user, auctiontos_user__auction=auction)
            .exclude(status="DRAFT")
            .first()
        )
        if invoice:
            seen.add(invoice.pk)
            items.append(
                {
                    "url": reverse("invoice_by_pk", kwargs={"pk": invoice.pk}),
                    "title": f"Invoice — {auction.title}",
                    "description": _invoice_status_label(invoice),
                    "icon": "bi-bag",
                }
            )
    # Also the user's most recent invoices.
    for invoice in _recent_invoices(user):
        if invoice.pk in seen:
            continue
        label = invoice.auctiontos_user.auction.title if invoice.auctiontos_user.auction else "Invoice"
        items.append(
            {
                "url": reverse("invoice_by_pk", kwargs={"pk": invoice.pk}),
                "title": f"Invoice — {label}",
                "description": _invoice_status_label(invoice),
                "icon": "bi-bag",
            }
        )
        if len(items) >= 3:
            break
    return items


def _clubs_items(user, url_name, title_prefix, icon, perm="permission_view", description=""):
    """A club shortcut resolved against the palette club only, so it isn't repeated per club."""
    club = _palette_club(user)
    if not club:
        return []
    if perm and not _perm(user, club, perm):
        return []
    return [
        {
            "url": reverse(url_name, kwargs={"slug": club.slug}),
            "title": f"{title_prefix} — {club.name}",
            "description": description,
            "icon": icon,
        }
    ]


def _t_club_members(user):
    return _clubs_items(
        user, "club_admin", "Members", "bi-people-fill", "permission_view", "Manage your club's members"
    )


def _t_club_map(user):
    return _clubs_items(user, "club_member_map", "Member map", "bi-map", "permission_view", "See where members are")


def _t_club_brevo(user):
    return _clubs_items(user, "club_brevo_config", "Email setup (Brevo)", "bi-envelope", "permission_edit_club")


def _t_club_mailchimp(user):
    return _clubs_items(user, "club_mailchimp_config", "Email setup (Mailchimp)", "bi-envelope", "permission_edit_club")


def _t_club_discord(user):
    return _clubs_items(user, "club_discord_config", "Discord setup", "bi-discord", "permission_edit_club")


def _t_club_payments(user):
    return _clubs_items(
        user, "club_membership_settings", "Payment setup", "bi-credit-card", "permission_edit_club", "PayPal / Square"
    )


def _t_club_api(user):
    return _clubs_items(
        user, "club_api_keys", "API keys", "bi-key", "permission_edit_club", "Manage your club's API keys"
    )


def _t_user_paypal(user):
    return [
        {
            "url": reverse("paypal_seller"),
            "title": "PayPal",
            "description": "Connect or manage your PayPal account",
            "icon": "bi-paypal",
        }
    ]


def _t_user_square(user):
    return [
        {
            "url": reverse("square_seller"),
            "title": "Square",
            "description": "Connect or manage your Square account",
            "icon": "bi-credit-card",
        }
    ]


def _t_account_email(user):
    return [
        {
            "url": reverse("account_email"),
            "title": "Change email",
            "description": "Add or change your email address",
            "icon": "bi-envelope-at",
        }
    ]


def _t_account_google(user):
    return [
        {
            "url": reverse("socialaccount_connections"),
            "title": "Sign in with Google",
            "description": "Connect your Google account",
            "icon": "bi-google",
        }
    ]


def _t_account_password(user):
    return [
        {
            "url": reverse("account_change_password"),
            "title": "Change password",
            "description": "Update your password",
            "icon": "bi-person-fill-lock",
        }
    ]


DYNAMIC_TARGETS = {
    "last_auction:view_lots": _t_view_lots,
    "last_auction:self": _t_auction_self,
    "last_auction:view_users": _t_view_users,
    "last_auction:set_winners": _t_set_winners,
    "last_auction:quick_checkout": _t_quick_checkout,
    "last_auction:add_lot": _t_add_lot,
    "last_auction:bulk_add_lots": _t_bulk_add_lots,
    "last_auction:edit": _t_auction_edit,
    "last_auction:custom_fields": _t_auction_custom_fields,
    "last_auction:print_labels": _t_print_labels,
    "last_auction:label_setup": _t_label_setup,
    "last_auction:auction_printing": _t_auction_printing,
    "last_auction:print_unprinted": _t_print_unprinted_labels,
    "last_auction:auction_paddles": _t_auction_paddles,
    "clubs:barcode_labels": _t_club_barcode_labels,
    "last_auction:bap": _t_bap,
    "last_auction:invoice": _t_invoice,
    "last_auction:help": _t_auction_help,
    "last_auction:stats": _t_auction_stats,
    "last_auction:set_location": _t_auction_set_location,
    "clubs:members": _t_club_members,
    "clubs:map": _t_club_map,
    "clubs:stats": _t_club_stats,
    "clubs:brevo": _t_club_brevo,
    "clubs:mailchimp": _t_club_mailchimp,
    "clubs:discord": _t_club_discord,
    "clubs:payments": _t_club_payments,
    "clubs:api": _t_club_api,
    "user:paypal": _t_user_paypal,
    "user:square": _t_user_square,
    "account:email": _t_account_email,
    "account:google": _t_account_google,
    "account:password": _t_account_password,
}


ROUTE_TARGET_PREFIX = "route:"


def _resolve_route_target(user, key):
    """Resolve a ``route:<key>`` target through the route catalog, so mined shortcuts can be stored as
    data. Permission checks re-run; a refusal yields no item.
    """
    from . import palette_routes

    route = palette_routes.get_route(key)
    if route is None:
        return []
    request = SimpleNamespace(user=user, palette_page={})
    result = palette_routes.resolve_route(request, route, {})
    if "error" in result or not result.get("url"):
        return []
    return [{"url": result["url"], "title": result.get("title", ""), "description": "", "icon": ""}]


def resolve_page(page, user):
    """Return a list of renderable item dicts for a CommandPalettePage (may be empty)."""
    if page.target.startswith(ROUTE_TARGET_PREFIX):
        resolved = _resolve_route_target(user, page.target[len(ROUTE_TARGET_PREFIX) :])
    elif page.target:
        builder = DYNAMIC_TARGETS.get(page.target)
        resolved = builder(user) if builder else []
    elif page.url:
        resolved = [{"url": page.url, "title": "", "description": "", "icon": ""}]
    else:
        resolved = []
    single = len(resolved) == 1
    items = []
    for raw in resolved:
        data = dict(raw)
        if page.icon:
            data["icon"] = page.icon
        if page.description:
            data["description"] = page.description
        if single and page.title:
            data["title"] = page.title
        if not data.get("title"):
            data["title"] = page.search_term.title()
        if not data.get("icon"):
            data["icon"] = "bi-arrow-right-short"
        items.append(_item("page", data["title"], data["url"], data["icon"], data.get("description", ""), page.pk))
    return items


def _page_phrases(page):
    phrases = [page.search_term]
    if page.synonyms:
        phrases += [s.strip() for s in re.split(r"[,\n]", page.synonyms) if s.strip()]
    return [p.lower() for p in phrases if p]


#: Pages from the route catalog offered while typing, at most.
ROUTE_LIMIT = 2


def _route_items(request, q):
    """The route catalog's pages that every word of ``q`` names, resolved for this user.

    Typing "bap rules" found only the curated rows for "bap" and "auction rules", never the Breeder
    Award settings: the catalog that ``go_to_page`` and the assist use was never consulted while typing.
    """
    from . import palette_routes

    return [
        _item("page", page["title"], page["url"], "bi-signpost", page["section"])
        for page in palette_routes.pages_named_by(request, q, limit=ROUTE_LIMIT)
    ]


def _page_items(user, ql):
    """Curated rows matching ``ql``, as ``(whole, part, spoke)``: items from rows whose phrase holds the
    whole query, items from rows whose phrase is only part of it, and whether any row held the whole
    query at all, even one that resolves to nothing for this user."""
    whole, part = [], []
    spoke = False
    seen_urls = set()
    for page in CommandPalettePage.objects.filter(is_active=True).order_by("-hits"):
        phrases = _page_phrases(page)
        if any(ql in phrase for phrase in phrases):
            spoke = True
            bucket = whole
        elif any(phrase in ql for phrase in phrases):
            bucket = part
        else:
            continue
        if len(whole) + len(part) >= PAGE_LIMIT:
            continue
        for item in resolve_page(page, user):
            if item["url"] in seen_urls:
                continue
            seen_urls.add(item["url"])
            bucket.append(item)
    return whole, part, spoke


def _editable_auction_fields():
    """Auction field names on the settings or custom fields forms, so settings on no form aren't offered."""
    from .forms import AuctionCustomFieldsForm, AuctionEditForm

    return set(AuctionEditForm.Meta.fields), set(AuctionCustomFieldsForm.Meta.fields)


def _auction_field_items(user, q):
    """Match the query against verbose names or help text of editable Auction fields; verbose name wins."""
    auction = _last_auction_admin(user)
    if not auction or len(q) < 3:
        return []
    ql = q.lower()
    edit_fields, custom_fields = _editable_auction_fields()
    editable = edit_fields | custom_fields
    urls = {
        False: (reverse("edit_auction", kwargs={"slug": auction.slug}), "Auction settings"),
        True: (reverse("edit_auction_custom_fields", kwargs={"slug": auction.slug}), "Custom fields"),
    }
    # url -> (item, matched_on_verbose_name), so a verbose-name hit replaces a help-text one.
    by_url = {}
    for field in auction._meta.get_fields():
        if field.name not in editable:
            continue
        verbose = str(getattr(field, "verbose_name", "") or "")
        help_text = str(getattr(field, "help_text", "") or "")
        verbose_match = bool(verbose) and ql in verbose.lower()
        help_match = bool(help_text) and ql in help_text.lower()
        if not (verbose_match or help_match):
            continue
        url, label = urls[field.name in custom_fields]
        existing = by_url.get(url)
        if existing is not None and not (verbose_match and not existing[1]):
            continue
        display = verbose or field.name.replace("_", " ")
        by_url[url] = (
            _item("page", f"{label} — {auction.title}", url, "bi-gear", f"Configure “{display}”"),
            verbose_match,
        )
    return [item for item, _ in by_url.values()]


def _form_field_match(model, field_names, ql):
    """``(field, matched_verbose)`` for the best field on ``model`` matching ``ql``, preferring verbose
    names. ``None`` if nothing matches. Shared by the preference and club-settings matchers.
    """
    best = None
    for field in model._meta.get_fields():
        if field.name not in field_names:
            continue
        verbose = str(getattr(field, "verbose_name", "") or "")
        help_text = str(getattr(field, "help_text", "") or "")
        verbose_match = bool(verbose) and ql in verbose.lower()
        help_match = bool(help_text) and ql in help_text.lower()
        if not (verbose_match or help_match):
            continue
        display = verbose or field.name.replace("_", " ")
        if best is None or (verbose_match and not best[1]):
            best = (display, verbose_match)
        if verbose_match:
            # A verbose-name hit is as precise as it gets.
            return best
    return best


def _user_pref_field_items(user, q):
    """Match the query against the preferences and notifications forms and link to the page the field is on."""
    if not user.is_authenticated or len(q) < 3:
        return []
    from .forms import ChangeUserNotificationsForm, ChangeUserPreferencesForm
    from .models import UserData

    pages = (
        (ChangeUserPreferencesForm, "User preferences", "preferences", "bi-sliders"),
        (ChangeUserNotificationsForm, "Notification settings", "notification_preferences", "bi-bell"),
    )
    for form, title, url_name, icon in pages:
        match = _form_field_match(UserData, set(form.Meta.fields), q.lower())
        if match:
            return [_item("page", title, reverse(url_name), icon, f"Change {match[0]}")]
    return []


def _club_settings_field_items(user, q):
    """Match the query against the palette club's settings forms."""
    if len(q) < 3:
        return []
    club = _palette_club(user)
    if not club:
        return []
    from .forms import ClubEditForm, ClubMembershipSettingsForm

    ql = q.lower()
    # (form fields, url name, label, permission needed to reach the page)
    sources = [
        (set(ClubEditForm.Meta.fields), "club_edit", "Club settings", "permission_edit_club"),
        (
            set(ClubMembershipSettingsForm.Meta.fields),
            "club_membership_settings",
            "Membership settings",
            "permission_money",
        ),
    ]
    items = []
    for field_names, url_name, label, perm in sources:
        if not (_perm(user, club, perm) or _perm(user, club, "permission_edit_club")):
            continue
        match = _form_field_match(Club, field_names, ql)
        if not match:
            continue
        items.append(
            _item(
                "page",
                f"{label} — {club.name}",
                reverse(url_name, kwargs={"slug": club.slug}),
                "bi-gear",
                f"Change {match[0]}",
            )
        )
    return items


def _is_email(q):
    return "@" in q


def _member_search_items(user, q):
    """Club members in clubs the user administers. Exact email match; names match nicknames too."""
    if user.is_superuser:
        member_qs = ClubMember.objects.filter(is_deleted=False)
    else:
        club_ids = [c.id for c in _admin_clubs(user)]
        member_qs = (
            ClubMember.objects.filter(is_deleted=False, club_id__in=club_ids) if club_ids else ClubMember.objects.none()
        )
    if _is_email(q):
        member_qs = member_qs.filter(email__iexact=q)
    else:
        member_qs = member_qs.filter(Q(name__icontains=q) | _rhyming_name_q(q))
    items = []
    for member in member_qs.select_related("club").distinct()[:RESULT_LIMIT]:
        term = member.email if _is_email(q) else (member.name or member.email or "")
        items.append(
            _item(
                "clubmember",
                str(member),
                _with_query(reverse("club_admin", kwargs={"slug": member.club.slug}), term),
                "bi-person",
                f"{member.club.name} · {member.email}" if member.email else member.club.name,
                member.pk,
            )
        )
    return items


def _people_auction_ids(user):
    """Auctions whose people list this user may open: what ``Auction.permission_check`` allows, so the
    creator, an admin bidder, or someone who runs the auction's club. Narrower than
    :func:`_admin_auction_ids`, which also counts clubs where they may only view the member list.
    """
    if not getattr(user, "is_authenticated", False):
        return set()
    ids = set(
        Auction.objects.filter(
            Q(created_by=user) | Q(auctiontos__user=user, auctiontos__is_admin=True),
            is_deleted=False,
        ).values_list("id", flat=True)
    )
    runs = ClubMember.objects.filter(user=user, is_deleted=False).filter(
        Q(permission_admin=True) | Q(permission_manage_auctions=True)
    )
    ids.update(
        Auction.objects.filter(club_id__in=runs.values("club_id"), is_deleted=False).values_list("id", flat=True)
    )
    return ids


def _auctiontos_search_items(user, q):
    """Auction participants the user administers, excluding those shown as club members above."""
    auction_ids = _people_auction_ids(user)
    if not auction_ids:
        return []
    tos_qs = AuctionTOS.objects.filter(auction_id__in=auction_ids, clubmember__isnull=True)
    if _is_email(q):
        tos_qs = tos_qs.filter(email__iexact=q)
    else:
        tos_qs = tos_qs.filter(Q(name__icontains=q) | _rhyming_name_q(q))
    items = []
    for tos in tos_qs.select_related("auction").distinct()[:RESULT_LIMIT]:
        term = tos.email if _is_email(q) else (tos.name or tos.email or "")
        items.append(
            _item(
                "auctiontos",
                str(tos.name or tos.email or f"Bidder {tos.bidder_number}"),
                _with_query(reverse("auction_tos_list", kwargs={"slug": tos.auction.slug}), term),
                "bi-person-badge",
                tos.auction.title if tos.auction else "",
                tos.pk,
            )
        )
    return items


_CARD_PHRASES = ("card", "membership card", "membership", "member", "my card", "wallet")


def _membership_card_search_items(user, q):
    """The user's own membership cards, for "card"/"membership" or a club name. The palette club leads."""
    if not user.is_authenticated:
        return []
    ql = q.lower().strip()
    if len(ql) < 2:
        return []
    generic = any(phrase in ql or ql in phrase for phrase in _CARD_PHRASES)
    palette = _palette_club(user)
    palette_id = palette.id if palette else None
    members = list(ClubMember.objects.filter(user=user, is_deleted=False).select_related("club"))
    members.sort(key=lambda m: (m.club_id != palette_id, (m.club.name or "").lower() if m.club else ""))
    items = []
    for member in members:
        club = member.club
        if not club:
            continue
        name_match = ql in club.name.lower() or bool(club.abbreviation and ql in club.abbreviation.lower())
        if not (generic or name_match):
            continue
        items.append(
            _item(
                "clubmember",
                f"Membership card — {club.name}",
                reverse("club_member_by_uuid", kwargs={"slug": club.slug, "uuid": member.uuid}),
                "bi-person-vcard",
                "Your membership card",
                member.pk,
            )
        )
        if len(items) >= RESULT_LIMIT:
            break
    return items


def _user_tos(user, auction):
    return AuctionTOS.objects.filter(auction=auction, user=user).select_related("auction").first()


def _ready_invoice(user, auction):
    return Invoice.objects.filter(
        auctiontos_user__user=user, auctiontos_user__auction=auction, status__in=["UNPAID", "PAID"]
    ).first()


def _invoice_item(invoice, auction, icon, description):
    return _item(
        "invoice",
        f"Your invoice — {auction.title}",
        reverse("invoice_by_pk", kwargs={"pk": invoice.pk}),
        icon,
        description,
        invoice.pk,
    )


def _member_can_add_lots(auction, tos):
    """A non-admin may add lots when joined, allowed to sell, and submission is open (``can_submit_lots``
    can raise without a start date).
    """
    if not tos or not tos.can_sell:
        return False
    try:
        return bool(auction.can_submit_lots)
    except (TypeError, AttributeError):
        return False


def _member_should_print_labels(auction, tos):
    """Print-labels default: online auctions after they end, in-person before they start."""
    if not tos:
        return False
    if auction.is_online:
        return _auction_ended(auction) and tos.print_labels_qs.exists()
    return bool(auction.date_start and timezone.now() < auction.date_start and tos.unprinted_label_count)


def _membership_card_item(user, club):
    """Link to the member's own membership card (carries the check-in barcode/QR)."""
    if not club:
        return None
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if not member:
        return None
    return _item(
        "club",
        f"My membership card — {club.name}",
        reverse("club_member_by_uuid", kwargs={"slug": club.slug, "uuid": member.uuid}),
        "bi-person-vcard",
        "Show this to check in",
    )


# --- destinations that only exist inside the app -----------------------------
#
# Lot scanning and Tap to Pay are native screens, offered as items with fishauctions:// URLs. Gated on
# the app UA; an older app ignores an unknown URL. The native palette adds its own copies, so search
# can omit them (MobileCommandPaletteView).

AR_DEEP_LINK = "fishauctions://ar/{slug}"
TAP_TO_PAY_DEEP_LINK = "fishauctions://tap-to-pay"

# Word boundaries, not substrings: "ar" is in car, start and search. "find lot" is singular because
# "find my lots" is a web page.
_AR_QUERY = re.compile(r"\b(scan\w*|ar|augmented reality|find (?:a |the )?lot)\b")
_TAP_TO_PAY_QUERY = re.compile(r"\b(tap|cards?|payments?)\b")

# The screens' own names, tight enough to beat the page catalog (app_deep_link_by_name).
_AR_NAME = re.compile(r"^(lot )?scan(ner|ning)?$|^ar$|^augmented reality$")
_TAP_TO_PAY_NAME = re.compile(r"^(tap|tap to pay|tap to pay on iphone|card reader)$")


def _app_ar_auction(user):
    """The auction "Lot scanning" would open: the most recent, in person, not over. Else None."""
    auction = _last_auction_active(user)
    return auction if auction and not auction.is_online else None


def _can_take_payments(user):
    """Whether this user can take card payments: the same check as the app's Tap to Pay warm-up."""
    from auctions.mobile.services.payments import PaymentService

    return PaymentService.user_can_take_payments(user)


def _app_deep_link_items(request, ql=""):
    """Native destinations for this user as palette items. ``ql`` is the lower-cased query, or "" for the
    empty state, where a row shows if the user's situation calls for it.
    """
    if not getattr(request, "is_mobile_app", False):
        return []
    user = request.user
    items = []
    if not ql or _AR_QUERY.search(ql):
        auction = _app_ar_auction(user)
        if auction:
            items.append(
                _item(
                    "app",
                    f"Lot scanning — {auction.title}",
                    AR_DEEP_LINK.format(slug=auction.slug),
                    "bi-camera",
                    "Find lots with your camera",
                    auction.pk,
                )
            )
    # iPhone only: the screen is Apple's flow, and on Android it crashed the Square SDK. Android
    # merchants take cards from the invoice page. Cheap test first; this runs per keystroke.
    asked_for_it = not ql or _TAP_TO_PAY_QUERY.search(ql)
    if asked_for_it and getattr(request, "is_ios_app", False) and _can_take_payments(user):
        # Apple's review guide: the label is fixed (5.4), so context goes in the subtitle, and the only
        # allowed icon is SF Symbols' wave.3.right.circle (5.5), so a neutral arrow is used.
        items.append(
            _item(
                "app",
                "Tap to Pay on iPhone",
                TAP_TO_PAY_DEEP_LINK,
                "bi-arrow-right-short",
                "Take a card payment on this phone",
            )
        )
    return items


def app_destinations_for_prompt(request):
    """``(name, description)`` for native screens this user could open now, for the assistant's prompt.
    Names match :func:`app_deep_link_by_name`. Empty on the web.
    """
    destinations = []
    for item in _app_deep_link_items(request):
        if item["url"] == TAP_TO_PAY_DEEP_LINK:
            destinations.append(("tap to pay", "Take a card payment on this phone (a native screen)"))
        else:
            destinations.append(("lot scanning", "Point the camera at the room to find a lot (a native screen)"))
    return destinations


def app_deep_link_by_name(request, query):
    """The native destination a navigation request names outright, or None. Only the screen's own name
    counts, so the page catalog still answers everything else.
    """
    ql = (query or "").strip().lower()
    wants_ar = bool(_AR_NAME.match(ql))
    wants_tap_to_pay = bool(_TAP_TO_PAY_NAME.match(ql))
    if not (wants_ar or wants_tap_to_pay):
        return None
    # Same builder, so permission and auction checks still apply.
    for item in _app_deep_link_items(request, ql):
        is_tap_to_pay = item["url"] == TAP_TO_PAY_DEEP_LINK
        if is_tap_to_pay == wants_tap_to_pay:
            return item
    return None


def _auction_admin_items(request, auction, ended):
    items = [
        _item(
            "auction", f"View users — {auction.title}", auction.user_admin_link, "bi-people-fill", "Manage participants"
        )
    ]
    if not auction.is_online and not ended:
        items.append(
            _item(
                "auction",
                f"Set lot winners — {auction.title}",
                auction.set_lot_winners_link,
                "bi-calendar-check",
                "Record who won each lot",
            )
        )
    if not auction.is_online and auction.use_check_in_mode and _is_mobile(request):
        items.append(
            _item(
                "auction",
                f"Quick check-in — {auction.title}",
                reverse("auction_quick_check_in", kwargs={"slug": auction.slug}),
                "bi-qr-code-scan",
                "Scan members in as they arrive",
            )
        )
    if not auction.is_online:
        items.append(
            _item(
                "auction",
                f"Quick checkout — {auction.title}",
                reverse("auction_quick_checkout", kwargs={"slug": auction.slug}),
                "bi-bag-heart",
                "Handle payments and mark invoices paid",
            )
        )
    return items


def _auction_member_items(user, auction, tos):
    items = []
    if _member_can_add_lots(auction, tos):
        if _use_bulk_add_lots(auction):
            items.append(
                _item(
                    "auction",
                    f"Bulk add lots — {auction.title}",
                    reverse("bulk_add_lots_auto_for_myself", kwargs={"slug": auction.slug}),
                    "bi-card-list",
                    "Add several of your lots at once",
                )
            )
        else:
            items.append(
                _item(
                    "auction",
                    f"Add a lot — {auction.title}",
                    f"{reverse('new_lot')}?auction={auction.slug}",
                    "bi-plus-circle",
                    "Sell a lot in your most recent auction",
                )
            )
    # Check-in auctions: not yet checked in gets their membership card.
    if not auction.is_online and auction.use_check_in_mode and (tos is None or tos.checked_in is None):
        card = _membership_card_item(user, auction.club)
        if card:
            items.append(card)
    if _member_should_print_labels(auction, tos):
        items.append(
            _item(
                "auction",
                f"Print labels — {auction.title}",
                reverse("print_my_labels", kwargs={"slug": auction.slug}),
                "bi-printer",
                "Print labels for your lots",
            )
        )
    return items


def _auction_default_items(request, user, auction):
    """Defaults for the user's most recent auction, ordered by role and state."""
    # Pretty much over: only the invoice and the survey are worth offering.
    if auction.pretty_much_over:
        items = []
        invoice = (
            _ready_invoice(user, auction)
            or Invoice.objects.filter(auctiontos_user__user=user, auctiontos_user__auction=auction)
            .exclude(status="DRAFT")
            .first()
        )
        if invoice:
            items.append(_invoice_item(invoice, auction, "bi-bag", _invoice_status_label(invoice)))
        if wants_answer(_user_tos(user, auction)):
            items.append(
                _item("auction", f"How was {auction.title}?", survey_url(auction), "bi-emoji-smile", "Leave feedback")
            )
        return items

    items = []
    is_admin = auction.permission_check(user)
    ended = _auction_ended(auction)
    tos = _user_tos(user, auction)

    # An invoice for this auction comes first.
    ready_invoice = _ready_invoice(user, auction)
    if ready_invoice:
        items.append(_invoice_item(ready_invoice, auction, "bi-bag-check", _invoice_status_label(ready_invoice)))

    # View lots is always the first action.
    items.append(
        _item("auction", f"View lots — {auction.title}", auction.view_lot_link, "bi-grid", "Your most recent auction")
    )

    if is_admin:
        items += _auction_admin_items(request, auction, ended)
    else:
        items += _auction_member_items(user, auction, tos)
        # Ended, no ready invoice: link whatever invoice exists.
        if ended and not ready_invoice:
            invoice = (
                Invoice.objects.filter(auctiontos_user__user=user, auctiontos_user__auction=auction)
                .exclude(status="DRAFT")
                .first()
            )
            if invoice:
                items.append(_invoice_item(invoice, auction, "bi-bag", "View your invoice"))
    return items


def _club_default_items(user):
    """Club defaults for the palette club: membership and BAP by permission, else the club home page."""
    club = _palette_club(user)
    if not club:
        return []
    items = []
    if _can_manage_members(user, club):
        items.append(
            _item(
                "club",
                f"Members — {club.name}",
                reverse("club_admin", kwargs={"slug": club.slug}),
                "bi-people-fill",
                "Manage your club's members",
            )
        )
    if club.enable_breeder_award_program and _perm(user, club, "permission_manage_bap"):
        auction = _last_auction(user)
        if auction and auction.club_id == club.id:
            bap_url = _bap_url(club, auction)
        else:
            bap_url = reverse("club_bap", kwargs={"slug": club.slug})
        items.append(_item("club", f"BAP — {club.name}", bap_url, "bi-award", "Breeder Award Program"))
    if not items:
        # No management role: offer the club's home page.
        items.append(
            _item(
                "club",
                club.name,
                reverse("club_detail", kwargs={"slug": club.slug}),
                "bi-house",
                "Your club's home page",
            )
        )
    return items


#: Examples offered at once. Three is a hint; a list is a manual.
EXAMPLE_LIMIT = 3

#: Skills whose example makes no sense cold, before there is anything to undo or complain about.
_NO_EXAMPLE = frozenset({"undo_last", "request_feature", "set_my_auction", "set_my_club", "answer_question"})


def _example_items(request):
    """A few things this user could say, from the registry's own ``examples``.

    Nothing anywhere told anyone the box takes sentences, so nobody typed one. Clicking fills the
    input and stops: an example carries a made-up lot number, and running it on the spot would be a
    countdown card for somebody else's bidder. They edit it and press enter.

    Rotates daily so the same three don't become furniture.
    """
    from . import palette_actions, palette_assist

    user = request.user
    if not palette_assist.assist_enabled_for(user):
        return []
    phrases = []
    for action in palette_actions.actions_for(user):
        if action.mcp_only or action.lookup or action.name in _NO_EXAMPLE:
            continue
        phrases.extend((action.name, example) for example in action.examples)
    if not phrases:
        return []
    # Stable within a day and per user, so reopening the palette isn't a slot machine.
    seed = f"{getattr(user, 'pk', 0)}-{timezone.now():%Y-%m-%d}"
    shuffled = sorted(phrases, key=lambda pair: hashlib.md5(f"{seed}-{pair[0]}-{pair[1]}".encode()).hexdigest())  # noqa: S324
    seen_actions = set()
    items = []
    for name, phrase in shuffled:
        # One per skill, so three examples are three different things you can do.
        if name in seen_actions:
            continue
        seen_actions.add(name)
        items.append(_item("example", phrase, "", "bi-chat-square-text"))
        if len(items) >= EXAMPLE_LIMIT:
            break
    return items


def _connect_ai_items(user):
    """The AI agents guide, until this person has an assistant connected."""
    from .help_guides import GUIDES
    from .mcp.auth import connected_apps

    if not user.is_authenticated or any(app["live"] for app in connected_apps(user)):
        return []
    url = GUIDES["ai-agents"].url + "#connect"
    return [_item("page", "Connect an AI assistant", url, "bi-robot", "Claude, ChatGPT or Grok")]


#: Pages whose own verb opens the palette's list: the one thing people come to that page to do.
#: Extend it from ``palette_shortcut_candidates`` on ``/mcp/admin/``, whose ``actions_run`` says which
#: verbs people run through the palette most.
ADD_LOT_PAGES = {"auction_main", "auction_lot_list"}
MARK_PAID_PAGES = {"invoice_by_pk"}


def page_verb_items(request, path):
    """The verb of the page the palette was opened on: "Add a lot" where people sell, "mark this invoice
    paid" on an unpaid invoice its auction's admin is looking at. Empty anywhere else.

    "Add a lot" is a link: it never acts on its own. "Mark paid" fills the box and stops, like an
    example, so the countdown card is still what writes.
    """
    from django.urls import Resolver404, resolve

    user = request.user
    if not getattr(user, "is_authenticated", False) or not isinstance(path, str) or not path.startswith("/"):
        return []
    try:
        match = resolve(path.split("?")[0].split("#")[0][:500])
    except (Resolver404, Exception):  # noqa: BLE001 - a bad path is never worth an error
        return []
    page = match.url_name or ""
    if page == "selling":
        return [_item("page", row["title"], row["url"], row["icon"], row["description"]) for row in _t_add_lot(user)]
    if page in ADD_LOT_PAGES and match.kwargs.get("slug"):
        auction = _joined_auctions(user).filter(slug=match.kwargs["slug"]).first()
        if not auction or _use_bulk_add_lots(auction):
            return []
        if not _member_can_add_lots(auction, _user_tos(user, auction)):
            return []
        return [
            _item(
                "page",
                "Add a lot",
                f"{reverse('new_lot')}?auction={auction.slug}",
                "bi-plus-circle",
                auction.title,
            )
        ]
    if page in MARK_PAID_PAGES and match.kwargs.get("pk"):
        from . import palette_assist

        invoice = Invoice.objects.filter(pk=match.kwargs["pk"]).select_related("auction", "auctiontos_user").first()
        if (
            not invoice
            or not invoice.auction_id
            or not invoice.auctiontos_user_id
            or invoice.status == "PAID"
            or not invoice.auction.permission_check(user)
            or not palette_assist.assist_enabled_for(user)
            or palette_assist.writes_locked(
                user, palette_assist.may_write_here(user, False, {"auction": invoice.auction.slug})
            )
        ):
            return []
        # Named by bidder number, the way the desk says it; the page context supplies the auction.
        bidder = invoice.auctiontos_user.bidder_number
        if not bidder:
            return []
        return [_item("example", f"mark bidder {bidder} paid", "", "bi-cash-coin")]
    return []


def default_items(request, *, app_deep_links=True, path=""):
    """Groups shown when the palette opens with no query."""
    user = request.user
    groups = []
    verbs = page_verb_items(request, path)
    if verbs:
        groups.append({"label": "On this page", "items": verbs})
    primary = []
    auction = _last_auction(user)
    if auction:
        primary += _auction_default_items(request, user, auction)
    # Right after that auction's rows.
    if app_deep_links:
        primary += _app_deep_link_items(request)
    primary += _connect_ai_items(user)
    primary += _club_default_items(user)
    next_auction = (
        Auction.objects.filter(
            club__members__user=user,
            club__members__is_deleted=False,
            date_start__gte=timezone.now(),
            is_deleted=False,
        )
        .order_by("date_start")
        .distinct()
        .first()
    )
    if next_auction:
        primary.append(
            _item(
                "auction",
                f"Upcoming: {next_auction.title}",
                next_auction.get_absolute_url(),
                "bi-calendar-event",
                "Next auction from your clubs",
            )
        )
    try:
        userdata = user.userdata
        if not (userdata.address and userdata.phone_number):
            primary.append(
                _item(
                    "page",
                    "Add your contact info",
                    reverse("contact_info"),
                    "bi-telephone-fill",
                    "Complete your address and phone number",
                )
            )
    except AttributeError:
        pass
    if primary:
        groups.append({"label": "Pick up where you left off", "items": primary})

    examples = _example_items(request)
    if examples:
        groups.append({"label": "Try saying", "items": examples})

    recent = []
    seen = set()
    for entry in CommandPaletteSearch.objects.filter(user=user).exclude(search="").order_by("-createdon")[:30]:
        key = entry.search.strip().lower()
        if key and key not in seen:
            seen.add(key)
            recent.append(_item("search", entry.search, "", "bi-clock-history"))
        if len(recent) >= RECENT_SEARCH_LIMIT:
            break
    if recent:
        groups.append({"label": "Recent searches", "items": recent})
    return groups


def search(request, q, *, app_deep_links=True, path=""):
    """Grouped results for a query, or defaults when empty. ``app_deep_links=False`` omits the native
    destinations for clients that add their own.
    """
    user = request.user
    q = (q or "").strip()
    if not q:
        return default_items(request, app_deep_links=app_deep_links, path=path)
    groups = []
    ql = q.lower()

    whole, part, spoke = _page_items(user, ql)
    # A curated row holding the whole query wins; the catalog's page naming every word beats one
    # matching only a word of it ("bap" in "bap rules").
    page_items = (
        (_app_deep_link_items(request, ql) if app_deep_links else [])
        + whole
        + ([] if spoke else _route_items(request, q))
        + part
        + _auction_field_items(user, q)
        + _user_pref_field_items(user, q)
        + _club_settings_field_items(user, q)
    )
    if page_items:
        # De-dupe by URL.
        seen_urls = set()
        deduped = []
        for item in page_items:
            if item["url"] in seen_urls:
                continue
            seen_urls.add(item["url"])
            deduped.append(item)
        groups.append({"label": "Go to", "items": deduped[:PAGE_LIMIT]})

    card_items = _membership_card_search_items(user, q)
    if card_items:
        groups.append({"label": "Membership card", "items": card_items})

    # The exact title finds an auction they're in even unlisted, as naming it would.
    auctions = (
        (_listed(_visible_auctions(user), user) | _visible_auctions(user).filter(title__iexact=q))
        .filter(Q(title__icontains=q) | Q(club__name__icontains=q))
        .select_related("club")
        .distinct()
    )
    auctions = auctions.order_by("-date_posted")[:RESULT_LIMIT]
    auction_items = [
        _item("auction", a.title, a.get_absolute_url(), "bi-hammer", a.club.name if a.club else "", a.pk)
        for a in auctions
    ]
    if auction_items:
        groups.append({"label": "Auctions", "items": auction_items})

    lots = (
        Lot.objects.exclude(is_deleted=True)
        .exclude(auction__is_deleted=True)
        .filter(
            Q(auction__in=_listed(_joined_auctions(user), user))
            | Q(user=user, auction__in=_joined_auctions(user))
            | Q(auctiontos_winner__user=user)
        )
        .filter(Q(lot_name__icontains=q) | Q(summernote_description__icontains=q))
        .select_related("auction")
        .order_by("-date_posted")[:RESULT_LIMIT]
    )
    lot_items = [
        _item("lot", lot.lot_name, lot.get_absolute_url(), "bi-tag", lot.auction.title if lot.auction else "", lot.pk)
        for lot in lots
    ]
    if lot_items:
        groups.append({"label": "Lots", "items": lot_items})

    clubs = (
        Club.objects.listed()
        .filter(Q(name__icontains=q) | Q(abbreviation__icontains=q))
        .order_by("name")[:RESULT_LIMIT]
    )
    club_items = [
        _item("club", c.name, reverse("club_detail", kwargs={"slug": c.slug}), "bi-people", c.abbreviation or "", c.pk)
        for c in clubs
    ]
    if club_items:
        groups.append({"label": "Clubs", "items": club_items})

    member_items = _member_search_items(user, q)
    if member_items:
        groups.append({"label": "Club members", "items": member_items})

    tos_items = _auctiontos_search_items(user, q)
    if tos_items:
        groups.append({"label": "Auction users", "items": tos_items})

    return groups


def with_ask_ai(groups, q, user, path=""):
    """``groups`` with the typed search offered as a question on ``/ai/``, filled in but not sent.

    ``path`` is the page the palette is open on, carried along as ``from`` so "this auction" still
    means something once they are on ``/ai/`` (:func:`auctions.ai_page.came_from`).

    Only the web palette's search-as-you-type adds it: inside :func:`search` it would match every
    query, so the assist's "obvious match" and fallbacks would always find something, and the app
    would get an item type it doesn't draw.
    """
    from .palette_assist import assist_enabled_for

    q = (q or "").strip()
    if not q or not assist_enabled_for(user):
        return groups
    from .ai_page import came_from

    asked = {"q": q}
    if came_from(path):
        asked["from"] = came_from(path)
    url = reverse("ai") + "?" + urlencode(asked)
    return [*groups, {"label": "Ask AI", "items": [_item("ai", q, url, "bi-robot", "Ask the site's AI")]}]


def log_search(user, *, search_id=None, search="", result=None, result_type="", result_url="", result_object_id=None):
    """Upsert the user's CommandPaletteSearch row (one per search session) and return its id. ``result``
    is clicked, abandoned or bounce; a clicked page shortcut also bumps its hit counter.
    """
    valid_results = dict(CommandPaletteSearch.RESULT_CHOICES)
    if result not in valid_results:
        result = CommandPaletteSearch.RESULT_PENDING

    obj = None
    if search_id:
        obj = CommandPaletteSearch.objects.filter(pk=search_id, user=user).first()
    if obj is None:
        obj = CommandPaletteSearch(user=user)
    if search:
        obj.search = search[:600]
    obj.result = result
    obj.result_type = (result_type or "")[:50]
    obj.result_url = (result_url or "")[:500]
    obj.result_object_id = result_object_id
    obj.save()

    if result == CommandPaletteSearch.RESULT_CLICKED and result_type == "page" and result_object_id:
        CommandPalettePage.objects.filter(pk=result_object_id).update(hits=F("hits") + 1)
    return obj.pk
