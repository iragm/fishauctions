"""A club website on the club's own domain: Cloudflare for SaaS, the DNS steps, and the checks that it still points here.

A club adds a hostname; Cloudflare is told about it as a custom hostname on our zone, and the club points a
CNAME at ``CLUB_SITE_CNAME_TARGET``. The domain answers (``club_sites.site_for_host``) once both are true:
Cloudflare has its certificate, and DNS resolves it to the target. A bare domain can't hold a CNAME, so it
needs its DNS host's flattening or ALIAS, or the club uses ``www`` and forwards the bare domain.

Verified is not enough for sign-in. Whoever re-points a club's domain could otherwise collect the one-time
sign-in codes this site sends there, so ``points_here`` is asked again (cached for minutes) before a code is
sent. The daily ``watch`` re-checks verified domains weekly, takes one off after two failed checks in a row,
nudges clubs whose domain never got pointed, and drops a domain that hasn't worked for ``FORGET_DAYS``.

Unconfigured is a supported state: with no token or target the editor says so and only subdomains work.
Nothing here raises on a network failure; a lookup that fails is "don't know", never "moved".
"""

from __future__ import annotations

import logging
import re
from datetime import timedelta

import requests
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

logger = logging.getLogger(__name__)

API_URL = "https://api.cloudflare.com/client/v4/zones/{zone_id}/custom_hostnames"
DOH_URL = "https://cloudflare-dns.com/dns-query"
TIMEOUT = 10
MAX_DOMAINS = 4
POINTS_CACHE_SECONDS = 300
STEPS_CACHE_SECONDS = 3600
RECHECK_DAYS = 6
NUDGE_AFTER_DAYS = 2
EMAIL_EVERY_DAYS = 7
FORGET_DAYS = 30

#: Nameserver pattern, DNS host, and whether it can point a bare domain at a name (flattening, ALIAS or ANAME).
PROVIDERS = (
    (r"\.ns\.cloudflare\.com$", "Cloudflare", True),
    (r"\.domaincontrol\.com$", "GoDaddy", False),
    (r"\.wixdns\.net$", "Wix", False),
    (r"\.registrar-servers\.com$", "Namecheap", True),
    (r"\.googledomains\.com$", "Squarespace", False),
    (r"\.squarespacedns\.com$", "Squarespace", False),
    (r"\.awsdns-\d+\.", "Amazon Route 53", False),
    (r"\.worldnic\.com$", "Network Solutions", False),
    (r"\.ui-dns\.", "IONOS", False),
    (r"\.hover\.com$", "Hover", False),
    (r"\.porkbun\.com$", "Porkbun", True),
    (r"\.name\.com$", "Name.com", True),
    (r"\.dnsimple(-edge)?\.(com|net|org)$", "DNSimple", True),
    (r"\.gandi\.net$", "Gandi", True),
    (r"\.digitalocean\.com$", "DigitalOcean", False),
    (r"\.dreamhost\.com$", "DreamHost", False),
    (r"\.bluehost\.com$", "Bluehost", False),
    (r"\.hostgator\.com$", "HostGator", False),
    (r"\.dynadot\.com$", "Dynadot", False),
    (r"\.siteground\.net$", "SiteGround", False),
    (r"\.wordpress\.com$", "WordPress.com", False),
    (r"\.azure-dns\.", "Azure", False),
)

TYPE_A, TYPE_CNAME, TYPE_NS = 1, 5, 2


def target() -> str:
    return getattr(settings, "CLUB_SITE_CNAME_TARGET", "") or ""


def enabled() -> bool:
    return bool(
        getattr(settings, "CLOUDFLARE_ZONE_ID", "") and getattr(settings, "CLOUDFLARE_SAAS_API_TOKEN", "") and target()
    )


# ------------------------------------------------------------------------------------------ Cloudflare


def _api(method: str, path: str = "", **kwargs):
    """``(result, problem, codes, status)``: Cloudflare's ``result``, or what went wrong, its codes and HTTP status."""
    url = API_URL.format(zone_id=settings.CLOUDFLARE_ZONE_ID) + path
    headers = {"Authorization": f"Bearer {settings.CLOUDFLARE_SAAS_API_TOKEN}"}
    try:
        response = requests.request(method, url, headers=headers, timeout=TIMEOUT, **kwargs)
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.exception("Cloudflare custom hostname call failed: %s %s", method, path)
        return None, "Couldn't reach Cloudflare. Try again in a minute.", set(), 0
    if not isinstance(payload, dict) or not payload.get("success"):
        errors = (payload or {}).get("errors") if isinstance(payload, dict) else None
        errors = [error for error in errors or [] if isinstance(error, dict)]
        logger.warning("Cloudflare custom hostname call refused: %s %s %s", method, path, errors)
        message = "; ".join(str(error.get("message", "")) for error in errors)[:200]
        codes = {error.get("code") for error in errors}
        return None, message or "Cloudflare refused that.", codes, response.status_code
    return payload.get("result"), "", set(), response.status_code


