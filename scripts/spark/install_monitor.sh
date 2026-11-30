#!/usr/bin/env bash
# Jednorázová instalace hlášení procesů (Admin → Monitoring) na Sparku:
#   bash ~/tradezer/app/scripts/spark/install_monitor.sh
# Zapne uživatelskou službu tradezer-monitor. Ostatních služeb se nedotýká.
set -euo pipefail

T="$HOME/tradezer"
UNIT="$HOME/.config/systemd/user/tradezer-monitor.service"

git -C "$T/app" pull -q --ff-only
python3 "$T/app/data/process_monitor.py" --dry-run > /dev/null && echo "zkouška bez odeslání: OK"

cat > "$UNIT" <<'EOF'
[Unit]
Description=Tradezer monitoring procesů (hlášení do Admin → Monitoring)
After=network-online.target

[Service]
EnvironmentFile=%h/tradezer/scans.env
ExecStartPre=-/usr/bin/git -C %h/tradezer/app pull -q --ff-only
ExecStart=/usr/bin/python3 %h/tradezer/app/data/process_monitor.py --loop 120
Restart=always
RestartSec=60
Nice=10

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now tradezer-monitor.service
sleep 15
journalctl --user -u tradezer-monitor -n 5 --no-pager -o cat
