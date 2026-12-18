#!/usr/bin/env python3
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import hashlib
import http.cookiejar
import importlib
import importlib.util
import ipaddress
import json
import math
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from playwright.sync_api import sync_playwright
import uvicorn


@asynccontextmanager
async def _lifespan(app):
    _start_idle_thread()
    _start_schedule_threads()
    try:
        yield
    finally:
        _stop_idle_thread()
        _stop_schedule_threads()


app = FastAPI(title="sinypi-browser", lifespan=_lifespan)
port = int(os.environ.get("PI_PORT") or os.environ.get("PI_BROWSER_PORT") or "80")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pw")
_state_cond = threading.Condition()
_pw = None
_ctx = None
_page = None
_profile = "default"
_last_used = 0.0
BUSY_TTL_SEC = 180.0
IDLE_TIMEOUT_SEC = int(os.environ.get("PI_BROWSER_IDLE_SEC", "180"))
IDLE_CHECK_SEC = max(0.2, float(os.environ.get("PI_BROWSER_IDLE_CHECK_SEC", "10")))
_last_activity: float = 0.0
_last_act_at: Optional[float] = None
_inflight: int = 0
_idle_closing: bool = False
_idle_lock = threading.Lock()
_idle_stop = threading.Event()
_idle_thread = None

PROFILE_ROOT = Path.home() / ".pi-browser" / "profiles"
PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
UPLOAD_ROOT = Path("/tmp/pi-browser-uploads")
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
RAW_URL = "https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/pi_browser_server.py"
VERSION = "27"

# --- Notion real-time timetable sync (🖥️ siny서버 실시간 시간표) ---------------
# Enabled only when all three env vars are set, so a plain local run of the
# server never talks to Notion and the browser API is never slowed by it.
NOTION_SCHEDULE_TOKEN = os.environ.get("NOTION_SCHEDULE_TOKEN", "").strip()
NOTION_SCHEDULE_DB_ID = os.environ.get("NOTION_SCHEDULE_DB_ID", "").strip()
SERVER_NAME = os.environ.get("SERVER_NAME", "").strip()
NOTION_API_BASE = "https://api.notion.com/v1"
NOTION_API_VERSION = "2025-09-03"
NOTION_TIMEOUT_SEC = 5.0
NOTION_SCHEDULE_REFRESH_SEC = float(os.environ.get("NOTION_SCHEDULE_REFRESH_SEC", "600"))
SCHEDULE_BUSY = "🔴 사용중"
SCHEDULE_OWNER_DONE = "🟡 주인완료·대여가능"
SCHEDULE_FREE = "🟢 비어있음"

_sched_rows: Dict[str, Dict[str, str]] = {}  # 시간대 -> {"page_id", "owner"}
_sched_rows_at = 0.0
_sched_data_source_id: Optional[str] = None
_sched_open_slot: Optional[str] = None
_sched_lock = threading.Lock()
_sched_queue: "queue.Queue" = queue.Queue(maxsize=256)
_sched_worker: Optional[threading.Thread] = None
_sched_refresher: Optional[threading.Thread] = None
_sched_stop = threading.Event()


def _schedule_enabled() -> bool:
    return bool(NOTION_SCHEDULE_TOKEN and NOTION_SCHEDULE_DB_ID and SERVER_NAME)


def _schedule_slot(now: Optional[datetime] = None) -> str:
    """KST 30-minute slot label, e.g. '02:30~03:00', '23:30~24:00'."""
    now = now or _now_kst()
    start = now.replace(minute=30 if now.minute >= 30 else 0, second=0, microsecond=0)
    end = start + timedelta(minutes=30)
    tail = f"{end:%H:%M}" if end.date() == start.date() else "24:00"
    return f"{start:%H:%M}~{tail}"


def _schedule_stamp(now: Optional[datetime] = None) -> str:
    return (_now_kst() if now is None else now).strftime("%Y-%m-%d %H:%M:%S")


def _notion_request(method: str, path: str,
                    body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        NOTION_API_BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {NOTION_SCHEDULE_TOKEN}",
            "Notion-Version": NOTION_API_VERSION,
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=NOTION_TIMEOUT_SEC) as resp:
        raw = resp.read().decode("utf-8", "replace")
    return json.loads(raw) if raw else {}


def _schedule_data_source() -> str:
    global _sched_data_source_id
    if _sched_data_source_id:
        return _sched_data_source_id
    db = _notion_request("GET", f"/databases/{NOTION_SCHEDULE_DB_ID}")
    sources = db.get("data_sources") or []
    if not sources:
        raise RuntimeError("notion database has no data source")
    _sched_data_source_id = sources[0]["id"]
    return _sched_data_source_id


def _schedule_fetch_rows() -> Dict[str, Dict[str, str]]:
    rows: Dict[str, Dict[str, str]] = {}
    cursor: Optional[str] = None
    for _ in range(5):
        body: Dict[str, Any] = {
            "filter": {"property": "서버", "select": {"equals": SERVER_NAME}},
            "page_size": 100,
        }
        if cursor:
            body["start_cursor"] = cursor
        data = _notion_request(
            "POST", f"/data_sources/{_schedule_data_source()}/query", body)
        for row in data.get("results", []):
            props = row.get("properties", {})
            title = props.get("시간대", {}).get("title") or []
            slot = "".join(t.get("plain_text", "") for t in title).strip()
            if not slot:
                continue
            owner = props.get("고정 주인", {}).get("rich_text") or []
            rows[slot] = {
                "page_id": row.get("id"),
                "owner": "".join(t.get("plain_text", "") for t in owner).strip(),
            }
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return rows


def _schedule_rows(force: bool = False) -> Dict[str, Dict[str, str]]:
    """Cached {시간대: {page_id, owner}} for this SERVER_NAME."""
    global _sched_rows, _sched_rows_at
    with _sched_lock:
        fresh = bool(_sched_rows) and (time.time() - _sched_rows_at) < NOTION_SCHEDULE_REFRESH_SEC
        if fresh and not force:
            return _sched_rows
    rows = _schedule_fetch_rows()
    with _sched_lock:
        _sched_rows = rows
        _sched_rows_at = time.time()
        return _sched_rows


def _schedule_props(status: str, user: str, stamp: str) -> Dict[str, Any]:
    return {
        "현재 상태": {"select": {"name": status}},
        "현재 사용자": {"rich_text": [{"type": "text", "text": {"content": user}}] if user else []},
        "마지막 갱신": {"rich_text": [{"type": "text", "text": {"content": stamp}}]},
    }


def _schedule_patch(slot: str, status: str, user: str, stamp: str,
                    rows: Optional[Dict[str, Dict[str, str]]] = None) -> bool:
    table = _schedule_rows() if rows is None else rows
    row = table.get(slot)
    if not row:
        return False
    _notion_request("PATCH", f"/pages/{row['page_id']}",
                    {"properties": _schedule_props(status, user, stamp)})
    return True


def _schedule_handle(event: Dict[str, Any]) -> None:
    """Apply one open/close event to Notion. Runs on the worker thread only."""
    global _sched_open_slot
    if not _schedule_enabled():
        return
    now = _now_kst()
    stamp = _schedule_stamp(now)
    rows = _schedule_rows()
    if event.get("kind") == "open":
        slot = event.get("slot") or _schedule_slot(now)
        if slot not in rows:
            rows = _schedule_rows(force=True)
        if slot not in rows:
            print(f"schedule: no notion row for {SERVER_NAME} {slot}",
                  file=sys.stderr, flush=True)
            return
        _schedule_patch(slot, SCHEDULE_BUSY, (event.get("profile") or "").strip(), stamp, rows)
        _sched_open_slot = slot
        return
    profile = (event.get("profile") or "").strip()
    current = _schedule_slot(now)
    opened = event.get("slot") or _sched_open_slot
    targets = ([opened] if opened and opened != current else []) + [current]
    if any(s not in rows for s in targets):
        rows = _schedule_rows(force=True)
    for slot in targets:
        owner = (rows.get(slot, {}).get("owner") or "").strip()
        status = SCHEDULE_OWNER_DONE if profile and owner == profile else SCHEDULE_FREE
        _schedule_patch(slot, status, "", stamp, rows)
    _sched_open_slot = None


def _schedule_worker_loop() -> None:
    while not _sched_stop.is_set():
        try:
            event = _sched_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        try:
            _schedule_handle(event)
        except Exception:
            print("schedule: notion update failed", file=sys.stderr, flush=True)
            traceback.print_exc()
        finally:
            _sched_queue.task_done()


def _schedule_refresh_loop() -> None:
    while not _sched_stop.is_set():
        try:
            if _schedule_enabled():
                _schedule_rows(force=True)
        except Exception:
            print("schedule: notion row refresh failed", file=sys.stderr, flush=True)
        _sched_stop.wait(NOTION_SCHEDULE_REFRESH_SEC)


def _schedule_event(kind: str, **kw: Any) -> None:
    """Queue a Notion update. Never blocks and never raises into the browser path."""
    if not _schedule_enabled():
        return
    try:
        _sched_queue.put_nowait({"kind": kind, "at": time.time(), **kw})
    except queue.Full:
        print("schedule: queue full, event dropped", file=sys.stderr, flush=True)


def _start_schedule_threads() -> None:
    global _sched_worker, _sched_refresher
    if not _schedule_enabled() or (_sched_worker and _sched_worker.is_alive()):
        return
    _sched_stop.clear()
    _sched_worker = threading.Thread(target=_schedule_worker_loop,
                                     name="notion-schedule", daemon=True)
    _sched_worker.start()
    _sched_refresher = threading.Thread(target=_schedule_refresh_loop,
                                        name="notion-schedule-refresh", daemon=True)
    _sched_refresher.start()


