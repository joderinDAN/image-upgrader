import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from PIL import Image

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from image_upgrader.core import Candidate
from image_upgrader.gelbooru import gelbooru_post
from image_upgrader.hydrus import HydrusSettings
from image_upgrader.hydrus_ui import HydrusController
from image_upgrader.tags import SourceMetadata, Tag
from image_upgrader.url_import import (FetchedPost, ImportResult, PostRef, danbooru_post,
                                      gelbooru_fetch, import_urls, parse_post_url, split_urls)
from image_upgrader.url_import_ui import UrlImportDialog

SETTINGS = HydrusSettings(service_key="ab" * 32, service_name="my tags")


class FakeHydrus:
    def __init__(self, settings, key):
        self.calls = []
        self.import_status = 1
        self.verified = 0
        self.closed = False

    def verify_target(self):
        self.verified += 1

    def import_file(self, path, expected):
        self.calls.append(("import", Path(path).name, Path(path).is_file(), expected))
        return self.import_status

    def add_tags(self, fingerprint, tags):
        self.calls.append(("tags", fingerprint, list(tags)))

    def update_workflow_tags(self, fingerprint, add, remove):
        self.calls.append(("markers", fingerprint, list(add), list(remove)))

    def associate_urls(self, fingerprint, urls):
        self.calls.append(("urls", fingerprint, list(urls)))

    def close(self):
        self.closed = True


def fetcher_for(tags, name="image"):
    folders = []
    def fetch(ref, folder, wait):
        folders.append(Path(folder))
        path = Path(folder) / "download.download"
        Image.new("RGB", (20, 20), "red").save(path, format="PNG")
        return FetchedPost(ref, tags, "https://cdn.example/image.png", path, name)
    fetch.folders = folders
    return fetch


class UrlParsingTests(unittest.TestCase):
    def test_parse_danbooru_forms(self):
        self.assertEqual(parse_post_url("https://danbooru.donmai.us/posts/123?q=x"),
                         PostRef("Danbooru", "123", "https://danbooru.donmai.us/posts/123"))
        self.assertEqual(parse_post_url("https://danbooru.donmai.us/post/show/456/"),
                         PostRef("Danbooru", "456", "https://danbooru.donmai.us/posts/456"))

    def test_parse_gelbooru_forms(self):
        view = parse_post_url("https://gelbooru.com/index.php?page=post&s=view&id=789")
        self.assertEqual(view.platform, "Gelbooru")
        self.assertEqual(view.post_id, "789")
        md5 = "a" * 32
        digest = parse_post_url(f"https://gelbooru.com/index.php?page=post&s=list&md5={md5}")
        self.assertEqual(digest.post_id, md5)

    def test_rejects_foreign_credentials_and_search(self):
        for value in ("https://example.com/posts/1",
                      "https://user:pass@danbooru.donmai.us/posts/1",
                      "https://gelbooru.com/index.php?page=post&s=list"):
            with self.assertRaises(ValueError):
                parse_post_url(value)

    def test_split_urls_from_text_and_dedupe(self):
        text = ("看图 https://danbooru.donmai.us/posts/1\n"
                "https://gelbooru.com/index.php?page=post&s=view&id=2 "
                "https://danbooru.donmai.us/posts/1\n")
        self.assertEqual(split_urls(text), ["https://danbooru.donmai.us/posts/1",
                                           "https://gelbooru.com/index.php?page=post&s=view&id=2"])


