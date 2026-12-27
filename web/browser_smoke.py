"""Optional headless acceptance test. Run with uv run --with playwright python manage.py test browser_smoke."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from django.contrib.auth.models import User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core import mail
from django.db import connections
from django.test import override_settings
from django.utils import timezone
from playwright.sync_api import sync_playwright

from accounts import licenses
from accounts.tests import write_test_release
from accounts.releases import release_ready
from billing.models import Subscription


@override_settings(STRIPE_SECRET_KEY="sk_test_offline", STRIPE_WEBHOOK_SECRET="whsec_offline")
class LauncherJourney(StaticLiveServerTestCase):
    host = "127.0.0.1"

    @staticmethod
    def confirm_plan():
        # Keep synchronous ORM work off Playwright's asyncio loop.
        try:
            user = User.objects.get()
            Subscription.objects.create(user=user, status="trialing", currency="usd", unit_amount=999,
                                        expires_at=timezone.now() + timedelta(days=7), subscription_id="sub_smoke")
            licenses.ensure_license(user)
        finally:
            connections.close_all()

    def test_customer_journey(self):
        from importlib.util import module_from_spec, spec_from_file_location

        path = Path(__file__).resolve().parents[1] / "dashboard" / "subscription.py"
        spec = spec_from_file_location("desktop", path)
        desktop = module_from_spec(spec)
        spec.loader.exec_module(desktop)
        with TemporaryDirectory() as folder, sync_playwright() as playwright:
            if not release_ready():
                self.enterContext(self.settings(DOWNLOAD_DIR=Path(folder)))
                write_test_release(Path(folder))
            browser = playwright.chromium.launch(channel=os.getenv("CHROME_CHANNEL", "chrome"))
            page = browser.new_page(locale="en-US")
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("console", lambda item: errors.append(item.text) if item.type == "error" else None)
            page.on("dialog", lambda dialog: dialog.accept())
            base = self.live_server_url
            def check_playback():
                # Wait for actual media progress without unsafe-eval under the storefront CSP.
                page.locator("dialog video").evaluate("""v => new Promise((resolve, reject) => {
                    const clip = document.querySelector("dialog [aria-current]").href;
                    const timeout = setTimeout(() => reject(new Error('Video did not start')), 8000);
                    function started() {
                        if (v.currentSrc === clip && !v.paused && v.currentTime > 0) {
                            clearTimeout(timeout);
                            v.removeEventListener('timeupdate', started);
                            resolve();
                        }
                    }
                    v.addEventListener('timeupdate', started);
                    started();
                })""")

            def check_layout(name):
                for width in [1360, 390, 320]:
                    page.set_viewport_size({"width": width, "height": 860})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (name, width))
                    if os.getenv("SMOKE_SCREENSHOTS") and width != 320 and name != "key":
                        page.screenshot(path=str(Path(os.environ["SMOKE_SCREENSHOTS"]) / f"{name}-{width}.png"))
            page.goto(base + "/")
            check_layout("home")
            self.assertEqual(page.locator(".clips a").count(), 3)
            for count, cost in [(1, "$9.99"), (5, "$2.00"), (10, "$1.00"), (25, "$0.40"), (50, "$0.20")]:
                page.locator(f'.examples input[value="{count}"]').check()
                self.assertEqual(page.locator("#per-profile").inner_text(), cost)
                self.assertIn("$9.99", page.locator(".prices .amount").inner_text())
            page.locator("[data-show-profiles]").click()
            self.assertEqual(page.locator("dialog [aria-current]").get_attribute("data-clip"), "profiles")
            check_playback()
            page.locator("dialog .close-tour").click()
            page.wait_for_selector("#demo video")
            page.locator(".switch-language").click()
            page.wait_for_selector("html[lang=th]")
            self.assertIn("$9.99", page.locator(".prices .amount").inner_text())
            self.assertNotIn("฿", page.locator("main").inner_text())
            check_layout("thai")
            page.get_by_role("radio", name="Abyss").check()
            self.assertEqual(page.locator(".boss-name").all_text_contents(),
                             ["Arsenal Horror", "Siege Golem", "Owl Empress"])
            page.get_by_role("radio", name="Owl Empress").check()
            self.assertEqual(page.locator("#pick").inner_text(), "Owl Empress · Abyss")
            page.locator(".bosses :checked + .art img").evaluate("img => img.decode()")
            page.locator("[data-watch]").click()
            check_playback()
            for clip in ("profiles", "backup", "dashboard"):
                page.locator(f'dialog [data-clip="{clip}"]').click()
                check_playback()
            page.keyboard.press("Escape")
            page.wait_for_selector("#demo video")
            self.assertTrue(page.locator("#demo video").evaluate("v => v.paused"))
            page.locator(".site-tools a[href='/login/']").click()
            check_layout("login")
            page.fill("[name=email]", "subscriber@example.org")
            page.locator(".login button").click()
            page.wait_for_url(base + "/login/verify/")
            page.fill("[name=code]", re.search(r"\d{8}", mail.outbox[0].body)[0])
            page.locator(".login button").click()
            page.wait_for_url(base + "/account/")
            self.assertEqual(page.locator(".checkout [name=currency]").input_value(), "usd")
            self.assertIn("$9.99", page.locator(".checkout .amount").inner_text())
            self.assertNotIn("฿", page.locator(".checkout").inner_text())
            check_layout("checkout")
            page.goto(base + "/account/?checkout=success")
            self.assertEqual(page.locator("form[action='/account/key/']").count(), 0)
            # Stripe signature + payload handling has separate integration tests. No networked checkout here.
            with ThreadPoolExecutor(1) as pool:
                pool.submit(self.confirm_plan).result()
            page.wait_for_url(base + "/account/", timeout=10000)
            check_layout("account")
            page.locator(".account-tabs a[href='/account/billing/']").click()
            check_layout("billing")
            self.assertIn("$9.99", page.locator(".amount").inner_text())
            page.locator(".account-tabs a[href='/account/security/']").click()
            check_layout("security")
            with page.expect_download() as export:
                page.locator("form[action='/account/security/export/'] button").click()
            self.assertEqual(export.value.suggested_filename, "EasyAFK-account.json")
            self.assertIsNone(export.value.failure())
            page.goto(base + "/download/")
            with page.expect_download() as installer:
                page.locator("a[href='/download/windows/']").click()
            self.assertEqual(installer.value.suggested_filename, "EasyAFKSetup.exe")
            self.assertIsNone(installer.value.failure())
            page.goto(base + "/account/")
            page.locator("form[action='/account/key/'] button").click()
            key = page.locator("#key").inner_text()
            check_layout("key")
            page.goto(base + "/account/")
            client = desktop.Subscription(base, Path(folder) / "device.json")
            self.assertTrue(client.activate(key)["active"])
            page.locator("form[action='/account/#devices'] button").click()
            page.wait_for_selector(".machine")
            page.locator(".machine summary").click()
            page.fill("[name=name]", "ห้องทำงาน")
            page.locator("[value=rename]").click()
            page.wait_for_selector("h3:text('ห้องทำงาน')")
            check_layout("connected")
            page.locator(".switch-language").click()
            page.wait_for_selector("html[lang=en]")
            page.locator(".machine summary").click()
            check_layout("settings")
            page.locator(".plan-grid summary").click()
            page.check("[name=confirm]")
            page.locator("form[action='/account/rotate/'] button").click()
            page.wait_for_selector(".empty")
            self.assertEqual(client.verify()["status"], "invalid_token")
            client.close()
            for name in ["download", "terms", "privacy"]:
                page.goto(f"{base}/{name}/")
                check_layout(name)
            page.locator(".logout").click()
            page.wait_for_url(base + "/")
            self.assertEqual(errors, [])
            browser.close()
