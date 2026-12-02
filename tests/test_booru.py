import io
import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import httpx
from PIL import Image

from image_upgrader.batch import BatchRunner, canonical_url, qualified_sources
from image_upgrader.booru import normalize_booru_url
from image_upgrader.core import inspect_picture, import_candidate
from image_upgrader.iqdb import parse_results
from image_upgrader.sources import SourceSessionManager, _extract_booru, _fetch_work_context, metadata_cache_key, platform_for
from test_batch import FakePool, scene

GEL = "https://gelbooru.com/index.php?page=post&s=view&id=456"
YAN = "https://yande.re/post/show/123"
KON = "https://konachan.com/post/show/123"
MD5 = "edb53fee864680944a1d7df36127a665"
GEL_MD5 = f"https://gelbooru.com/index.php?page=post&s=list&md5={MD5}"


class BooruTests(unittest.TestCase):
    def test_gelbooru_metadata_accepts_post_id_and_exact_md5(self):
        requests = []

        def handler(request):
            requests.append(request)
            if request.url.params['s'] == 'tag':
                return httpx.Response(200, json={"tag": [{"name": "some_series", "type": 3},
                    {"name": "blue_sky", "type": 0}, {"name": "some_creator", "type": 1},
                    {"name": "some_character", "type": "4"}, {"name": "uploader", "type": 1}]})
            post = {"id": 456, "image": MD5 + ".png", "owner": "uploader",
                    "tags": "blue_sky some_creator some_character some_series long_hair blue_sky"}
            return httpx.Response(200, json={"post": [post]} if "id" in request.url.params else [post])

        client = httpx.Client(transport=httpx.MockTransport(handler))
        with patch('image_upgrader.gelbooru.httpx.Client', return_value=client), \
                patch('image_upgrader.gelbooru.get_account', return_value={"user_id": "123", "api_key": "test-key"}):
            metadata = SourceSessionManager(Path('unused')).metadata(GEL)
        self.assertEqual([tag.text for tag in metadata.tags],
                         ['blue_sky', 'artist:some_creator', 'character:some_character', 'copyright:some_series', 'long_hair'])
        self.assertEqual(metadata.platform, 'Gelbooru')
        self.assertEqual(requests[0].url.host, 'gelbooru.com')
        self.assertEqual(requests[0].url.params['id'], '456')
        self.assertEqual(requests[0].url.params['api_key'], 'test-key')
        self.assertEqual(requests[1].url.params['api_key'], 'test-key')
        self.assertEqual(requests[1].url.params['names'], 'blue_sky some_creator some_character some_series long_hair')
        with patch('image_upgrader.gelbooru.httpx.Client', return_value=httpx.Client(transport=httpx.MockTransport(handler))), \
                patch('image_upgrader.gelbooru.get_account', return_value={}):
            self.assertEqual(SourceSessionManager(Path('unused')).metadata(GEL_MD5).tags, metadata.tags)
        self.assertEqual(requests[2].url.params['tags'], 'md5:' + MD5)
        self.assertNotEqual(metadata_cache_key(GEL), 'metadata:' + GEL)

    def test_gelbooru_classification_error_does_not_save_flat_tags(self):
        def handler(request):
            if request.url.params['s'] == 'tag':
                return httpx.Response(429, json={'message': 'secret-key'})
            return httpx.Response(200, json={'post': [{'id': 456, 'tags': 'some_creator'}]})

        with patch('image_upgrader.gelbooru.httpx.Client', return_value=httpx.Client(transport=httpx.MockTransport(handler))), \
                patch('image_upgrader.gelbooru.get_account', return_value={'user_id': '123', 'api_key': 'secret-key'}):
            with self.assertRaisesRegex(ValueError, 'HTTP 429') as error:
                SourceSessionManager(Path('unused')).metadata(GEL)
        self.assertNotIn('secret-key', str(error.exception))

    def test_gelbooru_rejects_wrong_post_and_does_not_expose_api_key(self):
        for status, payload, message in [(200, {"post": [{"id": 99, "tags": "wrong"}]}, '唯一匹配'),
                                         (403, {"message": "secret-key"}, 'HTTP 403')]:
            with self.subTest(status=status):
                client = httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status, json=payload)))
                with patch('image_upgrader.gelbooru.httpx.Client', return_value=client), \
                        patch('image_upgrader.gelbooru.get_account', return_value={"user_id": "123", "api_key": "secret-key"}):
                    with self.assertRaisesRegex(ValueError, message) as error:
                        SourceSessionManager(Path('unused')).metadata(GEL)
                self.assertNotIn('secret-key', str(error.exception))

    def test_normalization_preserves_post_parameters_and_md5(self):
        for raw, expected in [
            ("http://www.gelbooru.com/index.php?id=456&s=view&page=post&tags=ignored#x", GEL),
            (GEL_MD5.replace(MD5,MD5.upper()), GEL_MD5),
            (YAN + "/name?tags=ignored", YAN),
            (KON + "?tags=ignored", KON),
            ("https://konachan.net/post/show/123", "https://konachan.net/post/show/123"),
        ]:
            with self.subTest(raw=raw):
                self.assertNotEqual(platform_for(raw),"其他")
                self.assertEqual(canonical_url(raw),expected)

    def test_homepages_searches_and_untrusted_hosts_are_not_work_links(self):
        for url, platform in [("https://gelbooru.com/","Gelbooru"),
                              (GEL.replace("s=view","s=list"),"Gelbooru"),
                              (GEL_MD5.replace(MD5,"bad"),"Gelbooru"),
                              ("https://yande.re/post?tags=test","yande.re"),
                              ("https://evil.example/post/show/123","Konachan"),
                              ("https://user:pass@konachan.com/post/show/123","Konachan")]:
            self.assertIsNone(normalize_booru_url(url,platform))

    def test_moebooru_reads_only_matching_post_original_not_jpeg_or_sample(self):
        for url, platform, host in [(YAN,"yande.re","files.yande.re"),(KON,"Konachan","konachan.com")]:
            with self.subTest(platform=platform):
                page = Mock(url=url)
                original = f"https://{host}/image/original.png"
                page.evaluate.return_value = {"status":200,"text":json.dumps([
                    {"id":999,"file_url":f"https://{host}/wrong.png"},
                    {"id":123,"file_url":original,"jpeg_url":f"https://{host}/jpeg.jpg","sample_url":"sample.jpg"}])}
                self.assertEqual(_extract_booru(page,url,platform),[original])
                self.assertIn("tags=id:123", page.evaluate.call_args.args[1])
                for payload in [[{"id":123,"sample_url":"sample.jpg"}],[],[{"id":999,"file_url":original}]]:
                    page.evaluate.return_value["text"] = json.dumps(payload)
                    with self.assertRaisesRegex(ValueError,"原图"):
                        _extract_booru(page,url,platform)

    def test_moebooru_validation_and_permission_errors_are_preserved(self):
        page = Mock(url=YAN)
        for status, text, reason in [(403,"denied","HTTP 403"),(200,"<html>verify</html>","验证页"),
                                     (200,json.dumps([{"id":123,"file_url":"https://files.yande.re/video.mp4"}]),"静态图片"),
                                     (200,json.dumps([{"id":123,"file_url":"https://evil.example/image.png"}]),"地址无效")]:
            with self.subTest(status=status,text=text):
                page.evaluate.return_value = {"status":status,"text":text}
                with self.assertRaisesRegex(ValueError,reason):
                    _extract_booru(page,YAN,"yande.re")

    def test_gelbooru_md5_redirect_uses_original_image_link(self):
        page = Mock(url=GEL)
        page.locator.return_value.evaluate_all.return_value = ["https://img4.gelbooru.com/images/original.png"]
        self.assertEqual(_extract_booru(page,GEL_MD5,"Gelbooru"),["https://img4.gelbooru.com/images/original.png"])
        page.url = GEL_MD5
        with self.assertRaisesRegex(ValueError,"未定位"):
            _extract_booru(page,GEL_MD5,"Gelbooru")

    def test_gelbooru_missing_or_ambiguous_original_never_uses_display_image(self):
        page = Mock(url=GEL)
        for urls in [[],["https://img4.gelbooru.com/images/a.png","https://img4.gelbooru.com/images/b.png"]]:
            page.locator.return_value.evaluate_all.return_value = urls
            with self.assertRaisesRegex(ValueError,"唯一"):
                _extract_booru(page,GEL,"Gelbooru")

    def test_booru_fetch_uses_native_download_and_decoded_dimensions(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            folder = Path(directory)
            scene((300,200)).save(folder/'local.png')
            picture = inspect_picture(folder/'local.png')
            data = io.BytesIO(); scene((1200,800)).save(data,"PNG")
            context = MagicMock()
            page = context.new_page.return_value
            page.url = GEL
            page.goto.return_value.status = 200
            page.goto.return_value.ok = True
            page.locator.return_value.evaluate_all.return_value = ["https://img4.gelbooru.com/images/original.png"]
            pending = page.expect_download.return_value.__enter__.return_value
            pending.value.save_as.side_effect = lambda filename: Path(filename).write_bytes(data.getvalue())
            result = _fetch_work_context(GEL_MD5,picture,context,folder)
            self.assertEqual(len(result),1)
            self.assertEqual((result[0].platform,result[0].width,result[0].height,result[0].format),("Gelbooru",1200,800,"PNG"))
            self.assertEqual(result[0].source_url,GEL_MD5)
            pending.value.save_as.assert_called_once()

    def test_rejected_work_page_reports_http_status_without_download(self):
        context = Mock()
        context.new_page.return_value.goto.return_value.status = 403
        with patch("image_upgrader.sources._download_browser_original") as download:
            with self.assertRaisesRegex(ValueError,"HTTP 403"):
                _fetch_work_context(GEL,Mock(),context,Path("unused"))
            download.assert_not_called()
        context.new_page.return_value.close.assert_called_once()

    def test_iqdb_batch_continues_from_denied_danbooru_to_gelbooru_md5(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            base = Path(directory); root=base/'images'; root.mkdir()
            scene((1200,800)).save(base/'original.png')
            scene((1200,800)).resize((300,200)).save(root/'local.png')
            html = f'''<table><tr><td><a href="//danbooru.donmai.us/posts/123">image</a>
                       <a href="{GEL_MD5.replace('&','&amp;')}">Gelbooru</a>
                       <tr><td>96% similarity</table>'''
            calls=[]
            class Sessions:
                def __init__(self,*args,**kwargs): pass
                def __enter__(self): return self
                def __exit__(self,*args): pass
                def fetch(self,url,picture,folder,retry):
                    calls.append(url)
                    if platform_for(url)=="Danbooru": raise ValueError("HTTP 403")
                    self_test.assertEqual(url,GEL_MD5)
                    return [replace(import_candidate(base/'original.png',folder,url),platform="Gelbooru")]
            self_test=self
            summary=BatchRunner(root,FakePool([parse_results(html)]),base/'profiles',source_factory=Sessions).run()
            self.assertEqual(summary['counts'],{"已替换":1})
            self.assertEqual(calls,["https://danbooru.donmai.us/posts/123",GEL_MD5])
            self.assertEqual(inspect_picture(root/'local.png').width,1200)


if __name__ == "__main__":
    unittest.main()
