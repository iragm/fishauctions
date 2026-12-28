"""Regression tests for the December 2026 review of invoices, payments and their webhooks."""

import json
from decimal import Decimal
from unittest.mock import MagicMock, PropertyMock, patch

from django.test import override_settings
from django.urls import reverse

from auctions.models import Club, Invoice, InvoicePayment
from auctions.tests import StandardTestCase
from auctions.views import QuickCheckoutHTMX
from auctions.views.payments import PayPalSuccessView

PAYPAL_SETTINGS = {
    "PAYPAL_WEBHOOK_ID": "WH-TESTID",
    "PAYPAL_API_BASE": "https://api-m.sandbox.paypal.com",
    "PAYPAL_CLIENT_ID": "site-client-id",
    "PAYPAL_SECRET": "site-secret",
    "PAYPAL_PLATFORM_FEE": Decimal(0),
}

PAYPAL_HEADERS = {
    "HTTP_PAYPAL_TRANSMISSION_ID": "trans-id-123",
    "HTTP_PAYPAL_TRANSMISSION_TIME": "2024-01-01T00:00:00Z",
    "HTTP_PAYPAL_CERT_URL": "https://api.paypal.com/v1/notifications/certs/cert123",
    "HTTP_PAYPAL_AUTH_ALGO": "SHA256withRSA",
    "HTTP_PAYPAL_TRANSMISSION_SIG": "sig-abc123",
}


def _ok(payload):
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    response.headers = {}
    return response


def _order(invoice_pk, value="5.00"):
    return {
        "id": "ORDER-9",
        "status": "COMPLETED",
        "purchase_units": [
            {
                "reference_id": str(invoice_pk),
                "amount": {"currency_code": "USD", "value": value},
                "payments": {"captures": [{"id": "CAPTURE-9", "amount": {"currency_code": "USD", "value": value}}]},
            }
        ],
    }


@override_settings(**PAYPAL_SETTINGS)
class PayPalReturnPageTests(StandardTestCase):
    def setUp(self):
        super().setUp()
        self.url = reverse("paypal_success")
        self.invoiceB.status = "UNPAID"
        self.invoiceB.save()

    def test_a_token_that_is_a_path_never_reaches_paypal(self):
        with patch.object(PayPalSuccessView, "post_to_paypal") as capture:
            response = self.client.get(self.url, {"token": "../../v1/payments/payouts"})
        capture.assert_not_called()
        self.assertEqual(response.status_code, 302)

    def test_no_token_never_reaches_paypal(self):
        with patch.object(PayPalSuccessView, "post_to_paypal") as capture:
            response = self.client.get(self.url)
        capture.assert_not_called()
        self.assertEqual(response.status_code, 302)

    def test_a_mangled_invoice_parameter_is_not_a_500(self):
        with patch.object(PayPalSuccessView, "post_to_paypal", return_value={"status": "PAYER_ACTION_REQUIRED"}):
            response = self.client.get(self.url, {"token": "ORDER-9", "invoice": "not-a-uuid"})
        self.assertEqual(response.status_code, 302)

    def test_a_clubs_own_app_cannot_credit_another_invoice(self):
        """reference_id is whatever the order's creator wrote; only the invoice's own PayPal app may credit it."""
        club = Club.objects.create(
            name="Own App Club",
            membership_annual_fee=Decimal("20.00"),
            allow_non_oauth_paypal=True,
            paypal_client_id="club-cid",
            paypal_secret="club-secret",
        )
        own_invoice = Invoice.objects.create(club=club, buyer=self.userB, status="UNPAID", renewal_needed=True)
        with patch.object(PayPalSuccessView, "post_to_paypal", return_value=_order(self.invoiceB.pk)):
            self.client.get(self.url, {"token": "ORDER-9", "invoice": str(own_invoice.no_login_link)})
        self.assertFalse(InvoicePayment.objects.filter(invoice=self.invoiceB).exists())
        self.invoiceB.refresh_from_db()
        self.assertEqual(self.invoiceB.status, "UNPAID")


