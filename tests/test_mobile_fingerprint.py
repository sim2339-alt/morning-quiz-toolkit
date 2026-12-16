import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"


class MobileFingerprintTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("fingerprint_server", SERVER)
        cls.server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT="81", LTE_USAGE_WRITER=""):
            os.environ.pop("LTE_HARD_LIMIT_GB", None)
            spec.loader.exec_module(cls.server)

    def test_health_version(self):
        client = TestClient(self.server.app)
        self.addCleanup(client.close)
        self.assertEqual(client.get("/health").json()["version"], "24")

    def test_mobile_script(self):
        script = self.server._ua_profile("mobile")["init_script"]
        self.assertEqual(script, self.server._mobile_init_script())
        for value in (
            "webdriver", "Linux armv8l", "maxTouchPoints", "hardwareConcurrency",
            "deviceMemory", "Qualcomm", "Adreno (TM) 750", "0x9245", "0x9246",
            "SM-S928N", "14.0.0", "131.0.6778.135", "Not_A Brand",
            "getHighEntropyValues", "WebGLRenderingContext", "WebGL2RenderingContext",
        ):
            with self.subTest(value=value):
                self.assertIn(value, script)

    def test_mobile_profile(self):
        profile = self.server._ua_profile("mobile")
        self.assertIs(profile["is_mobile"], True)
        self.assertIs(profile["has_touch"], True)
        self.assertEqual(profile["viewport"], {"width": 390, "height": 844})
        headers = profile["extra_http_headers"]
        self.assertEqual(headers, self.server._mobile_headers())
        self.assertEqual(headers, {
            "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            "Sec-CH-UA-Mobile": "?1",
            "Sec-CH-UA-Platform": '"Android"',
        })

    def test_windows_profile(self):
        profile = self.server._ua_profile("windows")
        script = profile["init_script"]
        self.assertEqual(script, self.server._windows_init_script())
        for value in (
            "webdriver", "Win32", "userAgentData", "getHighEntropyValues",
            "platformVersion", "15.0.0", "Windows",
        ):
            self.assertIn(value, script)
        for value in ("Adreno", "maxTouchPoints", "hardwareConcurrency", "deviceMemory", "WebGL"):
            self.assertNotIn(value, script)
        self.assertIs(profile["is_mobile"], False)
        self.assertIs(profile["has_touch"], False)
        self.assertEqual(profile["viewport"], {"width": 1280, "height": 900})
        self.assertIn("Windows NT 10.0; Win64; x64", profile["ua"])
        headers = profile["extra_http_headers"]
        self.assertEqual(headers, self.server._windows_headers())
        self.assertEqual(headers, {
            "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"Windows"',
        })

    def test_desktop_profiles(self):
        for mode in ("linux", "unknown"):
            with self.subTest(mode=mode):
                profile = self.server._ua_profile(mode)
                self.assertIsNone(profile["extra_http_headers"])
                self.assertIs(profile["is_mobile"], False)
                self.assertIs(profile["has_touch"], False)
                self.assertIn("webdriver", profile["init_script"])
                self.assertNotIn("Adreno", profile["init_script"])
                self.assertNotIn("userAgentData", profile["init_script"])
        self.assertEqual(self.server._ua_profile("unknown"), self.server._ua_profile("linux"))
