#!/usr/bin/env bash
# sinymini 듀얼 LTE 라우터 전용 설정
#   · 1서버 :80 (pi-browser)     → 2번째 LTE 라우터 (enxac0033aa9633, table 101, fail-closed) 일 500MB 한도 (00:00 KST 초기화)
#   · 2서버 :81 (pi-browser-lte) → 1번째 LTE 라우터 (enx025002326664, table 102, fail-closed) 월 7.8GB 한도 유지
#   · Wi-Fi (wlp3s0)       → 본체 관리·업데이트·Tailscale 전용 (main metric 50)
set -euo pipefail
export LC_ALL=C

REPO_RAW="${REPO_RAW:-https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main}"
PI_DIR="${PI_DIR:-/opt/pi-browser}"

WIFI_METRIC="${WIFI_METRIC:-50}"
LTE_METRIC="${LTE_METRIC:-600}"
LTE_BH_METRIC="${LTE_BH_METRIC:-9999}"
LTE_LIVE_METRIC="${LTE_LIVE_METRIC:-100}"

LTE1_IFACE="${LTE1_IFACE:-enxac0033aa9633}"
LTE1_DAILY_LIMIT_MB="${LTE1_DAILY_LIMIT_MB:-500}"
LTE1_PORT="${LTE1_PORT:-80}"
LTE1_TABLE="${LTE1_TABLE:-101}"
LTE1_MARK="${LTE1_MARK:-0x101}"
LTE1_PRIO="${LTE1_PRIO:-199}"

LTE2_IFACE="${LTE2_IFACE:-enx025002326664}"
LTE2_PORT="${LTE2_PORT:-81}"
LTE2_TABLE="${LTE2_TABLE:-102}"
LTE2_MARK="${LTE2_MARK:-0x102}"
LTE2_PRIO="${LTE2_PRIO:-200}"

step() { printf '\n\033[1;36m==> %s\033[0m\n' "$*"; }
info() { printf '    %s\n' "$*"; }
warn() { printf '\033[1;33m[!] %s\033[0m\n' "$*"; }
die()  { printf '\033[1;31m[x] %s\033[0m\n' "$*" >&2; exit 1; }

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
  || die "일반 사용자 계정을 찾지 못했습니다."
RUN_HOME="$(getent passwd "$RUN_USER" 2>/dev/null | cut -d: -f6 || true)"
[ -n "${RUN_HOME:-}" ] && [ -d "$RUN_HOME" ] || die "'$RUN_USER' 홈 디렉터리를 찾지 못했습니다."
info "대상 계정: $RUN_USER (홈: $RUN_HOME)"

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

detect_wifi() {
  "$NM" -t -f DEVICE,TYPE,STATE dev | awk -F: -v wanted="${1:-}" '
    $3=="connected" && (wanted=="" || wanted==$1) && (wanted!="" || $2=="wifi") && !found {
      print $1; found=1
    }'
}

is_connected() {
  [ -n "$(address "$1")" ]
}

address() {
  "$IP" -o -4 addr show dev "$1" scope global 2>/dev/null | awk 'NR==1 {print $4}'
}

gateway() {
  local gw
  gw="$("$IP" -4 route show default dev "$1" 2>/dev/null | awk '$2=="via" && !gw {gw=$3} END {print gw}')"
  if [ -z "$gw" ]; then gw="$("$NM" -g IP4.GATEWAY device show "$1" 2>/dev/null | awk 'NR==1 {print}' || true)"; fi
  printf '%s\n' "$gw"
}

step "1/9 활성 회선 확인"
NM="$(find_bin nmcli)" || die "nmcli가 필요합니다."
IP="$(find_bin ip)" || die "ip 명령이 필요합니다."
WIFI_IFACE="$(detect_wifi "${WIFI_IFACE:-}")"
[ -n "$WIFI_IFACE" ] || die "연결된 Wi-Fi가 없습니다."

