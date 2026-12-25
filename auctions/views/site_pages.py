"""Pages that belong to the site rather than to an auction or club: the FAQ, support, requests, the promo site,
the privacy policy, the retired blog's redirects, unsubscribe, joining the Android app's test, and the landing redirect.
"""

import logging
from datetime import timedelta
from random import randint
from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.sites.models import Site
from django.db.models import (
    Case,
    Exists,
    F,
    FloatField,
    IntegerField,
    OuterRef,
    Q,
    Value,
    When,
)
from django.db.models.base import Model as Model
from django.http import (
    Http404,
    HttpResponseBadRequest,
)
from django.shortcuts import redirect
from django.template import TemplateDoesNotExist
from django.template.loader import get_template
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.html import format_html
from django.views.decorators.csrf import csrf_exempt
from django.views.generic import ListView, RedirectView, TemplateView, View
from django.views.generic.edit import (
    FormView,
)

from auctions import blockers, help_guides, help_stats
from auctions.filters import (
    AuctionFilter,
    LotFilter,
)
from auctions.forms import (
    ContactForm,
    FeatureRequestForm,
)
from auctions.models import (
    FAQ,
    PRIVACY_POLICY_SLUG,
    AssistantSkillRequest,
    Auction,
    AuctionTOS,
    BlockedEmailAddress,
    BlockedEmailDomain,
    ContactMessage,
    Invoice,
    Lot,
    LotImage,
    PickupLocation,
    SearchHistory,
    UserData,
    distance_to,
)
from auctions.rate_limit import over_the_limit
from auctions.tables import (
    AuctionHTMxTable,
)

from .auction_pages import AuctionInfo
from .base import MILES_TO_KM, AuctionViewMixin, HTMxTableView, LocationMixin, safe_next_url, visitor_location
from .browse import LotListView

logger = logging.getLogger(__name__)


class FAQ(ListView):
    """Show all questions"""

    model = FAQ
    template_name = "faq.html"
    ordering = ["category_text", "pk"]

    def get_queryset(self):
        """Everything but the agent-only answers.

        ``agent_only`` isn't privacy -- ``search_help`` serves them to everyone -- it keeps edge cases off a
        page people read top to bottom.
        """
        return super().get_queryset().filter(agent_only=False)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        current_site = Site.objects.get_current()
        context["domain"] = current_site.domain
        return context


class SupportView(FormView):
    """Every way to get help on one page, ending in a way to reach a human with no account.

    Leads with connecting an AI agent (``/ai/``), then the help guides, feature requests, and the message
    form. The App Store's Support URL is opened with no session, so nothing here requires one; the site
    owner's address is never rendered (scrapers), and the message is emailed to ``settings.ADMINS[0][1]``
    with the sender as ``Reply-To``. reCAPTCHA stands in for the login. A signed-out visitor's message is
    queued as a ``ContactMessage`` instead of emailed.

    Lives at /support/; /contact/ is a permanent redirect.
    """

    template_name = "support.html"
    form_class = ContactForm

    #: Messages one address may send in an hour: the floor under reCAPTCHA, which a site with no
    #: keys doesn't have at all.
    MESSAGES_PER_HOUR = 5

    def _over_the_limit(self, request) -> bool:
        return over_the_limit(request, "contact-form", self.MESSAGES_PER_HOUR, 3600)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def get_success_url(self):
        return reverse("support")

    def form_valid(self, form):
        from post_office import mail

        honeypot = bool(form.cleaned_data.get("website"))
        # Only a typed address is checked: one read off a signed-in account is the site's own.
        blocked = not honeypot and not form.sender_is_known and BlockedEmailDomain.blocks(form.sender_email)
        if blocked:
            logger.info("Contact form: dropped a message from a blocked email domain")
        # A blocked sender, typed in or signed in: the account's own address counts here.
        elif not honeypot and BlockedEmailAddress.blocks(form.sender_email):
            blocked = True
            logger.info("Contact form: dropped a message from a blocked sender")
        if honeypot or blocked:
            # The honeypot, or a blocked domain or sender: a bot gets the same answer as a person, so it
            # has nothing to learn.
            messages.success(
                self.request,
                f"Thanks - your message is on its way. We'll reply to {form.sender_email}.",
            )
            return super().form_valid(form)
        if self._over_the_limit(self.request):
            # Say so rather than pretending it was sent.
            messages.error(
                self.request,
                "That's a lot of messages in a short time - please give us a little while to reply "
                "to the ones you've already sent.",
            )
            return super().form_valid(form)

        # Somebody stuck enough to write: the blocker review reads every one.
        blockers.record(self.request, "support", "support form", form.cleaned_data["message"])
        # Off the account when signed in, off the form otherwise. See ContactForm.
        name = form.sender_name
        email = form.sender_email
        if not self.request.user.is_authenticated:
            # A stranger's words wait in the queue the owner's routine reads, and are never emailed.
            ContactMessage.objects.create(name=name[:100], email=email, message=form.cleaned_data["message"])
            messages.success(
                self.request,
                f"Thanks - your message is on its way. We'll reply to {email}.",
            )
            return super().form_valid(form)
        signed_in = self.request.user.username
        mail.send(
            settings.ADMINS[0][1],
            subject=f"Contact form: {name}",
            message=(
                f"{name} <{email}> wrote from {Site.objects.get_current().domain}"
                f" ({signed_in}):\n\n{form.cleaned_data['message']}"
            ),
            # Reply-To, not From: the From address is the site's routed sender, and a visitor's
            # address there would fail SPF.
            headers={"Reply-To": email},
        )
        messages.success(
            self.request,
            f"Thanks - your message is on its way. We'll reply to {email}.",
        )
        return super().form_valid(form)


