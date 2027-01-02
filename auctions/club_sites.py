"""Club websites: a club's own site, served by this app on the club's domain.

A request whose host belongs to a club's site is answered by ``auctions.club_site_urls`` instead of
the root URLconf (``middleware.ClubSiteHostMiddleware`` picks it). That URLconf serves the club's own
pages at whatever paths the club chose, and mounts the whole of this site under ``/a/``, so a club
owns every other path forever and nothing we add later can collide with one of its pages. Django
prefixes ``/a/`` itself when it builds a link on a club host, because ``reverse`` follows
``request.urlconf``.

A host is answered only when the club has ``Club.site_enabled`` (off until a superuser, or an
approved ``enable_club_site`` proposal, turns it on) and the host is either
``<ClubSite.subdomain>.<SITE_DOMAIN>`` or a verified ``ClubSiteDomain``. Anything else on a club host
404s; an unknown host is left to Django's ``ALLOWED_HOSTS`` as before.

Sign-in never happens on a club host. ``/a/login/`` there sends the visitor to
``club_site_authorize`` on this site, which signs them in the usual way and hands back a random,
single-use code that expires in ``SSO_CODE_SECONDS`` and is only good on the host it was issued for.
The club host checks the ``state`` it put in its own session and starts a session of its own. No
third-party cookie, and Google, Apple and passkeys only ever see this site's domain.
For now only
``<subdomain>.<SITE_DOMAIN>`` hosts are handed codes (``signs_in_here``).

Page bodies are kept as sanitised HTML and sanitised again when shown, so a tighter rule later
reaches old pages too. Every save writes a ``SitePageRevision``; only ``REVISIONS_KEPT`` per page
survive, and nothing about page text goes into ``ClubHistory``.
"""

from __future__ import annotations

import functools
import ipaddress
import re
import secrets
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction

from .html_sanitize import ALLOWED_SUMMERNOTE_TAGS, sanitize_summernote_html

#: Tags a club page keeps: ordinary rich text, pictures, and the embeds ``clean_body`` checks.
SITE_TAGS = ALLOWED_SUMMERNOTE_TAGS | {"img", "iframe"}

#: First path segments a club page can't use: the rest of this site, sign-in, and files.
RESERVED_SEGMENTS = frozenset({"a", "sso", "static", "media", ".well-known"})
#: Whole paths a club page can't use, because they are generated per club.
RESERVED_PATHS = frozenset({"robots.txt", "favicon.ico", "sitemap.xml"})
#: First path segments of this site's own machinery. A bare link to one of these written somewhere in
#: our pages or scripts, followed on a club host where the club has no page there, goes on to ``/a/``.
#: Words a club might use for a page of its own (about, faq, contact) are deliberately not here.
APP_SEGMENTS = frozenset(
    {
        "account",
        "accounts",
        "admin",
        "api",
        "apple",
        "auctions",
        "bids",
        "facebook",
        "google",
        "images",
        "invoices",
        "locations",
        "login",
        "logout",
        "lots",
        "mcp",
        "notifications",
        "o",
        "offline",
        "panel",
        "preferences",
        "qr",
        "signup",
        "speakers",
        "summernote",
        "user",
        "users",
    }
)
#: First segments under ``/a/`` that a club host sends on to this site: accounts, admin and OAuth.
MAIN_SITE_ONLY = frozenset(
    {
        r"\.well-known",
        "3rdparty",
        "admin",
        "apple",
        "confirm-email",
        "email",
        "facebook",
        "google",
        "inactive",
        "login",
        "mcp",
        "o",
        "password",
        "reauthenticate",
        "social",
    }
)
#: Hosts a club page may frame. Anything else in an iframe is dropped when the page is saved and shown.
EMBED_HOSTS = frozenset(
    {
        "docs.google.com",
        "calendar.google.com",
        "drive.google.com",
        "www.google.com",
        "maps.google.com",
        "www.youtube.com",
        "www.youtube-nocookie.com",
        "player.vimeo.com",
        "www.facebook.com",
        "form.jotform.com",
        "www.instagram.com",
    }
)
#: Versions kept per page.
REVISIONS_KEPT = 30
#: How long a sign-in code lives.
SSO_CODE_SECONDS = 60
#: How long a host lookup is cached. Every change that matters forgets it at once; this is a backstop.
HOST_CACHE_SECONDS = 300

_POST_PATH = re.compile(r"^(\d{4})/(\d{2})/(\d{2})/([-\w]+)$")
_PATH_CHARS = re.compile(r"^[A-Za-z0-9._~\-/]*$")
_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")
_ANALYTICS_ID = re.compile(r"^G-[A-Z0-9]{4,16}$")


def site_domain() -> str:
    return (getattr(settings, "SITE_DOMAIN", "") or "").lower().strip(".")


def normalize_path(raw: str | None) -> tuple[str, str]:
    """A page path as stored (no leading or trailing slash), or a problem to show."""
    path = (raw or "").strip()
    path = re.sub(r"/{2,}", "/", path).strip("/")
    if len(path) > 255:
        return "", "That address is too long."
    if not _PATH_CHARS.match(path):
        return "", "Use only letters, numbers, dashes, dots and slashes in an address."
    segments = path.split("/") if path else []
    if any(segment in ("", ".", "..") for segment in segments):
        return "", "That address isn't valid."
    if _POST_PATH.match(path):
        return "", "Dated addresses like 2024/09/03/... are for news posts. Pick another address."
    if segments and (segments[0].lower() in RESERVED_SEGMENTS or path.lower() in RESERVED_PATHS):
        return "", f"/{segments[0]}/ is used by the site itself. Pick another address."
    return path, ""


def normalize_subdomain(raw: str | None) -> tuple[str, str]:
    label = (raw or "").strip().lower()
    if not _LABEL.match(label):
        return "", "Use 1 to 63 lowercase letters, numbers and dashes, not starting or ending with a dash."
    if label in {"www", "staging", "api", "mail", "admin", "sites"}:
        return "", "That name is taken."
    return label, ""


def normalize_hostname(raw: str | None) -> tuple[str, str]:
    """A domain a club typed, as a bare lowercase hostname, or a problem to show."""
    host = (raw or "").strip().lower()
    host = re.sub(r"^[a-z]+://", "", host).split("/")[0].split("?")[0].split("#")[0]
    host = host.rsplit("@", 1)[-1]
    if host.count(":") == 1:
        host = host.split(":")[0]
    host = host.strip(".")
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError:
        return "", "That isn't a domain name."
    try:
        ipaddress.ip_address(host.strip("[]"))
        return "", "Use a domain name, not an IP address."
    except ValueError:
        pass
    labels = host.split(".")
    if len(labels) < 2 or len(host) > 253 or not all(_LABEL.match(label) for label in labels):
        return "", "That isn't a domain name."
    ours = site_domain()
    if ours and (host == ours or host.endswith("." + ours)):
        return "", "That address is this site's own."
    return host, ""


def valid_color(value: str | None) -> bool:
    return bool(_COLOR.match(value or ""))


def valid_analytics_id(value: str | None) -> bool:
    """A Google Analytics 4 measurement ID, safe to write into the page's script."""
    return bool(_ANALYTICS_ID.match(value or ""))


def _luminance(color: str) -> float:
    """WCAG relative luminance of ``#rrggbb``."""

    def channel(hex_pair: str) -> float:
        value = int(hex_pair, 16) / 255
        return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4

    red, green, blue = (channel(color[i : i + 2]) for i in (1, 3, 5))
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(first: str, second: str) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def text_on(color: str) -> str:
    """Black or white, whichever reads better on a background colour (WCAG relative luminance)."""
    if not valid_color(color):
        return "#ffffff"
    # Contrast with white is 1.05 / (L + 0.05); with black, (L + 0.05) / 0.05. They cross at L ~ 0.179.
    return "#000000" if _luminance(color) > 0.179 else "#ffffff"


#: What each theme's text sits on, for working out link colours that read on it.
THEME_BACKGROUNDS = {"light": "#ffffff", "light_plain": "#ffffff", "dark": "#16181c", "app": "#222222"}
#: The deepest tint a panel takes on each theme (footer, cards, help notes). Coloured text is made to read
#: on this, so it reads on the page and on every panel on it too.
PANEL_BACKGROUNDS = {"light": "#e6e9ec", "light_plain": "#e6e9ec", "dark": "#34383e", "app": "#3a3a3a"}


def readable_on(color: str, background: str, ratio: float = 4.5) -> str:
    """``color``, darkened or lightened just enough to read as text on ``background`` (WCAG AA)."""
    if not valid_color(color):
        return "#1f5f8b"
    toward = 0 if _luminance(background) > 0.179 else 255
    channels = [int(color[i : i + 2], 16) for i in (1, 3, 5)]
    for step in range(21):
        mixed = "#" + "".join(f"{round(c + (toward - c) * step / 20):02x}" for c in channels)
        if contrast(mixed, background) >= ratio:
            return mixed
    return "#000000" if toward == 0 else "#ffffff"


def link_color(site) -> str:
    """The colour links take on this site's pages: the club's own, made readable on its theme."""
    background = PANEL_BACKGROUNDS.get(site.theme, "#e6e9ec")
    color = site.primary_color if site.theme in ("light", "light_plain") else site.accent_color
    return readable_on(color, background)


def _mix(color: str, toward: str, amount: float) -> str:
    """``color`` moved ``amount`` (0 to 1) of the way to ``toward``."""
    pairs = zip((int(color[i : i + 2], 16) for i in (1, 3, 5)), (int(toward[i : i + 2], 16) for i in (1, 3, 5)))
    return "#" + "".join(f"{round(a + (b - a) * amount):02x}" for a, b in pairs)


