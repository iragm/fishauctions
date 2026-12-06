"""Email to a club's own domain, forwarded to one address the club picks: a catch-all, for clubs with no mailbox.

Mail reaches the same SES receiving and ``ses-inbound-router`` Lambda as this site's own aliases
(``SES.md``), in ``CLUB_MAIL_REGION``. For that, the domain has to be an SES identity there (its three
DKIM CNAMEs) and its MX has to point at SES. ``start`` creates the identity, ``check`` sees both, and
``resolve`` is what ``/api/v1/email-routing/resolve/`` answers for an address at the domain.

Mail goes to the bare domain (``mail_hostname``) even when the site is on ``www``, which is a CNAME and
can't have an MX. Only a domain with no mail of its own: changing MX replaces whatever mailbox it had,
so ``start`` refuses while another server takes its mail, or while DNS can't say. The forward goes only to an address the club
already has (``site_forms.club_addresses``), checked again at every message.

A domain's website can be elsewhere: a ``mail_only`` domain is the club's once its ``_club-site`` TXT record
is there (``owned_on``), and is otherwise treated like a working one here. One address can go to one
member (``ClubMailRoute``, like president@) while they hold a club permission; the rest go to ``forward_to``.
"""

from __future__ import annotations

import logging
import re

from django.conf import settings

logger = logging.getLogger(__name__)

TYPE_MX = 15
LOCAL_PART = re.compile(r"^[a-z0-9](?:[a-z0-9._+-]{0,62}[a-z0-9])?$")
MAX_ROUTES = 20


def usable(domain) -> bool:
    """Whether the club's email can come in at this domain: its website works here, or it's proven the club's."""
    return bool(domain.verified or (domain.mail_only and domain.owned_on))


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
    if not usable(domain):
        return (
            "Add the TXT record first, so we know the domain is the club's."
            if domain.mail_only
            else "The domain has to work first."
        )
    address = (forward_to or "").strip()
    if address.lower() not in club_addresses(domain.site.club):
        return "Forward to the club's contact address or a member's."
    zone, servers = _zone_of(domain.hostname)
    if not servers:
        return "Couldn't look the domain up just now. Try again in a minute."
    if domain.mail_only and zone != domain.hostname:
        # Its TXT record proves this name only; the email would be the whole of the zone's.
        return f"Add {zone} itself for email, and prove that one."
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


def route_address(member) -> str:
    """Where a routed address delivers: the member's account email, else the one the club has."""
    return ((member.user.email if member.user_id else "") or member.email or "").strip()


def holds_a_permission(member) -> bool:
    from .club_sites import PERMISSION_ROLES

    return any(getattr(member, flag) for flag, _role in PERMISSION_ROLES)


def route_members(club):
    """Who an address can go to: members holding a club permission."""
    from django.db.models import Q

    from .club_sites import PERMISSION_ROLES
    from .models import ClubMember

    any_permission = Q()
    for flag, _role in PERMISSION_ROLES:
        any_permission |= Q(**{flag: True})
    return ClubMember.objects.filter(any_permission, club=club, is_deleted=False).order_by("name")


def add_route(domain, local_part: str, member_pk) -> str:
    """Send one address at the domain to a member with a club permission. A problem, or ""."""
    from .models import ClubMailRoute

    local = (local_part or "").strip().lower().split("@")[0]
    if not LOCAL_PART.match(local):
        return "Use letters, numbers, dots or dashes before the @, like president."
    try:
        pk = int(member_pk or 0)
    except (ValueError, TypeError):
        pk = 0
    member = route_members(domain.site.club).filter(pk=pk).first()
    if member is None:
        return "Pick someone with a club permission."
    if not route_address(member):
        return f"{member.name or 'That member'} has no email address."
    if domain.mail_routes.count() >= MAX_ROUTES and not domain.mail_routes.filter(local_part=local).exists():
        return f"A domain can have {MAX_ROUTES} addresses."
    ClubMailRoute.objects.update_or_create(domain=domain, local_part=local, defaults={"member": member})
    return ""


def resolve(address: str):
    """Where mail to ``address`` at a club's domain goes: ``{"recipient", "display_name"}``, or None."""
    from django.db.models import Q

    from .models import ClubSiteDomain
    from .site_forms import club_addresses

    local, _, hostname = (address or "").strip().lower().rpartition("@")
    if not hostname:
        return None
    domain = (
        ClubSiteDomain.objects.select_related("site__club")
        .filter(Q(verified=True) | Q(mail_only=True, owned_on__isnull=False))
        .filter(mail_hostname=hostname, forward_email=True, mail_ready=True, site__club__site_enabled=True)
        .first()
    )
    if domain is None:
        return None
    club = domain.site.club
    route = domain.mail_routes.select_related("member__user").filter(local_part=local).first()
    if route is not None:
        member = route.member
        # Checked now: someone who left the club or gave up their role gets nothing more; the rest still arrives.
        recipient = route_address(member)
        if member.is_deleted or not holds_a_permission(member) or not recipient or _loops(recipient, hostname):
            route = None
        else:
            return {"recipient": recipient, "display_name": club.name}
    # Checked again now: someone who has since left the club gets nothing more.
    if domain.forward_to.lower() not in club_addresses(club) or _loops(domain.forward_to, hostname):
        return None
    return {"recipient": domain.forward_to, "display_name": club.name}
