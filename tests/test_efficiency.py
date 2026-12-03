import os
import shutil
import tempfile
import threading
import unittest
from dataclasses import asdict,replace
from pathlib import Path
from unittest.mock import Mock,patch

os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

from PySide6.QtWidgets import QApplication
from image_upgrader.batch import BatchControl,BatchOptions,BatchRunner
from image_upgrader.batch_store import BatchItemResult,BatchStore
from image_upgrader.core import BACKUP_DIR,fingerprint,import_candidate,inspect_picture
from image_upgrader.efficiency import Metrics,SharedCache,shared_root
from image_upgrader.local_pipeline import LocalPipeline
from image_upgrader.matching import assess
from image_upgrader.retry import RetrySpec,classify
from image_upgrader.saucenao import SearchOutcome
from image_upgrader.sources import SearchResult
from image_upgrader.tag_store import TagStore,sidecar,read_lines
from image_upgrader.tagger import TagRunner,collect_candidates
from image_upgrader.tags import SourceMetadata,Tag,TagResult
from image_upgrader.watch import StableDirectoryWatch,WatchService
from test_batch import scene,FakePool

D='https://danbooru.donmai.us/posts/123'
P='https://www.pixiv.net/artworks/456'


class EfficiencyTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path.cwd());self.addCleanup(self.temp.cleanup)
        self.base=Path(self.temp.name);self.root=self.base/'images';self.root.mkdir()
        self.other=self.base/'other';self.other.mkdir()
        self.profiles=self.base/'profiles'
        scene((600,400)).save(self.base/'large.png')
        scene((600,400)).resize((150,100)).save(self.root/'local.png')
        self.picture=inspect_picture(self.root/'local.png')
        self.fetches=[];self.metadata=[]

    def outcome(self):
        return SearchOutcome([SearchResult(D,'Danbooru',95,urls=(D,))])

    def factory(self,fail=False):
        owner=self
        class Sessions:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def fetch(self,url,picture,folder,retry):
                owner.fetches.append(url)
                if fail:raise ValueError('Danbooru 连接超时 HTTP 503')
                candidate=replace(import_candidate(owner.base/'large.png',folder,url),platform='Danbooru')
                if getattr(self,'candidate_ready',None):self.candidate_ready(candidate.local_path)
                return [candidate]
            def metadata(self,url):
                owner.metadata.append(url)
                return SourceMetadata(url,'Danbooru',[Tag('blue_sky'),Tag('some_artist','artist')])
        return Sessions

    def run_batch(self,root=None,pool=None,**kwargs):
        return BatchRunner(root or self.root,pool or FakePool([self.outcome()]),self.profiles,
                           source_factory=kwargs.pop('source_factory',self.factory()),**kwargs).run()

    def test_cross_directory_duplicate_reuses_query_download_and_separate_backups(self):
        shutil.copyfile(self.picture.path,self.other/'renamed.png')
        first=self.run_batch()
        pool=FakePool([])
        second=self.run_batch(self.other,pool)
        self.assertEqual(first['counts'],{'已替换':1});self.assertEqual(second['counts'],{'已替换':1})
        self.assertEqual(pool.calls,0);self.assertEqual(self.fetches,[D])
        backups=[]
        for root,summary in ((self.root,first),(self.other,second)):
            store=BatchStore(root)
            try:
                item=store.items(summary['batch_id'])[0]
                backups.append(Path(item.backup))
                self.assertEqual(fingerprint(Path(item.backup)),self.picture.fingerprint)
                self.assertTrue(Path(item.backup).is_relative_to(root))
                self.assertTrue(Path(summary['metrics_report']).is_file())
            finally:store.close()
        self.assertNotEqual(*backups)
        self.assertEqual(second['metrics']['counts']['query_shared_hit'],1)
        cache=SharedCache(shared_root(self.profiles))
        try:
            self.assertTrue(Path(cache.get(self.picture.fingerprint,'candidates')['candidates'][0]['local_path']).is_file())
        finally:cache.close()

    def test_completed_after_fingerprint_recognized_after_move_without_fake_backup(self):
        self.run_batch()
        shutil.move(self.picture.path,self.other/'moved.png')
        result=self.run_batch(self.other,FakePool([]))
        self.assertEqual(result['counts'],{'无需替换':1})
        store=BatchStore(self.other)
        try:
            item=store.items(result['batch_id'])[0]
            self.assertEqual(item.backup,'')
            self.assertIn('跨目录',item.reason)
        finally:store.close()

    def test_shared_tag_metadata_reused_but_manual_edits_stay_per_path(self):
        shutil.copyfile(self.picture.path,self.other/'duplicate.png')
        first=TagRunner(self.root,FakePool([self.outcome()]),self.profiles,source_factory=self.factory()).run()
        self.assertEqual(first['counts'],{'已保存':1})
        tags=TagStore(self.root)
        try:tags.write_tags(tags.result(self.picture.path),manual_lines=['private_note'])
        finally:tags.close()
        pool=FakePool([])
        second=TagRunner(self.other,pool,self.profiles,source_factory=self.factory()).run()
        self.assertEqual(second['counts'],{'已保存':1})
        self.assertEqual((pool.calls,self.fetches,self.metadata),(0,[D],[D]))
        self.assertEqual(read_lines(sidecar(self.other/'duplicate.png')),['blue_sky','artist:some_artist'])
        self.assertEqual(read_lines(sidecar(self.picture.path)),['private_note'])

    def test_shared_corrupt_and_expired_candidates_fall_back_to_download(self):
        self.run_batch()
        cache=SharedCache(shared_root(self.profiles))
        try:
            saved=cache.get(self.picture.fingerprint,'candidates')
            Path(saved['candidates'][0]['local_path']).write_bytes(b'corrupt')
            self.assertIsNone(cache.get(self.picture.fingerprint,'candidates'))
            cache.connection.execute('UPDATE entries SET expires=0');cache.connection.commit()
            self.assertIsNone(cache.get(self.picture.fingerprint,'query'))
        finally:cache.close()

    def test_shared_eviction_never_deletes_retained_local_review_copy(self):
        cache=SharedCache(shared_root(self.profiles))
        try:
            candidate=replace(import_candidate(self.base/'large.png',self.base,D),platform='Danbooru')
            cache.put(self.picture.fingerprint,'candidates',{'candidates':[candidate]})
        finally:cache.close()
        store=BatchStore(self.root);store.connect_shared(self.profiles,Metrics())
        try:
            saved=store.cache_get(self.picture.fingerprint,'candidates')
            local=Path(saved['candidates'][0]['local_path'])
            self.assertTrue(local.is_relative_to(self.root/BACKUP_DIR/'cache'))
            store.shared.clear();store.shared.prune(max_bytes=0)
            self.assertEqual(inspect_picture(local).width,600)
        finally:store.close()

    def test_error_query_is_not_shared_or_counted_as_not_found(self):
        cache=SharedCache(shared_root(self.profiles))
        try:
            cache.put(self.picture.fingerprint,'query',asdict(SearchOutcome([],'HTTP 403','blocked')))
            self.assertIsNone(cache.get(self.picture.fingerprint,'query'))
        finally:cache.close()

    def test_network_retry_keeps_query_cache_and_succeeds(self):
        pool=FakePool([self.outcome()])
        first=self.run_batch(pool=pool,source_factory=self.factory(fail=True))
        self.assertEqual(first['counts'],{'无法访问':1})
        second=self.run_batch(pool=FakePool([]),retry=RetrySpec('network'))
        self.assertEqual(second['counts'],{'已替换':1})
        self.assertEqual(self.fetches,[D,D])
        self.assertEqual(second['metrics']['counts']['query_local_hit'],1)

    def test_targeted_retry_keeps_successful_other_source(self):
        store=TagStore(self.root);folder=self.root/BACKUP_DIR/'cache';folder.mkdir(parents=True)
        candidate=replace(import_candidate(self.base/'large.png',folder,P),platform='Pixiv')
        try:
            store.cache_put(self.picture.fingerprint,'candidates',{'candidates':[candidate],'done':[D,P],
                                                                 'errors':[D+'：连接超时']})
            store.retry_spec=RetrySpec('network','Danbooru')
            with self.factory()() as sessions:
                candidates,errors=collect_candidates(store,self.picture,[(D,95),(P,94)],sessions,BatchControl(),lambda _:None)
            self.assertEqual(self.fetches,[D]);self.assertEqual(len(candidates),2);self.assertEqual(errors,[])
        finally:store.close()

    def test_retry_selection_limits_automatic_rounds_and_never_retries_manual(self):
        store=TagStore(self.root)
        try:
            for batch in ['one','one','two','three','four']:
                store.track_retry(self.picture,'image','无法访问','Danbooru 连接超时',batch,D)
            store.connection.execute('UPDATE retry_queue SET due=0');store.connection.commit()
            self.assertEqual(store.retry_paths(RetrySpec('network',automatic=True),due_only=True),[])
            self.assertEqual(store.retry_paths(RetrySpec('network')), [self.picture.path])
            self.assertEqual(store.retry_paths(RetrySpec('access')),[])
            store.track_retry(self.picture,'image','待人工','内容未匹配','manual')
            store.connection.commit()
            self.assertEqual(store.retry_paths(RetrySpec('all')),[])
        finally:store.close()

    def test_login_access_pause_indexed_separately_from_network(self):
        store=TagStore(self.root)
        try:
            store.track_retry(self.picture,'image','访问暂停','SauceNAO 网站验证 HTTP 403','paused')
            store.connection.commit()
            self.assertEqual(store.retry_paths(RetrySpec('access','SauceNAO')),[self.picture.path])
            self.assertEqual(store.retry_paths(RetrySpec('network')),[])
            self.assertEqual(store.retry_paths(RetrySpec('access','Pixiv')),[])
        finally:store.close()

    def test_watch_queue_persistent_and_newer_signature_not_consumed(self):
        store=BatchStore(self.root)
        store.enqueue_watch([(str(self.picture.path),(100,20))],'tag')
        old=store.watch_pending()[0][1]
        store.enqueue_watch([(str(self.picture.path),(200,30))],'combined');store.close()
        store=BatchStore(self.root)
        try:
            store.watch_finish([(str(self.picture.path),old)])
            self.assertEqual(len(store.watch_pending()),1)
            self.assertEqual(store.watch_pending()[0][2],'combined')
            store.watch_finish([(str(self.picture.path),store.watch_pending()[0][1])])
            self.assertEqual(store.watch_pending(),[])
        finally:store.close()

    def test_selected_watch_batch_leaves_existing_unprocessed_images_alone(self):
        shutil.copyfile(self.picture.path,self.root/'new.png')
        result=self.run_batch(pictures=[self.root/'new.png'])
        self.assertEqual(result['counts'],{'已替换':1})
        self.assertEqual(inspect_picture(self.picture.path).width,150)
        self.assertEqual(inspect_picture(self.root/'new.png').width,600)

    def test_invalid_completed_copy_is_reported_without_upload_and_other_items_continue(self):
        damaged=self.root/'damaged.png';damaged.write_bytes(b'incomplete copy')
        pool=FakePool([self.outcome()])
        result=self.run_batch(pool=pool,pictures=[damaged,self.picture.path])
        self.assertEqual(result['counts'],{'处理失败':1,'已替换':1})
        self.assertEqual(pool.calls,1)
        self.assertEqual(damaged.read_bytes(),b'incomplete copy')

    def test_tag_refresh_bypasses_shared_facts_and_preserves_local_deletions(self):
        TagRunner(self.root,FakePool([self.outcome()]),self.profiles,source_factory=self.factory()).run()
        store=TagStore(self.root)
        try:store.write_tags(store.result(self.picture.path),manual_lines=['my_note'])
        finally:store.close()
        result=TagRunner(self.root,FakePool([self.outcome()]),self.profiles,source_factory=self.factory(),refresh=True).run()
        self.assertEqual(result['counts'],{'已保存':1})
        self.assertEqual(self.fetches,[D,D]);self.assertEqual(self.metadata,[D,D])
        self.assertEqual(read_lines(sidecar(self.picture.path)),['my_note'])

    def test_no_spurious_query_hits_from_result_journaling(self):
        result=self.run_batch()
        self.assertEqual(result['metrics']['counts'].get('query_local_hit',0),0)
        self.assertEqual(result['metrics']['query_hit_rate'],0)
        shutil.copyfile(self.base/'large.png',self.other/'known.png')
        reused=self.run_batch(self.other,FakePool([]))
        self.assertEqual(reused['metrics']['counts'].get('query_request',0),0)
        self.assertEqual(reused['metrics']['counts']['state_shared_hit'],1)

    def test_scan_associates_completed_content_after_rename_without_borrowed_backup(self):
        self.run_batch()
        moved=self.other/'renamed.png';shutil.copyfile(self.picture.path,moved)
        from image_upgrader.app import scan_job
        with patch('image_upgrader.app.PROFILES',self.profiles):
            pictures,_=scan_job(self.other,[False],lambda _:None)
        store=TagStore(self.other)
        try:
            item=store.result_for(pictures[0])
            self.assertEqual(item.status,'无需替换');self.assertEqual(item.backup,'')
            self.assertIn('共享结论',item.reason)
        finally:store.close()

    def test_candidate_changed_after_assessment_never_replaces_original(self):
        candidate=replace(import_candidate(self.base/'large.png',self.base,D),platform='Danbooru')
        from PIL import Image
        Image.new('RGB',(600,400),'black').save(candidate.local_path,format='PNG')
        store=BatchStore(self.root)
        try:
            batch=store.create_batch(BatchOptions(),[self.picture])
            with self.assertRaisesRegex(ValueError,'候选.*变化'):
                store.replace_safely(batch,self.picture,candidate)
            self.assertEqual(fingerprint(self.picture.path),self.picture.fingerprint)
            self.assertFalse((self.root/BACKUP_DIR/batch/'local.png').exists())
        finally:store.close()

    def test_combined_selected_task_finishes_tags_without_replacing_completed_image_again(self):
        first=self.run_batch()
        store=BatchStore(self.root)
        try:before=store.items(first['batch_id'])[0]
        finally:store.close()
        second=BatchRunner(self.root,FakePool([]),self.profiles,options=BatchOptions(write_tags=True),
                           pictures=[self.picture.path],source_factory=self.factory()).run()
        self.assertEqual(second['counts'],{'已替换':1})
        self.assertEqual(second['tag_counts'],{'已保存':1})
        store=BatchStore(self.root)
        try:
            after=store.items(second['batch_id'])[0]
            self.assertEqual(after.backup,before.backup)
            self.assertEqual(fingerprint(self.picture.path),before.after_fingerprint)
        finally:store.close()

    def test_local_pipeline_matches_original_thresholds_and_uses_separate_thread(self):
        metrics=Metrics();pipeline=LocalPipeline(metrics)
        owner=threading.get_ident();threads=[]
        original=pipeline._compute
        def compute(path):threads.append(threading.get_ident());return original(path)
        pipeline._compute=compute
        try:
            pipeline.prefetch(self.picture.path);pipeline.prefetch(self.base/'large.png')
            expected=assess(self.picture.path,self.base/'large.png')
            actual=pipeline.assess(self.picture.path,self.base/'large.png')
            self.assertEqual(actual,expected)
            self.assertTrue(all(t!=owner for t in threads))
            self.assertGreater(metrics.snapshot()['counts']['feature_hit'],0)
        finally:pipeline.close()

    def test_cpu_prefetch_does_not_block_the_next_network_step(self):
        pipeline=LocalPipeline(Metrics());started=threading.Event();release=threading.Event()
        original=pipeline._compute
        def compute(path):started.set();release.wait(3);return original(path)
        pipeline._compute=compute
        try:
            pipeline.prefetch(self.picture.path)
            self.assertTrue(started.wait(2))
            # The network/browser owner remains free while a CPU operation is still blocked.
            self.assertFalse(next(iter(pipeline.jobs.values())).done())
            release.set()
            self.assertTrue(pipeline.assess(self.picture.path,self.picture.path).matched)
        finally:release.set();pipeline.close()

    def test_local_file_change_invalidates_feature_cache(self):
        pipeline=LocalPipeline(Metrics())
        try:
            self.assertTrue(pipeline.assess(self.picture.path,self.base/'large.png').matched)
            from PIL import Image
            Image.new('RGB',(150,100),'black').save(self.picture.path)
            self.assertFalse(pipeline.assess(self.picture.path,self.base/'large.png').matched)
        finally:pipeline.close()

    def test_unchanged_file_is_hashed_once_per_pipeline(self):
        from image_upgrader import local_pipeline as module
        pipeline=LocalPipeline(Metrics());calls=[]
        original=module.fingerprint
        def counted(path):calls.append(str(path));return original(path)
        try:
            with patch('image_upgrader.local_pipeline.fingerprint',side_effect=counted):
                pipeline.assess(self.picture.path,self.base/'large.png')
                pipeline.assess(self.picture.path,self.base/'large.png')
        finally:pipeline.close()
        self.assertEqual(calls.count(str(self.picture.path)),1)
        self.assertEqual(calls.count(str(self.base/'large.png')),1)

    def test_metrics_resume_and_cache_rate_are_saved(self):
        first=self.run_batch()
        store=BatchStore(self.root)
        try:
            data=store.metrics_get(first['batch_id'],'image')
            self.assertEqual(data['counts']['query_request'],1)
            self.assertGreater(data['seconds']['local_compute'],0)
            self.assertEqual(data['query_hit_rate'],0)
            resumed=Metrics(data).snapshot()
            self.assertGreaterEqual(resumed['elapsed'],data['elapsed'])
            self.assertIn('后台解码/哈希计算',Path(first['metrics_report']).read_text(encoding='utf-8-sig'))
        finally:store.close()

    def test_failure_categories_do_not_confuse_tls_or_permission_with_network(self):
        for reason,kind in [('TLS CERTIFICATE_VERIFY_FAILED','access'),('HTTP 403 Cloudflare','access'),
                            ('HTTP 429','rate'),('未登录','login'),('连接超时 HTTP 503','network'),
                            ('目标文件已存在','file'),('内容无法明确','other')]:
            self.assertEqual(classify(reason),kind)


