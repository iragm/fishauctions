"""Forms on a club's website (``SiteForm``): building one for a visitor, taking what they send, and forgetting it.

Every form asks a name and an email, then the club's own questions (``SiteFormField``). What happens to an
answer depends on the form's kind:

- contact and other: kept, and emailed to the club.
- join: only while the club takes new members here (``Club.allow_joining``), and every question is
  optional. Someone signed in joins with the one click; anyone else gets one email with a link, and
  following it makes (or finds) their account, signs them in and joins them (``finish_join``). Either
  way the view then sends them to pay dues if the club charges them.
- event sign-up: kept, emailed to the club, for up to ``MAX_PEOPLE`` people under one email, each taking a
  place, refused once ``capacity`` is reached; with a ``price`` (each) it opens an invoice the view sends
  them to pay.
- mailing list: kept once per address. The address gets one email asking it to confirm; once it does,
  it joins the club's Mailchimp or Brevo list (``confirm``, ``add_to_list``) if the club has one.

Nothing else is ever emailed to the address a visitor typed, and the confirmation carries nothing the
visitor wrote, so a form can't be used to send mail to strangers.
Answers are deleted ``KEEP_DAYS`` after they arrive (``purge_old``, daily).
"""

from __future__ import annotations

import datetime
import logging
from email.utils import parseaddr

from django import forms
from django.conf import settings
from django.core.cache import cache
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

logger = logging.getLogger(__name__)

KEEP_DAYS = 730
#: Sends one address may make to one site in an hour, before the form asks them to wait.
SENDS_PER_HOUR = 10
MAX_CHOICES = 50
MAX_NOTIFY = 5
#: The most people one event sign-up can be for.
MAX_PEOPLE = 10
#: Minutes an unpaid event sign-up holds its place while the person pays.
HOLD_MINUTES = 30
HONEYPOT = "website_address"
CONFIRM_SALT = "site-mailing-confirm"
CONFIRM_DAYS = 14
#: A join link signs somebody in, so it is salted apart from mailing-list links and lives an hour.
JOIN_SALT = "site-join-confirm"
JOIN_LINK_SECONDS = 3600
CONFIRMS_PER_DAY = 100
LIST_TAG = "Website sign-up"


def choices_of(field) -> list[str]:
    """A pick-one or pick-any question's options, one per line in ``choices``."""
    seen = []
    for line in (field.choices or "").splitlines():
        line = line.strip()
        if line and line not in seen:
            seen.append(line)
    return seen[:MAX_CHOICES]


def _key(field) -> str:
    return f"q{field.pk}"


def _django_field(field):
    common = {"label": field.label, "required": field.required, "help_text": field.help}
    if field.kind == "long":
        return forms.CharField(max_length=5000, widget=forms.Textarea(attrs={"rows": 4}), **common)
    if field.kind == "phone":
        return forms.CharField(max_length=40, widget=forms.TextInput(attrs={"type": "tel"}), **common)
    if field.kind == "number":
        return forms.DecimalField(max_digits=12, decimal_places=2, **common)
    if field.kind == "date":
        return forms.DateField(widget=forms.DateInput(attrs={"type": "date"}), **common)
    if field.kind == "choice":
        options = [(option, option) for option in choices_of(field)]
        return forms.ChoiceField(choices=[("", "")] + options, **common)
    if field.kind == "choices":
        options = [(option, option) for option in choices_of(field)]
        return forms.MultipleChoiceField(choices=options, widget=forms.CheckboxSelectMultiple, **common)
    if field.kind == "checkbox":
        return forms.BooleanField(**common)
    return forms.CharField(max_length=500, **common)


