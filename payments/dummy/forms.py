from __future__ import annotations

from django import forms
from django.utils.translation import gettext_lazy as _

from payments import FraudStatus
from payments import PaymentStatus
from payments.forms import PaymentForm


class DummyForm(PaymentForm):
    RESPONSE_CHOICES = (
        ("3ds-disabled", _("3DS disabled")),
        ("3ds-redirect", _("3DS redirect")),
        ("failure", _("Gateway connection error")),
        ("payment-error", _("Gateway returned unsupported response")),
    )
    status = forms.ChoiceField(choices=PaymentStatus.CHOICES)
    fraud_status = forms.ChoiceField(choices=FraudStatus.CHOICES)
    gateway_response = forms.ChoiceField(choices=RESPONSE_CHOICES)
    verification_result = forms.ChoiceField(
        choices=PaymentStatus.CHOICES, required=False
    )

    def clean(self):
        cleaned_data = super().clean()
        gateway_response = cleaned_data.get("gateway_response")
        verification_result = cleaned_data.get("verification_result")
        if gateway_response == "3ds-redirect" and not verification_result:
            raise forms.ValidationError(
                _("When 3DS is enabled you must set post validation status")
            )
        return cleaned_data
