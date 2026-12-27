"""Signed events and periodic recovery use the same fresh Stripe checks under a row lock."""

from datetime import UTC, datetime, timedelta

import stripe
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from accounts import licenses

from . import notices
from .models import Subscription, WebhookReceipt

GRANT_STATUSES = ("active", "trialing")
ENDED_STATUSES = ("canceled", "incomplete_expired")


class BillingUnavailable(Exception):
    pass


class AlreadySubscribed(Exception):
    pass


def subscription_for(user):
    return Subscription.objects.filter(user=user).first()


def has_customer(user):
    return Subscription.objects.filter(user=user, customer_id__isnull=False).exists()


def trial_used(user):
    return Subscription.objects.filter(user=user, trial_used=True).exists()


def entitlement(user):
    return Subscription.objects.filter(
        user=user, status__in=GRANT_STATUSES, expires_at__gt=timezone.now()
    ).first()


def _api():
    if not settings.STRIPE_SECRET_KEY:
        raise BillingUnavailable
    return stripe.StripeClient(
        settings.STRIPE_SECRET_KEY, http_client=stripe.RequestsClient(timeout=5)
    ).v1


def _plans():
    return {
        "usd": (settings.STRIPE_PRICE_USD, settings.PRICE_USD_CENTS),
    }


def _matches_plan(price, currency, price_id, amount):
    recurring = price.get("recurring") or {}
    return (
        bool(price_id)
        and price.get("id") == price_id
        and price.get("currency") == currency
        and price.get("unit_amount") == amount
        and amount > 0
        and recurring.get("interval") == "month"
        and recurring.get("interval_count") == 1
        and recurring.get("usage_type") == "licensed"
    )


def _account_url():
    return settings.SITE_URL.rstrip("/") + "/account/"


def portal_url(user, locale):
    row = subscription_for(user)
    if not row or not row.customer_id:
        raise BillingUnavailable
    return _api().billing_portal.sessions.create({
        "customer": row.customer_id, "return_url": _account_url(), "locale": locale,
    }).url


def checkout_url(user, currency, locale):
    if settings.CHECKOUT_PAUSED:
        raise BillingUnavailable
    price_id, amount = _plans().get(currency, (None, None))
    if not price_id or not settings.STRIPE_WEBHOOK_SECRET:
        raise BillingUnavailable
    api = _api()
    # Avoid taking money for a misconfigured plan that we would refuse to provision.
    price = api.prices.retrieve(price_id).to_dict()
    if not price.get("active") or not _matches_plan(price, currency, price_id, amount):
        raise BillingUnavailable

    # Commit a stable UUID before contacting Stripe so retries after a lost response
    # reuse the same customer. PostgreSQL serializes two tabs checking out at once.
    row, _ = Subscription.objects.get_or_create(user=user)
    with transaction.atomic():
        row = Subscription.objects.select_for_update().get(pk=row.pk)
        if row.subscription_id and row.status not in ENDED_STATUSES:
            raise AlreadySubscribed
        if not row.customer_id:
            row.customer_id = api.customers.create(
                {"email": user.email},
                options={"idempotency_key": f"customer-{row.pk}"},
            ).id

        trial_days = 0 if row.trial_used else settings.TRIAL_DAYS
        offer = f"{price_id}-{trial_days}-{locale}"
        if row.checkout_id:
            # Only one session can be completed. A changed offer invalidates the
            # previous link, and a completed session must wait for its webhook.
            old = api.checkout.sessions.retrieve(row.checkout_id)
            if old.customer != row.customer_id:
                raise BillingUnavailable
            if old.status == "complete":
                raise AlreadySubscribed
            if old.status == "open":
                if (
                    old.metadata["offer"] == offer
                    and row.price_id == price_id and row.unit_amount == amount
                    and row.currency == currency and row.checkout_locale == locale
                ):
                    return old.url
                api.checkout.sessions.expire(old.id)

        subscription = {"metadata": {"account": str(row.pk), "trial_days": str(trial_days)}}
        if trial_days:
            subscription["trial_period_days"] = trial_days
            subscription["trial_settings"] = {"end_behavior": {"missing_payment_method": "cancel"}}
        session = api.checkout.sessions.create({
            "mode": "subscription",
            "customer": row.customer_id,
            "client_reference_id": str(row.pk),
            "line_items": [{"price": price_id, "quantity": 1}],
            "metadata": {"offer": offer},
            "subscription_data": subscription,
            "locale": locale,
            "adaptive_pricing": {"enabled": False},
            "payment_method_types": ["card"],
            "payment_method_collection": "always",
            "success_url": _account_url() + "?checkout=success",
            "cancel_url": _account_url(),
        }, options={"idempotency_key": f"checkout-{row.pk}-{row.checkout_count}-{offer}"})
        row.checkout_id = session.id
        row.checkout_locale = locale
        row.checkout_count += 1
        row.subscription_id = ""
        row.status = "pending_checkout"
        row.notice_phase = ""
        row.expires_at = None
        row.cancel_at_period_end = False
        row.next_reconcile_at = timezone.now() + timedelta(minutes=2)
        row.reconcile_failures = 0
        row.currency = currency
        row.price_id = price_id
        row.unit_amount = amount
        row.save()
        return session.url


