"""Every named URL, as a :class:`Route` the palette assistant can reach or an :data:`EXCLUDED` entry
with a reason.

``test_palette_routes.py`` walks the URLconf and fails on a name in neither table. One navigation
skill (``go_to_page``) uses this catalog rather than one tool per URL; :func:`catalog_for_prompt`
lists every destination in the prompt.

A route's ``scope`` says where URL parameters come from; this module resolves them (through
``_joined_auctions`` for auctions), never the model. ``admin`` is a pre-filter for better errors,
not security: every view checks its own permissions.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from django.db.models import Q
from django.urls import NoReverseMatch, Resolver404, get_resolver, resolve, reverse

logger = logging.getLogger(__name__)

# --- scopes ------------------------------------------------------------------

SCOPE_NONE = ""
SCOPE_AUCTION = "auction"
SCOPE_AUCTION_BIDDER = "auction_bidder"
SCOPE_AUCTION_USERNAME = "auction_username"
SCOPE_CLUB = "club"
SCOPE_CLUB_TAB = "club_tab"
SCOPE_LOT = "lot"
SCOPE_INVOICE = "invoice"
SCOPE_LOCATION = "location"
SCOPE_MEMBER = "member"
SCOPE_USER = "user"
SCOPE_SPEAKER = "speaker"

# Which permission a route needs before it's worth offering.
ADMIN_NONE = ""
ADMIN_AUCTION = "auction"
ADMIN_CLUB = "club"
ADMIN_SUPERUSER = "superuser"


@dataclass(frozen=True)
class Route:
    """One navigable page. ``key`` is the URL name, which is what the model sends back."""

    key: str
    label: str
    section: str
    scope: str = SCOPE_NONE
    admin: str = ADMIN_NONE
    keywords: tuple[str, ...] = ()
    #: Fixed kwargs for reverse() for parameters that aren't user-facing.
    fixed: dict[str, Any] = field(default_factory=dict)
    #: The kwarg name for the scope's object when a URL spells it differently.
    param: str = ""
    #: ``f(user) -> bool`` for a page only some accounts have. Unlike ``admin``, this one is enforced:
    #: the page is left out of the catalog and :func:`resolve_route` won't open it.
    gate: Callable[[Any], bool] | None = None

    @property
    def search_text(self) -> str:
        return " ".join([self.label, self.key.replace("_", " "), *self.keywords]).lower()


def _r(key, label, section, scope=SCOPE_NONE, admin=ADMIN_NONE, keywords=(), fixed=None, param="", gate=None):
    return Route(
        key=key,
        label=label,
        section=section,
        scope=scope,
        admin=admin,
        keywords=tuple(keywords),
        fixed=dict(fixed or {}),
        param=param,
        gate=gate,
    )


def _play_closed_test(user) -> bool:
    """The Android app is in Google Play's closed test, which is open to anyone who joins."""
    from django.conf import settings

    return bool(settings.PLAY_TESTERS_GROUP_URL and not settings.PLAY_STORE_URL)


def _has_ai_page(user) -> bool:
    from .palette_assist import assist_enabled_for

    return assist_enabled_for(user)


def _has_club_site(user) -> bool:
    """A club of theirs has its website turned on (``auctions/club_sites.py``)."""
    from .models import ClubMember

    if not getattr(user, "is_authenticated", False):
        return False
    return ClubMember.objects.filter(user=user, is_deleted=False, club__site_enabled=True).exists()


def _has_library(user) -> bool:
    from .documents.search import can_use_library

    return can_use_library(user)


# --- the catalog -------------------------------------------------------------
#
# Grouped by section; the headings do most of the narrowing in the prompt.

