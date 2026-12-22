# Tonic

This fork of [bananamort/Tonic](https://github.com/bananamort/Tonic) starts at
`4bc730e5`. The first milestone is a repeatable Linux build and a local
multi-process test. The Android game engine is proprietary and is not bundled.

## Try it without an account

Use Git, Bash and Docker running Linux containers on x86-64 or ARM64 with
4 KiB pages. Run from the project root. On a Mac set DOCKER_CONTEXT to the
name of your running Linux Docker context if it is not the default.

```sh
git clone --recurse-submodules https://github.com/keno-tech/Tonic.git
cd Tonic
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

The test runs one headless process for about 90 seconds after startup.
Look for the exact place ID in the join confirmation and independently
verify the test player on the game server. An unconfirmed result or a clean
exit alone cannot establish a join. After testing use [Roblox session
management](https://en.help.roblox.com/hc/en-us/articles/14482664311060-See-and-Log-Out-of-Devices-Where-You-re-Logged-In)
from a trusted device to revoke the test session. Container exit does not
revoke a server-side credential.

## Privacy boundaries

- The check uses a hidden local prompt and a pipe. It does not place the
  session in Docker arguments, environment settings or the Git checkout.
  The Linux container runs as a non-root user with dropped capabilities,
  a read-only root and temporary memory-backed storage for logs and game
  data. The launcher disables Docker logging and core dumps. It mounts only
  a temporary read-only runtime volume during the check. The engine still
  receives the session, and host administrators, swap, clipboard managers
  and other software may expose it. No guarantee of secrecy is possible.
- Tonic's own cookie and identity stores now use process memory. Old files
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