def _stop_schedule_threads() -> None:
    _sched_stop.set()


def _schedule_state() -> Dict[str, Any]:
    with _sched_lock:
        return {
            "enabled": _schedule_enabled(),
            "server": SERVER_NAME or None,
            "database": NOTION_SCHEDULE_DB_ID or None,
            "rows": len(_sched_rows),
            "rows_age_sec": round(time.time() - _sched_rows_at, 1) if _sched_rows_at else None,
            "open_slot": _sched_open_slot,
            "slot_now": _schedule_slot(),
            "queued": _sched_queue.qsize(),
        }


# Real domestic (Korean) Samsung Galaxy models. The device is chosen from the
# profile name with a stable hash, so one profile always looks like one phone,
# even after a restart, and different profiles look like different phones.
MOBILE_DEVICES: List[Dict[str, Any]] = [
    {"model": "SM-S928N", "name": "Galaxy S24 Ultra", "android": "14",
     "viewport": {"width": 412, "height": 891}, "dpr": 3.5,
     "gl_vendor": "Qualcomm", "gl_renderer": "Adreno (TM) 750",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-S921N", "name": "Galaxy S24", "android": "14",
     "viewport": {"width": 412, "height": 891}, "dpr": 2.625,
     "gl_vendor": "Samsung", "gl_renderer": "Samsung Xclipse 940",
     "hardware_concurrency": 10, "device_memory": 8},
    {"model": "SM-S918N", "name": "Galaxy S23 Ultra", "android": "14",
     "viewport": {"width": 412, "height": 882}, "dpr": 3.5,
     "gl_vendor": "Qualcomm", "gl_renderer": "Adreno (TM) 740",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-S911N", "name": "Galaxy S23", "android": "14",
     "viewport": {"width": 412, "height": 891}, "dpr": 2.625,
     "gl_vendor": "Qualcomm", "gl_renderer": "Adreno (TM) 740",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-F731N", "name": "Galaxy Z Flip5", "android": "14",
     "viewport": {"width": 412, "height": 1006}, "dpr": 2.625,
     "gl_vendor": "Qualcomm", "gl_renderer": "Adreno (TM) 740",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-A546S", "name": "Galaxy A54 5G", "android": "14",
     "viewport": {"width": 412, "height": 891}, "dpr": 2.625,
     "gl_vendor": "ARM", "gl_renderer": "Mali-G68",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-S908N", "name": "Galaxy S22 Ultra", "android": "13",
     "viewport": {"width": 412, "height": 880}, "dpr": 3.5,
     "gl_vendor": "Qualcomm", "gl_renderer": "Adreno (TM) 730",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-S901N", "name": "Galaxy S22", "android": "13",
     "viewport": {"width": 412, "height": 891}, "dpr": 2.625,
     "gl_vendor": "Samsung", "gl_renderer": "Samsung Xclipse 920",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-G996N", "name": "Galaxy S21+ 5G", "android": "13",
     "viewport": {"width": 412, "height": 914}, "dpr": 2.625,
     "gl_vendor": "ARM", "gl_renderer": "Mali-G78",
     "hardware_concurrency": 8, "device_memory": 8},
    {"model": "SM-A155N", "name": "Galaxy A15", "android": "14",
     "viewport": {"width": 360, "height": 800}, "dpr": 2,
     "gl_vendor": "ARM", "gl_renderer": "Mali-G57",
     "hardware_concurrency": 8, "device_memory": 4},
    {"model": "SM-M135N", "name": "Galaxy M13", "android": "13",
     "viewport": {"width": 360, "height": 800}, "dpr": 2,
     "gl_vendor": "ARM", "gl_renderer": "Mali-G52",
     "hardware_concurrency": 8, "device_memory": 4},
]


def _pick_mobile_device(profile: str) -> Dict[str, Any]:
    """Pick the phone this profile always uses (sha256 -> stable across restarts)."""
    digest = hashlib.sha256((profile or "default").encode("utf-8")).hexdigest()
    return MOBILE_DEVICES[int(digest, 16) % len(MOBILE_DEVICES)]


def _mobile_ua(device: Dict[str, Any]) -> str:
    return (
        "Mozilla/5.0 (Linux; Android {ver}; {model}) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
    ).format(ver=device["android"], model=device["model"])



# --- Tapo P110 smart plug (python-kasa, KLAP) ---------------------------------
# The password is only ever read from the config file written by POST /tapo/config.
# It is never logged, echoed back, or committed to the repository.
TAPO_CONFIG_PATH = Path(os.environ.get("TAPO_CONFIG_PATH", "/opt/pi-browser/tapo_config.json"))
TAPO_FALLBACK_CONFIG_PATH = Path.home() / ".pi-browser" / "tapo_config.json"
_tapo_lock = threading.Lock()
_kasa_install_lock = threading.Lock()
_kasa_module = None
_kasa_install_state: Dict[str, Any] = {"state": "unknown", "error": None}


def _kasa_installed() -> bool:
    try:
        return importlib.util.find_spec("kasa") is not None
    except Exception:
        return False


def _background_ensure_kasa() -> None:
    """Warm python-kasa right after the credentials land, so the first /tapo/* call is fast."""
    if _kasa_install_state.get("state") == "installing":
        return
    _kasa_install_state["state"] = "installing"
    try:
        _ensure_kasa()
        _kasa_install_state["state"] = "installed"
    except Exception as e:
        detail = getattr(e, "detail", None) or f"{type(e).__name__}: {e}"
        _kasa_install_state["state"] = "failed"
        _kasa_install_state["error"] = str(detail)[:400]


def _kasa_version() -> Optional[str]:
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("python-kasa")
    except Exception:
        return None


def _find_chromium() -> Optional[str]:
    for name in ("chromium", "chromium-browser", "google-chrome"):
        p = shutil.which(name)
        if p:
            return p
    return None


def _clean_singleton_locks(user_dir: Path) -> None:
    for lock_name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        p = user_dir / lock_name
        if p.exists() or p.is_symlink():
            try:
                p.unlink()
            except Exception:
                pass


def _mobile_init_script(device: Optional[Dict[str, Any]] = None) -> str:
    dev = device or MOBILE_DEVICES[0]
    script = """
(() => {
    function setProperty(obj, prop, value) {
        try {
            Object.defineProperty(obj, prop, {get: () => value, configurable: true});
        } catch {}
    }

    setProperty(navigator, 'webdriver', undefined);
    setProperty(navigator, 'platform', 'Linux armv8l');
    setProperty(navigator, 'maxTouchPoints', 5);
    setProperty(navigator, 'hardwareConcurrency', __HC__);
    setProperty(navigator, 'deviceMemory', __DM__);

    const brands = [
        {brand: 'Google Chrome', version: '131'},
        {brand: 'Chromium', version: '131'},
        {brand: 'Not_A Brand', version: '24'}
    ];
    const basic = {brands, mobile: true, platform: 'Android'};
    setProperty(navigator, 'userAgentData', {
        ...basic,
        async getHighEntropyValues(hints) {
            return {
                ...basic,
                architecture: 'arm',
                bitness: '64',
                fullVersionList: [
                    {brand: 'Google Chrome', version: '131.0.6778.135'},
                    {brand: 'Chromium', version: '131.0.6778.135'},
                    {brand: 'Not_A Brand', version: '24.0.0.0'}
                ],
                model: '__MODEL__',
                platformVersion: '__PV__',
                uaFullVersion: '131.0.6778.135',
                wow64: false,
                formFactors: ['Mobile']
            };
        },
        toJSON() {
            return {...basic};
        }
    });

    for (const name of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
        try {
            const proto = window[name].prototype;
            const original = proto.getParameter;
            function getParameter(parameter) {
                if (parameter === 0x9245) return '__VENDOR__';
                if (parameter === 0x9246) return '__RENDERER__';
                return original.apply(this, arguments);
            }
            Object.defineProperty(getParameter, 'toString', {
                value: () => original.toString(), configurable: true
            });
            proto.getParameter = getParameter;
        } catch {}
    }
})();
"""
    return (
        script.replace("__HC__", str(dev["hardware_concurrency"]))
        .replace("__DM__", str(dev["device_memory"]))
        .replace("__MODEL__", dev["model"])
        .replace("__PV__", "{}.0.0".format(dev["android"]))
        .replace("__VENDOR__", dev["gl_vendor"])
        .replace("__RENDERER__", dev["gl_renderer"])
    )


def _mobile_headers() -> Dict[str, str]:
    return {
        "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "Sec-CH-UA-Mobile": "?1",
        "Sec-CH-UA-Platform": '"Android"',
    }


def _windows_init_script() -> str:
    return """
(() => {
    function setProperty(obj, prop, value) {
        try {
            Object.defineProperty(obj, prop, {get: () => value, configurable: true});
        } catch {}
    }

    setProperty(navigator, 'webdriver', undefined);
    setProperty(navigator, 'platform', 'Win32');
    setProperty(navigator, 'hardwareConcurrency', 8);
    setProperty(navigator, 'deviceMemory', 8);

    const brands = [
        {brand: 'Google Chrome', version: '131'},
        {brand: 'Chromium', version: '131'},
        {brand: 'Not_A Brand', version: '24'}
    ];
    const basic = {brands, mobile: false, platform: 'Windows'};
    setProperty(navigator, 'userAgentData', {
        ...basic,
        async getHighEntropyValues(hints) {
            return {
                ...basic,
                architecture: 'x86',
                bitness: '64',
                fullVersionList: [
                    {brand: 'Google Chrome', version: '131.0.6778.135'},
                    {brand: 'Chromium', version: '131.0.6778.135'},
                    {brand: 'Not_A Brand', version: '24.0.0.0'}
                ],
                model: '',
                platformVersion: '15.0.0',
                uaFullVersion: '131.0.6778.135',
                wow64: false,
                formFactors: ['Desktop']
            };
        },
        toJSON() {
            return {...basic};
        }
    });

    for (const name of ['WebGLRenderingContext', 'WebGL2RenderingContext']) {
        try {
            const proto = window[name].prototype;
            const original = proto.getParameter;
            function getParameter(parameter) {
                if (parameter === 0x9245) return 'Google Inc. (NVIDIA)';
                if (parameter === 0x9246) return 'ANGLE (NVIDIA, NVIDIA GeForce GTX 1660 SUPER Direct3D11 vs_5_0 ps_5_0, D3D11)';
                return original.apply(this, arguments);
            }
            Object.defineProperty(getParameter, 'toString', {
                value: () => original.toString(), configurable: true
            });
            proto.getParameter = getParameter;
        } catch {}
    }
})();
"""


