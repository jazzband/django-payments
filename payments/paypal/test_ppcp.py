"""Tests for PaypalPPCPProvider.

HTTP is mocked; payments are real testmain rows, so partial saves and the
conditional capture booking hit the database.
"""

from __future__ import annotations

import json
from decimal import Decimal
from unittest.mock import MagicMock
from unittest.mock import Mock
from unittest.mock import patch

import pytest
import requests
from django.db import connection
from django.db.models import QuerySet
from django.test import RequestFactory
from django.test import TestCase
from django.test import override_settings
from testmain.models import Payment

from payments import MissingPaymentInstrument
from payments import PaymentError
from payments import PaymentInstrumentRevoked
from payments import PaymentStatus
from payments import RedirectNeeded

from .ppcp import PaypalPPCPProvider

ORDER_ID = "5O190127TN364715T"
CAPTURE_ID = "3C679366HH908993F"
VAULT_ID = "8kk8451t"

OAUTH_RESPONSE = {
    "token_type": "Bearer",
    "access_token": "A21AAFs",
    "expires_in": 32400,
}

CREATE_ORDER_RESPONSE = {
    "id": ORDER_ID,
    "status": "PAYER_ACTION_REQUIRED",
    "links": [
        {
            "href": "https://api-m.sandbox.paypal.com/v2/checkout/orders/" + ORDER_ID,
            "rel": "self",
            "method": "GET",
        },
        {
            "href": "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID,
            "rel": "payer-action",
            "method": "GET",
        },
    ],
}


def capture_response(status="COMPLETED", vault=None, fee="0.84"):
    response = {
        "id": ORDER_ID,
        "status": status,
        "purchase_units": [
            {
                "payments": {
                    "captures": [
                        {
                            "id": CAPTURE_ID,
                            "status": "COMPLETED",
                            "amount": {"currency_code": "USD", "value": "14.31"},
                            "seller_receivable_breakdown": {
                                "paypal_fee": {
                                    "currency_code": "USD",
                                    "value": fee,
                                },
                            },
                        }
                    ]
                }
            }
        ],
    }
    if vault:
        response["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": vault, "status": "VAULTED"}}}
        }
    return response


PERSISTED_FIELDS = (
    "status",
    "message",
    "transaction_id",
    "captured_amount",
    "extra_data",
)


class PaymentStub(Payment):
    """testmain's Payment, recording the token hooks the provider calls.

    A real row, so partial saves behave as in an application; ``persisted``
    holds what reached the database.
    """

    instrument_token = None
    store_instrument = False

    class Meta:
        proxy = True
        app_label = "testmain"

    @property
    def instrument_token_calls(self):
        return self.__dict__.setdefault("_instrument_token_calls", [])

    @property
    def persisted(self):
        rows = type(self).objects.filter(pk=self.pk).values(*PERSISTED_FIELDS)
        return rows.first() or {}

    @property
    def saved(self):
        return type(self).objects.filter(pk=self.pk).exists()

    def get_process_url(self):
        return f"/payments/process/{self.token}/"

    def get_success_url(self):
        return "/payment/success/"

    def get_failure_url(self):
        return "/payment/failure/"

    def should_store_payment_instrument(self):
        return self.store_instrument

    def get_payment_instrument_token(self):
        return self.instrument_token

    def set_payment_instrument_token(self, token, **kwargs):
        self.instrument_token_calls.append((token, kwargs))

    def invalidate_payment_instrument_token(self):
        self.instrument_token = None


def make_payment():
    return PaymentStub.objects.create(
        variant="paypal-ppcp",
        status=PaymentStatus.WAITING,
        currency="USD",
        total=Decimal("14.31"),
        description="Plan purchase",
    )


@override_settings(PAYMENT_HOST="example.com")
class PPCPTestCase(TestCase):
    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.vault_provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.payment = make_payment()
        self.factory = RequestFactory()

    def _mock_api(self, provider, responses):
        """Patch OAuth + api_post; api_post returns responses in order."""
        provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        mock = MagicMock(side_effect=responses)
        provider.api_post = mock
        return mock

    def _charge(self, payment=None):
        """Charge through BasePayment, which checks the payment first."""
        payment = payment or self.payment
        with patch("payments.models.provider_factory") as factory:
            factory.return_value = self.vault_provider
            payment.charge_payment_instrument()

    def _pending_capture_response(self):
        """Order COMPLETED but the capture itself not settled (eCheck)."""
        response = capture_response()
        capture = response["purchase_units"][0]["payments"]["captures"][0]
        capture["status"] = "PENDING"
        capture["status_details"] = {"reason": "ECHECK"}
        del capture["seller_receivable_breakdown"]
        return response


