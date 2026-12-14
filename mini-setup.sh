#!/usr/bin/env bash
# =============================================================================
#  mini-setup.sh — sinymini (T9 미니 PC, Ubuntu 24.04 x86_64) 원클릭 풀세트 설치
#
#  1) Tailscale exit node용 IP 포워딩
#  2) 원격 데스크톱(xrdp)·noVNC·한글 입력기(fcitx5) 패키지 설치
#  3) ssh · xrdp 활성화
#  4) Playwright Chromium 기반 브라우저 서버 (/opt/pi-browser)
#  5) pi-browser.service · pi-vnc.service 등록·시작 + 동작 확인
#
#  실행 (Ubuntu 24.04 데스크톱 터미널에서)
#    curl -fsSL https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/mini-setup.sh -o /tmp/mini-setup.sh
#    bash /tmp/mini-setup.sh
#
#  - sudo bash로 실행해도 되고 일반 계정으로 실행해도 안에서 sudo를 붙입니다.
#  - 몇 번을 다시 실행해도 같은 결과가 되도록 작성했습니다(멱등).
# =============================================================================
set -euo pipefail

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main}"
PI_DIR="/opt/pi-browser"
PI_PORT="80"

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[x] %s\033[0m\n' "$*" >&2; exit 1; }

# --------------------------------------------------------------- 0) 실행 계정
step "0/7 실행 계정 확인"
if [ "$(id -u)" -eq 0 ]; then
  SUDO() { "$@"; }
  RUN_USER="${SUDO_USER:-}"
  [ -z "$RUN_USER" ] && RUN_USER="$(awk -F: '$3>=1000 && $3<60000 {print $1; exit}' /etc/passwd)"
else
  SUDO() { sudo "$@"; }
  RUN_USER="$(id -un 2>/dev/null || true)"
fi
RUN_USER="${PI_USER:-$RUN_USER}"
[ -n "${RUN_USER:-}" ] && [ "$RUN_USER" != "root" ] \
  || die "일반 사용자 계정을 찾지 못했습니다. 'PI_USER=<계정명> bash mini-setup.sh'로 지정해 주세요."
RUN_HOME="$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "${RUN_HOME:-}" ] && [ -d "$RUN_HOME" ] || die "'$RUN_USER' 계정의 홈 디렉터리를 찾지 못했습니다."
info "대상 계정: $RUN_USER  (홈: $RUN_HOME)"

# 지정 계정 자격으로 명령 실행 (파이썬 venv·Playwright 브라우저를 그 계정 소유로)
as_user() {
  if [ "$(id -un)" = "$RUN_USER" ]; then
    ( cd "$RUN_HOME" && HOME="$RUN_HOME" bash -c "$1" )
  else
    sudo -u "$RUN_USER" -H bash -c "cd '$RUN_HOME' && $1"
  fi
}

# 지정 계정 홈 안의 파일을 그 계정 소유로 쓰기
set_home_file() {
  local dest="$1"
  SUDO mkdir -p "$(dirname "$dest")"
  SUDO tee "$dest" >/dev/null
  SUDO chown "$RUN_USER" "$dest"
}

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export DEBCONF_NONINTERACTIVE_SEEN=true
APT_LOCK=(-o DPkg::Lock::Timeout=600)
APT_CONF=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

# ------------------------------------------------ 1) Tailscale IP 포워딩 설정
step "1/7 Tailscale exit node IP 포워딩"
SUDO tee /etc/sysctl.d/99-tailscale.conf >/dev/null <<'EOF'
net.ipv4.ip_forward = 1
net.ipv6.conf.all.forwarding = 1
EOF
SUDO sysctl -p /etc/sysctl.d/99-tailscale.conf

# ------------------------------------------------------- 2) 패키지 설치
step "2/7 패키지 설치 (원격 데스크톱·한글 입력·VNC)"
SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
  apt-get "${APT_LOCK[@]}" update
SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a DEBCONF_NONINTERACTIVE_SEEN=true \
  apt-get "${APT_LOCK[@]}" install -y "${APT_CONF[@]}" \
  openssh-server curl python3-venv python3-pip \
  xvfb x11vnc novnc websockify openbox fonts-nanum \
  xrdp fcitx5 fcitx5-hangul

# ------------------------------------------------- 3) ssh · xrdp 활성화
step "3/7 ssh · xrdp 활성화"
SUDO systemctl enable --now ssh xrdp

# ------------------------------------------- 4) 브라우저 서버 venv/Chromium
step "4/7 브라우저 서버 준비 (Playwright Chromium — snap chromium 충돌 회피)"
SUDO mkdir -p "$PI_DIR"
SUDO chown -R "$RUN_USER" "$PI_DIR"
as_user "python3 -m venv '$PI_DIR/venv'"
as_user "'$PI_DIR/venv/bin/python' -m pip install --quiet --upgrade pip"
as_user "'$PI_DIR/venv/bin/python' -m pip install --quiet fastapi uvicorn playwright"
as_user "'$PI_DIR/venv/bin/playwright' install chromium"
SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
  "$PI_DIR/venv/bin/playwright" install-deps chromium \
  || warn "Playwright 의존성 설치 실패 — chromium 실행 라이브러리를 확인해야 합니다."

# ------------------------------- 5) server.py + pi-browser.service
step "5/7 pi_browser_server.py + pi-browser.service"
SUDO curl -fsSL "$REPO_RAW/pi_browser_server.py" -o "$PI_DIR/server.py"
grep -q "sinypi-browser" "$PI_DIR/server.py" \
  || die "server.py 내려받기가 실패했습니다($REPO_RAW/pi_browser_server.py 확인)."

TS_IP=""
for _ in $(seq 1 10); do
  TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
  [ -n "$TS_IP" ] && break
  sleep 3
done
BIND_HOST="${TS_IP:-127.0.0.1}"
if [ -n "$TS_IP" ]; then
  info "Tailscale IP: $BIND_HOST"
else
  warn "Tailscale IP를 찾지 못했습니다. 127.0.0.1로 묶습니다 — 'tailscale up' 후 이 스크립트를 한 번 더 실행하세요."
fi

SUDO tee /etc/systemd/system/pi-browser.service >/dev/null <<EOF
[Unit]
Description=sinymini Tailscale Playwright Browser Server
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Environment=HOME=$RUN_HOME
Environment=PI_BROWSER_HOST=$BIND_HOST
Environment=PI_BROWSER_PORT=$PI_PORT
ExecStart=$PI_DIR/venv/bin/python $PI_DIR/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

SUDO systemctl daemon-reload
SUDO systemctl enable --now pi-browser.service

# 원격 종료(POST /shutdown)용 NOPASSWD 규칙 — 검증 통과할 때만 등록
SHUTDOWN_RULE="/tmp/pi-browser-shutdown.rule"
printf '%s ALL=(root) NOPASSWD: /sbin/shutdown, /usr/sbin/shutdown\n' "$RUN_USER" > "$SHUTDOWN_RULE"
if SUDO visudo -cf "$SHUTDOWN_RULE" >/dev/null 2>&1; then
  SUDO install -m 0440 -o root -g root "$SHUTDOWN_RULE" /etc/sudoers.d/pi-browser-shutdown
  info "원격 종료(/shutdown) sudo 규칙 등록"
else
  warn "sudoers 규칙 검증 실패 — 원격 종료(POST /shutdown)만 사용할 수 없습니다."
fi
rm -f "$SHUTDOWN_RULE"

# --------------------------------------------- 6) noVNC 가상 디스플레이
step "6/7 noVNC 가상 디스플레이 (:99 → 6080)"
SUDO tee /usr/local/bin/pi-vnc-start.sh >/dev/null <<'EOF'
#!/usr/bin/env bash
set -e
export DISPLAY=:99
Xvfb :99 -screen 0 1280x900x24 -nolisten tcp &
sleep 1
openbox &
# 한글 입력기 (fcitx5) — 설치돼 있으면 띄우고, 없으면 조용히 넘어간다
export GTK_IM_MODULE=fcitx QT_IM_MODULE=fcitx XMODIFIERS=@im=fcitx
command -v fcitx5 >/dev/null 2>&1 && fcitx5 -d >/dev/null 2>&1 || true
x11vnc -display :99 -forever -shared -nopw -localhost -rfbport 5900 &
exec websockify --web=/usr/share/novnc 6080 localhost:5900
EOF
SUDO chmod +x /usr/local/bin/pi-vnc-start.sh

SUDO tee /etc/systemd/system/pi-vnc.service >/dev/null <<EOF
[Unit]
Description=sinymini noVNC Virtual Display (:99 -> 6080)
After=network-online.target

[Service]
Type=simple
User=$RUN_USER
Environment=HOME=$RUN_HOME
ExecStart=/usr/local/bin/pi-vnc-start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

SUDO systemctl daemon-reload
SUDO systemctl enable --now pi-vnc.service

# fcitx5 한글 입력 기본 프로필 (기존 사용자 설정은 건드리지 않음)
if [ ! -f "$RUN_HOME/.config/fcitx5/profile" ]; then
  {
    printf '%s\n' '[Groups/0]' 'Name=Default' 'Default Layout=us' 'DefaultIM=keyboard-us' ''
    printf '%s\n' '[Groups/0/Items/0]' 'Name=keyboard-us' 'Layout=' ''
    printf '%s\n' '[Groups/0/Items/1]' 'Name=hangul' 'Layout=' ''
    printf '%s\n' '[GroupOrder]' '0=Default'
  } | set_home_file "$RUN_HOME/.config/fcitx5/profile"
  info "fcitx5 프로필 생성 (한글 입력기 포함)"
fi
as_user "command -v im-config >/dev/null 2>&1 && im-config -n fcitx5 >/dev/null 2>&1 || true"

# ------------------------------------------------------------- 7) 확인
step "7/7 동작 확인"
HEALTH_URL="http://${BIND_HOST}:${PI_PORT}/health"
health=""
for _ in $(seq 1 20); do
  health="$(curl -s --max-time 3 "$HEALTH_URL" || true)"
  [ -n "$health" ] && break
  sleep 3
done
echo "health: ${health:-<응답 없음>}"
echo ""
echo "서비스 상태:"
for svc in pi-browser pi-vnc xrdp ssh; do
  printf '  %-11s %s\n' "$svc" "$(systemctl is-active "$svc" 2>/dev/null || true)"
done
echo ""
echo "접속 주소:"
echo "  · 브라우저 서버  $HEALTH_URL"
echo "  · noVNC         http://${BIND_HOST}:6080/vnc.html"
echo "  · 원격 데스크톱 $BIND_HOST:3389 (RDP)"

if [ -z "$health" ]; then
  warn "브라우저 서버가 응답하지 않습니다. 'journalctl -u pi-browser -n 50 --no-pager'로 로그를 확인하세요."
  exit 1
fi
echo ""
echo "설치 완료."
