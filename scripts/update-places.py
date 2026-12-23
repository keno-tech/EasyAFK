"""Refresh the offline game picker from Roblox's global Top Playing Now chart."""
from datetime import datetime, timezone
from html import escape
import json
import base64
from concurrent.futures import ThreadPoolExecutor
import time
from pathlib import Path
import urllib.request
import uuid

URL = "https://apis.roblox.com/explore-api/v1/get-sort-content?sortId=top-playing-now&device=all&country=all"
PAGE = Path(__file__).resolve().parents[1] / "dashboard/index.html"
START = "<!-- Roblox chart start -->"
END = "<!-- Roblox chart end -->"


def fetch(url):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=15) as response:
                return response.read()
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def thumbnail(item):
    place, url = item
    if not url.startswith("https://tr.rbxcdn.com/"):
        raise ValueError("Unexpected thumbnail source")
    data = fetch(url)
    if not data.startswith(b"\xff\xd8") or len(data) > 100_000:
        raise ValueError("Invalid JPEG thumbnail")
    return place, base64.b64encode(data).decode("ascii")


def icons(places):
    urls = {}
    for i in range(0, len(places), 40):
        ids = ",".join(map(str, places[i:i+40]))
        result = json.loads(fetch("https://thumbnails.roblox.com/v1/places/gameicons?placeIds="
                                  + ids + "&size=150x150&format=Jpeg&isCircular=false"))
        for item in result["data"]:
            if item["state"] == "Completed":
                urls[item["targetId"]] = item["imageUrl"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(pool.map(thumbnail, urls.items()))


def options(chart):
    if chart["sortId"] != "top-playing-now":
        raise ValueError("Unexpected chart")
    games = {}
    for game in chart["games"]:
        place = game["rootPlaceId"]
        name = game["name"].strip()
        if type(place) is not int or not 0 < place < 10**19 or not name:
            raise ValueError("Invalid game")
        if place in games or game.get("isSponsored"):
            continue
        games[place] = name
        if len(games) == 100:
            break
    if not games:
        raise ValueError("Empty chart")
    images = icons(list(games))
    if not images:
        raise ValueError("No game icons returned")
    date = datetime.now(timezone.utc).date()
    rows = [f'    <template id="game-catalog" data-date="{date}">']
    for place, name in games.items():
        src = f' src="data:image/jpeg;base64,{images[place]}"' if place in images else ""
        rows.append(f'      <img data-place="{place}" alt="{escape(name)}"{src}>')
    return "\n".join([*rows, "    </template>"])


def update(chart):
    page = PAGE.read_text()
    before, rest = page.split(START)
    _, after = rest.split(END)
    PAGE.write_text(before + START + '\n' + options(chart) + '\n          ' + END + after)


if __name__ == "__main__":
    with urllib.request.urlopen(URL + "&sessionId=" + str(uuid.uuid4()), timeout=20) as response:
        update(json.load(response))
