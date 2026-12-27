from datetime import timedelta
import re
from smtplib import SMTPException
from unittest.mock import patch

from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.management import call_command, CommandError
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from accounts import licenses
from accounts.models import ActivationDay, Device
from accounts.signin import username
from billing.models import BillingNotice, Subscription, WebhookReceipt
from .models import AuditEvent, StaffChallenge


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class StaffConsoleTests(TestCase):
    def setUp(self):
        self.staff = User.objects.create_user("staff1", "staff@example.test", "test password", is_staff=True)
        self.grant("view_customers")
        self.person = User.objects.create_user(username("buyer@example.test"), "buyer@example.test")
        self.plan = Subscription.objects.create(
            user=self.person, status="active", customer_id="cus_123", subscription_id="sub_123",
            currency="usd", unit_amount=999, expires_at=timezone.now() + timedelta(days=10),
        )
        self.license = licenses.ensure_license(self.person)
        self.license.notified_at = timezone.now()
        self.license.save()
        self.device = Device.objects.create(license=self.license, name="ห้องทำงาน", identity="private-device-id",
                                            token_digest="private-token-value")
        self.path = f"/ops/customers/{self.person.pk}/"

    def grant(self, *names):
        self.staff.user_permissions.add(*Permission.objects.filter(content_type__app_label="operations",
                                                                  codename__in=names))

    def challenge(self):
        response = self.client.post("/ops/login/", {"username": "staff1", "password": "test password"})
        self.assertRedirects(response, "/ops/login/verify/")
        self.assertEqual(mail.outbox[-1].to, [self.staff.email])
        return re.search(r"\d{8}", mail.outbox[-1].body)[0]

    def enter(self):
        self.assertRedirects(self.client.post("/ops/login/verify/", {"code": self.challenge()}), "/ops/")

    def confirm(self, path, reason="request"):
        review = self.client.get(path)
        self.assertEqual(review.status_code, 200)
        return {"reason": reason, "confirm": "yes", "confirmation": review.context["confirmation"]}

    def test_public_and_password_only_sessions_never_grant_staff_access(self):
        paths = ["/ops/", self.path, self.path + "rotate/", "/ops/audit/"]
        for user in [self.person, self.staff]:
            self.client.force_login(user)
            for path in paths:
                self.assertRedirects(self.client.get(path), "/ops/login/")
        self.assertEqual(self.client.post("/ops/login/", {"username": "staff1", "password": "wrong"}).status_code, 400)
        self.assertEqual(len(mail.outbox), 0)

    def test_real_public_email_challenge_cannot_elevate_staff(self):
        self.person.is_staff = True
        self.person.set_password("dummy")
        self.person.save()
        self.person.user_permissions.add(*self.staff.user_permissions.all())
        self.client.post("/login/", {"email": self.person.email})
        code = re.search(r"\d{8}", mail.outbox[-1].body)[0]
        self.assertEqual(self.client.post("/login/verify/", {"code": code}).status_code, 400)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.assertRedirects(self.client.get("/ops/"), "/ops/login/")

    def test_email_challenge_is_bound_to_one_browser_and_for_one_use(self):
        code = self.challenge()
        self.assertFalse(StaffChallenge.objects.filter(digest=code).exists())
        self.assertRedirects(Client().post("/ops/login/verify/", {"code": code}), "/ops/login/")
        self.assertRedirects(self.client.get("/ops/"), "/ops/login/")
        self.assertRedirects(self.client.post("/ops/login/verify/", {"code": code}), "/ops/")
        self.assertFalse(StaffChallenge.objects.exists())
        self.assertEqual(self.client.get("/ops/logout/").status_code, 405)
        self.assertRedirects(self.client.post("/ops/logout/"), "/ops/login/")
        self.assertRedirects(self.client.post("/ops/login/verify/", {"code": code}), "/ops/login/")
        self.assertEqual(list(AuditEvent.objects.values_list("action", flat=True)), ["logout", "login"])

    def test_expired_locked_and_changed_mailbox_codes_fail(self):
        code = self.challenge()
        StaffChallenge.objects.update(expires_at=timezone.now())
        self.assertEqual(self.client.post("/ops/login/verify/", {"code": code}).status_code, 400)
        code = self.challenge()
        for _ in range(5):
            self.assertEqual(self.client.post("/ops/login/verify/", {"code": "invalid"}).status_code, 400)
        self.assertFalse(StaffChallenge.objects.exists())
        self.assertEqual(AuditEvent.objects.get().action, "locked")
        self.assertEqual(self.client.post("/ops/login/verify/", {"code": code}).status_code, 400)
        code = self.challenge()
        User.objects.filter(pk=self.staff.pk).update(email="other@example.test")
        self.assertEqual(self.client.post("/ops/login/verify/", {"code": code}).status_code, 400)
        self.assertRedirects(self.client.get("/ops/"), "/ops/login/")

    def test_delivery_errors_and_password_throttling(self):
        with patch("operations.auth.send_mail", side_effect=SMTPException):
            result = self.client.post("/ops/login/", {"username": "staff1", "password": "test password"})
            self.assertEqual(result.status_code, 503)
            self.assertFalse(StaffChallenge.objects.exists())
        with patch("operations.auth.limited", return_value=True):
            self.assertEqual(self.client.post("/ops/login/", {"username": "staff1"}).status_code, 429)

    def test_staff_access_expires_and_checks_demotions(self):
        self.enter()
        session = self.client.session
        session["staff_until"] = 0
        session.save()
        self.assertRedirects(self.client.get(self.path), "/ops/login/")
        self.enter()
        User.objects.filter(pk=self.staff.pk).update(is_staff=False)
        self.assertRedirects(self.client.get(self.path), "/ops/login/")

    def test_offboarding_invalidates_access_and_does_not_touch_customers(self):
        self.enter()
        with self.assertRaises(CommandError):
            call_command("disable_operator", self.person.username)
        call_command("disable_operator", self.staff.username)
        self.staff.refresh_from_db()
        self.assertFalse(self.staff.is_active)
        self.assertFalse(self.staff.has_usable_password())
        self.assertRedirects(self.client.get("/ops/"), "/ops/login/")

    def test_read_only_access_and_customer_privacy(self):
        self.enter()
        for response in [self.client.get("/ops/"), self.client.get(self.path)]:
            self.assertContains(response, self.person.email)
            self.assertNotContains(response, licenses.display_key(self.license))
            for secret in (self.license.digest, self.device.identity, self.device.token_digest):
                self.assertNotContains(response, secret)
            self.assertIn("no-store", response["Cache-Control"])
        self.assertEqual(self.client.get("/ops/audit/").status_code, 403)
        self.assertEqual(self.client.get(f"/ops/customers/{self.staff.pk}/").status_code, 404)
        for suffix in ["rotate/", "resend/", f"unlink/{self.device.pk}/"]:
            self.assertEqual(self.client.get(self.path + suffix).status_code, 403)
            self.assertEqual(self.client.post(self.path + suffix).status_code, 403)
        self.assertTrue(Device.objects.exists())

    def test_activation_review_does_not_suspend_access(self):
        self.enter()
        day = ActivationDay.objects.create(user=self.person, date=timezone.now().date(), full=3)
        self.assertNotContains(self.client.get("/ops/?state=links"), self.person.email)
        day.full = 4
        day.save()
        self.assertContains(self.client.get("/ops/?state=links"), self.person.email)
        self.assertContains(self.client.get(self.path), "Recent activation activity")
        self.assertTrue(Device.objects.filter(pk=self.device.pk).exists())

    def test_metrics_and_search(self):
        for i, (status, currency, cents, cancel, days) in enumerate([
            ("active", "thb", 29900, False, 10),
            ("active", "thb", 29900, True, 10),
            ("trialing", "usd", 999, False, 10),
            ("active", "usd", 1099, False, -1),
            ("canceled", "thb", 29900, False, 10),
            ("past_due", "usd", 999, False, 10),
            ("active", "usd", 501, False, 1),
        ]):
            person = User.objects.create_user(f"person{i}", f"person{i}@example.test")
            Subscription.objects.create(user=person, status=status, currency=currency, unit_amount=cents,
                                        expires_at=timezone.now() + timedelta(days=days), cancel_at_period_end=cancel)
        self.enter()
        result = self.client.get("/ops/")
        self.assertEqual(result.context["metrics"], {
            "usd": "15", "thb": "299", "paid": 4, "trial": 1, "ending": 1, "canceled": 1,
        })
        self.assertEqual(result.context["page"].paginator.count, 8)
        for q in ["buyER@", "cus_123", "sub_123", str(self.person.pk)]:
            result = self.client.post("/ops/", {"q": q})
            self.assertContains(result, self.person.email)
            self.assertEqual(result.context["page"].paginator.count, 1)
        for state, count in [("trialing", 1), ("ending", 1), ("active", 4), ("due", 1), ("sync", 0)]:
            page = self.client.get("/ops/", {"state": state})
            self.assertEqual(page.context["page"].paginator.count, count)

    def test_trial_setup_is_current_membership_with_no_device_fanout(self):
        self.enter()
        now = timezone.now()
        Device.objects.create(license=self.license, name="PC 2", identity="alternate", token_digest="token2")
        self.assertEqual(self.client.get("/ops/").context["metrics"]["usd"], "9.99")
        self.plan.status = "trialing"
        self.plan.expires_at = now + timedelta(hours=72)
        self.plan.save()
        for name, hours in [("expired", -1), ("soon", 9), ("verysoon", 1), ("preview", 4), ("employee", 5)]:
            user = User.objects.create_user(name, name + "@example.test", is_staff=name == "employee")
            Subscription.objects.create(
                user=user, subscription_id="local-preview" if name == "preview" else "sub_" + name,
                status="trialing", expires_at=now + timedelta(hours=hours), cancel_at_period_end=name == "soon",
            )
            if name != "verysoon":
                licenses.ensure_license(user)
        response = self.client.get("/ops/")
        diag = response.context["diag"]
        self.assertEqual(response.context["metrics"]["trial"], 3)
        expected = {"linked": 1, "unlinked": 2, "expiring": 2, "mail": 1, "missing": 1}
        for state, count in expected.items():
            self.assertEqual(diag[state], count, state)
            self.assertContains(response, f'?state={state}#customers')
            page = self.client.get("/ops/", {"state": state}).context["page"]
            self.assertEqual(page.paginator.count, count, state)
            if state == "expiring":
                self.assertEqual([u.username for u in page], ["verysoon", "soon"])
        self.license.devices.all().delete()
        diag = self.client.get("/ops/").context["diag"]
        self.assertEqual((diag["linked"], diag["unlinked"]), (0, 3))

    @override_settings(STRIPE_SECRET_KEY="sk_test_diagnostic", STRIPE_WEBHOOK_SECRET="whsec_diagnostic",
                       STRIPE_PRICE_USD="price_diagnostic")
    def test_billing_checks_do_not_expose_configuration_or_count_terminal_deadlines(self):
        self.enter()
        now = timezone.now()
        self.plan.next_reconcile_at = now - timedelta(minutes=15)
        self.plan.last_reconciled_at = now - timedelta(hours=8)
        self.plan.reconcile_failures = 2
        self.plan.save()
        for name in ("past_due", "unpaid", "refunded", "disputed", "payment_failed", "canceled"):
            user = User.objects.create_user(name, name + "@example.test")
            Subscription.objects.create(
                user=user, status=name, customer_id="cus_" + name, subscription_id="sub_" + name,
                next_reconcile_at=now - timedelta(minutes=30 if name == "canceled" else 1),
            )
        WebhookReceipt.objects.create(event_id="evt_retained")
        WebhookReceipt.objects.update(received_at=now - timedelta(days=2))
        recent = WebhookReceipt.objects.create(event_id="evt_private")
        with patch("operations.views.release_ready", return_value=False):
            result = self.client.get("/ops/")
        diag = result.context["diag"]
        self.assertEqual(diag["webhooks"], 1)
        self.assertEqual(diag["last_webhook"], recent.received_at)
        self.assertEqual(diag["last_sync"], self.plan.last_reconciled_at)
        self.assertTrue(diag["checkout_configured"])
        self.assertContains(result, "Check release")
        for value in ("evt_private", "sk_test_diagnostic", "whsec_diagnostic", "price_diagnostic"):
            self.assertNotContains(result, value)
        for state, count in [("arrears", 2), ("overdue", 1), ("sync", 1)]:
            self.assertEqual(diag[state], count)
            self.assertEqual(self.client.get("/ops/", {"state": state}).context["page"].paginator.count, count)
        self.assertEqual(self.client.get("/ops/?state=due").context["page"].paginator.count, 5)

    def test_filtered_search_and_currency_drilldowns(self):
        self.enter()
        for name, cancel in [("archived", False), ("scheduled", True)]:
            user = User.objects.create_user(name, f"{name}@example.test")
            Subscription.objects.create(user=user, status="active", currency="thb", unit_amount=24900,
                                        expires_at=timezone.now() + timedelta(days=7), cancel_at_period_end=cancel)
        result = self.client.post("/ops/", {"q": "@example.test", "state": "thb"})
        self.assertEqual(result.context["metrics"]["thb"], "249")
        self.assertEqual([u.username for u in result.context["page"]], ["archived"])
        self.assertContains(result, "THB 249")
        self.assertNotContains(result, self.person.email)
        self.assertEqual(self.client.post("/ops/", {"state": "unexpected"}).status_code, 404)
        self.assertEqual(self.client.post("/ops/", {"state": "usd", "q": "archived"}).context["page"].paginator.count, 0)

    def test_billing_email_backlog_uses_only_due_and_unfinished_notices(self):
        self.enter()
        now = timezone.now()
        for offset, at in enumerate((now, now + timedelta(hours=1), now - timedelta(days=1))):
            plan = self.plan
            if offset:
                user = User.objects.create_user(f"notice-{offset}", f"notice{offset}@example.test")
                plan = Subscription.objects.create(user=user)
            BillingNotice.objects.create(
                subscription=plan, kind="paid", checkout_count=0, due_at=at,
                deadline=now + timedelta(days=1), finished_at=now if offset == 2 else None,
                sent=offset == 2, attempts=1 if offset == 0 else 0,
            )
        for state in ["notice", "retry"]:
            response = self.client.get("/ops/", {"state": state})
            self.assertEqual(response.context["diag"][state], 1)
            self.assertEqual([user.pk for user in response.context["page"]], [self.person.pk])
        self.assertContains(self.client.get(self.path), "Billing email")

    def test_review_rejects_missing_wrong_and_stale_confirmation(self):
        self.grant("rotate_key", "resend_instructions", "view_auditevent")
        self.enter()
        path = self.path + "rotate/"
        key = licenses.display_key(self.license)
        payload = self.confirm(path)
        for field in payload:
            self.assertEqual(self.client.post(path, {**payload, field: "bad"}).status_code, 403)
        self.assertEqual(self.client.post(self.path + "resend/", payload).status_code, 403)
        self.assertEqual(self.client.post(path).status_code, 403)
        self.assertTrue(Device.objects.exists())
        self.assertRedirects(self.client.post(path, payload), self.path)
        self.assertEqual(self.client.post(path, payload).status_code, 403)
        self.license.refresh_from_db()
        self.assertNotEqual(key, licenses.display_key(self.license))
        self.assertIsNone(self.license.notified_at)
        self.assertFalse(Device.objects.exists())
        self.assertContains(self.client.get("/ops/audit/"), "Replaced key")
        event = AuditEvent.objects.get(action="rotate")
        self.assertEqual((event.actor_id, event.customer_id, event.reason), (self.staff.pk, self.person.pk, "request"))
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.status, "active")

    def test_resend_queues_through_maintenance_and_inactive_plan_blocks_changes(self):
        self.grant("resend_instructions", "rotate_key")
        self.enter()
        path = self.path + "resend/"
        payload = self.confirm(path, "delivery")
        self.assertRedirects(self.client.post(path, payload), self.path)
        self.license.refresh_from_db()
        self.assertIsNone(self.license.notified_at)
        self.assertEqual(len(mail.outbox), 1)
        call_command("maintain")
        self.assertEqual(mail.outbox[-1].to, [self.person.email])
        self.assertNotIn(licenses.display_key(self.license), mail.outbox[-1].body)
        self.plan.expires_at = timezone.now()
        self.plan.save()
        self.assertEqual(self.client.get(self.path + "rotate/").status_code, 403)
        self.assertEqual(self.client.post(path, payload).status_code, 403)

    def test_unlink_checks_owner_and_csrf_and_is_audited(self):
        self.grant("unlink_device")
        self.enter()
        suffix = f"unlink/{self.device.pk}/"
        another = User.objects.create_user("other")
        licenses.ensure_license(another)
        self.assertEqual(self.client.get(f"/ops/customers/{another.pk}/" + suffix).status_code, 404)
        path = self.path + suffix
        payload = self.confirm(path, "device")
        client = Client(enforce_csrf_checks=True)
        client.cookies = self.client.cookies
        self.assertEqual(client.post(path, payload).status_code, 403)
        self.assertRedirects(self.client.post(path, payload), self.path)
        self.assertFalse(Device.objects.exists())
        self.assertEqual(AuditEvent.objects.get(action="unlink").device_id, self.device.pk)

    def test_create_dedicated_staff_account(self):
        with patch("operations.management.commands.create_operator.getpass", return_value="K68wx-#kAzG382D!"):
            call_command("create_operator", "newstaff", "employee@example.test", role="support")
            staff = User.objects.get(username="newstaff")
            self.assertTrue(staff.is_staff)
            self.assertFalse(staff.is_superuser)
            self.assertTrue(staff.has_perm("operations.unlink_device"))
            self.assertTrue(staff.has_perm("support.change_ticket"))
            self.assertFalse(staff.has_perm("operations.rotate_key"))
            with self.assertRaises(CommandError):
                call_command("create_operator", "newstaff", "other@example.test", role="manager")
            with self.assertRaises(CommandError):
                call_command("create_operator", "another", self.person.email)