ROUTE_LIST: list[Route] = [
    # --- Browsing ---
    _r("home", "Home page", "Browsing", keywords=["front page", "start"]),
    _r("allLots", "Browse all lots for sale", "Browsing", keywords=["lots", "shop", "buy", "search lots"]),
    _r("auctions", "Browse all auctions", "Browsing", keywords=["upcoming auctions", "find an auction"]),
    _r("all_auctions", "Browse all auctions (full list)", "Browsing", keywords=["every auction"]),
    _r(
        "clubs",
        "Find a fish club",
        "Browsing",
        keywords=["club map", "find a club near me", "clubs near me", "aquarium society", "club list"],
    ),
    _r(
        "club_add",
        "Add your club",
        "Browsing",
        keywords=["add my club", "list my club", "my club isn't on the map", "register a club"],
    ),
    _r("leaderboard", "Leaderboard", "Browsing", keywords=["top sellers", "rankings"]),
    _r("my_last_auction_lots", "Lots in my most recent auction", "Browsing", keywords=["lots near me"]),
    _r("user_lots", "Lots grouped by seller", "Browsing", keywords=["sellers", "who is selling"]),
    _r("userpage", "A seller's public page", "Browsing", scope=SCOPE_USER, keywords=["store", "profile", "user page"]),
    _r(
        "speaker_list",
        "Speaker directory",
        "Browsing",
        keywords=["speakers", "find a speaker", "who can speak at our meeting", "programs", "talks"],
    ),
    _r(
        "speaker_detail",
        "A speaker's page",
        "Browsing",
        scope=SCOPE_SPEAKER,
        keywords=["speaker", "presenter", "who is"],
    ),
    _r(
        "speaker_add",
        "Add a speaker to the directory",
        "Browsing",
        keywords=["new speaker", "add a presenter", "add a program"],
    ),
    _r(
        "speaker_add_self",
        "Add yourself to the speaker directory",
        "Browsing",
        keywords=["i give talks", "list me as a speaker", "my speaker profile", "become a speaker"],
    ),
    _r(
        "help",
        "Help guides",
        "Browsing",
        keywords=[
            "help",
            "how do i",
            "how does this work",
            "guide",
            "instructions",
            "tutorial",
            "about",
            "what is this",
        ],
    ),
    _r("faq", "Frequently asked questions", "Browsing", keywords=["faq", "questions"]),
    _r(
        "offline",
        "Emergency page for when the site is down",
        "Browsing",
        keywords=["offline", "site is down", "no internet", "outage", "emergency", "site not loading"],
    ),
    _r("tos", "Terms of service", "Browsing", keywords=["terms", "user agreement", "rules of the site"]),
    _r("privacy_policy", "Privacy policy", "Browsing", keywords=["privacy", "data"]),
    _r(
        "android_testers",
        "Test the Android app",
        "Browsing",
        keywords=["android", "beta", "google play", "tester", "get the app"],
        gate=_play_closed_test,
    ),
    _r(
        "dmca",
        "Copyright and DMCA policy",
        "Browsing",
        keywords=["dmca", "copyright", "takedown", "designated agent", "my photo was stolen"],
    ),
    _r(
        "dmca_notice",
        "Send a copyright takedown notice",
        "Browsing",
        keywords=["dmca notice", "report copyright infringement", "someone used my photo"],
    ),
    _r(
        "support",
        "Help and support",
        "Browsing",
        keywords=[
            "support",
            "help",
            "get help",
            "contact",
            "email us",
            "ask a question",
            "tutorial",
            "video",
            "who runs this",
        ],
    ),
    _r(
        "feature_requests",
        "Report a bug or request a feature",
        "Browsing",
        keywords=["bug report", "report a bug", "feature request", "suggest", "my requests", "github issue"],
    ),
    # --- My stuff ---
    _r("selling", "Lots I am selling", "My stuff", keywords=["my lots", "what am i selling"]),
    _r("watched", "Lots I am watching", "My stuff", keywords=["watchlist", "watched", "saved lots"]),
    _r("won_lots", "Lots I won", "My stuff", keywords=["bought", "purchases", "what did i win"]),
    _r("my_bids", "My bids", "My stuff", keywords=["bids i placed", "bidding history"]),
    _r(
        "feedback",
        "Leave feedback on lots I bought and sold",
        "My stuff",
        keywords=["rate a seller", "rate a buyer", "review", "positive", "negative"],
    ),
    _r("my_invoices", "My invoices", "My stuff", keywords=["invoice", "what do i owe", "bill", "receipt"]),
    _r("invoice_by_pk", "One specific invoice", "My stuff", scope=SCOPE_INVOICE, keywords=["invoice"]),
    _r("new_lot", "Add a single lot", "My stuff", keywords=["sell something", "list an item", "new lot"]),
    _r(
        "messages",
        "Chat notification setup: the lots I get message notifications for",
        "My stuff",
        keywords=["messages", "chat", "notifications", "follow a lot", "unsubscribe from a lot"],
    ),
    _r("my_lot_report", "Download my lots as a spreadsheet", "My stuff", keywords=["csv", "export my lots"]),
    _r(
        "my_won_lot_csv",
        "Download my buying dashboard as a spreadsheet",
        "My stuff",
        keywords=["csv", "export purchases"],
    ),
    _r("lot_by_pk", "A specific lot's page", "My stuff", scope=SCOPE_LOT, keywords=["view lot", "open lot"]),
    _r(
        "report_lot",
        "Report a problem with a lot",
        "My stuff",
        scope=SCOPE_LOT,
        keywords=["report", "flag", "scam", "offensive", "shouldn't be sold"],
    ),
    _r("edit_lot", "Edit a lot", "My stuff", scope=SCOPE_LOT, keywords=["change lot", "fix lot", "update lot"]),
    _r("delete_lot", "Delete a lot", "My stuff", scope=SCOPE_LOT, keywords=["remove lot", "cancel lot"]),
    _r(
        "add_image",
        "Add a photo to a lot",
        "My stuff",
        scope=SCOPE_LOT,
        keywords=["picture", "photo", "image"],
        param="lot",
    ),
    _r(
        "single_lot_label", "Print one lot's label", "My stuff", scope=SCOPE_LOT, keywords=["label", "print", "sticker"]
    ),
    _r("lot_by_pk_qr", "QR code for a lot", "My stuff", scope=SCOPE_LOT, keywords=["qr", "barcode"]),
    # --- Account ---
    _r("account", "My account", "Account", keywords=["profile", "settings", "my account"]),
    _r(
        "account_setup",
        "Account setup (lands on the page you were last on)",
        "Account",
        keywords=["account setup", "settings", "my settings", "account menu"],
    ),
    _r("preferences", "Display and privacy preferences", "Account", keywords=["settings", "units", "currency"]),
    _r(
        "notification_preferences",
        "Email and push notification settings",
        "Account",
        keywords=["notifications", "emails", "opt out", "unsubscribe", "stop emailing me", "push"],
    ),
    _r("contact_info", "My contact details and address", "Account", keywords=["address", "phone", "location"]),
    _r("change_username", "Change my username", "Account", keywords=["username", "rename"]),
    _r("ignore_categories", "Categories to hide", "Account", keywords=["ignore", "hide categories", "mute"]),
    _r("printing", "Label printing preferences", "Account", keywords=["printer", "label size", "thermal"]),
    _r(
        "library",
        "The library: club articles, breeder reports and documents",
        "Account",
        keywords=["documents", "articles", "newsletters", "bap reports", "archive"],
        gate=_has_library,
    ),
    _r(
        "library_add",
        "Add articles to the library",
        "Account",
        keywords=["upload a document", "add an article", "scan", "newsletter"],
        gate=_has_library,
    ),
    _r(
        "library_search",
        "Ask the library a question",
        "Account",
        keywords=["search the library", "find an article", "bap report about"],
        gate=_has_library,
    ),
    _r(
        "ai",
        "Ask AI a question",
        "Account",
        keywords=["ai", "ask ai", "chat", "question", "assistant"],
        gate=_has_ai_page,
    ),
    _r(
        "user_api_keys",
        "Connect Claude or another AI assistant",
        "Account",
        keywords=["api key", "mcp", "claude", "connect an assistant", "token", "ai agent"],
    ),
    _r(
        "account_data_export",
        "Download everything this site knows about me",
        "Account",
        keywords=["export my data", "download my data", "copy of my data", "what do you know about me", "gdpr"],
    ),
    _r(
        "account_merge",
        "Merge two of my accounts into one",
        "Account",
        keywords=["merge accounts", "duplicate account", "two accounts", "combine accounts", "second account"],
    ),
    _r(
        "account_change_password",
        "Change or set my password",
        "Account",
        keywords=["password", "set a password", "new password", "lost my email"],
    ),
    _r("account_delete", "Delete my account", "Account", keywords=["close account", "delete me", "gdpr"]),
    _r("paypal_seller", "My PayPal payout settings", "Account", keywords=["paypal", "get paid", "payout"]),
    _r("paypal_connect", "Connect PayPal", "Account", keywords=["link paypal", "set up paypal"]),
    _r("paypal_seller_delete", "Disconnect PayPal", "Account", keywords=["unlink paypal", "remove paypal"]),
    _r("square_seller", "My Square payout settings", "Account", keywords=["square", "card reader", "tap to pay"]),
    _r("square_connect", "Connect Square", "Account", keywords=["link square", "set up square"]),
    _r("square_seller_delete", "Disconnect Square", "Account", keywords=["unlink square", "remove square"]),
    # --- In an auction (anyone) ---
    _r("auction_main", "An auction's front page", "Auction", scope=SCOPE_AUCTION, keywords=["auction", "details"]),
    _r("auction_lot_list", "All lots in an auction", "Auction", scope=SCOPE_AUCTION, keywords=["lots", "catalog"]),
    _r("my_auction_invoice", "My invoice for an auction", "Auction", scope=SCOPE_AUCTION, keywords=["invoice", "owe"]),
    _r("auction_help", "Auction help and rules", "Auction", scope=SCOPE_AUCTION, keywords=["rules", "how it works"]),
    _r("auction_chat", "Auction chat", "Auction", scope=SCOPE_AUCTION, keywords=["chat", "questions", "messages"]),
    _r("auction_stats", "Auction statistics", "Auction", scope=SCOPE_AUCTION, keywords=["stats", "numbers", "charts"]),
    _r(
        "auction_survey",
        "Say how an auction went",
        "Auction",
        scope=SCOPE_AUCTION,
        keywords=["survey", "feedback on the auction", "how was it", "rate the auction"],
    ),
    _r("auction_lot_map", "Map of where lots are", "Auction", scope=SCOPE_AUCTION, keywords=["map", "tables", "where"]),
    _r("auction_volunteers", "Volunteer for a job", "Auction", scope=SCOPE_AUCTION, keywords=["volunteer", "help out"]),
    _r("auction_door_prizes", "Door prizes", "Auction", scope=SCOPE_AUCTION, keywords=["raffle", "prizes", "giveaway"]),
    _r(
        "auction_self_check_in", "Check myself in", "Auction", scope=SCOPE_AUCTION, keywords=["self check in", "arrive"]
    ),
    _r(
        "print_my_labels",
        "Print my labels for an auction",
        "Auction",
        scope=SCOPE_AUCTION,
        keywords=["labels", "print", "stickers"],
    ),
    _r(
        "print_my_unprinted_labels",
        "Print only my labels that haven't been printed",
        "Auction",
        scope=SCOPE_AUCTION,
        keywords=["unprinted", "new labels"],
    ),
    _r(
        "bulk_add_lots_for_myself",
        "Add several of my own lots at once",
        "Auction",
        scope=SCOPE_AUCTION,
        keywords=["bulk add", "add lots", "many lots"],
    ),
    _r(
        "bulk_add_lots_auto_for_myself",
        "Add my lots with automatic photos",
        "Auction",
        scope=SCOPE_AUCTION,
        keywords=["bulk add auto", "add lots with pictures"],
    ),
    _r("auction_confirm", "Confirm joining an auction", "Auction", keywords=["join auction", "sign up", "agree"]),
    _r("lot_list", "Download an auction's lot list", "Auction", scope=SCOPE_AUCTION, keywords=["csv", "export lots"]),
    # --- Running an auction (admins) ---
    _r("create_auction", "Create a new auction", "Running an auction", keywords=["new auction", "start an auction"]),
    _r(
        "edit_auction",
        "Auction settings",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["settings", "edit auction", "configure", "change the date", "rules"],
    ),
    _r(
        "auction_survey_results",
        "What people said about an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["survey results", "auction feedback", "reviews", "what did people think"],
    ),
    _r(
        "edit_auction_custom_fields",
        "Auction custom fields",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["custom field", "extra field", "dropdown"],
    ),
    _r(
        "auction_tos_list",
        "People in an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["users", "bidders", "participants", "who is coming"],
    ),
    _r(
        "auction_logistics",
        "Pickup logistics for an online auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["logistics", "pickup list", "who is picking up", "cross off", "second pickup"],
    ),
    _r(
        "auction_invoices",
        "All invoices for an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["invoices", "who owes", "payments"],
    ),
    _r(
        "auction_lot_winners_dynamic",
        "Record sales as the auctioneer calls them",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["set winners", "sell lots", "auctioneer", "sold"],
    ),
    _r(
        "auction_quick_checkout",
        "Check people out",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["checkout", "take payment", "cash out"],
    ),
    _r(
        "auction_quick_check_in",
        "Check people in",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["check in", "arrivals", "front desk"],
    ),
    _r(
        "auction_lot_queue",
        "Lot queue for the auctioneer",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["queue", "running order", "what's next"],
    ),
    _r(
        "auction_lot_queue_current_lot",
        "Current lot on a projector",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["kiosk", "projector", "display", "second screen", "fullscreen"],
    ),
    _r(
        "auction_printing",
        "Print labels for everyone",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["bulk printing", "all labels"],
    ),
    _r(
        "auction_printable_lot_list",
        "Printable list of every lot",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["lot list", "print lots", "paper list", "table numbers", "preview lots"],
    ),
    _r(
        "auction_paddles",
        "Print bidder paddles",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["paddles", "print paddles", "bidder cards", "bidder number cards", "reprint a paddle"],
    ),
    _r(
        "auction_printing_pdf",
        "Download everyone's labels as a PDF",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["pdf labels"],
    ),
    _r(
        "auction_label_config",
        "Label layout for an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["label setup", "label size", "printer setup"],
    ),
    _r(
        "bulk_add_users",
        "Add several people to an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["add users", "add bidders", "import people"],
    ),
    _r(
        "import_from_google_drive",
        "Import people from Google Drive",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["google sheet", "import", "drive"],
    ),
    _r(
        "sync_google_drive",
        "Re-sync people from Google Drive",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["resync", "google sheet"],
    ),
    _r(
        "import_lots_from_csv",
        "Import lots from a spreadsheet",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["csv", "import lots", "upload lots"],
    ),
    _r(
        "compose_email_to_users",
        "Email everyone in an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["email", "message everyone", "announcement"],
    ),
    _r(
        "auction_add_users_to_club",
        "Add auction attendees to the club",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["add to club", "make members"],
    ),
    _r(
        "user_list",
        "Auction report",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["report", "summary", "who came"],
    ),
    _r(
        "auction_pages",
        "Every admin page for an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["more", "menu", "all pages", "where is"],
    ),
    _r(
        "auction_history",
        "Auction change history",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["history", "audit", "who changed what"],
    ),
    _r(
        "auction_pickup_location",
        "Pickup locations",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["location", "venue", "where is it", "pickup"],
    ),
    _r(
        "create_auction_pickup_location",
        "Add a pickup location",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["new location", "add venue", "set the address"],
    ),
    _r(
        "auction_disable_bidding",
        "Stop bidding for everyone until they check in again",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["disable bidding", "block bidders"],
    ),
    _r(
        "auction_lot_map_clear",
        "Clear the lot map",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["reset map", "clear tables"],
    ),
    _r(
        "auction_voice_command_log",
        "Voice command log",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["voice", "speech log", "what did it hear"],
    ),
    _r(
        "auction_delete",
        "Delete an auction",
        "Running an auction",
        scope=SCOPE_AUCTION,
        admin=ADMIN_AUCTION,
        keywords=["delete auction", "cancel auction"],
    ),
    _r(
        "bulk_add_lots",
        "Add lots for one bidder",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["add lots for", "bulk add for bidder"],
    ),
    _r(
        "bulk_add_lots_auto",
        "Add lots for one bidder, with automatic photos",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["bulk add auto for bidder"],
    ),
    _r(
        "bulk_add_image",
        "Add photos for one bidder's lots",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["photos for bidder", "pictures"],
    ),
    _r(
        "print_labels_by_bidder_number",
        "Print one bidder's labels",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["labels for bidder", "print for"],
    ),
    _r(
        "print_unprinted_labels_by_bidder_number",
        "Print one bidder's unprinted labels",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["unprinted labels for bidder"],
    ),
    _r(
        "auction_no_show",
        "Deal with someone who didn't show up",
        "Running an auction",
        scope=SCOPE_AUCTION_BIDDER,
        admin=ADMIN_AUCTION,
        keywords=["no show", "didn't come", "absent"],
        param="tos",
    ),
    _r(
        "my_labels_by_username",
        "Print one user's labels",
        "Running an auction",
        scope=SCOPE_AUCTION_USERNAME,
        admin=ADMIN_AUCTION,
        keywords=["labels for user"],
    ),
    # --- Club ---
    _r("club_detail", "A club's page", "Club", scope=SCOPE_CLUB, keywords=["club", "club home"]),
    _r(
        "club_detail_tab",
        "A club's Breeder Award / culture pages",
        "Club",
        scope=SCOPE_CLUB_TAB,
        keywords=["bap", "hap", "culture", "my points", "breeder award", "bap leaderboard"],
    ),
    _r("club_membership_pay", "Pay or renew my club membership", "Club", scope=SCOPE_CLUB, keywords=["renew", "dues"]),
    _r("club_events_ical", "Club calendar feed", "Club", scope=SCOPE_CLUB, keywords=["calendar", "ics", "events"]),
    _r("club_events_embed", "Embeddable club events", "Club", scope=SCOPE_CLUB, keywords=["embed", "widget"]),
    _r(
        "club_past_events_embed",
        "Embeddable past club events",
        "Club",
        scope=SCOPE_CLUB,
        keywords=["embed", "widget", "past events", "history"],
    ),
    _r("bap_embed", "Embeddable Breeder Award list", "Club", scope=SCOPE_CLUB, keywords=["bap embed", "widget"]),
    _r(
        "club_announcements_embed",
        "Embeddable club announcements",
        "Club",
        scope=SCOPE_CLUB,
        keywords=["announcement embed", "widget", "news"],
    ),
    _r(
        "club_next_event_embed",
        "Embeddable next club event",
        "Club",
        scope=SCOPE_CLUB,
        keywords=["next event embed", "widget"],
    ),
    _r(
        "club_sponsors_embed",
        "Embeddable club sponsors",
        "Club",
        scope=SCOPE_CLUB,
        keywords=["sponsors embed", "donors", "widget"],
    ),
    _r(
        "club_auction_embed",
        "Embeddable current auction",
        "Club",
        scope=SCOPE_CLUB,
        keywords=["auction embed", "widget"],
    ),
    _r(
        "club_admin",
        "Club member list",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["members", "membership list", "who is a member"],
    ),
    _r(
        "club_setup",
        "Club setup checklist",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["setup", "getting started", "checklist"],
    ),
    _r(
        "club_announcements",
        "Send an announcement to a club",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["announcement", "tell members", "news", "broadcast"],
    ),
    _r(
        "club_website_integration",
        "Put club information on the club's own website",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["website", "embed", "widget", "wordpress", "snippet", "iframe"],
    ),
    _r(
        "club_edit",
        "Club settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["edit club", "club details", "logo"],
    ),
    _r(
        "club_membership_settings",
        "Membership settings and pricing",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["dues", "membership price", "renewal"],
    ),
    _r(
        "club_email_settings",
        "Club email settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["email", "sender", "from address"],
    ),
    _r(
        "club_donation_vendors",
        "Donation tracking",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["donations", "vendors", "sponsors", "raffle prizes", "who has donated", "ask for a donation"],
    ),
    _r(
        "club_donation_settings",
        "Donation tracking settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["turn on donations", "donation email", "donation settings"],
    ),
    _r(
        "club_link_payment_account",
        "Link a payment account to the club",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["payments", "paypal", "square", "take money"],
    ),
    _r(
        "club_paypal_credentials",
        "Club PayPal credentials",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["paypal keys", "paypal setup"],
    ),
    _r(
        "club_history",
        "Club change history",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["history", "audit log"],
    ),
    _r(
        "club_stats",
        "Club statistics",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["stats", "growth", "numbers"],
    ),
    _r(
        "club_member_map",
        "Map of club members",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["map", "where members live"],
    ),
    _r(
        "club_member_import",
        "Import members from a spreadsheet",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["csv import", "upload members"],
    ),
    _r(
        "club_member_export",
        "Download the member list",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["csv export", "download members"],
    ),
    _r(
        "club_treasurer_report",
        "Treasurer report",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["treasurer", "money", "accounts", "finances"],
    ),
    _r(
        "club_treasurer_report_export",
        "Download the treasurer report",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["export finances"],
    ),
    _r(
        "club_money_add",
        "Record money in or out",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["expense", "income", "add transaction"],
    ),
    _r(
        "club_money_balance",
        "Club balance",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["balance", "how much money"],
    ),
    _r(
        "club_bap",
        "Breeder Award admin",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["bap", "breeder award", "spawns"],
    ),
    _r(
        "club_bap_lots",
        "Breeder Award lots",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["bap lots", "award lots"],
    ),
    _r(
        "club_bap_settings",
        "Breeder Award settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["bap points", "award rules", "bap rules", "bap setup", "bap settings", "set up bap"],
    ),
    _r(
        "club_bap_import",
        "Import Breeder Award records",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["bap import", "upload awards"],
    ),
    _r(
        "club_barcode_labels",
        "Print membership barcodes",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["barcodes", "member cards", "scan", "paddle stickers"],
    ),
    _r(
        "club_barcode_labels_pdf",
        "Download membership barcodes as a PDF",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["barcode pdf"],
    ),
    _r(
        "club_site",
        "Club website",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["website", "site", "pages", "web page"],
        gate=_has_club_site,
    ),
    _r(
        "club_site_page_add",
        "Add a page to the club website",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["new page", "website page"],
        gate=_has_club_site,
    ),
    _r(
        "club_event_add",
        "Add a club event",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["event", "meeting", "add to calendar"],
    ),
    _r(
        "club_api_keys",
        "Club API keys",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["api", "integration", "token"],
    ),
    _r(
        "club_api_key_create",
        "Create a club API key",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["new api key"],
    ),
    _r(
        "club_mailchimp_config",
        "Mailchimp settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["mailchimp", "newsletter"],
    ),
    _r(
        "mailchimp_connect",
        "Connect Mailchimp",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["link mailchimp"],
    ),
    _r(
        "mailchimp_select_audience",
        "Choose a Mailchimp audience",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["mailchimp list"],
    ),
    _r(
        "mailchimp_sync_now",
        "Sync members to Mailchimp now",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["mailchimp sync"],
    ),
    _r(
        "mailchimp_disconnect",
        "Disconnect Mailchimp",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["unlink mailchimp"],
    ),
    _r(
        "club_brevo_config",
        "Brevo settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["brevo", "sendinblue", "newsletter"],
    ),
    _r("brevo_connect", "Connect Brevo", "Club admin", scope=SCOPE_CLUB, admin=ADMIN_CLUB, keywords=["link brevo"]),
    _r(
        "brevo_select_list",
        "Choose a Brevo list",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["brevo list"],
    ),
    _r(
        "brevo_sync_now",
        "Sync members to Brevo now",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["brevo sync"],
    ),
    _r(
        "brevo_disconnect",
        "Disconnect Brevo",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["unlink brevo"],
    ),
    _r(
        "club_google_calendar_config",
        "Google Calendar settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["google calendar", "calendar sync"],
    ),
    _r(
        "google_calendar_connect",
        "Connect Google Calendar",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["link google calendar"],
    ),
    _r(
        "google_calendar_sync_now",
        "Sync events to Google Calendar now",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["calendar sync"],
    ),
    _r(
        "google_calendar_disconnect",
        "Disconnect Google Calendar",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["unlink google calendar"],
    ),
    _r(
        "club_discord_config",
        "Discord settings",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["discord", "bot", "server"],
    ),
    _r(
        "club_discord_fetch_roles",
        "Refresh Discord roles",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["discord roles"],
    ),
    _r(
        "club_discord_send_join_message",
        "Post the Discord join message",
        "Club admin",
        scope=SCOPE_CLUB,
        admin=ADMIN_CLUB,
        keywords=["discord invite"],
    ),
    _r(
        "club_member_renew_page",
        "Set a member's expiry date",
        "Club admin",
        scope=SCOPE_MEMBER,
        admin=ADMIN_CLUB,
        keywords=["renew member", "extend membership", "expiry"],
    ),
    _r(
        "club_member_merge",
        "Merge two member records",
        "Club admin",
        scope=SCOPE_MEMBER,
        admin=ADMIN_CLUB,
        keywords=["merge", "duplicate member"],
    ),
    # --- Pickup locations ---
    _r(
        "edit_pickup",
        "Edit a pickup location",
        "Pickup locations",
        scope=SCOPE_LOCATION,
        admin=ADMIN_AUCTION,
        keywords=["edit location", "change venue"],
    ),
    _r(
        "delete_pickup",
        "Delete a pickup location",
        "Pickup locations",
        scope=SCOPE_LOCATION,
        admin=ADMIN_AUCTION,
        keywords=["remove location"],
    ),
    _r(
        "location_incoming",
        "Lots arriving at a location",
        "Pickup locations",
        scope=SCOPE_LOCATION,
        admin=ADMIN_AUCTION,
        keywords=["incoming lots", "drop off"],
    ),
    _r(
        "location_outgoing",
        "Lots leaving a location",
        "Pickup locations",
        scope=SCOPE_LOCATION,
        admin=ADMIN_AUCTION,
        keywords=["outgoing lots", "pick up"],
    ),
    # --- Site administration (superusers) ---
    _r(
        "admin_dashboard",
        "Site admin dashboard",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=["dashboard", "site stats"],
    ),
    _r(
        "agent_proposals",
        "Changes agents proposed",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=["proposals", "approve a change", "what the agent wants to change", "pending changes"],
    ),
    _r(
        "species_gaps",
        "Lots with no scientific name",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=[
            "species gaps",
            "missing species",
            "no scientific name",
            "unmatched lots",
            "species backlog",
        ],
    ),
    _r(
        "species_create",
        "Add a species or strain",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=["add species", "new species", "add a strain", "new strain", "cultivar", "add a fish"],
    ),
    _r(
        "species_name_create",
        "Add a common name to a species",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=["common name", "add a name", "name a species", "hobby name", "what people call it"],
    ),
    _r("admin_traffic", "Site traffic", "Site admin", admin=ADMIN_SUPERUSER, keywords=["traffic", "pageviews"]),
    _r("admin_referrers", "Where visitors come from", "Site admin", admin=ADMIN_SUPERUSER, keywords=["referrers"]),
    _r(
        "admin_unlinked_auctions",
        "Auctions with no club",
        "Site admin",
        admin=ADMIN_SUPERUSER,
        keywords=["unlinked auctions", "assign auction to club"],
    ),
    _r("admin_user_map", "Map of users", "Site admin", admin=ADMIN_SUPERUSER, keywords=["user map", "where users are"]),
    _r("admin_user_signups", "New signups", "Site admin", admin=ADMIN_SUPERUSER, keywords=["signups", "new users"]),
    _r("admin_error", "Trigger a test error", "Site admin", admin=ADMIN_SUPERUSER, keywords=["test error", "500"]),
    _r("all_my_users", "Marketing list", "Site admin", admin=ADMIN_SUPERUSER, keywords=["marketing", "everyone"]),
]

