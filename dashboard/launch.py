"""Local Docker launcher. Only the local launcher handles interactive authentication."""
import argparse
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess as sp
import signal
import sys
import termios
import time
import uuid

import budget
import profile_lock
import saved_accounts
import subscription

ROOT = Path(__file__).resolve().parent.parent
STATE = Path.home() / ".cache" / "tonic-dashboard"
# Linux ignores a zero core limit for piped collectors such as /wsl-capture-crash.
# Exactly one byte trips the kernel's recursion guard (fs/coredump.c) and is too small for an ELF core.
BASE = ["--rm", "--init", "--read-only", "--cap-drop", "ALL", "--user", "1000:1000",
        "--security-opt=no-new-privileges", "--ulimit", "core=1:1", "--log-driver", "none",
        "--tmpfs", "/tmp:rw,exec,nosuid,nodev,size=4g,mode=1777", "-w", "/tmp", "-e", "HOME=/tmp"]
DOWNLOAD_LIMIT = 1200  # Seconds. The package is about 240 MB, and connections can be slow.
MAX_AGE = 86400  # Roblox updates often, so the package is downloaded again every day.
# The unpacked files name the package they came from by its size and time. Roblox crashes at once if they do not match.
STAMPED = """[ "$(cat /shared/assets/.from)" = "$(stat -c '%s %Y %n' /shared/install/base.apk)" ]"""
SEAL = f"""
test -d /shared/assets/content
{STAMPED}
cd /shared
test -f install/base.apk
test -f install/lib/*/libroblox.so
find runtime assets install -type f -print0 | sort -z | xargs -0 sha256sum > manifest
sha256sum manifest | cut -d' ' -f1
"""
INSTALL = f"""
umask 077
export TONIC_PREPARE_ASSETS=/shared/assets
timeout {DOWNLOAD_LIMIT} /shared/runtime fetch-apk --dest /shared/install >fetch.log 2>&1
""" + SEAL
# Only EasyAFK changed. The package from the last download is still good.
REUSE = """
umask 077
cp -a /old/install /old/assets /shared/
""" + SEAL
VERIFY = STAMPED + '; cd /shared; sha256sum -c --quiet manifest >/dev/null; sha256sum manifest | cut -d" " -f1'


def docker(*args, timeout=30):
    return sp.check_output(["docker", *args], text=True, timeout=timeout,
                           stderr=sp.DEVNULL).strip()


@contextlib.contextmanager
def exclusive(path):
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def fingerprint(image):
    digest = hashlib.sha256(image.encode())
    files = sp.check_output(["git", "ls-files", "-z", "--", "Cargo.toml", "Cargo.lock",
                             "crates", "native", "patches", "scripts/offline"])
    for name in files.split(b"\0"):
        if name:
            digest.update(name + b"\0")
            digest.update(hashlib.sha256(Path(os.fsdecode(name)).read_bytes()).digest())
    digest.update(sp.check_output(["git", "ls-files", "-s", "third_party"]))
    return digest.hexdigest()


def current(image, state):
    """The last install, if it is from today and still exactly as it was made."""
    if not state.exists():
        return None
    meta = json.loads(state.read_text())
    if not 0 <= time.time() - meta['created'] < MAX_AGE:
        return None
    if not re.fullmatch('tonic-install-[a-f0-9]{32}', meta['volume']):
        raise ValueError("invalid volume")
    try:
        digest = docker("run", *BASE, "--network", "none", "--mount",
                        f"type=volume,src={meta['volume']},dst=/shared,readonly", image,
                        "bash", "-euo", "pipefail", "-c", VERIFY)
    except sp.CalledProcessError:
        return None
    return meta if digest == meta['digest'] else None


