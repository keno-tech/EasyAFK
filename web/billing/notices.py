"""Transactional billing mail. Only a verified Stripe refresh can enqueue it."""
from datetime import timedelta, timezone as tz
from smtplib import SMTPException
from time import monotonic

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import send_mail
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from .models import BillingNotice


Kind = BillingNotice.Kind
PHASES = {
    "trialing": Kind.TRIAL, "active": Kind.PAID, "past_due": Kind.FAILED,
    "payment_failed": Kind.FAILED, "unpaid": Kind.FAILED, "canceled": Kind.ENDED,
}


def snapshot(row):
    # Existing production accounts are baselined on upgrade. A renewal should
    # never look like the start of a brand-new paid subscription.
    phase = row.notice_phase or PHASES.get(row.status, "")
    return row.subscription_id, phase, row.cancel_at_period_end, row.expires_at


def _verified(row):
    return (
        row.last_reconciled_at and (row.customer_id or "").startswith("cus_")
        and row.subscription_id.startswith("sub_") and not row.checkout_id
    )


def record_transition(row, before):
    """Called under the subscription lock in the same transaction as licensing."""
    if not _verified(row):
        return
    now = row.last_reconciled_at
    old_id, old_phase, was_canceling, old_expiry = before
    if old_id != row.subscription_id:
        old_phase, was_canceling, old_expiry = "", False, None
    phase = PHASES.get(row.status)
    if not phase:
        # Draft and open renewal invoices can temporarily interrupt access.
        # Preserve the last confirmed state to avoid fake payment recoveries.
        return
    row.notice_phase = phase
    due = now
    deadline = now + timedelta(days=2)
    if phase in (Kind.PAID, Kind.TRIAL):
        if not row.expires_at or row.expires_at <= now:
            return
        deadline = min(deadline, row.expires_at)
        if row.cancel_at_period_end:
            if was_canceling and old_expiry == row.expires_at:
                return
            kind = Kind.CANCEL
        elif phase == Kind.TRIAL:
            kind = Kind.TRIAL
            lead = timedelta(hours=getattr(settings, "TRIAL_REMINDER_HOURS", 72))
            due, deadline = max(now, row.expires_at - lead), row.expires_at
            # Restoring auto-renewal should not repeat an already delivered warning.
            if BillingNotice.objects.filter(
                subscription=row, checkout_count=row.checkout_count, kind=kind,
                period_end=row.expires_at, sent=True,
            ).exists():
                return
        elif old_phase == Kind.FAILED:
            kind = Kind.RECOVERED
        elif old_phase in ("", Kind.TRIAL):
            kind = Kind.PAID
        else:
            return
    elif phase == Kind.FAILED and old_phase != Kind.FAILED:
        kind = Kind.FAILED
    elif phase == Kind.ENDED and old_phase and old_phase != Kind.ENDED:
        kind = Kind.ENDED
    else:
        return

    pending = BillingNotice.objects.filter(subscription=row, finished_at__isnull=True)
    if pending.filter(checkout_count=row.checkout_count, kind=kind, period_end=row.expires_at).exists():
        return  # Reconciliation never resets an SMTP retry deadline.
    pending.update(finished_at=now)
    BillingNotice.objects.create(
        subscription=row, checkout_count=row.checkout_count, kind=kind,
        period_end=row.expires_at, due_at=due, deadline=deadline,
    )


def _current(note, row, now):
    if (
        not _verified(row) or not row.user.is_active or row.checkout_count != note.checkout_count
        or note.deadline <= now or row.expires_at != note.period_end
    ):
        return False
    phase = PHASES.get(row.status)
    if note.kind == Kind.CANCEL:
        return phase in (Kind.PAID, Kind.TRIAL) and row.cancel_at_period_end
    if note.kind in (Kind.PAID, Kind.RECOVERED, Kind.TRIAL) and row.cancel_at_period_end:
        return False
    return phase == (Kind.PAID if note.kind == Kind.RECOVERED else note.kind)