def _current_subscription(row):
    # Read the latest state *under* the row lock, even for late events about an
    # old subscription. Never accept an event's customer email or supplied status.
    api = _api()
    if row.checkout_id:
        session = api.checkout.sessions.retrieve(
            row.checkout_id, {"expand": ["subscription.latest_invoice"]}
        ).to_dict()
        if (
            session.get("id") != row.checkout_id
            or session.get("mode") != "subscription"
            or session.get("customer") != row.customer_id
            or session.get("client_reference_id") != str(row.pk)
        ):
            raise BillingUnavailable
        if session["status"] == "expired":
            # An abandoned checkout never consumes a trial. A late expiration
            # for an older session cannot clear a newer one.
            row.checkout_id = ""
            row.status = "checkout_expired"
            row.expires_at = None
            return None
        if session["status"] == "open":
            return None
        if session["status"] != "complete" or session.get("currency") != row.currency or not session.get("subscription"):
            raise BillingUnavailable
        return session["subscription"]
    if row.subscription_id:
        return api.subscriptions.retrieve(
            row.subscription_id, {"expand": ["latest_invoice"]}
        ).to_dict()
    return None


def _invoice_lines(invoice):
    page = invoice.get("lines") or {}
    lines = page.get("data", [])
    yield from lines
    if page.get("has_more"):
        # Stripe embeds only the first page. Fetch the remainder lazily if the
        # subscription charge wasn't among those initial items.
        remaining = _api().invoices.line_items.list(
            invoice["id"], {"starting_after": lines[-1]["id"], "limit": 100}
        )
        for line in remaining.auto_paging_iter():
            yield line.to_dict()


def _paid_line_end(invoice, item):
    for line in _invoice_lines(invoice):
        details = (line.get("parent") or {}).get("subscription_item_details") or {}
        pricing = (line.get("pricing") or {}).get("price_details") or {}
        price_id = pricing.get("price")
        if isinstance(price_id, dict):  # An expanded Price object.
            price_id = price_id.get("id")
        if (
            details.get("subscription_item") == item["id"]
            and details.get("proration") is False
            and price_id == item["price"]["id"]
        ):
            return line["period"]["end"]
    return None


def _has_unresolved_dispute(charge):
    # Stripe's disputed flag can remain true after the merchant wins.
    if charge["disputed"] is False:
        return False
    found = False
    disputes = _api().disputes.list({"charge": charge["id"], "limit": 100})
    for dispute in disputes.auto_paging_iter():
        found = True
        if dispute.charge != charge["id"]:
            raise BillingUnavailable
        if dispute.status not in ("won", "warning_closed"):
            return True
    return not found  # Treat a disputed charge without a confirmed resolution as blocked.


def _payment_problem(row, invoice):
    """A paid invoice can stay paid after refund or dispute. Inspect today's charges.

    Only this invoice counts. A delayed event for a different invoice cannot
    disable a later paid month. No payment method details are persisted.
    """
    payments = _api().invoice_payments.list({
        "invoice": invoice["id"], "status": "paid", "limit": 100,
        "expand": ["data.payment.payment_intent.latest_charge", "data.payment.charge"],
    })
    paid = retained = 0
    for entry in payments.auto_paging_iter():
        item = entry.to_dict()
        if (
            item["invoice"] != invoice["id"] or item["status"] != "paid"
            or item["currency"] != row.currency or item["amount_paid"] <= 0
        ):
            raise BillingUnavailable
        payment = item["payment"]
        if payment["type"] == "payment_intent":
            charge = payment["payment_intent"]["latest_charge"]
        elif payment["type"] == "charge":
            charge = payment["charge"]
        else:
            return "unsupported_payment"  # e.g. an offline payment record, outside our card plan
        if charge["customer"] != row.customer_id or charge["currency"] != row.currency:
            raise BillingUnavailable
        if not charge["paid"] or not charge["captured"] or charge["amount_captured"] != item["amount_paid"]:
            return "unsupported_payment"  # Do not infer the allocation of a shared payment.
        paid += item["amount_paid"]
        if not charge["refunded"]:
            if _has_unresolved_dispute(charge):
                return "disputed"
            retained += max(0, item["amount_paid"] - charge["amount_refunded"])
    if paid != invoice["amount_paid"]:
        # A just-paid invoice may arrive before the associated payments are visible.
        raise BillingUnavailable
    return None if retained else "refunded"


