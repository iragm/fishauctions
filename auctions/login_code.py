"""Sign in with an emailed code: no password, no username, and the code is the verification.

allauth's own login-by-code (``ACCOUNT_LOGIN_BY_CODE_ENABLED``) signs in an account that already
exists. This module adds the one thing it won't do, and closes two holes it leaves open here:

- **An address with no account gets a code too.** The account is created only when the right code
  comes back, never when it is asked for, so a stranger typing addresses creates nothing.
  ``models.account_for_email`` links rows to any active account with no verification check, so an
  account made at request time would collect somebody's invoices before they proved the inbox.
  Signing in then runs ``signals.on_sign_in`` like any other route, which claims every AuctionTOS
  and ClubMember row a club wrote for that address.
- **A squatter's way back in dies.** Anyone can sign up with somebody else's address and a password
  (or a Facebook login that brought no address); the account waits, unverified, and can never sign
  in. A code sign-in verifies that address, which would let the stranger's password or social login
  into the real owner's account and its club rows. So an unverified account that has never signed in
  loses both first (the app's Google sign-in strips the password on the same grounds, ``mobile/views.py``). One that has signed
  in before belongs to whoever used it, and keeps its password: an old admin account with no address
  row must not lose the password it uses at ``/admin/``.
- **An unverified second address doesn't count.** allauth would sign into an account that merely
  listed the address, unverified, beside its own. Here such an address belongs to nobody yet.

**One code at a time.** Asking again (Email the code again, or the same address in the email box
again in the same browser) while a code is still out mails that same code, its wrong tries and
resends still counted, so whichever of the look-alike emails somebody opens works. One code lives at
most :data:`CODE_MAX_LIFE` from its first email, however often it is asked for. A code this browser
was sent earlier for the same address, and that no longer works, is told apart from a mistyped one:
"expired, request a new code" rather than "incorrect", and it costs no try, since only the inbox's
owner has it. Only hashes of those codes are kept.
**The email carries a link too** (Ira, 2026-12-14), for whoever would rather tap than type. It opens
a page with one Sign in button, never a sign-in on the visit itself, because mail scanners open every
link in a message. It signs in whichever browser opens it (a phone's mail app often opens another
browser than the one that asked), once, within ten minutes of its last email; a new code makes a new
link, and the code used first ends it.
It is a random token in the cache naming the address and account, not the code. The app's mails have
no link: a tap would sign in a browser, not the app.

Dashes, spaces and capitals never mattered: allauth compares codes with all of them taken out.

Accounts made here get the same email settings as any other new account (Ira, 2026-11-26), take
their name from the newest club-added row for the address, and get ``member`` plus digits as a
username rather than anything a club typed.
A bounce doesn't block a code: the person is asking for this mail, and a sign-in clears it. Two confirms at
once for the same new address (a double tap) share one account, through a database lock.

The views replace allauth's at the same two paths and names (``fishauctions/urls.py`` lists them
first), so every ``{% url %}`` and allauth redirect lands here. The app signs in the same way through
:func:`start_app_code` and :func:`finish_app_code` (``/api/mobile/auth/code/``): it keeps no
session, so the pending code lives in the cache under a random challenge instead.
"""

from allauth.account.adapter import get_adapter
from allauth.account.forms import RequestLoginCodeForm
from allauth.account.internal.decorators import login_stage_required
from allauth.account.internal.flows.login_by_code import LoginCodeVerificationProcess
from allauth.account.internal.userkit import user_id_to_str
from allauth.account.models import EmailAddress, Login
from allauth.account.stages import LoginByCodeStage, LoginStageController
from allauth.account.views import ConfirmLoginCodeView, RequestLoginCodeView
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.cache import never_cache
from django_recaptcha.fields import ReCaptchaField
from django_recaptcha.widgets import ReCaptchaV2Invisible

NEW_ACCOUNT_KEY = "fa_new_account"
APP_CODE_CACHE_PREFIX = "app_login_code:"
#: Hashes of (address, code) this browser has been sent, newest last, to recognise an old code typed.
ISSUED_SESSION_KEY = "fa_login_codes_sent"
ISSUED_KEPT = 5
#: Set on every request for a code, mailed or not, so "expired" says nothing about which addresses
#: have accounts (an inactive one gets no code, and so no hash).
ASKED_SESSION_KEY = "fa_login_code_asked"
EXPIRED_MESSAGE = "That code has expired. Request a new code."
#: However often it is mailed again, one code stops being reused this long after its first email.
CODE_MAX_LIFE = 30 * 60
ISSUED_AT_KEY = "fa_issued_at"
LINK_KEY = "fa_link"
NEXT_KEY = "fa_next"
LINK_CACHE_PREFIX = "login_code_link:"
LINK_EXPIRED_MESSAGE = "That link has expired. Request a new code."


