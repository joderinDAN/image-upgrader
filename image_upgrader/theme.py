"""One semantic colour scheme for the workspace and all its child dialogs."""
from PySide6.QtCore import QObject, Qt, Slot
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication


LIGHT = dict(window='#f3f6fa', panel='#ffffff', input='#ffffff', text='#24364e',
    title='#172b46', muted='#52677f', border='#cbd7e5', hover='#edf4ff',
    disabled='#5e6c7e', disabled_bg='#e9eef4', selection='#dceaff',
    selection_text='#163f7c', accent='#1b58ac', primary='#2466ce', primary_hover='#1959bb',
    primary_text='#ffffff', header='#eef3f9', connection='#eaf1fa',
    warning_bg='#fff1db', warning='#8e4c0a', progress='#dfe7f1')
DARK = dict(window='#181c23', panel='#232a35', input='#1c222c', text='#edf1f7',
    title='#f4f7fc', muted='#b6c2d2', border='#526277', hover='#303c4e',
    disabled='#a1afc2', disabled_bg='#2b3340', selection='#314a70',
    selection_text='#f1f5ff', accent='#9fc5ff', primary='#2466ce', primary_hover='#1959bb',
    primary_text='#ffffff', header='#2d3746', connection='#2d3d55',
    warning_bg='#44351f', warning='#ffdc9c', progress='#364252')


def prefers_dark(app):
    hints = app.styleHints()
    scheme = hints.colorScheme() if hasattr(hints, 'colorScheme') else Qt.ColorScheme.Unknown
    if scheme != Qt.ColorScheme.Unknown:
        return scheme == Qt.ColorScheme.Dark
    return app.palette().color(QPalette.ColorRole.Window).lightness() < 128


def palette_for(colors, base):
    palette = QPalette(base)
    roles = {'Window': 'window', 'WindowText': 'text', 'Base': 'input', 'AlternateBase': 'header',
        'Text': 'text', 'Button': 'panel', 'ButtonText': 'text', 'ToolTipBase': 'panel',
        'ToolTipText': 'text', 'Highlight': 'selection', 'HighlightedText': 'selection_text',
        'PlaceholderText': 'muted', 'Link': 'accent', 'LinkVisited': 'accent',
        'Light': 'border', 'Midlight': 'header', 'Mid': 'border', 'Dark': 'window', 'Shadow': 'window'}
    for group in (QPalette.ColorGroup.Active, QPalette.ColorGroup.Inactive, QPalette.ColorGroup.Disabled):
        for role, token in roles.items():
            palette.setColor(group, getattr(QPalette.ColorRole, role), QColor(colors[token]))
    for role in ('Text', 'WindowText', 'ButtonText', 'PlaceholderText'):
        palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(colors['disabled']))
    for role in ('Base', 'Button'):
        palette.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role), QColor(colors['disabled_bg']))
    return palette