class PaypalPPCPProviderTests(PPCPTestCase):
    def test_get_form_creates_order_and_redirects(self):
        api = self._mock_api(self.provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded) as cm:
            self.provider.get_form(self.payment)
        assert (
            str(cm.value)
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )
        assert self.payment.status == PaymentStatus.WAITING
        assert json.loads(self.payment.extra_data)["ppcp_order"]["id"] == ORDER_ID
        body = api.call_args_list[0].args[1]
        assert body["intent"] == "CAPTURE"
        assert body["purchase_units"][0]["amount"] == {
            "currency_code": "USD",
            "value": "14.31",
        }
        assert "attributes" not in body["payment_source"]["paypal"]

    def test_get_form_vault_variant_requests_vaulting(self):
        api = self._mock_api(self.vault_provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded):
            self.vault_provider.get_form(self.payment)
        body = api.call_args_list[0].args[1]
        assert (
            body["payment_source"]["paypal"]["attributes"]["vault"]["store_in_vault"]
            == "ON_SUCCESS"
        )

    def test_get_form_reuses_existing_order(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        api = self._mock_api(self.provider, [])
        with pytest.raises(RedirectNeeded):
            self.provider.get_form(self.payment)
        api.assert_not_called()

    def test_get_form_keeps_a_settled_payment(self):
        for status in (PaymentStatus.CONFIRMED, PaymentStatus.REFUNDED):
            with self.subTest(status=status):
                self.payment.status = status
                self.payment.extra_data = json.dumps(
                    {"ppcp_order": CREATE_ORDER_RESPONSE}
                )
                self.payment.save()
                api = self._mock_api(self.provider, [])
                with pytest.raises(RedirectNeeded) as cm:
                    self.provider.get_form(self.payment)
                assert str(cm.value) == self.payment.get_success_url()
                assert self.payment.persisted["status"] == status
                api.assert_not_called()

    def test_process_data_captures_and_confirms(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [capture_response()])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert response.url == self.payment.get_success_url()
        # Assert on PERSISTED state: change_status saves only status+message,
        # so the provider must have explicitly saved the capture bookkeeping.
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == self.payment.total
        assert "ppcp_capture" in json.loads(self.payment.persisted["extra_data"])

    def test_process_data_stores_vault_token(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [capture_response(vault=VAULT_ID)])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        token, kwargs = self.payment.instrument_token_calls[0]
        assert token == VAULT_ID
        assert kwargs == {}

    def test_process_data_without_approval_rejects(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        api = self._mock_api(self.provider, [])
        request = self.factory.get(self.payment.get_process_url(), {"token": ORDER_ID})
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.REJECTED
        assert response.url == self.payment.get_failure_url()
        api.assert_not_called()

    def test_process_data_order_mismatch_fails(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": "OTHER-ORDER", "PayerID": "PAYER123"},
        )
        with pytest.raises(PaymentError):
            self.provider.process_data(self.payment, request)

    def test_process_data_already_confirmed_is_idempotent(self):
        self.payment.status = PaymentStatus.CONFIRMED
        api = self._mock_api(self.provider, [])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert response.url == self.payment.get_success_url()
        api.assert_not_called()

    def test_charge_payment_instrument_charges_vault_token(self):
        self.payment.instrument_token = VAULT_ID
        api = self._mock_api(self.vault_provider, [capture_response()])
        self.vault_provider.charge_payment_instrument(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert "ppcp_capture" in json.loads(self.payment.persisted["extra_data"])
        body = api.call_args_list[0].args[1]
        assert body["payment_source"] == {"paypal": {"vault_id": VAULT_ID}}

    def test_renewal_payment_source_is_an_override_point(self):
        class CardProvider(PaypalPPCPProvider):
            def get_renewal_payment_source(self, payment, token):
                return {"card": {"vault_id": token}}

        provider = CardProvider(client_id="client-id", secret="secret", vault=True)
        self.payment.instrument_token = VAULT_ID
        api = self._mock_api(provider, [capture_response()])

        provider.charge_payment_instrument(self.payment)

        body = api.call_args_list[0].args[1]
        assert body["payment_source"] == {"card": {"vault_id": VAULT_ID}}

    def test_charge_payment_instrument_captures_created_order(self):
        self.payment.instrument_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(self.vault_provider, [created, capture_response()])
        self.vault_provider.charge_payment_instrument(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_charge_refuses_a_payment_that_is_not_waiting(self):
        """The saved status counts, not the caller's copy of the payment."""
        for status in (
            PaymentStatus.CONFIRMED,
            PaymentStatus.REFUNDED,
            PaymentStatus.PREAUTH,
            PaymentStatus.CANCELLED,
            PaymentStatus.REJECTED,
            PaymentStatus.ERROR,
        ):
            with self.subTest(status=status):
                PaymentStub.objects.filter(pk=self.payment.pk).update(status=status)
                self.payment.instrument_token = VAULT_ID
                api = self._mock_api(self.vault_provider, [capture_response()])
                with pytest.raises(ValueError, match="not charged yet"):
                    self._charge()
                api.assert_not_called()
                assert self.payment.persisted["status"] == status

    def test_charge_refuses_a_payment_with_a_pending_capture(self):
        """A held capture can settle later; charging again would pay twice."""
        PaymentStub.objects.filter(pk=self.payment.pk).update(transaction_id=CAPTURE_ID)
        self.payment.instrument_token = VAULT_ID
        api = self._mock_api(self.vault_provider, [capture_response()])

        with pytest.raises(ValueError, match="not charged yet"):
            self._charge()

        api.assert_not_called()

    def test_charge_refuses_an_unsaved_payment(self):
        payment = PaymentStub(
            variant="paypal-ppcp", currency="USD", total=Decimal("14.31")
        )
        payment.instrument_token = VAULT_ID
        api = self._mock_api(self.vault_provider, [capture_response()])
        with pytest.raises(ValueError, match="Only saved payments"):
            self._charge(payment)
        api.assert_not_called()

    def test_charge_without_token_fails(self):
        api = self._mock_api(self.vault_provider, [capture_response()])
        with pytest.raises(MissingPaymentInstrument):
            self._charge()
        api.assert_not_called()

    def test_refund(self):
        self.payment.transaction_id = CAPTURE_ID
        self.payment.captured_amount = self.payment.total
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}])
        refunded = self.provider.refund(self.payment, Decimal("5.00"))
        assert refunded == Decimal("5.00")
        url = api.call_args_list[0].args[0]
        assert CAPTURE_ID in url

    def test_successive_equal_refunds_use_distinct_idempotency_keys(self):
        self.payment.transaction_id = CAPTURE_ID
        self.payment.captured_amount = self.payment.total
        self.payment.status = PaymentStatus.CONFIRMED
        self.payment.save()
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}] * 2)

        with patch("payments.models.provider_factory", return_value=self.provider):
            self.payment.refund(Decimal("5.00"))
            self.payment.refund(Decimal("5.00"))

        keys = [call.kwargs["request_id"] for call in api.call_args_list]
        assert keys[0] != keys[1]

    def test_process_data_without_vaulted_token_stores_nothing(self):
        response = capture_response(vault=VAULT_ID)
        response["payment_source"]["paypal"]["attributes"]["vault"]["status"] = (
            "APPROVED"
        )
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [response])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )

        self.vault_provider.process_data(self.payment, request)

        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.instrument_token_calls == []

    def test_refund_without_capture_fails(self):
        with pytest.raises(PaymentError):
            self.provider.refund(self.payment)

    def test_get_access_token_caches(self):
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = True
            mock_post.return_value.json.return_value = OAUTH_RESPONSE
            token1 = self.provider.get_access_token()
            token2 = self.provider.get_access_token()
        assert token1 == "Bearer A21AAFs"
        assert token1 == token2
        assert mock_post.call_count == 1

    def test_init_rejects_unknown_kwargs(self):
        with pytest.raises(TypeError):
            PaypalPPCPProvider(
                client_id="client-id",
                secret="secret",
                unexpected_option=True,
            )

    def test_init_rejects_preauthorization(self):
        """capture=False (pre-authorization) is not implemented yet.

        The legacy PaypalProvider authorizes in this mode; failing at
        configuration time prevents a migrating integrator from silently
        capturing payments they meant to only authorize.
        """
        with pytest.raises(NotImplementedError):
            PaypalPPCPProvider(
                client_id="client-id",
                secret="secret",
                capture=False,
            )

    def test_api_post_sends_idempotency_header(self):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = True
            mock_post.return_value.json.return_value = {"id": ORDER_ID}
            result = self.provider.api_post(
                self.provider.orders_url, {"intent": "CAPTURE"}, request_id="create-x"
            )
        assert result == {"id": ORDER_ID}
        headers = mock_post.call_args.kwargs["headers"]
        assert headers["PayPal-Request-Id"] == "create-x"
        assert headers["Authorization"] == "Bearer A21AAFs"

    def test_api_post_logs_and_raises_on_error(self):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        with patch("payments.paypal.ppcp.requests.post") as mock_post:
            mock_post.return_value.ok = False
            mock_post.return_value.status_code = 422
            mock_post.return_value.text = '{"name": "UNPROCESSABLE_ENTITY"}'
            mock_post.return_value.raise_for_status.side_effect = requests.HTTPError(
                "422"
            )
            with (
                self.assertLogs("payments.paypal.ppcp", level="WARNING"),
                pytest.raises(requests.HTTPError),
            ):
                self.provider.api_post(self.provider.orders_url)

    def test_get_form_saves_unsaved_payment(self):
        self.payment.id = None
        self._mock_api(self.provider, [CREATE_ORDER_RESPONSE])
        with pytest.raises(RedirectNeeded):
            self.provider.get_form(self.payment)
        assert self.payment.saved

    def test_get_form_without_approval_link_fails(self):
        no_link_order = {"id": ORDER_ID, "status": "CREATED", "links": []}
        self._mock_api(self.provider, [no_link_order])
        with pytest.raises(PaymentError):
            self.provider.get_form(self.payment)

    def test_process_data_capture_without_capture_object_fails(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(
            self.provider,
            [{"id": ORDER_ID, "status": "COMPLETED", "purchase_units": []}],
        )
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        with pytest.raises(PaymentError):
            self.provider.process_data(self.payment, request)

    def test_extract_capture_empty_captures_list_fails(self):
        with pytest.raises(PaymentError):
            PaypalPPCPProvider._extract_capture(
                {"id": ORDER_ID, "purchase_units": [{"payments": {"captures": []}}]}
            )

    def test_process_data_pending_capture_stays_waiting(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [self._pending_capture_response()])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        response = self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message
        assert response.url == self.payment.get_success_url()
        # Nothing settled: no captured amount is booked, but the capture id
        # is persisted so the payment can be reconciled after settlement.
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == Decimal(0)

    def test_process_data_pending_capture_does_not_arm_vault(self):
        response = self._pending_capture_response()
        response["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": VAULT_ID, "status": "VAULTED"}}}
        }
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [response])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.WAITING
        assert self.payment.instrument_token_calls == []

    def test_charge_payment_instrument_pending_capture_stays_waiting(self):
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [self._pending_capture_response()])
        self.vault_provider.charge_payment_instrument(self.payment)
        assert self.payment.status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == Decimal(0)

    def testbook_capture_is_a_subclass_hook(self):
        """Integrations store extra bookkeeping (e.g. the PayPal fee) here."""
        booked = {}

        class FeeBookingProvider(PaypalPPCPProvider):
            def book_capture(self, payment, capture):
                super().book_capture(payment, capture)
                fee = capture["seller_receivable_breakdown"]["paypal_fee"]
                booked["fee"] = fee["value"]

        provider = FeeBookingProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(provider, [capture_response(fee="0.84")])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert booked["fee"] == "0.84"

    def test_process_data_capture_without_fee_breakdown_confirms(self):
        response_without_fee = capture_response()
        del response_without_fee["purchase_units"][0]["payments"]["captures"][0][
            "seller_receivable_breakdown"
        ]
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [response_without_fee])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.provider.process_data(self.payment, request)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_charge_payment_instrument_api_error_sets_error_status(self):
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, requests.HTTPError("boom"))
        self.vault_provider.charge_payment_instrument(self.payment)
        assert self.payment.status == PaymentStatus.ERROR

    def test_charge_payment_instrument_without_fee_breakdown_confirms(self):
        response_without_fee = capture_response()
        del response_without_fee["purchase_units"][0]["payments"]["captures"][0][
            "seller_receivable_breakdown"
        ]
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [response_without_fee])
        self.vault_provider.charge_payment_instrument(self.payment)
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_refund_full_amount_without_argument(self):
        self.payment.transaction_id = CAPTURE_ID
        self.payment.captured_amount = self.payment.total
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}])
        refunded = self.provider.refund(self.payment)
        assert refunded == self.payment.total
        body = api.call_args_list[0].args[1]
        assert body == {}

    def test_refund_failed_status_raises(self):
        self.payment.transaction_id = CAPTURE_ID
        self._mock_api(self.provider, [{"status": "FAILED"}])
        with pytest.raises(PaymentError):
            self.provider.refund(self.payment, Decimal("5.00"))

    def _mock_delete(self, status_code):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        patcher = patch("payments.paypal.ppcp.requests.delete")
        mock_delete = patcher.start()
        self.addCleanup(patcher.stop)
        mock_delete.return_value.status_code = status_code
        mock_delete.return_value.ok = status_code < 400
        if status_code >= 400:
            mock_delete.return_value.raise_for_status.side_effect = requests.HTTPError(
                str(status_code)
            )
        return mock_delete

    def test_revoke_payment_instrument(self):
        mock_delete = self._mock_delete(204)
        self.provider.revoke_payment_instrument(VAULT_ID)
        url = mock_delete.call_args.args[0]
        assert (
            url
            == "https://api-m.sandbox.paypal.com/v3/vault/payment-tokens/" + VAULT_ID
        )

    def test_revoke_payment_instrument_already_gone_is_ok(self):
        self._mock_delete(404)
        self.provider.revoke_payment_instrument(VAULT_ID)

    def test_revoke_payment_instrument_error_raises(self):
        self._mock_delete(500)
        with pytest.raises(requests.HTTPError):
            self.provider.revoke_payment_instrument(VAULT_ID)


