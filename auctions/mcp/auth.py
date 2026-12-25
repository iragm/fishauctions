"""Who is calling ``/mcp/``, and what they may do.

Two ``Authorization: Bearer`` credentials: OAuth 2.1 (``django-oauth-toolkit``) and a per-user
:class:`auctions.models.UserAPIKey` (prefix ``ak_``). Session cookies are refused: this is a
CSRF-exempt write endpoint. A credential only narrows its owner's permissions.
"""

from __future__ import annotations

import datetime
import hashlib
import logging
from dataclasses import dataclass
from typing import Any

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)

#: Requests per hour by default. Must exceed :data:`DEFAULT_WRITE_BUDGET`, since writes are
#: requests too.
DEFAULT_RATE_LIMIT = 3000

#: Writes per hour per credential: a ceiling on a runaway or injected agent, not a security
#: boundary. 300 stopped real bulk jobs.
DEFAULT_WRITE_BUDGET = 2000

#: How often ``last_used_at`` is written; hourly is precise enough.
LAST_USED_INTERVAL_SECONDS = 3600

#: Write tools need the ``write`` scope; reads need ``read``.
SCOPE_READ = "read"
SCOPE_WRITE = "write"

#: The superusers' read-only endpoint (:mod:`auctions.mcp.admin`). A token a client asked for with this
#: as its RFC 8707 ``resource`` can't write anywhere, so a leaked admin connection is never a write one.
ADMIN_PATH = "/mcp/admin"


# No per-user opt-in on this endpoint: agents bring their own model and can't exceed their owner's
# permissions. ``is_active`` is still checked on every credential; see :data:`INACTIVE_MESSAGE`.


#: Shown when the account is inactive. Says nothing about why (deleted or banned).
INACTIVE_MESSAGE = "This account is no longer active on this site."


@dataclass
class Refusal:
    """A recognised credential we won't act on, with a reason, answered with 403.

    A 401 would make an OAuth client fetch another valid token and loop with no message.
    """

    message: str


@dataclass
class Credential:
    """An authenticated caller: who they are, what they may do, and what proved it."""

    user: Any
    writes: bool = False
    #: ``"oauth"`` or ``"key"``; keys the rate limit.
    kind: str = ""
    #: The ``UserAPIKey`` or ``AccessToken`` row.
    token: Any = None

    @property
    def rate_limit(self) -> int:
        return getattr(self.token, "rate_limit", None) or DEFAULT_RATE_LIMIT

    @property
    def label(self) -> str:
        """The caller's name for history lines: the OAuth application or the key's name, never the
        client-supplied ``clientInfo``.
        """
        if self.kind == "oauth":
            application = getattr(self.token, "application", None)
            return (getattr(application, "name", "") or "an assistant").strip()
        return (getattr(self.token, "name", "") or "an API key").strip()

    @property
    def cache_key(self) -> str:
        return f"mcp-rate-{self.kind}-{getattr(self.token, 'pk', 'none')}"

    @property
    def write_budget(self) -> int:
        return getattr(self.token, "write_budget", None) or DEFAULT_WRITE_BUDGET

    @property
    def write_cache_key(self) -> str:
        return f"mcp-writes-{self.kind}-{getattr(self.token, 'pk', 'none')}"


#: Clients whose model is shown a result's ``structuredContent`` as well as its text, so the text can
#: be the one-line summary instead of the same JSON again. ChatGPT's Apps SDK documents both as model
#: input; Claude reads the text.
STRUCTURED_CONTENT_CLIENTS = ("chatgpt.com",)


#: The columns that make somebody a site administrator. An agent never acts with them.
SITE_POWER_FIELDS = ("is_superuser", "is_staff")


