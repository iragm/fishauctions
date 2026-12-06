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

import ipaddress
import re
import secrets
from urllib.parse import urlsplit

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
    background = THEME_BACKGROUNDS.get(site.theme, "#ffffff")
    color = site.primary_color if site.theme in ("light", "light_plain") else site.accent_color
    return readable_on(color, background)


def _host_key(host: str) -> str:
    return f"club-site-host:{host}"


def forget_site(site) -> None:
    """Drop every cached lookup for a site's hosts, after anything that changes whether they answer."""
    ours = site_domain()
    hosts = [f"{site.subdomain}.{ours}"] if ours else []
    hosts += list(site.domains.values_list("hostname", flat=True))
    cache.delete_many([_host_key(host) for host in hosts])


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
        if not site.pages.filter(kind=kind).exists() and not site.pages.filter(path=path).exists():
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
    if not pages.filter(form__kind__in=(SiteForm.KIND_CONTACT, SiteForm.KIND_JOIN)).exists():
        found.append({"text": "Visitors have no way to contact you or join.", "kind": "contact"})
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


def page_url(path: str) -> str:
    """Where a page lives on its site: ``/about/``, like WordPress, but ``/notes.html`` as it was typed."""
    if not path:
        return "/"
    return f"/{path}" if "." in path.rsplit("/", 1)[-1] else f"/{path}/"


def main_site_url(path: str) -> str:
    """An address on this site itself, for a club host to send a browser to."""
    scheme = "http" if settings.DEBUG else "https"
    return f"{scheme}://{site_domain()}{path}"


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
        sizes = [f"{name}:{tag[name]}px" for name in ("width", "height") if str(tag.get(name, "")).strip().isdigit()]
        if sizes:
            tag["style"] = ";".join([*sizes, tag.get("style", "")]).strip(";")
    cleaned = sanitize_summernote_html(str(soup), allowed_tags=SITE_TAGS)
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
    return str(soup)


def page_at(site, path: str):
    """(page, redirect_to) for a path: the published page there, or the page it moved to."""
    from .models import SitePage, SitePageRedirect

    page = SitePage.objects.filter(site=site, path=path).first()
    if page:
        return page, None
    moved = SitePageRedirect.objects.filter(site=site, old_path=path).select_related("page").first()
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
    old_path = page.path if page.pk else None
    page.title = title
    page.path = path
    page.body = clean_body(body)
    for field in ("kind", "published", "members_only", "show_in_menu", "menu_order"):
        if field in flags and flags[field] is not None:
            setattr(page, field, flags[field])
    if "form" in flags:
        # None takes the form off the page.
        page.form = flags["form"]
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
    old_path = post_url(post).strip("/") if post.pk else None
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
    """Donors the club thanks on its website: opted in, and given within the last ``SPONSOR_DAYS``."""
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
            "events": [(event, f"{base}{event.pk}/") for event in (upcoming if site.events_upcoming else [])],
            "past_events": [(event, f"{base}{event.pk}/") for event in past],
        }
    if page.kind == "board":
        # Someone taken off the club's member list comes off its public board too.
        return {"officers": site.officers.exclude(member__is_deleted=True)}
    if page.kind == "bap":
        return {"leaderboards": leaderboards(site.club)}
    if page.kind == "sponsors":
        return {
            "sponsors": [
                {"name": vendor.name, "logo": vendor.logo, "website": safe_link(vendor.website)}
                for vendor in sponsors(site.club)
            ]
        }
    return {}


def leaderboards(club) -> list[dict]:
    """The club's breeder award leaderboards, as the club's page here shows them: the top ten in each."""
    from .views.base import _bap_leaderboard

    boards = [("Breeder awards", "bap_points"), ("Breeder awards this year", "bap_points_ytd")]
    if club.separate_hap:
        boards += [("Horticultural awards", "hap_points"), ("Horticultural awards this year", "hap_points_ytd")]
    if club.separate_cap:
        boards += [("Culture awards", "culture_points"), ("Culture awards this year", "culture_points_ytd")]
    found = []
    for title, field in boards:
        rows = [
            # A name, never the email a member without one would otherwise show as: this page is public.
            (rank, member.name or "A member", getattr(member, field))
            for rank, member, _me in _bap_leaderboard(club, field, None)
        ]
        if rows:
            found.append({"title": title, "rows": rows})
    return found


