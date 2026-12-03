import os
import stat
import tempfile
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

from image_upgrader.batch import BatchControl, BatchOptions, BatchRunner
from image_upgrader.batch_store import BatchItemResult, BatchStore
from image_upgrader.core import fingerprint, import_candidate, inspect_picture
from image_upgrader.matching import CandidateAssessment
from image_upgrader.saucenao import SearchOutcome
from image_upgrader.sources import SearchResult, SourceSessionManager, platform_for
from image_upgrader.tag_store import TagStore, read_lines, sidecar
from image_upgrader.tagger import TagRunner
from image_upgrader.tags import Tag, TagResult, SourceMetadata, danbooru_metadata
from test_batch import scene, FakePool

D = "https://danbooru.donmai.us/posts/1"
P = "https://www.pixiv.net/artworks/123"
G = "https://gelbooru.com/index.php?page=post&s=view&id=456"


class Crash(BaseException):
    pass


class TagTests(unittest.TestCase):
    def setUp(self):
        self.profile_temp=tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.profile_temp.cleanup)
        profiles_patch=patch('image_upgrader.app.PROFILES',Path(self.profile_temp.name)/'profiles')
        profiles_patch.start();self.addCleanup(profiles_patch.stop)
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        self.root = self.base / "images"
        self.assets = self.base / "assets"
        self.root.mkdir()
        self.assets.mkdir()
        scene((600,400)).save(self.assets / "large.png")
        scene((600,400)).resize((150,100)).save(self.root / "local.png")
        self.calls, self.meta_calls = [], []

    def tearDown(self):
        self.temp.cleanup()

    def outcome(self, score=80, urls=(D, G)):
        return SearchOutcome([SearchResult(urls[0], "Danbooru", score, urls=urls)])

    def factory(self, mapping=None, metadata=None, on_metadata=None):
        owner = self
        mapping = mapping or {D: [self.assets / "large.png"], G: [self.assets / "large.png"]}
        class Sessions:
            def __init__(self, *args, **kwargs):
                pass
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def fetch(self, url, local, folder, retry):
                owner.calls.append(url)
                return [replace(import_candidate(path, folder, url), platform=platform_for(url)) for path in mapping[url]]
            def metadata(self, url):
                owner.meta_calls.append(url)
                if on_metadata:
                    on_metadata()
                value = (metadata or {}).get(url, SourceMetadata(url, platform_for(url), [Tag("some_artist", "artist"), Tag("blue_sky")]))
                if isinstance(value, Exception):
                    raise value
                return value
        return Sessions

    def run_tags(self, pool=None, **kwargs):
        return TagRunner(self.root, pool or FakePool([self.outcome()]), self.base / "profiles",
                         source_factory=kwargs.pop("source_factory", self.factory()), **kwargs).run()

    def test_categories_original_language_and_excluded_metadata(self):
        data = danbooru_metadata(D, {"tag_string_artist": "real_artist", "tag_string_character": "character_a",
                                    "tag_string_copyright": "series_a", "tag_string_general": "blue_sky long_hair",
                                    "tag_string_meta": "highres", "rating": "g", "uploader_name": "not_artist"})
        self.assertEqual([t.text for t in data.tags], ["artist:real_artist", "character:character_a", "copyright:series_a", "blue_sky", "long_hair"])

    def test_pixiv_tags_are_rejected_even_with_matching_cached_candidates(self):
        picture = inspect_picture(self.root / 'local.png')
        store = TagStore(self.root)
        candidate = replace(import_candidate(self.assets / 'large.png', self.root, P), platform='Pixiv', similarity=95)
        store.cache_put(picture.fingerprint, 'candidates', {'candidates': [candidate], 'done': [P], 'errors': []})
        store.cache_put('metadata:' + P, 'tags', {'source_url': P, 'platform': 'Pixiv', 'tags': [{'value': 'old_pixiv_tag'}]})
        store.close()
        summary = self.run_tags(FakePool([self.outcome(95, (P,))]))
        self.assertEqual(summary['counts'], {'待人工': 1})
        self.assertEqual(self.calls, [])
        self.assertEqual(self.meta_calls, [])
        self.assertFalse(sidecar(picture.path).exists())
        with self.assertRaisesRegex(ValueError, '不支持获取标签'):
            SourceSessionManager(self.base / 'profiles').metadata(P)

    def test_80_boundary_duplicates_and_independent_image_progress(self):
        first = self.run_tags(FakePool([self.outcome(79.9)]))
        self.assertEqual(first["counts"], {"待人工": 1})
        self.assertEqual(self.calls, [])
        duplicate = self.root / "duplicate.png"
        duplicate.write_bytes((self.root / "local.png").read_bytes())
        pool = FakePool([self.outcome(80)])
        second = self.run_tags(pool, retry="manual")
        self.assertEqual(second["counts"], {"已保存": 1})
        third = self.run_tags(FakePool([]))
        self.assertEqual(third["counts"], {"已保存": 1})
        self.assertEqual(pool.calls, 1)
        self.assertEqual(read_lines(sidecar(duplicate)), ["artist:some_artist", "blue_sky"])
        store = TagStore(self.root)
        try:
            self.assertIsNone(store.get(self.root / "local.png"))
            self.assertTrue(store.needs_processing(inspect_picture(self.root / "local.png")))
        finally:
            store.close()

    def test_same_resolution_still_checks_content(self):
        (self.assets / "same.png").write_bytes((self.root / "local.png").read_bytes())
        summary = self.run_tags(source_factory=self.factory({D: [self.assets / "same.png"], G: [self.assets / "same.png"]}))
        self.assertEqual(summary["counts"], {"已保存": 1})
        Image.new("RGB", (150,100), "black").save(self.assets / "same.png")
        summary = self.run_tags(refresh=True, source_factory=self.factory({D: [self.assets / "same.png"], G: [self.assets / "same.png"]}))
        self.assertEqual(summary["counts"], {"待人工": 1})

    def test_danbooru_priority_gelbooru_fallback_and_multiple_candidates(self):
        Image.new("RGB", (600,400), "black").save(self.assets / "other.png")
        metadata = {D: SourceMetadata(D, "Danbooru", []), G: SourceMetadata(G, "Gelbooru", [Tag("some_character", "character")])}
        summary = self.run_tags(source_factory=self.factory({D: [self.assets / "large.png"],
                                                            G: [self.assets / "other.png", self.assets / "large.png"]}, metadata))
        self.assertEqual(summary["counts"], {"已保存": 1})
        self.assertEqual(self.meta_calls, [D, G])
        self.assertEqual(read_lines(sidecar(self.root / "local.png")), ["character:some_character"])

    def test_matching_group_ambiguity_requires_review(self):
        good = CandidateAssessment(0,0,0,0,True)
        bad = CandidateAssessment(5,5,0,.04,False)
        with patch("image_upgrader.local_pipeline.LocalPipeline.assess", side_effect=[good,good,bad]):
            summary = self.run_tags()
        self.assertEqual(summary["counts"], {"待人工": 1})
        self.assertFalse(sidecar(self.root / "local.png").exists())

    def test_danbooru_503_falls_back_to_matched_gelbooru_before_pixiv(self):
        metadata = {D: ValueError("Danbooru HTTP 503"), G: SourceMetadata(G, "Gelbooru", [Tag("gelbooru_tag")])}
        factory = self.factory({url: [self.assets / 'large.png'] for url in (P, D, G)}, metadata)
        summary = self.run_tags(FakePool([self.outcome(95, (P, G, D))]), source_factory=factory)
        self.assertEqual(summary['counts'], {'已保存': 1})
        self.assertEqual(self.meta_calls, [D, G])
        self.assertEqual(read_lines(sidecar(self.root / 'local.png')), ['gelbooru_tag'])

    def test_merge_backup_manual_removals_survive_refresh(self):
        picture = inspect_picture(self.root / "local.png")
        txt = sidecar(picture.path)
        txt.write_text("my_tag\nblue_sky\n", encoding="utf-8")
        self.run_tags()
        store = TagStore(self.root)
        try:
            self.assertEqual(read_lines(txt), ["my_tag", "blue_sky", "artist:some_artist"])
            result = store.result(picture.path)
            store.write_tags(result, manual_lines=["my_tag", "artist:some_artist", "custom"])
            backups = list((self.root / ".image_upgrader_backups" / "tags").rglob("previous.txt"))
            self.assertTrue(backups)
        finally:
            store.close()
        self.run_tags(refresh=True)
        self.assertEqual(read_lines(txt), ["my_tag", "artist:some_artist", "custom"])

    def test_invalid_encoding_readonly_and_changed_image_preserve_files(self):
        picture = inspect_picture(self.root / "local.png")
        txt = sidecar(picture.path)
        store = TagStore(self.root)
        try:
            txt.write_bytes(b"\xff\xfe\x00\x00")
            with self.assertRaisesRegex(ValueError, "UTF-8"):
                store.write_tags(TagResult(picture, tags=[Tag("x")]))
            self.assertEqual(txt.read_bytes(), b"\xff\xfe\x00\x00")
            txt.write_text("keep", encoding="utf-8")
            txt.chmod(stat.S_IREAD)
            try:
                with self.assertRaisesRegex(ValueError, "只读"):
                    store.write_tags(TagResult(picture, tags=[Tag("x")]))
            finally:
                txt.chmod(stat.S_IWRITE | stat.S_IREAD)
            Image.new("RGB", (150,100), "red").save(picture.path)
            with self.assertRaisesRegex(ValueError, "图片"):
                store.write_tags(TagResult(picture, tags=[Tag("x")]))
            self.assertEqual(txt.read_text(), "keep")
        finally:
            store.close()

    def test_concurrent_sidecar_edit_is_not_overwritten(self):
        picture = inspect_picture(self.root / "local.png")
        txt = sidecar(picture.path)
        txt.write_text("before", encoding="utf-8")
        store = TagStore(self.root)
        try:
            def hook(phase):
                if phase == "backed_up":
                    txt.write_text("external", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "修改"):
                store.write_tags(TagResult(picture, tags=[Tag("new")]), hook=hook)
            self.assertEqual(txt.read_text(), "external")
        finally:
            store.close()

    def test_sidecar_journal_recovers_before_and_after_install(self):
        for phase in ("prepared", "installed"):
            with self.subTest(phase=phase):
                picture = inspect_picture(self.root / "local.png")
                store = TagStore(self.root)
                try:
                    def hook(current):
                        if current == phase:
                            raise Crash()
                    with self.assertRaises(Crash):
                        store.write_tags(TagResult(picture, tags=[Tag(phase)]), hook=hook)
                finally:
                    store.close()
                store = TagStore(self.root)
                try:
                    self.assertEqual(store.recover_tags(), [])
                    self.assertEqual(store.result(picture.path).status, "已保存")
                    self.assertIn(phase, read_lines(sidecar(picture.path)))
                finally:
                    store.close()

    def test_pause_resume_reuses_query_downloads_and_metadata(self):
        control = BatchControl()
        factory = self.factory(on_metadata=lambda: control.request())
        pool = FakePool([self.outcome()])
        first = self.run_tags(pool, control=control, source_factory=factory)
        self.assertEqual(first["status"], "paused")
        second = self.run_tags(pool, batch_id=first["batch_id"])
        self.assertEqual(second["counts"], {"已保存": 1})
        self.assertEqual(pool.calls, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.meta_calls, [D])

    def test_long_quota_pause_and_metadata_failure_do_not_mark_image_failed(self):
        pool = FakePool([SearchOutcome([], "长期额度", "limited")])
        pool.availability = lambda: ("long", 86400)
        summary = self.run_tags(pool)
        self.assertEqual(summary["status"], "paused")
        self.assertEqual(summary["counts"], {"额度暂停": 1})
        second = self.run_tags(FakePool([self.outcome()]), batch_id=summary["batch_id"],
                               source_factory=self.factory(metadata={D: ValueError("登录失效"), G: ValueError("无权访问")}))
        self.assertEqual(second["counts"], {"失败": 1})
        store = TagStore(self.root)
        try:
            self.assertIsNone(store.get(self.root / "local.png"))
        finally:
            store.close()

    def test_combined_format_change_reuses_downloads_and_preserves_original_txt(self):
        scene((600,400)).save(self.assets / "large.jpg", quality=95)
        txt = sidecar(self.root / "local.png")
        txt.write_text("existing", encoding="utf-8")
        pool = FakePool([self.outcome(urls=(D,))])
        summary = BatchRunner(self.root, pool, self.base / "profiles", options=BatchOptions(write_tags=True),
                              source_factory=self.factory({D: [self.assets / "large.jpg"]})).run()
        self.assertEqual(summary["counts"], {"已替换": 1})
        self.assertEqual(self.calls, [D])
        self.assertEqual(pool.calls, 1)
        self.assertTrue(sidecar(self.root / "local.jpg").exists())
        self.assertEqual(txt.read_text(), "existing")
        self.assertIn("existing", read_lines(sidecar(self.root / "local.jpg")))
        self.assertIn("已保存", Path(summary["report"]).read_text(encoding="utf-8-sig"))

    def test_combined_other_source_upgrade_fetches_missing_gelbooru_for_tags(self):
        source = 'https://www.bilibili.com/video/BV123'
        large = self.assets / 'large.png'
        factory = self.factory({source: [large], G: [large]}, {G: SourceMetadata(G, 'Gelbooru', [Tag('gelbooru_tag')])})
        calls = self.calls

        class Sessions(factory):
            def fetch(self, url, local, folder, retry):
                if url == D or (url == G and G not in calls):
                    calls.append(url)
                    raise ValueError('HTTP 503')
                return super().fetch(url, local, folder, retry)

        summary = BatchRunner(self.root, FakePool([self.outcome(95, (D, G, source))]), self.base / 'profiles',
                              options=BatchOptions(write_tags=True), source_factory=Sessions).run()
        self.assertEqual(summary['counts'], {'已替换': 1})
        self.assertEqual(self.calls.count(G), 2)
        self.assertEqual(self.meta_calls, [G])
        self.assertEqual(read_lines(sidecar(self.root / 'local.png')), ['gelbooru_tag'])

    def test_tag_write_failure_does_not_rollback_successful_upgrade(self):
        txt = sidecar(self.root / "local.png")
        txt.write_text("keep", encoding="utf-8")
        txt.chmod(stat.S_IREAD)
        try:
            summary = BatchRunner(self.root, FakePool([self.outcome()]), self.base / "profiles",
                                  options=BatchOptions(write_tags=True), source_factory=self.factory()).run()
            self.assertEqual(summary["counts"], {"已替换": 1})
            self.assertEqual(inspect_picture(self.root / "local.png").width, 600)
            store = TagStore(self.root)
            try:
                self.assertEqual(store.result(self.root / "local.png").status, "失败")
                self.assertEqual(store.get(self.root / "local.png")[1], "已替换")
            finally:
                store.close()
        finally:
            txt.chmod(stat.S_IWRITE | stat.S_IREAD)

    def test_scoped_combined_retries_only_tags_for_finished_image(self):
        picture = inspect_picture(self.root / "local.png")
        store = BatchStore(self.root)
        batch = store.create_batch(BatchOptions(write_tags=True), [picture])
        source = SearchResult(D, "Danbooru", 90, urls=(D,))
        store.write_result(batch, BatchItemResult(picture, "无需替换",
                                                  tag_result={"status": "待人工"},
                                                  source_results=[asdict(source)]))
        store.set_batch_status(batch, "completed")
        store.close()
        pool = FakePool([])
        summary = BatchRunner(self.root, pool, self.base / "profiles",
                              options=BatchOptions(write_tags=True),
                              pictures=[picture], scoped=True,
                              source_factory=self.factory()).run()
        self.assertEqual(pool.calls, 0)
        self.assertEqual(self.calls, [D])
        self.assertEqual(summary["counts"], {"无需替换": 1})
        self.assertEqual(summary["tag_counts"], {"已保存": 1})
        store = TagStore(self.root)
        try:
            self.assertEqual(store.result(picture.path).status, "已保存")
        finally:
            store.close()

    def test_scoped_tag_runner_processes_explicit_picture(self):
        picture = inspect_picture(self.root / "local.png")
        store = TagStore(self.root)
        try:
            store.record(TagResult(picture, status="无可用标签"))
        finally:
            store.close()
        runner = TagRunner(self.root, FakePool([self.outcome()]), self.base / "profiles",
                           pictures=[picture], scoped=True, source_factory=self.factory())
        with patch.object(runner, "_process_tag", wraps=runner._process_tag) as process:
            summary = runner.run()
        process.assert_called_once()
        self.assertEqual(summary["counts"], {"已保存": 1})

    def test_combined_pause_after_replacement_resumes_only_tags(self):
        control = BatchControl()
        pool = FakePool([self.outcome()])
        first = BatchRunner(self.root, pool, self.base / "profiles", control,
                            options=BatchOptions(write_tags=True), source_factory=self.factory(on_metadata=lambda: control.request())).run()
        self.assertEqual(first["status"], "paused")
        store = TagStore(self.root)
        try:
            self.assertEqual(store.unfinished_batch(), first["batch_id"])
        finally:
            store.close()
        with patch.object(BatchRunner,'selected_scan',side_effect=AssertionError('combined resume must not scan')) as scanner:
            second = BatchRunner(self.root, pool, self.base / "profiles", batch_id=first["batch_id"], source_factory=self.factory()).run()
            scanner.assert_not_called()
        self.assertEqual(second["counts"], {"已替换": 1})
        self.assertEqual(pool.calls, 1)
        self.assertEqual(len(self.calls), 2)
        self.assertTrue(sidecar(self.root / "local.png").exists())

    def test_full_filename_sidecars_do_not_collide(self):
        scene((150,100)).save(self.root / "local.jpg")
        png = inspect_picture(self.root / "local.png")
        jpg = inspect_picture(self.root / "local.jpg")
        store = TagStore(self.root)
        try:
            store.write_tags(TagResult(png, tags=[Tag("png")]))
            store.write_tags(TagResult(jpg, tags=[Tag("jpg")]))
            self.assertEqual(read_lines(sidecar(png.path)), ["png"])
            self.assertEqual(read_lines(sidecar(jpg.path)), ["jpg"])
        finally:
            store.close()

    def test_duplicate_files_share_query_downloads_but_each_txt_has_own_backup(self):
        original = self.root / "local.png"
        duplicate = self.root / "duplicate.png"
        duplicate.write_bytes(original.read_bytes())
        for path in (original, duplicate):
            sidecar(path).write_text(path.stem, encoding="utf-8")
        before = fingerprint(original)
        pool = FakePool([self.outcome()])
        summary = self.run_tags(pool)
        self.assertEqual(summary["counts"], {"已保存": 2})
        self.assertEqual(pool.calls, 1)
        self.assertEqual(self.calls, [D, G])
        self.assertEqual(self.meta_calls, [D])
        self.assertEqual(fingerprint(original), before)
        self.assertEqual(fingerprint(duplicate), before)
        self.assertEqual(read_lines(sidecar(original))[0], "local")
        self.assertEqual(read_lines(sidecar(duplicate))[0], "duplicate")
        self.assertEqual(len(list((self.root / ".image_upgrader_backups" / "tags").rglob("previous.txt"))), 2)

    def test_conflicting_crash_recovery_preserves_external_txt_and_staged_file(self):
        picture = inspect_picture(self.root / "local.png")
        txt = sidecar(picture.path)
        txt.write_text("before", encoding="utf-8")
        store = TagStore(self.root)
        try:
            def crash(phase):
                raise Crash()
            with self.assertRaises(Crash):
                store.write_tags(TagResult(picture, tags=[Tag("pending")]), hook=crash)
            txt.write_text("external edit", encoding="utf-8")
            self.assertEqual(store.recover_tags(), [str(txt)])
            self.assertEqual(txt.read_text(), "external edit")
            self.assertEqual(store.result(picture.path).status, "待人工")
            self.assertTrue(list((self.root / ".image_upgrader_backups" / "tags").rglob("pending.txt")))
        finally:
            store.close()

    def test_tag_retry_failed_and_manual_are_separate(self):
        first = inspect_picture(self.root / "local.png")
        scene((300,200)).save(self.root / "other.png")
        second = inspect_picture(self.root / "other.png")
        store = TagStore(self.root)
        try:
            store.record(TagResult(first, "失败"))
            store.record(TagResult(second, "待人工"))
            self.assertTrue(store.needs_tags(first, "failed"))
            self.assertFalse(store.needs_tags(second, "failed"))
            self.assertFalse(store.needs_tags(first, "manual"))
            self.assertTrue(store.needs_tags(second, "manual"))
        finally:
            store.close()

    def test_stop_report_resume_keeps_queue_and_new_batch_finds_added_images(self):
        control = BatchControl()
        original = self.root / "local.png"
        (self.root / "duplicate.png").write_bytes(original.read_bytes())
        def emit(event):
            if event["kind"] == "tag_item" and event["item"].status == "已保存":
                control.request("stopped")
        pool = FakePool([self.outcome()])
        first = self.run_tags(pool, control=control, emit=emit)
        self.assertEqual(first["status"], "stopped")
        self.assertTrue(Path(first["report"]).exists())
        (self.root / "added.png").write_bytes(original.read_bytes())
        events=[]
        with patch.object(TagRunner,'selected_scan',side_effect=AssertionError('tag resume must not scan')) as scanner:
            second = self.run_tags(pool, batch_id=first["batch_id"],emit=events.append)
            scanner.assert_not_called()
        self.assertEqual(second["counts"], {"已保存": 2})
        self.assertFalse(any(event['kind']=='scan' for event in events))
        self.assertFalse(sidecar(self.root/'added.png').exists())
        third=self.run_tags(pool)
        self.assertEqual(third['counts'],{'已保存':1})
        self.assertEqual(pool.calls, 1)

    def test_tag_resume_validates_changed_or_missing_file_without_scan(self):
        for action in ('changed','deleted'):
            with self.subTest(action=action):
                path=self.root/'local.png'
                scene((600,400)).resize((150,100)).save(path)
                picture=inspect_picture(path)
                store=TagStore(self.root)
                try:
                    batch=store.create_tag_batch([picture])
                    store.tag_batch_status(batch,'paused')
                finally:store.close()
                if action=='changed':scene((600,400)).resize((75,50)).save(path)
                else:path.unlink()
                pool=FakePool([])
                with patch.object(TagRunner,'selected_scan',side_effect=AssertionError('tag resume must not scan')) as scanner:
                    result=self.run_tags(pool,batch_id=batch)
                    scanner.assert_not_called()
                self.assertEqual(result['counts'],{'失败':1})
                self.assertEqual(pool.calls,0)

    def test_window_tag_worker_and_manual_editor_keep_database_thread_ownership(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtCore import QEventLoop, QTimer
        from PySide6.QtWidgets import QApplication, QMessageBox
        from image_upgrader.app import Window
        from image_upgrader.saucenao import SauceNAOKeyPool
        app = QApplication.instance() or QApplication([])
        with patch("image_upgrader.app.get_api_key", return_value=""):
            window = Window()
        window.root, window.store = self.root, BatchStore(self.root)
        window.api_pool = SauceNAOKeyPool("test-key")
        window.api_pool.search = Mock(return_value=self.outcome())
        factory = self.factory()
        def build(*args, **kwargs):
            return TagRunner(*args, source_factory=factory, **kwargs)
        try:
            self.assertEqual(window.processing_mode.currentData(),'image')
            with patch("image_upgrader.app.TagRunner", side_effect=build):
                loop = QEventLoop()
                window.thread.finished.connect(loop.quit)
                window.start_tags()
                QTimer.singleShot(5000, loop.quit)
                loop.exec()
                app.processEvents()
            self.assertFalse(window.batch_active)
            self.assertIn("已保存", window.tag_status.text(), window.log.toPlainText())
            self.assertIn("artist:some_artist", window.tag_editor.toPlainText())
            window.tag_editor.setPlainText("manual_tag")
            with patch("image_upgrader.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
                window.save_current_tags()
            self.assertEqual(read_lines(sidecar(self.root / "local.png")), ["manual_tag"])
            self.assertIsNone(window.store.get(self.root / "local.png"))
        finally:
            window.close()
