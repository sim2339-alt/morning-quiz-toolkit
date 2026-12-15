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
```bash
curl -fsSL "https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/mini-lte-setup.sh?v=2" -o /tmp/mini-lte-setup.sh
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
- 실측(2026-12-15): 재부팅 명령 후 10.9초에 회선이 끊기고 약 2~4분 뒤 LTE IP가 `223.38.182.26` → `223.38.182.108`로 바뀌어 복구됐습니다. 복구 동안 `:81` 트래픽은 와이파이 IP로 자동 우회합니다.

---

## 💡 오픈소스 기반
- 공모주 크롤링 엔진: GitHub 오픈소스 `jiunbae/gong-mo`를 기반으로 가볍고 빠르게 커스텀 제작되었습니다.
