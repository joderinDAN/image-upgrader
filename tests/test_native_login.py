import json
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from image_upgrader import native_login
from image_upgrader.sources import _launch_site_browser, open_login


class NativeLoginTests(unittest.TestCase):
    def test_x_login_does_not_start_playwright(self):
        with patch("image_upgrader.sources.open_native_login") as native, patch(
            "image_upgrader.sources.sync_playwright"
        ) as automated:
            stop = Event()
            open_login("X", Path("profiles"), stop)
        native.assert_called_once_with("X", Path("profiles"), "https://x.com/i/flow/login", stop)
        automated.assert_not_called()

    def test_dedicated_profile_and_same_browser_are_reused_for_extraction(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            process = Mock(returncode=0)
            process.poll.side_effect = [None, 0]
            stop = Mock()
            stop.is_set.return_value = False
            stop.wait.return_value = False
            with patch("image_upgrader.native_login.installed_browser", return_value=Path("msedge.exe")), patch(
                "image_upgrader.native_login.subprocess.Popen", return_value=process
            ) as launch:
                native_login.open_native_login("X", root, "https://x.com/i/flow/login", stop)
            command = launch.call_args.args[0]
            profile = (root / "X" / "edge").resolve()
            self.assertIn(f"--user-data-dir={profile}", command)
            self.assertNotIn("--enable-automation", command)
            self.assertFalse(any("remote-debugging" in arg for arg in command))
            playwright = Mock()
            _launch_site_browser(playwright, "X", root)
            args, kwargs = playwright.chromium.launch_persistent_context.call_args
            self.assertEqual(Path(args[0]).resolve(), profile)
            self.assertEqual(kwargs["channel"], "msedge")

    def test_chrome_fallback_is_pinned_instead_of_silently_using_edge_later(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            process = Mock(returncode=0)
            process.poll.return_value = 0
            with patch("image_upgrader.native_login.installed_browser", side_effect=[None, Path("chrome.exe")]), patch(
                "image_upgrader.native_login.subprocess.Popen", return_value=process
            ):
                native_login.open_native_login("X", root, "https://x.com/i/flow/login")
            playwright = Mock()
            playwright.chromium.launch_persistent_context.side_effect = RuntimeError("profile busy")
            with self.assertRaisesRegex(RuntimeError, "关闭专用登录窗口"):
                _launch_site_browser(playwright, "X", root)
            self.assertEqual(playwright.chromium.launch_persistent_context.call_count, 1)
            self.assertEqual(playwright.chromium.launch_persistent_context.call_args.kwargs["channel"], "chrome")

    def test_stop_waiting_does_not_kill_browser_or_allow_concurrent_extraction(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            process = Mock()
            process.poll.return_value = None
            stop = Mock()
            stop.is_set.return_value = False
            stop.wait.return_value = True
            try:
                with patch("image_upgrader.native_login.installed_browser", return_value=Path("msedge.exe")), patch(
                    "image_upgrader.native_login.subprocess.Popen", return_value=process
                ):
                    with self.assertRaisesRegex(ValueError, "手动关闭"):
                        native_login.open_native_login("X", root, "https://x.com/i/flow/login", stop)
                process.terminate.assert_not_called()
                process.kill.assert_not_called()
                with self.assertRaisesRegex(ValueError, "先关闭"):
                    _launch_site_browser(Mock(), "X", root)
                process.poll.return_value = 0
                native_login.ensure_native_closed(root, "X")
            finally:
                native_login._active.pop(str((root / "X").resolve()), None)

    def test_stop_before_start_and_missing_browser(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            stop = Event()
            stop.set()
            with patch("image_upgrader.native_login.subprocess.Popen") as launch:
                native_login.open_native_login("X", root, "https://x.com/i/flow/login", stop)
                launch.assert_not_called()
            with patch("image_upgrader.native_login.installed_browser", return_value=None):
                with self.assertRaisesRegex(ValueError, "未找到"):
                    native_login.open_native_login("X", root, "https://x.com/i/flow/login")

    def test_login_can_be_reopened_after_normal_exit(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            process = Mock(returncode=0)
            process.poll.return_value = 0
            with patch("image_upgrader.native_login.installed_browser", return_value=Path("msedge.exe")), patch(
                "image_upgrader.native_login.subprocess.Popen", return_value=process
            ) as launch:
                for _ in range(2):
                    native_login.open_native_login("X", root, "https://x.com/i/flow/login")
            self.assertEqual(launch.call_count, 2)
            marker = json.loads((root / "X" / "login-browser.json").read_text())
            self.assertEqual(marker, {"channel": "msedge"})