def http_error(status_code, details=None):
    """A requests.HTTPError carrying a PayPal-shaped error body."""
    response = Mock()
    response.status_code = status_code
    response.json.return_value = {"details": details or []}
    return requests.HTTPError("boom", response=response)


class RenewalResilienceTests(PPCPTestCase):
    """Merchant-initiated renewals must not explode, retry forever or lie."""

    def test_capture_step_failure_does_not_escape(self):
        """An error escaping here lands in whatever schedules the renewals
        and can abort a whole batch of unrelated accounts."""
        self.payment.instrument_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(self.vault_provider, [created, http_error(500)])

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert "capture failed" in self.payment.message
        # The order response is persisted before the capture is attempted.
        assert "ppcp_order" in json.loads(self.payment.persisted["extra_data"])

    def test_revoked_token_is_invalidated_and_raises(self):
        """A 404 naming the token means it is gone for good."""
        self.payment.instrument_token = VAULT_ID
        self._mock_api(
            self.vault_provider, http_error(404, [{"issue": "INVALID_RESOURCE_ID"}])
        )

        with pytest.raises(PaymentInstrumentRevoked):
            self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert self.payment.instrument_token is None

    def test_404_without_a_token_issue_keeps_the_token(self):
        """A 404 from a misconfigured endpoint says nothing about the token."""
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, http_error(404))

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert self.payment.instrument_token == VAULT_ID

    def test_oauth_404_keeps_the_token(self):
        self.payment.instrument_token = VAULT_ID
        self.vault_provider.get_access_token = MagicMock(
            side_effect=http_error(404, [{"issue": "INVALID_RESOURCE_ID"}])
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert self.payment.instrument_token == VAULT_ID

    def test_renewal_books_under_a_row_lock(self):
        """Claim, booking and status change commit together, so a webhook
        holding the same row lock cannot confirm the capture in between."""
        events = []
        depth = len(connection.savepoint_ids)
        select_for_update = QuerySet.select_for_update

        def lock(queryset, *args, **kwargs):
            events.append("lock")
            return select_for_update(queryset, *args, **kwargs)

        book_capture = self.vault_provider.book_capture

        def book(payment, capture):
            events.append(("book", len(connection.savepoint_ids) > depth))
            book_capture(payment, capture)

        change_status = self.payment.change_status

        def status(status, message=""):
            events.append((status, len(connection.savepoint_ids) > depth))
            change_status(status, message)

        self.vault_provider.book_capture = book
        self.payment.change_status = status
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [capture_response()])
        with patch.object(
            QuerySet, "select_for_update", autospec=True, side_effect=lock
        ):
            self.vault_provider.charge_payment_instrument(self.payment)

        assert events == ["lock", ("book", True), (PaymentStatus.CONFIRMED, True)]
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_transient_failure_keeps_the_token(self):
        """A decline or outage must never drop a paying customer's token."""
        self.payment.instrument_token = VAULT_ID
        self._mock_api(
            self.vault_provider, http_error(500, [{"issue": "INTERNAL_SERVER_ERROR"}])
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.status == PaymentStatus.ERROR
        assert self.payment.instrument_token == VAULT_ID

    def test_renewal_request_id_is_an_override_point(self):
        """Integrations whose retries create a new payment row per attempt
        scope the idempotency key to what is being paid instead."""
        calls = []

        class ScopedProvider(PaypalPPCPProvider):
            @staticmethod
            def renewal_request_id(payment, step):
                calls.append(step)
                return f"renew-{step}-scoped"

        provider = ScopedProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
            vault=True,
        )
        self.payment.instrument_token = VAULT_ID
        api = self._mock_api(provider, [capture_response()])
        provider.charge_payment_instrument(self.payment)

        assert api.call_args_list[0].kwargs["request_id"] == "renew-order-scoped"
        assert calls == ["order"]


