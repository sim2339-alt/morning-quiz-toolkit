#!/usr/bin/env bash
# sinymini 기본 회선과 LTE 전용 브라우저 설정
#   · :80 서버 → Wi-Fi, :81 서버 → USB 테더링(SKT LTE)
#   · LTE가 끊기면 :81은 와이파이로 새지 않고 차단된다(fail-closed, table 102 blackhole)
# 실행법 (sudo 비밀번호를 물을 수 있습니다)
# curl -fsSL "https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/mini-lte-setup.sh?v=3" -o /tmp/mini-lte-setup.sh
# bash /tmp/mini-lte-setup.sh
set -euo pipefail
export LC_ALL=C
REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main}"
PI_DIR="${PI_DIR:-/opt/pi-browser}"
LTE_PORT="${LTE_PORT:-81}"
WIFI_METRIC="${WIFI_METRIC:-50}"
LTE_METRIC="${LTE_METRIC:-600}"
LTE_TABLE="${LTE_TABLE:-102}"
LTE_MARK="${LTE_MARK:-0x102}"
# fail-closed: 회선이 끊겨도 테이블 102가 와이파이(main) 기본 경로로 새지 않게 막는 경로.
LTE_BH_METRIC="${LTE_BH_METRIC:-9999}"
# LTE가 살아 있을 때만 그 위에 올리는 우선순위 높은(낮은 metric) 기본 경로.
LTE_LIVE_METRIC="${LTE_LIVE_METRIC:-100}"
MARK_PRIO="${MARK_PRIO:-200}"
LTE_OVERRIDE="${LTE_IFACE:-}"
step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[x] %s\033[0m\n' "$*" >&2; exit 1; }

# --------------------------------------------------------------- 0) 실행 계정
step "0/9 실행 계정 확인"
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
  || die "일반 사용자 계정을 찾지 못했습니다. 'PI_USER=<계정명> bash mini-lte-setup.sh'로 지정해 주세요."
RUN_HOME="$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "${RUN_HOME:-}" ] && [ -d "$RUN_HOME" ] || die "'$RUN_USER' 계정의 홈 디렉터리를 찾지 못했습니다."
info "대상 계정: $RUN_USER  (홈: $RUN_HOME)"

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a
export DEBCONF_NONINTERACTIVE_SEEN=true
APT_LOCK=(-o DPkg::Lock::Timeout=600)
APT_CONF=(-o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold)

find_bin() {
  local dir p
  p="$(command -v "$1" 2>/dev/null || true)"
  if [ -n "$p" ]; then echo "$p"; return 0; fi
  for dir in /usr/sbin /usr/bin /sbin /bin; do
    if [ -x "$dir/$1" ]; then echo "$dir/$1"; return 0; fi
  done
  return 1
}

# 부팅 및 DHCP 갱신 때도 같은 방식으로 장치를 찾는다.
detect_iface() {
  "$NM" -t -f DEVICE,TYPE,STATE dev | awk -F: -v kind="$1" -v wanted="$2" '
    $3=="connected" && (wanted=="" || wanted==$1) &&
    (wanted!="" || (kind=="wifi" ? $2=="wifi" : $1~/^(enx|usb|wwan)/)) && !found {
      print $1; found=1
    }'
}
address() {
  "$IP" -o -4 addr show dev "$1" scope global | awk 'NR==1 {print $4}'
}
gateway() {
  local gw
  gw="$("$IP" -4 route show default dev "$1" | awk '$2=="via" && !gw {gw=$3} END {print gw}')"
  if [ -z "$gw" ]; then gw="$("$NM" -g IP4.GATEWAY device show "$1" | awk 'NR==1 {print}')"; fi
  printf '%s\n' "$gw"
}
step "1/9 활성 회선 확인"
NM="$(find_bin nmcli)" || die "nmcli가 필요합니다."
IP="$(find_bin ip)" || die "ip 명령이 필요합니다."
WIFI_IFACE="$(detect_iface wifi "${WIFI_IFACE:-}")"
LTE_IFACE="$(detect_iface lte "$LTE_OVERRIDE")"
[ -n "$WIFI_IFACE" ] || die "연결된 Wi-Fi가 없습니다."
[ "$LTE_IFACE" != "$WIFI_IFACE" ] || die "두 회선에 서로 다른 장치를 지정하세요."
HAVE_LTE=0
if [ -n "$LTE_IFACE" ]; then HAVE_LTE=1; else warn "LTE가 없어 Wi-Fi로 계속합니다."; fi
declare -A CONN GW
for dev in "$WIFI_IFACE" "$LTE_IFACE"; do
  [ -n "$dev" ] || continue
  CONN[$dev]="$("$NM" -e no -g GENERAL.CONNECTION device show "$dev")"
  GW[$dev]="$(gateway "$dev")"
  cidr="$(address "$dev")"
  [ -n "${CONN[$dev]}" ] && [ -n "$cidr" ] && [ -n "${GW[$dev]}" ] || die "$dev 연결 정보가 부족합니다."
  info "$dev / ${CONN[$dev]} / $cidr / 게이트웨이 ${GW[$dev]}"
done

step "2/9 Wi-Fi 기본 경로 설정"
set_metric() {
  local dev="$1" metric="$2" conn="${CONN[$1]}" current
  current="$("$NM" -g ipv4.route-metric con show "$conn" 2>/dev/null || true)"
  if [ "$current" != "$metric" ]; then
    SUDO "$NM" con mod "$conn" ipv4.route-metric "$metric"
    SUDO "$NM" device reapply "$dev" || warn "$dev 재적용 실패, 커널 경로를 확인합니다."
    info "$dev metric ${current:-자동} → $metric (영구 설정 + 즉시 적용)"
  else
    info "$dev metric 이미 $metric"
  fi
}
ensure_default_metric() {
  local dev="$1" gw="$2" metric="$3" old
  # 새 경로를 먼저 설치해 원격 접속의 공백을 줄인다.
  SUDO "$IP" route replace default via "$gw" dev "$dev" metric "$metric"
  while read -r old; do
    [ "$old" = "$metric" ] || SUDO "$IP" route del default dev "$dev" metric "$old" || true
  done < <("$IP" -4 route show default dev "$dev" | awk '{m=0; for(i=1;i<NF;i++) if($i=="metric") m=$(i+1); print m}')
}
set_metric "$WIFI_IFACE" "$WIFI_METRIC"
if [ "$HAVE_LTE" = 1 ]; then set_metric "$LTE_IFACE" "$LTE_METRIC"; fi
if ! "$IP" -4 route show default | awk -v dev="$WIFI_IFACE" -v gw="${GW[$WIFI_IFACE]}" '
  {m=0; d=g=""; for(i=1;i<NF;i++) {
    if($i=="metric") m=$(i+1)+0
    if($i=="dev") d=$(i+1)
    if($i=="via") g=$(i+1)
  }
  if(d==dev && g==gw) {if(!wifi || m<w) w=m; wifi=1}
  else {if(!other || m<o) o=m; other=1}}
  END {exit !(wifi && (!other || w<o))}'; then
  ensure_default_metric "$WIFI_IFACE" "${GW[$WIFI_IFACE]}" "$WIFI_METRIC"
  if [ "$HAVE_LTE" = 1 ]; then ensure_default_metric "$LTE_IFACE" "${GW[$LTE_IFACE]}" "$LTE_METRIC"; fi
fi
"$IP" -4 route show default

step "3/9 nftables 준비"
if ! find_bin nft >/dev/null 2>&1; then
  SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get "${APT_LOCK[@]}" update
  SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a DEBCONF_NONINTERACTIVE_SEEN=true \
    apt-get "${APT_LOCK[@]}" install -y "${APT_CONF[@]}" nftables
fi

step "4/9 LTE 브라우저 서비스 등록"
unit_env="$(systemctl show -p Environment --value pi-browser 2>/dev/null || true)"
unit_value() {
  printf '%s\n' "$unit_env" | tr ' ' '\n' | tr -d '"' | sed -n "s/^$1=//p" | tail -n 1
}
TS_IP="$(tailscale ip -4 2>/dev/null | awk 'NR==1 {print}' || true)"
HOST="$(unit_value PI_BROWSER_HOST)"
HOST="${HOST:-${TS_IP:-0.0.0.0}}"
MAIN_PORT="$(unit_value PI_PORT)"
MAIN_PORT="${MAIN_PORT:-$(unit_value PI_BROWSER_PORT)}"
MAIN_PORT="${MAIN_PORT:-80}"
[ "$MAIN_PORT" != "$LTE_PORT" ] || die "기본 포트와 LTE 포트가 같습니다."
if ! printf '%s\n' "$unit_env" | grep -Eq '(^|[ "])PI_(BROWSER_)?PORT='; then
  SUDO mkdir -p /etc/systemd/system/pi-browser.service.d
  printf '[Service]\nEnvironment=PI_PORT=80\n' | SUDO tee /etc/systemd/system/pi-browser.service.d/10-port.conf >/dev/null
fi
if ! grep -q PI_PORT "$PI_DIR/server.py" 2>/dev/null; then
  tmp="$(mktemp)"
  trap 'rm -f "$tmp"' EXIT
  curl -fsSL "$REPO_RAW/pi_browser_server.py" -o "$tmp"
  grep -q PI_PORT "$tmp" || die "내려받은 서버가 PI_PORT를 지원하지 않습니다."
  SUDO install -D -o "$RUN_USER" -m 0644 "$tmp" "$PI_DIR/server.py"
fi
grep -q PI_PORT "$PI_DIR/server.py" || die "서버의 PI_PORT 지원을 확인할 수 없습니다."
SUDO tee /etc/systemd/system/pi-browser-lte.service >/dev/null <<EOF
[Unit]
Description=sinymini Playwright Browser Server (LTE line :$LTE_PORT)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Environment=HOME=$RUN_HOME
Environment=PI_BROWSER_HOST=$HOST
Environment=PI_PORT=$LTE_PORT
ExecStart=$PI_DIR/venv/bin/python $PI_DIR/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF
SUDO systemctl daemon-reload
SUDO systemctl enable --now pi-browser-lte || warn "pi-browser-lte 시작 실패 — journalctl -u pi-browser-lte 로 확인하세요."

step "5/9 LTE 라우팅 테이블 적용 (fail-closed)"
ROUTE=/usr/local/sbin/pi-lte-route.sh
MARK=/usr/local/sbin/pi-lte-mark.sh
SUDO mkdir -p /usr/local/sbin
TMPHELPER="$(mktemp)"
helper_header() {
  printf '#!/usr/bin/env bash\nset -euo pipefail\nexport LC_ALL=C\n'
  printf 'IP=%q\nNM=%q\nLTE_TABLE=%q\nLTE_OVERRIDE=%q\n' "$IP" "$NM" "$LTE_TABLE" "$LTE_OVERRIDE"
  printf 'LTE_BH_METRIC=%q\nLTE_LIVE_METRIC=%q\n' "$LTE_BH_METRIC" "$LTE_LIVE_METRIC"
}
{
  helper_header
  declare -f detect_iface address gateway
  cat <<'SCRIPT'
# fail-closed: 테이블 102는 항상 blackhole 기본 경로를 유지한다. LTE가 살아 있을
# 때만 그보다 낮은 metric의 기본 경로를 올리므로, 회선이 끊기면(장치 down → 그
# 경로를 커널이 지움) 마킹된 :81 트래픽은 main(와이파이)로 새지 않고 여기서 막힌다.
# blackhole은 'add'(없을 때만) 로 넣어, 아래 unicast 기본 경로와 서로 덮어쓰지 않게 한다.
if ! "$IP" route show table "$LTE_TABLE" | grep -q '^blackhole default'; then
  "$IP" route add blackhole default metric "$LTE_BH_METRIC" table "$LTE_TABLE"
fi
dev="$(detect_iface lte "$LTE_OVERRIDE")"
if [ -z "$dev" ]; then
  echo "LTE 장치가 없습니다 — table $LTE_TABLE 은 blackhole(fail-closed)만 유지합니다." >&2
  exit 0
fi
cidr="$(address "$dev")"
gw="$(gateway "$dev")"
if [ -z "$cidr" ] || [ -z "$gw" ]; then
  echo "$dev 주소·게이트웨이를 읽지 못했습니다 — table $LTE_TABLE 은 blackhole(fail-closed)만 유지합니다." >&2
  exit 0
fi
src="${cidr%/*}"
# IPv4 주소와 프리픽스에서 네트워크 주소를 계산한다.
IFS=. read -r a b c d <<<"$src"
prefix="${cidr#*/}"
net=$(( ((a<<24) | (b<<16) | (c<<8) | d) & (0xffffffff << (32-prefix)) ))
printf -v subnet '%d.%d.%d.%d/%d' "$((net>>24))" "$((net>>16 & 255))" "$((net>>8 & 255))" "$((net & 255))" "$prefix"
# 게이트웨이가 바뀌었을 수 있으니 지난 기본 경로(blackhole 제외)를 지우고 다시 올린다.
# 지우는 동안에도 위 blackhole이 남아 그 사이 트래픽이 와이파이로 새지 않는다.
"$IP" route show table "$LTE_TABLE" | while IFS= read -r line; do
  case "$line" in
    default\ blackhole*) ;;
    default*)
      # shellcheck disable=SC2086
      "$IP" route del $line table "$LTE_TABLE" 2>/dev/null || true ;;
  esac
