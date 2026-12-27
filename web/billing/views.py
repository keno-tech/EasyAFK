import stripe
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from accounts.limits import limited
from accounts.releases import release_ready
from accounts.security import fresh

from . import services


EVENT_TYPES = {
    "checkout.session.completed",
    "checkout.session.expired",
    "charge.refunded",
    "refund.updated",
    "refund.failed",
    "charge.dispute.created",
    "charge.dispute.updated",
    "charge.dispute.closed",
    "charge.dispute.funds_reinstated",
    "charge.dispute.funds_withdrawn",
    "customer.subscription.created",
    "customer.subscription.updated",
    "customer.subscription.deleted",
    "customer.subscription.paused",
    "customer.subscription.resumed",
    "invoice.paid",
    "invoice.payment_failed",
    "invoice.marked_uncollectible",
    "invoice.voided",
}


def _locale(request):
    return "th" if request.LANGUAGE_CODE == "th" else "en"


def _unavailable(request):
    messages.error(
        request,
        "ระบบชำระเงินไม่พร้อมใช้งาน กรุณาลองอีกครั้งในภายหลัง"
        if _locale(request) == "th"
        else "Billing is unavailable. Please try again later.",
    )
    return redirect("/account/")


@require_POST
@login_required
def checkout(request):
    currency = request.POST.get("currency", "usd")
    if currency != "usd":
        return HttpResponse(status=400)
    if settings.CHECKOUT_PAUSED:
        return redirect("/account/")
    if limited("checkout", request.user.pk, 12, 60) or not release_ready():
        return _unavailable(request)
    try:
        return redirect(services.checkout_url(request.user, currency, _locale(request)))
    except services.AlreadySubscribed:
        messages.info(
            request,
            "บัญชีนี้มีการสมัครสมาชิกแล้ว หากเพิ่งชำระเงิน กรุณารอสักครู่แล้วรีเฟรชหน้านี้"
            if _locale(request) == "th"
            else "You already have a subscription. If you just checked out, refresh in a moment.",
        )
        return redirect("/account/")
    except (services.BillingUnavailable, stripe.StripeError):
        return _unavailable(request)


@require_POST
@login_required
@fresh
def portal(request):
    if limited("portal", request.user.pk, 12, 60):
        return _unavailable(request)
    try:
        return redirect(services.portal_url(request.user, _locale(request)))
    except (services.BillingUnavailable, stripe.StripeError):
        return _unavailable(request)


@csrf_exempt
@require_POST
def webhook(request):
    secret = settings.STRIPE_WEBHOOK_SECRET
    if not secret or not settings.STRIPE_SECRET_KEY:
        return HttpResponse(status=503)
    try:
        event = stripe.Webhook.construct_event(
            request.body, request.headers.get("Stripe-Signature"), secret
        ).to_dict()
    except (ValueError, stripe.SignatureVerificationError):
        return HttpResponse(status=400)

    live = settings.STRIPE_SECRET_KEY.startswith(("sk_live_", "rk_live_"))
    if event.get("livemode") is not live or not event.get("id"):
        return HttpResponse(status=400)
    if event.get("type") in EVENT_TYPES:
        try:
            customer = services.event_customer(event)
            if isinstance(customer, str) and customer:
                services.reconcile(event["id"], customer)
        except (services.BillingUnavailable, stripe.StripeError):
            # The transaction rolled back, including the receipt. Let Stripe retry.
            return HttpResponse(status=503)
    return HttpResponse(status=200)
