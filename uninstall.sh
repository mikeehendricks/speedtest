#!/usr/bin/env bash
set -Eeuo pipefail

if (( EUID != 0 )); then
  echo "Error: run this uninstaller with sudo or as root." >&2
  exit 1
fi

systemctl disable --now netspeed-update-check.timer 2>/dev/null || true
systemctl stop netspeed-update-check.service 2>/dev/null || true
systemctl disable --now netspeed.service 2>/dev/null || true
rm -f /etc/systemd/system/netspeed.service
rm -f /etc/systemd/system/netspeed-update-check.service
rm -f /etc/systemd/system/netspeed-update-check.timer
rm -f /etc/default/netspeed
rm -f /usr/local/sbin/netspeed-update
rm -f /usr/local/libexec/netspeed-update.py
systemctl daemon-reload
rm -rf -- /opt/netspeed

if id -u netspeed >/dev/null 2>&1; then
  userdel netspeed
fi
if getent group netspeed >/dev/null 2>&1; then
  groupdel netspeed
fi

cat <<'DONE'
NetSpeed application files, update command, timer, and systemd units were removed.
Python 3 and any Nginx/TLS configuration were left in place.
DONE
