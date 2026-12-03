import shutil
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

import numpy as np
from PIL import Image, ImageDraw

from image_upgrader.batch import BatchControl, BatchOptions, BatchRunner, qualified_sources
from image_upgrader.batch_store import BatchItemResult, BatchStore, encode
from image_upgrader.core import BACKUP_DIR, Candidate, import_candidate, inspect_picture, restore_picture
from image_upgrader.matching import CandidateAssessment, assess, choose_candidate
from image_upgrader.saucenao import SearchOutcome
from image_upgrader.sources import SearchResult


def scene(size=(1200, 800)):
    image = Image.new("RGB", size, "#cce5ff")
    draw = ImageDraw.Draw(image)
    w, h = size
    draw.ellipse((w*.6, h*.1, w*.8, h*.4), fill="#e7ac45")
    draw.polygon([(0,h),(w*.36,h*.2),(w*.7,h)], fill="#285542")
    draw.polygon([(w*.4,h),(w*.8,h*.4),(w,h)], fill="#454e7a")
    draw.rectangle((w*.08,h*.65,w*.22,h*.9), fill="#9d344f")
    return image


class FakePool:
    def __init__(self, outcomes):
        self.outcomes, self.calls = outcomes, 0

    def search(self, path, **kwargs):
        self.calls += 1
        return self.outcomes.pop(0)

    def availability(self):
        return "ready", 0


class BatchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PySide6.QtWidgets import QApplication
        cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        profiles_patch=patch('image_upgrader.app.PROFILES',self.base/'profiles')
        profiles_patch.start();self.addCleanup(profiles_patch.stop)
        self.root, self.assets = self.base / "images", self.base / "assets"
        self.root.mkdir()
        self.assets.mkdir()
        scene().save(self.assets / "large.png")
        scene().resize((300, 200)).save(self.root / "local.png")
        self.fetch_calls = []
        self.window = None

    def tearDown(self):
        if self.window:
            self.window.close()
        self.temp.cleanup()

    def sources(self, mapping):
        calls = self.fetch_calls
        class Sessions:
            def __init__(self, profiles, wait=None):
                self.wait = wait
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def fetch(self, url, local, folder, retry):
                calls.append(url)
                value = mapping[url]
                if isinstance(value, Exception):
                    raise value
                return [replace(import_candidate(path, folder, url), platform="Pixiv") for path in value]
        return Sessions

    def run_batch(self, pool, mapping=None, **kwargs):
        return BatchRunner(self.root, pool, self.base / "profiles", options=BatchOptions(query_interval=0),
                           source_factory=self.sources(mapping or {}), **kwargs).run()

    def outcome(self, score=95, urls=("https://www.pixiv.net/artworks/123",)):
        return SearchOutcome([SearchResult(urls[0], "Pixiv", score, urls=urls)])

    def test_numpy_evidence_is_saved_replaced_and_exported(self):
        def numeric_evidence(local, candidates, **kwargs):
            selected, status, reason, _ = choose_candidate(local, candidates, **kwargs)
            selected = replace(selected, match_score=np.float32(.95))
            evidence = [CandidateAssessment(np.int64(0), np.int64(0),
                                             np.float32(0), np.float32(.01), np.bool_(True))]
            return selected, status, reason, evidence
        with patch("image_upgrader.batch.choose_candidate", side_effect=numeric_evidence):
            summary = self.run_batch(FakePool([self.outcome()]),
                                     {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]})
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"], {"已替换": 1})
        store = BatchStore(self.root)
        try:
            item = store.items(summary["batch_id"])[0]
            self.assertIs(item.evidence[0]["matched"], True)
            self.assertIsInstance(item.evidence[0]["phash_distance"], int)
            self.assertTrue(Path(item.backup).exists())
            self.assertIn('matched', Path(summary["report"]).read_text(encoding="utf-8-sig"))
        finally:
            store.close()

    def test_serialization_rejects_unsupported_object_with_type_name(self):
        with self.assertRaisesRegex(TypeError, "object"):
            encode({"unsupported": object()})

    def test_duplicates_reuse_query_download_and_each_has_backup(self):
        shutil.copyfile(self.root / "local.png", self.root / "duplicate.png")
        original = inspect_picture(self.root / "local.png")
        pool = FakePool([self.outcome()])
        summary = self.run_batch(pool, {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]})
        self.assertEqual(summary["status"], "completed")
        self.assertEqual(summary["counts"], {"已替换": 2})
        self.assertEqual(pool.calls, 1)
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertTrue(Path(summary["report"]).exists())
        store = BatchStore(self.root)
        items = store.items(summary["batch_id"])
        for item in items:
            self.assertTrue(Path(item.backup).exists())
            self.assertEqual(inspect_picture(Path(item.backup)).fingerprint, original.fingerprint)
            self.assertFalse(store.needs_processing(inspect_picture(Path(item.current_path))))
        self.assertEqual(list((self.root / BACKUP_DIR / "cache").rglob("*.download")), [])
        store.close()
        second_pool = FakePool([])
        self.assertEqual(self.run_batch(second_pool)["counts"], {})
        self.assertEqual(second_pool.calls, 0)

    def test_threshold_80_all_urls_and_unsupported_source(self):
        results = [SearchResult("https://www.pixiv.net/artworks/1", "Pixiv", 79.9),
                   SearchResult("https://www.pixiv.net/member_illust.php?illust_id=123", "Pixiv", 80,
                                urls=("https://www.pixiv.net/member_illust.php?illust_id=123", "https://danbooru.donmai.us/post/show/456")),
                   SearchResult("https://www.pixiv.net/artworks/123", "Pixiv", 94)]
        self.assertEqual(qualified_sources(results), [("https://danbooru.donmai.us/posts/456",80),
                                                     ("https://www.pixiv.net/artworks/123",94)])
        pool = FakePool([self.outcome(79.9)])
        summary = self.run_batch(pool)
        self.assertEqual(summary["counts"], {"待人工": 1})
        self.assertEqual(self.fetch_calls, [])

    def test_selects_largest_across_sources_after_access_error(self):
        scene().resize((600,400)).save(self.assets / "medium.png")
        urls = ("https://www.pixiv.net/artworks/1", "https://www.pixiv.net/artworks/2", "https://danbooru.donmai.us/posts/3")
        pool = FakePool([self.outcome(90, urls)])
        mapping = {urls[0]: ValueError("登录过期"), urls[1]: [self.assets / "medium.png"], urls[2]: [self.assets / "large.png"]}
        summary = self.run_batch(pool, mapping)
        self.assertEqual(summary["counts"], {"已替换":1})
        self.assertEqual(inspect_picture(self.root / "local.png").width,1200)
        self.assertEqual(self.fetch_calls, [urls[2], urls[0], urls[1]])

    def test_no_upgrade_does_not_replace(self):
        original = inspect_picture(self.root / "local.png")
        same = self.assets / "same.png"
        shutil.copyfile(original.path, same)
        summary = self.run_batch(FakePool([self.outcome()]), {"https://www.pixiv.net/artworks/123":[same]})
        self.assertEqual(summary["counts"], {"分辨率相同":1})
        self.assertEqual(inspect_picture(original.path).fingerprint,original.fingerprint)

    def test_mismatch_retains_review_cache_until_explicit_cleanup(self):
        Image.new("RGB",(1200,800),"black").save(self.assets / "other.png")
        summary = self.run_batch(FakePool([self.outcome()]), {"https://www.pixiv.net/artworks/123":[self.assets / "other.png"]})
        store = BatchStore(self.root)
        self.assertEqual(summary["counts"], {"待人工":1})
        item = store.review_items()[0]
        self.assertTrue(item.candidates[0].local_path.exists())
        store.prune_cache(clear_review=True)
        self.assertFalse(item.candidates[0].local_path.exists())
        store.close()

    def test_pause_and_resume_uses_checkpoint_and_query_cache(self):
        control = BatchControl()
        def emit(event):
            if event["kind"] == "item" and event["item"].status == "比较中":
                control.request()
        pool = FakePool([self.outcome()])
        mapping = {"https://www.pixiv.net/artworks/123":[self.assets / "large.png"]}
        summary = self.run_batch(pool,mapping,control=control,emit=emit)
        self.assertEqual(summary["status"],"paused")
        resumed = self.run_batch(pool,mapping,batch_id=summary["batch_id"])
        self.assertEqual(resumed["counts"],{"已替换":1})
        self.assertEqual(pool.calls,1)
        self.assertEqual(len(self.fetch_calls),1)

    def test_resume_keeps_queue_and_new_batch_discovers_added_images(self):
        control = BatchControl()
        def emit(event):
            if event["kind"] == "item" and event["item"].status == "比较中":
                control.request()
        pool = FakePool([self.outcome()])
        mapping = {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]}
        first = self.run_batch(pool, mapping, control=control, emit=emit)
        shutil.copyfile(self.root / "local.png", self.root / "added.png")
        events=[]
        with patch.object(BatchRunner,'selected_scan',side_effect=AssertionError('resume must not scan')) as scanner:
            second = self.run_batch(pool, mapping, batch_id=first["batch_id"],emit=events.append)
            scanner.assert_not_called()
        self.assertEqual(second["counts"], {"已替换": 1})
        self.assertFalse(any(event['kind']=='scan' for event in events))
        self.assertEqual(inspect_picture(self.root/'added.png').width,300)
        third=self.run_batch(pool,mapping)
        self.assertEqual(third['counts'],{'已替换':1})
        self.assertEqual(pool.calls, 1)

    def test_resume_validates_changed_or_missing_file_without_directory_scan(self):
        for action in ('changed','deleted'):
            with self.subTest(action=action):
                path=self.root/'local.png'
                scene().resize((300,200)).save(path)
                picture=inspect_picture(path)
                store=BatchStore(self.root)
                try:
                    batch=store.create_batch(BatchOptions(),[picture])
                    store.set_batch_status(batch,'paused')
                finally:store.close()
                if action=='changed':scene().resize((150,100)).save(path)
                else:path.unlink()
                pool=FakePool([])
                with patch.object(BatchRunner,'selected_scan',side_effect=AssertionError('resume must not scan')) as scanner:
                    result=self.run_batch(pool,batch_id=batch)
                    scanner.assert_not_called()
                self.assertEqual(result['counts'],{'处理失败':1})
                self.assertEqual(pool.calls,0)

    def test_retry_modes_only_process_the_selected_status(self):
        from image_upgrader.batch_store import BatchItemResult
        store = BatchStore(self.root)
        statuses = ["处理失败", "无法访问", "查询失败", "待人工", "已跳过", "分辨率相同"]
        pictures = []
        for index, status in enumerate(statuses):
            path = self.root / f"status-{index}.png"
            scene().resize((120+index*3, 80+index*2)).save(path)
            pictures.append(inspect_picture(path))
        batch = store.create_batch(BatchOptions(), pictures)
        for picture, status in zip(pictures, statuses):
            store.write_result(batch, BatchItemResult(picture, status))
        store.set_batch_status(batch, "stopped")
        self.assertIsNone(store.unfinished_batch())
        store.close()
        failed_pool = FakePool([SearchOutcome([], status="not_found") for _ in range(3)])
        failed = self.run_batch(failed_pool, retry="failed")
        self.assertEqual(failed["counts"], {"未找到来源": 3})
        manual_pool = FakePool([SearchOutcome([], status="not_found")])
        manual = self.run_batch(manual_pool, retry="manual")
        self.assertEqual(manual["counts"], {"未找到来源": 1})

    def test_new_batch_only_queries_newly_added_file(self):
        mapping = {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]}
        self.run_batch(FakePool([self.outcome()]), mapping)
        scene().resize((240,160)).save(self.root / "added.png")
        pool = FakePool([self.outcome()])
        second = self.run_batch(pool, mapping)
        self.assertEqual(second["counts"], {"已替换": 1})
        self.assertEqual(pool.calls, 1)

    def test_exactly_80_percent_is_processed_and_old_checkpoint_uses_new_threshold(self):
        picture = inspect_picture(self.root / "local.png")
        store = BatchStore(self.root)
        batch = store.create_batch(BatchOptions(similarity=90), [picture])
        store.set_batch_status(batch, "paused")
        store.close()
        summary = self.run_batch(FakePool([self.outcome(80)]),
                                 {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]}, batch_id=batch)
        self.assertEqual(summary["counts"], {"已替换": 1})

    def test_stored_options_ignore_unknown_future_fields(self):
        from image_upgrader.batch import options_from_stored
        options = options_from_stored({"similarity": 85, "future_flag": True})
        self.assertEqual(options.similarity, 85)
        self.assertFalse(options.write_tags)
        self.assertTrue(options.local_pipeline)

    def test_scoped_image_retries_failed_picture(self):
        picture = inspect_picture(self.root / "local.png")
        store = BatchStore(self.root)
        batch = store.create_batch(BatchOptions(), [picture])
        store.write_result(batch, BatchItemResult(picture, "处理失败"))
        store.set_batch_status(batch, "completed")
        store.close()
        summary = self.run_batch(FakePool([self.outcome()]),
                                 {"https://www.pixiv.net/artworks/123": [self.assets / "large.png"]},
                                 pictures=[picture], scoped=True)
        self.assertEqual(summary["counts"], {"已替换": 1})

    def test_scoped_image_skips_completed_picture(self):
        picture = inspect_picture(self.root / "local.png")
        store = BatchStore(self.root)
        batch = store.create_batch(BatchOptions(), [picture])
        store.write_result(batch, BatchItemResult(picture, "无需替换"))
        store.set_batch_status(batch, "completed")
        store.close()
        pool = FakePool([])
        summary = self.run_batch(pool, pictures=[picture], scoped=True)
        self.assertEqual(summary["counts"], {})
        self.assertEqual(pool.calls, 0)

    def test_multi_page_work_selects_matching_page_among_different_images(self):
        Image.new("RGB", (1200,800), "black").save(self.assets / "other.png")
        mapping = {"https://www.pixiv.net/artworks/123": [self.assets / "other.png", self.assets / "large.png"]}
        summary = self.run_batch(FakePool([self.outcome()]), mapping)
        self.assertEqual(summary["counts"], {"已替换": 1})
        self.assertTrue(assess(self.root / "local.png", self.assets / "large.png").matched)

    def test_format_change_conflict_is_explicit_and_keeps_both_existing_files(self):
        from image_upgrader.batch_store import BatchItemResult
        original = inspect_picture(self.root / "local.png")
        Image.new("RGB", (40,40), "black").save(self.root / "local.jpg")
        existing = inspect_picture(self.root / "local.jpg")
        scene().save(self.assets / "large.jpg", quality=95)
        store = BatchStore(self.root)
        batch = store.create_batch(BatchOptions(), [existing])
        store.write_result(batch, BatchItemResult(existing, "已跳过"))
        store.set_batch_status(batch, "completed")
        store.close()
        summary = self.run_batch(FakePool([self.outcome()]),
                                 {"https://www.pixiv.net/artworks/123": [self.assets / "large.jpg"]})
        self.assertEqual(summary["counts"], {"名称冲突": 1})
        self.assertEqual(inspect_picture(original.path).fingerprint, original.fingerprint)
        self.assertEqual(inspect_picture(existing.path).fingerprint, existing.fingerprint)

    def test_manual_format_change_updates_current_path_and_can_restore(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication, QMessageBox
        from image_upgrader.app import Window
        app = QApplication.instance() or QApplication([])  # noqa: F841 - keeps the Qt application alive
        with patch("image_upgrader.app.get_api_key", return_value=""):
            window = Window()
        self.window = window
        window.root, window.store = self.root, BatchStore(self.root)
        old = inspect_picture(self.root / "local.png")
        # Same dimensions still require explicit confirmation and a recoverable backup.
        scene((old.width, old.height)).save(self.assets / "large.jpg", quality=95)
        candidate = import_candidate(self.assets / "large.jpg", self.root)
        window.scanned(([old], []))
        window.files.setCurrentRow(0)
        window.fetched(old, [candidate])
        with patch("image_upgrader.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            window.replace()
        self.assertEqual(window.current_picture().path, self.root / "local.jpg")
        self.assertFalse(old.path.exists())
        self.assertIn("local.jpg", window.files.item(0).text())
        self.assertEqual(window.store.result_for(window.current_picture()).status, "已替换")
        with patch("image_upgrader.app.QMessageBox.question", return_value=QMessageBox.StandardButton.Yes):
            window.restore()
        self.assertEqual(window.current_picture().path, old.path)
        self.assertEqual(inspect_picture(old.path).fingerprint, old.fingerprint)

    def test_short_quota_waits_and_long_quota_pauses_without_no_source(self):
        class Control(BatchControl):
            def wait(self,seconds):
                pass
        pool = FakePool([SearchOutcome([],"短期限额","limited"),self.outcome()])
        pool.availability = lambda: ("short",.01)
        summary = self.run_batch(pool,{"https://www.pixiv.net/artworks/123":[self.assets / "large.png"]},control=Control())
        self.assertEqual(summary["counts"],{"已替换":1})
        pool = FakePool([SearchOutcome([],"长期限额","limited")])
        pool.availability = lambda: ("long",86400)
        # A separate unchanged file is needed after the first one was replaced.
        scene().resize((240,160)).save(self.root / "new.png")
        paused = self.run_batch(pool)
        self.assertEqual(paused["status"],"paused")
        self.assertEqual(paused["counts"],{"额度暂停":1})

    def test_stop_exports_report_and_retry_rechecks_manual_item(self):
        first = self.run_batch(FakePool([self.outcome(79.9)]))
        second = self.run_batch(FakePool([self.outcome()]),{"https://www.pixiv.net/artworks/123":[self.assets / "large.png"]},retry=True)
        self.assertEqual(first["counts"],{"待人工":1})
        self.assertEqual(second["counts"],{"已替换":1})

    def test_stop_mid_batch_exports_then_resume_processes_remaining_only(self):
        scene().resize((270,180)).save(self.root / "second.png")
        control=BatchControl()
        def emit(event):
            if event["kind"]=="item" and event["item"].status=="已替换":
                control.request("stopped")
        mapping={"https://www.pixiv.net/artworks/123":[self.assets / "large.png"]}
        first=self.run_batch(FakePool([self.outcome()]),mapping,control=control,emit=emit)
        self.assertEqual(first["status"],"stopped")
        self.assertTrue(Path(first["report"]).exists())
        self.assertEqual(first["counts"],{"已替换":1,"待处理":1})
        pool=FakePool([self.outcome()])
        second=self.run_batch(pool,mapping,batch_id=first["batch_id"])
        self.assertEqual(second["counts"],{"已替换":2})
        self.assertEqual(pool.calls,1)

    def test_window_batch_uses_worker_db_and_keeps_originals_in_backup(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QEventLoop,QTimer
        from image_upgrader.app import Window
        from image_upgrader.saucenao import SauceNAOKeyPool
        app=QApplication.instance() or QApplication([])
        with patch("image_upgrader.app.get_api_key",return_value=""):
            window=Window()
        self.window=window
        window.root=self.root
        window.store=BatchStore(self.root)
        window.api_pool=SauceNAOKeyPool("fake-secret")
        window.api_pool.search=Mock(return_value=self.outcome())
        mapping={"https://www.pixiv.net/artworks/123":[self.assets / "large.png"]}
        def build(root,pool,profiles,control,**kwargs):
            options = replace(kwargs.pop("options", BatchOptions()), query_interval=0)
            return BatchRunner(root,pool,profiles,control,options=options,
                               source_factory=self.sources(mapping),**kwargs)
        with patch("image_upgrader.app.BatchRunner",side_effect=build):
            window.start_auto()
            self.assertFalse(window.manual_controls[0].isEnabled())
            loop=QEventLoop()
            window.thread.finished.connect(loop.quit)
            QTimer.singleShot(8000,loop.quit)
            loop.exec()
            app.processEvents()
        self.assertFalse(window.task_running())
        self.assertFalse(window.batch_active)
        self.assertTrue(window.manual_controls[0].isEnabled())
        item_status=window.store.get(self.root / "local.png")[1]
        diagnostic=window.log.toPlainText()
        self.assertEqual(item_status,"已替换",diagnostic)
        self.assertIn("批次完成",window.batch_status.text())
        self.assertEqual(window.comparison.item(0,2).text(),"1200 × 800 px")
        window.close()
        self.assertTrue((self.root / "local.png").is_file())

    def test_format_change_rescan_still_restores_original_name(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PySide6.QtWidgets import QApplication,QMessageBox
        from image_upgrader.app import Window
        app=QApplication.instance() or QApplication([])  # noqa: F841 - keeps the Qt application alive
        old=inspect_picture(self.root / "local.png")
        scene().save(self.assets / "large.jpg",quality=95)
        store=BatchStore(self.root)
        batch=store.create_batch(BatchOptions(),[old])
        item=store.replace_safely(batch,old,Candidate("","","",local_path=self.assets / "large.jpg"))
        store.set_batch_status(batch,"completed")
        with patch("image_upgrader.app.get_api_key",return_value=""):
            window=Window()
        self.window=window
        window.root,self.window.store=self.root,store
        window.scanned(([inspect_picture(Path(item.current_path))],[]))
        window.files.setCurrentRow(0)
        self.assertIn("已替换",window.files.item(0).text())
        with patch("image_upgrader.app.QMessageBox.question",return_value=QMessageBox.StandardButton.Yes):
            window.restore()
        self.assertTrue(old.path.exists())
        self.assertFalse(Path(item.current_path).exists())
        self.assertEqual(inspect_picture(old.path).fingerprint,old.fingerprint)

    def test_preview_switch_does_not_delete_shared_candidate(self):
        import os
        os.environ.setdefault("QT_QPA_PLATFORM","offscreen")
        from PySide6.QtWidgets import QApplication
        from image_upgrader.app import Window
        app=QApplication.instance() or QApplication([])  # noqa: F841 - keeps the Qt application alive
        with patch("image_upgrader.app.get_api_key",return_value=""):
            window=Window()
        self.window=window
        window.root=self.root
        picture=inspect_picture(self.root / "local.png")
        window.pictures=[picture,picture]
        window.files.addItems(["one","two"])
        window.files.setCurrentRow(0)
        cached=self.assets / "large.png"
        candidate=Candidate("","","",width=1200,height=800,format="PNG",local_path=cached,managed=True)
        window.fetched(picture,[candidate])
        window.files.setCurrentRow(1)
        self.assertTrue(cached.exists())
        window.close()
        self.assertTrue(cached.exists())


class MatchingTests(unittest.TestCase):
    def test_source_priority_breaks_equal_pixels_but_larger_image_still_wins(self):
        local = Mock(width=100, height=100, path=Path("local"))
        candidates = [Candidate("", "", site, similarity=score, width=200, height=200, local_path=Path(site))
                      for site, score in [("X",99), ("Bilibili",95), ("Pixiv",90), ("Danbooru",80)]]
        with patch("image_upgrader.matching.assess", return_value=CandidateAssessment(0,0,0,0,True)):
            selected, _, _, _ = choose_candidate(local, candidates)
            self.assertEqual(selected.platform, "Danbooru")
            candidates[2] = replace(candidates[2], width=400, height=400)
            selected, _, _, _ = choose_candidate(local, candidates)
            self.assertEqual(selected.platform, "Pixiv")

    def test_all_supported_links_are_displayed_in_requested_priority(self):
        from image_upgrader.sources import SearchResult, display_sources
        original = [SearchResult("https://x.com/i/status/1", "X", 99),
                    SearchResult("https://www.pixiv.net/artworks/1", "Pixiv", 80,
                                 urls=("https://www.pixiv.net/artworks/1", "https://danbooru.donmai.us/posts/1")),
                    SearchResult("https://www.bilibili.com/opus/1", "Bilibili", 85)]
        self.assertEqual([r.platform for r in display_sources(original)], ["Danbooru", "Pixiv", "Bilibili", "X"])
        self.assertEqual(len(original), 3)

    def test_equal_resolution_different_content_is_terminal_without_replacement(self):
        local = Mock(path=Path("not-opened"), width=100, height=100)
        candidate = Candidate("", "", "", width=100, height=100)
        with patch("image_upgrader.matching.assess") as compare:
            selected, status, _, _ = choose_candidate(local, [candidate])
        self.assertIsNone(selected)
        self.assertEqual(status, "分辨率相同")
        compare.assert_not_called()

    def test_resized_compressed_image_matches_but_crop_and_color_do_not(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root=Path(directory)
            scene().save(root/"original.png")
            scene().resize((300,200)).save(root/"small.jpg",quality=85)
            scene().crop((240,0,1200,800)).save(root/"crop.png")
            Image.new("RGB",(1200,800),"black").save(root/"black.png")
            self.assertTrue(assess(root/"original.png",root/"small.jpg").matched)
            self.assertFalse(assess(root/"original.png",root/"crop.png").matched)
            self.assertFalse(assess(root/"original.png",root/"black.png").matched)

    def test_multiple_different_matched_groups_are_manual(self):
        picture = Mock(width=100,height=100,path=Path("local"))
        candidates = [Candidate("", "", "",width=200,height=200,local_path=Path(name)) for name in ("a","b")]
        good = CandidateAssessment(0,0,0,0,True)
        bad = CandidateAssessment(8,8,0,.1,False)
        with patch("image_upgrader.matching.assess", side_effect=[good,good,bad]):
            selected,status,_,_=choose_candidate(picture,candidates)
        self.assertIsNone(selected)
        self.assertEqual(status,"待人工")

    def test_transparency_is_composited_and_exif_orientation_is_normalized(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root=Path(directory)
            rgba=Image.new("RGBA",(400,300),(0,0,0,0))
            ImageDraw.Draw(rgba).rectangle((40,40,180,220),fill="red")
            rgba.save(root/"transparent.png")
            Image.alpha_composite(Image.new("RGBA",rgba.size,"white"),rgba).convert("RGB").save(root/"white.png")
            self.assertTrue(assess(root/"transparent.png",root/"white.png").matched)
            image=scene()
            image.save(root/"normal.jpg",quality=95)
            exif=Image.Exif()
            exif[274]=6
            image.transpose(Image.Transpose.ROTATE_90).save(root/"oriented.jpg",quality=95,exif=exif)
            self.assertTrue(assess(root/"normal.jpg",root/"oriented.jpg").matched)
            oriented = inspect_picture(root/"oriented.jpg")
            self.assertEqual((oriented.width, oriented.height), image.size)
            image.resize((300,200)).save(root/"local.png")
            (root/"cache").mkdir()
            candidate = import_candidate(root/"oriented.jpg", root/"cache")
            selected, status, _, _ = choose_candidate(inspect_picture(root/"local.png"), [candidate])
            self.assertEqual(status, "可替换")
            self.assertEqual(selected, candidate)


class SimulatedCrash(BaseException):
    pass


class RecoveryTests(unittest.TestCase):
    def test_all_static_format_transitions_change_extension_backup_and_restore(self):
        from image_upgrader.core import FORMATS
        for before in ("PNG", "JPEG", "WEBP"):
            for after in ("PNG", "JPEG", "WEBP"):
                if before == after:
                    continue
                with self.subTest(before=before, after=after), tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
                    root = Path(directory)
                    source = root / ("local" + FORMATS[before])
                    target_image = root / ("candidate" + FORMATS[after])
                    scene().resize((300,200)).save(source, format=before)
                    scene().save(target_image, format=after)
                    old = inspect_picture(source)
                    store = BatchStore(root)
                    try:
                        batch = store.create_batch(BatchOptions(), [old])
                        result = store.replace_safely(batch, old, Candidate("", "", "", local_path=target_image))
                        current = Path(result.current_path)
                        self.assertEqual(result.status, "已替换")
                        self.assertEqual(current.suffix, FORMATS[after])
                        self.assertFalse(source.exists())
                        self.assertEqual(inspect_picture(current).format, after)
                        restore_picture(source, current, Path(result.backup))
                        self.assertEqual(inspect_picture(source).fingerprint, old.fingerprint)
                    finally:
                        store.close()

    def test_recovery_keeps_external_conflicting_target_and_backup(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root=Path(directory)
            scene().resize((300,200)).save(root/"local.png")
            scene().save(root/"source.jpg")
            old=inspect_picture(root/"local.png")
            store=BatchStore(root)
            batch=store.create_batch(BatchOptions(),[old])
            def crash(step):
                if step=="backed_up":
                    raise SimulatedCrash()
            with self.assertRaises(SimulatedCrash):
                store.replace_safely(batch,old,Candidate("","","",local_path=root/"source.jpg"),hook=crash)
            Image.new("RGB",(9,9),"red").save(root/"local.jpg")
            occupied=inspect_picture(root/"local.jpg")
            self.assertEqual(store.recover(),[str(old.path)])
            self.assertEqual(inspect_picture(occupied.path).fingerprint,occupied.fingerprint)
            backup=root/BACKUP_DIR/batch/"local.png"
            self.assertEqual(inspect_picture(backup).fingerprint,old.fingerprint)
            store.close()

    def test_crash_before_after_backup_and_install_recovers(self):
        for phase in ("prepared","backed_up","installed"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
                root=Path(directory)
                scene().resize((300,200)).save(root/"local.png")
                scene().save(root/"candidate.jpg")
                old=inspect_picture(root/"local.png")
                candidate=Candidate("","https://example.org/work","test",local_path=root/"candidate.jpg")
                store=BatchStore(root)
                batch=store.create_batch(BatchOptions(query_interval=0),[old])
                def crash(step):
                    if step==phase:
                        raise SimulatedCrash()
                with self.assertRaises(SimulatedCrash):
                    store.replace_safely(batch,old,candidate,hook=crash)
                store.close()
                store=BatchStore(root)
                self.assertEqual(store.recover(),[])
                item=store.items(batch)[0]
                if phase=="installed":
                    self.assertEqual(item.status,"已替换")
                    self.assertFalse(store.needs_processing(inspect_picture(Path(item.current_path))))
                    restore_picture(old.path,Path(item.current_path),Path(item.backup))
                self.assertEqual(inspect_picture(old.path).fingerprint,old.fingerprint)
                store.close()

    def test_existing_target_and_changed_original_are_not_overwritten(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root=Path(directory)
            scene().resize((300,200)).save(root/"local.png")
            scene().save(root/"source.jpg")
            Image.new("RGB",(5,5),"blue").save(root/"local.jpg")
            old=inspect_picture(root/"local.png")
            occupied=inspect_picture(root/"local.jpg")
            store=BatchStore(root)
            batch=store.create_batch(BatchOptions(),[old])
            candidate=Candidate("","","",local_path=root/"source.jpg")
            with self.assertRaises(FileExistsError):
                store.replace_safely(batch,old,candidate)
            self.assertEqual(inspect_picture(old.path).fingerprint,old.fingerprint)
            self.assertEqual(inspect_picture(occupied.path).fingerprint,occupied.fingerprint)
            occupied.path.unlink()
            def change(step):
                if step=="prepared":
                    Image.new("RGB",(300,200),"black").save(old.path)
            with self.assertRaisesRegex(ValueError,"发生变化"):
                store.replace_safely(batch,old,candidate,hook=change)
            self.assertNotEqual(inspect_picture(old.path).fingerprint,old.fingerprint)
            self.assertEqual([p for p in root.glob(".image_upgrader_*") if p.is_file()],[])
            store.close()
