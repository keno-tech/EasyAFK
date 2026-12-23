#!/bin/bash
# Runs as root in the private imported distro only, right after host-swap turned on encrypted swap.
# WSL adds its own unencrypted swap file. Client memory holds the session, so Saver
# saves memory only when no swap like that is in use. WSL brings it back when it restarts.
set -euo pipefail
[[ $(uname -r) == *WSL2* || $(uname -r) == *wsl2* ]] || { echo "WSL 2 is required."; exit 1; }
ours=$(readlink -f /dev/mapper/tonic-swap)
grep -q "^$ours " /proc/swaps || { echo "Encrypted swap is off."; exit 1; }
for device in $(awk -v ours="$ours" 'NR > 1 && $1 != ours { print $1 }' /proc/swaps); do
    swapoff "$device"
done