#: The Bootstrap colours a club sets on its theme, and what each is when left blank. Primary is the
#: club's own primary colour; secondary is a grey that suits the theme.
BUTTON_KINDS = ("primary", "secondary", "success", "info", "warning", "danger")
BUTTON_DEFAULTS = {
    "secondary": "#6c757d",
    "success": "#198754",
    "info": "#0b7dad",
    "warning": "#f0ad1f",
    "danger": "#c82333",
}
BUTTON_DEFAULTS_DARK = {**BUTTON_DEFAULTS, "secondary": "#4f565d"}


def button_colors(site) -> dict[str, str]:
    """Each Bootstrap colour on this site: the club's own where it set one, else the theme's default."""
    defaults = BUTTON_DEFAULTS if site.theme in ("light", "light_plain") else BUTTON_DEFAULTS_DARK
    colors = {"primary": site.primary_color if valid_color(site.primary_color) else "#1f5f8b"}
    for kind in BUTTON_KINDS[1:]:
        own = getattr(site, f"{kind}_color", "")
        colors[kind] = own if valid_color(own) else defaults[kind]
    return colors


def palette(site) -> dict[str, dict[str, str]]:
    """Every colour pair the site draws with, worked out so its text reads (WCAG AA, 4.5:1).

    For each kind: the solid fill and the text on it, the same on hover, the colour it takes as text
    or an outline on the page, and an alert's tint with the text on that. Nothing here is set by hand,
    so no club's choice of colour can leave a button's text unreadable."""
    page = THEME_BACKGROUNDS.get(site.theme, "#ffffff")
    result = {}
    for kind, color in button_colors(site).items():
        on = text_on(color)
        # Hover goes darker under white text and lighter under black, so its text keeps reading.
        hover = _mix(color, "#000000" if on == "#ffffff" else "#ffffff", 0.15)
        tint = _mix(color, page, 0.82)
        result[kind] = {
            "fill": color,
            "on": on,
            "hover": hover,
            "on_hover": text_on(hover),
            "text": readable_on(color, PANEL_BACKGROUNDS.get(site.theme, "#e6e9ec")),
            "tint": tint,
            "on_tint": readable_on(color, tint),
            "border": _mix(color, page, 0.55),
            "rgb": ", ".join(str(int(color[i : i + 2], 16)) for i in (1, 3, 5)),
        }
    return result


def palette_css(site) -> str:
    """The Bootstrap colours as CSS, for this site's pages drawn in the club's look. Every value is a
    hex colour from ``palette``, so the result is safe to put in a style element as it is."""
    from django.utils.safestring import mark_safe

    scope = ":is(.club-site-app, .theme-app)"
    rules = []
    for kind, c in palette(site).items():
        rules.append(
            f"{scope} .btn-{kind} {{ --bs-btn-color: {c['on']}; --bs-btn-bg: {c['fill']}; "
            f"--bs-btn-border-color: {c['fill']}; --bs-btn-hover-color: {c['on_hover']}; "
            f"--bs-btn-hover-bg: {c['hover']}; --bs-btn-hover-border-color: {c['hover']}; "
            f"--bs-btn-active-color: {c['on_hover']}; --bs-btn-active-bg: {c['hover']}; "
            f"--bs-btn-active-border-color: {c['hover']}; --bs-btn-disabled-color: {c['on']}; "
            f"--bs-btn-disabled-bg: {c['fill']}; --bs-btn-disabled-border-color: {c['fill']}; }}"
        )
        rules.append(
            f"{scope} .btn-outline-{kind} {{ --bs-btn-color: {c['text']}; --bs-btn-border-color: {c['text']}; "
            f"--bs-btn-hover-color: {c['on']}; --bs-btn-hover-bg: {c['fill']}; "
            f"--bs-btn-hover-border-color: {c['fill']}; --bs-btn-active-color: {c['on']}; "
            f"--bs-btn-active-bg: {c['fill']}; --bs-btn-active-border-color: {c['fill']}; "
            f"--bs-btn-disabled-color: {c['text']}; --bs-btn-disabled-border-color: {c['text']}; }}"
        )
        rules.append(
            f"{scope} :is(.text-bg-{kind}, .badge.bg-{kind}, .bg-{kind}) "
            f"{{ background-color: {c['fill']} !important; color: {c['on']} !important; }}"
        )
        rules.append(f"{scope} :is(.text-{kind}, .link-{kind}) {{ color: {c['text']} !important; }}")
        # Set outright as well as through Bootstrap's variables: the vendor theme sets an alert's colours directly.
        rules.append(
            f"{scope} .alert-{kind} {{ --bs-alert-color: {c['on_tint']}; --bs-alert-bg: {c['tint']}; "
            f"--bs-alert-border-color: {c['border']}; --bs-alert-link-color: {c['on_tint']}; "
            f"color: {c['on_tint']}; background-color: {c['tint']}; border-color: {c['border']}; }}"
        )
        rules.append(f"{scope} .alert-{kind} a:not(.btn) {{ color: {c['on_tint']}; }}")
        # Many alerts here also say text-dark, which is !important and right only on the vendor's bright fills.
        rules.append(
            f"{scope} :is(.alert-{kind}.text-dark, .alert-{kind} .text-dark, .alert-{kind} .alert-link) "
            f"{{ color: {c['on_tint']} !important; }}"
        )
        rules.append(f"{scope} {{ --bs-{kind}-rgb: {c['rgb']}; --bs-{kind}: {c['fill']}; }}")
    return mark_safe("\n".join(rules))  # noqa: S308 -- only hex colours that passed valid_color


def _host_key(host: str) -> str:
    return f"club-site-host:{host}"


def forget_site(site) -> None:
    """Drop every cached lookup for a site's hosts, after anything that changes whether they answer."""
    ours = site_domain()
    hosts = [f"{site.subdomain}.{ours}"] if ours else []
    hosts += list(site.domains.values_list("hostname", flat=True))
    cache.delete_many([_host_key(host) for host in hosts] + [_qr_key(site.club_id)])


def host_of(request) -> str:
    """The request's host as sent, lowercased and without a port. Not validated: callers decide."""
    raw = request.META.get("HTTP_X_FORWARDED_HOST") if settings.USE_X_FORWARDED_HOST else None
    raw = raw or request.META.get("HTTP_HOST") or ""
    host = raw.strip().lower()
    if host.startswith("["):
        return ""
    return host.rsplit(":", 1)[0] if ":" in host else host


def site_for_host(host: str):
    """The enabled ``ClubSite`` a host serves, or None."""
    from .models import ClubSite, ClubSiteDomain

    if not host:
        return None
    key = _host_key(host)
    site_pk = cache.get(key)
    ours = site_domain()
    if site_pk is None:
        site_pk = 0
        if ours and host.endswith("." + ours):
            label = host[: -len(ours) - 1]
            # Exactly a label as subdomains are stored: the collation would also match a trailing space or
            # an accent, and the site would then answer, and take sign-in codes, on that near host too.
            if _LABEL.fullmatch(label):
                found = ClubSite.objects.filter(subdomain=label, club__site_enabled=True).values_list("pk", flat=True)
                site_pk = found.first() or 0
        else:
            found = ClubSiteDomain.objects.filter(
                hostname=host, verified=True, site__club__site_enabled=True
            ).values_list("site_id", flat=True)
            site_pk = found.first() or 0
        cache.set(key, site_pk, HOST_CACHE_SECONDS)
    if not site_pk:
        return None
    sites = ClubSite.objects.select_related("club").filter(pk=site_pk, club__site_enabled=True)
    if not (ours and host.endswith("." + ours)):
        # A cached domain is checked again, so one unverified or moved stops answering at once.
        sites = sites.filter(domains__hostname=host, domains__verified=True)
    return sites.first()


def site_for_club(club, *, create: bool = True):
    """The club's site, made on first use with a subdomain taken from its slug."""
    from .models import ClubSite

    site = ClubSite.objects.filter(club=club).first()
    if site or not create:
        return site
    base = re.sub(r"[^a-z0-9-]", "", (club.slug or "").lower())[:50].strip("-") or f"club{club.pk}"
    label, _ = normalize_subdomain(base)
    label = label or f"club{club.pk}"
    candidate, n = label, 1
    while ClubSite.objects.filter(subdomain=candidate).exists():
        n += 1
        candidate = f"{label[:55]}-{n}"
    site, made = ClubSite.objects.get_or_create(club=club, defaults={"subdomain": candidate})
    if made:
        add_default_pages(site)
    return site


#: The pages a new site starts with: the club's auctions and events, kept up to date for it.
DEFAULT_PAGES = (("events", "Auctions and Events", "events"),)


def add_default_pages(site) -> None:
    from .models import SitePage

    for position, (kind, title, path) in enumerate(DEFAULT_PAGES, start=1):
        taken = SitePage.all_objects.filter(site=site, path=path).exists()
        if not site.pages.filter(kind=kind).exists() and not taken:
            SitePage.objects.create(site=site, kind=kind, title=title, path=path, menu_order=position)


def missing_pages(site) -> list[dict]:
    """What a site is missing that most club sites want, for its settings page: ``{text, kind}`` each,
    ``kind`` being what the page to add would show."""
    from .models import SiteForm, SitePage

    pages = site.pages.filter(published=True)
    kinds = set(pages.values_list("kind", flat=True))
    found = []
    if not pages.filter(path="").exists():
        found.append({"text": "No home page yet: visitors see your club's description.", "kind": "home"})
    if "events" not in kinds:
        found.append({"text": "No page shows your auctions and events.", "kind": "events"})
    if SitePage.KIND_BOARD not in kinds:
        found.append({"text": "No page shows your board.", "kind": SitePage.KIND_BOARD})
    if site.club.enable_breeder_award_program and "bap" not in kinds:
        found.append({"text": "No page shows your Breeder Award Program.", "kind": "bap"})
    if "library" not in kinds:
        articles = public_articles(site.club).count()
        if articles:
            found.append(
                {
                    "text": f"You have {articles} article{'s' if articles != 1 else ''}; add a Library page to show them.",
                    "kind": "library",
                }
            )
    if not pages.filter(form__kind__in=(SiteForm.KIND_CONTACT, SiteForm.KIND_JOIN)).exists():
        found.append({"text": "Visitors have no way to contact you or join.", "kind": "contact"})
    found.extend(home_notes(site))
    return found