def _windows_headers() -> Dict[str, str]:
    return {
        "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "Sec-CH-UA-Mobile": "?0",
        "Sec-CH-UA-Platform": '"Windows"',
    }


def _ua_profile(mode: str, profile: str = "default") -> Dict[str, Any]:
    if mode == "mobile":
        device = _pick_mobile_device(profile)
        ua = _mobile_ua(device)
        vp = dict(device["viewport"])
        init_script = _mobile_init_script(device)
        headers = _mobile_headers()
        dpr = device["dpr"]
        device_model: Optional[str] = device["model"]
    elif mode == "windows":
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        vp = {"width": 1280, "height": 900}
        init_script = _windows_init_script()
        headers = _windows_headers()
        dpr = 1
        device_model = None
    else:
        ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        vp = {"width": 1280, "height": 900}
        init_script = "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
        headers = None
        dpr = 1
        device_model = None
    mobile = mode == "mobile"
    return {
        "ua": ua,
        "viewport": vp,
        "device_scale_factor": dpr,
        "device_model": device_model,
        "is_mobile": mobile,
        "has_touch": mobile,
        "init_script": init_script,
        "extra_http_headers": headers,
    }


def _ensure_page(profile: str = "default", force: bool = False, headless: Optional[bool] = None, ua_mode: Optional[str] = None):
    global _pw, _ctx, _page, _profile, _last_used
    want_headless = True if headless is None else headless
    if _ctx is not None and _profile != profile:
        elapsed = time.time() - _last_used
        if not force and elapsed < BUSY_TTL_SEC:
            raise HTTPException(
                status_code=409,
                detail=f"Busy with profile '{_profile}' ({int(elapsed)}s ago). Wait or call /close first.",
            )
        try:
            _schedule_event("close", profile=_profile)
            _ctx.close()
        except Exception:
            pass
        _ctx = None
        _page = None
    if _pw is None:
        _pw = sync_playwright().start()
    if _ctx is None:
        _profile = profile
        user_dir = PROFILE_ROOT / profile
        user_dir.mkdir(parents=True, exist_ok=True)
        _clean_singleton_locks(user_dir)
        exe = _find_chromium()
        env = dict(os.environ)
        if not want_headless:
            env.setdefault("DISPLAY", ":99")
        mode = (ua_mode or "mobile").lower()
        launch_profile = _ua_profile(mode, profile=profile)
        kwargs: Dict[str, Any] = {
            "user_data_dir": str(user_dir),
            "headless": want_headless,
            "env": env,
            "viewport": launch_profile["viewport"],
            "device_scale_factor": launch_profile["device_scale_factor"],
            "is_mobile": launch_profile["is_mobile"],
            "has_touch": launch_profile["has_touch"],
            "locale": "ko-KR",
            "timezone_id": "Asia/Seoul",
            "user_agent": launch_profile["ua"],
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--password-store=basic",
            ],
        }
        if launch_profile["extra_http_headers"] is not None:
            kwargs["extra_http_headers"] = launch_profile["extra_http_headers"]
        if exe:
            kwargs["executable_path"] = exe
        _ctx = _pw.chromium.launch_persistent_context(**kwargs)
        _ctx.add_init_script(launch_profile["init_script"])
        _page = _ctx.pages[0] if _ctx.pages else _ctx.new_page()
        _schedule_event("open", profile=profile, slot=_schedule_slot())
    elif _page is None or _page.is_closed():
        _page = _ctx.pages[-1] if _ctx.pages else _ctx.new_page()
    _last_used = time.time()
    return _page


def _list_tabs() -> List[Dict[str, Any]]:
    if _ctx is None:
        return []
    tabs = []
    for i, p in enumerate(_ctx.pages):
        try:
            title = p.title()
        except Exception:
            title = ""
        tabs.append({
            "index": i,
            "url": p.url,
            "title": title,
            "active": p == _page,
        })
    return tabs


def _snapshot(page) -> Dict[str, Any]:
    try:
        title = page.title()
    except Exception:
        title = ""
    try:
        text = page.inner_text("body")[:8000]
    except Exception:
        text = ""
    tab_count = len(_ctx.pages) if _ctx else 0
    try:
        tab_index = _ctx.pages.index(page) if (_ctx and page in _ctx.pages) else 0
    except ValueError:
        tab_index = 0
    return {"url": page.url, "title": title, "text": text, "tab_count": tab_count, "tab_index": tab_index}


class ActionItem(BaseModel):
    type: str
    url: Optional[str] = None
    frame: Optional[str] = None
    selector: Optional[str] = None
    index: Optional[int] = None
    text: Optional[str] = None
    value: Optional[str] = None
    key: Optional[str] = None
    ms: Optional[int] = 1000
    js: Optional[str] = None
    x: Optional[float] = None
    y: Optional[float] = None
    path: Optional[str] = None
    file_path: Optional[str] = None
    files: Optional[Union[str, List[str]]] = None
    cleanup: Optional[bool] = True
    full_page: Optional[bool] = False
    format: Optional[str] = None
    quality: Optional[Any] = None  # jpeg 1~100 (검증은 _shot_options에서 400으로)
    save_as: Optional[str] = None


class ActRequest(BaseModel):
    profile: str = "default"
    force: bool = False
    headless: Optional[bool] = None
    ua_mode: Optional[str] = "mobile"
    wait_sec: int = 20
    actions: List[ActionItem]


class UploadRequest(BaseModel):
    filename: str
    content_base64: str


class CleanupRequest(BaseModel):
    filename: Optional[str] = None


class TapoConfigRequest(BaseModel):
    host: str = "192.168.219.128"
    email: str
    password: str


class TapoCycleRequest(BaseModel):
    delay_s: int = 5


class LteRebootRequest(BaseModel):
    wait: bool = True
    timeout_sec: int = 90
    dry_run: bool = False


class ScreenshotRequest(BaseModel):
    selector: Optional[str] = None
    format: Optional[str] = None
    quality: Optional[int] = None
    save_as: Optional[str] = None
    profile: str = "default"
    full_page: bool = False
    url: Optional[str] = None
    wait_ms: int = 0
    force: bool = False
    wait_sec: int = 20
    headless: Optional[bool] = None
    ua_mode: Optional[str] = "mobile"


def _tapo_find_config() -> Optional[Path]:
    for cand in (TAPO_CONFIG_PATH, TAPO_FALLBACK_CONFIG_PATH):
        try:
            if cand.is_file():
                return cand
        except Exception:
            continue
    return None


def _tapo_load_config() -> Dict[str, Any]:
    p = _tapo_find_config()
    if p is None:
        raise HTTPException(status_code=400, detail="Tapo not configured. POST /tapo/config first.")
    try:
        data = json.loads(p.read_text())
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"tapo config unreadable: {type(e).__name__}: {e}")
    if not isinstance(data, dict) or not data.get("host") or not data.get("password"):
        raise HTTPException(status_code=400, detail={"error": "tapo config missing host/password", "path": str(p)})
    return data


def _ensure_kasa():
    """Import python-kasa, installing it into this interpreter once on first use."""
    global _kasa_module
    if _kasa_module is not None:
        return _kasa_module
    try:
        import kasa  # type: ignore
        _kasa_module = kasa
        return kasa
    except Exception:
        pass
    with _kasa_install_lock:
        if _kasa_module is not None:
            return _kasa_module
        try:
            import kasa  # type: ignore
            _kasa_module = kasa
            return kasa
        except Exception:
            pass
        cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--quiet", "python-kasa"]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        except Exception as e:
            raise HTTPException(
                status_code=503,
                detail={"error": f"python-kasa install failed: {type(e).__name__}: {e}", "cmd": " ".join(cmd)},
            )
        if proc.returncode != 0:
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "python-kasa install failed",
                    "cmd": " ".join(cmd),
                    "returncode": proc.returncode,
                    "stderr": ((proc.stderr or proc.stdout or "").strip())[-800:],
                },
            )
        importlib.invalidate_caches()
        try:
            import kasa  # type: ignore
        except Exception as e:
            raise HTTPException(
                status_code=503,
                detail={"error": f"python-kasa installed but import failed: {type(e).__name__}: {e}", "cmd": " ".join(cmd)},
            )
        _kasa_module = kasa
        return kasa


def _tapo_power_w(dev, kasa) -> Optional[float]:
    getters = []
    module_enum = getattr(kasa, "Module", None)
    if module_enum is not None and hasattr(module_enum, "Energy"):
        getters.append(lambda: dev.modules[module_enum.Energy].current_consumption)
    getters.append(lambda: dev.current_consumption)
    getters.append(lambda: getattr(dev, "current_power", None))
    for get in getters:
        try:
            v = get()
        except Exception:
            continue
        if v is None:
            continue
        try:
            return round(float(v), 2)
        except Exception:
            continue
    try:
        return round(float(dev.emeter_realtime.get("power", 0.0)), 2)
    except Exception:
        return None


