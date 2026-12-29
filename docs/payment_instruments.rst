Recurring payments with stored payment instruments
==================================================

A *stored payment instrument* is a token for a payment method the user
allowed you to charge again. During one checkout the user agrees to future
charges and the provider returns a token (a card token at PayU, a vault
token at PayPal, a PaymentMethod id at Stripe). Your server can later
charge that token for any amount, without the user. This is what the
payments industry calls merchant-initiated transactions, or "card on file".

This is not the provider-managed subscription model, where the provider
charges a fixed amount on its own schedule.

The interface
-------------

Providers implement two methods on :class:`~payments.core.BasicProvider`:

``charge_payment_instrument(payment)``
    Charge the token from ``payment.get_payment_instrument_token()`` for
    ``payment.total`` and set the payment status (see `Outcomes of a
    charge`_). The default raises ``NotImplementedError``, like
    ``capture()``.

``revoke_payment_instrument(token)``
    Revoke the token at the provider. The default does nothing.

Your payment model implements these hooks on
:class:`~payments.models.BasePayment`:

``should_store_payment_instrument()``
    Return ``True`` when this checkout should also store the instrument for
    later charges. Providers ask for the user's consent to that before the
    payment. The default is ``False``; a provider may also have a variant
    setting that stores it for every payment.

``set_payment_instrument_token(token, **kwargs)``
    Called by the provider after such a checkout. Save the token wherever
    your application keeps it. The keyword arguments (e.g. masked card
    number) are provider-specific.

``get_payment_instrument_token()``
    Return a token that may be charged, or ``None``.

``invalidate_payment_instrument_token()``
    Called by the provider when it reports the token gone. Stop using it.

``charge_payment_instrument()`` on the payment reloads it from the write
database and dispatches to its provider. It refuses a payment that is not
``WAITING``, has no ``token`` or already has a ``transaction_id``, so a
payment that was charged is not charged again. It raises
``MissingPaymentInstrument`` before calling the provider when
``get_payment_instrument_token()`` returns nothing. Two concurrent calls can still both reach the provider, so
providers send an idempotency key derived from the payment (e.g.
``payment.token``) and set ``payment.transaction_id`` once the charge is
placed. Create a new payment for every new charge, e.g. each renewal.

It does no authorization checks: your code decides who is charged and how
much. The hooks default to ``None``, ``False`` or doing nothing, so existing
payment models keep working unchanged.

Storing the token
-----------------

The token belongs to the customer, not to one payment: every renewal is a
new payment row. Keep it in your own model, for example:

.. code-block:: python

    class PaymentInstrument(models.Model):
        user = models.ForeignKey(User, on_delete=models.CASCADE)
        variant = models.CharField(max_length=255)
        token = models.CharField(max_length=255)
        revoked = models.BooleanField(default=False)
        extra_data = models.JSONField(default=dict, blank=True)

        class Meta:
            constraints = [
                models.UniqueConstraint(
                    fields=["user", "variant", "token"], name="unique_instrument"
                )
            ]

    class Payment(BasePayment):
        user = models.ForeignKey(User, on_delete=models.CASCADE)
        instrument = models.ForeignKey(
            PaymentInstrument, null=True, blank=True, on_delete=models.SET_NULL
        )

        def should_store_payment_instrument(self):
            return self.instrument is None and self.user.wants_auto_renewal

        def set_payment_instrument_token(self, token, **kwargs):
            # get_or_create: a redelivered notification must not revive a
            # revoked instrument.
            instrument, _ = PaymentInstrument.objects.get_or_create(
                user=self.user,
                variant=self.variant,
                token=token,
                defaults={"extra_data": kwargs},
            )
            self.instrument = instrument
            self.save(update_fields=["instrument"])

        def get_payment_instrument_token(self):
            if self.instrument and not self.instrument.revoked:
                return self.instrument.token
            return None

        def invalidate_payment_instrument_token(self):
            self.instrument.revoked = True
            self.instrument.save(update_fields=["revoked"])

``BasePayment`` marks ``set_payment_instrument_token()`` and
``invalidate_payment_instrument_token()`` with ``alters_data``, and Django
passes the flag on to overrides, so templates cannot call them.

``self.instrument`` is read through your database router's read database. If
that can be a lagging replica, read the instrument from the write database in
``get_payment_instrument_token()``, or a revoked instrument may still be
charged.

Outcomes of a charge
--------------------

``charge_payment_instrument()`` either sets the payment status or raises:

* ``CONFIRMED``: the money is captured.
* ``WAITING``: the provider accepted the charge but settles it later (e.g. an
  eCheck); the provider's webhook confirms or rejects it.
* ``REJECTED``: the provider declined the charge; a new payment may try the
  token again later.
* ``ERROR``: the outcome is unknown (e.g. a communication error). Check the
  charge at the provider before creating another payment, or the customer
  may be charged twice.
* :class:`~payments.MissingPaymentInstrument`:
  ``get_payment_instrument_token()`` returned nothing.
* :class:`~payments.PaymentInstrumentRevoked`: the provider says the token is
  gone (deleted, expired card) and has called
  ``invalidate_payment_instrument_token()``. Ask the user to pay again.
* :class:`~payments.RedirectNeeded`: the user has to act after all (3-D Secure,
  CVV). Send them to the URL.
* ``ValueError`` raised before the provider is called: the payment is not
  saved, not ``WAITING``, has no ``token`` (e.g. created by ``bulk_create()``)
  or was already charged; nothing was charged. A ``ValueError`` from a
  ``status_changed`` receiver can come after the charge, so check the payment
  status rather than infer the outcome from the exception.

Listen to the ``payments.signals.status_changed`` signal to react to the result.
It can fire twice for one charge when two calls race, so make receivers
idempotent.

Charging and revoking
---------------------

.. code-block:: python

    instrument = previous_payment.instrument  # e.g. the one the plan renews with
    payment = Payment.objects.create(
        variant=instrument.variant,
        user=user,
        instrument=instrument,
        total=Decimal("14.99"),
        currency="USD",
    )
    try:
        payment.charge_payment_instrument()
    except PaymentInstrumentRevoked:
        ...  # the instrument is already marked revoked; ask the user to pay again
    except RedirectNeeded as redirect_to:
        ...  # e.g. email the user a link to str(redirect_to)

    # When the user cancels: stop charging first, then revoke at the provider
    # (retry that later if the provider is unavailable).
    instrument.revoked = True
    instrument.save(update_fields=["revoked"])
    provider_factory(instrument.variant, previous_payment).revoke_payment_instrument(
        instrument.token
    )

:class:`~payments.paypal.ppcp.PaypalPPCPProvider` charges stored PayPal
accounts; ``DummyProvider`` implements the charge for testing.
