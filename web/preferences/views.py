"""A device bearer authorizes each request. Browser sessions never select the owner."""
import json
import re

from django.db import transaction
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_variables
from django.views.decorators.http import require_POST

from accounts.api import error
from accounts.limits import address, digest, limited
from accounts.models import License
from billing.services import entitlement
from .models import DashboardPreferences


FIELDS = ("language", "sort", "filter", "width", "hide_list")


def valid(values):
    return (
        isinstance(values, dict) and values.keys() == set(FIELDS)
        and values["language"] in ("en", "th")
        and values["sort"] in ("name", "game", "recent")
        and values["filter"] in ("all", "running", "stopped")
        and (values["width"] is None or type(values["width"]) is int and 4 <= values["width"] <= 24)
        and type(values["hide_list"]) is bool
    )


def unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


@csrf_exempt
@require_POST
@sensitive_variables()
def preferences(request):
    if limited("preferences", address(request), 60, 60):
        return error("rate_limited", 429)
    auth = re.fullmatch(r"Bearer ([A-Za-z0-9_-]{43})", request.headers.get("Authorization", ""))
    if not auth:
        return error("invalid_token", 401)
    if request.content_type != "application/json":
        return error("invalid_request")
    try:
        raw = request.read(513)
        if len(raw) > 512:
            raise ValueError
        body = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    except (ValueError, RecursionError):
        return error("invalid_request")
    if not isinstance(body, dict):
        return error("invalid_request")
    action = body.get("action")
    if action == "save":
        if set(body) != {"action", "preferences"} or not valid(body["preferences"]):
            return error("invalid_request")
    elif action not in ("restore", "delete") or set(body) != {"action"}:
        return error("invalid_request")

    with transaction.atomic():
        # Lock in the same order as activation/key rotation. Recheck the device under
        # its own lock in case it was unlinked while waiting for the license.
        token_digest = digest(auth[1])
        license = License.objects.select_for_update(of=("self",)).select_related("user").filter(
            devices__token_digest=token_digest
        ).first()
        if not license or not license.devices.select_for_update().filter(token_digest=token_digest).exists():
            return error("invalid_token", 401)
        if not license.user.is_active or not entitlement(license.user):
            return error("inactive", 403)

        if action == "save":
            DashboardPreferences.objects.update_or_create(license=license, defaults=body["preferences"])
        elif action == "delete":
            DashboardPreferences.objects.filter(license=license).delete()
        else:
            values = DashboardPreferences.objects.filter(license=license).values(*FIELDS).first()
            return JsonResponse({"preferences": values})
        return JsonResponse({"ok": True})
