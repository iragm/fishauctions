"""Values every template needs and no view should have to pass.

These run on every render, so the expensive ones use ``once_per_request`` and the session-writing
ones only write when the value changes -- an unconditional write is a ``django_session`` UPDATE per
page load.
"""

import functools
import re

from django.conf import settings  # import the settings file
from django.urls import reverse

from auctions import dmca
from auctions.client_ip import client_ip
from auctions.crawlers import is_crawler
from auctions.helper_functions import cookie_coordinates, known_timezones, placed_timezone

DEFAULT_USER_TIMEZONE = "America/New_York"
GOOGLE_OAUTH_PLACEHOLDER_VALUES = {
    "unsecure",
    "secret",
    "secret.apps.googleusercontent.com",
}

# One Tap is drawn after this many page loads, and always on the pages named below.
ONE_TAP_MIN_PRIOR_PAGE_VIEWS = 1
ONE_TAP_PAGE_VIEW_SESSION_KEY = "page_views_before_one_tap"
ONE_TAP_ALWAYS_SHOWN_ON = frozenset({"account_login", "account_signup"})
# Pages the prompt is never drawn on: it covers something it can't share the screen with. Keyed on
# the view, so a second path to the same page is covered.
ONE_TAP_NEVER_SHOWN_ON = frozenset({"AllAuctions", "AllLots", "ClubFinderView", "FAQ", "PromoSite", "UserAgreement"})


def once_per_request(processor):
    """Run a context processor once per request, however many templates render.

    Django rebinds processors per ``RequestContext``, so a page rendering partials would re-run these
    queries. The answer can't change within a request.
    """

    attribute = f"_context_processor_{processor.__name__}"

    @functools.wraps(processor)
    def wrapper(request):
        cached = getattr(request, attribute, None)
        if cached is None:
            cached = processor(request)
            setattr(request, attribute, cached)
        return cached

    return wrapper


def _safe_timezone(value: str | None) -> str | None:
    """Return value if it's a known IANA timezone name, else None.

    The cookie is client-controlled and userdata.timezone is free text; an invalid value would 500
    every page in ``{% timezone user_timezone %}`` (Django ticket #33674).
    """
    if value and value in known_timezones():
        return value
    return None


def google_analytics(request):
    """Return google tracking codes and the global ad switch from settings"""
    return {
        "GOOGLE_MEASUREMENT_ID": settings.GOOGLE_MEASUREMENT_ID,
        "GOOGLE_TAG_ID": settings.GOOGLE_TAG_ID,
        "GOOGLE_ADSENSE_ID": settings.GOOGLE_ADSENSE_ID,
        # Master switch for all ads.
        "show_ads": settings.SHOW_ADS,
    }


def google_oauth(request):
    """Which social sign-in buttons the login and signup pages draw.

    Each provider is independent. Apple and Facebook need their *web* config (Apple's Services ID, not
    the app's bundle id), so a mobile-only setup shows no web button.
    """
    return {
        "GOOGLE_OAUTH_LINK": (settings.GOOGLE_OAUTH_LINK or "").strip(),
        "GOOGLE_LOGIN_ENABLED": _google_login_enabled(),
        # Without the team key the redirect reaches Apple and fails there.
        "APPLE_LOGIN_ENABLED": bool(
            settings.APPLE_SIGN_IN_SERVICES_ID and settings.APPLE_SIGN_IN_PRIVATE_KEY and settings.APPLE_SIGN_IN_KEY_ID
        ),
        "FACEBOOK_LOGIN_ENABLED": bool(settings.FACEBOOK_APP_ID and settings.FACEBOOK_APP_SECRET),
    }


def _google_login_enabled():
    """Whether this deployment has a real Google client id rather than .env.example's."""
    token = (settings.GOOGLE_OAUTH_LINK or "").strip()
    return bool(token) and token not in GOOGLE_OAUTH_PLACEHOLDER_VALUES


def _view_class_name(resolver_match):
    """The class behind a resolved URL, or "" for a function view."""
    view_class = getattr(resolver_match.func, "view_class", None)
    return view_class.__name__ if view_class is not None else ""


def _is_page_load(request):
    """A whole page the visitor asked for, rather than an HTMx fragment."""
    if request.method != "GET" or getattr(request, "htmx", False):
        return False
    return not is_crawler(request)


