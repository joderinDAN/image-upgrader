import json
import io
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch
from pathlib import Path
from threading import Event
from PIL import Image

from image_upgrader.sources import LOGIN_URLS, _download_danbooru_original, _extract_danbooru, open_login, platform_for


class DanbooruTests(unittest.TestCase):
    def test_original_url_is_used_instead_of_preview(self):
        page = Mock(url="https://danbooru.donmai.us/posts/123")
        page.locator.return_value.first.count.return_value = 0
        page.evaluate.return_value = {"status": 200, "text": json.dumps({
            "file_url": "https://cdn.donmai.us/original.png", "file_ext": "png",
            "large_file_url": "https://cdn.donmai.us/sample.jpg",
        })}
        self.assertEqual(platform_for(page.url), "Danbooru")
        self.assertEqual(_extract_danbooru(page, page.url), ["https://cdn.donmai.us/original.png"])
        self.assertEqual(page.evaluate.call_args.args[1], "/posts/123.json")

    def test_view_original_is_clicked_before_returning_download_url(self):
        page = Mock(url="https://danbooru.donmai.us/posts/123")
        page.evaluate.return_value = {"status": 200, "text": json.dumps({
            "file_url": "https://cdn.donmai.us/original.png", "file_ext": "png",
            "large_file_url": "https://cdn.donmai.us/sample.jpg",
        })}
        link = page.locator.return_value.first
        link.count.return_value = 1
        link.get_attribute.return_value = "https://cdn.donmai.us/tagged-original.png"
        self.assertEqual(_extract_danbooru(page, page.url), ["https://cdn.donmai.us/tagged-original.png"])
        page.locator.assert_called_once_with("a.image-view-original-link:visible")
        link.click.assert_called_once_with(timeout=10000)

    def test_broken_original_link_does_not_return_preview(self):
        page = Mock(url="https://danbooru.donmai.us/posts/123")
        page.evaluate.return_value = {"status": 200, "text": json.dumps({"file_url": "original.png", "file_ext": "png"})}
        link = page.locator.return_value.first
        link.count.return_value = 1
        link.get_attribute.return_value = "#"
        with self.assertRaisesRegex(ValueError, "View original"):
            _extract_danbooru(page, page.url)
        link.click.assert_not_called()

    def test_missing_permission_does_not_use_preview(self):
        page = Mock(url="https://danbooru.donmai.us/posts/123")
        page.evaluate.return_value = {"status": 200, "text": json.dumps({"preview_file_url": "preview.jpg"})}
        with self.assertRaisesRegex(ValueError, "权限"):
            _extract_danbooru(page, page.url)

    def test_video_is_rejected(self):
        page = Mock(url="https://danbooru.donmai.us/posts/123")
        page.evaluate.return_value = {"status": 200, "text": json.dumps({"file_url": "https://cdn.donmai.us/video.mp4", "file_ext": "mp4"})}
        with self.assertRaisesRegex(ValueError, "静态图片"):
            _extract_danbooru(page, page.url)

    def test_login_uses_danbooru_session_page(self):
        stop = Event()
        stop.set()
        page = Mock()
        context = Mock(pages=[page])
        with patch("image_upgrader.sources.sync_playwright"), patch(
            "image_upgrader.sources._launch_site_browser", return_value=context
        ):
            open_login("Danbooru", Path("unused"), stop)
        page.goto.assert_called_once_with(LOGIN_URLS["Danbooru"], wait_until="domcontentloaded", timeout=30000)

    def test_original_download_uses_browser_and_actual_decoded_size(self):
        data = io.BytesIO()
        Image.new("RGB", (1200, 800)).save(data, "PNG")
        context = MagicMock()
        response = context.new_page.return_value.goto.return_value
        response.ok = True
        pending = context.new_page.return_value.expect_download.return_value.__enter__.return_value
        pending.value.save_as.side_effect = lambda filename: Path(filename).write_bytes(data.getvalue())
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            candidate = _download_danbooru_original(context, "https://cdn.donmai.us/original.png",
                                                   "https://danbooru.donmai.us/posts/123", Path(directory))
            self.assertEqual((candidate.width, candidate.height, candidate.format), (1200, 800, "PNG"))
            context.new_page.return_value.goto.assert_called_once_with(
                "https://cdn.donmai.us/original.png", referer="https://danbooru.donmai.us/posts/123",
                wait_until="load", timeout=8000)
            response.body.assert_not_called()
            pending.value.save_as.assert_called_once()
            candidate.local_path.unlink()
        context.new_page.return_value.close.assert_called_once()

    def test_browser_download_rejects_permission_error_and_closes_tab(self):
        context = Mock()
        context.new_page.return_value.goto.return_value.ok = False
        context.new_page.return_value.goto.return_value.status = 403
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with self.assertRaisesRegex(ValueError, "403"):
                _download_danbooru_original(context, "https://cdn.donmai.us/original.png",
                                           "https://danbooru.donmai.us/posts/123", Path(directory))
            self.assertEqual(list(Path(directory).iterdir()), [])
        context.new_page.return_value.close.assert_called_once()
