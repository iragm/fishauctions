"""The club ledger on a cash basis: what a paid invoice freezes, and how dues reverse."""

import datetime
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse
from django.utils import timezone

from auctions.models import (
    Auction,
    AuctionTOS,
    BapAward,
    Club,
    ClubDiscordRole,
    ClubMember,
    ClubMoney,
    Invoice,
    InvoiceAdjustment,
    InvoicePayment,
    Lot,
    PickupLocation,
)
from auctions.tests import StandardTestCase


class ClubMoneyLedgerCashBasisTests(TestCase):
    """The cash-basis club ledger booked from invoices (Invoice.sync_club_money): per-component entries
    summing to the cash that moved, reversibly.
    """

    def setUp(self):
        self.creator = User.objects.create_user("ledger_creator", "lc@example.com", "pw")
        self.club = Club.objects.create(
            name="Ledger Cash Club", enable_membership=True, membership_annual_fee=Decimal("25.00")
        )
        self._n = 0

    def _auction(self, tax=0, rounding=False, club_pct=20):
        auction = Auction.objects.create(
            created_by=self.creator,
            title="Ledger Auction",
            is_online=True,
            date_start=datetime.datetime(2026, 3, 15, 12, 0, tzinfo=datetime.timezone.utc),
            date_end=datetime.datetime(2026, 3, 16, 12, 0, tzinfo=datetime.timezone.utc),
            club=self.club,
            winning_bid_percent_to_club=club_pct,
            tax=tax,
            lot_entry_fee=0,
            unsold_lot_fee=0,
            invoice_rounding=rounding,
        )
        PickupLocation.objects.create(name="Ledger Pickup", auction=auction, pickup_time=timezone.now())
        return auction

    def _tos(self, auction):
        self._n += 1
        return AuctionTOS.objects.create(
            name=f"Person {self._n}",
            auction=auction,
            pickup_location=PickupLocation.objects.filter(auction=auction).first(),
        )

    def _sold_lot(self, auction, seller, buyer, price):
        return Lot.objects.create(
            lot_name=f"Lot {price}",
            auction=auction,
            auctiontos_seller=seller,
            auctiontos_winner=buyer,
            winning_price=Decimal(price),
            active=False,
            quantity=1,
        )

    def _paid_invoice(self, tos):
        invoice = Invoice.objects.get_or_create(auctiontos_user=tos)[0]
        invoice.status = "PAID"
        invoice.save()
        return invoice

    def _by_category(self, invoice):
        result = {}
        for entry in ClubMoney.objects.filter(invoice=invoice):
            result[entry.category] = result.get(entry.category, Decimal("0.00")) + entry.amount
        return result

    def _ledger_total(self, **filters):
        return sum((entry.amount for entry in ClubMoney.objects.filter(**filters)), Decimal("0.00"))

    def test_sale_and_payout_are_separate_and_imply_commission(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        seller_invoice = self._paid_invoice(seller)
        buyer_invoice = self._paid_invoice(buyer)

        self.assertEqual(self._by_category(seller_invoice)[ClubMoney.CATEGORY_AUCTION_SELLER_PAYOUT], Decimal("-80.00"))
        self.assertEqual(self._by_category(buyer_invoice)[ClubMoney.CATEGORY_AUCTION_SALE], Decimal("100.00"))
        # Commission = 100 - 80.
        self.assertEqual(self._ledger_total(club=self.club), Decimal("20.00"))

    def test_tax_is_broken_out(self):
        auction = self._auction(tax=10, club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = self._paid_invoice(buyer)
        entries = self._by_category(buyer_invoice)
        self.assertEqual(entries[ClubMoney.CATEGORY_AUCTION_SALE], Decimal("100.00"))
        self.assertEqual(entries[ClubMoney.CATEGORY_TAX], Decimal("10.00"))

    def test_adjustment_is_its_own_category(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        InvoiceAdjustment.objects.create(invoice=buyer_invoice, adjustment_type="ADD", amount=5, notes="late fee")
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._by_category(buyer_invoice)[ClubMoney.CATEGORY_INVOICE_ADJUSTMENT], Decimal("5.00"))

    def test_membership_is_its_own_category(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        buyer_invoice.renewal_needed = True
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._by_category(buyer_invoice)[ClubMoney.CATEGORY_MEMBERSHIP], Decimal("25.00"))

    def test_rounding_is_broken_out(self):
        # 15% on $10 -> 8.50, rounded in the seller's favour to 9.
        auction = self._auction(club_pct=15, rounding=True)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 10)
        seller_invoice = self._paid_invoice(seller)
        entries = self._by_category(seller_invoice)
        self.assertEqual(entries[ClubMoney.CATEGORY_AUCTION_SELLER_PAYOUT], Decimal("-8.50"))
        self.assertEqual(entries[ClubMoney.CATEGORY_ROUNDING], Decimal("-0.50"))
        self.assertEqual(self._ledger_total(invoice=seller_invoice), Decimal("-9.00"))

    def test_entries_sum_to_rounded_invoice_total(self):
        auction = self._auction(tax=10, club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = self._paid_invoice(buyer)
        buyer_invoice.refresh_from_db()
        self.assertEqual(self._ledger_total(invoice=buyer_invoice), -Decimal(buyer_invoice.rounded_net))

    def test_unpaid_to_paid_changes_balance_by_invoice_total(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        before = self._ledger_total(invoice=buyer_invoice)
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        after = self._ledger_total(invoice=buyer_invoice)
        self.assertEqual(before, Decimal("0.00"))
        self.assertEqual(after, Decimal("100.00"))  # the buyer paid the club 100

    def test_paid_unpaid_paid_is_neutral(self):
        auction = self._auction(tax=10, club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = self._paid_invoice(buyer)
        first = self._ledger_total(invoice=buyer_invoice)
        buyer_invoice.status = "UNPAID"
        buyer_invoice.save()
        self.assertEqual(self._ledger_total(invoice=buyer_invoice), Decimal("0.00"))
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._ledger_total(invoice=buyer_invoice), first)

    def test_report_commission_is_sales_minus_payouts(self):
        from auctions.views import ClubTreasurerReportView

        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        self._paid_invoice(seller)
        self._paid_invoice(buyer)
        view = ClubTreasurerReportView()
        view.club = self.club
        entries = ClubMoney.objects.filter(club=self.club)
        summary = view._report_summary(entries, datetime.date(2026, 3, 1), datetime.date(2026, 3, 31))
        self.assertEqual(summary["auction_sales"], Decimal("100.00"))
        self.assertEqual(summary["seller_payouts"], Decimal("80.00"))
        self.assertEqual(summary["auction_commission"], Decimal("20.00"))

    def test_legacy_category_rows_are_not_perpetuated(self):
        # Rows in retired categories from the old ledger must not get new siblings.
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        ClubMoney.objects.create(
            club=self.club,
            invoice=buyer_invoice,
            date=datetime.date(2026, 3, 15),
            amount=Decimal("20.00"),
            category="auction_profit",  # retired category
        )
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(ClubMoney.objects.filter(invoice=buyer_invoice, category="auction_profit").count(), 1)
        self.assertTrue(
            ClubMoney.objects.filter(invoice=buyer_invoice, category=ClubMoney.CATEGORY_AUCTION_SALE).exists()
        )

    # Entries date to when cash moved, not auction.date_start (2026-03-15 for self._auction()).
    AUCTION_START = datetime.date(2026, 3, 15)
    PAID_ON = datetime.datetime(2026, 4, 20, 10, 0, tzinfo=datetime.timezone.utc)

    def _record_payment(self, invoice, when, amount="100.00"):
        """Attach a payment dated ``when``, bypassing auto_now_add."""
        payment = InvoicePayment.objects.create(invoice=invoice, amount=Decimal(amount))
        InvoicePayment.objects.filter(pk=payment.pk).update(createdon=when)
        return payment

    def _entry_dates(self, invoice):
        return {entry.date for entry in ClubMoney.objects.filter(invoice=invoice)}

    def test_ledger_dates_to_payment_date_not_auction_start(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        self._record_payment(buyer_invoice, self.PAID_ON)
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertTrue(ClubMoney.objects.filter(invoice=buyer_invoice).exists())
        self.assertEqual(self._entry_dates(buyer_invoice), {self.PAID_ON.date()})
        self.assertNotIn(self.AUCTION_START, self._entry_dates(buyer_invoice))

    def test_ledger_dates_to_date_paid_when_no_recorded_payment(self):
        # Cash at the door has no InvoicePayment; date_paid drives the date.
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        buyer_invoice.date_paid = self.PAID_ON
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._entry_dates(buyer_invoice), {self.PAID_ON.date()})

    def test_date_paid_is_stamped_on_paid_transition(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = self._paid_invoice(buyer)
        buyer_invoice.refresh_from_db()
        self.assertIsNotNone(buyer_invoice.date_paid)
        self.assertEqual(self._entry_dates(buyer_invoice), {timezone.localdate(buyer_invoice.date_paid)})

    def test_resync_does_not_shift_entry_dates(self):
        # A re-sync via un-pay, edit, re-pay books its deltas on the original settlement date.
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        self._record_payment(buyer_invoice, self.PAID_ON)
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._entry_dates(buyer_invoice), {self.PAID_ON.date()})
        buyer_invoice.status = "UNPAID"
        buyer_invoice.save()
        InvoiceAdjustment.objects.create(invoice=buyer_invoice, adjustment_type="ADD", amount=5, notes="late fee")
        self._record_payment(buyer_invoice, datetime.datetime(2026, 6, 1, 9, 0, tzinfo=datetime.timezone.utc), "5.00")
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(self._by_category(buyer_invoice)[ClubMoney.CATEGORY_INVOICE_ADJUSTMENT], Decimal("5.00"))
        self.assertEqual(self._entry_dates(buyer_invoice), {self.PAID_ON.date()})

    def test_paid_unpaid_paid_keeps_stable_date(self):
        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        self._record_payment(buyer_invoice, self.PAID_ON)
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        original_date_paid = Invoice.objects.get(pk=buyer_invoice.pk).date_paid
        buyer_invoice.status = "UNPAID"
        buyer_invoice.save()
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        self.assertEqual(Invoice.objects.get(pk=buyer_invoice.pk).date_paid, original_date_paid)
        self.assertEqual(self._entry_dates(buyer_invoice), {self.PAID_ON.date()})
        self.assertEqual(self._ledger_total(invoice=buyer_invoice), Decimal("100.00"))

    def test_treasurer_report_attributes_revenue_to_payment_period(self):
        # Revenue lands in April, when paid, not March.
        from auctions.views import ClubTreasurerReportView

        auction = self._auction(club_pct=20)
        seller, buyer = self._tos(auction), self._tos(auction)
        self._sold_lot(auction, seller, buyer, 100)
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        self._record_payment(buyer_invoice, self.PAID_ON)
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        view = ClubTreasurerReportView()
        view.club = self.club
        march = view._report_summary(
            view._filtered_entries(datetime.date(2026, 3, 1), datetime.date(2026, 3, 31)),
            datetime.date(2026, 3, 1),
            datetime.date(2026, 3, 31),
        )
        april = view._report_summary(
            view._filtered_entries(datetime.date(2026, 4, 1), datetime.date(2026, 4, 30)),
            datetime.date(2026, 4, 1),
            datetime.date(2026, 4, 30),
        )
        self.assertEqual(march["auction_sales"], Decimal("0.00"))
        self.assertEqual(april["auction_sales"], Decimal("100.00"))


class PaidInvoiceFreezeTests(StandardTestCase):
    """A PAID invoice is frozen: viewing or re-saving doesn't recalculate or re-sync the ledger from
    current settings. Only status transitions book or reverse; un-paying thaws it.
    """

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(
            name="Freeze Club", enable_membership=True, membership_annual_fee=Decimal("25.00")
        )
        self.online_auction.club = self.club
        self.online_auction.tax = 25
        self.online_auction.save(update_fields=["club", "tax"])
        ClubMoney.objects.all().delete()

    def _ledger_by_category(self, invoice):
        result = {}
        for entry in ClubMoney.objects.filter(invoice=invoice):
            result[entry.category] = result.get(entry.category, Decimal("0.00")) + entry.amount
        return result

    def _ledger_rows(self, invoice):
        """A snapshot of the booked rows."""
        return sorted(ClubMoney.objects.filter(invoice=invoice).values_list("pk", "amount", "date", "category"))

    def _ledger_total(self, invoice):
        return sum((entry.amount for entry in ClubMoney.objects.filter(invoice=invoice)), Decimal("0.00"))

    def _view_invoice(self, invoice):
        # InvoiceView.get used to recalculate settled invoices on every view.
        self.client.login(username=self.admin_user.username, password="testpassword")
        return self.client.get(reverse("invoice_by_pk", kwargs={"pk": invoice.pk}))

    def test_marking_paid_books_correct_ledger(self):
        # tosB bought three $10 lots with 25% tax and renews (dues 25).
        self.invoiceB.renewal_needed = True
        self.invoiceB.status = "PAID"
        self.invoiceB.save()
        by_cat = self._ledger_by_category(self.invoiceB)
        self.assertEqual(by_cat[ClubMoney.CATEGORY_AUCTION_SALE], Decimal("30.00"))
        self.assertEqual(by_cat[ClubMoney.CATEGORY_TAX], Decimal("7.50"))
        self.assertEqual(by_cat[ClubMoney.CATEGORY_MEMBERSHIP], Decimal("25.00"))
        self.invoiceB.refresh_from_db()
        # Buyer entries are cash in, i.e. -rounded_net.
        self.assertEqual(self.invoiceB.calculated_total, self.invoiceB.rounded_net)
        self.assertEqual(self._ledger_total(self.invoiceB), -Decimal(self.invoiceB.rounded_net))

    def test_paid_invoice_frozen_against_fee_and_tax_changes(self):
        self.invoiceB.renewal_needed = True
        self.invoiceB.status = "PAID"
        self.invoiceB.save()
        self.invoiceB.refresh_from_db()
        frozen_total = self.invoiceB.calculated_total
        frozen_ledger = self._ledger_rows(self.invoiceB)
        self.assertIsNotNone(frozen_total)
        self.assertEqual(self._ledger_by_category(self.invoiceB)[ClubMoney.CATEGORY_MEMBERSHIP], Decimal("25.00"))

        # Change dues and tax after settlement.
        self.club.membership_annual_fee = Decimal("75.00")
        self.club.save(update_fields=["membership_annual_fee"])
        self.online_auction.tax = 0
        self.online_auction.save(update_fields=["tax"])

        self.assertEqual(self._view_invoice(self.invoiceB).status_code, 200)
        self.invoiceB.save()
        self.invoiceB.recalculate()

        self.invoiceB.refresh_from_db()
        self.assertEqual(self.invoiceB.calculated_total, frozen_total)
        self.assertEqual(self._ledger_rows(self.invoiceB), frozen_ledger)
        # The membership dues stay at the settled 25, not the new 75.
        self.assertEqual(self._ledger_by_category(self.invoiceB)[ClubMoney.CATEGORY_MEMBERSHIP], Decimal("25.00"))

    def test_unpay_reverses_ledger_and_thaws_recalculation(self):
        self.invoiceB.renewal_needed = True
        self.invoiceB.status = "PAID"
        self.invoiceB.save()
        self.invoiceB.refresh_from_db()
        paid_total = self.invoiceB.calculated_total
        self.assertNotEqual(self._ledger_total(self.invoiceB), Decimal("0.00"))

        self.invoiceB.status = "UNPAID"
        self.invoiceB.save()
        self.assertEqual(self._ledger_total(self.invoiceB), Decimal("0.00"))

        self.online_auction.tax = 0
        self.online_auction.save(update_fields=["tax"])
        # Reload so it sees the auction's new tax.
        invoice = Invoice.objects.get(pk=self.invoiceB.pk)
        invoice.recalculate()
        invoice.refresh_from_db()
        self.assertNotEqual(invoice.calculated_total, paid_total)
        self.assertGreater(invoice.calculated_total, paid_total)

    def test_refund_on_paid_invoice_keeps_totals_and_ledger_frozen(self):
        # Record the buyer's payment, then settle the invoice.
        payment = InvoicePayment.objects.create(
            invoice=self.invoiceB,
            external_id="PAY-FREEZE-1",
            amount=Decimal("62.50"),
            amount_available_to_refund=Decimal("62.50"),
            currency="USD",
            payment_method="PayPal",
        )
        self.invoiceB.status = "PAID"
        self.invoiceB.save()
        self.invoiceB.refresh_from_db()
        frozen_total = self.invoiceB.calculated_total
        frozen_ledger = self._ledger_rows(self.invoiceB)

        # The refund webhook records a negative payment, then recalculates (see handle_refund).
        InvoicePayment.objects.create(
            invoice=self.invoiceB,
            external_id="REFUND-FREEZE-1",
            amount=Decimal("-20.00"),
            currency="USD",
            payment_method="PayPal Refund",
        )
        payment.amount_available_to_refund -= Decimal("20.00")
        payment.save()
        self.invoiceB.recalculate()

        # The refund is recorded, but the settled total and ledger are untouched.
        payment.refresh_from_db()
        self.assertEqual(payment.amount_available_to_refund, Decimal("42.50"))
        self.assertTrue(InvoicePayment.objects.filter(external_id="REFUND-FREEZE-1", amount=Decimal("-20.00")).exists())
        self.invoiceB.refresh_from_db()
        self.assertEqual(self.invoiceB.calculated_total, frozen_total)
        self.assertEqual(self._ledger_rows(self.invoiceB), frozen_ledger)


class InvoiceAbsorbLedgerTests(StandardTestCase):
    """``Invoice.absorb`` (merging two participants) moves the other invoice's ledger rows onto this one and
    reverses their contribution: nothing orphaned or double-booked, and a PAID invoice stays frozen.
    """

    def setUp(self):
        super().setUp()
        self.club = Club.objects.create(
            name="Dedupe Club", enable_membership=True, membership_annual_fee=Decimal("25.00")
        )
        self.online_auction.club = self.club
        self.online_auction.save(update_fields=["club"])
        ClubMoney.objects.all().delete()

    def _by_category(self, invoice):
        result = {}
        for entry in ClubMoney.objects.filter(invoice=invoice):
            result[entry.category] = result.get(entry.category, Decimal("0.00")) + entry.amount
        return result

    def _ledger_rows(self, invoice):
        """A snapshot of an invoice's booked rows."""
        return sorted(ClubMoney.objects.filter(invoice=invoice).values_list("pk", "amount", "date", "category"))

    def _ledger_total(self, **filters):
        return sum((entry.amount for entry in ClubMoney.objects.filter(**filters)), Decimal("0.00"))

    def _paid_canonical(self):
        """Mark self.invoiceB PAID and return it as the canonical."""
        self.invoiceB.status = "PAID"
        self.invoiceB.save()
        self.invoiceB.refresh_from_db()
        return self.invoiceB

    def _other(self, booked=True):
        """Another participant's invoice, with booked ledger rows when ``booked``."""
        other = Invoice.for_participant(self.tosC)
        if booked:
            ClubMoney.objects.create(
                club=self.club,
                invoice=other,
                source_auction=self.online_auction,
                date=timezone.localdate(),
                amount=Decimal("12.00"),
                description="Auction sale",
                category=ClubMoney.CATEGORY_AUCTION_SALE,
            )
        return other

    def _absorb(self, canonical, other):
        canonical.absorb(other)
        other.delete()
        canonical.recalculate()

    def _assert_no_orphans(self):
        self.assertFalse(
            ClubMoney.objects.filter(invoice__isnull=True).exists(),
            "absorbing left ClubMoney rows orphaned with invoice=NULL",
        )

    def test_absorbing_an_unbooked_invoice_leaves_a_paid_one_untouched(self):
        canonical = self._paid_canonical()
        frozen_ledger = self._ledger_rows(canonical)
        frozen_total = canonical.calculated_total
        self.assertTrue(frozen_ledger)

        self._absorb(canonical, self._other(booked=False))

        self._assert_no_orphans()
        canonical.refresh_from_db()
        self.assertEqual(canonical.calculated_total, frozen_total)
        self.assertEqual(self._ledger_rows(canonical), frozen_ledger)

    def test_absorbing_a_booked_invoice_does_not_double_book(self):
        canonical = self._paid_canonical()
        canonical_total = self._ledger_total(invoice=canonical)
        canonical_by_cat = self._by_category(canonical)
        other = self._other()
        other_total = self._ledger_total(invoice=other)
        # Precondition: both are booked while both exist.
        self.assertEqual(self._ledger_total(club=self.club), canonical_total + other_total)

        self._absorb(canonical, other)

        self._assert_no_orphans()
        self.assertEqual(self._ledger_total(club=self.club), canonical_total)
        self.assertEqual(self._by_category(canonical), canonical_by_cat)

    def test_absorbing_keeps_a_paid_invoice_frozen(self):
        # Absorbing must not re-derive the settled invoice from current settings.
        canonical = self._paid_canonical()
        frozen_total = canonical.calculated_total
        frozen_ledger = set(self._ledger_rows(canonical))
        canonical_by_cat = self._by_category(canonical)

        self.club.membership_annual_fee = Decimal("75.00")
        self.club.save(update_fields=["membership_annual_fee"])
        self.online_auction.tax = 0
        self.online_auction.save(update_fields=["tax"])

        self._absorb(canonical, self._other())

        self._assert_no_orphans()
        canonical.refresh_from_db()
        self.assertEqual(canonical.calculated_total, frozen_total)
        self.assertTrue(frozen_ledger.issubset(set(self._ledger_rows(canonical))))
        self.assertEqual(self._by_category(canonical), canonical_by_cat)

    def test_unpay_after_absorbing_reverses_ledger_cleanly(self):
        canonical = self._paid_canonical()
        self._absorb(canonical, self._other())
        self.assertNotEqual(self._ledger_total(invoice=canonical), Decimal("0.00"))

        canonical.refresh_from_db()
        canonical.status = "UNPAID"
        canonical.save()

        self._assert_no_orphans()
        self.assertEqual(self._ledger_total(invoice=canonical), Decimal("0.00"))
        self.assertEqual(self._ledger_total(club=self.club), Decimal("0.00"))


class ClubMembershipDuesReversalTests(TestCase):
    """Un-paying a club-only dues invoice appends a reversal; re-paying books a fresh entry. Append-only,
    with no stacked reversals.
    """

    def setUp(self):
        self.member_user = User.objects.create_user("dues_member", "dues_member@example.com", "pw")
        self.club = Club.objects.create(
            name="Dues Reversal Club",
            enable_membership=True,
            membership_system="rolling",
            membership_annual_fee=Decimal("40.00"),
        )
        self.member = ClubMember.objects.create(
            club=self.club, user=self.member_user, name="Dues Member", email="dues_member@example.com"
        )

    def _invoice(self, status="UNPAID"):
        return Invoice.objects.create(
            club=self.club,
            club_member=self.member,
            buyer=self.member_user,
            status=status,
            renewal_needed=True,
        )

    def _membership_rows(self, invoice):
        return ClubMoney.objects.filter(invoice=invoice, category=ClubMoney.CATEGORY_MEMBERSHIP)

    def _ledger_total(self, invoice):
        return sum((row.amount for row in ClubMoney.objects.filter(invoice=invoice)), Decimal("0.00"))

    def _row_count(self, invoice):
        return ClubMoney.objects.filter(invoice=invoice).count()

    def test_pay_books_single_dues_entry(self):
        invoice = self._invoice()
        invoice.status = "PAID"
        invoice.save()
        rows = self._membership_rows(invoice)
        self.assertEqual(rows.count(), 1)
        self.assertEqual(rows.first().amount, Decimal("40.00"))
        self.assertEqual(self._ledger_total(invoice), Decimal("40.00"))

    def test_unpay_appends_reversal_and_nets_to_zero(self):
        invoice = self._invoice()
        invoice.status = "PAID"
        invoice.save()
        self.assertEqual(self._ledger_total(invoice), Decimal("40.00"))
        booked_pks = set(self._membership_rows(invoice).values_list("pk", flat=True))

        invoice.status = "UNPAID"
        invoice.save()

        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))
        self.assertEqual(self._membership_rows(invoice).count(), 2)
        self.assertTrue(booked_pks.issubset(set(self._membership_rows(invoice).values_list("pk", flat=True))))

    def test_repeated_unpaid_saves_do_not_stack_reversals(self):
        invoice = self._invoice()
        invoice.status = "PAID"
        invoice.save()
        invoice.status = "UNPAID"
        invoice.save()
        rows_after_first_unpay = self._row_count(invoice)
        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))

        # Further saves while un-paid add no reversals.
        invoice.save()
        invoice.status = "DRAFT"
        invoice.save()
        invoice.sync_club_money()
        self.assertEqual(self._row_count(invoice), rows_after_first_unpay)
        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))

    def test_repay_books_fresh_entry_with_correct_net(self):
        invoice = self._invoice()
        invoice.status = "PAID"
        invoice.save()
        invoice.status = "UNPAID"
        invoice.save()
        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))

        invoice.status = "PAID"
        invoice.save()

        self.assertEqual(self._membership_rows(invoice).count(), 3)
        self.assertEqual(self._ledger_total(invoice), Decimal("40.00"))

    def test_ledger_rows_are_never_deleted_across_toggles(self):
        invoice = self._invoice()
        counts = []
        for status in ("PAID", "UNPAID", "PAID", "DRAFT", "PAID"):
            invoice.status = status
            invoice.save()
            counts.append(self._row_count(invoice))
        self.assertEqual(counts, sorted(counts))
        self.assertEqual(counts[0], 1)  # the first PAID booked exactly one row
        # The final state is PAID, so the net is exactly one membership fee.
        self.assertEqual(self._ledger_total(invoice), Decimal("40.00"))

    def test_non_renewal_club_invoice_books_nothing(self):
        # No renewal means no cash, so no entry.
        invoice = Invoice.objects.create(
            club=self.club, club_member=self.member, buyer=self.member_user, status="UNPAID", renewal_needed=False
        )
        invoice.status = "PAID"
        invoice.save()
        self.assertEqual(self._membership_rows(invoice).count(), 0)
        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))

    def test_full_admin_endpoint_pay_then_unpay(self):
        # Through the admin pay-invoice endpoint: booked once, reversed on un-pay.
        User.objects.create_superuser("dues_admin", "dues_admin@example.com", "pw")
        invoice = self._invoice()
        client = Client()
        client.login(username="dues_admin", password="pw")

        self.assertEqual(client.post(f"/api/payinvoice/{invoice.pk}/PAID").status_code, 200)
        self.assertEqual(self._membership_rows(invoice).count(), 1)
        self.assertEqual(self._ledger_total(invoice), Decimal("40.00"))

        self.assertEqual(client.post(f"/api/payinvoice/{invoice.pk}/UNPAID").status_code, 200)
        self.assertEqual(self._ledger_total(invoice), Decimal("0.00"))
        self.assertEqual(self._membership_rows(invoice).count(), 2)


