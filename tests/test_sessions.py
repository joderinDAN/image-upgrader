import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

from image_upgrader.core import Candidate, Picture
from image_upgrader.sources import SourceSessionManager, TransientSourceError, _fetch_work_context


class SourceSessionTests(unittest.TestCase):
    def test_session_is_reused_and_only_network_failure_retries(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            picture = Picture(root / "local.png", 100,100,"PNG","fp")
            context = Mock()
            wait = Mock()
            with patch("image_upgrader.sources.sync_playwright"), patch(
                "image_upgrader.sources._launch_site_browser", return_value=context
            ) as launch, patch("image_upgrader.sources._fetch_work_context") as fetch:
                fetch.side_effect = [httpx.ReadTimeout("timeout"),httpx.ReadTimeout("timeout"),[],[]]
                with SourceSessionManager(root,wait) as sessions:
                    sessions.fetch("https://www.pixiv.net/artworks/1",picture,retry=True)
                    sessions.fetch("https://www.pixiv.net/artworks/2",picture,retry=True)
                self.assertEqual(launch.call_count,1)
                self.assertEqual([c.args[0] for c in wait.call_args_list],[2,4])
                context.close.assert_called_once()

    def test_permission_failure_is_not_retried(self):
        root=Path("test-profile")
        with patch("image_upgrader.sources.sync_playwright"), patch(
            "image_upgrader.sources._launch_site_browser"
        ), patch("image_upgrader.sources._fetch_work_context",side_effect=ValueError("HTTP 403")) as fetch:
            # Avoid creating an actual profile directory for this mocked session.
            sessions=SourceSessionManager(root)
            sessions.playwright=Mock()
            with self.assertRaises(ValueError):
                sessions.fetch("https://www.pixiv.net/artworks/1",Mock(path=Path("file")),retry=True)
            self.assertEqual(fetch.call_count,1)

    def test_fetch_preserves_candidate_order_and_closes_work_tab(self):
        picture=Picture(Path("local"),100,100,"PNG","fp")
        context=Mock()
        context.cookies.return_value=[]
        candidates=[Candidate(url,"","Pixiv",local_path=None) for url in ("image-a","image-b")]
        with patch("image_upgrader.sources._extract_pixiv",return_value=["image-a","image-b"]), patch(
            "image_upgrader.sources._download_browser_original",side_effect=candidates
        ),patch("image_upgrader.sources._score",side_effect=[.8,.9]):
            result=_fetch_work_context("https://www.pixiv.net/artworks/1",picture,context,Path("folder"))
        self.assertEqual([c.url for c in result],["image-a","image-b"])
        context.new_page.return_value.close.assert_called_once()

    def test_download_timeout_remains_retryable(self):
        picture=Picture(Path("local"),100,100,"PNG","fp")
        context=Mock()
        context.cookies.return_value=[]
        with patch("image_upgrader.sources._extract_pixiv",return_value=["image-a"]),patch(
            "image_upgrader.sources._download_browser_original",side_effect=httpx.ReadTimeout("timeout")
        ):
            with self.assertRaises(TransientSourceError):
                _fetch_work_context("https://www.pixiv.net/artworks/1",picture,context,Path("folder"))
