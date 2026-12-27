from datetime import timedelta
import json
from pathlib import Path
import re
import tempfile
from unittest.mock import Mock, patch

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import Client, TestCase
from django.utils import timezone

from billing import services
from billing.models import Subscription
from preferences.models import DashboardPreferences
from support.models import Ticket

from .models import AccountEvent, Device, License, LoginCode
from .releases import DOWNLOADS, open_download, release_ready
from .tests import activate, make_plan, write_test_release


class StorefrontTests(TestCase):
    def test_campaign_language_overrides_browser_and_tracks_customer_navigation(self):
        response = self.client.get("/th/", HTTP_ACCEPT_LANGUAGE="en")
        self.assertEqual(response["Content-Language"], "th")
        self.assertContains(response, '<html lang="th">')
        self.assertContains(response, 'name="next" value="/en/"')
        self.assertContains(response, "ทดลองฟรี")
        self.assertContains(self.client.get("/login/"), '<html lang="th">')
        response = self.client.get("/en/", HTTP_ACCEPT_LANGUAGE="th")
        self.assertContains(response, '<html lang="en">')
        self.assertContains(self.client.get("/help/"), '<html lang="en">')
        self.assertContains(response, 'hreflang="th"')
        self.assertContains(response, 'property="og:image"')

    def test_staging_excluded_and_public_sitemap_has_only_marketing_pages(self):
        self.assertContains(self.client.get("/robots.txt"), "Disallow: /")
        self.assertIn("noindex", self.client.get("/")["X-Robots-Tag"])
        with self.settings(PUBLIC_STOREFRONT=True, SITE_URL="https://example.test"):
            self.assertNotIn("X-Robots-Tag", self.client.get("/en/"))
            self.assertIn("noindex", self.client.get("/login/")["X-Robots-Tag"])
            self.assertContains(self.client.get("/robots.txt"), "Sitemap: https://example.test/sitemap.xml")
            sitemap = self.client.get("/sitemap.xml")
            self.assertContains(sitemap, "https://example.test/th/")
            self.assertContains(sitemap, "https://example.test/en/")
            self.assertNotContains(sitemap, "/account/")