class MakeClubAdminAssignsAuctionsTests(TestCase):
    """The superuser "make admin of club" button assigns the creator's clubless auctions to the club and books them."""

    def setUp(self):
        self.creator = User.objects.create_superuser("mca_creator", "mca@example.com", "pw")
        self.club = Club.objects.create(name="MCA Club")
        self.creator.userdata.club = self.club
        self.creator.userdata.save()
        self.other_club = Club.objects.create(name="MCA Other Club")

    def _auction(self, club=None, title="MCA Auction"):
        auction = Auction.objects.create(
            created_by=self.creator,
            title=title,
            is_online=True,
            date_start=datetime.datetime(2026, 3, 15, 12, 0, tzinfo=datetime.timezone.utc),
            date_end=datetime.datetime(2026, 3, 16, 12, 0, tzinfo=datetime.timezone.utc),
            club=club,
            winning_bid_percent_to_club=20,
            lot_entry_fee=0,
            unsold_lot_fee=0,
        )
        PickupLocation.objects.create(name="MCA Pickup", auction=auction, pickup_time=timezone.now())
        return auction

    def _make_club_admin(self, auction):
        client = Client()
        client.force_login(self.creator)
        return client.post(
            reverse("auction_page_action", kwargs={"slug": auction.slug}), {"action": "make_creator_club_admin"}
        )

    def test_assigns_clubless_auction_and_books_ledger(self):
        auction = self._auction(club=None)
        pickup = PickupLocation.objects.filter(auction=auction).first()
        seller = AuctionTOS.objects.create(name="Seller", auction=auction, pickup_location=pickup)
        buyer = AuctionTOS.objects.create(name="Buyer", auction=auction, pickup_location=pickup)
        Lot.objects.create(
            lot_name="L",
            auction=auction,
            auctiontos_seller=seller,
            auctiontos_winner=buyer,
            winning_price=Decimal(100),
            active=False,
            quantity=1,
        )
        buyer_invoice = Invoice.objects.get_or_create(auctiontos_user=buyer)[0]
        buyer_invoice.status = "PAID"
        buyer_invoice.save()
        # No club yet, so nothing is in the ledger.
        self.assertFalse(ClubMoney.objects.filter(invoice=buyer_invoice).exists())

        response = self._make_club_admin(auction)
        self.assertEqual(response.status_code, 302)
        auction.refresh_from_db()
        self.assertEqual(auction.club, self.club)
        # The bulk assignment bypassed Auction.save().
        self.assertTrue(
            ClubMoney.objects.filter(invoice=buyer_invoice, category=ClubMoney.CATEGORY_AUCTION_SALE).exists()
        )

    def test_does_not_reassign_auction_already_in_a_club(self):
        auction = self._auction(club=self.other_club)
        self._make_club_admin(auction)
        auction.refresh_from_db()
        self.assertEqual(auction.club, self.other_club)


