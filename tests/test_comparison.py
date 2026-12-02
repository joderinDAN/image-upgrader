import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtWidgets import QApplication

from image_upgrader.app import Window, format_file_size
from image_upgrader.core import Candidate, inspect_picture


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_comparison_tracks_candidate_switch_and_clears_on_local_switch(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as directory:
            root = Path(directory)
            for name, size, fmt in (("local.png", (300, 200), "PNG"),
                                    ("large.jpg", (600, 400), "JPEG"),
                                    ("narrow.png", (250, 400), "PNG"),
                                    ("other.png", (100, 100), "PNG")):
                Image.new("RGB", size, "red").save(root / name, fmt)
            with patch("image_upgrader.app.get_api_key", return_value=""):
                window = Window()
            window.root = root
            local = inspect_picture(root / "local.png")
            window.pictures = [local, inspect_picture(root / "other.png")]
            window.files.addItems(["local.png", "other.png"])
            window.files.setCurrentRow(0)
            source = "https://danbooru.donmai.us/posts/123"
            window.fetched(local, [Candidate("", source, "Danbooru", width=600, height=400,
                                            format="JPEG", local_path=root / "large.jpg"),
                                   Candidate("", source, "Danbooru", width=250, height=400,
                                             format="PNG", local_path=root / "narrow.png")])
            self.assertEqual(window.comparison.item(0, 1).text(), "300 × 200 px")
            self.assertEqual(window.comparison.item(0, 2).text(), "600 × 400 px")
            self.assertEqual(window.comparison.item(1, 3).text(), "PNG → JPEG")
            self.assertEqual(window.comparison.item(2, 2).text(), format_file_size(root / "large.jpg"))
            self.assertEqual(window.comparison.item(3, 3).text(), "相同")
            self.assertEqual(window.comparison.item(4, 3).text(), "×4.00")
            self.assertIn("满足尺寸条件", window.comparison_status.text())
            self.assertIn(source, window.candidate_source.text())
            window.options.setCurrentRow(1)
            self.assertEqual(window.comparison.item(0, 2).text(), "250 × 400 px")
            self.assertIn("不可替换", window.comparison_status.text())
            self.assertIn("宽高比不同", window.comparison_status.text())
            window.files.setCurrentRow(1)
            self.assertEqual(window.comparison.item(0, 1).text(), "100 × 100 px")
            self.assertEqual(window.comparison.item(0, 2).text(), "—")
            self.assertEqual(window.candidate_source.text(), "")
            window.close()
