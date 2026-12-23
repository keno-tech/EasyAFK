#!/bin/bash
# Runs as root in the private imported distro only.
set -euo pipefail
main() {
    [[ $(getconf PAGESIZE) == 4096 ]] || { echo "EasyAFK needs 4 KiB Linux pages."; exit 1; }
    [[ $(uname -r) == *WSL2* || $(uname -r) == *wsl2* ]] || { echo "WSL 2 is required."; exit 1; }
    if [[ ! -e /var/lib/tonic-prereqs-v2 ]]; then
        export DEBIAN_FRONTEND=noninteractive
        apt-get -o Acquire::Retries=3 update
        apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
            ca-certificates git python3 docker.io iptables procps cryptsetup-bin kmod
        if ! command -v docker >/dev/null; then apt-get install -y docker-cli; fi
        if apt-cache show docker-buildx >/dev/null 2>&1; then apt-get install -y docker-buildx; fi
        if ! id tonic >/dev/null 2>&1; then useradd --create-home --shell /bin/bash tonic; fi
        usermod -aG docker tonic
        touch /var/lib/tonic-prereqs-v2
    fi
    if ! docker info >/dev/null 2>&1; then
        if [[ -d /run/systemd/system ]]; then
            systemctl start docker
        else
            # Imported distros can run with WSL init rather than systemd.
            nohup dockerd </dev/null >/var/log/tonic-docker.log 2>&1 &
        fi
    fi
    for _ in {1..60}; do
        if docker info >/dev/null 2>&1; then return 0; fi
        sleep 1
    done
    echo "Docker Engine did not become ready."
    exit 1
}
main </dev/null
