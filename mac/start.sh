#!/bin/bash
# Bring up what the dashboard needs. EasyAFK.app runs one step at a time and
# shows stderr to the user if a step fails, or stdout as a notification if it works.
# Usage: start.sh vm|dashboard REPO
set -euo pipefail

step=$1
repo=$2
profile=rattle
port=${EASYAFK_PORT:-8765}
url="http://127.0.0.1:$port/"
log="$HOME/Library/Logs/EasyAFK.log"
server_log="$HOME/Library/Logs/EasyAFK-dashboard.log"

# Apps opened from Finder do not get the shell PATH.
export PATH="${EASYAFK_BIN:+$EASYAFK_BIN:}/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
export DOCKER_CONTEXT="colima-$profile"
unset DOCKER_HOST
# Lets the dashboard save Roblox accounts. It lives beside this script in the app.
signin="$(cd "$(dirname "$0")" && pwd)/EasyAFK Sign-in.app/Contents/MacOS/EasyAFK Sign-in"
if [[ -x $signin ]]; then export EASYAFK_SIGNIN=$signin; fi

fail() { printf '%s\n' "$*" >&2; exit 1; }

# macOS can end an app's process group when the app quits. Use a new session.
detached() { python3 -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@"; }

# A VM that froze during sleep can accept connections and never answer.
docker_ready() { perl -e 'alarm shift; exec @ARGV' "${EASYAFK_PROBE_SECONDS:-10}" docker info >/dev/null 2>&1; }

dashboard_ready() {
    local page
    page=$(curl -fsS --noproxy '*' --max-time 2 "$url" 2>/dev/null) || return 1
    [[ $page == *'<title>EasyAFK'* ]]
}

start_vm() {
    if ! docker_ready; then
        detached colima start "$profile" </dev/null >>"$log" 2>&1 ||
            fail "The Docker VM did not start. Details are in $log"
        docker_ready || fail "Docker is not answering in the VM. In Terminal, run: colima restart $profile"
    fi
    docker image inspect tonic-local:dev >/dev/null 2>&1 ||
        fail "EasyAFK needs its first-time setup. In Terminal, run: cd $(printf %q "$repo") && DOCKER_CONTEXT=$DOCKER_CONTEXT ./scripts/offline setup"
}

# Saver moves the memory of idle clients to encrypted swap. The VM forgets it on
# every restart, so ask each time. Clients still run without it, using more memory.
start_swap() {
    perl -e 'alarm shift; exec @ARGV' "${EASYAFK_SWAP_SECONDS:-60}" \
        colima ssh -p "$profile" -- sudo bash -s on auto <"$repo/scripts/host-swap" >>"$log" 2>&1 ||
        echo "Swap is off, so each account uses more memory. Details are in $log"
}

start_dashboard() {
    if dashboard_ready; then return; fi
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN >/dev/null 2>&1; then
        fail "Another program is using port $port, or the dashboard has stopped answering. Quit it and open EasyAFK again."
    fi
    local pid
    : >"$server_log"
    detached "$repo/scripts/dashboard" --port "$port" </dev/null >>"$server_log" 2>&1 &
    pid=$!
    for _ in {1..60}; do
        if dashboard_ready; then return; fi
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.5
    done
    if dashboard_ready; then return; fi
    fail "The dashboard did not start. $(tail -n 1 "$server_log")"
}

mkdir -p "$(dirname "$log")"
[[ -x "$repo/scripts/dashboard" ]] ||
    fail "The EasyAFK folder is not at $repo. If you moved it, run mac/build.sh from its new location."
for tool in docker colima python3; do
    command -v "$tool" >/dev/null || fail "EasyAFK needs $tool. In Terminal, run: brew install docker colima python"
done

case "$step" in
    vm) start_vm; start_swap ;;
    dashboard) start_dashboard ;;
    *) fail "Usage: start.sh vm|dashboard REPO" ;;
esac