def _message(note, row):
    th = row.checkout_locale == "th"
    moment = note.period_end
    end = ""
    if moment:
        if th:
            end = moment.astimezone(tz(timedelta(hours=7))).strftime("%d/%m/%Y เวลา %H:%M น. ตามเวลาไทย")
        else:
            end = moment.astimezone(tz.utc).strftime("%Y-%m-%d at %H:%M UTC")
    account = settings.SITE_URL.rstrip("/") + "/account/"
    # Currency and amount come from the original checkout, including legacy THB plans.
    cents = row.unit_amount or 0
    price = f"{row.currency.upper()} {cents // 100}.{cents % 100:02d}"
    if th:
        messages = {
            Kind.TRIAL: (
                "ช่วงทดลองใช้ EasyAFK Pro ใกล้สิ้นสุดแล้ว",
                f"ช่วงทดลองใช้ของคุณจะสิ้นสุดวันที่ {end} จากนั้นระบบจะเรียกเก็บเงิน {price} ต่อเดือนโดยอัตโนมัติ "
                "หากไม่ต้องการต่ออายุ กรุณายกเลิกในหน้าบัญชีก่อนหมดช่วงทดลองใช้",
            ),
            Kind.CANCEL: (
                "ยืนยันการยกเลิก EasyAFK Pro เมื่อสิ้นสุดรอบ",
                f"คุณยังใช้งาน EasyAFK Pro ได้ถึงวันที่ {end} ระบบจะไม่ต่ออายุอัตโนมัติ",
            ),
            Kind.FAILED: (
                "ชำระเงิน EasyAFK Pro ไม่สำเร็จ",
                "สิทธิ์ใช้งาน Pro ถูกระงับชั่วคราว กรุณาเปิดหน้าบัญชีเพื่อตรวจสอบใบแจ้งหนี้และอัปเดตวิธีชำระเงินผ่าน Stripe",
            ),
            Kind.RECOVERED: (
                "ชำระเงินสำเร็จแล้ว ใช้งาน EasyAFK Pro ได้อีกครั้ง",
                f"รอบปัจจุบันของคุณสิ้นสุดวันที่ {end} หากโปรแกรมขอคีย์ ให้ใช้คีย์ล่าสุดจากหน้าบัญชี",
            ),
            Kind.PAID: (
                "ยืนยันการชำระเงิน EasyAFK Pro",
                f"แพ็กเกจรายเดือนของคุณเริ่มแล้ว ราคา {price} ต่อเดือน รอบปัจจุบันสิ้นสุดวันที่ {end} "
                "คุณดูใบเสร็จหรือยกเลิกการต่ออายุได้ในหน้าบัญชี",
            ),
            Kind.ENDED: ("การสมัคร EasyAFK Pro สิ้นสุดแล้ว", "การสมัครของคุณสิ้นสุดแล้ว คุณตรวจสอบรายละเอียดได้ในหน้าบัญชี"),
        }
        label = "เปิดหน้าบัญชี EasyAFK"
    else:
        messages = {
            Kind.TRIAL: (
                "Your EasyAFK Pro trial is ending",
                f"Your trial ends on {end}. Your subscription will then renew automatically at {price} per month. "
                "To avoid the first charge, cancel from your account before the trial ends.",
            ),
            Kind.CANCEL: (
                "Your EasyAFK Pro cancellation is scheduled",
                f"You can use Pro until {end}. Your subscription will not renew automatically.",
            ),
            Kind.FAILED: (
                "Your EasyAFK Pro payment failed",
                "Pro access is paused. Open your account to check your invoice and update your payment method in Stripe.",
            ),
            Kind.RECOVERED: (
                "Payment confirmed and EasyAFK Pro access restored",
                f"Your current period ends on {end}. If the app asks for activation, use the latest key in your account.",
            ),
            Kind.PAID: (
                "Your paid EasyAFK Pro subscription has started",
                f"Your plan costs {price} per month. Your current period ends on {end}. "
                "You can review receipts or cancel renewal in your account.",
            ),
            Kind.ENDED: (
                "Your EasyAFK Pro subscription has ended",
                "Your subscription has ended. You can review your billing history in your account.",
            ),
        }
        label = "Open your EasyAFK account"
    subject, body = messages[note.kind]
    return subject, f"{body}\n\n{label}\n{account}"


@transaction.atomic
def _deliver(pk):
    note = (
        BillingNotice.objects.select_for_update(skip_locked=True, of=("self", "subscription"))
        .select_related("subscription__user")
        .filter(pk=pk, due_at__lte=timezone.now(), finished_at__isnull=True).first()
    )
    if note is None:
        return 0
    row = note.subscription
    now = timezone.now()
    failed = 0
    note.finished_at = now
    if _current(note, row, now):
        # Terminal subscriptions leave the recovery queue. The same confirmed
        # cancellation is final until the customer starts a new checkout.
        if note.kind != Kind.ENDED and (row.reconcile_failures or now - row.last_reconciled_at > timedelta(hours=8)):
            # Wait for the normal recovery pass instead of acting on stale Stripe data.
            note.due_at = min(note.deadline, now + timedelta(minutes=15))
            note.finished_at = None
        else:
            try:
                validate_email(row.user.email)
                subject, body = _message(note, row)
                if send_mail(subject, body, settings.DEFAULT_FROM_EMAIL, [row.user.email]) != 1:
                    raise SMTPException
                note.sent = True
            except ValidationError:
                pass  # Invalid recipients cannot be retried.
            except (SMTPException, OSError):
                failed = 1
                note.due_at = now + timedelta(minutes=min(60, 2 ** min(note.attempts, 6)))
                note.attempts += 1
                if note.due_at < note.deadline:
                    note.finished_at = None
    note.save(update_fields=["due_at", "attempts", "sent", "finished_at"])
    return failed


def deliver_due(*, limit=25, budget=20):
    """Return failed sends. Budget in seconds limits starting new attempts."""
    stop = monotonic() + budget
    now = timezone.now()
    old = BillingNotice.objects.filter(finished_at__lt=now - timedelta(days=35))
    old.filter(pk__in=list(old.values_list("pk", flat=True)[:250])).delete()
    due = BillingNotice.objects.filter(finished_at__isnull=True, due_at__lte=now).order_by("due_at", "pk")
    failures = 0
    for pk in list(due.values_list("pk", flat=True)[:limit]):
        if monotonic() >= stop:
            break
        failures += _deliver(pk)
    return failures
