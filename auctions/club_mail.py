"""Email to a club's own domain, forwarded to one address the club picks: a catch-all, for clubs with no mailbox.

Mail reaches the same SES receiving and ``ses-inbound-router`` Lambda as this site's own aliases
(``SES.md``), in ``CLUB_MAIL_REGION``. For that, the domain has to be an SES identity there (its three
DKIM CNAMEs) and its MX has to point at SES. ``start`` creates the identity, ``check`` sees both, and
``resolve`` is what ``/api/v1/email-routing/resolve/`` answers for an address at the domain.

Mail goes to the bare domain (``mail_hostname``) even when the site is on ``www``, which is a CNAME and
can't have an MX. Only a domain with no mail of its own: changing MX replaces whatever mailbox it had,
so ``start`` refuses while another server takes its mail, or while DNS can't say. The forward goes only to an address the club
already has (``site_forms.club_addresses``), checked again at every message.
"""

from __future__ import annotations

import logging

from django.conf import settings

logger = logging.getLogger(__name__)

TYPE_MX = 15


def region() -> str:
    return (getattr(settings, "CLUB_MAIL_REGION", "") or "").strip()


def inbound_host() -> str:
    return f"inbound-smtp.{region()}.amazonaws.com"


def enabled() -> bool:
    from .email_routing import email_routing_enabled

    return bool(region() and email_routing_enabled())


def _ses():
    import boto3

    return boto3.client(
        "sesv2",
        region_name=region(),
        aws_access_key_id=settings.AWS_ACCESS_KEY_ID or None,
        aws_secret_access_key=settings.AWS_SECRET_ACCESS_KEY or None,
    )


def mx_hosts(hostname: str):
    """The domain's own MX hosts (not ones reached through a CNAME), or None when DNS couldn't be asked."""
    from .club_domains import _data, _lookup

    rows = _lookup(hostname, "MX")
    if rows is None:
        return None
    own = [row for row in rows if str(row.get("name", hostname)).lower().rstrip(".") == hostname]
    return {value.split()[-1] for value in _data(own, TYPE_MX) if value.split()}


def dkim_records(hostname: str):
    """``(records, problem)``: the three DKIM CNAMEs SES wants, creating the identity the first time."""
    try:
        client = _ses()
        try:
            found = client.get_email_identity(EmailIdentity=hostname)
        except client.exceptions.NotFoundException:
            found = client.create_email_identity(EmailIdentity=hostname)
    except Exception as exc:
        logger.warning("SES identity for %s failed: %s", hostname, type(exc).__name__)
        return [], "Couldn't set up email for it just now. Try again later."
    tokens = (found.get("DkimAttributes") or {}).get("Tokens") or []
    records = [
        {"type": "CNAME", "name": f"{token}._domainkey", "value": f"{token}.dkim.amazonses.com"} for token in tokens
    ]
    return records, ""


def _identity_ready(hostname: str):
    try:
        found = _ses().get_email_identity(EmailIdentity=hostname)
    except Exception as exc:
        logger.warning("SES identity check for %s failed: %s", hostname, type(exc).__name__)
        return None
    return bool(found.get("VerifiedForSendingStatus")) or (found.get("DkimAttributes") or {}).get("Status") == "SUCCESS"


def _loops(address: str, mail_hostname: str) -> bool:
    """Whether forwarding to ``address`` would come straight back in through SES, and be dropped there."""
    from .email_routing import email_routing_domain
    from .models import ClubSiteDomain

    at = address.rsplit("@", 1)[-1].lower()
    if at in (mail_hostname, email_routing_domain()) or at.endswith("." + mail_hostname):
        return True
    return ClubSiteDomain.objects.filter(mail_hostname=at, forward_email=True).exists()


def start(domain, forward_to: str) -> str:
    """Turn forwarding on for a working domain's bare domain, to an address the club has. A problem, or ""."""
    from .club_domains import _zone_of
    from .models import ClubSiteDomain
    from .site_forms import club_addresses

    if not enabled():
        return "Email forwarding isn't set up on this site yet."
    if not domain.verified:
        return "The domain has to work first."
    address = (forward_to or "").strip()
    if address.lower() not in club_addresses(domain.site.club):
        return "Forward to the club's contact address or a member's."
    zone, servers = _zone_of(domain.hostname)
    if not servers:
        return "Couldn't look the domain up just now. Try again in a minute."
    if _loops(address, zone):
        return f"Forward to an address that isn't at {zone}."
    taken = ClubSiteDomain.objects.filter(mail_hostname=zone, forward_email=True).exclude(pk=domain.pk)
    if taken.exists():
        return f"Email for {zone} is already forwarded."
    hosts = mx_hosts(zone)
    if hosts is None:
        return "Couldn't look the domain up just now. Try again in a minute."
    others = sorted(host for host in hosts if host != inbound_host())
    if others:
        return f"{zone} already gets email at {others[0]}. Forwarding would cut that off."
    _, problem = dkim_records(zone)
    if problem:
        return problem
    domain.forward_email = True
    domain.mail_hostname = zone
    domain.forward_to = address
    domain.save(update_fields=["forward_email", "mail_hostname", "forward_to"])
    check(domain)
    return ""


def stop(domain) -> None:
    """Stop forwarding, and drop the SES identity, so nothing can send as the domain from here."""
    hostname = domain.mail_hostname
    domain.forward_email = False
    domain.mail_ready = False
    domain.mail_hostname = ""
    domain.save(update_fields=["forward_email", "mail_ready", "mail_hostname"])
    if hostname:
        forget(hostname)


def forget(hostname: str) -> None:
    """Drop the SES identity of a domain that is gone."""
    if not enabled() or not hostname:
        return
    try:
        _ses().delete_email_identity(EmailIdentity=hostname)
    except Exception as exc:
        logger.info("No SES identity to drop for %s: %s", hostname, type(exc).__name__)


def check(domain) -> bool | None:
    """Whether mail to the domain reaches SES now; saved as ``mail_ready``. None when it couldn't be asked."""
    if not domain.forward_email or not domain.mail_hostname or not enabled():
        return False
    hosts = mx_hosts(domain.mail_hostname)
    identity = _identity_ready(domain.mail_hostname)
    if hosts is None or identity is None:
        return None
    ready = bool(identity) and hosts == {inbound_host()}
    if ready != domain.mail_ready:
        domain.mail_ready = ready
        domain.save(update_fields=["mail_ready"])
    return ready


def steps(domain) -> list[dict]:
    """The records forwarding needs at the bare domain: the MX, and SES's DKIM CNAMEs."""
    records, _ = dkim_records(domain.mail_hostname)
    return [{"type": "MX", "name": "@", "value": f"10 {inbound_host()}"}, *records]


def resolve(address: str):
    """Where mail to ``address`` at a club's domain goes: ``{"recipient", "display_name"}``, or None."""
    from .models import ClubSiteDomain
    from .site_forms import club_addresses

    _, _, hostname = (address or "").strip().lower().rpartition("@")
    if not hostname:
        return None
    domain = (
        ClubSiteDomain.objects.select_related("site__club")
        .filter(
            mail_hostname=hostname, verified=True, forward_email=True, mail_ready=True, site__club__site_enabled=True
        )
        .first()
    )
    if domain is None:
        return None
    club = domain.site.club
    # Checked again now: someone who has since left the club gets nothing more.
    if domain.forward_to.lower() not in club_addresses(club) or _loops(domain.forward_to, hostname):
        return None
    return {"recipient": domain.forward_to, "display_name": club.name}