ROUTES: dict[str, Route] = {route.key: route for route in ROUTE_LIST}


# --- deliberately not navigable ----------------------------------------------
#
# Every non-destination must say why here. The audit test reads it.


def _user_sees_nec_speakers(user):
    """Whether this user holds any club permission in an NEC club. A copy of
    ``views.clubs_with_any_permission`` to avoid a circular import.
    """
    from .models import ClubMember

    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    permission_fields = [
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
    ]
    any_permission = Q()
    for field_name in permission_fields:
        any_permission |= Q(**{field_name: True})
    return ClubMember.objects.filter(any_permission, user=user, is_deleted=False, club__is_nec_club=True).exists()


_API = "JSON/HTMX endpoint that returns a fragment, not a page a person can be sent to."
_WEBHOOK = "Webhook. Called by another server, never by a person."
_CALLBACK = "OAuth callback. Only ever reached by a redirect back from the provider."
_AUTOCOMPLETE = "Autocomplete feed for a form widget."
_TOKEN = "Reached only from an emailed link containing a token the user can't be asked for."
_INFRA = "Infrastructure route with no user-facing page."
_MOBILE = "Handled inside the mobile app's own flow."
_DUPLICATE = "Same page as another entry in the catalog."
_ACTION_ONLY = "POST-only action; the palette has a real skill for this instead of navigating."

