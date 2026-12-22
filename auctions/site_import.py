"""Bring a club's old website over to its ``ClubSite``, as it was: WordPress in full, anything else page by page.

A WordPress site is read from what WordPress publishes to anyone (``/wp-json/wp/v2/pages`` and ``posts``, and the home page),
so nothing needs a password. What comes over:

- every published page, at the address it had; the home page's own text when WordPress built it from a theme.
- every published post, at ``/YYYY/MM/DD/<slug>/`` like WordPress kept it.
- each WPForms form, rebuilt as a ``SiteForm`` on the page that showed it. Payment fields are not copied.
- the menu, from the home page's first navigation: pages in it go in the menu, other links become menu links.
- pictures and PDFs the pages use, from the old site's uploads (on any address WordPress knew itself by) and
  other files of the same site, copied here (``SiteMedia``). A page points at the copy from the start;
  ``copy_media`` fetches them a batch at a time afterwards, trying a picture's ``srcset`` copies when its
  ``src`` can't be had.
- WordPress shortcodes the club's site has no use for are removed; payment buttons are counted for the report.

Links to the old site become links on the club's own site, and links to this site go under ``/a/``.
Importing again updates pages by address (keeping their versions, and whether the club unpublished them)
and the forms it made before; posts already here and the club's own forms are left alone.

Any other site (Wix, GoDaddy, Squarespace, hand-written HTML) is crawled instead (``_HtmlImporter``): the
home page and the pages its menus link to, on the same host (and in the site's own folder on a shared host
such as ``someone.wixsite.com/club``), at most ``MAX_HTML_PAGES`` read, ``MAX_HTML_FETCHES`` tried and
``HTML_IMPORT_SECONDS`` spent, after which what was read is saved. It is crawled only when the site answers
like one that isn't WordPress (``NotWordPress``); a WordPress that times out or refuses stops the import,
so pages already imported from it aren't overwritten by a crawl. Each page keeps its
main content (``<main>``/``<article>``, else the block holding most of the text) without the navigation,
header, footer, cookie banner or the builder's own chrome, and its pictures, from the site or the builder's
picture host, are copied like WordPress's. A page whose words the browser draws (much of Wix) comes out empty
from the server and is reported, never guessed at. No posts or forms come over from these sites.

Every fetch is to a public address (``fetch`` refuses private and local ones, at every redirect), bounded
in size and time. Files come from the old site's own addresses, or from a ``/wp-content/uploads/`` path
anywhere (fetched as safely as any other).
"""

from __future__ import annotations

import hashlib
import html
import ipaddress
import json
import logging
import os
import posixpath
import re
import secrets
import socket
import time
import urllib.request
from urllib.parse import unquote, urljoin, urlsplit

import certifi
import requests
import urllib3
from bs4 import BeautifulSoup
from bs4.element import PreformattedString
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.text import slugify

from . import club_sites

logger = logging.getLogger(__name__)

TIMEOUT = 20
MAX_BYTES = 15 * 1024 * 1024
#: Club newsletters run large.
MAX_PDF_BYTES = 50 * 1024 * 1024
MAX_REDIRECTS = 3
#: Seconds one file may take, however slowly it trickles in.
DEADLINE = 120
#: A JSON listing page bigger than this isn't a club's WordPress.
MAX_LISTING_BYTES = 8 * 1024 * 1024
#: Files copied for one site, and bytes all told.
MAX_FILES = 2000
MAX_SITE_BYTES = 2 * 1024 * 1024 * 1024
MAX_LIST_PAGES = 10
#: Lines of "what's being brought over" the import page shows as it goes.
STEPS_KEPT = 300
MEDIA_PER_RUN = 25
#: How long the editor shows the last import's report.
REPORT_SECONDS = 7 * 24 * 3600
#: How long one import holds the site, so two can't run over each other.
LOCK_SECONDS = 1800
#: Files copied from the old site, by the extension in their address. No SVG: it can carry script.
COPIED_EXTENSIONS = {
    ".jpg": "image",
    ".jpeg": "image",
    ".png": "image",
    ".gif": "image",
    ".webp": "image",
    ".pdf": "pdf",
}
#: Other addresses a WordPress site may have known itself by, kept at most.
MAX_EXTRA_HOSTS = 5
#: Files that failed, named in the report.
MAX_FAILED_LISTED = 20
#: A WordPress shortcode: ``[name attrs]`` or ``[/name]``.
_SHORTCODE = re.compile(r"\[(/?)([A-Za-z][\w-]*)((?:\s[^\[\]]*)?)\]")
_WPFORMS_SHORTCODE = re.compile(r"\[wpforms\b[^\[\]]*?\bid\s*=\s*\D{0,8}?(\d+)[^\[\]]*\]", re.IGNORECASE)
_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; club-website-import)"}

_SKIPPED_FIELDS = {"name", "email", "hidden", "html", "divider", "pagebreak", "captcha", "content", "entry-preview"}
_FIELD_KINDS = {
    "text": "text",
    "textarea": "long",
    "phone": "phone",
    "number": "number",
    "number-slider": "number",
    "select": "choice",
    "radio": "choice",
    "date-time": "date",
    "url": "text",
    "address": "long",
}


class ImportProblem(Exception):
    """Something the importer can't get past, with the sentence to show, and the HTTP status that caused it."""

    def __init__(self, message: str = "", status: int | None = None):
        super().__init__(message)
        self.status = status


class NotAPage(ImportProblem):
    """An address that answered with something other than a web page, its body never read."""


class NotWordPress(ImportProblem):
    """The site answered, and isn't WordPress: read it page by page instead."""


# ------------------------------------------------------------------------------------------- fetching


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    if ip.version == 6:
        if ip in _NAT64 or ip.ipv4_mapped or ip.sixtofour or ip.teredo:
            return False
        # ::a.b.c.d, the old IPv4-compatible form.
        if int(ip) >> 32 == 0:
            return False
    return ip.is_global


def _public_address(host: str) -> str:
    """One address ``host`` resolves to, checked public. The connection goes to this address, so a second
    lookup can't land somewhere else.
    """
    try:
        addresses = [info[4][0] for info in socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)]
    except (OSError, UnicodeError) as error:
        msg = f"Couldn't find {host}."
        raise ImportProblem(msg) from error
    if not addresses or not all(_is_public(address) for address in addresses):
        msg = f"{host} isn't a public website."
        raise ImportProblem(msg)
    return addresses[0].split("%")[0]


def _through_proxy() -> bool:
    """Whether this server reaches the web through a configured proxy, which then does the lookup itself."""
    return bool(urllib.request.getproxies().get("https"))


