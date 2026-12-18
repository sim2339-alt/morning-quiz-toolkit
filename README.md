# 🛠️ 이신엽 선생님의 맞춤형 라이프 & 교실 자동화 툴킷 (Toolkit)

이 저장소는 초등 교실 아침 활동과 실생활 재테크(공모주 등)를 돕기 위해 피클 비서 몽실이와 함께 만든 파이썬 자동화 도구 모음입니다.

> 🤖 **제작**: 이신엽 선생님 & 피클 비서 몽실이  
> 📌 **계정**: `sim2339-alt`

---

## 📦 수록된 도구 목록

### 1. ☀️ 초등 아침 활동 창의 퀴즈 생성기 (`quiz_generator.py`)
- 교실 아침 자습 시간에 학생들과 함께 풀 수 있는 초성, 넌센스, 두뇌 수학, 창의력 연상 퀴즈를 자동으로 생성합니다.
```bash
python3 quiz_generator.py
```

### 2. 📈 38커뮤니케이션 공모주 실시간 일정 수집기 (`ipo_scraper.py`)
- 38커뮤니케이션 웹사이트에서 다가오는 **신규 상장 일정**과 **공모 청약 일정(희망가, 공모가, 주관사)**을 실시간으로 크롤링하여 요약해 줍니다.
```bash
python3 ipo_scraper.py
```

### 3. 🖥️ 미니 PC(sinymini) 원클릭 풀세트 설치 (`mini-setup.sh`)
- Ubuntu 24.04 x86_64(T9 미니 PC) 한 대를 `sinypi`와 같은 원격 브라우저 서버로 만듭니다. Tailscale exit node용 IP 포워딩, `pi-browser`(Playwright Chromium 브라우저 서버 :80), `pi-vnc`(noVNC :6080), `xrdp`(원격 데스크톱 :3389), ssh, 한글 입력기(`fcitx5-hangul`)를 한 번에 설치합니다.
```bash
curl -fsSL https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/mini-setup.sh -o /tmp/mini-setup.sh
bash /tmp/mini-setup.sh
```
- 몇 번 다시 실행해도 결과가 같은 멱등 스크립트이며, 마지막에 `/health` 응답과 `pi-browser`·`pi-vnc`·`xrdp`·`ssh` 상태를 출력합니다.
- 전제: `tailscale up`으로 이미 로그인돼 있어야 `100.x` 주소에 바인딩됩니다(없으면 `127.0.0.1`에 묶고 경고).

### 4. 🔀 1·2서버 회선 분리 (`mini-lte-setup.sh`)
- `sinymini`의 브라우저 서버 두 개를 **다른 인터넷 회선**에 묶습니다. **`:80`은 Wi-Fi(`wlp3s0`, metric 50)**, **`:81`은 USB 테더링(`enx*`/`usb*`, SKT LTE, metric 600)**.
- `pi-browser-lte.service`(:81) 등록 + cgroupv2·nftables 마킹(`0x102`) + `ip rule`(사설망·Tailscale은 항상 `main`, 마킹 패킷은 테이블 `102`) + NetworkManager dispatcher(테더링 재연결 시 자동 갱신)를 한 번에 설정합니다. 마킹된 `:81` 패킷은 나갈 때 LTE 인터페이스 주소로 SNAT(`nft` postrouting masquerade)해, 와이파이 기준으로 골라진 출발지 IP 때문에 테더링 게이트웨이가 응답을 못 돌려주는 문제(`curl exited 28`)를 막습니다.
- **fail-closed**: 테이블 `102`에는 항상 `blackhole default metric 9999`를 유지하고, LTE가 살아 있을 때만 `default via <gw> dev <lte> metric 100`을 그 위에 올립니다. 회선이 끊겨 장치 경로가 사라져도 blackhole이 남아 **`:81` 트래픽이 와이파이(`main`)로 새지 않고 즉시 차단**됩니다. `127/8`·`100.64/10`(Tailscale)·`10/8`·`172.16/12`·`192.168/16`은 `ip rule … lookup main suppress_prefixlength 0`로 예외 처리해, LTE가 끊겨도 `:81` API 제어·로컬 응답은 그대로 동작합니다(`mini-lte-setup.sh`의 5·8·9단계).
```bash
curl -fsSL "https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/mini-lte-setup.sh?v=3" -o /tmp/mini-lte-setup.sh
bash /tmp/mini-lte-setup.sh
```
- 마지막에 `:80`·`:81`의 `/net` `default_external_ip`를 표로 찍어 두 회선이 실제로 다른 IP로 나가는지 확인합니다(같으면 종료코드 1).
- `pi_browser_server.py` v17: `PI_PORT` 환경변수로 포트 지정, `/net`의 `default_external_ip`, `/health`의 `port` 추가.