EXCLUDED: dict[str, str] = {
    "club_site_authorize": "Signs a browser in on a club's own website; reached only by a redirect from it.",
    "club_site_enable": "The owner's switch on the club page; enable_club_site on /mcp/admin/ for an agent.",
    "club_site_page_edit": "One page of a club website, opened from the website's page list; save_site_page for an agent.",
    "club_site_post_add": "Opened from the website page's News list; save_site_post for an agent.",
    "club_site_post_edit": "One news post, opened from the website page; save_site_post for an agent.",
    "club_site_officer_add": "Opened from the website page's Board list; save_site_officer for an agent.",
    "club_site_officer_edit": "One board member, opened from the website page; save_site_officer for an agent.",
    "club_site_link_add": "Opened from the website page's Menu links list; save_site_menu_link for an agent.",
    "club_site_link_edit": "One menu link, opened from the website page; save_site_menu_link for an agent.",
    "club-event-autocomplete": _AUTOCOMPLETE,
    "club_discord_go": "A link on a club's page and website that opens its Discord server, or its invite.",
    "discord_connect": "Sends a browser to Discord to check which servers it is in; reached only by a redirect.",
    "discord_callback": "Discord's redirect back after Connect with Discord; never opened by hand.",
    "club_current_auction": "A link a club puts on its website that always opens its current auction.",
    "club_next_event": "A link a club puts on its website that always opens its next event.",
    "club_site_address_check": "Answers the website address field as it is typed; nothing to open.",
    "club_site_dialog": "A small form opened by a pencil in edit mode on the club's own site.",
    "club_site_dialog_item": "A small form opened by a pencil in edit mode on the club's own site.",
    "club_site_forms": "Opened from the website page's Forms step; club_site lists a site's forms for an agent.",
    "club_site_import_progress": "What the import page polls to show its progress; nothing to open.",
    "club_site_picture": "Where the page editor uploads a picture; nothing to open.",
    "club_site_theme": "Opened from the website page's Theme row; set_club_site for an agent.",
    "club_site_pages": "Opened from the website page's Pages row; club_site lists a site's pages for an agent.",
    "club_site_posts": "Opened from the website page's News posts row; club_site lists a site's posts for an agent.",
    "club_site_sponsors": "Opened from the website page's Sponsors row.",
    "club_site_logo": "JSON save for the logo's size, dragged in edit mode on the club's own site.",
    "club_site_sponsor_add": "Opened from the website page's Sponsors step.",
    "club_site_import": "Opened from the website page's Import button; import_club_site for an agent.",
    "club_site_domains": "Opened from the website page's Domain button; add_site_domain for an agent.",
    "club_site_form_add": "Opened from the website page's Forms list; save_site_form for an agent.",
    "club_site_form_edit": "One website form, opened from the website page; save_site_form for an agent.",
    "club_site_form_answers": "One form's answers, opened from the website page; read_site_form_answers for an agent.",
    "club_site_sponsor_logo": "The logo upload beside each sponsor on the website page.",
    "club_site_page_inline": "JSON save for a page edited in place on the club's own site.",
    "club_site_order": "JSON save for the menu or board dragged into a new order.",
    "club_site_page_history": "One page's saved versions, opened from the website's page list; read_site_page lists them.",
    "blog_post": "The retired blog. Every old post's address redirects to the help section it moved to.",
    "add_to_calendar": "Needs a pickup location; the Add to calendar button sits next to each one on the auction page.",
    "auction_paddles_pdf": "Downloaded from Print bidder paddles, which first asks for plain paper in the printer.",
    # The library: one document's pages. search_documents and read_document answer with its link.
    "document_detail": "One library document; search_documents and read_document answer with its link.",
    "document_link": "The short address of one document, before its title was in it; redirects to document_detail.",
    "document_file": "A document's original file, served to someone who can see it; opened from its page.",
    "document_edit": "Editing one document is update_document, or one click from its page.",
    "document_reindex": "A button on one document's page.",
    "document_delete": "A button on one document's page; delete_document for an agent.",
    "document_feedback": "The report form on one document's page.",
    "lot_species_flag": "The species flag buttons on one lot's page; it answers with a fragment of that page.",
    "ai_ask": "The answer /ai/ loads into itself; not a page on its own.",
    "library_answer": "The written answer the library page loads into itself; not a page on its own.",
    "document_batch": "One batch of uploaded pages, reached from the library after uploading it.",
    "batch_page": "One scanned page as a picture, opened from the article it is part of.",
    "document_pictures": (
        "A signed link for one document's pictures; add_document and read_document hand it out, and its "
        "Pictures button opens it."
    ),
    "document_picture": "One picture from a document, shown on that document's page.",
    "promo": "Marketing for people who don't use the site yet; anyone who does is better served by the help.",
    "promo_nearby": "A strip the promo page fetches for itself; auctions_near_me answers the same question.",
    "help_guide": (
        "One help guide. search_help answers with a link to the section that holds the answer, which "
        "beats landing on the top of a guide, and the help index lists every guide."
    ),
    # The MCP endpoint and its authorization server
    "mcp": (
        "The Model Context Protocol endpoint. Another program's way in, authenticated by a bearer "
        "token rather than a person's session; there is nothing on it to look at."
    ),
    "mcp_admin": "The superusers' read-only MCP endpoint; the same answer as mcp.",
    # django-oauth-toolkit's URLs are namespaced and excused like allauth's; an entry would show up
    # as stale in the audit.
    # Account access requests: a POST from the account's own pages; the pages are in the catalog.
    "access_request": _ACTION_ONLY,
    # Speaker directory
    "invoice_adjustment_save": _API,
    "speaker_panel": _API,
    "speaker_tag": _API,
    "speaker_claim": "POST-only request made from a speaker's page; the page itself is the destination.",
    "speaker_comment": _API,
    "speaker_comment_delete": _API,
    "speaker_delete": _ACTION_ONLY,
    "speaker_edit": (
        "Editing a speaker is only open to whoever added them, and it is one click from that "
        "speaker's page, which the palette can already reach."
    ),
    # Autocomplete feeds
    "auctiontos-autocomplete": _AUTOCOMPLETE,
    "lot-autocomplete": _AUTOCOMPLETE,
    "auction-autocomplete": _AUTOCOMPLETE,
    "club-member-autocomplete": _AUTOCOMPLETE,
    "club-member-merge-autocomplete": _AUTOCOMPLETE,
    "category-autocomplete": _AUTOCOMPLETE,
    "species-autocomplete": _AUTOCOMPLETE,
    "clubmember_validation": _AUTOCOMPLETE,
    "auctiontos_validation": _AUTOCOMPLETE,
    "check_username": _AUTOCOMPLETE,
    "guess_category": _AUTOCOMPLETE,
    "get_auction_info": _API,
    "auction_page_action": "POST-only: the auction page's banner buttons. Nothing to look at.",
    "club_leave": "POST-only: the Leave club button beside your membership on the club page. Nothing to look at.",
    "auction_leave": "POST-only: the X next to Join on the auction page. Nothing to look at.",
    "reverify_email": (
        "Only for someone whose mail recently bounced, who reaches it from Join (and join_auction's error); "
        "anyone else is sent straight back."
    ),
    "reverify_email_confirm": "The link in the reverify email; it needs the signed token in that email.",
    # JSON / HTMX fragments
    "get_ad": _API,
    "click_ad": _API,
    "pageview": _API,
    "htmx_lot": _API,
    "lot_bid": _API,
    "lot_push_test": _API,
    "push_test": _API,
    "enable_notifications": _API,
    "lot_chat_subscribe": _API,
    "delete_auction_chat": _API,
    "auctionlotadmin": _API,
    "lot_bap_points": _API,
    # Page-view history modals: GET-only fragments; their host pages are in the catalog.
    "lot_page_view_history": _API,
    "my_lots_page_view_history": _API,
    "auction_custom_dropdown_options": _API,
    "auction_custom_random_options": _API,
    "auctiontosadmin": _API,
    "auctiontosdelete": _API,
    "auctiontosmemo": _API,
    "auction_check_in": _ACTION_ONLY,
    "auction_sample_data": "POST-only button on a test auction's own page; the banner there offers it.",
    "add_single_auctiontos_to_club": _API,
    "save_lot_ajax": _API,
    "auction_barcode_scan": _API,
    "auction_quick_checkout_htmx": _API,
    "auction_lot_queue_fullscreen": _API,
    "auction_lot_map_data": _API,
    "auction_logistics_mark": "The tap on a name on the logistics page, which crosses it off that pickup.",
    "auction_logistics_scan": "The logistics page's scanner, reading an invoice or lot code held up to the camera.",
    "auction_post_end_banner": _API,
    "auction_show_high_bidder": _API,
    "auto_image_available": _API,
    "species_suggestions": _AUTOCOMPLETE,
    "species_quick_create": _API,
    # Unlinked while new: a superuser reaches one from a lot's species name.
    "species_detail": "One species' public page, for search engines and people browsing; find_species and price_history answer the same questions.",
    "species_detail_slug": "One species' public page, with its name in the address; the same page as species_detail.",
    # Species gaps page buttons and the club API endpoint; the palette sends people to species_gaps.
    "species_cache_forget": _API,
    "species_gap_assign": _API,
    "species_gap_not_a_species": _API,
    "species_approve": _API,
    "species_rejection_delete": _API,
    "species_duplicate_dismiss": _API,
    "hide_ai_agent_banner": "The banner's own Not interested button; it hides that banner and is no page.",
    "species_merge": _API,
    "api_club_species_lookup": _API,
    "api_club_species_common_names": _API,
    "auction_no_show_dialog": _API,
    "lot_refund": _API,
    "lot_end_unsold": _ACTION_ONLY,
    "bulk_set_lots_won": _API,
    "auction_unsell_lot": _ACTION_ONLY,
    "auction_voice_interpret": (
        "The set-winners page posting what its microphone heard while an auction runs, to be read as a "
        "sale. Only that page has a microphone; a person saying who bought a lot uses set_lot_winner."
    ),
    "auction_voice_cloud_session": (
        "A short-lived OpenAI key for the set-winners page's microphone. It opens one listening session "
        "and is no use to anything without a microphone attached."
    ),
    "auction_enable_bidding_for_all": _API,
    "auction_invoices_ready": _API,
    "auction_invoices_paid": _API,
    "invoice_renewal_toggle": _API,
    "create_paypal_order": _API,
    "create_square_payment_link": _API,
    "clubmember_admin": _API,
    "clubmember_permissions": _API,
    "clubmember_discord": _API,
    "clubmember_create": _API,
    "club_member_renew": _API,
    "club_square_dues": _API,
    "club_member_membership_number": _API,
    "club_member_resend_card": _API,
    "club_member_delete": _API,
    "club_member_permanent_delete": _API,
    "club_member_reactivate": _API,
    "club_member_confirm": _API,
    "bapaward_create": _API,
    "bapaward_admin": _API,
    "bapaward_delete": _API,
    "club_bap_lot_category": _API,
    "club_bap_category_override_save": _API,
    "club_bap_category_override_delete": _API,
    "club_bap_genus_override_save": _API,
    "club_bap_genus_override_delete": _API,
    "club_api_key_detail": _API,
    "club_api_key_revoke": _API,
    "club_api_key_mapping_add": _API,
    "club_api_key_mapping_delete": _API,
    "club_discord_edit_role": _API,
    "club_discord_set_default_role": _API,
    "club_event_edit": _API,
    "club_barcode": _API,
    "club_barcode_png": _API,
    "auction_volunteer_job": _API,
    "delete_image": _API,
    "edit_image": _API,
    "delete_bid": _API,
    "create_invoice": _API,
    "auction_funnel_chart": _API,
    "auction_lot_bidders": _API,
    "auction_lot_categories": _API,
    "auction_sell_prices": _API,
    "auction_stats_attrition": _API,
    "auction_stats_auctioneer": _API,
    "auction_stats_activity": _API,
    "auction_stats_distance_traveled": _API,
    "auction_stats_previous_auctions": _API,
    "auction_stats_lots_submitted": _API,
    "auction_stats_location_volume": _API,
    "auction_stats_feature_use": _API,
    "auction_stats_referrers": _API,
    "form_abandoned": "A beacon the page fires on its way out. There is no page here to send anybody to.",
    "script_error": "A beacon a page fires when one of its scripts breaks. There is no page here to send anybody to.",
    "lot_bid_abandoned": "A beacon the lot page fires on its way out. There is no page here to send anybody to.",
    "link_auctions_to_club": (
        "POST-only button on the unlinked auctions page; the page it sits on is admin_unlinked_auctions."
    ),
    "admin_traffic_json": _API,
    "admin_traffic_time_of_day_json": _API,
    "admin_user_signups_json": _API,
    "api_club_members": _API,
    "api_club_member_detail": _API,
    "api_club_member_renew": _API,
    "api_club_member_bap_awards": _API,
    "api_club_bap_lots": _API,
    "api_club_auctions": _API,
    "api_club_auction_detail": _API,
    "api_club_auction_lots": _API,
    "api_club_auction_lot_detail": _API,
    "inbound_email_routing": _API,
    # Donation modals needing a vendor or email; the two real pages are in the catalog.
    "club_donation_vendor": _API,
    "club_donation_vendor_create": _API,
    "club_donation_vendor_import": "POST-only, from the Import CSV button on the donation vendor list.",
    "club_donation_email": _API,
    "club_donation_vendor_delete": _ACTION_ONLY,
    "club_announcement_retract": (
        "POST-only, from the Retract button beside a row on club_announcements. Keyed on the "
        "announcement's uuid, and destructive in a way the palette should not offer blind."
    ),
    # Webhooks and machine-to-machine
    "paypal-webhook": _WEBHOOK,
    "club_paypal_subscription_webhook": _WEBHOOK,
    "square_webhook": _WEBHOOK,
    "mailchimp_webhook": _WEBHOOK,
    "brevo_webhook": _WEBHOOK,
    "handle-event-webhook": _WEBHOOK,
    "apple_server_notifications": _WEBHOOK,
    "discord_interactions": _WEBHOOK,
    "passkit_registration": _WEBHOOK,
    "passkit_device_registrations": _WEBHOOK,
    "passkit_pass": _WEBHOOK,
    "passkit_log": _WEBHOOK,
    # OAuth callbacks
    "paypal_callback": _CALLBACK,
    "square_callback": _CALLBACK,
    "mailchimp_callback": _CALLBACK,
    "google_calendar_callback": _CALLBACK,
    "paypal_success": _CALLBACK,
    "square_success": _CALLBACK,
    "square_payment_success": _CALLBACK,
    # Links from emails, containing a token or uuid nobody can type
    "invoice_no_login": _TOKEN,
    "club_member_by_uuid": _TOKEN,
    "club_member_by_number": _TOKEN,
    "club_member_unsubscribe": _TOKEN,
    "club_cadence_answer": _TOKEN,
    "donation_unsubscribe": (
        "Vendor-facing opt-out, keyed on the vendor's uuid and only ever reached from a link in the "
        "mail we sent them. The vendors it is for don't have accounts here."
    ),
    "club_member_resubscribe": _TOKEN,
    "club_member_nocomm": _TOKEN,
    "club_member_contact_pref": _TOKEN,
    "club_member_apple_wallet": _TOKEN,
    "club_member_apple_wallet_by_uuid": _TOKEN,
    "account_deleted": "Shown once, after the account is already gone and the user is signed out.",
    "upload_too_large": "Shown by nginx in place of its own page when an upload is over its size limit.",
    # Infrastructure
    "site_webmanifest": _INFRA,
    "command_palette": _INFRA,
    "command_palette_log": _INFRA,
    "command_palette_assist": _INFRA,
    "command_palette_execute": _INFRA,
    "command_palette_cancel": _INFRA,
    "command_palette_report": _INFRA,
    "mobile_socialaccount_signup": _MOBILE,
    "mobile_socialaccount_connections": _MOBILE,
    "paypal_csv": "Needs a chunk number that only makes sense from the invoices page it's linked from.",
    # App-association files for Google and Apple. The Apple one is listed explicitly so it isn't
    # excused by the `apple_` third-party prefix by accident.
    "android_assetlinks": _INFRA,
    "apple_app_site_association": _INFRA,
    "openai_apps_challenge": _INFRA,
    # Remote print: the waiting page polls the first; the others are its Try again and Cancel.
    "remote_print_job": _API,
    "remote_print_job_retry": _API,
    "remote_print_job_cancel": _API,
    # Duplicates of catalog entries
    "lot_by_pk_and_slug": _DUPLICATE,
    "lot_in_auction": _DUPLICATE,
    "lot_in_auction_with_slug": _DUPLICATE,
    "buying": "The page behind watched, won_lots and my_bids, which land on it filtered.",
    "service_worker": _INFRA,
    "offline_worker": _INFRA,
    "offline_cloudflare": _INFRA,
    "offline_snapshot": _API,
    "offline_sync": _API,
}

