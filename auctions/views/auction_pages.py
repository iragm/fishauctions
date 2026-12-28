"""The auction as a thing you join: the TOS, creating one, and the auction's own page."""

from urllib.parse import urlencode

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import redirect_to_login
from django.contrib.sites.models import Site
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import (
    Q,
)
from django.db.models.base import Model as Model
from django.http import (
    Http404,
    HttpResponseRedirect,
)
from django.middleware.csrf import get_token
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html
from django.utils.safestring import mark_safe
from django.views.generic import DetailView, TemplateView, View
from django.views.generic.edit import (
    CreateView,
    FormMixin,
)

from auctions import auction_survey, club_sites
from auctions.auction_listing import is_roster_only
from auctions.form_friction import FormFrictionMixin
from auctions.forms import (
    AuctionJoin,
    AuctionTOSMergeReviewForm,
    AuctionTOSMergeTargetForm,
    CreateAuctionForm,
    CreateEditAuctionTOS,
    DeleteAuctionTOS,
)
from auctions.models import (
    Auction,
    AuctionTOS,
    Club,
    ClubMember,
    Invoice,
    Lot,
    LotHistory,
)
from auctions.sample_auction import offer_sample_data
from auctions.services import (
    AUCTION_FIELDS_TO_CLONE,
    CONTACT_GATE_NEEDS_PHONE,
    DEFAULT_AUCTION_DESCRIPTION,
    LEAVE_REFUSALS,
    can_start_club_auction,
    clone_auction,
    clubs_to_link,
    ensure_club_admin,
    finish_new_auction,
    join_auction,
    leave_auction,
    leave_auction_problem,
    link_auction_to_club,
    missing_contact_info,
    paid_club_for,
    promoting_makes_it_the_clubs_current_auction,
    promotion_problem,
    readable_list,
    switch_to_club_managed,
)

from .base import (
    AuctionViewMixin,
    _ensure_invoice_renewal_state,
    _find_club_member,
    _lot_invoices,
    _recalculate_invoices,
    browser_timezone,
    check_club_permission,
    close_modal_response,
    safe_next_url,
)


