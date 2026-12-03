"""Paste Danbooru/Gelbooru URLs and import them into local Hydrus."""
from __future__ import annotations

import threading
from collections import Counter

from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (QAbstractItemView, QDialog, QHBoxLayout, QHeaderView,
    QLabel, QMessageBox, QPlainTextEdit, QProgressBar, QPushButton, QTableWidget,
    QTableWidgetItem, QVBoxLayout)

from .url_import import ImportResult, import_urls, split_urls


class UrlImportWorker(QObject):
    progress = Signal(str)
    result = Signal(object)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, urls, settings, key):
        super().__init__()
        self.urls, self.settings, self.key = urls, settings, key
        self.stop_event = threading.Event()

    @Slot()
    def run(self):
        try:
            results = import_urls(self.urls, self.settings, self.key, stop=self.stop_event,
                                  progress=self.progress.emit, on_result=self.result.emit)
            self.done.emit(results)
        except Exception as exc:
            self.failed.emit(str(exc))

    def stop(self):
        self.stop_event.set()


class UrlImportDialog(QDialog):
    def __init__(self, settings, key, parent=None):
        super().__init__(parent)
        self.settings, self.key = settings, key
        self.setWindowTitle("从网址导入到 Hydrus")
        self.resize(1060, 760)
        self.thread = None
        self.worker = None
        self.close_when_done = False
        self.results: list[ImportResult] = []
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        target = self.settings.service_name or self.settings.service_key[:12]
        label = QLabel(f"目标：{self.settings.endpoint} · 本地标签服务：{target}\n"
                       "图片仅临时下载，成功导入 Hydrus 后删除；标签只导入 "
                       "artist / character / copyright / general 标准分类。")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.urls = QPlainTextEdit()
        self.urls.setPlaceholderText(
            "每行一个网址，也可直接粘贴带说明文字的链接：\n"
            "https://danbooru.donmai.us/posts/123\n"
            "https://gelbooru.com/index.php?page=post&s=view&id=123")
        self.urls.setMaximumHeight(150)
        layout.addWidget(self.urls)
        controls = QHBoxLayout()
        self.start_button = QPushButton("开始导入")
        self.start_button.clicked.connect(self.start_import)
        controls.addWidget(self.start_button)
        self.stop_button = QPushButton("停止")
        self.stop_button.clicked.connect(self.stop_import)
        self.stop_button.setEnabled(False)
        controls.addWidget(self.stop_button)
        controls.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        controls.addWidget(close)
        layout.addLayout(controls)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        layout.addWidget(self.progress)
        self.status = QLabel("粘贴网址后点击“开始导入”；失败项可以重新粘贴重试。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["网址", "站点", "作品或文件", "标签数", "状态", "说明"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3, 4):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)

    def start_import(self):
        if self.thread is not None:
            return
        urls = split_urls(self.urls.toPlainText())
        if not urls:
            QMessageBox.information(self, "从网址导入", "没有找到 http/https 网址。")
            return
        self.results = []
        self.table.setRowCount(0)
        worker = UrlImportWorker(urls, self.settings, self.key)
        thread = QThread(self)
        worker.moveToThread(thread)
        self.thread, self.worker = thread, worker
        thread.started.connect(worker.run)
        worker.progress.connect(self.progress_message, Qt.ConnectionType.QueuedConnection)
        worker.result.connect(self.add_result, Qt.ConnectionType.QueuedConnection)
        worker.done.connect(self.import_done, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self.import_failed, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self.thread_finished)
        self._set_busy(True)
        self.progress.setRange(0, 0)
        self.status.setText(f"正在导入 {len(urls)} 个网址…")
        thread.start()

    def stop_import(self):
        if self.worker is not None:
            self.worker.stop()
            self.stop_button.setEnabled(False)
            self.status.setText("正在停止，当前网址处理完后结束…")

    def _set_busy(self, busy):
        self.urls.setEnabled(not busy)
        self.start_button.setEnabled(not busy)
        self.stop_button.setEnabled(busy)

    @Slot(str)
    def progress_message(self, message):
        self.status.setText(message)

    @Slot(object)
    def add_result(self, result: ImportResult):
        self.results.append(result)
        row = self.table.rowCount()
        self.table.insertRow(row)
        values = [result.url, result.platform, result.image_name or result.post_id,
                  str(result.tag_count), result.status, result.reason]
        for column, value in enumerate(values):
            item = QTableWidgetItem(value)
            item.setToolTip(value)
            self.table.setItem(row, column, item)
        self.table.scrollToBottom()

    @Slot(object)
    def import_done(self, results):
        counts = Counter(result.status for result in results)
        summary = " · ".join(f"{status} {count}" for status, count in counts.items()) or "没有处理网址"
        self.status.setText("导入结束：" + summary)
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        if self.thread is not None:
            self.thread.quit()

    @Slot(str)
    def import_failed(self, error):
        self.status.setText("导入失败：" + error)
        QMessageBox.warning(self, "从网址导入", error)
        if self.thread is not None:
            self.thread.quit()

    @Slot()
    def thread_finished(self):
        worker, thread = self.worker, self.thread
        self.worker = self.thread = None
        if worker:
            worker.deleteLater()
        if thread:
            thread.deleteLater()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self._set_busy(False)
        if self.close_when_done:
            self.close_when_done = False
            self.close()

    def closeEvent(self, event):
        if self.thread is not None:
            if self.worker is not None:
                self.worker.stop()
            self.close_when_done = True
            self.status.setText("正在结束当前导入，请稍候…")
            event.ignore()
            return
        event.accept()