def can_edit(user, club) -> bool:
    """Who may change a club's site: its settings editors, once the club's site is turned on."""
    from .views.base import check_club_permission

    if not user.is_authenticated or not club.site_enabled:
        return False
    if user.is_superuser:
        return True
    return any(check_club_permission(user, club, flag) for flag in ("permission_edit_club", "permission_edit_website"))


def can_manage(user, club) -> bool:
    """Who may change a site's address, domains, mail and imports and read form answers: club editors only."""
    from .views.base import check_club_permission

    return can_edit(user, club) and (user.is_superuser or check_club_permission(user, club, "permission_edit_club"))


def set_enabled(club, enabled: bool) -> None:
    club.site_enabled = enabled
    club.save(update_fields=["site_enabled"])
    site = site_for_club(club, create=enabled)
    if site:
        forget_site(site)
        sync_homepage(site)


def sync_homepage(site, moved_from=()) -> None:
    """Keep the club's Website (``Club.homepage``, on its General page) at its website here, once it has
    one: filled in while it is blank, and moved when the website moves. Only a Website on the site's own
    address, a domain already showing it, or a host it just left (``moved_from``) is moved; one anywhere
    else, like an old site still live on a domain added for email or not pointed here yet, is left alone."""
    club = site.club
    if not club.site_enabled:
        return
    ours = (
        {f"{site.subdomain}.{site_domain()}".lower()}
        | {
            hostname.lower()
            for hostname in site.domains.filter(verified=True, mail_only=False).values_list("hostname", flat=True)
        }
        | {host.lower() for host in moved_from if host}
    )
    current = (club.homepage or "").strip()
    host = (urlsplit(current if "//" in current else f"//{current}").hostname or "").lower()
    if current and host not in ours:
        return
    url = site_url(site).rstrip("/")
    if current != url:
        club.homepage = url
        club.save(update_fields=["homepage"])


def own_hosts(site) -> set[str]:
    """Every host this website answers on: its address here and the domains showing it."""
    return {f"{site.subdomain}.{site_domain()}".lower()} | {
        hostname.lower() for hostname in site.domains.filter(mail_only=False).values_list("hostname", flat=True)
    }


def history(club, user, action: str) -> None:
    """A change to the club's website, for the club's history. Page text is never written here."""
    from .models import ClubHistory

    ClubHistory.objects.create(club=club, user=user, action=action[:800], applies_to="SETTINGS")


def site_url(site, request=None) -> str:
    """Where the site answers now: its primary verified domain, or its subdomain."""
    host = primary_host(site) or f"{site.subdomain}.{site_domain()}"
    scheme = "http" if settings.DEBUG else "https"
    return f"{scheme}://{host}/"


#: First segments a link rewritten onto a club's website keeps on this site: files, and the pages a
#: club host would only send straight back here (sign-in, accounts, admin).
_LINKS_STAY = frozenset({"static", "media", "sso", ".well-known"}) | {s.replace("\\", "") for s in MAIN_SITE_ONLY}


def link_base(site) -> str:
    """Where emailed and printed links to a club's website point: its subdomain here, never a custom
    domain. Those links carry tokens (invoices, unsubscribing) and outlive the email, and a custom
    domain's DNS is the club's to point elsewhere, or to let lapse."""
    ours = site_domain()
    if not ours:
        return ""
    scheme = "http" if settings.DEBUG else "https"
    return f"{scheme}://{site.subdomain}.{ours}"


def club_link(base: str, path: str) -> str:
    """``path`` on this site, as an address on a club's website at ``base`` (:func:`link_base`): ``/`` is
    its home page, the rest is under ``/a/``. Blank for files and account pages, which stay here."""
    first = path.lstrip("/").split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
    if first in _LINKS_STAY or not base:
        return ""
    if path in ("", "/") or path[:2] in ("/?", "/#"):
        return base + (path or "/")
    return f"{base}/a{path}"


def on_club_site(text: str, site) -> str:
    """Every link to this site in ``text`` (an email, rendered), pointed at the club's own website by
    :func:`club_link`: an email about a club with a website sends its members there."""
    from django.contrib.sites.models import Site

    base = link_base(site)
    hosts = {site_domain()}
    try:
        hosts.add(Site.objects.get_current().domain.lower())
    except Site.DoesNotExist:
        pass
    hosts = sorted({host for host in hosts if host}, key=len, reverse=True)
    if not hosts or not base:
        return text
    pattern = re.compile(
        r"https?://(?:www\.)?(?:"
        + "|".join(re.escape(host) for host in hosts)
        + r")(?P<path>/[^\s\"'<>]*)?(?=[\s\"'<>]|$)",
        re.IGNORECASE,
    )
    return pattern.sub(lambda match: club_link(base, match.group("path") or "/") or match.group(0), text)


def _qr_key(club_pk) -> str:
    return f"club-qr-host:{club_pk}"


def qr_host(club) -> str:
    """The host a lot label's QR code names: the club's subdomain once it has a live website (``/qr/``
    there goes on to the lot, and the app reads any host), else blank for this site. Cached, as a sheet
    of labels asks once per lot; :func:`forget_site` clears it."""
    if club is None or not getattr(club, "site_enabled", False):
        return ""

    def find():
        site = live_site(club)
        return f"{site.subdomain}.{site_domain()}" if site is not None and site_domain() else ""

    return cache.get_or_set(_qr_key(club.pk), find, 300)


def page_url(path: str) -> str:
    """Where a page lives on its site: ``/about/``, like WordPress, but ``/notes.html`` as it was typed."""
    if not path:
        return "/"
    return f"/{path}" if "." in path.rsplit("/", 1)[-1] else f"/{path}/"


def main_site_url(path: str) -> str:
    """An address on this site itself, for a club host to send a browser to."""
    scheme = "http" if settings.DEBUG else "https"
    return f"{scheme}://{site_domain()}{path}"


def canonical_main_url(request, path: str | None = None) -> str:
    """The one address a page of this site should be indexed under: https, on ``SITE_DOMAIN`` (never
    ``www``, never a club's host), without the query string. ``path`` is the page's own path, as
    ``reverse`` gave it on this request; it defaults to the request's. On a club host that path is
    under ``/a/``, and the address drops the prefix."""
    path = request.path if path is None else path.split("?")[0]
    if getattr(request, "club_site", None) and (path == "/a" or path.startswith("/a/")):
        path = path[2:] or "/"
    return main_site_url(path)


def _embed_allowed(src: str) -> bool:
    parts = urlsplit(src or "")
    return parts.scheme == "https" and (parts.hostname or "") in EMBED_HOSTS


def _image_allowed(src: str) -> bool:
    parts = urlsplit(src or "")
    if parts.scheme in ("http", "https"):
        return bool(parts.hostname)
    return not parts.scheme and not parts.netloc and (src or "").startswith("/")


def clean_body(html: str | None) -> str:
    """A page body as it may be stored and shown: Summernote's rules, plus pictures and the embeds in
    ``EMBED_HOSTS`` (a Google Form, a map, a video), which ordinary rich text on this site never has.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup.find_all(["img", "iframe"]):
        # Embed snippets size themselves with attributes, which the sanitiser drops; style survives.
        # A picture keeps its width only: a fixed height too would stretch it where the page is narrower.
        names = ("width",) if tag.name == "img" else ("width", "height")
        sizes = [f"{name}:{tag[name]}px" for name in names if str(tag.get(name, "")).strip().isdigit()]
        if sizes:
            tag["style"] = ";".join([*sizes, tag.get("style", "")]).strip(";")
    cleaned = sanitize_summernote_html(str(soup), allowed_tags=SITE_TAGS, keep_ids=True, bootstrap_classes=True)
    soup = BeautifulSoup(cleaned, "html.parser")
    for tag in soup.find_all("iframe"):
        if not _embed_allowed(tag.get("src", "")):
            tag.decompose()
            continue
        tag["loading"] = "lazy"
        tag["allowfullscreen"] = ""
        tag["referrerpolicy"] = "strict-origin-when-cross-origin"
        tag.clear()
    for tag in soup.find_all("img"):
        if not _image_allowed(tag.get("src", "")):
            tag.decompose()
            continue
        tag["loading"] = "lazy"
        if tag.get("style"):
            # Pictures scale by their width, never to a height somebody fixed (a phone would stretch them).
            styles = [part for part in tag["style"].split(";") if part.split(":")[0].strip().lower() != "height"]
            tag["style"] = ";".join(styles)
            if not tag["style"].strip():
                del tag["style"]
    return str(soup)


def page_at(site, path: str):
    """(page, redirect_to) for a path: the published page there, or the page it moved to."""
    from .models import SitePage, SitePageRedirect

    page = SitePage.objects.filter(site=site, path=path).first()
    if page:
        return page, None
    moved = (
        SitePageRedirect.objects.filter(site=site, old_path=path, page__deleted_at__isnull=True)
        .select_related("page")
        .first()
    )
    return None, (moved.page if moved else None)


def path_problem(site, path: str, page=None) -> str:
    from .models import SitePage

    taken = SitePage.objects.filter(site=site, path=path)
    if page and page.pk:
        taken = taken.exclude(pk=page.pk)
    if taken.exists():
        return f"Another page is already at /{path}." if path else "The site already has a home page."
    return ""


class PathTaken(ValueError):
    """Another page took the address between the form's check and the save."""