@once_per_request
def google_one_tap(request):
    """Whether to draw Google's One Tap prompt on this page.

    A dismissal sets Google's ``g_state`` cookie and an escalating cooldown, so the prompt is rationed:
    withheld until a visitor has a page load behind them, and always drawn on sign-in and sign-up.
    ONE_TAP_NEVER_SHOWN_ON pages don't draw it but still count as browsing. Counting stops at the
    threshold, so returning visitors cost no session write.
    """
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if user is None or session is None:
        # An error page rendered without the auth and session middleware.
        return {"SHOW_GOOGLE_ONE_TAP": False}
    if user.is_authenticated:
        return {"SHOW_GOOGLE_ONE_TAP": False}
    if getattr(request, "is_mobile_app", False):
        # The app has its own native Google flow, and Google's script doesn't run in a WebView.
        return {"SHOW_GOOGLE_ONE_TAP": False}
    if not _google_login_enabled():
        return {"SHOW_GOOGLE_ONE_TAP": False}
    seen = session.get(ONE_TAP_PAGE_VIEW_SESSION_KEY, 0)
    if seen < ONE_TAP_MIN_PRIOR_PAGE_VIEWS and _is_page_load(request):
        session[ONE_TAP_PAGE_VIEW_SESSION_KEY] = seen + 1
    resolver_match = getattr(request, "resolver_match", None)
    if resolver_match is not None:
        if _view_class_name(resolver_match) in ONE_TAP_NEVER_SHOWN_ON:
            return {"SHOW_GOOGLE_ONE_TAP": False}
        if resolver_match.url_name in ONE_TAP_ALWAYS_SHOWN_ON:
            return {"SHOW_GOOGLE_ONE_TAP": True}
    return {"SHOW_GOOGLE_ONE_TAP": seen >= ONE_TAP_MIN_PRIOR_PAGE_VIEWS}


def theme(request):
    """return the theme from userdata"""
    theme = True  # dark
    return {"theme": theme}


def resolve_timezone(request, default):
    """The zone to show this request in: the browser's, unless it only says UTC and the account knows better.

    Order: a placed ``user_timezone`` cookie, the account's saved placed zone, a UTC cookie, ``default``.
    A saved UTC is ignored -- it was copied from a browser that didn't know where it was.
    """
    cookie = _safe_timezone(request.COOKIES.get("user_timezone"))
    if placed_timezone(cookie):
        return cookie
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        saved = placed_timezone(getattr(getattr(user, "userdata", None), "timezone", None))
        if saved:
            return saved
    return cookie or default


def add_tz(request):
    """The zone pages render in, and the cookie as it stands so base.html's JS can refresh it when stale."""
    timezone_cookie = _safe_timezone(request.COOKIES.get("user_timezone")) or ""
    return {
        "user_timezone": resolve_timezone(request, DEFAULT_USER_TIMEZONE),
        "user_timezone_set": bool(timezone_cookie),
        "user_timezone_cookie": timezone_cookie,
    }


def add_location(request):
    """request location if not set"""
    # Give the session a key, which PageView uses to identify anonymous visitors. Only when
    # missing: an unconditional assignment is a django_session UPDATE on every page load.
    if request.session.get("status") != "started":
        request.session["status"] = "started"
    # Validated: a cookie is whatever the browser sends, and float("nan") or 1e400 is a float.
    latitude_cookie, longitude_cookie = cookie_coordinates(request)
    has_user_location = latitude_cookie is not None

    # Only the fields that changed: request.user.userdata was read at the start of the request, and a
    # full save would write back whatever it held then over anything saved since.
    changed = []
    # mcp.admin renders admin pages in-process for an agent: not a visit, and its address is a server's.
    if request.user.is_authenticated and not getattr(request, "is_agent_render", False):
        userdata = request.user.userdata
        # No cookies: the IP gives a location later, see set_user_location.py.
        ip = client_ip(request) or None
        if userdata.last_ip_address != ip:
            userdata.last_ip_address = ip
            changed.append("last_ip_address")

        # The cookie is saved into userdata, never the other way.
        if has_user_location and (userdata.latitude != latitude_cookie or userdata.longitude != longitude_cookie):
            userdata.latitude = latitude_cookie
            userdata.longitude = longitude_cookie
            changed += ["latitude", "longitude"]

        # A UTC cookie is never saved: it would overwrite a real zone with a misset clock's.
        timezone_cookie = placed_timezone(request.COOKIES.get("user_timezone"))
        if timezone_cookie and userdata.timezone != timezone_cookie:
            userdata.timezone = timezone_cookie
            changed.append("timezone")

        if changed:
            userdata.save(update_fields=changed)

    return {"has_user_location": has_user_location}