class DanbooruFetchTests(unittest.TestCase):
    def test_account_path_uses_original_and_maps_tags(self):
        payload = {"id": 1, "file_url": "https://cdn.donmai.us/original.png", "file_ext": "png",
                   "tag_string_artist": "alice", "tag_string_character": "hero",
                   "tag_string_copyright": "series", "tag_string_general": "1girl solo"}
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            path = Path(folder) / "x.download"
            Image.new("RGB", (10, 10), "red").save(path, format="PNG")
            client = Mock()
            client.post.return_value = payload
            client.fetch.return_value = [Candidate("", "", "", local_path=path)]
            with patch("image_upgrader.url_import.get_danbooru_account",
                       return_value={"username": "u", "key": "k"}), \
                    patch("image_upgrader.url_import.DanbooruClient", return_value=client):
                fetched = danbooru_post(parse_post_url("https://danbooru.donmai.us/posts/1"), Path(folder))
            client.close.assert_called_once()
        self.assertEqual(fetched.path, path)
        self.assertEqual(fetched.image_name, "hero")
        self.assertEqual([tag.text for tag in fetched.tags],
                         ["artist:alice", "character:hero", "copyright:series", "1girl", "solo"])

    def test_public_path_uses_json_and_no_credentials(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"id": 1, "file_url": "https://cdn.donmai.us/original.png",
                                             "file_ext": "png", "tag_string_general": "solo"})
        real = httpx.Client
        def make(**kwargs):
            kwargs.pop("proxy", None)
            return real(transport=httpx.MockTransport(handler), **kwargs)
        candidate = Candidate("", "", "", local_path=Path.cwd() / "unused.png")
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder, \
                patch("image_upgrader.url_import.get_danbooru_account", return_value=None), \
                patch("image_upgrader.url_import.httpx.Client", side_effect=make), \
                patch("image_upgrader.url_import.download_candidate", return_value=candidate):
            fetched = danbooru_post(parse_post_url("https://danbooru.donmai.us/posts/1"), Path(folder))
        self.assertEqual([request.url.path for request in calls], ["/posts/1.json"])
        self.assertNotIn("authorization", calls[0].headers)
        self.assertEqual([tag.text for tag in fetched.tags], ["solo"])

    def test_public_forbidden_reports_account_hint(self):
        real = httpx.Client
        def make(**kwargs):
            kwargs.pop("proxy", None)
            return real(transport=httpx.MockTransport(lambda request: httpx.Response(403, text="blocked")),
                        **kwargs)
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder, \
                patch("image_upgrader.url_import.get_danbooru_account", return_value=None), \
                patch("image_upgrader.url_import.httpx.Client", side_effect=make):
            with self.assertRaisesRegex(ValueError, "Danbooru 账号"):
                danbooru_post(parse_post_url("https://danbooru.donmai.us/posts/1"), Path(folder))


class GelbooruFetchTests(unittest.TestCase):
    def test_post_and_standard_tags(self):
        post = {"id": "9", "file_url": "https://img.example/original.png", "md5": "b" * 32,
                "image": "b" * 32 + ".png",
                "tags": "1girl solo alice series hero meta_tag rating uploader:bob"}
        tag_records = [
            {"name": "1girl", "type": "0"}, {"name": "solo", "type": "0"},
            {"name": "alice", "type": "1"}, {"name": "series", "type": "3"},
            {"name": "hero", "type": "4"}, {"name": "meta_tag", "type": "5"},
            {"name": "rating", "type": "5"}, {"name": "uploader:bob", "type": "5"},
        ]
        def handler(request):
            if request.url.params.get("s") == "post":
                return httpx.Response(200, json={"post": [post]})
            return httpx.Response(200, json={"tag": tag_records})
        real = httpx.Client
        def make(**kwargs):
            kwargs.pop("proxy", None)
            return real(transport=httpx.MockTransport(handler), **kwargs)
        with patch("image_upgrader.gelbooru.httpx.Client", side_effect=make), \
                patch("image_upgrader.gelbooru.get_account", return_value={}):
            result = gelbooru_post("https://gelbooru.com/index.php?page=post&s=view&id=9")
        self.assertEqual(result.url, "https://gelbooru.com/index.php?page=post&s=view&id=9")
        self.assertEqual(result.file_url, post["file_url"])
        self.assertEqual([tag.text for tag in result.tags],
                         ["1girl", "solo", "artist:alice", "copyright:series", "character:hero"])

    def test_gelbooru_fetch_uses_concrete_view_url(self):
        from image_upgrader.gelbooru import GelbooruPost
        post = GelbooruPost("https://gelbooru.com/index.php?page=post&s=view&id=9",
                            {"id": "9", "file_url": "https://img.example/original.png"},
                            SourceMetadata("https://gelbooru.com/index.php?page=post&s=view&id=9",
                                           "Gelbooru", [Tag("solo")]))
        candidate = Candidate("", "", "", local_path=Path.cwd() / "unused.png")
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder, \
                patch("image_upgrader.url_import.fetch_gelbooru_post", return_value=post), \
                patch("image_upgrader.url_import.download_candidate", return_value=candidate):
            fetched = gelbooru_fetch(PostRef("Gelbooru", "b" * 32,
                                             "https://gelbooru.com/index.php?page=post&s=list&md5=" + "b" * 32),
                                     Path(folder))
        self.assertEqual(fetched.ref.canonical_url, post.url)
        self.assertEqual(fetched.ref.post_id, "9")


