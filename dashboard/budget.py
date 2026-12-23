"""CPU and memory budgets for a running client, applied with docker update.

An idle client keeps far more memory than it uses. Parking lowers its memory cap so
Linux moves the unused part to compressed or disk swap, then limits its CPU time.
The client stays connected. It runs much more slowly, so restore it before use.
"""
import contextlib
import subprocess as sp

FULL_MEMORY = "2g"
SWAP_LIMIT = "8g"
PERIOD = 1_000_000  # Microseconds, the longest Linux allows. Longer means fewer wakeups.
# Measured with scripts/bench-live.py. Stalls and lost connections start below this.
PARK_STEPS = ("512m", "256m")
PARK_QUOTA = 20_000  # 2% of one core
UNLIMITED = -1
SWAP_NEEDED_KIB = 1 << 20  # One parked client moves out several hundred MiB.
TIMEOUT = 60


def apply(cid, memory, swap, quota):
    sp.run(["docker", "update", "--memory", memory, "--memory-swap", swap,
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


def restore(cid):
    """Return the full budget. The swap limit stays high while pages are still swapped out."""
    try:
        apply(cid, FULL_MEMORY, SWAP_LIMIT, UNLIMITED)
        return True
    except (sp.SubprocessError, OSError):
        return False


def park(cid, swap_free_kib, cancelled=lambda: False):
    """Shrink a client. Without enough swap a lower cap would kill it, so only limit CPU."""
    try:
        if (swap_free_kib or 0) < SWAP_NEEDED_KIB:
            apply(cid, FULL_MEMORY, FULL_MEMORY, PARK_QUOTA)
            return True
        # Squeeze at full speed. Doing it under the CPU limit stalls the connection.
        for memory in PARK_STEPS:
            if cancelled():
                restore(cid)
                return False
            apply(cid, memory, SWAP_LIMIT, UNLIMITED)
        if cancelled():
            restore(cid)
            return False
        apply(cid, PARK_STEPS[-1], SWAP_LIMIT, PARK_QUOTA)
        return True
    except (sp.SubprocessError, OSError):
        restore(cid)
        return False