def dismissed_cookies_tos(request):
    """return True to hide cookie banner, False to show it"""
    hide_tos_banner = False  # show by default
    hide_tos_cookie = request.COOKIES.get("hide_tos_banner")
    if hide_tos_cookie:
        hide_tos_banner = True
    if request.user.is_authenticated:
        # UserData is auto-created when user is saved
        if request.user.userdata.dismissed_cookies_tos:
            hide_tos_banner = True
        elif hide_tos_cookie:
            request.user.userdata.dismissed_cookies_tos = True
            request.user.userdata.save(update_fields=["dismissed_cookies_tos"])
    return {"hide_tos_banner": hide_tos_banner}


@once_per_request
def site_config(request):
    config = _site_config_for(request)
    from . import club_sites

    # One address per page for search engines: templates print it, none builds it from the request host.
    config["page_canonical"] = club_sites.canonical_main_url(request)
    return config


def _site_config_for(request):
    club_site = getattr(request, "club_site", None)
    if club_site:
        # A club's own website: its name in the navbar, and nothing of ours anywhere.
        from . import club_sites

        match = getattr(request, "resolver_match", None)
        # A member's card is this site's own page, with the club's menu on it: the club website's
        # header and footer would be a second menu.
        own_page = bool(match) and match.url_name in club_sites.NO_CLUB_CHROME
        from .views.base import remembering_club_members

        # Its menu asks after the visitor's membership three times; one lookup.
        with remembering_club_members():
            club_chrome = None if own_page else club_sites.chrome(request, club_site, False)
        return {
            **_site_config(request),
            "club_site": club_site,
            # Its header and footer, drawn by base.html instead of ours.
            "club_chrome": club_chrome,
            "navbar_brand": club_site.club.name,
            "copyright_message": "",
            "show_footer_icon": False,
            "enable_club_finder": False,
            "enable_promo_page": False,
        }
    return _site_config(request)


def _site_config(request):
    return {
        "navbar_brand": settings.NAVBAR_BRAND,
        "copyright_message": settings.COPYRIGHT_MESSAGE,
        "show_footer_icon": settings.SHOW_FOOTER_ICON,
        "enable_club_finder": settings.ENABLE_CLUB_FINDER,
        "enable_help": settings.ENABLE_HELP,
        "allow_search_indexing": settings.ALLOW_SEARCH_INDEXING,
        "enable_promo_page": settings.ENABLE_PROMO_PAGE,
        "recaptcha_enabled": getattr(settings, "RECAPTCHA_ENABLED", False),
        # Hides the footer and menu links, since /dmca/ 404s without one -- see auctions/dmca.py.
        "dmca_configured": dmca.is_configured(),
        # In single-club mode the club name duplicates the navbar brand.
        "single_club_mode": getattr(settings, "SINGLE_CLUB_MODE", False),
        # False (no LLM, or not opted in) means the palette renders as it did before the feature.
        "palette_assist_enabled": _palette_assist_enabled(request),
    }


def _palette_assist_enabled(request):
    """Whether the palette offers natural-language and voice commands to this user."""
    from auctions.palette_assist import assist_enabled_for

    return assist_enabled_for(getattr(request, "user", None))


@once_per_request
def label_print_method(request):
    """The user's saved label print method, so per-lot print buttons pick a target.

    In the app, "bluetooth" makes the button emit a fishauctions://print/<pk> deep link. Defaults to
    "pdf".
    """
    method = "pdf"
    if request.user.is_authenticated:
        from auctions.models import UserLabelPrefs

        method = (
            UserLabelPrefs.objects.filter(user=request.user).values_list("print_method", flat=True).first() or "pdf"
        )
    return {"user_print_method": method}


@once_per_request
def user_clubs(request):
    if request.user.is_authenticated:
        from auctions.models import Club

        # One query through the membership rows.
        clubs = list(
            Club.objects.filter(members__user=request.user, members__is_deleted=False).order_by("name").distinct()
        )
        return {"user_clubs": clubs}
    return {"user_clubs": []}


def account_nav(request):
    """The Account setup sidebar, on the pages that are part of it.

    A context processor rather than an inclusion tag because `base.html` needs to know whether there is
    a sidebar before laying the row out. It also records the visit so /account/setup/ can send somebody
    back; ``remember()`` only writes on a GET when the value changes.
    """
    from auctions import account_nav as nav

    active = nav.active_page(request)
    if not active:
        return {"account_nav_active": None, "account_nav_groups": []}
    if request.method == "GET":
        nav.remember(request, active)
    return {"account_nav_active": active, "account_nav_groups": nav.groups_for(request.user, active)}


