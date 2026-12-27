from datetime import timedelta
import hmac

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import permission_required
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Exists, Max, OuterRef, Q, Sum
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from accounts import licenses
from accounts.context import price
from accounts.limits import limited, private_digest
from accounts.models import AccountEvent, ActivationDay, Device, License
from accounts.releases import release_ready
from billing.models import BillingNotice, Subscription, WebhookReceipt
from billing.services import ENDED_STATUSES, GRANT_STATUSES
from .auth import staff_required
from .models import AuditEvent


CUSTOMER_READ = "operations.view_customers"
PERMISSIONS = {
    "rotate": "operations.rotate_key",
    "unlink": "operations.unlink_device",
    "resend": "operations.resend_instructions",
}
FILTERS = {
    "": "All customers", "active": "Paid", "trialing": "On trial", "ending": "Ending",
    "canceled": "Canceled", "usd": "Renewing in USD", "thb": "Renewing in THB",
    "linked": "Trial with a linked PC", "unlinked": "Trial without a linked PC",
    "expiring": "Trial ends within 48h", "arrears": "Past due or unpaid",
    "due": "All payment issues", "mail": "Instructions queued", "missing": "Missing license",
    "sync": "Sync failures", "overdue": "Overdue billing checks", "links": "Activation review",
    "notice": "Billing email due", "retry": "Billing email retries",
}


def _filters(now):
    # Every total and its customer list share the same predicate. Use EXISTS instead
    # of joining all devices to avoid multiplying revenue by the number of linked PCs.
    current = Q(subscription__expires_at__gt=now)
    paid = current & Q(subscription__status="active")
    trial = current & Q(subscription__status="trialing")
    granting = current & Q(subscription__status__in=GRANT_STATUSES)
    renewing = paid & Q(subscription__cancel_at_period_end=False)
    linked = Q(Exists(Device.objects.filter(license__user_id=OuterRef("pk"))))
    pending = BillingNotice.objects.filter(subscription__user_id=OuterRef("pk"), finished_at__isnull=True)
    activity = ActivationDay.objects.filter(
        Q(links__gte=2 * settings.DEVICE_LIMIT) | Q(full__gte=4), date=now.date()
    )
    # Only rows with an actual scheduled deadline qualify. A missing deadline
    # can be a first-pass backfill and tells us nothing about elapsed time.
    scheduled = (Q(subscription__customer_id__isnull=False) & ~Q(subscription__customer_id="")
                 & (~Q(subscription__checkout_id="") | (~Q(subscription__subscription_id="")
                     & ~Q(subscription__status__in=ENDED_STATUSES))))
    return {
        "active": paid, "trialing": trial, "ending": granting & Q(subscription__cancel_at_period_end=True),
        "canceled": Q(subscription__status="canceled"),
        "usd": renewing & Q(subscription__currency="usd"), "thb": renewing & Q(subscription__currency="thb"),
        "linked": trial & linked, "unlinked": trial & ~linked,
        "expiring": trial & Q(subscription__expires_at__lte=now + timedelta(hours=48)),
        "arrears": Q(subscription__status__in=["past_due", "unpaid"]),
        "due": Q(subscription__status__in=[
            "past_due", "unpaid", "payment_failed", "pending_payment",
            "refunded", "disputed", "unsupported_payment",
        ]),
        "mail": granting & Q(is_active=True, license__isnull=False, license__notified_at__isnull=True),
        "notice": Q(Exists(pending.filter(due_at__lte=now))),
        "retry": Q(Exists(pending.filter(attempts__gt=0))),
        "missing": granting & Q(license__isnull=True),
        "sync": Q(subscription__reconcile_failures__gt=0),
        "overdue": scheduled & Q(subscription__next_reconcile_at__lt=now - timedelta(minutes=10)),
        "links": Q(pk__in=activity.values("user_id")),
    }


