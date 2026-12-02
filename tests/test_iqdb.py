import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
from PIL import Image

from image_upgrader.batch import BatchControl, BatchHalt, BatchRunner, qualified_sources
from image_upgrader.batch_store import BatchStore
from image_upgrader.core import fingerprint, import_candidate, inspect_picture
from image_upgrader.iqdb import IQDBClient, parse_results, upload_bytes
from image_upgrader.saucenao import SauceNAOKeyPool, SearchOutcome
from image_upgrader.search_router import SearchRouter
from image_upgrader.sources import SearchResult, display_sources
from image_upgrader.tag_store import TagStore, sidecar
from image_upgrader.tagger import TagRunner
from image_upgrader.tags import SourceMetadata, Tag
from test_batch import scene

REAL_CLIENT = httpx.Client
D = "https://danbooru.donmai.us/posts/123"
RESULT = '''<html><div class="pages"><div><table>
<tr><th>Best match</th></tr><tr><td class="image"><a href="//danbooru.donmai.us/post/show/123"><img src="/danbooru/thumb.jpg"></a></td></tr>
<tr><td>Danbooru <a href="//gelbooru.com/index.php?page=post&amp;s=view&amp;id=456">Gelbooru</a></td></tr>
<tr><td>1200x800 [Safe]</td></tr><tr><td>95.5% similarity</td></tr></table></div></div></html>'''


class IQDBTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        self.path = self.base / "image.webp"
        Image.new("RGBA", (900,600), (0,0,0,0)).save(self.path)
        self.now = [1000.0]
        self.calls, self.waits = [], []

    def tearDown(self):
        self.temp.cleanup()

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now[0] += seconds

    def client(self, handler):
        def respond(request):
            self.calls.append(request)
            return handler(request)
        return patch("image_upgrader.iqdb.httpx.Client", side_effect=lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(respond)))

    def test_parse_multiple_links_similarity_and_engine(self):
        result = parse_results(RESULT)
        self.assertEqual(result.status, "results")
        self.assertEqual(result.engine, "IQDB")
        self.assertEqual(result.results[0].similarity, 95.5)
        self.assertEqual(len(result.results[0].urls), 2)
        gelbooru = "https://gelbooru.com/index.php?page=post&s=view&id=456"
        self.assertEqual(qualified_sources(result.results), [(D,95.5), (gelbooru,95.5)])
        self.assertEqual(display_sources(result.results)[0].engine, "IQDB")
        for similarity, expected in [(79.9, []), (80, [(D,80), (gelbooru,80)])]:
            parsed = parse_results(RESULT.replace("95.5%", f"{similarity}%"))
            self.assertEqual(qualified_sources(parsed.results), expected)

    def test_nested_layout_tables_do_not_mix_links_and_scores(self):
        other = RESULT.replace("123", "124").replace("456", "457").replace("95.5%", "79.9%")
        out = parse_results("<table><tr><td>" + RESULT + "</td><td>" + other + "</td></tr></table>")
        self.assertEqual([r.similarity for r in out.results], [95.5,79.9])
        self.assertEqual(qualified_sources(out.results), [(D,95.5), ("https://gelbooru.com/index.php?page=post&s=view&id=456",95.5)])

    def test_legacy_aliases_are_deduplicated_before_first_five_limit(self):
        duplicate = RESULT.replace("//danbooru.donmai.us/post/show/123", "http://danbooru.donmai.us/posts/123?x=1")
        second = RESULT.replace("123", "124").replace("456", "457")
        out = parse_results(RESULT + duplicate * 5 + second)
        self.assertEqual(len(out.results), 2)
        self.assertEqual(out.results[0].url, D)
        self.assertEqual(out.results[1].url, D.replace("123", "124"))

    def test_html4_omitted_tags_and_md5_alternate_remain_usable(self):
        md5 = "c0096055bac2e8f2db91f79acfbf8f40"
        html = f'''<table><tr><td><a href="//yande.re/post/show/12"><img src="/thumb.jpg"></a>
        <tr><td><a href="//gelbooru.com/index.php?page=post&amp;s=list&amp;md5={md5}">Gelbooru</a>
        <tr><td>80% similarity</table>'''
        out = parse_results(html)
        self.assertEqual(qualified_sources(out.results), [("https://yande.re/post/show/12",80),
                         (f"https://gelbooru.com/index.php?page=post&s=list&md5={md5}",80)])

    def test_unsupported_low_score_and_upload_error_have_specific_reasons(self):
        weak = parse_results(RESULT.replace("95.5%", "49%"))
        self.assertIn("49%",weak.message)
        self.assertIn("80%",weak.message)
        unsupported = parse_results(RESULT.replace("danbooru.donmai.us/post/show", "zerochan.net").replace("gelbooru.com", "example.org"))
        self.assertIn("暂不支持",unsupported.message)
        self.assertEqual(parse_results("<p>Error: Unsupported image format</p>").status,"error")

    def test_old_iqdb_cache_is_refreshed_but_new_cache_is_reused(self):
        from dataclasses import asdict
        from image_upgrader.iqdb import PARSER_REVISION
        root = self.base / "cached"; root.mkdir()
        picture = inspect_picture(self.path)
        pool = Mock()
        pool.search.return_value = parse_results(RESULT)
        runner = BatchRunner(root,pool,self.base/'profiles')
        runner.store = BatchStore(root)
        try:
            runner.store.cache_put(picture.fingerprint,"query",asdict(parse_results(RESULT)))
            self.assertEqual(runner._query(picture).engine,"IQDB")
            pool.search.assert_called_once()
            self.assertEqual(runner.store.cache_get(picture.fingerprint,"query")["iqdb_parser_revision"],PARSER_REVISION)
            runner._query(picture)
            self.assertEqual(pool.search.call_count,1)
        finally:
            runner.store.close()

    def test_no_match_challenge_and_layout_error_are_distinct(self):
        self.assertEqual(parse_results("<div>No relevant matches</div>").status, "not_found")
        self.assertEqual(parse_results("<html>Verify you are human</html>").status, "blocked")
        self.assertEqual(parse_results("<html>unrecognized layout</html>").status, "blocked")
        self.assertEqual(parse_results("<p>Too many queries</p>").status, "limited")
        self.assertEqual(parse_results(RESULT.replace("95.5%", "900%" )).status, "blocked")

    def test_queue_page_and_server_error_are_not_no_match_or_validation(self):
        self.assertEqual(parse_results("<script>queue('12','0');</script>").status,"retry")
        error = parse_results("<p class='err'>Can't read image: invalid header</p>")
        self.assertEqual(error.status,"error")
        self.assertIn("invalid header",error.message)
        self.assertEqual(parse_results("<script>var message='unsupported image';</script>").status,"blocked")
        self.assertEqual(parse_results("<style>.captcha{display:none}</style>"+RESULT).status,"results")

    def test_incomplete_queue_retries_with_spacing_and_stops_after_three(self):
        iqdb = IQDBClient(clock=lambda: self.now[0])
        posts = [0]
        def handler(request):
            if request.method == "GET": return httpx.Response(200,text="<form></form>")
            posts[0] += 1
            return httpx.Response(200,text="<script>queue('12','0');</script>" if posts[0] == 1 else RESULT)
        with self.client(handler):
            self.assertEqual(iqdb.search(self.path,wait=self.wait).status,"results")
        self.assertEqual(posts[0],2)
        self.assertEqual(sum(self.waits),60)
        with self.client(lambda request: httpx.Response(200,text="<p>Server is busy. Try again later.</p>")):
            out = iqdb.search(self.path,wait=self.wait)
        self.assertEqual(out.status,"error")
        self.assertIn("3次",out.message)

    def test_upload_is_supported_thumbnail_and_preserves_original(self):
        before = fingerprint(self.path)
        data = upload_bytes(self.path)
        with Image.open(io.BytesIO(data)) as image:
            self.assertEqual(image.format, "JPEG")
            self.assertLessEqual(max(image.size), 512)
            self.assertTrue(all(value > 250 for value in image.getpixel((0,0))))
            self.assertFalse(image.getexif())
        self.assertEqual(fingerprint(self.path), before)

    def test_upload_exif_direction(self):
        exif = Image.Exif()
        exif[274] = 6
        path = self.base / "oriented.jpg"
        Image.new("RGB", (600,900), "blue").save(path, exif=exif)
        with Image.open(io.BytesIO(upload_bytes(path))) as image:
            self.assertGreater(image.width, image.height)

    def test_live_protocol_shape_interval_and_no_saucenao_credentials(self):
        iqdb = IQDBClient(clock=lambda: self.now[0])
        def handler(request):
            self.assertNotIn("authorization", request.headers)
            if request.method == "GET":
                return httpx.Response(200, text='<form method="post"><input name="file"></form>')
            self.assertIn(b'filename="query.jpg"', request.content)
            self.assertNotIn(b'api_key', request.content)
            return httpx.Response(200, text=RESULT)
        with self.client(handler):
            self.assertEqual(iqdb.search(self.path, wait=self.wait).engine, "IQDB")
            iqdb.search(self.path, wait=self.wait)
        self.assertEqual([r.method for r in self.calls], ["GET","POST","GET","POST"])
        self.assertEqual([seconds for seconds in self.waits if seconds], [60])

    def test_429_cooldown_retry_after_and_challenge_no_blind_retry(self):
        iqdb = IQDBClient(clock=lambda: self.now[0])
        with self.client(lambda request: httpx.Response(429, headers={"Retry-After":"120"})):
            self.assertEqual(iqdb.search(self.path, wait=self.wait).status, "limited")
            self.assertEqual(iqdb.availability(), ("short",120))
            self.assertEqual(iqdb.search(self.path, wait=self.wait).status, "limited")
        self.assertEqual(len(self.calls),1)
        self.now[0] += 121
        with self.client(lambda request: httpx.Response(200, text="Verify you are human")):
            self.assertEqual(iqdb.search(self.path, wait=self.wait).status, "blocked")
        self.assertEqual(len(self.calls),2)

    def test_transient_retry_is_bounded_and_wait_is_interruptible(self):
        iqdb = IQDBClient(clock=lambda: self.now[0])
        with self.client(lambda request: httpx.Response(503)):
            self.assertEqual(iqdb.search(self.path, wait=self.wait).status, "error")
        self.assertEqual(len(self.calls),3)
        self.assertIn(2,self.waits)
        self.assertIn(4,self.waits)
        control = BatchControl()
        control.request("stopped")
        with self.assertRaises(BatchHalt):
            iqdb.search(self.path, wait=control.wait)

    def pool(self):
        return SauceNAOKeyPool(["key-a","key-b"], clock=lambda: self.now[0])

    def exhaust(self, pool):
        for state in pool.states:
            state.daily_exhausted, state.cooldown_kind = True, "long"
            state.blocked_until = self.now[0] + 86400

    def test_router_only_all_daily_and_returns_to_saucenao_after_reset(self):
        pool = self.pool()
        self.exhaust(pool)
        iqdb = Mock()
        iqdb.search.return_value = parse_results(RESULT)
        router = SearchRouter(pool, iqdb)
        with patch.object(pool, "search") as sauce:
            self.assertEqual(router.search(self.path).engine, "IQDB")
            sauce.assert_not_called()
            self.now[0] += 86401
            sauce.return_value = SearchOutcome([],"", "not_found")
            self.assertEqual(router.search(self.path).engine, "SauceNAO")
            sauce.assert_called_once()

    def test_daily_plus_short_ready_invalid_or_unknown_never_false_switch(self):
        for kind in ("short", "ready", "invalid", "unknown"):
            with self.subTest(kind=kind):
                pool = self.pool()
                self.exhaust(pool)
                second = pool.states[1]
                if kind == "short":
                    second.daily_exhausted, second.cooldown_kind = False, "short"
                    second.blocked_until = self.now[0] + 30
                    self.assertEqual(pool.availability(), ("short",30))
                elif kind == "ready":
                    second.blocked_until = 0
                elif kind == "invalid":
                    for state in pool.states:
                        state.disabled = True
                else:
                    second.daily_exhausted = False
                iqdb = Mock()
                router = SearchRouter(pool, iqdb)
                with patch.object(pool, "search", return_value=SearchOutcome([],status="limited")):
                    self.assertEqual(router.search(self.path).engine,"SauceNAO")
                iqdb.search.assert_not_called()

    def test_last_success_is_kept_and_actual_daily_limit_switches_same_picture(self):
        pool = self.pool()
        iqdb = Mock()
        iqdb.search.return_value = parse_results(RESULT)
        router = SearchRouter(pool, iqdb)
        def limited(*args, **kwargs):
            self.exhaust(pool)
            return SearchOutcome([],status="limited")
        with patch.object(pool,"search",side_effect=limited):
            self.assertEqual(router.search(self.path).engine,"IQDB")
        self.assertEqual(iqdb.search.call_count,1)
        pool = self.pool()
        router = SearchRouter(pool, iqdb)
        def success(*args, **kwargs):
            self.exhaust(pool)
            return SearchOutcome([SearchResult(D,"Danbooru",95)])
        with patch.object(pool,"search",side_effect=success):
            self.assertEqual(router.search(self.path).engine,"SauceNAO")
        self.assertEqual(iqdb.search.call_count,1)

    def test_unknown_24h_retry_after_and_auth_failure_are_not_daily_evidence(self):
        pool = self.pool()
        pool._cooldown(pool.states[0], httpx.Response(429,headers={"Retry-After":"86400"}), "slow down")
        self.assertFalse(pool.states[0].daily_exhausted)
        def auth(request):
            return httpx.Response(401,json={"header":{"status":-1,"message":"invalid api key","long_remaining":0,"short_remaining":0}})
        with patch("image_upgrader.saucenao.httpx.Client",side_effect=lambda **kwargs: REAL_CLIENT(transport=httpx.MockTransport(auth))):
            pool.states[0].blocked_until = 0
            self.assertEqual(pool.search(self.path).status,"error")
        self.assertFalse(pool.daily_fallback_ready())

    def sessions(self):
        owner=self
        class Sessions:
            def __init__(self,*args,**kwargs): pass
            def __enter__(self): return self
            def __exit__(self,*args): pass
            def fetch(self,url,picture,folder,retry):
                return [replace(import_candidate(owner.base/'large.png',folder,url),platform="Danbooru")]
            def metadata(self,url):
                return SourceMetadata(url,"Danbooru",[Tag("blue_sky")])
        return Sessions

    def test_fallback_upgrade_tags_cache_and_report_preserve_engine(self):
        root = self.base / "images"
        root.mkdir()
        scene((600,400)).save(self.base/'large.png')
        scene((600,400)).resize((150,100)).save(root/'local.png')
        pool=self.pool(); self.exhaust(pool)
        iqdb=Mock(); iqdb.search.return_value=parse_results(RESULT)
        router=SearchRouter(pool,iqdb)
        summary=BatchRunner(root,router,self.base/'profiles',source_factory=self.sessions()).run()
        self.assertEqual(summary["counts"],{"已替换":1})
        self.assertIn("IQDB",Path(summary["report"]).read_text(encoding="utf-8-sig"))
        # Tag an already upgraded image using the same provider policy.
        summary=TagRunner(root,router,self.base/'profiles',source_factory=self.sessions()).run()
        self.assertEqual(summary["counts"],{"已保存":1})
        self.assertTrue(sidecar(root/'local.png').exists())
        store=TagStore(root)
        try:
            self.assertEqual(store.result(root/'local.png').search_engine,"IQDB")
            cached=store.cache_get(inspect_picture(root/'local.png').fingerprint,"query")
            self.assertEqual(cached["engine"],"IQDB")
        finally:
            store.close()

    def test_iqdb_challenge_pauses_batch_without_no_source_or_replacement(self):
        root=self.base/'images'; root.mkdir()
        Image.new('RGB',(100,100),'red').save(root/'local.png')
        pool=self.pool(); self.exhaust(pool)
        iqdb=Mock(); iqdb.search.return_value=SearchOutcome([],"网站验证", "blocked", "IQDB")
        summary=TagRunner(root,SearchRouter(pool,iqdb),self.base/'profiles',source_factory=self.sessions()).run()
        self.assertEqual(summary["status"],"paused")
        self.assertEqual(summary["counts"],{"访问暂停":1})
        self.assertFalse(sidecar(root/'local.png').exists())

    def test_manual_query_wait_can_be_cancelled(self):
        from image_upgrader.app import search_job
        pool=Mock()
        pool.search.side_effect=lambda *args,**kwargs: kwargs['wait'](60)
        with self.assertRaisesRegex(RuntimeError,"中断"):
            search_job(Mock(path=self.path),pool,[True],lambda message:None)

    def test_manual_iqdb_uses_separate_cache_from_saucenao(self):
        from image_upgrader.app import search_job
        from image_upgrader.efficiency import SharedCache, shared_root

        picture = inspect_picture(self.path)
        profiles = self.base / 'profiles'
        cache = SharedCache(shared_root(profiles))
        try:
            cache.put(picture.fingerprint, 'query', {'status': 'not_found', 'results': [],
                                                     'message': 'SauceNAO cache', 'engine': 'SauceNAO'})
        finally:
            cache.close()
        iqdb = IQDBClient()
        with patch('image_upgrader.app.PROFILES', profiles), patch.object(iqdb, 'search', return_value=SearchOutcome(
                [], 'IQDB result', 'not_found', 'IQDB')) as lookup:
            self.assertEqual(search_job(picture, iqdb, [False], lambda _: None).engine, 'IQDB')
            self.assertEqual(search_job(picture, iqdb, [False], lambda _: None).message, 'IQDB result')
            lookup.assert_called_once()
            self.assertEqual(search_job(picture, self.pool(), [False], lambda _: None).message, 'SauceNAO cache')