class ImportFlowTests(unittest.TestCase):
    def run_import(self, urls, fetcher, status=1, stop=None, callback=None):
        client = FakeHydrus(SETTINGS, "key")
        client.import_status = status
        results = import_urls(urls, SETTINGS, "key", stop=stop, fetcher=fetcher,
                              client_factory=lambda settings, key: client,
                              interval=0, on_result=callback)
        return client, results

    def test_new_and_existing_images_both_append_tags(self):
        for status, expected in ((1, "已导入"), (2, "已存在，已追加标签")):
            fetcher = fetcher_for([Tag("solo"), Tag("alice", "artist")])
            client, results = self.run_import(["https://danbooru.donmai.us/posts/1"], fetcher, status)
            self.assertEqual(results[0].status, expected)
            self.assertEqual(results[0].tag_count, 2)
            self.assertEqual(client.verified, 1)
            self.assertEqual(client.calls[0][0], "import")
            self.assertEqual(client.calls[0][1], "download.png")
            self.assertEqual(client.calls[1], ("tags", results[0].fingerprint, ["solo", "artist:alice"]))
            self.assertEqual(client.calls[2], ("markers", results[0].fingerprint, [],
                                               ["标签:未被标签", "标签:无来源"]))
            self.assertEqual(client.calls[3], ("urls", results[0].fingerprint,
                                               ["https://danbooru.donmai.us/posts/1"]))
            self.assertTrue(client.closed)
            self.assertFalse(fetcher.folders[0].exists())

    def test_no_tags_still_imports_and_associates_url(self):
        fetcher = fetcher_for([])
        client, results = self.run_import(["https://danbooru.donmai.us/posts/1"], fetcher)
        self.assertEqual(results[0].status, "已导入（无标准标签）")
        self.assertFalse([call for call in client.calls if call[0] == "tags"])
        self.assertFalse([call for call in client.calls if call[0] == "markers"])
        self.assertTrue([call for call in client.calls if call[0] == "urls"])

    def test_failure_continues_to_next_url(self):
        good = fetcher_for([Tag("solo")])
        def fetcher(ref, folder, wait):
            if ref.post_id == "1":
                raise ValueError("boom")
            return good(ref, folder, wait)
        client, results = self.run_import(["https://danbooru.donmai.us/posts/1",
                                           "https://danbooru.donmai.us/posts/2"], fetcher)
        self.assertEqual([result.status for result in results], ["失败", "已导入"])
        self.assertIn("boom", results[0].reason)

    def test_stop_prevents_next_url(self):
        stop = threading.Event()
        fetcher = fetcher_for([Tag("solo")])
        def callback(result):
            stop.set()
        client, results = self.run_import(["https://danbooru.donmai.us/posts/1",
                                           "https://danbooru.donmai.us/posts/2"], fetcher,
                                          stop=stop, callback=callback)
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, "已导入")

    def test_invalid_url_reports_without_hydrus_import(self):
        client, results = self.run_import(["https://example.com/thing"], fetcher_for([]))
        self.assertEqual(results[0].status, "无效网址")
        self.assertFalse([call for call in client.calls if call[0] == "import"])


class FakeAction:
    enabled = None

    def setEnabled(self, value):
        self.enabled = value


class StubHydrusController(HydrusController):
    def __init__(self):
        self.hydrus_actions = {key: FakeAction() for key in
                               ('url_import', 'records', 'selected', 'all')}
        self.hydrus_config = SETTINGS

    def current_picture(self):
        return None


class UrlImportUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = UrlImportDialog(SETTINGS, "key")
        self.addCleanup(self.dialog.deleteLater)
        self.addCleanup(self.dialog.close)

    def test_result_appears_in_table(self):
        self.dialog.add_result(ImportResult("https://danbooru.donmai.us/posts/1", "Danbooru",
                                            "1", "hero", 3, "已导入", "", "fp"))
        self.assertEqual(self.dialog.table.rowCount(), 1)
        self.assertEqual(self.dialog.table.item(0, 1).text(), "Danbooru")
        self.assertEqual(self.dialog.table.item(0, 2).text(), "hero")
        self.assertEqual(self.dialog.table.item(0, 4).text(), "已导入")

    def test_url_import_enabled_without_root_but_disabled_while_busy(self):
        stub = StubHydrusController()
        stub.update_hydrus_controls(False, False)
        self.assertTrue(stub.hydrus_actions['url_import'].enabled)
        self.assertFalse(stub.hydrus_actions['records'].enabled)
        self.assertFalse(stub.hydrus_actions['all'].enabled)
        stub.update_hydrus_controls(True, True)
        self.assertFalse(stub.hydrus_actions['url_import'].enabled)

    def test_worker_thread_updates_table(self):
        def fake_import(urls, settings, key, stop=None, progress=None, on_result=None):
            result = ImportResult(urls[0], "Danbooru", "1", "hero", 1, "已导入")
            if on_result:
                on_result(result)
            return [result]
        self.dialog.urls.setPlainText("https://danbooru.donmai.us/posts/1")
        with patch("image_upgrader.url_import_ui.import_urls", side_effect=fake_import):
            self.dialog.start_import()
            deadline = time.time() + 5
            while self.dialog.thread is not None and time.time() < deadline:
                self.app.processEvents()
                time.sleep(0.01)
        self.assertIsNone(self.dialog.thread)
        self.assertEqual(self.dialog.table.rowCount(), 1)
        self.assertEqual(self.dialog.table.item(0, 4).text(), "已导入")


if __name__ == "__main__":
    unittest.main()
