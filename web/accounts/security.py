"""Self-service controls for passwordless subscribers."""
from datetime import timedelta
from functools import wraps

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from billing.models import Subscription
from preferences.models import DashboardPreferences
from support.models import Ticket

from .limits import address, limited
from .models import AccountEvent, ActivationDay, Device, LoginCode
from .signin import consume, send_code


THAI = {
    "login": "เข้าสู่ระบบ",
    "sign_out": "ออกจากระบบในเบราว์เซอร์อื่น",
    "link": "เชื่อมต่อพีซี",
    "unlink": "นำพีซีออก",
    "reveal": "แสดงคีย์เปิดใช้งาน",
    "rotate": "เปลี่ยนคีย์เปิดใช้งาน",
    "export": "ดาวน์โหลดข้อมูลบัญชี",
    "clear": "ลบข้อมูลสำรองการตั้งค่า",
}


def recently_verified(request):
    if settings.LOCAL_DEMO and request.session.get("local_demo_user") == request.user.pk:
        return True
    return 0 <= timezone.now().timestamp() - request.session.get("verified_at", 0) < 900


def fresh(view):
    """After re-verifying, return to a safe page. Never replay a submitted operation."""
    @wraps(view)
    def guard(request, *args, **kwargs):
        if request.user.is_staff or request.user.is_superuser:
            return HttpResponse(status=403)
        if not recently_verified(request):
            if request.path.startswith("/account/security/"):
                destination = "/account/security/"
            elif request.path.startswith(("/account/billing/", "/billing/")):
                destination = "/account/billing/"
            else:
                destination = "/account/"
            request.session["verify_destination"] = destination
            return redirect("/account/confirm/")
        return view(request, *args, **kwargs)
    return guard


@login_required
@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("code")
def confirm(request):
    if request.user.is_staff or request.user.is_superuser:
        return HttpResponse(status=403)
    issue = None
    if request.method == "POST":
        if request.POST.get("action") == "send":
            issue = send_code(request, request.user.email, "recheck")
            if not issue:
                return redirect("/account/confirm/")
        elif limited("verify-login", address(request), 40):
            issue = "limit"
        elif request.session.get("recheck") and consume(
            request.session["recheck"], request.POST.get("code", "").strip(), current_user=request.user
        ):
            request.session.pop("recheck")
            request.session.cycle_key()
            request.session["verified_at"] = int(timezone.now().timestamp())
            messages.success(request, "ยืนยันแล้ว กรุณาเลือกสิ่งที่ต้องการทำอีกครั้ง" if request.LANGUAGE_CODE == "th"
                             else "Email verified. Choose the action again to continue.")
            destination = request.session.pop("verify_destination", "")
            return redirect(destination if destination in ("/account/", "/account/billing/") else "/account/security/")
        else:
            issue = "code"
    return render(request, "confirm_account.html", {"issued": bool(request.session.get("recheck")), "issue": issue},
                  status={"limit": 429, "email": 503, "code": 400}.get(issue, 200))


@login_required
@require_GET
def security(request):
    rows = AccountEvent.objects.filter(
        user=request.user, created_at__gte=timezone.now() - timedelta(days=30)
    )[:20]
    for entry in rows:
        entry.label = THAI[entry.kind] if request.LANGUAGE_CODE == "th" else entry.get_kind_display()
    backup = DashboardPreferences.objects.filter(license__user=request.user).exists()
    return render(request, "security.html", {"events": rows, "has_backup": backup,
                                             "verified": recently_verified(request)})


@login_required
@require_POST
@fresh
@transaction.atomic
def sign_out_others(request):
    owner = User.objects.select_for_update().get(pk=request.user.pk)
    if (request.POST.get("confirm") != "yes" or owner.is_staff or owner.is_superuser
            or owner.has_usable_password() or not owner.is_active):
        return HttpResponse(status=403)
    # Django's session auth hash is based on the password field. Regenerate its
    # random unusable value, then preserve only this browser's authentication.
    owner.set_unusable_password()
    owner.save(update_fields=["password"])
    update_session_auth_hash(request, owner)
    LoginCode.objects.filter(email=owner.email).delete()
    request.session.pop("recheck", None)
    AccountEvent.record(owner, AccountEvent.Kind.SIGN_OUT)
    messages.success(request, "ออกจากระบบในเบราว์เซอร์อื่นแล้ว" if request.LANGUAGE_CODE == "th"
                     else "Other browsers have been signed out.")
    return redirect("/account/security/")


@login_required
@require_POST
@fresh
@transaction.atomic
def clear_backup(request):
    if request.POST.get("confirm") != "yes":
        return HttpResponse(status=400)
    removed, _ = DashboardPreferences.objects.filter(license__user=request.user).delete()
    if removed:
        AccountEvent.record(request.user, AccountEvent.Kind.CLEAR)
    messages.success(request, "ลบข้อมูลสำรองบนคลาวด์แล้ว" if request.LANGUAGE_CODE == "th"
                     else "The cloud backup has been removed.")
    return redirect("/account/security/")


@login_required
@require_POST
@fresh
def export(request):
    user = request.user
    if limited("export", user.pk, 4, 3600):
        return HttpResponse(status=429)
    # Explicit allowlists. No session/token material, raw payment references,
    # internal support notes, staff identities or other users' data.
    now = timezone.now()
    tickets = [
        dict(reference=t.reference, subject=t.subject, topic=t.topic, state=t.state,
             created_at=t.created_at, messages=[
                 dict(by_support=m.by_staff, sent_at=m.created_at, body=m.body)
                 for m in t.entries.all()
             ])
        for t in Ticket.objects.filter(owner=user).prefetch_related("entries").order_by("created_at")
    ]
    data = {
        "exported_at": now, "email": user.email, "joined_at": user.date_joined,
        "subscription": Subscription.objects.filter(user=user).values(
            "status", "trial_used", "currency", "unit_amount", "expires_at",
            "cancel_at_period_end", "checkout_locale"
        ).first(),
        "computers": list(Device.objects.filter(license__user=user).values("name", "activated_at", "last_check_at")),
        "display_backup": DashboardPreferences.objects.filter(license__user=user).values(
            "language", "width", "hide_list", "filter", "sort"
        ).first(),
        "activity": list(AccountEvent.objects.filter(
            user=user, created_at__gte=now - timedelta(days=30)
        ).values("kind", "created_at")),
        "activation_counts": list(ActivationDay.objects.filter(
            user=user, date__gte=now.date() - timedelta(days=13)
        ).values("date", "links", "full")),
        "support_tickets": tickets,
    }
    response = JsonResponse(data, json_dumps_params={"ensure_ascii": False, "indent": 2})
    response["Content-Disposition"] = 'attachment; filename="EasyAFK-account.json"'
    AccountEvent.record(user, AccountEvent.Kind.EXPORT)
    return response
