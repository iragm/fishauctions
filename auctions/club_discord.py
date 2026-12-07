"""Send a visitor to a club's Discord server, straight in if they have already joined.

Discord's "Connect with Discord" (OAuth2, scopes ``identify guilds``) lets this site ask which servers a
visitor is in. Someone already in the club's server gets ``discord.com/channels/<guild id>``, which opens it;
anyone else gets the club's invite. Only the visitor's guild ids and Discord user id are kept, in the
session, with the time; the access token is used for one request and dropped. The feature is off, and
every link stays the club's raw invite, unless ``DISCORD_OAUTH_CLIENT_SECRET`` and ``DISCORD_BOT_CLIENT_ID``
are set and the club has a ``discord_server_id``. Club websites live on other hosts, so their links go to
``/clubs/<slug>/discord/`` on the main site (``club_discord_go``), where the session this module reads is.
"""

from __future__ import annotations

import logging
import secrets
import time
from urllib.parse import urlencode, urlsplit, urlunsplit

import requests
from django.conf import settings
from django.core.cache import cache
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme

from auctions import club_sites

logger = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
AUTHORIZE_URL = "https://discord.com/oauth2/authorize"
# Where the go link may send a visitor: Discord itself, never anywhere a club's invite field could point.
DISCORD_HOSTS = {
    "discord.com",
    "discord.gg",
    "www.discord.com",
    "discordapp.com",
    "www.discordapp.com",
    "ptb.discord.com",
    "canary.discord.com",
}
TIMEOUT = 5
#: How long a visitor's list of servers is trusted before they are sent through Discord again.
REFRESH_SECONDS = 12 * 60 * 60
SESSION_KEY = "club_discord"
STATE_KEY = "club_discord_oauth"
FAILED_KEY = "club_discord_failed"


def oauth_configured() -> bool:
    return bool(getattr(settings, "DISCORD_OAUTH_CLIENT_SECRET", "") and getattr(settings, "DISCORD_BOT_CLIENT_ID", ""))


def enabled_for(club) -> bool:
    """Whether this club's Discord links go through Discord's sign-in."""
    return bool(oauth_configured() and club is not None and getattr(club, "discord_server_id", None))


def invite_url(club) -> str:
    return club_sites.safe_link(club.discord_invite_link)


def go_url(club, *, absolute: bool = False) -> str:
    """The main-site address that sends a visitor to the club's server, or its invite."""
    path = reverse("club_discord_go", kwargs={"slug": club.slug}, urlconf=settings.ROOT_URLCONF)
    return club_sites.main_site_url(path) if absolute else path


def redirect_uri() -> str:
    return club_sites.main_site_url(reverse("discord_callback", urlconf=settings.ROOT_URLCONF))


def safe_next(request, value, default: str = "/") -> str:
    """``value`` if it is a path on this site, or an address on this site or on a club's website."""
    value = (value or "").strip()
    if not value or "\\" in value or any(ord(char) < 32 for char in value):
        return default
    allowed = set()
    if not (value.startswith("/") and not value.startswith("//")):
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.scheme not in ("http", "https") or not host:
            return default
        allowed.add(request.get_host())
        if club_sites.site_for_host(host):
            allowed.add(parts.netloc)
    # Every answer passes Django's own check, a bare path included.
    return value if url_has_allowed_host_and_scheme(value, allowed_hosts=allowed) else default


def authorize_url(request, next_url: str) -> str:
    """Where to send the visitor to connect with Discord; remembers a state token and ``next`` in the session."""
    state = secrets.token_urlsafe(24)
    request.session[STATE_KEY] = {"state": state, "next": safe_next(request, next_url)}
    query = urlencode(
        {
            "client_id": settings.DISCORD_BOT_CLIENT_ID,
            "response_type": "code",
            "scope": "identify guilds",
            "redirect_uri": redirect_uri(),
            "state": state,
        }
    )
    return f"{AUTHORIZE_URL}?{query}"


def take_state(request, state: str) -> str | None:
    """The ``next`` stored with ``state``, once, or None if the state is missing or wrong."""
    pending = request.session.pop(STATE_KEY, None) or {}
    expected = str(pending.get("state", ""))
    if not expected or not state or not secrets.compare_digest(expected, str(state)):
        return None
    return safe_next(request, pending.get("next"))