done
"$IP" route replace "$subnet" dev "$dev" src "$src" table "$LTE_TABLE"
# 위에서 기본 경로를 모두 지웠으므로 add로 넣는다(blackhole은 건드리지 않는다).
"$IP" route add default via "$gw" dev "$dev" src "$src" metric "$LTE_LIVE_METRIC" table "$LTE_TABLE"
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" "$ROUTE"
SUDO "$ROUTE" || warn "LTE 라우팅 테이블($LTE_TABLE) 적용 실패 — USB 테더링 연결 후 자동 재적용됩니다."

step "6/9 LTE 서비스의 패킷 마킹 설정"
SUDO sysctl -w net.ipv4.conf.all.src_valid_mark=1
# 출발지 IP가 main 테이블(와이파이) 기준으로 정해진 뒤 fwmark로 LTE로 보내므로,
# LTE로 돌아오는 응답의 역방향 경로가 main 기본 경로와 달라진다. rp_filter가
# strict(1)면 그 응답이 버려지므로 loose(2)로 맞춘다(이미 loose면 손대지 않는다).
rp_state="$(cat /proc/sys/net/ipv4/conf/all/rp_filter 2>/dev/null || echo 0)"
if [ -n "${LTE_IFACE:-}" ]; then
  rp_state="$rp_state $(cat "/proc/sys/net/ipv4/conf/$LTE_IFACE/rp_filter" 2>/dev/null || echo 0)"
