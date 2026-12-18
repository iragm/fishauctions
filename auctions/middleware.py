"""
Custom middleware for the auctions application.
"""

import logging
import time

from django.conf import settings
from django.http import HttpResponseForbidden, HttpResponsePermanentRedirect
from django.utils.cache import add_never_cache_headers

from auctions.crawlers import is_crawler

slow_logger = logging.getLogger("auctions.slow_requests")


class ContentSecurityPolicyMiddleware:
    """Send ``settings.CONTENT_SECURITY_POLICY`` on every response that doesn't already have one.

    See the setting for what it deliberately leaves out. A response that sets its own header keeps
    it, so a page needing something looser can say so.

    ``frame-ancestors`` comes off a response Django has marked ``xframe_options_exempt`` -- the five
    club-website embeds in ``auctions/views/embeds.py``, which exist to be iframed on somebody
    else's site. CSP wins over ``X-Frame-Options`` in every browser that reads both, so a blanket
    ``frame-ancestors 'self'`` would silently undo the decorator those views already carry.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    @staticmethod
    def _without_frame_ancestors(policy):
        directives = [directive.strip() for directive in policy.split(";")]
        return "; ".join(
            directive for directive in directives if directive and not directive.lower().startswith("frame-ancestors")
        )

    def __call__(self, request):
        response = self.get_response(request)
        policy = getattr(settings, "CONTENT_SECURITY_POLICY", "")
        if policy and "Content-Security-Policy" not in response:
            if getattr(response, "xframe_options_exempt", False):
                policy = self._without_frame_ancestors(policy)
            if policy:
                response["Content-Security-Policy"] = policy
        return response


class ShortAnonymousSessionMiddleware:
    """Expire a session that never signed in after ``ANONYMOUS_SESSION_COOKIE_AGE``.

    ``SESSION_COOKIE_AGE`` is the signed-in lifetime. Anonymous sessions are the bulk of the table
    -- ``/api/pageview/`` creates one per beacon -- and keeping those for a year would mean
    ``clearsessions`` never reclaims anything.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        session = getattr(request, "session", None)
        user = getattr(request, "user", None)
        if session is None or getattr(user, "is_authenticated", False):
            return response
        # Only a session that already exists or is about to be written anyway. set_expiry() marks
        # the session modified, so touching an untouched one would *create* a row -- the opposite of
        # the point.
        if not session.session_key and not session.modified:
            return response
        short = getattr(settings, "ANONYMOUS_SESSION_COOKIE_AGE", None)
        if short and session.get_expiry_age() > short:
            session.set_expiry(short)
        return response