def _create(hostname: str):
    """``(cloudflare_id, problem)`` for a new custom hostname, or the one our zone already has for it."""
    body = {"hostname": hostname, "ssl": {"method": "http", "type": "dv", "settings": {"min_tls_version": "1.2"}}}
    result, problem, codes, _ = _api("POST", json=body)
    if result and result.get("id"):
        return str(result["id"]), ""
    if 1406 in codes:  # already on our zone, left by an earlier add whose row went
        found = _api("GET", params={"hostname": hostname})[0]
        for row in found or []:
            if isinstance(row, dict) and row.get("hostname") == hostname and row.get("id"):
                return str(row["id"]), ""
    return "", problem or "Cloudflare refused that domain."


def _fetch(cloudflare_id: str):
    """``(result, problem)``; a result of ``{}`` means Cloudflare no longer has it."""
    result, problem, _, status = _api("GET", f"/{cloudflare_id}")
    if result is None and status == 404:
        return {}, problem
    return result, problem


def _delete(cloudflare_id: str) -> None:
    if cloudflare_id and enabled():
        _api("DELETE", f"/{cloudflare_id}")


def _cloudflare_problem(result: dict) -> str:
    """Empty when Cloudflare serves the hostname with its certificate; else what it is waiting on."""
    ssl = result.get("ssl") if isinstance(result.get("ssl"), dict) else {}
    if result.get("status") == "active" and ssl.get("status") == "active":
        return ""
    for error in result.get("verification_errors") or []:
        return f"Cloudflare: {str(error)[:200]}"
    for error in ssl.get("validation_errors") or []:
        if isinstance(error, dict) and error.get("message"):
            return f"Cloudflare: {str(error['message'])[:200]}"
    return "Waiting for its certificate, which takes a few minutes once it points here."


# ------------------------------------------------------------------------------------------------ DNS


def _lookup(name: str, record_type: str):
    """The answers for a DNS question over HTTPS, or None when the lookup itself failed."""
    try:
        response = requests.get(
            DOH_URL,
            params={"name": name, "type": record_type},
            headers={"Accept": "application/dns-json"},
            timeout=TIMEOUT,
        )
        payload = response.json()
    except (requests.RequestException, ValueError):
        logger.warning("DNS lookup failed for %s %s", name, record_type)
        return None
    if not isinstance(payload, dict) or payload.get("Status") not in (0, 3):
        return None
    return [row for row in payload.get("Answer") or [] if isinstance(row, dict)]


def _data(rows, record_type: int) -> set[str]:
    return {str(row.get("data", "")).lower().rstrip(".") for row in rows if row.get("type") == record_type}


def _points_key(host: str) -> str:
    return f"club-domain-points:{host}"


def points_here(host: str, *, fresh: bool = False):
    """Whether ``host`` resolves to our target now: True, False, or None when DNS couldn't be asked.

    A CNAME to the target is the plain case. A flattened bare domain shows only addresses, so those
    must all be among the target's own.
    """
    if not host or not target():
        return False
    key = _points_key(host)
    if not fresh:
        cached = cache.get(key)
        if cached is not None:
            return bool(cached)
    rows = _lookup(host, "A")
    if rows is None:
        return None
    if target() in _data(rows, TYPE_CNAME):
        found = True
    else:
        addresses = _data(rows, TYPE_A)
        ours = _lookup(target(), "A")
        if ours is None:
            return None
        found = bool(addresses) and addresses <= _data(ours, TYPE_A)
    cache.set(key, 1 if found else 0, POINTS_CACHE_SECONDS)
    return found


def _zone_of(host: str):
    """``(zone, nameservers)``: the closest name at or above ``host`` with its own nameservers."""
    labels = host.split(".")
    for start in range(len(labels) - 1):
        name = ".".join(labels[start:])
        rows = _lookup(name, "NS")
        if rows is None:
            break
        servers = _data(rows, TYPE_NS)
        if servers:
            return name, servers
    return ".".join(labels[-2:]), set()