fi
case " $rp_state " in *" 1 "*) rp_loose=1 ;; *) rp_loose=0 ;; esac
if [ "$rp_loose" = 1 ]; then
  SUDO sysctl -w net.ipv4.conf.all.rp_filter=2 >/dev/null
  if [ -n "${LTE_IFACE:-}" ]; then SUDO sysctl -w "net.ipv4.conf.$LTE_IFACE.rp_filter=2" >/dev/null; fi
  warn "rp_filter가 strict(1)이라 loose(2)로 조정했습니다(LTE 응답 수신용)."
fi
{
  echo 'net.ipv4.conf.all.src_valid_mark=1'
  if [ "$rp_loose" = 1 ]; then
    echo 'net.ipv4.conf.all.rp_filter=2'
    if [ -n "${LTE_IFACE:-}" ]; then echo "net.ipv4.conf.$LTE_IFACE.rp_filter=2"; fi
  fi
} | SUDO tee /etc/sysctl.d/99-pi-lte.conf >/dev/null
{
  helper_header
  declare -f find_bin warn
  printf 'LTE_MARK=%q\nMARK_PRIO=%q\n' "$LTE_MARK" "$MARK_PRIO"
  cat <<'SCRIPT'
NFT="$(find_bin nft 2>/dev/null || true)"
IPT="$(find_bin iptables || true)"
bypass=(127.0.0.0/8 100.64.0.0/10 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16)
nft_mark() {
  [ -n "$NFT" ] || return 1
  # 1) 커널·구문이 cgroupv2 매칭을 지원하는지 실제로 넣어 본다.
  "$NFT" delete table ip pi_lte_test 2>/dev/null || true
  if ! "$NFT" -f - <<'TEST'
table ip pi_lte_test {
  chain out {
    type route hook output priority mangle; policy accept;
    socket cgroupv2 level 1 "system.slice" counter
  }
}
TEST
  then
    "$NFT" delete table ip pi_lte_test 2>/dev/null || true
    return 1
  fi
  "$NFT" delete table ip pi_lte_test 2>/dev/null || true
  # 2) 기존 테이블을 지우고 새로 만든다(여러 번 실행해도 같은 결과).
  "$NFT" delete table ip pi_lte 2>/dev/null || true
  "$NFT" -f - <<EOF
add table ip pi_lte
table ip pi_lte {
  set bypass4 {
    type ipv4_addr; flags interval;
    elements = { $(IFS=,; echo "${bypass[*]}") }
  }
  chain out {
    type route hook output priority mangle; policy accept;
    ip daddr @bypass4 return
    socket cgroupv2 level 2 "system.slice/pi-browser-lte.service" meta mark set $LTE_MARK
    counter
  }
  # 마킹된 패킷은 main 테이블에서 고른 와이파이 출발지 IP를 단 채 LTE로 나간다.
  # 그대로 보내면 테더링 게이트웨이가 응답을 돌려주지 못해 curl timeout(28)이
  # 나므로, 나갈 때 LTE 인터페이스 주소로 SNAT해 응답을 받는다.
  chain post {
    type nat hook postrouting priority srcnat; policy accept;
    meta mark $LTE_MARK masquerade
  }
}
EOF
}
iptables_mark() {
  local cidr
  [ -n "$IPT" ] || return 1
  "$IPT" -t mangle -D OUTPUT -j PI_LTE 2>/dev/null || true
  "$IPT" -t mangle -F PI_LTE 2>/dev/null || "$IPT" -t mangle -N PI_LTE || return 1
  for cidr in "${bypass[@]}"; do
    "$IPT" -t mangle -A PI_LTE -d "$cidr" -j RETURN || return 1
  done
  "$IPT" -t mangle -A PI_LTE -m cgroup --path system.slice/pi-browser-lte.service -j MARK --set-mark "$LTE_MARK" || return 1
  "$IPT" -t mangle -C OUTPUT -j PI_LTE 2>/dev/null || "$IPT" -t mangle -I OUTPUT 1 -j PI_LTE
  # nft 경로와 같은 이유로, 마킹된 패킷의 출발지를 LTE 인터페이스 주소로 SNAT한다.
  "$IPT" -t nat -D POSTROUTING -j PI_LTE_NAT 2>/dev/null || true
  "$IPT" -t nat -F PI_LTE_NAT 2>/dev/null || "$IPT" -t nat -N PI_LTE_NAT || return 1
  "$IPT" -t nat -A PI_LTE_NAT -m mark --mark "$LTE_MARK" -j MASQUERADE || return 1
  "$IPT" -t nat -C POSTROUTING -j PI_LTE_NAT 2>/dev/null || "$IPT" -t nat -I POSTROUTING 1 -j PI_LTE_NAT
}
if nft_mark; then
  if [ -n "$IPT" ]; then
    "$IPT" -t mangle -D OUTPUT -j PI_LTE 2>/dev/null || true
    "$IPT" -t mangle -F PI_LTE 2>/dev/null || true
    "$IPT" -t mangle -X PI_LTE 2>/dev/null || true
    "$IPT" -t nat -D POSTROUTING -j PI_LTE_NAT 2>/dev/null || true
    "$IPT" -t nat -F PI_LTE_NAT 2>/dev/null || true
    "$IPT" -t nat -X PI_LTE_NAT 2>/dev/null || true
  fi
  mode=nft
else
  warn "nft 마킹 실패, iptables를 시도합니다."
  if [ -n "$NFT" ]; then "$NFT" delete table ip pi_lte 2>/dev/null || true; fi
  if iptables_mark; then mode=iptables; else
    mode=failed
    warn "마킹 실패로 LTE 서버도 Wi-Fi를 사용합니다."
  fi
fi
echo "$mode" >/run/pi-lte-mark.mode

# 재부팅 시 정책 규칙도 복원한다.
ip_rule_replace() {
  local prio="$1" n=0
  shift
  while "$IP" rule del prio "$prio" 2>/dev/null; do
    n=$((n+1))
    [ "$n" -ge 8 ] && break
  done
  "$IP" rule add prio "$prio" "$@"
}
prio=100
for cidr in "${bypass[@]}"; do
  # main 테이블을 먼저 보되 기본 경로(prefix 0)는 건너뛴다.
  # 직접 연결된 LAN 경로는 그대로 쓰고, 그 밖의 사설·Tailscale 대역은
  # tailscale 규칙(5210·5211 → 테이블 52)으로 넘겨 피어 통신을 깨뜨리지 않는다.
  ip_rule_replace "$prio" to "$cidr" lookup main suppress_prefixlength 0
  prio=$((prio+1))
done
ip_rule_replace "$MARK_PRIO" fwmark "$LTE_MARK" lookup "$LTE_TABLE"

# 라우팅 테이블은 맨 마지막에 채운다(장치가 없어도 마킹·규칙은 살아 있게).
/usr/local/sbin/pi-lte-route.sh \
  || warn "LTE 라우팅 테이블($LTE_TABLE) 적용 실패 — USB 테더링 연결 후 자동 재적용됩니다."
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" "$MARK"
SUDO tee /etc/systemd/system/pi-lte-mark.service >/dev/null <<'EOF'
[Unit]
After=network-online.target pi-browser-lte.service
Wants=network-online.target
PartOf=pi-browser-lte.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/pi-lte-mark.sh

[Install]
WantedBy=multi-user.target
EOF

step "7/9 정책 라우팅 규칙 적용"
SUDO systemctl daemon-reload
SUDO systemctl enable pi-lte-mark
SUDO systemctl restart pi-lte-mark
"$IP" rule show

step "8/9 NetworkManager 회선 변경 처리 등록"
SUDO mkdir -p /etc/NetworkManager/dispatcher.d
{
  printf '#! /bin/sh\nset -eu\n'
  printf 'table=%s\n' "$LTE_TABLE"
  printf 'bh=%s\n' "$LTE_BH_METRIC"
  printf "override='%s'\n" "$LTE_OVERRIDE"
  cat <<'SCRIPT'
iface="${1:-}"
action="${2:-}"
if [ -n "$override" ]; then
  [ "$iface" = "$override" ] || exit 0
else
  case "$iface" in enx*|usb*|wwan*) ;; *) exit 0 ;; esac