@transaction.atomic
def save_page(site, user, *, page=None, title: str, path: str, body: str, **flags):
    """Create or change a page, keeping a revision and a redirect from an old address."""
    from .models import SitePage, SitePageRedirect, SitePageRevision

    page = page or SitePage(site=site)
    # As stored, not as the instance says: a ModelForm's is_valid() has already written the new path onto it.
    old_path = SitePage.all_objects.filter(pk=page.pk).values_list("path", flat=True).first() if page.pk else None
    page.title = title
    page.path = path
    page.body = clean_body(body)
    for field in ("kind", "published", "members_only", "show_in_menu", "menu_order"):
        if field in flags and flags[field] is not None:
            setattr(page, field, flags[field])
    if "form" in flags:
        # None takes the form off the page.
        page.form = flags["form"]
    # A deleted page still holds its address; a page that takes the address replaces it for good.
    SitePage.all_objects.filter(site=site, path=path, deleted_at__isnull=False).exclude(pk=page.pk).delete()
    try:
        with transaction.atomic():
            page.save()
    except IntegrityError as error:
        raise PathTaken(path_problem(site, path, page) or "Another page is already at that address.") from error
    # A page now at an address frees it from any redirect; the address it left points at it.
    SitePageRedirect.objects.filter(site=site, old_path=path).delete()
    if old_path is not None and old_path != path:
        SitePageRedirect.objects.update_or_create(site=site, old_path=old_path, defaults={"page": page})
    SitePageRevision.objects.create(page=page, saved_by=user, title=page.title, path=page.path, body=page.body)
    stale = list(page.revisions.values_list("pk", flat=True)[REVISIONS_KEPT:])
    if stale:
        SitePageRevision.objects.filter(pk__in=stale).delete()
    return page


#: Days a deleted page can be restored before ``purge_deleted_pages`` forgets it.
DELETED_PAGE_DAYS = 30


def delete_page(page) -> None:
    """Take a page off the site, keeping it and its history for ``DELETED_PAGE_DAYS``."""
    from django.utils import timezone

    page.deleted_at = timezone.now()
    page.save(update_fields=["deleted_at"])


def deleted_pages(site):
    """The site's deleted pages that can still be restored, most recently deleted first."""
    import datetime

    from django.utils import timezone

    from .models import SitePage

    since = timezone.now() - datetime.timedelta(days=DELETED_PAGE_DAYS)
    return SitePage.all_objects.filter(site=site, deleted_at__gte=since).order_by("-deleted_at")


def restore_page(page) -> str:
    """Put a deleted page back where it was. Its address is still free: taking it purges the page.

    A site has one board page, so a board page restored while another shows the board comes back as an
    ordinary page. Returns the sentence saying so, or ``""``.
    """
    from .models import SitePage

    page.deleted_at = None
    note = ""
    if page.kind == SitePage.KIND_BOARD and other_board_page(page.site, page) is not None:
        page.kind = SitePage.KIND_PAGE
        note = "Another page already shows your board, so this one came back as an ordinary page."
    page.save(update_fields=["deleted_at", "kind"])
    return note


def purge_deleted_pages(now=None) -> int:
    """Forget pages deleted more than ``DELETED_PAGE_DAYS`` ago, with their history. Daily."""
    import datetime

    from django.utils import timezone

    from .models import SitePage

    cutoff = (now or timezone.now()) - datetime.timedelta(days=DELETED_PAGE_DAYS)
    _, counts = SitePage.all_objects.filter(deleted_at__lt=cutoff).delete()
    return counts.get(SitePage._meta.label, 0)


def restore_revision(revision, user):
    page = revision.page
    path = revision.path
    if path_problem(page.site, path, page):
        path = page.path
    return save_page(page.site, user, page=page, title=revision.title, path=path, body=revision.body)


#: Days a sponsor stays on the site after its last donation.
SPONSOR_DAYS = 365


def safe_link(raw: str | None) -> str:
    """A link a club typed, if it is one a page may carry: http(s), or a path on its own site."""
    url = (raw or "").strip()
    if "\\" in url or any(ord(char) < 32 for char in url):
        # Browsers read a backslash as a slash, so "/\\evil.example" is another host.
        return ""
    if url.startswith("/") and not url.startswith("//"):
        return url
    if "://" not in url and "." in url.split("/")[0] and ":" not in url.split("/")[0]:
        url = f"https://{url}"
    parts = urlsplit(url)
    return url if parts.scheme in ("http", "https") and parts.hostname else ""


def post_url(post) -> str:
    day = post.published_on
    return f"/{day:%Y}/{day:%m}/{day:%d}/{post.slug}/"


def post_at(site, path: str):
    """The post a ``YYYY/MM/DD/slug`` path names, or None."""
    import datetime

    from .models import SitePost, SitePostRedirect

    match = _POST_PATH.match(path or "")
    if not match:
        return None
    try:
        day = datetime.date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return None
    post = SitePost.objects.filter(site=site, published_on=day, slug=match[4]).first()
    if post is None:
        # An address a post had before its date or slug changed.
        moved = SitePostRedirect.objects.filter(site=site, old_path=path).select_related("post").first()
        post = moved.post if moved else None
    return post


def visible_posts(site, user=None):
    from .models import SitePost

    posts = SitePost.objects.filter(site=site, published=True)
    if not is_member(site.club, user) and not can_edit(user, site.club):
        posts = posts.filter(members_only=False)
    return posts


@transaction.atomic
def save_post(site, *, post=None, title: str, body: str, published_on, slug: str = "", **flags):
    """Create or change a news post; the slug comes from the title unless one is given, unique that day."""
    from django.utils.text import slugify

    from .models import SitePost, SitePostRedirect

    post = post or SitePost(site=site)
    # As stored, not as the instance says: a ModelForm's is_valid() has already written the new date onto it.
    stored = SitePost.objects.filter(pk=post.pk).first() if post.pk else None
    old_path = post_url(stored).strip("/") if stored else None
    post.title = title
    post.body = clean_body(body)
    post.published_on = published_on
    for field in ("published", "members_only"):
        if flags.get(field) is not None:
            setattr(post, field, flags[field])
    # An edited post keeps its slug, so fixing a typo in the title doesn't move it.
    base = slugify(slug or (post.slug if post.pk else "") or title)[:190] or "post"
    for attempt in range(1, 20):
        candidate = base if attempt == 1 else f"{base}-{attempt}"
        if SitePost.objects.filter(site=site, published_on=published_on, slug=candidate).exclude(pk=post.pk).exists():
            continue
        post.slug = candidate
        try:
            with transaction.atomic():
                post.save()
            break
        except IntegrityError:
            continue
    else:
        msg = "Too many posts with that title on that day."
        raise PathTaken(msg)
    new_path = post_url(post).strip("/")
    SitePostRedirect.objects.filter(site=site, old_path=new_path).delete()
    if old_path and old_path != new_path:
        SitePostRedirect.objects.update_or_create(site=site, old_path=old_path, defaults={"post": post})
    return post


def sponsors(club):
    """Donors the club thanks on its website: ``show_on_site`` ticked, and given within the last
    ``SPONSOR_DAYS``. The embed on somebody else's site also needs ``Club.donation_sponsors_embed``.
    """
    import datetime

    from django.utils import timezone

    from .models import DonationVendor

    since = timezone.localdate() - datetime.timedelta(days=SPONSOR_DAYS)
    return DonationVendor.objects.filter(
        club=club, is_deleted=False, show_on_site=True, last_donated_on__gte=since
    ).order_by("name")


def section(page, user=None) -> dict:
    """What a page of a kind other than ``page`` shows under its body."""
    from . import club_events

    site = page.site
    if page.kind == "news":
        return {"posts": [(post, post_url(post)) for post in visible_posts(site, user)[:30]]}
    if page.kind == "events":
        upcoming, past = club_events.upcoming_events(
            site.club,
            limit=site.events_upcoming or None,
            include_past=bool(site.events_past),
            past_limit=site.events_past,
            exclude_pickups=True,
        )
        base = page_url(page.path)
        return {
            "events": [(event, event_link(base, event)) for event in (upcoming if site.events_upcoming else [])],
            "past_events": [(event, event_link(base, event)) for event in past],
        }
    if page.kind == "board":
        # Someone taken off the club's member list comes off its public board too.
        return {"officers": site.officers.exclude(member__is_deleted=True)}
    if page.kind == "bap":
        from .views.base import club_member_rows

        rows = club_member_rows(user, site.club)
        return {"leaderboards": leaderboards(site.club, rows[0] if rows else None)}
    if page.kind == "library":
        return {
            "articles": [
                (doc, doc.get_absolute_url())
                for doc in public_articles(site.club).defer("text", "notes", "error")[:1000]
            ]
        }
    if page.kind == "sponsors":
        return {
            "sponsors": [
                {"name": vendor.name, "logo": vendor.logo, "website": safe_link(vendor.website)}
                for vendor in sponsors(site.club)
            ]
        }
    return {}


def event_actions(club, user) -> dict:
    """What the auctions and events page offers someone who may run the club's auctions or events: a new
    auction when it has none coming (the club page's own prompt), and a new event. Both are on this site's
    pages, which a club's host reaches under ``/a/`` (``reverse`` adds it there)."""
    from urllib.parse import quote_plus

    from django.urls import reverse

    from . import services
    from .views.base import check_club_permission

    if not user.is_authenticated:
        return {}
    found = {}
    if services.can_start_club_auction(user, club) and services.club_needs_an_auction(club):
        found["new_auction_url"] = f"{reverse('create_auction')}?club={quote_plus(club.slug)}"
    may_add_event = ("permission_admin", "permission_manage_auctions", "permission_edit_club")
    if any(check_club_permission(user, club, flag) for flag in may_add_event):
        found["new_event_url"] = reverse("club_event_add", kwargs={"slug": club.slug})
    return found


def public_articles(club):
    """The club's articles anyone may read, signed in or not: what a Library page lists, newest written
    first (by the year on the article, then when it was added)."""
    from django.db.models import F

    from .documents.models import Document
    from .documents.search import web_documents

    return (
        web_documents().filter(club=club, status=Document.READY).order_by(F("year").desc(nulls_last=True), "-createdon")
    )