class FeatureRequestsView(LoginRequiredMixin, FormView):
    """``/requests/``: report a bug or ask for a feature, and see where your earlier ones stand.

    The web face of ``request_feature`` and ``my_requests``: the same queue the site owner marks
    planned, so a request from here is built exactly like one an assistant filed. GitHub's new-issue
    page sends people here. The owner's note is never shown.
    """

    template_name = "feature_requests.html"
    form_class = FeatureRequestForm
    #: Requests one person may send in a day. Superusers have no limit.
    PER_DAY = 10
    #: How each status reads to the person who asked.
    STATUS_LABELS = {
        AssistantSkillRequest.STATUS_NEW: "Received",
        AssistantSkillRequest.STATUS_PLANNED: "Planned",
        AssistantSkillRequest.STATUS_DONE: "Live",
        AssistantSkillRequest.STATUS_DECLINED: "Not planned",
    }

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        rows = AssistantSkillRequest.objects.filter(user=self.request.user).order_by("-createdon")
        context["past"] = [
            {
                "what": row.skill,
                "status": self.STATUS_LABELS.get(row.status, row.status),
                "status_key": row.status,
                "on": row.createdon,
            }
            for row in rows
        ]
        return context

    def get_success_url(self):
        return reverse("feature_requests")

    def form_valid(self, form):
        from auctions import palette_actions

        since = timezone.now() - timedelta(days=1)
        if (
            not self.request.user.is_superuser
            and AssistantSkillRequest.objects.filter(user=self.request.user, createdon__gte=since).count()
            >= self.PER_DAY
        ):
            messages.error(self.request, "That's a lot for one day; send the rest tomorrow.")
            return self.form_invalid(form)
        self.request.assistant_surface = "requests page"
        result = palette_actions.request_feature(
            self.request, {"skill": form.short_name, "reason": form.cleaned_data["request"]}
        )
        row = AssistantSkillRequest.objects.filter(pk=result.get("request_id")).first()
        if row and row.status != AssistantSkillRequest.STATUS_NEW:
            messages.info(self.request, "That one's already decided; word it differently if it's something new.")
        else:
            messages.success(self.request, "Thanks, it's on the list.")
        return super().form_valid(form)


def promo_lot_photos() -> list[dict]:
    """The promo page's photo strip, as last counted by ``help_stats``, less any photo or lot taken down
    since: the count is daily, and a removed lot must not sit on the landing page until tomorrow.
    """
    photos = help_stats.promo_photos().get("photos", [])
    if not photos:
        return []
    still_up = set(
        LotImage.objects.filter(
            pk__in=[photo["image"] for photo in photos], lot_number__is_deleted=False, lot_number__banned=False
        ).values_list("pk", flat=True)
    )
    photos = [photo for photo in photos if photo["image"] in still_up]
    return photos if len(photos) >= help_stats.PROMO_MIN_PHOTOS else []


