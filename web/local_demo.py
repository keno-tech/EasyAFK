"""Opt-in, loopback-only UI fixture for a development SQLite database."""
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.http import Http404
from django.shortcuts import redirect
from django.utils import timezone
from django.views.decorators.http import require_POST

from accounts.licenses import ensure_license, revoke_license
from accounts.limits import limited
from billing.models import Subscription


def _check_preview(request):
    if (not settings.LOCAL_DEMO or not settings.DEBUG or not settings.DEVELOPMENT
            or settings.STRIPE_SECRET_KEY or settings.STRIPE_WEBHOOK_SECRET or settings.EMAIL_HOST
            or connection.vendor != "sqlite" or request.META.get("REMOTE_ADDR") not in ("127.0.0.1", "::1")):
        raise Http404


@require_POST
@transaction.atomic
def preview(request):
    _check_preview(request)
    if request.user.is_authenticated:
        return redirect("/account/")
    if limited("local-demo", "desktop", 20, 600):
        raise Http404
    # Never sign into a customer-supplied or existing identity.
    identity = "preview-" + uuid4().hex
    demo = User.objects.create_user(username=identity, email=identity[:16] + "@example.invalid")
    Subscription.objects.create(
        user=demo, subscription_id="local-preview", trial_used=True, status="trialing",
        currency="usd", checkout_locale=request.LANGUAGE_CODE,
        unit_amount=settings.PRICE_USD_CENTS,
        expires_at=timezone.now() + timedelta(days=settings.TRIAL_DAYS),
    )
    ensure_license(demo)
    request.session.flush()
    login(request, demo)
    request.session["local_demo_user"] = demo.pk
    return redirect("/account/")


@require_POST
@transaction.atomic
def preview_billing(request):
    _check_preview(request)
    if (not request.user.is_authenticated or request.session.get("local_demo_user") != request.user.pk
            or request.user.is_staff or request.user.is_superuser or not request.user.username.startswith("preview-")
            or not request.user.email.endswith("@example.invalid")):
        raise Http404
    row = Subscription.objects.select_for_update().filter(
        user=request.user, subscription_id="local-preview", customer_id__isnull=True, checkout_id=""
    ).first()
    action = request.POST.get("action")
    if not row or action not in {"trialing", "active", "ending", "past_due", "canceled"}:
        raise Http404
    row.status = "active" if action == "ending" else action
    row.cancel_at_period_end = action == "ending"
    if row.status in {"trialing", "active"}:
        days = settings.TRIAL_DAYS if row.status == "trialing" else 30
        row.expires_at = timezone.now() + timedelta(days=days)
        ensure_license(request.user)
    else:
        row.expires_at = None
        revoke_license(request.user)
    row.save(update_fields=["status", "cancel_at_period_end", "expires_at"])
    return redirect("/account/billing/")
