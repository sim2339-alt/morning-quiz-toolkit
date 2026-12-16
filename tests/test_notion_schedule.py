from datetime import datetime
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import Mock, call, patch


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"
CONFIG = {"NOTION_SCHEDULE_TOKEN": "token", "NOTION_SCHEDULE_DB_ID": "db",
          "SERVER_NAME": "pi"}
SLOT = "02:00~02:30"
NEXT = "02:30~03:00"


class ScheduleTests(unittest.TestCase):
    def load(self, missing=None):
        spec = importlib.util.spec_from_file_location("schedule_server", SERVER)
        server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, CONFIG, PI_PORT="80", NOTION_SCHEDULE_REFRESH_SEC="600",
                        LTE_USAGE_PATH=str(self.tmp / "usage.json")):
            if missing:
                os.environ.pop(missing)
            spec.loader.exec_module(server)
        self.enterContext(patch.object(server, "_notion_request"))
        self.addCleanup(server._executor.shutdown)
        self.addCleanup(server._stop_schedule_threads)
        return server

    def setUp(self):
        self.tmp = Path(self.enterContext(TemporaryDirectory()))
        self.s = self.load()
        self.request = self.s._notion_request
        self.now = datetime(2026, 1, 1, 2, 29, tzinfo=self.s.KST)
        self.clock = self.enterContext(patch.object(self.s, "_now_kst", return_value=self.now))
        self.rows = {SLOT: {"page_id": "a", "owner": "jun"},
                     NEXT: {"page_id": "b", "owner": "빈 슬롯"}}

    def test_enabled(self):
        self.assertTrue(self.s._schedule_enabled())
        for key in CONFIG:
            with self.subTest(missing=key):
                self.assertFalse(self.load(key)._schedule_enabled())

    def test_slot_boundaries(self):
        for hour, minute, expected in [
            (2, 0, SLOT), (2, 29, SLOT), (2, 30, NEXT),
            (23, 30, "23:30~24:00"), (23, 59, "23:30~24:00"), (0, 5, "00:00~00:30"),
        ]:
            now = self.now.replace(hour=hour, minute=minute)
            self.assertEqual(self.s._schedule_slot(now), expected)

    def test_fetch_rows(self):
        def row(slot, page, owner):
            return {"id": page, "properties": {
                "시간대": {"title": [{"plain_text": slot}]},
                "고정 주인": {"rich_text": [{"plain_text": owner}]},
            }}

        self.request.side_effect = [
            {"data_sources": [{"id": "source"}]},
            {"results": [row(SLOT, "a", " jun ")], "has_more": True, "next_cursor": "next"},
            {"results": [row(NEXT, "b", "빈 슬롯")]},
        ]
        self.assertEqual(self.s._schedule_fetch_rows(), self.rows)
        body = {"filter": {"property": "서버", "select": {"equals": "pi"}}, "page_size": 100}
        self.assertEqual(self.request.call_args_list, [
            call("GET", "/databases/db"),
            call("POST", "/data_sources/source/query", body),
            call("POST", "/data_sources/source/query", dict(body, start_cursor="next")),
        ])

    def test_cache(self):
        with patch.object(self.s, "_schedule_fetch_rows", side_effect=[self.rows, {}]) as fetch:
            self.assertEqual(self.s._schedule_rows(), self.rows)
            self.assertEqual(self.s._schedule_rows(), self.rows)
            fetch.assert_called_once_with()
            self.assertEqual(self.s._schedule_rows(force=True), {})
            self.assertEqual(fetch.call_count, 2)

    def handle(self, kind, profile="jun", **kwargs):
        with patch.object(self.s, "_schedule_fetch_rows", return_value=self.rows):
            self.s._schedule_handle(dict(kind=kind, profile=profile, **kwargs))

    def check_patch(self, index, page, status, user=""):
        method, path, body = self.request.call_args_list[index].args
        self.assertEqual((method, path), ("PATCH", "/pages/" + page))
        props = body["properties"]
        self.assertEqual(props["현재 상태"], {"select": {"name": status}})
        expected = [{"type": "text", "text": {"content": user}}] if user else []
        self.assertEqual(props["현재 사용자"], {"rich_text": expected})
        stamp = props["마지막 갱신"]["rich_text"][0]["text"]["content"]
        self.assertRegex(stamp, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")

    def test_open(self):
        self.handle("open", slot=NEXT)
        self.request.assert_called_once()
        self.check_patch(0, "b", "🔴 사용중", "jun")
        self.assertEqual(self.s._sched_open_slot, NEXT)

    def test_owner_close(self):
        self.handle("close")
        self.request.assert_called_once()
        self.check_patch(0, "a", "🟡 주인완료·대여가능")

    def test_guest_close(self):
        self.handle("close", "guest")
        self.request.assert_called_once()
        self.check_patch(0, "a", "🟢 비어있음")

    def test_cross_slot_close(self):
        self.handle("open", slot=SLOT)
        self.request.reset_mock()
        self.clock.return_value = self.now.replace(minute=30)
        self.handle("close")
        self.assertEqual(self.request.call_count, 2)
        self.check_patch(0, "a", "🟡 주인완료·대여가능")
        self.check_patch(1, "b", "🟢 비어있음")
        self.assertIsNone(self.s._sched_open_slot)

    def test_worker_continues_after_error(self):
        self.s._schedule_event("open")
        self.s._schedule_event("close")
        with patch.object(self.s, "_schedule_handle", side_effect=[RuntimeError(), None]) as handle, \
                patch.object(self.s._sched_stop, "is_set", side_effect=[False, False, True]), \
                patch("sys.stderr"):
            self.s._schedule_worker_loop()
        self.assertEqual([c.args[0]["kind"] for c in handle.call_args_list], ["open", "close"])
        self.assertEqual(self.s._sched_queue.unfinished_tasks, 0)

    def test_full_queue(self):
        queue = self.s._sched_queue
        for _ in range(queue.maxsize):
            self.s._schedule_event("open")
        self.assertTrue(queue.full())
        with patch("sys.stderr"), patch.object(queue, "put", wraps=queue.put) as put:
            start = time.monotonic()
            self.s._schedule_event("close")
            self.assertLess(time.monotonic() - start, 0.5)
            self.assertFalse(put.call_args.kwargs["block"])
        self.request.assert_not_called()

    def test_session_events(self):
        s = self.s
        s.PROFILE_ROOT = self.tmp
        s._pw = Mock()
        s._pw.chromium.launch_persistent_context.side_effect = [Mock(pages=[]), Mock(pages=[])]
        with patch.object(s, "_find_chromium", return_value=None), patch.object(s, "_schedule_event") as event:
            s._ensure_page("jun")
            s._ensure_page("jun")
            s._ensure_page("guest", force=True)
            s._run_close()
            s._run_close()
        self.assertEqual(event.call_args_list, [
            call("open", profile="jun", slot=SLOT), call("close", profile="jun"),
            call("open", profile="guest", slot=SLOT), call("close", profile="guest"),
        ])

    def test_health(self):
        schedule = self.s.health()["schedule"]
        self.assertTrue(schedule["enabled"])
        self.assertEqual(schedule["server"], "pi")
        self.assertEqual(schedule["rows"], 0)
        self.assertEqual(schedule["slot_now"], SLOT)
        self.request.assert_not_called()