class AccessRequestView(LoginRequiredMixin, View):
    """The one-click request for an account the site owner reviews by hand: promoted auctions, or card payments.

    The buttons used to open a mailto with a template body. This sends the same request from the site with the
    username, the club and the auction it was asked from, so nobody has to type them. The owner replies to the
    sender's address (Reply-To). Three requests per address per day.
    """

    SUBJECTS = {
        "promotion": "Request access to create promoted auctions",
        "square": "Request access to accept card payments",
    }
    REQUESTS_PER_DAY = 3

    def post(self, request):
        from post_office import mail

        subject = self.SUBJECTS.get(request.POST.get("kind"))
        if subject is None:
            return HttpResponseBadRequest()
        if over_the_limit(request, "access-request", self.REQUESTS_PER_DAY, 86400):
            messages.error(request, "You've sent several requests today; the owner will reply to those.")
            return redirect(safe_next_url(request, reverse("account_setup")))

        lines = [f"Username: {request.user.username}", f"Club: {request.user.userdata.club or 'none'}"]
        slug = request.POST.get("auction")
        auction = Auction.objects.filter(slug=slug).first() if slug else None
        if auction:
            lines.append(f"Auction: {request.build_absolute_uri(auction.get_absolute_url())}")
        mail.send(
            settings.ADMINS[0][1],
            subject=subject,
            message="\n".join(lines),
            # Reply-To, not From, for the same reason as SupportView: the From address is the site's sender.
            headers={"Reply-To": request.user.email},
        )
        messages.success(request, "Request sent.")
        return redirect(safe_next_url(request, reverse("account_setup")))


class PromoSite(TemplateView):
    """The marketing page at ``/about/``, where ``/`` sends a signed-out visitor, when ``ENABLE_PROMO_PAGE``
    is on: one address for everyone, so a link copied from it works for whoever it's sent to. Every feature on it links to the help section that explains it, and
    ``PromoPageTests`` fails when one of those sections is gone.
    """

    template_name = "promo.html"

    def dispatch(self, request, *args, **kwargs):
        if not settings.ENABLE_PROMO_PAGE:
            return redirect(reverse("help"))
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["photos"] = promo_lot_photos()
        context["site"] = help_stats.site_stats()
        hobby = help_guides.GUIDES["fishkeeping-hobby"]
        # The share of fish clubs is only quoted on the fish site, where the guide that explains it is.
        context["hobby_guide"] = hobby if hobby.shown else None
        return context


class PromoNearby(TemplateView):
    """The promo page's "near you" strip, fetched by the page's own script after it loads: crawlers that
    don't run scripts never ask, and the promo page itself stays one page for everyone. Empty when there
    is nothing close, or no location to go on. Where it measures from is ``visitor_location``, the same
    answer the auction list uses.
    """

    template_name = "auctions/partials/promo_nearby.html"
    MILES = 100
    LIMIT = 3
    PER_MINUTE = 20

    def nearby(self):
        if not settings.ENABLE_PROMO_PAGE or over_the_limit(self.request, "promo-nearby", self.PER_MINUTE, 60):
            return []
        latitude, longitude = visitor_location(self.request)
        if not latitude and not longitude:
            return []
        now = timezone.now()
        # A box first, so the distance sum only runs on rows that could be close: 100 miles is under
        # 1.5 degrees of latitude anywhere, and of longitude up to about 60 degrees north or south.
        box = 1.5 if abs(latitude) < 60 else 4
        locations = (
            PickupLocation.objects.filter(
                latitude__range=(latitude - 1.5, latitude + 1.5),
                longitude__range=(longitude - box, longitude + box),
                pickup_by_mail=False,
                auction__isnull=False,
                auction__is_deleted=False,
                auction__promote_this_auction=True,
                auction__date_start__lte=now + timedelta(days=90),
            )
            .filter(
                Q(auction__date_end__gte=now)
                | Q(auction__date_end__isnull=True, auction__date_start__gte=now - timedelta(hours=12))
            )
            .annotate(distance=distance_to(latitude, longitude))
            .filter(distance__lte=self.MILES)
            .select_related("auction")
            .order_by("auction__date_start", "distance")
        )
        found = {}
        for location in locations[:50]:
            found.setdefault(location.auction_id, (location.auction, location.distance))
        return list(found.values())[: self.LIMIT]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["nearby"] = [{"auction": auction, "miles": miles} for auction, miles in self.nearby()]
        return context

    def render_to_response(self, context, **response_kwargs):
        response = super().render_to_response(context, **response_kwargs)
        # Different for each visitor: never cached by Cloudflare or a browser, never indexed.
        response["Cache-Control"] = "private, no-store"
        response["X-Robots-Tag"] = "noindex"
        return response


