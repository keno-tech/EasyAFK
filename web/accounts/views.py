from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import connection, transaction
from django.http import FileResponse, Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_GET, require_POST, require_http_methods

from billing import services
from . import licenses
from .context import price
from .limits import digest
from .models import AccountEvent, Device, License
from .customer_billing import details
from .security import fresh
from .releases import DOWNLOADS, open_download, release_manifest, release_ready


@require_GET
def download(request):
    plan = services.entitlement(request.user) if request.user.is_authenticated else None
    manifest = release_manifest()
    return render(request, "download.html", {
        "plan": plan, "windows": bool(manifest), "source": bool(manifest),
        "version": manifest.get("version") if manifest and plan else "",
        "checksum": manifest["sha256"][DOWNLOADS["windows"]] if manifest and plan else "",
        "local_build": settings.DEVELOPMENT,
    })


@login_required
@require_GET
def package(request, variant):
    if not services.entitlement(request.user):
        return redirect("/account/")
    archive = open_download(variant)
    if not archive:
        raise Http404
    return FileResponse(archive, as_attachment=True)


@require_GET
def health(request):
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1")
    return JsonResponse({"ok": True})


def device_version(plan, devices):
    # Return an opaque change indicator to polling browsers, never token or key material.
    values = [(d.pk, d.activated_at, d.name) for d in devices]
    return digest(repr((plan.status, plan.expires_at, plan.cancel_at_period_end, values)))


@login_required
@require_GET
def account(request):
    subscription = services.entitlement(request.user)
    row = subscription or services.subscription_for(request.user)
    license = License.objects.filter(user=request.user).first() if subscription else None
    devices = list(license.devices.order_by("id")) if license else []
    amount = subscription.unit_amount if subscription else None
    symbol = "฿" if row and row.currency == "thb" else "$"
    return render(request, "account.html", {
        **details(row, request.LANGUAGE_CODE == "th"),
        "plan_price": symbol + price(amount) if amount else None,
        "device_version": device_version(subscription, devices) if subscription else "",
        "plan": subscription, "license": license, "devices": devices,
        "trial_used": row and row.trial_used, "customer": row and row.customer_id,
        "can_subscribe": not row or not row.subscription_id or row.status in services.ENDED_STATUSES,
        "waiting": not subscription and request.GET.get("checkout") == "success",
        "billing_ready": bool(settings.STRIPE_SECRET_KEY and settings.STRIPE_WEBHOOK_SECRET
                              and settings.STRIPE_PRICE_USD and release_ready()),
        "demo": settings.DEVELOPMENT and row and row.subscription_id == "local-preview",
    })


@login_required
@require_GET
def status(request):
    plan = services.entitlement(request.user)
    if not plan:
        return JsonResponse({"ready": False})
    devices = Device.objects.filter(license__user=request.user).order_by("id")
    return JsonResponse({"ready": True, "version": device_version(plan, devices)})


@login_required
@require_http_methods(["POST", "GET"])
@fresh
def show_key(request):
    if request.method == "GET":
        return redirect("/account/")
    if not services.entitlement(request.user):
        return HttpResponse(status=403)
    license = get_object_or_404(License, user=request.user)
    key = licenses.display_key(license)
    if digest(key) != license.digest:
        messages.error(request, "ไม่สามารถแสดงคีย์ได้ กรุณาติดต่อฝ่ายสนับสนุน" if request.LANGUAGE_CODE == "th"
                       else "Your key could not be recovered. Contact support before replacing it.")
        return redirect("/account/")
    AccountEvent.record(request.user, AccountEvent.Kind.REVEAL)
    return render(request, "key.html", {"key": key})


@login_required
@require_POST
@fresh
@transaction.atomic
def rotate_key(request):
    if not services.entitlement(request.user) or request.POST.get("confirm") != "yes":
        return HttpResponse(status=403)
    license = get_object_or_404(License.objects.select_for_update(), user=request.user)
    licenses.rotate(license)
    AccountEvent.record(request.user, AccountEvent.Kind.ROTATE)
    messages.success(request, "เปลี่ยนคีย์แล้ว กรุณาเชื่อมต่ออุปกรณ์อีกครั้ง" if request.LANGUAGE_CODE == "th"
                     else "Key replaced. Reconnect your computers with the new key.")
    return redirect("/account/")


@login_required
@require_POST
@transaction.atomic
def device(request, pk):
    action = request.POST.get("action")
    item = get_object_or_404(Device.objects.select_for_update(of=("self",)), pk=pk, license__user=request.user)
    if action == "remove":
        item.delete()
        AccountEvent.record(request.user, AccountEvent.Kind.UNLINK)
    elif action == "rename" and services.entitlement(request.user):
        name = request.POST.get("name", "").strip()
        if not name.isprintable() or not 1 <= len(name) <= 64:
            return HttpResponse(status=400)
        item.name = name
        item.save(update_fields=["name"])
    else:
        return HttpResponse(status=400)
    return redirect("/account/#devices")
