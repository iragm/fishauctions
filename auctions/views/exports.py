"""Taking data back out: the CSV exports, the reports, and the mailing list.

Everything an auction admin downloads or emails, plus the two views that push participants into a
club or a marketing list.
"""

import logging
from datetime import timedelta
from urllib.parse import quote_plus, unquote

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.sites.models import Site
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db.models import (
    Count,
    IntegerField,
    OuterRef,
    Prefetch,
    Q,
    Subquery,
    Sum,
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
from django.views.generic import ListView, TemplateView, View
from rest_framework.authentication import SessionAuthentication, TokenAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.views import APIView

from auctions.filters import (
    AuctionTOSFilter,
    LotAdminFilter,
)
from auctions.models import (
    Auction,
    AuctionDropdown,
    AuctionTOS,
    Bid,
    ClubHistory,
    ClubMember,
    Invoice,
    Lot,
    LotHistory,
    PageView,
    UserBan,
    add_price_info,
    find_image,
)
from auctions.services import attachment_filename
from auctions.services import csv_writer as safe_csv_writer
from auctions.species_matching import (
    suggest_species,
)

from .base import AuctionViewMixin, check_club_permission

logger = logging.getLogger(__name__)


class MyLotReportView(LoginRequiredMixin, View):
    """CSV file showing sold lots"""

    def get(self, request):
        lots = add_price_info(
            Lot.objects.filter(Q(user=request.user) | Q(auctiontos_seller__user=request.user))
            .exclude(is_deleted=True)
            # auction too: lot.scientific_name reads the auction's setting.
            .select_related("bap_award__club_member__club", "species", "auction")
        )
        current_site = Site.objects.get_current()
        response = HttpResponse(content_type="text/csv")
        domain = attachment_filename(current_site.domain.replace(".", "_"))
        response["Content-Disposition"] = f'attachment; filename="my_lots_from_{domain}.csv"'
        writer = safe_csv_writer(response)
        writer.writerow(
            [
                "Lot number",
                "Name",
                "Scientific name",
                "Auction",
                "Status",
                "Winning price",
                "My cut",
                "BAP points",
                "HAP points",
                "Culture points",
                "Points reason",
                "Points club",
                "Lot URL",
            ]
        )
        for lot in lots:
            status = "Unsold"
            if lot.banned:
                status = "Removed"
            elif lot.deactivated:
                status = "Deactivated"
            elif lot.winner_id or lot.auctiontos_winner_id:  # ids: the objects were two queries a row
                status = "Sold"
            bap_pts = hap_pts = cap_pts = points_reason = points_club = ""
            try:
                award = lot.bap_award
                bap_pts = award.points or ""
                hap_pts = award.hap_points or ""
                cap_pts = award.cap_points or ""
                points_reason = award.notes or ""
                points_club = award.club_member.club.name if award.club_member_id and award.club_member.club_id else ""
            except ObjectDoesNotExist:
                pass  # no points awarded on this lot
            except Exception:
                logger.warning("Couldn't read lot %s's points award for the export", lot.pk, exc_info=True)
            writer.writerow(
                [
                    lot.lot_number_display,
                    lot.lot_name,
                    lot.scientific_name,
                    lot.auction,
                    status,
                    lot.winning_price,
                    lot.your_cut,
                    bap_pts,
                    hap_pts,
                    cap_pts,
                    points_reason,
                    points_club,
                    "https://" + lot.full_lot_link,
                ]
            )
        return response


def _report_counts(auction, users):
    """Every per-person number the report prints, one GROUP BY each.

    Keyed by ``AuctionTOS`` pk (lots) or user pk (views, bids, other auctions, lots sold outside the
    auction, bans).
    """
    tos_pks = [tos.pk for tos in users]
    user_pks = [tos.user_id for tos in users if tos.user_id]
    lots = Lot.objects.exclude(is_deleted=True).filter(auction=auction)
    submitted = {
        row["auctiontos_seller"]: row
        for row in lots.filter(auctiontos_seller__in=tos_pks)
        .order_by()
        .values("auctiontos_seller")
        .annotate(
            submitted=Count("pk"),
            sold=Count("pk", filter=Q(winning_price__isnull=False)),
            bred=Count("pk", filter=Q(i_bred_this_fish=True)),
        )
    }
    won = {
        row["auctiontos_winner"]: row["total"]
        for row in lots.filter(auctiontos_winner__in=tos_pks)
        .order_by()
        .values("auctiontos_winner")
        .annotate(total=Count("pk"))
    }
    views = {
        row["user"]: row["total"]
        for row in PageView.objects.filter(lot_number__auction=auction, user__in=user_pks)
        .order_by()
        .values("user")
        .annotate(total=Count("pk"))
    }
    bids = {
        row["user"]: row["total"]
        for row in Bid.objects.exclude(is_deleted=True)
        .filter(lot_number__auction=auction, user__in=user_pks)
        .order_by()
        .values("user")
        .annotate(total=Count("pk"))
    }
    auctions_joined = {
        row["user"]: row["total"]
        for row in AuctionTOS.objects.filter(user__in=user_pks).order_by().values("user").annotate(total=Count("pk"))
    }
    # Lots the person put up on their own around the auction's dates, as if selling around it.
    outside_lots = Lot.objects.exclude(is_deleted=True).filter(
        user__in=user_pks,
        auction__isnull=True,
        date_posted__gte=auction.date_start - timedelta(days=2),
    )
    if auction.is_online:
        outside_lots = outside_lots.filter(date_posted__lte=auction.date_end + timedelta(days=2))
    else:
        outside_lots = outside_lots.filter(date_posted__lte=auction.date_start + timedelta(days=5))
    outside = {
        row["user"]: row
        for row in outside_lots.order_by().values("user").annotate(number=Count("pk"), total=Sum("winning_price"))
    }
    bans = {
        row["banned_user"]: row["total"]
        for row in UserBan.objects.filter(banned_user__in=user_pks)
        .order_by()
        .values("banned_user")
        .annotate(total=Count("pk"))
    }
    return {
        "outside": outside,
        "bans": bans,
        "submitted": submitted,
        "won": won,
        "views": views,
        "bids": bids,
        "auctions_joined": auctions_joined,
    }


class AuctionReportView(LoginRequiredMixin, AuctionViewMixin, View):
    """Get a CSV file showing all users who are participating in this auction"""

    def get(self, request):
        query = request.GET.get("query", None)
        response = HttpResponse(content_type="text/csv")
        end = timezone.now().strftime("%Y-%m-%d")
        if not query:
            filename = self.auction.slug + "-report-" + end
        else:
            filename = self.auction.slug + "-report-" + query + "-" + end
        response["Content-Disposition"] = f'attachment; filename="{attachment_filename(filename)}.csv"'
        writer = safe_csv_writer(response)
        writer.writerow(
            [
                "Join date",
                "Bidder number",
                "Username",
                "Name",
                "Email",
                "Phone",
                "Address",
                "Location",
                "Miles to pickup location",
                "Club",
                "Lots viewed",
                "Lots bid",
                "Lots submitted",
                "Lots sold",
                "Lots won",
                "Invoice",
                "Total bought",
                "Gross sold",
                "Total payout",
                "Total club cut",
                "Invoice total due",
                "Breeder points",
                "Number of lots sold outside auction",
                "Total value of lots sold outside auction",
                "Seconds spent reading rules",
                "Other auctions joined",
                "Users who have banned this user",
                "Account created on",
                "Memo",
                self.auction.alternative_split_label.capitalize(),
                "Bidding allowed",
                "Added auction to their calendar",
            ]
        )
        # tos_qs carries the has_ever_granted_permission annotation.
        users = (
            self.auction.tos_qs.select_related("user__userdata__club")
            .select_related("pickup_location")
            .prefetch_related(
                Prefetch(
                    "auctiontos",
                    # The invoice's numbers reach for its auction and that auction's club.
                    queryset=Invoice.objects.select_related("auction__club", "club").order_by("-date"),
                )
            )
        )
        # Apply filter if query is provided
        if query:
            users = AuctionTOSFilter.generic(None, users, query)
        users = list(users)
        # These used to be worked out per person: six `len(queryset)` calls, an invoice lookup and a
        # count of their other auctions -- nine queries a row. Now one GROUP BY each.
        counts = _report_counts(self.auction, users)
        # Each row's money columns, three GROUP BYs for the whole file rather than six queries a person.
        Invoice.prime_totals(data.invoice for data in users)
        for data in users:
            distance = ""
            club = ""
            if data.user and data.has_ever_granted_permission:
                # Only written out if the user allows it.
                lotsViewed = counts["views"].get(data.user_id, 0)
                lotsBid = counts["bids"].get(data.user_id, 0)
                outside = counts["outside"].get(data.user_id, {})
                numberLotsOutsideAuction = outside.get("number", 0)
                profitOutsideAuction = outside.get("total") or 0
                distance = data.distance_traveled or ""
                club = getattr(data.user.userdata, "club", None)
                username = data.user.username
                previous_auctions = max(counts["auctions_joined"].get(data.user_id, 0) - 1, 0)
                number_of_userbans = counts["bans"].get(data.user_id, 0)
                account_age = data.user.date_joined
                add_to_calendar = "Yes" if data.add_to_calendar else ""
            else:
                add_to_calendar = ""
                previous_auctions = ""
                lotsViewed = ""
                lotsBid = ""  # noqa: F841 -- written out as a blank cell below
                numberLotsOutsideAuction = ""
                profitOutsideAuction = ""
                username = ""
                number_of_userbans = 0
                account_age = ""
            submitted = counts["submitted"].get(data.pk, {})
            lotsSumbitted = submitted.get("submitted", 0)
            lotsSold = submitted.get("sold", 0)
            breederPoints = submitted.get("bred", 0)
            lotsWon = counts["won"].get(data.pk, 0)
            address = data.address or ""
            # The prefetched invoice; gross_sold and total_club_cut read it too.
            invoice = data.invoice
            if invoice:
                invoiceStatus = invoice.get_status_display()
                totalSpent = invoice.total_bought
                totalPaid = invoice.total_sold
                invoiceTotal = invoice.rounded_net
            else:
                invoiceStatus = ""
                totalSpent = 0
                totalPaid = 0
                invoiceTotal = 0
            writer.writerow(
                [
                    data.createdon.strftime("%m-%d-%Y"),
                    data.bidder_number,
                    username,
                    data.name,
                    data.email,
                    data.phone_as_string,
                    address,
                    data.pickup_location,
                    distance,
                    club,
                    lotsViewed,
                    lotsBid,
                    lotsSumbitted,
                    lotsSold,
                    lotsWon,
                    invoiceStatus,
                    f"{totalSpent:.2f}",
                    f"{data.gross_sold:.2f}",
                    f"{totalPaid:.2f}",
                    f"{data.total_club_cut:.2f}",
                    f"{invoiceTotal:.2f}",
                    breederPoints,
                    numberLotsOutsideAuction,
                    profitOutsideAuction,
                    data.time_spent_reading_rules,
                    previous_auctions,
                    number_of_userbans,
                    account_age,
                    data.memo,
                    "Yes" if data.is_club_member else "",
                    # Spelled out both ways: this file is edited and fed back into the importer,
                    # where a blank cell used to mean "no".
                    "Yes" if data.bidding_allowed else "No",
                    add_to_calendar,
                ]
            )
        self.auction.create_history(
            applies_to="USERS",
            action="Exported user CSV",
            user=request.user,
        )
        return response


class AddAuctionUsersToClub(LoginRequiredMixin, AuctionViewMixin, View):
    """Add every auction participant with an email to the auction's club.

    Creates new ClubMember records, or reactivates a deactivated one for the same person; never edits an
    active member.
    """

    def post(self, request, *args, **kwargs):
        auction = self.auction
        club = auction.club
        if not club:
            messages.error(request, "This auction is not associated with a club.")
            return redirect(reverse("auction_tos_list", kwargs={"slug": auction.slug}))

        # Needs add_edit on the club, or to be the auction creator.
        if (
            not request.user.is_superuser
            and not check_club_permission(request.user, club, "permission_add_edit")
            and not check_club_permission(request.user, club, "permission_manage_auctions")
        ):
            messages.error(request, "You don't have permission to add members to that club.")
            return redirect(reverse("auction_tos_list", kwargs={"slug": auction.slug}))

        tos_qs = (
            AuctionTOS.objects.filter(auction=auction)
            .exclude(email="")
            .filter(email__isnull=False)
            .select_related("user")
        )
        added = []
        skipped_count = 0
        # Who is already a member, in one query; emails matched case-insensitively. A deactivated
        # member isn't in the club: they're reactivated rather than skipped and counted as a member.
        members_by_email = {}
        members_by_user = {}
        removed_by_email = {}
        removed_by_user = {}
        # Someone who pressed Leave club stays out: only members an organizer removed come back.
        left_on_their_own = left_the_club_themselves(club)
        for member in ClubMember.objects.filter(club=club).only("pk", "email", "user_id", "is_deleted"):
            by_email, by_user = (
                (removed_by_email, removed_by_user) if member.is_deleted else (members_by_email, members_by_user)
            )
            if member.email:
                by_email.setdefault(member.email.lower(), member)
            if member.user_id:
                by_user.setdefault(member.user_id, member)
        for tos in tos_qs:
            existing = bool(tos.email and members_by_email.get(tos.email.lower()))
            if not existing and tos.user_id:
                existing = bool(members_by_user.get(tos.user_id))
            if existing:
                skipped_count += 1
                continue
            removed = (tos.email and removed_by_email.get(tos.email.lower())) or (
                tos.user_id and removed_by_user.get(tos.user_id)
            )
            if removed and removed.pk in left_on_their_own:
                skipped_count += 1
                continue
            if removed:
                removed.is_deleted = False
                removed.save(update_fields=["is_deleted"])
                member = removed
            else:
                member = ClubMember.objects.create(
                    club=club,
                    user=tos.user,
                    name=tos.name or "",
                    email=tos.email,
                    phone_number=tos.phone_number or "",
                    address=tos.address or "",
                    source=str(auction.title)[:200],
                    added_by=request.user,
                    # Participants, not people who asked to join; they're welcomed when they first pay.
                    send_welcome_email=False,
                )
            # Keep the maps current, so two rows with one email aren't both added.
            if tos.email:
                members_by_email[tos.email.lower()] = True
            if tos.user_id:
                members_by_user[tos.user_id] = True
            added.append(member)
        added_count = len(added)

        if added_count:
            messages.success(
                request,
                f"Added {added_count} user{'s' if added_count != 1 else ''} to {club.name}."
                + (f"  {skipped_count} already in club." if skipped_count else ""),
            )
            auction.create_history(
                applies_to="USERS",
                action=f"Added {added_count} auction participants to club '{club.name}' ({skipped_count} already members).",
                user=request.user,
            )
            ClubHistory.objects.create(
                club=club,
                user=request.user,
                action=f"Added {added_count} participant{'s' if added_count != 1 else ''} from auction '{auction}' ({skipped_count} already members)",
                applies_to="MEMBERS",
                members=added,
            )
        else:
            messages.info(
                request,
                f"No new users to add — all {skipped_count} participant{'s' if skipped_count != 1 else ''} with an email are already in {club.name}."
                if skipped_count
                else "No participants with email addresses found.",
            )
        return redirect(reverse("auction_tos_list", kwargs={"slug": auction.slug}))


def left_the_club_themselves(club, member_ids=None):
    """Deactivated members of ``club`` who pressed Leave club (``services.leave_club`` writes that
    history), as opposed to ones an organizer removed. Adding people from an auction leaves them out."""
    left = ClubMember.objects.filter(
        club=club, is_deleted=True, history__club=club, history__action__endswith=" left the club"
    )
    if member_ids is not None:
        left = left.filter(pk__in=member_ids)
    return set(left.order_by().values_list("pk", flat=True).distinct())


class AddSingleAuctionTOSToClub(LoginRequiredMixin, View):
    """Add a single AuctionTOS participant to the auction's associated club."""

    def post(self, request, pk):
        tos = get_object_or_404(AuctionTOS, pk=pk)
        auction = tos.auction
        club = auction.club
        if not club:
            return HttpResponse("No club associated with this auction.", status=400)

        if (
            not request.user.is_superuser
            and not check_club_permission(request.user, club, "permission_add_edit")
            and not check_club_permission(request.user, club, "permission_manage_auctions")
        ):
            raise PermissionDenied()

        existing = None
        if tos.email:
            existing = ClubMember.objects.filter(club=club, email__iexact=tos.email, is_deleted=False).first()
        if not existing and tos.user:
            existing = ClubMember.objects.filter(club=club, user=tos.user, is_deleted=False).first()
        removed = None
        if not existing:
            # A deactivated member for the same person comes back instead of being duplicated.
            match = Q(email__iexact=tos.email) if tos.email else Q(pk__in=[])
            if tos.user_id:
                match |= Q(user_id=tos.user_id)
            removed = ClubMember.objects.filter(match, club=club, is_deleted=True).first()
        if removed and removed.pk in left_the_club_themselves(club, [removed.pk]):
            messages.info(request, f"{tos.name} left {club.name}.")
        elif removed:
            removed.is_deleted = False
            removed.save(update_fields=["is_deleted"])
            messages.success(request, f"Added {tos.name} back to {club.name}.")
            auction.create_history(
                applies_to="USERS", action=f"Reactivated {tos.name} in club '{club.name}'.", user=request.user
            )
            ClubHistory.objects.create(
                club=club,
                user=request.user,
                action=f"Reactivated member {removed} from auction '{auction}'",
                applies_to="MEMBERS",
                member=removed,
            )
        elif not existing:
            member = ClubMember.objects.create(
                club=club,
                user=tos.user,
                name=tos.name or "",
                email=tos.email or "",
                phone_number=tos.phone_number or "",
                address=tos.address or "",
                source=str(auction.title)[:200],
                added_by=request.user,
            )
            messages.success(request, f"Added {tos.name} to {club.name}.")
            auction.create_history(
                applies_to="USERS",
                action=f"Added {tos.name} to club '{club.name}'.",
                user=request.user,
            )
            ClubHistory.objects.create(
                club=club,
                user=request.user,
                action=f"Added {tos.name} from auction '{auction}'",
                applies_to="MEMBERS",
                member=member,
            )

        if request.headers.get("HX-Request"):
            return HttpResponse("", headers={"HX-Refresh": "true"})
        return redirect(reverse("auction_tos_list", kwargs={"slug": auction.slug}))


class ComposeEmailToUsers(LoginRequiredMixin, AuctionViewMixin, TemplateView):
    """Generate a mailto: link with BCC for filtered users - HTMX endpoint"""

    template_name = "email_users_button.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Get query parameter
        query = self.request.GET.get("query", "")
        # Get all users for the auction
        users = AuctionTOS.objects.filter(auction=self.auction).select_related("user")

        # Apply filter if query is provided
        if query:
            users = AuctionTOSFilter.generic(None, users, query)

        # Collect valid emails (non-null and non-empty)
        emails = list(users.filter(email__isnull=False).exclude(email="").values_list("email", flat=True))
        # Default values
        mailto_url = "#"
        email_count = 0

        if emails:
            # Limit to avoid overly long URLs (conservative cap)
            max_emails = 60
            if len(emails) > max_emails:
                emails = emails[:max_emails]

            bcc = ",".join(emails)
            subject = f"{self.auction.title}"
            body = f"Hello,\n\nThis message is being sent to participants in {self.auction.title}.\n\n"

            if "open" in query or "ready" in query:
                url = reverse("my_auction_invoice", kwargs={"slug": self.auction.slug})
                body += f"You can view your invoice here: https://{Site.objects.get_current().domain}{url}\n\n"
            mailto_url = f"mailto:?bcc={quote_plus(bcc)}&subject={quote_plus(subject)}&body={quote_plus(body)}"
            email_count = len(emails)

        context.update(
            {
                "mailto_url": mailto_url,
                "email_count": email_count,
            }
        )
        return context


class MarketingList(LoginRequiredMixin, View):
    """Get a CSV file showing all users from all auctions you're an admin for"""

    def get(self, request):
        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = "attachment; filename=all_auction_contacts.csv"
        writer = safe_csv_writer(response)
        found = set()
        writer.writerow(["Name", "Email", "Phone"])
        auctions = Auction.objects.filter(
            Q(created_by=request.user) | Q(auctiontos__is_admin=True, auctiontos__user=request.user)
        ).distinct()
        users = AuctionTOS.objects.filter(auction__in=auctions).exclude(email_address_status="BAD")
        for user in users:
            if user.email not in found:
                writer.writerow([user.name, user.email, user.phone_as_string])
                found.add(user.email)
        for auction in auctions:
            auction.create_history(
                applies_to="USERS",
                action="Exported marketing list CSV for all their auctions (including this one)",
                user=request.user,
            )
        return response


class AuctionInvoicesPayPalCSV(LoginRequiredMixin, AuctionViewMixin, View):
    """Get a CSV file of all unpaid invoices that owe the club money"""

    def get(self, request, chunk):
        # Create the HttpResponse object with the appropriate CSV header.
        response = HttpResponse(content_type="text/csv")
        due_date = timezone.now().strftime("%m/%d/%Y")
        current_site = Site.objects.get_current()
        filename = attachment_filename(f"{self.auction.slug}-paypal-{chunk}")
        response["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
        writer = safe_csv_writer(response)
        writer.writerow(
            [
                "Recipient Email",
                "Recipient First Name",
                "Recipient Last Name",
                "Invoice Number",
                "Due Date",
                "Reference",
                "Item Name",
                "Description",
                "Item Amount",
                "Shipping Amount",
                "Discount Amount",
                "Currency Code",
                "Note to Customer",
                "Terms and Conditions",
                "Memo to Self",
            ]
        )
        # The creator's currency; their account can be gone (SET_NULL), then the club's PayPal/Square seller's.
        currency_code = None
        if self.auction.created_by:
            currency_code = self.auction.created_by.userdata.currency
        elif self.auction.club:
            seller = self.auction.club.effective_paypal_seller or self.auction.club.effective_square_seller
            if seller and seller.user:
                currency_code = seller.user.userdata.currency
        currency_code = currency_code or "USD"
        count = 0
        chunkSize = 150  # attention: this is also set in models.auction.paypal_invoice_chunks
        no_email_count = 0
        # Keep every unpaid invoice's stored total fresh before billing.
        for invoice in self.auction.paypal_invoices:
            invoice.recalculate()
        # Only invoices that still owe after rounding, over the same set
        # auction.paypal_invoice_chunks counts, so every billed invoice lands in an offered chunk.
        for invoice in self.auction.paypal_invoices_to_export:
            count += 1
            if count <= chunkSize * chunk and count > chunkSize * (chunk - 1):
                reference = ""
                itemName = "Auction total"
                description = ""
                shippingAmount = 0
                discountAmount = 0
                currencyCode = currency_code
                noteToCustomer = f"https://{current_site.domain}/invoices/{invoice.pk}/"
                termsAndConditions = ""
                memoToSelf = invoice.auctiontos_user.memo
                # Bill the rounded balance, so the PayPal invoice matches what the buyer sees. A
                # missing email is reported but still consumes its slot.
                if invoice.auctiontos_user.email:
                    name_parts = (invoice.auctiontos_user.name or "").split()
                    if len(name_parts) >= 2:
                        first_name = name_parts[0][:20]
                        last_name = name_parts[-1][:20]
                    else:
                        first_name = ""
                        last_name = name_parts[0][:20] if name_parts else ""
                    writer.writerow(
                        [
                            invoice.auctiontos_user.email,
                            first_name,
                            last_name,
                            invoice.pk,
                            due_date,
                            reference,
                            itemName,
                            description,
                            abs(invoice.rounded_net_after_payments),
                            shippingAmount,
                            discountAmount,
                            currencyCode,
                            noteToCustomer,
                            termsAndConditions,
                            memoToSelf,
                        ]
                    )
                else:
                    no_email_count += 1
        self.auction.create_history(
            applies_to="USERS",
            action=f"Exported PayPal invoices CSV.  {no_email_count} users had no email address and were not included in the CSV.",
            user=request.user,
        )
        return response


class AuctionLotsCSV(LoginRequiredMixin, AuctionViewMixin, View):
    """A CSV of all sold lots, who bought and sold them, and the winner's location."""

    def get(self, request):
        # Create the HttpResponse object with the appropriate CSV header.
        query = request.GET.get("query", None)
        response = HttpResponse(content_type="text/csv")
        if not query:
            filename = "all-lot-list"
        else:
            filename = "lot-list-" + query
            query = unquote(query)
        filename = attachment_filename(f"{self.auction.slug}-{filename}")
        response["Content-Disposition"] = f'attachment; filename="{filename}.csv"'
        writer = safe_csv_writer(response)
        custom_dropdown_enabled = (
            self.auction.use_custom_dropdown_field != "disable"
            and bool(self.auction.custom_dropdown_name)
            and AuctionDropdown.objects.filter(auction=self.auction).count() >= 2
        )
        first_row_fields = [
            "Lot number",
            "Lot",
            "Seller",
            "Seller email",
            "Seller phone",
            "Seller location",
            "Winner",
            "Winner email",
            "Winner phone",
            "Winner location",
            "Breeder points",
            "Donation",
            "Sell price",
            "Club Cut",
            "Seller cut",
        ]
        # Only when the auction collected one, so a club with the field off gets no empty column.
        if self.auction.use_scientific_name:
            first_row_fields.insert(2, "Scientific name")
            # Not "CARES": that is what many auctions call their custom checkbox, a column of its own.
            first_row_fields.insert(3, "CARES priority")
        if self.auction.use_custom_checkbox_field and self.auction.custom_checkbox_name:
            first_row_fields.append(self.auction.custom_checkbox_name)
        if self.auction.custom_field_1 != "disable" and self.auction.custom_field_1_name:
            first_row_fields.append(self.auction.custom_field_1_name)
        if custom_dropdown_enabled:
            first_row_fields.append(self.auction.custom_dropdown_name)
        custom_random_enabled = self.auction.use_custom_random_field and bool(self.auction.custom_random_name)
        if custom_random_enabled:
            first_row_fields.append(self.auction.custom_random_name)
        writer.writerow(first_row_fields)
        # Every row names the seller and winner and where each collects, reaching the AuctionTOS,
        # its pickup location and its auction.
        lots = self.auction.lots_qs.select_related(
            "species__parent",
            "auction",
            "species_category",
            "auctiontos_seller__pickup_location",
            "auctiontos_seller__auction",
            "auctiontos_seller__user__userdata",
            "auctiontos_winner__pickup_location",
            "auctiontos_winner__auction",
            "auctiontos_winner__user__userdata",
        )
        lots = add_price_info(lots)
        if query:
            lots = LotAdminFilter.generic(None, lots, query)
        for lot in lots:
            row = [
                lot.lot_number_display,
                lot.lot_name,
                lot.auctiontos_seller.name,
                lot.auctiontos_seller.email,
                lot.auctiontos_seller.phone_as_string,
                lot.location,
                lot.auctiontos_winner.name if lot.auctiontos_winner else "",
                lot.auctiontos_winner.email if lot.auctiontos_winner else "",
                lot.auctiontos_winner.phone_as_string if lot.auctiontos_winner else "",
                lot.winner_location,
                lot.i_bred_this_fish_display,
                lot.donation,
                f"{lot.winning_price:.2f}" if lot.winning_price else "",
                f"{lot.club_cut:.2f}" if lot.winning_price else "",
                f"{lot.your_cut:.2f}" if lot.winning_price else "",
            ]
            if self.auction.use_scientific_name:
                row.insert(2, lot.scientific_name)
                row.insert(3, lot.cares_display)
            if self.auction.use_custom_checkbox_field and self.auction.custom_checkbox_name:
                row.append(lot.custom_checkbox_label)
            if self.auction.custom_field_1 != "disable" and self.auction.custom_field_1_name:
                row.append(lot.custom_field_1)
            if custom_dropdown_enabled:
                row.append(lot.custom_dropdown)
            if custom_random_enabled:
                row.append(lot.custom_random)
            writer.writerow(row)
        self.auction.create_history(
            applies_to="LOTS",
            action=f"Exported lot list CSV for {query or 'all lots'}",
            user=request.user,
        )
        return response


class LeaveFeedbackView(LoginRequiredMixin, ListView):
    """Show all pickup locations belonging to the current user"""

    model = Lot
    template_name = "leave_feedback.html"
    ordering = ["-date_posted"]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        cutoffDate = timezone.now() - timedelta(days=90)
        # Each row names the other party and links to the lot, reaching the lot's auction, the
        # AuctionTOS, that TOS's auction and the person's userdata: six queries a row without these.
        related = (
            "auction",
            "auctiontos_seller__auction",
            "auctiontos_seller__user__userdata",
            "auctiontos_winner__auction",
            "auctiontos_winner__user__userdata",
            "winner__userdata",
            "user__userdata",
        )
        context["won_lots"] = (
            Lot.objects.exclude(is_deleted=True)
            .filter(
                Q(winner=self.request.user) | Q(auctiontos_winner__user=self.request.user),
                date_posted__gte=cutoffDate,
            )
            .select_related(*related)
            .order_by("-date_posted")
        )
        context["sold_lots"] = (
            Lot.objects.exclude(is_deleted=True)
            .filter(
                Q(user=self.request.user) | Q(auctiontos_seller__user=self.request.user),
                date_posted__gte=cutoffDate,
                winning_price__isnull=False,
            )
            .select_related(*related)
            .order_by("-date_posted")
        )
        return context


class FindImageIcon(APIView):
    """An icon showing whether the lot name will have an image associated with it."""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def dispatch(self, request, *args, **kwargs):
        self.auction = get_object_or_404(Auction, slug=kwargs.pop("slug"), is_deleted=False)
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        name = request.POST.get("name") or ""
        result = find_image(name, None, self.auction) if name else None
        if result:
            return HttpResponse("image available")
        return HttpResponse("")


class SpeciesSuggestions(APIView):
    """Given a lot name, return the handful of species it might be.

    Backs the scientific-name picker. The list always comes from the Species table, so the client
    renders a ``<select>`` and the server rejects anything not in it -- see ``configure_species_field``
    and ``clean_species_for_auction``.
    """

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        name = (request.POST.get("name") or "").strip()
        # The last-typed name wins: the bulk-add page has several rows in flight.
        if not name:
            return JsonResponse({"name": name, "choices": [], "source": "none"})
        # Only a tie-break inside suggest_species; a category that doesn't exist matches nothing.
        category = request.POST.get("category") or None
        matches, source = suggest_species(
            name,
            user=request.user,
            category=int(category) if category and category.isdigit() else None,
        )
        return JsonResponse(
            {
                "name": name,
                "source": source,
                "choices": [
                    {
                        "id": species.pk,
                        "scientific_name": species.full_scientific_name,
                        "common_name": species.common_name,
                        # The category this species would give the lot: by name for the text, and by
                        # pk so the picker can be set to it.
                        "category": str(species.category) if species.category else "",
                        "category_id": species.category_id or "",
                        "label": species.label_with_formerly,
                    }
                    for species in matches
                ],
            }
        )


class AuctionChats(AuctionViewMixin, LoginRequiredMixin, ListView):
    """Auction admins view to show and delete all chats for an auction"""

    model = LotHistory
    template_name = "chats.html"
    paginate_by = 100

    def get_queryset(self):
        # get related auctiontos if the user has joined the auction
        auctiontos_subquery = AuctionTOS.objects.filter(user=OuterRef("user"), auction=self.auction).values("pk")[:1]
        qs = (
            LotHistory.objects.filter(
                lot__auction=self.auction,
                changed_price=False,
            )
            .annotate(auctiontos_pk=Subquery(auctiontos_subquery, output_field=IntegerField(), null=True))
            # Every row prints the user and the lot's name and link.
            .select_related("user", "lot__auction")
            .order_by("-timestamp")
        )
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["auction"] = self.auction
        return context


class AuctionChatDeleteUndelete(APIView, AuctionViewMixin):
    """HTMX for auction admins only"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def dispatch(self, request, *args, **kwargs):
        pk = kwargs.get("pk")
        self.history = get_object_or_404(LotHistory, pk=pk, lot__auction__is_deleted=False)
        self.auction = self.history.lot.auction
        if not self.auction:
            raise Http404
        self.require_auction_admin()
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        # Toggle the removed field
        self.history.removed = not self.history.removed
        self.history.save()
        if not self.history.removed:
            result = f'<span id="message_{self.history.pk}" class="btn btn-sm btn-danger">Delete</span>'
        else:
            result = f'<span id="message_{self.history.pk}" class="btn btn-sm btn-secondary">Deleted</span>'
            self.auction.create_history(
                applies_to="USERS",
                action="Deleted chat message",
                user=self.request.user,
            )
        return HttpResponse(result)


class AuctionShowHighBidder(APIView, AuctionViewMixin):
    """HTMX for auction admins only"""

    authentication_classes = [SessionAuthentication, TokenAuthentication]
    permission_classes = [IsAuthenticated]

    def dispatch(self, request, *args, **kwargs):
        pk = kwargs.get("pk")
        self.lot = get_object_or_404(Lot, pk=pk, is_deleted=False, auction__isnull=False)
        self.auction = self.lot.auction
        self.require_auction_admin()
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        # A POST: it writes the lot's history, so a link prefetch mustn't count as a look.
        if not self.lot.max_bid_revealed_by:
            self.lot.max_bid_revealed_by = request.user
            # The one column: bids change this row while it's open, and a full save put them back.
            self.lot.save(update_fields=["max_bid_revealed_by"])
            LotHistory.objects.create(
                lot=self.lot,
                user=self.request.user,
                message=f"{self.request.user} has looked at the max bid on this lot",
                changed_price=True,
            )
        return HttpResponse(f"Max bid: ${self.lot.max_bid}")
