from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import re
import tempfile
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.conf import settings
from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command, CommandError
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from billing.models import Subscription
from . import licenses
from .models import ActivationDay, Device, License, LoginCode
from .releases import DOWNLOADS
from .signin import username


def write_test_release(path):
    files = {}
    for name in DOWNLOADS.values():
        data = f"local test file {name}".encode()
        (path / name).write_bytes(data)
        files[name] = hashlib.sha256(data).hexdigest()
    (path / "release.json").write_text(json.dumps({"origin": settings.SITE_URL, "sha256": files}))


class LoginTests(TestCase):
    def test_support_link_returns_to_requested_page_after_email_confirmation(self):
        self.client.get("/login/", {"next": "/help/new/"})
        code = self.request_code()
        self.assertRedirects(self.client.post("/login/verify/", {"code": code}), "/help/new/")

    def test_signin_rejects_external_and_staff_destinations(self):
        for url in ("//example.test/", "/help/staff/", "/help/../ops/", "https://example.test/"):
            self.client.get("/login/", {"next": url})
            code = self.request_code()
            self.assertRedirects(self.client.post("/login/verify/", {"code": code}), "/account/")
            self.client.logout()

    def request_code(self):
        reply = self.client.post("/login/", {"email": "User@example.COM"}, HTTP_ACCEPT_LANGUAGE="th")
        self.assertRedirects(reply, "/login/verify/")
        self.assertIn("รหัส", mail.outbox[-1].subject)
        return re.search(r"\d{8}", mail.outbox[-1].body)[0]

    def test_code_only_works_in_requesting_session_and_only_once(self):
        code = self.request_code()
        self.assertNotEqual(LoginCode.objects.get().digest, code)
        self.assertFalse(User.objects.exists())
        self.assertRedirects(Client().post("/login/verify/", {"code": code}), "/login/")
        self.assertRedirects(self.client.post("/login/verify/", {"code": code}), "/account/")
        user = User.objects.get()
        self.assertEqual(user.email, "user@example.com")
        self.assertFalse(user.has_usable_password())
        self.assertFalse(LoginCode.objects.exists())
        self.client.post("/logout/")
        self.assertRedirects(self.client.post("/login/verify/", {"code": code}), "/login/")
        self.assertRedirects(self.client.post("/login/verify/", {"code": self.request_code()}), "/account/")
        self.assertEqual(User.objects.count(), 1)

    def test_attempt_limit_and_expiry(self):
        code = self.request_code()
        for _ in range(5):
            self.assertEqual(self.client.post("/login/verify/", {"code": "wrong"}).status_code, 400)
        self.assertEqual(self.client.post("/login/verify/", {"code": code}).status_code, 400)
        code = self.request_code()
        LoginCode.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.client.post("/login/verify/", {"code": code}).status_code, 400)
        self.assertFalse(User.objects.exists())
        call_command("maintain")
        self.assertFalse(LoginCode.objects.exists())

    def test_login_input_csrf_and_mail_rate(self):
        self.assertEqual(Client(enforce_csrf_checks=True).post("/login/").status_code, 403)
        self.assertEqual(self.client.post("/login/", {"email": "oops"}).status_code, 400)
        with patch("accounts.limits.time.time", return_value=1800000012):
            for _ in range(4):
                self.request_code()
            reply = self.client.post("/login/", {"email": "user@example.com"})
        self.assertEqual(reply.status_code, 429)
        self.assertEqual(len(mail.outbox), 4)

    def test_public_pages_and_language(self):
        for path in ("/", "/login/", "/terms/", "/privacy/", "/download/"):
            self.assertContains(self.client.get(path), '<html lang="en">')
            self.assertContains(self.client.get(path, HTTP_ACCEPT_LANGUAGE="th-TH"), '<html lang="th">')
        self.client.post("/language/", {"language": "th", "next": "/"})
        self.assertContains(self.client.get("/"), "เข้าสู่ระบบ")
        self.assertEqual(self.client.get("/health/").json(), {"ok": True})

    def test_downloads_require_a_confirmed_subscription_and_matching_pair(self):
        with tempfile.TemporaryDirectory() as folder, self.settings(DOWNLOAD_DIR=Path(folder)):
            write_test_release(Path(folder))
            user, plan, _ = make_plan()
            self.assertNotContains(self.client.get("/download/"), "/download/windows/")
            self.assertEqual(self.client.get("/download/windows/").status_code, 302)
            self.client.force_login(user)
            for variant, name in DOWNLOADS.items():
                path = f"/download/{variant}/"
                self.assertContains(self.client.get("/download/"), path)
                result = self.client.get(path)
                self.assertIn(name, result["Content-Disposition"])
                self.assertEqual(b"".join(result.streaming_content), (Path(folder) / name).read_bytes())
            self.assertEqual(self.client.get("/download/other/").status_code, 404)
            with self.settings(SITE_URL="https://wrong.example"):
                self.assertEqual(self.client.get("/download/windows/").status_code, 404)
            (Path(folder) / DOWNLOADS["source"]).write_bytes(b"wrong source")
            self.assertEqual(self.client.get("/download/windows/").status_code, 404)
            write_test_release(Path(folder))
            plan.status = "canceled"
            plan.save()
            self.assertRedirects(self.client.get("/download/windows/?checkout=success"), "/account/")

    def test_no_checkout_with_missing_installer(self):
        self.client.force_login(User.objects.create_user(username="ready"))
        with tempfile.TemporaryDirectory() as folder, self.settings(DOWNLOAD_DIR=Path(folder)):
            with patch("billing.services.checkout_url") as checkout:
                self.assertRedirects(self.client.post("/billing/checkout/", {"currency": "usd"}), "/account/")
                checkout.assert_not_called()


