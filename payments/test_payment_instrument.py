from __future__ import annotations

from decimal import Decimal
from unittest.mock import patch

import pytest
from django.db import connection
from django.db import models
from django.template import Context
from django.template import Template
from django.test import override_settings

from payments import MissingPaymentInstrument
from payments import PaymentInstrumentRevoked
from payments import PaymentStatus
from payments.core import BasicProvider
from payments.core import provider_factory
from payments.models import BasePayment

NOT_CHARGEABLE = "Only waiting payments that were not charged yet can be charged"


class Payment(BasePayment):
    class Meta:
        app_label = "test_payment_instrument"


class PaymentWithInstrument(BasePayment):
    class Meta:
        app_label = "test_payment_instrument"

    def get_payment_instrument_token(self) -> str | None:
        return "stored-token"


class PaymentWithReverseInstrument(BasePayment):
    instrument: ReverseInstrument

    class Meta:
        app_label = "payments"

    def get_payment_instrument_token(self) -> str | None:
        return self.instrument.token or None


class ReverseInstrument(models.Model):
    payment = models.OneToOneField(
        PaymentWithReverseInstrument,
        on_delete=models.CASCADE,
        related_name="instrument",
    )
    token = models.CharField(max_length=50)

    class Meta:
        app_label = "payments"

    def __str__(self) -> str:
        return self.token


class PaymentWithHookOverrides(BasePayment):
    calls: list[str]

    class Meta:
        app_label = "test_payment_instrument"

    def set_payment_instrument_token(self, token: str, **kwargs) -> None:
        self.calls.append("set")

    def invalidate_payment_instrument_token(self) -> None:
        self.calls.append("invalidate")


@pytest.fixture
def payment_table(django_db_setup, django_db_blocker):
    with django_db_blocker.unblock(), connection.schema_editor() as editor:
        editor.create_model(Payment)
        editor.create_model(PaymentWithInstrument)
    yield
    with django_db_blocker.unblock(), connection.schema_editor() as editor:
        editor.delete_model(Payment)
        editor.delete_model(PaymentWithInstrument)


@pytest.fixture
def payment(payment_table, transactional_db) -> PaymentWithInstrument:
    return PaymentWithInstrument.objects.create(
        variant="default", total=Decimal("20.00"), currency="USD"
    )


def test_payment_hook_defaults() -> None:
    payment = Payment()
    assert payment.get_payment_instrument_token() is None
    assert payment.should_store_payment_instrument() is False
    payment.set_payment_instrument_token("token", card_masked_number="4242")
    payment.invalidate_payment_instrument_token()


def test_revoke_payment_instrument_default_is_noop() -> None:
    provider_factory("default").revoke_payment_instrument("token")


def test_provider_without_support_raises() -> None:
    with pytest.raises(NotImplementedError):
        BasicProvider().charge_payment_instrument(Payment())


def test_charge_confirms_the_total(payment: PaymentWithInstrument) -> None:
    payment.charge_payment_instrument()

    payment.refresh_from_db()
    assert payment.status == PaymentStatus.CONFIRMED
    assert payment.captured_amount == Decimal("20.00")


def test_charge_without_stored_instrument(payment_table, transactional_db) -> None:
    payment = Payment.objects.create(variant="default")
    with pytest.raises(MissingPaymentInstrument):
        payment.charge_payment_instrument()


def test_charge_refuses_a_payment_without_instrument_before_the_provider(
    payment_table, transactional_db
) -> None:
    payment = Payment.objects.create(variant="default")
    with (
        patch("payments.models.provider_factory") as factory,
        pytest.raises(MissingPaymentInstrument),
    ):
        payment.charge_payment_instrument()

    factory.assert_not_called()


def test_charge_refuses_a_payment_without_token(
    payment_table, transactional_db
) -> None:
    PaymentWithInstrument.objects.bulk_create(
        [PaymentWithInstrument(variant="default", total=Decimal("20.00"))]
    )
    payment = PaymentWithInstrument.objects.get()
    assert payment.token == ""

    with (
        patch("payments.models.provider_factory") as factory,
        pytest.raises(ValueError, match=NOT_CHARGEABLE),
    ):
        payment.charge_payment_instrument()

    factory.assert_not_called()


class ReadReplicaRouter:
    def db_for_read(self, model, **hints):
        return "replica"

    def db_for_write(self, model, **hints):
        return "default"


def test_charge_reloads_the_payment_from_the_write_database(
    payment: PaymentWithInstrument,
) -> None:
    with override_settings(DATABASE_ROUTERS=[ReadReplicaRouter()]):
        payment.charge_payment_instrument()

    payment.refresh_from_db()
    assert payment.status == PaymentStatus.CONFIRMED


def test_charge_reloads_deferred_fields_from_the_write_database(
    payment: PaymentWithInstrument,
) -> None:
    deferred = PaymentWithInstrument.objects.using("default").only("pk").get()

    with override_settings(DATABASE_ROUTERS=[ReadReplicaRouter()]):
        deferred.charge_payment_instrument()

    payment.refresh_from_db()
    assert payment.status == PaymentStatus.CONFIRMED