def _open(parts, address: str):
    """A streaming response for ``parts`` from exactly ``address``, the certificate checked for its host name."""
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    headers = {**_HEADERS, "Host": parts.hostname}
    timeout = urllib3.Timeout(connect=10, read=TIMEOUT)
    if parts.scheme == "https":
        pool = urllib3.HTTPSConnectionPool(
            address,
            port=parts.port or 443,
            server_hostname=parts.hostname,
            assert_hostname=parts.hostname,
            cert_reqs="CERT_REQUIRED",
            # The same trust store requests would use, so a deployment's own CA setting still applies.
            ca_certs=os.environ.get("REQUESTS_CA_BUNDLE") or certifi.where(),
            timeout=timeout,
            retries=False,
        )
    else:
        pool = urllib3.HTTPConnectionPool(address, port=parts.port or 80, timeout=timeout, retries=False)
    return pool.urlopen("GET", target, headers=headers, redirect=False, preload_content=False)


def fetch(url: str, max_bytes: int = MAX_BYTES, html_only: bool = False) -> tuple[bytes, str, str]:
    """``(body, content type, final url)`` from a public web address, following a few redirects, within
    ``max_bytes`` and ``DEADLINE`` seconds all told. With ``html_only``, an answer that says it isn't HTML
    raises ``NotAPage`` before its body is read.
    """
    deadline = time.monotonic() + DEADLINE
    for _hop in range(MAX_REDIRECTS + 1):
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            msg = "That isn't a web address."
            raise ImportProblem(msg)
        address = _public_address(parts.hostname)
        try:
            if _through_proxy():
                response = requests.get(url, timeout=TIMEOUT, allow_redirects=False, stream=True, headers=_HEADERS)
                status, headers, chunks = response.status_code, response.headers, response.iter_content(65536)
            else:
                response = _open(parts, address)
                status, headers, chunks = response.status, response.headers, response.stream(65536)
            try:
                if status in (301, 302, 303, 307, 308):
                    url = urljoin(url, headers.get("Location", ""))
                    continue
                if status != 200:
                    msg = f"{url} answered {status}."
                    raise ImportProblem(msg, status=status)
                content_type = headers.get("Content-Type", "")
                if html_only and content_type and "html" not in content_type.lower():
                    msg = f"{url} isn't a page."
                    raise NotAPage(msg)
                body = bytearray()
                for chunk in chunks:
                    body += chunk
                    if len(body) > max_bytes:
                        msg = f"{url} is too big to copy."
                        raise ImportProblem(msg)
                    if time.monotonic() > deadline:
                        msg = f"{url} is too slow."
                        raise ImportProblem(msg)
                return bytes(body), content_type, url
            finally:
                response.close()
        except (requests.RequestException, urllib3.exceptions.HTTPError) as error:
            msg = f"Couldn't reach {parts.hostname}."
            raise ImportProblem(msg) from error
    msg = f"{url} redirects too many times."
    raise ImportProblem(msg)


#: Free site hosts that keep many people's sites on one host, each site under its own folder, with how
#: many folders name one site: ``someone.wixsite.com/club``, ``sites.google.com/view/club``.
PATH_HOSTED = {"wixsite.com": 1, "sites.google.com": 2}


def wordpress_base(raw: str | None) -> tuple[str, str]:
    """``(https://host, problem)`` from whatever was typed for the old site's address. On a host in
    ``PATH_HOSTED`` the folder naming the site is kept too (``https://someone.wixsite.com/club``).
    """
    raw = (raw or "").strip()
    if not raw:
        return "", "What's the old website's address?"
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.port:
        return "", "That isn't a web address."
    host = parts.hostname.lower()
    return f"{parts.scheme}://{host}{_site_folder(host, parts.path)}", ""


def _site_folder(host: str, path: str) -> str:
    """The folder naming one site on a host in ``PATH_HOSTED`` (``/club``), else ``""``."""
    depth = next((depth for shared, depth in PATH_HOSTED.items() if host == shared or host.endswith("." + shared)), 0)
    folders = [folder for folder in unquote(path or "").split("/") if folder][:depth]
    if not depth or len(folders) < depth or any(not re.fullmatch(r"[\w.~-]+", folder) for folder in folders):
        return ""
    return "/" + "/".join(folders)


def _split_base(base: str) -> tuple[str, str]:
    """``(https://host, /folder)`` from a base ``wordpress_base`` gave."""
    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")


def not_wordpress(base: str) -> str:
    return (
        f"{base} doesn't look like a WordPress site, so nothing was imported. "
        "Add your pages here and copy the text across instead."
    )


#: What a site that isn't WordPress answers for ``/wp-json/``. A 401, 403 or 429 is a WordPress (or its
#: firewall) saying no, and a network failure says nothing: neither means the site should be crawled.
_NO_WORDPRESS_STATUS = {400, 404, 405, 410, 501}


def _listing(base: str, kind: str, fetch) -> list[dict]:
    """The published rows of one kind. ``NotWordPress`` when the site answers like one that isn't; any
    other first-page failure is an ``ImportProblem`` that stops the import.
    """
    rows = []
    for number in range(1, MAX_LIST_PAGES + 1):
        url = f"{base}/wp-json/wp/v2/{kind}?per_page=100&page={number}&status=publish"
        try:
            body, _type, _url = fetch(url, max_bytes=MAX_LISTING_BYTES)
        except ImportProblem as error:
            if number > 1:
                break
            if error.status in _NO_WORDPRESS_STATUS:
                raise NotWordPress(not_wordpress(base)) from error
            msg = f"{base} couldn't be read, so nothing was imported: {error}"
            raise ImportProblem(msg) from error
        try:
            batch = json.loads(body)
        except ValueError as error:
            if number > 1:
                break
            raise NotWordPress(not_wordpress(base)) from error
        if not isinstance(batch, list) or not batch:
            break
        rows += [row for row in batch if isinstance(row, dict)]
        if len(batch) < 100:
            break
    return rows


# ------------------------------------------------------------------------------------------ content


def _text(value) -> str:
    if isinstance(value, dict):
        value = value.get("rendered", "")
    return html.unescape(BeautifulSoup(value or "", "html.parser").get_text(" ", strip=True))


def _rendered(value) -> str:
    return value.get("rendered", "") if isinstance(value, dict) else (value or "")


