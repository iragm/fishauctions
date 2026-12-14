"""Donation tracking: the record of who a club has asked for a donation, and what they said.

This site sends no donation email. A club works its list like a spreadsheet (the vendor page, the CSV
import), or an AI assistant connected over MCP does it from the user's own mailbox through their email
connector and files each message here:

* :func:`record_own_email`: file a message from the user's own mailbox, either way.
* :func:`record_offsite_contact`: a request made on a vendor's own form, by phone or in person.
* :func:`unsubscribe_footer`: the opt-out line an assistant is told to end an email with.
* :func:`import_vendors_csv`, :func:`fetch_logo`: the spreadsheet import and the sponsor logos.

Nothing here reads a message with a model: the assistant that read it supplies the summary and status,
held to :data:`~auctions.models.DonationVendor.LLM_ASSIGNABLE_STATUSES` and the floors in
:func:`apply_incoming_status`.
"""

from __future__ import annotations

import datetime
import logging
import re
from email.utils import parseaddr

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from .email_routing import email_routing_domain, email_routing_enabled
from .models import ClubHistory, DonationEmail, DonationUnsubscribe, DonationVendor, clean_email_address

logger = logging.getLogger(__name__)

# --- limits ------------------------------------------------------------------

#: Characters kept of one summary line.
SUMMARY_LENGTH = 200


# --- text handling -----------------------------------------------------------

#
# Every pattern runs on a stranger's email, so it must fail fast: tag patterns exclude "<" as well
# as ">", or "<img<img<img..." scans quadratically.
_IMG_TAG_RE = re.compile(r"<img[^<>]*>", re.IGNORECASE)
_TAG_RE = re.compile(r"<[^<>]+>")
_SCRIPT_STYLE_OPEN_RE = re.compile(r"<(script|style)\b[^<>]*>", re.IGNORECASE)
_SCRIPT_STYLE_CLOSE_RE = {
    "script": re.compile(r"</script\s*>", re.IGNORECASE),
    "style": re.compile(r"</style\s*>", re.IGNORECASE),
}
_DATA_URI_RE = re.compile(r"data:[^\s\"'>]{40,}", re.IGNORECASE)
_BLANK_LINES_RE = re.compile(r"\n{3,}")


def _strip_script_and_style(text):
    """Drop ``<script>``/``<style>`` blocks, contents included.

    Walked by hand to stay linear on repeated unclosed tags; a tag name with no closer is written off.
    An unclosed tag is left for :data:`_TAG_RE` rather than swallowing the message.
    """
    pieces = []
    position = 0
    exhausted: set[str] = set()
    while True:
        opening = _SCRIPT_STYLE_OPEN_RE.search(text, position)
        if not opening:
            break
        name = opening.group(1).lower()
        closing = None if name in exhausted else _SCRIPT_STYLE_CLOSE_RE[name].search(text, opening.end())
        if not closing:
            exhausted.add(name)
            pieces.append(text[position : opening.end()])
            position = opening.end()
            continue
        pieces.append(text[position : opening.start()])
        pieces.append(" ")
        position = closing.end()
    pieces.append(text[position:])
    return "".join(pieces)


