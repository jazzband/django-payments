from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock

import pytest
from django.forms import ValidationError
from django.template.loader import render_to_string
from django.utils.timezone import localdate
from requests.exceptions import HTTPError

from payments.dummy.forms import DummyForm
from payments.fields import CreditCardExpiryField
from payments.forms import PaymentForm
from payments.paypal.forms import PaymentForm as PaypalPaymentForm


@pytest.fixture
def marked_translations(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wrap every translated message in brackets.

    This tells translatable strings apart from hard-coded ones without
    depending on the contents of the compiled catalogs.
    """
    monkeypatch.setattr(
        "django.utils.translation._trans.gettext", lambda message: f"[{message}]"
    )


@pytest.mark.usefixtures("marked_translations")
def test_expiry_field_translates_date_in_the_past(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    year = localdate().year
    monkeypatch.setattr("payments.fields.localdate", lambda: date(year, 12, 31))
    field = CreditCardExpiryField()
    with pytest.raises(ValidationError) as exc:
        field.clean(["1", str(year)])
    assert exc.value.messages == ["[The expiration date you entered is in the past.]"]


@pytest.mark.usefixtures("marked_translations")
@pytest.mark.parametrize(
    ("data_list", "message"),
    [
        (["", "2030"], "[Enter a valid month.]"),
        (["5", ""], "[Enter a valid year.]"),
    ],
)
def test_expiry_field_translates_invalid_month_and_year(
    data_list: list[str], message: str
) -> None:
    field = CreditCardExpiryField()
    with pytest.raises(ValidationError) as exc:
        field.compress(data_list)
    assert exc.value.messages == [message]


@pytest.mark.usefixtures("marked_translations")
def test_dummy_form_translates_gateway_responses() -> None:
    labels = [str(label) for _value, label in DummyForm.RESPONSE_CHOICES]
    assert labels == [
        "[3DS disabled]",
        "[3DS redirect]",
        "[Gateway connection error]",
        "[Gateway returned unsupported response]",
    ]


@pytest.mark.usefixtures("marked_translations")
def test_dummy_form_translates_missing_verification_result() -> None:
    data = {
        "status": "waiting",
        "fraud_status": "unknown",
        "gateway_response": "3ds-redirect",
    }
    form = DummyForm(data=data, hidden_inputs=False)
    assert form.non_field_errors() == [
        "[When 3DS is enabled you must set post validation status]"
    ]


@pytest.mark.usefixtures("marked_translations")
def test_paypal_form_translates_internal_error() -> None:
    provider = MagicMock()
    provider.create_payment.side_effect = HTTPError(response=MagicMock(status_code=500))
    data = {
        "name": "John Doe",
        "number": "4716124728800975",
        "expiration_0": "5",
        "expiration_1": localdate().year + 1,
        "cvv2": "123",
    }
    payment = MagicMock(transaction_id=None)
    form = PaypalPaymentForm(data=data, provider=provider, payment=payment)
    assert form.non_field_errors() == ["[Internal PayPal error]"]


@pytest.mark.usefixtures("marked_translations")
def test_payment_form_template_translates_submit_button() -> None:
    html = render_to_string("payments/payment_form.html", {"form": PaymentForm()})
    assert 'value="[Proceed with Payment]"' in html
