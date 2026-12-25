"""The rest of an auction's admin surface: label config, bulk printing, no-shows, chat.

The smaller pages that didn't belong with check-in or stats: the label field picker, the bulk print
sheets, the printable lot list, pickup-location manifests, the add-to-calendar link and the no-show actions.
"""

import ast
import logging
import uuid
from datetime import timedelta
from urllib.parse import urlencode

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import User
from django.db.models import (
    Count,
    ExpressionWrapper,
    F,
    FloatField,
    Q,
)
from django.db.models.base import Model as Model
from django.http import (
    Http404,
    HttpResponse,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.generic import TemplateView, View
from django.views.generic.edit import (
    FormMixin,
    FormView,
)
from django_tables2 import SingleTableMixin
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from auctions.forms import (
    AuctionNoShowForm,
    LabelPrintFieldsForm,
    MultiAuctionTOSPrintLabelForm,
)
from auctions.lot_feedback import set_feedback
from auctions.models import (
    Auction,
    AuctionDropdown,
    AuctionTOS,
    ChatSubscription,
    ClubMember,
    Lot,
    PickupLocation,
    UserBan,
    add_price_info,
    guess_category,
)
from auctions.services import attachment_filename
from auctions.services import csv_writer as safe_csv_writer
from auctions.tables import PrintableLotListTable
from auctions.views.club_integrations import _ical_escape

from .base import AuctionViewMixin, _lot_invoices, _recalculate_invoices, close_modal_response
from .printing import LotLabelView

logger = logging.getLogger(__name__)


class AuctionLabelConfig(LoginRequiredMixin, AuctionViewMixin, FormView):
    form_class = LabelPrintFieldsForm
    template_name = "auction_print_setup.html"

    def get_success_url(self):
        return reverse("auction_printing", kwargs={"slug": self.auction.slug})

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["auction"] = self.auction
        return kwargs

    def form_valid(self, form):
        form.save()
        return super().form_valid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        return context


class AuctionBulkPrinting(LoginRequiredMixin, AuctionViewMixin, FormView):
    model = Auction
    template_name = "auction_printing.html"
    form_class = MultiAuctionTOSPrintLabelForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["all_labels_count"] = self.auction.labels_qs.count()
        context["unprinted_label_count"] = self.auction.unprinted_labels_qs.count()
        context["printed_labels_count"] = context["all_labels_count"] - context["unprinted_label_count"]
        context["auction"] = self.auction
        return context

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["auctiontos"] = (
            AuctionTOS.objects.filter(auction=self.auction)
            .annotate(
                lots_count=Count(
                    "auctiontos_seller",
                    filter=Q(
                        auctiontos_seller__banned=False,
                        auctiontos_seller__is_deleted=False,
                    ),
                ),
                unprinted_labels_count=Count(
                    "auctiontos_seller",
                    filter=Q(
                        auctiontos_seller__banned=False,
                        auctiontos_seller__label_printed=False,
                        auctiontos_seller__is_deleted=False,
                    ),
                ),
            )
            .filter(lots_count__gt=0)
        )
        return kwargs

    def form_valid(self, form):
        print_only_unprinted = form.cleaned_data["print_only_unprinted"]
        selected_tos = []
        for key, value in form.cleaned_data.items():
            if key.startswith("tos_") and value:
                pk = key.split("_")[1]
                selected_tos.append(pk)
        data = {
            "selected_tos": selected_tos,
            "print_only_unprinted": print_only_unprinted,
        }
        url = reverse("auction_printing_pdf", kwargs={"slug": self.auction.slug})
        url_with_params = f"{url}?{urlencode(data)}"
        return HttpResponseRedirect(url_with_params)


class AuctionBulkPrintingPDF(LotLabelView):
    """Admin page to print labels for multiple users at once"""

    allow_non_admins = False

    def get_queryset(self):
        return self.queryset

    def dispatch(self, request, *args, **kwargs):
        self.auction = get_object_or_404(Auction, slug=kwargs["slug"], is_deleted=False)
        self.require_auction_admin()
        self.selected_tos = request.GET.get("selected_tos", None)
        self.print_only_unprinted = request.GET.get("print_only_unprinted", "True") == "True"
        if not self.selected_tos:
            self.queryset = self.auction.unprinted_labels_qs
        else:
            # selected_tos is a client-supplied string like "[1, 2, 3]"; malformed input, a non-list
            # literal or non-integer elements must not 500.
            try:
                parsed = ast.literal_eval(self.selected_tos)
            except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
                parsed = None
            if not isinstance(parsed, (list, tuple, set)):
                parsed = []
            cleaned = []
            for pk in parsed:
                try:
                    cleaned.append(int(pk))
                except (TypeError, ValueError):
                    continue
            self.selected_tos = cleaned
            if self.print_only_unprinted:
                self.queryset = self.auction.unprinted_labels_qs
            else:
                # labels_qs, not lots_qs: an online lot has no label until it sells.
                self.queryset = self.auction.labels_qs
            self.queryset = self.queryset.filter(auctiontos_seller__pk__in=self.selected_tos)
        # exists(): the PDF view fetches the rows itself; this only asks whether there are any.
        if not self.get_queryset().exists():
            if not self.selected_tos:
                messages.error(request, "No users selected")
            else:
                messages.error(request, "Couldn't find any labels to print")
            return redirect(reverse("auction_printing", kwargs={"slug": self.auction.slug}))
        if request.method.lower() in self.http_method_names:
            handler = getattr(self, request.method.lower(), self.http_method_not_allowed)
        else:
            handler = self.http_method_not_allowed
        return handler(request, *args, **kwargs)


class PrintableLotList(LoginRequiredMixin, AuctionViewMixin, SingleTableMixin, TemplateView):
    """Every lot in the auction on one page to print, with the columns its labels have.

    Not paginated, so printing the page prints every lot; a header click re-sorts it over htmx.
    """

    table_class = PrintableLotListTable
    table_pagination = False

    def get_template_names(self):
        if self.request.htmx:
            return ["tables/table_generic.html"]
        return ["auctions/printable_lot_list.html"]

    def get_table_data(self):
        lots = list(
            self.auction.lots_qs.exclude(banned=True)
            .select_related(
                "auctiontos_seller",
                "auctiontos_winner__pickup_location",
                "species_category",
                "species__parent",
                "user",
                "winner",
            )
            .order_by("lot_number_int", "lot_number")
        )
        for lot in lots:
            # One auction for every row, so its cached properties are worked out once.
            lot.auction = self.auction
        return lots

    def get_table_kwargs(self):
        return {"auction": self.auction}

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        # print.html's @page margins.
        context.update(
            unit="in", page_margin_top=0.5, page_margin_bottom=0.5, page_margin_left=0.5, page_margin_right=0.5
        )
        return context


def _lots_with_people(lots):
    """A lot queryset that knows its seller and winner and where each collects.

    Both location CSVs print those for every row, which was four queries a row: the AuctionTOS, its
    pickup location, and the auction ``AuctionTOS.display_name`` consults.
    """
    return lots.select_related(
        "auction",
        "auctiontos_seller__pickup_location",
        "auctiontos_seller__auction",
        "auctiontos_seller__user__userdata",
        "auctiontos_winner__pickup_location",
        "auctiontos_winner__auction",
        "auctiontos_winner__user__userdata",
    )


class PickupLocationsIncoming(LoginRequiredMixin, View, AuctionViewMixin):
    """All lots destined for this location"""

    def dispatch(self, request, *args, **kwargs):
        self.location = PickupLocation.objects.filter(pk=kwargs.pop("pk")).first()
        # A missing location (or one with no auction) used to fall through and return None: a 500.
        if not self.location or not self.location.auction_id:
            raise Http404
        self.auction = self.location.auction
        self.require_auction_admin()
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        # Each row prints the winner, the seller and where the lot is coming from.
        queryset = _lots_with_people(self.location.incoming_lots).order_by("-auctiontos_seller__name")
        response = HttpResponse(content_type="text/csv")
        name = attachment_filename(self.location.name.lower().replace(" ", "_"))
        response["Content-Disposition"] = f'attachment; filename="incoming_lots_destined_for_{name}.csv"'
        csv_writer = safe_csv_writer(response)
        csv_writer.writerow(
            [
                "Lot number",
                "Lot name",
                "Winner name",
                "Origin",
                "Seller name",
            ]
        )
        for lot in queryset:
            csv_writer.writerow(
                [
                    lot.lot_number_display,
                    lot.lot_name,
                    lot.winner_name,
                    lot.location,
                    lot.seller_name,
                ]
            )
        self.auction.create_history(applies_to="LOTS", action="CSV download of incoming lots", user=request.user)
        return response


class PickupLocationsOutgoing(LoginRequiredMixin, View, AuctionViewMixin):
    """CSV of all lots coming from this location"""

    def dispatch(self, request, *args, **kwargs):
        self.location = PickupLocation.objects.filter(pk=kwargs.pop("pk")).first()
        # A missing location (or one with no auction) used to fall through and return None: a 500.
        if not self.location or not self.location.auction_id:
            raise Http404
        self.auction = self.location.auction
        self.require_auction_admin()
        return super().dispatch(request, *args, **kwargs)

    def get(self, request):
        # each row prints the winner, the seller and where the lot is going
        queryset = _lots_with_people(self.location.outgoing_lots).order_by("-auctiontos_winner__pickup_location__name")
        response = HttpResponse(content_type="text/csv")
        name = attachment_filename(self.location.name.lower().replace(" ", "_"))
        response["Content-Disposition"] = f'attachment; filename="outgoing_lots_coming_from_{name}.csv"'
        csv_writer = safe_csv_writer(response)
        csv_writer.writerow(["Lot number", "Seller name", "Lot name", "Destination", "Winner name"])
        for lot in queryset:
            csv_writer.writerow(
                [
                    lot.lot_number_display,
                    lot.seller_name,
                    lot.lot_name,
                    lot.winner_location,
                    lot.winner_name,
                ]
            )
        self.auction.create_history(applies_to="LOTS", action="CSV download of outgoing lots", user=request.user)
        return response


class AddToCalendarView(LoginRequiredMixin, View):
    """Redirect or generate an 'Add to Calendar' link for a pickup location"""

    def dispatch(self, request, *args, **kwargs):
        # LoginRequiredMixin only checks inside super().dispatch(), and everything below runs first:
        # an anonymous visitor reached the AuctionTOS query and got a 500 instead of the login page.
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        # Extract query params
        self.calendar_type = request.GET.get("type")
        self.second = request.GET.get("second") in ("1", "true", "yes", "True")
        self.location_pk = request.GET.get("location")

        # Validate location exists
        if not str(self.location_pk or "").isdigit():
            raise Http404
        # A location can have no auction (the model allows it); every redirect below needs one.
        self.location = get_object_or_404(PickupLocation, pk=self.location_pk, auction__isnull=False)
        self.auction = self.location.auction

        if self.second and not self.location.second_pickup_time:
            messages.error(
                request,
                "This location does not have a second pickup time",
            )
            return redirect(self.auction.get_absolute_url())

        if not self.second and not self.location.pickup_time:
            messages.error(
                request,
                "This location does not have a pickup time",
            )
            return redirect(self.auction.get_absolute_url())

        # Confirm user has joined this auction
        self.tos = AuctionTOS.objects.filter(
            auction=self.location.auction,
            user=request.user,
        ).first()

        if not self.tos:
            messages.error(
                request,
                "You haven't joined this auction yet",
            )
            return redirect(self.auction.get_absolute_url())

        # "native" returns the event as JSON for the app's add-to-calendar bridge.

        # "google" and "outlook" redirect to web calendars; "ics" downloads a file.
        if self.calendar_type not in ("google", "outlook", "ics", "native"):
            messages.error(
                request,
                "Unknown calendar type requested",
            )
            return redirect(self.auction.get_absolute_url())

        self.tos.add_to_calendar = self.calendar_type
        self.tos.save()

        return super().dispatch(request, *args, **kwargs)

    def _build_event(self):
        """The shared event fields (title, details, start, end, location) for this pickup."""
        start = self.location.second_pickup_time if self.second else self.location.pickup_time
        if not start:
            msg = "Pickup time not available"
            raise Http404(msg)

        # Convert to UTC and define end
        end = start + timedelta(hours=1)

        # Build common event info
        title = f"{self.location.auction.title}"
        if self.second:
            title += " – second pickup"

        details = f"{self.location.auction.title}\n{self.location.description or ''}".strip()
        loc = self.location.address or f"{self.location.latitude},{self.location.longitude}"
        return title, details, start, end, loc

    def get(self, request, *args, **kwargs):
        """Redirect the user, return an ICS file, or return event JSON for the native app."""

        title, details, start, end, loc = self._build_event()

        if self.calendar_type == "native":
            # Consumed by the app's addToCalendar bridge (see auction_calendar_button.html).
            return JsonResponse(
                {
                    "title": title,
                    "details": details,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                    "location": loc,
                }
            )

        if self.calendar_type == "google":
            params = {
                "action": "TEMPLATE",
                "text": title,
                "dates": f"{start.strftime('%Y%m%dT%H%M%SZ')}/{end.strftime('%Y%m%dT%H%M%SZ')}",
                "details": details,
                "location": loc,
            }
            url = f"https://calendar.google.com/calendar/render?{urlencode(params)}"
            return redirect(url)

        elif self.calendar_type == "outlook":
            # Outlook supports ISO 8601 with UTC Z
            params = {
                "subject": title,
                "body": details,
                "startdt": start.isoformat().replace("+00:00", "Z"),
                "enddt": end.isoformat().replace("+00:00", "Z"),
                "location": loc,
            }
            url = f"https://outlook.live.com/calendar/0/deeplink/compose?{urlencode(params)}"
            return redirect(url)

        else:
            ics_content = self._generate_ics(title, details, start, end, loc)
            filename = f"{attachment_filename(self.location.auction.slug)}.ics"
            response = HttpResponse(ics_content, content_type="text/calendar")
            response["Content-Disposition"] = f'attachment; filename="{filename}"'
            return response

    def _generate_ics(self, title, description, start, end, location):
        """Return a valid ICS file string (UTC-based, RFC5545 compliant).

        Every field goes through ``_ical_escape``: an auction title or a pickup address holding a
        newline used to inject whole iCal properties -- a second VEVENT, an alarm, a forged
        ORGANIZER -- into the file a member downloads.
        """
        uid = uuid.uuid4()
        now_utc = timezone.now()
        escaped_description = _ical_escape(description)
        title = _ical_escape(title)
        location = _ical_escape(location)
        return (
            "BEGIN:VCALENDAR\r\n"
            "VERSION:2.0\r\n"
            "PRODID:-//YourSite//Auction Pickup//EN\r\n"
            "CALSCALE:GREGORIAN\r\n"
            "METHOD:PUBLISH\r\n"
            "BEGIN:VEVENT\r\n"
            f"UID:{uid}@yourdomain.com\r\n"
            f"DTSTAMP:{now_utc.strftime('%Y%m%dT%H%M%SZ')}\r\n"
            f"DTSTART:{start.strftime('%Y%m%dT%H%M%SZ')}\r\n"
            f"DTEND:{end.strftime('%Y%m%dT%H%M%SZ')}\r\n"
            f"SUMMARY:{title}\r\n"
            f"DESCRIPTION:{escaped_description}\r\n"
            f"LOCATION:{location}\r\n"
            "END:VEVENT\r\n"
            "END:VCALENDAR\r\n"
        )


class CategoryFinder(APIView):
    """A category (or none) for POST ``lot_name``, from the categories POST ``auction`` offers if given.

    POST ``living``: the lot has a species, so only lots with one are asked (see ``guess_category``).
    """

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        lot_name = request.POST.get("lot_name") or ""
        auction_pk = request.POST.get("auction") or ""
        auction = Auction.objects.filter(pk=auction_pk, is_deleted=False).first() if auction_pk.isdigit() else None
        result = guess_category(
            lot_name,
            allowed=auction.lot_categories() if auction else None,
            living=request.POST.get("living") in ("1", "true"),
        )
        if result:
            result = {"name": result.name, "value": result.pk}
        else:
            result = {"value": None}
        return JsonResponse(result)


class AuctionFinder(APIView):
    """Information about an auction from a POST'd pk."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        return redirect(reverse("home"))

    def post(self, request, *args, **kwargs):
        pk = (request.POST.get("auction") or "").strip()
        self.auction = Auction.objects.filter(pk=pk).first() if pk.isdigit() else None
        if not self.auction or not AuctionTOS.objects.filter(user=request.user, auction=self.auction):
            # you don't get to query auctions you haven't joined
            result = {}
        else:
            result = {
                "use_categories": self.auction.use_categories,
                "reserve_price": self.auction.reserve_price,
                "minimum_bid": self.auction.minimum_bid,
                "buy_now": self.auction.buy_now,
                "use_quantity_field": self.auction.use_quantity_field,
                "custom_checkbox_name": self.auction.custom_checkbox_name,
                "custom_field_1": self.auction.custom_field_1,
                "custom_field_1_name": self.auction.custom_field_1_name,
                "use_donation_field": self.auction.use_donation_field,
                "use_i_bred_this_fish_field": self.auction.use_i_bred_this_fish_field,
                "use_custom_checkbox_field": self.auction.use_custom_checkbox_field,
                "use_custom_dropdown_field": self.auction.use_custom_dropdown_field,
                "custom_dropdown_required": self.auction.use_custom_dropdown_field == "required",
                "custom_dropdown_name": self.auction.custom_dropdown_name,
                "custom_dropdown_options": list(
                    AuctionDropdown.objects.filter(auction=self.auction)
                    .order_by("createdon")
                    .values_list("value", flat=True)
                ),
                "use_reference_link": self.auction.use_reference_link,
                "use_description": self.auction.use_description,
                "use_scientific_name": self.auction.use_scientific_name,
            }
        return JsonResponse(result)


class LotChatSubscribe(APIView):
    """Create a ChatSubscription when a user sends a chat message about a lot."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request, *args, **kwargs):
        return redirect(reverse("home"))

    def post(self, request, *args, **kwargs):
        pk = (request.POST.get("lot") or "").strip()
        lot = Lot.objects.filter(pk=pk).first() if pk.isdigit() else None
        if not lot:
            msg = f"No lot found with key {lot}"
            raise Http404(msg)
        else:
            subscription = ChatSubscription.objects.filter(
                user=request.user,
                lot=lot,
            ).first()
            if not subscription:
                subscription = ChatSubscription.objects.create(
                    user=request.user,
                    lot=lot,
                )
            unsubscribed = request.POST.get("unsubscribed")
            if unsubscribed == "true":  # classic javascript, again
                subscription.unsubscribed = True
            else:
                subscription.unsubscribed = False
            subscription.save()
        return JsonResponse({"unsubscribed": subscription.unsubscribed})


class ChatSubscriptions(LoginRequiredMixin, TemplateView):
    """Show chat messages on your lots and other lots"""

    template_name = "chat_subscriptions.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Each row prints the lot's number and link, which read the lot and its auction.
        context["subscriptions"] = self.request.user.userdata.subscriptions_with_new_message_annotation.order_by(
            "-new_message_count", "-lot__date_posted"
        ).select_related("lot__auction")
        context["data"] = self.request.user.userdata
        return context


class AddTosMemo(APIView, AuctionViewMixin):
    """API view to update the memo field of an auctiontos"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def dispatch(self, request, *args, **kwargs):
        pk = str(kwargs.pop("pk"))
        # The route is <str:pk>: filter(pk="some-slug") raised ValueError, a 500.
        self.auctiontos = AuctionTOS.objects.filter(pk=pk).first() if pk.isdigit() else None
        if not self.auctiontos:
            raise Http404
        self.auction = self.auctiontos.auction
        self.require_auction_admin()
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        return redirect(reverse("home"))

    def post(self, request, *args, **kwargs):
        memo = request.POST.get("memo")
        if memo is not None:
            memo = memo[:500]
            self.auctiontos.memo = memo
            self.auctiontos.save(update_fields=["memo"])
            # Sync the memo back to the ClubMember when the auction manages users through the club.
            if self.auction.is_club_managed and self.auctiontos.clubmember_id:
                ClubMember.objects.filter(pk=self.auctiontos.clubmember_id).update(memo=memo)
            return JsonResponse({"result": "ok"})
        raise Http404


class AuctionNoShow(LoginRequiredMixin, AuctionViewMixin, TemplateView):
    """Tools for cleaning up after somebody doesn't show up for an auction."""

    template_name = "auctions/noshow.html"

    def dispatch(self, request, *args, **kwargs):
        self.auction = get_object_or_404(Auction, slug=kwargs.pop("slug"), is_deleted=False)
        self.require_auction_admin()
        self.tos = get_object_or_404(AuctionTOS, auction=self.auction, bidder_number=kwargs.pop("tos"))
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        context["tos"] = self.tos
        context["bought_lots"] = add_price_info(self.tos.bought_lots_qs)
        context["sold_lots"] = self.tos.lots_qs.annotate(
            full_buyer_refund=ExpressionWrapper(
                F("winning_price") + (F("winning_price") * F("auction__tax") / 100),
                output_field=FloatField(),
            )
        )
        return context


class AuctionNoShowAction(AuctionNoShow, FormMixin):
    """Refund lots, leave feedback, and ban this user"""

    template_name = "auctions/generic_admin_form.html"
    form_class = AuctionNoShowForm

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["auction"] = self.auction
        form_kwargs["tos"] = self.tos
        return form_kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["tooltip"] = f"Check any actions you wish to take against {self.tos.name}"
        context["unsold_lot_warning"] = "These actions cannot be undone!"
        context["modal_title"] = f"Take action against {self.tos.name}"
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        if form.is_valid():
            actions = f"Took actions against {self.tos.name}: "
            refund_sold_lots = form.cleaned_data["refund_sold_lots"]
            refund_bought_lots = form.cleaned_data["refund_bought_lots"]
            leave_negative_feedback = form.cleaned_data["leave_negative_feedback"]
            ban_this_user = form.cleaned_data["ban_this_user"]
            # Refunds change both sides of each lot, and nothing else recalculates them.
            touched_invoices = []
            card_errors = []
            if refund_sold_lots:
                actions += "refunded sold lots, "
                for lot in self.tos.lots_qs:
                    touched_invoices += _lot_invoices(lot)
                    if lot.winning_price:
                        card_errors.append(lot.refund(100, request.user))
                    else:
                        lot.remove(True, request.user)
            if refund_bought_lots:
                actions += "refunded bought lots, "
                for lot in self.tos.bought_lots_qs:
                    touched_invoices += _lot_invoices(lot)
                    card_errors.append(lot.refund(100, request.user))
            _recalculate_invoices(touched_invoices)
            for provider, error in card_errors:
                if error:
                    messages.error(request, f"{provider} refund failed: {error}")
            if leave_negative_feedback:
                actions += "left negative feedback, "
                for lot in self.tos.bought_lots_qs:
                    set_feedback(
                        lot,
                        "seller",
                        user=request.user,
                        source="admin_removal",
                        rating=-1,
                        text="Did not pay",
                    )
                for lot in self.tos.lots_qs:
                    set_feedback(
                        lot,
                        "winner",
                        user=request.user,
                        source="admin_removal",
                        rating=-1,
                        text="Did not provide lot",
                    )
            if ban_this_user:
                actions += "banned user from future auctions, "
                # The user is banned whether or not the tos was manually added, and the response
                # says nothing either way -- it would tell a caller whether an account exists.
                user = self.tos.user or (User.objects.filter(email=self.tos.email).first() if self.tos.email else None)
                if user:
                    obj, created = UserBan.objects.update_or_create(
                        banned_user=user,
                        user=request.user,
                        defaults={},
                    )
            self.auction.create_history(applies_to="USERS", action=actions[:-2], user=request.user)
            return close_modal_response("reload-page")
        else:
            return self.form_invalid(form)


class AuctionSurveyResults(LoginRequiredMixin, AuctionViewMixin, TemplateView):
    """What people said in the post-auction survey (``auctions.auction_survey``), for the auction's admins."""

    template_name = "auction_survey_results.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        context["responses"] = (
            AuctionTOS.objects.filter(auction=self.auction)
            .filter(~Q(survey_answer="") | ~Q(survey_comments=""))
            .order_by("-survey_answered_on")
        )
        context["stats"] = self.auction.survey_stats
        return context
