import errno
import io
import os
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image, ImageFile
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication

from image_upgrader.app import Window
from image_upgrader.batch import BatchOptions, BatchRunner
from image_upgrader.core import (fingerprint, import_candidate, inspect_picture,
                                 save_candidate_bytes, scan)
from image_upgrader.efficiency import Metrics
from image_upgrader.image_io import ImageDecodeError, normalized_image, open_checked
from image_upgrader.iqdb import upload_bytes
from image_upgrader.local_pipeline import LocalPipeline
from image_upgrader.saucenao import SearchOutcome
from image_upgrader.tag_store import TagStore
from image_upgrader.tagger import TagRunner


def png_chunk(kind, data):
    return (struct.pack(">I", len(data)) + kind + data
            + struct.pack(">I", zlib.crc32(kind + data)))


def broken_png():
    """Split IDAT using the exact invalid chunk ID from the user's report."""
    output = io.BytesIO()
    Image.new("RGB", (200, 120), "red").save(output, "PNG")
    data, result, position = output.getvalue(), [], 8
    while position < len(data):
        length = int.from_bytes(data[position:position + 4], "big")
        kind = data[position + 4:position + 8]
        body = data[position + 8:position + 8 + length]
        if kind == b"IDAT":
            result.extend((png_chunk(kind, body[:5]), png_chunk(b"\x8b\xa48\xd4", body[5:])))
        else:
            result.append(png_chunk(kind, body))
        position += length + 12
    return data[:8] + b"".join(result)


class PngErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.base = Path(self.temp.name)
        self.root = self.base / "images"
        self.root.mkdir()
        self.path = self.root / "broken.png"
        self.path.write_bytes(broken_png())
        Image.new("RGB", (40, 30), "blue").save(self.root / "good.png")
        self.profiles_patch = patch("image_upgrader.app.PROFILES", self.base / "profiles")
        self.profiles_patch.start()

    def tearDown(self):
        self.profiles_patch.stop()
        self.temp.cleanup()

    def test_same_chunk_error_is_normalized_with_path_and_original_is_preserved(self):
        before = fingerprint(self.path)
        # Establish the real Pillow exception, rather than mocking a decoder.
        with self.assertRaisesRegex(SyntaxError, "broken PNG file"):
            with Image.open(self.path) as image:
                image.load()
        with self.assertRaises(ImageDecodeError) as error:
            inspect_picture(self.path)
        self.assertIsInstance(error.exception.__cause__, SyntaxError)
        self.assertIn(str(self.path), str(error.exception))
        self.assertIn("重新扫描", str(error.exception))
        self.assertIn("broken PNG file", str(error.exception))
        self.assertEqual(fingerprint(self.path), before)
        self.assertFalse(ImageFile.LOAD_TRUNCATED_IMAGES)

    def test_scan_continues_past_each_bad_png_instead_of_aborting(self):
        second_bad = self.root / "bad-again.png"
        second_bad.write_bytes(broken_png())
        Image.new("RGB", (50, 40), "red").save(self.root / "last.png")
        skipped = []
        names = ["broken.png", "good.png", "bad-again.png", "last.png"]
        with patch("image_upgrader.core.os.walk", return_value=[(str(self.root), [], names)]):
            found = list(scan(self.root, lambda p, r: skipped.append((p, r))))
        self.assertEqual([p.path.name for p in found], ["good.png", "last.png"])
        self.assertEqual([p.name for p, r in skipped], ["broken.png", "bad-again.png"])
        self.assertTrue(all("PNG" in reason for _, reason in skipped))

    def test_preview_upload_and_feature_worker_share_the_error_policy(self):
        for action in (normalized_image, upload_bytes):
            with self.subTest(action=action.__name__), self.assertRaises(ImageDecodeError):
                action(self.path)
        pipeline = LocalPipeline(Metrics())
        try:
            with self.assertRaises(ImageDecodeError):
                pipeline.assess(self.path, self.root / "good.png")
        finally:
            pipeline.close()

    def test_bad_import_or_download_is_rejected_and_only_temporary_copy_is_removed(self):
        before = fingerprint(self.path)
        for action in (lambda: import_candidate(self.path, self.root),
                       lambda: save_candidate_bytes(self.path.read_bytes(), "", "", "", self.root)):
            with self.assertRaises(ImageDecodeError):
                action()
            self.assertEqual(list(self.root.glob(".image_upgrader_*.download")), [])
        self.assertEqual(fingerprint(self.path), before)

    def test_header_checksum_and_truncation_errors_have_a_readable_filename(self):
        data = (self.root / "good.png").read_bytes()
        bad_header = bytearray(data)
        bad_header[29] ^= 1  # IHDR checksum; Pillow rejects it while opening.
        for content in (bytes(bad_header), data[:65]):
            self.path.write_bytes(content)
            with self.assertRaises(ImageDecodeError) as error:
                inspect_picture(self.path)
            self.assertIn(str(self.path), str(error.exception))

    def test_filesystem_errors_keep_errno_and_other_decoder_errors_are_normalized(self):
        for number in (errno.EACCES, errno.ENOSPC, errno.ENOENT):
            original = OSError(number, "filesystem error")
            with patch("image_upgrader.image_io.Image.open", side_effect=original):
                with self.assertRaises(OSError) as caught:
                    with open_checked(self.path):
                        pass
            self.assertIs(caught.exception, original)
        for original in (EOFError("end of file"), struct.error("bad data"), zlib.error("bad stream")):
            with patch("image_upgrader.image_io.Image.open", side_effect=original):
                with self.assertRaises(ImageDecodeError):
                    with open_checked(self.path):
                        pass

    def test_image_and_tag_batch_scan_continue_and_only_query_good_images(self):
        for runner in (BatchRunner, TagRunner):
            with self.subTest(runner=runner.__name__):
                folder = self.base / runner.__name__
                folder.mkdir()
                (folder / "broken.png").write_bytes(broken_png())
                Image.new("RGB", (30, 20), "green").save(folder / "good.png")
                class Pool:
                    calls = []
                    def search(self, path, **kwargs):
                        self.calls.append(path)
                        return SearchOutcome([], "未找到来源", "not_found")
                pool, messages = Pool(), []
                result = runner(folder, pool, self.base / runner.__name__ / "profiles",
                                options=BatchOptions(query_interval=0), notify=messages.append).run()
                self.assertEqual(result["status"], "completed")
                self.assertEqual(pool.calls, [folder / "good.png"])
                self.assertTrue(any("扫描跳过" in m and "broken.png" in m for m in messages))

    def test_actual_gui_worker_finishes_logs_path_and_rescan_rediscovers_repaired_file(self):
        with patch("image_upgrader.app.get_api_key", return_value=""):
            window = Window()
        window.key_timer.stop()
        window.automation_timer.stop()
        window.root, window.store = self.root, TagStore(self.root)
        errors = []
        try:
            for expected in (1, 2):
                if expected == 2:
                    Image.new("RGB", (80, 60), "green").save(self.path)
                window.start_scan(refresh_queue=expected == 2)
                window.worker.failed.connect(errors.append)
                loop = QEventLoop()
                timer = QTimer()
                timer.setSingleShot(True)
                timer.timeout.connect(loop.quit)
                window.thread.finished.connect(loop.quit)
                timer.start(5000)
                if window.task_running():
                    loop.exec()
                timer.stop()
                self.app.processEvents()
                self.assertFalse(window.task_running())
                self.assertEqual(window.files.count(), expected)
                if expected == 1:
                    saved = window.store.connection.execute(
                        "SELECT status,reason FROM results WHERE original=?", (str(self.path),)).fetchone()
                    self.assertEqual(saved[0], "已跳过")
                    self.assertIn("broken PNG", saved[1])
                    self.assertIn(str(self.path), window.log.toPlainText())
            self.assertEqual(errors, [])
            self.assertTrue(any(p.path == self.path for p in window.pictures))
        finally:
            window.close()
            self.app.processEvents()


if __name__ == "__main__":
    unittest.main()
