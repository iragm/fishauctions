from urllib.parse import urlencode

from django import template
from django.urls import reverse

register = template.Library()


@register.simple_tag(takes_context=True)
def club_sidebar_shown(context):
    """Whether the page draws the club sidebar: whenever the view allows it, except on the club's own
    website, where the same links are under Club tools in its menu (``club_sites.club_tools``)."""
    view = context.get("view")
    if not getattr(view, "club_sidebar_can_view", False):
        return False
    chrome = context.get("club_chrome")
    request = context.get("request")
    club = getattr(view, "club_sidebar_club", None)
    if getattr(view, "auction", None) is not None:
        # An auction page's sidebar holds that auction's own links (Add user, Rules, Paddles...), for its
        # admins, who may hold no club permission at all: it stays.
        return True
    if chrome and not getattr(view, "club_sidebar_on_club_site", True):
        # A page with its own links (a member's card), in the club website's header and footer.
        return False
    if chrome and chrome.get("tools") and not getattr(request, "is_mobile_app", False):
        return getattr(club, "pk", None) != chrome["club"].pk
    return True


@register.inclusion_tag("club_sidebar.html", takes_context=True)
def club_sidebar(context):
    """Render the club navigation sidebar.

    Driven entirely off the current view: ``view.club_sidebar_can_view`` decides whether to render at
    all, ``view.club_sidebar_club`` is the club, and ``view.auction`` (when present) is the in-context
    auction. Club-level sub-links are gated with the same permissions the old club_ribbon used.
    """
    # Lazy import: avoids a circular import at module load (views imports heavily).
    from auctions.documents.search import can_use_library
    from auctions.views import check_club_permission
    from auctions.views.base import can_view_club_members

    view = context.get("view")
    request = context.get("request")
    user = getattr(request, "user", None)

    can_view = bool(getattr(view, "club_sidebar_can_view", False))
    club = getattr(view, "club_sidebar_club", None)
    if not can_view or not club:
        return {"can_view": False}

    auction = getattr(view, "auction", None)
    # The auction whose admin links populate the sidebar's auction section.
    sidebar_auction = auction or club.current_auction

    def perm(name):
        return check_club_permission(user, club, name)

    can_access_admin = perm("permission_admin") or perm("permission_view")
    can_edit_settings = perm("permission_edit_club")
    can_manage_bap = perm("permission_manage_bap")
    can_manage_money = perm("permission_money") or perm("permission_edit_club")
    can_manage_auctions = perm("permission_admin") or perm("permission_manage_auctions")
    # Donation tracking holds third-party contact details and sends mail in the club's name, so it
    # has its own permission rather than riding on member management. perm() grants everything to
    # permission_admin, which is why admin isn't named here.
    can_manage_donations = perm("permission_manage_donations")
    # Announcements have their own permission: one goes straight to Discord, to members' phones and
    # to the club's mailing list with nobody in between, which is a bigger blast radius than adding
    # an event to the calendar and not something to hand out with auction management.
    can_send_announcements = perm("permission_send_announcements")

    # In managed/check-in mode the auction's participant list is the member list,
    # so "Members" points at the enhanced auction users table (single entry).
    members_through_auction = bool(auction and auction.is_club_managed)
    # Whoever the member list itself lets in, not only club admins: someone who runs the club's auctions
    # reaches the sidebar on an auction page, and in a club auction that doesn't manage people through
    # the club this link is their only way to the members.
    can_view_members = can_view_club_members(user, club)

    active_tab = getattr(view, "active_tab", None)
    setup_tabs = {
        "setup",
        "edit",
        "membership",
        "email_settings",
        "bap_settings",
        "discord",
        "google_calendar",
        "mailchimp",
        "brevo",
        "api_keys",
        "donation_settings",
        "website_integration",
        "site",
        "domain",
    }

    bap_lots_base = reverse("club_bap_lots", kwargs={"slug": club.slug})
    if sidebar_auction:
        bap_url = bap_lots_base + "?" + urlencode({"query": f"auction:{sidebar_auction.slug} pending"})
    else:
        bap_url = bap_lots_base

    return {
        "can_view": True,
        "club": club,
        "auction": auction,
        # Open on an auction page, collapsed on the club's own pages: the auction block is one click away.
        "auction_block_open": bool(auction),
        "sidebar_auction": sidebar_auction,
        "members_through_auction": members_through_auction,
        "can_access_admin": can_access_admin,
        "can_view_members": can_view_members,
        "can_edit_settings": can_edit_settings,
        "can_manage_bap": can_manage_bap,
        "can_manage_money": can_manage_money,
        "can_manage_auctions": can_manage_auctions,
        "active_tab": active_tab,
        "setup_active": active_tab in setup_tabs,
        "bap_url": bap_url,
        "show_donation_tracking": club.enable_donation_tracking and can_manage_donations,
        "show_announcements": can_send_announcements,
        "show_library": can_use_library(user),
        # The website sits under Setup for those who have Setup; someone who may only edit the website
        # gets it in the sidebar, since Setup isn't theirs.
        "show_website_link": club.site_enabled and not can_edit_settings and perm("permission_edit_website"),
    }
