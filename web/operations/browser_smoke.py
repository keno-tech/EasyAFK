"""Optional Chrome journey for the staff console. Uses only an isolated test database and test mail."""
from datetime import timedelta
import os
import re
import secrets

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core import mail
from django.utils import timezone
from playwright.sync_api import sync_playwright

from accounts.licenses import ensure_license
from accounts.models import Device
from billing.models import Subscription


class StaffJourney(StaticLiveServerTestCase):
    host = "127.0.0.1"

    def test_manager(self):
        password = secrets.token_urlsafe(32)
        staff = User.objects.create_superuser("ops_test", "staff@example.test", password)
        buyer = User.objects.create_user("buyer", "browser-review-" + "z" * 46 + "@example.test")
        Subscription.objects.create(
            user=buyer, status="active", customer_id="cus_test", subscription_id="sub_test", currency="thb",
            unit_amount=29900, expires_at=timezone.now() + timedelta(days=30),
        )
        license = ensure_license(buyer)
        Device.objects.create(license=license, name="Test PC", identity="id", token_digest="token")
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=os.getenv("CHROME_CHANNEL", "chrome"))
            page = browser.new_page(locale="en-US")
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))

            def check_layout():
                for width in (1360, 960, 768, 390, 320):
                    page.set_viewport_size({"width": width, "height": 850})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
                                    (page.url, width))

            page.goto(self.live_server_url + "/ops/")
            check_layout()
            page.fill("[name=username]", staff.username)
            page.fill("[name=password]", password)
            page.click("form.fields button")
            page.wait_for_url("**/ops/login/verify/")
            page.fill("[name=code]", re.search(r"\d{8}", mail.outbox[-1].body)[0])
            page.click("form.fields button")
            page.wait_for_url("**/ops/")
            page.locator(".overview summary").click()
            check_layout()
            page.locator("a[href='?state=thb#customers']").click()
            page.wait_for_selector("select[name=state] option[value=thb]:checked", state="attached")
            page.fill("[name=q]", "browser-review")
            page.locator("form.search button").click()
            self.assertEqual(page.locator("select[name=state]").input_value(), "thb")
            self.assertNotIn("browser-review", page.url)
            check_layout()
            page.get_by_role("link", name=buyer.email).click()
            check_layout()
            for link, reason, success in [
                ("Remove PC", "request", "No PCs linked."),
                ("Replace key", "security", "Activation instructions queued."),
            ]:
                page.get_by_role("link", name=link).click()
                check_layout()
                page.select_option("select", reason)
                page.check("input[type=checkbox]")
                page.click(".warn")
                page.wait_for_selector("text=" + success)
            page.get_by_role("link", name="Activity", exact=True).click()
            check_layout()
            page.click(".signout button")
            page.wait_for_url("**/ops/login/")
            self.assertEqual(errors, [])
            browser.close()
