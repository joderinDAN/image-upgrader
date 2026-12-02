import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from image_upgrader.sources import _launch_site_browser, open_login


class BrowserSelectionTests(unittest.TestCase):
    def test_uses_edge_first(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            playwright = Mock()
            context = _launch_site_browser(playwright, "X", Path(directory))
            self.assertIs(context, playwright.chromium.launch_persistent_context.return_value)
            args, kwargs = playwright.chromium.launch_persistent_context.call_args
            self.assertEqual(kwargs["channel"], "msedge")
            self.assertEqual(Path(args[0]).parts[-2:], ("X", "edge"))

    def test_falls_back_when_edge_is_unavailable(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            playwright = Mock()
            chromium = playwright.chromium.launch_persistent_context
            chromium.side_effect = [RuntimeError("Edge unavailable"), Mock()]
            _launch_site_browser(playwright, "Pixiv", Path(directory))
            self.assertEqual(chromium.call_count, 2)
            self.assertEqual(chromium.call_args.kwargs["channel"], "chrome")

    def test_login_ends_when_browser_page_closes(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            page = Mock()
            page.is_closed.side_effect = [False, True]
            context = Mock(pages=[page])
            with patch("image_upgrader.sources.sync_playwright") as sync, patch(
                "image_upgrader.sources._launch_site_browser", return_value=context
            ):
                open_login("Pixiv", Path(directory))
            page.wait_for_timeout.assert_called_once_with(400)
            context.new_page.assert_not_called()
            context.close.assert_called_once()

    def test_login_can_be_ended_from_app(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            stop = Event()
            stop.set()
            page = Mock()
            page.is_closed.return_value = False
            context = Mock(pages=[page])
            with patch("image_upgrader.sources.sync_playwright"), patch(
                "image_upgrader.sources._launch_site_browser", return_value=context
            ):
                open_login("Pixiv", Path(directory), stop)
            page.wait_for_timeout.assert_not_called()
            context.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
