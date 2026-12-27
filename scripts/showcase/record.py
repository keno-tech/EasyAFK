# /// script
# requires-python = ">=3.11"
# dependencies = ["playwright==1.66.1", "imageio-ffmpeg==0.8.2"]
# ///
"""Record the real dashboard in a disposable browser with a local, in-memory API."""
import subprocess
import tempfile
from pathlib import Path

from imageio_ffmpeg import get_ffmpeg_exe
from playwright.sync_api import sync_playwright

SCRIPTS = Path(__file__).resolve().parents[1]
DASH = SCRIPTS.parent / "dashboard"
OUT = SCRIPTS.parent / "web/static/tour"
ORIGIN = "http://dashboard.test/"
SIZE = {"width": 1296, "height": 864}
OVERVIEW = '[data-view-button="overview"]'

# Name, display picture, last banner seen by the dashboard, memory in MiB, CPU.
SLOTS = [
    ("Demo Aurora", "screens/owl-abyss", "raid", 678, 7.1),
    ("Demo Ember", "screens/arsenal-abyss", "raid", 734, 8.6),
    ("Demo Harbor", "screens/siege-abyss", "raid", 701, 7.3),
    ("Demo Indigo", "banners/raid", "raid", 712, 6.8),
    ("Demo Maple", "screens/infinite", "infinite", 654, 7.6),
    ("Demo Nova", "banners/story", "story", 690, 8.2),
]


def banner(name):
    # The detector samples (440, 0) in a 1280x720 frame. Place the original
    # unscaled banner there in memory, before the visible recording starts.
    return subprocess.check_output([
        get_ffmpeg_exe(), "-v", "error", "-i", SCRIPTS / f"banners/{name}.png",
        "-vf", "pad=1280:720:440:0", "-c:v", "png", "-f", "image2pipe", "-",
    ])


class Fixture:
    def __init__(self):
        self.clients = {}
        self.pictures = {}
        self.banners = {}
        self.inputs = []
        self.errors = []
        self.ready = False
        samples = {banner_id: banner(banner_id) for _, _, banner_id, *_ in SLOTS}
        for i, (name, picture, banner_id, ram, cpu) in enumerate(SLOTS):
            cid = f"demo-{i}"
            self.clients[cid] = dict(
                id=cid, name=name, state="in_game", place_id="127888232241302",
                fps=5, mode="cpu-render", uptime_ms=8160000 + i * 180000,
                container_kib=ram * 1024, working_kib=(ram - 32) * 1024,
                rss_kib=(ram - 47) * 1024, cpu_pct=cpu,
            )
            self.pictures[cid] = (SCRIPTS / f"{picture}.png").read_bytes()
            self.banners[cid] = samples[banner_id]

    def route(self, route):
        request = route.request
        path = request.url.removeprefix(ORIGIN) or "index.html"
        if request.url.startswith(ORIGIN) and "/" not in path:
            if path == "api" and request.method == "POST":
                return self.api(route, request.post_data_json)
            if path == "index.html" or path == "style.css" or path.endswith(".js"):
                return route.fulfill(path=DASH / path)
        self.errors.append(request.url)
        route.abort()

    def api(self, route, body):
        op = body["op"]
        if op == "list":
            return route.fulfill(json=dict(clients=list(self.clients.values()), canLaunch=True))
        if op in ("frame", "look"):
            photos = self.pictures if self.ready and op == "frame" else self.banners
            return route.fulfill(content_type="image/png", body=photos[body["id"]])
        if op == "tune":
            for cid in body["ids"]:
                self.clients[cid].update(mode=body["mode"], fps=body["fps"])
        elif op in ("send_key", "send_mouse"):
            self.inputs.append(body)
        else:
            self.errors.append(op)
            return route.abort()
        route.fulfill(json=dict(ok=True, failed=[], behind=[]))


def viewport(selector, source, center, width):
    # Keep the aspect ratio and centre only the intact rectangle in the
    # dashboard's existing, overflow-clipped picture slot.
    x, y = center
    w, h = source
    return f"""
      {selector} {{
        inset: 50% auto auto 50% !important;
        width: {w * 100 / width}% !important;
        height: auto !important;
        transform: translate({-100*x/w}%, {-100*y/h}%);
      }}
    """


