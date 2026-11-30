#!/usr/bin/env bash
# PlexMon installer for Rocky Linux / RHEL 9. Run from the unpacked folder:
#   sudo ./install.sh
set -euo pipefail

if [[ $EUID -ne 0 ]]; then
  echo "Please run as root: sudo ./install.sh" >&2
  exit 1
fi

SRC="$(cd "$(dirname "$0")" && pwd)"
PORT=8787

echo "==> Installing packages (python3, smartmontools, pciutils)"
dnf install -y python3 smartmontools pciutils

# Intel Quick Sync load needs intel_gpu_top (igt-gpu-tools, from EPEL).
if lspci -nn 2>/dev/null | grep -Ei 'vga|display' | grep -qi '8086'; then
  echo "==> Intel GPU found - trying to install igt-gpu-tools for Quick Sync load"
  dnf install -y epel-release >/dev/null 2>&1 || true
  dnf install -y igt-gpu-tools >/dev/null 2>&1 \
    && echo "    igt-gpu-tools installed" \
    || echo "    igt-gpu-tools not available - GPU card will show clock-based load instead"
fi

echo "==> Copying files to /opt/plexmon"
install -d /opt/plexmon/static /etc/plexmon /var/lib/plexmon
install -m 0755 "$SRC/plexmon.py" /opt/plexmon/plexmon.py
install -m 0644 "$SRC/static/index.html" /opt/plexmon/static/index.html
if [[ ! -f /etc/plexmon/config.json ]]; then
  install -m 0600 "$SRC/config.example.json" /etc/plexmon/config.json
else
  echo "    keeping existing /etc/plexmon/config.json"
fi
PORT=$(python3 -c 'import json;print(json.load(open("/etc/plexmon/config.json")).get("port",8787))')

echo "==> Installing systemd service"
install -m 0644 "$SRC/plexmon.service" /etc/systemd/system/plexmon.service
systemctl daemon-reload
systemctl enable plexmon.service
systemctl restart plexmon.service

if systemctl is-active --quiet firewalld; then
  echo "==> Opening port ${PORT}/tcp in firewalld"
  firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null
  firewall-cmd --reload >/dev/null
fi

sleep 2
if systemctl is-active --quiet plexmon; then
  IP=$(hostname -I | awk '{print $1}')
  echo
  echo "PlexMon is running:  http://${IP}:${PORT}/"
  echo "Logs:                journalctl -u plexmon -f"
else
  echo "PlexMon failed to start - check: journalctl -u plexmon -n 50" >&2
  exit 1
fi
