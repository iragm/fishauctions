"""A club website on the club's own domain: Cloudflare for SaaS, the DNS steps, and the checks that it still points here.

A club adds a hostname; Cloudflare is told about it as a custom hostname on our zone, and the club points a
CNAME at ``CLUB_SITE_CNAME_TARGET`` and adds a TXT record with its ``ownership_token`` (every club's domain
points at the same target, so only the TXT says whose it is). The domain answers
(``club_sites.site_for_host``) once all three hold, Cloudflare's certificate included. A bare domain can't hold a CNAME, so it
needs its DNS host's flattening or ALIAS, or the club uses ``www`` and forwards the bare domain.

Verified is not enough for sign-in. Whoever re-points a club's domain could otherwise collect the one-time
sign-in codes this site sends there, so ``points_here`` is asked again (cached for minutes) before a code is
sent. The daily ``watch`` re-checks verified domains weekly, takes one off after two failed checks in a row,
nudges clubs whose domain never got pointed, and drops a domain that hasn't worked for ``FORGET_DAYS``.

Unconfigured is a supported state: with no token or target the editor says so and only subdomains work.
Nothing here raises on a network failure; a lookup that fails is "don't know", never "moved".
"""

from __future__ import annotations

import hashlib
import hmac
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
DNS_TIMEOUT = 4
UNKNOWN_CACHE_SECONDS = 60
TXT_PREFIX = "_club-site"
MAX_DOMAINS = 4
POINTS_CACHE_SECONDS = 300
STEPS_CACHE_SECONDS = 3600
RECHECK_DAYS = 6
NUDGE_AFTER_DAYS = 2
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

#: Where a provider's DNS settings are for one domain, so the steps can link straight there. Only
#: providers whose addresses are predictable; the rest just name the provider.
DNS_PAGES = {
    "Cloudflare": "https://dash.cloudflare.com/?to=/:account/{zone}/dns/records",
    "GoDaddy": "https://dcc.godaddy.com/control/dnsmanagement?domainName={zone}",
    "Namecheap": "https://ap.www.namecheap.com/Domains/DomainControlPanel/{zone}/advancedns",
    "Squarespace": "https://account.squarespace.com/domains/managed/{zone}/dns/dns-settings",
    "Hover": "https://www.hover.com/control_panel/domain/{zone}/dns",
    "Name.com": "https://www.name.com/account/domain/details/{zone}#dns",
    "DigitalOcean": "https://cloud.digitalocean.com/networking/domains/{zone}",
    "Amazon Route 53": "https://console.aws.amazon.com/route53/v2/hostedzones",
    "Wix": "https://manage.wix.com/account/domains",
}

TYPE_A, TYPE_NS, TYPE_CNAME, TYPE_TXT, TYPE_AAAA = 1, 2, 5, 16, 28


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
            timeout=DNS_TIMEOUT,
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

    A CNAME to the target is the plain case. A flattened bare domain shows only addresses, so every
    IPv4 and IPv6 address must be among the target's own; one stray AAAA would send IPv6 browsers,
    and their sign-in codes, elsewhere.
    """
    if not host or not target():
        return False
    key = _points_key(host)
    if not fresh:
        cached = cache.get(key)
        if cached is not None:
            return None if cached == -1 else bool(cached)
    found = _resolves_to_target(host)
    cache.set(
        key, -1 if found is None else int(found), UNKNOWN_CACHE_SECONDS if found is None else POINTS_CACHE_SECONDS
    )
    return found


def _resolves_to_target(host: str):
    rows = _lookup(host, "A")
    if rows is None:
        return None
    if target() in _data(rows, TYPE_CNAME):
        return True
    six = _lookup(host, "AAAA")
    ours, ours_six = _lookup(target(), "A"), _lookup(target(), "AAAA")
    if six is None or ours is None or ours_six is None:
        return None
    addresses = _data(rows, TYPE_A)
    return bool(addresses) and addresses <= _data(ours, TYPE_A) and _data(six, TYPE_AAAA) <= _data(ours_six, TYPE_AAAA)


def ownership_token(site) -> str:
    """What the club puts in a TXT record to show a domain is its own; the same for all its domains."""
    digest = hmac.new(settings.SECRET_KEY.encode(), f"club-site-domain:{site.pk}".encode(), hashlib.sha256)
    return digest.hexdigest()[:32]


def txt_name(hostname: str) -> str:
    return f"{TXT_PREFIX}.{hostname}"


def owns(site, hostname: str):
    """Whether the TXT record proving the club owns ``hostname`` is there: True, False or None."""
    rows = _lookup(txt_name(hostname), "TXT")
    if rows is None:
        return None
    return ownership_token(site) in {value.strip('"') for value in _data(rows, TYPE_TXT)}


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


def steps(site, hostname: str, mail_only: bool = False) -> dict:
    """What to add at the club's DNS host for ``hostname``: the records, the host, and a line for a bare domain."""
    key = f"club-domain-steps:{site.pk}:{hostname}:{int(mail_only)}"
    found = cache.get(key)
    if found:
        return found
    zone, servers = _zone_of(hostname)
    provider, flattens = provider_for(servers)
    bare = hostname == zone
    name = "@" if bare else hostname[: -len(zone) - 1]
    note = ""
    point = {"type": "CNAME", "name": name, "value": target()}
    if bare and flattens is False:
        point = None
        note = (
            f"{provider} can't point a bare domain at a name: add www.{zone} instead, and forward {zone} to it there."
        )
    elif bare and flattens is None:
        point["type"] = "ALIAS"
        note = f"Use ALIAS, ANAME or CNAME flattening if your DNS host has it; if not, add www.{zone} instead and forward {zone} to it."
    elif provider == "Cloudflare":
        note = "Set it to DNS only (grey cloud)."
    proof = {"type": "TXT", "name": txt_name(hostname)[: -len(zone) - 1], "value": ownership_token(site)}
    if mail_only:
        point, note = None, ""
    records = [point, proof] if point else [proof]
    page = DNS_PAGES.get(provider, "")
    found = {
        "zone": zone,
        "provider": provider,
        "records": records,
        "note": note,
        "dns_url": page.format(zone=zone) if page else "",
    }
    # Without nameservers the lookup failed or the domain doesn't exist yet: ask again soon, not every load.
    cache.set(key, found, STEPS_CACHE_SECONDS if servers else UNKNOWN_CACHE_SECONDS)
    return found


