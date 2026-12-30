"""Celery tasks for the auctions app. Many wrap the management command of the same name."""

import datetime
import json
import logging
from html import escape

import httpx
import requests
from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.contrib.sites.models import Site
from django.core.management import call_command
from django.db import connections
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.safestring import mark_safe
from django_celery_beat.models import ClockedSchedule, PeriodicTask
from post_office import mail

from auctions import geocoding
from auctions.templatetags.email_tags import club_icon_url as email_club_icon_url
from auctions.templatetags.email_tags import first_name, link_button

# Constants for update_auction_stats scheduling
STATS_UPDATE_LOCK_MINUTES = 5  # Minutes to lock auction before recalculation to prevent concurrent updates
STATS_UPDATE_MAX_DELAY_SECONDS = 3600  # Maximum delay (1 hour) before checking for new auctions
STATS_UPDATE_FALLBACK_DELAY_SECONDS = 3600  # Fallback delay when no auctions need updates
AUCTION_STATS_TASK_NAME = "auction_stats_update"  # Name for the one-off scheduled task

# How long after an invoice is paid a winner is emailed a gift card lot's code.
GIFT_CARD_DELAY_SECONDS = 3600

# One club-calendar sync at a time; see sync_club_calendars.
CALENDAR_SYNC_LOCK_KEY = "sync_club_calendars_running"
CALENDAR_SYNC_LOCK_SECONDS = 60 * 60

# One endauctions at a time. Past the hard time limit so a killed worker can't wedge the lock.
ENDAUCTIONS_LOCK_KEY = "endauctions_running"
ENDAUCTIONS_LOCK_SECONDS = 15 * 60

# One AR solve at a time: the beat is a minute, and a big auction's solve can take longer.
AR_POSITIONS_LOCK_KEY = "update_ar_positions_running"
AR_POSITIONS_LOCK_SECONDS = 15 * 60

# One-shot backfill of PageView.auction. SCAN bounds primary keys looked at, so a run over rows with
# no lot views can't turn into a full scan. The beat name must match fishauctions/celery.py: the task
# switches its own PeriodicTask row off.
PAGE_VIEW_BACKFILL_JOB = "page_view_auction"
PAGE_VIEW_BACKFILL_BEAT = "backfill_page_view_auctions"
PAGE_VIEW_BACKFILL_CHUNK = 5000
PAGE_VIEW_BACKFILL_SCAN = 50000
PAGE_VIEW_BACKFILL_LOCK_KEY = "backfill_page_view_auctions_running"
PAGE_VIEW_BACKFILL_LOCK_SECONDS = 20 * 60

# One-shot removal of page views written by bots before the beacon refused them
# (crawlers.is_automated_browser). Same windowed walk as the backfill above.
BOT_PAGE_VIEW_JOB = "bot_page_views"
BOT_PAGE_VIEW_BEAT = "delete_bot_page_views"
BOT_PAGE_VIEW_SCAN = 50000
BOT_PAGE_VIEW_LOCK_KEY = "delete_bot_page_views_running"
BOT_PAGE_VIEW_LOCK_SECONDS = 20 * 60

logger = logging.getLogger(__name__)


def _per_item(task, label, items, do_one, exceptions=(requests.RequestException,)):
    """Run ``do_one`` over ``items``, continuing past failures, then retry the task once.

    Re-raising on the first failure left everyone after it with a wallet pass still saying "valid". The
    retry re-runs successful items too; they are idempotent PATCHes, which is the accepted trade.
    """
    failures = []
    for item in items:
        try:
            do_one(item)
        except exceptions as e:
            logger.exception("%s failed for %s", label, item)
            failures.append(f"{item}: {e}")
    if failures:
        raise task.retry(exc=RuntimeError(f"{label}: " + "; ".join(failures[:10])))


def _membership_email_reply_to(club):
    fallback_reply_to = settings.DEFAULT_FROM_EMAIL
    if settings.ADMINS:
        fallback_reply_to = settings.ADMINS[0][1]
    return club.contact_email or fallback_reply_to


def _club_member_membership_link(member, current_site=None):
    current_site = current_site or Site.objects.get_current()
    return f"https://{current_site.domain}{member.member_page_url}"


def _greeting_name(member):
    return first_name(member.name) or "there"


# Inline style for wallet buttons in email: clients strip <style> and know no Bootstrap.
_WALLET_BUTTON_STYLE = (
    "display:inline-block;padding:10px 16px;margin:0 8px 8px 0;background:#303030;color:#ffffff;"
    "text-decoration:none;border-radius:6px;font-family:sans-serif;font-size:14px;"
)


def wallet_links(member, current_site=None):
    """Return (google_url, apple_url) for this member's wallet card. "" when unconfigured or barcodes are
    off. UUID-keyed capability URLs, so they work from email without signing in.
    """
    if not member.club.show_member_barcode:
        return "", ""
    from django.urls import reverse

    from auctions import apple_wallet
    from auctions.templatetags.membership_tags import google_wallet_save_url

    current_site = current_site or Site.objects.get_current()
    google_url = google_wallet_save_url(member) or ""
    apple_url = ""
    if apple_wallet.is_configured():
        path = reverse("club_member_apple_wallet_by_uuid", kwargs={"slug": member.club.url_key, "uuid": member.uuid})
        apple_url = f"https://{current_site.domain}{path}"
    return google_url, apple_url


def _wallet_buttons_html(google_url, apple_url):
    """The "Add to Google/Apple Wallet" buttons that sit under the barcode in membership emails."""
    buttons = []
    if google_url:
        buttons.append(f"<a href='{escape(google_url)}' style='{_WALLET_BUTTON_STYLE}'>Add to Google Wallet</a>")
    if apple_url:
        buttons.append(f"<a href='{escape(apple_url)}' style='{_WALLET_BUTTON_STYLE}'>Add to Apple Wallet</a>")
    if not buttons:
        return ""
    return f"<div>{''.join(buttons)}</div>"


def next_event_fragment(club, current_site, *, include_event=True, as_links=True):
    """Return (text, html) for the "our next event" line, or ('', '').

    Shared by the emails and the settings preview (``as_links=False``). The calendar subscribe link
    rides on it, so a club that turned the next event off gets no calendar pitch either.
    """
    from auctions import club_events

    if not include_event:
        return "", ""
    event = club_events.next_member_facing_event(club)
    if not event:
        return "", ""

    auction = event.auction
    when = event.date_start
    show_time = True
    if auction and auction.is_online:
        # An online auction runs for days, so a start time next to the date is just noise.
        show_time = False
    elif auction:
        # In-person: the pickup time is when members gather; date_start is when bidding opens.
        when = _in_person_auction_time(auction) or event.date_start
    date_str = f"{when:%B %-d, %Y}"
    if show_time:
        date_str = f"{date_str} at {when:%-I:%M %p}"

    details_url = f"https://{current_site.domain}{event.get_absolute_url()}"
    details_label = "Read the auction's rules" if auction else "See the details"
    directions_url = _event_directions_url(event)

    text_parts = [f"Our next event is {event.title}", f"on {date_str}"]
    text = " ".join(text_parts).rstrip() + "."
    if directions_url:
        text += f" Get directions: {directions_url}"
    text += f" {details_label}: {details_url}"

    html = " ".join(escape(part) for part in text_parts).rstrip() + "."
    if directions_url:
        html += (
            f" <a href='{escape(directions_url)}'>Get directions</a>."
            if as_links
            else " <span class='text-info'>Get directions</span>."
        )
    html += (
        f" <a href='{escape(details_url)}'>{escape(details_label)}</a>."
        if as_links
        else f" <span class='text-info'>{escape(details_label)}</span>."
    )

    # The club's Google calendar when shared, else our feed; same rule as the club page.
    subscribe_url = club.calendar_subscribe_url(current_site.domain)
    text += f" Add our calendar: {subscribe_url}"
    html += (
        f" <a href='{escape(subscribe_url)}'>Add our calendar</a>."
        if as_links
        else " <span class='text-info'>Add our calendar</span>."
    )
    return text, html


def _real_physical_locations(auction):
    """The auction's physical locations, minus the placeholder an in-person switch auto-creates."""
    return [
        location
        for location in auction.physical_location_qs
        if (location.address or "").strip() or location.has_coordinates
    ]


def _in_person_auction_time(auction):
    """When an in-person auction gathers, or None. Only with a single location."""
    locations = [location for location in _real_physical_locations(auction) if location.pickup_time]
    if len(locations) == 1:
        return locations[0].pickup_time
    return None


def _event_directions_url(event):
    """A map link for the event, falling back to the auction's location only when it has exactly one."""
    if event.location:
        return event.map_url
    auction = event.related_auction
    if not auction:
        return ""
    locations = _real_physical_locations(auction)
    if len(locations) == 1:
        return locations[0].directions_link
    return ""


def membership_email_footer(club, member=None, current_site=None):
    """Who sent a membership email and how to stop them, as the footer's context.

    CASL wants a commercial message to name its sender, give that sender's postal address and a way to
    reach them, and carry an unsubscribe link; a renewal reminder asks for dues, so it counts. The club
    wrote it and chose who gets it, so the club is the sender. The site built it, so it is named too.
    """
    from django.urls import reverse

    from auctions.email_footer import mailing_address

    current_site = current_site or Site.objects.get_current()
    # No member: the settings page's preview, whose links go nowhere.
    unsubscribe_url = "#"
    if member:
        path = reverse("club_member_contact_pref", kwargs={"slug": club.url_key, "uuid": member.uuid, "level": "none"})
        unsubscribe_url = f"https://{current_site.domain}{path}"
    return {
        "club_name": club.name,
        "club_address": _address_without_club_name(club),
        # Replies still go to the club's address (Reply-To); it is only printed where the club shows it publicly.
        "contact_email": _membership_email_reply_to(club) if club.show_contact_email_publicly else "",
        "site_name": settings.NAVBAR_BRAND,
        "site_address": mailing_address(),
        "unsubscribe_url": unsubscribe_url,
    }


