"""Run from web/ with uv run --locked --with playwright python -B ../scripts/test-local-saas.py.

Exercise only the disposable loopback demo. No real account, installer or game required.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
import tempfile

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "dashboard"))
import cloud_preferences
import subscription

ORIGIN = "http://127.0.0.1:8000"


def journey(browser, work, lang):
    page = browser.new_page(locale=lang, service_workers="block")
    page.set_default_timeout(9000)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda r: errors.append((r.url, r.status)) if r.status >= 400 else None)
    page.on("dialog", lambda dialog: dialog.accept())
    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(ORIGIN + "/") else route.abort())

    def check(name):
        for width in (320, 390, 768, 1024, 1360):
            page.set_viewport_size({"width": width, "height": 910})
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (lang, name, width)
            if name != "key" and os.getenv("SMOKE_SCREENSHOTS") and width in (390, 1360):
                page.screenshot(path=Path(os.environ["SMOKE_SCREENSHOTS"]) / f"{name}-{lang}-{width}.png")

    def get_key():
        page.goto(ORIGIN + "/account/")
        page.locator("form[action='/account/key/'] button").click()
        return page.locator("#key").inner_text()

    def change(action):
        page.locator(f"form[action='/preview/billing/'] button[value='{action}']").click()
        page.wait_for_url(ORIGIN + "/account/billing/")

    page.goto(ORIGIN + "/login/")
    page.locator("form[action='/preview/'] button").click()
    page.wait_for_url(ORIGIN + "/account/")
    assert page.locator("html").get_attribute("lang") == lang
    check("overview")
    manifest = json.loads((ROOT / "web/downloads/release.json").read_bytes())
    assert manifest["origin"] == ORIGIN
    package = page.request.get(ORIGIN + "/download/windows/")
    assert package.ok and sha256(package.body()).hexdigest() == manifest["sha256"]["EasyAFKSetup.exe"]
    client = subscription.Subscription(origin=ORIGIN, path=work / (lang + "-device.json"))
    key = get_key()
    assert client.activate(key)["active"]
    values = dict(language=lang, sort="name", filter="all", width=10, hide_list=False)
    assert cloud_preferences.handle(client, dict(op="preferences", action="save", preferences=values)) == {"ok": True}
    page.goto(ORIGIN + "/account/security/")
    check("security")
    with page.expect_download() as event:
        page.locator("form[action='/account/security/export/'] button").click()
    payload = event.value.path().read_text(encoding="utf-8")
    assert key not in payload and client.token not in payload
    assert json.loads(payload)["display_backup"] == values
    page.locator("form[action='/account/security/clear/'] button").click()
    assert cloud_preferences.handle(client, dict(op="preferences", action="restore")) == {"problem": "empty"}
    page.locator("form[action='/account/security/sign-out/'] button").click()
    assert client.verify()["active"]
    page.goto(ORIGIN + "/account/billing/")
    check("billing")
    change("active")
    assert client.verify()["status"] == "active"
    change("ending")
    assert client.verify()["active"]
    change("past_due")
    assert client.verify()["status"] == "invalid_token"
    assert page.request.get(ORIGIN + "/download/windows/", max_redirects=0).status == 302
    check("recovery")
    change("active")
    new = get_key()
    assert key != new and client.activate(new)["active"]
    page.goto(ORIGIN + "/account/billing/")
    change("canceled")
    assert not client.verify()["active"]
    change("trialing")
    assert not errors, errors
    page.locator(".logout").click()
    client.close()
    page.context.close()
    print(f"{lang} passed subscription, download, activation, privacy, cancellation and recovery", flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp, sync_playwright() as p:
        chrome = p.chromium.launch(channel=os.getenv("CHROME_CHANNEL", "chrome"))
        for language in ("en", "th"):
            journey(chrome, Path(temp), language)
        chrome.close()
