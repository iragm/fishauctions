"""The reader's own account: profile, username, preferences, notifications, deletion.

``OwnUserDataUpdate`` lists ``SuccessMessageMixin`` first on purpose, or ``UpdateView.form_valid``
wins the MRO and the success message never renders. Preferences and notifications are two forms
partitioning the ``UserData`` fields, which is why neither page needs JavaScript.
"""

import logging
from urllib.parse import quote, unquote

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.contrib.messages.views import SuccessMessageMixin
from django.contrib.sites.models import Site
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.db.models import (
    Count,
    Q,
)
from django.db.models.base import Model as Model
from django.http import (
    Http404,
    HttpResponse,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme, urlencode
from django.views.generic import DetailView, TemplateView, View
from django.views.generic.edit import (
    UpdateView,
)
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from auctions.form_friction import FormFrictionMixin
from auctions.forms import (
    ChangeUsernameForm,
    ChangeUserNotificationsForm,
    ChangeUserPreferencesForm,
    UserLabelPrefsForm,
    UserLocation,
)
from auctions.models import (
    Auction,
    Bid,
    Category,
    ClubMember,
    MobileDevice,
    PageView,
    UserBan,
    UserData,
    UserIgnoreCategory,
    UserLabelPrefs,
)
from auctions.notifications import push_configured
from auctions.services import CONTACT_GATE_NEEDS_PHONE, clear_email_bounce, needs_email_reverification

from .base import safe_next_url

logger = logging.getLogger(__name__)


class UserView(DetailView):
    """View information about a single user"""

    template_name = "user.html"
    model = User

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["data"] = self.object.userdata
        try:
            context["banned"] = UserBan.objects.get(user=self.request.user.pk, banned_user=self.object.pk)
        except UserBan.DoesNotExist:
            context["banned"] = False
        # Each row names the other party and links the lot (auction for its URL): one query, not three per row.
        related = ("winner", "user", "auction", "auctiontos_winner__auction", "auctiontos_winner__user__userdata")
        context["seller_feedback"] = (
            context["data"]
            .my_lots_qs.exclude(feedback_text__isnull=True)
            .select_related(*related)
            .order_by("-date_posted")
        )
        context["buyer_feedback"] = (
            context["data"]
            .my_won_lots_qs.exclude(winner_feedback_text__isnull=True)
            .select_related(*related)
            .order_by("-date_posted")
        )
        return context


class UserByName(UserView):
    """/user/username storefront view"""

    def dispatch(self, request, *args, **kwargs):
        self.username = kwargs["slug"]
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, *args, **kwargs):
        try:
            return User.objects.get(username=unquote(self.username))
        except User.DoesNotExist:
            pass
        raise Http404


class UsernameUpdate(SuccessMessageMixin, UpdateView):
    template_name = "user_username.html"
    model = User
    success_message = "Username updated"
    form_class = ChangeUsernameForm

    def get_object(self, *args, **kwargs):
        try:
            return User.objects.get(pk=self.request.user.pk)
        except User.DoesNotExist:
            raise Http404

    def dispatch(self, request, *args, **kwargs):
        auth = False
        if self.get_object().pk == request.user.pk:
            auth = True
        if not auth:
            messages.error(request, "Your account doesn't have permission to view this page.")
            return redirect(reverse("home"))
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return safe_next_url(self.request, reverse("account"))


