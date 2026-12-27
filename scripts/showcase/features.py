# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.66.1", "imageio-ffmpeg==0.8.2"]
# ///
"""Record the profile and backup walkthroughs in fresh, offline dashboards."""
import json
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from record import Fixture, ORIGIN, OUT, OVERVIEW, SIZE, encode, verify

APL = "127888232241302"


class Roster(Fixture):
    def __init__(self):
        self.errors = []
        self.backup = None
        self.profiles = [
            dict(name=f"{group}_{i:02}", place="123456" if group == "Moon" else APL,
                 user=str(1000 + group_id * 10 + i))
            for group_id, group in enumerate(["Dawn", "Ember", "Frost", "Moon", "Sky"])
            for i in range(1, 11)
        ]

    def api(self, route, body):
        if body["op"] == "list":
            return route.fulfill(json=dict(
                clients=[], canLaunch=True, canSignIn=True, nativePrompt=True,
                accounts=[dict(id=p["user"], name=p["name"], expired=False) for p in self.profiles],
                license=dict(enabled=True, active=True, linked=True, status="active",
                             account="https://example.invalid/account/")
            ))
        if body["op"] == "preferences":
            if body["action"] == "save":
                self.backup = body["preferences"]
                return route.fulfill(json={"ok": True})
            if body["action"] == "restore":
                return route.fulfill(json={"preferences": self.backup})
        self.errors.append(body["op"])
        route.abort()


def profiles(page):
    page.wait_for_timeout(1600)
    search = page.locator("#search")
    search.click()
    search.press_sequentially("Moon", delay=190)
    expect(page.locator("#saved-profiles > li:visible")).to_have_count(10)
    page.wait_for_timeout(1000)
    page.locator("#pick-all").check()
    expect(page.locator("#bulk-count")).to_contain_text("10 selected")
    page.wait_for_timeout(1100)
    page.locator("#bulk-assign").click()
    page.wait_for_timeout(900)
    field = page.locator("#game-search")
    field.press_sequentially("anime pixel", delay=120)
    page.wait_for_timeout(950)
    field.press("Enter")
    page.wait_for_timeout(850)
    page.locator("#save-profile").click()
    page.wait_for_timeout(1500)
    page.locator("#confirm-accept").click()
    page.wait_for_timeout(1900)
    search.fill("")
    page.wait_for_timeout(1350)
    assert page.evaluate("savedProfiles().length === 50 && savedProfiles().every(p => p.place === '127888232241302')")


def backup(page):
    page.wait_for_timeout(1200)
    page.locator("#pro").click()
    page.wait_for_timeout(1450)
    page.locator("#pro-language").click()
    page.wait_for_timeout(1350)
    page.locator("#preferences-save").click()
    page.wait_for_timeout(1850)
    page.locator("#confirm-accept").click()
    expect(page.locator("#pro-preferences [role=status]")).to_contain_text("บันทึกข้อมูลสำรองแล้ว")
    page.wait_for_timeout(1550)
    page.locator("#pro-language").click()
    page.wait_for_timeout(1350)
    page.locator("#preferences-restore").click()
    page.wait_for_timeout(1700)
    page.locator("#confirm-accept").click()
    expect(page.locator("#pro-preferences [role=status]")).to_contain_text("กู้คืนการตั้งค่าแดชบอร์ดแล้ว")
    page.wait_for_timeout(1750)
    page.locator("#pro-close").click()
    page.wait_for_timeout(1700)


def capture(browser, scene):
    page = browser.new_page(viewport=SIZE, locale="en-GB", service_workers="block")
    page.set_default_timeout(6500)
    roster = Roster()
    page.on("pageerror", lambda exc: roster.errors.append(str(exc)))
    page.context.route("**/*", roster.route)
    page.add_init_script("localStorage.setItem('easyafk.profiles.v1', JSON.stringify("
                         + json.dumps(roster.profiles) + "));")
    page.goto(ORIGIN)
    page.locator(OVERVIEW).click()
    expect(page.locator("#count-stopped")).to_have_text("50")
    expect(page.locator("#saved-profiles > li:visible")).to_have_count(50)
    page.mouse.move(1, 1)
    page.wait_for_timeout(500)
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        if scene is backup:
            page.locator("#pro").click()
            page.wait_for_timeout(450)
        page.screenshot(path=folder / "poster.png")
        if scene is backup:
            page.locator("#pro-close").click()
        with page.screencast.start(path=folder / "raw.webm", size=SIZE, quality=99, fps=30):
            with page.screencast.show_actions(duration=500, style={
                "title": "display:none", "highlight": "display:none",
                "point": "background:#65e5c055; border:2px solid #65e5c0",
            }):
                scene(page)
        assert not roster.errors, roster.errors
        page.context.close()
        encode(folder)
        verify(browser, folder / "dashboard.webm")
        for source in ("dashboard.webm", "poster.png"):
            path = folder / source
            dest = OUT / (scene.__name__ + path.suffix)
            dest.write_bytes(path.read_bytes())
            print(dest.name, dest.stat().st_size, flush=True)


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True, parents=True)
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        for scene in (profiles, backup):
            capture(browser, scene)
        browser.close()
