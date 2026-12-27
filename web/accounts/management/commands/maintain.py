"""Run every minute to deliver new subscription notices and clean up transient data."""
from datetime import timedelta
from smtplib import SMTPException
from time import monotonic

from django.conf import settings
from django.contrib.sessions.models import Session
from django.core.mail import send_mail
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import AccountEvent, ActivationDay, License, LoginCode, RateWindow
from operations.models import StaffChallenge
from billing import services
from billing.models import WebhookReceipt
from billing.notices import deliver_due


@transaction.atomic
def notify(pk):
    license = License.objects.select_for_update(skip_locked=True, of=("self",)).select_related("user").filter(
        pk=pk, notified_at__isnull=True
    ).first()
    if not license or not license.user.is_active or (license.notice_retry_at and license.notice_retry_at > timezone.now()):
        return 0
    plan = services.entitlement(license.user)
    if not plan or plan.subscription_id == "local-preview":
        return 0
    account = settings.SITE_URL + "/account/"
    download = settings.SITE_URL + "/download/"
    if plan.checkout_locale == "th":
        subject = "คีย์ EasyAFK Pro ของคุณพร้อมแล้ว"
        body = (f"ดาวน์โหลด EasyAFK Pro สำหรับ Windows ได้ที่ {download}\n\n"
                f"เข้าสู่ระบบแล้วเลือก แสดงคีย์ ที่ {account}\n"
                "เปิด EasyAFKSetup.exe เมื่อติดตั้งเสร็จแล้ว ให้วางคีย์ในแดชบอร์ด EasyAFK\n\n"
                "คุณจัดการการสมัครและยกเลิกได้จากหน้าบัญชี")
    else:
        subject = "Your EasyAFK Pro key is ready"
        body = (f"Download EasyAFK Pro for Windows at {download}\n\n"
                f"Sign in and choose Show key at {account}\n"
                "Run EasyAFKSetup.exe. After installation, paste your key into the EasyAFK dashboard.\n\n"
                "You can manage or cancel your subscription on the account page.")
    try:
        if send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [license.user.email]) != 1:
            raise SMTPException
    except (SMTPException, OSError):
        delay = min(60, 2 ** min(license.notice_failures, 6))
        license.notice_retry_at = timezone.now() + timedelta(minutes=delay)
        license.notice_failures = min(license.notice_failures + 1, 32767)
        license.save(update_fields=["notice_retry_at", "notice_failures"])
        return 1
    license.notified_at = timezone.now()
    license.notice_retry_at = None
    license.notice_failures = 0
    license.save(update_fields=["notified_at", "notice_retry_at", "notice_failures"])
    return 0


class Command(BaseCommand):
    help = "Send EasyAFK download and activation instructions and expire transient data."

    def handle(self, **options):
        now = timezone.now()
        LoginCode.objects.filter(expires_at__lte=now).delete()
        StaffChallenge.objects.filter(expires_at__lte=now).delete()
        ActivationDay.objects.filter(date__lt=now.date() - timedelta(days=13)).delete()
        AccountEvent.objects.filter(created_at__lt=now - timedelta(days=30)).delete()
        RateWindow.objects.filter(expires_at__lte=now).delete()
        Session.objects.filter(expire_date__lte=now).delete()
        WebhookReceipt.objects.filter(received_at__lt=now - timedelta(days=35)).delete()
        failures = deliver_due()
        # Leave time for reconciliation even during a provider outage. Park failures
        # behind other eligible rows so one bad recipient cannot block the queue.
        stop = monotonic() + 15
        pending = License.objects.filter(
            Q(notice_retry_at__isnull=True) | Q(notice_retry_at__lte=now),
            notified_at__isnull=True, user__is_active=True, user__subscription__expires_at__gt=now,
            user__subscription__status__in=services.GRANT_STATUSES,
        ).exclude(user__subscription__subscription_id="local-preview").order_by(
            F("notice_retry_at").asc(nulls_last=True), "pk"
        )
        for pk in list(pending.values_list("id", flat=True)[:25]):
            if monotonic() >= stop:
                break
            failures += notify(pk)
        if failures:
            raise CommandError(f"Delivery failed for {failures} notifications. Retries scheduled.")
