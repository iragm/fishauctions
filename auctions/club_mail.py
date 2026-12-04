"""Email to a club's own domain, forwarded to one address the club picks: a catch-all, for clubs with no mailbox.

Mail reaches the same SES receiving and ``ses-inbound-router`` Lambda as this site's own aliases
(``SES.md``), in ``CLUB_MAIL_REGION``. For that, the domain has to be an SES identity there (its three
DKIM CNAMEs) and its MX has to point at SES. ``start`` creates the identity, ``check`` sees both, and
``resolve`` is what ``/api/v1/email-routing/resolve/`` answers for an address at the domain.

Only a domain with no mail of its own: changing MX replaces whatever mailbox it had, so ``existing_mx``
blocks turning it on while another server takes its mail. The forward goes only to an address the club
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
    """The domain's MX hosts, or None when DNS couldn't be asked."""
    from .club_domains import _data, _lookup

    rows = _lookup(hostname, "MX")
    if rows is None:
        return None
    return {value.split()[-1] for value in _data(rows, TYPE_MX) if value.split()}


def existing_mx(hostname: str) -> str:
    """The mail server that takes this domain's mail now, if it isn't SES: forwarding would cut it off."""
    hosts = mx_hosts(hostname) or set()
    others = sorted(host for host in hosts if host != inbound_host())
    return others[0] if others else ""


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


def start(domain, forward_to: str) -> str:
    """Turn forwarding on for a working domain, to an address the club has. Returns a problem, or ""."""
    from .site_forms import club_addresses

    if not enabled():
        return "Email forwarding isn't set up on this site yet."
    if not domain.verified:
        return "The domain has to work first."
    address = (forward_to or "").strip()
    if address.lower() not in club_addresses(domain.site.club):
        return "Forward to the club's contact address or a member's."
    other = existing_mx(domain.hostname)
    if other:
        return f"{domain.hostname} already gets email at {other}. Forwarding would cut that off."
    _, problem = dkim_records(domain.hostname)
    if problem:
        return problem
    domain.forward_email = True
    domain.forward_to = address
    domain.save(update_fields=["forward_email", "forward_to"])
    check(domain)
    return ""


def stop(domain) -> None:
    domain.forward_email = False
    domain.mail_ready = False
    domain.save(update_fields=["forward_email", "mail_ready"])


def forget(hostname: str) -> None:
    """Drop the SES identity of a domain that is gone."""
    if not enabled():
        return
    try:
        _ses().delete_email_identity(EmailIdentity=hostname)
    except Exception as exc:
        logger.info("No SES identity to drop for %s: %s", hostname, type(exc).__name__)


def check(domain) -> bool | None:
    """Whether mail to the domain reaches SES now; saved as ``mail_ready``. None when it couldn't be asked."""
    if not domain.forward_email or not enabled():
        return False
    hosts = mx_hosts(domain.hostname)
    identity = _identity_ready(domain.hostname)
    if hosts is None or identity is None:
        return None
    ready = bool(identity) and hosts == {inbound_host()}
    if ready != domain.mail_ready:
        domain.mail_ready = ready
        domain.save(update_fields=["mail_ready"])
    return ready


def steps(domain) -> list[dict]:
    """The records forwarding needs: the MX, and SES's DKIM CNAMEs."""
    from .club_domains import _zone_of

    zone, _ = _zone_of(domain.hostname)
    name = "@" if domain.hostname == zone else domain.hostname[: -len(zone) - 1]
    records, _ = dkim_records(domain.hostname)
    suffix = "" if name == "@" else f".{name}"
    for record in records:
        record["name"] += suffix
    return [{"type": "MX", "name": name, "value": f"10 {inbound_host()}"}, *records]


def resolve(address: str):
    """Where mail to ``address`` at a club's domain goes: ``{"recipient", "display_name"}``, or None."""
    from .models import ClubSiteDomain
    from .site_forms import club_addresses

    _, _, hostname = (address or "").strip().lower().rpartition("@")
    if not hostname:
        return None
    domain = (
        ClubSiteDomain.objects.select_related("site__club")
        .filter(hostname=hostname, verified=True, forward_email=True, mail_ready=True, site__club__site_enabled=True)
        .first()
    )
    if domain is None:
        return None
    club = domain.site.club
    # Checked again now: someone who has since left the club gets nothing more.
    if domain.forward_to.lower() not in club_addresses(club):
        return None
    return {"recipient": domain.forward_to, "display_name": club.name}