class AdsTxt(TemplateView):
    """``/ads.txt`` from the deployment's own template, which is gitignored and exists only where AdSense
    is set up (``AuctionsConfig._require_ads_txt``). Anywhere else a crawler asking for it gets a 404,
    not a ``TemplateDoesNotExist`` 500 and an admin email.
    """

    template_name = "ads.txt"
    content_type = "text/plain"

    def get(self, request, *args, **kwargs):
        try:
            get_template(self.template_name)
        except TemplateDoesNotExist:
            raise Http404 from None
        return super().get(request, *args, **kwargs)


class UploadTooLarge(TemplateView):
    """The page nginx shows when a request is over ``client_max_body_size`` (``error_page 413`` in
    nginx_fishauctions.conf), instead of its own bare one. The status stays 413.
    """

    template_name = "upload_too_large.html"

    def get(self, request, *args, **kwargs):
        response = super().get(request, *args, **kwargs)
        response.status_code = 413
        return response


#: How long after an auction is ``pretty_much_over`` the home page still says "X has ended, view your invoice".
INVOICE_TOAST_DAYS = 10


def invoice_toast_is_fresh(auction):
    """Whether `/` still shows the "has ended, view your invoice" toast: until INVOICE_TOAST_DAYS after
    ``Auction.pretty_much_over`` (wind_down_time plus its 24 hours). Without a wind-down time, always.
    """
    if not auction.pretty_much_over:
        return True
    return timezone.now() <= auction.wind_down_time + timedelta(hours=24, days=INVOICE_TOAST_DAYS)


class ToDefaultLandingPage(View):
    """Send the user back to where they left off."""

    def tos_check(self, request, auction, routeByLastAuction):
        # Each page gets its own address back in the browser (base_page_view.html), so it can be copied.
        if not auction:
            if request.user.is_authenticated:
                return AllLots.as_view(rewrite_url=reverse("allLots"))(request)
            else:
                if settings.ENABLE_PROMO_PAGE:
                    # A redirect, not the page drawn here, so its address is the one signed-in users see.
                    # Browsers carry a #section across it; the query string (utm_*) is carried here.
                    query = request.META.get("QUERY_STRING")
                    return redirect(reverse("promo") + (f"?{query}" if query else ""))
                else:
                    return AllAuctions.as_view(rewrite_url=reverse("auctions"))(request)
        # Only check TOS if authenticated
        if request.user.is_authenticated and AuctionTOS.objects.filter(user=request.user, auction=auction).exists():
            return AllLots.as_view(
                rewrite_url=f"{reverse('allLots')}?{urlencode({'auction': auction.slug})}",
                auction=auction,
                routeByLastAuction=routeByLastAuction,
            )(request)
        # Anonymous or not joined – send to auction info page
        return AuctionInfo.as_view(rewrite_url=auction.get_absolute_url(), auction=auction)(request)

    def get(self, request, *args, **kwargs):
        data = request.GET.copy()
        routeByLastAuction = False
        if request.user.is_authenticated:
            try:
                userData = request.user.userdata
                userData.last_activity = timezone.now()
                userData.save(update_fields=["last_activity"])
            except AttributeError:
                # probably not signed in
                pass
        try:
            # if the slug was set in the URL
            auction = Auction.objects.exclude(is_deleted=True).filter(slug=list(data.keys())[0])[0]
            # return tos_check(request, auction, routeByLastAuction)
        except Exception:
            # Otherwise, has the user been taking part in an auction?
            try:
                auction = UserData.objects.get(user=request.user).last_auction_used
                # Admins of a current in-person auction land on the users list; once it's
                # pretty_much_over that redirect is stale.
                if (
                    auction
                    and not auction.is_online
                    and not auction.pretty_much_over
                    and auction.permission_check(request.user)
                ):
                    return redirect(auction.user_admin_link)
                invoice = (
                    Invoice.objects.filter(auctiontos_user__user=request.user, auctiontos_user__auction=auction)
                    .exclude(status="DRAFT")
                    .first()
                )
                if invoice:
                    if invoice_toast_is_fresh(auction):
                        messages.info(
                            request,
                            format_html(
                                '{} has ended.  <a href="{}">View your invoice</a> or <a href="{}">leave feedback</a> on lots you bought or sold',
                                auction,
                                reverse("invoice_by_pk", kwargs={"pk": invoice.pk}),
                                reverse("feedback"),
                            ),
                            extra_tags="safe",
                        )
                    return redirect(reverse("allLots"))
                else:
                    # in progress online auctions get routed
                    if AuctionTOS.objects.filter(user=request.user, auction=auction, auction__is_online=True).exists():
                        # Only show the banner if the TOS is signed.
                        routeByLastAuction = True
            except (TypeError, AttributeError, Auction.DoesNotExist):
                # probably no userdata or userdata.auction is None
                auction = None
        return self.tos_check(request, auction, routeByLastAuction)