#: Route families excluded by prefix with one reason, where listing every name would be noise.
EXCLUDED_PREFIXES: dict[str, str] = {
    "mobile-": "Mobile app JSON API. The app has its own screens; these return data, not pages.",
}


# --- audit -------------------------------------------------------------------


def _url_names() -> set[str]:
    """Every named route in the URLconf. Namespaced includes show as ``namespace:*`` and are skipped."""
    resolver = get_resolver()
    names = {key for key in resolver.reverse_dict if isinstance(key, str)}
    names.update(f"{namespace}:*" for namespace in resolver.namespace_dict)
    return names


#: URL name prefixes owned by third-party apps (allauth, summernote, webpush), skipped wholesale.
#: Explicit entries here win, so ``account_delete`` isn't mistaken for allauth's.
THIRD_PARTY_PREFIXES = (
    "account_",
    "socialaccount_",
    "webpush",
    "django-admindocs",
    "django_summernote",
    "google_",
    "apple_",
    "facebook_",
)
THIRD_PARTY_NAMES = {
    "set_language",
    "javascript-catalog",
    "robots.txt",
    "ads.txt",
    "unsubscribe",
    "save_webpush_info",
}


def excluded_reason(name: str) -> str:
    """Why ``name`` isn't a palette destination, or ``''`` if it is one (or unclassified)."""
    if name in EXCLUDED:
        return EXCLUDED[name]
    for prefix, reason in EXCLUDED_PREFIXES.items():
        if name.startswith(prefix):
            return reason
    return ""