class WatchTests(unittest.TestCase):
    def test_only_stable_new_file_enqueued_and_changes_restart_timer(self):
        clock=[0];state={'old.png':(100,1)}
        watcher=StableDirectoryWatch(Path.cwd(),clock=lambda:clock[0])
        with patch.object(watcher,'snapshot',side_effect=lambda:dict(state)):
            self.assertEqual(watcher.poll(),[])
            state['new.png']=(20,1);clock[0]=1;self.assertEqual(watcher.poll(),[])
            state['new.png']=(40,2);clock[0]=4;self.assertEqual(watcher.poll(),[])
            clock[0]=7;self.assertEqual(watcher.poll(),[])
            clock[0]=8;self.assertEqual(watcher.poll(),[('new.png',(40,2))])
            self.assertEqual(watcher.poll(),[])
            state.pop('new.png');watcher.poll();state['new.png']=(40,2);watcher.poll()
            clock[0]=13;self.assertEqual(watcher.poll(),[('new.png',(40,2))])

    def test_excludes_hidden_backup_and_empty_copy(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root=Path(temp)
            for name in ('normal.png','.hidden.png'):(root/name).write_bytes(b'data')
            (root/BACKUP_DIR).mkdir();(root/BACKUP_DIR/'original.png').write_bytes(b'data')
            watcher=StableDirectoryWatch(root)
            self.assertEqual(set(watcher.snapshot()),{str(root/'normal.png')})

    def test_unexpected_poll_error_is_reported_and_loop_continues(self):
        calls=[];errors=[]
        service=WatchService(Path.cwd(),lambda items:None,errors.append)
        def poll():
            calls.append(1)
            if len(calls)==1:raise ValueError('boom')
            return []
        def wait(seconds):return len(calls)>=2
        with patch.object(service.watch,'poll',side_effect=poll),patch.object(service.stop_event,'wait',side_effect=wait):
            service.run()
        self.assertTrue(any('boom' in message for message in errors))
        self.assertGreaterEqual(len(calls),2)


class EfficiencyUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):cls.app=QApplication.instance() or QApplication([])

    def setUp(self):
        from image_upgrader.app import Window
        self.temp=tempfile.TemporaryDirectory(dir=Path.cwd());self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        profiles_patch=patch('image_upgrader.app.PROFILES',self.root/'profiles')
        profiles_patch.start();self.addCleanup(profiles_patch.stop)
        scene((150,100)).save(self.root/'local.png');scene((600,400)).save(self.root/'large.png')
        self.picture=inspect_picture(self.root/'local.png')
        with patch('image_upgrader.app.get_api_key',return_value=''):
            self.window=Window()
        self.window.root,self.window.store=self.root,TagStore(self.root)
        self.window.api_pool.set_keys('fixture')
        self.addCleanup(self.window.close)

    def test_watch_default_off_busy_defers_and_selected_paths_preserved(self):
        self.assertFalse(self.window.watch_switch.isChecked())
        with patch('image_upgrader.app.WatchService'):
            self.window.watch_switch.setChecked(True)
        stat=self.picture.path.stat()
        self.window.new_watch_items([(str(self.picture.path),(stat.st_size,stat.st_mtime_ns))])
        with patch.object(self.window,'task_running',return_value=True),patch.object(self.window,'start_auto') as start:
            self.window.dispatch_automation();start.assert_not_called()
        with patch.object(self.window,'start_auto') as start:
            self.window.dispatch_automation()
            self.assertEqual(start.call_args.kwargs['pictures'],[self.picture.path])
            self.assertTrue(start.call_args.kwargs['tag_only'])

    def test_pause_holds_automation_and_no_retry_for_access_block(self):
        self.window.batch_active=True;self.window.batch_control=BatchControl()
        self.window.pause_auto()
        self.assertTrue(self.window.automation_hold)
        self.window.batch_active=False
        with patch.object(self.window,'start_auto') as start:
            self.window.dispatch_automation();start.assert_not_called()

    def test_login_retry_attempts_matching_site_once_per_event(self):
        store=self.window.store
        store.track_retry(self.picture,'image','无法访问','Pixiv HTTP 403','a',P);store.connection.commit()
        self.window.login_retry_sites=['Pixiv']
        with patch.object(self.window,'start_auto') as start:
            self.assertTrue(self.window.retry_logged_site('Pixiv'))
            self.assertEqual(start.call_args.kwargs['retry'],RetrySpec('access','Pixiv'))
            self.assertFalse(self.window.retry_logged_site('Pixiv'))
            self.assertEqual(start.call_count,1)

    def test_quick_review_synchronized_zoom_confirm_next_and_typing_guard(self):
        from image_upgrader.review import ReviewDialog
        candidate=replace(import_candidate(self.root/'large.png',self.root,D),platform='Danbooru',managed=True)
        item=BatchItemResult(self.picture,'待人工','test',candidates=[candidate])
        action=Mock();dialog=ReviewDialog([item,replace(item)],action)
        try:
            dialog.show();self.app.processEvents();dialog.fit();dialog.zoom(4)
            self.assertAlmostEqual(dialog.left.transform().m11()/dialog.left.base_scale,4)
            self.assertAlmostEqual(dialog.right.transform().m11()/dialog.right.base_scale,4)
            dialog.left.panRequested.emit(.8,.4)
            self.assertAlmostEqual(dialog.right.horizontalScrollBar().value()/max(1,dialog.right.horizontalScrollBar().maximum()),.8,places=1)
            dialog.confirm();self.assertEqual(len(dialog.items),1);action.assert_called_once()
            dialog.skip();self.assertEqual(len(dialog.items),1)
        finally:dialog.close()
        tag_dialog=ReviewDialog([TagResult(self.picture,'待人工',candidates=[candidate])],Mock(),tag_mode=True,
                                load_tags=lambda *_:['blue_sky'])
        try:
            tag_dialog.show();tag_dialog.editor.setFocus();self.app.processEvents()
            action=Mock();tag_dialog.shortcut_action(action);action.assert_not_called()
            from PySide6.QtTest import QTest
            from PySide6.QtCore import Qt
            tag_dialog.editor.selectAll()
            QTest.keyClicks(tag_dialog.editor,'jks+0-')
            QTest.keyClick(tag_dialog.editor,Qt.Key.Key_Return)
            QTest.keyClicks(tag_dialog.editor,'next')
            self.assertEqual(tag_dialog.editor.toPlainText(),'jks+0-\nnext')
        finally:tag_dialog.close()

    def test_review_missing_metadata_does_not_save_empty_tags(self):
        from image_upgrader.review import ReviewDialog
        candidate=replace(import_candidate(self.root/'large.png',self.root,D),platform='Danbooru')
        action=Mock();dialog=ReviewDialog([TagResult(self.picture,'待人工',candidates=[candidate])],action,tag_mode=True,
                                         load_tags=Mock(side_effect=ValueError('No metadata')))
        try:dialog.confirm();action.assert_not_called()
        finally:dialog.close()

    def test_offline_network_retry_waits_without_starting(self):
        self.window.store.track_retry(self.picture,'image','无法访问','连接超时','batch')
        self.window.store.connection.execute('UPDATE retry_queue SET due=0');self.window.store.connection.commit()
        self.window.retry_network.setChecked(True)
        with patch('image_upgrader.app.network_available',return_value=False),patch.object(self.window,'start_auto') as start:
            self.window.dispatch_automation();start.assert_not_called()

    def test_actual_worker_consumes_watch_queue_and_updates_metrics_on_gui_thread(self):
        from PySide6.QtCore import QEventLoop,QTimer
        threads=[]
        owner=threading.get_ident()
        class Sessions:
            def __init__(self,*args,**kwargs):pass
            def __enter__(self):return self
            def __exit__(self,*args):pass
            def fetch(session,url,picture,folder,retry):
                threads.append(threading.get_ident())
                return [replace(import_candidate(self.root/'large.png',folder,url),platform='Danbooru')]
            def metadata(session,url):return SourceMetadata(url,'Danbooru',[Tag('blue_sky')])
        with patch('image_upgrader.app.WatchService'):
            self.window.watch_switch.setChecked(True)
        stat=self.picture.path.stat()
        self.window.new_watch_items([(str(self.picture.path),(stat.st_size,stat.st_mtime_ns))])
        loop=QEventLoop();self.window.thread.finished.connect(loop.quit)
        from image_upgrader.tagger import TagRunner as RealTagRunner
        with patch.object(self.window.api_pool,'search',return_value=SearchOutcome([SearchResult(D,'Danbooru',95)])), \
             patch('image_upgrader.app.TagRunner',side_effect=lambda *args,**kwargs:RealTagRunner(*args,**kwargs,source_factory=Sessions)):
            self.window.dispatch_automation()
            QTimer.singleShot(6000,loop.quit);loop.exec();self.app.processEvents()
        self.assertFalse(self.window.task_running())
        self.assertTrue(sidecar(self.picture.path).is_file())
        self.assertEqual(self.window.store.watch_pending(),[])
        self.assertTrue(threads and all(t!=owner for t in threads))
        self.assertEqual(self.window.last_metrics['counts']['query_request'],1)


if __name__=='__main__':unittest.main()
