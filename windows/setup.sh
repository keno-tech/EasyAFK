#!/bin/bash
# Never run the Tonic checkout as root.
set -euo pipefail
main() {
    [[ $(id -un) == tonic ]]
    cd "$HOME"
    export GIT_TERMINAL_PROMPT=0
    local revision=a445481d6170feeb05ae4753ec36725cb11c8f9c
    # Installed by the first launcher. Upgrade it if setup has to run again.
    local previous=91018691402dd5082743e7935b5c266187fe4371
    if [[ ! -d Tonic/.git ]]; then
        mkdir -p Tonic
        git -C Tonic init -q
        git -C Tonic remote add origin https://github.com/keno-tech/EasyAFK.git
    fi
    cd Tonic
    local current
    current=$(git rev-parse -q --verify HEAD || true)
    if [[ -z "$current" || "$current" == "$previous" ]]; then
        git fetch --depth=1 origin "$revision"
        git checkout --detach "$revision"
    fi
    [[ $(git rev-parse HEAD) == "$revision" ]] || { echo "Unexpected EasyAFK version. Existing files were left alone."; exit 1; }
    git diff --quiet HEAD --ignore-submodules=all || { echo "Local source changes detected."; exit 1; }
    git submodule update --init --recursive --jobs 4
    [[ -x scripts/dashboard && -x scripts/check-place ]]
    ./scripts/offline setup
    ./scripts/offline smoke
    ./scripts/offline demo
}
main </dev/null