def home_extras(site) -> dict:
    """What every club's home page shows under its own text: what's coming up and the current auction."""
    from django.urls import reverse

    from . import club_events

    club = site.club
    upcoming, _past = club_events.upcoming_events(club, limit=3, exclude_pickups=True)
    events_page = site.pages.filter(kind="events", published=True, members_only=False).first()
    base = page_url(events_page.path) if events_page else ""
    return {
        "coming_up": [(event, f"{base}{event.pk}/" if base else "") for event in upcoming],
        "current_auction": current_auction(club),
        # The club page's Join, for a club that takes members here.
        "join_url": reverse("club_detail", kwargs={"slug": club.slug}) if club.enable_membership else "",
    }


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
    """``(event, events_page)`` for ``<an events page>/<event number>``, or ``(None, None)``.

    An event's own page stays on the club's site, under the events page that lists it.
    """
    from .models import ClubEvent, SitePage

    parent, _, number = (path or "").rpartition("/")
    if not number.isdigit() or len(number) > 12:
        return None, None
    page = SitePage.objects.filter(site=site, path=parent, kind="events").first()
    if page is None:
        return None, None
    event = ClubEvent.objects.filter(club=site.club, pk=int(number), is_deleted=False).first()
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


def footer_links(site) -> list[dict]:
    """The footer's own links, in their order, as the menu's are: ``label``, ``url`` and ``key``."""
    links = site.menu_links.filter(place="footer").order_by("menu_order", "label")
    return [
        {"label": link.label, "url": safe_link(link.url), "key": f"link-{link.pk}", "pk": link.pk}
        for link in links
        if safe_link(link.url)
    ]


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


def menu(site, user=None):
    """The site's menu: its pages and its links, in one order, as ``(label, url)``."""
    items = [
        (page.menu_order, page.title, page_url(page.path), page.pk, f"page-{page.pk}")
        for page in menu_pages(site, user)
    ]
    items += [
        (link.menu_order, link.label, safe_link(link.url), None, f"link-{link.pk}")
        for link in site.menu_links.filter(place="menu")
    ]
    items = [item for item in items if item[2]]
    items.sort(key=lambda item: (item[0], item[1].lower()))
    return [{"label": label, "url": url, "page": pk, "key": key} for _order, label, url, pk, key in items]


def menu_pages(site, user=None):
    from .models import SitePage

    pages = SitePage.objects.filter(site=site, published=True, show_in_menu=True)
    if not is_member(site.club, user):
        pages = pages.filter(members_only=False)
    return pages


def is_member(club, user) -> bool:
    from .models import ClubMember

    if not user or not user.is_authenticated:
        return False
    rows = ClubMember.objects.filter(club=club, user=user, is_deleted=False).select_related(
        "club", "membership_carried_by__club"
    )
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
        if url:
            found.append({"label": label, "url": url, "icon": label.lower()})
    return found


def calendar_links(site) -> dict:
    """Subscribe links for the club's calendar, as the club's page on this site has them."""
    from urllib.parse import quote_plus

    from django.urls import reverse

    if not site.footer_calendar:
        return {}
    ical = main_site_url(reverse("club_events_ical", kwargs={"slug": site.club.url_key}, urlconf=settings.ROOT_URLCONF))
    return {
        "subscribe": re.sub(r"^https?://", "webcal://", ical),
        "google": "https://calendar.google.com/calendar/r?cid=" + quote_plus(ical),
    }


def membership_url(club, user) -> str:
    """The menu's Membership: a member's own card, or the club's page, where anyone else can join."""
    from django.urls import reverse

    from .models import ClubMember

    if not user.is_authenticated:
        return ""
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).only("uuid").first()
    if member is not None:
        return reverse("club_member_by_uuid", kwargs={"slug": club.slug, "uuid": member.uuid})
    return reverse("club_detail", kwargs={"slug": club.slug})


def chrome(request, site, can_edit: bool = False) -> dict:
    """What a club's site draws around its content, on its own pages and on this site's pages under ``/a/``."""
    from django.urls import reverse

    club = site.club
    slug = club.slug
    data = {
        "site": site,
        "club": club,
        "menu": menu(site, request.user),
        "can_edit": can_edit,
        "on_primary": text_on(site.primary_color),
        "on_accent": text_on(site.accent_color),
        "link": link_color(site),
        "link_rgb": ", ".join(str(int(link_color(site)[i : i + 2], 16)) for i in (1, 3, 5)),
        "footer_links": footer_links(site),
        "social_links": social_links(site),
        "calendar": calendar_links(site),
        "analytics_id": site.google_analytics_id if valid_analytics_id(site.google_analytics_id) else "",
        "membership_url": membership_url(club, request.user),
        "sign_out_url": reverse("account_logout"),
    }
    if can_edit:
        data.update(
            {
                # On this host, through /a/: an editor stays on the club's own address.
                "settings_url": reverse("club_site", kwargs={"slug": slug}),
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