async def _tapo_connect(kasa, cfg: Dict[str, Any]):
    host = str(cfg["host"]).strip()
    kwargs: Dict[str, Any] = {"username": cfg.get("email"), "password": cfg.get("password")}
    dev = None
    last_err: Optional[Exception] = None
    for extra in ({"timeout": 10, "discovery_timeout": 5}, {"timeout": 10}, {}):
        try:
            dev = await kasa.Discover.discover_single(host, **kwargs, **extra)
            break
        except TypeError as e:  # signature differs between python-kasa releases
            last_err = e
            continue
    if dev is None:
        detail = f" ({last_err})" if last_err else ""
        raise RuntimeError(f"Tapo device not found or not answering at {host}{detail}")
    await dev.update()
    return dev


async def _tapo_run(kasa, cfg: Dict[str, Any], action: str, delay_s: int) -> Dict[str, Any]:
    dev = await _tapo_connect(kasa, cfg)
    try:
        if action == "on":
            await dev.turn_on()
        elif action == "off":
            await dev.turn_off()
        elif action == "cycle":
            await dev.turn_off()
            await asyncio.sleep(delay_s)
            await dev.turn_on()
        if action in ("on", "off", "cycle"):
            await asyncio.sleep(0.5)
            await dev.update()
        payload: Dict[str, Any] = {
            "ok": True,
            "alias": getattr(dev, "alias", None),
            "model": getattr(dev, "model", None),
            "is_on": bool(getattr(dev, "is_on", False)),
            "current_power_w": _tapo_power_w(dev, kasa),
        }
        if action == "cycle":
            payload["delay_s"] = delay_s
        return payload
    finally:
        closer = getattr(dev, "disconnect", None)
        if callable(closer):
            try:
                res = closer()
                if asyncio.iscoroutine(res):
                    await res
            except Exception:
                pass


def _tapo_action(action: str, delay_s: int = 0) -> Dict[str, Any]:
    try:
        cfg = _tapo_load_config()
    except HTTPException:
        # Warm python-kasa in the background even before credentials land, so the
        # first real /tapo/* call after POST /tapo/config is not stuck in pip.
        if _kasa_install_state.get("state") == "unknown" and not _kasa_installed():
            threading.Thread(target=_background_ensure_kasa, daemon=True).start()
        raise
    kasa = _ensure_kasa()
    overall = 45 + (delay_s if action == "cycle" else 0)
    if not _tapo_lock.acquire(timeout=overall):
        raise HTTPException(status_code=503, detail="Another Tapo operation is still running")

    async def _runner():
        return await asyncio.wait_for(_tapo_run(kasa, cfg, action, delay_s), timeout=overall)

    try:
        return asyncio.run(_runner())
    except HTTPException:
        raise
    except asyncio.TimeoutError:
        raise HTTPException(
            status_code=504,
            detail={"error": f"Tapo {action} timed out after {overall}s", "host": cfg.get("host")},
        )
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail={
                "error": f"{type(e).__name__}: {e}",
                "action": action,
                "host": cfg.get("host"),
                "hint": "sinypi must reach the plug on the home LAN (192.168.219.x); credentials are the Tapo cloud account email/password (KLAP)",
            },
        )
    finally:
        _tapo_lock.release()


# --- LTE router (UFI-JZ_V3.0.0, http://192.168.42.129) ------------------------
# :81 (pi-browser-lte) reaches the USB-tethered LTE router; the cgroup mark sends
# this process's traffic out of the LTE dongle. The LTE IP is therefore always
# probed THROUGH the dongle interface, never through the default route: when the
# router is down the marked packets fall back to Wi-Fi (main table), and a
# default-route probe would report the Wi-Fi IP as if the LTE line had recovered.
# The router admin UI is backed by a plain form-encoded API:
#   login   POST /api/loginInfo/loginWithPwd2PC?locale=en   account=useradmin&pwd=***
#   reboot  POST /api/system/fun?locale=en                  type=0
LTE_ROUTER_URL = os.environ.get("LTE_ROUTER_URL", "http://192.168.42.129").rstrip("/")
LTE_ROUTER_USER = os.environ.get("LTE_ROUTER_USER", "useradmin")
LTE_ROUTER_PASSWORD = os.environ.get("LTE_ROUTER_PASSWORD", "admin")
LTE_LOGIN_PATH = "/api/loginInfo/loginWithPwd2PC?locale=en"
LTE_FUN_PATH = "/api/system/fun?locale=en"
LTE_REBOOT_TYPE = os.environ.get("LTE_REBOOT_TYPE", "0")
PI_LTE_IFACE = os.environ.get("PI_LTE_IFACE", "").strip()
LTE_IFACE = os.environ.get("LTE_IFACE", "").strip()
IP_PROBE_URL = os.environ.get("IP_PROBE_URL", "https://api.ipify.org")
LTE_REBOOT_TIMEOUT = int(os.environ.get("LTE_REBOOT_TIMEOUT", "240"))
_lte_lock = threading.Lock()


def _lte_post(opener, path: str, body: str, timeout: float = 10.0) -> str:
    req = urllib.request.Request(
        LTE_ROUTER_URL + path,
        data=body.encode(),
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
            "X-Requested-With": "XMLHttpRequest",
            "Origin": LTE_ROUTER_URL,
            "Referer": LTE_ROUTER_URL + "/",
            "User-Agent": "Mozilla/5.0 (sinypi-lte)",
        },
        method="POST",
    )
    with opener.open(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _lte_login():
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    body = urllib.parse.urlencode({"account": LTE_ROUTER_USER, "pwd": LTE_ROUTER_PASSWORD})
    try:
        raw = _lte_post(opener, LTE_LOGIN_PATH, body)
    except Exception as e:
        raise HTTPException(
            status_code=502,
            detail={"error": f"router login request failed: {type(e).__name__}: {e}", "router": LTE_ROUTER_URL},
        )
    try:
        payload = json.loads(raw)
    except Exception:
        raise HTTPException(
            status_code=502,
            detail={"error": "router login returned non-JSON", "raw": raw[:200], "router": LTE_ROUTER_URL},
        )
    if str(payload.get("code")) != "1":
        raise HTTPException(
            status_code=502,
            detail={"error": "router login rejected", "code": payload.get("code"), "msg": payload.get("msg"), "router": LTE_ROUTER_URL},
        )
    return opener, payload


def _lte_trigger_reboot() -> Dict[str, Any]:
    opener, login = _lte_login()
    out: Dict[str, Any] = {
        "login_code": login.get("code"),
        "action": f"POST {LTE_FUN_PATH} type={LTE_REBOOT_TYPE}",
        "sent": True,
        "response": None,
        "error": None,
    }
    try:
        out["response"] = _lte_post(opener, LTE_FUN_PATH, "type=" + str(LTE_REBOOT_TYPE), timeout=15.0)[:300]
    except Exception as e:
        # The router drops the connection as soon as it starts rebooting.
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def _probe_ip(iface: Optional[str] = None, timeout: float = 5.0):
    args = ["curl", "-s", "--max-time", str(timeout)]
    if iface:
        args += ["--interface", iface]
    args.append(IP_PROBE_URL)
    try:
        res = subprocess.run(args, capture_output=True, text=True, timeout=timeout + 3)
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"
    if res.returncode:
        return None, res.stderr.strip() or f"curl exited {res.returncode}"
    value = res.stdout.strip()
    try:
        return str(ipaddress.IPv4Address(value)), None
    except ValueError:
        return None, value[:120] or "empty response"


def _addr_snapshot() -> Dict[str, str]:
    """interface name -> IPv4 address, for interfaces that are not DOWN."""
    out: Dict[str, str] = {}
    try:
        res = subprocess.run(["ip", "-br", "-4", "addr", "show"], capture_output=True, text=True, timeout=5)
    except Exception:
        return out
    for line in res.stdout.splitlines():
        fields = line.split()
        if len(fields) < 3 or fields[1] == "DOWN":
            continue
        for cidr in fields[2:]:
            try:
                out[fields[0]] = str(ipaddress.IPv4Interface(cidr).ip)
            except ValueError:
                continue
    return out


def _lte_iface_name(addr: Optional[Dict[str, str]] = None) -> Optional[str]:
    if PI_LTE_IFACE:
        return PI_LTE_IFACE
    if LTE_IFACE:
        return LTE_IFACE
    addr = addr if addr is not None else _addr_snapshot()
    for name in addr:
        if name.startswith(("enx", "usb", "wwp", "wwan", "wws")):
            return name
    return None


def _lte_state() -> Dict[str, Any]:
    addr = _addr_snapshot()
    iface = _lte_iface_name(addr)
    if not iface:
        return {"iface": None, "lte_ipv4": None, "external_ip": None, "error": "LTE interface not present", "up": False}
    ip, err = _probe_ip(iface)
    ipv4 = addr.get(iface)
    return {
        "iface": iface,
        "lte_ipv4": ipv4,
        "external_ip": ip,
        "error": err,
        "up": bool(ipv4 and ip),
    }


def _lte_router_reachable(timeout: float = 3.0) -> bool:
    parts = urllib.parse.urlsplit(LTE_ROUTER_URL)
    host = parts.hostname or "192.168.42.129"
    prt = parts.port or 80
    try:
        with socket.create_connection((host, prt), timeout=timeout):
            return True
    except Exception:
        return False


# --- month-to-date LTE data usage --------------------------------------------
# The router's own counter (POST /api/system/getDataUsage) restarts from zero
# every time the router reboots and keeps no daily/monthly history, so the usage
# that matters for the monthly allowance is accumulated here from the kernel
# counters of the LTE interface. Those counters also start over when the dongle
# re-enumerates (USB replug, mini PC reboot), so every sample is a delta:
#   cur >= last -> cur - last   (normal growth)
#   cur <  last -> cur          (counter reset: dongle or PC restart)
# Keep the path stable even when a dongle is temporarily disconnected.
_usage_iface = PI_LTE_IFACE or LTE_IFACE
_usage_filename = f"lte_usage_{port}_{_usage_iface}.json" if _usage_iface else f"lte_usage_{port}.json"
LTE_USAGE_PATH = Path(os.environ.get("LTE_USAGE_PATH") or f"/opt/pi-browser/{_usage_filename}")
LTE_USAGE_FALLBACK_PATH = Path.home() / ".pi-browser" / _usage_filename
try:
    LTE_DAILY_LIMIT_MB = float(os.environ.get("PI_LTE_DAILY_LIMIT_MB") or 0)
    if not math.isfinite(LTE_DAILY_LIMIT_MB):
        LTE_DAILY_LIMIT_MB = 0.0
except ValueError:
    LTE_DAILY_LIMIT_MB = 0.0
LTE_USAGE_LIMIT_GB = float(os.environ.get("LTE_USAGE_LIMIT_GB", "8"))
LTE_USAGE_ALERT_GB = float(os.environ.get("LTE_USAGE_ALERT_GB", "7.5"))
# The monthly hard limit applies only to :81.
LTE_HARD_LIMIT_GB = float(os.environ.get("LTE_HARD_LIMIT_GB", "7.8"))
LTE_USAGE_INTERVAL = max(5, int(os.environ.get("LTE_USAGE_INTERVAL", "30")))
LTE_USAGE_WRITER_ENV = os.environ.get("LTE_USAGE_WRITER", "").strip().lower()
KST = timezone(timedelta(hours=9))  # Asia/Seoul has no daylight saving time
_usage_lock = threading.Lock()
_usage_thread = None


def _now_kst(epoch: Optional[float] = None) -> datetime:
    if epoch is not None:
        return datetime.fromtimestamp(epoch, KST)
    return datetime.now(KST)


def _usage_is_writer() -> bool:
    if LTE_USAGE_WRITER_ENV in ("1", "true", "yes", "on"):
        return True
    if LTE_USAGE_WRITER_ENV in ("0", "false", "no", "off"):
        return False
    return port == 81 or bool(PI_LTE_IFACE) or LTE_DAILY_LIMIT_MB > 0


def _iface_counters(iface: Optional[str]):
    """(rx_bytes, tx_bytes, error) straight from the kernel counters."""
    if not iface:
        return None, None, "LTE interface not present"
    stats = Path("/sys/class/net") / iface / "statistics"
    try:
        rx = int((stats / "rx_bytes").read_text().strip())
        tx = int((stats / "tx_bytes").read_text().strip())
        return rx, tx, None
    except Exception as exc:
        return None, None, f"{type(exc).__name__}: {exc}"


def _usage_candidates() -> List[Path]:
    return [LTE_USAGE_PATH, LTE_USAGE_FALLBACK_PATH]


def _usage_load():
    """(state, path) from the first readable file; ({}, None) when there is none."""
    for path in _usage_candidates():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict):
            return data, path
    return {}, None