fi
case "$action" in
  up|dhcp4-change|reapply)
    /usr/local/sbin/pi-lte-route.sh >/dev/null 2>&1 || /usr/bin/logger -t pi-lte "$iface 경로 갱신 실패" || true ;;
  down)
    # 장치 경로는 커널이 지우므로, 끊긴 뒤에도 테이블이 와이파이로 새지 않도록
    # blackhole(fail-closed)이 남아 있는지 다시 확인한다(여러 번 실행해도 같은 결과).
    /usr/sbin/ip route replace blackhole default metric "$bh" table "$table" 2>/dev/null \
      || /usr/bin/logger -t pi-lte "$iface 끊김 — blackhole 유지 실패" || true ;;
esac
exit 0
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" /etc/NetworkManager/dispatcher.d/90-lte-routing
rm -f "$TMPHELPER"

step "9/9 두 서버 재시작 및 출구 IP 확인"
SUDO systemctl restart pi-browser || warn "pi-browser 재시작 실패"
SUDO systemctl restart pi-browser-lte || warn "pi-browser-lte 재시작 실패"
SUDO systemctl is-enabled pi-browser-lte || true
resolve_bind_host() {
  local port="$1" host deadline=$((SECONDS+60)) start left
  while [ "$SECONDS" -lt "$deadline" ]; do
    start="$SECONDS"
    for host in "$HOST" "$TS_IP" 127.0.0.1; do
      [ -n "$host" ] && [ "$host" != 0.0.0.0 ] || continue
      left=$((deadline-SECONDS))
      [ "$left" -gt 0 ] || return 1
      if curl -fs --max-time 2 "http://$host:$port/health" >/dev/null; then
        echo "$host"; return 0
      fi
    done
    left=$((start+3-SECONDS))
    if [ "$left" -gt 0 ]; then sleep "$left"; fi
  done
  return 1
}
external_ip() {
  local json
  [ -n "$1" ] || return 1
  json="$(curl -fs --max-time 60 "http://$1:$2/net")" || return 1
  if command -v python3 >/dev/null; then
    python3 -c 'import json,sys; print(json.load(sys.stdin).get("default_external_ip") or "")' <<<"$json"
  else
    grep -oE '"default_external_ip"[[:space:]]*:[[:space:]]*"[0-9.]+"' <<<"$json" | cut -d '"' -f4 || true
  fi
}
wifi_host="$(resolve_bind_host "$MAIN_PORT" || true)"
lte_host="$(resolve_bind_host "$LTE_PORT" || true)"
wifi_ip="$(external_ip "$wifi_host" "$MAIN_PORT" || true)"
lte_ip="$(external_ip "$lte_host" "$LTE_PORT" || true)"
"$IP" -4 route show default
"$IP" rule show
"$IP" route show table "$LTE_TABLE" || true
if "$IP" route show table "$LTE_TABLE" 2>/dev/null | grep -q '^blackhole default'; then
  info "fail-closed 확인: table $LTE_TABLE 에 blackhole 기본 경로 유지 — 끊기면 :$LTE_PORT 는 차단됩니다."