def _snapshot(customers, filters, now):
    # No network calls and no new event tracking. A successful sync may come from a
    # webhook or a worker, so we deliberately don't infer a heartbeat from the time.
    totals = customers.aggregate(
        paid=Count("pk", filter=filters["active"]),
        trial=Count("pk", filter=filters["trialing"]),
        ending=Count("pk", filter=filters["ending"]),
        canceled=Count("pk", filter=filters["canceled"]),
        usd=Sum("subscription__unit_amount", filter=filters["usd"], default=0),
        thb=Sum("subscription__unit_amount", filter=filters["thb"], default=0),
        last_sync=Max("subscription__last_reconciled_at"),
        **{key: Count("pk", filter=filters[key]) for key in (
            "linked", "unlinked", "expiring", "arrears", "mail", "missing", "sync", "overdue", "links",
            "notice", "retry",
        )},
    )
    metrics = {key: totals.pop(key) for key in ("paid", "trial", "ending", "canceled")}
    for currency in ("usd", "thb"):
        metrics[currency] = price(totals.pop(currency))
    totals.update(WebhookReceipt.objects.aggregate(
        last_webhook=Max("received_at"),
        webhooks=Count("pk", filter=Q(received_at__gte=now - timedelta(hours=24))),
    ))
    totals["release"] = release_ready()
    totals["checkout_configured"] = bool(
        settings.STRIPE_SECRET_KEY and settings.STRIPE_WEBHOOK_SECRET and settings.STRIPE_PRICE_USD
    )
    return metrics, totals


def _state(plan, now):
    if not plan:
        return "No plan"
    if plan.subscription_id == "local-preview":
        return "Local preview"
    if plan.status in GRANT_STATUSES:
        if not plan.expires_at or plan.expires_at <= now:
            return "Expired"
        return "Paid" if plan.status == "active" else "Trial"
    return plan.status.replace("_", " ").capitalize() or "Pending"


def _customers():
    return User.objects.filter(is_staff=False, is_superuser=False).select_related("subscription", "license")


@staff_required
@require_http_methods(["GET", "POST"])
def index(request):
    if not request.user.has_perm(CUSTOMER_READ):
        if request.user.has_perm("support.change_ticket"):
            return redirect("/help/staff/")
        raise PermissionDenied
    now = timezone.now()
    result = _customers()
    filters = _filters(now)
    # Keep customer emails out of URLs, HTTP access logs and referrers.
    query = request.POST.get("q", "").strip()[:254]
    status = request.POST.get("state", request.GET.get("state", ""))
    if status not in FILTERS:
        raise Http404
    reporting = result.exclude(subscription__subscription_id="local-preview")
    metrics, diagnostics = _snapshot(reporting, filters, now)
    if status:
        result = reporting.filter(filters[status])
    if query:
        if query.isascii() and query.isdigit() and len(query) <= 18:
            match = Q(pk=int(query))
        elif query.startswith(("cus_", "sub_")) and "@" not in query:
            match = Q(subscription__customer_id=query) | Q(subscription__subscription_id=query)
        else:
            match = Q(email__icontains=query)
        result = result.filter(match)
    order = {
        "expiring": "subscription__expires_at", "unlinked": "subscription__expires_at",
        "overdue": "subscription__next_reconcile_at", "sync": "-subscription__reconcile_failures",
    }.get(status, "-date_joined")
    result = result.annotate(device_count=Count("license__devices")).order_by(order, "-id")
    page = Paginator(result, 25).get_page(request.POST.get("page") or request.GET.get("page"))
    for user in page:
        plan = getattr(user, "subscription", None)
        user.plan_state = _state(plan, now)
        user.monthly_rate = (f"{plan.currency.upper()} {price(plan.unit_amount)}"
                             if plan and plan.currency and plan.unit_amount else "—")
    return render(request, "operations/index.html", {
        "metrics": metrics, "diag": diagnostics, "now": now, "page": page,
        "q": query, "status": status, "filters": FILTERS, "heading": FILTERS[status],
    })