def _address_without_club_name(club):
    """The club's address on one line, minus a first line that is just the club's name: the footer
    already says "Sent by <club>". Only an exact line: "Tropical Fish Club, PO Box 5" is the address."""
    lines = [line.strip() for line in club.mailing_address.splitlines() if line.strip()]
    if len(lines) > 1 and lines[0].casefold() == club.name.strip().casefold():
        lines = lines[1:]
    return ", ".join(lines)


def _membership_footer_text(footer):
    lines = ["--", f"Sent by {footer['club_name']} via {footer['site_name']}", footer["club_address"]]
    lines.append(footer["contact_email"] or "Reply to this email to reach the club.")
    if footer["site_address"]:
        lines.append(f"{footer['site_name']}: {footer['site_address']}")
    lines.append(f"Unsubscribe from {footer['club_name']} emails: {footer['unsubscribe_url']}")
    return lines


def _render_membership_email_html(
    member,
    intro_text,
    message_text,
    membership_link,
    club_icon_url,
    barcode_url,
    next_event_html,
    opening_text="",
    closing_text="",
    wallet_buttons_html="",
    footer=None,
    message_first=False,
):
    html_parts = [f"Hey {escape(_greeting_name(member))},<br><br>"]
    if message_first:
        html_parts.append(f"{escape(message_text)}<br><br>")
    if opening_text:
        html_parts.append(escape(opening_text).replace("\n", "<br>"))
        html_parts.append("<br><br>")
    if intro_text:
        html_parts.append(escape(intro_text).replace("\n", "<br>"))
        html_parts.append("<br><br>")
    if not message_first:
        html_parts.append(f"{escape(message_text)}<br><br>")
    html_parts.append(link_button(membership_link, "View your membership"))
    if barcode_url:
        html_parts.append(
            f"<div><img src='{escape(barcode_url)}' alt='Membership barcode' "
            "style='max-width:320px;width:100%;height:auto;'></div>"
        )
        if wallet_buttons_html:
            html_parts.append(wallet_buttons_html)
        html_parts.append("<br>")
    if next_event_html:
        html_parts.append(f"{next_event_html}<br><br>")
    if closing_text:
        html_parts.append(escape(closing_text).replace("\n", "<br>"))
        html_parts.append("<br><br>")
    return render_to_string(
        "email/membership.html",
        # The parts are escaped above.
        {
            "body": mark_safe("".join(html_parts)),  # noqa: S308
            "club": member.club,
            "icon_url": club_icon_url,
            "footer": footer or membership_email_footer(member.club, member),
        },
    )


def send_club_member_email(member, subject, message_text, email_type="welcome", force_email=False):
    """Send one of the club's membership emails. ``force_email`` skips push, for an admin-confirmed resend.

    Nothing goes out until the club has a mailing address (``Club.can_send_email``): the footer has to
    carry it. The club's email settings page says so; the send is not queued for later, since a club
    that adds its address next month shouldn't then welcome everyone who joined in between.
    """
    if not member.email or member.contact_status == "do_not_contact":
        return False
    if not member.club.can_send_email:
        from auctions.models import ClubHistory

        # In the club's history, since nightly sends have nobody to tell and the email is not retried.
        ClubHistory.objects.create(
            club=member.club,
            action=f"Didn't email {member} ({email_type.replace('_', ' ')}): the club has no mailing address",
            applies_to="MEMBERSHIP",
            member=member,
        )
        return False
    current_site = Site.objects.get_current()
    membership_link = _club_member_membership_link(member, current_site=current_site)
    intro_text = ""
    barcode_url = member.barcode_image_link_png if member.club.show_member_barcode else ""
    google_wallet_url, apple_wallet_url = wallet_links(member, current_site=current_site)

    opening_text = ""
    closing_text = ""
    include_event = member.club.include_next_auction_in_emails

    if email_type == "welcome":
        opening_text = member.club.welcome_opening
        closing_text = member.club.welcome_closing
        include_event = member.club.welcome_include_auction
    elif email_type == "renewal":
        opening_text = member.club.renewal_opening
        closing_text = member.club.renewal_closing
        include_event = member.club.renewal_include_auction
    elif email_type == "expiring_soon":
        opening_text = member.club.expiring_soon_opening
        closing_text = member.club.expiring_soon_closing
        include_event = member.club.expiring_soon_include_auction

    next_text, next_html = "", ""
    if include_event:
        next_text, next_html = next_event_fragment(member.club, current_site, include_event=include_event)

    # "Your membership expires in 30 days" comes first, so the club's opening ("You can pay at this
    # link:") sits right above the button.
    message_first = email_type == "expiring_soon"
    text_parts = [f"Hey {_greeting_name(member)},", ""]
    if message_first:
        text_parts.extend([message_text, ""])
    if opening_text:
        text_parts.extend([opening_text, ""])
    text_parts.extend([intro_text, ""])
    if not message_first:
        text_parts.extend([message_text, ""])
    text_parts.append(f"View your membership here: {membership_link}")
    if barcode_url:
        text_parts.extend(["", f"Membership barcode: {barcode_url}"])
        if google_wallet_url:
            text_parts.append(f"Add to Google Wallet: {google_wallet_url}")
        if apple_wallet_url:
            text_parts.append(f"Add to Apple Wallet: {apple_wallet_url}")
    if next_text:
        text_parts.extend(["", next_text])
    if closing_text:
        text_parts.extend(["", closing_text])
    footer = membership_email_footer(member.club, member, current_site)
    text_parts.extend(["", *_membership_footer_text(footer)])
    club_icon_url = email_club_icon_url(member.club, current_site.domain)
    html_message = _render_membership_email_html(
        member,
        intro_text=intro_text,
        message_text=message_text,
        membership_link=membership_link,
        club_icon_url=club_icon_url,
        barcode_url=barcode_url,
        next_event_html=next_html,
        opening_text=opening_text,
        closing_text=closing_text,
        wallet_buttons_html=_wallet_buttons_html(google_wallet_url, apple_wallet_url),
        footer=footer,
        message_first=message_first,
    )

    def _send_membership_email():
        mail.send(
            member.email,
            sender=member.club.contact_sender_email_with_name,
            subject=subject,
            message="\n".join(text_parts),
            html_message=html_message,
            headers={"Reply-to": _membership_email_reply_to(member.club)},
        )

    if force_email:
        _send_membership_email()
        return True

    # notify_user pushes only to opted-in users with a live device; everyone else is emailed.
    from auctions.notifications import notify_user

    notify_user(
        member.user,
        category="membership",
        title=subject,
        body=message_text or member.club.name,
        url=membership_link,
        send_email=_send_membership_email,
    )
    return True


def send_membership_card_email(member):
    """Email a member a link to their membership card. True when queued."""
    expiration_text = ""
    expiration = member.effective_expiration_date
    if expiration and member.club.charges_dues:
        if member.is_paid_member:
            expiration_text = f"  Your membership is paid through {expiration.strftime('%B %-d, %Y')}."
        else:
            expiration_text = f"  Your membership expired on {expiration.strftime('%B %-d, %Y')}."
    message_text = (
        f"Here's the link to your {member.club.name} membership card."
        f"{expiration_text}  Scan it at club events, or add it to your phone's wallet."
    )
    return send_club_member_email(
        member,
        subject=f"Your {member.club.name} membership card",
        message_text=message_text,
        email_type="membership_card",
        force_email=True,
    )


def maybe_send_membership_renewal_confirmation(member):
    if not member.club.send_membership_renewal_confirmation:
        return False
    expiration_text = ""
    if member.membership_expiration_date:
        date_str = member.membership_expiration_date.strftime("%B %-d, %Y")
        expiration_text = f"  Your membership is paid through {date_str}."
    message_text = f"Your {member.club.name} membership has been renewed.{expiration_text}"
    if member.paypal_subscription_id:
        # PayPal subscription: renewal is automatic; link to PayPal's automatic payments page.
        message_text += (
            " This renews automatically through your PayPal subscription. To manage or cancel it, "
            "visit your PayPal automatic payments page: https://www.paypal.com/myaccount/autopay/"
        )
    sent = send_club_member_email(
        member,
        subject=f"Your {member.club.name} membership has been renewed",
        message_text=message_text,
        email_type="renewal",
    )
    if sent:
        # Logged here, not at the four call sites, because only this knows the member was told.
        from auctions.models import ClubHistory

        ClubHistory.objects.create(
            club=member.club,
            action=f"Sent renewal confirmation to {member} ({member.email})",
            applies_to="MEMBERSHIP",
            member=member,
        )
    return sent


@shared_task(bind=True, ignore_result=True)
def endauctions(self):
    """Set winners and prices on ended lots, send lot-ending websocket messages, deactivate lots.

    Locked: at a big auction's close a run can outlast the 60-second beat, and two runs would both
    invoice the same lots. A skipped tick is picked up next minute from the lots' own state.
    """
    from django.core.cache import cache

    if not cache.add(ENDAUCTIONS_LOCK_KEY, "1", timeout=ENDAUCTIONS_LOCK_SECONDS):
        logger.info("endauctions is already running; skipping this tick.")
        return
    try:
        call_command("endauctions")
    finally:
        cache.delete(ENDAUCTIONS_LOCK_KEY)


@shared_task(bind=True, ignore_result=True)
def purge_square_offsite_payments(self):
    """Forget off-site Square payments past retention: they hold buyers' names and emails."""
    from auctions.square_offsite import purge

    purge()


@shared_task(bind=True, ignore_result=True, soft_time_limit=900, time_limit=960)
def import_club_site(self, site_pk, base, user_pk):
    """Bring a club's old website over (auctions/site_import.py), then copy its files in batches. A site
    read page by page stops reading at ``site_import.HTML_IMPORT_SECONDS``, well inside the soft limit."""
    from django.contrib.auth.models import User

    from auctions import site_import
    from auctions.models import ClubSite

    site = ClubSite.objects.filter(pk=site_pk).select_related("club").first()
    if site is None:
        return
    report = site_import.run(site, base, User.objects.filter(pk=user_pk).first())
    if report.get("files"):
        site_import.start_copying(site)


@shared_task(bind=True, ignore_result=True)
def copy_club_site_media(self, site_pk, token):
    """Copy one batch of an imported club site's pictures and PDFs, and queue the next."""
    from django.db import transaction

    from auctions import site_import
    from auctions.models import ClubSite

    site = ClubSite.objects.filter(pk=site_pk).first()
    if site is None:
        return
    if site_import.copy_batch(site, token):
        transaction.on_commit(lambda: copy_club_site_media.delay(site_pk, token))