def _usage_save(state: Dict[str, Any]) -> Optional[str]:
    """Write the totals atomically; returns the error text or None."""
    error = None
    for path in _usage_candidates():
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, path)
            return None
        except Exception as exc:
            error = f"{path}: {type(exc).__name__}: {exc}"
    return error or "no writable path"


def _usage_lock_acquire():
    """(handle, contend): contend means another process is writing right now."""
    lock_path = LTE_USAGE_PATH.with_name(LTE_USAGE_PATH.name + ".lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+")
    except Exception:
        return None, False
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except Exception:
        try:
            handle.close()
        except Exception:
            pass
        return None, True
    return handle, False


def _usage_lock_release(handle) -> None:
    if handle is None:
        return
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except Exception:
        pass
    try:
        handle.close()
    except Exception:
        pass


def _usage_sample(write: Optional[bool] = None) -> Dict[str, Any]:
    """Add the traffic seen since the previous sample to the current day and month."""
    if write is None:
        write = _usage_is_writer()
    with _usage_lock:
        state, _path = _usage_load()
        if not write:
            return state
        handle, contend = _usage_lock_acquire()
        if contend:
            return state
        try:
            now = _now_kst()
            month = now.strftime("%Y-%m")
            stamp = now.isoformat(timespec="seconds")
            iface = _lte_iface_name()
            rx, tx, counter_error = _iface_counters(iface)
            months = state.get("months") if isinstance(state.get("months"), dict) else {}
            day = now.date().isoformat()
            same_day = state.get("day") == day
            day_rx = int(state.get("day_rx_bytes") or 0)
            day_tx = int(state.get("day_tx_bytes") or 0)
            days = dict(state["days"]) if isinstance(state.get("days"), dict) else {}
            if not same_day:
                if state.get("day"):
                    days[str(state["day"])] = {
                        "rx_bytes": day_rx,
                        "tx_bytes": day_tx,
                        "updated_at": state.get("updated_at"),
                    }
                day_rx = day_tx = 0
            same_month = state.get("month") == month
            acc_rx = int(state.get("rx_bytes") or 0) if same_month else 0
            acc_tx = int(state.get("tx_bytes") or 0) if same_month else 0
            last_rx = state.get("last_rx")
            last_tx = state.get("last_tx")
            delta_rx = delta_tx = 0
            counter_reset = False
            baseline = state.get("baseline")
            if rx is not None and tx is not None:
                if isinstance(last_rx, int) and isinstance(last_tx, int):
                    if rx >= last_rx:
                        delta_rx = rx - last_rx
                    else:
                        delta_rx = rx
                        counter_reset = True
                    if tx >= last_tx:
                        delta_tx = tx - last_tx
                    else:
                        delta_tx = tx
                        counter_reset = True
                else:
                    # No baseline yet: the counter is assumed to have started this
                    # month (boot / first install), so it is counted as it is.
                    delta_rx, delta_tx = rx, tx
                    baseline = "counter-start"
                acc_rx += delta_rx
                acc_tx += delta_tx
            new_state: Dict[str, Any] = {
                "day": day,
                "day_rx_bytes": day_rx + delta_rx,
                "day_tx_bytes": day_tx + delta_tx,
                "day_started_at": state.get("day_started_at") if same_day else stamp,
                "days": dict(list(days.items())[-31:]),
                "month": month,
                "iface": iface or state.get("iface"),
                "rx_bytes": acc_rx,
                "tx_bytes": acc_tx,
                "last_rx": rx if rx is not None else last_rx,
                "last_tx": tx if tx is not None else last_tx,
                "updated_at": stamp,
                "month_started_at": state.get("month_started_at") if same_month else stamp,
                "counter_reset_seen": bool(counter_reset or state.get("counter_reset_seen")),
                "counter_error": counter_error,
                "baseline": baseline,
                "port": port,
                "months": dict(months),
            }
            if not same_month and state.get("month"):
                months[str(state["month"])] = {
                    "rx_bytes": int(state.get("rx_bytes") or 0),
                    "tx_bytes": int(state.get("tx_bytes") or 0),
                    "updated_at": state.get("updated_at"),
                }
                new_state["months"] = dict(list(months.items())[-24:])
            error = _usage_save(new_state)
            if error:
                new_state["save_error"] = error
            return new_state
        finally:
            _usage_lock_release(handle)