class SecurityTests(TestCase):
    def setUp(self):
        self.user, self.plan, self.key = make_plan()
        self.client.force_login(self.user)

    def test_authentication_and_csrf(self):
        for path in ("billing/", "security/", "confirm/"):
            self.assertEqual(Client().get("/account/" + path).status_code, 302)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.user)
        for action in ("security/export/", "security/sign-out/", "security/clear/", "billing/invoices/", "billing/sync/"):
            path = "/account/" + action
            self.assertEqual(protected.get(path).status_code, 405)
            self.assertEqual(protected.post(path).status_code, 403)

    def test_sign_out_all_other_browsers_preserves_desktop_and_current_login(self):
        second = Client()
        second.force_login(self.user)
        token = activate(self.client, self.key).json()["token"]
        Client().post("/login/", {"email": self.user.email})
        self.assertTrue(LoginCode.objects.exists())
        self.assertEqual(self.client.post("/account/security/sign-out/").status_code, 403)
        self.assertEqual(second.get("/account/").status_code, 200)
        self.assertRedirects(self.client.post("/account/security/sign-out/", {"confirm": "yes"}), "/account/security/")
        self.assertFalse(LoginCode.objects.exists())
        self.assertRedirects(second.get("/account/"), "/login/?next=/account/")
        self.assertEqual(self.client.get("/account/").status_code, 200)
        self.assertEqual(self.client.post("/api/v1/verify/", HTTP_AUTHORIZATION="Bearer " + token).status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

    def test_old_sessions_require_fresh_session_bound_mail(self):
        old = self.client.session
        old["verified_at"] = 1234
        old.save()
        self.assertRedirects(self.client.post("/account/key/"), "/account/confirm/")
        self.assertRedirects(self.client.post("/account/rotate/", {"confirm": "yes"}), "/account/confirm/")
        self.assertRedirects(self.client.post("/account/security/export/"), "/account/confirm/")
        self.assertRedirects(self.client.post("/account/confirm/", {"action": "send", "email": "x@example.com"}),
                             "/account/confirm/")
        self.assertEqual(mail.outbox[-1].to, [self.user.email])
        code = re.search(r"\d{8}", mail.outbox[-1].body)[0]
        other = Client()
        other.force_login(self.user)
        self.assertEqual(other.post("/account/confirm/", {"code": code}).status_code, 400)
        self.assertRedirects(self.client.post("/account/confirm/", {"code": code}), "/account/security/")
        self.assertEqual(self.client.post("/account/confirm/", {"code": code}).status_code, 400)
        self.assertContains(self.client.post("/account/key/"), self.key)
        self.assertNotIn("recheck", self.client.session)

    def test_export_is_private_and_excludes_tokens_and_support_staff(self):
        token = activate(self.client, self.key).json()["token"]
        stranger = User.objects.create_user(username="staff", email="private@example.org", is_staff=True)
        ticket = Ticket.objects.create(owner=self.user, language="en", topic="setup", subject="Help")
        ticket.entries.create(author=stranger, body="First answer", by_staff=True)
        Ticket.objects.create(owner=stranger, topic="other", language="th", subject="Private issue")
        license = License.objects.get()
        pref = DashboardPreferences.objects.create(license=license, language="th", sort="name", filter="all",
                                                   width=8, hide_list=True)
        result = self.client.post("/account/security/export/")
        self.assertIn("attachment", result["Content-Disposition"])
        self.assertIn("no-store", result["Cache-Control"])
        payload = result.json()
        self.assertEqual(payload["display_backup"]["language"], "th")
        self.assertEqual(payload["support_tickets"][0]["messages"][0]["body"], "First answer")
        self.assertEqual(payload["computers"][0]["name"], "Windows PC")
        self.assertEqual(payload["activation_counts"][0]["links"], 1)
        for secret in (self.key, token, license.digest, str(license.seed), Device.objects.get().token_digest,
                       stranger.email, "Private issue", self.plan.subscription_id):
            self.assertNotIn(secret, result.content.decode())
        self.assertEqual(self.client.post("/account/security/clear/").status_code, 400)
        self.assertRedirects(self.client.post("/account/security/clear/", {"confirm": "yes"}), "/account/security/")
        self.assertFalse(DashboardPreferences.objects.filter(pk=pref.pk).exists())
        self.assertTrue(Device.objects.exists())

    def test_activity_retention_and_approximate_check_time(self):
        token = activate(self.client, self.key).json()["token"]
        device = Device.objects.get()
        def check():
            self.client.post("/api/v1/verify/", HTTP_AUTHORIZATION="Bearer " + token)
        check()
        self.assertEqual(device.last_check_at, Device.objects.get().last_check_at)
        Device.objects.update(last_check_at=timezone.now() - timedelta(hours=1))
        check()
        self.assertGreater(Device.objects.get().last_check_at, device.last_check_at)
        self.client.post("/account/key/")
        self.assertContains(self.client.get("/account/security/"), "Viewed the activation key")
        AccountEvent.objects.filter(kind="reveal").update(created_at=timezone.now() - timedelta(days=31))
        call_command("maintain")
        self.assertEqual(set(AccountEvent.objects.values_list("kind", flat=True)), {"login", "link"})

    def test_deletion_request_review_does_not_submit_a_ticket(self):
        self.assertContains(self.client.get("/help/new/?request=deletion"), "Account deletion request")
        self.assertFalse(Ticket.objects.exists())


class CustomerBillingTests(TestCase):
    def setUp(self):
        self.user, self.plan, _ = make_plan()
        self.plan.customer_id = "cus_owner"
        self.plan.save()
        self.client.force_login(self.user)

    @patch("billing.services._api")
    def test_receipts_use_owner_and_verified_host(self, api):
        link = "https://invoice.stripe.com/i/acct_123/item"
        def receipt(customer, url):
            item = Mock()
            item.to_dict.return_value = dict(customer=customer, status="paid", amount_paid=999, currency="usd",
                                             created=1651234567, hosted_invoice_url=url, number="INV-1")
            return item
        listing = api.return_value.invoices.list
        self.assertContains(self.client.get("/account/billing/"), "Free trial")
        listing.assert_not_called()
        listing.return_value.data = [receipt("cus_owner", link), receipt("cus_owner", "https://evil.test/i/a")]
        reply = self.client.post("/account/billing/invoices/", {"customer": "cus_other"})
        listing.assert_called_once_with({"customer": "cus_owner", "limit": 12})
        self.assertContains(reply, link)
        self.assertNotContains(reply, "evil.test")
        self.assertContains(reply, "9.99 USD")
        listing.return_value.data = [receipt("cus_other", link)]
        reply = self.client.post("/account/billing/invoices/")
        self.assertNotContains(reply, link)
        self.assertContains(reply, "Invoices are unavailable")

    @patch("billing.services.refresh_locked")
    def test_refresh_cannot_grant_access_from_posted_data(self, refresh):
        self.plan.status = "past_due"
        self.plan.save()
        url = "/account/billing/sync/"
        refresh.side_effect = services.BillingUnavailable
        self.assertRedirects(self.client.post(url, {"status": "active", "customer": "cus_other"}), "/account/billing/")
        refresh.assert_called_once_with(self.plan)
        self.assertIsNone(services.entitlement(self.user))
        self.assertContains(self.client.get("/account/billing/"), "Payment overdue")
        self.client.post(url)
        self.client.post(url)
        self.assertEqual(self.client.post(url).status_code, 429)

    def test_non_customer_and_expired_plans(self):
        self.plan.delete()
        self.assertContains(self.client.get("/account/billing/"), "No subscription")
        self.assertContains(self.client.get("/account/billing/", HTTP_ACCEPT_LANGUAGE="th"), "ยังไม่ได้สมัคร")
        Subscription.objects.create(user=self.user, status="active", expires_at=timezone.now() - timedelta(days=1))
        self.assertContains(self.client.get("/account/billing/"), "Access expired")


class ReleasePolicyTests(TestCase):
    def test_production_requires_bound_publisher_and_both_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.enterContext(self.settings(DOWNLOAD_DIR=root, DEVELOPMENT=False, CODE_SIGNING_THUMBPRINT="a" * 40))
            write_test_release(root)
            path = root / "release.json"
            record = json.loads(path.read_text())
            record["version"] = "1.6.0"
            path.write_text(json.dumps(record))
            self.assertFalse(release_ready())
            record["authenticode"] = {
                "signer_thumbprint": "a" * 40, "timestamp_thumbprint": "b" * 40,
                "installer_sha256": record["sha256"][DOWNLOADS["windows"]],
            }
            path.write_text(json.dumps(record))
            self.assertTrue(release_ready())
            for field, bad in (("signer_thumbprint", "c" * 40), ("timestamp_thumbprint", ""),
                               ("installer_sha256", "d" * 64)):
                bad_record = dict(record, authenticode=dict(record["authenticode"], **{field: bad}))
                path.write_text(json.dumps(bad_record))
                self.assertFalse(release_ready())
                self.assertIsNone(open_download("source"))
            path.write_text(json.dumps(record))
            with self.settings(CODE_SIGNING_THUMBPRINT=""):
                self.assertFalse(release_ready())
            (root / DOWNLOADS["windows"]).write_bytes(b"replaced")
            self.assertFalse(release_ready())
            self.assertIsNone(open_download("windows"))