class CrawlerSessionMiddleware:
    """Never store a session for a crawler.

    Every page render writes the session (``add_location``), and a crawler sends no cookie, so each
    hit was a new ``django_session`` row plus two Redis round trips -- and a Redis stall 500'd them.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        session = getattr(request, "session", None)
        if session is not None and session.modified and is_crawler(request):
            session.modified = False
        return response


class BlockedUserAgentMiddleware:
    """Answer 403 to a ``BlockedUserAgent`` string when nobody is signed in.

    Only a page or file being fetched (GET or HEAD) with no ``Authorization`` header: a webhook, a
    form, an OAuth or API-key client and the MCP endpoints are never refused by it, so the owner's
    own connector can always lift a block. After ``AuthenticationMiddleware``, because a member is
    never turned away by a string someone else's scraper copied, and every sign-in page (the main
    site's, and a club host's hand-off to it) stays open, linked from the 403, so a person caught
    by it can get past. Before ``BlockerMiddleware``, so a scraper's 403s are not a member's blockers.
    """

    #: Sign-in, sign-up and password pages: allauth's at the root and a social sign-up's last step,
    #: the club-site sign-in hand-off, and a club host's own ``/a/login/`` and ``/sso/``. No trailing
    #: slash, because the slash is added by ``CommonMiddleware`` only after this has answered.
    OPEN_PREFIXES = (
        "/login",
        "/signup",
        "/password",
        "/confirm-email",
        "/google/",
        "/apple/",
        "/facebook/",
        "/3rdparty/",
        "/social/",
        "/club-site/sign-in",
        "/sso/",
        "/a/login",
        "/a/signup",
        "/a/password",
        # Token and key clients, which a stolen browser string must not cut off.
        "/mcp",
        "/o/",
        "/.well-known/",
        "/api/v1/",
        "/api/mobile/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if self.blocks(request):
            sign_in = "/a/login/" if getattr(request, "club_site", None) else "/login/"
            return HttpResponseForbidden(
                f'<!DOCTYPE html><title>Forbidden</title><p><a href="{sign_in}">Sign in</a></p>',
                content_type="text/html; charset=utf-8",
            )
        return self.get_response(request)

    def blocks(self, request) -> bool:
        from auctions.models import BlockedUserAgent

        if request.method not in ("GET", "HEAD") or request.META.get("HTTP_AUTHORIZATION"):
            return False
        agent = request.META.get("HTTP_USER_AGENT", "").strip()
        if not agent:
            return False
        club_sites_only = BlockedUserAgent.blocked().get(agent)
        if club_sites_only is None:
            return False
        if club_sites_only and getattr(request, "club_site", None) is None:
            return False
        if request.path.startswith(self.OPEN_PREFIXES):
            return False
        user = getattr(request, "user", None)
        return not (user and user.is_authenticated)


class PrivatePageMiddleware:
    """Keep pages whose URL is a secret, or that show one member's details, out of search engines,
    shared caches, third-party scripts and other sites' referrers.

    A view opts in with ``private_page = True``; a third-party view by its URL name in
    ``PRIVATE_URL_NAMES``. ``base.html`` reads ``request.is_private_page`` to
    leave out analytics and ads, which would otherwise send the URL to Google.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    #: allauth's emailed-key pages, which show the address and username to whoever holds the link.
    PRIVATE_URL_NAMES = frozenset({"account_confirm_email", "account_reset_password_from_key"})

    def process_view(self, request, view_func, view_args, view_kwargs):
        match = getattr(request, "resolver_match", None)
        if getattr(getattr(view_func, "view_class", None), "private_page", False) or (
            match is not None and match.url_name in self.PRIVATE_URL_NAMES
        ):
            request.is_private_page = True

    def __call__(self, request):
        response = self.get_response(request)
        if getattr(request, "is_private_page", False):
            response["X-Robots-Tag"] = "noindex, nofollow, noarchive"
            # Not no-referrer: that makes a POST's Origin "null", which fails the CSRF check.
            response["Referrer-Policy"] = "same-origin"
            add_never_cache_headers(response)  # includes private
        return response


class MobileAppMiddleware:
    """Flag requests coming from the native mobile app's WebView.

    The app sets a ``FishAuctionsApp`` token in its User-Agent; templates read ``request.is_mobile_app``
    to drop web chrome (navbar, footer, install banners) the app renders natively. Cheap and
    unconditional, so it stays near the top of the stack.

    ``request.mobile_app_platform`` ("ios", "android" or "") comes from the same header, for the few
    places the two phones differ -- a Google Wallet button on an iPhone opens the system browser to do
    nothing useful. Empty outside the app, so a plain ``{% if %}`` on it is false for every web visitor.

    ``request.is_ios_app`` / ``request.is_android_app`` are the same fact as booleans, because templates
    can't compare a string without ``{% if x == "ios" %}`` noise. Tap to Pay needs them: "Tap to Pay on
    iPhone" is an Apple trademark that may only appear on iOS, so the copy branches on the platform
    rather than on being in the app.
    """

    #: The token the app appends to the WebView's default User-Agent, e.g.
    #: ``Mozilla/5.0 (iPhone; ...) FishAuctionsApp/1.0 (Flutter; iOS)``.
    APP_TOKEN = "FishAuctionsApp"

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user_agent = request.META.get("HTTP_USER_AGENT", "")
        marker = user_agent.find(self.APP_TOKEN)
        request.is_mobile_app = marker != -1
        platform = self._platform(user_agent, marker) if request.is_mobile_app else ""
        request.mobile_app_platform = platform
        request.is_ios_app = platform == "ios"
        request.is_android_app = platform == "android"
        return self.get_response(request)

    @classmethod
    def _platform(cls, user_agent, marker):
        """Read the platform out of the app's *own* token, not the rest of the User-Agent.

        Scanning the whole header for "ios" is wrong in the direction that matters: the WebView's default
        User-Agent carries the device model, and an Android model can contain those three letters (a
        "Kiosk-…" handheld, and kiosk hardware is exactly what ends up on a check-in desk). That beats the
        ``; Android)`` the app wrote, and the phone is told it's an iPhone -- putting an Apple trademark on
        an Android screen.

        So look only from our token to the end of its parenthesised suffix: that segment is ours and holds
        nothing the device chose. Anything unreadable leaves the platform empty, which callers must treat
        as "unknown", never as a particular platform.
        """
        tail = user_agent[marker:]
        end = tail.find(")")
        token = (tail if end == -1 else tail[: end + 1]).lower()
        if "ios" in token:
            return "ios"
        if "android" in token:
            return "android"
        return ""