def _code_hash(email, code):
    import hashlib

    from allauth.core.internal.cryptokit import normalize_user_code

    return hashlib.sha256(f"{(email or '').lower()}\n{normalize_user_code(code or '')}".encode()).hexdigest()


def remember_sent_code(request, email, code):
    sent = list(request.session.get(ISSUED_SESSION_KEY) or [])
    sent.append(_code_hash(email, code))
    request.session[ISSUED_SESSION_KEY] = sent[-ISSUED_KEPT:]


def was_sent_here(request, email, code):
    """Whether *code* is one this browser was sent for *email* (and that has since stopped working)."""
    import secrets

    from allauth.core.internal.cryptokit import normalize_user_code

    if not normalize_user_code(code or ""):
        return False
    typed = _code_hash(email, code)
    return any(secrets.compare_digest(typed, sent) for sent in request.session.get(ISSUED_SESSION_KEY) or [])


def forget_sent_codes(request):
    request.session.pop(ISSUED_SESSION_KEY, None)
    request.session.pop(ASKED_SESSION_KEY, None)


def _pending_code_state(request, *, user, email):
    """The code still out to *email* in this browser, as state to carry into a new request, or {}."""
    from allauth.account.internal.stagekit import unstash_login

    login = unstash_login(request, peek=True)
    if login is None or not email:
        return {}
    data = (login.state.get("stages") or {}).get(LoginByCodeStage.key, {}).get("data") or {}
    carried = _carry(data, user=user, email=email)
    if data.get(LINK_KEY) and LINK_KEY not in carried:
        # Its code is not carried on, so neither is its link.
        from django.core.cache import cache

        cache.delete(_link_key(data[LINK_KEY]))
    return carried


def _carry(data, *, user, email):
    from django.conf import settings

    if not data.get("code") or (data.get("email") or "").lower() != email.lower():
        return {}
    if data.get("user_id") != (user_id_to_str(user) if user else None):
        return {}
    import time

    now = time.time()
    if now - data.get("at", 0) > settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT:
        return {}
    if now - data.get(ISSUED_AT_KEY, 0) > CODE_MAX_LIFE:
        return {}
    if data.get("failed_attempts", 0) >= settings.ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS:
        return {}
    carried = {
        "code": data["code"],
        ISSUED_AT_KEY: data[ISSUED_AT_KEY],
        "failed_attempts": data.get("failed_attempts", 0),
        "resend_count": data.get("resend_count", 0),
    }
    if data.get(LINK_KEY):
        carried[LINK_KEY] = data[LINK_KEY]
    if data.get(NEW_ACCOUNT_KEY):
        carried[NEW_ACCOUNT_KEY] = True
    return carried


def _email_lock(email):
    """A MariaDB named lock on *email*, held until released or the connection ends."""
    from contextlib import contextmanager

    from django.db import connection

    @contextmanager
    def held():
        name = f"login_code:{email.lower()}"[:64]
        with connection.cursor() as cursor:
            cursor.execute("SELECT GET_LOCK(%s, 10)", [name])
            acquired = cursor.fetchone()[0] == 1
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT RELEASE_LOCK(%s)", [name])

    return held()


def address_is_free(email):
    """No account, active or not, has *email* as its own or as a verified extra address."""
    if User.objects.filter(email__iexact=email).exists():
        return False
    return not EmailAddress.objects.filter(email__iexact=email, verified=True).exists()


def counts_for(user, email):
    """Whether *email* signs in to *user*: their own address, or an extra one they verified."""
    if not user.is_active:
        return False
    if (user.email or "").lower() == email.lower():
        return True
    return EmailAddress.objects.filter(user=user, email__iexact=email, verified=True).exists()