class BapTop10ChartTests(TestCase):
    """Cumulative points chart for the top 10 members: green is you, red the leader, blue everyone else."""

    GREEN = "#198754"
    RED = "#dc3545"
    BLUE = "#0d6efd"

    def setUp(self):
        from auctions.views.base import _club_top10_chart_data, _last_n_month_starts, _ytd_month_starts

        self._chart = _club_top10_chart_data
        self._all_months = _last_n_month_starts(60)
        self._ytd_months = _ytd_month_starts()
        self.club = Club.objects.create(name="Chart Club", slug="chartclub", enable_breeder_award_program=True)
        self.this_year = timezone.now().year
        # Three members so we can see all three colors at once.
        self.first = self._member("First Place", user_name="firstplace")
        self.current = self._member("Current User", user_name="currentuser")
        self.third = self._member("Third Member", user_name="thirdmember")
        # First place: most points. Current user: middle. Third: least.
        self._award(self.first, points=30, month_offset=2)
        self._award(self.first, points=20, month_offset=1)
        self._award(self.current, points=15, month_offset=2)
        self._award(self.current, points=10, month_offset=0)
        self._award(self.third, points=5, month_offset=1)

    def _member(self, name, user_name):
        user = User.objects.create_user(user_name, f"{user_name}@example.com", "pw")
        return ClubMember.objects.create(club=self.club, user=user, name=name)

    def _award(self, member, points, month_offset=0, year=None, lot=None):
        today = timezone.localdate().replace(day=1)
        month = today.month - month_offset
        year = year or self.this_year
        while month <= 0:
            month += 12
            year -= 1
        return BapAward.objects.create(club_member=member, date=datetime.date(year, month, 1), points=points, lot=lot)

    def _chart_data(self, current_member=None, is_ytd=False):
        months = self._ytd_months if is_ytd else self._all_months
        return self._chart(self.club, "bap_points", "points", current_member, months, is_ytd=is_ytd)

    def test_color_scheme(self):
        data = self._chart_data(current_member=self.current)
        by_label = {d["label"]: d for d in data["datasets"]}
        self.assertEqual(by_label["First Place"]["borderColor"], self.RED)
        self.assertEqual(by_label["Current User"]["borderColor"], self.GREEN)
        self.assertEqual(by_label["Third Member"]["borderColor"], self.BLUE)

    def test_current_user_wins_when_also_first_place(self):
        # Green takes precedence for a viewer who leads.
        data = self._chart_data(current_member=self.first)
        by_label = {d["label"]: d for d in data["datasets"]}
        self.assertEqual(by_label["First Place"]["borderColor"], self.GREEN)

    def test_first_place_dataset_is_ordered_first(self):
        data = self._chart_data()
        self.assertEqual(data["datasets"][0]["label"], "First Place")

    def test_cumulative_running_totals(self):
        data = self._chart_data(current_member=self.current)
        by_label = {d["label"]: d for d in data["datasets"]}
        # First place ends at 30 + 20 = 50, monotonic non-decreasing.
        first_series = by_label["First Place"]["data"]
        self.assertEqual(first_series[-1], 50)
        self.assertEqual(first_series, sorted(first_series))

    def test_limited_to_ten_members(self):
        for i in range(12):
            m = self._member(f"Filler {i}", user_name=f"filler{i}")
            self._award(m, points=1, month_offset=1)
        data = self._chart_data()
        self.assertEqual(len(data["datasets"]), 10)

    def test_returns_none_without_points(self):
        empty = Club.objects.create(name="Empty", slug="emptyclub", enable_breeder_award_program=True)
        self.assertIsNone(self._chart(empty, "bap_points", "points", None, self._all_months, is_ytd=False))

    def test_ytd_excludes_prior_years(self):
        self._award(self.current, points=100, year=self.this_year - 1, month_offset=0)
        self.current.refresh_from_db()
        data = self._chart_data(current_member=self.current, is_ytd=True)
        by_label = {d["label"]: d for d in data["datasets"]}
        # Only this year's points: 25 most of the year, less in January and February, when the
        # setUp awards a month or two back land last year. Never the 100 from last year.
        self.assertEqual(by_label["Current User"]["data"][-1], self.current.bap_points_ytd)
        self.assertLess(self.current.bap_points_ytd, 100)

    def test_all_time_includes_prior_years(self):
        self._award(self.current, points=100, year=self.this_year - 1, month_offset=0)
        data = self._chart_data(current_member=self.current, is_ytd=False)
        by_label = {d["label"]: d for d in data["datasets"]}
        self.assertEqual(by_label["Current User"]["data"][-1], 125)

    def test_deleted_lot_award_excluded_to_match_leaderboard(self):
        # Awards on deleted lots are dropped, matching the leaderboard.
        auction = Auction.objects.create(
            created_by=self.current.user,
            title="Chart Auction",
            is_online=True,
            date_start=timezone.now() - datetime.timedelta(days=5),
            date_end=timezone.now() - datetime.timedelta(days=4),
            club=self.club,
        )
        lot = Lot.objects.create(lot_name="Deleted lot", auction=auction, quantity=1, is_deleted=True)
        self._award(self.current, points=99, month_offset=0, lot=lot)
        self.current.refresh_from_db()
        data = self._chart_data(current_member=self.current)
        by_label = {d["label"]: d for d in data["datasets"]}
        self.assertEqual(by_label["Current User"]["data"][-1], self.current.bap_points)
        self.assertEqual(by_label["Current User"]["data"][-1], 25)

    def test_hap_and_cap_use_their_own_fields(self):
        BapAward.objects.create(
            club_member=self.first, date=timezone.localdate().replace(day=1), hap_points=7, cap_points=3
        )
        self.first.refresh_from_db()
        hap = self._chart(self.club, "hap_points", "hap_points", None, self._all_months)
        cap = self._chart(self.club, "culture_points", "cap_points", None, self._all_months)
        self.assertEqual(hap["datasets"][0]["data"][-1], 7)
        self.assertEqual(cap["datasets"][0]["data"][-1], 3)

    def test_chart_markup_renders_in_bap_tab(self):
        client = Client()
        client.force_login(self.current.user)
        response = client.get(reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "bap"}))
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn('id="bap-top10-chart-ytd"', html)
        self.assertIn('id="bap-top10-chart-ytd-data"', html)
        self.assertIsNotNone(response.context.get("bap_top10_chart_ytd"))