class SlowRequestMiddleware:
    """Log a WARNING for any request that takes ``SLOW_REQUEST_SECONDS`` or longer.

    The logs keep WARNING and up, so nothing else says which page is eating the server: on 2026-10-11
    a scanner's crafted ``/lots/all/`` query strings held MariaDB near 400% CPU for hours and no log
    line named them. ``site_health`` groups these lines by path. Outermost, so it times the whole stack.
    """

    #: Characters of query string and User-Agent kept; enough to tell a filter or a client apart.
    QUERY_CHARS = 200
    AGENT_CHARS = 120

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        started = time.monotonic()
        response = self.get_response(request)
        seconds = time.monotonic() - started
        threshold = getattr(settings, "SLOW_REQUEST_SECONDS", 0)
        if threshold and seconds >= threshold:
            query = request.META.get("QUERY_STRING", "")[: self.QUERY_CHARS]
            agent = request.META.get("HTTP_USER_AGENT", "")[: self.AGENT_CHARS]
            slow_logger.warning(
                "slow request %.1fs %s %s %s?%s ua=%s",
                seconds,
                response.status_code,
                request.method,
                request.path,
                query,
                agent,
            )
        return response


class ClubSiteHostMiddleware:
    """Answer a club website's host with ``auctions.club_site_urls`` (see ``auctions/club_sites.py``).

    Outermost, because everything below it asks ``request.get_host()``, which checks
    ``ALLOWED_HOSTS``: a club's host is valid because a verified site answers to it, not because it is
    in a setting, so for those hosts ``get_host`` is replaced on this request alone. Our own hosts
    never reach the database.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        from auctions import club_sites

        request.club_site = None
        host = club_sites.host_of(request)
        main = club_sites.site_domain()
        if main and host == f"www.{main}" and request.method in ("GET", "HEAD"):
            # Wildcard DNS sends www here, but it is in neither ALLOWED_HOSTS nor a club's hosts: the apex answers.
            scheme = "http" if settings.DEBUG else "https"
            return HttpResponsePermanentRedirect(f"{scheme}://{main}{request.get_full_path()}")
        if host and host not in settings.ALLOWED_HOSTS and host != club_sites.site_domain():
            site = club_sites.site_for_host(host)
            if site:
                raw = request.META.get("HTTP_X_FORWARDED_HOST") if settings.USE_X_FORWARDED_HOST else None
                raw = (raw or request.META.get("HTTP_HOST") or host).strip()
                request.get_host = lambda: raw
                request.club_site = site
                request.urlconf = "auctions.club_site_urls"
                primary = club_sites.primary_host(site)
                # Its other hosts send a visitor to its own domain while that still points here (checked
                # live, cached), so a domain that moved never takes the site's visitors with it.
                if primary and host != primary and request.method in ("GET", "HEAD"):
                    from auctions import club_domains

                    if not request.path.startswith("/sso/") and club_domains.points_here(primary) is True:
                        scheme = "http" if settings.DEBUG else "https"
                        moved = HttpResponsePermanentRedirect(f"{scheme}://{primary}{request.get_full_path()}")
                        # Permanent for search engines, but a browser checks again within ten minutes: a club
                        # that changes its main domain mustn't leave visitors bouncing between old answers.
                        moved["Cache-Control"] = "max-age=600"
                        return moved
        return self.get_response(request)