def steps_text(hostname: str, found: dict, mail_only: bool = False) -> str:
    """The steps as plain text, to send to whoever looks after the club's domain."""
    first = (
        f"Please set up {hostname} for our club's email."
        if mail_only
        else f"Please point {hostname} at our club's new website."
    )
    lines = [first]
    if found.get("provider"):
        lines.append(f"Its DNS is at {found['provider']}.")
    if found.get("dns_url"):
        lines.append(f"The DNS settings are at {found['dns_url']}")
    for record in found.get("records") or []:
        lines.append(f"Add a DNS record: type {record['type']}, name {record['name']}, value {record['value']}")
    if found.get("note"):
        lines.append(found["note"])
    return "\n".join(lines)


# ------------------------------------------------------------------------------------------------ the club's domains


def add(site, raw: str, mail_only: bool = False):
    """``(domain, problem)``: a new pending domain for the site, registered with Cloudflare.

    A ``mail_only`` domain is only for the club's email: its website stays wherever it is, so it isn't
    registered with Cloudflare and is owned once its TXT record is there.

    A domain another club added but never proved is taken over: proof is a TXT record only the
    domain's owner can set, so an unproven claim holds nothing worth keeping, and keeping it would let
    any club squat on another's domain.
    """
    from . import club_sites
    from .models import ClubSiteDomain

    hostname, problem = club_sites.normalize_hostname(raw)
    if problem:
        return None, problem
    from . import club_mail

    if mail_only and not club_mail.enabled():
        return None, "Club email isn't set up on this site yet."
    if not mail_only and not enabled():
        return None, "Club domains aren't set up on this site yet."
    existing = ClubSiteDomain.objects.filter(hostname=hostname).first()
    if existing and existing.site_id == site.pk:
        return existing, ""
    if existing and (existing.verified or existing.owned_on):
        return None, "Another club already uses that domain."
    if not mail_only:
        base = hostname.removeprefix("www.")
        # Cloudflare for SaaS limits custom hostnames: a club gets one website domain, and its www variant is free.
        # Email-only domains never reach Cloudflare, so they don't count.
        others = site.domains.filter(mail_only=False).exclude(pk=existing.pk if existing else None)
        if any(other.hostname.removeprefix("www.") != base for other in others):
            return None, "A club can have one website domain (plus its www version). Remove the other first."
    if site.domains.count() >= MAX_DOMAINS:
        return None, f"A website can have {MAX_DOMAINS} domains. Remove one first."
    if existing:
        mail_hostname = existing.mail_hostname
        claimed = ClubSiteDomain.objects.filter(pk=existing.pk, verified=False, owned_on__isnull=True).update(
            site=site,
            mail_only=mail_only,
            is_primary=False,
            problem="",
            checked_on=None,
            verified_on=None,
            emailed_on=None,
            forward_email=False,
            forward_to="",
            mail_hostname="",
            mail_ready=False,
        )
        if not claimed:
            return None, "Another club already uses that domain."
        # The last club's forwarding goes with it, and so does what SES held for it.
        existing.mail_routes.all().delete()
        club_mail.forget(mail_hostname)
        existing.refresh_from_db()
        return existing, ""
    try:
        with transaction.atomic():
            domain = ClubSiteDomain.objects.create(site=site, hostname=hostname, is_primary=False, mail_only=mail_only)
    except IntegrityError:
        return None, "Another club already uses that domain."
    if mail_only:
        check(domain)
        return domain, ""
    cloudflare_id, problem = _create(hostname)
    if problem:
        domain.delete()
        return None, problem
    domain.cloudflare_id = cloudflare_id
    domain.save(update_fields=["cloudflare_id"])
    return domain, ""