class AuctionTOSDelete(LoginRequiredMixin, TemplateView, FormMixin, AuctionViewMixin):
    """Delete AuctionTOSs"""

    template_name = "auctions/auctiontos_confirm_delete.html"
    merge_template_name = "auctions/contact_merge.html"
    form_class = DeleteAuctionTOS
    model = AuctionTOS
    allow_non_admins = True

    def dispatch(self, request, *args, **kwargs):
        pk = str(kwargs.pop("pk"))
        # The route is <str:pk>.
        self.auctiontos = AuctionTOS.objects.filter(pk=pk).first() if pk.isdigit() else None
        if not self.auctiontos:
            raise Http404
        self.auction = self.auctiontos.auction
        _ = self.can_add_edit_people
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["auction"] = self.auction
        form_kwargs["auctiontos"] = self.auctiontos
        return form_kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auctiontos"] = self.auctiontos
        context["tooltip"] = ""
        context["modal_title"] = f"Delete {self.auctiontos.name}"
        return context

    def _is_merge_action(self):
        return self.request.GET.get("action") == "merge" or self.request.POST.get("action") == "merge"

    def _merge_success_url(self):
        return reverse("auction_tos_list", kwargs={"slug": self.auctiontos.auction.slug})

    def _merge_label(self, auctiontos):
        return f"{auctiontos.name} (bidder #{auctiontos.bidder_number})"

    @staticmethod
    def _is_merge_empty(value):
        return value in (None, "")

    def _get_review_initial(self, source, target, form_class):
        form = form_class(instance=target, auction=self.auction)
        initial = {}
        for field_name in form.fields:
            target_value = getattr(target, field_name, None)
            source_value = getattr(source, field_name, None)
            if self._is_merge_empty(target_value) and not self._is_merge_empty(source_value):
                initial[field_name] = source_value.pk if hasattr(source_value, "pk") else source_value
        return initial

    @staticmethod
    def _format_merge_value(value):
        if value in (None, ""):
            return "—"
        return value

    def _build_merge_rows(self, source, target, form):
        rows = []
        for field_name, field in form.fields.items():
            rows.append(
                {
                    "label": field.label,
                    "source_value": self._format_merge_value(getattr(source, field_name, None)),
                    "target_value": self._format_merge_value(getattr(target, field_name, None)),
                }
            )
        return rows

    def _render_merge_select(self, request, form):
        return render(
            request,
            self.merge_template_name,
            {
                "step": "select",
                "page_title": f"Merge user — {self.auctiontos.name}",
                "heading": "Merge user",
                "subheading": f"Auction: {self.auction}",
                "selection_form": form,
                "source_label": self._merge_label(self.auctiontos),
                "cancel_url": self._merge_success_url(),
                "action_url": request.get_full_path(),
                "action_mode": "merge",
            },
        )

    def _render_merge_review(self, request, target, form):
        return render(
            request,
            self.merge_template_name,
            {
                "step": "review",
                "page_title": f"Merge user — {self.auctiontos.name}",
                "heading": "Merge user",
                "subheading": f"Auction: {self.auction}",
                "source": self.auctiontos,
                "target": target,
                "source_label": self._merge_label(self.auctiontos),
                "target_label": self._merge_label(target),
                "review_form": form,
                "comparison_rows": self._build_merge_rows(self.auctiontos, target, form),
                "summary_lines": [
                    f"{self._merge_label(self.auctiontos)} will be deleted.",
                    f"{self._merge_label(target)} will be kept.",
                    "Won lots, sold lots, invoice adjustments, and payments will move to the kept user.",
                ],
                "target_field_name": "target",
                "cancel_url": self._merge_success_url(),
                "action_url": request.get_full_path(),
                "action_mode": "merge",
                "save_button_label": f"Save and delete {self.auctiontos.name}",
            },
        )

    def _get_merge_target(self, target_pk):
        if not str(target_pk or "").isdigit():
            raise Http404
        return get_object_or_404(AuctionTOS, pk=target_pk, auction=self.auction)

    def get(self, request, *args, **kwargs):
        if self._is_merge_action():
            form = AuctionTOSMergeTargetForm(self.auctiontos, self.auction)
            return self._render_merge_select(request, form)
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if self._is_merge_action():
            if request.POST.get("step") == "review":
                target = self._get_merge_target(request.POST.get("target"))
                review_form = AuctionTOSMergeReviewForm(request.POST, instance=target, auction=self.auction)
                if review_form.is_valid():
                    with transaction.atomic():
                        # Merge (deleting the source) before saving the target: saving the target
                        # with the source's email would trigger save()'s auto-merge in the wrong direction.
                        target.merge_duplicate(
                            self.auctiontos,
                            reason=f"merged by {request.user.username}",
                            user=request.user,
                            reviewed_fields=AuctionTOSMergeReviewForm.Meta.fields,
                        )
                        target = review_form.save()
                    messages.success(request, f"Merged {self.auctiontos.name} into {target.name}.")
                    return redirect(self._merge_success_url())
                return self._render_merge_review(request, target, review_form)
            selection_form = AuctionTOSMergeTargetForm(self.auctiontos, self.auction, request.POST)
            if selection_form.is_valid():
                target = selection_form.cleaned_data["target"]
                review_form = AuctionTOSMergeReviewForm(
                    instance=target,
                    initial=self._get_review_initial(self.auctiontos, target, AuctionTOSMergeReviewForm),
                    auction=self.auction,
                )
                return self._render_merge_review(request, target, review_form)
            return self._render_merge_select(request, selection_form)
        form = self.get_form()
        if form.is_valid():
            success_url = reverse("auction_tos_list", kwargs={"slug": self.auctiontos.auction.slug})
            # Deleting an AuctionTOS cascades its invoice, so require a merge when one exists.
            performing_merge = bool(form.cleaned_data.get("merge_with")) and not form.cleaned_data.get("delete_lots")
            if not performing_merge and Invoice.objects.filter(auctiontos_user=self.auctiontos).exists():
                messages.error(
                    request,
                    f"{self.auctiontos.name} has an invoice, so deleting them would erase their payment history. "
                    "Merge them into another user instead.",
                )
                return self.form_invalid(form)
            if form.cleaned_data["delete_lots"]:
                sold_lots = Lot.objects.exclude(is_deleted=True).filter(auctiontos_seller=self.auctiontos)
                won_lots = Lot.objects.exclude(is_deleted=True).filter(auctiontos_winner=self.auctiontos)
                # The other side of each lot: its buyer, or the seller who just lost the sale.
                touched_invoices = []
                for lot in sold_lots:
                    touched_invoices += _lot_invoices(lot)
                    lot.delete()
                for lot in won_lots:
                    touched_invoices += _lot_invoices(lot)
                    LotHistory.objects.create(
                        lot=lot,
                        user=request.user,
                        message=f"{request.user.username} has removed {self.auctiontos} from this auction, this lot no longer has a winner.",
                        notification_sent=True,
                        bid_amount=0,
                        changed_price=True,
                        seen=True,
                    )
                    lot.auctiontos_winner = None
                    lot.winning_price = None
                    lot.active = True
                    lot.save()
                _recalculate_invoices(touched_invoices)
                self.auction.create_history(
                    applies_to="USERS", action=f"Deleted {self.auctiontos.name}", user=request.user
                )
                self.auctiontos.delete()
            elif form.cleaned_data["merge_with"]:
                new_auctiontos = AuctionTOS.objects.get(pk=form.cleaned_data["merge_with"])
                new_auctiontos.merge_duplicate(
                    self.auctiontos, reason=f"merged by {request.user.username}", user=request.user
                )
            else:
                self.auction.create_history(
                    applies_to="USERS", action=f"Deleted {self.auctiontos.name}", user=request.user
                )
                self.auctiontos.delete()
            return redirect(success_url)
        else:
            return self.form_invalid(form)


