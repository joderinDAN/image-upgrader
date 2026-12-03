import os
import random
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PIL import Image
from PySide6.QtCore import Qt

from image_upgrader.core import BACKUP_DIR, inspect_picture
from image_upgrader.dedup_ui import DedupDialog
from image_upgrader.dedup import (PRESETS, BKTree, DedupFeature, DedupGroup, DedupResult, DedupStore,
                                  _group_features, delete_files, export_report, feature_from_picture,
                                  move_to_backup, pair_matches, phash_distance, recover_deletions,
                                  restore_deletion, scan_duplicates)
from test_batch import scene


def noise_image(path, size=(200, 200), seed=7):
    generator = random.Random(seed)
    pixels = bytes(generator.randrange(256) for _ in range(size[0] * size[1] * 3))
    Image.frombytes("RGB", size, pixels).save(path)
    return path


def feature(name, pixels=0, gray=0, dhash=0, ratio=1.0, width=100, height=100, size=1000):
    return DedupFeature(Path(name), "", name, width, height, "PNG", size, 0, pixels, dhash,
                        ratio, bytes([gray]) * (32 * 32))


class DedupLogicTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.store = DedupStore(self.root)
        self.addCleanup(self.store.close)

    def test_exact_duplicates_are_grouped(self):
        first = self.root / "first.png"
        scene((300, 200)).save(first)
        second = self.root / "second.png"
        shutil.copyfile(first, second)
        noise_image(self.root / "noise.png")
        result = scan_duplicates(self.root, "standard", self.store)
        self.assertEqual(result.scanned, 3)
        self.assertEqual(len(result.groups), 1)
        group = result.groups[0]
        self.assertTrue(group.exact)
        self.assertEqual({member.path.name for member in group.members}, {"first.png", "second.png"})
        self.assertEqual(group.anchor.path.name, "first.png")

    def test_rescaled_and_recompressed_scene_is_grouped(self):
        scene((1200, 800)).save(self.root / "large.png")
        scene((600, 400)).save(self.root / "small.png")
        scene((900, 600)).save(self.root / "photo.jpg", quality=60)
        result = scan_duplicates(self.root, "standard", self.store)
        self.assertEqual(len(result.groups), 1)
        self.assertEqual({member.path.name for member in result.groups[0].members},
                         {"large.png", "small.png", "photo.jpg"})

    def test_unrelated_images_are_not_grouped(self):
        scene((400, 300)).save(self.root / "scene.png")
        noise_image(self.root / "noise.png")
        result = scan_duplicates(self.root, "loose", self.store)
        self.assertEqual(result.groups, [])

    def test_presets_change_perceptual_threshold(self):
        base = feature("base", pixels=0)
        two = feature("two", pixels=(1 << 2) - 1)
        self.assertTrue(pair_matches(two, base, PRESETS["strict"]))
        five = feature("five", pixels=(1 << 5) - 1)
        self.assertFalse(pair_matches(five, base, PRESETS["strict"]))
        self.assertTrue(pair_matches(five, base, PRESETS["standard"]))
        eight = feature("eight", pixels=(1 << 8) - 1)
        self.assertFalse(pair_matches(eight, base, PRESETS["standard"]))
        self.assertTrue(pair_matches(eight, base, PRESETS["loose"]))

    def test_anchor_clustering_prevents_transitive_chain(self):
        a = feature("a", pixels=0, width=200, height=200)
        b = feature("b", pixels=(1 << 4) - 1, width=150, height=150)
        c = feature("c", pixels=(1 << 8) - 1, width=100, height=100)
        self.assertEqual(phash_distance(a, b), 4)
        self.assertEqual(phash_distance(b, c), 4)
        self.assertEqual(phash_distance(a, c), 8)
        groups = _group_features([(a, [a]), (b, [b]), (c, [c])], PRESETS["standard"], lambda message: None,
                                 lambda: False)
        self.assertEqual(len(groups), 1)
        self.assertEqual({member.path.name for member in groups[0].members}, {"a", "b"})

    def test_bk_tree_matches_brute_force(self):
        generator = random.Random(3)
        values = [generator.getrandbits(64) for _ in range(150)]
        tree = BKTree()
        for index, value in enumerate(values):
            tree.add(value, index)
        for _ in range(60):
            query = generator.getrandbits(64)
            for radius in (0, 3, 8, 16):
                expected = [index for index, value in enumerate(values)
                            if (query ^ value).bit_count() <= radius]
                self.assertEqual(sorted(tree.search(query, radius)), sorted(expected))

    def test_features_are_cached_across_runs(self):
        scene((300, 200)).save(self.root / "one.png")
        noise_image(self.root / "two.png")
        with patch("image_upgrader.dedup.feature_from_picture", wraps=feature_from_picture) as counted:
            scan_duplicates(self.root, "standard", self.store)
            first = counted.call_count
            self.assertEqual(first, 2)
            scan_duplicates(self.root, "standard", self.store)
            self.assertEqual(counted.call_count, first)

    def test_changed_file_invalidates_cached_feature(self):
        path = self.root / "one.png"
        scene((300, 200)).save(path)
        scan_duplicates(self.root, "standard", self.store)
        scene((320, 210)).save(path)
        with patch("image_upgrader.dedup.feature_from_picture", wraps=feature_from_picture) as counted:
            scan_duplicates(self.root, "standard", self.store)
            self.assertEqual(counted.call_count, 1)


class DeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.image = self.root / "sub" / "image.png"
        self.image.parent.mkdir()
        scene((300, 200)).save(self.image)
        self.feature = feature_from_picture(inspect_picture(self.image))
        self.store = DedupStore(self.root)
        self.addCleanup(self.store.close)

    def test_move_restore_moves_sidecar(self):
        sidecar = self.image.with_name(self.image.name + ".txt")
        sidecar.write_text("tag\n", encoding="utf-8")
        record = move_to_backup(self.root, self.feature, "run-1", self.store)
        self.assertFalse(self.image.exists())
        self.assertTrue(Path(record.backup).is_file())
        self.assertTrue(Path(record.sidecar_backup).is_file())
        self.assertFalse(sidecar.exists())
        self.assertEqual(self.store.deletion_records()[0].state, "committed")
        restore_deletion(self.root, record, self.store)
        self.assertTrue(self.image.is_file())
        self.assertTrue(sidecar.is_file())
        self.assertFalse(Path(record.backup).exists())
        self.assertEqual(self.store.deletion_records("restored")[0].path, str(self.image))

    def test_changed_file_is_refused(self):
        scene((310, 210)).save(self.image)
        with self.assertRaises(ValueError):
            move_to_backup(self.root, self.feature, "run-2", self.store)
        self.assertTrue(self.image.is_file())

    def test_outside_root_is_refused(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as other_temp:
            other = Path(other_temp) / "outside.png"
            scene((300, 200)).save(other)
            feature_value = feature_from_picture(inspect_picture(other))
            with self.assertRaises(ValueError):
                move_to_backup(self.root, feature_value, "run-3", self.store)

    def test_existing_backup_is_not_overwritten(self):
        backup = self.root / BACKUP_DIR / "dedup" / "run-4" / self.image.relative_to(self.root)
        backup.parent.mkdir(parents=True)
        backup.write_bytes(b"existing")
        with self.assertRaises(FileExistsError):
            move_to_backup(self.root, self.feature, "run-4", self.store)
        self.assertTrue(self.image.is_file())

    def test_group_cannot_be_emptied(self):
        second = self.root / "sub" / "second.png"
        shutil.copyfile(self.image, second)
        second_feature = feature_from_picture(inspect_picture(second))
        group = DedupGroup(self.feature, (self.feature, second_feature), True, 0)
        with self.assertRaises(ValueError):
            delete_files(self.root, [self.feature, second_feature], self.store, "run-5", [group])
        self.assertTrue(self.image.is_file())
        self.assertTrue(second.is_file())

    def test_recover_prepared_deletions(self):
        committed_backup = self.root / BACKUP_DIR / "dedup" / "run-6" / "gone.png"
        committed_backup.parent.mkdir(parents=True)
        committed_backup.write_bytes(b"data")
        missing = self.root / "gone.png"
        cursor = self.store.connection.execute(
            "INSERT INTO dedup_deletions (batch,path,fingerprint,backup,sidecar,sidecar_backup,state,updated)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("run-6", str(missing), "fp", str(committed_backup), "", "", "prepared", ""))
        first_id = cursor.lastrowid
        self.store.connection.execute(
            "INSERT INTO dedup_deletions (batch,path,fingerprint,backup,sidecar,sidecar_backup,state,updated)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("run-7", str(self.image), "fp", str(self.root / "missing-backup.png"), "", "", "prepared", ""))
        self.store.connection.commit()
        self.assertEqual(recover_deletions(self.store), [])
        states = {row.id: row.state for row in
                  self.store.deletion_records("committed") + self.store.deletion_records("aborted")}
        self.assertEqual(states[first_id], "committed")
        self.assertEqual(len(self.store.deletion_records("aborted")), 1)

    def test_export_report_lists_group(self):
        second = self.root / "sub" / "second.png"
        shutil.copyfile(self.image, second)
        second_feature = feature_from_picture(inspect_picture(second))
        group = DedupGroup(self.feature, (self.feature, second_feature), True, 0)
        report = export_report(DedupResult([group], 2, []), self.root / "report.csv")
        text = report.read_text(encoding="utf-8-sig")
        self.assertIn("image.png", text)
        self.assertIn("保留（锚点）", text)


class DedupUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        scene((400, 300)).save(self.root / "large.png")
        scene((200, 150)).save(self.root / "small.png")
        self.dialog = DedupDialog(self.root)
        self.addCleanup(self.dialog.deleteLater)
        self.addCleanup(self.dialog.close)

    def test_groups_populate_and_last_member_is_blocked(self):
        large = feature_from_picture(inspect_picture(self.root / "large.png"))
        small = feature_from_picture(inspect_picture(self.root / "small.png"))
        group = DedupGroup(large, (large, small), False, small.size)
        self.dialog._scanned(DedupResult([group], 2, []))
        self.assertEqual(self.dialog.tree.topLevelItemCount(), 1)
        self.assertEqual(self.dialog.table.rowCount(), 2)
        self.assertIn("建议保留", self.dialog.table.item(0, 6).text())
        self.dialog.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
        self.dialog.table.item(1, 0).setCheckState(Qt.CheckState.Checked)
        self.assertEqual(self.dialog._emptied_groups(), [1])
        self.dialog.suggest_selection()
        self.assertNotIn(str(large.path), self.dialog.checked)
        self.assertIn(str(small.path), self.dialog.checked)


if __name__ == "__main__":
    unittest.main()