class BapPastYearsTests(TestCase):
    """Earlier years' standings under each leaderboard, as many years back as the club asks for."""

    def setUp(self):
        self.club = Club.objects.create(name="Past Club", slug="pastclub", enable_breeder_award_program=True)
        self.this_year = timezone.localdate().year
        self.alice = self._member("Alice Breeder", "alicepast")
        self.bob = self._member("Bob Breeder", "bobpast")

    def _member(self, name, user_name):
        user = User.objects.create_user(user_name, f"{user_name}@example.com", "pw")
        return ClubMember.objects.create(club=self.club, user=user, name=name)

    def _award(self, member, years_ago, **points):
        return BapAward.objects.create(
            club_member=member, date=datetime.date(self.this_year - years_ago, 6, 1), **points
        )

    def _past(self, member=None):
        from auctions.views.base import _bap_past_years

        self.club.refresh_from_db()
        return _bap_past_years(self.club, member)

    def test_each_year_ranks_its_own_points_newest_first(self):
        self._award(self.alice, 1, points=5)
        self._award(self.bob, 1, points=9)
        self._award(self.alice, 2, points=4, hap_points=2)
        self._award(self.alice, 0, points=100)  # this year: the year-to-date board's, not a past year's
        self._award(self.bob, 4, points=50)  # older than the default three years
        past = self._past()
        bap = past["bap"]
        self.assertEqual([board["year"] for board in bap], [self.this_year - 1, self.this_year - 2])
        self.assertEqual(
            [(rank, m.pk, points) for rank, m, _me, points in bap[0]["entries"]],
            [(1, self.bob.pk, 9), (2, self.alice.pk, 5)],
        )
        self.assertEqual(past["hap"][0]["year"], self.this_year - 2)
        self.assertNotIn("culture", past)

    def test_zero_years_hides_them(self):
        self._award(self.alice, 1, points=5)
        Club.objects.filter(pk=self.club.pk).update(bap_past_years=0)
        self.assertEqual(self._past(), {})

    def test_a_deleted_lots_points_drop_out(self):
        auction = Auction.objects.create(
            title="Old auction",
            is_online=True,
            date_start=timezone.now() - datetime.timedelta(days=400),
            date_end=timezone.now() - datetime.timedelta(days=399),
            club=self.club,
        )
        lot = Lot.objects.create(lot_name="Deleted lot", auction=auction, quantity=1, is_deleted=True)
        self._award(self.alice, 1, points=5, lot=lot)
        self._award(self.bob, 1, points=2)
        entries = self._past()["bap"][0]["entries"]
        self.assertEqual([m.pk for _rank, m, _me, _points in entries], [self.bob.pk])

    def test_the_viewer_shows_at_their_rank_below_the_top_ten(self):
        for i in range(10):
            self._award(self._member(f"Member {i}", f"pastmember{i}"), 1, points=20 + i)
        self._award(self.alice, 1, points=1)
        entries = self._past(self.alice)["bap"][0]["entries"]
        self.assertEqual(len(entries), 11)
        self.assertEqual(entries[-1][:3], (11, self.alice, True))
        self.assertEqual(len(self._past()["bap"][0]["entries"]), 10)

    def test_the_bap_tab_shows_past_years(self):
        self._award(self.bob, 1, points=9)
        client = Client()
        client.force_login(self.alice.user)
        response = client.get(reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "bap"}))
        self.assertContains(response, f'<h6 class="text-muted">{self.this_year - 1}</h6>')
        self.assertContains(response, "Bob Breeder")

    def test_the_club_website_lists_past_years_by_name_only(self):
        from auctions import club_sites

        self._award(self.bob, 1, points=9)
        ClubMember.objects.create(club=self.club, email="nameless-past@example.com")
        nameless = ClubMember.objects.get(email="nameless-past@example.com")
        self._award(nameless, 1, points=3)
        self.club.refresh_from_db()
        (award,) = club_sites.leaderboards(self.club)
        self.assertEqual(
            award["past"],
            [{"year": self.this_year - 1, "rows": [(1, "Bob Breeder", 9, False, ""), (2, "A member", 3, False, "")]}],
        )

    def test_the_club_website_shows_the_viewer_their_own_row(self):
        from auctions import club_sites

        for i in range(10):
            member = self._member(f"Member {i}", f"sitemember{i}")
            self._award(member, 0, points=20 + i)
            self._award(member, 1, points=20 + i)
        self._award(self.alice, 0, points=1)
        self._award(self.alice, 1, points=2)
        self.club.refresh_from_db()
        self.alice.refresh_from_db()
        (award,) = club_sites.leaderboards(self.club, self.alice)
        ytd = next(board for board in award["boards"] if board["period"] == "ytd")
        self.assertEqual(ytd["rows"][-1], (11, "Alice Breeder", 1, True, ""))
        self.assertEqual(award["past"][0]["rows"][-1], (11, "Alice Breeder", 2, True, ""))
        (anonymous,) = club_sites.leaderboards(self.club)
        self.assertNotIn("Alice Breeder", str(anonymous))

    def test_the_club_page_never_shows_a_nameless_members_email(self):
        nameless = ClubMember.objects.create(club=self.club, email="nameless-page@example.com")
        self._award(nameless, 1, points=3)
        self._award(nameless, 0, points=3)
        response = Client().get(reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "bap"}))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "nameless-page@example.com")
        self.assertContains(response, "A member")

    def test_a_tie_never_shows_one_rank_twice(self):
        from auctions.views.base import _bap_leaderboard

        for i in range(10):
            self._award(self._member(f"Tied {i}", f"tied{i}"), 0, points=20)
        self._award(self.alice, 0, points=20)
        self.alice.refresh_from_db()
        ranks = [rank for rank, _m, _me in _bap_leaderboard(self.club, "bap_points_ytd", self.alice)]
        self.assertEqual(len(ranks), len(set(ranks)))

    def test_bap_settings_set_the_count_and_keep_it_when_left_off(self):
        ClubMember.objects.filter(pk=self.alice.pk).update(permission_manage_bap=True)
        client = Client()
        client.force_login(self.alice.user)
        url = reverse("club_bap_settings", kwargs={"slug": self.club.slug})
        base = {"auto_add_points": True, "min_quantity": 5, "days_between_same_name_lots": 0}
        base |= {"days_between_same_species_lots": 0, "points_for_custom_checkbox": 0}
        self.assertEqual(client.post(url, base | {"bap_past_years": 5}).status_code, 302)
        self.club.refresh_from_db()
        self.assertEqual(self.club.bap_past_years, 5)
        client.post(url, base)
        self.club.refresh_from_db()
        self.assertEqual(self.club.bap_past_years, 5)
        self.assertEqual(client.post(url, base | {"bap_past_years": 99}).status_code, 200)