class AuctionTOSAdmin(LoginRequiredMixin, TemplateView, FormMixin, AuctionViewMixin):
    """Creation and management for AuctionTOSs"""

    template_name = "auctions/generic_admin_form.html"
    form_class = CreateEditAuctionTOS
    model = AuctionTOS
    allow_non_admins = True  # we gate via can_add_edit_people for finer control

    def dispatch(self, request, *args, **kwargs):
        # Creating has its own route (auctiontos_create, by slug); auctiontosadmin edits a participant by id.
        # A digit pk is always a participant, so an all-digit auction slug can't be read as one. A non-digit
        # pk is an auction slug from a link made before the create route existed.
        self.auctiontos = None
        if "slug" in kwargs:
            pk = None
            slug = kwargs.pop("slug")
        else:
            pk = str(kwargs.pop("pk"))
            slug = None if pk.isdigit() else pk
        if pk and not slug:
            self.auctiontos = AuctionTOS.objects.filter(pk=pk).select_related("auction").first()
            if not self.auctiontos:
                raise Http404
            self.auction = self.auctiontos.auction
            self.is_edit_form = True
        else:
            self.auction = Auction.objects.filter(slug=slug, is_deleted=False).first()
            if not self.auction:
                raise Http404
            self.is_edit_form = False
        _ = self.can_add_edit_people  # raises PermissionDenied if not allowed
        if self.auction.is_club_managed:
            if self.is_edit_form and self.auctiontos and self.auctiontos.clubmember_id:
                target = reverse("clubmember_admin", kwargs={"pk": self.auctiontos.clubmember_id})
                target += f"?tos={self.auctiontos.pk}"
                return redirect(target)
            if not self.is_edit_form:
                # Creating a new user — redirect to club member create form.
                target = reverse("clubmember_create", kwargs={"slug": self.auction.club.slug})
                if self.auction.manage_users_through_club == "checkin":
                    target += f"?auction={self.auction.slug}"
                return redirect(target)
            # An existing TOS without a club member link uses the regular form.
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["auction"] = self.auction
        form_kwargs["is_edit_form"] = self.is_edit_form
        form_kwargs["auctiontos"] = self.auctiontos
        # Pre-populate new-user form from GET params (name, email, phone)
        if not self.is_edit_form and self.request.method == "GET":
            prefill = {}
            for field in ("name", "email", "phone"):
                val = self.request.GET.get(field, "").strip()
                if val:
                    prefill[field if field != "phone" else "phone_number"] = val
            if prefill:
                form_kwargs.setdefault("initial", {}).update(prefill)
        return form_kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if not self.is_edit_form and self.auction.is_online:
            context["tooltip"] = (
                "This is an online auction: users should join through this site. You probably don't want to add them here."
            )
        context["unsold_lot_warning"] = ""
        if self.auctiontos:
            try:
                invoice = self.auctiontos.invoice
                _ensure_invoice_renewal_state(invoice)
                invoice_string = invoice.invoice_summary_short
                context["top_buttons"] = render_to_string("invoice_buttons.html", {"invoice": invoice})
                context["unsold_lot_warning"] = invoice.unsold_lot_warning
                context["square_payment_hint"] = invoice.square_payment_hint
            except AttributeError:
                invoice = None
                invoice_string = ""
            context["modal_title"] = f"{self.auctiontos.name} {invoice_string}"
        else:
            context["modal_title"] = "Add new user"
        if self.auctiontos:
            context["invoice"] = self.auctiontos.invoice
            context["is_admin"] = True
        # for real time form validation
        extra_script = "<script>"
        if self.auctiontos:
            extra_script += f"var pk={self.auctiontos.pk};"
        else:
            extra_script += "var pk=null;"
        extra_script += f"""var validation_url = '{reverse("auctiontos_validation", kwargs={"slug": self.auction.slug})}';
                            var csrf_token = '{get_token(self.request)}';"""
        extra_script += """

    function setFieldInvalid(fieldId, message, is_invalid) {
        var field = document.getElementById(fieldId);
        if (!field) return;

        var feedbackId = fieldId + "_feedback";
        var feedback = document.getElementById(feedbackId);

        if (is_invalid) {
            field.classList.add("is-invalid");
            var existing_error = document.getElementById( "error_1_"+fieldId);
            if (existing_error) {
                existing_error.remove();
            }
            if (feedback) {
                feedback.remove();
            }
            feedback = document.createElement("div");
            feedback.id = feedbackId;
            feedback.className = "invalid-feedback";
            field.parentNode.appendChild(feedback);

            feedback.textContent = message;
        } else {
            field.classList.remove("is-invalid");
            if (feedback) {
                feedback.remove();
            }
        }
    }

    function showAutocomplete(response, remove) {
        var feedback = document.getElementById('id_name_feedback');
        if (feedback) {
            feedback.remove();
        }
        if (remove) {
            return;
        }
        feedback = document.createElement("div");
        feedback.id = "id_name_feedback";
        feedback.className = "valid-feedback d-block cursor-pointer";
        var buttonText = response.id_email ? "Click to use " + response.id_email : "Click to fill in details";
        // textContent: the email is whatever was stored, not necessarily an address.
        var button = document.createElement("button");
        button.setAttribute("role", "button");
        button.className = "btn btn-sm btn-info";
        button.id = "autocompleteTosForm";
        button.textContent = buttonText;
        feedback.appendChild(button);
        var autocomplete = response;
        document.getElementById('id_name').parentNode.appendChild(feedback);

        //setTimeout(function() {
            var link = document.getElementById('autocompleteTosForm');
            link.addEventListener('click', function(event) {
            event.preventDefault();

            for (var key in autocomplete) {
                console.log(key);
                if (autocomplete.hasOwnProperty(key)) {
                    var element = document.getElementById(key);
                    if (element) {
                        if (element.type !== "checkbox" && element.value === "") {
                            element.value = autocomplete[key] || '';
                        }
                        if (element.type === "checkbox") {
                            element.checked = autocomplete[key] === true;
                        }
                    }
                }
            }

            });
            link.focus();
        //}, 40);

    }

    function hasAutocompleteData(response) {
        return !!(response.id_email || response.id_address || response.id_phone_number || response.id_memo);
    }


    function setFieldNote(fieldId, message) {
        var field = document.getElementById(fieldId);
        if (!field) return;

        var noteId = fieldId + "_note";
        var note = document.getElementById(noteId);
        if (note) {
            note.remove();
        }

        if (!message) {
            return;
        }

        note = document.createElement("div");
        note.id = noteId;
        note.className = "text-warning small mt-1";
        note.textContent = message;
        field.parentNode.appendChild(note);
    }

    function validateField() {
        var data = {
            pk: pk,
            name: $("#id_name").val(),
            bidder_number: $("#id_bidder_number").val(),
            email: $("#id_email").val(),
        };

        $.ajax({
            url: validation_url,
            type: "POST",
            data: data,
            headers: { "X-CSRFToken": csrf_token },
            success: function (response) {
                if (response.name_tooltip) {
                    setFieldNote("id_name", response.name_tooltip);
                    showAutocomplete(response, true)
                } else if (hasAutocompleteData(response)) {
                    setFieldNote("id_name", "");
                    showAutocomplete(response)
                } else {
                    setFieldNote("id_name", "");
                    showAutocomplete(response, true)
                }
                if (response.email_tooltip) {
                    setFieldInvalid("id_email", response.email_tooltip, true);
                } else {
                    setFieldInvalid("id_email", response.email_tooltip, false);
                }
                if (response.bidder_number_tooltip) {
                    setFieldInvalid("id_bidder_number", response.bidder_number_tooltip, true);
                } else {
                    setFieldInvalid("id_bidder_number", response.bidder_number_tooltip, false);
                }
            }
        });
    }

    $("#id_bidder_number, #id_name, #id_email").on("blur", validateField);
        </script>"""
        # S308: a literal script above; the only interpolation is the csrf token.
        context["extra_script"] = mark_safe(extra_script)  # noqa: S308
        return context

    def post(self, request, *args, **kwargs):
        form = self.get_form()
        if form.is_valid():
            if self.auctiontos:
                obj = self.auctiontos
                if form.has_changed():
                    self.auction.create_history(
                        applies_to="USERS",
                        action=f"Edited {obj.name}: ",
                        user=request.user,
                        form=form,
                    )
            else:
                obj = AuctionTOS.objects.create(
                    auction=self.auction,
                    pickup_location=form.cleaned_data["pickup_location"],
                    manually_added=True,
                )
                self.auction.create_history(
                    applies_to="USERS",
                    action=f"Added {form.cleaned_data['name']}",
                    user=request.user,
                )
            obj.bidder_number = form.cleaned_data["bidder_number"]
            obj.pickup_location = form.cleaned_data["pickup_location"]
            obj.name = form.cleaned_data["name"]
            obj.email = form.cleaned_data["email"]
            obj.phone_number = form.cleaned_data["phone_number"]
            obj.address = form.cleaned_data["address"]
            # Making someone an auction admin is the auction admin's call: this view also opens for club
            # add/edit-people, who could otherwise tick it on their own row.
            if self.auction.permission_check(request.user):
                obj.is_admin = form.cleaned_data["is_admin"]
            obj.bidding_allowed = form.cleaned_data["bidding_allowed"]
            obj.selling_allowed = form.cleaned_data["selling_allowed"]
            obj.is_club_member = form.cleaned_data["is_club_member"]
            obj.memo = form.cleaned_data["memo"]
            obj.save()
            return close_modal_response("reload-page")
        else:
            name = form.cleaned_data.get("name")
            if not name:
                self.get_form().add_error("name", "Name is required")
            return self.form_invalid(form)