def leaderboards(club, viewer=None) -> list[dict]:
    """The club's award leaderboards, as the club's page here shows them: one entry per award (breeder,
    and horticultural and culture where the club counts them apart), each with its year-to-date and its
    all-time top ten, and the top ten of each of the club's past years. An award nobody has points in is
    left out. Rows are ``(rank, name, points, is_viewer, breeder_level)``; ``viewer``, the signed-in member looking,
    also sees their own row where they're below the top ten."""
    from .models import ClubMember
    from .views.base import _bap_leaderboard, _bap_past_years

    past_years = _bap_past_years(club, viewer)

    awards = [("bap", "Breeder awards", "bap_points")]
    if club.separate_hap:
        awards.append(("hap", "Horticultural awards", "hap_points"))
    if club.separate_cap:
        awards.append(("culture", "Culture awards", "culture_points"))
    found = []
    for key, title, field in awards:
        periods = []
        for period, period_field in (("ytd", f"{field}_ytd"), ("all", field)):
            board = _bap_leaderboard(club, period_field, viewer)
            ClubMember.prime_bap_levels(club, [member for _rank, member, _me in board])
            rows = [
                (rank, _public_name(member, me), getattr(member, period_field), me, member.bap_level)
                for rank, member, me in board
            ]
            canvas = f"{key}-chart-{period}"
            periods.append(
                {
                    "period": period,
                    "rows": rows,
                    "chart": _points_chart(club, period_field, viewer) if rows else None,
                    "canvas_id": canvas,
                    "data_id": f"{canvas}-data",
                }
            )
        ClubMember.prime_bap_levels(club, [entry[1] for board in past_years.get(key, []) for entry in board["entries"]])
        past = [
            {
                "year": board["year"],
                "rows": [
                    (rank, _public_name(member, me), points, me, member.bap_level)
                    for rank, member, me, points in board["entries"]
                ],
            }
            for board in past_years.get(key, [])
        ]
        if past or any(board["rows"] for board in periods):
            found.append({"key": key, "title": title, "boards": periods, "past": past})
    return found


def _public_name(member, is_viewer=False) -> str:
    from .views.base import public_member_name

    return public_member_name(member, is_viewer)


def _points_chart(club, field, viewer=None):
    """The points-over-time chart (Chart.js data) under a leaderboard, the same one the club's page draws."""
    from .views.base import _club_top10_chart_data, _last_n_month_starts, _ytd_month_starts

    award = {"bap": "points", "hap": "hap_points", "culture": "cap_points"}[field.split("_")[0]]
    ytd = field.endswith("_ytd")
    return _club_top10_chart_data(
        club,
        field,
        award,
        viewer,
        _ytd_month_starts() if ytd else _last_n_month_starts(60),
        is_ytd=ytd,
        label=lambda member: _public_name(member, viewer is not None and member.pk == viewer.pk),
    )


def join_page(site):
    """The site's own page that people join the club on: published, public, with an open join form."""
    from .models import SiteForm

    return (
        site.pages.filter(published=True, members_only=False, form__kind=SiteForm.KIND_JOIN, form__is_open=True)
        .order_by("menu_order", "pk")
        .first()
    )


def join_address(site, user=None) -> str:
    """Where a home page's Join goes: the site's own join page if it has one, else the club page's Join.
    Blank for a club that takes no members, and for someone already in it."""
    from django.urls import reverse

    club = site.club
    if not club.enable_membership or is_member(club, user):
        return ""
    page = join_page(site) if club.allow_joining else None
    return page_url(page.path) if page else reverse("club_detail", kwargs={"slug": club.slug})


def home_extras(site, user=None) -> dict:
    """The home page's own block: what's coming up, and the current auction and Join buttons. How many
    events, whether the buttons show, and whether it comes before the text are the site's to choose."""
    from . import club_events

    club = site.club
    upcoming = []
    if site.home_events:
        upcoming, _past = club_events.upcoming_events(club, limit=site.home_events, exclude_pickups=True)
    events_page = site.pages.filter(kind="events", published=True, members_only=False).first()
    base = page_url(events_page.path) if events_page else ""
    return {
        "coming_up": [(event, event_link(base, event)) for event in upcoming],
        "current_auction": current_auction(club) if site.home_buttons else None,
        "join_url": join_address(site, user) if site.home_buttons else "",
    }


def live_site(club):
    """The club's own website once it's on and its home page is published for everyone; else None."""
    if club is None or not getattr(club, "site_enabled", False):
        return None
    site = site_for_club(club, create=False)
    if site is None or not site.pages.filter(path="", published=True, members_only=False).exists():
        return None
    return site


def event_address(club, event) -> str:
    """An event's page on the club's own website, in full; blank when the club has no live website with
    an events page."""
    site = live_site(club)
    if site is None:
        return ""
    events_page = site.pages.filter(kind="events", published=True, members_only=False).first()
    if events_page is None:
        return ""
    return site_url(site).rstrip("/") + event_path(events_page, event)


def event_path(events_page, event) -> str:
    """An event's own address on the club's site, under the events page that lists it."""
    return f"{page_url(events_page.path)}{event.slug or event.pk}/"


def event_link(base: str, event) -> str:
    """Where a list on the club's site sends someone for one event: an auction's event to the auction,
    which says everything the event would; any other to its page under ``base`` (blank without one)."""
    auction = event.related_auction
    if auction is not None:
        return auction.get_absolute_url()
    return f"{base}{event.slug or event.pk}/" if base else ""


def current_auction(club):
    """The club's auction people are looking for now: the one running or the next one, else the last one."""
    from django.db.models import Q
    from django.utils import timezone

    from .models import Auction

    pinned = club.current_auction
    if pinned and not pinned.is_deleted and pinned.promote_this_auction and not pinned.pretty_much_over:
        # The one the club made current on its club page.
        return pinned
    auctions = Auction.objects.filter(club=club, is_deleted=False, promote_this_auction=True)
    live = auctions.filter(Q(date_end__isnull=True) | Q(date_end__gte=timezone.now())).order_by("date_start")
    return live.first() or auctions.order_by("-date_start").first()


def event_at(site, path: str):
    """``(event, events_page)`` for ``<an events page>/<event slug>``, or ``(None, None)``. The number
    the address used to end in still finds it.

    An event's own page stays on the club's site, under the events page that lists it.
    """
    from .models import ClubEvent, SitePage

    parent, _, key = (path or "").rpartition("/")
    if not key or len(key) > 80 or not re.fullmatch(r"[a-z0-9-]+", key):
        return None, None
    page = SitePage.objects.filter(site=site, path=parent, kind="events").first()
    if page is None:
        return None, None
    events = ClubEvent.objects.filter(club=site.club, is_deleted=False)
    event = events.filter(pk=int(key)).first() if key.isdigit() else events.filter(slug=key).first()
    return (event, page) if event else (None, None)


def home_announcements(site) -> list:
    """The club's latest announcements for its home page, as many as the club chose."""
    from .announcements import latest_for_website

    return latest_for_website(site.club, site.home_announcements) if site.home_announcements else []


def next_menu_position(site) -> int:
    """A menu position after everything already in the menu, so a new page or link goes on the end."""
    from django.db.models import Max

    pages = site.pages.aggregate(top=Max("menu_order"))["top"] or 0
    links = site.menu_links.filter(place="menu").aggregate(top=Max("menu_order"))["top"] or 0
    return max(pages, links) + 1


def next_footer_position(site) -> int:
    from django.db.models import Max

    return (site.menu_links.filter(place="footer").aggregate(top=Max("menu_order"))["top"] or 0) + 1


def footer_links(site, hide=frozenset()) -> list[dict]:
    """The footer's own links, in their order, as the menu's are: ``label``, ``url`` and ``key``.
    Links to an address in ``hide`` (``join_paths``, for a member) are left out."""
    links = site.menu_links.filter(place="footer").order_by("menu_order", "label")
    return [
        {"label": link.label, "url": safe_link(link.url), "key": f"link-{link.pk}", "pk": link.pk}
        for link in links
        if safe_link(link.url) and _bare(safe_link(link.url)) not in hide
    ]


def _bare(url: str) -> str:
    return url.split("#")[0].split("?")[0].rstrip("/") or "/"


def join_paths(site) -> frozenset:
    """The addresses of the site's pages that carry a join form: what a member needn't be offered."""
    from .models import SiteForm

    # Not the home page, even with a join form on it: a member still needs a way home.
    paths = site.pages.filter(form__kind=SiteForm.KIND_JOIN).exclude(path="").values_list("path", flat=True)
    return frozenset(_bare(page_url(path)) for path in paths)


@transaction.atomic
def reorder_footer(site, keys) -> int:
    """Put the footer's links in the order of ``keys`` (``link-<pk>``); others go after, as they were."""
    from .models import SiteMenuLink

    position = 0
    named = set()
    for key in keys or []:
        kind, _, pk = str(key).partition("-")
        if kind != "link" or not pk.isdigit():
            continue
        position += 1
        if SiteMenuLink.objects.filter(site=site, place="footer", pk=int(pk)).update(menu_order=position):
            named.add(int(pk))
    for link in site.menu_links.filter(place="footer").order_by("menu_order", "label"):
        if link.pk not in named:
            position += 1
            SiteMenuLink.objects.filter(pk=link.pk).update(menu_order=position)
    return len(named)