def provider_for(servers) -> tuple[str, bool | None]:
    """The DNS host a set of nameservers belongs to, and whether it can point a bare domain at a name."""
    for server in servers:
        for pattern, name, flattens in PROVIDERS:
            if re.search(pattern, "." + server):
                return name, flattens
    return "", None


def steps(hostname: str) -> dict:
    """What to add at the club's DNS host for ``hostname``: the record, the host, and a line when it's a bare domain."""
    key = f"club-domain-steps:{hostname}"
    found = cache.get(key)
    if found:
        return found
    zone, servers = _zone_of(hostname)
    provider, flattens = provider_for(servers)
    bare = hostname == zone
    name = "@" if bare else hostname[: -len(zone) - 1]
    note = ""
    record = {"type": "CNAME", "name": name, "value": target()}
    if bare and flattens is False:
        record = None
        note = (
            f"{provider} can't point a bare domain at a name: add www.{zone} instead, and forward {zone} to it there."
        )
    elif bare and flattens is None:
        record["type"] = "ALIAS"
        note = f"Use ALIAS, ANAME or CNAME flattening if your DNS host has it; if not, add www.{zone} instead and forward {zone} to it."
    elif provider == "Cloudflare":
        note = "Set it to DNS only (grey cloud)."
    found = {"zone": zone, "provider": provider, "record": record, "note": note}
    if servers:
        cache.set(key, found, STEPS_CACHE_SECONDS)
    return found


def steps_text(hostname: str, found: dict) -> str:
    """The steps as plain text, to send to whoever looks after the club's domain."""
    lines = [f"Please point {hostname} at our club's new website."]
    if found.get("provider"):
        lines.append(f"Its DNS is at {found['provider']}.")
    record = found.get("record")
    if record:
        lines.append(f"Add a DNS record: type {record['type']}, name {record['name']}, value {record['value']}.")
    if found.get("note"):
        lines.append(found["note"])
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ the club's domains


def add(site, raw: str, *, primary: bool = False):
    """``(domain, problem)``: a new pending domain for the site, registered with Cloudflare."""
    from . import club_sites
    from .models import ClubSiteDomain

    hostname, problem = club_sites.normalize_hostname(raw)
    if problem:
        return None, problem
    existing = ClubSiteDomain.objects.filter(hostname=hostname).first()
    if existing and existing.site_id == site.pk:
        if primary:
            make_primary(existing)
        return existing, ""
    if existing:
        return None, "Another club's website already uses that domain."
    if not enabled():
        return None, "Club domains aren't set up on this site yet."
    if site.domains.count() >= MAX_DOMAINS:
        return None, f"A website can have {MAX_DOMAINS} domains. Remove one first."
    try:
        with transaction.atomic():
            domain = ClubSiteDomain.objects.create(site=site, hostname=hostname, is_primary=False)
    except IntegrityError:
        return None, "Another club's website already uses that domain."
    cloudflare_id, problem = _create(hostname)
    if problem:
        domain.delete()
        return None, problem
    domain.cloudflare_id = cloudflare_id
    domain.save(update_fields=["cloudflare_id"])
    if primary or not site.domains.filter(is_primary=True).exists():
        make_primary(domain)
    return domain, ""


def make_primary(domain) -> None:
    from . import club_sites

    domain.site.domains.exclude(pk=domain.pk).update(is_primary=False)
    domain.is_primary = True
    domain.save(update_fields=["is_primary"])
    club_sites.forget_site(domain.site)


def remove(domain) -> None:
    from . import club_sites

    site = domain.site
    club_sites.forget_site(site)
    cloudflare_id = domain.cloudflare_id
    was_primary = domain.is_primary
    domain.delete()
    cache.delete(_points_key(domain.hostname))
    _delete(cloudflare_id)
    if was_primary:
        following = site.domains.order_by("-verified", "pk").first()
        if following:
            make_primary(following)


