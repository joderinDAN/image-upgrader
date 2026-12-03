"""Duplicate finder window. Deletion is always restorable."""
from __future__ import annotations

import threading
from collections import OrderedDict
from datetime import datetime
from pathlib import Path

from PIL import ImageQt
from PySide6.QtCore import QObject, QThread, Qt, Signal, Slot
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMessageBox, QProgressBar, QPushButton, QSplitter,
    QTableWidget, QTableWidgetItem, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from .dedup import (DEFAULT_PRESET, PRESETS, DedupGroup, DedupResult, DedupStore, delete_files,
                    export_report, format_size, phash_distance, recover_deletions, restore_deletion,
                    scan_duplicates)
from .image_io import normalized_image


def timestamp_text(mtime_ns):
    return datetime.fromtimestamp(mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M")


class DedupWorker(QObject):
    progress = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, root, preset):
        super().__init__()
        self.root, self.preset = Path(root), preset
        self.stop_event = threading.Event()

    @Slot()
    def run(self):
        store = None
        try:
            store = DedupStore(self.root)
            result = scan_duplicates(self.root, self.preset, store, self.progress.emit,
                                     self.stop_event.is_set)
            self.done.emit(result)
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if store:
                store.close()

    def stop(self):
        self.stop_event.set()


class DeleteWorker(QObject):
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, root, features, run_id, groups):
        super().__init__()
        self.root, self.features, self.run_id, self.groups = Path(root), features, run_id, groups

    @Slot()
    def run(self):
        store = None
        try:
            store = DedupStore(self.root)
            self.done.emit(delete_files(self.root, self.features, store, self.run_id, self.groups))
        except Exception as exc:
            self.failed.emit(str(exc))
        finally:
            if store:
                store.close()


class RestoreDialog(QDialog):
    def __init__(self, root, parent=None):
        super().__init__(parent)
        self.root = Path(root)
        self.setWindowTitle("恢复已删除的重复图片")
        self.resize(900, 480)
        self.store = DedupStore(self.root)
        self.finished.connect(lambda _: self.store.close())
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("以下文件已移入备份目录，可选择恢复。原路径被占用或备份变化时不会覆盖。"))
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["恢复", "原路径", "备份位置", "删除时间"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)
        self.records = self.store.deletion_records()
        for row, record in enumerate(self.records):
            self.table.insertRow(row)
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable |
                           Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Unchecked)
            check.setData(Qt.ItemDataRole.UserRole, record.id)
            self.table.setItem(row, 0, check)
            self.table.setItem(row, 1, QTableWidgetItem(record.path))
            self.table.setItem(row, 2, QTableWidgetItem(record.backup))
            self.table.setItem(row, 3, QTableWidgetItem(record.updated))
        controls = QHBoxLayout()
        self.restore_button = QPushButton("恢复勾选项")
        self.restore_button.setEnabled(bool(self.records))
        self.restore_button.clicked.connect(self.restore_selected)
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        controls.addStretch()
        controls.addWidget(self.restore_button)
        controls.addWidget(close)
        layout.addLayout(controls)

    def restore_selected(self):
        selected = {self.table.item(row, 0).data(Qt.ItemDataRole.UserRole)
                    for row in range(self.table.rowCount())
                    if self.table.item(row, 0).checkState() == Qt.CheckState.Checked}
        if not selected:
            return
        errors = []
        restored = 0
        for record in self.records:
            if record.id not in selected:
                continue
            try:
                restore_deletion(self.root, record, self.store)
                restored += 1
            except Exception as exc:
                errors.append(f"{record.path}：{exc}")
        message = f"已恢复 {restored} 个文件。"
        if errors:
            message += "\n\n未恢复：\n" + "\n".join(errors[:12])
            QMessageBox.warning(self, "恢复结果", message)
            self.accept()
        else:
            QMessageBox.information(self, "恢复结果", message)
            self.accept()