class CaptureWebhookTests(PPCPTestCase):
    """apply_capture_webhook / apply_refund_webhook state transitions."""

    def _capture(self, status="COMPLETED", **extra):
        capture = {
            "id": CAPTURE_ID,
            "status": status,
            "amount": {"currency_code": "USD", "value": "14.31"},
        }
        capture.update(extra)
        return capture

    def test_completed_capture_confirms_and_books(self):
        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status == PaymentStatus.CONFIRMED
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID
        assert self.payment.persisted["captured_amount"] == self.payment.total

    def test_completed_capture_is_idempotent(self):
        self.provider.apply_capture_webhook(self.payment, self._capture())

        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_stale_completed_webhook_does_not_confirm_again(self):
        """The webhook loaded the row before the buyer's return confirmed it."""
        stale = PaymentStub.objects.get(pk=self.payment.pk)
        self.provider.apply_capture_webhook(self.payment, self._capture())
        confirmations = []
        stale.change_status = lambda status, message="": confirmations.append(status)

        new_status = self.provider.apply_capture_webhook(stale, self._capture())

        assert new_status is None
        assert confirmations == []

    def test_completed_webhook_never_confirms_a_refunded_payment(self):
        self.provider.apply_capture_webhook(self.payment, self._capture())
        self.payment.change_status(PaymentStatus.REFUNDED)

        new_status = self.provider.apply_capture_webhook(self.payment, self._capture())

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.REFUNDED

    def test_settled_pending_checkout_stores_vault_token(self):
        pending = self._pending_capture_response()
        pending["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": VAULT_ID, "status": "VAULTED"}}}
        }
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.vault_provider, [pending])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        self.vault_provider.process_data(self.payment, request)

        self.vault_provider.apply_capture_webhook(self.payment, self._capture())

        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.instrument_token_calls == [(VAULT_ID, {})]

    def test_return_after_webhook_keeps_the_vault_token(self):
        """The webhook booked the capture before the buyer came back."""
        stale = PaymentStub.objects.get(pk=self.payment.pk)
        stale.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        stale.save(update_fields=["extra_data"])
        self.vault_provider.apply_capture_webhook(self.payment, self._capture())
        self._mock_api(self.vault_provider, [capture_response(vault=VAULT_ID)])
        request = self.factory.get(
            stale.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

        self.vault_provider.process_data(stale, request)

        assert stale.instrument_token_calls == [(VAULT_ID, {})]
        assert "ppcp_capture" in json.loads(stale.persisted["extra_data"])

    def test_return_to_a_payment_the_webhook_confirmed_stores_the_vault_token(self):
        """The return reaches a fresh row the webhook has already confirmed."""
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self.vault_provider.apply_capture_webhook(self.payment, self._capture())
        fresh = PaymentStub.objects.get(pk=self.payment.pk)
        api = self._mock_api(self.vault_provider, [])
        self.vault_provider.api_get = MagicMock(
            return_value=capture_response(vault=VAULT_ID)
        )
        confirmations = []
        fresh.change_status = lambda status, message="": confirmations.append(status)
        request = self.factory.get(
            fresh.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

        response = self.vault_provider.process_data(fresh, request)
        self.vault_provider.process_data(fresh, request)

        assert response.url == fresh.get_success_url()
        assert fresh.instrument_token_calls == [(VAULT_ID, {})]
        self.vault_provider.api_get.assert_called_once_with(
            f"{self.vault_provider.orders_url}/{ORDER_ID}"
        )
        api.assert_not_called()
        assert confirmations == []
        assert fresh.persisted["status"] == PaymentStatus.CONFIRMED

    def test_failed_vault_token_recovery_still_sends_the_buyer_to_success(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self.vault_provider.apply_capture_webhook(self.payment, self._capture())
        fresh = PaymentStub.objects.get(pk=self.payment.pk)
        self._mock_api(self.vault_provider, [])
        self.vault_provider.api_get = MagicMock(side_effect=http_error(500))
        request = self.factory.get(
            fresh.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

        with self.assertLogs("payments.paypal.ppcp", level="WARNING"):
            response = self.vault_provider.process_data(fresh, request)

        assert response.url == fresh.get_success_url()
        assert fresh.instrument_token_calls == []
        assert "ppcp_capture" not in json.loads(fresh.persisted["extra_data"])

    def test_return_to_a_confirmed_payment_of_another_capture_stores_nothing(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self.vault_provider.apply_capture_webhook(
            self.payment, self._capture(id=EARLIER_CAPTURE_ID)
        )
        fresh = PaymentStub.objects.get(pk=self.payment.pk)
        self._mock_api(self.vault_provider, [])
        self.vault_provider.api_get = MagicMock(
            return_value=capture_response(vault=VAULT_ID)
        )
        request = self.factory.get(
            fresh.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

        with self.assertLogs("payments.paypal.ppcp", level="ERROR"):
            self.vault_provider.process_data(fresh, request)

        assert fresh.instrument_token_calls == []

    def test_settled_renewal_does_not_store_a_token(self):
        pending = self._pending_capture_response()
        pending["payment_source"] = {
            "paypal": {"attributes": {"vault": {"id": VAULT_ID, "status": "VAULTED"}}}
        }
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [pending])
        self.vault_provider.charge_payment_instrument(self.payment)

        self.vault_provider.apply_capture_webhook(self.payment, self._capture())

        assert self.payment.status == PaymentStatus.CONFIRMED
        assert self.payment.instrument_token_calls == []

    def test_refund_webhook_for_own_partial_refund_changes_nothing(self):
        self.provider.apply_capture_webhook(self.payment, self._capture())
        self._mock_api(self.provider, [{"id": "REFUND1", "status": "COMPLETED"}])
        with patch("payments.models.provider_factory", return_value=self.provider):
            self.payment.refund(Decimal("10.00"))

        new_status = self.provider.apply_refund_webhook(
            self.payment, {"id": "REFUND1", "amount": {"value": "10.00"}}
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_unknown_capture_status_changes_nothing(self):
        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="SOMETHING_NEW")
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.WAITING

    def test_refund_webhook_after_refund_changes_nothing(self):
        self.payment.change_status(PaymentStatus.REFUNDED)

        new_status = self.provider.apply_refund_webhook(
            self.payment, {"amount": {"value": "14.31"}}
        )

        assert new_status is None

    def test_denied_capture_rejects(self):
        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="DENIED")
        )

        assert new_status == PaymentStatus.REJECTED
        assert self.payment.status == PaymentStatus.REJECTED

    def test_denial_never_demotes_a_confirmed_payment(self):
        """PayPal can deliver events out of order."""
        self.payment.change_status(PaymentStatus.CONFIRMED)

        new_status = self.provider.apply_capture_webhook(
            self.payment, self._capture(status="DENIED")
        )

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED

    def test_pending_capture_stays_waiting(self):
        new_status = self.provider.apply_capture_webhook(
            self.payment,
            self._capture(status="PENDING", status_details={"reason": "ECHECK"}),
        )

        assert new_status == PaymentStatus.WAITING
        assert "ECHECK" in self.payment.message

    def test_full_refund_marks_refunded(self):
        self.payment.captured_amount = self.payment.total
        refund = {
            "id": "REFUND-1",
            "amount": {"currency_code": "USD", "value": str(self.payment.total)},
        }

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status == PaymentStatus.REFUNDED
        assert self.payment.status == PaymentStatus.REFUNDED

    def test_partial_refund_only_records(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED, captured_amount=self.payment.total
        )
        refund = {"id": "REFUND-2", "amount": {"currency_code": "USD", "value": "1.00"}}

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status is None
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert "ppcp_refund_webhook" in json.loads(self.payment.extra_data)


EARLIER_CAPTURE_ID = "1AB23456CD789012E"


class ConcurrentCaptureTests(PPCPTestCase):
    """Two captures racing for one payment row.

    An integration that retries a renewal on the same row under a new
    request id (say, on the next billing day) charges again at PayPal while
    the earlier, timed-out capture's webhook can still book that row. The
    booking that lands second must neither erase nor overwrite the first:
    the payer was charged twice and a human has to see both captures.
    """

    def _book_earlier_capture(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            transaction_id=EARLIER_CAPTURE_ID,
            captured_amount=self.payment.total,
            status=PaymentStatus.CONFIRMED,
        )

    def _renew_while_earlier_capture_is_booked(self, response):
        def api_post(*args, **kwargs):
            self._book_earlier_capture()
            return response

        self.payment.instrument_token = VAULT_ID
        self.vault_provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.vault_provider.api_post = MagicMock(side_effect=api_post)
        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            self.vault_provider.charge_payment_instrument(self.payment)
        return logs

    def _assert_earlier_capture_kept(self, logs):
        persisted = self.payment.persisted
        assert persisted["transaction_id"] == EARLIER_CAPTURE_ID
        assert persisted["status"] == PaymentStatus.CONFIRMED
        assert persisted["captured_amount"] == self.payment.total
        assert EARLIER_CAPTURE_ID in logs.output[-1]
        assert CAPTURE_ID in logs.output[-1]

    def test_renewal_never_erases_a_capture_booked_while_in_flight(self):
        logs = self._renew_while_earlier_capture_is_booked(capture_response())

        self._assert_earlier_capture_kept(logs)

    def test_pending_renewal_never_demotes_a_capture_booked_while_in_flight(self):
        logs = self._renew_while_earlier_capture_is_booked(
            self._pending_capture_response()
        )

        self._assert_earlier_capture_kept(logs)

    def test_late_webhook_never_overwrites_a_capture_booked_meanwhile(self):
        """The webhook loaded the payment before the other capture was booked."""
        self._book_earlier_capture()
        capture = {
            "id": CAPTURE_ID,
            "status": "COMPLETED",
            "amount": {"currency_code": "USD", "value": "14.31"},
        }

        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            self.provider.apply_capture_webhook(self.payment, capture)

        self._assert_earlier_capture_kept(logs)

    def test_capture_already_booked_to_the_payment_books_again(self):
        """A pending capture settling is the same capture, not a second one."""
        PaymentStub.objects.filter(pk=self.payment.pk).update(transaction_id=CAPTURE_ID)
        capture = {
            "id": CAPTURE_ID,
            "status": "COMPLETED",
            "amount": {"currency_code": "USD", "value": "14.31"},
        }

        self.provider.apply_capture_webhook(self.payment, capture)

        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED
        assert self.payment.persisted["captured_amount"] == self.payment.total

    def test_checkout_capture_never_overwrites_a_capture_booked_meanwhile(self):
        self._book_earlier_capture()
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [capture_response()])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )

        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            response = self.provider.process_data(self.payment, request)

        assert response.url == self.payment.get_success_url()
        self._assert_earlier_capture_kept(logs)

    def test_late_pending_webhook_never_demotes_a_capture_booked_meanwhile(self):
        self._book_earlier_capture()
        capture = {"id": CAPTURE_ID, "status": "PENDING"}

        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            new_status = self.provider.apply_capture_webhook(self.payment, capture)

        assert new_status is None
        self._assert_earlier_capture_kept(logs)


def paypal_response(status_code, body):
    """A real requests.Response, so api_post's raise_for_status() runs for real."""
    response = requests.Response()
    response.status_code = status_code
    response._content = json.dumps(body).encode()
    response.url = (
        f"https://api-m.sandbox.paypal.com/v2/checkout/orders/{ORDER_ID}/capture"
    )
    return response


def unprocessable_body(issue, redirect=True):
    """PayPal's 422 capture body."""
    links = [
        {
            "href": "https://developer.paypal.com/api/rest/reference/orders/v2/"
            f"errors/#{issue}",
            "rel": "information_link",
            "method": "GET",
        }
    ]
    if redirect:
        links.append(
            {
                "href": "https://www.paypal.com/checkoutnow?token=" + ORDER_ID,
                "rel": "redirect",
                "method": "GET",
            }
        )
    return {
        "name": "UNPROCESSABLE_ENTITY",
        "details": [
            {
                "issue": issue,
                "description": "The instrument presented  was either declined by "
                "the processor or bank, or it can't be used for this payment.",
            }
        ],
        "message": "The requested action could not be performed, semantically "
        "incorrect, or failed business validation.",
        "debug_id": "e56a1231ae9c1",
        "links": links,
    }


class CaptureDeclineTests(TestCase):
    """The buyer's return must never 500 when PayPal refuses the capture."""

    def setUp(self):
        self.provider = PaypalPPCPProvider(
            client_id="client-id",
            secret="secret",
            endpoint="https://api-m.sandbox.paypal.com",
        )
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.payment = make_payment()
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self.request = RequestFactory().get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )

    def _capture(self, *responses):
        with patch("payments.paypal.ppcp.requests.post", side_effect=responses) as post:
            result = self.provider.process_data(self.payment, self.request)
        return result, post

    def test_instrument_declined_sends_buyer_back_to_paypal(self):
        response, _ = self._capture(
            paypal_response(422, unprocessable_body("INSTRUMENT_DECLINED"))
        )
        assert response.url == "https://www.paypal.com/checkoutnow?token=" + ORDER_ID
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert "INSTRUMENT_DECLINED" in self.payment.persisted["message"]

    def test_instrument_declined_without_redirect_link_uses_approve_link(self):
        response, _ = self._capture(
            paypal_response(
                422, unprocessable_body("INSTRUMENT_DECLINED", redirect=False)
            )
        )
        assert (
            response.url
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )

    def test_unapproved_order_sends_buyer_back_to_approve_it(self):
        """A stale return URL reopened after a decline: PayPal answers
        ORDER_NOT_APPROVED and asks to redirect the payer to the approve link."""
        response, _ = self._capture(
            paypal_response(
                422, unprocessable_body("ORDER_NOT_APPROVED", redirect=False)
            )
        )
        assert (
            response.url
            == "https://www.sandbox.paypal.com/checkoutnow?token=" + ORDER_ID
        )
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert "ORDER_NOT_APPROVED" in self.payment.persisted["message"]

    def test_capture_after_decline_uses_a_fresh_idempotency_key(self):
        """Re-sending the declined attempt's PayPal-Request-Id could replay
        the decline instead of charging the newly chosen funding source."""
        _, first = self._capture(
            paypal_response(422, unprocessable_body("INSTRUMENT_DECLINED"))
        )
        response, second = self._capture(paypal_response(201, capture_response()))

        first_key = first.call_args.kwargs["headers"]["PayPal-Request-Id"]
        second_key = second.call_args.kwargs["headers"]["PayPal-Request-Id"]
        assert first_key == f"capture-{self.payment.token}"
        assert second_key != first_key
        assert self.payment.status == PaymentStatus.CONFIRMED
        assert response.url == self.payment.get_success_url()

    def test_unpayable_order_is_rejected_cleanly(self):
        response, _ = self._capture(
            paypal_response(422, unprocessable_body("PAYER_CANNOT_PAY"))
        )
        assert response.url == self.payment.get_failure_url()
        assert self.payment.persisted["status"] == PaymentStatus.REJECTED
        assert "PAYER_CANNOT_PAY" in self.payment.persisted["message"]

    def test_unknown_422_issue_still_raises(self):
        """An issue we have not classified (ORDER_ALREADY_CAPTURED means the
        money moved) must propagate, not be written off as a decline."""
        with pytest.raises(requests.HTTPError):
            self._capture(
                paypal_response(422, unprocessable_body("ORDER_ALREADY_CAPTURED"))
            )
        assert self.payment.status == PaymentStatus.WAITING

    def test_server_error_still_raises(self):
        with pytest.raises(requests.HTTPError):
            self._capture(paypal_response(500, {"name": "INTERNAL_SERVER_ERROR"}))