declare -A CONN GW
for dev in "$WIFI_IFACE" "$LTE1_IFACE" "$LTE2_IFACE"; do
  if ! is_connected "$dev"; then
    [ "$dev" = "$WIFI_IFACE" ] && die "Wi-Fi($dev)가 연결되어 있지 않습니다."
    warn "$dev 는 현재 미연결/대기 상태입니다 (fail-closed 유지)."
    continue
  fi
  CONN[$dev]="$("$NM" -e no -g GENERAL.CONNECTION device show "$dev" 2>/dev/null || true)"
  GW[$dev]="$(gateway "$dev")"
  cidr="$(address "$dev")"
  [ -n "$cidr" ] && [ -n "${GW[$dev]}" ] || die "$dev 연결 정보가 부족합니다."
  info "$dev / ${CONN[$dev]:-unmanaged} / $cidr / 게이트웨이 ${GW[$dev]}"
done

step "2/9 Wi-Fi 기본 경로 유지 및 LTE metric 하향"
set_metric() {
  local dev="$1" metric="$2" conn="${CONN[$1]:-}" current
  [ -n "$conn" ] || return 0
  current="$("$NM" -g ipv4.route-metric con show "$conn" 2>/dev/null || true)"
  if [ "$current" != "$metric" ]; then
    SUDO "$NM" con mod "$conn" ipv4.route-metric "$metric"
    SUDO "$NM" device reapply "$dev" || warn "$dev 재적용 실패, 커널 경로를 확인합니다."
    info "$dev metric ${current:-자동} → $metric"
  else
    info "$dev metric 이미 $metric"
  fi
}

ensure_default_metric() {
  local dev="$1" gw="$2" metric="$3" old
  [ -n "$gw" ] || return 0
  SUDO "$IP" route replace default via "$gw" dev "$dev" metric "$metric"
  while read -r old; do
    [ "$old" = "$metric" ] || SUDO "$IP" route del default dev "$dev" metric "$old" || true
  done < <("$IP" -4 route show default dev "$dev" | awk '{m=0; for(i=1;i<NF;i++) if($i=="metric") m=$(i+1); print m}')
}

set_metric "$WIFI_IFACE" "$WIFI_METRIC"
ensure_default_metric "$WIFI_IFACE" "${GW[$WIFI_IFACE]}" "$WIFI_METRIC"
for dev in "$LTE1_IFACE" "$LTE2_IFACE"; do
  if [ -n "${CONN[$dev]:-}" ]; then
    set_metric "$dev" "$LTE_METRIC"
    ensure_default_metric "$dev" "${GW[$dev]}" "$LTE_METRIC"
  fi
done
"$IP" -4 route show default

step "3/9 nftables 준비"
if ! find_bin nft >/dev/null 2>&1; then
  SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a apt-get "${APT_LOCK[@]}" update
  SUDO env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=a DEBCONF_NONINTERACTIVE_SEEN=true \
    apt-get "${APT_LOCK[@]}" install -y "${APT_CONF[@]}" nftables
fi

step "4/9 1서버(:$LTE1_PORT) · 2서버(:$LTE2_PORT) 서비스 확인"
TS_IP="$(tailscale ip -4 2>/dev/null | awk 'NR==1 {print}' || true)"
HOST="${TS_IP:-0.0.0.0}"

tmp="$(mktemp)"
trap 'rm -f "$tmp"' EXIT
curl -fsSL "$REPO_RAW/pi_browser_server.py" -o "$tmp" || die "서버 다운로드 실패"
for setting in PI_PORT PI_LTE_IFACE PI_LTE_DAILY_LIMIT_MB; do
  grep -q "$setting" "$tmp" || die "내려받은 서버가 $setting 설정을 지원하지 않습니다."
done
SUDO install -D -o "$RUN_USER" -m 0644 "$tmp" "$PI_DIR/server.py"
rm -f "$tmp"
trap - EXIT

SUDO mkdir -p /etc/systemd/system/pi-browser.service.d
SUDO tee /etc/systemd/system/pi-browser.service.d/10-port.conf >/dev/null <<EOF
[Service]
Environment=PI_PORT=$LTE1_PORT
Environment=PI_LTE_IFACE=$LTE1_IFACE
Environment=PI_LTE_DAILY_LIMIT_MB=$LTE1_DAILY_LIMIT_MB
EOF

SUDO tee /etc/systemd/system/pi-browser-lte.service >/dev/null <<EOF
[Unit]
Description=sinymini Playwright Browser Server (LTE2 :$LTE2_PORT)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
Environment=HOME=$RUN_HOME
Environment=PI_BROWSER_HOST=$HOST
Environment=PI_PORT=$LTE2_PORT
Environment=PI_LTE_IFACE=$LTE2_IFACE
ExecStart=$PI_DIR/venv/bin/python $PI_DIR/server.py
AmbientCapabilities=CAP_NET_BIND_SERVICE
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