@shared_task(bind=True, ignore_result=True, max_retries=4)
def send_gift_card_codes(self, invoice_pk):
    """Email the winner the code of each gift card lot on a paid invoice, once (``Lot.gift_card_code_sent_on``)."""
    from auctions.models import Invoice, Lot

    invoice = Invoice.objects.select_related("auctiontos_user__user").filter(pk=invoice_pk).first()
    tos = invoice.auctiontos_user if invoice else None
    if not invoice or invoice.status != "PAID" or not tos:
        return
    winner = Q(auctiontos_winner_id=tos.pk)
    if tos.user_id:
        winner |= Q(winner_id=tos.user_id)
    lots = Lot.objects.filter(
        winner, auction_id=invoice.auction_id, is_deleted=False, gift_card_code_sent_on__isnull=True
    )
    recipient = (tos.user.email if tos.user_id and tos.user.email else tos.email) or ""
    domain = Site.objects.get_current().domain
    for lot in lots.exclude(gift_card_code=""):
        if not recipient:
            continue
        # Claim the lot first, so two runs can't both send it.
        claimed = Lot.objects.filter(pk=lot.pk, gift_card_code_sent_on__isnull=True).update(
            gift_card_code_sent_on=timezone.now(), gift_card_code_sent_to=recipient
        )
        if not claimed:
            continue
        try:
            email = mail.send(
                recipient,
                template="gift_card_code",
                context={
                    "lot_name": lot.lot_name,
                    "code": lot.gift_card_code,
                    "lot_url": f"https://{domain}{lot.lot_link}",
                    "first_name": tos.user.first_name if tos.user_id else "",
                },
            )
        except Exception as exc:
            # Release the claim so the retry finds the lot again; lots already sent stay claimed.
            Lot.objects.filter(pk=lot.pk).update(gift_card_code_sent_on=None, gift_card_code_sent_to="")
            logger.warning("Gift card email for lot %s failed: %s", lot.pk, type(exc).__name__)
            raise self.retry(exc=exc, countdown=60 * 2**self.request.retries) from None
        email_pk = getattr(email, "pk", None)
        if email_pk:
            redact_gift_card_email.apply_async(args=[email_pk], countdown=600)


@shared_task(bind=True, ignore_result=True, max_retries=12)
def redact_gift_card_email(self, email_pk):
    """Once a gift card email has gone, take the code out of post_office's stored copy of it.

    post_office keeps the context (and for a rendered message, the body) for ``MAIL_RETENTION_DAYS``;
    the code must not sit in that table for a month. Waits, a while at a time, until the mail is sent.
    """
    from post_office.models import STATUS, Email

    email = Email.objects.filter(pk=email_pk).first()
    if email is None:
        return
    if email.status != STATUS.sent:
        if email.status == STATUS.failed:
            return
        raise self.retry(countdown=600)
    Email.objects.filter(pk=email_pk).update(context={}, message="", html_message="")


@shared_task(bind=True, ignore_result=True, max_retries=3, default_retry_delay=600)
def add_site_signup_to_list(self, submission_pk):
    """A confirmed website mailing-list sign-up joins the club's Mailchimp or Brevo list (auctions/site_forms.py)."""
    from auctions import site_forms
    from auctions.models import SiteFormSubmission

    submission = SiteFormSubmission.objects.select_related("form__site__club").filter(pk=submission_pk).first()
    if submission is None:
        return
    try:
        site_forms.add_to_list(submission)
    except Exception as exc:
        logger.warning("Adding website sign-up %s to the club's list failed: %s", submission_pk, type(exc).__name__)
        raise self.retry(exc=exc) from None


@shared_task(bind=True, ignore_result=True)
def check_club_domain(self, domain_pk):
    """The first Cloudflare and DNS check of a domain just added, off the request: it can take 20 s."""
    from auctions import club_domains
    from auctions.models import ClubSiteDomain

    domain = ClubSiteDomain.objects.filter(pk=domain_pk).select_related("site__club").first()
    if domain is not None:
        club_domains.check(domain)


@shared_task(bind=True, ignore_result=True, soft_time_limit=1500, time_limit=1800)
def watch_club_domains(self):
    """Check club websites' own domains still point here, and nudge the ones that never did (auctions/club_domains.py)."""
    from auctions import club_domains

    club_domains.watch()


@shared_task(bind=True, ignore_result=True)
def purge_site_form_answers(self):
    """Forget what visitors sent through club website forms, past retention (auctions/site_forms.py), and
    website pages deleted longer ago than they can be restored (``club_sites.DELETED_PAGE_DAYS``)."""
    from auctions import club_sites, site_forms

    # Each on its own, so one failing doesn't keep the other from running.
    _safely("purge_site_form_answers", site_forms.purge_old)
    _safely("purge_deleted_site_pages", club_sites.purge_deleted_pages)


@shared_task(bind=True, ignore_result=True)
def purge_blockers(self):
    """Forget blocker rows past retention (auctions/blockers.py): some hold what a person wrote to support."""
    from auctions import blockers

    blockers.purge_old()


@shared_task(bind=True, ignore_result=True)
def sendnotifications(self):
    """Send notifications about watched items."""
    call_command("sendnotifications")


@shared_task(bind=True, ignore_result=True)
def auctiontos_notifications(self):
    """Welcome and print reminder emails."""
    call_command("auctiontos_notifications")


@shared_task(bind=True, ignore_result=True)
def refresh_club_health(self):
    """Recompute every club's lifecycle rollup and outreach queue. Nightly; see auctions/club_health.py."""
    from auctions import club_health

    written = club_health.refresh_all()
    # Keyed on the month: written on the first run, refreshed nightly, never waits for the 1st.
    month = club_health.snapshot_ladder()
    logger.info("refreshed club health for %s clubs, ladder snapshot for %s", written, month)


def _switch_off_beat_entry(name):
    """Disable a beat entry. ``save()``, not ``update()``: only ``post_save`` tells a running beat to reload."""
    row = PeriodicTask.objects.filter(name=name).first()
    if row and row.enabled:
        row.enabled = False
        row.save()
        logger.info("periodic task %s has nothing left to do; disabled it", name)


@shared_task(bind=True, ignore_result=True)
def backfill_page_view_auctions(self):
    """Fill in ``PageView.auction`` on lot views written before the beacon sent it.

    Until done, ``Auction.page_views`` needs ``auction_id OR lot.auction_id``, an OR across a join no
    index serves. Each run scans one primary-key window (``PAGE_VIEW_BACKFILL_SCAN``), writes up to
    ``PAGE_VIEW_BACKFILL_CHUNK`` rows, and keeps its cursor in ``ChunkedJobState``. The ceiling is the
    last pk at the first run; past it the job is marked finished and its beat entry switched off. Rows
    whose lot has no auction are skipped in Python so the cursor moves past them.
    """
    from collections import defaultdict

    from django.core.cache import cache
    from django.db.models import Max
    from django.utils import timezone

    from auctions.models import ChunkedJobState, PageView

    state, _ = ChunkedJobState.objects.get_or_create(name=PAGE_VIEW_BACKFILL_JOB)
    if state.finished:
        _switch_off_beat_entry(PAGE_VIEW_BACKFILL_BEAT)
        return

    if not cache.add(PAGE_VIEW_BACKFILL_LOCK_KEY, "1", timeout=PAGE_VIEW_BACKFILL_LOCK_SECONDS):
        logger.info("backfill_page_view_auctions is already running; skipping this tick.")
        return
    try:
        if not state.ceiling:
            state.ceiling = PageView.objects.aggregate(Max("pk"))["pk__max"] or 0
        window_end = min(state.cursor + PAGE_VIEW_BACKFILL_SCAN, state.ceiling + 1)
        rows = list(
            PageView.objects.filter(
                pk__gte=state.cursor,
                pk__lt=window_end,
                lot_number__isnull=False,
                auction__isnull=True,
            )
            .order_by("pk")
            .values_list("pk", "lot_number__auction")[:PAGE_VIEW_BACKFILL_CHUNK]
        )
        by_auction = defaultdict(list)
        for pk, auction_id in rows:
            if auction_id:
                by_auction[auction_id].append(pk)
        written = 0
        for auction_id, pks in by_auction.items():
            written += PageView.objects.filter(pk__in=pks).update(auction_id=auction_id)

        # A short read finishes the window; a full one resumes after the last row.
        state.cursor = rows[-1][0] + 1 if len(rows) == PAGE_VIEW_BACKFILL_CHUNK else window_end
        if state.cursor > state.ceiling:
            state.finished = timezone.now()
        state.save()
    finally:
        cache.delete(PAGE_VIEW_BACKFILL_LOCK_KEY)

    logger.info(
        "backfilled %s page views with their auction; cursor %s of %s%s",
        written,
        state.cursor,
        state.ceiling,
        " (finished)" if state.finished else "",
    )
    if state.finished:
        _switch_off_beat_entry(PAGE_VIEW_BACKFILL_BEAT)


