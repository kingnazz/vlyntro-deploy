#!/usr/bin/env bash
# Install or check the pinned Buildx CLI plugin system-wide in the CI guest. Run inside the guest as root:
#   sudo bash buildx.sh install   # downloads the pinned release, verifies its SHA-256, installs it
#   bash buildx.sh check          # read-only: exits non-zero unless the installed plugin matches the pin
# The download goes to a private temporary directory and is installed only after the checksum matches.
set -euo pipefail
here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=pins.env
. "$here/pins.env"
target=${BUILDX_TARGET:-/usr/local/libexec/docker/cli-plugins/docker-buildx}
case $(uname -m) in
  aarch64|arm64) arch=arm64; sum=$BUILDX_SHA256_ARM64 ;;
  x86_64|amd64) arch=amd64; sum=$BUILDX_SHA256_AMD64 ;;
  *) echo "unsupported architecture $(uname -m)" >&2; exit 2 ;;
esac

check() {
  [[ -x $target ]] || { echo "FAIL buildx: $target missing"; return 1; }
  local actual
  actual=$(sha256sum "$target" | cut -d' ' -f1)
  [[ $actual == "$sum" ]] || { echo "FAIL buildx: $target is $actual, expected $BUILDX_VERSION ($sum)"; return 1; }
  echo "ok   buildx $BUILDX_VERSION ($arch) at $target"
}

case ${1:-check} in
  check) check ;;
  install)
    [[ $(id -u) -eq 0 ]] || { echo "install needs root" >&2; exit 2; }
    if check >/dev/null 2>&1; then check; exit 0; fi
    work=$(mktemp -d); trap 'rm -rf "$work"' EXIT
    curl --proto '=https' --tlsv1.2 -fsSL --retry 3 -o "$work/docker-buildx" \
      "https://github.com/docker/buildx/releases/download/$BUILDX_VERSION/buildx-$BUILDX_VERSION.linux-$arch"
    echo "$sum  $work/docker-buildx" | sha256sum --check --quiet
    install -D -o root -g root -m 0755 "$work/docker-buildx" "$target"
    check ;;
  *) echo "usage: $0 check|install" >&2; exit 2 ;;
esac
