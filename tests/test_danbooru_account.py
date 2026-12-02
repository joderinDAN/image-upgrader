import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from image_upgrader.core import Candidate
from image_upgrader.danbooru import DanbooruClient, get_account, set_account
from image_upgrader.sources import DanbooruTemporarilyUnavailable, SourceSessionManager


class DanbooruAccountTests(unittest.TestCase):
    def client(self, handler):
        real_client = httpx.Client
        def make(**kwargs):
            kwargs.pop("proxy", None)
            return real_client(transport=httpx.MockTransport(handler), **kwargs)
        with patch("image_upgrader.danbooru.httpx.Client", side_effect=make):
            return DanbooruClient({"username": "test-user", "key": "test-secret"}, wait=Mock())

    def test_official_account_uses_original_and_does_not_forward_credentials(self):
        calls = []
        def handler(request):
            calls.append(request)
            if request.url.path == "/profile.json":
                return httpx.Response(200, json={"id": 123})
            return httpx.Response(200, json={"file_url": "https://cdn.donmai.us/original.png",
                                           "large_file_url": "https://cdn.donmai.us/sample.png", "file_ext": "png"})
        client = self.client(handler)
        try:
            with patch("image_upgrader.danbooru.download_candidate", return_value=Candidate("", "", "")) as download:
                client.fetch("1", "https://danbooru.donmai.us/posts/1", Path("folder"))
                client.fetch("2", "https://danbooru.donmai.us/posts/2", Path("folder"))
            self.assertEqual([r.url.path for r in calls], ["/profile.json", "/posts/1.json", "/posts/2.json"])
            self.assertTrue(all("authorization" in r.headers for r in calls))
            self.assertTrue(all(not r.url.query for r in calls))
            self.assertIn("#123", calls[1].headers["user-agent"])
            self.assertEqual(download.call_args.args[0], "https://cdn.donmai.us/original.png")
            self.assertNotIn("Authorization", download.call_args.kwargs["headers"])
            self.assertNotIn("test-secret", str(download.call_args))
        finally:
            client.close()

    def test_refused_auth_does_not_launch_guest_browser_or_retry(self):
        for status in (401, 403, 429):
            with self.subTest(status=status), tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
                client = self.client(lambda request: httpx.Response(status, text="refused"))
                with patch("image_upgrader.sources.get_account", return_value={"username": "user", "key": "secret"}), patch(
                    "image_upgrader.sources.DanbooruClient", return_value=client
                ), patch("image_upgrader.sources._launch_site_browser") as launch:
                    sessions = SourceSessionManager(Path(folder))
                    sessions.playwright = Mock()
                    with self.assertRaises(ValueError) as error:
                        sessions.fetch("https://danbooru.donmai.us/posts/1", Mock(path=Path("local")), retry=True)
                    self.assertNotIn("test-secret", str(error.exception))
                    launch.assert_not_called()
                client.close()

    def test_challenge_and_missing_original_never_use_preview(self):
        cases = [httpx.Response(200, text="<html>challenge</html>"),
                 httpx.Response(200, json={"large_file_url": "https://cdn.donmai.us/sample.png", "file_ext": "png"})]
        for response in cases:
            client = self.client(lambda request: response)
            client.verified = True
            try:
                with patch("image_upgrader.danbooru.download_candidate") as download:
                    with self.assertRaises(ValueError):
                        client.fetch("1", "https://danbooru.donmai.us/posts/1", Path("folder"))
                    download.assert_not_called()
            finally:
                client.close()

    def test_credentials_stay_in_credential_manager(self):
        with patch("image_upgrader.danbooru.keyring.set_password") as save:
            set_account(" test-user ", " test-secret ")
        payload = save.call_args.args[2]
        self.assertEqual(json.loads(payload), {"username": "test-user", "key": "test-secret"})
        with patch("image_upgrader.danbooru.keyring.get_password", return_value=payload):
            self.assertEqual(get_account()["username"], "test-user")

    def test_metadata_503_defers_entire_site_without_waiting(self):
        calls,waits=[],[]
        def handler(request):
            calls.append(request.url.path)
            if request.url.path=='/profile.json':
                return httpx.Response(503,headers={'Retry-After':'180'})
            raise AssertionError('profile not verified')
        client=self.client(handler)
        sessions=SourceSessionManager(Path('unused'),wait=waits.append)
        sessions.danbooru=client
        try:
            with patch('image_upgrader.sources._launch_site_browser') as browser, patch('image_upgrader.sources.time.monotonic', return_value=1000):
                with self.assertRaisesRegex(DanbooruTemporarilyUnavailable,'HTTP 503') as error:
                    sessions.metadata('https://danbooru.donmai.us/posts/9857874')
                with self.assertRaisesRegex(DanbooruTemporarilyUnavailable,'180'):
                    sessions.fetch('https://danbooru.donmai.us/posts/2', Mock(), retry=True)
            self.assertEqual(calls,['/profile.json'])
            self.assertEqual(waits,[])
            self.assertNotIn('test-secret',str(error.exception))
            self.assertNotIn('developer.mozilla.org',str(error.exception))
            browser.assert_not_called()
        finally:client.close()

    def test_metadata_recovers_after_temporary_profile_503(self):
        calls,waits=[],[]
        def handler(request):
            calls.append(request.url.path)
            if request.url.path=='/profile.json':
                return httpx.Response(503) if calls.count('/profile.json')==1 else httpx.Response(200,json={'id':123})
            return httpx.Response(200,json={'tag_string_general':'blue_hair'})
        client=self.client(handler)
        sessions=SourceSessionManager(Path('unused'),wait=waits.append)
        sessions.danbooru=client
        try:
            with patch('image_upgrader.sources.time.monotonic', return_value=1000):
                with self.assertRaises(DanbooruTemporarilyUnavailable):
                    sessions.metadata('https://danbooru.donmai.us/posts/9857874')
            with patch('image_upgrader.sources.time.monotonic', return_value=1120):
                result=sessions.metadata('https://danbooru.donmai.us/posts/9857874')
            self.assertEqual([tag.value for tag in result.tags],['blue_hair'])
            self.assertEqual(waits,[])
            self.assertEqual(calls.count('/profile.json'),2)
        finally:client.close()
