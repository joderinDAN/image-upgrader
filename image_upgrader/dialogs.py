"""Account and statistics dialogs kept out of the main window module."""
from __future__ import annotations

import webbrowser

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QComboBox, QDialog, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QTextEdit, QVBoxLayout)

from . import gelbooru
from .danbooru import clear_account, get_account, set_account
from .efficiency import SharedCache, shared_root
from .efficiency_ui import stats_text


def configure_gelbooru(window):
    if window.task_running():
        window.note("请等待当前任务结束后配置 Gelbooru API")
        return
    try:
        account = gelbooru.get_account()
    except Exception:
        account = {}
        window.note("无法读取 Gelbooru API 账号，请重新设置")
    dialog = QDialog(window)
    dialog.setWindowTitle("Gelbooru API 账号")
    layout = QVBoxLayout(dialog)
    info = QLabel("在 Gelbooru 账户设置中查看 User ID 和 API Key。凭据保存在本机凭据管理器中。")
    info.setWordWrap(True)
    layout.addWidget(info)
    user_id = QLineEdit(account.get("user_id", ""))
    user_id.setPlaceholderText("Gelbooru User ID（数字）")
    key = QLineEdit(account.get("api_key", ""))
    key.setEchoMode(QLineEdit.EchoMode.Password)
    key.setPlaceholderText("Gelbooru API Key")
    layout.addWidget(user_id)
    layout.addWidget(key)
    buttons = QHBoxLayout()
    settings = QPushButton("打开账户设置")
    settings.clicked.connect(lambda: webbrowser.open("https://gelbooru.com/index.php?page=account&s=options"))
    save = QPushButton("保存")
    clear = QPushButton("移除认证")

    def save_config():
        try:
            gelbooru.set_account(user_id.text(), key.text())
        except Exception:
            QMessageBox.warning(dialog, "保存失败", "请检查 User ID、API Key 和本机凭据管理器")
            return
        window.note("已保存 Gelbooru API 账号，可重试标签任务")
        dialog.accept()
        window.schedule_site_retry("Gelbooru")

    def clear_config():
        try:
            gelbooru.clear_account()
        except Exception:
            QMessageBox.warning(dialog, "移除失败", "无法更新本机凭据管理器")
            return
        window.note("已移除 Gelbooru API 认证")
        dialog.accept()

    save.clicked.connect(save_config)
    clear.clicked.connect(clear_config)
    for button in (settings, save, clear):
        buttons.addWidget(button)
    layout.addLayout(buttons)
    dialog.exec()


def configure_danbooru(window):
    if window.task_running():
        window.note("请等待当前任务结束后配置 Danbooru 账号")
        return
    try:
        account = get_account() or {}
    except Exception:
        account = {}
        window.note("无法读取 Danbooru 账号，请重新设置")
    dialog = QDialog(window)
    dialog.setWindowTitle("Danbooru 账号认证")
    layout = QVBoxLayout(dialog)
    info = QLabel("在普通浏览器登录 Danbooru 后，从个人页面生成 API Key。\n"
                  "配置后通过官方接口使用账号权限获取原图，不使用游客身份。\n"
                  "这不是 SauceNAO Key，也不是账号密码；不能保证通过 Cloudflare 限制。\n"
                  "用户名和 Key 仅保存在本机凭据管理器中。")
    info.setWordWrap(True)
    layout.addWidget(info)
    username = QLineEdit(account.get("username", ""))
    username.setPlaceholderText("Danbooru 用户名")
    key = QLineEdit(account.get("key", ""))
    key.setEchoMode(QLineEdit.EchoMode.Password)
    key.setPlaceholderText("Danbooru API Key")
    layout.addWidget(username)
    layout.addWidget(key)
    buttons = QHBoxLayout()
    browser = QPushButton("打开个人页面")
    browser.clicked.connect(lambda: webbrowser.open("https://danbooru.donmai.us/profile"))
    save = QPushButton("保存")
    clear = QPushButton("移除账号认证")

    def save_config():
        try:
            set_account(username.text(), key.text())
        except Exception:
            QMessageBox.warning(dialog, "保存失败", "请填写用户名及 API Key，并确认本机凭据管理器可用")
            return
        window.note("已保存 Danbooru 账号；下次获取候选时验证账号身份并使用官方原图接口")
        dialog.accept()
        window.schedule_site_retry("Danbooru")

    def clear_config():
        try:
            clear_account()
        except Exception:
            QMessageBox.warning(dialog, "移除失败", "无法更新本机凭据管理器")
            return
        window.note("已移除 Danbooru API 认证，将使用原有浏览器会话方式")
        dialog.accept()

    save.clicked.connect(save_config)
    clear.clicked.connect(clear_config)
    for button in (browser, save, clear):
        buttons.addWidget(button)
    layout.addLayout(buttons)
    dialog.exec()


def show_efficiency(window, profiles):
    dialog = QDialog(window)
    dialog.setWindowTitle('效率统计与共享缓存')
    dialog.resize(650, 520)
    layout = QVBoxLayout(dialog)
    text = QTextEdit()
    text.setReadOnly(True)
    layout.addWidget(text)
    records = QComboBox()
    records.addItem('当前运行', None)
    if window.store:
        for batch, mode in window.store.connection.execute('SELECT batch,mode FROM efficiency_metrics ORDER BY rowid DESC LIMIT 50'):
            records.addItem(batch + (' 标签' if mode == 'tag' else ' 图片'), (batch, mode))
    layout.insertWidget(0, records)

    def refresh():
        key = records.currentData()
        text.setPlainText(stats_text(window.store.metrics_get(*key) if key and window.store else window.last_metrics))

    timer = QTimer(dialog)
    timer.setInterval(1000)
    timer.timeout.connect(refresh)
    timer.start()
    records.currentIndexChanged.connect(refresh)
    clear = QPushButton('清空跨目录共享缓存索引（保留备份与人工记录）')
    clear.setEnabled(not window.task_running())

    def clear_cache():
        cache = SharedCache(shared_root(profiles))
        try: cache.clear()
        finally: cache.close()
        window.note('共享缓存索引已清空，现有预览文件不会立即删除')

    clear.clicked.connect(clear_cache)
    layout.addWidget(clear)
    refresh()
    dialog.exec()
