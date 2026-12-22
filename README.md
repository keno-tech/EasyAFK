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

## Privacy boundaries

The offline checks do not sign in. Live use is a separate trust decision.
The runtime can persist a reusable Roblox session in an **unencrypted** file
named `cookies`, alongside `identity`. Treat both as sensitive. Owner-only
permissions do not protect you from software running as the same user.

- Standalone Linux profiles normally live in
  `~/.local/share/tonic/profiles/default/`. XDG_DATA_HOME changes the data
  directory. TONIC_PROFILE_ROOT overrides the profiles root directly.
- Supervised profiles live under the configured root and instance name.
  The directory also contains engine data, flags, logs and supervisor state.
  Keep profiles outside the checkout and cloud-synced directories.
- Signing in and joining a game communicate with Roblox. The APK downloader
  can contact APKPure and its CDNs. Engine traffic is not fully characterized.
  Local storage does not imply local-only processing.

This fork parks the inherited live-account workflow with a disabled extension.
Keep real cookies out of Git, issues, CI, chat, screenshots and logs. Never
use a primary or developer account to evaluate untrusted software.
See [Roblox's guidance](https://en.help.roblox.com/hc/en-us/articles/24275616578708-Anti-cheat-Messages)
before considering live use.

[Upstream development notes](PLAN.md) describe earlier experiments.
See [license](LICENSE) and [third-party notices](THIRD-PARTY-NOTICES.md).