class AuctionConfirmView(LoginRequiredMixin, TemplateView):
    """Choose between creating a club auction and selling a single item."""

    template_name = "auction_confirm.html"

    def dispatch(self, request, *args, **kwargs):
        # Check if user has permission to create auctions
        auction_creation_allowed = False
        if self.request.user.is_authenticated and self.request.user.userdata.can_create_club_auctions:
            auction_creation_allowed = True
        if self.request.user.is_superuser:
            auction_creation_allowed = True
        if not auction_creation_allowed:
            # If user can't create auctions, redirect them directly to selling
            return redirect("selling")
        return super().dispatch(request, *args, **kwargs)


def _add_club_admins_as_auction_tos(auction, requesting_user):
    """Add club members with admin or manage_auctions permission as auction admins. Needs a club and a
    pickup location; skips the requesting user.
    """
    if not auction.club:
        return
    default_location = auction.location_qs.first()
    if not default_location:
        return
    manage_auctions_members = (
        ClubMember.objects.filter(
            club=auction.club,
            is_deleted=False,
        )
        .filter(Q(permission_manage_auctions=True) | Q(permission_admin=True))
        .exclude(user=requesting_user)
        .distinct()
    )
    for member in manage_auctions_members:
        existing_tos = None
        if member.user:
            existing_tos = AuctionTOS.objects.filter(auction=auction, user=member.user).first()
        if not existing_tos and member.email:
            existing_tos = AuctionTOS.objects.filter(auction=auction, email=member.email).first()
        if not existing_tos:
            AuctionTOS.objects.create(
                auction=auction,
                user=member.user,
                pickup_location=default_location,
                name=member.display_name,
                email=member.email or "",
                phone_number=member.phone_number or "",
                address=member.address or "",
                is_admin=True,
                manually_added=True,
            )
            auction.create_history(
                applies_to="USERS",
                action=f"Automatically added {member.display_name} as auction admin because of their club role in '{auction.club}'.",
                user=None,
            )