def ordinary_user(user):
    """The same person as an ordinary member: ``is_superuser`` and ``is_staff`` read False, for this request only.

    Tools reuse the web pages' permission checks, and those say yes to a superuser everywhere. An
    assistant acting for the site's owner on ``/mcp/`` or the palette gets the same reach as anyone else
    with the same club and auction roles; ``/mcp/admin/`` is the one place that reads with more.

    It is a fresh instance, never the credential's own, with the two flags overridden and the ways
    back to the database closed: ``save`` leaves the columns out, ``refresh_from_db`` puts the override
    back, and ``has_perm``/``has_perms``/``has_module_perms`` answer no, because Django's own
    permission backends would otherwise still grant a staff user what their groups say.
    """
    if not getattr(user, "is_authenticated", False) or getattr(user, "pk", None) is None:
        return user
    if not any(getattr(user, field, False) for field in SITE_POWER_FIELDS):
        return user
    fresh = get_user_model()._default_manager.select_related("userdata").get(pk=user.pk)

    def clamp():
        for field in SITE_POWER_FIELDS:
            setattr(fresh, field, False)

    clamp()
    original_save = fresh.save
    original_refresh = fresh.refresh_from_db

    def save(*args, **kwargs):
        update_fields = kwargs.get("update_fields")
        if update_fields is None:
            update_fields = [f.name for f in fresh._meta.concrete_fields if not f.primary_key]
        kwargs["update_fields"] = [f for f in update_fields if f not in SITE_POWER_FIELDS]
        if not kwargs["update_fields"]:
            return None
        return original_save(*args, **kwargs)

    def refresh_from_db(*args, **kwargs):
        result = original_refresh(*args, **kwargs)
        clamp()
        return result

    fresh.save = save
    fresh.refresh_from_db = refresh_from_db
    fresh.has_perm = lambda *args, **kwargs: False
    fresh.has_perms = lambda *args, **kwargs: False
    fresh.has_module_perms = lambda *args, **kwargs: False
    fresh.get_all_permissions = lambda *args, **kwargs: set()
    fresh.get_user_permissions = lambda *args, **kwargs: set()
    fresh.get_group_permissions = lambda *args, **kwargs: set()
    return fresh


def reads_structured_content(credential: Credential | None) -> bool:
    """Whether this credential's client is one of :data:`STRUCTURED_CONTENT_CLIENTS`, by the OAuth
    application's CIMD ``client_id`` URL (which nobody else can claim), never by a self-chosen name."""
    if credential is None or credential.kind != "oauth":
        return False
    client_id = str(getattr(getattr(credential.token, "application", None), "client_id", "") or "").lower()
    if not client_id.startswith("https://"):
        return False
    host = client_id[len("https://") :].split("/", 1)[0]
    return any(host == domain or host.endswith("." + domain) for domain in STRUCTURED_CONTENT_CLIENTS)


def oauth_enabled() -> bool:
    """Whether this deployment is also an OAuth authorization server."""
    return apps.is_installed("oauth2_provider")


def has_ai_agent(user) -> bool:
    """Whether ``user`` has connected an AI agent: a live API key, or a sign-in from one."""
    if not getattr(user, "is_authenticated", False):
        return False
    from auctions.models import UserAPIKey

    cached = getattr(user, "_has_ai_agent", None)
    if cached is not None:
        return cached
    live_key = UserAPIKey.objects.filter(user=user, is_active=True).filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())
    )
    user._has_ai_agent = live_key.exists() or _has_a_sign_in(user)
    return user._has_ai_agent


def _has_a_sign_in(user) -> bool:
    if not oauth_enabled():
        return False
    from oauth2_provider.models import get_refresh_token_model

    return get_refresh_token_model().objects.filter(user=user, revoked__isnull=True).exists()


def bearer_token(request) -> str:
    """The raw credential from ``Authorization: Bearer …``, or an empty string."""
    header = request.META.get("HTTP_AUTHORIZATION", "") or ""
    scheme, _, value = header.partition(" ")
    if scheme.lower() != "bearer":
        return ""
    return value.strip()


def resource_metadata_url(request) -> str:
    """Where clients find out how to authenticate (RFC 9728).

    The path form ``/.well-known/oauth-protected-resource/mcp`` reports ``resource`` as
    ``https://host/mcp``, which Claude requires. Built from the request so every host advertises itself.
    """
    path = (request.path or "/mcp").rstrip("/")
    return request.build_absolute_uri(f"/.well-known/oauth-protected-resource{path}")


def challenge(request) -> str:
    """The ``WWW-Authenticate`` header for a 401. Claude only reads ``resource_metadata`` on a 401."""
    return f'Bearer resource_metadata="{resource_metadata_url(request)}"'


def resource_paths(credential: Credential) -> list[str]:
    """The paths an OAuth credential was issued for (its RFC 8707 ``resource``), without trailing
    slashes. Empty for a key, or for a token whose client named no resource."""
    from urllib.parse import urlsplit

    if credential.kind != "oauth":
        return []
    return [urlsplit(str(uri)).path.rstrip("/") for uri in (getattr(credential.token, "resource", None) or [])]


def is_admin_path(path: str) -> bool:
    path = (path or "").rstrip("/")
    return path == ADMIN_PATH or path.startswith(ADMIN_PATH + "/")


def minted_for_admin(credential: Credential) -> bool:
    """Whether this OAuth credential was issued for the admin endpoint. Such a token never writes."""
    return any(is_admin_path(path) for path in resource_paths(credential))


def is_admin_key(credential: Credential) -> bool:
    """Whether this credential is a ``UserAPIKey`` made for ``/mcp/admin/``."""
    return credential.kind == "key" and bool(getattr(credential.token, "for_admin", False))


