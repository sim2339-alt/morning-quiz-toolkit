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
  tigervnc-standalone-server tigervnc-common novnc websockify openbox \
  autocutsel dbus-x11 fonts-nanum locales \
  xrdp fcitx5 fcitx5-hangul

# 배포판에서 제공하는 입력기 프런트엔드만 추가한다.
for pkg in fcitx5-frontend-gtk3 fcitx5-frontend-gtk4 fcitx5-frontend-qt5; do
    if apt-cache show "$pkg" >/dev/null 2>&1; then
        SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a \
            apt-get "${APT_LOCK[@]}" install -y "${APT_CONF[@]}" "$pkg" || true
    fi
done

# locale -a는 UTF-8을 utf8로 표시하기도 한다.
has_korean_locale() {
    locale -a 2>/dev/null | grep -Eiq '^ko_KR\.utf-?8$'
}

# 한국어 로캘 생성에 실패해도 UTF-8 환경을 유지한다.
if ! has_korean_locale; then
    if [[ -f /etc/locale.gen ]]; then
        SUDO sed -i -E 's/^[[:space:]#]*ko_KR\.UTF-8[[:space:]]+UTF-8[[:space:]]*$/ko_KR.UTF-8 UTF-8/' /etc/locale.gen || true
    fi
    if command -v locale-gen >/dev/null 2>&1; then
        SUDO locale-gen || true
    fi
    if ! has_korean_locale; then
        SUDO localedef -i ko_KR -f UTF-8 ko_KR.UTF-8 || true
    fi
fi
SESSION_LOCALE=C.UTF-8
if has_korean_locale; then
    SESSION_LOCALE=ko_KR.UTF-8
fi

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

# 별도 서비스에서 실행되는 Chromium에도 같은 입력 환경을 적용한다.
# pi-browser.service는 pi-vnc.service와 D-Bus 세션을 공유하지 않으므로 GTK/QT 모듈 대신 X 서버를 거치는 XIM을 쓴다.
for unit in pi-browser pi-browser-lte; do
  SUDO mkdir -p "/etc/systemd/system/$unit.service.d"
  SUDO tee "/etc/systemd/system/$unit.service.d/10-ime.conf" >/dev/null <<IME
[Service]
Environment=LANG=$SESSION_LOCALE
Environment=XMODIFIERS=@im=fcitx
IME
done

BROWSER_WAS_ACTIVE=0
if systemctl is-active --quiet pi-browser.service; then
  BROWSER_WAS_ACTIVE=1
fi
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
step "6/7 noVNC 가상 디스플레이 (TigerVNC :99 → 6080)"
# 화면을 갈아끼우면 그 화면의 Chromium도 사라지므로, 열려 있는 브라우저는 먼저 정상 종료해 쿠키를 저장한다.
# pi-browser.service는 Tailscale IP에만 바인딩될 수 있어 두 주소를 모두 확인한다.
close_base=""
for host in 127.0.0.1 "$TS_IP"; do
    if [[ -n "$host" ]] && curl -fsS -m 3 "http://$host:$PI_PORT/health" >/dev/null 2>&1; then
        close_base="http://$host"
        break
    fi
done
if [[ -n "$close_base" ]]; then
    info "열려 있는 브라우저 세션을 정상 종료합니다 (최대 40초)..."
    curl -fsS -m 40 -X POST "$close_base/close" >/dev/null 2>&1 || true
fi

# 기존 서비스를 멈추고 현재 사용자의 남은 프로세스와 :99 잠금을 정리한다.
SUDO systemctl stop pi-vnc.service 2>/dev/null || true
SUDO pkill -u "$RUN_USER" -f '(^|/)Xvfb[[:space:]]+:99([[:space:]]|$)' || true
for process in x11vnc Xtigervnc Xvnc; do
    SUDO pkill -u "$RUN_USER" -x "$process" || true
done
# websockify는 파이썬 스크립트라 프로세스 이름이 python3이므로 전체 명령줄로 찾는다.
SUDO pkill -u "$RUN_USER" -f '(^|[[:space:]/])websockify([[:space:]]|$)' || true
SUDO rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 || true

# fcitx5 한글 입력 기본 프로필 (기존 사용자 설정은 건드리지 않음)
profile="$RUN_HOME/.config/fcitx5/profile"
if [ ! -e "$profile" ] && [ ! -L "$profile" ]; then
  as_user "mkdir -p .config/fcitx5"
  {
    printf '%s\n' '[Groups/0]' 'Name=Default' 'Default Layout=us' 'DefaultIM=hangul' ''
    printf '%s\n' '[Groups/0/Items/0]' 'Name=keyboard-us' 'Layout=' ''
    printf '%s\n' '[Groups/0/Items/1]' 'Name=hangul' 'Layout=' ''
    printf '%s\n' '[GroupOrder]' '0=Default'
  } | set_home_file "$profile"
  info "fcitx5 프로필 생성 (한글 입력기 포함)"
fi
as_user "command -v im-config >/dev/null 2>&1 && im-config -n fcitx5 >/dev/null 2>&1 || true"