@transaction.atomic
def reorder_menu(site, keys) -> int:
    """Put the menu in the order of ``keys`` (``page-<pk>`` or ``link-<pk>``). Returns how many moved.

    Anything named that isn't this site's is ignored, so a stale or forged list can't touch another club.
    """
    from .models import SiteMenuLink, SitePage

    moved = 0
    named = set()
    position = 0
    for key in keys or []:
        kind, _, pk = str(key).partition("-")
        if not pk.isdigit():
            continue
        model = {"page": SitePage, "link": SiteMenuLink}.get(kind)
        if model is not None:
            position += 1
            rows = model.objects.filter(site=site, pk=int(pk))
            if model is SiteMenuLink:
                rows = rows.filter(place="menu")
            updated = rows.update(menu_order=position)
            moved += updated
            if updated:
                named.add(f"{kind}-{pk}")
    # Whatever the list didn't name (a draft, a members-only page the dragger can't see, a link with an
    # unusable address) goes after it in its old order, rather than keeping a position among the new ones.
    rest = [(page.menu_order, page.title.lower(), SitePage, page.pk, f"page-{page.pk}") for page in site.pages.all()]
    rest += [
        (link.menu_order, link.label.lower(), SiteMenuLink, link.pk, f"link-{link.pk}")
        for link in site.menu_links.filter(place="menu")
    ]
    for _order, _label, model, pk, key in sorted(rest, key=lambda item: (item[0], item[1])):
        if key not in named:
            position += 1
            model.objects.filter(pk=pk).update(menu_order=position)
    return moved


@transaction.atomic
def reorder_board(site, pks) -> int:
    from .models import SiteOfficer

    moved = 0
    for position, pk in enumerate(pks or [], start=1):
        if str(pk).isdigit():
            moved += SiteOfficer.objects.filter(site=site, pk=int(pk)).update(order=position)
    return moved


#: The words a member's club permissions give them on the board list, most senior first.
PERMISSION_ROLES = (
    ("permission_admin", "Club admin"),
    ("permission_edit_club", "Club settings"),
    ("permission_money", "Treasurer"),
    ("permission_manage_auctions", "Auctions"),
    ("permission_edit_website", "Website"),
    ("permission_send_announcements", "Announcements"),
    ("permission_manage_bap", "Breeder awards"),
    ("permission_manage_donations", "Donations"),
    ("permission_add_edit", "Membership"),
    ("permission_export", "Membership"),
    ("permission_view", "Membership"),
)


def share_origin(club) -> str:
    """Where a link someone shares begins: the club's own website, under ``/a/`` where this site's pages
    are on a club's host, once it has one; this site otherwise. A shared auction keeps the club's look."""
    from django.contrib.sites.models import Site

    site = site_for_club(club, create=False) if club and club.site_enabled else None
    if site:
        host = primary_host(site)
        if host:
            from .club_domains import points_here

            # A domain that no longer comes here is never handed out; the address here always works.
            if points_here(host) is not True:
                host = ""
        host = host or f"{site.subdomain}.{site_domain()}"
        scheme = "http" if settings.DEBUG else "https"
        return f"{scheme}://{host}/a"
    return f"https://{Site.objects.get_current().domain}"


def current_auction_address(club) -> str:
    """The address of the link that always goes to the club's running or next auction, as a club's site
    writes it: under ``/a/``, where this site's own pages are on a club's host."""
    from django.urls import reverse

    return "/a" + reverse("club_current_auction", kwargs={"slug": club.slug}, urlconf=settings.ROOT_URLCONF)


def menu(site, user=None, hide=frozenset()):
    """The site's menu: its pages and its links, in one order, as ``(label, url)``.

    A link to the club's current auction is left out while the club has no auction at all, and so is
    anything at an address in ``hide`` (``join_paths``, for a member).
    """
    items = [
        (page.menu_order, page.title, page_url(page.path), page.pk, f"page-{page.pk}")
        for page in menu_pages(site, user)
    ]
    items += [
        (link.menu_order, link.label, safe_link(link.url), None, f"link-{link.pk}")
        for link in site.menu_links.filter(place="menu")
    ]
    items = [item for item in items if item[2] and _bare(item[2]) not in hide]
    auction_link = current_auction_address(site.club)
    if any(item[2].rstrip("/") == auction_link.rstrip("/") for item in items) and current_auction(site.club) is None:
        items = [item for item in items if item[2].rstrip("/") != auction_link.rstrip("/")]
    items.sort(key=lambda item: (item[0], item[1].lower()))
    return [{"label": label, "url": url, "page": pk, "key": key} for _order, label, url, pk, key in items]


def menu_pages(site, user=None):
    from .models import SitePage

    pages = SitePage.objects.filter(site=site, published=True, show_in_menu=True)
    if not is_member(site.club, user):
        pages = pages.filter(members_only=False)
    return pages


def is_member(club, user) -> bool:
    from .views.base import club_member_rows

    if not user or not user.is_authenticated:
        return False
    rows = club_member_rows(user, club)
    # Joining is a click, so a club that charges dues shows members-only pages to paid members only.
    return any(not club.charges_dues or row.renews_through.is_paid_member for row in rows)


# ---------------------------------------------------------------------------------------------- sign-in


def signs_in_here(host: str) -> bool:
    """Whether a host may be handed a sign-in code. ``<subdomain>.<SITE_DOMAIN>`` always may: this site
    answers for it whatever a club does with its own DNS. A club's own domain may only while DNS shows it
    still points here (``club_domains.points_here``), since whoever moved it could otherwise collect codes.
    """
    from . import club_domains

    ours = site_domain()
    if not ours or not site_for_host(host):
        return False
    return host.endswith("." + ours) or club_domains.points_here(host) is True


def primary_host(site) -> str:
    """The verified domain a site's other hosts send visitors to, or blank to stay where they are."""
    domain = site.domains.filter(verified=True, is_primary=True).values_list("hostname", flat=True).first()
    return domain or ""


def _code_key(code: str) -> str:
    return f"club-site-sso:{code}"


def issue_code(user, host: str, state: str) -> str:
    code = secrets.token_urlsafe(32)
    cache.set(_code_key(code), {"user": user.pk, "host": host, "state": state}, SSO_CODE_SECONDS)
    return code


def redeem_code(code: str, host: str, state: str):
    """The account a code was issued to, once, on the host and state it was issued for."""
    from django.contrib.auth.models import User

    if not code or not state:
        return None
    key = _code_key(code)
    value = cache.get(key)
    # Whoever deletes it first owns it, so a code raced from two tabs signs in at most once.
    if not value or not cache.delete(key):
        return None
    if value.get("host") != host or not secrets.compare_digest(str(value.get("state")), str(state)):
        return None
    return User.objects.filter(pk=value.get("user"), is_active=True).first()


# ---------------------------------------------------------------------------------------------- pictures

#: The longest side a picture is kept at. Bigger is only bytes: a club page is at most this wide.
PICTURE_MAX_SIDE = 1600
#: How small and how big the logo in the header can be dragged, in pixels tall.
LOGO_MIN = 20
LOGO_MAX = 160


def shrink_picture(data: bytes, max_side: int = PICTURE_MAX_SIDE, keep: str = "") -> tuple[bytes, str] | None:
    """A picture made no bigger than ``max_side`` and re-saved: ``(bytes, extension)``, or None if it isn't one.

    Re-saving is also what makes an upload safe to serve: only pixels survive, never what else a file held.
    A picture with transparency stays a PNG (a logo); anything else becomes a JPEG. ``keep`` (``.jpg``,
    ``.png`` or ``.webp``) saves it in that format instead, for a file whose name is already fixed.
    """
    from io import BytesIO

    from PIL import Image, ImageOps

    try:
        with Image.open(BytesIO(data)) as picture:
            # A small file can still unpack to gigabytes: nothing a camera makes is this big.
            if picture.size[0] * picture.size[1] > MAX_PICTURE_PIXELS:
                return None
            picture.draft("RGB", (max_side, max_side))
            picture.load()
            picture = ImageOps.exif_transpose(picture)
            picture.thumbnail((max_side, max_side))
            transparent = picture.mode in ("RGBA", "LA", "PA") or (
                picture.mode == "P" and "transparency" in picture.info
            )
            out = BytesIO()
            if keep in (".jpg", ".jpeg"):
                picture.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
                return out.getvalue(), keep
            if keep == ".webp":
                picture.convert("RGBA" if transparent else "RGB").save(out, format="WEBP", quality=85)
                return out.getvalue(), keep
            if transparent or keep == ".png":
                picture.convert("RGBA").save(out, format="PNG", optimize=True)
                return out.getvalue(), ".png"
            picture.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
            return out.getvalue(), ".jpg"
    except Exception:
        return None


def shrink_upload(upload, max_side: int = PICTURE_MAX_SIDE):
    """An uploaded picture shrunk and re-saved, as a file a model's ImageField can take; else as it was."""
    from django.core.files.base import ContentFile, File
    from django.db.models.fields.files import FieldFile

    # A file already saved (the form left unchanged) or nothing at all stays as it is.
    if not isinstance(upload, File) or isinstance(upload, FieldFile):
        return upload
    upload.seek(0)
    shrunk = shrink_picture(upload.read(), max_side)
    upload.seek(0)
    if shrunk is None:
        return upload
    data, extension = shrunk
    stem = (upload.name or "picture").rsplit(".", 1)[0][:80] or "picture"
    return ContentFile(data, name=f"{stem}{extension}")


MAX_PICTURE_PIXELS = 60_000_000
#: Biggest picture an editor may send to a page, before it's shrunk.
MAX_PICTURE_UPLOAD = 15 * 1024 * 1024


def save_picture(site, upload) -> tuple[str, str]:
    """A picture put on a page in the editor: ``(url, problem)``. Kept as the site's own file, shrunk."""
    import hashlib

    from django.core.files.base import ContentFile
    from django.core.files.storage import default_storage

    from .models import SiteMedia

    if upload is None:
        return "", "Pick a picture."
    if upload.size > MAX_PICTURE_UPLOAD:
        return "", "That picture is too big. Try one under 15 MB."
    shrunk = shrink_picture(upload.read())
    if shrunk is None:
        return "", "That isn't a picture this site can use. Try a JPEG or PNG."
    data, extension = shrunk
    digest = hashlib.sha256(data).hexdigest()
    media = SiteMedia.objects.filter(site=site, source_hash=digest).first()
    if media is None:
        name = f"club_sites/{site.pk}/pictures/{digest[:32]}{extension}"
        if not default_storage.exists(name):
            name = default_storage.save(name, ContentFile(data))
        media, _ = SiteMedia.objects.get_or_create(
            site=site,
            source_hash=digest,
            defaults={"source_url": "", "name": name, "copied": True, "size": len(data)},
        )
    return default_storage.url(media.name), ""


