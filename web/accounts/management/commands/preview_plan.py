"""Explicit local-only QA fixture. Never creates or modifies a Stripe customer."""
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import User
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from accounts import licenses
from accounts.signin import username
from billing.models import Subscription


class Command(BaseCommand):
    help = "Start or remove a synthetic trial for a verified local SQLite account."

    def add_arguments(self, parser):
        parser.add_argument("email")
        parser.add_argument("--end", action="store_true")

    @transaction.atomic
    def handle(self, email, end, **options):
        if not (settings.DEVELOPMENT and settings.DEBUG and settings.DATABASES["default"]["ENGINE"].endswith("sqlite3")):
            raise CommandError("Only available with development SQLite")
        email = email.strip().lower()
        user = User.objects.filter(username=username(email), email=email, is_active=True).first()
        if not user:
            raise CommandError("Sign in locally first")
        row, _ = Subscription.objects.get_or_create(user=user)
        if row.customer_id or row.checkout_id or row.subscription_id not in ("", "local-preview"):
            raise CommandError("Use a separate local account without billing history")
        if end:
            row.delete()
            licenses.revoke_license(user)
            self.stdout.write("Preview ended")
        else:
            row.subscription_id = "local-preview"
            row.status = "trialing"
            row.trial_used = True
            row.currency = "usd"
            row.unit_amount = settings.PRICE_USD_CENTS
            row.expires_at = timezone.now() + timedelta(days=settings.TRIAL_DAYS)
            row.save()
            licenses.ensure_license(user)
            self.stdout.write("Local preview active. Refresh /account/ to access your test key.")