class MyAccount(LoginRequiredMixin, RedirectView):
    def get_redirect_url(self, *args, **kwargs):
        return reverse("userpage", kwargs={"slug": self.request.user.username})


class AccountSetupRedirect(LoginRequiredMixin, RedirectView):
    """/account/setup/ -- the one "Account" row in the navbar menu.

    The menu has no page of its own, so this lands on the page you were last on, and on Contact info the
    first time. `account_nav.landing_url` checks the remembered name against the menu.
    """

    def get_redirect_url(self, *args, **kwargs):
        from auctions import account_nav

        return account_nav.landing_url(self.request)


class MyLastAuctionLots(LoginRequiredMixin, RedirectView):
    """GET /lots/my-last-auction/ — the app's home-screen shortcut.

    Redirects to the lot list filtered to the user's last-used auction, else the plain lot list. Kept
    server-side so the app can deep-link a stable URL.
    """

    def get_redirect_url(self, *args, **kwargs):
        lots_url = reverse("allLots")
        auction = self.request.user.userdata.last_auction_used
        if auction and not auction.is_deleted:
            return f"{lots_url}?auction={auction.slug}"
        return lots_url


class AllAuctions(LocationMixin, HTMxTableView):
    model = Auction
    no_location_message = "Set your location to see how far away auctions are"
    table_class = AuctionHTMxTable
    filterset_class = AuctionFilter
    template_name = "all_auctions.html"
    htmx_table_header_template = "auctions/partials/all_auctions_table_header.html"
    # The address shown when "/" draws this page.
    rewrite_url = None
    # paginate_by = 100

    def get_queryset(self):
        last_auction_pk = -1
        if self.request.user.is_authenticated and self.request.user.userdata.last_auction_used:
            last_auction_pk = self.request.user.userdata.last_auction_used.pk
        qs = (
            Auction.objects.all()
            .select_related("club")
            .annotate(
                is_last_used=Case(
                    When(pk=last_auction_pk, then=Value(1)),
                    default=Value(0),
                    output_field=IntegerField(),
                )
            )
            .order_by("-is_last_used", "-date_start")
        )
        next_90_days = timezone.now() + timedelta(days=90)
        two_years_ago = timezone.now() - timedelta(days=365 * 2)
        standard_filter = Q(
            promote_this_auction=True,
            date_start__lte=next_90_days,
            date_posted__gte=two_years_ago,
        )
        latitude, longitude = self.get_coordinates()
        # A signed-in user measured from their IP is still asked to set a location.
        self._user_has_location = bool(latitude and longitude) and not (
            self.request.user.is_authenticated and getattr(self.request, "located_from_ip", False)
        )
        if latitude and longitude:
            qs = qs.annotate(distance=Auction.get_closest_location_distance_subquery(latitude, longitude))
        else:
            qs = qs.annotate(distance=Value(0, output_field=FloatField()))
        if not self.request.user.is_authenticated:
            qs = qs.exclude(is_deleted=True)
            return qs.filter(standard_filter).annotate(joined=Value(0, output_field=FloatField())).distinct()
        if self.request.user.is_superuser:
            # joined is disabled for admins: we return before filtering unpromoted auctions.
            return qs.annotate(joined=Value(0, output_field=FloatField())).order_by("-date_posted").distinct()
        qs = qs.exclude(is_deleted=True)
        joined_subquery = Exists(
            AuctionTOS.objects.filter(
                user=self.request.user,
                auction=OuterRef("pk"),
            )
        )
        qs = (
            qs.filter(Q(auctiontos__user=self.request.user) | Q(created_by=self.request.user) | standard_filter)
            .annotate(joined=joined_subquery)
            .distinct()
        )
        # Apply the nearby filter with a location, the preference on, and no nearby=false.
        self.nearby_filter_active = False
        userdata = self.request.user.userdata
        self._base_qs = qs  # save pre-filter qs for auto-remove fallback
        # Not from an IP guess: hiding auctions needs a location they gave; the guess only orders and measures.
        located_from_ip = getattr(self.request, "located_from_ip", False)
        if (
            latitude
            and longitude
            and not located_from_ip
            and userdata.show_nearby_auctions
            and self.request.GET.get("nearby") != "false"
        ):
            online_distance = userdata.email_me_about_new_auctions_distance or 100
            in_person_distance = userdata.email_me_about_new_in_person_auctions_distance or 100
            qs = qs.annotate(
                preferred_distance=Case(
                    When(is_online=True, then=Value(online_distance)),
                    default=Value(in_person_distance),
                    output_field=FloatField(),
                )
            )
            nearby_filter = Q(joined=True) | Q(created_by=self.request.user) | Q(distance__lte=F("preferred_distance"))
            qs = qs.filter(nearby_filter)
            self.nearby_filter_active = True
        return qs

    def get_context_data(self, **kwargs):
        # Drop the nearby filter when it's the only reason there are no results.
        nearby_filter_auto_removed = None
        if getattr(self, "nearby_filter_active", False) and not self.object_list.exists():
            query = self.request.GET.get("query", "")
            club = self.request.GET.get("club", "")
            if query or club:
                base_qs = getattr(self, "_base_qs", None)
                if base_qs is not None:
                    fallback_qs = AuctionFilter({"query": query, "club": club}, queryset=base_qs).qs
                    if fallback_qs.exists():
                        self.object_list = fallback_qs
                        self.nearby_filter_active = False
                        nearby_filter_auto_removed = "No nearby auctions match your search \u2014 showing all results."
        context = super().get_context_data(**kwargs)
        if not self.object_list.exists():
            context["no_results"] = (
                f"<span class='text-danger'>No auctions found.</span>  This only searches club auctions, if you're looking for {settings.WEBSITE_FOCUS} to buy, check out <a href='/lots/'>the list of lots for sale</a>"
            )
        context["nearby_filter_auto_removed"] = nearby_filter_auto_removed
        context["is_htmx"] = bool(self.request.headers.get("HX-Request"))
        context["show_new_auction_button"] = True
        if self.request.user.is_authenticated and not self.request.user.userdata.can_create_club_auctions:
            context["show_new_auction_button"] = False
        if not self.request.user.is_authenticated and not settings.ALLOW_USERS_TO_CREATE_AUCTIONS:
            context["show_new_auction_button"] = False
        if self.request.user.is_superuser:
            context["show_new_auction_button"] = True
        context["nearby_filter_active"] = getattr(self, "nearby_filter_active", False)
        context["rewrite_url"] = self.rewrite_url
        user_has_location = getattr(self, "_user_has_location", False)
        context["user_has_location"] = user_has_location
        if user_has_location and self.request.user.is_authenticated:
            try:
                ud = self.request.user.userdata
                unit = ud.distance_unit or "miles"
                online_d = ud.email_me_about_new_auctions_distance or 100
                in_person_d = ud.email_me_about_new_in_person_auctions_distance or 100
                if unit == "km":
                    online_d = round(online_d * MILES_TO_KM)
                    in_person_d = round(in_person_d * MILES_TO_KM)
                context["online_distance"] = online_d
                context["in_person_distance"] = in_person_d
                context["distance_unit"] = unit
            except Exception:
                context["user_has_location"] = False
        return context

    def get_table(self, **kwargs):
        return self.table_class(self.get_table_data(), request=self.request, **kwargs)


