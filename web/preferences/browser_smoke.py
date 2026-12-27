"""Optional dashboard smoke test with the project's existing Playwright setup. Every request is intercepted."""
import os
from pathlib import Path
import unittest
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


DASHBOARD = Path(__file__).resolve().parents[2] / "dashboard"


class DashboardTests(unittest.TestCase):
    def test_manual_backup(self):
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch(channel=os.getenv("CHROME_CHANNEL", "chrome"))
        self.addCleanup(browser.close)
        page = browser.new_page(locale="en-US", service_workers="block")
        page.set_default_timeout(4000)
        errors = []
        page.on("pageerror", lambda exc: errors.append(str(exc)))
        requests = []
        access = dict(enabled=True, active=True, linked=True, account="https://account.invalid/",
                      status="active", expires_at="2099-01-01T00:00:00Z")
        backup = None

        def intercept(route):
            nonlocal backup
            url = urlsplit(route.request.url)
            if url.netloc == "dashboard.invalid" and url.path == "/api":
                body = route.request.post_data_json
                if body["op"] == "list":
                    return route.fulfill(json=dict(clients=[], license=access, canLaunch=True))
                if body["op"] == "preferences":
                    requests.append(body)
                    if body["action"] == "restore":
                        return route.fulfill(json={"preferences": backup} if backup else {"problem": "empty"})
                    backup = body.get("preferences")
                    return route.fulfill(json={"ok": True})
            elif url.netloc == "dashboard.invalid":
                file = DASHBOARD / (url.path[1:] or "index.html")
                if file.parent == DASHBOARD and file.suffix in (".js", ".css", ".html"):
                    return route.fulfill(path=file)
            errors.append("Unexpected dashboard request")
            route.abort()

        page.route("**/*", intercept)
        page.add_init_script("""
            localStorage.setItem('easyafk.split.v1', JSON.stringify({
                names: ['local-only', null], sizes: [11, null], all: 7, wide: true,
            }));
            localStorage.setItem('easyafk.profiles.v1', JSON.stringify([
                {name: 'local-only', place: '1234', user: '9876'},
            ]));
        """)
        page.goto("https://dashboard.invalid/")
        page.locator("#sort").select_option("recent")
        page.locator('[data-filter="stopped"]').click()
        page.locator("#pro").click()
        page.locator("#pro-language").click()
        expect(page.locator("#preferences-save")).to_have_text("บันทึก")
        for width in (320, 390, 1280):
            page.set_viewport_size({"width": width, "height": 800})
            self.assertTrue(page.locator("#pro-dialog").evaluate("d => d.scrollWidth <= d.clientWidth"))
        page.locator("#preferences-save").click()
        page.locator("#confirm-cancel").click()
        expect(page.locator("#preferences-save")).to_be_enabled()
        self.assertEqual(requests, [])

        def perform(action, text):
            page.locator("#preferences-" + action).click()
            page.locator("#confirm-accept").click()
            expect(page.locator("#pro-preferences [role=status]")).to_contain_text(text)

        perform("save", "บันทึกข้อมูลสำรองแล้ว")
        self.assertEqual(requests, [dict(op="preferences", action="save", preferences=dict(
            language="th", sort="recent", filter="stopped", width=7, hide_list=True,
        ))])
        page.locator("#pro-language").click()
        page.locator("#pro-close").click()
        page.locator("#sort").select_option("name")
        page.locator('[data-filter="all"]').click()
        page.evaluate("""localStorage.setItem('easyafk.split.v1', JSON.stringify({
            names: ['new-local'], sizes: [9], all: null, wide: false,
        }))""")
        page.locator("#pro").click()
        perform("restore", "กู้คืนการตั้งค่าแดชบอร์ดแล้ว")
        expect(page.locator("#sort")).to_have_value("recent")
        expect(page.locator('[data-filter="stopped"]')).to_have_attribute("aria-pressed", "true")
        self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('easyafk.split.v1'))"),
                         dict(names=["new-local"], sizes=[9], all=7, wide=True))
        # Once the split view has loaded, restoration must update the live defaults too.
        page.evaluate("""() => {
            split.open();
            layout = { all: 19, sizes: [9, null], wide: false };
        }""")
        perform("restore", "กู้คืนการตั้งค่าแดชบอร์ดแล้ว")
        self.assertEqual(page.evaluate("layout"), dict(all=7, sizes=[9, None], wide=True))
        self.assertEqual(page.evaluate("JSON.parse(localStorage.getItem('easyafk.split.v1')).names"), ["new-local"])
        page.locator("#pro-language").click()
        perform("delete", "Cloud backup removed.")
        perform("restore", "No backup yet")
        self.assertEqual(requests[1:], [dict(op="preferences", action=action)
                                        for action in ("restore", "restore", "delete", "restore")])
        access.update(active=False, status="inactive")
        page.evaluate("refreshList()")
        expect(page.locator("#pro-preferences")).to_be_hidden()
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