def check(domain) -> str:
    """Ask Cloudflare and DNS about a domain now, and verify it if both agree.

    Returns ``ok``, ``failed`` or ``unknown`` (a lookup that didn't answer). Never takes a verified domain
    off: the editor's button would otherwise let one DNS hiccup take a working site down. ``watch`` does.
    """
    from . import club_sites

    if not enabled():
        return "unknown"
    if not domain.cloudflare_id:
        domain.cloudflare_id, problem = _create(domain.hostname)
        if problem:
            return "unknown"
        domain.save(update_fields=["cloudflare_id"])
    result, problem = _fetch(domain.cloudflare_id)
    if result == {}:
        # Gone from Cloudflare (removed by hand); put it back, and look again next time.
        domain.cloudflare_id, problem = _create(domain.hostname)
        domain.save(update_fields=["cloudflare_id"])
        result = None
    if result is None:
        return "unknown"
    pointed = points_here(domain.hostname, fresh=True)
    if pointed is None:
        return "unknown"
    if not pointed:
        problem = (
            f"{domain.hostname} no longer points here."
            if domain.verified
            else f"{domain.hostname} doesn't point here yet."
        )
    else:
        problem = _cloudflare_problem(result)
    now = timezone.now()
    domain.problem = problem[:300]
    domain.checked_on = now
    fields = ["problem", "checked_on"]
    if not problem and not domain.verified:
        domain.verified = True
        domain.verified_on = now
        fields += ["verified", "verified_on"]
    domain.save(update_fields=fields)
    if "verified" in fields:
        club_sites.forget_site(domain.site)
    return "failed" if problem else "ok"


def unverify(domain) -> None:
    from . import club_sites

    domain.verified = False
    domain.save(update_fields=["verified"])
    cache.delete(_points_key(domain.hostname))
    club_sites.forget_site(domain.site)


# ------------------------------------------------------------------------------------------------ the weekly watch


def admin_addresses(club) -> list[str]:
    """The club's contact address and its settings editors', for news about its website's domain."""
    from .models import ClubMember

    found = [address for address in (club.contact_routing_email, club.contact_email) if address]
    editors = ClubMember.objects.filter(
        Q(permission_admin=True) | Q(permission_edit_club=True), club=club, is_deleted=False
    )
    for email, account_email in editors.values_list("email", "user__email"):
        found.append(account_email or email)
    unique = {}
    for address in found:
        if address and "@" in address:
            unique.setdefault(address.lower(), address)
    return list(unique.values())[:10]


def _email(domain, subject: str, lines: list[str]) -> None:
    from post_office import mail

    from .club_sites import site_domain

    club = domain.site.club
    to = admin_addresses(club)
    if not to:
        return
    page = reverse("club_site_domains", kwargs={"slug": club.slug})
    scheme = "http" if settings.DEBUG else "https"
    lines = [*lines, "", f"{scheme}://{site_domain()}{page}"]
    try:
        mail.send(to, settings.DEFAULT_FROM_EMAIL, subject=subject, message="\n".join(lines))
    except Exception:
        logger.exception("Could not queue the domain email for %s", domain.hostname)
        return
    domain.emailed_on = timezone.now()
    domain.save(update_fields=["emailed_on"])


def _due_an_email(domain, now) -> bool:
    return domain.emailed_on is None or now - domain.emailed_on > timedelta(days=EMAIL_EVERY_DAYS)


def watch(now=None) -> dict:
    """Run daily: check what's due, take moved domains off, nudge unpointed ones, forget abandoned ones."""
    from .models import ClubSiteDomain

    counts = {"checked": 0, "verified": 0, "unverified": 0, "nudged": 0, "forgotten": 0}
    if not enabled():
        return counts
    now = now or timezone.now()
    domains = ClubSiteDomain.objects.select_related("site__club").filter(site__club__site_enabled=True)
    for domain in domains.order_by("pk"):
        if domain.verified:
            due = domain.problem or domain.checked_on is None or now - domain.checked_on > timedelta(days=RECHECK_DAYS)
            if not due:
                continue
            had_problem = bool(domain.problem)
            outcome = check(domain)
            counts["checked"] += 1
            if outcome == "failed" and had_problem:
                unverify(domain)
                counts["unverified"] += 1
                _email(
                    domain,
                    f"{domain.hostname} no longer points to your club's website",
                    [
                        f"{domain.hostname} stopped pointing here, so it no longer shows your club's website. {domain.problem}"
                    ],
                )
            continue
        last_good = domain.verified_on or domain.created_on
        if now - last_good > timedelta(days=FORGET_DAYS):
            remove(domain)
            counts["forgotten"] += 1
            continue
        outcome = check(domain)
        counts["checked"] += 1
        if outcome == "ok":
            counts["verified"] += 1
        elif (
            outcome == "failed"
            and now - domain.created_on > timedelta(days=NUDGE_AFTER_DAYS)
            and _due_an_email(domain, now)
        ):
            found = steps(domain.hostname)
            _email(
                domain,
                f"{domain.hostname} isn't pointing to your club's website yet",
                [steps_text(domain.hostname, found), "", f"Without it, it's removed after {FORGET_DAYS} days."],
            )
            counts["nudged"] += 1
    return counts