# 로캘만 설치 시점에 넣고 나머지 변수는 서비스 시작 시 해석한다.
{
    printf '#!/usr/bin/env bash\nset -e\n\nexport LANG=%s\n' "$SESSION_LOCALE"
    cat <<'START'
export DISPLAY=:99
export GTK_IM_MODULE=fcitx
export QT_IM_MODULE=fcitx
export XMODIFIERS=@im=fcitx

# 사용자 런타임 디렉터리가 없으면 전용 디렉터리를 만든다.
uid=$(id -u)
export XDG_RUNTIME_DIR="/run/user/$uid"
if [[ ! -d "$XDG_RUNTIME_DIR" ]]; then
    XDG_RUNTIME_DIR="/tmp/runtime-$uid"
    if [[ -L "$XDG_RUNTIME_DIR" ]]; then
        exit 1
    fi
    mkdir -p -m 700 "$XDG_RUNTIME_DIR"
    chmod 700 "$XDG_RUNTIME_DIR"
fi

# 입력기가 사용할 세션 D-Bus를 준비한다.
if [[ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]]; then
    if command -v dbus-launch >/dev/null 2>&1; then
        eval "$(dbus-launch --sh-syntax)"
    else
        DBUS_SESSION_BUS_ADDRESS="$(dbus-daemon --session --fork --print-address=1)"
    fi
    export DBUS_SESSION_BUS_ADDRESS
fi

# Chromium과 같은 :99 화면을 VNC로 내보낸다 (TigerVNC는 X 서버와 VNC 서버가 한 프로세스다).
server=Xtigervnc
if ! command -v Xtigervnc >/dev/null 2>&1; then
    server=Xvnc
fi
"$server" :99 -geometry 1280x900 -depth 24 -rfbport 5900 -localhost \
    -AlwaysShared -SecurityTypes None -SendCutText -AcceptCutText -nolisten tcp -desktop sinymini &
x_pid=$!

# X 소켓이 준비될 때까지 최대 10초 기다린다.
for ((i=0; i<50; i++)); do
    if [[ -S /tmp/.X11-unix/X99 ]]; then
        break
    fi
    sleep 0.2
done
if [[ ! -S /tmp/.X11-unix/X99 ]]; then
    kill "$x_pid" 2>/dev/null || true
    exit 1
fi

# 한글 입력기와 두 X 선택 영역의 클립보드 동기화를 시작한다.
fcitx5 -d -r || true
if command -v autocutsel >/dev/null 2>&1; then
    autocutsel -fork -selection CLIPBOARD || true
    autocutsel -fork -selection PRIMARY || true
fi
if command -v vncconfig >/dev/null 2>&1; then
    vncconfig -nowin &
elif command -v tigervncconfig >/dev/null 2>&1; then
    tigervncconfig -nowin &
fi
openbox &

# 두 서버 중 하나가 종료되면 systemd가 세션 전체를 다시 시작한다.
websockify --web=/usr/share/novnc 6080 localhost:5900 &
web_pid=$!
if (( BASH_VERSINFO[0] > 5 || (BASH_VERSINFO[0] == 5 && BASH_VERSINFO[1] >= 1) )); then
    wait -n "$x_pid" "$web_pid" || true
else
    wait "$web_pid" || true
fi
kill "$x_pid" "$web_pid" 2>/dev/null || true
exit 1
START
} | SUDO tee /usr/local/bin/pi-vnc-start.sh >/dev/null
SUDO chmod 755 /usr/local/bin/pi-vnc-start.sh

SUDO tee /etc/systemd/system/pi-vnc.service >/dev/null <<EOF
[Unit]
Description=sinymini TigerVNC and noVNC (:99 -> 6080)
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

# ------------------------------------------------------------- 7) 확인
step "7/7 동작 확인"
# 서비스를 올린 뒤 noVNC 포트가 열릴 때까지 최대 20초 기다린다.
web_state="6080 응답 없음"
for ((i=0; i<50; i++)); do
    if (exec 3<>/dev/tcp/127.0.0.1/6080) 2>/dev/null; then
        web_state="6080 응답 확인"
        break
    fi
    sleep 0.4
done

# 이미 실행 중이던 브라우저 서버에도 새 로캘과 입력기 설정을 적용한다.
if [ "$BROWSER_WAS_ACTIVE" = 1 ]; then
  SUDO systemctl restart pi-browser.service
  info "한글 입력 설정 적용을 위해 pi-browser.service를 재시작했습니다."
fi

# 프로세스와 수신 포트를 각각 확인한다.
port_state() {
    if ss -H -ltn "sport = :$1" 2>/dev/null | grep -q .; then
        echo "수신 중"
    else
        echo "수신 확인 실패"
    fi
}

xvnc_state="중지됨"
if pgrep -u "$RUN_USER" -x Xtigervnc >/dev/null 2>&1 || pgrep -u "$RUN_USER" -x Xvnc >/dev/null 2>&1; then
    xvnc_state="실행 중"
fi
ime_state="중지됨"
if pgrep -u "$RUN_USER" -x fcitx5 >/dev/null 2>&1; then
    ime_state="실행 중"
fi

echo "X 서버(TigerVNC): $xvnc_state, 5900 $(port_state 5900)"
echo "noVNC(websockify): 6080 $(port_state 6080), $web_state"
echo "한글 입력기(fcitx5): $ime_state (세션 로캘 $SESSION_LOCALE)"
echo "noVNC 한글 붙여넣기·직접 입력은 Ctrl+Space로 전환해 사용합니다."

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