class VisitorForm(forms.Form):
    """The form a visitor fills in. Built per ``SiteForm`` by ``build``."""

    name = forms.CharField(max_length=200)
    email = forms.EmailField(max_length=255)

    def __init__(self, *args, site_form, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.site_form = site_form
        if site_form.kind == site_form.KIND_JOIN and user is not None and user.is_authenticated:
            # Joining is done as the account, so its email is the one that counts, and its name if it has one.
            del self.fields["email"]
            if user.get_full_name().strip():
                del self.fields["name"]
        self.questions = list(site_form.fields.all())
        joining = site_form.kind == site_form.KIND_JOIN
        if site_form.kind == site_form.KIND_EVENT:
            self.fields["people"] = forms.IntegerField(
                label="How many people", min_value=1, max_value=MAX_PEOPLE, initial=1, required=False
            )
        for question in self.questions:
            self.fields[_key(question)] = _django_field(question)
            if joining:
                # Joining is an email confirmed, or one click: the club's questions never stand in the way.
                self.fields[_key(question)].required = False
        if joining and "name" in self.fields:
            self.fields["name"].required = False
        # Left empty by people; filled in by most bots.
        self.fields[HONEYPOT] = forms.CharField(required=False, label="Leave this empty")

    @property
    def is_spam(self) -> bool:
        return bool(self.is_bound and (self.data.get(HONEYPOT) or "").strip())

    def answers(self) -> list[dict]:
        """``[{"label", "value"}]``, in question order, every value a string."""
        rows = []
        for question in self.questions:
            value = self.cleaned_data.get(_key(question))
            if isinstance(value, list):
                value = ", ".join(value)
            elif isinstance(value, bool):
                value = "Yes" if value else "No"
            elif value is None:
                value = ""
            rows.append({"label": question.label, "value": str(value)})
        return rows


def build(site_form, data=None, user=None) -> VisitorForm:
    initial = {}
    if user is not None and user.is_authenticated:
        initial = {"name": user.get_full_name().strip(), "email": user.email}
    return VisitorForm(data, site_form=site_form, user=user, initial=initial)


def club_addresses(club) -> set[str]:
    """Addresses a form may email: the club's own contact address and its current members' addresses.

    A form's answers go to the club, never to an address someone outside it typed in.
    """
    from .models import ClubMember

    found = {address.lower() for address in (club.contact_email, club.contact_routing_email) if address}
    members = ClubMember.objects.filter(club=club, is_deleted=False)
    for email, account_email in members.values_list("email", "user__email"):
        found.update(address.lower() for address in (email, account_email) if address)
    return found


def notify_addresses(site_form) -> list[str]:
    """Who hears about a new answer: the form's own addresses still at the club, else its contact address."""
    club = site_form.site.club
    allowed = club_addresses(club)
    found = []
    for raw in (site_form.notify or "").replace(";", ",").split(","):
        raw = raw.strip()
        if raw.lower() in allowed and raw.lower() not in (address.lower() for address in found):
            found.append(raw)
    if found:
        return found[:MAX_NOTIFY]
    fallback = club.contact_routing_email or club.contact_email
    return [fallback] if fallback else []


def clean_notify(raw: str, club) -> tuple[str, str]:
    """``(addresses, problem)`` for the notify box: the club's own addresses, comma-separated, or blank."""
    allowed = club_addresses(club)
    good = []
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            validate_email(part)
        except forms.ValidationError:
            return "", f"“{part}” isn't an email address."
        if part.lower() not in allowed:
            return "", f"“{part}” isn't a member's address or the club's contact address."
        good.append(part)
    if len(good) > MAX_NOTIFY:
        return "", f"At most {MAX_NOTIFY} addresses."
    return ", ".join(good), ""


def too_many(site, address: str) -> bool:
    """Counts a send from ``address`` and says whether it's over ``SENDS_PER_HOUR`` for this site."""
    key = f"site-form-sends:{site.pk}:{address}"
    cache.add(key, 0, 3600)
    try:
        count = cache.incr(key)
    except ValueError:
        cache.set(key, 1, 3600)
        count = 1
    return count > SENDS_PER_HOUR


def holding_places(site_form):
    """Sign-ups that take a place: paid, free, or waiting less than ``HOLD_MINUTES`` for payment."""
    from django.db.models import Q

    fresh = timezone.now() - datetime.timedelta(minutes=HOLD_MINUTES)
    return site_form.submissions.filter(Q(invoice__isnull=True) | Q(invoice__status="PAID") | Q(created_on__gte=fresh))


def spaces_left(site_form):
    """Places left on an event sign-up, or ``None`` with no limit. An unpaid place frees up after a while."""
    if not site_form.capacity:
        return None
    return max(site_form.capacity - people_signed_up(site_form), 0)


def people_signed_up(site_form) -> int:
    """How many people an event's sign-ups are for, counted as ``spaces_left`` counts them: the sign-ups
    holding places, so an abandoned unpaid one isn't."""
    from django.db.models import Sum

    return holding_places(site_form).aggregate(people=Sum("people"))["people"] or 0


def takes_payment(club) -> bool:
    """Whether a price on an event sign-up can be paid online, by the same rules as the invoice's pay buttons:
    without them, it's paid at the event.
    """
    paypal = bool(settings.PAYPAL_CLIENT_ID and settings.PAYPAL_SECRET) or club.uses_own_paypal_credentials
    if paypal and (club.uses_site_paypal or club.uses_own_paypal_credentials):
        return True
    seller = club.effective_paypal_seller
    if paypal and seller and seller.paypal_merchant_id and seller.user.userdata.is_trusted:
        return True
    square = getattr(settings, "SQUARE_APPLICATION_ID", None) and getattr(settings, "SQUARE_CLIENT_SECRET", None)
    seller = club.effective_square_seller
    return bool(square and seller and seller.square_merchant_id and seller.user.userdata.is_trusted)


def warnings(site_form) -> list[tuple[str, str, str]]:
    """``(sentence, url name, link text)`` for each setting elsewhere that stops this form doing its job."""
    club = site_form.site.club
    found = []
    if site_form.kind == site_form.KIND_JOIN and not club.allow_joining:
        found.append(
            ("Joining is turned off for this club, so this form turns everyone away.", "club_edit", "Turn it on")
        )
    if site_form.kind == site_form.KIND_MAILING and not (club.mailchimp_connected or club.brevo_connected):
        found.append(("Sign-ups stay under Answers until Mailchimp or Brevo is connected.", "club_setup", "Setup"))
    return found


class Refused(ValueError):
    """An answer this form won't take, with the sentence to show."""


def submit(site_form, visitor: VisitorForm, user=None):
    """Keep a valid visitor form's answer and do what its kind does. Returns the ``SiteFormSubmission``.

    Raises ``Refused`` for a closed or full form, or a join by someone not signed in or not allowed to.
    """
    from .models import ClubMember, Invoice, InvoiceAdjustment, SiteForm, SiteFormSubmission

    user = user if user is not None and user.is_authenticated else None
    data = visitor.cleaned_data
    email = (data.get("email") or (user.email if user else "")).strip()
    name = (data.get("name") or (user.get_full_name() or user.username if user else "")).strip()
    people = data.get("people") or 1
    with transaction.atomic():
        # Locked, so two people can't take the last place.
        site_form = SiteForm.objects.select_for_update().select_related("site__club").get(pk=site_form.pk)
        club = site_form.site.club
        if not site_form.is_open:
            msg = "This form is closed."
            raise Refused(msg)
        if site_form.kind == SiteForm.KIND_EVENT and holding_places(site_form).filter(email__iexact=email).exists():
            msg = "That email is already signed up. To change how many people are coming, ask the club."
            raise Refused(msg)
        left = spaces_left(site_form) if site_form.kind == SiteForm.KIND_EVENT else None
        if left == 0:
            msg = "It's full."
            raise Refused(msg)
        if left is not None and people > left:
            msg = f"Only {left} place{'s' if left != 1 else ''} left."
            raise Refused(msg)
        emailed = site_form.kind == SiteForm.KIND_MAILING or (site_form.kind == SiteForm.KIND_JOIN and user is None)
        if site_form.kind == SiteForm.KIND_JOIN and user is None and not club.allow_joining:
            msg = "This club isn't taking new members here right now."
            raise Refused(msg)
        if emailed:
            if _confirms_sent(site_form.site, site_form.kind) >= CONFIRMS_PER_DAY:
                msg = "Sign-ups are paused for today. Try again tomorrow."
                raise Refused(msg)
            existing = site_form.submissions.filter(email__iexact=email)
            if site_form.kind == SiteForm.KIND_JOIN:
                existing = existing.filter(confirmed_on__isnull=True, member__isnull=True)
            existing = existing.first()
            if existing:
                # Asked again: send the link again, at most once a day for one address.
                if not existing.confirmed_on and cache.add(
                    f"site-confirm-again:{existing.pk}:{existing.created_on.timestamp()}", 1, 86400
                ):
                    transaction.on_commit(lambda: _ask_to_confirm(existing.pk))
                return existing
        member = None
        joined_now = False
        if site_form.kind == SiteForm.KIND_JOIN and user is not None:
            member, joined_now = _add_member(club, user, name)
        elif site_form.kind != SiteForm.KIND_JOIN and user is not None:
            member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
        invoice = None
        if site_form.kind == SiteForm.KIND_EVENT and site_form.price and takes_payment(club):
            # The memo names the payer for the club, whatever happens to the answer later.
            invoice = Invoice.objects.create(
                club=club, buyer=user, status="UNPAID", renewal_needed=False, memo=f"{name} <{email}>"[:500]
            )
            notes = site_form.title if people == 1 else f"{site_form.title[:130]} ({people} people)"
            InvoiceAdjustment.objects.create(
                invoice=invoice, adjustment_type="ADD", amount=site_form.price * people, notes=notes[:150]
            )
            invoice.recalculate()
        submission = SiteFormSubmission.objects.create(
            form=site_form,
            user=user,
            name=name,
            email=email,
            answers=visitor.answers(),
            people=people,
            member=member,
            invoice=invoice,
        )
        if emailed:
            transaction.on_commit(lambda: _ask_to_confirm(submission.pk))
        elif site_form.kind != SiteForm.KIND_JOIN or joined_now:
            # A member sending the join form again has joined already: the club has heard.
            transaction.on_commit(lambda: _tell_the_club(submission.pk))
    return submission


def _add_member(club, user, name):
    """``(member, joined_now)``: the account's row in the club, made now if there wasn't one.

    Raises ``Refused`` for a newcomer while the club takes no new members here.
    """
    from .models import Club, ClubHistory, ClubMember

    club = Club.objects.select_for_update().get(pk=club.pk)
    member = ClubMember.objects.filter(club=club, user=user, is_deleted=False).first()
    if member is not None:
        return member, False
    if not club.allow_joining:
        msg = "This club isn't taking new members here right now."
        raise Refused(msg)
    member = ClubMember.objects.create(
        club=club,
        user=user,
        name=name or user.get_full_name().strip() or user.username,
        email=user.email,
        source="website",
        admin_edited=False,
    )
    ClubHistory.objects.create(
        club=club,
        user=user,
        action=f"{member.name} joined the club on its website",
        applies_to="MEMBERS",
        member=member,
    )
    return member, True


def finish_join(request, submission):
    """A join link followed: the account for its address (found, or made now), signed in on this site and
    now a member of the club.

    Returns the account, or None when the address belongs to nobody who can sign in with it and can't be
    given a new account (``login_code`` decides, as it does for an emailed sign-in code).
    """
    from . import login_code
    from .models import SiteFormSubmission

    email = submission.email
    user = login_code.resolve_code_account(request, email, user=login_code.account_for_code(email), new_account=True)
    if user is None:
        return None
    if request.user.is_authenticated and request.user.pk != user.pk:
        # Never swap the account a browser is signed in to (the view checks first, too).
        return None
    # The link proved the inbox, as a sign-in code would.
    from allauth.account.models import EmailAddress

    EmailAddress.objects.filter(user=user, email__iexact=email).update(verified=True)
    if submission.name and not user.get_full_name().strip():
        first, _, last = submission.name.strip().partition(" ")
        user.first_name, user.last_name = first[:30], last.strip()[:150]
        user.save(update_fields=["first_name", "last_name"])
    # Signed in first: that links the club's own rows for this address (``signals.on_sign_in``), so a
    # member the club typed in by hand is found below rather than made twice.
    from django.contrib.auth import login

    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    with transaction.atomic():
        try:
            member, joined_now = _add_member(submission.form.site.club, user, submission.name)
        except Refused:
            # Joining was turned off since the link went out: signed in, not joined.
            return user
        SiteFormSubmission.objects.filter(pk=submission.pk).update(user=user, member=member)
        if joined_now:
            transaction.on_commit(lambda: _tell_the_club(submission.pk))
    return user


def _confirms_key(site, kind="mailing") -> str:
    # Joins count apart from mailing-list sign-ups, so a bot filling one can't shut the other.
    return f"site-confirm-sends:{site.pk}:{site.subdomain}:{kind}:{timezone.now().date()}"


def _confirms_sent(site, kind="mailing") -> int:
    return int(cache.get(_confirms_key(site, kind)) or 0)


def confirm_token(submission) -> str:
    from django.core import signing

    return signing.dumps(submission.pk, salt=JOIN_SALT if submission.form.kind == "join" else CONFIRM_SALT)


def _ask_to_confirm(submission_pk: int) -> None:
    """The one email a mailing-list sign-up, or a join by someone signed out, sends to the address typed:
    a link, and the club's name."""
    from django.urls import reverse
    from post_office import mail

    from . import club_sites
    from .email_routing import sender_with_display_name
    from .models import SiteFormSubmission

    submission = SiteFormSubmission.objects.select_related("form__site__club").filter(pk=submission_pk).first()
    if submission is None or submission.confirmed_on:
        return
    site = submission.form.site
    club = site.club
    # A ceiling on what one site's forms can send to typed-in addresses, whatever a bot does.
    key = _confirms_key(site, submission.form.kind)
    cache.add(key, 0, 86400)
    if cache.incr(key) > CONFIRMS_PER_DAY:
        logger.warning("Website %s hit its daily mailing-list confirmation limit", site.pk)
        return
    path = reverse("club_site_confirm", kwargs={"token": confirm_token(submission)}, urlconf="auctions.club_site_urls")
    if submission.form.kind == "join":
        # It signs somebody in, so only on the address this site always answers for (``signs_in_here``).
        scheme = "http" if settings.DEBUG else "https"
        link = f"{scheme}://{site.subdomain}.{club_sites.site_domain()}{path}"
    else:
        link = club_sites.site_url(site).rstrip("/") + path
    if submission.form.kind == "join":
        subject = f"Join {club.name}"
        message = f"To finish joining {club.name}, open this link within an hour:\n\n{link}\n\nIf you didn't ask, ignore this."
    else:
        subject = f"Confirm {club.name} emails"
        message = f"Confirm you'd like emails from {club.name}:\n\n{link}\n\nIf you didn't ask, ignore this."
    try:
        mail.send(
            [submission.email],
            sender_with_display_name(club.name, parseaddr(settings.DEFAULT_FROM_EMAIL)[1]),
            subject=subject[:200],
            message=message,
        )
    except Exception:
        logger.exception("Could not queue the mailing-list confirmation for submission %s", submission_pk)


def link_for(token: str):
    """The sign-up a confirmation link names, without using the link up; or None for a bad or old one."""
    from django.core import signing

    from .models import SiteFormSubmission

    for salt, seconds, kind in (
        (JOIN_SALT, JOIN_LINK_SECONDS, "join"),
        (CONFIRM_SALT, CONFIRM_DAYS * 86400, "mailing"),
    ):
        try:
            pk = signing.loads(token or "", salt=salt, max_age=seconds)
        except signing.BadSignature:
            continue
        return SiteFormSubmission.objects.select_related("form__site__club").filter(pk=pk, form__kind=kind).first()
    return None


def confirm(token: str):
    """The sign-up a confirmation link names, now confirmed and on its way to the club's list; or None.

    A join link (its own salt, an hour's life) is good once: ``submission.confirmed_now`` says whether
    this was the click that used it, and only that click may sign anybody in.
    """
    from .models import SiteFormSubmission

    submission = link_for(token)
    if submission is None:
        return None
    pk = submission.pk
    submission.confirmed_now = False
    if not submission.confirmed_on:
        updated = SiteFormSubmission.objects.filter(pk=pk, confirmed_on__isnull=True).update(
            confirmed_on=timezone.now()
        )
        if updated and submission.form.kind == "mailing":
            from .tasks import add_site_signup_to_list

            transaction.on_commit(lambda: add_site_signup_to_list.delay(pk))
        submission.refresh_from_db()
        submission.confirmed_now = bool(updated)
    return submission


def add_to_list(submission) -> str:
    """Put a confirmed sign-up on the club's Mailchimp audience or Brevo list. Returns where it went.

    Someone already on the list keeps their status there: an address that unsubscribed stays unsubscribed.
    """
    from . import brevo, mailchimp
    from .models import ClubMember

    if not submission.confirmed_on:
        return ""
    club = submission.form.site.club
    # A member who asked the club not to write keeps that, whatever a form says later.
    opted_out = ClubMember.objects.filter(
        club=club,
        email__iexact=submission.email,
        is_deleted=False,
        contact_status__in=("non_essential", "do_not_contact"),
    )
    if opted_out.exists():
        return ""
    first, _, last = (submission.name or "").strip().partition(" ")
    names = {key: value[:100] for key, value in (("FNAME", first), ("LNAME", last.strip())) if value}
    if club.mailchimp_connected:
        client = mailchimp.get_client(club)
        if client:
            from mailchimp_marketing.api_client import ApiClientError

            list_id = club.mailchimp_audience_id
            digest = mailchimp.subscriber_hash(submission.email)
            try:
                client.lists.get_list_member(list_id, digest)
                known = True
            except ApiClientError as exc:
                if getattr(exc, "status_code", None) != 404:
                    raise
                known = False
            body = {"email_address": submission.email, "status_if_new": "subscribed"}
            if not known and names:
                # Someone already on the list keeps their status and the name the club has for them.
                body["merge_fields"] = names
            client.lists.set_list_member(list_id, digest, body)
            client.lists.update_list_member_tags(list_id, digest, {"tags": [{"name": LIST_TAG, "status": "active"}]})
            return "mailchimp"
    if club.brevo_connected:
        client = brevo.get_client(club)
        if client:
            list_id = int(club.brevo_list_id)
            attributes = {{"FNAME": "FIRSTNAME", "LNAME": "LASTNAME"}[key]: value for key, value in names.items()}
            body = {"email": submission.email, "attributes": attributes, "listIds": [list_id], "updateEnabled": False}
            try:
                client.request("POST", "/contacts", json_body=body)
            except brevo.BrevoApiError as exc:
                if exc.status_code != 400:
                    raise
                # Already a contact: onto the list, keeping its name and any block it has.
                client.request(
                    "POST", f"/contacts/lists/{list_id}/contacts/add", json_body={"emails": [submission.email]}
                )
            return "brevo"
    return ""


def _tell_the_club(submission_pk: int) -> None:
    from post_office import mail

    from .email_routing import sender_with_display_name
    from .models import SiteFormSubmission

    submission = SiteFormSubmission.objects.select_related("form__site__club").filter(pk=submission_pk).first()
    if submission is None:
        return
    site_form = submission.form
    to = notify_addresses(site_form)
    if not to:
        return
    lines = [f"Name: {submission.name}", f"Email: {submission.email}"]
    if site_form.kind == site_form.KIND_JOIN and submission.member_id:
        lines.append("Joined: on the club's member list now.")
    if site_form.kind == site_form.KIND_EVENT:
        lines.append(f"People: {submission.people}")
    lines += [f"{row['label']}: {row['value']}" for row in submission.answers]
    if submission.invoice_id:
        lines.append("Payment: asked for online; the form's answers page shows when it's paid.")
    elif site_form.kind == site_form.KIND_EVENT and site_form.price:
        lines.append(f"Payment: ${site_form.price * submission.people}, to pay at the event.")
    try:
        mail.send(
            to,
            sender_with_display_name(site_form.site.club.name, parseaddr(settings.DEFAULT_FROM_EMAIL)[1]),
            subject=f"{site_form.title}: {submission.name}"[:200],
            message="\n".join(lines),
            headers={"Reply-To": submission.email},
        )
    except Exception:
        logger.exception("Could not queue the website form email for submission %s", submission_pk)


def paid_label(submission) -> str:
    invoice = submission.invoice
    if invoice is None:
        return ""
    return "Paid" if invoice.status == "PAID" else "Not paid"


def purge_old(now=None) -> int:
    """Delete answers older than ``KEEP_DAYS``. Returns how many went."""
    from .models import SiteFormSubmission

    cutoff = (now or timezone.now()) - datetime.timedelta(days=KEEP_DAYS)
    deleted, _ = SiteFormSubmission.objects.filter(created_on__lt=cutoff).delete()
    return deleted