def prepare(page, fixture):
    page.goto(ORIGIN)
    page.locator(OVERVIEW).click()
    page.wait_for_function("document.querySelectorAll('#tiles .shot > img:not([hidden])').length === 6")
    # 'Other mode' requires confirmation on a second read. All six tags
    # must come from the dashboard itself before switching to display frames.
    page.wait_for_function("document.querySelectorAll('#tiles .tag:not([hidden])').length === 6",
                           timeout=15000)
    assert page.locator("#tiles .tag").all_text_contents() == ["Raid boss"] * 4 + ["Infinite", "Other mode"]
    fixture.ready = True
    for cid, boss in zip(fixture.clients, ["owl-empress", "arsenal-horror", "siege-golem"]):
        fixture.clients[cid]["raid"] = dict(boss=boss, difficulty="abyss", phase="in", seen_s=18)
    boss = ((1280, 720), (357, 247), 416)
    hud = ((400, 200), (192, 100), 352)
    city = ((1280, 720), (332, 235), 320)
    styles = viewport("#stage-image", *boss)
    for i, (source, center, width) in enumerate([boss, boss, boss, hud, city, hud]):
        img = f'.tile[data-id="demo-{i}"] .shot > img'
        styles += viewport(f'body[data-view=overview] {img}', source, center, width)
        # The square rail thumbnails use a complete icon from the same banner.
        if source == hud[0]:
            center, width = ((60, 116), 30) if i == 3 else ((240, 72), 20)
        else:
            width *= 9 / 16
        styles += viewport(f'body[data-view=focus] {img}', source, center, width)
    page.add_style_tag(content=styles)
    page.evaluate("""async () => {
      await refreshList();
      await Promise.all(state.clients.map(client => fetchFrame(client.id)));
      await Promise.all([...document.querySelectorAll('#tiles .shot > img')].map(img => img.decode()));
    }""")
    page.locator('[data-view-button="focus"]').click()
    page.mouse.move(1, 1)
    page.wait_for_timeout(500)


def record(page, folder):
    page.screenshot(path=folder / "poster.png")
    page.locator(OVERVIEW).click()
    page.mouse.move(1, 1)
    page.wait_for_timeout(400)
    with page.screencast.start(path=folder / "raw.webm", size=SIZE, quality=99, fps=30):
        with page.screencast.show_actions(duration=500, style={
            "title": "display:none", "highlight": "display:none",
            "point": "background:#65e5c055; border:2px solid #65e5c0",
        }):
            page.wait_for_timeout(1600)
            page.locator('.tile[data-id="demo-0"] .tile-main').click()
            page.wait_for_timeout(2000)
            page.locator("#preset-saver").click()
            page.locator('#preset-saver[aria-pressed=true]').wait_for()
            page.wait_for_timeout(1800)
            page.locator("#preset-manual").click()
            page.locator('#stage[data-control=live]').wait_for()
            page.wait_for_timeout(1200)
            page.keyboard.down("w")
            page.wait_for_timeout(700)
            page.keyboard.up("w")
            page.wait_for_timeout(750)
            page.locator("#control").click()
            page.wait_for_timeout(1000)
            page.locator("#focus-preview").click()
            page.wait_for_timeout(1000)
            page.locator('.tile[data-id="demo-2"] .tile-main').click()
            page.wait_for_timeout(1700)
            page.locator(OVERVIEW).click()
            page.wait_for_timeout(900)


def encode(folder):
    subprocess.run([
        get_ffmpeg_exe(), "-v", "error", "-i", folder / "raw.webm", "-map_metadata", "-1",
        "-an", "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "19", "-pix_fmt", "yuv420p",
        "-row-mt", "1", "-tile-columns", "2", "-cpu-used", "4", "-g", "120",
        folder / "dashboard.webm",
    ], check=True)


def verify(browser, path):
    player = browser.new_page()
    player.goto(path.as_uri())
    player.wait_for_function("document.querySelector('video').readyState >= 2")
    duration, width, height, count = player.evaluate("""async () => {
        const video = document.querySelector("video");
        video.muted = true;
        video.playbackRate = 4;
        const ended = new Promise((resolve, reject) => {
          video.onended = resolve;
          video.onerror = () => reject(video.error.message);
          setTimeout(() => reject("Video timed out"), 15000);
        });
        await video.play();
        await ended;
        return [video.duration, video.videoWidth, video.videoHeight,
                video.getVideoPlaybackQuality().totalVideoFrames];
    }""")
    assert (width, height) == (SIZE["width"], SIZE["height"])
    assert 12 <= duration <= 24 and count > 0 and path.stat().st_size < 5000000
    print(f"Chrome played {duration:.2f}s at {width}x{height}, {count} frames")


def main():
    with tempfile.TemporaryDirectory() as work, sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        page = browser.new_page(viewport=SIZE, locale="en-GB", service_workers="block")
        page.set_default_timeout(8000)
        fixture = Fixture()
        page.on("pageerror", lambda error: fixture.errors.append(str(error)))
        page.context.route("**/*", fixture.route)
        prepare(page, fixture)
        folder = Path(work)
        record(page, folder)
        assert not fixture.errors, fixture.errors
        assert any(item["op"] == "send_key" for item in fixture.inputs)
        page.context.close()
        encode(folder)
        verify(browser, folder / "dashboard.webm")
        browser.close()
        OUT.mkdir(exist_ok=True, parents=True)
        for name in ["dashboard.webm", "poster.png"]:
            (OUT / name).write_bytes((folder / name).read_bytes())
            print(name, (OUT / name).stat().st_size)


if __name__ == "__main__":
    main()
