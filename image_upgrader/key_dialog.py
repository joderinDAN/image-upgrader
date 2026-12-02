from __future__ import annotations

import re

from PySide6.QtWidgets import (QDialog, QDialogButtonBox, QHBoxLayout, QInputDialog,
                              QLabel, QLineEdit, QListWidget, QMessageBox, QPushButton, QVBoxLayout)

from .saucenao import SauceNAOKeyPool, parse_api_keys


class ApiKeyDialog(QDialog):
    def __init__(self, pool: SauceNAOKeyPool, parent=None):
        super().__init__(parent)
        self.setWindowTitle("管理 SauceNAO API Key")
        self.resize(700, 430)
        self.values = pool.keys()
        self.known_status = dict(zip(self.values, pool.descriptions()))
        layout = QVBoxLayout(self)
        description = QLabel("仅接受 SauceNAO API Key；额度或认证问题会尝试其他有效 Key。\n"
                             "所有有效 Key 的每日额度用尽时自动使用 IQDB，无需另填 Key。\n"
                             "Key 保存在本机 Windows 凭据管理器；有效性与余额在实际查询时确认。")
        description.setWordWrap(True)
        layout.addWidget(description)
        self.entries = QListWidget()
        layout.addWidget(self.entries, 1)
        row = QHBoxLayout()
        self.input = QLineEdit()
        self.input.setEchoMode(QLineEdit.EchoMode.Password)
        self.input.setPlaceholderText("粘贴 SauceNAO Key")
        add = QPushButton("添加")
        add.clicked.connect(self.add_input)
        batch = QPushButton("批量添加")
        batch.clicked.connect(self.add_batch)
        remove = QPushButton("删除选中")
        remove.clicked.connect(self.remove_selected)
        for widget in (self.input, add, batch, remove):
            row.addWidget(widget)
        layout.addLayout(row)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.refresh()

    def refresh(self):
        self.entries.clear()
        for index, key in enumerate(self.values):
            status = self.known_status.get(key, "尚未查询，余额未知").split("：", 1)[-1]
            self.entries.addItem(f"Key {index + 1}  ••••••{key[-4:]}  |  {status}")

    def add_text(self, text: str) -> bool:
        values = parse_api_keys(text)
        if any(not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", value) for value in values):
            QMessageBox.warning(self, "Key 格式无效", "请输入 SauceNAO Key 字符串，不要粘贴网址、其他平台接口或说明文字。")
            return False
        self.values = parse_api_keys(self.values + values)
        self.refresh()
        return True

    def add_input(self):
        if self.add_text(self.input.text()):
            self.input.clear()

    def add_batch(self):
        text, accepted = QInputDialog.getMultiLineText(self, "批量添加 SauceNAO Key", "每行一个 Key（输入内容仅在此窗口显示）")
        if accepted:
            self.add_text(text)

    def remove_selected(self):
        index = self.entries.currentRow()
        if index >= 0:
            self.values.pop(index)
            self.refresh()

    def accept(self):
        if self.input.text().strip() and not self.add_text(self.input.text()):
            return
        super().accept()