@shared_task(bind=True, ignore_result=True)
def delete_bot_page_views(self):
    """Delete the anonymous page views that bots wrote before the beacon turned them away.

    Junk, not history: migration 0232 did the same for Baiduspider. A row is judged as of the day it
    was written, so a browser that was current then is kept. Signed-in views are never touched, nor a
    session that later signed in. Each
    run walks one primary-key window up to the ceiling captured on the first run, then switches its
    own beat entry off. Auctions that lose views get their cached stats recalculated.
    """
    from django.core.cache import cache
    from django.db.models import Max
    from django.utils import timezone

    from auctions.crawlers import SQL_PREFILTER, is_bot_page_view
    from auctions.models import Auction, ChunkedJobState, PageView, SignInStitch

    state, _ = ChunkedJobState.objects.get_or_create(name=BOT_PAGE_VIEW_JOB)
    if state.finished:
        _switch_off_beat_entry(BOT_PAGE_VIEW_BEAT)
        return

    if not cache.add(BOT_PAGE_VIEW_LOCK_KEY, "1", timeout=BOT_PAGE_VIEW_LOCK_SECONDS):
        logger.info("delete_bot_page_views is already running; skipping this tick.")
        return
    try:
        if not state.ceiling:
            state.ceiling = PageView.objects.aggregate(Max("pk"))["pk__max"] or 0
        window_end = min(state.cursor + BOT_PAGE_VIEW_SCAN, state.ceiling + 1)
        candidates = PageView.objects.filter(
            pk__gte=state.cursor,
            pk__lt=window_end,
            user__isnull=True,
            user_agent__iregex=SQL_PREFILTER,
        ).values_list("pk", "user_agent", "date_start", "session_id", "auction_id", "lot_number__auction_id")
        candidates = [row for row in candidates if is_bot_page_view(row[1], row[2])]
        # A session that later signed in was a person, and its views are their first touch.
        sessions = {row[3] for row in candidates if row[3]}
        signed_in = set(SignInStitch.objects.filter(session_id__in=sessions).values_list("session_id", flat=True))
        pks, auction_ids = [], set()
        for pk, _user_agent, _date_start, session_id, auction_id, lot_auction_id in candidates:
            if session_id not in signed_in:
                pks.append(pk)
                auction_ids.update({auction_id, lot_auction_id} - {None})
        deleted = PageView.objects.filter(pk__in=pks).delete()[0] if pks else 0
        if auction_ids:
            # Only auctions still being kept up to date: older stats are frozen on purpose, and the
            # stats task does one auction a run, so a backlog would starve the live ones.
            Auction.objects.filter(pk__in=auction_ids, next_update_due__gt=timezone.now()).update(
                next_update_due=timezone.now()
            )

        state.cursor = window_end
        if state.cursor > state.ceiling:
            state.finished = timezone.now()
        state.save()
    finally:
        cache.delete(BOT_PAGE_VIEW_LOCK_KEY)

    logger.info(
        "deleted %s bot page views; cursor %s of %s%s",
        deleted,
        state.cursor,
        state.ceiling,
        " (finished)" if state.finished else "",
    )
    if state.finished:
        _switch_off_beat_entry(BOT_PAGE_VIEW_BEAT)


@shared_task(bind=True, ignore_result=True)
def flush_expired_tokens(self):
    """Delete expired JWT blacklist and outstanding-token rows; rotation writes one per refresh."""
    call_command("flushexpiredtokens")


@shared_task(bind=True, ignore_result=True)
def delete_pending_accounts(self):
    """Delete accounts whose deletion grace period has expired. The promise depends on this running."""
    call_command("delete_pending_accounts")


@shared_task(bind=True, ignore_result=True, retry_backoff=True, retry_backoff_max=600, max_retries=5)
def delete_marketing_contact(self, club_pk, email):
    """Remove one address from a club's Mailchimp audience and Brevo list, on account deletion.

    Takes the address because the member row is already emptied. Retried by hand: neither provider's
    API error descends from ``RequestException``. Both are always attempted; a repeat delete is a 404.
    """
    from auctions import brevo
    from auctions import mailchimp as mc
    from auctions.models import Club

    club = Club.objects.filter(pk=club_pk).first()
    if not club or not email:
        return
    failures = []
    for provider, delete_contact in (
        ("Mailchimp", mc.delete_contact_by_email),
        ("Brevo", brevo.delete_contact_by_email),
    ):
        try:
            delete_contact(club, email)
        except Exception as e:
            logger.exception("Could not delete a deleted user's contact from %s for club %s", provider, club_pk)
            failures.append(f"{provider}: {e}")
    if failures:
        raise self.retry(exc=RuntimeError("; ".join(failures)))


@shared_task(bind=True, ignore_result=True)
def clearsessions(self):
    """Delete expired sessions; ``django_session`` has no other reaper."""
    call_command("clearsessions")


@shared_task(bind=True, ignore_result=True)
def cleanup_mail(self):
    """Delete sent mail older than MAIL_RETENTION_DAYS, attachments included. Otherwise a deleted user's
    address survives in post_office.
    """
    from django.utils import timezone
    from post_office.models import Email

    # post_office's own command deletes `id__in` a sliced queryset, which MariaDB refuses (error 1235), so the
    # mail goes here and the command is left only the orphaned attachments.
    cutoff = timezone.now() - datetime.timedelta(days=settings.MAIL_RETENTION_DAYS)
    while ids := list(Email.objects.filter(created__lt=cutoff).values_list("id", flat=True)[:1000]):
        Email.objects.filter(id__in=ids).delete()
    call_command("cleanup_mail", days=settings.MAIL_RETENTION_DAYS, delete_attachments=True)


@shared_task(bind=True, ignore_result=True)
def send_announcement_emails(self, announcement_pk):
    """Send one club announcement through the ticked provider. No retry: a half-created campaign would be
    sent twice. Failures are written on the announcement.
    """
    from auctions import announcements
    from auctions.models import ClubAnnouncement

    announcement = ClubAnnouncement.objects.filter(pk=announcement_pk, is_deleted=False).select_related("club").first()
    if not announcement:
        return
    announcements.send_emails(announcement)


@shared_task(bind=True, ignore_result=True)
def send_scheduled_announcements(self):
    """Deliver due club announcements. Queued by the view with a countdown and by the beat each minute;
    ``send_due`` claims rows atomically, so both are safe.
    """
    from auctions import announcements

    announcements.send_due()


@shared_task(bind=True, ignore_result=True)
def refresh_announcement_opens(self, announcement_pk):
    """Pull the email open count for one announcement from whichever provider sent it."""
    from auctions import announcements
    from auctions.models import ClubAnnouncement

    announcement = ClubAnnouncement.objects.filter(pk=announcement_pk).select_related("club").first()
    if announcement:
        announcements.refresh_email_opens(announcement)


# ignore_result: the highest-volume task; results would pile up in Redis.
@shared_task(ignore_result=True)
def send_push_to_user(
    user_pk, *, title, body, url, category, collapse_key=None, auction_pk=None, invoice_pk=None, held_email_ids=None
):
    """Push to every enabled device of a user, clearing dead tokens.

    Logs one ``PushNotificationSent`` per device. ``collapse_key`` folds chatty categories. If no device
    is reached the notification is emailed instead, since the caller already marked it delivered:
    ``held_email_ids`` (from ``notifications.notify_user``) are the regular email, held until now and
    sent; without them a short plain-text email goes. ``PUSH_ONLY_CATEGORIES`` are dropped instead.
    """
    from django.contrib.auth.models import User

    from auctions import notifications
    from auctions.models import MobileDevice, PushNotificationSent

    try:
        user = User.objects.get(pk=user_pk)
    except User.DoesNotExist:
        notifications.settle_held_emails(held_email_ids, pushed=True)
        return 0

    if notifications.held_emails_already_went(held_email_ids):
        return 0
    devices = MobileDevice.objects.filter(user=user, push_enabled=True).exclude(fcm_token="")
    sent_count = 0
    for device in devices:
        result = notifications.send_fcm_message(
            device.fcm_token,
            title=title,
            body=body,
            url=url,
            category=category,
            collapse_key=collapse_key,
        )
        if result == notifications.SEND_INVALID_TOKEN:
            # A dead token never comes back.
            device.fcm_token = ""
            device.save(update_fields=["fcm_token"])
            logger.info("Cleared dead FCM token for device %s (user %s)", device.pk, user_pk)
        elif result == notifications.SEND_OK:
            PushNotificationSent.objects.create(
                user=user,
                device=device,
                category=category,
                auction_id=auction_pk,
                invoice_id=invoice_pk,
            )
            sent_count += 1
    if held_email_ids is not None:
        notifications.settle_held_emails(held_email_ids, pushed=bool(sent_count))
    elif not sent_count:
        _email_undelivered_push(user, title=title, body=body, url=url, category=category)
    return sent_count


def _email_undelivered_push(user, *, title, body, url, category):
    """Plain-text email for a push that reached no device; the caller's template is long gone."""
    from auctions import notifications

    if category in notifications.PUSH_ONLY_CATEGORIES or not user.email:
        return
    try:
        mail.send(user.email, subject=title, message=f"{body}\n\n{url}")
        logger.info("Push to user %s was undeliverable (%s); emailed instead", user.pk, category)
    except Exception:
        logger.exception("Could not email the undelivered %s push for user %s", category, user.pk)


def get_invoice_notification_task_name(invoice_pk):
    """Generate a unique task name for an invoice notification."""
    return f"invoice_notification_{invoice_pk}"


def schedule_invoice_notification(invoice_pk, run_at):
    """Schedule (or reschedule) a one-off invoice notification at ``run_at``."""
    schedule, _ = ClockedSchedule.objects.get_or_create(clocked_time=run_at)

    task_name = get_invoice_notification_task_name(invoice_pk)

    PeriodicTask.objects.update_or_create(
        name=task_name,
        defaults={
            "task": "auctions.tasks.send_invoice_notification",
            "clocked": schedule,
            "one_off": True,
            "enabled": True,
            "kwargs": json.dumps({"invoice_pk": invoice_pk}),
        },
    )


def cancel_invoice_notification(invoice_pk):
    """Cancel a scheduled invoice notification."""
    task_name = get_invoice_notification_task_name(invoice_pk)
    PeriodicTask.objects.filter(name=task_name).delete()