SUDO systemctl daemon-reload
SUDO systemctl enable --now pi-browser pi-browser-lte || warn "서비스 시작 확인 필요"

step "5/9 듀얼 LTE 라우팅 테이블 적용 (table $LTE1_TABLE & $LTE2_TABLE, fail-closed)"
ROUTE=/usr/local/sbin/pi-lte-route.sh
MARK=/usr/local/sbin/pi-lte-mark.sh
SUDO mkdir -p /usr/local/sbin
TMPHELPER="$(mktemp)"

helper_header() {
  printf '#!/usr/bin/env bash\nset -euo pipefail\nexport LC_ALL=C\n'
  printf 'IP=%q\nNM=%q\n' "$IP" "$NM"
  printf 'LTE1_IFACE=%q\nLTE1_TABLE=%q\nLTE1_MARK=%q\nLTE1_PRIO=%q\n' "$LTE1_IFACE" "$LTE1_TABLE" "$LTE1_MARK" "$LTE1_PRIO"
  printf 'LTE2_IFACE=%q\nLTE2_TABLE=%q\nLTE2_MARK=%q\nLTE2_PRIO=%q\n' "$LTE2_IFACE" "$LTE2_TABLE" "$LTE2_MARK" "$LTE2_PRIO"
  printf 'LTE_BH_METRIC=%q\nLTE_LIVE_METRIC=%q\n' "$LTE_BH_METRIC" "$LTE_LIVE_METRIC"
}

{
  helper_header
  declare -f is_connected address gateway
  cat <<'SCRIPT'
setup_table() {
  local dev="$1" table="$2" cidr gw src a b c d prefix net subnet line
  if ! "$IP" route show table "$table" 2>/dev/null | grep -q '^blackhole default'; then
    "$IP" route add blackhole default metric "$LTE_BH_METRIC" table "$table"
  fi
  if ! is_connected "$dev"; then
    echo "$dev 미연결 — table $table 은 blackhole(fail-closed)만 유지합니다." >&2
    return 0
  fi
  cidr="$(address "$dev")"
  gw="$(gateway "$dev")"
  if [ -z "$cidr" ] || [ -z "$gw" ]; then
    echo "$dev 주소·게이트웨이 부족 — table $table 은 blackhole(fail-closed)만 유지합니다." >&2
    return 0
  fi
  src="${cidr%/*}"
  IFS=. read -r a b c d <<<"$src"
  prefix="${cidr#*/}"
  net=$(( ((a<<24) | (b<<16) | (c<<8) | d) & (0xffffffff << (32-prefix)) ))
  printf -v subnet '%d.%d.%d.%d/%d' "$((net>>24))" "$((net>>16 & 255))" "$((net>>8 & 255))" "$((net & 255))" "$prefix"

  "$IP" route show table "$table" 2>/dev/null | while IFS= read -r line; do
    case "$line" in
      default\ blackhole*) ;;
      default*) "$IP" route del $line table "$table" 2>/dev/null || true ;;
    esac
  done
  "$IP" route replace "$subnet" dev "$dev" src "$src" table "$table"
  "$IP" route add default via "$gw" dev "$dev" src "$src" metric "$LTE_LIVE_METRIC" table "$table"
}

setup_table "$LTE1_IFACE" "$LTE1_TABLE"
setup_table "$LTE2_IFACE" "$LTE2_TABLE"
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" "$ROUTE"
SUDO "$ROUTE" || warn "라우팅 테이블 적용 확인 필요"

