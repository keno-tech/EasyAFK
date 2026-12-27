from uuid import uuid4

from django.conf import settings
from django.db import models


class Subscription(models.Model):
    """One dedicated Stripe customer and at most one pending or live plan per account."""

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    customer_id = models.CharField(max_length=255, unique=True, null=True, blank=True)
    checkout_id = models.CharField(max_length=255, blank=True)
    checkout_locale = models.CharField(max_length=2, default="en")
    checkout_count = models.PositiveIntegerField(default=0)
    subscription_id = models.CharField(max_length=255, blank=True)
    trial_used = models.BooleanField(default=False)
    status = models.CharField(max_length=32, blank=True)
    # Pin the offer at Checkout. Changing the public price must not affect renewals.
    currency = models.CharField(max_length=3, blank=True)
    price_id = models.CharField(max_length=255, blank=True)
    unit_amount = models.PositiveIntegerField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    cancel_at_period_end = models.BooleanField(default=False)
    # A null deadline lets the first worker pass backfill subscriptions from older builds.
    next_reconcile_at = models.DateTimeField(null=True, blank=True, db_index=True)
    last_reconciled_at = models.DateTimeField(null=True, blank=True)
    reconcile_failures = models.PositiveSmallIntegerField(default=0)
    # Preserve the last meaningful state across draft invoices and temporary checks.
    notice_phase = models.CharField(max_length=16, blank=True)


class BillingNotice(models.Model):
    """Transactional outbox. Render messages only after rechecking the current plan."""

    class Kind(models.TextChoices):
        TRIAL = "trial"
        CANCEL = "cancel"
        FAILED = "failed"
        RECOVERED = "recovered"
        PAID = "paid"
        ENDED = "ended"

    subscription = models.ForeignKey(Subscription, on_delete=models.CASCADE)
    checkout_count = models.PositiveIntegerField()
    kind = models.CharField(max_length=12, choices=Kind.choices)
    period_end = models.DateTimeField(null=True)
    due_at = models.DateTimeField(db_index=True)
    deadline = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    finished_at = models.DateTimeField(null=True, db_index=True)
    sent = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["subscription"], condition=models.Q(finished_at__isnull=True),
                name="one_pending_billing_notice",
            )
        ]


class WebhookReceipt(models.Model):
    """Deduplicate signed events without retaining personal data or payment details."""

    event_id = models.CharField(max_length=255, primary_key=True)
    received_at = models.DateTimeField(auto_now_add=True)
