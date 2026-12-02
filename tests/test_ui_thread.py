import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from image_upgrader.app import Window, safe_error
from image_upgrader.core import Picture, ProgressStore
from image_upgrader.saucenao import SearchOutcome


class WindowThreadTests(unittest.TestCase):
    def setUp(self):
        self.profile_temp=tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.profile_temp.cleanup)
        profiles_patch=patch('image_upgrader.app.PROFILES',Path(self.profile_temp.name)/'profiles')
        profiles_patch.start();self.addCleanup(profiles_patch.stop)

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_rescan_lists_new_files_and_retry_buttons_are_separate(self):
        from PIL import Image
        from image_upgrader.batch_store import BatchStore
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as folder:
            root = Path(folder)
            Image.new("RGB", (32,32), "red").save(root / "first.png")
            with patch("image_upgrader.app.get_api_key", return_value=""):
                window = Window()
            window.root, window.store = root, BatchStore(root)
            try:
                for count in (1, 2):
                    if count == 2:
                        Image.new("RGB", (32,32), "blue").save(root / "added.png")
                    loop = QEventLoop()
                    window.thread.finished.connect(loop.quit)
                    window.start_scan()
                    QTimer.singleShot(5000, loop.quit)
                    loop.exec()
                    self.app.processEvents()
                    self.assertEqual(window.files.count(), count)
                    self.assertEqual(len(window.pictures), count)
                self.assertIn("added.png", " ".join(window.files.item(i).text() for i in range(2)))
                with patch.object(window, "start_auto") as start:
                    window.retry_actions['image_failed'].trigger()
                    start.assert_called_with(retry="failed")
                    window.retry_actions['image_manual'].trigger()
                    start.assert_called_with(retry="manual")
            finally:
                window.close()

    def test_error_messages_exclude_browser_request_credentials(self):
        message = safe_error(RuntimeError("Network failed\nCall log:\n cookie: private-session"))
        self.assertEqual(message, "Network failed")
        self.assertNotIn("private-session", safe_error(RuntimeError("Cookie: private-session")))

    def test_finished_job_can_be_started_again_and_window_closed(self):
        with patch("image_upgrader.app.get_api_key", return_value=""):
            window = Window()
        results = []
        for number in (1, 2):
            loop = QEventLoop()
            window.background(lambda progress, value=number: value, (), results.append)
            self.assertIsNotNone(window.thread)
            window.thread.finished.connect(loop.quit)
            QTimer.singleShot(5000, loop.quit)
            loop.exec()
            self.app.processEvents()
            self.assertFalse(window.task_running())
        self.assertEqual(results, [1, 2])
        self.assertTrue(window.close())

    def test_login_can_end_and_start_again(self):
        with patch("image_upgrader.app.get_api_key", return_value=""):
            window = Window()

        def wait_for_finish(platform, stop, progress):
            if not stop.wait(2):
                raise TimeoutError("Login task was not stopped")
            return platform

        with patch("image_upgrader.app.login_job", side_effect=wait_for_finish):
            for _ in range(2):
                loop = QEventLoop()
                window.login()
                window.thread.finished.connect(loop.quit)
                QTimer.singleShot(50, window.finish_login)
                QTimer.singleShot(3000, loop.quit)
                loop.exec()
                self.app.processEvents()
                self.assertFalse(window.task_running())
        self.assertTrue(window.close())

    def test_success_and_failure_callbacks_write_sqlite_on_main_thread(self):
        main_thread = threading.get_ident()
        callback_threads, worker_threads = [], []
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with patch("image_upgrader.app.get_api_key", return_value=""):
                window = Window()
            window.root = Path(directory)
            window.store = ProgressStore(window.root)
            picture = Picture(window.root / "local.png", 100, 100, "PNG", "fingerprint")

            def action(progress, fail=False):
                worker_threads.append(threading.get_ident())
                if fail:
                    raise ValueError("未从作品页获取图片")
                return "完成"

            def succeeded(result):
                callback_threads.append(threading.get_ident())
                window.store.save(picture.path, picture.fingerprint, result)

            def failed(error):
                callback_threads.append(threading.get_ident())
                window.job_failed(picture, "无法访问", error)

            for fail, expected in ((False, "完成"), (True, "无法访问")):
                loop = QEventLoop()
                window.background(lambda progress, fail=fail: action(progress, fail), (), succeeded, failed)
                window.thread.finished.connect(loop.quit)
                QTimer.singleShot(3000, loop.quit)
                loop.exec()
                self.assertFalse(window.task_running())
                self.assertEqual(window.store.get(picture.path)[1], expected)
            self.assertEqual(callback_threads, [main_thread, main_thread])
            self.assertTrue(all(thread != main_thread for thread in worker_threads))
            self.assertTrue(window.close())

    def test_quota_pause_is_not_recorded_as_no_source(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            with patch("image_upgrader.app.get_api_key", return_value=""):
                window = Window()
            window.root = Path(directory)
            window.store = ProgressStore(window.root)
            picture = Picture(window.root / "local.png", 100, 100, "PNG", "fingerprint")
            window.pictures = [picture]
            window.files.addItem("local.png")
            window.files.setCurrentRow(0)
            window.searched(picture, SearchOutcome([], "所有 Key 限额", "limited"))
            self.assertEqual(window.store.get(picture.path)[1], "额度暂停")
            self.assertTrue(window.close())


if __name__ == "__main__":
    unittest.main()