step "6/9 듀얼 LTE 패킷 마킹 설정"
CG1="$(systemctl show -p ControlGroup --value pi-browser 2>/dev/null || echo /system.slice/pi-browser.service)"
CG1="${CG1#/}"
[ -n "$CG1" ] || CG1="system.slice/pi-browser.service"
CG2="$(systemctl show -p ControlGroup --value pi-browser-lte 2>/dev/null || echo /system.slice/pi-browser-lte.service)"
CG2="${CG2#/}"
[ -n "$CG2" ] || CG2="system.slice/pi-browser-lte.service"
CG1_LVL="$(awk -F/ '{print NF}' <<<"$CG1")"
CG2_LVL="$(awk -F/ '{print NF}' <<<"$CG2")"
info "cgroup1(lvl $CG1_LVL)=$CG1 | cgroup2(lvl $CG2_LVL)=$CG2"
SUDO sysctl -w net.ipv4.conf.all.src_valid_mark=1 >/dev/null
SUDO sysctl -w net.ipv4.conf.all.rp_filter=2 >/dev/null
for dev in "$LTE1_IFACE" "$LTE2_IFACE"; do
  [ -e "/proc/sys/net/ipv4/conf/$dev/rp_filter" ] && SUDO sysctl -w "net.ipv4.conf.$dev.rp_filter=2" >/dev/null || true
done
{
  echo 'net.ipv4.conf.all.src_valid_mark=1'
  echo 'net.ipv4.conf.all.rp_filter=2'
  echo "net.ipv4.conf.$LTE1_IFACE.rp_filter=2"
  echo "net.ipv4.conf.$LTE2_IFACE.rp_filter=2"
} | SUDO tee /etc/sysctl.d/99-pi-lte.conf >/dev/null

{
  helper_header
  printf 'CG1=%q\nCG1_LVL=%q\nCG2=%q\nCG2_LVL=%q\n' "$CG1" "$CG1_LVL" "$CG2" "$CG2_LVL"
  helper_header_done=1
  declare -f find_bin warn
  cat <<'SCRIPT'
NFT="$(find_bin nft 2>/dev/null || true)"
IPT="$(find_bin iptables || true)"
bypass=(127.0.0.0/8 100.64.0.0/10 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 169.254.0.0/16)

nft_mark() {
  [ -n "$NFT" ] || return 1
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
    socket cgroupv2 level $CG1_LVL "$CG1" meta mark set $LTE1_MARK
    socket cgroupv2 level $CG2_LVL "$CG2" meta mark set $LTE2_MARK
    counter
  }
  chain post {
    type nat hook postrouting priority srcnat; policy accept;
    meta mark $LTE1_MARK masquerade
    meta mark $LTE2_MARK masquerade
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
  "$IPT" -t mangle -A PI_LTE -m cgroup --path "$CG1" -j MARK --set-mark "$LTE1_MARK" || return 1
  "$IPT" -t mangle -A PI_LTE -m cgroup --path "$CG2" -j MARK --set-mark "$LTE2_MARK" || return 1
  "$IPT" -t mangle -C OUTPUT -j PI_LTE 2>/dev/null || "$IPT" -t mangle -I OUTPUT 1 -j PI_LTE

  "$IPT" -t nat -D POSTROUTING -j PI_LTE_NAT 2>/dev/null || true
  "$IPT" -t nat -F PI_LTE_NAT 2>/dev/null || "$IPT" -t nat -N PI_LTE_NAT || return 1
  "$IPT" -t nat -A PI_LTE_NAT -m mark --mark "$LTE1_MARK" -j MASQUERADE || return 1
  "$IPT" -t nat -A PI_LTE_NAT -m mark --mark "$LTE2_MARK" -j MASQUERADE || return 1
  "$IPT" -t nat -C POSTROUTING -j PI_LTE_NAT 2>/dev/null || "$IPT" -t nat -I POSTROUTING 1 -j PI_LTE_NAT
}

if nft_mark; then
  mode=nft
else
  warn "nft 마킹 실패, iptables 시도"
  [ -n "$NFT" ] && "$NFT" delete table ip pi_lte 2>/dev/null || true
  if iptables_mark; then mode=iptables; else mode=failed; fi
fi
echo "$mode" >/run/pi-lte-mark.mode

ip_rule_replace() {
  local prio="$1" n=0
  shift
  while "$IP" rule del prio "$prio" 2>/dev/null; do
    n=$((n+1)); [ "$n" -ge 8 ] && break
  done
  "$IP" rule add prio "$prio" "$@"
}

prio=100
for cidr in "${bypass[@]}"; do
  ip_rule_replace "$prio" to "$cidr" lookup main suppress_prefixlength 0
  prio=$((prio+1))
done
ip_rule_replace "$LTE1_PRIO" fwmark "$LTE1_MARK" lookup "$LTE1_TABLE"
ip_rule_replace "$LTE2_PRIO" fwmark "$LTE2_MARK" lookup "$LTE2_TABLE"

/usr/local/sbin/pi-lte-route.sh || warn "라우팅 테이블 적용 확인 필요"
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" "$MARK"

SUDO tee /etc/systemd/system/pi-lte-mark.service >/dev/null <<'EOF'
[Unit]
After=network-online.target pi-browser.service pi-browser-lte.service
Wants=network-online.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/pi-lte-mark.sh

[Install]
WantedBy=multi-user.target
EOF

SUDO mkdir -p /etc/systemd/system/pi-browser.service.d /etc/systemd/system/pi-browser-lte.service.d
printf '[Service]\nExecStartPost=+/usr/local/sbin/pi-lte-mark.sh\n' | SUDO tee /etc/systemd/system/pi-browser.service.d/20-lte-mark.conf >/dev/null
printf '[Service]\nExecStartPost=+/usr/local/sbin/pi-lte-mark.sh\n' | SUDO tee /etc/systemd/system/pi-browser-lte.service.d/20-lte-mark.conf >/dev/null

step "7/9 정책 라우팅 규칙 적용"
SUDO systemctl daemon-reload
SUDO systemctl enable pi-lte-mark
SUDO systemctl restart pi-lte-mark

step "8/9 NetworkManager 회선 변경 처리 등록"
SUDO mkdir -p /etc/NetworkManager/dispatcher.d
{
  printf '#! /bin/sh\nset -eu\n'
  printf 'lte1=%q\ntab1=%q\nlte2=%q\ntab2=%q\nbh=%q\n' "$LTE1_IFACE" "$LTE1_TABLE" "$LTE2_IFACE" "$LTE2_TABLE" "$LTE_BH_METRIC"
  cat <<'SCRIPT'
iface="${1:-}"
action="${2:-}"
case "$iface" in
  "$lte1") table="$tab1" ;;
  "$lte2") table="$tab2" ;;
  *) exit 0 ;;
