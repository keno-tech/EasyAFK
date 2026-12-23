#!/bin/bash
set -u
cd /home/tonic/Tonic || exit 1
./scripts/check-place --dashboard "$1"
result=$?
if [[ $result != 0 && $result != 130 ]]; then
    read -r -s -p "Client stopped. Press Enter to close." _
fi
exit "$result"