def is_third_party(name: str) -> bool:
    if name in ROUTES or name in EXCLUDED:
        return False
    return name.startswith(THIRD_PARTY_PREFIXES) or name in THIRD_PARTY_NAMES or ":" in name


def audit() -> dict[str, list[str]]:
    """Compare the URLconf with this module. ``uncovered``: unreachable with no reason. ``stale``: a route
    described after its URL was renamed or deleted.
    """
    live = {name for name in _url_names() if not is_third_party(name) and not name.endswith(":*")}
    known = set(ROUTES) | set(EXCLUDED)
    return {
        "covered": sorted(name for name in live if name in ROUTES),
        "excluded": sorted(name for name in live if excluded_reason(name)),
        "uncovered": sorted(name for name in live if name not in ROUTES and not excluded_reason(name)),
        "stale": sorted(known - live),
    }


# --- prompt catalog ----------------------------------------------------------


def _permitted_routes(user=None) -> list[Route]:
    """Destinations this user could plausibly use, for the prompt and matching. Relevance, not security:
    :func:`resolve_route` re-checks. ``user=None`` doesn't filter (for the audit).
    """
    from . import command_palette

    if user is None:
        return list(ROUTE_LIST)
    is_superuser = bool(getattr(user, "is_superuser", False))
    can_admin_club = bool(command_palette._admin_clubs(user))
    can_admin_auction = bool(command_palette._admin_auction_ids(user))
    allowed = []
    for route in ROUTE_LIST:
        if route.admin == ADMIN_SUPERUSER and not is_superuser:
            continue
        if route.admin == ADMIN_AUCTION and not can_admin_auction:
            continue
        if route.admin == ADMIN_CLUB and not can_admin_club:
            continue
        if route.gate and not route.gate(user):
            continue
        allowed.append(route)
    return allowed


def catalog_for_prompt(user=None) -> str:
    """The destination list written into the system prompt, grouped by section."""
    sections: dict[str, list[str]] = {}
    for route in _permitted_routes(user):
        sections.setdefault(route.section, []).append(f"  {route.key}: {route.label}")
    lines = []
    for section, entries in sections.items():
        lines.append(f"{section}:")
        lines.extend(entries)
    return "\n".join(lines)


# --- matching ----------------------------------------------------------------

_WORD = re.compile(r"[a-z0-9]+")

#: Words with no signal for matching a query to a label.
_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "can",
        "could",
        "do",
        "does",
        "for",
        "from",
        "get",
        "go",
        "going",
        "have",
        "how",
        "i",
        "in",
        "into",
        "is",
        "it",
        "its",
        "me",
        "my",
        "need",
        "of",
        "on",
        "or",
        "our",
        "page",
        "please",
        "put",
        "show",
        "take",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "this",
        "to",
        "up",
        "us",
        "want",
        "was",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "would",
        "you",
        "your",
    ]
)


def _tokens(text: str) -> list[str]:
    return [word for word in _WORD.findall(text.lower()) if word not in _STOPWORDS]


def match_routes(query: str, user=None, limit: int = 5) -> list[Route]:
    """Rank this user's permitted destinations by token overlap with a query: a simple safety net for when
    the model sends a description instead of a key.
    """
    return [route for route, _ in match_routes_with_scores(query, user, limit)]