def account_for_code(email):
    """The account a code for *email* signs in to, or None: verified matches first."""
    from allauth.account.internal.userkit import filter_users_by_email

    users = filter_users_by_email(email, is_active=True, prefer_verified=True, for_login=True)
    verified = set(EmailAddress.objects.filter(email__iexact=email, verified=True).values_list("user_id", flat=True))
    users.sort(key=lambda u: (u.pk not in verified, u.pk))
    return next((u for u in users if counts_for(u, email)), None)


def _name_from_club_rows(email):
    """The newest name a club typed for *email*, as (first, last)."""
    from auctions.models import AuctionTOS, ClubMember

    candidates = []
    tos = (
        AuctionTOS.objects.filter(email__iexact=email, user__isnull=True)
        .exclude(name__isnull=True)
        .exclude(name="")
        .order_by("-createdon")
        .first()
    )
    if tos:
        candidates.append((tos.createdon, tos.name))
    member = (
        ClubMember.objects.filter(email__iexact=email, user__isnull=True, is_deleted=False)
        .exclude(name="")
        .order_by("-createdon")
        .first()
    )
    if member:
        candidates.append((member.createdon, member.name))
    if not candidates:
        return "", ""
    from auctions.signals import usable_typed_name

    name = usable_typed_name(max(candidates, key=lambda c: c[0])[1])
    if not name:
        return "", ""
    first, _, last = name.partition(" ")
    return first[:30], last.strip()[:150]


@transaction.atomic
def create_account(request, email):
    """A new account for *email*: verified, passwordless, named from the club's rows if any."""
    adapter = get_adapter(request)
    user = adapter.new_user(request)
    user.email = email
    user.first_name, user.last_name = _name_from_club_rows(email)
    # Public on bids and chat, so nothing the person didn't choose; they can change it.
    user.set_unusable_password()
    for _ in range(5):
        # Every new account starts from the same base name, so two at once can pick the same one.
        user.username = adapter.generate_unique_username(["member"])
        try:
            with transaction.atomic():
                user.save()
            break
        except IntegrityError:
            user.pk = None
    else:
        msg = "no free member username"
        raise IntegrityError(msg)
    # An unverified copy of the address on someone else's account is a squatter's; it goes.
    EmailAddress.objects.filter(email__iexact=email, verified=False).exclude(user=user).delete()
    EmailAddress.objects.create(user=user, email=email, primary=True, verified=True)
    return user


def prepare_existing_account(user, email):
    """Before a code verifies *email* on *user*: shut out a squatter, and make sure allauth has an
    address row to verify (older accounts can lack one)."""
    from allauth.socialaccount.models import SocialAccount

    address = EmailAddress.objects.filter(user=user, email__iexact=email).first()
    if address is None:
        address = EmailAddress.objects.create(
            user=user, email=email, primary=not user.emailaddress_set.filter(primary=True).exists()
        )
    if address.verified or user.last_login is not None:
        return
    # Unverified and never signed in: whatever credential it holds, the inbox's owner didn't set.
    SocialAccount.objects.filter(user=user).delete()
    if user.has_usable_password():
        user.set_unusable_password()
        user.save(update_fields=["password"])


def resolve_code_account(request, email, *, user=None, new_account=False):
    """The account a correct code for *email* signs in to, made now if it was promised; None to refuse.

    *user* is the account found when the code was asked for, re-checked here: it may have changed its
    address or been closed since.
    """
    if user is None:
        if not new_account:
            return None
        with _email_lock(email) as locked:
            if not locked:
                return None
            # An account may have got this address while the code was out (or a double tap made it).
            user = create_account(request, email) if address_is_free(email) else account_for_code(email)
    elif not counts_for(user, email):
        user = None
    if user is not None:
        prepare_existing_account(user, email)
    return user


def send_code_mail(request, email, code, link=None):
    context = {"request": request, "code": code}
    if link:
        context["link"] = link
    get_adapter().send_mail("account/email/login_code", email, context)


def _link_key(token):
    return LINK_CACHE_PREFIX + token


def _session_hash(request):
    import hashlib

    if not request.session.session_key:
        request.session.save()
    return hashlib.sha256((request.session.session_key or "").encode()).hexdigest()


def masked_email(email):
    """``t***@example.com``: enough for the owner to know it, not enough to learn it from a link."""
    local, _, domain = (email or "").partition("@")
    return f"{local[:1]}***@{domain}" if domain else "***"


