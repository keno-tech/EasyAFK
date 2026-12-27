import hashlib
import hmac
import ipaddress
import time
from datetime import UTC, datetime

from django.conf import settings
from django.db import transaction

from .models import RateWindow


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def private_digest(value):
    return hmac.new(settings.SECRET_KEY.encode(), value.encode(), "sha256").hexdigest()


def address(request):
    # Opt in only behind an ingress that strips and replaces X-Real-IP.
    value = request.META.get("REMOTE_ADDR", "")
    if getattr(settings, "SECURE_PROXY_SSL_HEADER", None):
        value = request.META.get("HTTP_X_REAL_IP", value)
    try:
        ip = ipaddress.ip_address(value)
        return str(ip) if ip.version == 4 else str(ipaddress.ip_network((ip, 64), strict=False))
    except ValueError:
        return "unknown"


@transaction.atomic
def limited(scope, identity, maximum, seconds=600):
    window = int(time.time()) // seconds
    key = private_digest(f"{scope}:{window}:{identity}")
    row, _ = RateWindow.objects.select_for_update().get_or_create(
        digest=key, defaults={"expires_at": datetime.fromtimestamp((window + 1) * seconds, UTC)}
    )
    if row.attempts >= maximum:
        return True
    row.attempts += 1
    row.save(update_fields=["attempts"])
    return False
