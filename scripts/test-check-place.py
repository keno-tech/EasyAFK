"""Exercise the check-place report in isolation, with no Docker, network or session."""
import subprocess
import tempfile
from pathlib import Path

script = Path(__file__).with_name("check-place").read_text()
assert "--ulimit core=1:1" in script, "Use the Linux core limit that also suppresses WSL's piped dumps"
report = script.split("    unset session\n", 1)[1].split("\n' check-place", 1)[0]
held = "[deeplink] outcome: Held\n[progress] "
summary = "[engine] run complete: home_ready=1 games_loaded=1 flags_failed=0 last_place="
start = "[launch] nativeAppBridgeV2StartGameWithParam -> 1\n"
cases = [
    (start + "[launch] nativeOnExperienceSessionResume", "nativeOnExperienceSessionResume returned.", 1),
    (start + "[launch] nativeOnFragmentStart failed: PRIVATE", "nativeOnFragmentStart failed.", 1),
    (start, "nativeOnFragmentStart completion not recorded.", 1),
    (start + "[engine] run complete: home_ready=0 games_loaded=0 flags_failed=0 last_place=0", "Home readiness was never reported", 1),
    ("[engine] version 2.749.0.1427", "Engine version: 2.749.0.1427", 1),
    ("[launch] Game.launch arrived: placeId 123, carrying [PRIVATE]", "contained the requested", 1),
    ("[launch] Game.launch arrived: placeId 1234, carrying [PRIVATE]", "contained a different", 1),
    ("[launch] nativeAppBridgeV2StartGameWithParam -> -2", "Native game-start result: -2", 1),
    ("[roblox] exitGameWithError(773)", "exitGameWithError code: 773", 1),
    ("[roblox] app bridge: OPEN_CAPTCHA_VIEW PRIVATE", "human verification", 1),
    ("[roblox] exitGameWithError(PRIVATE)", "Connection status unknown", 1),
    ("[launch] nativeAppBridgeV2StartGameWithParam -> 5 PRIVATE", "Game start returned", 1),
    ("[game] joined place 123 (universe PRIVATE)", "Client reported joining", 0),
    ("[game] joined place 1234 (universe PRIVATE)", "different place", 1),
    (summary + "123", "loading the requested place", 1),
    (summary + "1234", "different place", 1),
    ("[game] server PRIVATE", "Server activity", 1),
    ("[game] disconnected: PRIVATE", "disconnect", 1),
    (held + "ready=false signed_in=false launch_received=false", "did not report ready", 1),
    (held + "ready=true signed_in=false launch_received=false", "in-game sign-in", 1),
    (held + "ready=true signed_in=true launch_received=false", "no launch request", 1),
    (held + "ready=true signed_in=true launch_received=true", "Launch request received", 1),
    ("[launch] nativeAppBridgeV2StartGameWithParam failed: PRIVATE", "start error", 1),
    ("[identity] authenticated lookup: set_cookie=no", "Connection status unknown", 1),
    ("[identity] authenticated lookup failed: PRIVATE", "Account lookup failed", 1),
]
with tempfile.TemporaryDirectory() as tmp:
    logs = Path(tmp, ".local/share/tonic/profiles/test/data/files/appData/logs")
    logs.mkdir(parents=True)
    (logs / "client.log").write_text(
        "UDMUX Address PRIVATE\nSignalR HTTP 401\n"
        "GameJoinUtil HTTP 403 PRIVATE\nJoinScript timed out PRIVATE\n"
    )
    for log, message, code in cases:
        Path(tmp, "run.log").write_text("PRIVATE\x00\n" + log + "\n")
        run = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", "status=0\n" + report, "test", "123"],
            cwd=tmp, capture_output=True, text=True,
        )
        assert run.returncode == code and message in run.stdout, (message, run)
        assert "PRIVATE" not in run.stdout + run.stderr
        if code:
            assert "network marker" in run.stdout
            assert "Join-related HTTP status: 403" in run.stdout
            assert "Join-related network failure" in run.stdout
            assert "401" not in run.stdout
print(f"{len(cases)} report checks passed")