def _from_oauth(request) -> Credential | Refusal | None:
    """An OAuth 2.1 access token issued by this site's authorization server."""
    if not oauth_enabled():
        return None
    raw = bearer_token(request)
    if not raw:
        return None
    from oauth2_provider.models import get_access_token_model

    # By ``token_checksum``, as the toolkit's own validator looks it up: ``token`` is an unindexed TEXT
    # column, so matching on it read the whole table on every call.
    checksum = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    token = get_access_token_model().objects.filter(token_checksum=checksum).select_related("user__userdata").first()
    # Expiry and scope together; ``read`` is the floor.
    if token is None or not token.is_valid([SCOPE_READ]):
        return None
    if token.user is not None and not token.user.is_active:
        # The toolkit doesn't check the user, so an inactive account must be refused here.
        return Refusal(INACTIVE_MESSAGE)
    if token.user is None:
        # Client-credentials tokens have no user to act as.
        return None
    credential = Credential(user=token.user, kind="oauth", token=token)
    credential.writes = token.is_valid([SCOPE_WRITE]) and not minted_for_admin(credential)
    return credential


def _from_api_key(request) -> Credential | Refusal | None:
    """A ``UserAPIKey`` in the same Bearer header, identified by the ``ak_`` prefix."""
    from auctions.models import UserAPIKey

    raw = bearer_token(request)
    if not raw.startswith(UserAPIKey.key_prefix):
        return None
    key = UserAPIKey.verify(raw)
    if key is None:
        return None
    if not key.user.is_active:
        return Refusal(INACTIVE_MESSAGE)
    _touch(key)
    # An admin key reads on /mcp/admin/ and nowhere else, exactly like an admin OAuth token.
    return Credential(user=key.user, writes=key.allow_writes and not key.for_admin, kind="key", token=key)


def _touch(key) -> None:
    """Record key use, at most hourly."""
    marker = f"mcp-key-used-{key.pk}"
    if cache.get(marker):
        return
    cache.set(marker, True, timeout=LAST_USED_INTERVAL_SECONDS)
    type(key).objects.filter(pk=key.pk).update(last_used_at=timezone.now())


def authenticate(request) -> Credential | Refusal | None:
    """The caller, a :class:`Refusal`, or ``None`` without a credential.

    The ``ak_`` prefix check runs first because it's cheaper. A Refusal is truthy, so it's never
    overridden by the other credential type.
    """
    if not bearer_token(request):
        return None
    return _from_api_key(request) or _from_oauth(request)


def within_write_budget(credential: Credential) -> bool:
    """Count one write against the hourly budget; False when spent.

    Separate from :func:`within_rate_limit`: this bounds damage from prompt injection. Writes need the
    owner's real permissions, no tool writes over a filter, and this caps the count. Attempts are
    counted, not successes.
    """
    key = credential.write_cache_key
    count = cache.get_or_set(key, 0, timeout=3600)
    if count >= credential.write_budget:
        return False
    try:
        cache.incr(key)
    except ValueError:  # the window expired between the read and the increment
        cache.set(key, 1, timeout=3600)
    return True


def within_rate_limit(credential: Credential) -> bool:
    """A fixed-window counter per credential."""
    key = credential.cache_key
    count = cache.get_or_set(key, 0, timeout=3600)
    if count >= credential.rate_limit:
        return False
    try:
        cache.incr(key)
    except ValueError:  # the window expired between the read and the increment
        cache.set(key, 1, timeout=3600)
    return True


#: Dynamic client registrations per address per window. DCR must be open to anonymous callers, so
#: this bounds the Application table.
DCR_REGISTRATIONS_PER_HOUR = 24
DCR_WINDOW_SECONDS = 3600


def client_ip(request) -> str:
    """The caller's address; see :mod:`auctions.client_ip`. ``"unknown"`` keys one shared bucket."""
    from auctions.client_ip import client_ip as _client_ip

    return _client_ip(request) or "unknown"


def throttle_registration(view):
    """Rate-limit OAuth client registration per address, wrapping the toolkit's DCR view in
    ``fishauctions/urls.py``.
    """
    import functools

    from django.http import JsonResponse

    @functools.wraps(view)
    def guarded(request, *args, **kwargs):
        if request.method not in ("POST", "PUT", "DELETE"):
            return view(request, *args, **kwargs)
        key = f"mcp-dcr-{client_ip(request)}"
        count = cache.get_or_set(key, 0, timeout=DCR_WINDOW_SECONDS)
        if count >= DCR_REGISTRATIONS_PER_HOUR:
            logger.warning("Refused a dynamic client registration from %s: over the hourly limit", key)
            response = JsonResponse(
                {
                    "error": "temporarily_unavailable",
                    "error_description": "Too many client registrations from this address. Try again later.",
                },
                status=429,
            )
            response["Retry-After"] = str(DCR_WINDOW_SECONDS)
            return response
        try:
            cache.incr(key)
        except ValueError:  # the window expired between the read and the increment
            cache.set(key, 1, timeout=DCR_WINDOW_SECONDS)
        return view(request, *args, **kwargs)

    return guarded