def prepare(image, state, refresh=False):
    key = fingerprint(image)
    last = None if refresh else current(image, state)
    if last and last['key'] == key:
        print("Verified cached runtime, APK and assets.", flush=True)
        return last['volume']
    print("Preparing the changed runtime…" if last else
          "Preparing shared runtime and signed APK from APKPure…", flush=True)
    sp.run(["./scripts/offline", "smoke"], check=True, stdout=sp.DEVNULL)
    volume = 'tonic-install-' + uuid.uuid4().hex
    docker("volume", "create", "--label", "tonic.install=local", volume)
    try:
        docker("run", "--rm", "--network", "none", "-v", "tonic-dev-cache:/cache:ro",
               "-v", volume + ":/shared", image, "sh", "-ec",
               "chown 1000:1000 /shared; install -m 0555 /cache/target/debug/tonic-runtime /shared/runtime")
        source = ["--network", "none", "-v", last['volume'] + ":/old:ro"] if last else []
        digest = docker("run", *BASE, *source, "-v", volume + ":/shared", image,
                        "bash", "-euo", "pipefail", "-c", REUSE if last else INSTALL, timeout=DOWNLOAD_LIMIT + 60)
        if not re.fullmatch('[0-9a-f]{64}', digest):
            raise ValueError("missing manifest")
        old = json.loads(state.read_text()) if state.exists() else {}
        tmp = state.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(volume=volume, digest=digest, key=key,
                                       created=last['created'] if last else time.time())))
        tmp.replace(state)
    except BaseException:
        sp.run(["docker", "volume", "rm", volume], capture_output=True)
        raise
    if re.fullmatch('tonic-install-[a-f0-9]{32}', old.get('volume', '')):
        sp.run(["docker", "volume", "rm", old['volume']], capture_output=True)
    return volume


def local():
    os.chdir(ROOT)
    os.umask(0o077)
    if os.getenv("DOCKER_HOST") or not docker("context", "inspect", "--format",
                                              "{{.Endpoints.docker.Host}}").startswith("unix://"):
        raise SystemExit("Use local Docker with DOCKER_HOST unset.")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    daemon = hashlib.sha256(docker("info", "--format", "{{.ID}}").encode()).hexdigest()
    return docker("image", "inspect", "tonic-local:dev", "--format", "{{.Id}}"), STATE / daemon

RUN = """
umask 077
# Use the graphics card only if it answers. Otherwise render in software, as without one.
if [[ -n "${EASYAFK_GPU:-}" ]]; then
    export GALLIUM_DRIVER=d3d12
    found=$(timeout 20 eglinfo -B -p surfaceless 2>/dev/null || true)
    if [[ $found != *"D3D12 ("* || $found == *"Basic Render"* ]]; then unset GALLIUM_DRIVER LD_LIBRARY_PATH; fi
fi
# Without a graphics card, drawing is nearly all the work, and one thread manages only a few pictures a second.
threads=$(($(nproc) / 2))
threads=$((threads < 1 ? 1 : threads > 4 ? 4 : threads))
profile=/tmp/.local/share/tonic/profiles/test
mkdir -p /tmp/.cache/tonic "$profile/data" "$profile/run"
ln -s /shared/assets /tmp/.cache/tonic/assets
for dir in data run; do
    mkdir -p "/var/tmp/$dir"
    ln -s "/var/tmp/$dir" "$profile/$dir/cache"
done
files="$profile/data/files"
mkdir -p "$files/appData" /var/tmp/ota /var/tmp/patches
ln -s /var/tmp/ota "$files/ota_rbxm_decompressed_cache"
ln -s /var/tmp/patches "$files/appData/OTAPatchBackups"
lib=(/shared/install/lib/*/libroblox.so)
exec /shared/runtime --apk /shared/install/base.apk \
 --lib-dir "${lib[0]%/*}" --profile test --cookie-stdin --graphics-mode cpu-render \
 --fps 5 --llvmpipe-threads "$threads" --malloc-arena-max 2 \
 --join-url "roblox://experiences/start?placeId=$1" --run 0 >run.log 2>&1
"""

# Never return engine output or profile contents to the terminal.
PROBE = (ROOT / "dashboard/bridge.py").read_text()

