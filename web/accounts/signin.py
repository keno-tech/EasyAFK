import hmac
import secrets
from datetime import timedelta
from smtplib import SMTPException

from django.conf import settings
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import transaction
from django.shortcuts import redirect, render
from django.urls import resolve, Resolver404
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters, sensitive_variables
from django.views.decorators.http import require_http_methods

from .limits import address, digest, limited, private_digest
from .models import LoginCode


def username(email):
    return "email-" + digest(email)


def _destination(value):
    if value in ("/account/billing/", "/account/security/", "/download/"):
        return value
    if value and value.startswith("/help/"):
        try:
            match = resolve(value)
            if match.view_name in {"support:new", "support:tickets", "support:ticket"}:
                return value
        except Resolver404:
            pass
    return "/account/"


@require_http_methods(["GET", "POST"])
@sensitive_variables()
def sign_in(request):
    destination = _destination(request.GET.get("next"))
    if request.user.is_authenticated:
        return redirect(destination)
    if request.method == "GET":
        if destination != "/account/":
            request.session["login_destination"] = destination
        else:
            request.session.pop("login_destination", None)
        return render(request, "login.html", {"local_demo": settings.LOCAL_DEMO})

    email = request.POST.get("email", "").strip().lower()
    try:
        validate_email(email)
        if len(email) > 254:
            raise ValidationError("too long")
    except ValidationError:
        return render(request, "login.html", {"issue": "invalid"}, status=400)
    issue = send_code(request, email, "challenge")
    if issue:
        return render(request, "login.html", {"issue": issue}, status=429 if issue == "limit" else 503)
    return redirect("/login/verify/")


@sensitive_variables()
def send_code(request, email, session_field):
    if limited("send-ip", address(request), 20) or limited("send-email", email, 4):
        return "limit"

    code = f"{secrets.randbelow(100_000_000):08d}"
    challenge = LoginCode(email=email, expires_at=timezone.now() + timedelta(minutes=10))
    challenge.digest = private_digest(f"{challenge.pk}:{code}")
    challenge.save()
    th = request.LANGUAGE_CODE == "th"
    subject = "รหัสเข้าสู่ระบบ EasyAFK" if th else "Your EasyAFK sign-in code"
    text = (f"รหัสเข้าสู่ระบบของคุณคือ {code}\n\nรหัสนี้ใช้ได้ 10 นาที ห้ามบอกรหัสนี้กับผู้อื่น "
            "หากคุณไม่ได้ขอรหัส กรุณาเพิกเฉยต่ออีเมลนี้" if th else
            f"Your sign-in code is {code}\n\nIt expires in 10 minutes. Never share it with anyone. "
            "If you didn’t request this code, you can ignore this email.")
    try:
        if send_mail(subject, text, settings.DEFAULT_FROM_EMAIL, [email]) != 1:
            raise SMTPException
    except (SMTPException, OSError):
        challenge.delete()
        return "email"
    previous = request.session.get(session_field)
    request.session[session_field] = str(challenge.pk)
    if previous:
        LoginCode.objects.filter(pk=previous).delete()


@transaction.atomic
@sensitive_variables()
def consume(challenge_id, code, *, current_user=None):
    challenge = LoginCode.objects.select_for_update().filter(
        pk=challenge_id, expires_at__gt=timezone.now(), attempts__lt=5
    ).first()
    if not challenge:
        return None
    if not hmac.compare_digest(challenge.digest, private_digest(f"{challenge.pk}:{code}")):
        challenge.attempts += 1
        challenge.save(update_fields=["attempts"])
        return None
    if current_user is not None:
        challenge.delete()
        return current_user if current_user.email == challenge.email and current_user.is_active else None
    user, _ = User.objects.get_or_create(
        username=username(challenge.email),
        defaults={"email": challenge.email, "password": make_password(None)},
    )
    challenge.delete()
    if user.is_active and not user.is_staff and not user.is_superuser and user.email == challenge.email:
        return user


@require_http_methods(["GET", "POST"])
@sensitive_post_parameters("code")
def verify(request):
    if request.user.is_authenticated:
        return redirect("/account/")
    challenge = request.session.get("challenge")
    if not challenge:
        return redirect("/login/")
    if request.method == "GET":
        return render(request, "login.html", {"verify": True})
    if limited("verify-login", address(request), 40):
        return render(request, "login.html", {"issue": "limit"}, status=429)
    user = consume(challenge, request.POST.get("code", "").strip())
    if not user:
        return render(request, "login.html", {"verify": True, "issue": "code"}, status=400)
    request.session.pop("challenge")
    destination = _destination(request.session.pop("login_destination", None))
    login(request, user)
    return redirect(destination)