class BapLevelFlairTests(TestCase):
    """The breeder level a lot shows beside its seller, on every leaderboard and the member modal."""

    _member = BapPastYearsTests._member
    _award = BapPastYearsTests._award

    def setUp(self):
        BapPastYearsTests.setUp(self)
        ClubDiscordRole.objects.create(club=self.club, role_id="b1", role_name="Breeder", bap_points_for_role=5)
        ClubDiscordRole.objects.create(club=self.club, role_id="b2", role_name="Master Breeder", bap_points_for_role=50)
        self._award(self.bob, 1, points=60)
        self._award(self.bob, 0, points=1)
        self._award(self.alice, 0, points=2)

    def test_club_page_boards_show_each_members_level(self):
        client = Client()
        client.force_login(self.alice.user)
        response = client.get(reverse("club_detail_tab", kwargs={"slug": self.club.slug, "tab": "bap"}))
        html = response.content.decode()
        # Alice has 2 points, under every threshold: no badge for her.
        self.assertIn("Master Breeder", html)
        self.assertNotIn("> Breeder<", html)

    def test_levels_come_from_one_query_and_match_the_lot_pages(self):
        from auctions.views.base import with_levels

        members = list(ClubMember.objects.filter(club=self.club).select_related("club"))
        with self.assertNumQueries(1):
            rows = with_levels(self.club, "bap", [(1, m, False) for m in members])
        levels = {m.pk: level for _rank, m, _me, level in rows}
        self.assertEqual(levels[self.bob.pk], "Master Breeder")
        self.assertEqual(levels[self.alice.pk], "")
        for member in members:
            self.assertEqual(levels[member.pk], member.bap_level)

    def test_horticultural_boards_use_horticultural_levels(self):
        from auctions import club_sites

        Club.objects.filter(pk=self.club.pk).update(separate_hap=True, separate_cap=True)
        ClubDiscordRole.objects.create(club=self.club, role_id="h1", role_name="Green Thumb", hap_points_for_role=20)
        self._award(self.bob, 0, hap_points=25, cap_points=5)
        self.club.refresh_from_db()
        awards = {award["key"]: award for award in club_sites.leaderboards(self.club)}
        hap_levels = {row[4] for board in awards["hap"]["boards"] for row in board["rows"]}
        cap_levels = {row[4] for board in awards["culture"]["boards"] for row in board["rows"]}
        self.assertEqual(hap_levels, {"Green Thumb"})
        self.assertEqual(cap_levels, {""})

    def test_the_club_website_rows_carry_the_level(self):
        from auctions import club_sites

        self.club.refresh_from_db()
        (award,) = club_sites.leaderboards(self.club)
        rows = [row for board in award["boards"] for row in board["rows"]]
        rows += [row for board in award["past"] for row in board["rows"]]
        self.assertIn((1, "Bob Breeder", 61, False, "Master Breeder"), rows)
        self.assertIn((1, "Bob Breeder", 60, False, "Master Breeder"), rows)

    def test_the_member_modal_shows_the_level_after_the_number(self):
        Club.objects.filter(pk=self.club.pk).update(show_member_barcode=True)
        ClubMember.objects.filter(pk=self.alice.pk).update(permission_admin=True)
        self.bob.refresh_from_db()
        client = Client()
        client.force_login(self.alice.user)
        response = client.get(reverse("clubmember_admin", kwargs={"pk": self.bob.pk}))
        html = response.content.decode()
        number = html.index(f"#{self.bob.membership_number}")
        self.assertLess(number, html.index("Master Breeder"))


class ClubTreasurerReportViewTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.owner = User.objects.create_user(username="treasury_owner", password="testpass", email="owner@example.com")
        self.money_user = User.objects.create_user(
            username="treasury_user", password="testpass", email="money@example.com"
        )
        self.club = Club.objects.create(name="Treasury Club", enable_membership=True)
        ClubMember.objects.create(club=self.club, user=self.money_user, permission_money=True)
        ClubMember.objects.create(
            club=self.club, name="Renewed Member", membership_last_paid=datetime.date(2026, 5, 10), is_deleted=False
        )
        ClubMoney.objects.create(
            club=self.club,
            date=datetime.date(2026, 5, 5),
            amount=Decimal("12.00"),
            description="In range",
            category=ClubMoney.CATEGORY_DONATION,
        )
        ClubMoney.objects.create(
            club=self.club,
            date=datetime.date(2026, 4, 5),
            amount=Decimal("8.00"),
            description="Out of range",
            category=ClubMoney.CATEGORY_DONATION,
        )
        auction = Auction.objects.create(
            created_by=self.owner,
            title="Treasury Auction",
            is_online=True,
            date_start=timezone.now() - datetime.timedelta(days=5),
            date_end=timezone.now() - datetime.timedelta(days=4),
            club=self.club,
        )
        pickup = PickupLocation.objects.create(name="Treasury Pickup", auction=auction, pickup_time=timezone.now())
        tos = AuctionTOS.objects.create(user=self.owner, auction=auction, pickup_location=pickup)
        Invoice.objects.create(auctiontos_user=tos, status="DRAFT")
        self.client.force_login(self.money_user)

    def test_treasurer_report_page_loads(self):
        response = self.client.get(
            reverse("club_treasurer_report", kwargs={"slug": self.club.slug}),
            {"start_date": "2026-05-01", "end_date": "2026-05-31"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Treasurer's Report")
        self.assertContains(response, "In range")

    def test_treasurer_report_export_respects_date_filters(self):
        response = self.client.get(
            reverse("club_treasurer_report_export", kwargs={"slug": self.club.slug}),
            {"start_date": "2026-05-01", "end_date": "2026-05-31"},
        )
        self.assertEqual(response.status_code, 200)
        content = response.content.decode()
        self.assertIn("In range", content)
        self.assertNotIn("Out of range", content)

    def test_treasurer_report_add_record_returns_json(self):
        response = self.client.post(
            reverse("club_money_add", kwargs={"slug": self.club.slug}),
            {
                "date": "2026-05-20",
                "amount": "-4.00",
                "description": "Room rental",
                "category": ClubMoney.CATEGORY_MEETING_LOCATION_COST,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertTrue(ClubMoney.objects.filter(club=self.club, description="Room rental").exists())

    def test_treasurer_report_balance_books_creates_adjustment(self):
        response = self.client.post(
            reverse("club_money_balance", kwargs={"slug": self.club.slug}),
            {"account_balance": "25.00"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertTrue(ClubMoney.objects.filter(club=self.club, category=ClubMoney.CATEGORY_ADJUSTMENT).exists())


class ClubTreasurerReportPromptTests(TestCase):
    """The two lines above the report: on-site payments when none is set up, and the latest auction's stats."""

    def setUp(self):
        self.treasurer = User.objects.create_user(username="prompt_treasurer", password="pw", email="pt@example.com")
        self.club = Club.objects.create(name="Prompt Club")
        ClubMember.objects.create(club=self.club, user=self.treasurer, permission_money=True)
        self.client.force_login(self.treasurer)
        self.url = reverse("club_treasurer_report", kwargs={"slug": self.club.slug})
        self.settings_url = reverse("club_membership_settings", kwargs={"slug": self.club.slug})

    def auction(self, ended_hours_ago, club=None, **fields):
        end = timezone.now() - datetime.timedelta(hours=ended_hours_ago)
        return Auction.objects.create(
            created_by=self.treasurer,
            title=fields.pop("title", "Spring swap"),
            is_online=True,
            date_start=end - datetime.timedelta(days=1),
            date_end=end,
            club=club if club is not None else self.club,
            **fields,
        )

    def test_no_payments_links_the_payment_settings_instead_of_the_disclaimer(self):
        response = self.client.get(self.url)
        self.assertContains(response, "Enable on-site payments to get more complete data here")
        self.assertContains(response, f'href="{self.settings_url}"')
        self.assertNotContains(response, "not financial software")

    def test_any_payment_kind_keeps_the_disclaimer(self):
        from unittest import mock

        with mock.patch.object(Club, "can_accept_square", new_callable=mock.PropertyMock, return_value=True):
            response = self.client.get(self.url)
        self.assertContains(response, "not financial software")
        self.assertNotContains(response, "Enable on-site payments")

    def test_a_club_auction_that_just_ended_links_its_stats(self):
        auction = self.auction(ended_hours_ago=5)
        response = self.client.get(self.url)
        self.assertContains(response, "Looking for Spring swap numbers?")
        self.assertContains(response, reverse("auction_stats", kwargs={"slug": auction.slug}))

    def test_no_stats_line_after_two_days_or_for_another_clubs_auction(self):
        self.auction(ended_hours_ago=60)
        self.assertNotContains(self.client.get(self.url), "numbers?")
        self.auction(ended_hours_ago=2, club=Club.objects.create(name="Other Club"), title="Elsewhere")
        self.assertNotContains(self.client.get(self.url), "numbers?")


class ClubTreasurerOutstandingInvoiceTests(TestCase):
    """The treasurer report's outstanding invoices: owed after payments."""

    def setUp(self):
        self.owner = User.objects.create_user(username="oi_owner", password="pw", email="oi_owner@example.com")
        self.money_user = User.objects.create_user(username="oi_money", password="pw", email="oi_money@example.com")
        self.club = Club.objects.create(name="Outstanding Club")
        ClubMember.objects.create(club=self.club, user=self.money_user, permission_money=True)
        self.auction = Auction.objects.create(
            created_by=self.owner,
            title="Outstanding Auction",
            is_online=True,
            date_start=datetime.datetime(2026, 5, 15, 12, 0, tzinfo=datetime.timezone.utc),
            date_end=datetime.datetime(2026, 5, 16, 12, 0, tzinfo=datetime.timezone.utc),
            club=self.club,
        )
        self.pickup = PickupLocation.objects.create(name="OI Pickup", auction=self.auction, pickup_time=timezone.now())
        self.start = datetime.date(2026, 5, 1)
        self.end = datetime.date(2026, 5, 31)
        self._tos_count = 0

    def _invoice(self, calculated_total, status="UNPAID", payment=None, auction=None):
        auction = auction or self.auction
        self._tos_count += 1
        tos = AuctionTOS.objects.create(
            name=f"Member {self._tos_count}",
            auction=auction,
            pickup_location=PickupLocation.objects.filter(auction=auction).first(),
        )
        invoice = Invoice.objects.create(auctiontos_user=tos, status=status)
        Invoice.objects.filter(pk=invoice.pk).update(calculated_total=calculated_total)
        if payment is not None:
            InvoicePayment.objects.create(invoice=invoice, amount=Decimal(str(payment)))
        return invoice

    def _summary(self):
        from auctions.views import ClubTreasurerReportView

        view = ClubTreasurerReportView()
        view.club = self.club
        return view._outstanding_invoices(self.start, self.end)

    def test_unpaid_invoice_with_balance_is_outstanding(self):
        self._invoice(calculated_total=-50, status="UNPAID")
        result = self._summary()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["amount"], Decimal("50.00"))

    def test_invoice_owing_cents_is_outstanding(self):
        """Owing $0.75 counts (calculated_total used to be an IntegerField)."""
        self._invoice(calculated_total=Decimal("-0.75"), status="UNPAID")
        result = self._summary()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["amount"], Decimal("0.75"))

    def test_fully_paid_invoice_is_not_outstanding(self):
        # Paid in full but still UNPAID.
        self._invoice(calculated_total=-30, status="UNPAID", payment=30)
        result = self._summary()
        self.assertEqual(result["count"], 0)
        self.assertEqual(result["amount"], Decimal("0.00"))

    def test_partial_payment_counts_only_remaining_balance(self):
        self._invoice(calculated_total=-10, status="UNPAID", payment=4)
        result = self._summary()
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["amount"], Decimal("6.00"))

    def test_paid_status_invoice_is_not_outstanding(self):
        self._invoice(calculated_total=-25, status="PAID")
        self.assertEqual(self._summary()["count"], 0)

    def test_seller_invoice_owed_by_club_is_not_outstanding(self):
        # Positive means a payout.
        self._invoice(calculated_total=40, status="UNPAID")
        self.assertEqual(self._summary()["count"], 0)

    def test_counts_and_amounts_aggregate(self):
        self._invoice(calculated_total=-50, status="UNPAID")  # owes 50
        self._invoice(calculated_total=-30, status="UNPAID", payment=30)  # settled
        self._invoice(calculated_total=-10, status="UNPAID", payment=4)  # owes 6
        self._invoice(calculated_total=40, status="UNPAID")  # club owes seller
        self._invoice(calculated_total=-20, status="PAID")  # paid
        result = self._summary()
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["amount"], Decimal("56.00"))

    def test_auction_outside_date_range_is_excluded(self):
        other = Auction.objects.create(
            created_by=self.owner,
            title="Old Auction",
            is_online=True,
            date_start=datetime.datetime(2026, 1, 10, 12, 0, tzinfo=datetime.timezone.utc),
            date_end=datetime.datetime(2026, 1, 11, 12, 0, tzinfo=datetime.timezone.utc),
            club=self.club,
        )
        PickupLocation.objects.create(name="Old Pickup", auction=other, pickup_time=timezone.now())
        self._invoice(calculated_total=-99, status="UNPAID", auction=other)
        self.assertEqual(self._summary()["count"], 0)

    def test_report_page_shows_outstanding_amount(self):
        self._invoice(calculated_total=-50, status="UNPAID")
        client = Client()
        client.force_login(self.money_user)
        response = client.get(
            reverse("club_treasurer_report", kwargs={"slug": self.club.slug}),
            {"start_date": "2026-05-01", "end_date": "2026-05-31"},
        )
        self.assertEqual(response.status_code, 200)
        summary = response.context["report_summary"]
        self.assertEqual(summary["outstanding_invoices"], 1)
        self.assertEqual(summary["outstanding_invoices_amount"], Decimal("50.00"))
        self.assertContains(response, "still owed to the club")

    def test_summary_reports_money_in_out_and_net(self):
        ClubMoney.objects.create(
            club=self.club,
            date=datetime.date(2026, 5, 10),
            amount=Decimal("100.00"),
            category=ClubMoney.CATEGORY_DONATION,
        )
        ClubMoney.objects.create(
            club=self.club,
            date=datetime.date(2026, 5, 11),
            amount=Decimal("-40.00"),
            category=ClubMoney.CATEGORY_SPEAKER_COSTS,
        )
        client = Client()
        client.force_login(self.money_user)
        response = client.get(
            reverse("club_treasurer_report", kwargs={"slug": self.club.slug}),
            {"start_date": "2026-05-01", "end_date": "2026-05-31"},
        )
        summary = response.context["report_summary"]
        self.assertEqual(summary["money_in"], Decimal("100.00"))
        self.assertEqual(summary["money_out"], Decimal("40.00"))
        self.assertEqual(summary["net"], Decimal("60.00"))
