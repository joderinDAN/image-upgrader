import io
import os
import struct
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtWidgets import QApplication, QLabel

from image_upgrader.app import Window
from image_upgrader.core import Candidate, fingerprint, inspect_picture, scan
from image_upgrader.efficiency import Metrics
from image_upgrader.image_io import MAX_PIXELS, check_memory, normalized_image, open_checked, original_ratio
from image_upgrader.iqdb import upload_bytes
from image_upgrader.local_pipeline import LocalPipeline
from image_upgrader.matching import assess
from image_upgrader.review import CompareView
from image_upgrader.sources import _score


def constant_jpeg(path, size):
    """Stream a real, all-128 baseline JPEG without allocating its full raster.

    Pillow's standard luminance Huffman tables encode each all-zero DCT block
    as DC(0)=00, EOB=1010. Four blocks form the byte sequence 28 a2 8a.
    """
    output = io.BytesIO()
    Image.new("L", (8, 8), 128).save(output, "JPEG", optimize=False)
    header = bytearray(output.getvalue())
    sof = header.index(b"\xff\xc0")
    header[sof + 5:sof + 9] = struct.pack(">HH", size[1], size[0])
    sos = header.index(b"\xff\xda")
    start = sos + 2 + int.from_bytes(header[sos + 2:sos + 4], "big")
    blocks = ((size[0] + 7) // 8) * ((size[1] + 7) // 8)
    assert blocks % 4 == 0
    with path.open("wb") as stream:
        stream.write(header[:start])
        chunk = b"\x28\xa2\x8a" * 1024
        groups, remainder = divmod(blocks // 4, 1024)
        for _ in range(groups):
            stream.write(chunk)
        stream.write(b"\x28\xa2\x8a" * remainder)
        stream.write(b"\xff\xd9")


class LargeImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_real_255590400_pixel_jpeg_scan_download_features_upload_and_preview(self):
        path = self.root / "large.jpg"
        constant_jpeg(path, (15600, 16384))
        before = fingerprint(path)
        # Reproduce the precise default-Pillow failure before exercising the fix.
        with patch.object(Image, "MAX_IMAGE_PIXELS", 89478485):
            with self.assertRaises(Image.DecompressionBombError):
                Image.open(path)
        picture = inspect_picture(path)
        self.assertEqual((picture.width, picture.height), (15600, 16384))
        self.assertEqual(picture.format, "JPEG")
        self.assertEqual(len(list(scan(self.root))), 1)
        with normalized_image(path) as image:
            self.assertLessEqual(max(image.size), 2048)
            self.assertEqual(image.getpixel((10, 10)), (128, 128, 128))
            self.assertEqual(original_ratio(image), 15600 / 16384)
            image.save(self.root / "small.png")
        candidate = Candidate("", "", "", width=picture.width, height=picture.height, local_path=path)
        self.assertGreater(_score(picture, candidate), .99)
        self.assertTrue(assess(path, self.root / "small.png").matched)
        pipeline = LocalPipeline(Metrics())
        try:
            self.assertEqual(pipeline.assess(path, path), assess(path, path))
        finally:
            pipeline.close()
        with Image.open(io.BytesIO(upload_bytes(path))) as upload:
            self.assertLessEqual(max(upload.size), 512)
            self.assertEqual(upload.format, "JPEG")
        preview = Mock(preview_pixmaps={})
        # Use a small fake owner; no application DB, settings or credentials.
        from collections import OrderedDict
        preview.preview_pixmaps = OrderedDict()
        label = QLabel()
        Window.show_image(preview, label, path, "大图")
        self.assertFalse(label.pixmap().isNull())
        self.assertLessEqual(max(preview.preview_pixmaps[next(iter(preview.preview_pixmaps))].size().toTuple()), 1024)
        with patch("image_upgrader.app.normalized_image", side_effect=AssertionError("resize redecoded")):
            Window.show_image(preview, label, path, "大图")
        review = CompareView()
        review.load(path)
        self.assertLessEqual(max(review.scene().itemsBoundingRect().width(), review.scene().itemsBoundingRect().height()), 4096)
        review.close()
        self.assertEqual(fingerprint(path), before)

    def test_pixel_limit_boundary_and_scan_skips_oversized_image(self):
        allowed = self.root / "allowed.jpg"
        rejected = self.root / "rejected.jpg"
        constant_jpeg(allowed, (20000, 15000))
        constant_jpeg(rejected, (20032, 15000))
        # Header inspection proves the exact boundary without decoding 300M pixels.
        with open_checked(allowed) as image:
            self.assertEqual(image.width * image.height, MAX_PIXELS)
        with self.assertWarns(Image.DecompressionBombWarning):
            with self.assertRaisesRegex(ValueError, "安全上限"):
                inspect_picture(rejected)
        skips = []
        with patch("image_upgrader.core.inspect_picture", side_effect=ValueError("超过安全上限")):
            self.assertEqual(list(scan(self.root, lambda path, reason: skips.append(reason))), [])
        self.assertEqual(skips, ["超过安全上限", "超过安全上限"])
        self.assertTrue(rejected.is_file())

    def test_low_memory_guard_prevents_decode_and_translates_memory_error(self):
        with patch("image_upgrader.image_io.available_memory", return_value=256 * 1024**2):
            with self.assertRaisesRegex(ValueError, "内存不足"):
                check_memory(Mock(width=20000, height=10000, mode="RGBA"))
        path = self.root / "small.png"
        Image.new("RGB", (20, 10)).save(path)
        with self.assertRaisesRegex(ValueError, "内存不足"):
            with open_checked(path):
                raise MemoryError()

    def test_corrupt_image_is_rejected_without_touching_original(self):
        path = self.root / "bad.png"
        Image.new("RGB", (600, 400), "red").save(path)
        path.write_bytes(path.read_bytes()[:90])
        before = fingerprint(path)
        with self.assertRaises(OSError):
            inspect_picture(path)
        self.assertEqual(fingerprint(path), before)

    def test_large_decode_is_serialized_across_worker_threads(self):
        path = self.root / "image.png"
        Image.new("RGB", (40, 40)).save(path)
        first = threading.Event()
        trying = threading.Event()
        second = threading.Event()
        release = threading.Event()
        def hold():
            with open_checked(path):
                first.set()
                release.wait(5)
        def follow():
            trying.set()
            with open_checked(path):
                second.set()
        a, b = threading.Thread(target=hold), threading.Thread(target=follow)
        a.start()
        self.assertTrue(first.wait(3))
        b.start()
        try:
            self.assertTrue(trying.wait(3))
            self.assertFalse(second.wait(.05))
        finally:
            release.set()
            a.join(5)
            b.join(5)
        self.assertTrue(second.is_set())

    def test_thumbnail_orientation_transparency_and_unrounded_ratio(self):
        image = Image.new("RGBA", (5000, 20), (255, 0, 0, 0))
        image.putpixel((2500, 10), (255, 0, 0, 255))
        image.save(self.root / "alpha.png")
        exif = Image.Exif()
        exif[274] = 6
        Image.new("RGB", (5000, 30), "blue").save(self.root / "rotate.jpg", exif=exif)
        with normalized_image(self.root / "alpha.png") as thumbnail:
            self.assertEqual(thumbnail.getpixel((0, 0)), (255, 255, 255))
            self.assertEqual(original_ratio(thumbnail), 250)
        with normalized_image(self.root / "rotate.jpg") as thumbnail:
            self.assertEqual(original_ratio(thumbnail), 30 / 5000)
            self.assertGreater(thumbnail.height, thumbnail.width)
        for mode in ("1", "P"):
            with self.subTest(mode=mode):
                Image.new(mode, (32, 24)).save(self.root / "palette.png")
                with normalized_image(self.root / "palette.png") as thumbnail:
                    self.assertEqual(thumbnail.mode, "RGB")

    def test_preview_failure_is_displayed_without_crashing_or_deleting_image(self):
        path = self.root / "image.png"
        Image.new("RGB", (20, 20)).save(path)
        owner, label = Mock(), QLabel()
        from collections import OrderedDict
        owner.preview_pixmaps = OrderedDict()
        with patch("image_upgrader.app.normalized_image", side_effect=ValueError("内存不足")):
            Window.show_image(owner, label, path, "预览")
        self.assertIn("内存不足", label.text())
        view = CompareView()
        with patch("image_upgrader.review.normalized", side_effect=ValueError("内存不足")):
            view.load(path)
        self.assertIn("内存不足", view.scene().items()[0].toPlainText())
        view.close()
        self.assertTrue(path.is_file())


if __name__ == "__main__":
    unittest.main()