def start_app_code(request, email):
    """Email a code for the app, and return the challenge the app sends back with it.

    The same answer for every address, so nobody learns which have accounts. ``None`` when allauth's
    request limits say no.
    """
    import secrets

    from allauth.core import ratelimit
    from django.core.cache import cache

    if not ratelimit.consume(request, action="request_login_code", key=email.lower()):
        return None
    challenge = secrets.token_urlsafe(32)
    user = account_for_code(email)
    pending = {"email": email, "user_id": user.pk if user else None, "code": ""}
    if user is not None or address_is_free(email):
        pending["code"] = get_adapter().generate_login_code()
        send_code_mail(request, email, pending["code"])
    from django.conf import settings

    cache.set(APP_CODE_CACHE_PREFIX + challenge, pending, settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT)
    return challenge


def finish_app_code(request, challenge, code):
    """The account signed in by *code* for *challenge*, or None. Three wrong tries end the challenge."""
    from allauth.account.internal.flows.email_verification import verify_email_indirectly
    from allauth.core.internal.cryptokit import compare_user_code
    from django.conf import settings
    from django.core.cache import cache

    key = APP_CODE_CACHE_PREFIX + (challenge or "")
    pending = cache.get(key) if challenge else None
    if not pending:
        return None
    # Counted atomically and before the check, so guesses sent all at once still get three between them.
    tries_key = key + ":tries"
    cache.add(tries_key, 0, settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT)
    if cache.incr(tries_key) > settings.ACCOUNT_LOGIN_BY_CODE_MAX_ATTEMPTS:
        cache.delete(key)
        return None
    if not compare_user_code(actual=code or "", expected=pending["code"]):
        return None
    if not cache.delete(key):
        # Another request with the same code got there first.
        return None
    email = pending["email"]
    known = User.objects.filter(pk=pending["user_id"]).first() if pending["user_id"] else None
    if pending["user_id"] and known is None:
        return None
    user = resolve_code_account(request, email, user=known, new_account=pending["user_id"] is None)
    if user is None:
        return None
    verify_email_indirectly(request, user, email)
    from auctions.services import clear_email_bounce

    clear_email_bounce(user)
    return user


class CodeSignInProcess(LoginCodeVerificationProcess):
    @classmethod
    def initiate(cls, *, request, user, email=None, phone=None, stage=None):
        # allauth's initiate and resume name their own class; these name ours.
        initial_state = cls.initial_state(user=user, email=email, phone=phone)
        initial_state["initiated_by_user"] = stage is None
        request.session[ASKED_SESSION_KEY] = True
        initial_state[NEXT_KEY] = getattr(request, "_fa_login_next", "")
        if not stage:
            initial_state.update(_pending_code_state(request, user=user, email=email))
            login = Login(user=user, email=email)
            login.state["stages"] = {"current": "login_by_code"}
            stage = LoginByCodeStage(LoginStageController(request, login), request, login)
        stage.state.update(initial_state)
        process = cls(stage=stage)
        process.send()
        process.persist()
        return process

    @classmethod
    def resume(cls, stage):
        return cls(stage=stage).abort_if_invalid()

    def generate_code(self):
        import time

        now = time.time()
        code = self.state.get("code")
        if code and now - self.state.get(ISSUED_AT_KEY, 0) <= CODE_MAX_LIFE:
            # Still out: mail it again, with a fresh ten minutes and the wrong tries it already had.
            # The login holding it gets a fresh start too, or allauth's own timeout ends it early.
            self.state["at"] = now
            self.stage.login.initiated_at = now
            return code
        self.stage.login.initiated_at = now
        self._drop_link()
        code = super().generate_code()
        self.state[ISSUED_AT_KEY] = now
        remember_sent_code(self.request, self.state.get("email"), code)
        return code

    def _drop_link(self):
        from django.core.cache import cache

        token = self.state.pop(LINK_KEY, None)
        if token:
            cache.delete(_link_key(token))

    def sign_in_link(self):
        """The link mailed beside the code: the same one on a resend, live for as long as the code."""
        import secrets

        from django.conf import settings
        from django.core.cache import cache

        from auctions.club_sites import main_site_url

        token = self.state.get(LINK_KEY)
        if not token or cache.get(_link_key(token)) is None:
            # Never brings back a link that was used, ended or ran out: a fresh one instead.
            token = secrets.token_urlsafe(32)
        self.state[LINK_KEY] = token
        entry = {
            "email": self.state.get("email"),
            "user_id": self.state.get("user_id"),
            "new_account": bool(self.state.get(NEW_ACCOUNT_KEY)),
            # Only for the browser that asked: nobody else picks where the inbox's owner lands.
            "next": self.state.get(NEXT_KEY) or "",
            "asked_by": _session_hash(self.request),
        }
        cache.set(_link_key(token), entry, settings.ACCOUNT_LOGIN_BY_CODE_TIMEOUT)
        return main_site_url(reverse("account_login_code_link", args=[token]))

    def send_by_email(self, email, skip_enumeration_mails=False):
        if self.user is None and self.stage.login.signup:
            return super().send_by_email(email, skip_enumeration_mails=skip_enumeration_mails)
        # A code already promised to this address keeps coming on a resend, even if an account took
        # the address since: the confirm step signs in to that account instead.
        if self.user is not None or self.state.get(NEW_ACCOUNT_KEY) or address_is_free(email):
            if self.user is None:
                self.state[NEW_ACCOUNT_KEY] = True
            code = self.generate_code()
            send_code_mail(self.request, email, code, link=self.sign_in_link())
        # Same page either way: nobody learns which addresses have accounts.
        self.add_sent_message({"email": email, "recipient": email})

    def finish(self, redirect_url):
        email = self.state.get("email")
        if not email:
            return self._give_up()
        user = resolve_code_account(
            self.request, email, user=self.user, new_account=bool(self.state.get(NEW_ACCOUNT_KEY))
        )
        if user is None:
            return self._give_up()
        self._user = user
        self.state["user_id"] = user_id_to_str(user)
        self._drop_link()
        response = super().finish(redirect_url)
        forget_sent_codes(self.request)
        from auctions.services import clear_email_bounce

        clear_email_bounce(user)
        return response

    def abort(self):
        # Three wrong tries, or an expired code: its link ends with it.
        self._drop_link()
        super().abort()

    def _give_up(self):
        self.abort()
        return HttpResponseRedirect(reverse("account_request_login_code"))


