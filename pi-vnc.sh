#!/usr/bin/env bash
set -e

# 브라우저 재시작은 명시적으로 요청한 경우에만 허용한다.
restart_browser=${PI_VNC_RESTART_BROWSER:-0}
for arg in "$@"; do
    case "$arg" in
        --restart-browser) restart_browser=1 ;;
        *) echo "사용법: $0 [--restart-browser]" >&2; exit 2 ;;
    esac
done

# systemd 유닛에 넣을 실행 사용자와 홈을 확정한다.
run_user=$(id -un 2>/dev/null || id -u)
if [[ -z "${HOME:-}" ]]; then
    HOME=$(getent passwd "$run_user" | cut -d: -f6)
    export HOME
fi
run_home=$HOME

# TigerVNC는 UTF-8 확장 클립보드를 지원한다.
sudo apt-get update
sudo apt-get install -y tigervnc-standalone-server tigervnc-common novnc websockify \
    openbox autocutsel dbus-x11 fonts-nanum fcitx5 fcitx5-hangul locales

# 배포판에서 제공하는 입력기 프런트엔드만 추가한다.
for pkg in fcitx5-frontend-gtk3 fcitx5-frontend-gtk4 fcitx5-frontend-qt5; do
    if apt-cache show "$pkg" >/dev/null 2>&1; then
        sudo apt-get install -y "$pkg" || true
    fi
done

# locale -a는 UTF-8을 utf8로 표시하기도 한다.
has_korean_locale() {
    locale -a 2>/dev/null | grep -Eiq '^ko_KR\.utf-?8$'
}

# 한국어 로캘 생성에 실패해도 UTF-8 환경을 유지한다.
if ! has_korean_locale; then
    if [[ -f /etc/locale.gen ]]; then
        sudo sed -i -E 's/^[[:space:]#]*ko_KR\.UTF-8[[:space:]]+UTF-8[[:space:]]*$/ko_KR.UTF-8 UTF-8/' /etc/locale.gen || true
    fi
    if command -v locale-gen >/dev/null 2>&1; then
        sudo locale-gen || true
    fi
    if ! has_korean_locale; then
        sudo localedef -i ko_KR -f UTF-8 ko_KR.UTF-8 || true
    fi
fi
session_locale=C.UTF-8
if has_korean_locale; then
    session_locale=ko_KR.UTF-8
fi

# 화면을 갈아끼우면 그 화면의 Chromium도 사라지므로, 열려 있는 브라우저는 먼저 정상 종료해 쿠키를 저장한다.
# pi-browser.service는 Tailscale IP에만 바인딩될 수 있어 두 주소를 모두 확인한다.
close_base=""
for host in 127.0.0.1 "$(tailscale ip -4 2>/dev/null | head -n 1)"; do
    if [[ -n "$host" ]] && curl -fsS -m 3 "http://$host/health" >/dev/null 2>&1; then
        close_base="http://$host"
        break
    fi
done
if [[ -n "$close_base" ]]; then
    echo "열려 있는 브라우저 세션을 정상 종료합니다 (최대 40초)..."
    curl -fsS -m 40 -X POST "$close_base/close" >/dev/null 2>&1 || true
fi

# 기존 서비스를 멈추고 현재 사용자의 남은 프로세스와 :99 잠금을 정리한다.
sudo systemctl stop pi-vnc.service 2>/dev/null || true
pkill -u "$UID" -f '(^|/)Xvfb[[:space:]]+:99([[:space:]]|$)' || true
for process in x11vnc Xtigervnc Xvnc; do
    pkill -u "$UID" -x "$process" || true
done
# websockify는 파이썬 스크립트라 프로세스 이름이 python3이므로 전체 명령줄로 찾는다.
pkill -u "$UID" -f 'websockify' || true
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 || true

