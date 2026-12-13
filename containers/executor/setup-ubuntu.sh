#!/bin/bash
# Dedicated fresh Ubuntu 24.04 only. Execute as the first Ubuntu user.
set -euo pipefail
. /etc/os-release
[[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 && "$(id -u)" == 1000 ]]
[[ "$(ps -p 1 -o comm=)" == systemd && -e /sys/fs/cgroup/cgroup.controllers ]]
if command -v docker >/dev/null; then
    echo "Docker already installed. Check existing services before any change." >&2
    exit 1
fi
sudo apt-get update
sudo apt-get install -y ca-certificates curl uidmap dbus-user-session slirp4netns
sudo install -d -m 0755 /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/ubuntu
Suites: noble
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo apt-get update
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-ce-rootless-extras
sudo systemctl disable --now docker.service docker.socket
sudo install -d /etc/systemd/system/user@1000.service.d
printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@1000.service.d/agency.conf >/dev/null
sudo systemctl daemon-reload
sudo loginctl enable-linger "$(id -un)"
echo "Restart this WSL distro before running dockerd-rootless-setuptool.sh install"