@shared_task(bind=True, ignore_result=True)
def send_invoice_notification(self, invoice_pk):
    """Send a scheduled invoice notification, if still needed. Idempotent; removes its PeriodicTask."""
    from auctions.models import AuctionHistory, Invoice

    try:
        invoice = Invoice.objects.get(pk=invoice_pk)
    except Invoice.DoesNotExist:
        # Invoice was deleted, clean up and return
        _cleanup_invoice_notification_task(invoice_pk)
        return

    # Check if notification is still needed
    if invoice.email_sent:
        # Already sent, clean up and return
        _cleanup_invoice_notification_task(invoice_pk)
        return

    if invoice.status == "DRAFT":
        # Invoice was set back to open, clean up and return
        _cleanup_invoice_notification_task(invoice_pk)
        return

    if not invoice.auction:
        # No auction associated, mark as sent to prevent reprocessing
        invoice.email_sent = True
        invoice.invoice_notification_due = None
        invoice.save()
        _cleanup_invoice_notification_task(invoice_pk)
        return

    should_send_email = invoice.auction_sends_ready_email and invoice.auctiontos_user.email

    if should_send_email and not _is_deliverable_address(invoice.auctiontos_user.email):
        # post_office refuses the whole send for a malformed address. No retry: flag the address, as a
        # bounce would, and leave the admins a line in the auction's history.
        should_send_email = False
        tos = invoice.auctiontos_user
        type(tos).objects.filter(pk=tos.pk).update(email_address_status="BAD")
        AuctionHistory.objects.create(
            auction=invoice.auction,
            user=None,
            action=f"Invoice email not sent to {tos.name}: {tos.email} isn't a valid address",
            applies_to="INVOICES",
        )

    if should_send_email:
        from auctions.email_routing import email_routing_enabled

        email = invoice.auctiontos_user.email
        subject = f"Your invoice for {invoice.label} is ready"
        if invoice.status == "PAID":
            subject = f"Thanks for being part of {invoice.label}"
        contact_email = invoice.auction.created_by.email
        current_site = Site.objects.get_current()
        # With SES routing, replies go to the routed sender address, so no Reply-To.
        send_kwargs = {
            "sender": invoice.auction.sender_email_with_name,
            "template": "invoice_ready",
            "context": {
                "subject": subject,
                "name": invoice.auctiontos_user.name,
                "domain": current_site.domain,
                "location": invoice.location,
                "invoice": invoice,
            },
        }
        if not email_routing_enabled():
            send_kwargs["headers"] = {"Reply-to": contact_email}
            send_kwargs["context"]["reply_to_email"] = contact_email

        # Always an email, never a push (notifications.PUSH_EXEMPT_CATEGORIES): a searchable record.
        mail.send(email, **send_kwargs)
        from django.utils import timezone

        invoice.email_sent_on = timezone.now()
        AuctionHistory.objects.create(
            auction=invoice.auction,
            user=None,
            action=f"Invoice notification email sent to {invoice.auctiontos_user.name} ({email})",
            applies_to="INVOICES",
        )

    # Marked sent either way, so an uncontactable invoice isn't reprocessed.
    invoice.email_sent = True
    invoice.invoice_notification_due = None
    invoice.save()

    # Clean up the PeriodicTask entry now that we're done
    _cleanup_invoice_notification_task(invoice_pk)


def _is_deliverable_address(address):
    """Whether post_office will take ``address``; a malformed one fails the whole send."""
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email

    try:
        validate_email((address or "").strip())
    except ValidationError:
        return False
    return True


def _cleanup_invoice_notification_task(invoice_pk):
    """Remove the PeriodicTask for an invoice notification."""
    task_name = get_invoice_notification_task_name(invoice_pk)
    PeriodicTask.objects.filter(name=task_name).delete()


@shared_task(bind=True, ignore_result=True)
def cleanup_oauth_tokens(self):
    """Delete expired OAuth tokens and stale registered clients. Daily.

    Dynamic client registration is open by necessity, so ``clearcimdapplications`` removes expired CIMD
    clients holding no tokens. A no-op without ``oauth2_provider`` installed.
    """
    from django.apps import apps
    from django.core.management import call_command

    if not apps.is_installed("oauth2_provider"):
        return
    for command in ("cleartokens", "clearcimdapplications"):
        try:
            call_command(command)
        except Exception:
            # Neither failure stops the other or is worth an alert; it runs again tomorrow.
            logger.exception("OAuth cleanup command %s failed", command)


@shared_task(bind=True, ignore_result=True)
def cleanup_old_invoice_notification_tasks(self):
    """Daily safety net: delete invoice_notification_* tasks more than 24 hours old."""
    from datetime import timedelta

    from django.utils import timezone

    cutoff_time = timezone.now() - timedelta(hours=24)

    old_tasks = PeriodicTask.objects.filter(
        name__startswith="invoice_notification_",
        clocked__clocked_time__lt=cutoff_time,
    )
    old_tasks.delete()


#: Members per Discord role task: each can take (roles + 1) calls on a 10 s timeout, under a 300 s limit.
DISCORD_ROLE_SYNC_CHUNK = 10