def _for_admin(resource) -> bool:
    """Whether a token's RFC 8707 ``resource`` names the admin endpoint."""
    from urllib.parse import urlsplit

    return any(is_admin_path(urlsplit(str(uri)).path) for uri in resource or [])


#: A connection whose live refresh token is older than this has not refreshed lately, so it is not doing
#: anything: a client that reconnected leaves its old grant behind, and that one is not a duplicate.
IN_USE_DAYS = 7


def connected_apps(user) -> list[dict]:
    """What ``user`` has signed in from, one row per application and endpoint, newest first.

    ``{"pk", "admin", "name", "connected", "live", "writes", "connections"}`` each. A connection is
    a refresh token family: rotation adds a row to the family and revokes the one before, so one
    connection holds one live refresh token however often it refreshes. Access tokens last an hour;
    one that has run out says nothing, because the next call refreshes it. ``live`` is a connection
    that can still refresh (or an access token still good), and ``connections`` counts those, and ``in_use`` the ones that refreshed within :data:`IN_USE_DAYS`. The
    admin endpoint is its own row: a connector to ``/mcp/admin/`` beside one to ``/mcp/`` is two
    connectors, not one twice. ``connected`` is the newest token, so roughly the last time it was used.
    """
    if not oauth_enabled():
        return []
    from oauth2_provider.models import get_access_token_model, get_refresh_token_model
    from oauth2_provider.settings import oauth2_settings

    now = timezone.now()
    refresh_cutoff = now - datetime.timedelta(seconds=oauth2_settings.REFRESH_TOKEN_EXPIRE_SECONDS or 0)
    in_use_cutoff = now - datetime.timedelta(days=IN_USE_DAYS)
    rows = {}

    def row_for(token):
        admin = _for_admin(token.resource)
        row = rows.setdefault(
            (token.application_id, admin),
            {
                "pk": token.application_id,
                "admin": admin,
                "name": token.application.name or "An AI agent",
                "connected": token.created,
                "live": False,
                "writes": False,
                "connections": set(),
                "in_use": set(),
                "scope_from": None,
            },
        )
        row["connected"] = max(row["connected"], token.created)
        return row

    access_tokens = get_access_token_model().objects.filter(user=user, application__isnull=False)
    for token in access_tokens.select_related("application"):
        row = row_for(token)
        if not token.is_expired():
            row["live"] = True
        # What it may do is the newest grant's scope, signed out or not: an hour-old token still says it.
        if row["scope_from"] is None or token.created > row["scope_from"]:
            row["scope_from"] = token.created
            row["writes"] = not row["admin"] and SCOPE_WRITE in (token.scope or "").split()
    refresh_tokens = get_refresh_token_model().objects.filter(
        user=user, application__isnull=False, revoked__isnull=True
    )
    for token in refresh_tokens.select_related("application"):
        row = row_for(token)
        if not oauth2_settings.REFRESH_TOKEN_EXPIRE_SECONDS or token.created > refresh_cutoff:
            row["live"] = True
            row["connections"].add(token.token_family or token.pk)
            if token.created > in_use_cutoff:
                row["in_use"].add(token.token_family or token.pk)
    for row in rows.values():
        row["connections"] = len(row["connections"])
        row["in_use"] = len(row["in_use"])
        del row["scope_from"]
    return sorted(rows.values(), key=lambda row: row["connected"], reverse=True)


def disconnect_app(user, application_pk, admin=False) -> bool:
    """End every session ``user`` has with one application on one endpoint (``/mcp/admin/`` when
    ``admin``): access tokens, refresh tokens and grants. Returns True if there was one.
    """
    if not oauth_enabled():
        return False
    from oauth2_provider.models import get_access_token_model, get_grant_model, get_refresh_token_model

    removed = 0
    for model in (get_refresh_token_model(), get_access_token_model(), get_grant_model()):
        rows = model.objects.filter(user=user, application_id=application_pk).only("pk", "resource")
        doomed = [row.pk for row in rows if _for_admin(row.resource) == admin]
        if doomed:
            deleted, _ = model.objects.filter(pk__in=doomed).delete()
            removed += deleted
    return bool(removed)