class AuctionCreateView(LoginRequiredMixin, FormFrictionMixin, CreateView):
    """Creating a new auction."""

    model = Auction
    template_name = "auction_create_form.html"
    form_class = CreateAuctionForm
    redirect_url = None  # really only used if this is a cloned auction
    cloned_from = None

    #: See :data:`auctions.services.AUCTION_FIELDS_TO_CLONE`; tests read it here.
    fields_to_clone = AUCTION_FIELDS_TO_CLONE

    def dispatch(self, request, *args, **kwargs):
        """Both gates run before the view: ``can_create_club_auctions`` and contact info.

        The contact-info page is where organizers set their club, which ``Auction.club`` is filled from
        (:func:`~auctions.services.finish_new_auction`).
        """
        if not request.user.is_authenticated:
            # Before the gates, which would otherwise send a signed-out visitor to support.
            return self.handle_no_permission()
        auction_creation_allowed = False
        if self.request.user.is_authenticated and self.request.user.userdata.can_create_club_auctions:
            auction_creation_allowed = True
        if self.request.user.is_superuser:
            auction_creation_allowed = True
        if not auction_creation_allowed:
            messages.error(request, "Your account can't create auctions yet; send us a message to get access.")
            return redirect(reverse("support"))
        missing = missing_contact_info(request.user, require_phone=True)
        if missing:
            # Session flag so the page asks for the phone; see services.CONTACT_GATE_NEEDS_PHONE.
            request.session[CONTACT_GATE_NEEDS_PHONE] = True
            messages.error(request, f"Please add your {readable_list(missing)} before creating an auction")
            return redirect(f"{reverse('contact_info')}?{urlencode({'next': request.get_full_path()})}")
        return super().dispatch(request, *args, **kwargs)

    def get_success_url(self):
        if self.redirect_url:
            return self.redirect_url
        else:
            messages.success(
                self.request,
                "Auction created!  Now, create a location to exchange lots.",
            )
            return reverse("create_auction_pickup_location", kwargs={"slug": self.object.slug})

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["title"] = "New auction"
        context["new"] = True
        userData = self.request.user.userdata
        # For suggesting auction names in auction_create_form.html.
        context["club"] = ""
        club = userData.club
        asked = self.request.GET.get("club")
        if asked:
            named = Club.objects.filter(slug=asked).first()
            if named and can_start_club_auction(self.request.user, named):
                club = named
                context["club_slug"] = named.slug
        if club:
            context["club"] = str(club)
            if club.abbreviation:
                context["club"] = club.abbreviation
        if settings.ENABLE_CLUB_FINDER and not club:
            context["show_club_tip"] = True
        return context

    def get_form_kwargs(self, *args, **kwargs):
        kwargs = super().get_form_kwargs(*args, **kwargs)
        kwargs["user"] = self.request.user
        kwargs["user_timezone"] = browser_timezone(self.request)
        data = self.request.GET.copy()
        self.cloned_from = data.get("copy", None)
        kwargs["cloned_from"] = self.cloned_from
        return kwargs

    def form_valid(self, form, **kwargs):
        """Create the auction: ``?clone=true`` copies ``cloned_from`` via :func:`auctions.services.clone_auction`,
        ``?online`` makes an online one, otherwise in-person.
        """
        # Keys, not str(GET): a ?club= slug may contain "online" or "clone".
        if "clone" in self.request.GET:
            source = Auction.objects.filter(slug=form.cleaned_data["cloned_from"], is_deleted=False).first()
            # you still don't get to clone auctions that aren't yours...
            if source and source.permission_check(self.request.user):
                self.object = clone_auction(
                    source,
                    title=form.cleaned_data["title"],
                    date_start=form.cleaned_data["date_start"],
                    created_by=self.request.user,
                )
                # Locations are almost certain, so go to the auction page.
                self.redirect_url = self.object.get_absolute_url()
                return HttpResponseRedirect(self.get_success_url())
            # Nothing to copy or not theirs: make a fresh one.
        auction = form.save(commit=False)
        auction.created_by = self.request.user
        auction.promote_this_auction = False  # all auctions start not promoted
        auction.date_start = form.cleaned_data["date_start"]
        auction.is_online = self.request.GET.get("type") == "online" or "online" in self.request.GET
        for name, value in Auction.starting_values(auction.is_online).items():
            setattr(auction, name, value)
        if not auction.summernote_description:
            auction.summernote_description = DEFAULT_AUCTION_DESCRIPTION
        run_duration = timezone.timedelta(days=7)
        if auction.is_online:
            auction.date_end = auction.date_start + run_duration
            if not auction.lot_submission_end_date:
                auction.lot_submission_end_date = auction.date_end
            if not auction.lot_submission_start_date:
                auction.lot_submission_start_date = auction.date_start
        else:
            auction.date_end = None
            if not auction.lot_submission_end_date:
                auction.lot_submission_end_date = auction.date_start
            if not auction.lot_submission_start_date:
                auction.lot_submission_start_date = auction.date_start - run_duration
            if not auction.date_online_bidding_starts:
                auction.date_online_bidding_starts = auction.date_start - run_duration
            if not auction.date_online_bidding_ends:
                auction.date_online_bidding_ends = auction.date_start
        # The club page's "Create a new club auction" names its club; only one this person may file in.
        asked = self.request.GET.get("club")
        club = Club.objects.filter(slug=asked).first() if asked else None
        if club and can_start_club_auction(self.request.user, club):
            auction.club = club
        auction.save()
        if not auction.is_online:
            # let's route in-person auctions to the rule page next
            self.redirect_url = auction.get_edit_url()
        finish_new_auction(auction, self.request.user)
        return super().form_valid(form)


