import base64
import importlib.util
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient


SERVER = Path(__file__).resolve().parents[1] / "pi_browser_server.py"
SHOT = b"\x89PNG\x00\xff"


class FakeLocator:
    def __init__(self):
        self.first = self
        self.screenshot = Mock(return_value=SHOT)


class FakePage:
    def __init__(self):
        self.url = "about:blank"
        self.title = Mock(return_value="Example")
        self.inner_text = Mock(return_value="body")
        self.wait_for_timeout = Mock()
        self.screenshot = Mock(return_value=SHOT)
        self.locator = Mock(return_value=FakeLocator())
        self.mouse = Mock()
        self.keyboard = Mock()
        self.evaluate = Mock(return_value=2)

    def goto(self, url, **kwargs):
        self.url = url


class ScreenshotTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.root = Path(tmp) / "uploads"
        self.root.mkdir()
        spec = importlib.util.spec_from_file_location("shot_server", SERVER)
        self.server = server = importlib.util.module_from_spec(spec)
        with patch.dict(os.environ, PI_PORT="80", LTE_USAGE_PATH=str(Path(tmp) / "usage.json")):
            spec.loader.exec_module(server)
        self.addCleanup(server._executor.shutdown)
        self.page = FakePage()
        self.enterContext(patch.object(server, "_ensure_page", lambda *a, **k: self.page))
        self.enterContext(patch.object(server, "UPLOAD_ROOT", self.root))
        self.enterContext(patch.object(server, "_usage_sample", return_value={}))
        self.client = TestClient(server.app)
        self.addCleanup(self.client.close)

    def act(self, **options):
        return self.client.post("/act", json={"actions": [{"type": "screenshot", **options}]})

    def capture(self, **options):
        response = self.act(**options)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        return body["results"][0]

    def test_default_png(self):
        result = self.capture()
        self.assertEqual(result["format"], "png")
        self.assertIsNone(result["selector"])
        self.assertEqual(result["screenshot_b64"], result["image_base64"])
        data = base64.b64decode(result["screenshot_b64"])
        self.assertEqual(data, SHOT)
        self.assertEqual(result["bytes"], len(data))
        self.assertNotIn("saved_path", result)
        self.assertNotIn("quality", result)
        self.page.screenshot.assert_called_once_with(type="png", full_page=False, timeout=30000)

    def test_full_page(self):
        self.capture(full_page=True)
        self.page.screenshot.assert_called_once_with(type="png", full_page=True, timeout=30000)

    def test_selector(self):
        result = self.capture(selector="#main", full_page=True)
        self.assertEqual(result["selector"], "#main")
        self.page.locator.assert_called_once_with("#main")
        self.page.locator.return_value.screenshot.assert_called_once_with(type="png", timeout=30000)
        self.page.screenshot.assert_not_called()

    def test_jpeg(self):
        result = self.capture(format="jpeg", quality=55)
        self.assertEqual(result["quality"], 55)
        self.page.screenshot.assert_called_once_with(type="jpeg", quality=55, full_page=False, timeout=30000)
        for fmt in ("jpg", "JPEG"):
            result = self.capture(format=fmt)
            self.assertEqual(result["format"], "jpeg")
            self.assertEqual(result["quality"], 80)

    def test_invalid_options(self):
        self.assertEqual(self.act(format="webp").status_code, 400)
        for value in (0, 101, "abc", 1.5, True):
            with self.subTest(quality=value):
                response = self.act(format="jpeg", quality=value)
                self.assertEqual(response.status_code, 400)
                self.assertIn("screenshot quality", response.json()["detail"])

    def test_save(self):
        result = self.capture(save_as="shot.png")
        path = self.root / "shot.png"
        self.assertEqual(result["saved_path"], str(path.resolve()))
        self.assertEqual(path.read_bytes(), SHOT)

    def test_invalid_names(self):
        for name in ("../evil.png", "sub/dir.png", "", ".", "..", " ", "sub\\dir.png"):
            with self.subTest(name=name):
                self.assertEqual(self.act(save_as=name).status_code, 400)
                self.assertEqual(list(self.root.parent.rglob("*")), [self.root])
        outside = self.root.parent / "outside"
        (self.root / "link").symlink_to(outside)
        self.assertEqual(self.act(save_as="link").status_code, 400)
        self.assertFalse(outside.exists())

    def test_other_actions(self):
        response = self.client.post("/act", json={"actions": [
            {"type": "goto", "url": "https://example.org"},
            {"type": "eval", "js": "1+1"},
            {"type": "wait", "ms": 10},
        ]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([r["type"] for r in response.json()["results"]], ["goto", "eval", "wait"])
        response = self.client.post("/act", json={"actions": [
            {"type": "set_input_files", "selector": "#file", "path": "/etc/passwd"},
        ]})
        self.assertEqual(response.status_code, 400)

    def test_health(self):
        self.assertEqual(self.client.get("/health").json()["version"], "23")

    def test_get_screenshot(self):
        response = self.client.get("/screenshot?format=jpeg&quality=30&selector=%23main")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["format"], "jpeg")
        self.assertEqual(body["quality"], 30)
        self.assertEqual(body["selector"], "#main")
        self.assertEqual(body["screenshot_b64"], body["image_base64"])
        self.assertIn("captured_at", body)
        self.page.locator.return_value.screenshot.assert_called_once_with(type="jpeg", quality=30, timeout=30000)
        self.page.screenshot.assert_not_called()

    def test_get_save_and_validation(self):
        response = self.client.get("/screenshot?save_as=shot")
        self.assertEqual(response.status_code, 200)
        self.assertEqual((self.root / "shot").read_bytes(), SHOT)
        self.assertEqual(self.client.get("/screenshot?format=jpeg&quality=abc").status_code, 400)