@shared_task(bind=True, ignore_result=True)
def sync_discord_member_roles_for_club(self, club_pk):
    """Push Discord roles for every member of one club with a discord_id, after a role sync.

    Split into one task per few members: a single task over a big club stopped at the time limit
    partway through, with no record of where.
    """
    from auctions.models import ClubMember

    pks = list(
        ClubMember.objects.filter(club_id=club_pk, discord_id__isnull=False, is_deleted=False)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    for start in range(0, len(pks), DISCORD_ROLE_SYNC_CHUNK):
        sync_discord_member_roles_chunk.delay(club_pk, pks[start : start + DISCORD_ROLE_SYNC_CHUNK])


@shared_task(bind=True, ignore_result=True)
def sync_discord_member_roles_chunk(self, club_pk, member_pks):
    """Push Discord roles for a few of one club's members; see sync_discord_member_roles_for_club."""
    from auctions.models import ClubMember

    members = (
        ClubMember.objects.filter(
            club_id=club_pk,
            pk__in=member_pks,
            discord_id__isnull=False,
            is_deleted=False,
        )
        .select_related("club", "last_discord_role_assigned")
        .prefetch_related("club__discord_roles")
    )
    for member in members:
        member.maybe_assign_discord_role()


def _safely(label, do_it):
    """Run one step of a nightly job, logging and swallowing whatever it raises."""
    try:
        do_it()
    except SoftTimeLimitExceeded:
        # An Exception subclass: swallowing it left the job running on to the hard kill.
        raise
    except Exception:
        logger.exception("Nightly step %s failed", label)


@shared_task(bind=True, ignore_result=True)
def update_expired_membership_discord_roles(self):
    """Re-evaluate Discord roles for members whose auto-managed role no longer matches. Daily.

    Kept its name when the other nightly jobs split out: a renamed beat entry orphans its PeriodicTask.
    """
    from auctions.models import ClubMember

    members = (
        ClubMember.objects.filter(
            discord_id__isnull=False,
            discord_role_auto_managed=True,
            is_deleted=False,
            club__discord_server_id__isnull=False,
        )
        .select_related("club", "last_discord_role_assigned")
        .prefetch_related("club__discord_roles")
    )
    for member in members:
        if member.discord_role != member.last_discord_role_assigned:
            _safely(f"discord role for member={member.pk}", member.maybe_assign_discord_role)


@shared_task(bind=True, ignore_result=True)
def reset_yearly_bap_counters(self):
    """Zero year-to-date BAP/HAP/CAP counters once per year. Daily; a no-op most days.

    Compares ``Club.bap_ytd_reset_year`` rather than checking for January 1, so a missed day catches up.
    **A null year is stamped, not zeroed**: ``exclude(bap_ytd_reset_year=year)`` matches NULL, which
    would wipe every pre-existing and brand-new club. Stale counters are for
    ``recalculate_club_bap_points``.
    """
    from django.utils import timezone

    from auctions.models import Club, ClubMember

    # localtime: award dates are DateFields in the admin's calendar.
    year = timezone.localtime().year
    clubs = Club.objects.filter(enable_breeder_award_program=True).exclude(bap_ytd_reset_year=year)
    for club in clubs:
        if club.bap_ytd_reset_year is None:
            Club.objects.filter(pk=club.pk).update(bap_ytd_reset_year=year)
            logger.info("Recorded %s as the award-points year for club %s; nothing zeroed", year, club.pk)
            continue
        ClubMember.objects.filter(club=club, is_deleted=False).update(
            bap_points_ytd=0, hap_points_ytd=0, culture_points_ytd=0
        )
        Club.objects.filter(pk=club.pk).update(bap_ytd_reset_year=year)
        logger.info("Reset year-to-date award points for club %s (%s)", club.pk, year)


@shared_task(bind=True, ignore_result=True)
def send_club_member_welcome_emails(self):
    """Welcome letters for members who joined more than 24 hours ago. Daily."""
    from django.utils import timezone

    from auctions.models import ClubMember

    members = ClubMember.objects.filter(
        is_deleted=False,
        welcome_email_sent=False,
        # Unticked is held, not done: welcome_email_sent stays False until their first payment.
        send_welcome_email=True,
        createdon__lte=timezone.now() - datetime.timedelta(hours=24),
    ).select_related("club")
    for member in members:
        _safely(f"welcome email for member={member.pk}", lambda member=member: _send_one_welcome(member))


def _send_one_welcome(member):
    from auctions.models import ClubHistory

    member.welcome_email_sent = True
    # Marked first: if anything after the send raises, the member is not welcomed again every night.
    member.save(update_fields=["welcome_email_sent"])
    if member.send_welcome_email and member.club.send_welcome_email_to_new_members:
        sent = send_club_member_email(
            member,
            subject=f"Welcome to the {member.club.name}!",
            message_text="",
            email_type="welcome",
        )
        if sent:
            # System action, so no user on the history entry
            ClubHistory.objects.create(
                club=member.club,
                action=f"Sent welcome letter to {member} ({member.email})",
                applies_to="MEMBERS",
                member=member,
            )


@shared_task(bind=True, ignore_result=True)
def send_membership_expiration_reminders(self):
    """The 30-day and final membership expiration emails. Daily. Each member isolated."""
    from django.utils import timezone

    now = timezone.now()
    today = now.date()
    for due_field, subject, message, label in (
        (
            "membership_expiration_reminder_30_days_due",
            "Your {club} membership expires in 30 days",
            "Your {club} membership expires in 30 days.",
            "30-day expiration reminder",
        ),
        (
            "membership_expiration_reminder_due",
            "Your {club} membership expires tomorrow",
            "Your {club} membership expires tomorrow.",
            "final expiration reminder",
        ),
    ):
        _safely(
            label,
            lambda due_field=due_field, subject=subject, message=message, label=label: _run_reminder_pass(
                now, today, due_field, subject, message, label
            ),
        )


def _run_reminder_pass(now, today, due_field, subject, message, label):
    from auctions.models import ClubMember

    members = ClubMember.objects.filter(
        is_deleted=False,
        membership_last_paid__isnull=False,
        membership_expiration_date__isnull=False,
        membership_expiration_date__gte=today,
        # PayPal subscribers auto-renew; their due timestamp stays, so reminders resume if cancelled.
        paypal_subscription_id="",
        membership_carried_by__isnull=True,
        **{f"{due_field}__lte": now},
    ).select_related("club")
    for member in members:
        _safely(
            f"{label} for member={member.pk}",
            lambda member=member: _send_one_reminder(member, due_field, subject, message, label),
        )


def _send_one_reminder(member, due_field, subject, message, label):
    from auctions.models import ClubHistory

    reminders_on = getattr(
        member.club,
        "send_membership_expiration_reminders_30_days"
        if due_field == "membership_expiration_reminder_30_days_due"
        else "send_membership_expiration_reminders",
    )
    if reminders_on and member.club.membership_payment_emails_enabled:
        sent = send_club_member_email(
            member,
            subject=subject.format(club=member.club.name),
            message_text=message.format(club=member.club.name),
            email_type="expiring_soon",
        )
        if sent:
            ClubHistory.objects.create(
                club=member.club,
                action=f"Sent {label} to {member} ({member.email})",
                applies_to="MEMBERSHIP",
                member=member,
            )
    # Cleared whether or not it sent, so nothing is re-checked nightly forever.
    type(member).objects.filter(pk=member.pk).update(**{due_field: None})


@shared_task(bind=True, ignore_result=True)
def backfill_marketing_contacts(self):
    """Nightly Mailchimp/Brevo re-sync so lifecycle tags stay accurate. Enqueues one task per member."""
    from auctions import brevo
    from auctions import mailchimp as mc
    from auctions.models import Club

    connected_clubs = (
        Club.objects.filter(active=True).exclude(mailchimp_audience_id="").exclude(mailchimp_server_prefix="")
    )
    for club in connected_clubs:
        if club.mailchimp_connected:
            _safely(f"mailchimp backfill for club={club.pk}", lambda club=club: mc.backfill(club))

    brevo_clubs = Club.objects.filter(active=True).exclude(brevo_list_id="")
    for club in brevo_clubs:
        if club.brevo_connected:
            _safely(f"brevo backfill for club={club.pk}", lambda club=club: brevo.backfill(club))


@shared_task(bind=True, ignore_result=True)
def sync_club_calendars(self):
    """Keep every club's events, Google Calendar and Discord scheduled events in step.

    Each club isolated. One run at a time: two would push events twice or provision two calendars.
    """
    from django.core.cache import cache

    from auctions import club_events

    if not cache.add(CALENDAR_SYNC_LOCK_KEY, "1", timeout=CALENDAR_SYNC_LOCK_SECONDS):
        logger.info("Club calendar sync is already running; skipping this run.")
        return
    try:
        count = club_events.sync_all()
        logger.info("Synced calendars for %s club(s)", count)
    finally:
        cache.delete(CALENDAR_SYNC_LOCK_KEY)


@shared_task(bind=True, ignore_result=True)
def auction_emails(self):
    """Send auction-related drip marketing emails."""
    call_command("auction_emails")


@shared_task(bind=True, ignore_result=True, soft_time_limit=3600, time_limit=3660)
def backup_database(self, reason="weekly"):
    """Dump, encrypt and upload the core tables offsite (``backups.run``). Weekly, or from the admin MCP.

    Routed to the documents worker (one task at a time), so a long dump never holds up endauctions.
    A no-op until configured."""
    from auctions import backups

    backups.run(reason)


# Redelivered if the worker dies mid-run (a deploy recreates it): the import is safe to run again. The broker's
# visibility_timeout (fishauctions/celery.py) is past time_limit, so a live run is never handed out twice.
@shared_task(
    bind=True, ignore_result=True, soft_time_limit=3600, time_limit=3660, acks_late=True, reject_on_worker_lost=True
)
def import_fishbase(self, only_curated=False):
    """``manage.py import_fishbase`` unattended, from the newest FishBase snapshot: monthly, or from an
    approved admin proposal. On the documents worker, which runs one task at a time, so it never holds up
    endauctions. Renames keep their old names (``species_synonyms``), so a new snapshot needs no person.

    ``--strict``, because nobody reads a warning here: a table that didn't download fails the run.
    ``--keep-legacy``, because folding hand-added rows away moves lots and wants a person's dry run."""
    from django.core.cache import cache

    from auctions.mcp.admin_species import _IMPORT_KEY

    options = ["--only-curated"] if only_curated else ["--snapshot", "latest"]
    try:
        call_command("import_fishbase", "--strict", "--keep-legacy", "--run-id", self.request.id or "", *options)
    except Exception:
        cache.delete(_IMPORT_KEY)  # so a failed run can be asked for again straight away
        raise


@shared_task(bind=True, ignore_result=True)
def refresh_help_stats(self):
    """Count the numbers the help guides quote (``help_stats.refresh``). Daily, or when a guide finds none."""
    from auctions import help_stats

    help_stats.refresh(run=_safely)


@shared_task(bind=True, ignore_result=True)
def send_auction_surveys(self):
    """Email "How was <auction>?" to everyone with an invoice, for auctions asking separately. Hourly."""
    from auctions.auction_survey import send_survey_emails

    send_survey_emails()


@shared_task(bind=True, ignore_result=True)
def next_auction_emails(self):
    """Ask creators to set up their next auction, and copy last year's, when due (auctions/next_auction.py). Hourly."""
    from auctions import next_auction

    _safely("next auction emails", next_auction.send_next_auction_emails)
    _safely("anniversary emails", next_auction.send_anniversary_emails)


@shared_task(bind=True, ignore_result=True)
def speaker_library_emails(self):
    """The speaker directory and library emails, off unless SPEAKER_LIBRARY_EMAILS (auctions/speaker_library_emails.py). Daily."""
    from auctions.speaker_library_emails import send_speaker_library_emails

    _safely("speaker and library emails", send_speaker_library_emails)


@shared_task(bind=True, ignore_result=True)
def propose_speaker_claims(self):
    """Put each new "This is me" on a speaker page up for approval (auctions/speaker_duplicates.py). Daily."""
    from auctions.speaker_duplicates import propose_open_claims

    _safely("speaker page requests", propose_open_claims)


@shared_task(bind=True, ignore_result=True)
def feature_emails(self):
    """Today's share of the feature emails (auctions/feature_emails.py). Daily, 10:10am Eastern."""
    from auctions import feature_emails as emails

    _safely("feature emails", emails.send_feature_emails)


@shared_task(bind=True, ignore_result=True)
def club_emails(self):
    """The once-per-club emails (auctions/club_emails.py). Daily, 10:40am Eastern."""
    from auctions import club_emails as emails

    _safely("club emails", emails.send_club_emails)


@shared_task(bind=True, ignore_result=True)
def suggest_account_merges(self):
    """Tell likely duplicate accounts, once each, that merging exists (auctions/duplicate_accounts.py). Weekly."""
    from auctions import duplicate_accounts

    _safely(
        "merge suggestions",
        lambda: duplicate_accounts.send_merge_suggestions(budget=duplicate_accounts.TIME_BUDGET),
    )


@shared_task(bind=True, ignore_result=True)
def mcp_tool_problems(self):
    """Fold the week's MCP calls into the tool-problem list and file its feature request (auctions/mcp/problems.py)."""
    from auctions.mcp import problems

    _safely("MCP tool problems", lambda: problems.collect(days=7))


@shared_task(bind=True, ignore_result=True)
def email_unseen_chats(self):
    """Send notifications about unread chat messages."""
    call_command("email_unseen_chats")


@shared_task(bind=True, ignore_result=True)
def auction_promos(self):
    """Tell nearby users about promoted auctions, once each, by email or push. Hourly."""
    call_command("auction_promos")


@shared_task(bind=True, ignore_result=True)
def update_ar_positions(self):
    """Fuse AR lot sightings for flagged auctions; prune observations older than 24 hours. Every minute.

    Locked like ``endauctions``. A skipped tick loses nothing: every auction with live observations is
    re-solved next run whether or not its dirty flag survived.
    """
    from django.core.cache import cache

    if not cache.add(AR_POSITIONS_LOCK_KEY, "1", timeout=AR_POSITIONS_LOCK_SECONDS):
        logger.info("update_ar_positions is already running; skipping this tick.")
        return
    try:
        call_command("update_ar_positions")
    finally:
        cache.delete(AR_POSITIONS_LOCK_KEY)


@shared_task(bind=True, ignore_result=True)
def set_user_location(self):
    """Set user lat/long from IP address."""
    call_command("set_user_location")


@shared_task(bind=True, ignore_result=True)
def webpush_notifications_deduplicate(self):
    """Deduplicate web push subscriptions."""
    call_command("webpush_notifications_deduplicate")


@shared_task(bind=True, ignore_result=True)
def deduplicate_user_interest(self):
    """Merge duplicate UserInterestCategory rows (no unique constraint; request races create them)."""
    call_command("deduplicate_user_interest")


@shared_task(bind=True, ignore_result=True)
def migrate_to_cloudflare_images(self):
    """Move pending local original images to Cloudflare Images. Every minute; a no-op unless configured."""
    try:
        call_command("migrate_to_cloudflare_images")
    except SoftTimeLimitExceeded:
        logger.info("migrate_to_cloudflare_images hit the task time limit; the next run will resume")


@shared_task(bind=True, ignore_result=True)
def delete_cloudflare_image(self, image_id):
    """Delete a Cloudflare image unless a row still references it (relisted lots share images)."""
    from auctions import cloudflare_images
    from auctions.models import AdCampaign, Club, LotImage, Speaker

    if not cloudflare_images.enabled():
        return
    for model in (LotImage, Club, AdCampaign, Speaker):
        if model.objects.filter(cloudflare_image_id=image_id).exists():
            return
    try:
        cloudflare_images.delete(image_id)
    except cloudflare_images.CloudflareImagesError:
        logger.exception("Could not delete Cloudflare image %s", image_id)


@shared_task(bind=True, ignore_result=True)
def purge_edge_cache(self, urls):
    """Drop these URLs from the edge cache after the file behind them was deleted.

    Why a deletion has to, and why nothing here raises, is in :mod:`auctions.cloudflare_cache`.
    """
    from auctions import cloudflare_cache

    cloudflare_cache.purge_urls(urls)


def schedule_auction_stats_update(run_at=None):
    """Schedule the one-off stats update at ``run_at`` (now if None): delete and recreate atomically, so
    exactly one enabled task exists.
    """
    from datetime import timedelta

    from django.db import transaction
    from django.utils import timezone

    if run_at is None:
        run_at = timezone.now()

    # Cap the delay to ensure we check periodically for new auctions
    max_run_at = timezone.now() + timedelta(seconds=STATS_UPDATE_MAX_DELAY_SECONDS)
    if run_at > max_run_at:
        run_at = max_run_at

    with transaction.atomic():
        # Create or get the schedule for this run time
        schedule, _ = ClockedSchedule.objects.get_or_create(clocked_time=run_at)

        # Recreate rather than update: beat disables one-off tasks after they run.
        old_tasks = PeriodicTask.objects.filter(name=AUCTION_STATS_TASK_NAME)
        old_schedule_ids = [task.clocked_id for task in old_tasks if task.clocked_id]
        old_tasks.delete()

        # Remove orphaned schedules, never the one just fetched.
        if old_schedule_ids:
            ClockedSchedule.objects.filter(id__in=old_schedule_ids).exclude(id=schedule.id).delete()

        task = PeriodicTask.objects.create(
            name=AUCTION_STATS_TASK_NAME,
            task="auctions.tasks.update_auction_stats",
            clocked=schedule,
            one_off=True,
            enabled=True,
        )

    logger.info(
        "Scheduled auction stats update task (id=%s) to run at %s", task.id, run_at.strftime("%Y-%m-%d %H:%M:%S %Z")
    )


#: How stale the self-scheduling stats task may look before the watchdog re-arms it.
STATS_WATCHDOG_GRACE_SECONDS = 15 * 60


@shared_task(bind=True, ignore_result=True)
def ensure_auction_stats_task_scheduled(self):
    """Re-arm the self-scheduling stats chain if it has stopped. One indexed lookup on the beat.

    A hard-limit SIGKILL skips the self-reschedule, and beat has already disabled the row, so stats
    silently stopped. Re-armed when the row is missing or overdue by the grace period. ``enabled`` is
    ignored: beat clears it on dispatch, so a disabled row with a recent ``clocked_time`` is a run in
    flight, and re-arming it would start a second.
    """
    from django.utils import timezone

    task = PeriodicTask.objects.filter(name=AUCTION_STATS_TASK_NAME).select_related("clocked").first()
    if task and task.clocked:
        overdue_since = timezone.now() - datetime.timedelta(seconds=STATS_WATCHDOG_GRACE_SECONDS)
        if task.clocked.clocked_time > overdue_since:
            return
    logger.warning("The auction stats task was missing or overdue; re-arming it.")
    schedule_auction_stats_update()


def _drop_database_connections():
    """Close this thread's connections after a task failed. Called after any failure, not only a soft time
    limit or Django DatabaseError: a limit that fires mid-query reaches the task as MySQLdb's own 2014.

    The interrupted query leaves MySQL out of sync (2014), so every later query on that connection fails
    too; Django opens a fresh one on the next query. Inside a transaction ``close()`` only marks the
    connection for rollback, so those are left alone.
    """
    for conn in connections.all(initialized_only=True):
        if conn.in_atomic_block or conn.closed_in_transaction:
            continue
        try:
            conn.close()
        except Exception:
            logger.warning("Could not close the %s database connection", conn.alias)


@shared_task(bind=True, ignore_result=True)
def update_auction_stats(self):
    """Update stats for the most overdue auction, then schedule the next run for when the next is due."""
    from datetime import timedelta

    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer
    from django.utils import timezone

    from auctions.models import Auction

    now = timezone.now()

    logger.info("Auction stats update task started at %s", now.strftime("%Y-%m-%d %H:%M:%S %Z"))

    auction = (
        Auction.objects.filter(
            next_update_due__lte=now,
            is_deleted=False,
        )
        .order_by("next_update_due")
        .first()
    )

    if auction:
        logger.info("Found auction needing stats update: %s (id=%s)", auction.title, auction.pk)
        try:
            logger.info("Recalculating stats for auction: %s (%s)", auction.title, auction.slug)

            # Pushed out first so a concurrent run skips this auction.
            auction.next_update_due = now + timedelta(minutes=STATS_UPDATE_LOCK_MINUTES)
            auction.save(update_fields=["next_update_due"])

            auction.recalculate_stats()

            # Best-effort websocket notice to anyone on the stats page.
            try:
                logger.info("Sending WebSocket notification for auction: %s", auction.title)
                auction_websocket = get_channel_layer()
                async_to_sync(auction_websocket.group_send)(
                    f"auctions_{auction.pk}",
                    {
                        "type": "stats_updated",
                    },
                )
                logger.info("Successfully sent WebSocket notification for auction: %s", auction.title)
            except Exception as websocket_error:
                # Log the error but don't fail the stats update
                logger.error("Failed to send WebSocket notification for auction %s: %s", auction.title, websocket_error)

            logger.info("Successfully updated stats for auction: %s", auction.title)
        except Exception as e:
            logger.error("Failed to update stats for auction %s (%s): %s", auction.title, auction.slug, e)
            logger.exception(e)
            # Always: a soft limit mid-query surfaces as MySQLdb's own 2014 from cursor.close(), which is
            # neither of Django's DatabaseError nor SoftTimeLimitExceeded, and the connection is unusable.
            _drop_database_connections()
            try:
                auction.create_history("STATS", f"Stats update failed: {e}")
            except Exception:
                logger.exception("Failed to record stats failure history for auction %s", auction.pk)
            # Push it a day out so it doesn't block the queue.
            try:
                auction.next_update_due = now + timedelta(days=1)
                auction.save(update_fields=["next_update_due"])
            except Exception:
                logger.exception("Failed to reschedule stats update for auction %s", auction.pk)
    else:
        logger.info("No auctions need stats update at this time")

    # Schedule the next run based on when the next auction update is due
    next_auction = (
        Auction.objects.filter(is_deleted=False, next_update_due__isnull=False).order_by("next_update_due").first()
    )

    if next_auction and next_auction.next_update_due:
        logger.info(
            "Scheduling next stats update for auction '%s' at %s",
            next_auction.title,
            next_auction.next_update_due.strftime("%Y-%m-%d %H:%M:%S %Z"),
        )
        schedule_auction_stats_update(next_auction.next_update_due)
    else:
        # No auctions with scheduled updates, check again later
        fallback_time = now + timedelta(seconds=STATS_UPDATE_FALLBACK_DELAY_SECONDS)
        logger.info(
            "No auctions need stats update, checking again at %s", fallback_time.strftime("%Y-%m-%d %H:%M:%S %Z")
        )
        schedule_auction_stats_update(fallback_time)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def create_google_wallet_class_for_club(self, club_pk):
    """Create a club's Google Wallet GenericClass (409 = exists), then set ``google_wallet_class_created``."""
    from auctions.google_wallet import create_generic_class, is_configured
    from auctions.models import Club

    if not is_configured():
        return
    club = Club.objects.filter(pk=club_pk).first()
    if not club:
        return
    if create_generic_class(club) and not club.google_wallet_class_created:
        # update() avoids re-firing the signal we're inside.
        Club.objects.filter(pk=club.pk).update(google_wallet_class_created=True)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def update_google_wallet_objects_for_club(self, club_pk):
    """Patch existing Google Wallet objects for all active members in a club."""
    from auctions.google_wallet import is_configured, update_generic_object_for_member
    from auctions.models import Club, ClubMember

    if not is_configured():
        return
    club = Club.objects.filter(pk=club_pk).first()
    if not club:
        return
    members = ClubMember.objects.filter(club=club, is_deleted=False).select_related("user", "club")
    _per_item(self, f"Google Wallet object refresh for club={club.pk}", members, update_generic_object_for_member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def update_google_wallet_object_for_member(self, member_pk):
    """Patch one member's Google Wallet object after wallet-visible fields change. A 404 (never added) is fine."""
    from auctions.google_wallet import is_configured, update_generic_object_for_member
    from auctions.models import ClubMember

    if not is_configured():
        return
    member = ClubMember.objects.filter(pk=member_pk, is_deleted=False).select_related("user", "club").first()
    if not member:
        return
    try:
        update_generic_object_for_member(member)
    except requests.RequestException:
        logger.exception("Google Wallet object refresh failed for member=%s", member_pk)
        raise


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def sync_club_member_to_mailchimp(self, member_pk):
    """Push one member into the club's Mailchimp audience. Deleted/opted-out members are archived by
    ``sync_member``, so they aren't filtered here.
    """
    from auctions import mailchimp as mc
    from auctions.models import ClubMember

    member = ClubMember.objects.select_related("club", "user").filter(pk=member_pk).first()
    if not member or not member.club.mailchimp_connected:
        return
    mc.sync_member(member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def sync_club_member_email_change(self, member_pk, old_email):
    """Move a member's Mailchimp contact to a new email address, then refresh their data."""
    from auctions import mailchimp as mc
    from auctions.models import ClubMember

    member = ClubMember.objects.select_related("club", "user").filter(pk=member_pk).first()
    if not member or not member.club.mailchimp_connected:
        return
    mc.change_member_email(member, old_email)
    mc.sync_member(member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def sync_club_member_to_brevo(self, member_pk):
    """Push one member into the club's Brevo list. Same contract as ``sync_club_member_to_mailchimp``."""
    from auctions import brevo
    from auctions.models import ClubMember

    member = ClubMember.objects.select_related("club", "user").filter(pk=member_pk).first()
    if not member or not member.club.brevo_connected:
        return
    brevo.sync_member(member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def sync_club_member_email_change_brevo(self, member_pk, old_email):
    """Move a member's Brevo contact to a new email address, then refresh their data."""
    from auctions import brevo
    from auctions.models import ClubMember

    member = ClubMember.objects.select_related("club", "user").filter(pk=member_pk).first()
    if not member or not member.club.brevo_connected:
        return
    brevo.change_member_email(member, old_email)
    brevo.sync_member(member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def expire_google_wallet_objects_for_club(self, club_pk, unpaid_only=False):
    """Expire every active Wallet pass for a club's members, or only lapsed ones with ``unpaid_only``."""
    from auctions.google_wallet import expire_generic_object_for_member, is_configured
    from auctions.models import Club, ClubMember

    if not is_configured():
        return
    club = Club.objects.filter(pk=club_pk).first()
    if not club:
        return
    members = [
        member
        for member in ClubMember.objects.filter(club=club, is_deleted=False)
        if not (unpaid_only and member.is_paid_member)
    ]
    _per_item(self, f"Google Wallet expiry for club={club.pk}", members, expire_generic_object_for_member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def refresh_google_wallet_membership_status(self):
    """Daily: refresh Google Wallet passes for members who lapsed in the last few days, since no signal
    fires when time passes. Apple's is ``refresh_apple_wallet_membership_status``.
    """
    from auctions.google_wallet import is_configured, update_generic_object_for_member
    from auctions.models import ClubMember

    if not is_configured():
        return
    today = datetime.datetime.now(tz=datetime.timezone.utc).date()
    # A three-day window gives slack for a missed run.
    window_start = today - datetime.timedelta(days=3)
    members = ClubMember.objects.filter(
        is_deleted=False,
        club__google_wallet_class_created=True,
        club__membership_system__in=["january_first", "rolling"],
        membership_expiration_date__gte=window_start,
        membership_expiration_date__lt=today,
    ).select_related("user", "club")
    _per_item(self, "Google Wallet daily status refresh", members, update_generic_object_for_member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(httpx.HTTPError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def notify_apple_wallet_devices_for_member(self, member_pk):
    """Bump a member's Apple pass version and notify registered devices via APNs.

    The bump happens even with no devices, so a manual refresh sees it. Deleted members aren't skipped:
    their update is the voided pass.
    """
    from django.utils import timezone

    from auctions.apple_wallet import is_configured, send_pass_update_notification
    from auctions.models import AppleDeviceRegistration, ClubMember

    if not is_configured():
        return
    if not ClubMember.objects.filter(pk=member_pk).update(apple_pass_updated=timezone.now()):
        return
    _per_item(
        self,
        f"Apple Wallet push for member={member_pk}",
        AppleDeviceRegistration.objects.filter(member_id=member_pk),
        send_pass_update_notification,
        exceptions=(httpx.HTTPError,),
    )


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(httpx.HTTPError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def notify_apple_wallet_devices_for_club(self, club_pk):
    """Bump and notify every member's Apple pass, after a club-wide change (name, icon, barcode toggle)."""
    from django.utils import timezone

    from auctions.apple_wallet import is_configured, send_pass_update_notification
    from auctions.models import AppleDeviceRegistration, ClubMember

    if not is_configured():
        return
    ClubMember.objects.filter(club_id=club_pk).update(apple_pass_updated=timezone.now())
    registrations = AppleDeviceRegistration.objects.filter(member__club_id=club_pk)
    _per_item(
        self,
        f"Apple Wallet club push for club={club_pk}",
        registrations,
        send_pass_update_notification,
        exceptions=(httpx.HTTPError,),
    )


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(httpx.HTTPError,),
    retry_backoff=True,
    retry_backoff_max=600,
    max_retries=5,
)
def refresh_apple_wallet_membership_status(self):
    """Daily: push Apple pass updates to members who lapsed in the last few days and have a device."""
    from django.utils import timezone

    from auctions.apple_wallet import is_configured, send_pass_update_notification
    from auctions.models import AppleDeviceRegistration, ClubMember

    if not is_configured():
        return
    today = datetime.datetime.now(tz=datetime.timezone.utc).date()
    window_start = today - datetime.timedelta(days=3)
    members = ClubMember.objects.filter(
        is_deleted=False,
        club__membership_system__in=["january_first", "rolling"],
        membership_expiration_date__gte=window_start,
        membership_expiration_date__lt=today,
        apple_device_registrations__isnull=False,
    ).distinct()
    member_pks = list(members.values_list("pk", flat=True))
    if not member_pks:
        return
    ClubMember.objects.filter(pk__in=member_pks).update(apple_pass_updated=timezone.now())
    # One query for all registrations; one failing device can't block the rest (see _per_item).
    registrations = AppleDeviceRegistration.objects.filter(member_id__in=member_pks)
    _per_item(
        self,
        "Apple Wallet daily status refresh",
        registrations,
        send_pass_update_notification,
        exceptions=(httpx.HTTPError,),
    )


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def geocode_club_member(self, pk):
    """Geocode a ClubMember's address. With no address, copy coordinates from a linked user who joined an
    auction themselves. Needs GOOGLE_MAPS_SERVER_API_KEY.
    """
    from auctions.models import AuctionTOS, ClubMember, UserData

    if not geocoding.configured():
        return

    member = ClubMember.objects.filter(pk=pk).first()
    if not member:
        return

    if member.address:
        found = geocoding.geocode(member.address)
        if found:
            ClubMember.objects.filter(pk=pk).update(lat=found["latitude"], lng=found["longitude"])
    elif member.user_id and not (member.lat and member.lng):
        has_self_joined = AuctionTOS.objects.filter(user=member.user, manually_added=False).exists()
        if has_self_joined:
            ud = UserData.objects.filter(user=member.user).values("latitude", "longitude").first()
            if ud and ud["latitude"] and ud["longitude"]:
                ClubMember.objects.filter(pk=pk).update(lat=ud["latitude"], lng=ud["longitude"])


@shared_task(bind=True, ignore_result=True)
def recalculate_club_bap_points(self, club_pk):
    """Recalculate BAP/HAP/CAP point totals for all active members of a club.

    Run by hand when totals look stale. Nothing schedules it: the self-scheduling chain that used to,
    keyed on ``Club.next_bap_recalculation``, was never armed by any code and is gone.
    """
    from auctions.models import BapAward, Club, ClubMember

    club = Club.objects.filter(pk=club_pk).first()
    if not club:
        return
    for member in ClubMember.objects.filter(club=club, is_deleted=False):
        BapAward.recalculate_member_points(member)


@shared_task(
    bind=True,
    ignore_result=True,
    autoretry_for=(requests.RequestException,),
    retry_backoff=True,
    retry_backoff_max=300,
    max_retries=3,
)
def geocode_speaker(self, pk):
    """Geocode a Speaker's free-text location. Hand-placed map coordinates are already set, so this only
    fills gaps. Needs GOOGLE_MAPS_SERVER_API_KEY.
    """
    from auctions.models import Speaker

    if not geocoding.configured():
        return

    speaker = Speaker.objects.filter(pk=pk).first()
    if not speaker or not speaker.location:
        return

    found = geocoding.geocode(speaker.location)
    if found:
        Speaker.objects.filter(pk=pk).update(latitude=found["latitude"], longitude=found["longitude"])


@shared_task(bind=True, ignore_result=True, soft_time_limit=3600, time_limit=3660, max_retries=None)
def index_document(self, document_pk):
    """Read, chunk, embed and tag one library document. Routed to the ``documents`` queue (celery.py),
    with an hour's limit: a scanned newsletter is one vision call per page. While another run holds the
    document, waits for it rather than dropping a change saved in the meantime.
    """
    from auctions.documents.index import index_document as run

    if not run(document_pk):
        raise self.retry(countdown=60)


@shared_task(bind=True, ignore_result=True)
def requeue_stuck_documents(self):
    """Re-queue library documents nobody is reading. See :func:`auctions.documents.index.requeue_stuck`."""
    from auctions.documents import index, stitch

    index.requeue_stuck()
    stitch.requeue_stuck()


@shared_task(bind=True, ignore_result=True, soft_time_limit=3600, time_limit=3660, max_retries=None)
def process_document_batch(self, batch_pk):
    """Read and stitch a batch of library pages, a slice at a time (``auctions.documents.stitch``), queueing
    the next slice behind whatever else the documents worker has waiting.
    """
    from auctions.documents import stitch

    outcome = stitch.process(batch_pk)
    if outcome == stitch.LOCKED:
        raise self.retry(countdown=60)
    if outcome == stitch.MORE:
        stitch._send(batch_pk)


@shared_task(bind=True, ignore_result=True)
def tidy_library(self):
    """Nightly: bring a bounded number of library documents up to date with today's models. See
    :func:`auctions.documents.index.tidy`.
    """
    from auctions.documents.index import tidy

    tidy()


@shared_task(bind=True, ignore_result=True, soft_time_limit=1500, time_limit=1560)
def sync_cares_species(self):
    """Mark CARES species on the species list and add the ones it lacks (``cares.sync``). Weekly; a no-op
    without ``CARES_PARTNER_KEY``."""
    from auctions import cares

    try:
        counts = cares.sync()
    except (cares.CaresError, requests.RequestException) as error:
        logger.error("CARES sync stopped: %s", error)
        return
    logger.info("CARES sync: %s", counts)


#: Held past the hard limit, so a run that outlasts its 30-minute beat is never doubled.
AGENT_CHECKS_LOCK_SECONDS = 660


def _locked(key, do_it):
    from django.core.cache import cache

    if not cache.add(key, "1", timeout=AGENT_CHECKS_LOCK_SECONDS):
        logger.info("%s is already running; skipping this tick.", key)
        return None
    try:
        return do_it()
    finally:
        cache.delete(key)


@shared_task(bind=True, ignore_result=True)
def agent_checks(self):
    """What the owner's hourly agent should hear about, and the email when it stops reading (auctions/agent_checks.py)."""
    from auctions import agent_checks as checks

    _locked("lock:agent_checks", checks.refresh)


@shared_task(bind=True, ignore_result=True)
def watch_host_status(self):
    """Email the owner when the hosting company announces maintenance on this kind of server (auctions/host_status.py)."""
    from auctions import host_status

    _locked("lock:watch_host_status", host_status.watch)


@shared_task(bind=True, ignore_result=True)
def agent_checks_github(self):
    """The agent checks that read GitHub: red CI nobody owns, the rolling PR, open issues. Hourly."""
    from auctions import agent_checks as checks

    _locked("lock:agent_checks_github", checks.refresh_github)