def exchange_code(code: str) -> str | None:
    """Trade the code for an access token (never stored or logged), or None."""
    try:
        response = requests.post(
            f"{API_BASE}/oauth2/token",
            data={
                "client_id": settings.DISCORD_BOT_CLIENT_ID,
                "client_secret": settings.DISCORD_OAUTH_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri(),
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=TIMEOUT,
        )
        if response.status_code != 200:
            logger.warning("Discord token exchange failed with status %s", response.status_code)
            return None
        return response.json().get("access_token") or None
    except (requests.RequestException, ValueError):
        logger.warning("Discord token exchange failed")
        return None


def _get(path: str, token: str):
    try:
        response = requests.get(f"{API_BASE}{path}", headers={"Authorization": f"Bearer {token}"}, timeout=TIMEOUT)
        if response.status_code != 200:
            return None
        return response.json()
    except (requests.RequestException, ValueError):
        return None


def fetch_guilds(token: str) -> tuple[str, list[str]] | None:
    """``(discord user id, guild ids)`` for the token's owner, or None if Discord said no."""
    me = _get("/users/@me", token)
    guilds = _get("/users/@me/guilds", token)
    if not isinstance(me, dict) or not isinstance(guilds, list) or not me.get("id"):
        return None
    return str(me["id"]), [str(g["id"]) for g in guilds if isinstance(g, dict) and g.get("id")]


def _user_key(user) -> str:
    return f"club-discord-guilds:{user.pk}"


def remember(request, discord_user_id: str, guild_ids: list[str]) -> None:
    data = {"user": discord_user_id, "guilds": list(guild_ids), "at": int(time.time())}
    request.session[SESSION_KEY] = data
    # Also by account: a club's website is another host with its own session, and its visitor is the
    # same signed-in person there (club_site_sso_start), so the banner can be decided there too.
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        cache.set(_user_key(user), data, REFRESH_SECONDS)


def mark_failed(request) -> None:
    request.session[FAILED_KEY] = int(time.time())


def recently_failed(request) -> bool:
    """Whether connecting just failed or was refused, so the visitor is not sent round again."""
    try:
        return time.time() - int(request.session.get(FAILED_KEY) or 0) < 600
    except (TypeError, ValueError):
        return False


def known(request) -> dict | None:
    """The session's guild list if it is still fresh."""
    data = request.session.get(SESSION_KEY)
    user = getattr(request, "user", None)
    if not isinstance(data, dict) and user is not None and user.is_authenticated:
        data = cache.get(_user_key(user))
    if not isinstance(data, dict) or not isinstance(data.get("guilds"), list):
        return None
    if time.time() - int(data.get("at") or 0) > REFRESH_SECONDS:
        return None
    return data


def joined(request, club) -> bool | None:
    """True or False once the visitor has connected Discord, None if not known (or the feature is off)."""
    if not enabled_for(club):
        return None
    data = known(request)
    if data is None:
        return None
    return str(club.discord_server_id) in data["guilds"]


def discord_link(request, club) -> dict:
    """``{"url", "joined"}``: the server itself for someone in it, otherwise the club's invite."""
    state = joined(request, club)
    if state:
        return {"url": f"https://discord.com/channels/{club.discord_server_id}", "joined": True}
    return {"url": invite_url(club), "joined": state}


def banner_for(request, club) -> dict | None:
    """What a club website's banner shows: only for a visitor known not to be in the server."""
    if joined(request, club) is False and invite_url(club):
        return {"url": invite_url(club), "club": club.name}
    return None


def on_discord(url: str) -> str:
    """``url`` as an https address on Discord itself (any case, http upgraded), else ""."""
    parts = urlsplit((url or "").strip())
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("http", "https") or host not in DISCORD_HOSTS or parts.username or parts.password:
        return ""
    clean = urlunsplit(("https", host, parts.path, parts.query, ""))
    return clean if url_has_allowed_host_and_scheme(clean, allowed_hosts=DISCORD_HOSTS, require_https=True) else ""


def site_link(club) -> str:
    """What a club website's Discord link points at: the go address when the feature is on, else the invite."""
    if enabled_for(club) and on_discord(invite_url(club)):
        return go_url(club, absolute=True)
    return invite_url(club)