### 5. 🔄 LTE 라우터 원격 재부팅·IP 교체 (`pi_browser_server.py` v19)
- USB 테더링 LTE 라우터(`UFI-JZ_V3.0.0`, `http://192.168.42.129`)를 관리자 API로 원격 재부팅하고, 재부팅 전후의 LTE 외부 IP가 바뀌었는지 확인합니다.
- `GET /lte/ip` — LTE 동글 인터페이스(`enx*`/`usb*`/`wwp*`/`wwan*`, `LTE_IFACE`로 고정 가능)로 직접 나가 본 LTE 외부 IP와, 기본 경로 IP를 함께 돌려줍니다(`:81`은 LTE, `:80`은 Wi-Fi).
- `POST /lte/reboot` — 본문은 모두 선택값입니다.
```bash
curl -s -X POST http://100.93.245.50:81/lte/reboot -H 'Content-Type: application/json' \
  -d '{"wait": true, "timeout_sec": 240}'
```
  - `wait: true`(기본)이면 LTE 인터페이스 IP가 끊기는 것을 먼저 확인한 뒤, 다시 응답할 때까지 5초 간격으로 폴링하고 `before_ip`·`after_ip`·`changed`·`down_sec`·`restored_sec`·`recovery_sec`·`elapsed_sec`·`samples`를 반환합니다. `timeout_sec` 기본 240초(10~900).
  - **LTE IP는 항상 동글 인터페이스로 직접 재므로, 회선이 끊긴 동안 와이파이로 우회한 IP를 복구로 잘못 판정하지 않습니다**(그 IP는 `fallback_ip_while_down`에 따로 기록).
  - `dry_run: true`는 로그인까지만 하고 재부팅 요청은 보내지 않습니다.
- 라우터 API: 로그인 `POST /api/loginInfo/loginWithPwd2PC?locale=en`(`account=useradmin&pwd=…`), 재부팅 `POST /api/system/fun?locale=en`(`type=0`). 비밀번호·주소·재부팅 코드·인터페이스·기본 대기시간은 `LTE_ROUTER_PASSWORD`·`LTE_ROUTER_URL`·`LTE_REBOOT_TYPE`·`LTE_IFACE`·`LTE_REBOOT_TIMEOUT` 환경변수로 바꿀 수 있습니다.
- 실측(2026-12-15): 재부팅 명령 후 10.9초에 회선이 끊기고 약 2~4분 뒤 LTE IP가 `223.38.182.26` → `223.38.182.108`로 바뀌어 복구됐습니다. `mini-lte-setup.sh`를 적용한 뒤에는 복구 동안 `:81`이 와이파이로 우회하지 않고 **차단(fail-closed)**되며, 우회한 와이파이 IP는 `fallback_ip_while_down`에만 기록됩니다.

