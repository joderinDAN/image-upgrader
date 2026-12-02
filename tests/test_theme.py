import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QVBoxLayout

from image_upgrader.app import Window
from image_upgrader.theme import DARK, LIGHT, palette_for, prefers_dark


def contrast(first, second):
    def luminance(value):
        color = QColor(value)
        channels = [color.redF(), color.greenF(), color.blueF()]
        linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
        return sum(a * b for a, b in zip(linear, (.2126, .7152, .0722)))
    a, b = sorted((luminance(first), luminance(second)))
    return (b + .05) / (a + .05)


class ThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.profiles_patch = patch('image_upgrader.app.PROFILES', Path(self.temp.name) / 'profiles')
        self.profiles_patch.start()
        self.dark = False
        self.scheme_patch = patch('image_upgrader.theme.prefers_dark', side_effect=lambda _: self.dark)
        self.scheme_patch.start()
        with patch('image_upgrader.app.get_api_key', return_value=''):
            self.window = Window()
        self.window.key_timer.stop()
        self.window.automation_timer.stop()

    def tearDown(self):
        self.window.close()
        self.app.processEvents()
        self.scheme_patch.stop()
        self.profiles_patch.stop()
        self.temp.cleanup()

    def test_text_and_control_states_have_readable_contrast_in_both_schemes(self):
        for colors in (LIGHT, DARK):
            for text, background in (('text', 'window'), ('text', 'panel'), ('text', 'input'),
                    ('muted', 'window'), ('muted', 'header'), ('accent', 'panel'),
                    ('selection_text', 'selection'), ('primary_text', 'primary'), ('warning', 'warning_bg')):
                with self.subTest(text=text, background=background, scheme=colors['window']):
                    self.assertGreaterEqual(contrast(colors[text], colors[background]), 4.5)
            self.assertGreaterEqual(contrast(colors['disabled'], colors['disabled_bg']), 3)

    def test_system_scheme_takes_precedence_and_unknown_uses_native_palette(self):
        for scheme, background, expected in ((Qt.ColorScheme.Dark, '#ffffff', True),
                (Qt.ColorScheme.Light, '#181c23', False), (Qt.ColorScheme.Unknown, '#181c23', True),
                (Qt.ColorScheme.Unknown, '#ffffff', False)):
            native = QPalette()
            native.setColor(QPalette.ColorRole.Window, QColor(background))
            app = SimpleNamespace(styleHints=lambda: SimpleNamespace(colorScheme=lambda: scheme), palette=lambda: native)
            self.assertEqual(prefers_dark(app), expected)

    def test_open_workspace_and_child_dialog_follow_theme_change_together(self):
        w = self.window
        w.show()
        w.open_settings(3)
        extra = QDialog(w)
        edit = QLineEdit('secondary dialog', extra)
        layout = QVBoxLayout(extra)
        layout.addWidget(edit)
        extra.show()
        try:
            for dark, colors in ((True, DARK), (False, LIGHT)):
                self.dark = dark
                self.app.paletteChanged.emit(self.app.palette())
                self.app.processEvents()
                self.assertEqual(w.theme_controller.mode, 'dark' if dark else 'light')
                for widget in (w.manual, w.tag_editor, w.log, w.comparison, w.sources,
                               w.hydrus_endpoint, w.hydrus_key, edit):
                    palette = widget.palette()
                    self.assertEqual(palette.color(QPalette.ColorRole.Text).name(), colors['text'])
                    self.assertGreaterEqual(contrast(palette.color(QPalette.ColorRole.Text),
                                                     palette.color(QPalette.ColorRole.Base)), 4.5)
                self.assertEqual(w.settings_dialog.palette().color(QPalette.ColorRole.WindowText).name(), colors['text'])
        finally:
            extra.close()

    def test_disabled_palette_remains_readable_and_closed_window_stops_listening(self):
        palette = palette_for(DARK, self.app.palette())
        self.assertGreaterEqual(contrast(palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text),
                                         palette.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Base)), 3)
        mode = self.window.theme_controller.mode
        self.window.close()
        self.dark = True
        self.app.paletteChanged.emit(self.app.palette())
        self.assertEqual(self.window.theme_controller.mode, mode)
        self.assertEqual(self.window.theme_controller.signals, [])


if __name__ == '__main__':
    unittest.main()