def forget_note(domain) -> str:
    """What the domain card says about a domain that still isn't connected a day after it was added."""
    if domain.usable or timezone.now() - domain.created_on <= timedelta(hours=24):
        return ""
    return f"Without it, it's removed after {FORGET_DAYS} days."


def make_primary(domain) -> bool:
    """Make a working domain the site's main address. False for one that doesn't work yet."""
    from . import club_sites

    if not domain.verified:
        return False
    domain.site.domains.exclude(pk=domain.pk).update(is_primary=False)
    domain.is_primary = True
    domain.save(update_fields=["is_primary"])
    club_sites.forget_site(domain.site)
    return True


def _main_if_none(site) -> None:
    if not site.domains.filter(verified=True, is_primary=True).exists():
        following = site.domains.filter(verified=True).order_by("pk").first()
        if following:
            make_primary(following)


def remove(domain) -> None:
    from . import club_mail, club_sites

    site = domain.site
    club_sites.forget_site(site)
    cloudflare_id = domain.cloudflare_id
    mail_hostname = domain.mail_hostname
    domain.delete()
    club_mail.forget(mail_hostname)
    cache.delete(_points_key(domain.hostname))
    _delete(cloudflare_id)
    _main_if_none(site)


def check(domain) -> str:
    """Ask Cloudflare and DNS about a domain now, and verify it if all agree.

    Returns ``ok``, ``failed`` or ``unknown`` (a lookup that didn't answer). Never takes a verified domain
    off: the editor's button would otherwise let one DNS hiccup take a working site down. ``watch`` does.
    """
    from . import club_sites

    if domain.mail_only:
        return _check_owned(domain)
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
    proven = owns(domain.site, domain.hostname)
    if pointed is None or proven is None:
        return "unknown"
    if not pointed:
        problem = (
            f"{domain.hostname} no longer points here."
            if domain.verified
            else f"{domain.hostname} doesn't point here yet."
        )
    elif not proven:
        problem = f"The TXT record at {txt_name(domain.hostname)} is missing."
    else:
        problem = _cloudflare_problem(result)
    now = timezone.now()
    domain.problem = problem[:300]
    domain.checked_on = now
    fields = ["problem", "checked_on"]
    if not problem:
        domain.verified_on = now
        fields.append("verified_on")
        if not domain.verified:
            domain.verified = True
            fields.append("verified")
    domain.save(update_fields=fields)
    if "verified" in fields:
        club_sites.forget_site(domain.site)
        _main_if_none(domain.site)
        domain.refresh_from_db(fields=["is_primary"])
    return "failed" if problem else "ok"


def _check_owned(domain) -> str:
    """A mail-only domain: whether its TXT record still says it's the club's. Saved as ``owned_on``."""
    proven = owns(domain.site, domain.hostname)
    if proven is None:
        return "unknown"
    now = timezone.now()
    domain.checked_on = now
    domain.problem = "" if proven else f"The TXT record at {txt_name(domain.hostname)} is missing."
    fields = ["checked_on", "problem"]
    if proven:
        domain.owned_on = now
        fields.append("owned_on")
    domain.save(update_fields=fields)
    return "ok" if proven else "failed"


def disown(domain) -> None:
    """A mail-only domain whose TXT record is gone: its email stops coming here."""
    from . import club_mail

    # verified_on is when it last worked, which the watch counts its month from.
    domain.verified_on = domain.owned_on
    domain.owned_on = None
    domain.save(update_fields=["owned_on", "verified_on"])
    if domain.forward_email:
        club_mail.stop(domain)


def unverify(domain) -> None:
    from . import club_sites

    domain.verified = False
    domain.save(update_fields=["verified"])
    cache.delete(_points_key(domain.hostname))
    club_sites.forget_site(domain.site)
    if domain.is_primary:
        _main_if_none(domain.site)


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


