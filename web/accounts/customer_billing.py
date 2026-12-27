"""Customer billing history and manual recovery. Only Stripe can authorize real subscriptions."""
from datetime import UTC, datetime
from urllib.parse import urlsplit

import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from billing import services
from billing.models import Subscription

from .context import price
from .limits import limited
from .security import fresh


STATES = {
    "trialing": ("Free trial", "ทดลองใช้ฟรี"),
    "active": ("Active", "ใช้งานอยู่"),
    "canceled": ("Canceled", "ยกเลิกแล้ว"),
    "incomplete_expired": ("Checkout expired", "หมดเวลาชำระเงิน"),
    "checkout_expired": ("Checkout expired", "หมดเวลาชำระเงิน"),
    "pending_checkout": ("Checkout started", "เริ่มขั้นตอนชำระเงินแล้ว"),
    "pending_payment": ("Awaiting payment", "รอการชำระเงิน"),
    "past_due": ("Payment overdue", "ค้างชำระ"),
    "unpaid": ("Unpaid", "ยังไม่ได้ชำระ"),
    "payment_failed": ("Payment failed", "ชำระเงินไม่สำเร็จ"),
    "incomplete": ("Payment incomplete", "การชำระเงินยังไม่สมบูรณ์"),
    "refunded": ("Refunded", "คืนเงินแล้ว"),
    "disputed": ("Payment disputed", "อยู่ระหว่างตรวจสอบข้อโต้แย้ง"),
    "paused": ("Paused", "หยุดชั่วคราว"),
    "expired": ("Access expired", "สิทธิ์หมดอายุ"),
}
INVOICE_STATES = {
    "paid": ("Paid", "ชำระแล้ว"), "open": ("Open", "รอชำระ"),
    "void": ("Void", "ยกเลิกแล้ว"), "uncollectible": ("Uncollectible", "เรียกเก็บไม่ได้"),
}


def details(row, th):
    state = row.status if row else ""
    if state in services.GRANT_STATUSES and (not row.expires_at or row.expires_at <= timezone.now()):
        state = "expired"
    title = STATES.get(state, ("Review needed", "ต้องตรวจสอบ")) if row else ("No subscription", "ยังไม่ได้สมัคร")
    if state in services.GRANT_STATUSES and row.cancel_at_period_end:
        title = ("Ends this period", "สิ้นสุดรอบนี้")
    return {
        "billing_state": title[int(th)],
        "needs_payment": state in ("payment_failed", "unpaid", "past_due", "incomplete"),
        "pending_payment": state in ("pending_payment", "pending_checkout"),
        "needs_support": state in ("refunded", "disputed", "invalid_plan", "invalid_trial"),
        "access": state in services.GRANT_STATUSES,
        "can_join": not row or not row.subscription_id or state in services.ENDED_STATUSES,
    }


def _invoice_rows(row, th):
    result = services._api().invoices.list({"customer": row.customer_id, "limit": 12})
    receipts = []
    for invoice in result.data:
        item = invoice.to_dict()
        if item.get("customer") != row.customer_id:
            raise services.BillingUnavailable
        status = item.get("status")
        if status not in INVOICE_STATES or item.get("currency") not in ("usd", "thb"):
            continue
        url = item.get("hosted_invoice_url")
        if url:
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.netloc != "invoice.stripe.com" or not parts.path.startswith("/i/"):
                url = None
        amount = item["amount_paid"] if status == "paid" else item["amount_due"]
        if not isinstance(amount, int) or amount < 0:
            raise services.BillingUnavailable
        receipts.append({
            "number": item.get("number") or "—", "amount": price(amount) + " " + item["currency"].upper(),
            "status": INVOICE_STATES[status][int(th)], "url": url,
            "created": datetime.fromtimestamp(item["created"], UTC),
        })
    return receipts


def _page(request, show_invoices=False):
    row = services.subscription_for(request.user)
    th = request.LANGUAGE_CODE == "th"
    demo = bool(settings.LOCAL_DEMO and row and row.subscription_id == "local-preview"
                and request.session.get("local_demo_user") == request.user.pk)
    context = {
        **details(row, th), "row": row, "demo": demo, "customer": row and row.customer_id,
        "monthly": price(row.unit_amount) if row and row.unit_amount else "",
    }
    if show_invoices and row and row.customer_id:
        try:
            context["receipts"] = _invoice_rows(row, th)
            context["loaded"] = True
        except (services.BillingUnavailable, stripe.StripeError, AttributeError, KeyError, TypeError,
                ValueError, OverflowError, OSError):
            context["invoice_error"] = True
    return render(request, "billing_center.html", context)


@login_required
@require_GET
def billing(request):
    return _page(request)


@login_required
@require_POST
@fresh
def invoices(request):
    if limited("invoices", request.user.pk, 8, 60):
        return HttpResponse(status=429)
    return _page(request, show_invoices=True)


@login_required
@require_POST
def sync(request):
    if limited("sync-billing", request.user.pk, 3, 60):
        return HttpResponse(status=429)
    th = request.LANGUAGE_CODE == "th"
    try:
        with transaction.atomic():
            row = Subscription.objects.select_for_update().filter(user=request.user).first()
            if not row or not row.customer_id or not (row.subscription_id or row.checkout_id):
                return redirect("/account/billing/")
            services.refresh_locked(row)
    except (services.BillingUnavailable, stripe.StripeError):
        messages.error(request, "ตรวจสอบกับ Stripe ไม่สำเร็จ กรุณาลองอีกครั้ง" if th
                       else "Couldn’t reach Stripe. Your last confirmed status is shown.")
    else:
        messages.success(request, "อัปเดตสถานะจาก Stripe แล้ว" if th else "Subscription checked with Stripe.")
    return redirect("/account/billing/")
