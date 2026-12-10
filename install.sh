#!/usr/bin/env bash
set -Eeuo pipefail

APP_NAME="netspeed"
INSTALL_DIR="/opt/netspeed"
SERVICE_FILE="/etc/systemd/system/netspeed.service"
ENV_FILE="/etc/default/netspeed"
SOURCE_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
PORT="${1:-80}"

usage() {
  cat <<'USAGE'
Usage: sudo ./install.sh [PORT]

Install NetSpeed on Ubuntu Server or Debian with systemd.
PORT defaults to 80; choose a TCP port from 1 to 65535.
USAGE
}

if [[ "${PORT}" == "--help" || "${PORT}" == "-h" ]]; then
  usage
  exit 0
fi
if [[ "$#" -gt 1 ]]; then
  usage >&2
  exit 2
fi
if [[ ! "${PORT}" =~ ^[0-9]{1,5}$ ]]; then
  echo "Error: PORT must be an integer between 1 and 65535." >&2
  usage >&2
  exit 2
fi
PORT_NUMBER=$((10#${PORT}))
if (( PORT_NUMBER < 1 || PORT_NUMBER > 65535 )); then
  echo "Error: PORT must be an integer between 1 and 65535." >&2
  usage >&2
  exit 2
fi
PORT="${PORT_NUMBER}"
if (( EUID != 0 )); then
  echo "Error: run this installer with sudo or as root." >&2
  exit 1
fi
if [[ ! -f "${SOURCE_DIR}/server.py" || ! -d "${SOURCE_DIR}/static" ]]; then
  echo "Error: server.py and static/ must be alongside install.sh." >&2
  exit 1
fi
if [[ ! -f /etc/os-release ]]; then
  echo "Error: cannot identify this Linux distribution." >&2
  exit 1
fi
# shellcheck disable=SC1091
source /etc/os-release
if [[ "${ID:-}" != "ubuntu" && "${ID:-}" != "debian" ]]; then
  echo "Error: this installer supports Ubuntu Server and Debian." >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "Error: systemd is required to install the service." >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3
if ! python3 -c 'import sys; raise SystemExit(sys.version_info < (3, 8))'; then
  echo "Error: NetSpeed requires Python 3.8 or newer." >&2
  exit 1
fi

if ! getent group "${APP_NAME}" >/dev/null 2>&1; then
  groupadd --system "${APP_NAME}"
fi
if ! id -u "${APP_NAME}" >/dev/null 2>&1; then
  useradd --system --gid "${APP_NAME}" --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "${APP_NAME}"
fi

install -d -o root -g "${APP_NAME}" -m 0750 "${INSTALL_DIR}"
install -d -o root -g "${APP_NAME}" -m 0750 "${INSTALL_DIR}/static"
install -o root -g "${APP_NAME}" -m 0640 "${SOURCE_DIR}/server.py" "${INSTALL_DIR}/server.py"
install -o root -g "${APP_NAME}" -m 0640 "${SOURCE_DIR}/static/index.html" "${INSTALL_DIR}/static/index.html"
install -o root -g "${APP_NAME}" -m 0640 "${SOURCE_DIR}/static/styles.css" "${INSTALL_DIR}/static/styles.css"
install -o root -g "${APP_NAME}" -m 0640 "${SOURCE_DIR}/static/app.js" "${INSTALL_DIR}/static/app.js"

if [[ ! -e "${ENV_FILE}" ]]; then
  cat >"${ENV_FILE}" <<EOF
NETSPEED_HOST=0.0.0.0
NETSPEED_PORT=${PORT}
NETSPEED_SERVER_NAME="Self-hosted server"
NETSPEED_MAX_WORKERS=32
EOF
  chown root:root "${ENV_FILE}"
  chmod 0644 "${ENV_FILE}"
else
  if [[ "$#" -eq 1 ]]; then
    if grep -q '^NETSPEED_PORT=' "${ENV_FILE}"; then
      sed -i "s/^NETSPEED_PORT=.*/NETSPEED_PORT=${PORT}/" "${ENV_FILE}"
    else
      printf '\nNETSPEED_PORT=%s\n' "${PORT}" >>"${ENV_FILE}"
    fi
  fi
  echo "Keeping existing ${ENV_FILE} settings."
fi

chown root:root "${ENV_FILE}"
chmod 0644 "${ENV_FILE}"
EFFECTIVE_PORT="$(awk -F= '/^NETSPEED_PORT=[0-9]+$/ { print $2; exit }' "${ENV_FILE}")"
EFFECTIVE_PORT="${EFFECTIVE_PORT:-${PORT}}"

cat >"${SERVICE_FILE}" <<'UNIT'
[Unit]
Description=NetSpeed self-hosted network speed test
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=netspeed
Group=netspeed
EnvironmentFile=/etc/default/netspeed
WorkingDirectory=/opt/netspeed
ExecStart=/usr/bin/python3 /opt/netspeed/server.py
Restart=on-failure
RestartSec=2s
TimeoutStopSec=15s
KillSignal=SIGINT
UMask=0027
LimitNOFILE=4096
TasksMax=80

# Least-privilege sandbox; the app only reads its own code and serves sockets.
NoNewPrivileges=true
PrivateTmp=true
PrivateDevices=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectKernelLogs=true
ProtectControlGroups=true
ProtectClock=true
ProtectHostname=true
LockPersonality=true
MemoryDenyWriteExecute=true
RestrictSUIDSGID=true
RestrictRealtime=true
RemoveIPC=true
# Only this capability is needed for an unprivileged process to bind low ports.
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
SystemCallArchitectures=native

[Install]
WantedBy=multi-user.target
UNIT
chmod 0644 "${SERVICE_FILE}"

systemctl daemon-reload
systemctl enable netspeed.service
if systemctl is-active --quiet netspeed.service; then
  systemctl restart netspeed.service
else
  systemctl start netspeed.service
fi

cat <<EOF

NetSpeed is installed and running.
  Address:  http://<server-ip>:${EFFECTIVE_PORT}/
  Service:  systemctl status netspeed
  Logs:     journalctl -u netspeed -f
  Settings: ${ENV_FILE}

If UFW is enabled, allow the chosen port from trusted networks, for example:
  sudo ufw allow ${EFFECTIVE_PORT}/tcp

For public use, put the service behind HTTPS. See deploy/nginx.conf and the
Ubuntu Server setup steps in README.md. The built-in server is intended for
trusted networks or a TLS-terminating reverse proxy.
EOF