class CustomRequestLoginCodeForm(RequestLoginCodeForm):
    captcha = ReCaptchaField(widget=ReCaptchaV2Invisible)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from auctions.forms import recaptcha_is_configured

        if not recaptcha_is_configured():
            self.fields.pop("captcha", None)
        self.fields["email"].label = "Email"
        self.fields["email"].widget.attrs.update({"autocomplete": "email", "placeholder": ""})

    def clean_email(self):
        email = super().clean_email()
        if email:
            # allauth takes the first of a set; an address listed, unverified, beside another one
            # doesn't count, so look through them all.
            self._user = account_for_code(email)
        return email


class CodeRequestView(RequestLoginCodeView):
    def _redirect_to_pending_stage(self, request, stage):
        # allauth sends every visit here to the code already out, so an address typed again (or
        # corrected) was never mailed. A posted address goes through: the same one gets the same code.
        if request.method == "POST" and stage.key == LoginByCodeStage.key:
            return None
        return super()._redirect_to_pending_stage(request, stage)

    def get_initial(self):
        initial = super().get_initial()
        uuid = self.request.GET.get("invoice")
        if uuid:
            from auctions.models import Invoice

            invoice = Invoice.objects.filter(no_login_link=uuid).select_related("auctiontos_user").first()
            if invoice and invoice.auctiontos_user and invoice.auctiontos_user.email:
                initial["email"] = invoice.auctiontos_user.email
        return initial

    def form_valid(self, form):
        # Where the link should land too; checked again when it is used.
        self.request._fa_login_next = self.get_next_url() or ""
        CodeSignInProcess.initiate(
            request=self.request,
            user=form._user,
            email=form.cleaned_data.get("email"),
            phone=form.cleaned_data.get("phone"),
        )
        return HttpResponseRedirect(self.get_success_url())


