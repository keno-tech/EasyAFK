"""Keys are recoverable only with the server-side secret. Tokens are never recoverable."""
import base64
import hmac
import uuid

from django.conf import settings
from django.db import transaction

from .limits import digest
from .models import License


def display_key(license):
    value = f"easyafk-v1:{license.user_id}:{license.seed}".encode()
    raw = hmac.digest(settings.LICENSE_SECRET.encode(), value, "sha256")
    chars = base64.b32encode(raw).decode("ascii")[:30]
    return "EAFK-" + "-".join(chars[i:i + 5] for i in range(0, 30, 5))


@transaction.atomic
def ensure_license(user):
    seed = uuid.uuid4()
    key = display_key(License(user=user, seed=seed))
    license, _ = License.objects.get_or_create(user=user, defaults={"seed": seed, "digest": digest(key)})
    return license


@transaction.atomic
def revoke_license(user):
    license = License.objects.select_for_update().filter(user=user).first()
    if license:
        license.delete()  # Cascades to all desktop activations.


@transaction.atomic
def rotate(license):
    license.devices.all().delete()
    license.seed = uuid.uuid4()
    license.digest = digest(display_key(license))
    license.save(update_fields=["seed", "digest"])
