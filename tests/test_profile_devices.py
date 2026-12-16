import hashlib
import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"


class ProfileDeviceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("profile_device_server", SERVER)
        cls.server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT="82", LTE_USAGE_WRITER=""):
            os.environ.pop("LTE_HARD_LIMIT_GB", None)
            spec.loader.exec_module(cls.server)

    def test_catalog(self):
        devices = self.server.MOBILE_DEVICES
        self.assertGreaterEqual(len(devices), 8)
        required = {
            "model", "name", "android", "viewport", "dpr", "gl_vendor",
            "gl_renderer", "hardware_concurrency", "device_memory",
        }
        for device in devices:
            self.assertTrue(required.issubset(device))
            self.assertTrue(device["model"].startswith("SM-"))
        self.assertEqual(len({d["model"] for d in devices}), len(devices))

    def test_stable_selection(self):
        devices = self.server.MOBILE_DEVICES
        for profile in ("default", "profile-1", "서울"):
            with self.subTest(profile=profile):
                digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()
                device = self.server._pick_mobile_device(profile)
                self.assertEqual(device, self.server._pick_mobile_device(profile))
                self.assertEqual(device, devices[int(digest, 16) % len(devices)])
        self.assertEqual(self.server._pick_mobile_device(""),
                         self.server._pick_mobile_device("default"))

    def test_profile_variety(self):
        models = {
            self.server._pick_mobile_device(f"profile-{i}")["model"]
            for i in range(20)
        }
        self.assertGreaterEqual(len(models), 5)

    def test_mobile_consistency(self):
        for profile in ("default", "profile-1", "profile-2"):
            with self.subTest(profile=profile):
                device = self.server._pick_mobile_device(profile)
                result = self.server._ua_profile("mobile", profile=profile)
                self.assertIn("Android {android}; {model}".format(**device), result["ua"])
                self.assertEqual(result["device_model"], device["model"])
                self.assertEqual(result["device_scale_factor"], device["dpr"])
                self.assertGreaterEqual(result["device_scale_factor"], 2)
                self.assertEqual(result["viewport"], device["viewport"])
                self.assertIsNot(result["viewport"], device["viewport"])
                self.assertIs(result["is_mobile"], True)
                self.assertIs(result["has_touch"], True)
                for expected in (
                    "model: '{model}'", "platformVersion: '{android}.0.0'",
                    "return '{gl_vendor}'", "return '{gl_renderer}'",
                    "hardwareConcurrency', {hardware_concurrency})",
                    "deviceMemory', {device_memory})",
                ):
                    self.assertIn(expected.format(**device), result["init_script"])

    def test_device_dimensions(self):
        for device in self.server.MOBILE_DEVICES:
            with self.subTest(model=device["model"]):
                self.assertTrue(360 <= device["viewport"]["width"] <= 412)
                self.assertTrue(800 <= device["viewport"]["height"] <= 1010)
                self.assertGreaterEqual(device["dpr"], 2)

    def test_update_url(self):
        prefix = self.server.RAW_URL + "?t="
        url = self.server._update_url()
        self.assertTrue(url.startswith(prefix))
        self.assertGreater(int(url[len(prefix):]), 0)
        with patch.object(self.server.time, "time", side_effect=[100.25, 100.5]):
            first = self.server._update_url()
            second = self.server._update_url()
        self.assertEqual(first, prefix + "100250")
        self.assertEqual(second, prefix + "100500")

    def test_desktop_device_settings(self):
        for mode in ("windows", "linux", "unknown"):
            with self.subTest(mode=mode):
                result = self.server._ua_profile(mode)
                self.assertEqual(result["device_scale_factor"], 1)
                self.assertIsNone(result["device_model"])
