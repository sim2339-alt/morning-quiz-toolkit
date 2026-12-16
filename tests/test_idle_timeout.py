import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import time
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"


class IdleTimeoutTests(unittest.TestCase):
    def load(self, timeout="1", check="10"):
        tmp = self.enterContext(TemporaryDirectory())
        spec = importlib.util.spec_from_file_location("idle_server", SERVER)
        server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT="80", LTE_USAGE_PATH=str(Path(tmp) / "usage.json"),
                        PI_BROWSER_IDLE_SEC=timeout or "180", PI_BROWSER_IDLE_CHECK_SEC=check):
            if timeout is None:
                os.environ.pop("PI_BROWSER_IDLE_SEC")
            spec.loader.exec_module(server)
        self.addCleanup(server._executor.shutdown)
        self.addCleanup(server._stop_idle_thread)
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)
        return server

    def session(self, server):
        page = Mock(url="about:blank")
        page.title.return_value = "Example"
        page.inner_text.return_value = "body"
        server._page = page
        server._ctx = Mock(pages=[page])
        server._last_activity = time.time() - 2
        return server._ctx

    def health(self):
        return self.client.get("/health").json()

    def test_health_fields(self):
        self.load(timeout=None)
        health = self.health()
        self.assertIsNone(health["idle_sec"])
        self.assertIsNone(health["last_act_at"])
        self.assertIsNone(health["profile"])
        self.assertEqual(health["inflight"], 0)
        self.assertEqual(health["idle_timeout_sec"], 180)
        self.assertEqual(health["version"], "23")

    def test_auto_close_after_idle(self):
        server = self.load()
        ctx = self.session(server)
        self.assertTrue(server._idle_tick())
        ctx.close.assert_called_once_with()
        self.assertIsNone(server._ctx)
        self.assertIsNone(server._page)
        self.assertEqual(server._last_activity, 0)
        health = self.health()
        self.assertIs(health["busy"], False)
        self.assertEqual(health["tab_count"], 0)
        self.assertIsNone(health["idle_sec"])

    def test_no_close_while_act_inflight(self):
        server = self.load()
        ctx = self.session(server)
        server._inflight = 1
        self.assertFalse(server._idle_tick())
        self.assertIs(server._ctx, ctx)
        ctx.close.assert_not_called()
        server._inflight = 0
        self.assertTrue(server._idle_tick())

    def test_act_refreshes_timer(self):
        server = self.load()
        self.session(server)
        before = time.time()
        with patch.object(server, "_ensure_page", return_value=server._page):
            server._run_act(server.ActRequest(actions=[]))
        self.assertGreaterEqual(server._last_activity, before)
        self.assertEqual(server._last_act_at, server._last_activity)
        self.assertFalse(server._idle_tick())
        health = self.health()
        self.assertTrue(health["last_act_at"].endswith("+09:00"))
        self.assertEqual(health["profile"], "default")
        self.assertEqual(health["inflight"], 0)

    def test_idle_disabled_when_zero(self):
        server = self.load("0")
        ctx = self.session(server)
        server._start_idle_thread()
        self.assertIsNone(server._idle_thread)
        self.assertFalse(server._idle_tick())
        ctx.close.assert_not_called()
        self.assertEqual(self.health()["idle_timeout_sec"], 0)

    def test_idle_thread_runs(self):
        server = self.load(check="0.2")
        ctx = self.session(server)
        server._last_activity = time.time()
        with self.client:
            self.assertTrue(server._idle_thread.is_alive())
            server._start_idle_thread()
            deadline = time.monotonic() + 3
            while server._ctx is not None and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertIsNone(server._ctx)
            ctx.close.assert_called_once_with()
        self.assertFalse(server._idle_thread.is_alive())

    def test_screenshot_error_releases_counter(self):
        server = self.load()
        self.session(server)
        with patch.object(server, "_ensure_page", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                server._run_screenshot(server.ScreenshotRequest())
        self.assertEqual(server._inflight, 0)
        self.assertFalse(server._idle_tick())

    def test_tabs_refresh_before_queued_close(self):
        server = self.load()
        ctx = self.session(server)
        release = threading.Event()
        server._executor.submit(release.wait, 3)
        server._executor.submit(server._run_tabs)
        submit = server._executor.submit

        def queue_close(*args, **kwargs):
            future = submit(*args, **kwargs)
            release.set()
            return future

        with patch.object(server._executor, "submit", side_effect=queue_close):
            self.assertFalse(server._idle_tick())
        ctx.close.assert_not_called()
        self.assertIsNone(server._last_act_at)
