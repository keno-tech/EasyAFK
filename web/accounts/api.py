"""Cookie-free endpoints used by the desktop. Bearer secrets go only in the request headers/body."""
import json
import re
import secrets
import uuid

from django.conf import settings
from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.views.decorators.debug import sensitive_variables

from billing import services
from .limits import address, digest, limited
from .models import AccountEvent, ActivationDay, Device, License


def error(code, status=400):
    return JsonResponse({"error": code}, status=status)


def grant(subscription, **extra):
    return JsonResponse({
        "status": subscription.status, "expires_at": subscription.expires_at.isoformat(), **extra,
    })


@csrf_exempt
@require_POST
@sensitive_variables()
def activate(request):
    if limited("activate", address(request), 30):
        return error("rate_limited", 429)
    if request.content_type != "application/json" or len(request.body) > 2048:
        return error("invalid_request")
    try:
        body = json.loads(request.body)
        if set(body) != {"key", "name", "device_id"} or not all(isinstance(v, str) for v in body.values()):
            raise ValueError
        identity = digest(str(uuid.UUID(body["device_id"])))
        name = body["name"].strip()
        key = body["key"].strip().upper()
        if not name.isprintable() or not 1 <= len(name) <= 64:
            raise ValueError
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return error("invalid_request")
    if not re.fullmatch(r"EAFK(?:-[A-Z2-7]{5}){6}", key):
        return error("invalid_key", 401)
    with transaction.atomic():
        # Lock the parent, including when this is the first device for this key.
        license = License.objects.select_for_update().filter(digest=digest(key)).first()
        if not license or not license.user.is_active:
            return error("invalid_key", 401)
        subscription = services.entitlement(license.user)
        if not subscription:
            return error("inactive", 403)
        device = license.devices.select_for_update().filter(identity=identity).first()
        if device is None:
            # The license lock serializes these counters. Re-verifying the same device
            # does not count as a new link, even if a previous response was lost.
            day, _ = ActivationDay.objects.get_or_create(user_id=license.user_id, date=timezone.now().date())
            if license.devices.count() >= settings.DEVICE_LIMIT:
                day.full += 1
                day.save(update_fields=["full"])
                return error("device_limit", 409)
            day.links += 1
            day.save(update_fields=["links"])
            device = Device(license=license, identity=identity, name=name)
            AccountEvent.record(license.user, AccountEvent.Kind.LINK)
        token = secrets.token_urlsafe(32)
        device.token_digest = digest(token)
        device.activated_at = timezone.now()
        device.last_check_at = device.activated_at
        device.save()
        return grant(subscription, token=token)


@csrf_exempt
@require_POST
@sensitive_variables()
def device_access(request, deactivate=False):
    if limited("devices", address(request), 240, 60):
        return error("rate_limited", 429)
    auth = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", request.headers.get("Authorization", ""))
    if not auth:
        return error("invalid_token", 401)
    with transaction.atomic():
        device = Device.objects.select_for_update(of=("self",)).select_related("license__user").filter(
            token_digest=digest(auth[1])
        ).first()
        if device is None:
            return error("invalid_token", 401)
        if deactivate:
            AccountEvent.record(device.license.user, AccountEvent.Kind.UNLINK)
            device.delete()
            return JsonResponse({"ok": True})
        user = device.license.user
        subscription = services.entitlement(user) if user.is_active else None
        if not subscription:
            return error("inactive", 403)
        now = timezone.now()
        if device.last_check_at is None or (now - device.last_check_at).total_seconds() >= 600:
            device.last_check_at = now
            device.save(update_fields=["last_check_at"])
        return grant(subscription)
