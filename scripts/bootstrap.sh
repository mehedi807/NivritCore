#!/usr/bin/env bash
set -euo pipefail

if [ "${1:-}" != "api" ] && [ "${1:-}" != "worker" ]; then
  echo "Usage: $0 api|worker" >&2
  exit 1
fi
ROLE="$1"

if [ "$EUID" -eq 0 ]; then
  echo "ERROR: Do not run this script as root. Run it as the deployment user." >&2
  exit 1
fi

if ! sudo -n true 2>/dev/null; then
  echo "ERROR: Passwordless sudo is required for this script." >&2
  exit 1
fi

INVOKING_USER="$(id -un)"
TMP_DIR=""
cleanup() {
  if [ -n "$TMP_DIR" ]; then
    rm -rf "$TMP_DIR"
  fi
}
trap cleanup EXIT

echo "==> Installing base packages"
sudo apt-get update
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y ca-certificates curl gnupg ufw fail2ban

echo "==> Installing Docker"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
  sudo systemctl enable --now docker
fi

if ! sudo docker compose version >/dev/null 2>&1; then
  sudo DEBIAN_FRONTEND=noninteractive apt-get install -y docker-compose-plugin || true
fi
if ! sudo docker compose version >/dev/null 2>&1; then
  echo "ERROR: Docker Compose plugin is not available." >&2
  exit 1
fi

if ! getent group docker >/dev/null 2>&1; then
  sudo groupadd docker
fi
if ! id -nG "$INVOKING_USER" | tr ' ' '\n' | grep -qx docker; then
  echo "==> Adding $INVOKING_USER to the docker group"
  sudo usermod -aG docker "$INVOKING_USER"
fi

if [ "$ROLE" = "worker" ] && [ ! -x /usr/local/bin/runsc ]; then
  echo "==> Installing gVisor runsc"
  case "$(uname -m)" in
    x86_64) RUNSC_ARCH="x86_64" ;;
    aarch64|arm64) RUNSC_ARCH="arm64" ;;
    *)
      echo "ERROR: Unsupported architecture: $(uname -m)" >&2
      exit 1
      ;;
  esac

  TMP_DIR="$(mktemp -d)"
  RUNSC_URL="https://storage.googleapis.com/gvisor/releases/release/latest/${RUNSC_ARCH}"

  if curl -fsSL "$RUNSC_URL/runsc" -o "$TMP_DIR/runsc" 2>/dev/null \
    && curl -fsSL "$RUNSC_URL/runsc.sha512" -o "$TMP_DIR/runsc.sha512" 2>/dev/null \
    && curl -fsSL "$RUNSC_URL/containerd-shim-runsc-v1" -o "$TMP_DIR/containerd-shim-runsc-v1" 2>/dev/null \
    && curl -fsSL "$RUNSC_URL/containerd-shim-runsc-v1.sha512" -o "$TMP_DIR/containerd-shim-runsc-v1.sha512" 2>/dev/null; then
    (
      cd "$TMP_DIR"
      sha512sum -c runsc.sha512
      sha512sum -c containerd-shim-runsc-v1.sha512
    )
    chmod +x "$TMP_DIR/runsc" "$TMP_DIR/containerd-shim-runsc-v1"
    sudo mv "$TMP_DIR/runsc" "$TMP_DIR/containerd-shim-runsc-v1" /usr/local/bin/
    sudo chown root:root /usr/local/bin/runsc /usr/local/bin/containerd-shim-runsc-v1
  else
    echo "==> Downloading current gVisor release tarball"
    if ! command -v zstd >/dev/null 2>&1; then
      sudo DEBIAN_FRONTEND=noninteractive apt-get install -y zstd
    fi
    curl -fsSL "$RUNSC_URL/gvisor.tar.zstd" -o "$TMP_DIR/gvisor.tar.zstd"
    curl -fsSL "$RUNSC_URL/gvisor.tar.zstd.sha512" -o "$TMP_DIR/gvisor.tar.zstd.sha512"
    (
      cd "$TMP_DIR"
      sha512sum -c gvisor.tar.zstd.sha512
    )
    mkdir -p "$TMP_DIR/extract"
    tar --zstd -xf "$TMP_DIR/gvisor.tar.zstd" -C "$TMP_DIR/extract"
    chmod +x "$TMP_DIR/extract/runsc" "$TMP_DIR/extract/containerd-shim-runsc-v1"
    sudo mv "$TMP_DIR/extract/runsc" "$TMP_DIR/extract/containerd-shim-runsc-v1" /usr/local/bin/
    sudo chown root:root /usr/local/bin/runsc /usr/local/bin/containerd-shim-runsc-v1
    if [ -d "$TMP_DIR/extract/gvisor-bin" ]; then
      sudo rm -rf /usr/local/bin/gvisor-bin
      sudo mv "$TMP_DIR/extract/gvisor-bin" /usr/local/bin/gvisor-bin
      sudo chown -R root:root /usr/local/bin/gvisor-bin
    fi
  fi

  sudo /usr/local/bin/runsc install
  sudo systemctl reload docker

  if ! sudo docker info 2>/dev/null | grep -E 'Runtimes:.*runsc' >/dev/null; then
    echo "ERROR: Docker did not register the runsc runtime." >&2
    sudo docker info >&2 || true
    exit 1
  fi
  verify_output="$(sudo docker run --rm --runtime=runsc hello-world 2>&1)" || {
    echo "ERROR: gVisor runtime verification failed:" >&2
    printf '%s\n' "$verify_output" >&2
    exit 1
  }
fi

echo "==> Configuring ufw"
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp
sudo ufw --force enable

echo "==> Creating directories"
sudo mkdir -p /opt/nivritcore
sudo chown "$INVOKING_USER":"$INVOKING_USER" /opt/nivritcore
if [ "$ROLE" = "worker" ]; then
  sudo mkdir -p /var/lib/nivritcore
fi

echo
echo "Bootstrap complete"
echo "Role: $ROLE"
echo "Docker: $(sudo docker --version)"
if [ "$ROLE" = "worker" ]; then
  echo "runsc: $(/usr/local/bin/runsc --version 2>/dev/null | sed -n '1p' || true)"
fi
echo "ufw: $(sudo ufw status | sed -n '1p')"
