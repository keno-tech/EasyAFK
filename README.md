# EasyAFK

EasyAFK is a fork of [bananamort/Tonic](https://github.com/bananamort/Tonic). Folders,
commands and packages still use the name tonic. This fork starts at
`4bc730e5`. The first milestone is a repeatable Linux build and a local
multi-process test. The Android game engine is proprietary and is not bundled.

## Windows launcher

[Download EasyAFKSetup.exe](https://github.com/keno-tech/EasyAFK/releases/download/v1.3.0-windows.1/EasyAFKSetup.exe)
or [get the ZIP, checksums and release notes](https://github.com/keno-tech/EasyAFK/releases/tag/v1.3.0-windows.1).
This preview is unsigned. From version 1.4.0 it [updates itself](windows/README.md#what-setup-changes) when it opens.

[Windows setup and build instructions](windows/README.md) cover the
single-file installer. It creates a dedicated WSL 2 distribution, builds
the pinned EasyAFK version and adds a desktop shortcut. Windows installation
and game compatibility still require testing on a Windows PC.

## Mac app

Run `./mac/build.sh` once to put **EasyAFK** in Applications. Opening it starts
the Colima `rattle` VM if it is stopped, starts the dashboard if it is not
already running, and opens it in your browser. No Terminal window is needed.
The app runs this checkout, so rebuild it only if you move the folder or change
`mac/`. Complete the first-time setup below first.

### Saved accounts on the Mac

1. Choose **Add account**, then **Sign in with Roblox**. Roblox's own sign-in
   page opens in a private window. Its title shows the page address.
2. Sign in. The window closes and the username fills in as the label.
3. Pick a game, choose **Save account**, then **Start**. Later starts do not ask again.

Shortcuts saved before this feature ask you to sign in the first time you start
them. **Paste session** in the sign-in window accepts a `.ROBLOSECURITY` value
instead. Google may refuse to sign in inside an app window. Use the account's
password or **Other sign-in options** there.

- Sessions are stored in `~/Library/Application Support/EasyAFK/accounts.dat`,
  encrypted with a key in your login keychain. Other users of the Mac cannot
  read them. Programs you run as yourself can. Passwords are never saved.
- Each start asks Roblox whether the session still works, and saves the new one
  if Roblox replaces it. If Roblox rejects it, **Start** opens the sign-in window again.
- **Remove** deletes the saved session from this Mac. It does not sign the
  account out. Do that in Roblox settings.
- The dashboard page and server see usernames and user IDs, never a session. The
  launcher reads it from the app through a pipe.
- One Roblox account cannot be saved under two labels or started twice.

### Logs and tests

Quitting the browser leaves the dashboard and VM running. Logs are in
`~/Library/Logs/EasyAFK.log` and `EasyAFK-dashboard.log`. Run
`python3 -B scripts/test-mac-app.py` for the startup tests and
`python3 -B scripts/test-mac-signin.py` for saved accounts. The second one briefly
opens windows with fake Roblox pages.

## Try it without an account

Use Git, Bash and Docker running Linux containers on x86-64 or ARM64 with
4 KiB pages. Run from the project root. On a Mac set DOCKER_CONTEXT to the
name of your running Linux Docker context if it is not the default.

```sh
git clone --recurse-submodules https://github.com/keno-tech/EasyAFK.git
cd EasyAFK
./scripts/offline setup
./scripts/offline demo
./scripts/offline smoke
./scripts/offline test
./scripts/offline native
```

- **setup** uses the network to build the Ubuntu toolchain and fetch the locked
  dependencies. Repeat after changing the Dockerfile or committed dependencies.
- **demo** runs the supervisor test with three local stub workers. It checks
  separate profiles and independent replies, then stops the workers. A passing
  test is the expected output. No game window opens.
- **smoke** builds and initializes the runtime's native linker, JNI and headless
  graphics components without loading a Roblox APK.
- **test** runs the Rust workspace tests and smoke check.
- **native** runs the C++ tests, including X11 under a virtual display.

After setup, the four checks run as a non-root user with Docker networking
disabled. They stream tracked source files, including first-party working-tree edits,
into disposable containers. Stage new source files before testing. The
`tonic-dev-cache` Docker volume retains downloaded packages and build products.
Submodules are read from their pinned Git objects. On case-insensitive
macOS disks, Git can show changes to Bionic headers whose names differ
only by case. The Linux build preserves both versions.
Use a trusted Docker daemon. No home directory or Docker socket is mounted.
The script does not forward shell credentials or collect account data.

## Local multi-client dashboard

After setup and the workspace test, use Python 3.9+ and the same local Docker
context in each terminal. For example, run `export DOCKER_CONTEXT=colima-rattle`
in each one. Start the live dashboard from the project directory.

```sh
./scripts/dashboard
```

Open [the dashboard](http://127.0.0.1:8765/). It only discovers opted-in
sessions. Read the single-place safety notes below before attaching one.
On macOS, choose **Add account**, sign in or enter a label. Type a game name to
see matching icons and starting Place IDs. Use the arrow keys and Enter to
choose a result, click a cover, or paste a custom numeric Place ID. Choose **Save account**
and **Start**. Use **Save and add another** to keep the same game for the next label.
Each saved label must be unique, ignoring capitalization.

Press `/` to search by label, game or Place ID. In **Overview**, select saved
accounts with the checkboxes or select all listed accounts. Selections persist
when filtering, so check the selected count, including hidden rows. Choose
**Assign game**, pick a game and confirm the account count. This changes local
shortcuts only. Start clients individually. To change a running account's next
game, use **Edit account** in Focus. Its current session stays in place.

The dropdown uses an offline snapshot of [Top Playing Now](https://www.roblox.com/charts/top-playing-now)
across all devices and regions. Run `python3 scripts/update-places.py` to refresh
up to 100 starting places and their Roblox thumbnails, then reload the dashboard.
The icons are embedded locally so searches make no network requests.

Each person runs a separate local dashboard. Keep using the same browser profile
and port to see your shortcuts. A list of 50 shortcuts uses no game clients
until you start one. Each game session still needs its own account and resources.

With the [Mac app](#mac-app) or [Windows app](windows/README.md), **Start** uses the saved sign-in. Without
the Mac app, **Start** on macOS prepares the runtime and opens a private system dialog
for this launch only. Check the label and Place ID. Cancel if you did not
request it. The hidden prompt times out after three minutes. One launch at
a time can be pending. The dashboard receives only the launch status.
The label
is a nickname, not a verified Roblox username. It appears in Docker metadata
and on the client tile. Only the label, Place ID and Roblox user ID are saved in this browser.
The launcher reserves each profile label from startup through shutdown. Labels
ignore capitalization. Use **Cancel** in the prompt to abandon a pending sign-in. **Remove** forgets the shortcut and
**Shut down** stops a running client.

Alternatively, in a separate private terminal per test account, run the
following with the desired place ID.

```sh
./scripts/check-place --dashboard 123456789
```

The first launch builds EasyAFK and verifies the Roblox APK signer before asking
for a session. Dashboard clients mount the runtime, package, libraries and
extracted assets read-only from one local Docker volume. Later launches check
the file hashes against a manifest pinned in `~/.cache/tonic-dashboard`.
A changed build, failed integrity check or age of 24 hours triggers a fresh
install. Use `python3 dashboard/launch.py --prepare` to warm the cache without
signing in or `--refresh` to replace it. A running client keeps its current build.

Each launch starts one isolated client that runs until you stop it. Dashboard
starts run in the background. Stop them with **Shut down**. For manual command-line
starts, keep the terminal open and use Ctrl-C to stop the client. Closing the page or stopping
the dashboard leaves the clients running. The launcher serializes starts on
this host through entry into the game and an extra ten seconds. It checks for
3 GiB available in the Docker VM, 1 GiB available on disk, 4 KiB pages and
a one-minute system load at most 1.5 times the CPU count, or proof that a new client
would still get half a processor core. These are admission
checks, not reservations. The 2 GiB container limit includes startup. A large
game can exceed it and exit. Monitor the VM separately when adding clients.

- Clients start with CPU rendering at 5 FPS. Confirmation of the requested
  place switches them to **Saver** at 1 FPS unless you changed the settings.
  The eye button can keep a chosen client rendering for previews.
- **Manual** requests 60 FPS. Click the preview and use the mouse and keyboard.
  Letters, digits, punctuation, Shift, Tab, Enter, Backspace and the arrow and
  navigation keys all go to the game. Ctrl, Alt and Command stay with the
  browser. Esc, releasing control, changing clients or hiding the
  tab returns a controlled client to Saver. Custom targets range from 1 to
  60 FPS. The last preview stays visible with a timestamp in Saver.
- **To type in a game**, select its chat or text box in the preview and type. The
  field below the preview sends a whole message in any language and presses Enter.
  Pasting into the preview types the text without pressing Enter. Roblox does not
  draw the text of a selected box, so the dashboard does. Passwords appear as dots.
- **On Windows with a graphics card**, clients draw on it through WSL. Without one,
  or if it does not answer, they render in software with half of the processor cores, up to
  four per client. In software 60 FPS is a limit, not a promise. When the processor is full,
  the client you control goes first, then parked and starting ones, then the others on screen. Start EasyAFK with
  `EASYAFK_GPU=off` in the Linux environment to always use software. A client
  picks its renderer when it starts.
- **Start all** in the overview starts every signed-in saved account, one after
  another. Keep the page open until it finishes. The button becomes **Stop
  starting** meanwhile. One failed account is skipped. Two in a row stop the
  rest, since that usually means memory is full. **Shut down all** asks first.
- **Sync controls** sends your mouse and keys to every running client at once.
  Turn it on beside **Take control**, or use **Control all together** in the
  overview. The others appear below the main view. Untick one to leave it out,
  or click its picture to steer from it. Esc returns them all to Saver.
  Clients get the same screen position and keys at nearly the same moment. A
  slow one shows **Catching up** and applies its input in order. Characters
  only stay together if they start in the same spot with the same camera.
  The client in the main view runs at 60 FPS. The others run at 15 in groups
  of up to four, 8 in groups of up to eight and 5 beyond that.
- **Tags** show what each account is doing in Anime Pixel Legends: **Raid boss**,
  **Infinite**, or **Other mode** for a banner EasyAFK does not know. The game shows
  this only in its picture, so EasyAFK looks at the banner at the top and the buttons
  under it. That works in every language the game supports. Accounts on screen
  are read as they play. An idle one draws for about 3 seconds, once every 15 minutes
  or sooner if a menu was in the way. That needs this page open, and never happens
  while you control an account. Point at a tag to see when it was last confirmed.
- **Always be in a raid** keeps an account at one raid boss in Anime Pixel Legends. Open
  the account, turn it on under **Raid boss** and pick the boss and difficulty.
  The third tab can show Owl Empress or Twin Devils. EasyAFK checks the artwork
  before starting either raid. If the selected boss is missing, it reports
  **Raid problem** and tries again later.
  After a disconnect the game puts an account in Infinite. EasyAFK opens the game's menu,
  picks your boss, turns on Auto Raid and presses Play Solo. This also works with this page
  closed, as long as EasyAFK itself runs. A new choice leaves the raid that is going on
  once, without its drop, because EasyAFK cannot see which boss it is. It checks every 10
  minutes and never touches an account while you use it or for 3 minutes after. It goes by
  the colours, places and artwork in the menu, not by words, so the game may be in any
  language. It leaves the offer to revive a fallen team for Robux alone. If the game
  changes its menu, EasyAFK clicks nothing it does not recognise and the tag says **Raid
  problem**. Point at it to see why. The choices are saved by account name in
  `~/.config/easyafk/raids.json`.
- **Guild Luck Boost** in Focus lets one Anime Pixel Legends account buy 15 minutes of
  luck for the whole guild. **Each purchase costs that account 150,000 gems**, even
  when luck is already active. Set the interval in minutes (14 by default), then
  turn on **Auto Luck Boost**. The first attempt starts when the account is idle.
  EasyAFK opens Guild → Treasury → Boosts, checks the clover and price on the right,
  then taps the button and confirms its own prompt. If the menu is covered or the
  price is unreadable, it skips the purchase. The panel shows the last attempt
  and next check. Missed intervals never trigger a burst of purchases.
  This runs independently of raids while the dashboard server is running, even
  with the browser closed. Timers are off by default and saved by account name in
  `~/.config/easyafk/boosts.json`.
- **Player list and chat** of Roblox are closed soon after an account joins Anime Pixel
  Legends. It has to be soon: a parked client is so slow that Roblox stops the scripts of
  its own windows after some minutes ("Script timeout" in its log). They then stay as they
  are until the next join, and an open list covers the button for a harder raid. With such
  a stuck list, EasyAFK enters the raid at the difficulty it can reach and says so.
- **Side by side** shows as many clients as you want and controls each one on its
  own. Drag running accounts from the list onto the screens, click them, or use
  **Add all running**. Click
  a screen to control only that client. The others keep running. A click on
  another screen moves the mouse and keyboard there at once and lets go of held
  keys first. Alt (Option) and 1 to 9 does the same from the keyboard. Drag a title bar to swap
  two screens, or an account onto a used screen to replace it. Esc releases control
  and leaves the screens running. Drag the corner or right edge of a screen to resize it.
  Smaller screens pack beside larger ones. **Size** changes all of them, **Fit** makes
  them equal again and double-clicking a corner resets one. The browser remembers the
  accounts and sizes by label. Every screen runs at up to 60 FPS. When the processor is
  full, the one you control goes first and the others share what is left, so more screens
  mean fewer pictures on each. Without a graphics card, expect all cores to be busy while
  this view is open. Every client on a screen uses its full memory, about 800 MiB, until it returns to Saver.
  Leaving the view, hiding the tab or removing a screen returns its client to Saver.
- Manual previews request up to 60 JPEG frames per second, bounded by the
  target and capture time. Input uses a separate connection. The backing
  surface remains allocated for live switching.
- Every client **stays in its game**. Roblox disconnects a player after 20 minutes
  without input (error 278). After 10 minutes without any, the client moves its
  own pointer by one pixel. It never clicks or presses a key, and it does this
  with the dashboard closed too. A game can still have its own AFK rules.
- Saver also **parks** the client. Its CPU is limited to 2% of one core and,
  with encrypted swap on, its idle memory moves out of RAM. That leaves about
  250 to 400 MiB, and it is repeated when the client grows. It stays connected but runs far
  behind real time, so scripts and movement on that client are slow. Manual and
  the eye button restore the full budget first. See [Park idle clients](#park-idle-clients).
- **Connection lost** means no steady server traffic for 30 seconds, even if the
  engine still reports being in a game. A parked client gets its full budget back
  after 10 quiet seconds.
- A client that loses its game **rejoins on its own**: after a lost connection
  (error 277), an idle kick or a server shutdown. The dashboard server does this,
  so the page can be closed. Two clients rejoin at a time. Failed tries are repeated
  after 1, 3, 10 and 30 minutes, then it stops. While the internet is down it waits
  without using up tries. It joins the same place, not the same server.
- It does not retry when Roblox **needs a security check**, or when Roblox or the
  game ended the session on purpose, such as a kick, a ban or the account being
  used elsewhere. The client's page says which. **Rejoin game** there tries again.
- When Roblox needs a **security check**, before the first game or later, the client
  stays open and the page lists the account at the top. There is no time limit, and
  other accounts can start meanwhile. EasyAFK never answers a check itself.
  - In the Mac and Windows apps, choose **Open Roblox**. The game's page opens signed
    in as that account. Press **Play** and complete the check in the Roblox app. When
    its log (`~/Library/Logs/Roblox` or `%LOCALAPPDATA%\Roblox\logs`) says the account
    got into the game, the waiting client joins by itself. Close the Roblox app then, because an account can only be in one
    game. The app stays signed in as that account.
  - Otherwise join a game with that account in the Roblox app anywhere, complete the
    check, then choose **Join again**.
- Linux cgroup v2 supplies whole-container RAM, working set (RAM less
  inactive file cache) and CPU use relative to one core. The first CPU
  sample needs two polls. Process RSS can count shared mappings. Do not
  add it to container RAM. Totals exclude host and Docker VM overhead.

The server listens on loopback and rejects cross-origin browser commands.
Local processes can access it. Use a trusted single-user machine and keep
the port private. The dashboard does not read credentials or .env files.
Screenshots may contain private account information. Frames are removed
from the container after transfer and the browser holds the latest in memory.

For a separate offline test, run `./scripts/dashboard --demo 10 --port 8766`
and open [the demo](http://127.0.0.1:8766/). These network-disabled workers
show a test pattern and accept input. They do not model Roblox memory usage.
Optionally run `python3 scripts/test-dashboard.py` against this demo before
interacting with it. The test stops one worker. Ctrl-C in the demo server
terminal removes the remaining demo workers.

### Park idle clients

An idle client keeps about 800 MiB of private memory and touches a fraction of it.
Encrypted swap lets parking move the rest out of RAM. The Mac app turns it on every
time it opens, with up to 24 GiB of the VM's disk. Elsewhere, turn it on once per
boot, as root on the Linux machine running Docker.

```sh
sudo ./scripts/host-swap on 8                                      # Linux
colima ssh -p rattle -- sudo bash -s on 8 < scripts/host-swap      # Colima
```

Allow about 1 GiB of swap per client. `auto` picks a size that leaves disk free. It needs `cryptsetup`. `off` removes the
swap file and restores the previous kernel settings, and `status` shows usage.

Without it, or if the machine has any other swap on disk, parking only limits CPU.
Client memory includes the session, so it must never reach an unencrypted disk.
WSL has its own unencrypted swap. The Windows app sets both up on every start. In other
WSL distributions, set `swap=0` in `.wslconfig` first.

Starting a client still needs 3 GiB free, because loading peaks well above 1 GiB.
Clients start one at a time, so that headroom is needed once, not per client.

### Measure performance

Run `./scripts/offline bench` to time lossless encoding of two synthetic
1280×720 RGBA frames. Each case warms up once and reports the median and
95th percentile of 20 encodes. This excludes GL readback, transfer and display.
Run `python3 scripts/bench-dashboard.py` against a fresh ten-worker demo on
port 8766 for 100 HTTP round trips per operation. The demo frame is only
8×6 pixels. Input timing ends at acknowledgement, before in-game motion.
Neither test measures live game performance.

To measure an attached session, wait for the game to load and run
`python3 scripts/bench-live.py PLACE_ID`. Add `--client "Client 01"` when
multiple clients are present. The benchmark samples the live dashboard
46 times, discards interrupted runs and reports the peak since startup.
For a fair comparison, keep the same scene and wait at least 30 seconds
after joining. Run `python3 -B scripts/test-launch.py` for the offline
capacity, cache integrity, join and hidden input tests, and
`python3 -B scripts/test-budget.py` for parking and lost connections, and
`python3 -B scripts/test-sync.py` for synced controls,
`python3 -B scripts/test-watch.py` for the pictures of Side by side, and
`python3 -B scripts/test-look.py` and `node --test scripts/test-modes.js` for the tags,
`python3 -B scripts/test-raids.py` for keeping accounts in a raid, and
`python3 -B scripts/test-rejoin.py` for rejoining, and
`python3 -B scripts/test-checks.py` for security checks. On Linux,
`python3 -B scripts/test-windows.py` covers the Windows app's saved accounts and shutdown.

## Single-place check

Only use this with a trusted local Docker daemon, in a private terminal, for a
test you are authorized to perform. This is an unofficial runtime. Roblox may
block it or take account action. Review [Roblox's guidance](https://en.help.roblox.com/hc/en-us/articles/24275616578708-Anti-cheat-Messages).
Use the official client if you need Roblox's standard sign-in flow.

Run setup above once. On Apple Silicon use native Linux ARM64 with 4 KiB
pages. First verify the isolated runtime without credentials.

```sh
./scripts/check-place --check
```

For a live check replace 123456789 with the numeric place ID from the
experience URL. Do not use the universe ID.

```sh
./scripts/check-place 123456789
```

This **enables networking**. The launcher fetches the Android package through
the existing mirror provider and checks its signature before prompting.
The prompt accepts only an already-issued test-account session value
(.ROBLOSECURITY). It is a reusable bearer credential. Never enter a password,
2FA code or developer account credential. Cancel with Ctrl-C if uncertain.
Do not send a session to anyone or put it in arguments, environment files,
issue reports, chat or CI. If Roblox refuses the connection, stop.

The test runs one headless process for about 120 seconds after startup.
Look for the exact place ID in the join confirmation and independently
verify the test player on the game server. An unconfirmed result or a clean
exit alone cannot establish a join. After testing use [Roblox session
management](https://en.help.roblox.com/hc/en-us/articles/14482664311060-See-and-Log-Out-of-Devices-Where-You-re-Logged-In)
from a trusted device to revoke the test session. Container exit does not
revoke a server-side credential.

## Inspect a stalled launch on macOS

Use `./scripts/check-place --cpu-render PLACE_ID` in the first terminal.
During the 120-second check, use the same local Docker context in a second
terminal and run `./scripts/view-place`. This requests one frame over the
worker's control socket and opens it locally on macOS. Use `--no-open` to
save without opening. Only one CPU-render check should be running.

The PNG stays in a new private directory under /tmp on the host until you
delete it. It may show account information. Do not share the raw frame.
A missing frame means the capture did not complete, which alone cannot
tell you whether a server connection occurred.

## Privacy boundaries

- The Windows launcher can [save accounts](windows/README.md#saved-accounts). It keeps
  their sessions on disk, encrypted for the current Windows user. So can the
  [Mac app](#saved-accounts-on-the-mac), with a key in the login keychain. The
  dashboard, the Linux scripts and the runtime do not save sessions.
- Dashboard sessions store downloads, decompressed game assets and patch
  backups in a dedicated anonymous Docker volume per client. After loading,
  the launcher asks Linux to release cold file pages. The cache can contain
  private game content. Docker normally removes it on container exit. This
  does not guarantee secure erasure. Profile settings, the account database
  and logs use tmpfs. Only the pre-login installation is shared.
- Parking can move client memory, including the session, to swap. The launcher
  allows this only for zram or for `scripts/host-swap`, which encrypts with a random
  key that is never stored. The data is unreadable after a reboot or `off`.
- The standalone check without `--dashboard` uses a hidden local prompt and a pipe. It does not place the
  session in Docker arguments, environment settings or the Git checkout.
  The Linux container runs as a non-root user with dropped capabilities,
  a read-only root and temporary memory-backed storage for logs and game
  data. The launcher disables Docker logging and core dumps. It mounts only
  a temporary read-only runtime volume during the check. The engine still
  receives the session, and host administrators, swap, clipboard managers
  and other software may expose it. No guarantee of secrecy is possible.
- EasyAFK's own cookie and identity stores now use process memory. Old files
  named `cookies` and `identity` are ignored and left intact. Revoke any
  old sessions. Standalone profiles default to
  `~/.local/share/tonic/profiles/default/` on Linux. Supervised profiles
  use the configured root and instance name. Outside this wrapper, the
  engine may write other state, and the supervisor writes logs and flags.
- Supervised workers start with a clean environment plus explicitly
  configured cookie variables, proxy, profile paths and a fixed PATH.
  Use trusted manifests only. A shared OS user is not an isolation boundary.
- Live contacts include APKPure, its CDNs and Roblox services. Proprietary
  engine destinations and telemetry have not been independently verified.
  No network allowlist is enforced. The offline checks remain network-disabled.
  The inherited GitHub live-account workflow remains disabled.

[Upstream development notes](PLAN.md) describe earlier experiments.
See [license](LICENSE) and [third-party notices](THIRD-PARTY-NOTICES.md).