ANDROID_TESTERS_DISMISSED_COOKIE = "hide_android_testers"


@once_per_request
def android_testers(request):
    """Whether to ask this visitor to join the Google Play closed test.

    Signed-in people in an Android phone's browser, while the closed test is on
    (``PLAY_TESTERS_GROUP_URL`` set, ``PLAY_STORE_URL`` not yet), who haven't signed in to the Android
    app and haven't closed the banner.
    """
    show = False
    user = getattr(request, "user", None)
    if (
        settings.PLAY_TESTERS_GROUP_URL
        and not settings.PLAY_STORE_URL
        and user is not None
        and user.is_authenticated
        and not getattr(request, "is_mobile_app", False)
        and not request.COOKIES.get(ANDROID_TESTERS_DISMISSED_COOKIE)
        and "android" in request.headers.get("User-Agent", "").lower()
        and _is_page_load(request)
        and getattr(getattr(request, "resolver_match", None), "url_name", "") != "android_testers"
    ):
        from auctions.models import MobileDevice

        show = not MobileDevice.objects.filter(user=user, platform=MobileDevice.PLATFORM_ANDROID).exists()
    return {"show_android_testers": show}


#: How long either side of an in-person auction's start the emergency page keeps a copy of it.
OFFLINE_COPY_BEFORE = 2  # days
OFFLINE_COPY_AFTER = 1  # days


def offline_auction(request):
    """The slug of the in-person auction a page should keep a copy of for /offline/, or ``""``.

    The user's last auction, if they run it and it starts within a couple of days. Lazy: only
    ``base.html`` asks, so partials and emails never pay for the query.
    """

    @functools.cache
    def slug():
        try:
            return _offline_auction_slug(request)
        except Exception:
            # The 500 page renders base.html too, often with the database the reason it's rendering.
            return ""

    return {"offline_auction": slug}


def _offline_auction_slug(request):
    if not request.user.is_authenticated or getattr(request, "is_mobile_app", False):
        return ""
    import datetime

    from django.utils import timezone

    # The navbar has already loaded request.user.userdata, so this costs one query for the auction.
    userdata = getattr(request.user, "userdata", None)
    auction = userdata.last_auction_used if userdata else None
    if not auction or auction.is_online or auction.is_deleted or not auction.date_start:
        return ""
    now = timezone.now()
    opens = auction.date_start - datetime.timedelta(days=OFFLINE_COPY_BEFORE)
    closes = auction.date_start + datetime.timedelta(days=OFFLINE_COPY_AFTER)
    if not opens <= now <= closes:
        return ""
    return auction.slug if auction.permission_check(request.user) else ""


PROFILE_REMINDER_DISMISSED_COOKIE = "hide_profile_reminder"
# Where someone looks at their own things, not a page they came to do something else on: a nudge there
# is a reminder, anywhere else it is in the way.
PROFILE_REMINDER_PAGES = frozenset({"selling", "buying", "my_invoices", "account", "userpage"})
_MADE_UP_USERNAME = re.compile(r"^member\d*$")


@once_per_request
def profile_reminder(request):
    """One dismissible line asking a signed-in person for what an emailed code didn't: name, address,
    phone, or a username of their own. Shown on their own dashboards only; closing it hides it for
    30 days.
    """
    user = getattr(request, "user", None)
    match = getattr(request, "resolver_match", None)
    if (
        user is None
        or not user.is_authenticated
        or getattr(request, "is_mobile_app", False)
        or request.COOKIES.get(PROFILE_REMINDER_DISMISSED_COOKIE)
        or getattr(match, "url_name", "") not in PROFILE_REMINDER_PAGES
        or not _is_page_load(request)
    ):
        return {"profile_reminder": None}
    if getattr(match, "url_name", "") == "userpage" and match.kwargs.get("slug") != user.username:
        return {"profile_reminder": None}
    userdata = getattr(user, "userdata", None)
    if (
        not (user.first_name or user.last_name)
        or not getattr(userdata, "address", "")
        or not getattr(userdata, "phone_number", "")
    ):
        return {"profile_reminder": {"url": reverse("contact_info"), "text": "Add your name, address and phone"}}
    if _MADE_UP_USERNAME.match(user.username or ""):
        return {"profile_reminder": {"url": reverse("change_username"), "text": "Choose a username"}}
    return {"profile_reminder": None}