@override_settings(**PAYPAL_SETTINGS)
class PayPalWebhookClubInvoiceTests(StandardTestCase):
    def test_an_approved_order_for_a_club_invoice_is_acknowledged(self):
        """A club's dues invoice has no auction; ``invoice.auction.pk`` was a 500 that PayPal kept retrying."""
        club = Club.objects.create(name="Dues Club", membership_annual_fee=Decimal("20.00"))
        invoice = Invoice.objects.create(club=club, buyer=self.userB, status="UNPAID", renewal_needed=True)
        event = {
            "id": "WH-1",
            "event_type": "CHECKOUT.ORDER.APPROVED",
            "resource": {"purchase_units": [{"reference_id": str(invoice.pk)}]},
        }
        with patch(
            "requests.post",
            side_effect=[_ok({"access_token": "t"}), _ok({"verification_status": "SUCCESS"})],
        ):
            response = self.client.post(
                reverse("paypal-webhook"), data=json.dumps(event), content_type="application/json", **PAYPAL_HEADERS
            )
        self.assertEqual(response.status_code, 200)


class SquareRefundWithoutReasonTests(StandardTestCase):
    def test_a_refund_with_a_null_reason_is_recorded(self):
        payment = InvoicePayment.objects.create(
            invoice=self.invoiceB,
            external_id="SQ-PAY-1",
            amount=Decimal("20.00"),
            amount_available_to_refund=Decimal("20.00"),
            currency="USD",
            payment_method="Square",
        )
        event = {
            "merchant_id": "MERCHANT-X",
            "type": "refund.updated",
            "data": {
                "object": {
                    "refund": {
                        "id": "SQ-REFUND-1",
                        "status": "COMPLETED",
                        "payment_id": payment.external_id,
                        "amount_money": {"amount": 500, "currency": "USD"},
                        "reason": None,
                    }
                }
            },
        }
        with override_settings(SQUARE_WEBHOOK_SIGNATURE_KEY="", DEBUG=True):
            response = self.client.post(
                reverse("square_webhook"), data=json.dumps(event), content_type="application/json"
            )
        self.assertEqual(response.status_code, 200)
        refund = InvoicePayment.objects.get(external_id="SQ-REFUND-1")
        self.assertEqual(refund.amount, Decimal("-5.00"))
        self.assertEqual(refund.memo, "")


class QuickCheckoutInTheAppTests(StandardTestCase):
    def test_the_app_makes_no_paypal_order_or_square_link(self):
        """The app hides both QR codes, so the orders behind them were made for nothing on every search."""
        self.in_person_tos.bidder_number = "APP9"
        self.in_person_tos.save()
        Invoice.objects.get_or_create(auctiontos_user=self.in_person_tos)
        self.client.force_login(self.admin_user)
        url = reverse("auction_quick_checkout_htmx", kwargs={"slug": self.in_person_auction.slug, "filter": "APP9"})
        with (
            patch.object(Invoice, "show_paypal_button", new_callable=PropertyMock, return_value=True),
            patch.object(Invoice, "show_square_button", new_callable=PropertyMock, return_value=True),
            patch.object(Invoice, "reason_for_payment_not_available", new_callable=PropertyMock, return_value=""),
            patch.object(QuickCheckoutHTMX, "create_order", return_value="https://paypal.example/approve") as order,
            patch.object(
                QuickCheckoutHTMX, "create_payment_link", return_value=("https://squareup.com/pay/x", None)
            ) as link,
        ):
            self.client.get(url, HTTP_USER_AGENT="FishAuctionsApp/1.0 (iOS)")
            order.assert_not_called()
            link.assert_not_called()
            self.client.get(url, HTTP_USER_AGENT="Mozilla/5.0")
            order.assert_called_once()
            link.assert_called_once()

    def test_searches_ask_for_the_slashed_url(self):
        """The route ends in a slash; without it every search was a redirect and a second request."""
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("auction_quick_checkout", kwargs={"slug": self.in_person_auction.slug}))
        self.assertNotContains(response, "/checkout/' + searchTerm, ")
        self.assertContains(response, "/checkout/' + searchTerm + '/'")


class PrintedInvoiceTests(StandardTestCase):
    def test_the_printed_invoice_keeps_the_payment_instructions(self):
        """A stray endif hid everything from the button row to the label note whenever the invoice was printed."""
        self.online_auction.invoice_payment_instructions = "Pay at the front desk"
        self.online_auction.save()
        self.invoice.status = "DRAFT"
        self.invoice.save()
        self.client.force_login(self.admin_user)
        response = self.client.get(reverse("invoice_by_pk", kwargs={"pk": self.invoice.pk}) + "?print")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Pay at the front desk")
        self.assertNotContains(response, 'id="memo"')