esac
case "$action" in
  up|dhcp4-change|reapply)
    /usr/local/sbin/pi-lte-route.sh >/dev/null 2>&1 || /usr/bin/logger -t pi-lte "$iface 경로 갱신 실패" || true ;;
  down)
    /sbin/ip route replace blackhole default metric "$bh" table "$table" 2>/dev/null || true ;;
esac
exit 0
SCRIPT
} > "$TMPHELPER"
SUDO install -o root -g root -m 0755 "$TMPHELPER" /etc/NetworkManager/dispatcher.d/90-lte-routing
rm -f "$TMPHELPER"

step "9/9 1·2서버 재시작 후 마킹 재적용 및 출구 IP 3종 검증"
SUDO systemctl restart pi-browser || warn "pi-browser 재시작 실패"
SUDO systemctl restart pi-browser-lte || warn "pi-browser-lte 재시작 실패"
SUDO systemctl restart pi-lte-mark || warn "pi-lte-mark 재적용 실패"
sleep 2

ext_ip_port() {
  local json
  json="$(curl -fs --max-time 20 "http://$1:$2/net" 2>/dev/null || true)"
  python3 -c 'import json,sys; print(json.load(sys.stdin).get("default_external_ip") or "")' <<<"$json" 2>/dev/null || true
}

wifi_ip="$(curl -fs --max-time 8 --interface "$WIFI_IFACE" https://api.ipify.org 2>/dev/null || true)"
lte1_ip="$(ext_ip_port "${TS_IP:-127.0.0.1}" "$LTE1_PORT")"
lte2_ip="$(ext_ip_port "${TS_IP:-127.0.0.1}" "$LTE2_PORT")"

printf '마킹 모드: %s\n' "$(cat /run/pi-lte-mark.mode 2>/dev/null || echo unknown)"
printf '\n%-8s %-24s %-18s\n' "대상" "인터페이스" "외부 IP"
printf '%-8s %-24s %-18s\n' "관리" "$WIFI_IFACE (Wi-Fi)" "${wifi_ip:-미확인}"
printf '%-8s %-24s %-18s\n' "1서버:80" "$LTE1_IFACE (LTE2)" "${lte1_ip:-미확인}"
printf '%-8s %-24s %-18s\n' "2서버:81" "$LTE2_IFACE (LTE1)" "${lte2_ip:-미확인}"