# 기존 설정이 없을 때만 한글을 기본 입력기로 등록한다.
profile="$HOME/.config/fcitx5/profile"
if [[ ! -e "$profile" && ! -L "$profile" ]]; then
    mkdir -p "$HOME/.config/fcitx5"
    cat > "$profile" <<'PROFILE'
[Groups/0]
Name=Default
Default Layout=us
DefaultIM=hangul

[Groups/0/Items/0]
Name=keyboard-us
Layout=

[Groups/0/Items/1]
Name=hangul
Layout=

[GroupOrder]
0=Default
PROFILE
fi

# 로캘만 설치 시점에 넣고 나머지 변수는 서비스 시작 시 해석한다.
{
    printf '#!/usr/bin/env bash\nset -e\n\nexport LANG=%s\n' "$session_locale"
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
    -AlwaysShared -SecurityTypes None -SendCutText -AcceptCutText -nolisten tcp -desktop sinypi &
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
} | sudo tee /usr/local/bin/pi-vnc-start.sh >/dev/null
sudo chmod 755 /usr/local/bin/pi-vnc-start.sh

# 가상 화면을 일반 사용자 서비스로 실행한다.
sudo tee /etc/systemd/system/pi-vnc.service >/dev/null <<UNIT
[Unit]
Description=sinypi TigerVNC and noVNC (:99)
After=network-online.target

[Service]
Type=simple
User=$run_user
Environment=HOME=$run_home
ExecStart=/usr/local/bin/pi-vnc-start.sh
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
UNIT

# 별도 서비스에서 실행되는 Chromium에도 같은 입력 환경을 적용한다.
# pi-browser.service는 pi-vnc.service와 D-Bus 세션을 공유하지 않으므로 GTK/QT 모듈 대신 X 서버를 거치는 XIM을 쓴다.
sudo mkdir -p /etc/systemd/system/pi-browser.service.d
sudo tee /etc/systemd/system/pi-browser.service.d/10-ime.conf >/dev/null <<IME
[Service]
Environment=LANG=$session_locale
Environment=XMODIFIERS=@im=fcitx
IME

# 새 설정을 읽고 가상 화면 서비스를 시작한다.
sudo systemctl daemon-reload
sudo systemctl enable pi-vnc.service
sudo systemctl restart pi-vnc.service

# 서비스를 올린 뒤 noVNC 포트가 열릴 때까지 최대 20초 기다린다.
web_state="6080 응답 없음"
for ((i=0; i<50; i++)); do
    if (exec 3<>/dev/tcp/127.0.0.1/6080) 2>/dev/null; then
        web_state="6080 응답 확인"
        break
    fi
    sleep 0.4
done

# 가상 화면 준비를 기다린 뒤 요청한 경우에만 브라우저를 재시작한다.
if [[ "$restart_browser" == 1 ]]; then
    sudo systemctl restart pi-browser.service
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
if pgrep -u "$UID" -x Xtigervnc >/dev/null 2>&1 || pgrep -u "$UID" -x Xvnc >/dev/null 2>&1; then
    xvnc_state="실행 중"
fi
ime_state="중지됨"
if pgrep -u "$UID" -x fcitx5 >/dev/null 2>&1; then
    ime_state="실행 중"
fi

echo "pi-vnc.service 상태: $(systemctl is-active pi-vnc.service 2>/dev/null || true)"
echo "X 서버(TigerVNC): $xvnc_state, 5900 $(port_state 5900)"
echo "noVNC(websockify): 6080 $(port_state 6080), $web_state"
echo "한글 입력기(fcitx5): $ime_state"
echo "noVNC 접속: http://127.0.0.1:6080/vnc.html"
for ip in $(hostname -I 2>/dev/null || true); do
    if [[ "$ip" == *:* ]]; then
        ip="[$ip]"
    fi
    echo "noVNC: http://$ip:6080/vnc.html"
done
echo "Chromium 한글 직접 입력은 sudo systemctl restart pi-browser.service 또는 --restart-browser 옵션으로 재시작한 뒤 적용됩니다 (Ctrl+Space 전환)."