def _next_day_start_kst(now: datetime) -> datetime:
    return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def _daily_limit_status(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    state = state if state is not None else _usage_load()[0]
    now = _now_kst()
    day = now.date().isoformat()
    total = 0
    if state.get("day") == day:
        total = int(state.get("day_rx_bytes") or 0) + int(state.get("day_tx_bytes") or 0)
    applies = LTE_DAILY_LIMIT_MB > 0
    return {
        "daily_limit_mb": LTE_DAILY_LIMIT_MB,
        "daily_limit_applies": applies,
        "daily_limit_blocked": applies and total >= LTE_DAILY_LIMIT_MB * 1024 ** 2,
        "daily_total_mb": round(total / 1024 ** 2, 1),
        "daily_date": day,
        "daily_resets_at": _next_day_start_kst(now).isoformat(),
    }


def _next_month_start_kst(now: datetime) -> datetime:
    return now.replace(
        year=now.year + (now.month == 12), month=now.month % 12 + 1,
        day=1, hour=0, minute=0, second=0, microsecond=0,
    )


def _hard_limit_status(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    state = state if state is not None else _usage_load()[0]
    now = _now_kst()
    month = now.strftime("%Y-%m")
    current = state.get("month") == month
    total_gb = 0.0
    if current:
        total_gb = (int(state.get("rx_bytes") or 0) + int(state.get("tx_bytes") or 0)) / (1024 ** 3)
    applies = port == 81
    return {
        "hard_limit_gb": LTE_HARD_LIMIT_GB,
        "hard_limit_applies": applies,
        "hard_limit_blocked": applies and current and total_gb + 1e-6 >= LTE_HARD_LIMIT_GB,
        "hard_limit_total_gb": round(total_gb, 3),
        "hard_limit_month": month,
        "hard_limit_resets_at": _next_month_start_kst(now).isoformat(),
    }


def _usage_payload(state: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    state = state if state is not None else _usage_load()[0]
    month = state.get("month") or _now_kst().strftime("%Y-%m")
    rx = int(state.get("rx_bytes") or 0)
    tx = int(state.get("tx_bytes") or 0)
    total = rx + tx
    alert_bytes = int(round(LTE_USAGE_ALERT_GB * (1024 ** 3)))
    iface = state.get("iface")
    live_rx, live_tx, live_error = _iface_counters(_lte_iface_name() or iface)
    return {
        "ok": True,
        "month": month,
        "iface": iface,
        "rx_bytes": rx,
        "tx_bytes": tx,
        "total_bytes": total,
        "total_mb": round(total / (1024 * 1024), 1),
        "total_gb": round(total / (1024 ** 3), 3),
        "limit_gb": LTE_USAGE_LIMIT_GB,
        "alert_gb": LTE_USAGE_ALERT_GB,
        "alert_reached": total >= alert_bytes,
        "updated_at": state.get("updated_at"),
        "port": port,
        "writer": _usage_is_writer(),
        "sample_interval_sec": LTE_USAGE_INTERVAL,
        "month_started_at": state.get("month_started_at"),
        "counter_rx_bytes": live_rx,
        "counter_tx_bytes": live_tx,
        "counter_error": live_error,
        "counter_reset_seen": bool(state.get("counter_reset_seen")),
        **_hard_limit_status(state),
        **_daily_limit_status(state),
        "previous_months": state.get("months") or {},
    }


def _usage_loop() -> None:
    while True:
        try:
            _usage_sample()
        except Exception:
            pass
        time.sleep(LTE_USAGE_INTERVAL)


def _start_usage_thread() -> None:
    global _usage_thread
    if not _usage_is_writer():
        return
    if _usage_thread is not None and _usage_thread.is_alive():
        return
    _usage_thread = threading.Thread(target=_usage_loop, name="lte-usage", daemon=True)
    _usage_thread.start()


@app.get("/lte/ip")
def lte_ip():
    state = _lte_state()
    default_ip, default_err = _probe_ip()
    return {
        "ok": state["up"],
        "port": port,
        "router_url": LTE_ROUTER_URL,
        "lte_iface": state["iface"],
        "external_ip": state["external_ip"],
        "lte_ipv4": state["lte_ipv4"],
        "error": state["error"],
        "default_route_ip": default_ip,
        "default_route_ip_error": default_err,
    }


@app.post("/lte/reboot")
def lte_reboot(req: Optional[LteRebootRequest] = None):
    wait = bool(req.wait) if req is not None else True
    timeout_sec = int(req.timeout_sec) if req is not None and req.timeout_sec is not None else LTE_REBOOT_TIMEOUT
    timeout_sec = max(10, min(timeout_sec, 900))
    dry_run = bool(req.dry_run) if req is not None else False
    if not _lte_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="Another LTE reboot is already running")
    try:
        started = time.time()
        before = _lte_state()
        default_before, default_before_err = _probe_ip()
        result: Dict[str, Any] = {
            "ok": True,
            "port": port,
            "router_url": LTE_ROUTER_URL,
            "lte_iface": before["iface"],
            "before_ip": before["external_ip"],
            "before": before,
            "before_default_route_ip": default_before,
            "before_default_route_ip_error": default_before_err,
            "router_reachable_before": _lte_router_reachable(),
            "wait": wait,
            "timeout_sec": timeout_sec,
            "dry_run": dry_run,
        }
        if dry_run:
            opener, login = _lte_login()
            result["trigger"] = {"login_code": login.get("code"), "sent": False}
            result["note"] = "dry_run: logged in only, no reboot request sent"
            return result

        # Sample before the line drops so the traffic of the last interval is not lost.
        try:
            _usage_sample()
        except Exception:
            pass
        trigger_started = time.time()
        result["trigger"] = _lte_trigger_reboot()
        result["trigger_elapsed_sec"] = round(time.time() - trigger_started, 1)
        if not wait:
            return result

        down_sec = None
        restored_sec = None
        after: Optional[Dict[str, Any]] = None
        fallback_ip = None
        fallback_ip_error = None
        samples: List[Dict[str, Any]] = []
        while time.time() - started < timeout_sec:
            time.sleep(5)
            state = _lte_state()
            elapsed = round(time.time() - started, 1)
            if len(samples) < 80:
                samples.append({"t": elapsed, "iface": state["iface"], "lte_ip": state["external_ip"]})
            if down_sec is None:
                if not state["up"]:
                    down_sec = elapsed
                    fallback_ip, fallback_ip_error = _probe_ip()
                    samples[-1]["default_ip"] = fallback_ip
                continue
            if state["up"]:
                after = state
                restored_sec = elapsed
                break

        result.update({
            "after_ip": after["external_ip"] if after else None,
            "after": after,
            "changed": bool(before["external_ip"] and after and before["external_ip"] != after["external_ip"]),
            "elapsed_sec": round(time.time() - started, 1),
            "down_sec": down_sec,
            "restored_sec": restored_sec,
            "recovery_sec": round(restored_sec - down_sec, 1) if (down_sec is not None and restored_sec is not None) else None,
            "fallback_ip_while_down": fallback_ip,
            "fallback_ip_while_down_error": fallback_ip_error,
            "router_reachable_after": _lte_router_reachable(),
            "samples": samples,
        })
        if before["external_ip"] is None:
            result["ok"] = False
            result["note"] = "could not read the LTE external IP before rebooting"
            return result
        if down_sec is None:
            result["ok"] = False
            result["note"] = f"no router drop seen within {timeout_sec}s — the reboot may not have started"
        elif after is None:
            result["ok"] = False
            result["note"] = f"the LTE line dropped at {down_sec}s but did not answer within {timeout_sec}s"
        return result
    finally:
        _lte_lock.release()


@app.get("/lte/usage")
def lte_usage():
    return _usage_payload(_usage_sample())


@app.get("/net")
def net():
    def run_command(args):
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=8)
            if result.returncode:
                return result.stdout, result.stderr.strip() or f"{args[0]} exited {result.returncode}"
            return result.stdout, None
        except Exception as exc:
            return "", str(exc)

    addr, addr_error = run_command(["ip", "-br", "addr"])
    route, route_error = run_command(["ip", "route"])
    lte_table = os.environ.get("LTE_TABLE", "102")
    table_out, table_error = run_command(["ip", "route", "show", "table", lte_table])
    nmcli = {"available": False, "output": "", "error": None}
    try:
        nmcli["available"] = bool(shutil.which("nmcli"))
        if nmcli["available"]:
            nmcli["output"], nmcli["error"] = run_command(
                ["nmcli", "-t", "-f", "DEVICE,TYPE,STATE,CONNECTION", "dev"]
            )
        else:
            nmcli["error"] = "nmcli not found"
    except Exception as exc:
        nmcli["error"] = str(exc)

    interfaces = []
    checked = []
    for line in addr.splitlines():
        fields = line.split()
        if len(fields) < 3:
            continue
        iface, state = fields[:2]
        if iface in ("lo", "tailscale0") or state not in ("UP", "UNKNOWN"):
            continue
        ipv4 = []
        for cidr in fields[2:]:
            try:
                ipaddress.IPv4Interface(cidr)
            except ValueError:
                continue
            ipv4.append(cidr)

        if not ipv4:
            interfaces.append({"iface": iface, "state": state, "ipv4": [], "external_ip": None, "error": "no IPv4 address"})
            continue

        checked.append(iface)
        external_ip = error = None
        try:
            result = subprocess.run(
                ["curl", "-s", "--max-time", "4", "--interface", iface, "https://api.ipify.org"],
                capture_output=True, text=True, timeout=8,
            )
            try:
                external_ip = str(ipaddress.IPv4Address(result.stdout.strip()))
            except ValueError:
                error = result.stdout
            if result.returncode:
                external_ip = None
                error = error or result.stderr.strip() or f"curl exited {result.returncode}"
        except Exception as exc:
            error = str(exc)
        interfaces.append({
            "iface": iface, "state": state, "ipv4": ipv4,
            "external_ip": external_ip, "error": error,
        })
    output, default_error = run_command(["curl", "-s", "--max-time", "4", "https://api.ipify.org"])
    default_ip = None
    if not default_error:
        try:
            default_ip = str(ipaddress.IPv4Address(output.strip()))
        except ValueError as exc:
            default_error = str(exc)

    return {
        "ok": True,
        "ip_addr": addr or addr_error or "",
        "ip_route": route or route_error or "",
        "default_routes": [line for line in route.splitlines() if line.startswith("default ")],
        "lte_table": lte_table,
        "lte_table_routes": table_out.splitlines() if table_out else [],
        "lte_table_error": table_error,
        "nmcli": nmcli,
        "interfaces": interfaces,
        "external_ip_checked": checked,
        "port": port,
        "default_external_ip": default_ip,
        "default_external_ip_error": default_error,
    }


def _request_begin():
    global _inflight
    with _idle_lock:
        _inflight += 1


def _request_end(act=False):
    global _inflight, _last_activity, _last_act_at
    with _idle_lock:
        _inflight -= 1
        _last_activity = time.time()
        if act:
            _last_act_at = _last_activity


@contextmanager
def _browser_request(act=False):
    _request_begin()
    try:
        yield
    finally:
        _request_end(act)


def _idle_due():
    return (_inflight == 0 and _ctx is not None and _last_activity > 0
            and time.time() - _last_activity >= IDLE_TIMEOUT_SEC)


def _idle_tick() -> bool:
    global _idle_closing
    with _idle_lock:
        if IDLE_TIMEOUT_SEC <= 0 or _idle_closing or not _idle_due():
            return False
        _idle_closing = True
    try:
        # A request queued ahead of us may refresh the timer on the worker.
        return _executor.submit(_run_close, idle=True).result(timeout=30)["ok"]
    finally:
        with _idle_lock:
            _idle_closing = False


def _idle_loop():
    while not _idle_stop.wait(IDLE_CHECK_SEC):
        try:
            _idle_tick()
        except Exception:
            traceback.print_exc()


def _start_idle_thread():
    global _idle_thread
    if IDLE_TIMEOUT_SEC <= 0 or (_idle_thread and _idle_thread.is_alive()):
        return
    _idle_stop.clear()
    _idle_thread = threading.Thread(target=_idle_loop, name="browser-idle", daemon=True)
    _idle_thread.start()


def _stop_idle_thread():
    _idle_stop.set()
    if _idle_thread:
        _idle_thread.join()


@app.get("/health")
def health():
    with _idle_lock:
        ctx = _ctx
        activity = _last_activity if ctx is not None else None
        inflight = _inflight
        profile = _profile if ctx is not None else None
        now = time.time()
        busy = ctx is not None and (now - _last_used) < BUSY_TTL_SEC
    return {
        "ok": True,
        "version": VERSION,
        "schedule": _schedule_state(),
        **_hard_limit_status(),
        **_daily_limit_status(),
        "port": port,
        "chromium": _find_chromium(),
        "profile": profile,
        "busy": busy,
        "tab_count": len(ctx.pages) if ctx is not None else 0,
        "last_act_at": _now_kst(activity).isoformat(timespec="seconds") if activity else None,
        "idle_sec": round(now - activity, 1) if activity else None,
        "idle_timeout_sec": IDLE_TIMEOUT_SEC,
        "inflight": inflight,
        "tapo_configured": _tapo_find_config() is not None,
    }


@_browser_request()
def _run_tabs():
    return {"ok": True, "tabs": _list_tabs()}


@app.get("/tabs")
def tabs():
    return _executor.submit(_run_tabs).result(timeout=15)


@app.post("/upload")
def upload_file(req: UploadRequest):
    safe_name = Path(req.filename).name
    if not safe_name:
        raise HTTPException(status_code=400, detail="Invalid filename")
    target = UPLOAD_ROOT / safe_name
    target.write_bytes(base64.b64decode(req.content_base64))
    return {"ok": True, "filename": safe_name, "path": str(target), "size": target.stat().st_size}


@app.post("/cleanup")
def cleanup_files(req: Optional[CleanupRequest] = None):
    removed = []
    if req and req.filename:
        target = UPLOAD_ROOT / Path(req.filename).name
        if target.exists() and target.is_file():
            target.unlink()
            removed.append(target.name)
    else:
        for p in UPLOAD_ROOT.iterdir():
            if p.is_file():
                p.unlink()
                removed.append(p.name)
    return {"ok": True, "removed": removed}


@app.post("/tapo/config")
def tapo_config_set(req: TapoConfigRequest):
    host = (req.host or "").strip() or "192.168.219.128"
    email = (req.email or "").strip()
    password = req.password or ""
    if not email or not password:
        raise HTTPException(status_code=400, detail="email and password are required")
    target = TAPO_CONFIG_PATH
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        target = TAPO_FALLBACK_CONFIG_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "host": host,
        "email": email,
        "password": password,
        "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    tmp = target.with_name(target.name + ".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f)
    os.chmod(str(tmp), 0o600)
    os.replace(str(tmp), str(target))
    os.chmod(str(target), 0o600)
    threading.Thread(target=_background_ensure_kasa, daemon=True).start()
    return {
        "ok": True,
        "host": host,
        "email": email,
        "path": str(target),
        "kasa_installed": _kasa_installed(),
    }


