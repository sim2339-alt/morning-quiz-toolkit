#!/usr/bin/env python3
import base64
from concurrent.futures import ThreadPoolExecutor
import os
import shutil
import subprocess
import threading
import time
import traceback
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from playwright.sync_api import sync_playwright
import uvicorn

app = FastAPI(title="sinypi-browser")
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pw")
_state_cond = threading.Condition()
_pw = None
_ctx = None
_page = None
_profile = "default"
_last_used = 0.0
BUSY_TTL_SEC = 180.0

PROFILE_ROOT = Path.home() / ".pi-browser" / "profiles"
PROFILE_ROOT.mkdir(parents=True, exist_ok=True)
UPLOAD_ROOT = Path("/tmp/pi-browser-uploads")
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)
RAW_URL = "https://raw.githubusercontent.com/sim2339-alt/morning-quiz-toolkit/main/pi_browser_server.py"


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
        if mode == "mobile":
            ua = "Mozilla/5.0 (Linux; Android 14; SM-S928N) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
            vp = {"width": 390, "height": 844}
        elif mode == "windows":
            ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            vp = {"width": 1280, "height": 900}
        else:
            ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            vp = {"width": 1280, "height": 900}
        kwargs: Dict[str, Any] = {
            "user_data_dir": str(user_dir),
            "headless": want_headless,
            "env": env,
            "viewport": vp,
            "locale": "ko-KR",
            "timezone_id": "Asia/Seoul",
            "user_agent": ua,
            "args": [
                "--no-sandbox",
                "--disable-dev-shm-usage",
                "--disable-blink-features=AutomationControlled",
                "--password-store=basic",
            ],
        }
        if mode == "mobile":
            kwargs["is_mobile"] = True
            kwargs["has_touch"] = True
        if exe:
            kwargs["executable_path"] = exe
        _ctx = _pw.chromium.launch_persistent_context(**kwargs)
        _ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});")
        _page = _ctx.pages[0] if _ctx.pages else _ctx.new_page()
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


@app.get("/health")
def health():
    busy = _ctx is not None and (time.time() - _last_used) < BUSY_TTL_SEC
    return {
        "ok": True,
        "version": "14",
        "chromium": _find_chromium(),
        "profile": _profile,
        "busy": busy,
        "tab_count": len(_ctx.pages) if _ctx else 0,
    }


@app.get("/tabs")
def tabs():
    return _executor.submit(lambda: {"ok": True, "tabs": _list_tabs()}).result(timeout=15)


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


@app.post("/update")
def update():
    with urllib.request.urlopen(RAW_URL, timeout=15) as r:
        code = r.read()
    Path("/opt/pi-browser/server.py").write_bytes(code)
    threading.Timer(0.5, lambda: os._exit(0)).start()
    return {"ok": True, "restarting": True}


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
            if t == "goto" and a.url:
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


def _run_close() -> Dict[str, Any]:
    global _ctx, _page, _last_used
    if _ctx is not None:
        try:
            _ctx.close()
        finally:
            _ctx = None
            _page = None
            _last_used = 0.0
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
    port = int(os.environ.get("PI_BROWSER_PORT", "80"))
    uvicorn.run(app, host=host, port=port)