class Leaderboard(ListView):
    model = UserData
    template_name = "leaderboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Each table shows ten rows and each row its user's name: select_related, or thirty more queries.
        ranked = UserData.objects.select_related("user")
        context["total_lots"] = ranked.filter(rank_total_lots__isnull=False).order_by("rank_total_lots")[:10]
        species = ranked.filter(number_unique_species__isnull=False).order_by("rank_unique_species")
        context["unique_species"] = species[:10]
        context["total_bids"] = ranked.filter(rank_total_bids__isnull=False).order_by("rank_total_bids")[:10]
        return context


VALID_LOT_ORDERS = frozenset(key for key, label in LotFilter.ORDER)


def _club_current_auction_instead(auction):
    """The club's current auction, when ``auction`` has ended and that one is another that hasn't."""
    if not (auction.closed or auction.pretty_much_over) or not auction.club_id:
        return None
    current = auction.club.current_auction
    if not current or current.pk == auction.pk or current.is_deleted or current.closed or current.pretty_much_over:
        return None
    return current


class AllLots(LotListView, AuctionViewMixin):
    """Show all lots"""

    rewrite_url = (
        # use JS to rewrite the shown URL.  This is used only for auctions.
        None
    )
    auction = None
    allow_non_admins = True

    def render_to_response(self, context, **response_kwargs):
        """Add a cookie so the ordering is remembered for later views."""
        response = super().render_to_response(context, **response_kwargs)
        ordering = getattr(self, "ordering", "")
        if ordering:
            response.set_cookie("lot_order", ordering)
        elif getattr(self, "clear_order_cookie", False):
            response.delete_cookie("lot_order")
        return response

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        data = self.request.GET.copy()
        can_show_unloved_tip = True
        self.ordering = ""  # default ordering is set in LotFilter.__init__
        # I don't love having this in two places, but it seems necessary
        if self.request.GET.get("page"):
            del data["page"]  # required for pagination to work
        # Only a real sort choice is filtered on or remembered: set_cookie() raises CookieError on
        # control characters, so echoing ?order= into the cookie let any junk value 500 this page.
        self.clear_order_cookie = False
        if "order" in data:
            if data["order"] in VALID_LOT_ORDERS:
                self.ordering = data["order"]
            else:
                del data["order"]
                self.clear_order_cookie = True
        else:
            cookie_order = self.request.COOKIES.get("lot_order")
            if cookie_order in VALID_LOT_ORDERS:
                data["order"] = cookie_order
                self.ordering = cookie_order
            elif cookie_order is not None:
                self.clear_order_cookie = True
        if self.ordering == "unloved":
            can_show_unloved_tip = False
            if randint(1, 10) > 9:
                # A nudge not to always sort by least popular.
                context["search_button_tooltip"] = "Sorting by least popular"
        if not context["auction"]:
            context["auction"] = self.auction
        else:
            self.auction = context["auction"]
        if self.auction:
            context["is_auction_admin"] = self.is_auction_admin
            context["club_current_auction"] = _club_current_auction_instead(self.auction)
            if self.auction.minutes_to_end < 1440 and self.auction.minutes_to_end > 0 and can_show_unloved_tip:
                context["search_button_tooltip"] = "Try sorting by least popular to find deals!"
        if self.rewrite_url:
            if "auction" not in data and "q" not in data:
                context["rewrite_url"] = self.rewrite_url
        if "q" in data:
            # Once per search: "Show more" (el-pagination) asks again for each further page.
            if data["q"] and self.request.GET.get("page", "1") in ("", "1"):
                user = None
                if self.request.user.is_authenticated:
                    user = self.request.user
                # Cut to the column: a longer ?q= is a DataError (a 500) under STRICT_TRANS_TABLES.
                longest = SearchHistory._meta.get_field("search").max_length
                SearchHistory.objects.create(user=user, search=data["q"][:longest], auction=self.auction)
        context["lot_view_type"] = "all"
        context["filter"] = LotFilter(
            data,
            queryset=self.get_queryset(),
            request=self.request,
            ignore=True,
            regardingAuction=self.auction,
        )
        # LotFilter hides lots posted in the last 20 minutes from non-owners, which can look like an
        # empty auction; flag it so the template explains the wait. Superusers and in-person
        # auctions don't hide them (see LotFilter.qs).
        context["recently_added_lots_hidden"] = False
        if self.auction and self.auction.is_online and not self.request.user.is_superuser:
            recent_lots = Lot.objects.filter(
                auction=self.auction,
                is_deleted=False,
                banned=False,
                date_posted__gte=timezone.now() - timedelta(minutes=20),
            )
            if self.request.user.is_authenticated:
                recent_lots = recent_lots.exclude(user=self.request.user)
            context["recently_added_lots_hidden"] = recent_lots.exists()
        return context


