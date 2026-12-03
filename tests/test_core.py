import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from image_upgrader.core import (Candidate, ProgressStore, import_candidate, inspect_picture, is_upgrade,
                                 replace_picture, restore_picture, scan)


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def picture(self, name, size, fmt="PNG"):
        path = self.root / name
        Image.new("RGB", size, "red").save(path, format=fmt)
        return path

    def test_upgrade_dimensions(self):
        old = inspect_picture(self.picture("old.png", (100, 100)))
        self.assertFalse(is_upgrade(old, inspect_picture(self.picture("same.png", (100, 100)))))
        self.assertTrue(is_upgrade(old, inspect_picture(self.picture("wide.png", (101, 100)))))
        self.assertTrue(is_upgrade(old, inspect_picture(self.picture("both.png", (101, 101)))))
        self.assertFalse(is_upgrade(old, inspect_picture(self.picture("short.png", (200, 99)))))

    def test_scan_skips_backup_and_animation(self):
        self.picture("normal.png", (10, 10))
        backup = self.root / ".image_upgrader_backups"
        backup.mkdir()
        Image.new("RGB", (10, 10)).save(backup / "hidden.png")
        frames = [Image.new("RGB", (10, 10), color) for color in ("red", "blue")]
        frames[0].save(self.root / "moving.webp", save_all=True, append_images=frames[1:], duration=100)
        skipped = []
        paths = [p.path.name for p in scan(self.root, lambda p, reason: skipped.append((p.name, reason)))]
        self.assertEqual(paths, ["normal.png"])
        self.assertTrue(any(name == "moving.webp" for name, _ in skipped))

    @unittest.skipUnless(os.name == "nt", "Windows file attributes")
    def test_scan_continues_when_entry_stat_fails(self):
        skipped = []
        def vanished(root, followlinks=False):
            return iter([(str(self.root), ["gone-dir"], ["gone.png"])])
        with patch("image_upgrader.core.os.walk", side_effect=vanished):
            paths = list(scan(self.root, lambda path, reason: skipped.append((path.name, reason))))
        self.assertEqual(paths, [])
        self.assertEqual({name for name, _ in skipped}, {"gone-dir", "gone.png"})

    def test_replace_restore_and_changed_original(self):
        old_path = self.picture("old.png", (100, 100))
        old = inspect_picture(old_path)
        candidate_path = self.picture("candidate.jpg", (200, 200), "JPEG")
        candidate = Candidate("https://example.org/image", "https://example.org/work", "other",
                              width=200, height=200, format="JPEG", local_path=candidate_path)
        target, backup = replace_picture(old, candidate, self.root, "batch")
        self.assertEqual(target, self.root / "old.jpg")
        self.assertFalse(old_path.exists())
        self.assertTrue(backup.exists())
        restore_picture(old_path, target, backup)
        self.assertTrue(old_path.exists())
        self.assertFalse(target.exists())
        self.assertEqual(inspect_picture(old_path).fingerprint, old.fingerprint)
        old = inspect_picture(old_path)
        self.picture("old.png", (101, 101))
        fresh = self.picture("fresh.jpg", (300, 300), "JPEG")
        changed = Candidate("", "", "", local_path=fresh)
        with self.assertRaisesRegex(ValueError, "发生变化"):
            replace_picture(old, changed, self.root, "batch2")

    def test_target_conflict_keeps_original(self):
        old_path = self.picture("old.png", (100, 100))
        old = inspect_picture(old_path)
        self.picture("old.jpg", (10, 10), "JPEG")
        candidate_path = self.picture("candidate.jpg", (200, 200), "JPEG")
        with self.assertRaises(FileExistsError):
            replace_picture(old, Candidate("", "", "", local_path=candidate_path), self.root, "batch")
        self.assertTrue(old_path.exists())

    def test_imported_candidate_keeps_user_saved_image(self):
        saved = self.picture("saved.jpg", (200, 150), "JPEG")
        original_hash = inspect_picture(saved).fingerprint
        candidate = import_candidate(saved, self.root, "https://x.com/example/status/1")
        self.assertEqual((candidate.width, candidate.height), (200, 150))
        self.assertNotEqual(candidate.local_path, saved)
        candidate.local_path.unlink()
        self.assertEqual(inspect_picture(saved).fingerprint, original_hash)

    def test_report_round_trip(self):
        store = ProgressStore(self.root)
        path = self.root / "file.png"
        store.save(path, "abc", "已跳过", reason="测试")
        self.assertEqual(store.get(path), ("abc", "已跳过"))
        report = self.root / "report.csv"
        store.export_csv(report)
        self.assertIn("测试", report.read_text(encoding="utf-8-sig"))
        store.close()


if __name__ == "__main__":
    unittest.main()