# Once loading settles, advise Linux that cold private asset pages can be reclaimed.
# Keep actual cache files intact. Never traverse symlinks or touch shared files.
COLD_ASSETS = """
import os, stat
for root, dirs, files, parent in os.fwalk('/var/tmp', follow_symlinks=False):
    for name in files:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            try:
                info = os.fstat(fd)
                if stat.S_ISREG(info.st_mode) and info.st_size >= 4096:
                    os.fdatasync(fd)
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            finally:
                os.close(fd)
        except OSError:
            continue
"""

WSL_GPU, WSL_DRIVERS = Path("/dev/dxg"), Path("/usr/lib/wsl")


def graphics():
    """Docker options that let a client draw on the Windows graphics card, or none without one."""
    if os.getenv("EASYAFK_GPU") == "off" or not (WSL_GPU.exists() and (WSL_DRIVERS / "lib/libd3d12.so").exists()):
        return []
    return ["--device", str(WSL_GPU), "-v", f"{WSL_DRIVERS}:{WSL_DRIVERS}:ro",
            "-e", f"LD_LIBRARY_PATH={WSL_DRIVERS}/lib", "-e", "EASYAFK_GPU=on"]


# Leave room for OS, VM and existing clients. Serialize until the previous join settles.
RESERVE_MIB = 1024
START_MIB = 2048
# Clients that only draw in the background give way, so a high load alone does not mean there is no room.
# Two busy processes show how much of a processor a new client would get, in percent.
START_CPU_PCT = 50
CPU_PROBE = """
import os, time
pipe, out = os.pipe()
for _ in range(2):
    if not os.fork():
        end = time.monotonic() + .5
        while time.monotonic() < end:
            pass
        os.write(out, b"%d\\n" % (time.process_time() * 200))
        os._exit(0)
os.wait(), os.wait()
print(min(map(int, os.read(pipe, 99).split())))
"""


def capacity(image):
    data = docker("run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
                  image, "sh", "-ec", "awk '/^MemAvailable:/{print int($2/1024)}' /proc/meminfo; "
                  "nproc; cut -d' ' -f1 /proc/loadavg; getconf PAGE_SIZE; df -Pm /var/tmp | tail -1 | awk '{print $4}'; "
                  'python3 -I -c "$1"', "capacity", CPU_PROBE)
    free, cpus, load, page, disk, cpu = data.split()
    if int(page) != 4096:
        raise SystemExit("Use a Linux host with 4 KiB pages.")
    if int(disk) < 1024:
        raise SystemExit("Insufficient Docker disk space for a private cache.")
    if int(free) < START_MIB + RESERVE_MIB:
        raise SystemExit(f"Only {free} MiB available. Leave 3 GiB free before starting another client.")
    if float(load) > 1.5 * int(cpus) and int(cpu) < START_CPU_PCT:
        raise SystemExit("Host load is high. Let existing clients settle before starting another.")


# This prompt runs in the detached launcher. The dashboard has no input
# channel to it, and never receives the dialog response.
DIALOG = """
on run argv
    set accountLabel to item 1 of argv
    set placeID to item 2 of argv
    set promptText to "Account label: " & accountLabel & return & "Place ID: " & placeID & return & return & "Enter your test account session value for this launch only. Never enter a password or 2FA code. Cancel if you did not request this."
    try
        set answer to display dialog promptText with title "EasyAFK · Local sign-in" default answer "" with hidden answer buttons {"Cancel", "Start"} default button "Start" cancel button "Cancel" giving up after 180
        if gave up of answer then return ""
        return text returned of answer
    on error number -128
        return ""
    end try
end run
"""


def dialog_session(label, place):
    result = sp.run(["/usr/bin/osascript", "-e", DIALOG, label, place],
                    stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.DEVNULL,
                    check=True, timeout=195)
    raw = result.stdout.removesuffix(b"\n")
    if not raw:
        raise SystemExit(130)
    if len(raw) > 16384:
        raise SystemExit("Session too long.")
    return raw.decode("ascii")


