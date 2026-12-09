"""Defaults of the wallet interface; the flow is tested in testmain."""

from __future__ import annotations

from payments import WalletStatus
from payments.core import provider_factory
from payments.models import BasePayment
from payments.models import BaseWallet


class Wallet(BaseWallet):
    class Meta:
        app_label = "test_wallet"


class Payment(BasePayment):
    class Meta:
        app_label = "test_wallet"


def test_new_wallet_is_pending():
    assert Wallet().status == WalletStatus.PENDING


def test_get_renew_token_default_is_none():
    assert Payment().get_renew_token() is None


def test_set_renew_token_default_is_noop():
    Payment().set_renew_token("token", card_masked_number="4242")


def test_invalidate_renew_token_default_is_noop():
    Payment().invalidate_renew_token()


def test_erase_wallet_default_is_noop():
    provider_factory("default").erase_wallet("token")
