"""Optional Chrome check. See support/README.md for the isolated test command."""
import os
import re

from django.conf import settings
from django.contrib.auth.models import Permission, User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core import mail
from playwright.sync_api import sync_playwright


class SupportJourney(StaticLiveServerTestCase):
    host = "127.0.0.1"

    def test_guide_and_conversation(self):
        self.client.force_login(User.objects.create_user("reader", "test@example.test"))
        agent = User.objects.create_user("agent", "support@example.test", "demo", is_staff=True)
        agent.user_permissions.add(Permission.objects.get(content_type__app_label="support", codename="change_ticket"))
        base = self.live_server_url
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(channel=os.getenv("CHROME_CHANNEL", "chrome"))
            page = browser.new_page()
            page.set_default_timeout(5000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.context.add_cookies([{
                "name": settings.SESSION_COOKIE_NAME,
                "value": self.client.cookies[settings.SESSION_COOKIE_NAME].value,
                "url": base,
            }])

            def check_widths():
                for width in (1360, 390, 320):
                    page.set_viewport_size({"width": width, "height": 840})
                    self.assertTrue(page.evaluate("document.documentElement.scrollWidth <= innerWidth"),
                                    (page.url, width))

            for lang in ("en", "th"):
                page.context.add_cookies([{"name": settings.LANGUAGE_COOKIE_NAME, "value": lang, "url": base}])
                page.goto(base + "/help/")
                page.wait_for_selector(f"html[lang={lang}]")
                check_widths()
                search = page.locator(".help-search input")
                search.fill("8765")
                self.assertTrue(page.locator("#setup").is_visible())
                self.assertFalse(page.locator("#shortcuts").is_visible())
                search.fill("zzzz-no-such-topic")
                page.locator(".help-empty button").click()
                self.assertTrue(page.locator("#shortcuts").is_visible())
                page.locator(".help-contact a[href='/help/new/']").click()
                check_widths()
                page.select_option("[name=topic]", "setup")
                page.fill("[name=subject]", "Setup in Windows 11 " * 5)
                page.fill("#help-body", "Describe the problem here. " * 8)
                page.locator(".help-form button").click()
                page.wait_for_selector(".help-thread")
                check_widths()
                page.fill("#help-body", "เพิ่มรายละเอียด")
                page.click("button[value=reply]")
                page.wait_for_selector(".help-message:nth-child(2)")
                page.click(".help-close summary")
                page.click("button[value=close]")
                page.wait_for_selector(".help-end")
                page.click(".help-back")
                page.wait_for_selector(".help-row")
                check_widths()

            page.goto(base + "/ops/login/")
            page.fill("input[name=username]", agent.username)
            page.fill("input[name=password]", "demo")
            page.locator("form:has(input[name=password]) button").first.click()
            page.wait_for_selector("input[name=code]")
            page.fill("input[name=code]", re.search(r"\d{8}", mail.outbox[-1].body)[0])
            page.locator("form:has(input[name=code]) button").first.click()
            page.wait_for_url(base + "/help/staff/")
            page.locator(".help-tabs a[href='?state=closed']").click()
            page.wait_for_selector(".help-row")
            check_widths()
            page.locator(".help-row").first.click()
            page.wait_for_selector(".help-end")
            check_widths()
            self.assertEqual(errors, [])
            browser.close()
