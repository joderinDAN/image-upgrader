import unittest
import json
from unittest.mock import Mock

from image_upgrader.sources import _extract_pixiv


class PixivExtractionTests(unittest.TestCase):
    def page(self):
        page = Mock(url="https://www.pixiv.net/")
        payload = {
            "error": False,
            "body": [{"urls": {"original": f"https://i.pximg.net/example_p{i}.png"}} for i in range(2)],
        }
        page.evaluate.return_value = {"status": 200, "text": json.dumps(payload)}
        return page

    def test_modern_and_legacy_links_extract_all_pages(self):
        for url in ("https://www.pixiv.net/en/artworks/12345",
                    "https://www.pixiv.net/member_illust.php?mode=medium&illust_id=12345"):
            with self.subTest(url=url):
                page = self.page()
                self.assertEqual(len(_extract_pixiv(page, url)), 2)
                self.assertIn("/illust/12345/pages", page.evaluate.call_args.args[1])
                page.request.get.assert_not_called()

    def test_uses_redirected_work_url(self):
        page = self.page()
        page.url = "https://www.pixiv.net/artworks/12345"
        self.assertEqual(len(_extract_pixiv(page, "https://www.pixiv.net/")), 2)

    def test_homepage_gets_actionable_error(self):
        page = self.page()
        with self.assertRaisesRegex(ValueError, "具体作品网址"):
            _extract_pixiv(page, "https://www.pixiv.net/")
        page.evaluate.assert_not_called()

    def test_site_permission_message_is_preserved(self):
        page = self.page()
        page.evaluate.return_value = {"status": 200, "text": json.dumps({"error": True, "message": "无权访问"})}
        with self.assertRaisesRegex(ValueError, "无权访问"):
            _extract_pixiv(page, "https://www.pixiv.net/artworks/12345")
