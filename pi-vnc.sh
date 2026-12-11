#!/usr/bin/env bash
set -e

sudo apt-get update
sudo apt-get install -y xvfb x11vnc novnc websockify openbox

sudo tee /usr/local/bin/pi-vnc-start.sh >/dev/null <<'EOF'
#!/usr/bin/env bash
set -e
export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
XVFB_PID=$!
sleep 1
openbox &
x11vnc -display :99 -forever -shared -nopw -localhost -rfbport 5900 &
exec websockify --web=/usr/share/novnc 6080 localhost:5900
EOF
sudo chmod +x /usr/local/bin/pi-vnc-start.sh

sudo tee /etc/systemd/system/pi-vnc.service >/dev/null <<EOF
[Unit]
Description=sinypi noVNC Virtual Display (:99 -> 6080)
After=network-online.target

[Service]
Type=simple
User=$USER
Environment=HOME=$HOME
ExecStart=/usr/local/bin/pi-vnc-start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now pi-vnc.service
sleep 2
echo "noVNC ready on port 6080"