def test_charge_reloads_a_cached_reverse_instrument(
    payment_table, transactional_db
) -> None:
    created = PaymentWithReverseInstrument.objects.create(
        variant="default", total=Decimal("20.00")
    )
    ReverseInstrument.objects.create(payment=created, token="stored-token")
    payment = PaymentWithReverseInstrument.objects.select_related("instrument").get()
    ReverseInstrument.objects.update(token="")

    with pytest.raises(MissingPaymentInstrument):
        payment.charge_payment_instrument()

    created.refresh_from_db()
    assert created.status == PaymentStatus.WAITING


def test_charge_refuses_an_unsaved_payment(payment_table, transactional_db) -> None:
    payment = PaymentWithInstrument(variant="default", total=Decimal("20.00"))

    with (
        patch("payments.models.provider_factory") as factory,
        pytest.raises(ValueError, match="Only saved payments can be charged"),
    ):
        payment.charge_payment_instrument()

    factory.assert_not_called()


def test_charge_passes_the_payment_to_the_provider_factory(
    payment: PaymentWithInstrument,
) -> None:
    with patch("payments.models.provider_factory") as factory:
        payment.charge_payment_instrument()

    factory.assert_called_once_with("default", payment)


@pytest.mark.parametrize(
    "status",
    [s for s, _ in PaymentStatus.CHOICES if s != PaymentStatus.WAITING],
)
def test_charge_refuses_payments_that_are_not_waiting(
    payment: PaymentWithInstrument, status: str
) -> None:
    PaymentWithInstrument.objects.filter(pk=payment.pk).update(status=status)

    with (
        patch("payments.models.provider_factory") as factory,
        pytest.raises(ValueError, match=NOT_CHARGEABLE),
    ):
        payment.charge_payment_instrument()

    factory.assert_not_called()


def test_charge_refuses_a_payment_charged_by_another_instance(
    payment: PaymentWithInstrument,
) -> None:
    stale = PaymentWithInstrument.objects.get(pk=payment.pk)
    payment.charge_payment_instrument()

    with (
        patch("payments.dummy.DummyProvider.charge_payment_instrument") as charge,
        pytest.raises(ValueError, match=NOT_CHARGEABLE),
    ):
        stale.charge_payment_instrument()

    charge.assert_not_called()


def test_charge_refuses_a_charge_that_settles_later(
    payment: PaymentWithInstrument,
) -> None:
    def accept_without_settling(provider, payment) -> None:
        payment.transaction_id = "pending-capture"
        payment.save(update_fields=["transaction_id"])

    with patch(
        "payments.dummy.DummyProvider.charge_payment_instrument",
        autospec=True,
        side_effect=accept_without_settling,
    ) as charge:
        payment.charge_payment_instrument()
        with pytest.raises(ValueError, match=NOT_CHARGEABLE):
            payment.charge_payment_instrument()

    assert charge.call_count == 1
    payment.refresh_from_db()
    assert payment.status == PaymentStatus.WAITING


def test_charge_uses_the_saved_payment(payment: PaymentWithInstrument) -> None:
    stale = PaymentWithInstrument.objects.get(pk=payment.pk)
    PaymentWithInstrument.objects.filter(pk=payment.pk).update(total=Decimal("10.00"))

    stale.charge_payment_instrument()

    payment.refresh_from_db()
    assert payment.captured_amount == Decimal("10.00")


def test_charge_keeps_what_the_provider_saved_before_raising(
    payment: PaymentWithInstrument,
) -> None:
    def revoke(provider, payment) -> None:
        payment.change_status(PaymentStatus.REJECTED)
        raise PaymentInstrumentRevoked("Token deleted at the provider")

    with (
        patch(
            "payments.dummy.DummyProvider.charge_payment_instrument",
            autospec=True,
            side_effect=revoke,
        ),
        pytest.raises(PaymentInstrumentRevoked),
    ):
        payment.charge_payment_instrument()

    payment.refresh_from_db()
    assert payment.status == PaymentStatus.REJECTED


def test_templates_cannot_charge(payment: PaymentWithInstrument) -> None:
    Template("{{ payment.charge_payment_instrument }}").render(
        Context({"payment": payment})
    )

    payment.refresh_from_db()
    assert payment.status == PaymentStatus.WAITING


@pytest.mark.parametrize(
    "hook", ["set_payment_instrument_token", "invalidate_payment_instrument_token"]
)
def test_overridden_token_hooks_alter_data(hook: str) -> None:
    assert getattr(PaymentWithHookOverrides, hook).alters_data is True


def test_templates_cannot_invalidate_through_an_override() -> None:
    payment = PaymentWithHookOverrides()
    payment.calls = []

    Template("{{ payment.invalidate_payment_instrument_token }}").render(
        Context({"payment": payment})
    )

    assert payment.calls == []
