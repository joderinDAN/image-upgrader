import json
import shutil
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from image_upgrader.batch import BatchOptions
from image_upgrader.batch_store import BatchItemResult
from image_upgrader.core import BACKUP_DIR, fingerprint, import_candidate, inspect_picture, restore_picture
from image_upgrader.folder_progress import scan_with_progress
from image_upgrader.progress_transfer import import_progress
from image_upgrader.tag_store import TagStore, sidecar
from image_upgrader.tags import Tag, TagResult
from test_batch import scene


class ProgressTransferTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base=Path(self.temp.name); self.old=self.base/'old'; self.new=self.base/'new'
        self.old.mkdir(); self.new.mkdir()
        scene((300,200)).save(self.old/'local.png')
        self.original=inspect_picture(self.old/'local.png')
        self.store=TagStore(self.old)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def record(self,status="无需替换",picture=None):
        picture=picture or self.original
        batch=self.store.create_batch(BatchOptions(),[picture])
        item=BatchItemResult(picture,status,source_url="https://www.pixiv.net/artworks/123")
        self.store.write_result(batch,item)
        self.store.set_batch_status(batch,"completed")
        return batch,item

    def moved(self,name="renamed.png",source=None):
        path=self.new/name
        path.parent.mkdir(parents=True,exist_ok=True)
        shutil.move(str(source or self.original.path),path)
        return inspect_picture(path)

    def upgrade(self):
        scene((1200,800)).save(self.base/'large.jpg')
        batch=self.store.create_batch(BatchOptions(),[self.original])
        candidate=replace(import_candidate(self.base/'large.jpg',self.old),platform="Pixiv")
        item=self.store.replace_safely(batch,self.original,candidate)
        self.store.set_batch_status(batch,"completed")
        candidate.local_path.unlink(missing_ok=True)
        return item

    def test_move_and_rename_matches_content_and_skips_next_batch(self):
        self.record()
        self.store.cache_put(self.original.fingerprint,"query",{"engine":"IQDB","results":[],"status":"not_found","message":"test"})
        picture=self.moved()
        before=self.store.rows()
        result=import_progress(self.old,self.new)
        self.assertEqual(result['images'],1)
        destination=TagStore(self.new)
        try:
            self.assertEqual(destination.result_for(picture).status,"无需替换")
            self.assertFalse(destination.needs_processing(picture))
            self.assertIsNotNone(destination.cache_get(picture.fingerprint,"query"))
        finally: destination.close()
        self.assertEqual(self.store.rows(),before)

    def test_parent_scan_discovers_moved_child_markers_and_keeps_new_pictures(self):
        self.upgrade()
        current = self.old / 'local.jpg'
        self.store.write_tags(TagResult(inspect_picture(current), tags=[Tag('creator', 'artist')]))
        self.store.close()
        first = self.new / 'first'
        shutil.move(self.old, first)
        second = self.new / 'nested' / 'second'
        second.mkdir(parents=True)
        scene((420, 290)).save(second / 'done.png')
        child = TagStore(second)
        child_picture = inspect_picture(second / 'done.png')
        child.save(child_picture.path, child_picture.fingerprint, '分辨率相同')
        child.close()
        scene((450, 330)).save(first / 'new.png')
        destination = TagStore(self.new)
        try:
            with patch('image_upgrader.progress_transfer.scan', side_effect=AssertionError('extra scan')):
                pictures = scan_with_progress(destination, None, lambda: False, lambda _: None)
            by_name = {p.path.name: p for p in pictures}
            self.assertEqual(set(by_name), {'local.jpg', 'done.png', 'new.png'})
            upgraded = destination.result_for(by_name['local.jpg'])
            self.assertEqual(upgraded.status, '已替换')
            self.assertEqual(fingerprint(Path(upgraded.backup)), self.original.fingerprint)
            self.assertEqual(destination.result(by_name['local.jpg'].path).status, '已保存')
            self.assertFalse(destination.needs_processing(by_name['done.png']))
            self.assertTrue(destination.needs_processing(by_name['new.png']))
            with patch('image_upgrader.folder_progress.inspect_picture', side_effect=AssertionError('extra decode')), \
                    patch('image_upgrader.folder_progress.import_progress', side_effect=AssertionError('extra import')):
                self.assertCountEqual(scan_with_progress(destination, None, lambda: False, lambda _: None), pictures)
        finally:
            destination.close()

    def test_parent_scan_only_reopens_changed_pictures_and_updates_child_progress(self):
        self.record()
        self.store.close()
        child = self.new / 'child'
        shutil.move(self.old, child)
        destination = TagStore(self.new)
        try:
            old, = scan_with_progress(destination, None, lambda: False, lambda _: None)
            scene((320, 220)).save(old.path)
            added = child / 'added.png'
            scene((450, 330)).save(added)
            child_store = TagStore(child)
            try:
                child_store.save(added, fingerprint(added), '无需替换')
            finally:
                child_store.close()
            with patch('image_upgrader.folder_progress.inspect_picture', wraps=inspect_picture) as inspected:
                pictures = scan_with_progress(destination, None, lambda: False, lambda _: None)
            self.assertEqual({call.args[0] for call in inspected.call_args_list}, {old.path, added})
            states = {p.path: destination.needs_processing(p) for p in pictures}
            self.assertEqual(states, {old.path: True, added: False})
        finally:
            destination.close()

    def test_same_filename_with_changed_content_does_not_inherit_status(self):
        self.record(); scene((400,300)).save(self.new/'local.png')
        result=import_progress(self.old,self.new)
        self.assertEqual(result['images'],0)
        self.assertEqual(result['unmatched'],1)

    def test_cross_format_upgrade_copies_backup_and_restores_new_location(self):
        upgraded=self.upgrade(); picture=self.moved('changed.jpg',Path(upgraded.current_path))
        result=import_progress(self.old,self.new)
        self.assertEqual((result['images'],result['backups']),(1,1))
        destination=TagStore(self.new)
        try:
            item=destination.result_for(picture)
            self.assertEqual(item.picture.path,self.new/'changed.png')
            self.assertEqual(item.current_path,str(picture.path))
            self.assertEqual(item.after_fingerprint,picture.fingerprint)
            self.assertTrue(Path(item.backup).is_relative_to(self.new))
            self.assertEqual(fingerprint(Path(item.backup)),self.original.fingerprint)
            restore_picture(item.picture.path,Path(item.current_path),Path(item.backup))
            self.assertEqual(fingerprint(self.new/'changed.png'),self.original.fingerprint)
            self.assertFalse(picture.path.exists())
            self.assertTrue(Path(upgraded.backup).exists())
        finally: destination.close()

    def test_duplicate_targets_receive_independent_backups(self):
        upgraded=self.upgrade(); picture=self.moved('first.jpg',Path(upgraded.current_path))
        shutil.copyfile(picture.path,self.new/'second.jpg')
        result=import_progress(self.old,self.new)
        self.assertEqual(result['backups'],2)
        destination=TagStore(self.new)
        try:
            items=[destination.result_for(inspect_picture(self.new/name)) for name in ['first.jpg','second.jpg']]
            self.assertNotEqual(items[0].backup,items[1].backup)
            self.assertTrue(all(Path(r.backup).exists() for r in items))
        finally: destination.close()

    def test_changed_backup_preserves_completed_state_but_disables_restore(self):
        upgraded=self.upgrade(); picture=self.moved('changed.jpg',Path(upgraded.current_path))
        Path(upgraded.backup).write_bytes(b'changed backup')
        result=import_progress(self.old,self.new)
        self.assertEqual((result['images'],result['backups']),(1,0))
        self.assertTrue(result['warnings'])
        destination=TagStore(self.new)
        try:
            item=destination.result_for(picture)
            self.assertEqual(item.status,'已替换')
            self.assertEqual(item.backup,'')
            self.assertFalse(destination.needs_processing(picture))
        finally: destination.close()

    def test_restore_name_collision_preserves_existing_image_and_legacy_state(self):
        upgraded=self.upgrade(); picture=self.moved('changed.jpg',Path(upgraded.current_path))
        conflict=self.new/'changed.png';scene((800,600)).save(conflict)
        other=inspect_picture(conflict)
        destination=TagStore(self.new)
        destination.save(conflict,other.fingerprint,'分辨率相同')
        destination.close()
        result=import_progress(self.old,self.new)
        self.assertTrue(result['warnings'])
        destination=TagStore(self.new)
        try:
            self.assertEqual(destination.get(conflict),(other.fingerprint,'分辨率相同'))
            self.assertEqual(fingerprint(conflict),other.fingerprint)
            self.assertEqual(destination.result_for(picture).status,'已替换')
        finally: destination.close()

    def test_whole_folder_move_with_database_rebases_stored_absolute_paths(self):
        upgraded=self.upgrade()
        self.store.close()
        moved=self.base/'whole'
        shutil.move(str(self.old),moved)
        result=import_progress(moved,moved)
        self.assertEqual((result['images'],result['backups']),(1,1))
        destination=TagStore(moved)
        try:
            item=destination.result_for(inspect_picture(moved/Path(upgraded.current_path).name))
            self.assertEqual(item.status,'已替换')
            self.assertTrue(Path(item.backup).exists())
            self.assertTrue(Path(item.backup).is_relative_to(moved))
        finally: destination.close()
        # tearDown also closes this inert replacement connection.
        self.old.mkdir(); self.store=TagStore(self.old)

    def test_tags_txt_and_manual_edits_follow_renamed_image(self):
        self.record()
        tags=self.store.write_tags(TagResult(self.original,tags=[Tag('blue_sky')]),manual_lines=['custom','artist:name'])
        picture=self.moved()
        shutil.move(str(sidecar(self.original.path)),sidecar(picture.path))
        result=import_progress(self.old,self.new)
        self.assertEqual(result['tags'],1)
        destination=TagStore(self.new)
        try:
            copied=destination.result(picture.path)
            self.assertEqual(copied.status,'已保存')
            self.assertEqual(copied.tags,tags.tags)
            self.assertFalse(destination.needs_tags(picture))
            self.assertEqual(destination.edits(picture.path),self.store.edits(self.original.path))
        finally: destination.close()

    def test_missing_or_changed_txt_keeps_records_for_review_and_does_not_write(self):
        self.store.write_tags(TagResult(self.original,tags=[Tag('blue_sky')]))
        picture=self.moved()
        sidecar(picture.path).write_text('externally changed',encoding='utf-8')
        import_progress(self.old,self.new)
        destination=TagStore(self.new)
        try:
            self.assertEqual(destination.result(picture.path).status,'待人工')
            self.assertEqual(sidecar(picture.path).read_text(),'externally changed')
            self.assertEqual(destination.result(picture.path).tags,[Tag('blue_sky')])
        finally: destination.close()

    def test_existing_destination_result_is_preserved_and_reimport_is_idempotent(self):
        self.record(); picture=self.moved()
        destination=TagStore(self.new)
        batch=destination.create_batch(BatchOptions(),[picture])
        destination.write_result(batch,BatchItemResult(picture,'已跳过','new choice'))
        destination.close()
        for _ in range(2):
            result=import_progress(self.old,self.new)
            self.assertEqual(result['images'],0)
        destination=TagStore(self.new)
        try: self.assertEqual(destination.result_for(picture).status,'已跳过')
        finally: destination.close()

    def test_conflicting_duplicate_records_are_not_guessed(self):
        self.record()
        shutil.copyfile(self.original.path,self.old/'other.png')
        self.record('已跳过',inspect_picture(self.old/'other.png'))
        self.moved('unknown.png')
        result=import_progress(self.old,self.new)
        self.assertEqual(result['images'],0)
        self.assertEqual(result['ambiguous'],1)

    def test_same_name_duplicates_use_verified_relative_path_to_disambiguate(self):
        for subfolder,status in [('a','无需替换'),('b','已跳过')]:
            path=self.old/subfolder/'same.png';path.parent.mkdir()
            shutil.copyfile(self.original.path,path)
            self.record(status,inspect_picture(path))
            self.moved(subfolder+'/same.png',path)
        result=import_progress(self.old,self.new)
        self.assertEqual(result['images'],2)
        destination=TagStore(self.new)
        try:
            for subfolder,status in [('a','无需替换'),('b','已跳过')]:
                self.assertEqual(destination.result_for(inspect_picture(self.new/subfolder/'same.png')).status,status)
        finally: destination.close()

    def test_legacy_manual_records_migrate_and_unfinished_operations_are_rejected(self):
        self.store.save(self.original.path,self.original.fingerprint,'分辨率相同',old_size='300×200')
        picture=self.moved()
        self.assertEqual(import_progress(self.old,self.new)['images'],1)
        destination=TagStore(self.new)
        try: self.assertFalse(destination.needs_processing(picture))
        finally: destination.close()
        self.store.connection.execute("INSERT INTO replacement_journal VALUES (?,?,?,?,?)",('interrupted','old','{}','prepared','now'))
        self.store.connection.commit()
        with self.assertRaisesRegex(ValueError,'未完成'):
            import_progress(self.old,self.new)

    def test_cancel_after_backup_copy_rolls_back_records_and_files(self):
        upgraded=self.upgrade(); self.moved('changed.jpg',Path(upgraded.current_path))
        cancelled=[False]
        from image_upgrader import progress_transfer as module
        real_copy=module.copy_checked
        def copied(*args,**kwargs):
            value=real_copy(*args,**kwargs); cancelled[0]=True; return value
        with patch('image_upgrader.progress_transfer.copy_checked',side_effect=copied):
            with self.assertRaisesRegex(RuntimeError,'中断'):
                import_progress(self.old,self.new,cancelled)
        destination=TagStore(self.new)
        try: self.assertEqual(destination.rows(),[])
        finally: destination.close()
        self.assertFalse(list((self.new/BACKUP_DIR/'imports').rglob('*.*')))

    def test_external_image_change_during_import_rolls_back(self):
        self.record(); picture=self.moved()
        from image_upgrader import progress_transfer as module
        real_write=module.TagStore.write_result
        def change(*args,**kwargs):
            value=real_write(*args,**kwargs)
            scene((500,400)).save(picture.path)
            return value
        with patch('image_upgrader.progress_transfer.TagStore.write_result',side_effect=change,autospec=True):
            with self.assertRaisesRegex(ValueError,'发生变化'):
                import_progress(self.old,self.new)
        destination=TagStore(self.new)
        try: self.assertEqual(destination.rows(),[])
        finally: destination.close()

    def test_manual_candidates_are_copied_and_preview_safe(self):
        batch,item=self.record('待人工')
        candidate=replace(import_candidate(self.original.path,self.old),platform='Pixiv')
        item.candidates=[candidate]
        self.store.write_result(batch,item)
        picture=self.moved()
        import_progress(self.old,self.new)
        destination=TagStore(self.new)
        try:
            copied=destination.result_for(picture).candidates[0]
            self.assertTrue(copied.managed)
            self.assertTrue(copied.local_path.is_relative_to(self.new/BACKUP_DIR/'cache'))
            self.assertEqual(fingerprint(copied.local_path),picture.fingerprint)
            destination.prune_cache()
            self.assertTrue(copied.local_path.exists())
            destination.prune_cache(clear_review=True)
            self.assertFalse(copied.local_path.exists())
        finally: destination.close()

    def test_import_worker_refreshes_gui_using_its_own_database_connection(self):
        import os
        os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QEventLoop,QTimer
        from image_upgrader.app import Window,transfer_job
        self.record(); self.moved()
        app=QApplication.instance() or QApplication([])
        with patch('image_upgrader.app.get_api_key',return_value=''):
            window=Window()
        window.root=self.new;window.store=TagStore(self.new)
        loop=QEventLoop()
        window.thread.finished.connect(loop.quit)
        try:
            window.browser_connection.setChecked(True)
            self.assertTrue(window.api_pool.browser_mode)
            self.assertIn('SauceNAO',[window.site.itemText(i) for i in range(window.site.count())])
            window.lock_transfer_controls(True)
            window.background(transfer_job,(self.old,self.new,[False]),window.progress_imported,window.transfer_failed)
            QTimer.singleShot(10000,loop.quit)
            loop.exec();app.processEvents()
            self.assertFalse(window.thread.isRunning())
            self.assertFalse(window.transfer_active)
            self.assertEqual(window.files.count(),1)
            self.assertIn('无需替换',window.files.item(0).text())
            self.assertIn('导入完成',window.log.toPlainText())
        finally: window.close()

    def test_thousand_images_reuse_one_scan_and_report_all_stages(self):
        from image_upgrader.app import transfer_job
        from image_upgrader import progress_transfer as module
        self.record()
        content = self.original.path.read_bytes()
        for index in range(1100):
            (self.new / f'image-{index:04}.png').write_bytes(content)
        messages = []
        start = time.monotonic()
        with patch('image_upgrader.progress_transfer.scan', wraps=module.scan) as scanned, \
                patch('image_upgrader.app.scan_job', side_effect=AssertionError('second scan')):
            summary,pictures,skipped = transfer_job(self.old,self.new,[False],messages.append)
        self.assertEqual(scanned.call_count, 1)
        self.assertEqual((summary['images'],len(pictures)),(1100,1100))
        self.assertTrue(all(Path(path).name==BACKUP_DIR for path,reason in skipped))
        for stage in range(1,6):
            self.assertTrue(any(f'导入 {stage}/5' in message for message in messages))
        self.assertTrue(any('1100/1100' in message for message in messages))
        destination = TagStore(self.new)
        try:
            plan = destination.connection.execute('EXPLAIN QUERY PLAN SELECT data FROM batch_items WHERE original=? OR current_path=?',('x','x')).fetchall()
            self.assertTrue(any('batch_original_path' in row[-1] for row in plan))
            self.assertTrue(any('batch_current_path' in row[-1] for row in plan))
            self.assertEqual(len(destination.rows()),1100)
        finally: destination.close()
        print(f'1100-image import including fingerprint verification: {time.monotonic()-start:.2f}s (test fixtures)')

    def test_cancel_at_scan_start_rolls_back_without_silent_wait(self):
        self.record();self.moved()
        cancelled,messages=[False],[]
        def notify(message):
            messages.append(message)
            if '导入 3/5' in message:cancelled[0]=True
        with self.assertRaisesRegex(RuntimeError,'中断'):
            import_progress(self.old,self.new,cancelled,notify)
        destination=TagStore(self.new)
        try:self.assertEqual(destination.rows(),[])
        finally:destination.close()
        self.assertTrue(any('已回滚' in message for message in messages))

    def test_copy_and_hash_can_be_cancelled_between_megabyte_chunks(self):
        from image_upgrader.progress_transfer import copy_checked
        source=self.base/'large.bin';source.write_bytes(b'x'*(3*1024*1024))
        target=self.base/'temporary.part';cancelled=[False]
        def check():
            if cancelled[0]:raise RuntimeError('中断')
        with self.assertRaisesRegex(RuntimeError,'中断'):
            copy_checked(source,target,check,lambda message:cancelled.__setitem__(0,True))
        self.assertEqual(target.stat().st_size,1024*1024)
        calls=[]
        def hash_check():
            calls.append(1)
            if len(calls)==2:raise RuntimeError('中断')
        with self.assertRaisesRegex(RuntimeError,'中断'):
            fingerprint(source,check=hash_check)
        self.assertEqual(len(calls),2)
        self.assertEqual(source.stat().st_size,3*1024*1024)

    def test_old_history_is_not_decoded_when_latest_record_is_available(self):
        batch,item=self.record()
        # Historical payload can be large or use obsolete fields; it is not the latest state.
        self.store.connection.execute('UPDATE batch_items SET data=?',('{"obsolete":true}',))
        self.store.connection.commit()
        self.record('分辨率相同')
        picture=self.moved()
        result=import_progress(self.old,self.new)
        self.assertEqual(result['images'],1)
        destination=TagStore(self.new)
        try:self.assertEqual(destination.result_for(picture).status,'分辨率相同')
        finally:destination.close()

    def test_gui_cancel_releases_transfer_controls_and_rolls_back(self):
        from PySide6.QtWidgets import QApplication
        from PySide6.QtCore import QEventLoop,QTimer
        from image_upgrader.app import Window,transfer_job
        from image_upgrader import progress_transfer as module
        self.record();self.moved()
        app=QApplication.instance() or QApplication([])
        with patch('image_upgrader.app.get_api_key',return_value=''):
            window=Window()
        window.key_timer.stop();window.automation_timer.stop()
        window.root,window.store=self.new,TagStore(self.new)
        entered=threading.Event()
        real_scan=module.scan
        def waiting(*args,**kwargs):
            entered.set()
            while not window.cancelled[0]:time.sleep(.01)
            kwargs['check']()
            yield from real_scan(*args,**kwargs)
        timer=QTimer();timer.setInterval(10)
        timer.timeout.connect(lambda:window.stop() if entered.is_set() else None)
        try:
            with patch('image_upgrader.progress_transfer.scan',side_effect=waiting):
                window.lock_transfer_controls(True)
                self.assertEqual(window.progress.maximum(),0)
                window.background(transfer_job,(self.old,self.new,window.cancelled),window.progress_imported,window.transfer_failed)
                loop=QEventLoop();window.thread.finished.connect(loop.quit)
                timer.start();QTimer.singleShot(5000,loop.quit);loop.exec();app.processEvents()
            self.assertFalse(window.task_running())
            self.assertFalse(window.transfer_active)
            self.assertTrue(window.rescan_button.isEnabled())
            self.assertNotEqual(window.primary_button.text(),'导入记录中…')
            self.assertIn('已回滚',window.log.toPlainText())
            self.assertEqual(window.store.rows(),[])
        finally:
            timer.stop();window.close();app.processEvents()


if __name__=='__main__': unittest.main()