@app.get("/tapo/config")
def tapo_config_get():
    p = _tapo_find_config()
    status = {
        "kasa_installed": _kasa_installed(),
        "kasa_version": _kasa_version(),
        "kasa_install_state": dict(_kasa_install_state),
    }
    if p is None:
        return {"ok": True, "configured": False, **status}
    try:
        data = json.loads(p.read_text())
    except Exception as e:
        return {"ok": False, "configured": True, "path": str(p), "error": f"{type(e).__name__}: {e}", **status}
    return {
        "ok": True,
        "configured": True,
        "host": data.get("host"),
        "email": data.get("email"),
        "has_password": bool(data.get("password")),
        "updated_at": data.get("updated_at"),
        "path": str(p),
        **status,
    }


@app.get("/tapo/status")
def tapo_status():
    return _tapo_action("status")


@app.post("/tapo/on")
def tapo_on():
    return _tapo_action("on")


@app.post("/tapo/off")
def tapo_off():
    return _tapo_action("off")


@app.post("/tapo/cycle")
def tapo_cycle(req: Optional[TapoCycleRequest] = None):
    delay = 5 if req is None or req.delay_s is None else int(req.delay_s)
    delay = max(1, min(delay, 120))
    return _tapo_action("cycle", delay_s=delay)


def _update_url() -> str:
    """RAW_URL with a cache-busting query, so the GitHub CDN cannot serve a stale build."""
    return "{}?t={}".format(RAW_URL, int(time.time() * 1000))


@app.post("/update")
def update():
    with urllib.request.urlopen(_update_url(), timeout=15) as r:
        code = r.read()
    Path("/opt/pi-browser/server.py").write_bytes(code)
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return {"ok": True, "restarting": True, "port": port}


def _resolve_upload_paths(values: Any) -> List[Path]:
    """Resolve one or many file references to real files inside UPLOAD_ROOT."""
    if values is None:
        raise HTTPException(status_code=400, detail="set_input_files needs path, file_path or files")
    if isinstance(values, (str, os.PathLike)):
        raw_list = [str(values)]
    elif isinstance(values, (list, tuple)):
        raw_list = [str(v) for v in values]
    else:
        raise HTTPException(status_code=400, detail="set_input_files accepts a string or a list of strings")
    raw_list = [r.strip() for r in raw_list if str(r).strip()]
    if not raw_list:
        raise HTTPException(status_code=400, detail="set_input_files needs at least one file")
    root = UPLOAD_ROOT.resolve()
    resolved: List[Path] = []
    missing: List[str] = []
    for raw in raw_list:
        p = Path(raw)
        cand = p if p.is_absolute() else (root / raw)
        try:
            rp = cand.resolve()
        except Exception:
            missing.append(raw)
            continue
        if rp != root and root not in rp.parents:
            raise HTTPException(
                status_code=400,
                detail=f"Refusing path outside upload dir: {raw} (only files under {root} are allowed)",
            )
        if not rp.is_file():
            missing.append(raw)
            continue
        resolved.append(rp)
    if missing:
        raise HTTPException(status_code=400, detail=f"File not found in upload dir {root}: {missing}")
    return resolved


SHOT_FORMATS = ("png", "jpeg")


def _shot_options(fmt: Any, quality: Any):
    normalized = "png" if fmt is None else str(fmt).strip().lower()
    if normalized == "jpg":
        normalized = "jpeg"
    if normalized not in SHOT_FORMATS:
        raise HTTPException(400, detail=f"screenshot format must be png or jpeg (got: {fmt})")
    if normalized == "png":
        return normalized, None
    if quality is None:
        return normalized, 80
    if isinstance(quality, bool):
        raise HTTPException(400, detail=f"screenshot quality must be 1..100 (got: {quality})")
    try:
        num = float(str(quality).strip())
    except (TypeError, ValueError):
        num = None
    if num is None or num != int(num) or not 1 <= int(num) <= 100:
        raise HTTPException(400, detail=f"screenshot quality must be 1..100 (got: {quality})")
    return normalized, int(num)


def _shot_save_target(save_as: Optional[str]) -> Optional[Path]:
    if save_as is None:
        return None
    raw = str(save_as).strip()
    detail = f"save_as must be a plain filename inside {UPLOAD_ROOT}: {raw}"
    if raw in ("", ".", "..") or any(sep in raw for sep in ("/", "\\", os.sep, "\x00")):
        raise HTTPException(400, detail=detail)
    target = (UPLOAD_ROOT / raw).resolve()
    if target.parent != UPLOAD_ROOT.resolve():
        raise HTTPException(400, detail=detail)
    return target


def _shot_capture(page, selector: Optional[str], full_page: Optional[bool],
                  fmt: str, quality: Optional[int]) -> bytes:
    options = {"type": fmt, "timeout": 30000}
    if fmt == "jpeg":
        options["quality"] = quality
    if selector:
        return page.locator(selector).first.screenshot(**options)
    return page.screenshot(full_page=bool(full_page), **options)


def _shot_result(page, req: Union[ActionItem, ScreenshotRequest]) -> Dict[str, Any]:
    fmt, quality = _shot_options(req.format, req.quality)
    shot = _shot_capture(page, req.selector, req.full_page, fmt, quality)
    encoded = base64.b64encode(shot).decode("ascii")
    result = {
        "url": page.url,
        "full_page": bool(req.full_page),
        "selector": req.selector,
        "format": fmt,
        "bytes": len(shot),
        "screenshot_b64": encoded,
        "image_base64": encoded,
    }
    if fmt == "jpeg":
        result["quality"] = quality
    if req.save_as is not None:
        target = _shot_save_target(req.save_as)
        if target is not None:
            target.write_bytes(shot)
            result["saved_path"] = str(target)
    return result