class _Importer:
    def __init__(self, site, base: str, user, fetch, folder: str = ""):
        self.site = site
        self.base = base
        #: The folder of a shared host the site lives in (``/club``), read only by ``_HtmlImporter``.
        self.folder = folder
        self.user = user
        self.fetch = fetch
        host = urlsplit(base).hostname
        bare = host.removeprefix("www.")
        self.hosts = {bare, "www." + bare}
        self.alternates: dict[str, list[str]] = {}
        self.payment_buttons = 0
        self.live_forms: dict[str, list] = {}
        self.report = {"pages": 0, "posts": 0, "forms": 0, "menu": 0, "files": 0, "problems": [], "steps": []}
        self.forms_by_source = {}
        self.media_count = site.media.count()
        self.home_imported = False

    def problem(self, text: str) -> None:
        if len(self.report["problems"]) < 50:
            self.report["problems"].append(text)

    def step(self, text: str) -> None:
        """What's being brought over now, saved as it happens so the import page can show it."""
        self.report["steps"] = [*self.report["steps"], text][-STEPS_KEPT:]
        save_report(self.site, {**self.report, "state": "running", "source": self.base})

    # A link or picture address as the club's site should have it.
    def local(self, url: str) -> str | None:
        """The old site's own address as a path on the club's site, or ``None`` when it's somewhere else."""
        parts = urlsplit(urljoin(self.base + "/", url))
        if (parts.hostname or "").lower() not in self.hosts:
            return None
        path = parts.path or "/"
        return path + (f"?{parts.query}" if parts.query else "") + (f"#{parts.fragment}" if parts.fragment else "")

    def learn_hosts(self, addresses) -> None:
        """Count other addresses WordPress knows itself by (``home``, page links, ``guid``s) as this site."""
        from .club_sites import own_hosts

        ours = set(own_hosts(self.site))
        for address in addresses:
            host = (urlsplit(address if isinstance(address, str) else "").hostname or "").lower()
            if not host or host in ours or len(self.hosts) >= 2 + 2 * MAX_EXTRA_HOSTS:
                continue
            try:
                ipaddress.ip_address(host)
            except ValueError:
                bare = host.removeprefix("www.")
                self.hosts |= {bare, "www." + bare}

    def _copyable(self, url: str) -> str | None:
        """``url`` as one file's address (no query), when it is a picture or PDF worth copying, else ``None``.

        A ``/wp-content/uploads/`` file counts on any address; anything else only on the old site's own.
        """
        parts = urlsplit(urljoin(self.base + "/", url or ""))
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if "/wp-content/uploads/" not in parts.path and parts.hostname.lower() not in self.hosts:
            return None
        if posixpath.splitext(parts.path)[1].lower() not in COPIED_EXTENSIONS:
            return None
        # One file is one file, whatever query string a page adds to it.
        return f"{parts.scheme}://{parts.netloc}{parts.path}"

    @staticmethod
    def _srcset(value: str) -> list[str]:
        """The addresses in a ``srcset``, the biggest first."""
        found = []
        for item in (value or "").split(","):
            bits = item.split()
            if not bits:
                continue
            weight = 0.0
            match = re.match(r"^(\d+(?:\.\d+)?)([wx])$", bits[-1]) if len(bits) > 1 else None
            if match:
                weight = float(match.group(1)) * (1 if match.group(2) == "w" else 1000)
            found.append((weight, bits[0]))
        return [url for _weight, url in sorted(found, key=lambda pair: -pair[0])]

    def picture(self, source: str, srcset: str = "") -> str:
        """A picture's address on the club's site. The ``srcset`` copies are kept as fallbacks for when the
        ``src`` can't be fetched, and stand in for it when it isn't a file this importer can copy.
        """
        primary = self._copyable(source)
        spares = []
        for candidate in self._srcset(srcset):
            absolute = self._copyable(candidate)
            if absolute and absolute != primary and absolute not in spares:
                spares.append(absolute)
        if primary is None and spares:
            source, primary, spares = spares[0], spares[0], spares[1:]
        if primary and spares:
            self.alternates[primary] = [*self.alternates.get(primary, []), *spares][:10]
        return self.link(source)

    def media_url(self, url: str) -> str | None:
        """Where a copied file will be served, or ``None`` for anything not worth copying."""
        from .models import SiteMedia

        absolute = self._copyable(url)
        if absolute is None:
            return None
        extension = posixpath.splitext(urlsplit(absolute).path)[1].lower()
        digest = hashlib.sha256(absolute.encode()).hexdigest()
        media = SiteMedia.objects.filter(site=self.site, source_hash=digest).first()
        if media is None:
            if self.media_count >= MAX_FILES:
                self.problem(f"Only the first {MAX_FILES} pictures and files are copied.")
                return None
            media = SiteMedia.objects.create(
                site=self.site,
                source_hash=digest,
                source_url=absolute[:1000],
                name=f"club_sites/{self.site.pk}/{digest[:24]}{extension}",
            )
            self.media_count += 1
        elif media.failed:
            # Named again, so tried again.
            SiteMedia.objects.filter(pk=media.pk).update(failed=False)
        return default_storage.url(media.name)

    def link(self, url: str) -> str:
        url = (url or "").strip()
        if not url or url.startswith(("#", "mailto:", "tel:")):
            return url
        copied = self.media_url(url)
        if copied:
            return copied
        path = self.local(url)
        if path is not None:
            return path
        ours = club_sites.site_domain()
        parts = urlsplit(url)
        if ours and (parts.hostname or "").lower() in (ours, "www." + ours):
            return "/a" + (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        return url

    @staticmethod
    def _form_containers(soup) -> list:
        """The outermost WPForms elements in ``soup``: the container div, or a bare ``<form>``."""
        found = []
        for element in soup.select("div.wpforms-container, form.wpforms-form, form[id^=wpforms-form-]"):
            if not any(parent is earlier for earlier in found for parent in element.parents):
                found.append(element)
        return found

    @staticmethod
    def _form_number(element) -> str:
        for tag in (element, *element.select("form, [id]")):
            match = re.search(r"(\d+)$", tag.get("id") or "")
            if match:
                return match.group(1)
        return ""

    def _live_forms(self, link: str) -> list:
        """The form markup on the live page at ``link``, for a form WordPress only builds in the browser."""
        if not link:
            return []
        if link not in self.live_forms:
            self.live_forms[link] = []
            try:
                body, _type, _url = self.fetch(link)
            except ImportProblem as problem:
                self.problem(f"A form at {link} wasn't read: {problem}")
            else:
                soup = BeautifulSoup(body, "html.parser")
                self.live_forms[link] = [
                    element for element in self._form_containers(soup) if element.select_one(".wpforms-field")
                ]
        return self.live_forms[link]

    def _take_shortcodes(self, soup) -> list[str]:
        """Take WordPress shortcodes out of the text. ``[wpforms id="N"]`` ids are returned, payment buttons
        counted, and an enclosing shortcode's text stays.
        """
        wanted = []
        for node in soup.find_all(string=True):
            if isinstance(node, PreformattedString) or "[" not in node:
                continue
            text = str(node)
            wanted += _WPFORMS_SHORTCODE.findall(text)

            def drop(match, text=text):
                closing, name, attributes = match.groups()
                lowered = name.lower()
                if lowered == "wp_paypal" and not closing:
                    self.payment_buttons += 1
                # Bare ``[like this]`` is more likely typed text than a shortcode, unless it closes elsewhere.
                known = bool(closing) or "=" in attributes or "_" in name or f"[/{name}]" in text
                return "" if known else match.group(0)

            cleaned = _SHORTCODE.sub(drop, text)
            if cleaned != text:
                node.replace_with(cleaned)
        return wanted

    def convert(self, content: str, title: str, slug: str, link: str = ""):
        """``(body, form)``: a WordPress page's HTML as the club's site keeps it, and its rebuilt form."""
        soup = BeautifulSoup(content or "", "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        # Forms WordPress drew as markup, and ones only named by a shortcode. A form with nothing in it
        # (the browser fills it in) is read from the live page.
        pending = [(container, self._form_number(container)) for container in self._form_containers(soup)]
        pending += [(None, number) for number in self._take_shortcodes(soup)]
        forms = []
        for container, number in pending:
            if container is not None and container.select_one(".wpforms-field"):
                source = container
            else:
                live = [e for e in self._live_forms(link) if all(e is not used for used in forms)]
                source = next((element for element in live if number and self._form_number(element) == number), None)
                source = source or next(iter(live), None)
                if source is None:
                    if container is not None:
                        self.problem(f"A form on “{title}” couldn't be read: add it again with the form tool.")
                    continue
            forms.append(source)
        form = None
        for element in forms:
            built = self.rebuild_form(element, title, slug)
            if form is None:
                form = built
            elif built is not form:
                self.problem(f"“{title}” had more than one form; only the first is on the page.")
        for container, _number in pending:
            if container is not None:
                container.decompose()
        for image in soup.find_all("img"):
            source = image.get("data-src") or image.get("src") or ""
            srcset = image.get("srcset") or image.get("data-srcset") or ""
            for attribute in ("srcset", "sizes", "data-src", "data-srcset", "loading"):
                image.attrs.pop(attribute, None)
            image["src"] = self.picture(source, srcset)
        for anchor in soup.find_all("a", href=True):
            anchor["href"] = self.link(anchor["href"])
        return str(soup), form

    def rebuild_form(self, container, page_title: str, slug: str):
        """A ``SiteForm`` for one WPForms form. One this importer made before is updated; a club's own isn't."""
        from .club_site_forms import SiteFormFieldFormSet
        from .models import SiteForm

        heading = container.select_one(".wpforms-title")
        title = (heading.get_text(" ", strip=True) if heading else "") or page_title or "Form"
        self.step(f"Form: {title}")
        words = f"{slug} {title}".lower()
        if "contact" in words:
            kind = SiteForm.KIND_CONTACT
        elif "join" in words or "member" in words:
            kind = SiteForm.KIND_JOIN
        elif "newsletter" in words or "mailing" in words:
            kind = SiteForm.KIND_MAILING
        elif "regist" in words or "sign-up" in words or "signup" in words:
            kind = SiteForm.KIND_EVENT
        else:
            kind = SiteForm.KIND_GENERAL
        questions = []
        for field in container.select("div.wpforms-field"):
            classes = [name for name in field.get("class", []) if name.startswith("wpforms-field-")]
            wp_kind = classes[0][len("wpforms-field-") :] if classes else "text"
            if wp_kind.startswith("payment") or wp_kind in ("credit-card", "stripe-credit-card", "paypal-commerce"):
                self.problem(f"The payment on “{title}” wasn't copied: set its price on the form.")
                continue
            if wp_kind in _SKIPPED_FIELDS:
                continue
            label_tag = field.select_one(".wpforms-field-label")
            if label_tag is None:
                continue
            required = bool(label_tag.select_one(".wpforms-required-label"))
            for marker in label_tag.select(".wpforms-required-label"):
                marker.decompose()
            label = label_tag.get_text(" ", strip=True)[:200]
            if not label:
                continue
            options = [option.get_text(" ", strip=True) for option in field.select("option") if option.get("value")]
            options += [item.get_text(" ", strip=True) for item in field.select("li label")]
            options = [option for option in options if option]
            our_kind = _FIELD_KINDS.get(wp_kind, "text")
            if wp_kind == "checkbox":
                our_kind = "choices" if len(options) > 1 else "checkbox"
            if our_kind in ("choice", "choices") and not options:
                our_kind = "text"
            questions.append(
                {"label": label, "kind": our_kind, "required": required, "choices": "\n".join(options[:50])}
            )
        source = f"{urlsplit(self.base).hostname}#{container.get('id') or title}"[:200]
        if source in self.forms_by_source:
            return self.forms_by_source[source]
        site_form = SiteForm.objects.filter(site=self.site, source=source).first()
        if site_form is None:
            site_form = SiteForm.objects.create(site=self.site, title=title[:200], kind=kind, source=source)
        data = {
            "fields-TOTAL_FORMS": str(len(questions)),
            "fields-INITIAL_FORMS": "0",
            "fields-MIN_NUM_FORMS": "0",
            "fields-MAX_NUM_FORMS": "1000",
        }
        for index, question in enumerate(questions):
            prefix = f"fields-{index}-"
            data.update(
                {
                    prefix + "label": question["label"],
                    prefix + "kind": question["kind"],
                    prefix + "choices": question["choices"],
                    prefix + "order": str(index),
                }
            )
            if question["required"]:
                data[prefix + "required"] = "on"
        formset = SiteFormFieldFormSet(data, instance=site_form)
        if formset.is_valid():
            site_form.fields.all().delete()
            formset.save()
        else:
            self.problem(f"Some questions on “{title}” couldn't be copied.")
        self.forms_by_source[source] = site_form
        self.report["forms"] += 1
        return site_form

    def other_addresses(self, rows: list[dict]) -> list[str]:
        """Addresses WordPress gives for itself: the REST root's ``url`` and ``home``, and the ``guid``s it made."""
        found = []
        try:
            body, _type, _url = self.fetch(self.base + "/wp-json/", max_bytes=MAX_LISTING_BYTES)
            root = json.loads(body)
            if isinstance(root, dict):
                found += [root.get("url"), root.get("home")]
        except (ImportProblem, ValueError):
            pass
        # A row's own link can be anywhere (a page that only redirects to Facebook), so it is never taken
        # as the site's. A guid in WordPress's own form (?p=12, ?page_id=3) is the address it was made on.
        for row in rows:
            guid = row.get("guid")
            guid = guid.get("rendered") if isinstance(guid, dict) else guid
            if isinstance(guid, str) and re.search(r"[?&](p|page_id|attachment_id)=\d+", guid):
                found.append(guid)
        return [address for address in found if isinstance(address, str)]

    # Pages, posts, home and menu.
    def page_path(self, link: str) -> tuple[str, str]:
        path = self.local(link or "") or ""
        return club_sites.normalize_path(path.split("?")[0].split("#")[0])

    def import_pages(self, pages: list[dict]) -> None:
        from .models import SitePage

        for row in pages:
            title = _text(row.get("title")) or row.get("slug") or "Page"
            path, problem = self.page_path(row.get("link", ""))
            if problem:
                self.problem(f"“{title}” wasn't copied: its address {row.get('link', '')} can't be used here.")
                continue
            self.step(f"Page: {title}")
            body, form = self.convert(
                _rendered(row.get("content")), title, row.get("slug", ""), link=row.get("link", "")
            )
            existing = SitePage.objects.filter(site=self.site, path=path).first()
            try:
                club_sites.save_page(
                    self.site,
                    self.user,
                    page=existing,
                    title=title[:255],
                    path=path,
                    body=body,
                    # A page the club has since unpublished stays unpublished.
                    published=existing.published if existing else True,
                    show_in_menu=existing.show_in_menu if existing else False,
                    form=form if form is not None else (existing.form if existing else None),
                )
            except club_sites.PathTaken as taken:
                self.problem(f"“{title}” wasn't copied: {taken}")
                continue
            self.home_imported = self.home_imported or not path
            self.report["pages"] += 1

    def import_posts(self, posts: list[dict]) -> None:
        from .models import SitePost

        for row in posts:
            title = _text(row.get("title")) or "Post"
            published_on = parse_date((row.get("date") or "")[:10])
            slug = unquote(row.get("slug") or "")[:200]
            if published_on is None:
                self.problem(f"“{title}” wasn't copied: it has no date.")
                continue
            stored = slugify(slug)[:190] or slugify(title)[:190] or "post"
            if SitePost.objects.filter(site=self.site, published_on=published_on, slug=stored).exists():
                # Posts keep no versions, so one already here (and perhaps edited since) is left alone.
                self.report["posts_kept"] = self.report.get("posts_kept", 0) + 1
                continue
            self.step(f"News post: {title}")
            body, _form = self.convert(_rendered(row.get("content")), title, slug)
            try:
                club_sites.save_post(
                    self.site, post=None, title=title[:255], body=body, published_on=published_on, slug=slug
                )
            except club_sites.PathTaken as taken:
                self.problem(f"“{title}” wasn't copied: {taken}")
                continue
            self.report["posts"] += 1

    def import_home(self, soup) -> None:
        from .models import SitePage

        existing = SitePage.objects.filter(site=self.site, path="").first()
        main = soup.find("main")
        if main is None:
            return
        for tag in main.select("nav, script, style, noscript"):
            tag.decompose()
        for tag in main.select("form"):
            # A WPForms form is kept: it becomes the form on the home page.
            if tag.find_parent(class_="wpforms-container") is None and "wpforms-form" not in (tag.get("class") or []):
                tag.decompose()
        self.step("The home page")
        body, form = self.convert(main.decode_contents(), self.site.club.name, "", link=self.base + "/")
        club_sites.save_page(
            self.site,
            self.user,
            page=existing,
            title=existing.title if existing else self.site.club.name,
            path="",
            body=body,
            published=existing.published if existing else True,
            form=form if form is not None else (existing.form if existing else None),
        )
        self.report["pages"] += 1

    def import_menu(self, soup) -> None:
        nav = soup.find("nav")
        if nav is None:
            return
        self.step("The menu")
        self.save_menu(
            [(anchor.get_text(" ", strip=True)[:60], anchor["href"]) for anchor in nav.find_all("a", href=True)]
        )

    def save_menu(self, items: list[tuple[str, str]]) -> None:
        """The club's menu from the old one's ``(label, address)``s: a page here goes in it, anything else
        becomes a menu link."""
        from .models import SiteMenuLink, SitePage

        for order, (label, address) in enumerate(items[:30]):
            if not label:
                continue
            target = self.link(address)
            page, path = None, ""
            if target.startswith("/") and "#" not in target and "?" not in target:
                path, problem = club_sites.normalize_path(target)
                if not problem:
                    page = SitePage.objects.filter(site=self.site, path=path).first()
            if page is not None and path:
                SitePage.objects.filter(pk=page.pk).update(show_in_menu=True, menu_order=order)
            else:
                url = club_sites.safe_link(target)
                if not url:
                    continue
                SiteMenuLink.objects.update_or_create(
                    site=self.site, label=label, place="menu", defaults={"url": url[:500], "menu_order": order}
                )
            self.report["menu"] += 1

    def run(self) -> dict:
        self.step("Reading the list of pages")
        try:
            pages = _listing(self.base, "pages", self.fetch)
        except NotWordPress:
            return _HtmlImporter(self.site, self.base, self.user, self.fetch, folder=self.folder).run()
        self.step("Reading the list of news posts")
        posts = _listing(self.base, "posts", self.fetch)
        self.learn_hosts(self.other_addresses(pages + posts))
        try:
            home_body, _type, _url = self.fetch(self.base + "/")
            home = BeautifulSoup(home_body, "html.parser")
        except ImportProblem as problem:
            self.problem(f"The home page wasn't read: {problem}")
            home = None
        with transaction.atomic():
            self.import_pages(pages)
            self.import_posts(posts)
            if home is not None:
                body_classes = (home.body.get("class") if home.body else None) or []
                # A home page WordPress built from its theme isn't one of the pages: copy its text.
                if not self.home_imported and not any(name.startswith("page-id-") for name in body_classes):
                    self.import_home(home)
                self.import_menu(home)
        if self.payment_buttons:
            self.problem(
                f"Payment buttons not copied: {self.payment_buttons}. "
                "Set up payment again where the pages had them (a form with a price, or your PayPal link)."
            )
        return self.finish()

    def finish(self) -> dict:
        """The report, once the pages are saved: the files waiting, and their ``srcset`` spares kept for
        ``copy_media``.
        """
        from .models import SiteMedia

        if self.alternates:
            kept = cache.get(_alternates_key(self.site)) or {}
            cache.set(_alternates_key(self.site), {**kept, **self.alternates}, REPORT_SECONDS)
        self.report["files"] = SiteMedia.objects.filter(site=self.site, copied=False, failed=False).count()
        return self.report


# ------------------------------------------------------------------------------------- any other site


#: Pages read from a site that isn't WordPress, the home page included.
MAX_HTML_PAGES = 40
#: Addresses tried, whatever they answer, the home page included: a menu of dead links ends too.
MAX_HTML_FETCHES = 2 * MAX_HTML_PAGES
#: Seconds one import of such a site may take, reading and saving together; the task's limit is above it.
HTML_IMPORT_SECONDS = 600
#: Of those, kept for saving what was read: room for one more slow page, and the saving itself.
SAVE_SECONDS = DEADLINE + 60
#: Where the site builders keep a site's pictures, each with how to get from a resized copy's address to the
#: picture as uploaded: Wix adds ``/v1/fill/...``, GoDaddy ``/:/rs=w:1200``.
PLATFORM_MEDIA_HOSTS = {
    "static.wixstatic.com": "/v1/",
    "img1.wsimg.com": "/:/",
    "images.squarespace-cdn.com": None,
    "static1.squarespace.com": None,
}
#: Addresses in a menu that are files or the builder's shop and account pages, not pages to read.
_NOT_A_PAGE = re.compile(
    r"\.(?!html?$|php$|aspx?$)[a-z0-9]{2,5}$|^/?(cart|checkout|account|login|search|members-area)(/|$)",
    re.IGNORECASE,
)
#: Never part of a page's text.
_CODE = "script, style, noscript, template"
#: What isn't a page's own content, whichever builder drew it. Embedded frames stay, for ``clean_body`` to
#: keep the ones it knows (a map, a video) as it does for WordPress.
_CHROME = (
    "svg, nav, header, footer, aside, "
    "[role=navigation], [role=banner], [role=contentinfo], [aria-hidden=true], "
    "#WIX_ADS, #SITE_HEADER, #SITE_FOOTER, [data-testid=linkElement][aria-label*=Wix], "
    ".sqs-announcement-bar-dropzone, .sqs-cookie-banner-v2, #footer-sections, .header-announcement-bar-wrapper, "
    "[data-ux=Header], [data-ux=HeaderMedia], [data-ux=Footer], [data-aid=FOOTER_SECTION]"
)
#: Where a site's menus are: what is read for pages to import, and what becomes the club's menu.
_MENUS = "nav, [role=navigation], header, [data-ux=Nav], [data-ux=NavigationDrawer]"
#: Words in an ``id`` or ``class`` that name a cookie banner, matched as whole words.
_COOKIE_WORDS = {"cookie", "cookies", "consent", "gdpr"}
#: The words of an ``id`` or class: ``cookie-banner``, ``cookie_bar`` and ``cookieBanner`` each have "cookie".
_WORDS = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?![a-z])|\d+")
#: What the largest text block may be.
_BLOCKS = {"div", "section", "article", "main"}
#: Fewer characters than this, and no picture, is an empty page.
MIN_PAGE_TEXT = 20


def _now() -> float:
    return time.monotonic()


def _names_cookies(tag) -> bool:
    names = [tag.get("id") or "", *(tag.get("class") or [])]
    return any(word.lower() in _COOKIE_WORDS for name in names for word in _WORDS.findall(name))


class _HtmlImporter(_Importer):
    """A site that isn't WordPress, read from the HTML its server sends, one page at a time."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        #: One clock for reading and saving: what was read by then is saved.
        self.deadline = _now() + HTML_IMPORT_SECONDS

    def out_of_time(self, room: float = 0) -> bool:
        return _now() > self.deadline - room

    def _copyable(self, url: str) -> str | None:
        """As for WordPress, and the builder's own picture host too, as the picture was uploaded."""
        parts = urlsplit(urljoin(self.base + "/", url or ""))
        host = (parts.hostname or "").lower()
        if parts.scheme in ("http", "https") and host in PLATFORM_MEDIA_HOSTS:
            path = parts.path
            marker = PLATFORM_MEDIA_HOSTS[host]
            if marker and marker in path:
                path = path.split(marker)[0]
            if posixpath.splitext(path)[1].lower() not in COPIED_EXTENSIONS:
                return None
            return f"{parts.scheme}://{parts.netloc}{path}"
        return super()._copyable(url)

    def _in_folder(self, path: str) -> str | None:
        """``path`` without the site's folder on a shared host, or ``None`` when it's outside it."""
        if not self.folder:
            return path
        if path == self.folder or path.startswith((f"{self.folder}/", f"{self.folder}?", f"{self.folder}#")):
            rest = path[len(self.folder) :]
            return rest if rest.startswith("/") else "/" + rest
        return None

    def local(self, url: str) -> str | None:
        """As for WordPress, inside the site's folder on a shared host; another folder there is someone else's."""
        path = super().local(url)
        return None if path is None else self._in_folder(path)

    def link(self, url: str) -> str:
        url = (url or "").strip()
        if self.folder and url and not url.startswith(("#", "mailto:", "tel:")) and not urlsplit(url).scheme:
            # A relative link outside the folder is another site on the shared host, kept as its full address.
            url = urljoin(self.base + "/", url)
        return super().link(url)

    def page_key(self, url: str) -> str | None:
        """The page ``url`` names on this site, as a path to read once, or ``None`` when it isn't one to read."""
        url = (url or "").strip()
        if not url or url.startswith(("#", "mailto:", "tel:", "javascript:")):
            return None
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in self.hosts:
            return None
        path = self._in_folder("/" + (parts.path or "/").strip("/"))
        if path is None:
            return None
        path = "/" + path.strip("/")
        if _NOT_A_PAGE.search(path):
            return None
        return path

    @staticmethod
    def menu_anchors(soup) -> list:
        """The links in the menus on ``soup``, each once, in order."""
        found = []
        for menu in soup.select(_MENUS):
            found += [anchor for anchor in menu.find_all("a", href=True) if all(anchor is not seen for seen in found)]
        return found

    def menu_links(self, soup, url: str) -> list[str]:
        """The page addresses the menus on ``soup`` link to, on this site; every link on it when it has none."""
        anchors = self.menu_anchors(soup) or soup.find_all("a", href=True)
        return [urljoin(url, anchor["href"]) for anchor in anchors]

    def menu_items(self, soup, url: str) -> list[tuple[str, str]]:
        """``(label, address)`` for the club's menu, from the same menus the pages were found in."""
        items, targets = [], set()
        for anchor in self.menu_anchors(soup):
            label = anchor.get_text(" ", strip=True)[:60]
            target = urljoin(url, anchor["href"])
            if label and target not in targets:
                targets.add(target)
                items.append((label, target))
        return items

    @staticmethod
    def title_of(soup) -> str:
        meta = soup.find("meta", attrs={"property": "og:title"})
        title = (meta.get("content") if meta else "") or (soup.title.get_text(" ", strip=True) if soup.title else "")
        # "About | Our Club" and "About - Our Club" are the page's name and then the site's.
        title = re.split(r"\s+[|\u2013\u2014-]\s+", html.unescape(title or "").strip())[0].strip()
        if not title:
            heading = soup.find("h1")
            title = heading.get_text(" ", strip=True) if heading else ""
        return title

    @staticmethod
    def content_of(soup):
        """The element holding the page's own content, everything around it taken out.

        Nothing that holds ``<main>``, or most of the page's words, is taken as chrome, whatever its
        ``class`` or ``aria-hidden`` says: a page wrapper marked ``cookie-consent-active`` is still the page.
        """
        body = soup.body or soup
        for tag in body.select(_CODE):
            tag.decompose()
        total = len(body.get_text(" ", strip=True))

        def is_the_page(tag) -> bool:
            if tag.name == "main" or tag.get("role") == "main" or tag.select_one("main, [role=main]") is not None:
                return True
            return bool(total) and len(tag.get_text(" ", strip=True)) > total / 2

        for tag in [*body.select(_CHROME), *body.find_all(_names_cookies)]:
            # An article's own header holds its heading.
            if tag.decomposed or (tag.name in ("header", "footer") and tag.find_parent(["main", "article"])):
                continue
            if not is_the_page(tag):
                tag.decompose()
        articles = body.select("article")
        found = body.select_one("main, [role=main]") or (articles[0] if len(articles) == 1 else None)
        if found is not None:
            return found
        # The block holding most of the text: down from the body while one child holds nearly all of it.
        block = body
        while True:
            total = len(block.get_text(" ", strip=True))
            # Only into a container: a paragraph holding most of the words still has its neighbours.
            children = [child for child in block.find_all(recursive=False) if child.name in _BLOCKS]
            if not total or not children:
                return block
            biggest = max(children, key=lambda child: len(child.get_text(" ", strip=True)))
            if len(biggest.get_text(" ", strip=True)) < 0.8 * total:
                return block
            block = biggest

    def crawl(self) -> list[tuple[str, BeautifulSoup]]:
        """``(address, parsed page)`` for the home page and each page the menus reach, breadth first, within
        ``MAX_HTML_PAGES`` pages read, ``MAX_HTML_FETCHES`` addresses tried and the time there is to read.
        """
        start = self.base + self.folder + "/"
        try:
            body, _type, final = self.fetch(start, max_bytes=MAX_LISTING_BYTES, html_only=True)
        except ImportProblem as problem:
            msg = f"{self.base + self.folder} couldn't be read, so nothing was imported: {problem}"
            raise ImportProblem(msg) from problem
        home_key = self.page_key(final)
        if home_key is None:
            if self.folder or urlsplit(final).hostname in self.hosts:
                msg = f"{start} sends visitors to {final}, outside the site: import from the site's own address."
            else:
                msg = f"{self.base} sends visitors on to {urlsplit(final).hostname}: import from that address instead."
            raise ImportProblem(msg)
        read = [(final, BeautifulSoup(body, "html.parser"))]
        # Addresses queued or read, and the pages read (where an address ended up, after its redirects).
        seen = {"/", home_key}
        read_keys = {home_key}
        queue = []
        failed = []
        tries = 1
        skipped = 0
        stop = ""
        position = 0
        while position < len(read):
            url, soup = read[position]
            position += 1
            for link in self.menu_links(soup, url):
                key = self.page_key(link)
                if key is None or key in seen:
                    continue
                seen.add(key)
                queue.append(link)
            while queue and not stop:
                if len(read) >= MAX_HTML_PAGES:
                    stop = f"Only the first {MAX_HTML_PAGES} pages were read"
                elif tries >= MAX_HTML_FETCHES:
                    stop = f"Only the first {MAX_HTML_FETCHES} addresses were tried"
                elif self.out_of_time(SAVE_SECONDS):
                    stop = f"Time ran out after {len(read)} pages were read"
                if stop:
                    break
                link = queue.pop(0)
                if self.page_key(link) in read_keys:
                    # Read already, under the address another link redirected to.
                    continue
                tries += 1
                self.step(f"Reading {self.page_key(link)}")
                try:
                    page_body, content_type, page_final = self.fetch(link, max_bytes=MAX_LISTING_BYTES, html_only=True)
                except NotAPage:
                    continue
                except ImportProblem as problem:
                    failed.append(f"{link} wasn't copied: {problem}")
                    continue
                if content_type and "html" not in content_type.lower():
                    continue
                final_key = self.page_key(page_final)
                if final_key is None:
                    self.problem(f"{link} wasn't copied: it goes to another website.")
                    continue
                if final_key in read_keys:
                    # Another address for a page already read: a redirect, or the same page with a slash.
                    continue
                seen.add(final_key)
                read_keys.add(final_key)
                read.append((page_final, BeautifulSoup(page_body, "html.parser")))
            if stop:
                skipped += len(queue)
                queue = []
        if skipped:
            self.problem(f"{stop}; {skipped} more weren't copied.")
        # A menu of dead links would otherwise fill the report.
        for problem in failed[:MAX_FAILED_LISTED]:
            self.problem(problem)
        if len(failed) > MAX_FAILED_LISTED:
            self.problem(f"{len(failed) - MAX_FAILED_LISTED} more addresses couldn't be read.")
        return read

    def run(self) -> dict:
        from .models import SitePage

        pages = self.crawl()
        home_url, home_soup = pages[0]
        # Before content_of takes the menus out of the page.
        menu = self.menu_items(home_soup, home_url)
        rows = []
        for index, (url, soup) in enumerate(pages):
            if self.out_of_time():
                self.problem(f"Time ran out: {len(pages) - index} pages that were read weren't copied.")
                break
            path, problem = self.page_path(url)
            title = self.title_of(soup) or path or "Page"
            if problem:
                self.problem(f"“{title}” wasn't copied: its address {url} can't be used here.")
                continue
            content = self.content_of(soup)
            if len(content.get_text(" ", strip=True)) < MIN_PAGE_TEXT and content.find("img") is None:
                self.problem(
                    f"“{title}” came out empty: its words are drawn in the browser, so copy them across by hand."
                )
                continue
            if content.find("form") is not None:
                self.problem(f"A form on “{title}” wasn't copied: add it again with the form tool.")
                for form in content.find_all("form"):
                    form.decompose()
            for image in content.find_all("img"):
                # Squarespace and GoDaddy name the picture in an attribute of their own until it scrolls in.
                for attribute in ("data-image", "data-srclazy", "data-lazy-src"):
                    named = image.attrs.pop(attribute, None)
                    if named and not image.get("data-src"):
                        image["data-src"] = named
            if not path:
                existing = SitePage.objects.filter(site=self.site, path="").first()
                title = existing.title if existing else self.site.club.name
            rows.append(
                {"title": title, "link": url, "slug": path.rsplit("/", 1)[-1], "content": content.decode_contents()}
            )
        with transaction.atomic():
            self.import_pages(rows)
            if menu:
                self.step("The menu")
                self.save_menu(menu)
        return self.finish()


# --------------------------------------------------------------------------------------- media copying


def _looks_like(kind: str, body: bytes) -> bool:
    if kind == "pdf":
        return body.startswith(b"%PDF")
    from io import BytesIO

    from PIL import Image

    try:
        with Image.open(BytesIO(body)) as picture:
            picture.verify()
    except Exception:
        return False
    return True


def copy_media(site, fetch=fetch, limit: int = MEDIA_PER_RUN) -> int:
    """Copy up to ``limit`` files the site's imported pages use. Returns how many are still waiting."""
    from celery.exceptions import SoftTimeLimitExceeded
    from django.db.models import Sum

    from .models import SiteMedia

    used = SiteMedia.objects.filter(site=site, copied=True).aggregate(total=Sum("size"))["total"] or 0
    alternates = cache.get(_alternates_key(site)) or {}
    for media in SiteMedia.objects.filter(site=site, copied=False, failed=False).order_by("pk")[:limit]:
        extension = posixpath.splitext(media.name)[1]
        kind = COPIED_EXTENSIONS[extension]
        try:
            if used >= MAX_SITE_BYTES:
                msg = "the site's files are already as big as they can be"
                raise ImportProblem(msg)
            body = None
            problem = None
            for address in [media.source_url, *alternates.get(media.source_url, [])]:
                try:
                    body, _type, _url = fetch(address, max_bytes=MAX_PDF_BYTES if kind == "pdf" else MAX_BYTES)
                    if _looks_like(kind, body):
                        break
                    msg = "not the file its name says"
                    raise ImportProblem(msg)
                except ImportProblem as error:
                    body, problem = None, problem or error
            if body is None:
                raise problem
            if kind == "image" and extension != ".gif":
                # Kept no bigger than a page shows it; a GIF may move, so it stays as it was.
                shrunk = club_sites.shrink_picture(body, keep=extension)
                if shrunk is not None and len(shrunk[0]) < len(body):
                    body = shrunk[0]
            if default_storage.exists(media.name):
                default_storage.delete(media.name)
            saved = default_storage.save(media.name, ContentFile(body))
            if saved != media.name:
                default_storage.delete(saved)
                msg = "saved under another name"
                raise ImportProblem(msg)
        except SoftTimeLimitExceeded:
            raise
        except Exception as error:
            logger.info("club site %s: %s not copied: %s", site.pk, media.source_url, error)
            SiteMedia.objects.filter(pk=media.pk).update(failed=True)
            _note(site, f"Couldn't copy {_file_name(media.source_url)}")
            continue
        used += len(body)
        SiteMedia.objects.filter(pk=media.pk).update(copied=True, size=len(body))
        _note(site, f"Copied {_file_name(media.source_url)}")
    return SiteMedia.objects.filter(site=site, copied=False, failed=False).count()


# ------------------------------------------------------------------------------------------- running


def _report_key(site) -> str:
    return f"club-site-import:{site.pk}"


def _lock_key(site) -> str:
    return f"club-site-import-lock:{site.pk}"


def _alternates_key(site) -> str:
    return f"club-site-import-alternates:{site.pk}"


def _copying_key(site) -> str:
    return f"club-site-import-copying:{site.pk}"


#: A copy chain that hasn't checked in for this long is taken as dead, and the next look restarts it.
COPYING_SECONDS = 900


def _file_name(url: str) -> str:
    return unquote(posixpath.basename(urlsplit(url or "").path)) or url


def _note(site, text: str) -> None:
    """A line for the import page's running list, while files are copied after the import."""
    report = last_report(site)
    if isinstance(report, dict):
        report["steps"] = [*report.get("steps", []), text][-STEPS_KEPT:]
        save_report(site, report)


def failed_files(site) -> list[dict]:
    """The files the last import couldn't copy, by name and where they were, for the club to fetch by hand."""
    from .models import SiteMedia

    return [
        {"name": _file_name(url), "url": url}
        for url in SiteMedia.objects.filter(site=site, failed=True)
        .order_by("pk")
        .values_list("source_url", flat=True)[:50]
    ]


def last_report(site) -> dict | None:
    return cache.get(_report_key(site))


def save_report(site, report: dict) -> None:
    cache.set(_report_key(site), report, REPORT_SECONDS)


def start(site, raw_url: str, user) -> str:
    """Queue an import of ``raw_url`` into ``site``. Returns a problem to show, or ``""``."""
    from .tasks import import_club_site

    base, problem = wordpress_base(raw_url)
    if problem:
        return problem
    if cache.get(_copying_key(site)):
        return "Still copying files from the last import. Try again once it's done."
    if not cache.add(_lock_key(site), base, LOCK_SECONDS):
        return "An import is already running."
    save_report(site, {"state": "running", "source": base, "started": timezone.now().isoformat()})
    transaction.on_commit(lambda: import_club_site.delay(site.pk, base, user.pk))
    return ""


def run(site, base: str, user, fetch=fetch) -> dict:
    """The import itself (the task calls this). Returns the report it saves."""
    report = {"source": base, "started": timezone.now().isoformat()}
    try:
        origin, folder = _split_base(base)
        report.update(_Importer(site, origin, user, fetch, folder=folder).run())
        report["state"] = "copying" if report["files"] else "done"
    except ImportProblem as problem:
        report.update({"state": "failed", "error": str(problem)})
    except Exception:
        logger.exception("club site %s import from %s failed", site.pk, base)
        report.update({"state": "failed", "error": "Something went wrong reading the old site."})
    finally:
        cache.delete(_lock_key(site))
    save_report(site, report)
    return report


def start_copying(site) -> str | None:
    """Begin a copy chain unless one is running: the chain's token, or ``None``."""
    from .tasks import copy_club_site_media

    token = secrets.token_hex(8)
    if not cache.add(_copying_key(site), token, COPYING_SECONDS):
        return None
    site_pk = site.pk
    transaction.on_commit(lambda: copy_club_site_media.delay(site_pk, token))
    return token


def copy_batch(site, token: str, fetch=fetch) -> bool:
    """One batch of a copy chain. Returns whether the chain should go on."""
    if cache.get(_copying_key(site)) != token:
        # Another chain took over, or this one was given up for dead.
        return False
    cache.set(_copying_key(site), token, COPYING_SECONDS)
    remaining = copy_media(site, fetch=fetch)
    report = last_report(site) or {}
    if remaining:
        report["files"] = remaining
        save_report(site, report)
        return True
    from .models import SiteMedia

    if report.get("state") == "copying":
        report["state"] = "done"
    report["files"] = 0
    failed = SiteMedia.objects.filter(site=site, failed=True).count()
    if failed:
        report["failed_files"] = failed
        report["failed_urls"] = [row["url"] for row in failed_files(site)[:MAX_FAILED_LISTED]]
    save_report(site, report)
    cache.delete(_copying_key(site))
    return False


def resume_copying(site) -> None:
    """Restart a copy chain that died (a worker restart, a hard time limit). Called when the import page is read."""
    report = last_report(site) or {}
    if report.get("state") == "copying" and not cache.get(_copying_key(site)):
        start_copying(site)