class UserLabelPrefsView(SuccessMessageMixin, UpdateView):
    template_name = "user_labels.html"
    model = UserLabelPrefs
    success_message = "Printing preferences updated"
    form_class = UserLabelPrefsForm
    user_pk = None

    def get_success_url(self):
        return safe_next_url(self.request, reverse("userpage", kwargs={"slug": self.request.user.username}))

    def get_object(self, *args, **kwargs):
        label_prefs, created = UserLabelPrefs.objects.get_or_create(
            user=self.request.user,
            defaults={},
        )
        return label_prefs

    def _show_print_method(self):
        """The print-method dropdown is shown in the app, or on the web to anyone who has registered a device."""
        return bool(self.request.is_mobile_app) or MobileDevice.objects.filter(user=self.request.user).exists()

    def _show_print_from_computer(self):
        """Offer computer-to-phone printing only to an account with a phone that could do it.

        ``ever_print_ready``, not ``print_ready``: the current flag goes False the moment the printer is off,
        and whether it works right now is answered by the last-seen line beside the checkbox.
        ``push_configured`` because the job reaches the phone as an FCM message.
        """
        if not push_configured():
            return False
        return MobileDevice.objects.filter(user=self.request.user, ever_print_ready=True).exists()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["show_print_method"] = self._show_print_method()
        kwargs["is_mobile_app"] = bool(self.request.is_mobile_app)
        kwargs["show_print_from_computer"] = self._show_print_from_computer()
        return kwargs

    def get_context_data(self, **kwargs):
        from auctions.printing import label_prefs_warnings, warning_matrix

        context = super().get_context_data(**kwargs)
        context["active_tab"] = "printing"
        prefs = self.object
        context["label_prefs"] = prefs
        context["show_print_method"] = self._show_print_method()
        context["show_print_from_computer"] = self._show_print_from_computer()
        # The one fact that decides whether printing to the phone works, rendered next to the
        # checkbox rather than discovered by pressing print.
        device, last_seen = MobileDevice.print_presence_for(self.request.user)
        context["print_phone_device"] = device
        context["print_phone_last_seen"] = last_seen
        context["print_phone_reachable"] = bool(device and device.is_reachable_for_printing)
        # The warnings talk about Bluetooth and thermal printers, which only work in the app.
        show_warnings = bool(self.request.is_mobile_app)
        context["warnings"] = label_prefs_warnings(prefs) if show_warnings else []
        # A plain dict, embedded with |json_script for the live-warning JS.
        context["warning_map"] = warning_matrix() if show_warnings else {}
        userData = self.request.user.userdata
        context["last_auction_used"] = userData.last_auction_used
        context["last_admin_auction"] = (
            Auction.objects.filter(
                Q(created_by=self.request.user) | Q(auctiontos__user=self.request.user, auctiontos__is_admin=True),
                is_deleted=False,
            )
            .order_by("-date_start")
            .first()
        )
        return context


class AccountDeleteView(TemplateView):
    """Delete your account, from the app or the website.

    Required by both app stores (App Store Review 5.1.1(v)) and doable without emailing support. A web
    page because account lifecycle is server logic, and the app already renders /preferences/.

    Confirmation is typing the username, which works for accounts with no password and can't be done by
    accident. The request is reversible for ``GRACE_PERIOD_DAYS`` by signing in, and the session ends at
    /logout/, which the app intercepts to clear its JWT, profile, cookies and push token.
    """

    template_name = "account_delete.html"

    def get_context_data(self, **kwargs):
        from auctions.account_deletion import GRACE_PERIOD_DAYS, deletion_due_date, deletion_summary

        context = super().get_context_data(**kwargs)
        context["active_tab"] = "delete"
        context["grace_period_days"] = GRACE_PERIOD_DAYS
        context["deletion_due"] = deletion_due_date(self.request.user.userdata)
        context["summary"] = deletion_summary(self.request.user)
        return context

    def post(self, request, *args, **kwargs):
        from django.contrib.auth import logout
        from post_office import mail

        from auctions.account_deletion import cancel_deletion, request_deletion

        if request.POST.get("action") == "cancel":
            if cancel_deletion(request.user):
                messages.success(request, "Your account will not be deleted.")
            return redirect(reverse("preferences"))

        typed = (request.POST.get("confirm_username") or "").strip()
        if typed.casefold() != request.user.username.casefold():
            messages.error(request, "Type your username exactly as it's shown to confirm.")
            return redirect(reverse("account_delete"))

        email = request.user.email
        due = request_deletion(request.user)
        if email:
            # Always email: account correspondence, and the phone is about to be signed out.
            mail.send(
                email,
                subject="Your account is scheduled to be deleted",
                message=(
                    f"You asked us to delete your {Site.objects.get_current().domain} account.\n\n"
                    f"It will be deleted on {due:%B %d, %Y}. If you change your mind before then, "
                    "just sign in again and the deletion is cancelled.\n\n"
                    "If this wasn't you, sign in now to cancel it and change your password."
                ),
            )
        logout(request)
        # The confirmation page is public and the session is gone, so whether anyone was emailed
        # travels in the URL.
        target = f"{reverse('account_deleted')}?emailed=1" if email else reverse("account_deleted")
        # End at /logout/ so the app does a native sign-out; it passes a signed-out visitor through.
        return redirect(f"{reverse('account_logout')}?next={quote(target)}")