class AuctionPageAction(LoginRequiredMixin, AuctionViewMixin, View):
    """The auction page's banner buttons, POSTed: hide a setup prompt, or, for site staff, trust the
    creator or make them an admin of their club. These were query-string flags on the page itself, so
    a link or an ``<img>`` could set them.
    """

    #: action -> (field, on what, who may). "admin" is any auction admin; "creator" the creator only.
    DISMISSALS = {
        "dismiss_promo_banner": ("dismissed_promo_banner", "auction", "admin"),
        "dismiss_customize_event_banner": ("dismissed_customize_event_banner", "auction", "admin"),
        "dismiss_club_managed_banner": ("dismissed_club_managed_banner", "auction", "admin"),
        "dismiss_link_club_banner": ("dismissed_link_club_banner", "auction", "creator"),
        "dismiss_paypal_banner": ("dismissed_paypal_banner", "auction", "creator"),
        "dismiss_square_banner": ("dismissed_square_banner", "auction", "creator"),
        "never_show_paypal_connect": ("never_show_paypal_connect", "userdata", "creator"),
        "never_show_square_connect": ("never_show_square_connect", "userdata", "creator"),
    }
    NEVER_SHOW_MESSAGES = {
        "never_show_paypal_connect": "You won't see the PayPal connection prompt again.  You can always "
        "enable PayPal under Preferences>More>Connect your PayPal account.",
        "never_show_square_connect": "You won't see the Square connection prompt again.  You can always "
        "enable Square under Preferences>More>Connect your Square account.",
    }

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action", "")
        if action in self.DISMISSALS:
            field, target, who = self.DISMISSALS[action]
            # created_by is nullable.
            if who == "creator" and self.auction.created_by_id != request.user.pk:
                raise PermissionDenied()
            row = self.auction if target == "auction" else request.user.userdata
            setattr(row, field, True)
            row.save(update_fields=[field])
            if action in self.NEVER_SHOW_MESSAGES:
                messages.info(request, self.NEVER_SHOW_MESSAGES[action])
        elif action == "switch_to_club_managed":
            self.require_auction_admin()
            if switch_to_club_managed(self.auction, request.user):
                messages.success(request, f"Users in this auction are now managed through {self.auction.club}.")
            elif not self.auction.club_id or not check_club_permission(
                request.user, self.auction.club, "permission_manage_auctions"
            ):
                raise PermissionDenied()
        elif action == "promote":
            # The rules page's "promote this auction" setting, with its checks (services.promotion_problem).
            self.require_auction_admin()
            problem = promotion_problem(self.auction)
            if problem:
                messages.error(request, problem)
            elif not self.auction.promote_this_auction:
                self.auction.promote_this_auction = True
                self.auction.save(update_fields=["promote_this_auction"])
                self.auction.create_history(
                    "RULES",
                    action="Edited promote this auction",
                    user=request.user,
                    changed_fields={"promote_this_auction": {"from": False, "to": True}},
                )
                if promoting_makes_it_the_clubs_current_auction(self.auction, False):
                    messages.info(request, f"This is now the current auction for {self.auction.club.name}.")
                else:
                    messages.success(request, "This auction is now promoted.")
        elif action == "link_club":
            # Only a club the banner offered this person; the same rule decides both.
            club = next(
                (
                    club
                    for club in clubs_to_link(self.auction, request.user)
                    if str(club.pk) == request.POST.get("club")
                ),
                None,
            )
            if club is None:
                raise PermissionDenied()
            link_auction_to_club(
                self.auction, club, note="from the auction page", actor=request.user, grant_admin=False
            )
            # What a club auction gets when it is created that way (services.finish_new_auction).
            _add_club_admins_as_auction_tos(self.auction, request.user)
            if self.auction.use_scientific_name and not club.keeps_aquatic:
                self.auction.use_scientific_name = False
                self.auction.save(update_fields=["use_scientific_name"])
            messages.success(request, f"This is now a {club.name} auction.")
        elif action == "trust_creator" and request.user.is_superuser and self.auction.created_by:
            userdata = self.auction.created_by.userdata
            userdata.is_trusted = True
            userdata.save(update_fields=["is_trusted"])
            messages.success(request, f"{self.auction.created_by.username} is now trusted")
        elif action == "make_creator_club_admin" and request.user.is_superuser and self.auction.created_by:
            self._make_creator_club_admin(request)
        else:
            raise PermissionDenied()
        return redirect(self.auction.get_absolute_url())

    def _make_creator_club_admin(self, request):
        offer = creator_club_admin_offer(self.auction)
        if offer is None:
            # The page was stale: the creator is already an admin and nothing is left to file.
            return
        creator = self.auction.created_by
        creator_club = offer[0]
        # Count before saving: granting permission_admin files these auctions via a signal, but only into
        # the creator's account club (signals._associate_auctions_for_member), so only then are they filed.
        files_clubless = creator_club == getattr(creator.userdata, "club", None)
        assigned_count = (
            Auction.objects.filter(created_by=creator, club__isnull=True, is_deleted=False).count()
            if files_clubless
            else 0
        )
        # Shared with the unlinked auctions page and the link_auction_to_club proposal.
        note = "via the auction admin panel" + (
            f", assigning {assigned_count} auction(s) to the club" if assigned_count else ""
        )
        newly_admin = ensure_club_admin(creator_club, creator, note=note, actor=request.user)
        if not newly_admin and assigned_count:
            # Already an admin, so no save fires the filing signal; file them directly.
            for clubless in Auction.objects.filter(created_by=creator, club__isnull=True, is_deleted=False):
                link_auction_to_club(clubless, creator_club, note=note, actor=request.user, grant_admin=False)
        messages.success(
            request,
            f"{creator.username} is now an admin of {creator_club.name}"
            + (f" and {assigned_count} auction(s) assigned to club" if assigned_count else ""),
        )


def creator_club_admin_offer(auction):
    """The club the superuser "make creator club admin" button grants, as ``(club, source)``, or ``None``.

    An auction filed under a club offers that club only, and only while the creator holds no role there:
    a club that gave its organizer only "manage auctions" chose not to make them an admin. A clubless
    auction falls back to the creator's account club, which may be stale, so ``source`` says which one it
    is; that offer stays while the auction still needs filing. Page and POST both read this.
    """
    from .base import CLUB_PERMISSION_FIELDS

    creator = auction.created_by
    if not creator:
        return None
    if auction.club_id:
        club, source = auction.club, "auction's club"
    else:
        club, source = getattr(getattr(creator, "userdata", None), "club", None), "account club"
        if club is None:
            return None
    if auction.club_id:
        roles = Q()
        for field in CLUB_PERMISSION_FIELDS:
            roles |= Q(**{field: True})
        if club.members.filter(roles, user=creator, is_deleted=False).exists():
            return None
    return club, source