# ---------------------------------------------------------------------------------------------- around every page


def social_links(site) -> list[dict]:
    """The club's Facebook, Discord and Instagram that the footer shows, as ``{label, url, icon}``."""
    club = site.club
    found = []
    for label, value, shown in (
        ("Facebook", club.facebook_page, site.footer_facebook),
        ("Discord", club.discord_invite_link, site.footer_discord),
        ("Instagram", club.instagram, site.footer_instagram),
    ):
        url = safe_link(value) if shown else ""
        if url and label == "Discord":
            from auctions import club_discord

            url = club_discord.site_link(club) or url
        if url:
            found.append({"label": label, "url": url, "icon": label.lower()})
    return found


def calendar_links(site, *, footer=True) -> dict:
    """Subscribe links for the club's calendar, as the club's page on this site has them: Google is the
    club's own calendar when it's shared. ``footer`` leaves them out when the site turned them off there."""
    from urllib.parse import quote_plus

    from django.urls import reverse

    if footer and not site.footer_calendar:
        return {}
    ical = main_site_url(reverse("club_events_ical", kwargs={"slug": site.club.url_key}, urlconf=settings.ROOT_URLCONF))
    return {
        "subscribe": re.sub(r"^https?://", "webcal://", ical),
        "google": site.club.google_calendar_public_url
        or "https://calendar.google.com/calendar/r?cid=" + quote_plus(ical),
    }


def membership_url(club, user) -> str:
    """The menu's Membership: a member's own card, or the club's page, where anyone else can join."""
    from django.urls import reverse

    from .views.base import club_member_for

    if not user.is_authenticated:
        return ""
    member = club_member_for(user, club)
    if member is not None:
        return reverse("club_member_by_uuid", kwargs={"slug": club.slug, "uuid": member.uuid})
    return reverse("club_detail", kwargs={"slug": club.slug})


def chrome(request, site, can_edit: bool = False) -> dict:
    """What a club's site draws around its content, on its own pages and on this site's pages under ``/a/``."""
    from django.urls import reverse

    club = site.club
    slug = club.slug
    # A member isn't offered Join; an editor still sees every item, to arrange them.
    hide = join_paths(site) if not can_edit and is_member(club, request.user) else frozenset()
    data = {
        "site": site,
        "club": club,
        "menu": menu(site, request.user, hide),
        "can_edit": can_edit,
        "on_primary": text_on(site.primary_color),
        "on_accent": text_on(site.accent_color),
        "link": link_color(site),
        "link_rgb": ", ".join(str(int(link_color(site)[i : i + 2], 16)) for i in (1, 3, 5)),
        # Called by the template only where it is drawn (every /a/ page; the club's own pages only in the
        # app theme): dozens of contrast sums otherwise thrown away.
        "palette_css": functools.partial(palette_css, site),
        "footer_links": footer_links(site, hide),
        "social_links": social_links(site),
        "calendar": calendar_links(site),
        "analytics_id": site.google_analytics_id if valid_analytics_id(site.google_analytics_id) else "",
        "membership_url": membership_url(club, request.user),
        "sign_out_url": reverse("account_logout"),
        "tools": club_tools(request.user, club),
    }
    if can_edit:
        data.update(
            {
                # On this host, through /a/: an editor stays on the club's own address.
                "settings_url": reverse("club_site", kwargs={"slug": slug}),
                # The short name is on the club's General page, which only its club editors open.
                "club_edit_url": reverse("club_edit", kwargs={"slug": slug}) + "#id_abbreviation"
                if can_manage(request.user, club)
                else "",
                # Everything the editing tools post to is on this host, through /a/, where the session is.
                "menu_order_url": reverse("club_site_order", kwargs={"slug": slug, "what": "menu"}),
                "footer_order_url": reverse("club_site_order", kwargs={"slug": slug, "what": "footer"}),
                "board_order_url": reverse("club_site_order", kwargs={"slug": slug, "what": "board"}),
                "dialog_url": reverse("club_site_dialog", kwargs={"slug": slug, "what": "WHAT"}).replace("WHAT/", ""),
                "picture_url": reverse("club_site_picture", kwargs={"slug": slug}),
                "logo_url": reverse("club_site_logo", kwargs={"slug": slug}),
            }
        )
    return data


def club_tools(user, club) -> list[dict]:
    """The links to run the club, for its club site's menu: what the club page's sidebar holds, each only
    for someone with the permission its page asks for, in groups. Empty for anyone without a permission.
    One query for the member, one for the current auction."""
    from django.urls import reverse

    from .views.base import CLUB_PERMISSION_FIELDS, MEMBER_LIST_PERMISSIONS, club_member_for

    if not getattr(user, "is_authenticated", False):
        return []
    member = None
    if not user.is_superuser:
        member = club_member_for(user, club)
        if member is None or not any(getattr(member, field) for field in CLUB_PERMISSION_FIELDS):
            return []

    def has(*names):
        return member is None or member.permission_admin or any(getattr(member, name) for name in names)

    slug = {"slug": club.slug}
    groups = []
    links = [("Auctions and events", reverse("club_detail", kwargs=slug) + "?tab=auctions")]
    if has(*MEMBER_LIST_PERMISSIONS):
        links.append(("Members", reverse("club_admin", kwargs=slug)))
    if has("permission_send_announcements"):
        links.append(("Announcements", reverse("club_announcements", kwargs=slug)))
    if has("permission_view"):
        links.append(("Map", reverse("club_member_map", kwargs=slug)))
    from .documents.search import can_use_library

    if can_use_library(user):
        links.append(("Library", reverse("library") + f"?club={club.slug}"))
    groups.append({"label": "Club", "links": links})
    auction = club.current_auction if club.current_auction_id else None
    if auction is not None and has("permission_manage_auctions"):
        auction_slug = {"slug": auction.slug}
        links = [("People", reverse("auction_tos_list", kwargs=auction_slug)), ("Lots", auction.view_lot_link)]
        if not auction.is_online:
            links += [
                ("Set lot winners", auction.set_lot_winners_link),
                ("Checkout", reverse("auction_quick_checkout", kwargs=auction_slug)),
                ("Print labels", reverse("auction_printing", kwargs=auction_slug)),
            ]
        groups.append({"label": auction.title, "links": links})
    links = []
    if club.enable_breeder_award_program and has("permission_manage_bap"):
        bap = reverse("club_bap_lots", kwargs=slug)
        if auction is not None:
            # As the sidebar has it: the current auction's lots waiting on a decision.
            bap += "?" + urlencode({"query": f"auction:{auction.slug} pending"})
        links.append(("Breeder awards", bap))
    if has("permission_money", "permission_edit_club"):
        links.append(("Treasurer's report", reverse("club_treasurer_report", kwargs=slug)))
    if club.enable_donation_tracking and has("permission_manage_donations"):
        links.append(("Donation tracking", reverse("club_donation_vendors", kwargs=slug)))
    if has("permission_view"):
        links += [
            ("Print barcodes", reverse("club_barcode_labels", kwargs=slug)),
            ("Club stats", reverse("club_stats", kwargs=slug)),
        ]
    if has("permission_edit_club"):
        links.append(("Setup", reverse("club_setup", kwargs=slug)))
    elif has("permission_edit_website"):
        # The website sits under Setup; someone who may edit only the website gets it here.
        links.append(("Website settings", reverse("club_site", kwargs=slug)))
    if has("permission_view"):
        links.append(("Club history", reverse("club_history", kwargs=slug)))
    if links:
        groups.append({"label": "Manage", "links": links})
    return groups


def other_board_page(site, page=None):
    """The site's board page other than ``page``: a site has one board, so it has one board page."""
    from .models import SitePage

    pages = SitePage.objects.filter(site=site, kind=SitePage.KIND_BOARD)
    if page is not None and page.pk:
        pages = pages.exclude(pk=page.pk)
    return pages.first()


# ---------------------------------------------------------------------------------------------- visits

#: The cookie that says this browser was counted as a visitor today, so it is counted once a day.
VISITOR_COOKIE = "club_site_seen"
VISIT_DAYS = 90


def count_visit(request, site, path: str) -> bool:
    """Count a page shown to a visitor: the page, where they came from, and, once a day per browser,
    the visitor. Editors, crawlers and automated browsers aren't counted. Answers whether this browser
    should now be marked as counted today (``VISITOR_COOKIE``)."""
    from django.db.models import F
    from django.utils import timezone

    from .crawlers import is_automated_browser, is_crawler
    from .models import ClubSiteVisit

    if request.method != "GET" or can_edit(request.user, site.club):
        return False
    agent = request.META.get("HTTP_USER_AGENT", "")
    if not agent or is_crawler(request) or is_automated_browser(agent):
        return False
    today = timezone.localdate()
    counts = [(ClubSiteVisit.KIND_PAGE, "/" + path.strip("/")[:250])]
    came_from = urlsplit(request.META.get("HTTP_REFERER", "")).hostname or ""
    if came_from and came_from.lower() != host_of(request):
        counts.append((ClubSiteVisit.KIND_FROM, came_from.lower()[:255]))
    new_visitor = request.COOKIES.get(VISITOR_COOKIE) != today.isoformat()
    if new_visitor:
        counts.append((ClubSiteVisit.KIND_VISITORS, ""))
    try:
        for kind, key in counts:
            row = {"site": site, "day": today, "kind": kind, "key": key}
            if not ClubSiteVisit.objects.filter(**row).update(count=F("count") + 1):
                try:
                    with transaction.atomic():
                        ClubSiteVisit.objects.create(**row, count=1)
                except IntegrityError:
                    ClubSiteVisit.objects.filter(**row).update(count=F("count") + 1)
    except Exception:
        # A count is never worth a page that doesn't load.
        import logging

        logging.getLogger(__name__).exception("Couldn't count a club website visit")
        return False
    return new_visitor