def match_routes_with_scores(query: str, user=None, limit: int = 5) -> list[tuple[Route, float]]:
    """:func:`match_routes` with each route's score, for callers deciding whether it is sure enough."""
    words = _tokens(query)
    if not words:
        return []
    scored: list[tuple[float, int, Route]] = []
    for index, route in enumerate(_permitted_routes(user)):
        haystack = route.search_text
        hay_tokens = set(_tokens(haystack))
        score = 0.0
        for word in words:
            if word in hay_tokens:
                score += 2.0
            elif len(word) > 3 and word in haystack:
                score += 1.0
        if route.label.lower() in query.lower():
            score += 3.0
        if score:
            # Index keeps ties stable, favouring earlier entries.
            scored.append((score, -index, route))
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [(route, score) for score, _, route in scored[:limit]]


def confident_routes(query: str, user=None, limit: int = 2) -> list[Route]:
    """Routes every word of ``query`` points at: each word one of the route's own words, or at most one
    of them only inside a longer word. Nothing for a query of one short word, which names half the
    catalog. Checked word by word, because a label inside the query scores on its own: "leaderboard
    celestial pearl" is a fish, not the leaderboard.
    """
    words = _tokens(query)
    if not words or (len(words) == 1 and len(words[0]) < 4):
        return []
    confident = []
    for route, _score in match_routes_with_scores(query, user, limit):
        haystack = route.search_text
        hay_tokens = set(_tokens(haystack))
        partial = [word for word in words if word not in hay_tokens]
        if len(partial) <= 1 and all(len(word) > 3 and word in haystack for word in partial):
            confident.append(route)
    return confident


#: Catalog pages never offered for a phrase alone. The pay page stays behind the renew commands and the
#: membership card (``test_palette_core.test_membership_pay_page_not_in_palette``).
NOT_OFFERED_BY_NAME = frozenset({"club_membership_pay"})


def pages_named_by(request, query: str, limit: int = 2) -> list[dict[str, str]]:
    """``{"title", "url", "section"}`` for each page :func:`confident_routes` finds that this user can
    open, for the palette's search and above an answer on ``/ai/``."""
    pages = []
    for route in confident_routes(query, request.user, limit=limit):
        if route.key in NOT_OFFERED_BY_NAME:
            continue
        result = resolve_route(request, route, {})
        if result.get("url"):
            pages.append({"title": result.get("title") or route.label, "url": result["url"], "section": route.section})
    return pages


def get_route(key: str) -> Route | None:
    if not isinstance(key, str):
        return None
    return ROUTES.get(key.strip().lower())


def route_needs_an_auction(key: str) -> bool:
    """True when this destination is about one auction, so the narration can name it."""
    route = get_route(key)
    return bool(route and route.scope in (SCOPE_AUCTION, SCOPE_AUCTION_BIDDER, SCOPE_AUCTION_USERNAME))


# --- resolving a route to a URL ----------------------------------------------


#: US states and the postal abbreviation a club may be stored under, for :func:`_club_key`.
# fmt: off
_US_STATES = {
    "alabama": "al", "alaska": "ak", "arizona": "az", "arkansas": "ar", "california": "ca",
    "colorado": "co", "connecticut": "ct", "delaware": "de", "district of columbia": "dc",
    "florida": "fl", "georgia": "ga", "hawaii": "hi", "idaho": "id", "illinois": "il",
    "indiana": "in", "iowa": "ia", "kansas": "ks", "kentucky": "ky", "louisiana": "la",
    "maine": "me", "maryland": "md", "massachusetts": "ma", "michigan": "mi", "minnesota": "mn",
    "mississippi": "ms", "missouri": "mo", "montana": "mt", "nebraska": "ne", "nevada": "nv",
    "new hampshire": "nh", "new jersey": "nj", "new mexico": "nm", "new york": "ny",
    "north carolina": "nc", "north dakota": "nd", "ohio": "oh", "oklahoma": "ok", "oregon": "or",
    "pennsylvania": "pa", "rhode island": "ri", "south carolina": "sc", "south dakota": "sd",
    "tennessee": "tn", "texas": "tx", "utah": "ut", "vermont": "vt", "virginia": "va",
    "washington": "wa", "west virginia": "wv", "wisconsin": "wi", "wyoming": "wy",
}
# fmt: on
_STATE_NAMES = re.compile(r"\b(" + "|".join(sorted(_US_STATES, key=len, reverse=True)) + r")\b")
_CLUB_SUFFIXES = {"inc", "incorporated", "society"}


def _club_key(name: str) -> str:
    """A club's name as comparable text: lower case, punctuation gone, a spelled-out US state turned into its
    postal abbreviation, and a trailing Inc / Society dropped. Applied to the typed name and to every stored one,
    so "Northern Virginia Aquarium Society, Inc." and "Northern VA Aquarium" are the same club."""
    text = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).strip()
    text = _STATE_NAMES.sub(lambda found: _US_STATES[found.group(1)], text)
    words = text.split()
    while len(words) > 1 and words[-1] in _CLUB_SUFFIXES:
        words.pop()
    return " ".join(words)


def _club_from_hint(user, hint: str):
    """Find a club the user belongs to or administers, by name, abbreviation or slug."""
    from . import command_palette

    clubs = list(command_palette._admin_clubs(user))
    from .models import ClubMember

    for member in ClubMember.objects.filter(user=user, is_deleted=False).select_related("club"):
        if member.club and member.club not in clubs:
            clubs.append(member.club)
    if not hint:
        preferred = command_palette._palette_club(user)
        if preferred:
            return preferred
        return clubs[0] if len(clubs) == 1 else None
    lowered = hint.lower()
    for attribute in ("slug", "name", "abbreviation"):
        for club in clubs:
            value = (getattr(club, attribute, "") or "").lower()
            if value and value == lowered:
                return club
    for club in clubs:
        if lowered in (club.name or "").lower():
            return club
    # The user's own clubs only, with a state spelled either way and a trailing Inc or Society ignored.
    key = _club_key(hint)
    if not key:
        return None
    for club in clubs:
        if key == _club_key(club.name):
            return club
    for club in clubs:
        if f" {key} " in f" {_club_key(club.name)} ":
            return club
    return None


def _lot_from_url(lots, hint: str):
    """The lot a pasted lot page address names, from *lots*: ``/lots/<pk>/...`` or
    ``/auctions/<slug>/lots/<number>/...``, with or without the host. ``None`` when *hint* isn't a lot
    address at all, ``False`` when it is one for a lot *lots* doesn't hold."""
    from urllib.parse import urlparse

    from django.db.models import Q
    from django.urls import Resolver404, resolve

    if "/lots/" not in hint and not hint.startswith("lots/"):
        return None
    path = urlparse(hint if "//" in hint or hint.startswith("/") else "/" + hint).path or "/"
    if not path.endswith("/"):
        path += "/"
    try:
        match = resolve(path)
    except Resolver404:
        return None
    if match.url_name in ("lot_by_pk", "lot_by_pk_and_slug"):
        return lots.filter(pk=match.kwargs["pk"]).first() or False
    if match.url_name in ("lot_in_auction", "lot_in_auction_with_slug"):
        number = str(match.kwargs["custom_lot_number"])
        which = Q(auction__slug=match.kwargs["slug"]) & (
            Q(auction__use_seller_dash_lot_numbering=True, custom_lot_number=number)
            | Q(auction__use_seller_dash_lot_numbering=False, lot_number_int=int(number))
            if number.isdigit()
            else Q(auction__use_seller_dash_lot_numbering=True, custom_lot_number=number)
        )
        return lots.filter(which).first() or False
    return None


def _lot_from_hint(user, hint: str, auction=None):
    """Find a lot by database id, lot number, or name, within what the user can see."""
    from django.db.models import Q

    from . import command_palette
    from .models import Lot

    hint = (hint or "").strip()
    if not hint:
        return None
    lots = Lot.objects.filter(is_deleted=False)
    if not user.is_superuser:
        lots = lots.filter(Q(user=user) | Q(auction__in=command_palette._joined_auctions(user)))
    if auction:
        lots = lots.filter(auction=auction)
    by_url = _lot_from_url(lots, hint)
    if by_url is not None:
        return by_url or None
    if hint.isdigit():
        by_pk = lots.filter(pk=int(hint)).first()
        if by_pk:
            return by_pk
    by_number = lots.filter(custom_lot_number__iexact=hint).first()
    if by_number:
        return by_number
    return lots.filter(lot_name__icontains=hint).first()


def _denied(message: str) -> dict[str, Any]:
    """A permission refusal, flagged so ``go_to_page`` doesn't guess another page instead."""
    return {"error": message, "denied": True}