def _email(domain, subject: str, lines: list[str]) -> bool:
    """One message to each of the club's addresses, so none of them sees the others."""
    from post_office import mail

    from .club_sites import site_domain

    club = domain.site.club
    page = reverse("club_site_domains", kwargs={"slug": club.slug})
    scheme = "http" if settings.DEBUG else "https"
    message = "\n".join([*lines, "", f"{scheme}://{site_domain()}{page}"])
    sent = False
    for address in admin_addresses(club):
        try:
            mail.send([address], settings.DEFAULT_FROM_EMAIL, subject=subject, message=message)
            sent = True
        except Exception:
            logger.exception("Could not queue the domain email for %s", domain.hostname)
    if sent:
        domain.emailed_on = timezone.now()
        domain.save(update_fields=["emailed_on"])
    return sent


def _claim_setup_email(domain) -> bool:
    """True for exactly one caller, once per club and hostname ever: the unique row is the claim."""
    from django.db import IntegrityError

    from .models import ClubDomainSetupEmail

    try:
        _, created = ClubDomainSetupEmail.objects.get_or_create(club=domain.site.club, hostname=domain.hostname.lower())
    except IntegrityError:
        return False
    return created


def _release_setup_email(domain) -> None:
    from .models import ClubDomainSetupEmail

    ClubDomainSetupEmail.objects.filter(club=domain.site.club, hostname=domain.hostname.lower()).delete()


def watch(now=None) -> dict:
    """Run daily: check what's due, take moved domains off, nudge unpointed ones, forget abandoned ones.

    The stalest first, and one domain's failure never stops the rest, so a run cut short by its time
    limit picks up tomorrow where it stopped.
    """
    from celery.exceptions import SoftTimeLimitExceeded
    from django.db.models import F

    from . import club_mail
    from .models import ClubSiteDomain

    counts = {"checked": 0, "verified": 0, "unverified": 0, "nudged": 0, "forgotten": 0}
    websites, mail = enabled(), club_mail.enabled()
    if not websites and not mail:
        return counts
    now = now or timezone.now()
    domains = ClubSiteDomain.objects.select_related("site__club").filter(site__club__site_enabled=True)
    if not websites:
        # Only club email is set up here: its email-only domains still need watching.
        domains = domains.filter(mail_only=True)
    for domain in domains.order_by(F("checked_on").asc(nulls_first=True), "pk"):
        try:
            _watch_one(domain, now, counts)
        except SoftTimeLimitExceeded:
            raise
        except Exception:
            logger.exception("Watching club domain %s failed", domain.hostname)
    return counts


def _watch_one(domain, now, counts) -> None:
    from . import club_mail

    if domain.forward_email:
        club_mail.check(domain)
    if domain.mail_only and domain.owned_on:
        due = domain.problem or domain.checked_on is None or now - domain.checked_on > timedelta(days=RECHECK_DAYS)
        if not due:
            return
        had_problem = bool(domain.problem)
        outcome = check(domain)
        counts["checked"] += 1
        if outcome == "failed" and had_problem:
            disown(domain)
            counts["unverified"] += 1
            _email(
                domain,
                f"Email to {domain.hostname} no longer comes to your club",
                [f"{domain.problem} Without it, we can't tell the domain is still the club's, so its email stopped."],
            )
        return
    if domain.verified:
        due = domain.problem or domain.checked_on is None or now - domain.checked_on > timedelta(days=RECHECK_DAYS)
        if not due:
            return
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
                    f"{domain.problem} It no longer shows your club's website.",
                    "",
                    f"Without it, it's removed after {FORGET_DAYS} days.",
                ],
            )
        return
    # Counted from when it last worked, or was added: a domain that worked for years and just moved
    # gets the same month as a new one.
    last_good = domain.verified_on or domain.created_on
    if now - last_good > timedelta(days=FORGET_DAYS):
        remove(domain)
        counts["forgotten"] += 1
        return
    outcome = check(domain)
    counts["checked"] += 1
    if outcome == "ok":
        counts["verified"] += 1
    elif (
        outcome == "failed"
        and now - domain.created_on > timedelta(days=NUDGE_AFTER_DAYS)
        and _claim_setup_email(domain)
    ):
        sent = False
        try:
            found = steps(domain.site, domain.hostname, domain.mail_only)
            sent = _email(
                domain,
                f"{domain.hostname} isn't set up for your club yet",
                [
                    steps_text(domain.hostname, found, domain.mail_only),
                    "",
                    f"Without it, it's removed after {FORGET_DAYS} days.",
                ],
            )
        finally:
            if not sent:
                # Nothing went out (it raised, or the club has no address): the next run may try again.
                _release_setup_email(domain)
        if sent:
            counts["nudged"] += 1