def strip_email_html(raw):
    """Reduce an email body to plain text. Images and inline ``data:`` payloads go entirely."""
    text = raw or ""
    text = _strip_script_and_style(text)
    text = _IMG_TAG_RE.sub(" ", text)
    text = _DATA_URI_RE.sub("[image removed]", text)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"</p\s*>", "\n\n", text, flags=re.IGNORECASE)
    text = _TAG_RE.sub("", text)
    for entity, char in (("&nbsp;", " "), ("&amp;", "&"), ("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"')):
        text = text.replace(entity, char)
    text = _BLANK_LINES_RE.sub("\n\n", text)
    return text.strip()


def truncate_for_model(text, limit):
    """Cut *text* to *limit* characters on a word boundary, marking where it was cut."""
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    clipped = body[:limit]
    space = clipped.rfind(" ")
    if space > limit * 0.8:
        clipped = clipped[:space]
    return clipped.rstrip() + "\n\n[truncated]"


def sender_address(raw):
    """Pull the bare address out of a ``From:`` header value."""
    return (parseaddr(raw or "")[1] or "").strip().lower()


# --- replies -----------------------------------------------------------------


def apply_incoming_status(vendor, status, *, user=None):
    """Move *vendor* to *status* unless pinned. True when changed. "Do not contact" and unsubscribed are
    floors a cheerful reply can't undo.
    """
    if status not in DonationVendor.LLM_ASSIGNABLE_STATUSES:
        return False
    if vendor.status == DonationVendor.STATUS_DO_NOT_CONTACT or vendor.unsubscribed:
        return False
    # A received donation outranks anything inferred from later mail.
    if vendor.status == DonationVendor.STATUS_RECEIVED:
        return False
    if vendor.status == status:
        return False
    previous = vendor.get_status_display()
    vendor.status = status
    vendor.save(update_fields=["status"])
    ClubHistory.objects.create(
        club=vendor.club,
        user=user,
        action=f"Donation status for {vendor.name} changed from {previous} to {vendor.get_status_display()} by a reply",
        applies_to="DONATIONS",
    )
    return True


def adopt_replying_address(vendor, sender, *, user=None):
    """A vendor who wrote back is a vendor we can email. Returns True when the row changed.

    Their form asked for an address, so their answer arrives in the user's mailbox from somebody this
    site doesn't know. From then on the conversation is email: the reply is filed against them, the
    unsubscribe link travels with it, and nobody has to find the form again. Only the *first* address
    is adopted -- a later reply from a colleague doesn't move the vendor to their inbox.

    Refused for a machine (:func:`is_a_no_reply_address`) and for an address another vendor of this
    club already holds, which is the uniqueness rule ``DonationVendorForm.clean_email`` applies and
    this path has no form to apply it for it.
    """
    from .models import DonationVendor

    if not vendor.contacted_off_site:
        return False
    try:
        # A ``From:`` header is whatever a stranger's mail server put there, and this path has no form
        # to check it. An unusable address is the same as none: don't write it onto the vendor.
        address = clean_email_address(sender)
    except ValidationError:
        logger.info("Not adopting %r for vendor %s: not a usable address", sender, vendor.pk)
        address = ""
    if vendor.email:
        # We already know how to write to them; only the method was wrong.
        address = vendor.email
    elif not address or is_a_no_reply_address(address):
        return False
    elif (
        DonationVendor.objects.filter(club=vendor.club, email=address, is_deleted=False).exclude(pk=vendor.pk).exists()
    ):
        logger.info("Not adopting %s for vendor %s: another vendor of this club has it", address, vendor.pk)
        return False
    was = vendor.get_contact_method_display()
    vendor.email = address
    vendor.contact_method = DonationVendor.CONTACT_EMAIL
    # ``save()`` applies the unsubscribe floor to the address we just learned, which is the point of
    # it being there: somebody who opted out and then wrote in is still opted out.
    vendor.save(update_fields=["email", "contact_method"])
    ClubHistory.objects.create(
        club=vendor.club,
        user=user,
        action=f"{vendor.name} replied from {address}, so they're contacted by email now, not {was.lower()}",
        applies_to="DONATIONS",
    )
    return True


# --- recording ---------------------------------------------------------------


class DonationSendError(Exception):
    """Recording was refused. The message is safe to show to the admin."""


#: The footer's one line, shared with :func:`strip_donation_footer`.
FOOTER_MARKER = "If you don't want to be contacted again:"

#: The first line of the footer mail this site used to send carried, above the club's postal address.
#: Only kept to cut it back off old stored messages.
ADDRESS_FOOTER_MARKER = "This message is a donation request from:"

#: The rule above the footer, so stripping leaves no dangling separator.
_FOOTER_SEPARATOR_RE = re.compile(r"\n\s*-{2,}\s*$")


def strip_donation_footer(text):
    """Cut our appended footer off a stored message before it's reused as prompt context."""
    body = text or ""
    indexes = [i for i in (body.find(FOOTER_MARKER), body.find(ADDRESS_FOOTER_MARKER)) if i != -1]
    if not indexes:
        return body.strip()
    return _FOOTER_SEPARATOR_RE.sub("", body[: min(indexes)].rstrip()).strip()


def unsubscribe_footer(vendor):
    """What an email written in the club's own mailbox ends with: the vendor's opt-out link.

    "" when the club turned the link off (``Club.donation_unsubscribe_link``, on by default). It only
    changes the text an assistant is handed; this site sends nothing. The postal address and tax ID go in
    the first email, which is the writer's to do (``describe_donation_vendor`` hands them over).
    """
    from django.contrib.sites.models import Site

    if not vendor.club.donation_unsubscribe_link:
        return ""
    domain = Site.objects.get_current().domain
    return f"\n---\n{FOOTER_MARKER} https://{domain}{vendor.unsubscribe_url}\n"


def _record_outgoing(vendor, *, subject, body, user, sender, recipients, message_id="", channel=None):
    """Shared bookkeeping for a request somebody made: the follow-up clock, the status, the row."""
    now = timezone.now()
    email_row = DonationEmail.objects.create(
        vendor=vendor,
        direction=DonationEmail.DIRECTION_OUTGOING,
        channel=channel or DonationEmail.CHANNEL_EMAIL,
        sender=(sender or "")[:255],
        recipients=(recipients or "")[:1000],
        subject=(subject or "")[:500],
        body=body,
        message_id=(message_id or "")[:500],
        date=now,
        sent_by=user,
    )
    vendor.last_contact = now
    vendor.schedule_followup(from_time=now)
    if vendor.status == DonationVendor.STATUS_NEW:
        vendor.status = DonationVendor.STATUS_EMAIL_SENT
    vendor.save(update_fields=["last_contact", "followup_due", "status"])
    return email_row


#: Local parts that are a machine, not a person. A form's own "thanks for your submission" auto-reply
#: arrives from one of these, and adopting it as the vendor's address would point every later email at
#: a mailbox nobody reads.
_NO_REPLY_LOCAL_PARTS = (
    "noreply",
    "no-reply",
    "no_reply",
    "donotreply",
    "do-not-reply",
    "do_not_reply",
    "mailer-daemon",
    "mailerdaemon",
    "postmaster",
    "bounce",
    "bounces",
)


#: The subset of :data:`_NO_REPLY_LOCAL_PARTS` that means the message never reached anybody. A
#: "noreply@" auto-acknowledgement is a machine answering; these are the machine saying it failed.
_DELIVERY_FAILURE_LOCAL_PARTS = (
    "mailer-daemon",
    "mailerdaemon",
    "postmaster",
    "bounce",
    "bounces",
)


def _local_part_is(email, markers):
    """Whether *email*'s local part is one of *markers*, with the ``+tag``/``-tag`` forms relays add."""
    local = (email or "").split("@")[0].strip().lower()
    if not local:
        return False
    return any(
        local == marker or local.startswith(f"{marker}+") or local.startswith(f"{marker}-") for marker in markers
    )


def is_a_no_reply_address(email):
    """Whether *email*'s local part says a person will never read what is sent back to it."""
    return _local_part_is(email, _NO_REPLY_LOCAL_PARTS)


def is_a_delivery_failure(email):
    """Whether a message from *email* is a bounce rather than the vendor answering.

    The only bounce signal a filed message carries: a failure notice from a mail system's own address,
    so without this every dead address reads on the page as a vendor who wrote back.
    """
    return _local_part_is(email, _DELIVERY_FAILURE_LOCAL_PARTS)


def record_offsite_contact(vendor, *, note="", user=None, channel=None):
    """Record a request made somewhere this site cannot reach: the vendor's own form, a phone call, the
    counter of their shop.

    No mail left here: the person did the asking. It sets the follow-up clock and status, and writes the
    history line.
    """
    channel = channel or vendor.contact_method
    if channel not in dict(DonationEmail.CHANNEL_CHOICES):
        channel = DonationEmail.CHANNEL_WEBFORM
    if channel == DonationEmail.CHANNEL_EMAIL:
        # An email is recorded with its text, by record_own_email: filing it here would leave a row
        # that reads as a sent message with no message in it.
        msg = f"{vendor.name} is contacted by email. Record the email itself with record_donation_email."

        raise DonationSendError(msg)
    if not vendor.can_be_contacted:
        raise DonationSendError(vendor.cannot_contact_reason or "This vendor cannot be contacted.")
    how = dict(DonationEmail.CHANNEL_CHOICES)[channel]
    email_row = _record_outgoing(
        vendor,
        subject=f"Donation request via {how.lower()}",
        # No body to quote: the club typed its request into somebody else's form. The note is what
        # they chose to remember about it, and the form's address is where it went.
        body=(note or "").strip() or f"Recorded as sent via {how.lower()}. No copy of the request was kept.",
        user=user,
        sender=(user.email if user else ""),
        recipients=vendor.contact_url or vendor.email,
        channel=channel,
    )
    ClubHistory.objects.create(
        club=vendor.club,
        user=user,
        action=f"Recorded a donation request to {vendor.name} via {how.lower()}",
        applies_to="DONATIONS",
    )
    return email_row


# --- the admin's own mailbox -------------------------------------------------
#
# How the list is worked with an agent: an AI assistant connected to the user's own email (Gmail's
# connector, say) writes and sends the requests there and reads the answers, and the vendor table is the
# record of both. The assistant reads each message in that mailbox and files it here.

#: Characters kept of one message filed from a mailbox. Enough for any email; what runs long is the
#: quoted thread under it, which the caller is asked to leave off.
OWN_EMAIL_BODY_LIMIT = 20000


def came_through_this_site(address):
    """Whether *address* is one of this site's own: the inbound relay, or a club's alias.

    In somebody's own mailbox, mail from one of those is this site's forward or its own send -- club
    contact, auction mail -- and not a vendor writing back. Only asked when routing is on: with it off nothing comes through here, and the
    fallback domain is whatever the site is called, which can be somebody's own.
    """
    domain = email_routing_domain() if email_routing_enabled() else ""
    return bool(domain) and sender_address(address).rsplit("@", 1)[-1] == domain


def record_own_email(
    vendor,
    *,
    direction,
    subject,
    body,
    sender="",
    recipients="",
    date=None,
    message_id="",
    summary="",
    status=None,
    user=None,
    via="",
):
    """File one message from the admin's own mailbox against *vendor*: ``(email_row, created)``.

    Filed after the fact -- days late, a whole inbox at once, in any order -- so the message's own *date*
    decides what it does. Only the newest message on file moves ``last_contact`` and the follow-up clock,
    and only the newest reply moves the status; the follow-up clock runs from the newest message.

    A *message_id* this vendor already has is the same message, so going back over a mailbox files
    nothing twice. *summary* and *status* are the caller's reading of a reply, held to what
    :func:`summarize_incoming` may write: a bounce gets neither, and a status goes through
    :func:`apply_incoming_status` and its floors.

    Raises :class:`DonationSendError` for a message from :func:`came_through_this_site`.
    """
    if came_through_this_site(sender):
        msg = (
            "That one came through this site's own mail, as a forward or as an email it sent, so it isn't "
            "a vendor writing to the club. Nothing was recorded."
        )
        raise DonationSendError(msg)
    incoming = direction == DonationEmail.DIRECTION_INCOMING
    sender = sender_address(sender)
    now = timezone.now()
    # A mailbox whose clock runs ahead of ours has not received a message from the future.
    when = min(date or now, now)
    message_id = (message_id or "").strip()[:500]
    with transaction.atomic():
        # Read again under the lock: an assistant files a whole inbox in parallel calls, and "is this the
        # newest message?" has no answer while another call is filing one.
        vendor = DonationVendor.objects.select_for_update().select_related("club").get(pk=vendor.pk)
        if message_id:
            existing = vendor.emails.filter(message_id=message_id).first()
            if existing:
                return existing, False
        newest = not vendor.emails.filter(date__gt=when).exists()
        newest_reply = (
            incoming and not vendor.emails.filter(direction=DonationEmail.DIRECTION_INCOMING, date__gt=when).exists()
        )
        bounced = incoming and is_a_delivery_failure(sender)
        if incoming:
            # A webform vendor answering the address somebody typed into their form becomes an email
            # vendor, exactly as a reply from their own address would.
            adopt_replying_address(vendor, sender, user=user)
        email_row = DonationEmail.objects.create(
            vendor=vendor,
            direction=direction,
            channel=DonationEmail.CHANNEL_OWN_EMAIL,
            sender=(sender or "")[:255],
            recipients=(recipients or "")[:1000],
            subject=(subject or "")[:500],
            body=(strip_email_html(body) if incoming else (body or "").strip())[:OWN_EMAIL_BODY_LIMIT],
            summary=" ".join((summary or "").split())[:SUMMARY_LENGTH] if incoming and not bounced else "",
            message_id=message_id,
            date=when,
            bounced=bounced,
            sent_by=None if incoming else user,
        )
        changed = []
        if newest:
            vendor.last_contact = when
            changed.append("last_contact")
            # Nobody may write to a vendor who said stop, so nothing comes due for them either.
            if vendor.status != DonationVendor.STATUS_DO_NOT_CONTACT:
                if incoming:
                    vendor.followup_due = when
                else:
                    vendor.schedule_followup(from_time=when)
                changed.append("followup_due")
        if not incoming and vendor.status == DonationVendor.STATUS_NEW:
            vendor.status = DonationVendor.STATUS_EMAIL_SENT
            changed.append("status")
        if changed:
            vendor.save(update_fields=changed)
        if status and newest_reply and not bounced:
            apply_incoming_status(vendor, status, user=user)
        if not incoming:
            action = f"Recorded a donation email to {vendor.name}, sent from their own mailbox"
        elif bounced:
            action = f"Recorded that an email to {vendor.name} bounced"
        else:
            action = f"Recorded a donation reply from {vendor.name}, from their own mailbox"
        ClubHistory.objects.create(
            club=vendor.club, user=user, action=f"{action} {via}".strip(), applies_to="DONATIONS"
        )
    return email_row, True


# --- unsubscribing -----------------------------------------------------------


def unsubscribe_vendor(vendor):
    """Honour an unsubscribe for this vendor and this address site-wide. No club-facing undo."""
    # Guard: a blank unsubscribe row matches nothing and confuses readers.
    if vendor.email:
        DonationUnsubscribe.objects.get_or_create(
            email=vendor.email,
            defaults={"club": vendor.club},
        )
    affected = DonationVendor.objects.filter(email=vendor.email).exclude(pk=vendor.pk) if vendor.email else []
    vendor.unsubscribed = True
    vendor.status = DonationVendor.STATUS_DO_NOT_CONTACT
    vendor.followup_due = None
    vendor.save(update_fields=["unsubscribed", "status", "followup_due"])
    ClubHistory.objects.create(
        club=vendor.club,
        user=None,
        action=f"{vendor.name} ({vendor.email}) unsubscribed from donation requests",
        applies_to="DONATIONS",
    )
    for other in affected:
        other.unsubscribed = True
        other.status = DonationVendor.STATUS_DO_NOT_CONTACT
        other.followup_due = None
        other.save(update_fields=["unsubscribed", "status", "followup_due"])
        ClubHistory.objects.create(
            club=other.club,
            user=None,
            action=f"{other.name} ({other.email}) unsubscribed from donation requests on another club's email",
            applies_to="DONATIONS",
        )
    return vendor


# --- spreadsheet import ------------------------------------------------------

#: Largest CSV accepted, in bytes, and most rows read from it.
IMPORT_MAX_BYTES = 1_000_000
IMPORT_MAX_ROWS = 2000

#: The vendor columns a spreadsheet may carry, in the order the export-shaped example lists them. A
#: heading is matched without caring about case, spaces or dashes ("Contact name" is ``contact_name``).
IMPORT_COLUMNS = (
    "name",
    "contact_name",
    "email",
    "contact_method",
    "contact_url",
    "status",
    "followup_due",
    "context",
    "website",
    "last_donated_on",
    "show_on_site",
)

_IMPORT_ALIASES = {
    "vendor": "name",
    "vendor_name": "name",
    "business": "name",
    "contact": "contact_name",
    "e_mail": "email",
    "next_due_date": "followup_due",
    "follow_up": "followup_due",
    "followup": "followup_due",
    "notes": "context",
    "last_donation": "last_donated_on",
    "request_form": "contact_url",
}


def _import_choice(raw, choices):
    """A stored choice value from either the value or its label, or ``None``."""
    asked = (raw or "").strip().lower().replace("-", "_")
    for value, label in choices:
        if asked in (value, str(label).lower(), str(label).lower().replace(" ", "_")):
            return value
    return None


_TRUE_WORDS = {"yes", "y", "true", "t", "1", "on"}
_FALSE_WORDS = {"no", "n", "false", "f", "0", "off"}


def _import_boolean(raw):
    """``True`` or ``False`` for a spreadsheet's yes/no cell, any case; ``None`` for a blank one;
    ``"invalid"`` for anything else.
    """
    word = (raw or "").strip().lower()
    if not word:
        return None
    if word in _TRUE_WORDS:
        return True
    if word in _FALSE_WORDS:
        return False
    return "invalid"


def import_vendors_csv(club, raw, *, user=None):
    """Add the vendors in a spreadsheet to *club*: ``{"added", "skipped", "invalid", "problem"}``.

    A row whose name or email address is already on the club's list (or earlier in the file) is skipped,
    not updated. Every row goes through ``DonationVendorForm``, so a row is held to what the Add vendor
    dialog holds it to; a row it refuses is counted in ``invalid`` with the line number and reason.
    Nothing is sent.
    """
    import csv
    import io

    from .forms import DonationVendorForm

    result = {"added": 0, "skipped": 0, "invalid": [], "problem": ""}
    if len(raw) > IMPORT_MAX_BYTES:
        result["problem"] = "That file is too big. Split it into smaller ones."
        return result
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except (StopIteration, csv.Error):
        result["problem"] = "That file is empty."
        return result
    columns = []
    for heading in header:
        key = re.sub(r"[\s\-]+", "_", heading.strip().lower())
        key = _IMPORT_ALIASES.get(key, key)
        columns.append(key if key in IMPORT_COLUMNS else None)
    if "name" not in columns:
        result["problem"] = "The first row needs a column called name."
        return result

    existing = DonationVendor.objects.filter(club=club, is_deleted=False)
    names = {name.strip().lower() for name in existing.values_list("name", flat=True)}
    emails = {email.strip().lower() for email in existing.exclude(email="").values_list("email", flat=True)}
    try:
        rows = list(reader)
    except csv.Error:
        result["problem"] = "That doesn't read as a CSV file."
        return result
    for number, cells in enumerate(rows[:IMPORT_MAX_ROWS], start=2):
        row = {key: (cells[i].strip() if i < len(cells) else "") for i, key in enumerate(columns) if key}
        if not any(row.values()):
            continue
        name = row.get("name", "")
        try:
            email = clean_email_address(row.get("email", "")) if row.get("email") else ""
        except ValidationError:
            email = ""
        if not name:
            result["invalid"].append((number, "no name"))
            continue
        if name.lower() in names or (email and email.lower() in emails):
            result["skipped"] += 1
            continue
        method = _import_choice(row.get("contact_method"), DonationVendor.CONTACT_METHOD_CHOICES)
        status = _import_choice(row.get("status"), DonationVendor.STATUS_CHOICES)
        data = {
            **row,
            "contact_method": method or "",
            "status": status or DonationVendor.STATUS_NEW,
            "email": email or row.get("email", ""),
        }
        if not method and row.get("contact_url") and not row.get("email"):
            data["contact_method"] = DonationVendor.CONTACT_WEBFORM
        data.pop("followup_due", None)
        # The form's own yes/no menu reads only "true"/"false"; the cell is read here, any case.
        thanked = _import_boolean(row.get("show_on_site"))
        if thanked == "invalid":
            result["invalid"].append((number, "show_on_site should be yes or no"))
            continue
        data.pop("show_on_site", None)
        form = DonationVendorForm(data, club=club)
        if not form.is_valid():
            reason = "; ".join(f"{', '.join(errors)}" for errors in form.errors.values())
            result["invalid"].append((number, reason))
            continue
        vendor = form.save(commit=False)
        vendor.createdby = user
        # Thanked on the website only when the spreadsheet says so.
        vendor.show_on_site = thanked is True
        if vendor.status == DonationVendor.STATUS_RECEIVED and vendor.last_donated_on:
            # Already dated by the spreadsheet; save() would otherwise overwrite it with today.
            vendor._loaded_status = DonationVendor.STATUS_RECEIVED
        due = row.get("followup_due")
        if due:
            from django.utils.dateparse import parse_date

            day = parse_date(due)
            if day:
                vendor.followup_due = timezone.make_aware(
                    datetime.datetime.combine(day, datetime.time.min), timezone.get_current_timezone()
                )
        vendor.save()
        names.add(vendor.name.strip().lower())
        if vendor.email:
            emails.add(vendor.email.strip().lower())
        result["added"] += 1
    if len(rows) > IMPORT_MAX_ROWS:
        result["problem"] = f"Only the first {IMPORT_MAX_ROWS} rows were read."
    if result["added"]:
        ClubHistory.objects.create(
            club=club,
            user=user,
            action=f"Imported {result['added']} donation vendors from a spreadsheet",
            applies_to="DONATIONS",
        )
    return result


# --- vendor logos ------------------------------------------------------------

#: Largest logo file fetched, and the size it is stored at (its longer side, in pixels).
LOGO_MAX_BYTES = 3 * 1024 * 1024
LOGO_MAX_SIDE = 400


class LogoProblem(Exception):
    """A logo address that couldn't be used. The message is safe to show."""


def fetch_logo(url):
    """The picture at *url* as ``(bytes, extension)``, re-saved at ``LOGO_MAX_SIDE``.

    The fetch is ``site_import.fetch``, which refuses private and local addresses at every redirect and
    bounds size and time. What comes back must be an image: the type the server claims is checked, and
    then the bytes are opened as one and re-saved, so only pixels are ever stored or served.
    """
    from . import club_sites, site_import

    try:
        body, content_type, _final = site_import.fetch(url.strip(), max_bytes=LOGO_MAX_BYTES)
    except site_import.ImportProblem as error:
        raise LogoProblem(str(error)) from error
    if not content_type.lower().startswith("image/"):
        msg = "That address isn't a picture."
        raise LogoProblem(msg)
    shrunk = club_sites.shrink_picture(body, max_side=LOGO_MAX_SIDE)
    if shrunk is None:
        msg = "That address isn't a picture this site can read. Use a PNG or JPEG."
        raise LogoProblem(msg)
    return shrunk


def save_logo(vendor, fetched):
    """Store the result of :func:`fetch_logo` as the vendor's logo, or clear it when *fetched* is ``None``."""
    from django.core.files.base import ContentFile

    if fetched is None:
        if vendor.logo:
            vendor.logo.delete(save=False)
        vendor.logo = None
        vendor.save(update_fields=["logo"])
        return
    data, extension = fetched
    if vendor.logo:
        # The old file goes first; a new name would leave it behind, and the same name would collect a suffix.
        vendor.logo.delete(save=False)
    vendor.logo.save(f"vendor-{vendor.pk}{extension}", ContentFile(data), save=False)
    vendor.save(update_fields=["logo"])