else
  warn "table $LTE_TABLE 에 blackhole 기본 경로가 없습니다 — fail-closed가 아닙니다. /usr/local/sbin/pi-lte-route.sh 를 확인하세요."
fi
mode="$(SUDO cat /run/pi-lte-mark.mode 2>/dev/null || true)"
if [ "$mode" = iptables ]; then
  SUDO "$(find_bin iptables 2>/dev/null || true)" -t mangle -S PI_LTE 2>/dev/null || true
else
  SUDO "$(find_bin nft 2>/dev/null || true)" list table ip pi_lte 2>/dev/null || true
fi
wifi_ver="$(curl -fs --max-time 5 "http://${wifi_host:-$HOST}:$MAIN_PORT/health" 2>/dev/null || true)"
lte_ver="$(curl -fs --max-time 5 "http://${lte_host:-$HOST}:$LTE_PORT/health" 2>/dev/null || true)"
printf '\n%-6s %-26s %-16s %s\n' "포트" "목표 회선" "출구 IP" "서버"
printf '%-6s %-26s %-16s %s\n' ":$MAIN_PORT" "Wi-Fi($WIFI_IFACE)" "${wifi_ip:-null}" "${wifi_ver:+응답}"
printf '%-6s %-26s %-16s %s\n' ":$LTE_PORT" "LTE(${LTE_IFACE:-미연결})" "${lte_ip:-null}" "${lte_ver:+응답}"
info "http://${wifi_host:-$HOST}:$MAIN_PORT = Wi-Fi"
info "http://${lte_host:-$HOST}:$LTE_PORT = LTE"
info "재실행해도 안전합니다. 문제 시 journalctl -u pi-browser-lte 로 확인하세요."
if [ "$mode" = failed ]; then warn "마킹 실패로 :$LTE_PORT 서버도 Wi-Fi를 사용합니다."; fi
if [ -n "$wifi_ip" ] && [ -n "$lte_ip" ] && [ "$wifi_ip" != "$lte_ip" ]; then exit 0; fi
warn "출구 IP가 같거나 조회되지 않았습니다. 다음 명령으로 점검하세요."
info "nft list table ip pi_lte / ip rule / ip route show table $LTE_TABLE"
info "nft list chain ip pi_lte post   (마킹 패킷 SNAT 규칙이 있는지 확인)"
info "systemctl status pi-browser pi-browser-lte pi-lte-mark"
exit 1
