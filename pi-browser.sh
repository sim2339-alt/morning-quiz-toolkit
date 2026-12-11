#!/usr/bin/env bash
set -e

sudo apt-get update
sudo apt-get install -y chromium python3-venv python3-pip curl

sudo mkdir -p /opt/pi-browser
sudo chown -R "$USER:$USER" /opt/pi-browser

python3 -m venv /opt/pi-browser/venv
/opt/pi-browser/venv/bin/pip install --upgrade pip
/opt/pi-browser/venv/bin/pip install fastapi uvicorn playwright

curl -fsSL https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/pi_browser_server.py -o /opt/pi-browser/server.py

TS_IP=$(tailscale ip -4 | head -n 1 || true)
BIND_HOST="${TS_IP:-127.0.0.1}"

sudo tee /etc/systemd/system/pi-browser.service >/dev/null <<EOF
[Unit]
Description=sinypi Tailscale Playwright Browser Server
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=$USER
Environment=HOME=$HOME
Environment=PI_BROWSER_HOST=$BIND_HOST
Environment=PI_BROWSER_PORT=80
ExecStart=/opt/pi-browser/venv/bin/python /opt/pi-browser/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now pi-browser.service
sleep 2
curl -s "http://${BIND_HOST}:80/health"
echo ""