def resolve_route(request, route: Route, params: dict[str, Any]) -> dict[str, Any]:
    """Turn a route plus parameters into ``{"url": ...}`` or a problem, in the action resolvers' shapes."""
    from . import palette_actions

    user = request.user
    if route.gate and not route.gate(user):
        return {"error": "I couldn't find that page."}
    kwargs: dict[str, Any] = dict(route.fixed)
    hint = str(params.get("target") or "").strip()
    # What the destination is about, so the narration can say so.
    about = ""

    page = palette_actions._page(request)
    if route.scope in (SCOPE_AUCTION, SCOPE_AUCTION_BIDDER, SCOPE_AUCTION_USERNAME):
        auction, error = palette_actions.resolve_auction(user, hint if route.scope == SCOPE_AUCTION else "", page)
        if error:
            return {"error": error}
        if route.admin == ADMIN_AUCTION and not palette_actions._is_auction_admin(user, auction):
            return _denied(f"Only admins of {auction.title} can open that page.")
        kwargs["slug"] = auction.slug
        about = auction.title
        if route.scope == SCOPE_AUCTION_BIDDER:
            tos, problem = palette_actions.resolve_person(user, auction, hint)
            if problem:
                return problem
            if not tos.bidder_number:
                return {"error": f"{tos.name or 'That person'} doesn't have a bidder number yet."}
            kwargs[route.param or "bidder_number"] = tos.bidder_number
            about = f"{tos.name or tos.bidder_number} in {auction.title}"
        if route.scope == SCOPE_AUCTION_USERNAME:
            tos, problem = palette_actions.resolve_person(user, auction, hint)
            if problem:
                return problem
            if not (tos.user and tos.user.username):
                return {"error": f"{tos.name or 'That person'} doesn't have an account, so they have no user page."}
            kwargs["username"] = tos.user.username
            about = f"{tos.name or tos.user.username} in {auction.title}"

    elif route.scope in (SCOPE_CLUB, SCOPE_CLUB_TAB):
        club = _club_from_hint(user, hint or (page.get("club") or ""))
        if not club:
            return {"error": "I couldn't work out which club you mean."}
        if route.admin == ADMIN_CLUB:
            from . import command_palette

            if not command_palette._can_manage_members(user, club):
                return _denied(f"Only admins of {club.name} can open that page.")
        kwargs["slug"] = club.slug
        about = club.name
        if route.scope == SCOPE_CLUB_TAB:
            tab = str(params.get("tab") or "bap").strip().lower()
            if tab not in {"bap", "hap", "culture", "my-points"}:
                tab = "bap"
            kwargs["tab"] = tab

    elif route.scope == SCOPE_LOT:
        # "print this label" while looking at a lot page means *that* lot.
        lot = _lot_from_hint(user, hint or str(params.get("lot_id") or "") or str(page.get("lot_id") or ""))
        if not lot:
            return {"error": "I couldn't work out which lot you mean — give me a lot number or name."}
        kwargs[route.param or "pk"] = lot.pk
        about = lot.lot_name

    elif route.scope == SCOPE_INVOICE:
        from . import command_palette

        invoices = command_palette._recent_invoices(user, limit=1)
        if not invoices:
            return {"error": "You don't have any invoices yet."}
        kwargs["pk"] = invoices[0].pk

    elif route.scope == SCOPE_LOCATION:
        from .models import PickupLocation

        auction, error = palette_actions.resolve_auction(user, "")
        if error:
            return {"error": error}
        if not palette_actions._is_auction_admin(user, auction):
            return _denied(f"Only admins of {auction.title} can open that page.")
        locations = PickupLocation.objects.filter(auction=auction)
        location = locations.filter(name__icontains=hint).first() if hint else locations.first()
        if not location:
            return {"error": f"I couldn't find a pickup location for {auction.title}."}
        kwargs["pk"] = location.pk
        about = f"{location.name} in {auction.title}"

    elif route.scope == SCOPE_MEMBER:
        from .models import ClubMember

        club = _club_from_hint(user, str(params.get("club") or ""))
        if not club:
            return {"error": "I couldn't work out which club you mean."}
        from . import command_palette

        if not command_palette._can_manage_members(user, club):
            return _denied(f"Only admins of {club.name} can open that page.")
        member = ClubMember.objects.filter(club=club, is_deleted=False, name__icontains=hint).first() if hint else None
        if not member:
            return {"error": f"I couldn't find a member called “{hint}” in {club.name}."}
        kwargs["slug"] = club.slug
        kwargs["pk"] = member.pk
        about = f"{member.name} in {club.name}"

    elif route.scope == SCOPE_USER:
        from django.contrib.auth.models import User

        target = User.objects.filter(username__iexact=hint).first() if hint else user
        if not target:
            return {"error": f"I couldn't find a user called “{hint}”."}
        kwargs["slug"] = target.username
        about = "" if target.pk == user.pk else target.username

    elif route.scope == SCOPE_SPEAKER:
        from .models import Speaker

        # Only the speakers the directory lists for this user, so this can't confirm a link-only or
        # NEC-only profile exists. Matches "Last, First" and "First Last".
        speakers = Speaker.listed_for(user, _user_sees_nec_speakers(user))
        speaker = None
        if hint:
            words = [word for word in hint.split() if word]
            speaker = speakers.filter(name__icontains=hint).first()
            if not speaker and len(words) > 1:
                speaker = speakers.filter(name__icontains=words[-1]).filter(name__icontains=words[0]).first()
        if not speaker:
            return {"error": "I couldn't find a speaker like that."}
        kwargs["slug"] = speaker.slug
        about = speaker.display_name

    if route.admin == ADMIN_SUPERUSER and not user.is_superuser:
        return _denied("That page is only for site administrators.")

    try:
        url = reverse(route.key, kwargs=kwargs) if kwargs else reverse(route.key)
    except NoReverseMatch:
        logger.exception("Palette route %s could not be reversed with %s", route.key, kwargs)
        return {"error": "I know that page but couldn't work out the link to it."}
    # Name the destination and its subject before the page replaces the palette.
    title = f"{route.label} — {about}" if about else route.label
    summary = f"Taking you to {route.label.lower()}"
    summary += f" — {about}." if about else "."
    # ``route`` is recorded; the shortcut miner runs on it.
    return {"ok": True, "url": url, "summary": summary, "title": title, "route": route.key}


# --- where the user currently is ---------------------------------------------


#: Pages whose ``slug`` is the lot's or the species' own, not an auction's. Read as an auction, a lot
#: slugged "guppies" named whichever auction was slugged "guppies" instead of its own.
_SLUG_IS_NOT_AN_AUCTION = frozenset({"lot_by_pk_and_slug", "species_detail_slug"})
#: A lot's pages whose names don't start with "lot".
_LOT_PAGES = frozenset({"edit_lot", "delete_lot", "single_lot_label"})


def page_context_from_path(user, path: str) -> dict[str, Any]:
    """What the user is looking at, from their URL, resolved through the URLconf. This makes "add a lot"
    mean this auction.
    """
    data: dict[str, Any] = {}
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 500:
        return data
    path = path.split("?")[0].split("#")[0]
    try:
        match = resolve(path)
    except (Resolver404, Exception):  # noqa: BLE001 - a bad path is never worth an error page
        return data
    data["page"] = match.url_name or ""
    route = get_route(match.url_name or "")
    if route:
        data["page_label"] = route.label
    slug = match.kwargs.get("slug")
    url_name = match.url_name or ""

    from . import command_palette
    from .models import Auction, Club, Lot

    if slug and url_name.startswith("club"):
        # A club's own pages, which take its number and abbreviation as well as its slug, never an
        # auction that happens to share the word.
        from .views.base import club_from_url

        club = club_from_url(slug)
        if club:
            data["club"] = club.slug
            data["club_name"] = club.name
    elif slug and url_name in _SLUG_IS_NOT_AN_AUCTION:
        pass
    elif slug:
        # Any auction by slug, joined or not: the auction page is public to anyone with the slug, so
        # a forged path reveals nothing, and non-members asking about it need context. This widens
        # context, not permission: resolve_auction still re-scopes through _joined_auctions.
        auction = Auction.objects.filter(slug=slug, is_deleted=False).first()
        if auction:
            data["auction"] = auction.slug
            data["auction_title"] = auction.title
            # Whether they're in it: "add a lot here" vs "join first".
            data["auction_joined"] = command_palette._joined_auctions(user).filter(pk=auction.pk).exists()
        else:
            club = Club.objects.filter(slug=slug).first()
            if club:
                data["club"] = club.slug
                data["club_name"] = club.name

    pk = match.kwargs.get("pk")
    if pk and (url_name.startswith("lot") or url_name in _LOT_PAGES):
        lot = Lot.objects.filter(pk=pk, is_deleted=False).first()
        if lot:
            data["lot_id"] = lot.pk
            data["lot_name"] = lot.lot_name
            if lot.auction and "auction" not in data:
                data["auction"] = lot.auction.slug
                data["auction_title"] = lot.auction.title
                data["auction_joined"] = command_palette._joined_auctions(user).filter(pk=lot.auction.pk).exists()
    if pk and match.url_name == "invoice_by_pk" and "auction" not in data:
        # Only for somebody who runs that auction: "mark bidder 14 paid" on the invoice means its auction.
        from .models import Invoice

        invoice = Invoice.objects.filter(pk=pk).select_related("auction").first()
        if invoice and invoice.auction_id and invoice.auction.permission_check(user):
            data["auction"] = invoice.auction.slug
            data["auction_title"] = invoice.auction.title
            data["auction_joined"] = True
    custom_lot_number = match.kwargs.get("custom_lot_number")
    if custom_lot_number and data.get("auction"):
        lot = Lot.objects.filter(
            auction__slug=data["auction"], custom_lot_number=custom_lot_number, is_deleted=False
        ).first()
        if lot:
            data["lot_id"] = lot.pk
            data["lot_name"] = lot.lot_name
    return data