def stylesheet(c):
    return f"""
QWidget {{ color: {c['text']}; }}
QMainWindow, QDialog, QWidget#mainContent {{ background: {c['window']}; }}
QLabel#appTitle {{ font-size: 19px; font-weight: 600; color: {c['title']}; }}
QLabel#muted, QLabel#contextHint {{ color: {c['muted']}; }}
QFrame#card {{ background: {c['panel']}; border: 1px solid {c['border']}; border-radius: 8px; }}
QLabel, QFrame#card QLabel {{ background: transparent; }}
QPushButton, QToolButton {{ color: {c['text']}; padding: 6px 12px; border: 1px solid {c['border']}; border-radius: 5px; background: {c['panel']}; }}
QPushButton:hover, QToolButton:hover {{ background: {c['hover']}; border-color: {c['accent']}; }}
QPushButton:disabled, QToolButton:disabled {{ color: {c['disabled']}; background: {c['disabled_bg']}; border-color: {c['border']}; }}
QPushButton#primary {{ color: {c['primary_text']}; background: {c['primary']}; border-color: {c['primary']}; font-weight: 600; }}
QPushButton#primary:hover {{ background: {c['primary_hover']}; }}
QPushButton#primary:disabled {{ color: {c['disabled']}; background: {c['disabled_bg']}; border-color: {c['border']}; }}
QPushButton#connection {{ color: {c['accent']}; background: {c['connection']}; border: none; }}
QPushButton#connection[state="warning"] {{ color: {c['warning']}; background: {c['warning_bg']}; }}
QTabBar#workspaces::tab {{ padding: 10px 22px; color: {c['muted']}; background: transparent; border-bottom: 3px solid transparent; }}
QTabBar#workspaces::tab:selected {{ color: {c['accent']}; border-bottom: 3px solid {c['accent']}; font-weight: 600; }}
QLineEdit, QComboBox, QAbstractSpinBox {{ padding: 5px 7px; border: 1px solid {c['border']}; border-radius: 4px; }}
QLineEdit, QComboBox, QAbstractSpinBox, QTextEdit, QPlainTextEdit, QAbstractItemView, QGraphicsView {{
    color: {c['text']}; background: {c['input']}; selection-color: {c['selection_text']};
    selection-background-color: {c['selection']}; placeholder-text-color: {c['muted']}; }}
QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled, QTextEdit:disabled, QPlainTextEdit:disabled {{
    color: {c['disabled']}; background: {c['disabled_bg']}; }}
QComboBox QAbstractItemView {{ color: {c['text']}; background: {c['input']}; border: 1px solid {c['border']}; }}
QListWidget {{ border: none; }}
QListWidget::item {{ padding: 7px 5px; border-bottom: 1px solid {c['header']}; }}
QAbstractItemView::item:selected {{ color: {c['selection_text']}; background: {c['selection']}; }}
QTableWidget {{ border: none; gridline-color: {c['border']}; }}
QHeaderView::section, QTableCornerButton::section {{ background: {c['header']}; color: {c['muted']}; border: none; padding: 4px 7px; }}
QTabWidget::pane {{ background: {c['panel']}; border: 1px solid {c['border']}; border-radius: 4px; }}
QTabBar::tab {{ padding: 6px 12px; color: {c['muted']}; background: {c['header']}; }}
QTabBar::tab:selected {{ color: {c['accent']}; background: {c['panel']}; }}
QTabBar::tab:disabled, QCheckBox:disabled, QLabel:disabled {{ color: {c['disabled']}; }}
QProgressBar {{ border: none; border-radius: 3px; background: {c['progress']}; min-height: 7px; max-height: 7px; }}
QProgressBar::chunk {{ background: {c['primary']}; border-radius: 3px; }}
QMenu {{ color: {c['text']}; background: {c['panel']}; border: 1px solid {c['border']}; padding: 5px; }}
QMenu::item {{ padding: 7px 20px; }}
QMenu::item:selected {{ color: {c['selection_text']}; background: {c['selection']}; }}
QMenu::item:disabled {{ color: {c['disabled']}; }}
QMenu::separator {{ background: {c['border']}; height: 1px; margin: 4px; }}
QStatusBar {{ color: {c['text']}; background: {c['window']}; }}
QToolTip {{ color: {c['text']}; background: {c['panel']}; border: 1px solid {c['border']}; }}
"""


class WindowTheme(QObject):
    def __init__(self, window):
        super().__init__(window)
        self.window, self.app, self.mode = window, QApplication.instance(), None
        self.signals = [self.app.paletteChanged]
        hints = self.app.styleHints()
        if hasattr(hints, 'colorSchemeChanged'):
            self.signals.append(hints.colorSchemeChanged)
        for signal in self.signals:
            signal.connect(self.refresh)
        self.refresh()

    @Slot()
    def refresh(self):
        mode = 'dark' if prefers_dark(self.app) else 'light'
        if mode == self.mode:
            return
        self.mode = mode
        colors = DARK if mode == 'dark' else LIGHT
        self.window.setPalette(palette_for(colors, self.app.palette()))
        self.window.setStyleSheet(stylesheet(colors))

    def close(self):
        for signal in self.signals:
            signal.disconnect(self.refresh)
        self.signals.clear()
