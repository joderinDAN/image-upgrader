import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from image_upgrader.key_dialog import ApiKeyDialog
from image_upgrader.saucenao import SauceNAOKeyPool


class KeyDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_batch_add_deduplicates_and_masks_keys(self):
        dialog = ApiKeyDialog(SauceNAOKeyPool(["first-secret"]))
        self.assertTrue(dialog.add_text("second-secret\nfirst-secret\nthird-secret"))
        self.assertEqual(dialog.values, ["first-secret", "second-secret", "third-secret"])
        for index in range(dialog.entries.count()):
            self.assertFalse(any(key in dialog.entries.item(index).text() for key in dialog.values))
        dialog.entries.setCurrentRow(1)
        dialog.remove_selected()
        self.assertEqual(dialog.values, ["first-secret", "third-secret"])
        dialog.close()

    def test_api_url_is_rejected(self):
        dialog = ApiKeyDialog(SauceNAOKeyPool())
        with patch("image_upgrader.key_dialog.QMessageBox.warning"):
            self.assertFalse(dialog.add_text("https://other.example/api"))
        self.assertEqual(dialog.values, [])
        dialog.close()