def declined_capture_response(status="DECLINED"):
    response = capture_response(vault=VAULT_ID)
    response["purchase_units"][0]["payments"]["captures"][0]["status"] = status
    return response


class CaptureOutcomeTests(PPCPTestCase):
    """What a capture's own status, amount and id mean for the payment."""

    def _return(self, provider, *responses):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self._mock_api(provider, list(responses))
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        return provider.process_data(self.payment, request)

    def test_declined_checkout_capture_rejects(self):
        for status in ("DECLINED", "FAILED"):
            with self.subTest(status=status):
                self.payment = make_payment()
                response = self._return(
                    self.vault_provider, declined_capture_response(status)
                )

                assert response.url == self.payment.get_failure_url()
                assert self.payment.persisted["status"] == PaymentStatus.REJECTED
                assert self.payment.persisted["transaction_id"] == ""
                assert self.payment.instrument_token_calls == []

    def test_declined_renewal_capture_rejects(self):
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [declined_capture_response()])

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.REJECTED
        assert self.payment.persisted["transaction_id"] == ""

    def test_checkout_capture_of_another_amount_is_not_booked(self):
        response = capture_response(vault=VAULT_ID)
        capture = response["purchase_units"][0]["payments"]["captures"][0]
        capture["amount"]["value"] = "0.01"

        self._return(self.vault_provider, response)

        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)
        assert self.payment.instrument_token_calls == []

    def test_webhook_capture_in_another_currency_is_not_booked(self):
        capture = {
            "id": CAPTURE_ID,
            "status": "COMPLETED",
            "amount": {"currency_code": "EUR", "value": "14.31"},
        }

        new_status = self.provider.apply_capture_webhook(self.payment, capture)

        assert new_status == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)
        assert "14.31 EUR" in self.payment.persisted["message"]

    def test_renewal_capture_of_another_amount_is_not_booked(self):
        response = capture_response()
        capture = response["purchase_units"][0]["payments"]["captures"][0]
        capture["amount"]["value"] = "100.00"
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, [response])

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert self.payment.persisted["captured_amount"] == Decimal(0)

    def test_late_denial_never_revives_a_refunded_payment(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.REFUNDED, transaction_id=CAPTURE_ID
        )
        self.payment.refresh_from_db()

        for status in ("DENIED", "FAILED", "DECLINED"):
            with self.subTest(status=status):
                new_status = self.provider.apply_capture_webhook(
                    self.payment, {"id": CAPTURE_ID, "status": status}
                )

                assert new_status is None
                assert self.payment.persisted["status"] == PaymentStatus.REFUNDED

    def test_denial_of_another_capture_keeps_the_payment_waiting(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(transaction_id=CAPTURE_ID)
        self.payment.refresh_from_db()

        new_status = self.provider.apply_capture_webhook(
            self.payment, {"id": EARLIER_CAPTURE_ID, "status": "DENIED"}
        )

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.WAITING

    def test_second_completed_capture_on_a_confirmed_payment_is_logged(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED,
            transaction_id=EARLIER_CAPTURE_ID,
            captured_amount=self.payment.total,
        )
        self.payment.refresh_from_db()

        with self.assertLogs("payments.paypal.ppcp", level="ERROR") as logs:
            new_status = self.provider.apply_capture_webhook(
                self.payment, {"id": CAPTURE_ID, "status": "COMPLETED"}
            )

        assert new_status is None
        assert CAPTURE_ID in logs.output[-1]
        assert EARLIER_CAPTURE_ID in logs.output[-1]

    def test_return_books_in_one_transaction(self):
        """The return's claim, booking and confirmation commit together, so
        the capture webhook cannot claim the same capture in between."""
        depth = len(connection.savepoint_ids)
        events = []
        change_status = self.payment.change_status

        def status(status, message=""):
            events.append((status, len(connection.savepoint_ids) > depth))
            change_status(status, message)

        self.payment.change_status = status
        self._return(self.provider, capture_response())

        assert events == [(PaymentStatus.CONFIRMED, True)]

    def test_webhook_books_in_one_transaction(self):
        depth = len(connection.savepoint_ids)
        events = []
        change_status = self.payment.change_status

        def status(status, message=""):
            events.append((status, len(connection.savepoint_ids) > depth))
            change_status(status, message)

        self.payment.change_status = status
        self.provider.apply_capture_webhook(
            self.payment,
            {
                "id": CAPTURE_ID,
                "status": "COMPLETED",
                "amount": {"currency_code": "USD", "value": "14.31"},
            },
        )

        assert events == [(PaymentStatus.CONFIRMED, True)]


class ReturnFlowTests(PPCPTestCase):
    def _request(self):
        return self.factory.get(
            self.payment.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

    def test_return_to_a_refunded_payment_changes_nothing(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.REFUNDED,
            extra_data=json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE}),
        )
        self.payment.refresh_from_db()
        api = self._mock_api(self.provider, [])
        request = self.factory.get(self.payment.get_process_url(), {"token": ORDER_ID})

        response = self.provider.process_data(self.payment, request)

        assert response.url == self.payment.get_success_url()
        assert self.payment.persisted["status"] == PaymentStatus.REFUNDED
        api.assert_not_called()

    def _confirmed_by_webhook(self):
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED,
            transaction_id=CAPTURE_ID,
            extra_data=json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE}),
        )
        self.payment.refresh_from_db()
        self._mock_api(self.vault_provider, [])

    def test_vault_recovery_timeout_still_sends_the_buyer_to_success(self):
        self._confirmed_by_webhook()
        self.vault_provider.api_get = MagicMock(side_effect=requests.Timeout())

        with self.assertLogs("payments.paypal.ppcp", level="WARNING"):
            response = self.vault_provider.process_data(self.payment, self._request())

        assert response.url == self.payment.get_success_url()

    def test_vault_recovery_without_a_capture_still_sends_the_buyer_to_success(self):
        self._confirmed_by_webhook()
        self.vault_provider.api_get = MagicMock(
            return_value={"id": ORDER_ID, "status": "COMPLETED"}
        )

        response = self.vault_provider.process_data(self.payment, self._request())

        assert response.url == self.payment.get_success_url()
        assert self.payment.instrument_token_calls == []

    def test_payer_action_required_sends_the_buyer_to_authenticate(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        body = unprocessable_body("PAYER_ACTION_REQUIRED", redirect=False)
        body["links"].append(
            {"href": "https://www.paypal.com/3ds", "rel": "payer-action"}
        )

        with patch(
            "payments.paypal.ppcp.requests.post",
            return_value=paypal_response(422, body),
        ):
            response = self.provider.process_data(self.payment, self._request())

        assert response.url == "https://www.paypal.com/3ds"
        assert self.payment.persisted["status"] == PaymentStatus.WAITING


class RequestFormatTests(PPCPTestCase):
    def test_api_post_requests_the_full_representation(self):
        self.provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        with patch(
            "payments.paypal.ppcp.requests.post",
            return_value=paypal_response(201, CREATE_ORDER_RESPONSE),
        ) as post:
            self.provider.api_post(self.provider.orders_url, {})

        assert post.call_args.kwargs["headers"]["Prefer"] == "return=representation"

    def test_purchase_unit_omits_an_empty_description(self):
        self.payment.description = ""

        unit = self.provider.get_purchase_unit(self.payment)

        assert "description" not in unit

    def test_get_form_vaults_when_the_payment_asks_for_it(self):
        self.payment.store_instrument = True
        api = self._mock_api(self.provider, [CREATE_ORDER_RESPONSE])

        with pytest.raises(RedirectNeeded):
            self.provider.get_form(self.payment)

        source = api.call_args_list[0].args[1]["payment_source"]["paypal"]
        assert source["attributes"]["vault"]["store_in_vault"] == "ON_SUCCESS"

    def test_return_stores_the_token_the_payment_asked_for(self):
        self.payment.store_instrument = True
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self._mock_api(self.provider, [capture_response(vault=VAULT_ID)])
        request = self.factory.get(
            self.payment.get_process_url(), {"token": ORDER_ID, "PayerID": "PAYER123"}
        )

        self.provider.process_data(self.payment, request)

        assert self.payment.instrument_token_calls == [(VAULT_ID, {})]


class RenewalFailureTests(PPCPTestCase):
    def test_timeout_records_an_unknown_outcome(self):
        self.payment.instrument_token = VAULT_ID
        self._mock_api(self.vault_provider, requests.Timeout("read timed out"))

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.ERROR
        assert self.payment.instrument_token == VAULT_ID

    def test_failure_never_overwrites_a_confirmation_made_meanwhile(self):
        """The capture's webhook confirmed the row while the call failed."""

        def api_post(*args, **kwargs):
            PaymentStub.objects.filter(pk=self.payment.pk).update(
                status=PaymentStatus.CONFIRMED, transaction_id=CAPTURE_ID
            )
            raise http_error(500)

        self.payment.instrument_token = VAULT_ID
        self.vault_provider.get_access_token = MagicMock(return_value="Bearer A21AAFs")
        self.vault_provider.api_post = MagicMock(side_effect=api_post)

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED


class RefundTests(PPCPTestCase):
    def setUp(self):
        super().setUp()
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED,
            transaction_id=CAPTURE_ID,
            captured_amount=self.payment.total,
        )
        self.payment.refresh_from_db()

    def _refund_link(self, capture_id):
        return [
            {
                "href": "https://api-m.paypal.com/v2/payments/captures/" + capture_id,
                "rel": "up",
                "method": "GET",
            }
        ]

    def test_refund_webhook_of_another_capture_changes_nothing(self):
        refund = {
            "id": "REFUND-3",
            "amount": {"currency_code": "USD", "value": "14.31"},
            "links": self._refund_link(EARLIER_CAPTURE_ID),
        }

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status is None
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_full_refund_webhook_clears_the_captured_amount(self):
        refund = {
            "id": "REFUND-4",
            "amount": {"currency_code": "USD", "value": "14.31"},
            "links": self._refund_link(CAPTURE_ID),
        }

        new_status = self.provider.apply_refund_webhook(self.payment, refund)

        assert new_status == PaymentStatus.REFUNDED
        assert self.payment.persisted["captured_amount"] == Decimal(0)

    def test_pending_refund_is_booked_by_its_webhook(self):
        self._mock_api(self.provider, [{"id": "REFUND-5", "status": "PENDING"}])

        refunded = self.provider.refund(self.payment)

        assert refunded == Decimal(0)
        extra = json.loads(self.payment.persisted["extra_data"])
        assert "REFUND-5" not in extra.get("ppcp_refund_ids", [])

    def test_refund_key_ignores_how_the_amount_is_written(self):
        api = self._mock_api(self.provider, [{"status": "COMPLETED"}] * 2)

        self.provider.refund(self.payment, Decimal(5))
        self.provider.refund(self.payment, Decimal("5.00"))

        keys = [call.kwargs["request_id"] for call in api.call_args_list]
        assert keys[0] == keys[1]