### 6. 📊 일별·월별 LTE 데이터 사용량 (`GET /lte/usage`, `pi_browser_server.py` v27)
- sinymini는 `PI_LTE_IFACE`로 1서버(:80, LG U+ `enxac0033aa9633`)와 2서버(:81, SKT `enx025002326664`)의 사용량과 IP 조회 대상을 고정합니다. 미설정 시 `LTE_IFACE`, 자동 감지 순으로 선택합니다.
- 1서버는 `PI_LTE_DAILY_LIMIT_MB=500`으로 설정합니다. 일일 한도에 도달하면 `POST /act`는 강제 요청에도 HTTP 429(`lte_daily_limit_reached`)와 사용량·한도·날짜·초기화 시각을 반환합니다. 매일 00:00 KST에 해제되며 기본값 0은 일일 제한을 끕니다. 2서버는 매월 1일 00:00 KST에 초기화되는 월 7.8GB 한도를 유지합니다.
- 커널 카운터 누적값은 `/opt/pi-browser/lte_usage_{port}_{iface}.json`에 저장합니다. 인터페이스를 지정하지 않으면 `lte_usage_{port}.json`을 사용하며, 쓰기 실패 시 `~/.pi-browser/`에 같은 이름으로 저장합니다. `LTE_USAGE_PATH`로 기본 경로를 바꿀 수 있습니다.
- 동글 재연결·미니 PC 재부팅으로 카운터가 0이 되거나 줄어들 수 있어, 직전 샘플과 비교해 `cur >= last`면 `cur-last`, `cur < last`면 `cur`를 더하는 **델타 누적** 방식입니다. 30초 간격 백그라운드 스레드 + `GET /lte/usage` 호출 시 + `POST /lte/reboot` 직전에 샘플링합니다.
- 기본적으로 :81 또는 `PI_LTE_IFACE`나 양수 일일 한도를 설정한 서버가 기록합니다. `LTE_USAGE_WRITER`로 쓰기 여부를 지정할 수 있습니다. `LTE_USAGE_LIMIT_GB`(8)·`LTE_USAGE_ALERT_GB`(7.5)·`LTE_USAGE_INTERVAL`(30) 환경변수로 조정합니다.
```bash
curl -s http://100.93.245.50:81/lte/usage
# {"ok":true,"month":"2026-12","iface":"enx025002326664","rx_bytes":…,"tx_bytes":…,
#  "total_bytes":…,"total_mb":…,"total_gb":…,"limit_gb":8.0,"alert_gb":7.5,
#  "alert_reached":false,"updated_at":"2026-12-15T11:0x:xx+09:00", …}
```
- `/net`에 `lte_table`·`lte_table_routes`(테이블 102 내용)를 추가해 fail-closed(blackhole) 여부를 원격에서 확인할 수 있습니다.

### 7. 📸 화면 확인용 스크린샷 (`GET /screenshot`, `/act`의 `screenshot`) — v22
- 현재 열려 있는 브라우저 화면을 base64로 돌려줍니다(사용자가 화면 확인을 요청했을 때만 사용, 평소 응모 루틴에서는 캡처하지 않습니다).
```bash
curl -s "http://100.93.245.50:80/screenshot?full_page=false&profile=default"
# {"ok":true,"url":"…","bytes":…,"format":"png","screenshot_b64":"iVBORw0…","image_base64":"iVBORw0…"}
```
- `/act` 액션으로도 가능합니다: `{"actions":[{"type":"screenshot","full_page":false}]}` → 결과의 `results[i].screenshot_b64`(v20 호환 별칭 `image_base64`도 같은 값으로 함께 옵니다).
- `full_page=true`면 전체 페이지, `url=`을 주면 그 주소로 이동한 뒤, `wait_ms=`만큼 기다린 뒤 찍습니다.
- 옵션: `selector`(그 요소만 캡처, CSS 선택자), `format`(`png`|`jpeg`, 기본 `png`), `quality`(jpeg 1~100, 기본 80), `save_as`(파일명만 — `/tmp/pi-browser-uploads/` 안에 저장하고 `saved_path`를 돌려주므로 `/act`의 `set_input_files`로 바로 첨부 가능, `../`나 하위 경로는 HTTP 400).
```bash
curl -s "http://100.93.245.50:80/screenshot?format=jpeg&quality=60&selector=%23main"
curl -s -X POST http://100.93.245.50:80/act -H 'Content-Type: application/json' \
  -d '{"actions":[{"type":"screenshot","format":"jpeg","quality":70,"save_as":"shot.jpg"}]}'
```

### 8. 🛑 월 LTE 하드 한도 자동 차단 (`pi_browser_server.py` v21)
- 월 LTE 사용량이 `LTE_HARD_LIMIT_GB`(기본 7.8GB)에 도달하면 **:81만** `POST /act`에 HTTP 429와 `{"ok":false,"error":"lte_monthly_limit_reached",…}`를 반환합니다. :80은 차단하지 않습니다.
- `/health`·`/lte/usage`에서 한도(`hard_limit_gb`), 차단 여부(`hard_limit_blocked`), 자동 해제 시각(`hard_limit_resets_at`, 다음 달 1일 00:00 KST)을 확인합니다.
```bash
curl -s http://100.93.245.50:81/lte/usage
curl -s -o /dev/null -w '%{http_code}' -X POST http://100.93.245.50:81/act -H 'Content-Type: application/json' -d '{"actions":[]}'
```

---

## 💡 오픈소스 기반
- 공모주 크롤링 엔진: GitHub 오픈소스 `jiunbae/gong-mo`를 기반으로 가볍고 빠르게 커스텀 제작되었습니다.
