#!/bin/bash
# Never run the Tonic checkout as root.
set -euo pipefail
main() {
    [[ $(id -un) == tonic ]]
    cd "$HOME"
    export GIT_TERMINAL_PROMPT=0
    local revision=8e3cbc489b8183142451aeeba501867eb074ce74
    # Installed by earlier launchers.
    local previous=" 91018691402dd5082743e7935b5c266187fe4371 a445481d6170feeb05ae4753ec36725cb11c8f9c 05e8df1bc63bccd7e45e842d81b3d2795a1824a7 90647ee8f4ad387b86e56c940f0c5392555f7c63 "
    if [[ ! -d Tonic/.git ]]; then
        mkdir -p Tonic
        git -C Tonic init -q
        git -C Tonic remote add origin https://github.com/keno-tech/EasyAFK.git
    fi
    cd Tonic
    local current
    current=$(git rev-parse -q --verify HEAD || true)
    # The launcher writes its own copy of the dashboard over this one on every start.
    # Files that are new since then would stop the update, so they go too.
    if [[ -n "$current" ]]; then
        git checkout -q HEAD -- dashboard
        git clean -fdq dashboard
    fi
    if [[ -z "$current" || "$previous" == *" $current "* ]]; then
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