@_browser_request(act=True)
def _run_act(req: ActRequest) -> Dict[str, Any]:
    global _last_used, _page
    page = _ensure_page(req.profile, force=req.force, headless=req.headless, ua_mode=req.ua_mode)
    results = []
    for idx, a in enumerate(req.actions):
        t = a.type
        try:
            if t == "tabs":
                results.append({"type": t, "tabs": _list_tabs()})
                continue
            elif t == "switch_tab":
                if not _ctx or not _ctx.pages:
                    raise HTTPException(status_code=400, detail="No open tabs")
                tab_idx = (len(_ctx.pages) - 1) if a.index is None else a.index
                if tab_idx < 0 or tab_idx >= len(_ctx.pages):
                    raise HTTPException(status_code=400, detail=f"Tab index {tab_idx} out of range (0..{len(_ctx.pages)-1})")
                _page = _ctx.pages[tab_idx]
                page = _page
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                results.append({"type": t, "index": tab_idx, "url": page.url})
                continue
            elif t == "close_tab":
                if not _ctx or not _ctx.pages:
                    results.append({"type": t, "closed": False})
                    continue
                target_page = page if a.index is None else (_ctx.pages[a.index] if 0 <= a.index < len(_ctx.pages) else None)
                if target_page is None:
                    raise HTTPException(status_code=400, detail=f"Tab index {a.index} out of range")
                closed_url = target_page.url
                target_page.close()
                _page = _ctx.pages[-1] if _ctx.pages else _ctx.new_page()
                page = _page
                results.append({"type": t, "closed_url": closed_url, "active_url": page.url})
                continue
            root = page.frame_locator(a.frame) if a.frame else page
            if t == "screenshot":
                results.append({"type": t, **_shot_result(page, a)})
            elif t == "goto" and a.url:
                page.goto(a.url, wait_until="domcontentloaded", timeout=45000)
                results.append({"type": t, "url": page.url})
            elif t == "wait":
                page.wait_for_timeout(a.ms or 1000)
                results.append({"type": t, "ms": a.ms or 1000})
            elif t == "click":
                if a.selector:
                    root.locator(a.selector).first.click(timeout=15000)
                elif a.text:
                    root.get_by_text(a.text).first.click(timeout=15000)
                results.append({"type": t})
            elif t == "check" and a.selector is not None:
                root.locator(a.selector).first.check(force=True, timeout=15000)
                results.append({"type": t})
            elif t == "select" and a.selector is not None:
                root.locator(a.selector).first.select_option(a.value or "", timeout=15000)
                results.append({"type": t})
            elif t == "mouse_click" and a.x is not None and a.y is not None:
                page.mouse.click(a.x, a.y)
                results.append({"type": t})
            elif t == "fill" and a.selector is not None:
                root.locator(a.selector).first.fill(a.value or "", timeout=15000)
                results.append({"type": t})
            elif t == "type" and a.selector is not None:
                root.locator(a.selector).first.click(timeout=15000)
                page.keyboard.type(a.value or "", delay=20)
                results.append({"type": t})
            elif t == "insert_text":
                page.keyboard.insert_text(a.text or "")
                results.append({"type": t})
            elif t == "press" and a.key:
                page.keyboard.press(a.key)
                results.append({"type": t, "key": a.key})
            elif t == "eval" and a.js:
                val = page.evaluate(a.js)
                results.append({"type": t, "result": val})
            elif t == "upload_file" and a.selector is not None and a.value:
                target = (UPLOAD_ROOT / Path(a.value).name).resolve()
                if not target.exists() or target.parent != UPLOAD_ROOT.resolve():
                    raise HTTPException(status_code=400, detail=f"Upload file not found: {a.value}")
                root.locator(a.selector).first.set_input_files(str(target), timeout=15000)
                if a.cleanup is not False:
                    try:
                        target.unlink()
                    except Exception:
                        pass
                results.append({"type": t, "filename": target.name, "cleaned": a.cleanup is not False})
            elif t == "set_input_files":
                if a.selector is None:
                    raise HTTPException(status_code=400, detail="set_input_files needs selector")
                raw = a.files if a.files is not None else (a.path if a.path is not None else (a.file_path if a.file_path is not None else a.value))
                paths = _resolve_upload_paths(raw)
                file_list = [str(p) for p in paths]
                root.locator(a.selector).first.set_input_files(file_list, timeout=15000)
                results.append({
                    "type": t,
                    "selector": a.selector,
                    "files": file_list,
                    "names": [p.name for p in paths],
                    "count": len(file_list),
                })
            else:
                raise HTTPException(status_code=400, detail=f"Unsupported action: {t}")
        except HTTPException:
            raise
        except Exception as e:
            cur_url = ""
            try:
                cur_url = page.url
            except Exception:
                pass
            raise HTTPException(
                status_code=500,
                detail={
                    "ok": False,
                    "error": f"{type(e).__name__}: {e}",
                    "action_index": idx,
                    "action_type": t,
                    "selector": a.selector,
                    "text": a.text,
                    "url": cur_url,
                    "traceback": traceback.format_exc(limit=3),
                },
            )
    _last_used = time.time()
    return {"ok": True, "results": results, "snapshot": _snapshot(page)}


@app.post("/act")
def act(req: ActRequest):
    state = _usage_sample()
    status = _hard_limit_status(state)
    daily = _daily_limit_status(state)
    if status["hard_limit_blocked"]:
        return JSONResponse(status_code=429, content={
            "ok": False,
            "error": "lte_monthly_limit_reached",
            "total_gb": status["hard_limit_total_gb"],
            "limit_gb": LTE_HARD_LIMIT_GB,
            "month": status["hard_limit_month"],
            "resets_at": status["hard_limit_resets_at"],
            "detail": (
                f"월 LTE 데이터 {LTE_HARD_LIMIT_GB:g}GB 한도에 도달해 2서버(:81)가 자동 차단되었습니다. "
                "다음 달 1일 00:00(KST)에 자동 해제됩니다."
            ),
        })

    if daily["daily_limit_blocked"]:
        server_label = {80: "1서버", 81: "2서버"}.get(port, f"{port}서버")
        return JSONResponse(status_code=429, content={
            "ok": False,
            "error": "lte_daily_limit_reached",
            "total_mb": daily["daily_total_mb"],
            "limit_mb": daily["daily_limit_mb"],
            "date": daily["daily_date"],
            "resets_at": daily["daily_resets_at"],
            "detail": (
                f"일 LTE 데이터 {LTE_DAILY_LIMIT_MB:g}MB 한도에 도달해 {server_label}(:{port})가 자동 차단되었습니다. "
                "다음 날 00:00(KST)에 자동 해제됩니다."
            ),
        })

    wait_limit = max(0, min(req.wait_sec, 60))
    if not req.force and wait_limit > 0:
        deadline = time.time() + wait_limit
        with _state_cond:
            while (
                _ctx is not None
                and _profile != req.profile
                and (time.time() - _last_used) < BUSY_TTL_SEC
            ):
                rem = deadline - time.time()
                if rem <= 0:
                    break
                _state_cond.wait(timeout=min(rem, 1.0))
    try:
        return _executor.submit(_run_act, req).result(timeout=120)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")


@_browser_request()
def _run_screenshot(req: ScreenshotRequest) -> Dict[str, Any]:
    global _last_used
    page = _ensure_page(req.profile, force=req.force, headless=req.headless, ua_mode=req.ua_mode)
    if req.url:
        page.goto(req.url, wait_until="domcontentloaded", timeout=45000)
    if req.wait_ms:
        page.wait_for_timeout(max(0, min(int(req.wait_ms), 60000)))
    result = _shot_result(page, req)
    _last_used = time.time()
    try:
        title = page.title()
    except Exception:
        title = None
    return {
        "ok": True,
        "port": port,
        "profile": req.profile,
        **result,
        "title": title,
        "captured_at": _now_kst().isoformat(timespec="seconds"),
    }


@app.get("/screenshot")
def screenshot(
    full_page: bool = False,
    profile: str = "default",
    url: Optional[str] = None,
    wait_ms: int = 0,
    force: bool = False,
    wait_sec: int = 20,
    selector: Optional[str] = None,
    format: Optional[str] = None,
    quality: Optional[str] = None,
    save_as: Optional[str] = None,
):
    """현재 브라우저 화면을 base64로 돌려준다(화면 확인용)."""
    wait_limit = max(0, min(wait_sec, 60))
    if not force and wait_limit > 0:
        deadline = time.time() + wait_limit
        with _state_cond:
            while (
                _ctx is not None
                and _profile != profile
                and (time.time() - _last_used) < BUSY_TTL_SEC
            ):
                rem = deadline - time.time()
                if rem <= 0:
                    break
                _state_cond.wait(timeout=min(rem, 1.0))
    fmt, quality_value = _shot_options(format, quality)
    req = ScreenshotRequest(
        selector=selector, format=fmt, quality=quality_value, save_as=save_as,
        profile=profile, full_page=full_page, url=url, wait_ms=wait_ms, force=force, wait_sec=wait_sec
    )
    try:
        return _executor.submit(_run_screenshot, req).result(timeout=120)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"{type(e).__name__}: {e}\n{traceback.format_exc(limit=3)}")


def _run_close(*, idle=False) -> Dict[str, Any]:
    global _ctx, _page, _last_used, _last_activity
    if idle:
        with _idle_lock:
            if not _idle_due():
                return {"ok": False}
        print(f"idle_timeout close profile={_profile}", file=sys.stderr, flush=True)
    if _ctx is not None:
        try:
            _schedule_event("close", profile=_profile)
            _ctx.close()
        finally:
            with _idle_lock:
                _ctx = None
                _page = None
                _last_used = 0.0
                _last_activity = 0.0
            with _state_cond:
                _state_cond.notify_all()
    return {"ok": True}


@app.post("/close")
def close():
    try:
        return _executor.submit(_run_close).result(timeout=25)
    except Exception:
        threading.Timer(0.2, lambda: os._exit(0)).start()
        return {"ok": True, "restarted": True}


@app.post("/shutdown")
def shutdown():
    try:
        _executor.submit(_run_close).result(timeout=15)
    except Exception:
        pass
    chk = subprocess.run(["sudo", "-n", "/sbin/shutdown", "--help"], capture_output=True, text=True)
    if chk.returncode != 0:
        raise HTTPException(
            status_code=403,
            detail="NOPASSWD sudo not configured for /sbin/shutdown",
        )
    threading.Timer(0.8, lambda: subprocess.Popen(["sudo", "-n", "/sbin/shutdown", "-h", "now"])).start()
    return {"ok": True, "shutting_down": True}


if __name__ == "__main__":
    host = os.environ.get("PI_BROWSER_HOST", "0.0.0.0")
    _start_usage_thread()
    uvicorn.run(app, host=host, port=port)
