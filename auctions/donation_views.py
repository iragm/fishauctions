"""Donation tracking views: the vendor table, the vendor panel and the CSV import.

Uses the same building blocks as ``views.py``: :class:`~auctions.views.ClubViewMixin`,
:class:`~auctions.views.HTMxTableView` and the ``#modals-here`` modal machinery. The public
unsubscribe view and the inbound mail webhook are here too.
"""

from __future__ import annotations

import logging
import secrets as secrets_module

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import F, OuterRef, Subquery
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from django.views.generic import TemplateView, UpdateView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView as DRFAPIView

from . import donations
from .email_routing import email_routing_enabled, resolve_donation_alias
from .filters import DonationVendorFilter
from .forms import (
    ClubDonationSettingsForm,
    DonationVendorForm,
)
from .models import Club, ClubHistory, DonationEmail, DonationVendor
from .tables import DonationVendorHTMxTable
from .views import (
    ClubViewMixin,
    HTMxTableView,
    close_modal_response,
)

logger = logging.getLogger(__name__)


class DonationPermissionMixin(ClubViewMixin):
    """Gate every donation page behind the donation permission and the feature flag.

    Donation tracking holds third-party contacts and sends mail in the club's name, so it has its own
    permission rather than riding on member management. ``check_club_permission`` covers club admins.
    """

    def check_donation_permission(self):
        if not self.club.enable_donation_tracking:
            raise Http404
        if self.request.user.is_authenticated and self.user_has_club_permission("permission_manage_donations"):
            return True
        raise PermissionDenied