@staff_required
@permission_required(CUSTOMER_READ, raise_exception=True)
@require_GET
def customer(request, pk):
    account = get_object_or_404(_customers(), pk=pk)
    plan = getattr(account, "subscription", None)
    license = getattr(account, "license", None)
    now = timezone.now()
    entitled = bool(license and account.is_active and plan and plan.status in GRANT_STATUSES
                    and plan.expires_at and plan.expires_at > now)
    return render(request, "operations/customer.html", {
        "customer": account, "plan": plan, "state": _state(plan, now), "entitled": entitled,
        "amount": price(plan.unit_amount) if plan and plan.unit_amount else None,
        "pending_notice": BillingNotice.objects.filter(subscription=plan, finished_at__isnull=True).first()
        if plan else None,
        "devices": license.devices.order_by("-activated_at") if license else [],
        "activation_days": ActivationDay.objects.filter(user_id=pk).order_by("-date")[:14],
        "events": AuditEvent.objects.filter(customer_id=pk).select_related("actor")[:10]
        if request.user.has_perm("operations.view_auditevent") else (),
    })


@staff_required
@permission_required("operations.view_auditevent", raise_exception=True)
@require_GET
def audit(request):
    events = AuditEvent.objects.select_related("actor")
    page = Paginator(events, 50).get_page(request.GET.get("page"))
    return render(request, "operations/audit.html", {"page": page, "events": page})


def _stamp(staff, action, account, license, device):
    # Pass only an opaque MAC in review forms. Reject stale confirmations after a key change,
    # device reactivation or mail delivery, including a double-submit from another tab.
    linked = list(license.devices.order_by("pk").values_list("pk", "activated_at")) if action == "rotate" else None
    return private_digest(str(("support-action", staff.pk, action, account.pk, account.email, linked,
                               license.pk, license.digest, license.notified_at,
                               device.pk if device else None, device.activated_at if device else None)))


@staff_required
@permission_required(CUSTOMER_READ, raise_exception=True)
@require_http_methods(["GET", "POST"])
@transaction.atomic
def review(request, pk, action, device_id=None):
    if action not in PERMISSIONS or (action == "unlink" and not device_id):
        raise Http404
    if not request.user.has_perm(PERMISSIONS[action]):
        raise PermissionDenied
    account = get_object_or_404(User, pk=pk, is_staff=False, is_superuser=False)
    # Match the order used by Stripe reconciliation, then lock the specific activation.
    plan = Subscription.objects.select_for_update().filter(user=account).first()
    license = get_object_or_404(License.objects.select_for_update(), user=account)
    device = get_object_or_404(license.devices.select_for_update(), pk=device_id) if device_id else None
    if action != "unlink" and (not account.is_active or not plan or plan.status not in GRANT_STATUSES
                               or not plan.expires_at or plan.expires_at <= timezone.now()):
        raise PermissionDenied
    stamp = _stamp(request.user, action, account, license, device)
    signer = signing.TimestampSigner(salt="operations.review")
    if request.method == "GET":
        return render(request, "operations/review.html", {
            "customer": account, "action": action, "device": device, "count": license.devices.count(),
            "reasons": AuditEvent.Reason.choices, "confirmation": signer.sign(stamp),
        })
    try:
        confirmed = signer.unsign(request.POST.get("confirmation", ""), max_age=300)
    except signing.BadSignature:
        confirmed = ""
    reason = request.POST.get("reason", "")
    if (request.POST.get("confirm") != "yes" or reason not in AuditEvent.Reason.values
            or not hmac.compare_digest(stamp, confirmed)):
        raise PermissionDenied
    if limited("staff-action", request.user.pk, 30, 60):
        messages.error(request, "Too many changes. Wait a minute before trying again.")
        return redirect("operations:customer", pk=pk)
    if action == "unlink":
        device.delete()
        AccountEvent.record(account, AccountEvent.Kind.UNLINK)
        messages.success(request, "PC removed. The device will lock at its next verification.")
    else:
        if action == "rotate":
            licenses.rotate(license)
            AccountEvent.record(account, AccountEvent.Kind.ROTATE)
            messages.success(request, "Key replaced. All linked PCs have been removed.")
        elif license.notified_at is None:
            messages.info(request, "Instructions are already queued.")
            return redirect("operations:customer", pk=pk)
        license.notified_at = None
        license.notice_retry_at = None
        license.notice_failures = 0
        license.save(update_fields=["notified_at", "notice_retry_at", "notice_failures"])
        messages.success(request, "Activation instructions queued.")
    AuditEvent.objects.create(actor=request.user, action=action, reason=reason, customer_id=pk, device_id=device_id)
    return redirect("operations:customer", pk=pk)
