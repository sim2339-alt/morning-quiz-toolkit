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


class HardLimitTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.json"
        spec = importlib.util.spec_from_file_location("lte_server", SERVER)
        self.server = server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT="81", LTE_USAGE_PATH=str(self.path), LTE_USAGE_WRITER=""):
            os.environ.pop("LTE_HARD_LIMIT_GB", None)
            spec.loader.exec_module(server)
        server.LTE_USAGE_FALLBACK_PATH = self.path.with_name("fallback.json")
        server._now_kst = lambda: datetime(2026, 12, 15, 12, 30, tzinfo=server.KST)
        server._lte_iface_name = lambda: "test0"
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
        self.assertEqual(health["version"], "24")
        for body in (health, self.client.get("/lte/usage").json()):
            self.assertEqual(body["hard_limit_gb"], 7.8)
            self.assertIs(body["hard_limit_blocked"], True)
            self.assertEqual(body["hard_limit_resets_at"], RESET)
