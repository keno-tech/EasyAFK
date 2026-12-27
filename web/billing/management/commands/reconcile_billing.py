"""Bounded Stripe recovery pass. Safe to run alongside webhook deliveries."""
from datetime import timedelta
from time import monotonic, sleep
from uuid import UUID

import stripe
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from billing import services
from billing.models import Subscription


class Command(BaseCommand):
    help = "Recheck due Stripe subscriptions and pending Checkouts, including missed webhooks."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=25, help="Maximum accounts per run (1-500)")
        parser.add_argument("--budget", type=int, default=30, help="Seconds before stopping new work (1-600)")
        parser.add_argument("--subscription", type=UUID, help="Force one local Subscription UUID immediately")

    def handle(self, limit, budget, subscription, **options):
        if not settings.STRIPE_SECRET_KEY:
            raise CommandError("Stripe is not configured")
        if not 1 <= limit <= 500 or not 1 <= budget <= 600:
            raise CommandError("Use --limit 1-500 and --budget 1-600")

        deadline = monotonic() + budget
        cutoff = timezone.now()
        # Do not poll synthetic preview plans, abandoned signups or terminal subscriptions.
        rows = Subscription.objects.filter(customer_id__isnull=False).exclude(customer_id="").filter(
            ~Q(checkout_id="") | (~Q(subscription_id="") & ~Q(status__in=services.ENDED_STATUSES))
        )
        if subscription:
            rows = rows.filter(pk=subscription)
            limit = 1
        else:
            rows = rows.filter(Q(next_reconcile_at__isnull=True) | Q(next_reconcile_at__lte=cutoff))
        rows = rows.order_by(F("next_reconcile_at").asc(nulls_first=True), "pk")

        checked = changed = failed = 0
        while checked < limit and monotonic() < deadline:
            if checked:
                sleep(0.25)  # At most four customers/s per worker. Never sleep with locks held.
                if monotonic() >= deadline:
                    break
            with transaction.atomic():
                # Each account commits independently. PostgreSQL skips a customer
                # currently being updated by a webhook, Checkout or another worker.
                row = rows.select_for_update(skip_locked=True).first()
                if not row:
                    break
                checked += 1
                before = (row.status, row.expires_at, row.cancel_at_period_end)
                try:
                    with transaction.atomic():
                        services.refresh_locked(row)
                except (services.BillingUnavailable, stripe.StripeError) as exc:
                    # Only the retry deadline and counter survive the failed savepoint.
                    failed += 1
                    row.reconcile_failures = min(row.reconcile_failures + 1, 32767)
                    delay = min(60, 2 ** min(row.reconcile_failures - 1, 6))
                    row.next_reconcile_at = timezone.now() + timedelta(minutes=delay)
                    row.save(update_fields=["next_reconcile_at", "reconcile_failures"])
                    self.stderr.write(
                        f"Subscription {row.pk} failed ({type(exc).__name__}), retry in {delay}m"
                    )
                    if isinstance(exc, (stripe.RateLimitError, stripe.AuthenticationError, stripe.PermissionError)):
                        break
                else:
                    changed += before != (row.status, row.expires_at, row.cancel_at_period_end)
        self.stdout.write(f"Stripe checked={checked} changed={changed} failed={failed}")
        if failed:
            raise CommandError("One or more Stripe refreshes failed. See retry deadlines above.")
        if subscription and not checked:
            raise CommandError("Subscription missing, terminal or locked by another process")
