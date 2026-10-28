#!/usr/bin/env bash
# Installs the agent as a systemd service (starts on boot, restarts on crash).
#   sudo bash scripts/install_service_linux.sh            # install + start
#   sudo bash scripts/install_service_linux.sh uninstall
# Start/stop: sudo systemctl start|stop|status personal-agent ; logs: journalctl -u personal-agent -f
set -euo pipefail

NAME=personal-agent
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RUN_USER="${SUDO_USER:-$USER}"
UNIT=/etc/systemd/system/$NAME.service

if [[ "${1:-}" == "uninstall" ]]; then
  systemctl disable --now $NAME || true
  rm -f "$UNIT"
  systemctl daemon-reload
  echo "Removed $NAME."
  exit 0
fi

[[ -x "$ROOT/.venv/bin/python" ]] || { echo "Create the virtualenv first (see README)"; exit 1; }

cat > "$UNIT" <<EOF
[Unit]
Description=Personal WhatsApp AI agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$ROOT
ExecStart=$ROOT/.venv/bin/python $ROOT/scripts/run_service.py
Restart=always
RestartSec=5
KillSignal=SIGTERM
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now $NAME
echo "Installed and started $NAME. Logs: journalctl -u $NAME -f  (and $ROOT/data/logs/)"
echo "Keep the machine awake: sudo systemctl mask sleep.target suspend.target hibernate.target hybrid-sleep.target"