class ResumedRenewalTests(PPCPTestCase):
    """A renewal interrupted after PayPal created its order (worker killed,
    deploy) is retried on the same row and must not charge again."""

    def setUp(self):
        super().setUp()
        self.payment.instrument_token = VAULT_ID
        self.vault_provider.api_get = MagicMock()

    def _interrupted(self, order):
        self.payment.extra_data = json.dumps(
            {"ppcp_order": order, "ppcp_capture": order}
        )
        self.payment.save(update_fields=["extra_data"])

    def test_books_the_capture_of_the_saved_order(self):
        self._interrupted(capture_response())
        self.vault_provider.api_get.return_value = capture_response()
        api = self._mock_api(self.vault_provider, [])

        self._charge()

        api.assert_not_called()
        self.vault_provider.api_get.assert_called_once_with(
            f"{self.vault_provider.orders_url}/{ORDER_ID}"
        )
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID

    def test_captures_a_saved_order_that_was_not_captured(self):
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._interrupted(created)
        self.vault_provider.api_get.return_value = created
        api = self._mock_api(self.vault_provider, [capture_response()])

        self._charge()

        assert api.call_args.args[0].endswith(f"/{ORDER_ID}/capture")
        assert (
            api.call_args.kwargs["request_id"] == f"renew-capture-{self.payment.token}"
        )
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_unreadable_saved_order_is_an_unknown_outcome(self):
        self._interrupted(capture_response())
        self.vault_provider.api_get.side_effect = requests.Timeout("read timed out")
        api = self._mock_api(self.vault_provider, [])

        self._charge()

        api.assert_not_called()
        assert self.payment.persisted["status"] == PaymentStatus.ERROR