REVERIFY_SALT = "reverify-email"
# As long as allauth's own confirmation links last.
REVERIFY_MAX_AGE = 3 * 24 * 60 * 60


class ReverifyEmailView(LoginRequiredMixin, TemplateView):
    """Where Join sends someone whose mail recently bounced (``services.join_blocked_by_bounce``).

    The button sends ``account/email/reverify_email``, at allauth's cooldown, with a link to
    ``ReverifyEmailConfirmView``. Not allauth's own link: that one only confirms an unverified address,
    and unverifying theirs would lock them out (``services.clear_email_bounce``). Not allauth's wording
    either: "user X has given yours as an email address" reads like phishing to someone who never asked.
    """

    template_name = "reverify_email.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not needs_email_reverification(request.user):
            return redirect(safe_next_url(request, reverse("home")))
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        from allauth.account.adapter import get_adapter
        from allauth.account.internal.flows.email_verification import (
            add_email_verification_sent_message,
            consume_email_verification_rate_limit,
        )

        user = request.user
        next_url = safe_next_url(request, "")
        # Within the cooldown the link already sent still works, so a second click sends nothing.
        if consume_email_verification_rate_limit(request, user.email):
            token = signing.dumps(
                {
                    "u": user.pk,
                    "e": user.email.lower(),
                    # A newer bounce makes this link stale: it answers this one only.
                    "b": user.userdata.email_bounced_on.isoformat(),
                    "n": next_url,
                },
                salt=REVERIFY_SALT,
            )
            get_adapter(request).send_mail(
                "account/email/reverify_email",
                user.email,
                {
                    "user": user,
                    "key": token,
                    "activate_url": request.build_absolute_uri(reverse("reverify_email_confirm", args=[token])),
                },
            )
        add_email_verification_sent_message(request, user.email, signup=False)
        # Back here, where the "Confirmation email sent" message shows; ?next= rides along if it's ours.
        return redirect(reverse("reverify_email") + (f"?{urlencode({'next': next_url})}" if next_url else ""))


class ReverifyEmailConfirmView(View):
    """The link in the reverify email. The link is the proof, so it works signed out, and logs nobody in."""

    private_page = True

    def get(self, request, token):
        try:
            data = signing.loads(token, salt=REVERIFY_SALT, max_age=REVERIFY_MAX_AGE)
        except signing.BadSignature:
            data = {}
        user = (
            User.objects.filter(pk=data.get("u"), is_active=True).select_related("userdata").first() if data else None
        )
        bounced_on = getattr(getattr(user, "userdata", None), "email_bounced_on", None)
        if (
            user is None
            or (user.email or "").lower() != data.get("e")
            # Bounced again since this was sent: a newer link is needed.
            or (bounced_on and bounced_on.isoformat() != data.get("b"))
        ):
            messages.error(request, "That link has expired.")
            return redirect(reverse("reverify_email"))
        clear_email_bounce(user)
        messages.success(request, f"Confirmed {user.email}.")
        target = data.get("n") or ""
        if not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
            target = reverse("home")
        return redirect(target)