class BlogPostView(RedirectView):
    """The blog is retired: each old post's address goes to the help section it moved to, the privacy post
    to /privacy/, and anything else, or a guide this site doesn't show, to the help index.
    """

    permanent = True
    http_method_names = ["get", "head"]

    def get_redirect_url(self, *args, **kwargs):
        slug = (kwargs.get("slug") or "").lower()
        if slug == PRIVACY_POLICY_SLUG:
            return reverse("privacy_policy")
        moved = help_guides.MOVED_BLOG_POSTS.get(slug)
        if not moved or not help_guides.GUIDES[moved[0]].shown:
            return reverse("help")
        guide, section = moved
        url = reverse("help_guide", kwargs={"slug": guide})
        return f"{url}#{section}" if section else url


class PrivacyPolicyView(TemplateView):
    """The privacy policy, a static page (``privacy_policy.html``); /blog/privacy/ redirects here.

    Rendered here and never redirected: the app opens this URL in the signed-out signup WebView against
    an allow-list, so a redirect would bounce the user to the system browser. Apple requires it, and
    Google Play's data-deletion policy wants a URL.
    """

    template_name = "privacy_policy.html"


@method_decorator(csrf_exempt, name="dispatch")
class UnsubscribeView(TemplateView):
    """The footer's opt-out link: a page with one button, and the unsubscribe itself on POST.

    Never on GET, since mail scanners open every link. CSRF-exempt because a mail client's one-click
    button (RFC 8058, headers from ``email_footer.one_click_unsubscribe_headers``) POSTs with no cookies;
    the token in the URL is the secret, and the worst a forged POST does is what the link does.
    """

    private_page = True

    template_name = "unsubscribe.html"

    def dispatch(self, request, *args, **kwargs):
        self.userdata = UserData.objects.filter(unsubscribe_link=kwargs["slug"]).select_related("user").first()
        if not self.userdata:
            raise Http404
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        self.userdata.unsubscribe_from_all()
        return self.render_to_response(self.get_context_data(unsubscribed=True, **kwargs))


class AndroidTesters(TemplateView):
    """How to join the Android app's closed test on Google Play: join the testers' Google Group, then opt in.

    Not found until ``PLAY_TESTERS_GROUP_URL`` is set; once ``PLAY_STORE_URL`` is, it sends people to the
    store instead.
    """

    template_name = "android_testers.html"

    def get(self, request, *args, **kwargs):
        if settings.PLAY_STORE_URL:
            return redirect(settings.PLAY_STORE_URL)
        if not settings.PLAY_TESTERS_GROUP_URL:
            raise Http404
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["group_url"] = settings.PLAY_TESTERS_GROUP_URL
        context["testing_url"] = settings.PLAY_TESTING_URL
        return context