def make_plan():
    email = "subscriber@example.org"
    user = User.objects.create_user(username=username(email), email=email)
    sub = Subscription.objects.create(user=user, subscription_id="sub_fixture", status="trialing", currency="thb",
                                      unit_amount=19900, expires_at=timezone.now() + timedelta(days=1))
    license = licenses.ensure_license(user)
    return user, sub, licenses.display_key(license)


def activate(client, key, device_id=None, **extra):
    return client.post("/api/v1/activate/", {
        "key": key, "device_id": device_id or str(uuid4()), "name": "Windows PC", **extra
    }, content_type="application/json")


@override_settings(DEVICE_LIMIT=2)
class AccessTests(TestCase):
    def setUp(self):
        self.user, self.sub, self.key = make_plan()
        self.client.force_login(self.user)

    def access(self, token, action="verify"):
        return self.client.post(f"/api/v1/{action}/", {}, content_type="application/json",
                                HTTP_AUTHORIZATION="Bearer " + token)

    def test_key_hidden_until_authenticated_post_and_price_pinned(self):
        self.assertEqual(Client().post("/account/key/").status_code, 302)
        self.assertNotContains(self.client.get("/account/"), self.key)
        self.assertContains(self.client.get("/account/"), "฿199")
        response = self.client.post("/account/key/")
        self.assertContains(response, self.key)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertIn("frame-ancestors 'none'", response["Content-Security-Policy"])
        self.assertNotIn(self.key, str(License.objects.values().get()))
        with self.settings(LICENSE_SECRET="changed"):
            self.assertRedirects(self.client.post("/account/key/"), "/account/")

    def test_success_url_never_grants_and_expired_access_fails(self):
        token = activate(self.client, self.key).json()["token"]
        Subscription.objects.update(expires_at=timezone.now())
        self.assertNotContains(self.client.get("/account/?checkout=success"), "/account/key/")
        self.assertFalse(self.client.get("/account/status/").json()["ready"])
        self.assertEqual(self.client.post("/account/key/").status_code, 403)
        self.assertEqual(activate(self.client, self.key).status_code, 403)
        self.assertEqual(self.access(token).status_code, 403)
        self.assertTrue(self.access(token, "deactivate").json()["ok"])

    def test_activation_counts_and_expiry(self):
        activate(self.client, self.key)
        activate(self.client, self.key)
        self.assertEqual(activate(self.client, self.key).status_code, 409)
        row = ActivationDay.objects.get()
        self.assertEqual((row.links, row.full), (2, 1))
        ActivationDay.objects.filter(pk=row.pk).update(date=timezone.now().date() - timedelta(days=14))
        call_command("maintain")
        self.assertFalse(ActivationDay.objects.exists())

    def test_reactivation_replaces_token_without_consuming_a_slot(self):
        device_id = str(uuid4())
        first = activate(self.client, self.key.lower(), device_id).json()["token"]
        second = activate(self.client, self.key, device_id).json()["token"]
        self.assertNotEqual(first, second)
        self.assertNotIn(second, str(Device.objects.values().get()))
        self.assertEqual(self.access(first).status_code, 401)
        self.assertEqual(self.access(second).json()["status"], "trialing")
        self.assertEqual(ActivationDay.objects.get().links, 1)
        self.assertEqual(activate(self.client, self.key).status_code, 200)
        self.assertEqual(activate(self.client, self.key).status_code, 409)
        self.assertTrue(self.access(second, "deactivate").json()["ok"])
        self.assertEqual(self.access(second).status_code, 401)
        self.assertEqual(activate(self.client, self.key).status_code, 200)

    def test_replace_key_revokes_all_access(self):
        token = activate(self.client, self.key).json()["token"]
        self.assertEqual(self.client.post("/account/rotate/").status_code, 403)
        self.assertRedirects(self.client.post("/account/rotate/", {"confirm": "yes"}), "/account/")
        self.assertEqual(activate(self.client, self.key).status_code, 401)
        self.assertEqual(self.access(token).status_code, 401)
        new = licenses.display_key(License.objects.get())
        self.assertEqual(activate(self.client, new).status_code, 200)

    def test_only_owner_can_control_devices(self):
        token = activate(self.client, self.key).json()["token"]
        item = Device.objects.get()
        path = f"/account/device/{item.pk}/"
        stranger = Client()
        stranger.force_login(User.objects.create_user(username="stranger"))
        for action in ("rename", "remove"):
            self.assertEqual(stranger.post(path, {"action": action, "name": "No"}).status_code, 404)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        self.assertEqual(protected.post(path, {"action": "remove"}).status_code, 403)
        self.assertEqual(self.client.post(path, {"action": "rename", "name": "ห้องทำงาน"}).status_code, 302)
        self.assertContains(self.client.get("/account/"), "ห้องทำงาน")
        self.assertEqual(self.client.post(path, {"action": "remove"}).status_code, 302)
        self.assertEqual(self.access(token).status_code, 401)
        self.assertFalse(Device.objects.exists())

    def test_device_input_and_request_rate(self):
        self.assertEqual(activate(self.client, self.key, "not-an-id").status_code, 400)
        self.assertEqual(activate(self.client, self.key, password="extra").status_code, 400)
        self.assertEqual(self.client.post("/api/v1/verify/").status_code, 401)
        with patch("accounts.limits.time.time", return_value=1800000012):
            for _ in range(30):
                self.assertEqual(activate(self.client, "invalid").status_code, 401)
            self.assertEqual(activate(self.client, self.key).status_code, 429)
        self.assertFalse(Device.objects.exists())

    def test_notifications_retry_language_and_deduplication(self):
        self.sub.checkout_locale = "th"
        self.sub.save()
        with patch("accounts.management.commands.maintain.send_mail", side_effect=OSError):
            with self.assertRaises(CommandError):
                call_command("maintain")
        self.assertIsNone(License.objects.get().notified_at)
        self.assertEqual(License.objects.get().notice_failures, 1)
        call_command("maintain")
        self.assertEqual(mail.outbox, [])
        License.objects.update(notice_retry_at=timezone.now() - timedelta(seconds=1))
        call_command("maintain")
        self.assertEqual(License.objects.get().notice_failures, 0)
        self.assertIn("พร้อมแล้ว", mail.outbox[0].subject)
        self.assertNotIn(self.key, mail.outbox[0].body)
        self.assertIn("/download/", mail.outbox[0].body)
        self.assertIn("EasyAFKSetup.exe", mail.outbox[0].body)
        call_command("maintain")
        self.assertEqual(len(mail.outbox), 1)

    def test_preview_command_rejects_real_plans(self):
        with self.settings(DEBUG=True):
            with self.assertRaises(CommandError):
                call_command("preview_plan", self.user.email)
        self.assertEqual(Subscription.objects.get().subscription_id, "sub_fixture")


@override_settings(DEVICE_LIMIT=1)
class ParallelActivationTests(TransactionTestCase):
    def test_only_one_concurrent_installation_gets_last_slot(self):
        if connection.vendor != "postgresql":
            self.skipTest("Requires PostgreSQL row locks")
        user, _, key = make_plan()
        barrier = Barrier(2, timeout=10)

        def attempt(ip):
            try:
                barrier.wait()
                return activate(Client(REMOTE_ADDR=ip), key).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(2) as pool:
            self.assertCountEqual(pool.map(attempt, ("10.0.0.1", "10.0.0.2")), [200, 409])
        self.assertEqual(Device.objects.filter(license__user=user).count(), 1)
