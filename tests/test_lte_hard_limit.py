import importlib.util
import json
import os
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"
RESET = "2027-01-01T00:00:00+09:00"


MB = 1024 ** 2
LTE1 = "enxac0033aa9633"
LTE2 = "enx025002326664"
DAY_RESET = "2026-12-16T00:00:00+09:00"


class HardLimitTests(unittest.TestCase):
    def load_server(self, port, **env):
        spec = importlib.util.spec_from_file_location("lte_server", SERVER)
        server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT=str(port), LTE_USAGE_WRITER=""):
            for key in ("LTE_HARD_LIMIT_GB", "PI_LTE_IFACE", "PI_LTE_DAILY_LIMIT_MB",
                        "LTE_IFACE", "LTE_USAGE_PATH"):
                os.environ.pop(key, None)
            os.environ.update(env)
            spec.loader.exec_module(server)
        return server

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.json"
        self.configure(81)

    def configure(self, port, **env):
        self.server = server = self.load_server(port, LTE_USAGE_PATH=str(self.path), **env)
        server.LTE_USAGE_FALLBACK_PATH = self.path.with_name("fallback.json")
        server._now_kst = lambda: datetime(2026, 12, 15, 12, 30, tzinfo=server.KST)
        server._addr_snapshot = lambda: {LTE1: "192.168.1.2", LTE2: "192.168.2.2"}
        server._iface_counters = lambda iface: (0, 0, None)
        self.submit = self.enterContext(patch.object(server._executor, "submit"))
        self.submit.return_value.result.return_value = {"ok": True}
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)

    def seed(self, gb, month="2026-12"):
        self.path.write_text(json.dumps({
            "month": month, "rx_bytes": int(gb * 1024 ** 3) - 1024,
            "tx_bytes": 1024, "last_rx": 0, "last_tx": 0,
        }))

    def test_below_limit(self):
        self.seed(7.79)
        self.assertFalse(self.server._hard_limit_status()["hard_limit_blocked"])
        self.assertEqual(self.client.post("/act", json={"actions": []}).status_code, 200)
        self.submit.assert_called_once()

    def test_at_limit(self):
        self.seed(7.8)
        self.assertTrue(self.server._hard_limit_status()["hard_limit_blocked"])
        for force in (False, True):
            response = self.client.post("/act", json={"actions": [], "force": force})
            self.assertEqual(response.status_code, 429)
            body = response.json()
            self.assertFalse(body["ok"])
            self.assertEqual(body["error"], "lte_monthly_limit_reached")
            self.assertEqual(body["limit_gb"], 7.8)
            self.assertEqual(body["total_gb"], 7.8)
            self.assertEqual(body["month"], "2026-12")
            self.assertEqual(body["resets_at"], RESET)
            self.assertEqual(body["detail"], (
                "월 LTE 데이터 7.8GB 한도에 도달해 2서버(:81)가 자동 차단되었습니다. "
                "다음 달 1일 00:00(KST)에 자동 해제됩니다."
            ))
        self.submit.assert_not_called()

    def test_fresh_sample_crosses_custom_limit(self):
        self.seed(6.5)
        self.server.LTE_HARD_LIMIT_GB = 7.0
        self.server._iface_counters = lambda iface: (0, 1024 ** 3, None)
        response = self.client.post("/act", json={"actions": []})
        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.json()["limit_gb"], 7)
        self.assertIn("7GB", response.json()["detail"])
        self.submit.assert_not_called()

    def test_rollover(self):
        self.seed(9, "2026-11")
        for status in (self.server._hard_limit_status(), self.client.get("/lte/usage").json()):
            self.assertFalse(status["hard_limit_blocked"])
            self.assertEqual(status["hard_limit_total_gb"], 0)
            self.assertEqual(status["hard_limit_month"], "2026-12")
            self.assertEqual(status["hard_limit_resets_at"], RESET)
        self.assertIn("2026-11", json.loads(self.path.read_text())["months"])

    def test_wifi(self):
        self.server.port = 80
        self.seed(9)
        status = self.server._hard_limit_status()
        self.assertFalse(status["hard_limit_applies"])
        self.assertFalse(status["hard_limit_blocked"])
        self.assertEqual(self.client.post("/act", json={"actions": [], "force": True}).status_code, 200)
        self.submit.assert_called_once()

    def test_status_endpoints(self):
        self.seed(9)
        with patch.object(self.server, "_iface_counters") as counters, patch.object(
            self.server, "_usage_save"
        ) as save:
            health = self.client.get("/health").json()
            counters.assert_not_called()
            save.assert_not_called()
        self.assertEqual(health["version"], "27")
        for body in (health, self.client.get("/lte/usage").json()):
            self.assertEqual(body["hard_limit_gb"], 7.8)
            self.assertIs(body["hard_limit_blocked"], True)
            self.assertEqual(body["hard_limit_resets_at"], RESET)

    def seed_day(self, total, day="2026-12-15"):
        self.path.write_text(json.dumps({
            "month": "2026-12", "rx_bytes": total, "tx_bytes": 100,
            "day": day, "day_rx_bytes": total - 1, "day_tx_bytes": 1,
            "last_rx": 10, "last_tx": 20,
        }))
        self.server._iface_counters = lambda iface: (10, 20, None)

    def test_daily_below_limit(self):
        self.configure(80, PI_LTE_DAILY_LIMIT_MB="500")
        self.seed_day(500 * MB - 1)
        self.assertTrue(self.server._usage_is_writer())
        self.assertEqual(self.client.post("/act", json={"actions": []}).status_code, 200)
        self.submit.assert_called_once()

    def test_daily_limit(self):
        self.configure(80, PI_LTE_IFACE=LTE1, PI_LTE_DAILY_LIMIT_MB="500")
        for total in (500, 501):
            self.seed_day(total * MB - 1)
            self.server._iface_counters = lambda iface: (10, 21, None)
            for force in (False, True):
                with patch.object(self.server, "_usage_sample", wraps=self.server._usage_sample) as sample:
                    response = self.client.post("/act", json={"actions": [], "force": force})
                    sample.assert_called_once_with()
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.json(), {
                    "ok": False, "error": "lte_daily_limit_reached",
                    "total_mb": total, "limit_mb": 500,
                    "date": "2026-12-15", "resets_at": DAY_RESET,
                    "detail": (
                        "일 LTE 데이터 500MB 한도에 도달해 1서버(:80)가 자동 차단되었습니다. "
                        "다음 날 00:00(KST)에 자동 해제됩니다."
                    ),
                })
        self.submit.assert_not_called()

    def test_daily_rollover(self):
        self.configure(80, PI_LTE_DAILY_LIMIT_MB="500")
        self.seed_day(501 * MB, "2026-12-14")
        status = self.server._daily_limit_status()
        self.assertFalse(status["daily_limit_blocked"])
        self.assertEqual(status["daily_total_mb"], 0.0)
        self.assertEqual(status["daily_date"], "2026-12-15")
        self.assertEqual(status["daily_resets_at"], DAY_RESET)
        self.server._iface_counters = lambda iface: (15, 27, None)
        self.assertEqual(self.client.post("/act", json={"actions": []}).status_code, 200)
        state = json.loads(self.path.read_text())
        self.assertEqual(state["day"], "2026-12-15")
        self.assertEqual(state["day_started_at"], "2026-12-15T12:30:00+09:00")
        self.assertEqual((state["day_rx_bytes"], state["day_tx_bytes"]), (5, 7))
        self.assertEqual((state["rx_bytes"], state["tx_bytes"]), (501 * MB + 5, 107))
        previous = state["days"]["2026-12-14"]
        self.assertEqual((previous["rx_bytes"], previous["tx_bytes"]), (501 * MB - 1, 1))

    def test_daily_status_endpoints(self):
        self.configure(80, PI_LTE_DAILY_LIMIT_MB="500")
        self.seed_day(500 * MB)
        with patch.object(self.server, "_usage_sample") as sample, patch.object(
            self.server, "_usage_save"
        ) as save:
            health = self.client.get("/health").json()
            sample.assert_not_called()
            save.assert_not_called()
        expected = {
            "daily_limit_mb": 500, "daily_limit_applies": True, "daily_limit_blocked": True,
            "daily_total_mb": 500.0, "daily_date": "2026-12-15", "daily_resets_at": DAY_RESET,
        }
        self.assertEqual(self.server._daily_limit_status(), expected)
        for body in (health, self.client.get("/lte/usage").json()):
            self.assertEqual({key: body[key] for key in expected}, expected)

    def test_daily_disabled(self):
        self.seed_day(10000 * MB)
        status = self.server._daily_limit_status()
        self.assertEqual(status["daily_limit_mb"], 0)
        self.assertFalse(status["daily_limit_applies"])
        self.assertFalse(status["daily_limit_blocked"])

    def test_interface_selection(self):
        self.assertEqual(self.server._lte_iface_name(), LTE1)
        self.configure(81, PI_LTE_IFACE=f" {LTE2} ", LTE_IFACE=LTE1)
        self.assertEqual(self.server._lte_iface_name(), LTE2)
        with patch.object(self.server, "_probe_ip", return_value=("1.2.3.4", None)) as probe:
            self.assertEqual(self.server._lte_state()["lte_ipv4"], "192.168.2.2")
            probe.assert_called_once_with(LTE2)
        with patch.object(self.server, "_iface_counters", return_value=(12, 34, None)) as counters:
            self.server._usage_sample()
            counters.assert_called_once_with(LTE2)

    def test_state_paths_and_writer(self):
        self.assertEqual(self.server.LTE_USAGE_PATH, self.path)
        for port, iface in ((80, LTE1), (81, LTE2)):
            server = self.load_server(port, PI_LTE_IFACE=iface)
            name = f"lte_usage_{port}_{iface}.json"
            self.assertEqual(server.LTE_USAGE_PATH, Path("/opt/pi-browser") / name)
            self.assertEqual(server.LTE_USAGE_FALLBACK_PATH, Path.home() / ".pi-browser" / name)
            self.assertTrue(server._usage_is_writer())
            server.LTE_USAGE_WRITER_ENV = "off"
            self.assertFalse(server._usage_is_writer())
        server = self.load_server(80, PI_LTE_IFACE=" ", LTE_IFACE=LTE2, LTE_USAGE_PATH="")
        self.assertEqual(server._lte_iface_name({LTE1: ""}), LTE2)
        self.assertEqual(server.LTE_USAGE_PATH.name, f"lte_usage_80_{LTE2}.json")
        for invalid in ("", "bad", "NaN", "inf"):
            server = self.load_server(80, PI_LTE_DAILY_LIMIT_MB=invalid)
            self.assertEqual(server.LTE_DAILY_LIMIT_MB, 0)
            self.assertEqual(server.LTE_USAGE_PATH.name, "lte_usage_80.json")
            self.assertFalse(server._usage_is_writer())
            server.LTE_USAGE_WRITER_ENV = "yes"
            self.assertTrue(server._usage_is_writer())