class AccountMergeView(TemplateView):
    """Merge two accounts: requested from the one being closed, accepted from the one being kept.

    One URL for both halves: ``?from=<username>`` is the kept account's confirmation page, for a live
    request from that account. See :mod:`auctions.account_merge` for why it takes both sign-ins.
    """

    template_name = "account_merge.html"

    def get_context_data(self, **kwargs):
        from auctions.account_merge import REQUEST_HOURS, merge_summary, pending_against, pending_request

        context = super().get_context_data(**kwargs)
        user = self.request.user
        context["outgoing"] = pending_request(user)
        context["incoming"] = pending_against(user)
        context["request_hours"] = REQUEST_HOURS
        asked_for = (self.request.GET.get("from") or "").strip().casefold()
        review = next((source for source in context["incoming"] if source.username.casefold() == asked_for), None)
        if review:
            context["review"] = review
            context["summary"] = merge_summary(review)
        return context

    def post(self, request, *args, **kwargs):
        from auctions.account_merge import (
            MergeRefused,
            accept_merge,
            cancel_request,
            decline_request,
            request_merge,
        )

        action = request.POST.get("action")
        try:
            if action == "request":
                target = request_merge(request.user, request.POST.get("username"))
                messages.success(request, f"Now sign in as {target.username} and open Merge accounts to finish.")
            elif action == "cancel":
                cancel_request(request.user)
            elif action == "decline":
                decline_request(request.user, request.POST.get("source"))
            elif action == "accept":
                accept_merge(request.user, request.POST.get("source"))
                messages.success(request, "Merged. Everything is in this account now.")
        except MergeRefused as refusal:
            messages.error(request, str(refusal))
        return redirect(reverse("account_merge"))


class AccountDataExportView(TemplateView):
    """ "Download my data": the page that says what is in the file, and the file itself.

    One URL, two jobs: ``?download=1`` returns the JSON, anything else renders the page. A second
    named URL would have to be catalogued twice for one button, and the page is the thing that makes
    the download honest -- it says what is left out before the file is opened.

    The opposite number of :class:`AccountDeleteView`, and named in the same menu: a right to a copy
    and a right to deletion are the same right facing two ways, and a site that offers only the
    destructive half is the wrong way round.
    """

    template_name = "account_data_export.html"

    def get(self, request, *args, **kwargs):
        from auctions import account_export

        if request.GET.get("download"):
            data = account_export.export(request.user)
            response = JsonResponse(data, json_dumps_params={"indent": 2})
            response["Content-Disposition"] = f'attachment; filename="{account_export.filename(request.user)}"'
            return response
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        from auctions import account_export

        context = super().get_context_data(**kwargs)
        context["not_included"] = account_export.NOT_INCLUDED
        return context


class AccountDeletedView(TemplateView):
    """Shown after requesting deletion; public, because the session is gone by the time it loads."""

    template_name = "account_deleted.html"

    def get_context_data(self, **kwargs):
        from auctions.account_deletion import GRACE_PERIOD_DAYS

        context = super().get_context_data(**kwargs)
        context["grace_period_days"] = GRACE_PERIOD_DAYS
        context["emailed"] = self.request.GET.get("emailed") == "1"
        return context


class OwnUserDataUpdate(FormFrictionMixin, SuccessMessageMixin, LoginRequiredMixin, UpdateView):
    """Base for the two pages that edit your own ``UserData``: /preferences/ and /notifications/.

    ``SuccessMessageMixin`` is listed first on purpose: the other way round ``UpdateView.form_valid``
    wins the MRO and the success message never runs.
    """

    model = UserData

    def get_object(self, *args, **kwargs):
        # UserData is auto-created with the user, so this is always the caller's own row.
        return UserData.objects.get(user=self.request.user)

    def get_success_url(self):
        # Back to the page just saved, honouring ``?next=`` for pages that link here for one
        # setting. ``.get()``: indexing it turned any other query parameter into a 500. Checked
        # against this host, like every other ``next`` on the site, so it can't send anyone away.
        next_url = self.request.GET.get("next")
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={self.request.get_host()}):
            return next_url
        return self.request.path

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs


class UserPreferencesUpdate(OwnUserDataUpdate):
    template_name = "user_preferences.html"
    success_message = "Preferences saved"
    form_class = ChangeUserPreferencesForm


class UserNotificationsUpdate(OwnUserDataUpdate):
    """/notifications/ -- the emails and push half of the old preferences page.

    Split out because it is the half people look for, and because ``distance_unit`` stayed on
    /preferences/, so the radii here are rendered and read in one unit.
    """

    template_name = "user_notifications.html"
    success_message = "Notification settings saved"
    form_class = ChangeUserNotificationsForm

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["is_mobile_app"] = bool(getattr(self.request, "is_mobile_app", False))
        return kwargs


class UserLocationUpdate(SuccessMessageMixin, UpdateView):
    template_name = "user_location.html"
    model = UserData
    success_message = "Contact info updated"
    form_class = UserLocation
    # UserData and User don't share pks, so /users/1/edit would load the wrong UserData; dispatch
    # sets self.user_pk for get_object.
    user_pk = None

    def dispatch(self, request, *args, **kwargs):
        # self.user_pk = kwargs['pk'] # set the hack
        self.user_pk = request.user.pk
        auth = False
        if self.get_object().user.pk == request.user.pk:
            auth = True
        if request.user.is_superuser:
            auth = True
        if not auth:
            messages.error(request, "Your account doesn't have permission to view this page.")
            return redirect(reverse("home"))
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        return safe_next_url(self.request, reverse("userpage", kwargs={"slug": self.request.user.username}))

    def get_object(self, *args, **kwargs):
        return UserData.objects.get(user__pk=self.user_pk)  # get the hack

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        # Only the auction gate sets this, until they save once. See services.CONTACT_GATE_NEEDS_PHONE.
        kwargs["require_phone"] = bool(self.request.session.get(CONTACT_GATE_NEEDS_PHONE))
        return kwargs

    def get_initial(self):
        user = User.objects.get(pk=self.get_object().user.pk)
        return {"first_name": user.first_name, "last_name": user.last_name}

    def get_recent_auctiontos(self):
        """The participant rows this page's changes will follow into. See services."""
        from auctions.services import recent_auctiontos_for

        return recent_auctiontos_for(self.request.user)

    def form_valid(self, form):
        from auctions.services import propagate_contact_info

        userData = form.save(commit=False)
        user = User.objects.get(pk=self.get_object().user.pk)
        user.first_name = form.cleaned_data["first_name"]
        user.last_name = form.cleaned_data["last_name"]
        user.save()
        userData.last_activity = timezone.now()
        userData.save()
        # The auctions and clubs holding their own copy of these details, shared with the
        # assistant's update_contact_info.
        propagate_contact_info(user, userData)
        # They've answered the gate's question; leaving the flag set would require a phone number
        # for ever.
        self.request.session.pop(CONTACT_GATE_NEEDS_PHONE, None)
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "contact"

        # Add message about auctions that will be updated
        recent_auctiontos = self.get_recent_auctiontos()
        count = recent_auctiontos.count()
        if count == 1:
            tos = recent_auctiontos.first()
            context["auctiontos_update_message"] = f"Updating your contact info will also update it in {tos.auction}"
        elif count > 1:
            context["auctiontos_update_message"] = f"Updating your contact info will also update it in {count} auctions"

        club_memberships = ClubMember.objects.filter(user=self.request.user, is_deleted=False).select_related("club")
        club_count = club_memberships.count()
        if club_count == 1:
            club = club_memberships.first().club
            context["club_membership_message"] = (
                f"Updating your contact info will also update your contact info in the {club.name}"
            )
        elif club_count > 1:
            context["club_membership_message"] = (
                f"Updating your contact info will also update your contact info in {club_count} clubs"
            )

        return context