def read_session():
    # macOS canonical input truncates long pasted lines. Disable echo and line buffering.
    fd = sys.stdin.fileno()
    original = termios.tcgetattr(fd)
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ICANON)
    quiet[6][termios.VMIN] = 1
    quiet[6][termios.VTIME] = 0
    line = bytearray()
    try:
        termios.tcsetattr(fd, termios.TCSAFLUSH, quiet)
        print("Test account session value only (hidden): ", end="", flush=True)
        while len(line) <= 16384:
            ch = os.read(fd, 1)
            if ch in (b"", b"\x04"):
                raise KeyboardInterrupt
            if ch in (b"\n", b"\r"):
                return line.decode("ascii")
            if ch in (b"\x7f", b"\x08"):
                del line[-1:]
            else:
                line.extend(ch)
        raise SystemExit("Session too long.")
    finally:
        termios.tcsetattr(fd, termios.TCSAFLUSH, original)
        print()


def park(name):
    """Shrink a settled client unless someone is already using it."""
    try:
        status = json.loads(docker("exec", name, "python3", "-I", "-c", PROBE, "status"))
        if status.get("mode") != "minimal" or status.get("state") != "in_game":
            return
        swap = status.get("swap_free_kib") or 0
        if not budget.park(name, swap):
            print("Could not park this client. It keeps its full budget.", flush=True)
        elif swap < budget.SWAP_NEEDED_KIB:
            print("Parked with a CPU limit only. Run scripts/host-swap to save memory too.", flush=True)
        else:
            print(f"Parked at about {budget.PARK_MIB} MiB of RAM. Manual restores it.", flush=True)
    except (sp.SubprocessError, OSError, ValueError):
        print("Could not read this client's status. It keeps its full budget.", flush=True)


def entered(result, place):
    if result == 'other':
        raise SystemExit("Entered a different place. Session stopped.")
    if result == 'tuning':
        raise SystemExit("Could not activate Saver. Session stopped.")
    if result != 'joined':
        raise SystemExit("Requested place unconfirmed. Session stopped.")
    print(f"Joined {place}. Keep this terminal open. Ctrl-C stops the client.", flush=True)


def after_check(name, place):
    """Keep the client open while its user completes a security check. The dashboard asks it to join again."""
    print("Roblox wants a security check for this account. Complete it in the Roblox app, "
          "then choose the account in the dashboard. It stays open until then.", flush=True)
    try:
        result = docker("exec", name, "python3", "-I", "-c", PROBE, place, "patient", timeout=None)
    except sp.CalledProcessError:
        return  # It was shut down instead.
    entered(result, place)


