"""Version notices for activated Pro installations. Downloads still require a web login."""
import json
import re

from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from . import api
from .releases import release_ready


def _version():
    manifest = settings.DOWNLOAD_DIR / "release.json"
    try:
        # Suppress announcements if the operator replaces the release during validation.
        before = manifest.read_bytes()
        if not release_ready() or manifest.read_bytes() != before:
            return None
        version = json.loads(before)["version"]
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return None
    if isinstance(version, str) and re.fullmatch(r"(?:0|[1-9][0-9]{0,4})(?:\.(?:0|[1-9][0-9]{0,4})){2}", version):
        return version
    return None


@csrf_exempt
@require_POST
def check(request):
    # Apply the same rate, revocation, expiry and trial rules as a heartbeat.
    access = api.device_access(request)
    if access.status_code != 200:
        return access
    return JsonResponse({"version": _version()})
