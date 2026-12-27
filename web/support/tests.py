import re
from smtplib import SMTPException
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from .forms import TicketForm
from .models import Message, Ticket


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
                   SUPPORT_EMAIL="help@example.test")
class SupportTests(TestCase):
    data = {"topic": "setup", "subject": "Private question", "body": "My build stopped near the end."}

    def setUp(self):
        self.owner = User.objects.create_user("customer", "owner@example.test")
        self.client.force_login(self.owner)
        self.staff = User.objects.create_user("support", "staff@example.test", "staff test", is_staff=True)

    def grant(self):
        self.staff.user_permissions.add(Permission.objects.get(content_type__app_label="support",
                                                              codename="change_ticket"))

    def staff_sign_in(self):
        staff = Client()
        self.assertRedirects(staff.post(reverse("operations:login"), {
            "username": self.staff.username, "password": "staff test",
        }), reverse("operations:verify"), fetch_redirect_response=False)
        code = re.search(r"\d{8}", mail.outbox.pop().body)[0]
        self.assertRedirects(staff.post(reverse("operations:verify"), {"code": code}),
                             reverse("operations:index"), fetch_redirect_response=False)
        return staff

    def create_ticket(self):
        response = self.client.post("/help/new/", self.data)
        ticket = Ticket.objects.get()
        self.url = reverse("support:ticket", args=[ticket.pk])
        self.staff_url = reverse("support:staff_ticket", args=[ticket.pk])
        self.assertRedirects(response, self.url)
        return ticket

    @override_settings(DEVICE_LIMIT=6)
    def test_public_guide_in_both_languages(self):
        self.client.logout()
        page = self.client.get("/help/")
        for text in ["Windows 10 22H2", "20 GiB", "Alt", "1–9", "Esc", "8765", "6 PCs", "Sign in for support"]:
            self.assertContains(page, text)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "th"
        page = self.client.get("/help/")
        for text in ["ศูนย์ช่วยเหลือ", "แป้นพิมพ์ลัด", "6 เครื่อง", "คำถามที่พบบ่อย"]:
            self.assertContains(page, text)

    def test_authentication_csrf_and_allowed_methods(self):
        self.create_ticket()
        anonymous = Client()
        for path in ("/help/new/", "/help/tickets/", self.url):
            for request in (anonymous.get, anonymous.post):
                self.assertRedirects(request(path), "/login/?next=" + path, fetch_redirect_response=False)
        strict = Client(enforce_csrf_checks=True)
        strict.force_login(self.owner)
        self.assertEqual(strict.post("/help/new/", self.data).status_code, 403)
        self.assertEqual(strict.post(self.url, {"action": "close"}).status_code, 403)
        self.assertEqual(self.client.post("/help/tickets/").status_code, 405)
        self.assertEqual(self.client.delete(self.url).status_code, 405)
        self.assertEqual(self.client.post(self.url, {"action": "unknown"}).status_code, 400)

    def test_other_account_cannot_read_reply_or_close_even_with_uuid(self):
        ticket = self.create_ticket()
        other = User.objects.create_user("other", "other@example.test")
        self.client.force_login(other)
        self.assertNotContains(self.client.get("/help/tickets/"), ticket.subject)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        for action in ("reply", "close"):
            self.assertEqual(self.client.post(self.url, {"action": action, "body": "X"}).status_code, 404)
        ticket.refresh_from_db()
        self.assertEqual(ticket.state, Ticket.State.OPEN)
        self.assertEqual(ticket.entries.count(), 1)

    def test_permission_alone_or_staff_session_alone_is_insufficient(self):
        self.create_ticket()
        staff = self.staff_sign_in()
        self.assertEqual(staff.get("/help/staff/").status_code, 403)
        self.assertEqual(staff.get(self.staff_url).status_code, 403)
        self.assertEqual(staff.post(self.staff_url, {"action": "close"}).status_code, 403)
        self.grant()
        self.client.force_login(self.staff)
        for path in ("/help/staff/", self.staff_url):
            self.assertRedirects(self.client.get(path), reverse("operations:login"), fetch_redirect_response=False)
        self.assertRedirects(self.client.post(self.staff_url, {"action": "close"}),
                             reverse("operations:login"), fetch_redirect_response=False)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(Ticket.objects.get().state, Ticket.State.OPEN)

    def test_lifecycle_and_private_notifications(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "th"
        self.assertContains(self.client.get("/help/new/"), "ส่งคำขอใหม่")
        with self.captureOnCommitCallbacks(execute=True):
            ticket = self.create_ticket()
            self.assertFalse(mail.outbox)
        self.assertEqual(ticket.language, "th")
        self.assertContains(self.client.get("/help/tickets/"), ticket.subject)
        self.assertEqual(mail.outbox[-1].to, [settings.SUPPORT_EMAIL])
        self.assertIn(settings.SITE_URL + self.staff_url, mail.outbox[-1].body)
        self.grant()
        staff = self.staff_sign_in()
        self.assertContains(staff.get("/help/staff/"), self.owner.email)
        self.assertContains(staff.get(self.staff_url), self.data["body"])
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(staff.post(self.staff_url, {"action": "reply", "body": "Private answer"}),
                                 self.staff_url)
        self.assertNotContains(staff.get("/help/staff/"), ticket.subject)
        self.assertContains(staff.get("/help/staff/?state=answered"), ticket.subject)
        self.assertContains(self.client.get(self.url), "Private answer")
        self.assertEqual(mail.outbox[-1].to, [self.owner.email])
        self.assertIn("ตอบกลับ", mail.outbox[-1].subject)
        self.assertIn(settings.SITE_URL + self.url, mail.outbox[-1].body)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(self.url, {
                "action": "reply", "body": "Private follow-up", "by_staff": True, "state": "closed",
            }), self.url)
        self.assertEqual(list(ticket.entries.order_by("pk").values_list("by_staff", flat=True)), [False, True, False])
        self.assertContains(staff.get("/help/staff/"), ticket.subject)
        self.assertEqual(mail.outbox[-1].to, [settings.SUPPORT_EMAIL])
        self.assertEqual(len(mail.outbox), 3)
        for message in mail.outbox:
            for private in ["Private", self.data["body"], self.owner.email, self.staff.email]:
                self.assertNotIn(private, message.subject + message.body)
        self.assertRedirects(self.client.post(self.url, {"action": "close"}), self.url)
        self.assertNotContains(self.client.get(self.url), "<textarea")
        for client, path in ((staff, self.staff_url), (self.client, self.url)):
            self.assertEqual(client.post(path, {"action": "reply", "body": "late"}).status_code, 409)
        self.assertEqual(ticket.entries.count(), 3)

    def test_staff_close_and_expiry(self):
        self.create_ticket()
        self.grant()
        staff = self.staff_sign_in()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(staff.post(self.staff_url, {"action": "close"}), self.staff_url)
        self.assertEqual(mail.outbox[-1].to, [self.owner.email])
        self.assertContains(staff.get("/help/staff/?state=closed"), self.data["subject"])
        session = staff.session
        session["staff_until"] = 0
        session.save()
        self.assertRedirects(staff.get(self.staff_url), reverse("operations:login"), fetch_redirect_response=False)

    def test_plain_text_escaping_and_customer_cannot_assign_staff(self):
        data = dict(self.data, body="<script>bad()</script>", subject="<b>test</b>",
                    by_staff=True, owner=self.staff.pk)
        response = self.client.post("/help/new/", data, follow=True)
        self.assertContains(response, "&lt;script&gt;bad()&lt;/script&gt;")
        self.assertContains(response, "&lt;b&gt;test&lt;/b&gt;")
        self.assertEqual(Ticket.objects.get().owner, self.owner)
        self.assertFalse(Message.objects.get().by_staff)

    def test_validation_and_accidental_secret_pastes(self):
        self.assertTrue(TicketForm(dict(self.data, subject="a" * 120, body="b" * 3000)).is_valid())
        for field, value in [
            ("topic", "invalid"), ("subject", " "), ("subject", "a " * 65), ("body", "a " * 1502),
            ("body", " "), ("body", "12345678"), ("subject", ".ROBLOSECURITY=test"),
            ("subject", "EAFK-AAAAA-BBBBB-CCCCC-DDDDD-EEEEE-FFFFF"), ("body", "4111 1111 1111 1111"),
            ("body", "Bearer abcdef"), ("body", "password: test"), ("body", "รหัสผ่าน=ทดสอบ"),
        ]:
            with self.subTest(value=value[:24]):
                self.assertFalse(TicketForm({**self.data, field: value}).is_valid())
        response = self.client.post("/help/new/", dict(self.data, subject="EAFK-ABCDE-12345"))
        self.assertNotContains(response, "EAFK-ABCDE", status_code=400)
        self.assertContains(response, self.data["body"], status_code=400)
        uploaded = SimpleUploadedFile("log.txt", b"test")
        self.assertEqual(self.client.post("/help/new/", dict(self.data, file=uploaded)).status_code, 400)
        self.assertFalse(Ticket.objects.exists())
        ticket = self.create_ticket()
        for value in [" ", "x" * 3001, "cookie=secret"]:
            self.assertEqual(self.client.post(self.url, {"action": "reply", "body": value}).status_code, 400)
        self.assertEqual(ticket.entries.count(), 1)

    def test_rate_limit_applies_across_tickets_and_uses_a_separate_open_budget(self):
        for _ in range(5):
            self.assertEqual(self.client.post("/help/new/", self.data).status_code, 302)
        self.assertEqual(self.client.post("/help/new/", self.data).status_code, 429)
        urls = [reverse("support:ticket", args=[row.pk]) for row in Ticket.objects.all()]
        for index in range(15):
            self.assertEqual(self.client.post(urls[index % 5], {"action": "reply", "body": "text"}).status_code, 302)
        limited = self.client.post(urls[0], {"action": "reply", "body": "Please keep this draft"})
        self.assertContains(limited, "Please keep this draft", status_code=429)
        self.assertEqual(Message.objects.count(), 20)

    def test_ip_creation_limit_spans_accounts(self):
        for i in range(4):
            self.client.force_login(User.objects.create_user(f"reader{i}"))
            for _ in range(5):
                self.assertEqual(self.client.post("/help/new/", self.data).status_code, 302)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post("/help/new/", self.data).status_code, 429)
        self.assertEqual(self.client.post("/help/new/", self.data, REMOTE_ADDR="192.0.2.9").status_code, 302)

    def test_history_defaults_to_latest_and_has_older_pages(self):
        ticket = self.create_ticket()
        Message.objects.bulk_create([Message(ticket=ticket, author=self.owner, body=f"Update {i}") for i in range(20)])
        last = self.client.get(self.url)
        self.assertContains(last, "Update 19")
        self.assertNotContains(last, self.data["body"])
        first = self.client.get(self.url + "?page=1")
        self.assertContains(first, self.data["body"])
        self.assertNotContains(first, "<textarea")

    @patch("support.notifications.send_mail", side_effect=SMTPException)
    def test_failed_delivery_preserves_ticket(self, send):
        with self.assertLogs("support.notifications", "WARNING") as logs:
            with self.captureOnCommitCallbacks(execute=True):
                self.create_ticket()
        send.assert_called_once()
        self.assertNotIn(self.data["subject"], str(logs.output))
        self.assertEqual(Message.objects.count(), 1)