def launch(image, state, place, *, dialog=False, account=None):
    # The CLI and the dashboard share this entry point. Preparation and sign-in can take minutes.
    access = subscription.Subscription()
    if not access.verify()["active"]:
        raise SystemExit("Open the dashboard to activate EasyAFK Pro.")
    name = 'tonic-live-' + uuid.uuid4().hex
    proc = None
    try:
        with exclusive(state.with_suffix(".lock")):
            capacity(image)
            volume = prepare(image, state)
        print("This session contacts Roblox. Private temporary disk cache enabled.", flush=True)
        if account:
            session = saved_accounts.session(account)
        else:
            session = dialog_session(os.environ["TONIC_ACCOUNT_LABEL"], place) if dialog else read_session()
        if not session or session.startswith(".ROBLOSECURITY=") or re.search(r'[\s;,\x00-\x1f]', session):
            raise SystemExit("Invalid session format.")
        with exclusive(state.with_suffix(".lock")):
            if json.loads(state.read_text()).get("volume") != volume:
                raise SystemExit("Installation changed while waiting. Relaunch to verify it.")
            capacity(image)
            if access.origin and not subscription.Subscription(access.origin, access.path).verify()["active"]:
                raise SystemExit("Verify EasyAFK Pro in the dashboard before launching.")
            cmd = ["docker", "run", *BASE, "--name", name, "--label", "tonic.dashboard=local",
                   "--label", "tonic.account=" + os.getenv("TONIC_ACCOUNT_LABEL", ""),
                   "--label", "tonic.place=" + place,
                   "--memory=2g", "--memory-swap=2g", "--mount",
                   f"type=volume,src={volume},dst=/shared,readonly", "-v", "/var/tmp",
                   "-e", "MALLOC_ARENA_MAX=2", "-e", "MALLOC_TRIM_THRESHOLD_=131072", *graphics(),
                   "-i", image, "bash", "-euo", "pipefail", "-c", RUN, "tonic", place]
            proc = sp.Popen(cmd, stdin=sp.PIPE, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
            proc.stdin.write(session.encode() + b"\n")
            proc.stdin.close()
            del session
            print("Waiting for game entry…", flush=True)
            for _ in range(50):
                if proc.poll() is not None:
                    raise SystemExit("Client failed to start.")
                if docker("ps", "-q", "--filter", "name=^/" + name + "$"):
                    break
                time.sleep(.2)
            result = docker("exec", name, "python3", "-I", "-c", PROBE, place, timeout=175)
            if result != 'check':
                entered(result, place)
                # Keep peak allocation windows apart, even when the join marker comes early.
                time.sleep(10)
        # Other accounts can start meanwhile. A check can take its user minutes.
        if result == 'check':
            after_check(name, place)
        try:
            proc.wait(timeout=15)
        except sp.TimeoutExpired:
            sp.run(["docker", "exec", name, "python3", "-I", "-c", COLD_ASSETS],
                   stdout=sp.DEVNULL, stderr=sp.DEVNULL)
            park(name)
        if proc.wait():
            raise SystemExit("Client exited. Check available resources.")
    finally:
        if proc is not None and proc.poll() is None:
            budget.restore(name)  # A throttled client cannot exit in time.
            sp.run(["docker", "stop", "-t", "3", name], capture_output=True)
            proc.wait(timeout=12)
        if proc is not None and state.exists() and json.loads(state.read_text()).get("volume") != volume:
            # Docker refuses removal while another client still holds this generation.
            sp.run(["docker", "volume", "rm", volume], capture_output=True)


if __name__ == '__main__':
    def terminate(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGHUP, terminate)
    parser = argparse.ArgumentParser()
    parser.add_argument('place', nargs='?')
    parser.add_argument('--dialog', action='store_true')
    parser.add_argument('--account', help='ID of an account saved by the desktop app')
    parser.add_argument('--prepare', action='store_true')
    parser.add_argument('--refresh', action='store_true')
    args = parser.parse_args()
    try:
        image, state = local()
        if args.prepare or args.refresh:
            with exclusive(state.with_suffix(".lock")):
                prepare(image, state, args.refresh)
        elif args.place and re.fullmatch('[1-9][0-9]{0,18}', args.place):
            label = os.getenv("TONIC_ACCOUNT_LABEL", "")
            if args.account:
                if not label or not re.fullmatch(saved_accounts.USER, args.account):
                    parser.error("A saved account needs a label and a numeric ID.")
            elif args.dialog:
                if sys.platform != "darwin" or not label:
                    parser.error("The native prompt requires a labelled macOS launch.")
            elif not (sys.stdin.isatty() and sys.stdout.isatty()):
                parser.error("Use a private interactive terminal.")
            # One Roblox account cannot play twice, even under two labels.
            same_user = "user-" + args.account if args.account else ""
            with profile_lock.reserve(label), profile_lock.reserve(same_user):
                if label:
                    print(f"EasyAFK · {label} · Place {args.place}", flush=True)
                launch(image, state, args.place, dialog=args.dialog, account=args.account)
        else:
            parser.error("Use a private interactive terminal with a numeric place ID.")
    except profile_lock.AlreadyOpen as error:
        raise SystemExit(str(error))
    except KeyboardInterrupt:
        raise SystemExit(130)
    except (sp.SubprocessError, OSError, ValueError, termios.error):
        raise SystemExit("Launch failed. Check local Docker, installation integrity and available resources.")
