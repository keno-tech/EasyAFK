"""CPU and memory budgets for a running client, applied with docker update.

An idle client keeps far more memory than it uses. Parking asks Linux to move the
unused part to compressed or disk swap, then limits the client's CPU time.
The client stays connected. It runs much more slowly, so restore it before use.
"""
import contextlib
import subprocess as sp
import time

FULL_MEMORY = "2g"
SWAP_LIMIT = "8g"
PERIOD = 1_000_000  # Microseconds, the longest Linux allows. Longer means fewer wakeups.
PARK_MIB = 256
PARK_QUOTA = 20_000  # 2% of one core
UNLIMITED = -1
# Who goes first when the processor is full. Docker's own default is NORMAL. Clients that are starting or
# parked keep it: they need little, but on time. Nobody is held back while there is processor time to spare.
NORMAL = 1024
STEERED = 4096
BACKGROUND = 256
STEERED_FPS = 60  # What the dashboard asks for on the client being controlled. Side by side asks it for all.
SWAP_NEEDED_KIB = 1 << 20  # One parked client moves out several hundred MiB.
TIMEOUT = 60
IMAGE = "tonic-local:dev"
# A low memory cap would do the same, but Linux kills a client that cannot get under
# its cap in time, even with swap free. memory.reclaim only ever asks. It needs the
# host's view of cgroups, which this helper gets and the client never does.
SQUEEZE = """
group=$(find /cgroup -maxdepth 4 -type d -name "*$1*" | head -n 1)
[ -n "$group" ] || exit 1
target=$(($2 << 20)) step=$((32 << 20)) tries=0 stuck=0
while [ $tries -lt 128 ] && [ $stuck -lt 5 ]; do
    over=$(($(cat "$group/memory.current") - target))
    [ $over -gt 0 ] || break
    [ $over -lt $step ] || over=$step
    if echo $over > "$group/memory.reclaim"; then stuck=0; else stuck=$((stuck + 1)); fi
    tries=$((tries + 1))
done 2>/dev/null
"""


def priority(mode, fps, background=False):
    if mode != "cpu-render":
        return NORMAL
    return STEERED if fps >= STEERED_FPS and not background else BACKGROUND


def apply(cid, memory, swap, quota, shares=NORMAL):
    sp.run(["docker", "update", "--memory", memory, "--memory-swap", swap, "--cpu-shares", str(shares),
            "--cpu-period", str(PERIOD), "--cpu-quota", str(quota), cid],
           check=True, timeout=TIMEOUT, stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def limit_cpu(cid, quota):
    sp.run(["docker", "update", "--cpu-period", str(PERIOD), "--cpu-quota", str(quota), cid],
           check=True, timeout=TIMEOUT, stdout=sp.DEVNULL, stderr=sp.DEVNULL)


@contextlib.contextmanager
def full_speed(cid):
    """Lift a CPU limit briefly. Helpers start inside the container and share its limit."""
    try:
        quota = int(sp.check_output(["docker", "inspect", "-f", "{{.HostConfig.CpuQuota}}", cid],
                                    timeout=TIMEOUT, stderr=sp.DEVNULL))
        if quota > 0:
            limit_cpu(cid, UNLIMITED)
    except (sp.SubprocessError, OSError, ValueError):
        quota = 0
    try:
        yield
    finally:
        if quota > 0:
            with contextlib.suppress(sp.SubprocessError, OSError):
                limit_cpu(cid, quota)


def restore(cid, shares=NORMAL):
    """Return the full budget. The swap limit stays high while pages are still swapped out."""
    try:
        apply(cid, FULL_MEMORY, SWAP_LIMIT, UNLIMITED, shares)
        return True
    except (sp.SubprocessError, OSError):
        return False


def squeeze(cid, cancelled):
    """Move idle memory to swap. Stops early if cancelled. Harmless if it fails."""
    full_id = sp.check_output(["docker", "inspect", "-f", "{{.Id}}", cid],
                              timeout=TIMEOUT, stderr=sp.DEVNULL, text=True).strip()
    helper = sp.Popen(["docker", "run", "--rm", "--pull=never", "--init", "--network", "none", "--read-only", "--cap-drop", "ALL",
                       "--security-opt=no-new-privileges", "--memory", "64m", "--user", "0:0", "--cgroupns", "host",
                       "-v", "/sys/fs/cgroup:/cgroup", IMAGE, "sh", "-c", SQUEEZE, "squeeze",
                       full_id, str(PARK_MIB)],
                      stdin=sp.DEVNULL, stdout=sp.DEVNULL, stderr=sp.DEVNULL)
    deadline = time.monotonic() + TIMEOUT
    try:
        while helper.poll() is None and not cancelled() and time.monotonic() < deadline:
            time.sleep(.05)
    finally:
        if helper.poll() is None:
            helper.terminate()  # Docker passes this on to the helper container.
            helper.wait(timeout=TIMEOUT)


def park(cid, swap_free_kib, cancelled=lambda: False):
    """Shrink a client. Without enough swap there is nowhere to move memory, so only limit CPU."""
    try:
        if (swap_free_kib or 0) < SWAP_NEEDED_KIB:
            apply(cid, FULL_MEMORY, FULL_MEMORY, PARK_QUOTA)
            return True
        # Squeeze at full speed. Doing it under the CPU limit stalls the connection.
        apply(cid, FULL_MEMORY, SWAP_LIMIT, UNLIMITED)
        squeeze(cid, cancelled)
        if cancelled():
            return False
        limit_cpu(cid, PARK_QUOTA)
        return True
    except (sp.SubprocessError, OSError):
        restore(cid)
        return False
