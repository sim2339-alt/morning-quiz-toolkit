#!/usr/bin/env bash
# sinymini 평일(월~금) 새벽 05:30 안전 종료 -> 05:55 자동 기상 (rtcwake -m off)
set -euo pipefail

if [ "$(id -u)" -eq 0 ]; then
  SUDO() { "$@"; }
else
  SUDO() { sudo "$@"; }
fi

SUDO tee /usr/local/sbin/sinymini-rest.sh >/dev/null <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
TS_IP="$(tailscale ip -4 2>/dev/null | awk 'NR==1 {print}' || echo 127.0.0.1)"

is_busy() {
  local port="$1" json
  json="$(curl -fs --max-time 3 "http://${TS_IP}:${port}/health" 2>/dev/null || true)"
  [ -n "$json" ] || return 1
  python3 -c 'import json,sys; sys.exit(0 if json.load(sys.stdin).get("busy") else 1)' <<<"$json" 2>/dev/null
}

# 최대 5분(30초 x 10회) 동안 :80, :81 유휴 대기
for _ in $(seq 1 10); do
  if ! is_busy 80 && ! is_busy 81; then
    break
  fi
  sleep 30
done

if is_busy 80 || is_busy 81; then
  logger -t sinymini-rest "05:30 휴식 건너뜀: 서버가 아직 사용 중(busy=true)"
  exit 0
fi

logger -t sinymini-rest "05:30 안전 종료 후 25분 뒤(05:55) 자동 기상 예약"
exec /usr/sbin/rtcwake -m off -s 1500
EOF
SUDO chmod 0755 /usr/local/sbin/sinymini-rest.sh

SUDO tee /etc/systemd/system/sinymini-rest.service >/dev/null <<'EOF'
[Unit]
Description=sinymini daily 05:30 rest and 05:55 wake via rtcwake

[Service]
Type=oneshot
ExecStart=/usr/local/sbin/sinymini-rest.sh
EOF

SUDO tee /etc/systemd/system/sinymini-rest.timer >/dev/null <<'EOF'
[Unit]
Description=Run sinymini-rest Mon..Fri at 05:30

[Timer]
OnCalendar=Mon..Fri *-*-* 05:30:00
Persistent=false

[Install]
WantedBy=timers.target
EOF

SUDO systemctl daemon-reload
SUDO systemctl enable --now sinymini-rest.timer
systemctl list-timers sinymini-rest.timer --no-pager
