import os
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PIL import Image
from PySide6.QtCore import QEventLoop, QPoint, QTimer, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from image_upgrader.app import Window
from image_upgrader.batch import BatchControl, BatchOptions
from image_upgrader.batch_store import BatchItemResult
from image_upgrader.core import import_candidate, inspect_picture
from image_upgrader.saucenao import SauceNAOKeyPool
from image_upgrader.search_router import with_iqdb
from image_upgrader.tag_store import TagStore
from image_upgrader.tags import TagResult


class WorkspaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        self.root = self.base / 'images'
        self.root.mkdir()
        Image.new('RGB', (120, 80), '#336699').save(self.root / 'one.png')
        Image.new('RGB', (80, 120), '#663399').save(self.root / 'two.png')
        self.profiles_patch = patch('image_upgrader.app.PROFILES', self.base / 'profiles')
        self.profiles_patch.start()
        with patch('image_upgrader.app.get_api_key', return_value=''):
            self.window = Window()
        self.window.key_timer.stop()
        self.window.automation_timer.stop()

    def tearDown(self):
        if self.window.task_running():
            if self.window.batch_control:
                self.window.batch_control.request('stopped')
            self.window.login_stop.set()
            self.wait_for_job()
        self.window.close()
        self.app.processEvents()
        self.profiles_patch.stop()
        self.temp.cleanup()

    def attach_directory(self):
        w = self.window
        w.root, w.store = self.root, TagStore(self.root)
        w.folder.setText(str(self.root))
        w.scanned(([inspect_picture(self.root / name) for name in ('one.png', 'two.png')], []))
        w.files.setCurrentRow(0)
        w.refresh_resume_state()
        w.update_workspace_controls()

    def enable_pool(self):
        self.window.api_pool = with_iqdb(SauceNAOKeyPool('unit-test-key'))

    def wait_for_job(self):
        w = self.window
        loop = QEventLoop()
        timeout = QTimer()
        timeout.setSingleShot(True)
        timeout.timeout.connect(loop.quit)
        w.thread.finished.connect(loop.quit)
        timeout.start(5000)
        if w.task_running():
            loop.exec()
        timeout.stop()
        w.thread.finished.disconnect(loop.quit)
        self.app.processEvents()
        self.assertFalse(w.task_running(), 'worker did not finish')

    def test_workspace_actions_and_collapsed_details(self):
        w = self.window
        w.show()
        self.app.processEvents()
        self.assertFalse(w.task_toolbar.isHidden())
        for widget in (w.manual_toolbar, w.review_toolbar, w.source_panel, w.run_details):
            self.assertTrue(widget.isHidden())
        self.assertEqual(w.processing_mode.currentData(), 'image')
        w.workspaces.setCurrentIndex(1)
        self.assertTrue(w.task_toolbar.isHidden())
        self.assertFalse(w.manual_toolbar.isHidden())
        self.assertFalse(w.source_panel.isHidden())
        w.workspaces.setCurrentIndex(2)
        self.assertFalse(w.review_toolbar.isHidden())
        self.assertTrue(w.manual_toolbar.isHidden())
        w.log_toggle.click()
        self.assertFalse(w.run_details.isHidden())
        w.log_toggle.click()
        self.assertTrue(w.run_details.isHidden())
        w.open_settings(1)
        self.assertTrue(w.settings_dialog.isVisible())
        self.assertFalse(w.settings_dialog.isModal())
        self.assertEqual(w.settings_tabs.currentIndex(), 1)

    def test_manual_click_preserves_scrolled_list_and_preview_layout(self):
        w = self.window
        self.attach_directory()
        for index in range(80):
            path = self.root / f'{index:03d}_image_with_a_long_name.png'
            path.write_bytes((self.root / ('one.png' if index % 2 else 'two.png')).read_bytes())
        w.scanned(([inspect_picture(path) for path in sorted(self.root.glob('*.png'))], []))
        w.workspaces.setCurrentIndex(1)
        w.resize(1320, 850)
        w.show()
        self.app.processEvents()
        w.files.setCurrentRow(0)
        self.app.processEvents()
        scroll = w.files.verticalScrollBar()
        scroll.setValue(scroll.maximum() // 2)
        self.app.processEvents()
        for _ in range(6):
            top = w.files.itemAt(QPoint(6, 6))
            position = scroll.value()
            row = w.files.row(top) + 2
            point = w.files.visualItemRect(w.files.item(row)).center()
            QTest.mouseClick(w.files.viewport(), Qt.MouseButton.LeftButton, pos=point)
            self.app.processEvents()
            self.assertEqual(w.files.currentRow(), row)
            self.assertEqual(scroll.value(), position)
            self.assertIs(w.files.itemAt(QPoint(6, 6)), top)
            w.refresh_file_statuses()
            self.app.processEvents()
            self.assertEqual(scroll.value(), position)
            scroll.setValue(position + 2)
            self.app.processEvents()

    def test_selecting_directory_scans_new_images_automatically(self):
        w = self.window
        with patch('image_upgrader.app.QFileDialog.getExistingDirectory', return_value=str(self.root)):
            w.choose_button.click()
        self.assertFalse(w.choose_button.isEnabled())
        self.assertFalse(w.stop_button.isHidden())
        self.wait_for_job()
        self.assertEqual(w.files.count(), 2)
        self.assertTrue(w.choose_button.isEnabled())
        self.assertEqual(w.primary_button.text(), '开始处理')

    def test_only_explicit_rescan_extends_paused_image_combined_and_tag_queues(self):
        self.attach_directory()
        w=self.window
        original=w.pictures[0]
        image=w.store.create_batch(BatchOptions(),[original])
        w.store.set_batch_status(image,'paused')
        combined=w.store.create_batch(BatchOptions(write_tags=True),[original])
        w.store.set_batch_status(combined,'paused')
        tags=w.store.create_tag_batch([original])
        w.store.tag_batch_status(tags,'paused')
        Image.new('RGB',(32,32),'green').save(self.root/'added.png')
        w.start_scan()
        self.wait_for_job()
        self.assertEqual(len(w.store.items(image)),1)
        self.assertEqual(len(w.store.items(combined)),1)
        self.assertEqual(len(w.store.tag_items(tags)),1)
        for _ in range(2):
            w.rescan_button.click()
            self.wait_for_job()
            self.assertEqual(w.files.count(),3)
            for batch in (image,combined):
                self.assertEqual(len(w.store.items(batch)),3)
                self.assertEqual(w.store.connection.execute('SELECT status FROM batches WHERE id=?',(batch,)).fetchone()[0],'paused')
            self.assertEqual(len(w.store.tag_items(tags)),3)
            self.assertEqual(w.store.connection.execute('SELECT status FROM tag_batches WHERE id=?',(tags,)).fetchone()[0],'paused')

    def test_primary_dispatches_all_three_modes_in_worker_thread(self):
        self.attach_directory()
        self.enable_pool()
        w = self.window
        worker_threads = []

        class Runner:
            def run(runner):
                worker_threads.append(threading.get_ident())
                return dict(batch_id='simulated', status='completed', counts={}, report='', reason='')

        for mode, target, write_tags in (('image', 'BatchRunner', False), ('combined', 'BatchRunner', True),
                                         ('tag', 'TagRunner', None)):
            w.processing_mode.setCurrentIndex(w.processing_mode.findData(mode))
            with patch('image_upgrader.app.' + target, return_value=Runner()) as factory:
                w.primary_button.click()
                if write_tags is not None:
                    self.assertEqual(factory.call_args.kwargs['options'].write_tags, write_tags)
                self.assertIsNone(factory.call_args.kwargs['batch_id'])
                self.wait_for_job()
            self.assertFalse(w.batch_active)
            self.assertTrue(w.primary_button.isEnabled())
        self.assertEqual(len(worker_threads), 3)
        self.assertTrue(all(value != threading.get_ident() for value in worker_threads))
        self.assertEqual(w.details.currentIndex(), 1)

    def test_pause_stop_accessible_after_changing_workspace(self):
        self.attach_directory()
        w = self.window
        w.batch_control = BatchControl()
        w.lock_batch_controls(True)
        self.assertEqual(w.primary_button.text(), '暂停')
        self.assertFalse(w.choose_button.isEnabled())
        w.workspaces.setCurrentIndex(1)
        self.assertFalse(w.task_toolbar.isHidden())
        self.assertFalse(w.manual_buttons['search'].isEnabled())
        w.primary_button.click()
        self.assertEqual(w.batch_control.action, 'paused')
        self.assertEqual(w.primary_button.text(), '正在暂停…')
        self.assertFalse(w.primary_button.isEnabled())
        self.assertTrue(w.stop_button.isEnabled())
        w.stop_button.click()
        self.assertEqual(w.batch_control.action, 'stopped')
        self.assertEqual(w.primary_button.text(), '正在停止…')
        self.assertFalse(w.stop_button.isEnabled())
        w.lock_batch_controls(False)
        w.workspace_finished()

    def test_each_mode_continues_its_own_checkpoint(self):
        self.attach_directory()
        w = self.window
        picture = w.pictures[0]
        image = w.store.create_batch(BatchOptions(), [picture])
        w.store.set_batch_status(image, 'paused')
        combined = w.store.create_batch(BatchOptions(write_tags=True), [picture])
        w.store.set_batch_status(combined, 'paused')
        tags = w.store.create_tag_batch([picture])
        w.store.tag_batch_status(tags, 'stopped')
        for mode, batch in (('image', image), ('combined', combined), ('tag', tags)):
            w.processing_mode.setCurrentIndex(w.processing_mode.findData(mode))
            w.refresh_resume_state()
            w.update_workspace_controls()
            self.assertEqual(w.selected_resume()[0], batch)
            self.assertEqual(w.primary_button.text(), '继续处理')
            self.assertEqual(w.stop_button.isHidden(), mode == 'tag')
            with patch.object(w, 'start_auto') as start:
                w.primary_button.click()
                start.assert_called_once_with(resume=True, fresh=False, tag_only=mode == 'tag')

    def test_real_stop_of_paused_checkpoint_saves_report_without_accessing_sources(self):
        self.attach_directory()
        w = self.window
        batch = w.store.create_batch(BatchOptions(), w.pictures)
        w.store.set_batch_status(batch, 'paused')
        other = w.store.create_batch(BatchOptions(write_tags=True), w.pictures)
        w.store.set_batch_status(other, 'paused')
        w.refresh_resume_state()
        w.update_workspace_controls()
        with patch.object(w.api_pool, 'search', side_effect=AssertionError('unexpected query')), \
             patch('image_upgrader.sources.SourceSessionManager.__enter__', side_effect=AssertionError('unexpected browser')):
            w.stop_button.click()
            self.wait_for_job()
        status, report = w.store.connection.execute('SELECT status,report FROM batches WHERE id=?', (batch,)).fetchone()
        self.assertEqual(status, 'stopped')
        self.assertEqual(w.store.connection.execute('SELECT status FROM batches WHERE id=?', (other,)).fetchone()[0], 'paused')
        self.assertTrue(Path(report).is_file())
        self.assertEqual(w.primary_button.text(), '继续处理')
        self.assertTrue(w.stop_button.isHidden())

    def test_mismatched_mode_starts_fresh_and_keeps_previous_checkpoint(self):
        self.attach_directory()
        w = self.window
        batch = w.store.create_batch(BatchOptions(write_tags=True), w.pictures)
        w.store.set_batch_status(batch, 'paused')
        w.refresh_resume_state()
        w.update_workspace_controls()
        self.assertEqual(w.primary_button.text(), '开始处理')
        self.assertIn('另开任务', w.task_hint.text())
        with patch.object(w, 'start_auto') as start:
            w.primary_button.click()
            start.assert_called_once_with(resume=False, fresh=True, tag_only=False)
        self.assertEqual(w.store.unfinished_batch(write_tags=True), batch)

    def test_combined_filter_matches_either_dimension_and_scoped_button(self):
        self.attach_directory()
        w = self.window
        first, second = w.pictures
        batch = w.store.create_batch(BatchOptions(write_tags=True), [first, second])
        w.store.write_result(batch, BatchItemResult(first, '处理失败', tag_result={'status': '待人工'}))
        w.store.write_result(batch, BatchItemResult(second, '无需替换', tag_result={'status': '已保存'}))
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('combined'))
        w.refresh_file_statuses()
        self.assertIn('[处理失败 · 标签待人工]', w.files.item(0).text())
        w.set_status_filter(3)
        self.assertFalse(w.files.item(0).isHidden())
        self.assertTrue(w.files.item(1).isHidden())
        self.assertTrue(w.scope_active())
        self.assertEqual(w.scope_count, 1)
        self.assertEqual(w.primary_button.text(), '处理筛选结果 (1)')
        with patch.object(w, 'start_auto') as start:
            w.primary_button.click()
        kwargs = start.call_args.kwargs
        self.assertTrue(kwargs['scoped'])
        self.assertTrue(kwargs['write_tags'])
        self.assertEqual([p.path.name for p in kwargs['pictures']], ['one.png'])
        w.set_status_filter(4)
        self.assertFalse(w.files.item(0).isHidden())
        w.set_status_filter(2)
        self.assertTrue(w.files.item(0).isHidden())
        self.assertFalse(w.files.item(1).isHidden())
        self.assertEqual(w.scope_count, 0)
        self.assertEqual(w.primary_button.text(), '没有可处理项')
        self.assertFalse(w.primary_button.isEnabled())

    def test_scoped_search_and_tag_mode_limit_the_batch(self):
        self.attach_directory()
        w = self.window
        first, second = w.pictures
        batch = w.store.create_batch(BatchOptions(write_tags=True), [first, second])
        w.store.write_result(batch, BatchItemResult(first, '处理失败'))
        w.store.write_result(batch, BatchItemResult(second, '已替换', tag_result={'status': '待人工'}))
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('tag'))
        w.refresh_file_statuses()
        w.file_search.setText('two')
        self.assertTrue(w.scope_active())
        self.assertEqual(w.scope_count, 1)
        with patch.object(w, 'start_auto') as start:
            w.primary_button.click()
        kwargs = start.call_args.kwargs
        self.assertTrue(kwargs['scoped'])
        self.assertTrue(kwargs['tag_only'])
        self.assertFalse(kwargs['write_tags'])
        self.assertEqual([p.path.name for p in kwargs['pictures']], ['two.png'])
        w.file_search.clear()
        w.set_status_filter(0)
        self.assertFalse(w.scope_active())

    def test_reason_submenu_filters_image_and_tag_groups(self):
        self.attach_directory()
        w = self.window
        first, second = w.pictures
        batch = w.store.create_batch(BatchOptions(write_tags=True), [first, second])
        w.store.write_result(batch, BatchItemResult(
            first, '待人工', reason='存在多个不同画面组，无法明确对应图片',
            tag_result={'status': '已保存'}))
        w.store.write_result(batch, BatchItemResult(
            second, '无需替换', tag_result={'status': '待人工', 'reason': '标签来源画面未匹配'}))
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('combined'))
        w.refresh_file_statuses()

        def submenu(title):
            for action in w.filter_menu.actions():
                if action.text() == title and action.menu():
                    return action.menu()
            raise AssertionError(title)

        def action(title, prefix):
            return next(item for item in submenu(title).actions()
                        if item.text().startswith(prefix))

        manual = submenu('待人工')
        labels = [item.text() for item in manual.actions()]
        self.assertTrue(any(label.startswith('图片：多个画面组 (1)') for label in labels), labels)
        self.assertTrue(any(label.startswith('标签：画面未匹配 (1)') for label in labels), labels)

        action('待人工', '图片：多个画面组').trigger()
        self.assertEqual(w.filter_status, 3)
        self.assertEqual(w.filter_reason, ('image', 'multiple_groups'))
        self.assertFalse(w.files.item(0).isHidden())
        self.assertTrue(w.files.item(1).isHidden())
        self.assertEqual(w.scope_count, 1)
        self.assertIn('图片：多个画面组', w.filter_button.text())

        action('待人工', '标签：画面未匹配').trigger()
        self.assertEqual(w.filter_reason, ('tag', 'tag_mismatch'))
        self.assertTrue(w.files.item(0).isHidden())
        self.assertFalse(w.files.item(1).isHidden())
        self.assertEqual(w.scope_count, 1)

        action('待人工', '全部待人工').trigger()
        self.assertIsNone(w.filter_reason)
        self.assertFalse(w.files.item(0).isHidden())
        self.assertFalse(w.files.item(1).isHidden())

        action('待人工', '图片：多个画面组').trigger()
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('tag'))
        self.assertIsNone(w.filter_reason)
        self.assertEqual(w.filter_status, 3)
        self.assertTrue(w.files.item(0).isHidden())
        self.assertFalse(w.files.item(1).isHidden())

    def test_scoped_queue_keeps_full_list_and_filter(self):
        self.attach_directory()
        w = self.window
        first, second = w.pictures
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('combined'))
        w.set_status_filter(3)
        w.scoped_run = True
        w.scoped_total = 1
        w.batch_event({'kind': 'queue', 'batch_id': 'scoped', 'scoped': True,
                       'items': [BatchItemResult(first, '已替换', tag_result={'status': '待人工'})]})
        self.assertEqual(w.files.count(), 2)
        self.assertEqual(len(w.pictures), 2)
        self.assertEqual(w.status_filter(), 3)
        self.assertIn('[已替换 · 标签待人工]', w.files.item(0).text())

    def test_filters_preserve_picture_mapping_and_tag_progress_is_independent(self):
        self.attach_directory()
        w = self.window
        batch = w.store.create_batch(BatchOptions(), w.pictures)
        w.store.write_result(batch, BatchItemResult(w.pictures[0], '处理失败'))
        w.store.write_result(batch, BatchItemResult(w.pictures[1], '分辨率相同'))
        w.store.record(TagResult(w.pictures[0], status='已保存'))
        w.refresh_file_statuses()
        w.set_status_filter(2)
        self.assertTrue(w.files.item(0).isHidden())
        self.assertEqual(w.current_picture().path.name, 'two.png')
        w.set_status_filter(4)
        self.assertEqual(w.current_picture().path.name, 'one.png')
        w.file_search.setText('does-not-exist')
        self.assertIsNone(w.current_picture())
        w.file_search.clear()
        w.set_status_filter(0)
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('tag'))
        self.assertIn('[标签已保存]', w.files.item(0).text())
        self.assertIn('[标签未处理]', w.files.item(1).text())
        w.processing_mode.setCurrentIndex(w.processing_mode.findData('image'))
        self.assertIn('[处理失败]', w.files.item(0).text())

    def test_review_queue_preserves_candidates_and_returns_to_full_scan(self):
        self.attach_directory()
        w = self.window
        (self.base / 'candidates').mkdir()
        candidate = replace(import_candidate(w.pictures[0].path, self.base / 'candidates'), managed=True)
        second = w.pictures[1]
        batch = w.store.create_batch(BatchOptions(), w.pictures)
        w.store.write_result(batch, BatchItemResult(w.pictures[0], '待人工', candidates=[candidate]))
        w.store.write_result(batch, BatchItemResult(w.pictures[1], '无需替换'))
        w.workspaces.setCurrentIndex(2)
        self.assertEqual(w.files.count(), 1)
        self.assertEqual(w.options.count(), 1)
        self.assertTrue(w.review_button.isEnabled())
        w.store.record(TagResult(second, status='待人工'))
        w.review_kind.setCurrentIndex(1)
        self.assertEqual(w.files.count(), 1)
        self.assertEqual(w.current_picture().path.name, 'two.png')
        self.assertEqual(w.details.currentIndex(), 1)
        self.assertTrue(candidate.local_path.is_file())
        with patch.object(w, 'start_scan') as scan:
            w.workspaces.setCurrentIndex(0)
            scan.assert_called_once()
        self.assertFalse(w.review_queue_loaded)

    def test_restore_button_requires_an_existing_replacement_backup(self):
        self.attach_directory()
        w = self.window
        picture = w.pictures[0]
        self.assertTrue(w.restore_button.isHidden())
        backup = self.base / 'backup.png'
        backup.write_bytes(picture.path.read_bytes())
        batch = w.store.create_batch(BatchOptions(), [picture])
        result = BatchItemResult(picture, '已替换', current_path=str(picture.path),
                                 backup=str(backup), after_fingerprint=picture.fingerprint)
        w.store.write_result(batch, result)
        w.update_workspace_controls()
        self.assertFalse(w.restore_button.isHidden())
        backup.unlink()
        w.update_workspace_controls()
        self.assertTrue(w.restore_button.isHidden())

    def test_settings_block_watch_dispatch_and_login_can_be_ended_there(self):
        self.attach_directory()
        self.enable_pool()
        w = self.window
        w.show()
        w.open_settings()
        with patch.object(w.store, 'watch_pending') as pending:
            w.dispatch_automation()
            pending.assert_not_called()

        def login(platform, stop, progress):
            stop.wait(3)

        with patch('image_upgrader.app.login_job', side_effect=login):
            w.login_button.click()
            self.assertEqual(w.active_job_kind, 'login')
            self.assertFalse(w.finish_login_button.isHidden())
            self.assertTrue(w.finish_login_button.isEnabled())
            self.assertFalse(w.login_button.isEnabled())
            w.finish_login_button.click()
            self.wait_for_job()
        self.assertTrue(w.login_button.isEnabled())
        self.assertTrue(w.finish_login_button.isHidden())
        self.assertTrue(w.settings_dialog.isVisible())

    def test_repeated_close_is_safe_and_stops_ui_timers(self):
        self.assertTrue(self.window.close())
        self.app.processEvents()
        self.assertTrue(self.window.close())
        self.assertFalse(self.window.key_timer.isActive())
        self.assertFalse(self.window.automation_timer.isActive())


if __name__ == '__main__':
    unittest.main()