class DedupDialog(QDialog):
    def __init__(self, root=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("图片查重")
        self.resize(1240, 820)
        self.root = Path(root).resolve() if root else None
        self.result: DedupResult | None = None
        self.groups: list[DedupGroup] = []
        self.checked: set[str] = set()
        self.current_group = -1
        self.deleted_count = 0
        self.run_id = ""
        self.thread = None
        self.worker = None
        self.worker_kind = ""
        self.close_when_done = False
        self.preview_cache = OrderedDict()
        self._build()
        if self.root:
            self._recover()

    def _build(self):
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel("图片目录"))
        self.folder = QLineEdit(str(self.root) if self.root else "")
        self.folder.setReadOnly(True)
        self.folder.setPlaceholderText("选择要查重的图片目录")
        top.addWidget(self.folder, 1)
        self.choose_button = QPushButton("选择目录")
        self.choose_button.clicked.connect(self.choose_folder)
        top.addWidget(self.choose_button)
        top.addWidget(QLabel("相似度"))
        self.preset = QComboBox()
        for key, preset in PRESETS.items():
            self.preset.addItem(preset.name, key)
        self.preset.setCurrentIndex(self.preset.findData(DEFAULT_PRESET))
        top.addWidget(self.preset)
        self.start_button = QPushButton("开始查重")
        self.start_button.clicked.connect(self.start_scan)
        top.addWidget(self.start_button)
        self.stop_button = QPushButton("停止")
        self.stop_button.clicked.connect(self.stop_scan)
        self.stop_button.setEnabled(False)
        top.addWidget(self.stop_button)
        layout.addLayout(top)
        self.progress = QProgressBar()
        self.progress.setTextVisible(False)
        self.progress.setRange(0, 1)
        layout.addWidget(self.progress)
        self.status = QLabel("选择目录后开始查重；结果按组展示，删除前由你确认。")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        splitter = QSplitter()
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["分组", "张数", "可释放"])
        self.tree.setMinimumWidth(220)
        self.tree.currentItemChanged.connect(self.select_group)
        splitter.addWidget(self.tree)

        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels(["删除", "路径", "分辨率", "格式", "大小", "修改时间", "说明"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for column in (2, 3, 4, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(6, QHeaderView.ResizeMode.ResizeToContents)
        self.table.itemChanged.connect(self.item_changed)
        self.table.itemSelectionChanged.connect(self.show_selected)
        splitter.addWidget(self.table)

        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        preview_layout.setContentsMargins(6, 0, 0, 0)
        self.preview = QLabel("选择一张图片查看预览")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(260, 240)
        self.preview.setWordWrap(True)
        preview_layout.addWidget(self.preview, 1)
        self.info = QLabel()
        self.info.setWordWrap(True)
        preview_layout.addWidget(self.info)
        splitter.addWidget(preview)
        splitter.setSizes([240, 700, 300])
        layout.addWidget(splitter, 1)

        controls = QHBoxLayout()
        self.suggest_button = QPushButton("按建议勾选（每组保留最大图）")
        self.suggest_button.clicked.connect(self.suggest_selection)
        self.delete_button = QPushButton("删除选中项…")
        self.delete_button.clicked.connect(self.delete_selected)
        self.restore_button = QPushButton("恢复删除…")
        self.restore_button.clicked.connect(self.open_restore)
        self.export_button = QPushButton("导出报告")
        self.export_button.clicked.connect(self.export_current_report)
        close = QPushButton("关闭")
        close.clicked.connect(self.close)
        controls.addWidget(self.suggest_button)
        controls.addWidget(self.delete_button)
        controls.addWidget(self.restore_button)
        controls.addWidget(self.export_button)
        controls.addStretch()
        controls.addWidget(close)
        layout.addLayout(controls)
        self._update_buttons()

    def _recover(self):
        try:
            store = DedupStore(self.root)
            try:
                conflicts = recover_deletions(store)
            finally:
                store.close()
        except Exception as exc:
            self.status.setText("无法读取本目录的删除记录：" + str(exc))
            return
        if conflicts:
            self.status.setText("有中断的删除记录需要人工核对：" + "；".join(conflicts))

    def choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "选择要查重的图片目录", str(self.root or ""))
        if not folder:
            return
        self.root = Path(folder).resolve()
        self.folder.setText(str(self.root))
        self.result = None
        self.groups = []
        self.checked.clear()
        self.current_group = -1
        self.tree.clear()
        self.table.setRowCount(0)
        self.preview.setPixmap(QPixmap())
        self.preview.setText("选择一张图片查看预览")
        self.info.clear()
        self.status.setText("目录已选择，点击“开始查重”。")
        self._recover()
        self._update_buttons()

    def start_scan(self):
        if self.thread is not None:
            return
        if not self.root or not self.root.is_dir():
            QMessageBox.information(self, "图片查重", "请先选择图片目录。")
            return
        self.result = None
        self.groups = []
        self.checked.clear()
        self.current_group = -1
        self.tree.clear()
        self.table.setRowCount(0)
        self.preview.setPixmap(QPixmap())
        self.preview.setText("正在扫描…")
        self.info.clear()
        self.run_id = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        worker = DedupWorker(self.root, self.preset.currentData())
        self._start_worker(worker, "scan")
        self.status.setText("正在扫描并计算查重特征…")
        self.progress.setRange(0, 0)

    def stop_scan(self):
        if self.worker_kind != "scan" or self.thread is None:
            return
        self.worker.stop()
        self.stop_button.setEnabled(False)
        self.status.setText("正在停止查重，请稍候…")

    def _start_worker(self, worker, kind):
        thread = QThread(self)
        worker.moveToThread(thread)
        self.thread, self.worker, self.worker_kind = thread, worker, kind
        thread.started.connect(worker.run)
        worker.done.connect(self._worker_done, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self._worker_failed, Qt.ConnectionType.QueuedConnection)
        if hasattr(worker, "progress"):
            worker.progress.connect(self.progress_message, Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(self._thread_finished)
        self._set_busy(True)
        thread.start()

    def _set_busy(self, busy):
        for widget in (self.choose_button, self.preset, self.start_button):
            widget.setEnabled(not busy)
        self.stop_button.setEnabled(busy and self.worker_kind == "scan")
        self.suggest_button.setEnabled(not busy and bool(self.groups))
        self.delete_button.setEnabled(not busy and bool(self.checked))
        self.restore_button.setEnabled(not busy)
        self.export_button.setEnabled(not busy and self.result is not None)
        self.tree.setEnabled(not busy)
        self.table.setEnabled(not busy)

    @Slot(str)
    def progress_message(self, message):
        self.status.setText(message)

    @Slot(object)
    def _worker_done(self, value):
        try:
            if self.worker_kind == "scan":
                self._scanned(value)
            elif self.worker_kind == "delete":
                self._deleted(value)
        finally:
            if self.thread is not None:
                self.thread.quit()

    @Slot(str)
    def _worker_failed(self, error):
        try:
            self.status.setText("操作失败：" + error)
            QMessageBox.warning(self, "图片查重", error)
        finally:
            if self.thread is not None:
                self.thread.quit()

    @Slot()
    def _thread_finished(self):
        worker, thread = self.worker, self.thread
        self.worker = self.thread = None
        self.worker_kind = ""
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

    def _scanned(self, result: DedupResult):
        self.result = result
        self.groups = list(result.groups)
        self.checked.clear()
        if result.cancelled:
            self.status.setText("查重已停止，未使用部分结果。")
        elif not self.groups:
            self.status.setText(f"扫描 {result.scanned} 张图片，未发现重复图片。")
        else:
            self.status.setText(f"扫描 {result.scanned} 张图片，发现 {len(self.groups)} 组重复；"
                                "勾选要删除的文件后点击“删除选中项”。")
        self._fill_tree()
        if self.groups:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        else:
            self.table.setRowCount(0)
            self.preview.setText("未发现重复图片")

    def _fill_tree(self):
        self.tree.blockSignals(True)
        self.tree.clear()
        for index, group in enumerate(self.groups):
            item = QTreeWidgetItem([f"组 {index + 1}", str(len(group.members)), format_size(group.reclaimable)])
            item.setData(0, Qt.ItemDataRole.UserRole, index)
            self.tree.addTopLevelItem(item)
        self.tree.blockSignals(False)
        self._update_buttons()

    def select_group(self, item, previous=None):
        if item is None:
            return
        index = item.data(0, Qt.ItemDataRole.UserRole)
        if index is None or not (0 <= index < len(self.groups)):
            return
        self.current_group = index
        self._fill_table(self.groups[index])

    def _fill_table(self, group: DedupGroup):
        self.table.blockSignals(True)
        self.table.setRowCount(len(group.members))
        for row, member in enumerate(group.members):
            path = str(member.path)
            check = QTableWidgetItem()
            check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable |
                           Qt.ItemFlag.ItemIsUserCheckable)
            check.setCheckState(Qt.CheckState.Checked if path in self.checked else Qt.CheckState.Unchecked)
            check.setData(Qt.ItemDataRole.UserRole, path)
            self.table.setItem(row, 0, check)
            try:
                shown = str(member.path.relative_to(self.root)) if self.root else str(member.path)
            except ValueError:
                shown = str(member.path)
            name = QTableWidgetItem(shown)
            name.setToolTip(path)
            self.table.setItem(row, 1, name)
            self.table.setItem(row, 2, QTableWidgetItem(f"{member.width}×{member.height}"))
            self.table.setItem(row, 3, QTableWidgetItem(member.format))
            self.table.setItem(row, 4, QTableWidgetItem(format_size(member.size)))
            self.table.setItem(row, 5, QTableWidgetItem(timestamp_text(member.mtime_ns)))
            if member.path == group.anchor.path:
                note = "建议保留（锚点）"
            elif member.fingerprint == group.anchor.fingerprint:
                note = "完全相同"
            else:
                note = f"相似 · pHash 距离 {phash_distance(group.anchor, member)}"
            self.table.setItem(row, 6, QTableWidgetItem(note))
        self.table.blockSignals(False)
        if group.members:
            self.table.setCurrentCell(0, 0)
        self._update_buttons()

    def current_member(self):
        if not (0 <= self.current_group < len(self.groups)):
            return None
        row = self.table.currentRow()
        group = self.groups[self.current_group]
        return group.members[row] if 0 <= row < len(group.members) else None

    @Slot()
    def show_selected(self):
        member = self.current_member()
        if member is None:
            return
        try:
            stat = member.path.stat()
            key = (str(member.path), stat.st_size, stat.st_mtime_ns)
            if key not in self.preview_cache:
                with normalized_image(member.path, (1024, 1024)) as image:
                    self.preview_cache[key] = QPixmap.fromImage(ImageQt.ImageQt(image))
                while len(self.preview_cache) > 6:
                    self.preview_cache.popitem(last=False)
            pixmap = self.preview_cache[key]
            self.preview.setPixmap(pixmap.scaled(max(1, self.preview.width() - 8),
                                                 max(1, self.preview.height() - 8),
                                                 Qt.AspectRatioMode.KeepAspectRatio,
                                                 Qt.TransformationMode.SmoothTransformation))
            self.info.setText(f"{member.path}\n{member.width}×{member.height} {member.format} · "
                              f"{format_size(member.size)} · {timestamp_text(member.mtime_ns)}")
        except (OSError, ValueError) as exc:
            self.preview.setPixmap(QPixmap())
            self.preview.setText(f"无法预览：{exc}")
            self.info.setText(str(member.path))

    @Slot(QTableWidgetItem)
    def item_changed(self, item):
        if item.column() != 0:
            return
        path = item.data(Qt.ItemDataRole.UserRole)
        if not path:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self.checked.add(path)
        else:
            self.checked.discard(path)
        self._update_buttons()

    def suggest_selection(self):
        self.checked = {str(member.path) for group in self.groups for member in group.members[1:]}
        if 0 <= self.current_group < len(self.groups):
            self._fill_table(self.groups[self.current_group])
        self.status.setText("已按建议勾选除每组最大图以外的文件；可逐项调整。")
        self._update_buttons()

    def checked_features(self):
        return [member for group in self.groups for member in group.members
                if str(member.path) in self.checked]

    def _emptied_groups(self):
        emptied = []
        for index, group in enumerate(self.groups, 1):
            if all(str(member.path) in self.checked for member in group.members):
                emptied.append(index)
        return emptied

    def delete_selected(self):
        if self.thread is not None:
            return
        features = self.checked_features()
        if not features:
            self.status.setText("请先勾选要删除的文件。")
            return
        emptied = self._emptied_groups()
        if emptied:
            QMessageBox.warning(self, "无法删除",
                                "以下分组会被全部删除，每组至少保留一张：" +
                                "、".join(f"组{index}" for index in emptied))
            return
        total = sum(member.size for member in features)
        question = (f"将把 {len(features)} 个文件（{format_size(total)}）移入备份目录。\n"
                    "删除后可通过“恢复删除”还原，确定继续？")
        if QMessageBox.question(self, "确认删除重复图片", question) != QMessageBox.StandardButton.Yes:
            return
        worker = DeleteWorker(self.root, features, self.run_id, self.groups)
        self._start_worker(worker, "delete")
        self.status.setText("正在移动到备份目录…")
        self.progress.setRange(0, 0)

    def _deleted(self, results):
        successes = [result for result in results if result.ok]
        failures = [result for result in results if not result.ok]
        deleted_paths = {str(Path(result.path)) for result in successes}
        updated = []
        for group in self.groups:
            members = tuple(member for member in group.members if str(member.path) not in deleted_paths)
            if len(members) < 2:
                continue
            anchor = members[0]
            exact = len({member.fingerprint for member in members}) == 1
            reclaimable = sum(member.size for member in members) - anchor.size
            updated.append(DedupGroup(anchor, members, exact, max(0, reclaimable)))
        self.groups = updated
        self.checked -= deleted_paths
        self.deleted_count += len(successes)
        if self.result is not None:
            self.result.groups = self.groups
        self.current_group = -1
        self._fill_tree()
        self.table.setRowCount(0)
        if self.groups:
            self.tree.setCurrentItem(self.tree.topLevelItem(0))
        else:
            self.preview.setPixmap(QPixmap())
            self.preview.setText("没有剩余的重复分组")
        self.status.setText(f"已移动 {len(successes)} 个文件到备份目录。" +
                            (f" {len(failures)} 个未处理。" if failures else ""))
        if failures:
            QMessageBox.warning(self, "部分文件未删除",
                                "\n".join(f"{Path(result.path).name}：{result.reason}"
                                          for result in failures[:12]))

    def open_restore(self):
        if self.thread is not None or not self.root:
            return
        RestoreDialog(self.root, self).exec()
        self.status.setText("恢复操作完成；可重新开始查重刷新分组。")

    def export_current_report(self):
        if self.result is None:
            return
        default = str((self.root or Path.cwd()) / "图片查重报告.csv")
        filename, _ = QFileDialog.getSaveFileName(self, "导出查重报告", default, "CSV (*.csv)")
        if not filename:
            return
        try:
            export_report(self.result, Path(filename))
        except OSError as exc:
            QMessageBox.warning(self, "导出失败", str(exc))
            return
        self.status.setText(f"报告已导出：{filename}")

    def _update_buttons(self):
        self.delete_button.setEnabled(self.thread is None and bool(self.checked))
        self.suggest_button.setEnabled(self.thread is None and bool(self.groups))
        self.export_button.setEnabled(self.thread is None and self.result is not None)
        if self.thread is None:
            self.start_button.setEnabled(self.root is not None)
            self.restore_button.setEnabled(self.root is not None)

    def closeEvent(self, event):
        if self.thread is not None:
            if self.worker_kind == "scan":
                self.worker.stop()
            self.close_when_done = True
            self.status.setText("正在结束当前操作，请稍候…")
            event.ignore()
            return
        event.accept()
