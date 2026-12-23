#!/bin/bash
# Usage: client.sh <place-id> [handoff]. The handoff names a waiting saved session, not the session itself.
set -u
cd /home/tonic/Tonic || exit 1
if [[ -n ${2:-} ]]; then
    python3 /home/tonic/session.py use "$2" "$1"
else
    ./scripts/check-place --dashboard "$1"
fi
result=$?
if [[ $result != 0 && $result != 130 ]]; then
    read -r -s -p "Client stopped. Press Enter to close." _
fi
exit "$result"