def visit_numbers(site, days: int = VISIT_DAYS) -> dict:
    """The site's visitors and page views a day, its most-read pages and the sites that send visitors."""
    from datetime import timedelta

    from django.db.models import Sum
    from django.utils import timezone

    from .models import ClubSiteVisit

    today = timezone.localdate()
    since = today - timedelta(days=days - 1)
    rows = ClubSiteVisit.objects.filter(site=site, day__gte=since)
    visitors = dict(rows.filter(kind=ClubSiteVisit.KIND_VISITORS).values_list("day", "count"))
    views = dict(
        rows.filter(kind=ClubSiteVisit.KIND_PAGE).values("day").annotate(n=Sum("count")).values_list("day", "n")
    )
    labels, visitor_counts, view_counts = [], [], []
    for offset in range(days):
        day = since + timedelta(days=offset)
        labels.append(day.strftime("%b %-d"))
        visitor_counts.append(visitors.get(day, 0))
        view_counts.append(views.get(day, 0))

    def top(kind):
        recent = rows.filter(kind=kind, day__gte=today - timedelta(days=29))
        return list(recent.values("key").annotate(n=Sum("count")).order_by("-n", "key")[:15].values_list("key", "n"))

    return {
        "chart": {
            "labels": labels,
            "datasets": [
                {"label": "Visitors", "data": visitor_counts, "borderColor": "#36a2eb", "fill": False},
                {"label": "Page views", "data": view_counts, "borderColor": "#ff9f40", "fill": False},
            ],
        },
        "visitors": sum(visitor_counts),
        "views": sum(view_counts),
        "top_pages": top(ClubSiteVisit.KIND_PAGE),
        "top_from": top(ClubSiteVisit.KIND_FROM),
        "days": days,
    }


# ---------------------------------------------------------------------------------------------- search engines


def plain_text(html: str | None) -> str:
    """The words of some HTML, tags gone and whitespace collapsed to single spaces."""
    text = BeautifulSoup(html or "", "html.parser").get_text(" ")
    return re.sub(r"\s+", " ", text).strip()


def describe(text: str | None, limit: int = 155) -> str:
    """``text`` (HTML or plain) cut to about ``limit`` characters on a word boundary, with an ellipsis."""
    text = plain_text(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0] if " " in text[:limit] else text[:limit]
    return cut.rstrip(" ,.;:-") + "…"


def absolute_url(site, url: str) -> str:
    """``url`` (a path on the club's site, or already absolute) as a full address on its primary host."""
    from urllib.parse import urljoin

    return urljoin(site_url(site), url or "")


def first_image(site, html: str | None) -> str:
    """The address of the first picture in some HTML, or blank."""
    img = BeautifulSoup(html or "", "html.parser").find("img", src=True)
    return absolute_url(site, img["src"]) if img else ""


def logo_url(site) -> str:
    """The club's logo as a full address, or blank."""
    try:
        return absolute_url(site, site.club.icon.url) if site.club.icon else ""
    except ValueError:
        return ""


def json_ld(data) -> str:
    """``data`` as JSON for a ``<script type="application/ld+json">``, with ``<``, ``>`` and ``&``
    escaped so nothing a club typed can close the tag. Safe to render as it is."""
    import json

    from django.core.serializers.json import DjangoJSONEncoder
    from django.utils.safestring import mark_safe

    text = json.dumps(data, cls=DjangoJSONEncoder, ensure_ascii=False)
    return mark_safe(text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))  # noqa: S308


def seo(site, request, *, title, html_body=None, path="/", image=None, noindex=False, kind="website", structured=()):
    """What a page's ``<head>`` says to search engines and link previews, as the ``seo`` the base template reads.

    ``html_body`` gives the description (its first ~155 characters) and, unless ``image`` is given, the
    picture (its first ``<img>``, else the club's logo). The canonical address is on the primary host.
    """
    club = site.club
    description = describe(html_body) or describe(club.description) or club.name
    picture = image or first_image(site, html_body) or logo_url(site)
    return {
        "title": title,
        "description": description,
        "url": absolute_url(site, path),
        "image": picture,
        "type": kind,
        "noindex": noindex,
        "json_ld": [json_ld(item) for item in structured if item],
    }


def organization_ld(site) -> dict:
    """schema.org ``Organization`` for the club, for its home page."""
    data = {"@context": "https://schema.org", "@type": "Organization", "name": site.club.name, "url": site_url(site)}
    logo = logo_url(site)
    if logo:
        data["logo"] = logo
    # The club's own pages elsewhere: the invite itself, never the go address that sorts members from visitors.
    same_as = [
        site.club.discord_invite_link if link["label"] == "Discord" else link["url"] for link in social_links(site)
    ]
    if same_as:
        data["sameAs"] = same_as
    return data


def event_ld(site, event, path: str, image: str = "") -> dict:
    """schema.org ``Event`` for one of the club's events."""
    from django.utils import timezone

    start = timezone.localtime(event.date_start)
    end = timezone.localtime(event.date_end) if event.date_end else None
    if event.all_day:
        # An all-day event stores an exclusive end, so the last day is the day before.
        import datetime

        starts = start.date().isoformat()
        ends = (end.date() - datetime.timedelta(days=1)).isoformat() if end else ""
    else:
        starts = start.isoformat()
        ends = end.isoformat() if end else ""
    data = {
        "@context": "https://schema.org",
        "@type": "Event",
        "name": event.title,
        "startDate": starts,
        "url": absolute_url(site, path),
        "eventStatus": "https://schema.org/EventCancelled" if event.cancelled else "https://schema.org/EventScheduled",
        "organizer": {"@type": "Organization", "name": site.club.name, "url": site_url(site)},
    }
    if ends and ends != starts:
        data["endDate"] = ends
    description = describe(event.description)
    if description:
        data["description"] = description
    if event.location:
        data["eventAttendanceMode"] = "https://schema.org/OfflineEventAttendanceMode"
        data["location"] = {"@type": "Place", "name": event.location, "address": event.location}
    if image:
        data["image"] = image
    return data


def sitemap_entries(site) -> list[tuple[str, object]]:
    """``(path, last changed)`` for every address search engines may list: public pages, posts and the
    events an events page shows. ``last changed`` is a datetime, or None."""
    from . import club_events
    from .models import SitePost

    entries = []
    pages = list(site.pages.filter(published=True, members_only=False))
    if not any(page.path == "" for page in pages) and not site.pages.filter(path="").exists():
        # No home page yet: the club's own one, with its events and auction.
        entries.append(("/", None))
    entries.extend((page_url(page.path), page.updated_on) for page in pages)
    posts = SitePost.objects.filter(site=site, published=True, members_only=False).order_by("-published_on")
    entries.extend((post_url(post), post.updated_on) for post in posts)
    events_page = next((page for page in pages if page.kind == "events"), None)
    if events_page is not None:
        upcoming, past = club_events.upcoming_events(
            site.club,
            limit=site.events_upcoming or None,
            include_past=bool(site.events_past),
            past_limit=site.events_past,
            exclude_pickups=True,
        )
        shown = list(upcoming) if site.events_upcoming else []
        # An auction's event is the auction's page, which isn't the club's to list.
        entries.extend(
            (event_path(events_page, event), event.updated_at)
            for event in [*shown, *past]
            if event.related_auction is None
        )
    return entries


def sitemap_xml(site) -> str:
    """The site's sitemap, as the XML search engines read."""
    from xml.sax.saxutils import escape

    rows = []
    for path, changed in sitemap_entries(site):
        lastmod = f"<lastmod>{changed.date().isoformat()}</lastmod>" if changed else ""
        rows.append(f"<url><loc>{escape(absolute_url(site, path))}</loc>{lastmod}</url>")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + "\n".join(rows) + "\n</urlset>\n"
    )


HOME_WORDS = 300
#: What follows a town in a typed address and is not a state.
_COUNTRIES = frozenset({"usa", "us", "u.s.a.", "u.s.", "united states", "united states of america", "canada"})


def meeting_place(club) -> tuple[str, str]:
    """``(town, state)`` read from the club's typed location (``"123 Main St, Town, ST 12345, USA"``), blank when unsure."""
    parts = [part.strip() for part in (club.location or "").split(",") if part.strip()]
    while parts and parts[-1].lower() in _COUNTRIES:
        parts.pop()
    if not parts:
        return "", ""
    if len(parts) == 1:
        return ("" if parts[0][0].isdigit() else parts[0]), ""
    state = re.match(r"[A-Za-z][A-Za-z .]*", parts[-1])
    town = parts[-2]
    return ("" if town[0].isdigit() else town), (state.group(0).strip() if state else "")


def home_notes(site) -> list[dict]:
    """Notes on the home page's own words, for the settings page: long enough, and says where the club meets."""
    home = site.pages.filter(path="", published=True).first()
    if home is None:
        return []
    text = plain_text(clean_body(home.body))
    link = site_url(site) + "?edit=1"
    notes = []
    words = len(text.split())
    if words < HOME_WORDS:
        notes.append(
            {
                "text": f"Your home page has {words} word{'s' if words != 1 else ''}. Pages with {HOME_WORDS} or more do better in search.",
                "kind": "home_edit",
                "url": link,
            }
        )
    town, state = meeting_place(site.club)
    if town and not re.search(r"(?<!\w)" + re.escape(town) + r"(?!\w)", text, re.IGNORECASE):
        place = f"{town}, {state}" if state else town
        notes.append(
            {
                "text": f"Say where you meet: your home page doesn't mention {place}.",
                "kind": "home_edit",
                "url": link,
            }
        )
    return notes