class UserChartView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied()
        user = kwargs.get("pk", None)
        # Counted by the database: PageView is never purged, so a busy account is a lot of rows.
        bids = (
            Bid.objects.exclude(is_deleted=True)
            .filter(user=user, lot_number__species_category__isnull=False)
            .order_by()
            .values_list("lot_number__species_category__name")
            .annotate(count=Count("pk"))
        )
        views = (
            PageView.objects.filter(user=user, lot_number__species_category__isnull=False)
            .order_by()
            .values_list("lot_number__species_category__name")
            .annotate(count=Count("pk"))
        )
        categories = {}
        for name, count in bids:
            categories.setdefault(str(name), {"bids": 0, "views": 0})["bids"] += count
        for name, count in views:
            categories.setdefault(str(name), {"bids": 0, "views": 0})["views"] += count
        # Most viewed first, for chart.js.
        labels = sorted(categories, key=lambda name: (-categories[name]["views"], -categories[name]["bids"], name))
        bids = [categories[name]["bids"] for name in labels]
        views = [categories[name]["views"] for name in labels]
        return JsonResponse(data={"labels": labels, "bids": bids, "views": views})


class LotChartView(APIView):
    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        if not request.user.is_superuser:
            raise PermissionDenied()
        lot_number = kwargs.get("pk", None)
        queryset = (
            PageView.objects.filter(lot_number=lot_number)
            .exclude(user_id__isnull=True)
            .order_by("-total_time")
            .values("user_id", "total_time")[:20]
        )
        user_ids = [entry["user_id"] for entry in queryset]
        users_by_id = User.objects.in_bulk(user_ids)
        labels = []
        data = []
        for entry in queryset:
            labels.append(str(users_by_id.get(entry["user_id"], entry["user_id"])))
            data.append(int(entry["total_time"]))

        return JsonResponse(
            data={
                "labels": labels,
                "data": data,
            }
        )


class IgnoreCategoriesView(TemplateView):
    template_name = "ignore_categories.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["active_tab"] = "ignore"
        return context


class CreateUserIgnoreCategory(APIView):
    """Add category with given pk to ignore list"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        pk = self.kwargs.get("pk", None)
        category = get_object_or_404(Category, pk=pk)
        result, created = UserIgnoreCategory.objects.update_or_create(category=category, user=request.user)
        return JsonResponse(data={"pk": result.pk})


class DeleteUserIgnoreCategory(APIView):
    """Allow users to see lots in a given category again."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        pk = self.kwargs.get("pk", None)
        category = get_object_or_404(Category, pk=pk)
        try:
            exists = UserIgnoreCategory.objects.get(category=category, user=request.user)
            exists.delete()
            return JsonResponse(data={"result": "deleted"})
        except UserIgnoreCategory.DoesNotExist:
            return JsonResponse(data={"error": "Category was not ignored."}, status=404)
        except Exception:
            logger.exception("Failed deleting ignored category for user %s", request.user.pk)
            return JsonResponse(data={"error": "Unable to update ignored categories."}, status=500)


class GetUserIgnoreCategory(APIView):
    """Get a list of all user ignore categories for the request user"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        ignored = set(UserIgnoreCategory.objects.filter(user=request.user).values_list("category_id", flat=True))
        results = []
        for category in Category.objects.all().order_by("name"):
            item = {
                "id": category.pk,
                "text": category.name,
            }
            if category.pk in ignored:
                item["selected"] = True
            results.append(item)
        return JsonResponse({"results": results}, safe=False)


class HideAiAgentBannerView(LoginRequiredMixin, View):
    """ "Not interested in AI features" on the connect-an-AI-agent banner: hides it for this account for good.

    The banner posts here with htmx and is swapped for nothing; without htmx it goes back where it came from.
    """

    def post(self, request, *args, **kwargs):
        userdata = request.user.userdata
        if not userdata.hide_ai_agent_banner:
            userdata.hide_ai_agent_banner = True
            userdata.save(update_fields=["hide_ai_agent_banner"])
        if request.headers.get("HX-Request"):
            return HttpResponse("")
        back = request.META.get("HTTP_REFERER", "")
        if url_has_allowed_host_and_scheme(back, allowed_hosts={request.get_host()}, require_https=request.is_secure()):
            return redirect(back)
        return redirect(reverse("home"))
