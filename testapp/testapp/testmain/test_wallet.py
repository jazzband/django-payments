"""Wallet flow against the testmain models and DummyProvider."""

from __future__ import annotations

from decimal import Decimal

import pytest
from django.test import TestCase
from testmain.models import Payment
from testmain.models import Wallet

from payments import MissingPaymentInstrument
from payments import PaymentStatus
from payments import WalletStatus


class WalletTests(TestCase):
    def _payment(self, **wallet_fields):
        wallet = Wallet.objects.create(payment_provider="default", **wallet_fields)
        return Payment.objects.create(
            variant="default",
            status=PaymentStatus.WAITING,
            total=Decimal("20.00"),
            currency="USD",
            wallet=wallet,
        )

    def test_activate_and_erase(self):
        wallet = Wallet.objects.create(payment_provider="default", token="pm_1")
        assert wallet.status == WalletStatus.PENDING

        wallet.activate()
        wallet.refresh_from_db()
        assert wallet.status == WalletStatus.ACTIVE

        wallet.erase()
        wallet.refresh_from_db()
        assert wallet.status == WalletStatus.ERASED
        assert wallet.token == "pm_1"

    def test_set_renew_token_activates_wallet(self):
        payment = Payment.objects.create(
            variant="default", total=Decimal("29.99"), currency="USD"
        )

        payment.set_renew_token("pm_token", card_masked_number="4242")

        payment.wallet.refresh_from_db()
        assert payment.wallet.status == WalletStatus.ACTIVE
        assert payment.wallet.extra_data == {"card_masked_number": "4242"}
        assert payment.get_renew_token() == "pm_token"

    def test_autocomplete_with_wallet_charges_the_total(self):
        payment = self._payment(token="pm_token", status=WalletStatus.ACTIVE)

        payment.autocomplete_with_wallet()

        payment.refresh_from_db()
        assert payment.status == PaymentStatus.CONFIRMED
        assert payment.captured_amount == Decimal("20.00")
        assert payment.transaction_id.startswith("dummy-wallet-charge-")

    def test_autocomplete_with_wallet_without_token(self):
        payment = self._payment(token="", status=WalletStatus.ACTIVE)

        with pytest.raises(MissingPaymentInstrument):
            payment.autocomplete_with_wallet()

    def test_pending_wallet_is_not_charged(self):
        payment = self._payment(token="pm_token", status=WalletStatus.PENDING)

        with pytest.raises(MissingPaymentInstrument):
            payment.autocomplete_with_wallet()

    def test_invalidate_renew_token_erases_wallet(self):
        payment = self._payment(token="pm_token", status=WalletStatus.ACTIVE)

        payment.invalidate_renew_token()

        assert payment.get_renew_token() is None