def _status_and_expiry(row, sub):
    status = sub["status"]
    if status not in GRANT_STATUSES:
        return status, None
    if not row.price_id or not row.unit_amount:
        # An incomplete local record needs repair. Never infer a subscription's
        # approved price from the webhook itself or today's catalog.
        raise BillingUnavailable
    items = sub["items"]["data"]
    if (
        len(items) != 1
        or sub["items"].get("has_more")
        or items[0].get("quantity") != 1
        or sub.get("currency") != row.currency
        or not _matches_plan(items[0]["price"], row.currency, row.price_id, row.unit_amount)
        or sub.get("collection_method") != "charge_automatically"
        or sub.get("pause_collection")
    ):
        return "invalid_plan", None

    end = items[0]["current_period_end"]
    if status == "trialing":
        # Only a checkout configured for a trial may grant it. A later change
        # to the advertised duration does not extend an existing trial.
        days = sub["metadata"].get("trial_days", "")
        start = sub.get("trial_start")
        if (
            not days.isdecimal() or not 1 <= int(days) <= 730
            or not start or start > timezone.now().timestamp()
            or not sub.get("trial_end")
            # An existing trial may keep running. A paid, refunded or disputed
            # subscription cannot restart a trial by changing dates in Stripe.
            or (row.trial_used and (not row.subscription_id or row.status not in ("trialing", "incomplete")))
        ):
            return "invalid_trial", None
        end = min(end, sub["trial_end"], start + int(days) * 86400)
    else:
        # Stripe can advance current_period_end before charging the renewal. Cap
        # access at the service period of the paid line on this single-item plan.
        invoice = sub.get("latest_invoice") or {}
        if invoice.get("status") in ("void", "uncollectible"):
            return "payment_failed", None
        if (
            invoice.get("status") != "paid"
            or invoice.get("amount_paid", 0) <= 0
            or invoice.get("currency") != row.currency
            or invoice.get("customer") != row.customer_id
        ):
            return "pending_payment", None
        paid_end = _paid_line_end(invoice, items[0])
        if paid_end is None or (paid_end < end and paid_end <= timezone.now().timestamp()):
            return "pending_payment", None
        problem = _payment_problem(row, invoice)
        if problem:
            return problem, None
        end = min(end, paid_end)

    if sub.get("cancel_at"):
        end = min(end, sub["cancel_at"])
    expiry = datetime.fromtimestamp(end, UTC)
    if expiry <= timezone.now():
        return "expired", None
    return status, expiry


def _next_check(row, now):
    if row.checkout_id:
        return now + timedelta(minutes=5)
    if not row.subscription_id or row.status in ENDED_STATUSES:
        return None
    if row.status in ("pending_payment", "incomplete", "expired"):
        return now + timedelta(minutes=5)
    routine = now + timedelta(hours=6)
    if row.expires_at and row.expires_at > now:
        return min(routine, row.expires_at)
    return routine


def refresh_locked(row):
    """Refresh a locked subscription. A transport or validation error must roll back."""
    before = notices.snapshot(row)
    try:
        sub = _current_subscription(row)
        if sub is not None:
            if (
                sub["customer"] != row.customer_id
                or sub.get("metadata", {}).get("account") != str(row.pk)
                or not sub["id"] or (row.subscription_id and sub["id"] != row.subscription_id)
                or (row.status in ENDED_STATUSES and row.subscription_id and sub["status"] != row.status)
            ):
                raise BillingUnavailable
            row.status, row.expires_at = _status_and_expiry(row, sub)
            row.subscription_id = sub["id"]
            row.checkout_id = ""
            row.trial_used = True
            row.cancel_at_period_end = bool(sub.get("cancel_at_period_end") or sub.get("cancel_at"))
    except (AttributeError, KeyError, TypeError, ValueError, IndexError, OverflowError) as exc:
        # Missing expansions, malformed timestamps or an unexpected API shape. Do not
        # store the payload in logs, consume the event or extend the local entitlement.
        raise BillingUnavailable from exc

    row.last_reconciled_at = timezone.now()
    row.next_reconcile_at = _next_check(row, row.last_reconciled_at)
    row.reconcile_failures = 0
    if sub is not None:
        notices.record_transition(row, before)
    row.save()
    if sub is None:
        return
    if row.status in GRANT_STATUSES:
        licenses.ensure_license(row.user)
    elif row.status != "pending_payment":
        # While a renewal invoice is still in draft or open, deny access without
        # rotating keys on every successful renewal. A real failure revokes them.
        licenses.revoke_license(row.user)


@transaction.atomic
def reconcile(event_id, customer_id):
    row = Subscription.objects.select_for_update().filter(customer_id=customer_id).first()
    if not row:
        return
    _, first_delivery = WebhookReceipt.objects.get_or_create(event_id=event_id)
    if first_delivery:
        refresh_locked(row)


def event_customer(event):
    """Event data only routes a refresh. Never read entitlement state from an event."""
    obj = event.get("data", {}).get("object", {})
    customer = obj.get("customer")
    if isinstance(customer, dict):
        customer = customer.get("id")
    if isinstance(customer, str) and customer:
        return customer
    # Dispute and some refund snapshots identify the charge without a customer.
    if event["type"].startswith(("charge.dispute.", "refund.")):
        charge_id = obj.get("charge")
        if isinstance(charge_id, dict):
            charge_id = charge_id.get("id")
        if isinstance(charge_id, str) and charge_id and not WebhookReceipt.objects.filter(pk=event["id"]).exists():
            return _api().charges.retrieve(charge_id).to_dict().get("customer")
    return None