class ClubDonationVendorsView(LoginRequiredMixin, DonationPermissionMixin, HTMxTableView):
    """The donation tracking table: every vendor, filtered by status."""

    active_tab = "donations"
    model = DonationVendor
    table_class = DonationVendorHTMxTable
    filterset_class = DonationVendorFilter
    template_name = "auctions/club_donation_vendors.html"
    htmx_table_header_template = "auctions/partials/donation_table_header.html"

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        if request.user.is_authenticated:
            self.check_donation_permission()
        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        # Most overdue first: a work queue. Vendors with no date go last (they unsubscribed or an
        # admin cleared it); name breaks ties.
        return (
            DonationVendor.objects.filter(club=self.club)
            .annotate(
                # What they last said, in one line. A subquery, not a prefetch, since the table
                # wants one string per vendor. Blank when the newest reply has no summary, rather
                # than an older one, which would read as their latest word.
                latest_reply_summary=Subquery(
                    DonationEmail.objects.filter(vendor=OuterRef("pk"), direction=DonationEmail.DIRECTION_INCOMING)
                    .order_by("-date")
                    .values("summary")[:1]
                )
            )
            .order_by(F("followup_due").asc(nulls_last=True), "name")
        )

    def get_table_kwargs(self, **kwargs):
        return super().get_table_kwargs(**kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["club"] = self.club
        context["can_send"] = self.club.sends_donation_email
        # Not self.get_queryset(): counting through the annotation would run the latest-reply
        # subquery per vendor.
        context["followup_due_count"] = DonationVendor.objects.filter(
            club=self.club, is_deleted=False, followup_due__lte=timezone.now()
        ).count()
        # Sending is blocked without a postal address (donations.send_request).
        context["needs_mailing_address"] = self.club.sends_donation_email and not self.club.can_send_email
        # The status menu is written by the header template, not crispy.
        selected_status = (self.request.GET.get("status") or "").strip()
        context["status_choices"] = DonationVendor.STATUS_FILTER_CHOICES
        context["selected_status"] = selected_status
        context["selected_status_label"] = dict(DonationVendor.STATUS_FILTER_CHOICES).get(selected_status, "Any status")
        return context


class ClubDonationSettingsView(LoginRequiredMixin, ClubViewMixin, UpdateView):
    """Turn donation tracking on, choose how mail goes out, and set the club's standing context."""

    active_tab = "donation_settings"
    template_name = "auctions/club_donation_settings.html"
    form_class = ClubDonationSettingsForm

    def get_object(self):
        return self.club

    def dispatch(self, request, *args, **kwargs):
        self.get_club(kwargs.get("slug", ""))
        if request.user.is_authenticated and not self.user_has_club_permission("permission_edit_club"):
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["routing_enabled"] = email_routing_enabled()
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["club"] = self.club
        context["routing_enabled"] = email_routing_enabled()
        context["email_domain"] = settings.EMAIL_ROUTING_DOMAIN
        context["donation_contact"] = self.club.donation_email_recipient
        return context

    def get_success_url(self):
        messages.success(self.request, "Donation tracking settings saved.")
        if self.object.enable_donation_tracking:
            # Settings are a means to an end: what the admin came here to do is track vendors.
            return reverse("club_donation_vendors", kwargs={"slug": self.club.slug})
        # Tracking is off, and the vendor page 404s in that state -- stay put.
        return reverse("club_donation_settings", kwargs={"slug": self.club.slug})

    def form_valid(self, form):
        was_enabled = Club.objects.filter(pk=self.club.pk).values_list("enable_donation_tracking", flat=True).first()
        result = super().form_valid(form)
        if was_enabled != self.object.enable_donation_tracking:
            state = "on" if self.object.enable_donation_tracking else "off"
            action = f"Turned donation tracking {state}"
        else:
            action = "Updated donation tracking settings"
        ClubHistory.objects.create(
            club=self.club,
            user=self.request.user,
            action=action,
            applies_to="DONATIONS",
        )
        return result


class DonationVendorPanelView(LoginRequiredMixin, DonationPermissionMixin, View):
    """The panel behind a vendor's name: their email history and a form to edit them.

    One view serves create and edit, like ``AuctionTOSAdmin``: a club slug creates, a vendor pk edits.
    """

    def _load(self, request, slug=None, pk=None):
        if pk is not None:
            self.vendor = get_object_or_404(DonationVendor.objects.select_related("club"), pk=pk, is_deleted=False)
            self.club = self.vendor.club
        else:
            self.vendor = None
            self.get_club(slug)
        self.check_donation_permission()

    def _context(self, request, form, editing=False):
        vendor = self.vendor
        return {
            "club": self.club,
            "vendor": vendor,
            "form": form,
            "editing": editing or vendor is None,
            "emails": vendor.emails.all() if vendor else [],
            "modal_title": vendor.name if vendor else "Add vendor",
        }

    def get(self, request, slug=None, pk=None):
        self._load(request, slug=slug, pk=pk)
        # ?edit=1 opens the form; otherwise an existing vendor shows their history.
        editing = bool(request.GET.get("edit")) or self.vendor is None
        form = DonationVendorForm(
            instance=self.vendor,
            club=self.club,
            post_url=self._post_url(),
        )
        return render(request, "auctions/donation_vendor_panel.html", self._context(request, form, editing=editing))

    def _post_url(self):
        if self.vendor:
            return reverse("club_donation_vendor", kwargs={"pk": self.vendor.pk})
        return reverse("club_donation_vendor_create", kwargs={"slug": self.club.slug})

    def post(self, request, slug=None, pk=None):
        self._load(request, slug=slug, pk=pk)
        form = DonationVendorForm(
            request.POST,
            instance=self.vendor,
            club=self.club,
            post_url=self._post_url(),
        )
        if form.is_valid():
            creating = self.vendor is None
            vendor = form.save()
            verb = "Added" if creating else "Updated"
            ClubHistory.objects.create(
                club=self.club,
                user=request.user,
                action=f"{verb} donation vendor {vendor.name}",
                applies_to="DONATIONS",
            )
            # A Django message, not a toast: "reload-page" would wipe a toast off the screen.
            messages.success(request, f"{vendor.name} {'added' if creating else 'saved'}.")
            return close_modal_response("reload-page")
        return render(request, "auctions/donation_vendor_panel.html", self._context(request, form, editing=True))


class DonationVendorImportView(LoginRequiredMixin, DonationPermissionMixin, View):
    """Add vendors from an uploaded CSV, skipping the ones already listed, and say how many of each."""

    def post(self, request, slug):
        self.get_club(slug)
        self.check_donation_permission()
        upload = request.FILES.get("file")
        back = redirect("club_donation_vendors", slug=self.club.slug)
        if not upload:
            messages.error(request, "Pick a CSV file to import.")
            return back
        result = donations.import_vendors_csv(self.club, upload.read(donations.IMPORT_MAX_BYTES + 1), user=request.user)
        if result["added"] == 0 and result["problem"] and not result["skipped"] and not result["invalid"]:
            messages.error(request, result["problem"])
            return back
        summary = f"Added {result['added']}, skipped {result['skipped']} already on the list"
        if result["invalid"]:
            first = ", ".join(f"row {number} ({reason})" for number, reason in result["invalid"][:3])
            summary += f", and couldn't read {len(result['invalid'])}: {first}"
        summary += "."
        if result["problem"]:
            summary += f" {result['problem']}"
        messages.success(request, summary)
        return back


class DonationVendorDeleteView(LoginRequiredMixin, DonationPermissionMixin, View):
    """Soft-delete a vendor. Their email history goes with them from the club's view."""

    def post(self, request, pk):
        self.vendor = get_object_or_404(DonationVendor.objects.select_related("club"), pk=pk, is_deleted=False)
        self.club = self.vendor.club
        self.check_donation_permission()
        self.vendor.is_deleted = True
        self.vendor.save(update_fields=["is_deleted"])
        ClubHistory.objects.create(
            club=self.club,
            user=request.user,
            action=f"Removed donation vendor {self.vendor.name}",
            applies_to="DONATIONS",
        )
        messages.success(request, f"{self.vendor.name} removed.")
        return close_modal_response("reload-page")


class DonationEmailPreviewView(LoginRequiredMixin, DonationPermissionMixin, View):
    """Show one stored message in full, from the history list in the vendor panel."""

    def get(self, request, pk):
        email_row = get_object_or_404(DonationEmail.objects.select_related("vendor__club"), pk=pk)
        self.vendor = email_row.vendor
        self.club = self.vendor.club
        self.check_donation_permission()
        return render(
            request,
            "auctions/donation_email_modal.html",
            {
                "club": self.club,
                "vendor": self.vendor,
                "email": email_row,
                "modal_title": email_row.subject or "(no subject)",
            },
        )


class DonationUnsubscribeView(TemplateView):
    """The vendor-facing opt-out page. No login, and no way back.

    GET only offers the unsubscribe; POST performs it. Mail clients fetch every link in a message.
    """

    private_page = True

    template_name = "auctions/donation_unsubscribe.html"

    def get_vendor(self):
        return get_object_or_404(DonationVendor, uuid=self.kwargs["uuid"])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        vendor = self.get_vendor()
        context["vendor"] = vendor
        context["club"] = vendor.club
        context["already_unsubscribed"] = vendor.unsubscribed
        return context

    def post(self, request, *args, **kwargs):
        vendor = self.get_vendor()
        if not vendor.unsubscribed:
            donations.unsubscribe_vendor(vendor)
        context = self.get_context_data(**kwargs)
        context["just_unsubscribed"] = True
        context["already_unsubscribed"] = True
        return self.render_to_response(context)


class InboundDonationEmailView(DRFAPIView):
    """Webhook: record an inbound donation reply, and queue its summary.

    Called by the SES Lambda for addresses :func:`~auctions.email_routing.resolve_routing_info` reports
    as ``kind == "donation"``. Authenticated with the same ``X-Routing-Secret`` as the resolve endpoint.

    POST /api/v1/email-routing/donation/ with address, from, subject, body, message_id and recipients.
    Anything that doesn't resolve to a live vendor is dropped with a 200, since a 4xx makes SES retry.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        secret = (getattr(settings, "INBOUND_ROUTING_SECRET", "") or "").strip()
        provided = (request.META.get("HTTP_X_ROUTING_SECRET", "") or "").strip()
        if not secret or not provided or not secrets_module.compare_digest(provided, secret):
            return Response({"error": "invalid or missing routing secret"}, status=401)
        if not email_routing_enabled():
            return Response({"error": "email routing is not enabled"}, status=503)

        payload = request.data if isinstance(request.data, dict) else {}
        address = str(payload.get("address") or "").strip().lower()
        local_part = address.split("@")[0]
        match = resolve_donation_alias(local_part)
        if not match:
            # Not a donation address, or the vendor is gone.
            return Response({"status": "dropped"}, status=200)

        vendor = match["vendor"]
        sender = donations.sender_address(payload.get("from"))
        email_row, created = donations.record_incoming(
            vendor,
            sender=sender,
            recipients=str(payload.get("recipients") or address),
            subject=str(payload.get("subject") or ""),
            body=str(payload.get("body") or ""),
            message_id=str(payload.get("message_id") or ""),
        )
        if not created:
            return Response({"status": "duplicate", "email_id": email_row.pk}, status=200)

        # In a task: a model call can take longer than the Lambda waits, and a timed-out POST is
        # retried by SES. Summarizing is best-effort; the message is stored either way.
        from .tasks import summarize_donation_email

        transaction.on_commit(lambda: summarize_donation_email.delay(email_row.pk))
        return Response({"status": "recorded", "email_id": email_row.pk, "vendor": vendor.name}, status=200)