class AuctionInfo(FormFrictionMixin, FormMixin, DetailView, AuctionViewMixin):
    """Main view of a single auction"""

    template_name = "auction.html"
    model = Auction
    form_class = AuctionJoin
    rewrite_url = None
    auction = None
    allow_non_admins = True

    def get_object(self, *args, **kwargs):
        if self.auction:
            self.object = self.auction
        else:
            try:
                auction = Auction.objects.get(slug=self.kwargs.get(self.slug_url_kwarg), is_deleted=False)
                self.auction = auction
                self.object = self.auction
            except Auction.DoesNotExist:
                msg = "No auctions found matching the query"
                raise Http404(msg)
        return self.object

    def get_success_url(self):
        return safe_next_url(self.request, self.auction.view_lot_link)

    def get_form_kwargs(self):
        form_kwargs = super().get_form_kwargs()
        form_kwargs["user"] = self.request.user
        form_kwargs["auction"] = self.auction
        form_kwargs["next_url"] = self.request.GET.get("next")
        return form_kwargs

    def dispatch(self, request, *args, **kwargs):
        auction = self.get_object()
        if auction.permission_check(request.user):
            if not auction.all_location_count:
                messages.info(
                    self.request,
                    format_html(
                        "You haven't added any pickup locations to this auction yet. <a href='{}'>Add one now</a>",
                        reverse("create_auction_pickup_location", kwargs={"slug": auction.slug}),
                    ),
                    extra_tags="safe",
                )
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Tags page views with this auction; see base_page_view.html.
        context["page_view_auction"] = self.auction.pk
        context["pickup_locations"] = self.auction.locations
        current_site = Site.objects.get_current()
        context["domain"] = current_site.domain
        # On the club's own website once it has one, so a shared auction keeps the club's look.
        auction_path = reverse("auction_main", kwargs={"slug": self.auction.slug}, urlconf=settings.ROOT_URLCONF)
        context["share_url"] = club_sites.share_origin(self.auction.club) + auction_path
        context["google_maps_api_key"] = settings.LOCATION_FIELD["provider.google.api_key"]
        # What the club wrote for the auction's calendar event (the speaker, doors at 6:30), above the rules.
        from auctions.models import ClubEvent

        club_event = (
            ClubEvent.objects.filter(auction=self.auction, is_deleted=False).select_related("club", "auction").first()
        )
        if club_event and (
            club_event.own_details or club_event.image or club_event.facebook_event_url or club_event.discord_url
        ):
            context["club_event"] = club_event
        # Posts to the club page's own "make current", so the same club permission as there.
        context["can_make_current_auction"] = bool(
            self.auction.club_id
            and self.auction.club.current_auction_id != self.auction.pk
            and (
                check_club_permission(self.request.user, self.auction.club, "permission_admin")
                or check_club_permission(self.request.user, self.auction.club, "permission_manage_auctions")
            )
        )
        context["offer_sample_data"] = offer_sample_data(self.auction, self.request.user)
        # In place of the setup checklist: see Auction.offers_club_managed_switch.
        context["offer_club_managed_switch"] = bool(
            self.auction.club_id
            and self.auction.copy_users_when_copying_this_auction
            and self.is_auction_admin
            and check_club_permission(self.request.user, self.auction.club, "permission_manage_auctions")
            and self.auction.offers_club_managed_switch
        )
        # "This auction isn't linked to a club": see services.clubs_to_link.
        context["link_club_offers"] = clubs_to_link(self.auction, self.request.user)
        # Superusers: offer "make club admin"; see creator_club_admin_offer for which club.
        if self.request.user.is_superuser:
            offer = creator_club_admin_offer(self.auction)
            if offer:
                context["can_make_club_admin"] = True
                context["creator_club"], context["creator_club_source"] = offer
        if self.auction.closed:
            context["ended"] = True
            following = self.auction.next_club_auction
            if following:
                ended_message = format_html(
                    "This auction has ended: <a href='{}'>view lots</a>, or join the next one, <a href='{}'>{}</a>.",
                    self.auction.view_lot_link,
                    following.get_absolute_url(),
                    following.title,
                )
            else:
                ended_message = format_html(
                    "This auction has ended.  You can't bid on anything, but you can still <a href='{}'>view lots</a>.",
                    self.auction.view_lot_link,
                )
            messages.info(self.request, ended_message, extra_tags="safe")
        else:
            context["ended"] = False

        existingTos = None
        existing_club_member = None

        if self.request.user.is_authenticated:
            tos = AuctionTOS.objects.filter(user=self.request.user, auction=self.auction).first()
            existing_club_member = _find_club_member(self.auction.club, self.request.user, self.request.user.email)
            if tos and (tos.needs_pickup_location or is_roster_only(tos)):
                # The club added them; the page offers Join as it would anyone, and only that lists the
                # auction for them (auction_listing).
                tos = None
            if tos:
                existingTos = tos.pickup_location
                context["hasChosenLocation"] = existingTos.pk if existingTos else False
                context["joined"] = True
                context["leave_problem"] = leave_auction_problem(tos)
                context["leave_refusal"] = LEAVE_REFUSALS.get(context["leave_problem"], "")
                context["leave_paid_club"] = None if context["leave_problem"] else paid_club_for(tos)
            else:
                context["hasChosenLocation"] = False
                existingTos = self._only_location()
        else:
            context["hasChosenLocation"] = False
            existingTos = self._only_location()
        # The multi-location tabs open on the viewer's own location, else the first, never an empty box.
        location_pks = [location.pk for location in context["pickup_locations"]]
        context["open_location_pk"] = (
            context["hasChosenLocation"]
            if context["hasChosenLocation"] in location_pks
            else (location_pks[0] if location_pks else None)
        )
        context["show_club_join_message"] = bool(
            self.request.user.is_authenticated
            and self.auction.is_club_managed
            and self.auction.club
            and not existing_club_member
        )
        context["active_tab"] = "main"
        # Check if user has lots in this auction
        if self.request.user.is_authenticated:
            context["user_has_lots"] = (
                Lot.objects.exclude(is_deleted=True)
                .filter(auction=self.auction, auctiontos_seller__user=self.request.user)
                .exists()
            )
        else:
            context["user_has_lots"] = False
        # created_by is nullable.
        if self.request.user.is_authenticated and self.request.user.pk == self.auction.created_by_id:
            invalidPickups = self.auction.pickup_locations_before_end
            if invalidPickups:
                messages.info(
                    self.request,
                    format_html(
                        "<a href='{}'>Some pickup times</a> are set before the end date of the auction", invalidPickups
                    ),
                    extra_tags="safe",
                )
            nonLogicalTimes = self.auction.has_non_logical_times
            if nonLogicalTimes:
                messages.info(
                    self.request,
                    format_html(
                        "<a href='{}'>Auction start or end time</a> should be set to a logical time like 14:30 or 09:00",
                        nonLogicalTimes,
                    ),
                    extra_tags="safe",
                )
            if self.auction.time_start_is_at_night and not self.auction.is_online:
                messages.info(
                    self.request,
                    format_html(
                        "You know your auction is starting in the middle of the night, right? <a href='{}'>Click here to change when bidding opens</a> and remember that it's in 24 hour time",
                        reverse("edit_auction", kwargs={"slug": self.auction.slug}),
                    ),
                    extra_tags="safe",
                )

        if "form" not in kwargs:
            context["form"] = AuctionJoin(
                user=self.request.user,
                auction=self.auction,
                next_url=self.request.GET.get("next"),
                joined=context.get("joined", False),
                initial={
                    "user": getattr(self.request.user, "id", None),
                    "auction": self.auction.pk,
                    "pickup_location": existingTos,
                },
            )
        context["rewrite_url"] = self.rewrite_url
        if self.auction.club:
            from auctions.email_routing import email_routing_enabled

            if email_routing_enabled():
                context["auction_contact_email"] = self.auction.sender_email
            else:
                context["auction_contact_email"] = self.auction.club.contact_email_for(self.request.user)
        else:
            context["auction_contact_email"] = None
        if context.get("joined") and context["leave_problem"]:
            context["leave_contact_email"] = self._organizer_email(context["auction_contact_email"])
        return context

    def _only_location(self):
        """The location a hidden picker fills in: the auction's only one, mail included, else ``None``."""
        return self.auction.locations[0] if self.auction.all_location_count == 1 else None

    def form_invalid(self, form):
        """Errors on fields the page doesn't show become messages, so pressing Join never does nothing."""
        for name, errors in form.errors.items():
            field = form.fields.get(name)
            if field is not None and not field.widget.is_hidden:
                continue
            if name == "pickup_location":
                messages.error(self.request, "Choose a pickup location to join.")
            else:
                for error in errors:
                    messages.error(self.request, error)
        return super().form_invalid(form)

    def _organizer_email(self, club_email):
        """Who "Email the organizer" writes to: the club's address, else the auction's routed one, else the
        creator's, only if they made it visible.
        """
        from auctions.email_routing import email_routing_enabled

        if club_email:
            return club_email
        if email_routing_enabled():
            return self.auction.sender_email
        creator = self.auction.created_by
        if creator and getattr(getattr(creator, "userdata", None), "email_visible", False):
            return creator.email
        return None

    def post(self, request, *args, **kwargs):
        """Join, via ``services.join_auction``."""
        auction = self.auction
        if not request.user.is_authenticated:
            # Join shows to everyone; signing in brings them back to the rules (and their ?next=) to join.
            return redirect_to_login(request.get_full_path())
        form = self.get_form()
        if form.is_valid():
            if getattr(form, "asks_name", False):
                request.user.first_name, request.user.last_name = form.name_parts()
                request.user.save(update_fields=["first_name", "last_name"])
            _tos, _created, problem = join_auction(
                request.user,
                auction,
                form.cleaned_data["pickup_location"],
                time_spent_reading_rules=form.cleaned_data["time_spent_reading_rules"],
                hold_for_second_pickup=form.cleaned_data.get("hold_for_second_pickup"),
            )
            if problem == "email":
                return redirect(f"{reverse('reverify_email')}?{urlencode({'next': auction.get_absolute_url()})}")
            if problem == "name":
                messages.error(self.request, "Add your name to join")
                return redirect(f"{reverse('contact_info')}?next={auction.get_absolute_url()}")
            if problem == "phone_number":
                messages.error(self.request, "This auction requires a phone number before you can join")
                return redirect(f"{reverse('contact_info')}?next={auction.get_absolute_url()}")
            if problem == "address":
                messages.error(
                    self.request,
                    "You have to set your address before you can choose pickup by mail",
                )
                return redirect(f"{reverse('contact_info')}?next={auction.get_absolute_url()}")
            return self.form_valid(form)
        return self.form_invalid(form)