class AsyncCaptureTests(PPCPTestCase):
    """PayPal answers a capture with 202 while it is still processing."""

    def _return(self, *responses, provider=None):
        provider = provider or self.provider
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        self._mock_api(provider, list(responses))
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )
        return provider.process_data(self.payment, request)

    def test_checkout_capture_in_progress_stays_waiting(self):
        response = self._return({"id": ORDER_ID, "status": "APPROVED"})

        assert response.url == self.payment.get_success_url()
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert "ppcp_capture" in json.loads(self.payment.persisted["extra_data"])

    def test_pending_capture_of_an_unfinished_order_stays_waiting(self):
        response = self._return(
            dict(self._pending_capture_response(), status="APPROVED")
        )

        assert response.url == self.payment.get_success_url()
        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert self.payment.persisted["transaction_id"] == CAPTURE_ID

    def test_vault_token_of_a_checkout_in_progress_is_stored_once_it_settles(self):
        self._return(
            {
                "id": ORDER_ID,
                "status": "APPROVED",
                "payment_source": {
                    "paypal": {
                        "attributes": {"vault": {"id": VAULT_ID, "status": "VAULTED"}}
                    }
                },
            },
            provider=self.vault_provider,
        )

        self.vault_provider.apply_capture_webhook(
            self.payment,
            {
                "id": CAPTURE_ID,
                "status": "COMPLETED",
                "amount": {"currency_code": "USD", "value": "14.31"},
            },
        )

        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED
        assert self.payment.instrument_token_calls == [(VAULT_ID, {})]

    def test_voided_checkout_order_rejects(self):
        response = self._return({"id": ORDER_ID, "status": "VOIDED"})

        assert response.url == self.payment.get_failure_url()
        assert self.payment.persisted["status"] == PaymentStatus.REJECTED

    def test_renewal_capture_in_progress_stays_waiting(self):
        self.payment.instrument_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(
            self.vault_provider, [created, {"id": ORDER_ID, "status": "APPROVED"}]
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.WAITING
        assert self.payment.persisted["transaction_id"] == ""

    def test_voided_renewal_order_rejects(self):
        self.payment.instrument_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(
            self.vault_provider, [created, {"id": ORDER_ID, "status": "VOIDED"}]
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.REJECTED

    def test_renewal_needing_the_payers_action_rejects(self):
        self.payment.instrument_token = VAULT_ID
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(
            self.vault_provider,
            [created, {"id": ORDER_ID, "status": "PAYER_ACTION_REQUIRED"}],
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.REJECTED
        assert "PAYER_ACTION_REQUIRED" in self.payment.persisted["message"]


class RenewalDeclineTests(PPCPTestCase):
    def setUp(self):
        super().setUp()
        self.payment.instrument_token = VAULT_ID

    def test_declined_order_rejects(self):
        for issue in ("PAYER_CANNOT_PAY", "INSTRUMENT_DECLINED"):
            with self.subTest(issue=issue):
                self.payment = make_payment()
                self.payment.instrument_token = VAULT_ID
                self._mock_api(self.vault_provider, http_error(422, [{"issue": issue}]))

                self.vault_provider.charge_payment_instrument(self.payment)

                assert self.payment.persisted["status"] == PaymentStatus.REJECTED
                assert self.payment.instrument_token == VAULT_ID

    def test_declined_capture_step_rejects(self):
        created = {"id": ORDER_ID, "status": "CREATED"}
        self._mock_api(
            self.vault_provider,
            [created, http_error(422, [{"issue": "TRANSACTION_REFUSED"}])],
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.REJECTED

    def test_422_without_a_json_body_stays_an_error(self):
        error = http_error(422)
        error.response.json.side_effect = ValueError("not JSON")
        self._mock_api(self.vault_provider, error)

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.ERROR

    def test_unclassified_422_stays_an_error(self):
        self._mock_api(
            self.vault_provider, http_error(422, [{"issue": "DUPLICATE_INVOICE_ID"}])
        )

        self.vault_provider.charge_payment_instrument(self.payment)

        assert self.payment.persisted["status"] == PaymentStatus.ERROR


class PendingRefundTests(PPCPTestCase):
    def setUp(self):
        super().setUp()
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED,
            transaction_id=CAPTURE_ID,
            captured_amount=self.payment.total,
        )
        self.payment.refresh_from_db()

    def _refund_pending(self, amount):
        self._mock_api(self.provider, [{"id": "REFUND-6", "status": "PENDING"}])
        with patch("payments.models.provider_factory", return_value=self.provider):
            self.payment.refund(amount)

    def _webhook(self, value):
        refund = {
            "id": "REFUND-6",
            "status": "COMPLETED",
            "amount": {"currency_code": "USD", "value": value},
        }
        return self.provider.apply_refund_webhook(self.payment, refund)

    def test_partial_refund_is_deducted_by_its_webhook(self):
        self._refund_pending(Decimal("5.00"))

        assert self._webhook("5.00") is None
        assert self._webhook("5.00") is None

        assert self.payment.persisted["captured_amount"] == Decimal("9.31")
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED

    def test_redelivered_webhook_on_a_stale_instance_deducts_once(self):
        self._refund_pending(Decimal("5.00"))
        stale = PaymentStub.objects.get(pk=self.payment.pk)

        self._webhook("5.00")
        refund = {"id": "REFUND-6", "amount": {"currency_code": "USD", "value": "5.00"}}
        assert self.provider.apply_refund_webhook(stale, refund) is None

        assert self.payment.persisted["captured_amount"] == Decimal("9.31")

    def test_full_refund_is_booked_by_its_webhook(self):
        self._refund_pending(None)

        assert self._webhook("14.31") == PaymentStatus.REFUNDED
        assert self.payment.persisted["captured_amount"] == Decimal(0)


class VaultStatusTests(PPCPTestCase):
    def test_vault_token_not_created_yet_is_logged(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        response = capture_response(vault=VAULT_ID)
        response["payment_source"]["paypal"]["attributes"]["vault"]["status"] = (
            "APPROVED"
        )
        self._mock_api(self.vault_provider, [response])
        request = self.factory.get(
            self.payment.get_process_url(),
            {"token": ORDER_ID, "PayerID": "PAYER123"},
        )

        with self.assertLogs("payments.paypal.ppcp", "WARNING") as logs:
            self.vault_provider.process_data(self.payment, request)

        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED
        assert self.payment.instrument_token_calls == []
        assert any("APPROVED" in line for line in logs.output)


class ConcurrentCheckoutTests(PPCPTestCase):
    def test_get_form_never_demotes_a_payment_settled_meanwhile(self):
        self.payment.extra_data = json.dumps({"ppcp_order": CREATE_ORDER_RESPONSE})
        self.payment.save(update_fields=["extra_data"])
        PaymentStub.objects.filter(pk=self.payment.pk).update(
            status=PaymentStatus.CONFIRMED, transaction_id=CAPTURE_ID
        )
        self._mock_api(self.provider, [])

        with pytest.raises(RedirectNeeded) as cm:
            self.provider.get_form(self.payment)

        assert str(cm.value) == self.payment.get_success_url()
        assert self.payment.persisted["status"] == PaymentStatus.CONFIRMED
