"""Staff access is a separate password + single-use mail challenge."""
from datetime import timedelta
from functools import wraps
import hmac
import secrets
from smtplib import SMTPException

from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.db import transaction
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods, require_POST

from accounts.limits import address, limited, private_digest
from .models import AuditEvent, StaffChallenge


STAFF_SESSION = 30 * 60
CODE_DURATION = timedelta(minutes=5)


def _eligible(user):
    return (user.is_authenticated and user.is_active and user.is_staff and user.email
            and user.has_usable_password())


def _binding(user):
    return private_digest(f"staff:{user.pk}:{user.get_session_auth_hash()}:{user.email}")


def _verified(request):
    return (_eligible(request.user)
            and request.session.get("staff_until", 0) > timezone.now().timestamp()
            and hmac.compare_digest(request.session.get("staff_binding", ""), _binding(request.user)))


def staff_required(view):
    """Require completed staff sign-in. Each view must also check its own permission."""
    @wraps(view)
    def guarded(request, *args, **kwargs):
        if not _verified(request):
            return redirect("operations:login")
        return view(request, *args, **kwargs)

    return guarded


def _form(request, error="", status=200, verify=False):
    return render(request, "operations/auth.html", {
        "error": error, "verify": verify, "signing_in": True,
    }, status=status)


def _code_digest(challenge, user, code):
    return private_digest(f"staff-code:{challenge.nonce}:{_binding(user)}:{code}")


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("password")
@sensitive_variables()
def sign_in(request):
    if _verified(request):
        return redirect("operations:index")
    if request.method == "GET":
        return _form(request)
    username = request.POST.get("username", "").strip()[:151]
    if limited("staff-login-ip", address(request), 20) or limited("staff-login", username.casefold(), 6):
        return _form(request, "Too many sign-in attempts. Try again in ten minutes.", 429)
    user = authenticate(request, username=username, password=request.POST.get("password", ""))
    if not user or not _eligible(user):
        return _form(request, "Check your staff username and password.", 400)
    code = f"{secrets.randbelow(100_000_000):08d}"
    challenge = StaffChallenge(staff=user, expires_at=timezone.now() + CODE_DURATION)
    challenge.digest = _code_digest(challenge, user, code)
    with transaction.atomic():
        User.objects.select_for_update().get(pk=user.pk)
        StaffChallenge.objects.filter(staff=user).delete()
        challenge.save()
    try:
        if send_mail(
            "EasyAFK staff sign-in",
            f"Your staff verification code is {code}. It expires in five minutes. "
            "Never share it. If you did not initiate this sign-in, notify your administrator.",
            settings.DEFAULT_FROM_EMAIL,
            [user.email],
        ) != 1:
            raise SMTPException
    except (SMTPException, OSError):
        challenge.delete()
        return _form(request, "Staff email delivery failed. Try again later.", 503)
    request.session.cycle_key()
    request.session["staff_challenge"] = str(challenge.nonce)
    return redirect("operations:verify")


@transaction.atomic
@sensitive_variables()
def _consume(nonce, code):
    step = (StaffChallenge.objects.select_for_update(of=("self",)).select_related("staff")
            .filter(nonce=nonce).first())
    if not step:
        return None
    user = step.staff
    if step.expires_at <= timezone.now() or not _eligible(user):
        step.delete()
        return None
    if not hmac.compare_digest(step.digest, _code_digest(step, user, code)):
        step.attempts += 1
        if step.attempts >= 5:
            step.delete()
            AuditEvent.objects.create(actor=user, action=AuditEvent.Action.LOCKED)
        else:
            step.save(update_fields=["attempts"])
        return None
    step.delete()
    AuditEvent.objects.create(actor=user, action=AuditEvent.Action.SIGN_IN)
    return user


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("code")
def verify(request):
    nonce = request.session.get("staff_challenge")
    if not nonce:
        return redirect("operations:login")
    if request.method == "GET":
        return _form(request, verify=True)
    if limited("staff-verify", address(request), 30):
        return _form(request, "Too many attempts. Try again in ten minutes.", 429)
    user = _consume(nonce, request.POST.get("code", "").strip())
    if not user:
        return _form(request, "The code was incorrect or expired. Try again or restart sign-in.", 400, True)
    # Never inherit a public login challenge or allow a public session to satisfy this gate.
    request.session.flush()
    login(request, user)
    request.session["staff_binding"] = _binding(user)
    request.session["staff_until"] = int(timezone.now().timestamp()) + STAFF_SESSION
    request.session.set_expiry(STAFF_SESSION)
    return redirect("operations:index")


@require_POST
@staff_required
def sign_out(request):
    AuditEvent.objects.create(actor=request.user, action=AuditEvent.Action.SIGN_OUT)
    logout(request)
    return redirect("operations:login")