class AuctionLeave(LoginRequiredMixin, View):
    """The X next to Join: undoes your own join, and nothing more (``services.leave_auction_problem``)."""

    def post(self, request, slug):
        auction = get_object_or_404(Auction, slug=slug, is_deleted=False)
        tos = AuctionTOS.objects.filter(user=request.user, auction=auction).first()
        if tos:
            problem = leave_auction(tos)
            if problem:
                messages.error(request, LEAVE_REFUSALS[problem])
            else:
                messages.success(request, f"You've left {auction}.")
        return redirect(auction.get_absolute_url())


class AuctionSurvey(TemplateView):
    """ "How was <auction>?" for one participant, signed in or holding their invoice's link.

    An emailed button opens this with ``?answer=``, and the page posts it from JavaScript: a GET never
    records, since mail scanners open every link in a message (``auctions.auction_survey``).
    """

    template_name = "auction_survey.html"

    def dispatch(self, request, *args, **kwargs):
        self.auction = get_object_or_404(Auction, slug=kwargs.pop("slug"), is_deleted=False)
        self.token = (request.POST.get("uuid") or request.GET.get("uuid") or "").strip()
        self.tos = auction_survey.participant(self.auction, request.user, self.token)
        if self.tos is None:
            if not self.token and not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path())
            raise Http404
        if not self.auction.post_auction_survey:
            return redirect(self.auction.get_absolute_url())
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        if "answer" in request.POST:
            if auction_survey.record_answer(self.tos, request.POST["answer"]):
                if self.token:
                    auction_survey.verify_email(self.tos)
                messages.success(request, "Thanks, got it.")
        if "comments" in request.POST:
            auction_survey.record_comments(self.tos, request.POST["comments"])
            messages.success(request, "Thanks for the feedback!")
        return redirect(auction_survey.survey_url(self.auction, token=self.token))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        context["tos"] = self.tos
        context["token"] = self.token
        answer = self.request.GET.get("answer", "")
        context["pending_answer"] = answer if answer in auction_survey.ANSWERS else ""
        context["answers"] = AuctionTOS.SURVEY_ANSWERS
        context["max_length"] = auction_survey.COMMENTS_MAX_LENGTH
        return context