@method_decorator(
    login_stage_required(stage=LoginByCodeStage.key, redirect_urlname="account_request_login_code"),
    name="dispatch",
)
class CodeConfirmView(ConfirmLoginCodeView):
    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        # allauth's dispatch, with our process in place of its own.
        self.stage = request._login_stage
        self._process = CodeSignInProcess.resume(self.stage)
        if not self._process:
            return HttpResponseRedirect(reverse("account_request_login_code"))
        return super(ConfirmLoginCodeView, self).dispatch(request, *args, **kwargs)

    def form_invalid(self, form):
        if was_sent_here(self.request, self._process.state.get("email"), form.data.get("code", "")):
            # An older code from the same inbox: say so, and don't spend one of the three tries on it.
            from django.core.exceptions import ValidationError

            form.errors.pop("code", None)
            form.add_error("code", ValidationError(EXPIRED_MESSAGE, code="expired_code"))
            return super(ConfirmLoginCodeView, self).form_invalid(form)
        return super().form_invalid(form)


_confirm_login_code = CodeConfirmView.as_view()


def confirm_login_code(request, *args, **kwargs):
    """The confirm page; a code typed after this browser's has run out is told so, not just sent back."""
    if request.method == "POST" and not request.user.is_authenticated and request.session.get(ASKED_SESSION_KEY):
        from allauth.account.internal.stagekit import get_pending_stage
        from django.contrib import messages

        stage = get_pending_stage(request)
        # Another stage (a password login's next step) is none of this page's business.
        ours = stage is None or stage.key == LoginByCodeStage.key
        if ours and not (stage is not None and CodeSignInProcess(stage=stage).is_valid()):
            if stage is not None:
                CodeSignInProcess(stage=stage).abort()
            messages.error(request, EXPIRED_MESSAGE)
            url = reverse("account_request_login_code")
            next_url = request.POST.get("next") or request.GET.get("next")
            if next_url:
                from urllib.parse import urlencode

                url += "?" + urlencode({"next": next_url})
            return HttpResponseRedirect(url)
    return _confirm_login_code(request, *args, **kwargs)


# The page is CodeConfirmView's: what the palette's write-surface audit and anything else reading it see.
confirm_login_code.view_class = CodeConfirmView


class CodeLinkView(View):
    """The link in the code email: a page with one Sign in button, whose press signs this browser in."""

    private_page = True

    @method_decorator(never_cache)
    def dispatch(self, request, *args, **kwargs):
        return super().dispatch(request, *args, **kwargs)

    def _entry(self, token):
        from django.core.cache import cache

        if not token or len(token) > 100:
            return None
        return cache.get(_link_key(token))

    def _expired(self, request):
        from django.contrib import messages

        messages.error(request, LINK_EXPIRED_MESSAGE)
        return HttpResponseRedirect(reverse("account_request_login_code"))

    def get(self, request, token):
        from django.shortcuts import render

        entry = self._entry(token)
        if not entry:
            return self._expired(request)
        signed_in_elsewhere = False
        if request.user.is_authenticated:
            if (request.user.email or "").lower() == (entry["email"] or "").lower():
                return HttpResponseRedirect(reverse("home"))
            signed_in_elsewhere = True
        context = {"email": masked_email(entry["email"]), "signed_in_elsewhere": signed_in_elsewhere}
        return render(request, "account/login_code_link.html", context)

    def post(self, request, token):
        from allauth.account.internal.flows.email_verification import verify_email_indirectly
        from allauth.account.internal.flows.login import perform_login, record_authentication
        from allauth.account.internal.stagekit import clear_login
        from allauth.account.internal.userkit import str_to_user_id
        from django.core.cache import cache
        from django.utils.http import url_has_allowed_host_and_scheme

        entry = self._entry(token)
        # Used once: whoever deletes it is the one press that counts.
        if not entry or not cache.delete(_link_key(token)):
            return self._expired(request)
        email = entry["email"]
        known = None
        if entry["user_id"]:
            known = User.objects.filter(pk=str_to_user_id(entry["user_id"])).first()
            if known is None:
                return self._expired(request)
        user = resolve_code_account(request, email, user=known, new_account=entry["new_account"])
        if user is None:
            return self._expired(request)
        next_url = entry.get("next") or ""
        if entry.get("asked_by") != _session_hash(request) or not url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}, require_https=request.is_secure()
        ):
            next_url = None
        # A code this browser was waiting on is beside the point now.
        clear_login(request)
        record_authentication(request, user, method="code", email=email)
        verify_email_indirectly(request, user, email)
        response = perform_login(request, Login(user=user, redirect_url=next_url, email=email))
        from auctions.services import clear_email_bounce

        clear_email_bounce(user)
        forget_sent_codes(request)
        return response


code_link = CodeLinkView.as_view()
request_login_code = CodeRequestView.as_view()
