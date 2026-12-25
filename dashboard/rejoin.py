"""Decide when a client that lost its game should join again. No I/O here.

A plan starts once a client has been seen in a game, and only for that place. It
never retries when Roblox wants a security check, or when Roblox or the game ended
the session on purpose (kicked, banned, signed in elsewhere). A check can also come
before the first game. Then the plan only says so, until the user asks to join again.
"""
from dataclasses import dataclass, replace

# Seconds to wait after each failed try. The last failure ends the plan.
GAPS = (60, 180, 600, 1800)
TRIES = len(GAPS) + 1
JOIN_GRACE = 15   # Roblox answers a refused join well within this.
JOIN_LIMIT = 90
SETTLE = 20       # In game this long before Saver may shrink the client again.
STABLE = 600      # In game this long before earlier failures are forgotten.
LEFT_AFTER = 15
CODE_WAIT = 30    # A teleport also reports a short disconnect.
NO_CODE_WAIT = 90
# Timed out, server closed (274, 288), lost connection, idle, failed to connect.
RETRY_CODES = frozenset((266, 274, 277, 278, 279, 288))
JOINING = ("joining", "launch_requested")
LEFT = ("idle", "running")  # Through the game's own menu, unless a join just failed.
BUSY = ("starting", "shutting_down", "leave_requested")


@dataclass(frozen=True)
class Plan:
    phase: str = "watching"  # watching, lost, trying, joined, settled or stopped
    since: float = 0.0
    place: int | None = None
    tries: int = 0
    due: float = 0.0
    challenges: int = 0
    reason: str = ""
    code: int | None = None
    asked: bool = False  # By the user, whatever ended the last game.
    played: bool = True  # In a game since the last launch, so why it ended matters.


def move(plan, phase, now, **changes):
    return replace(plan, phase=phase, since=now, **changes)


def observe(plan, client, now):
    """Return the next plan and what to do: None, "launch", "check", "ask" or "park"."""
    state, quiet = client.get("state"), client.get("quiet_s", 0)
    if state in BUSY:
        return plan, None
    if state == "in_game" and not quiet:
        place = client.get("place_id") or plan.place
        return in_game(replace(plan, place=place, played=True, asked=False), now)
    if plan.phase == "stopped":
        return plan, None
    if plan.place is None:
        waiting = client.get("place_id") and not client.get("parked") and state in (*LEFT, "disconnected")
        return plan, "ask" if waiting else None
    if plan.phase == "trying":
        waited = now - plan.since
        failed = waited >= JOIN_LIMIT or waited >= JOIN_GRACE and state not in (*JOINING, "in_game")
        # The client can keep saying it is joining after Roblox refused.
        return plan, "check" if failed else "ask" if waited >= JOIN_GRACE else None
    if plan.phase != "lost":
        return dropped(plan, now), None
    return lost(plan, state, now)


def in_game(plan, now):
    if plan.phase in ("lost", "trying", "stopped"):
        return move(plan, "joined", now, reason="", code=None), None
    if plan.phase == "joined" and now - plan.since >= SETTLE:
        return move(plan, "settled", now), "park"
    if plan.phase == "settled" and now - plan.since >= STABLE:
        return Plan(place=plan.place), None
    return plan, None


def dropped(plan, now):
    """The game ended. Losing it again soon after a rejoin counts towards the limit."""
    if plan.tries >= TRIES:
        return move(plan, "stopped", now, reason="gave_up")
    return move(plan, "lost", now, due=now + (GAPS[plan.tries - 1] if plan.tries else 0))


def lost(plan, state, now):
    waited = now - plan.since
    if plan.asked:
        return plan, "launch"
    if plan.played:
        if state == "in_game" or state in JOINING and waited < JOIN_LIMIT:
            return plan, None  # A short gap, or someone is already rejoining.
        if state == "disconnected" and waited < CODE_WAIT:
            return plan, None
        if state in LEFT:
            return (Plan(), None) if waited >= LEFT_AFTER else (plan, None)
    return plan, "launch" if now >= plan.due else None


def cleared(plan, why, state, now):
    """Whether the reason the game ended allows a rejoin. Returns (plan, allowed)."""
    code = why.get("code")
    if plan.asked or not plan.played:
        return plan, True
    if code is not None and code not in RETRY_CODES:
        return move(plan, "stopped", now, reason="ended", code=code), False
    if state == "disconnected" and code is None and now - plan.since < NO_CODE_WAIT:
        return plan, False
    return plan, True


def launched(plan, why, now):
    return move(plan, "trying", now, tries=plan.tries + 1, asked=False, played=False,
                challenges=why.get("challenges", 0))


def refused(plan, place, why, now):
    """Stop if Roblox wants a security check since the last try. Otherwise nothing changes."""
    if why.get("challenges", 0) > plan.challenges:
        return move(plan, "stopped", now, place=plan.place or place, reason="security")
    return plan


def failed(plan, why, now):
    after = refused(plan, plan.place, why, now)
    return dropped(plan, now) if after is plan else after


def requested(plan, client, now):
    """The user asked. Forget earlier failures. Returns None if no place is known."""
    place = plan.place or client.get("place_id")
    return Plan("lost", now, place, due=now, asked=True) if place else None


def summary(plan, now):
    """What the page shows, or None while there is nothing to say."""
    if plan.phase == "trying":
        return {"phase": "trying", "try": plan.tries, "of": TRIES}
    if plan.phase == "stopped":
        return {"phase": "stopped", "reason": plan.reason, "code": plan.code}
    if plan.phase == "lost" and (plan.tries or plan.asked):
        return {"phase": "waiting", "wait_s": max(0, round(plan.due - now)), "try": plan.tries + 1, "of": TRIES}
    return None
