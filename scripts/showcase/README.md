# Record the EasyAFK dashboard tour

Run these commands from the repository root with Chrome and uv installed.
The first command installs Playwright's recorder in its browser cache.

```sh
uv run --no-project --with playwright==1.66.1 playwright install ffmpeg
uv run --no-project scripts/showcase/record.py
```

uv provides Playwright and a standalone FFmpeg binary in a temporary script
environment. The first run may download those packages. The script writes
`web/static/tour/dashboard.webm` and `web/static/tour/poster.png` after Chrome
plays the encoded file through to the end. The silent VP9 recording and its
poster use a 1296 × 864 viewport. The exact duration and clock readings vary.

## What the recording shows

Playwright loads the repository's dashboard HTML, CSS and JavaScript in a
fresh headless Chrome context. It intercepts all page requests, serving local
files and an in-memory API for six fictional clients. No dashboard server,
game client, account or subscription is used. The controls operate on the
fixture, including the W key press. The names, resource readings and raid
preferences are examples. The recorded on-screen frame counter reflects
delivery of static images to the browser.

Before recording, the fixture puts the original raid, infinite and story
banners at their expected coordinates in temporary frames. The dashboard's
own mode detector must identify all six clients. The fixture then serves
saved Anime Pixel Legends pictures from `scripts/screens/` and
`scripts/banners/`. Test-only CSS confines each preview to an intact region
of its source. The game pictures are stills and the tour shows dashboard
interactions, with no live gameplay or performance benchmark.

The tour starts in Overview, opens Owl Empress, selects Saver and Manual,
presses W, releases control, restores the preview, opens Siege Golem and
returns to Overview. Playwright supplies the visible pointer and records at
30 fps. FFmpeg compresses the screencast without frame interpolation.
When updating source pictures, review the crops in the grid, the
square thumbnails and the main preview before using the recording.

## Saved accounts and backup demos

Run `uv run --no-project scripts/showcase/features.py` after the recorder setup
above. It records the same dashboard with an offline fixture and writes
`profiles.webm`, `backup.webm` and matching PNG posters to the tour directory.
If you change the timing, update the duration labels on the storefront.

The first clip loads 50 fictional saved accounts, filters to ten and assigns
Anime Pixel Legends to those ten. The script verifies the saved result.
The second saves and restores a Thai display preference with an in-memory
backup. Both recordings have zero game clients running. They demonstrate
dashboard controls and make no claim about simultaneous game capacity.
