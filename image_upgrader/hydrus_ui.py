"""Hydrus settings and outgoing task controls for the existing Qt worker."""
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog,
    QLabel, QLineEdit, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .hydrus import HydrusClient, HydrusSettings, access_key, local_endpoint, save_settings
from .hydrus_sync import SyncStore, sync_directory


def connection_job(settings, key, progress):
    client = HydrusClient(settings, key.strip() or access_key(settings))
    try:
        return client.test_connection()
    finally:
        client.close()


def sync_job(root, settings, cancelled, paths, failed, force, pending, progress):
    return sync_directory(root, settings, cancelled, progress, paths=paths,
                          failed_only=failed, force=force, pending_only=pending)


def build_hydrus_settings(w):
    page = QWidget()
    layout = QVBoxLayout(page)
    hint = QLabel('同步到本机 Hydrus。缺少有效标签的图片也可入库，并添加「标签:未被标签」供后续筛选。')
    hint.setWordWrap(True)
    layout.addWidget(hint)
    layout.addWidget(QLabel('本机 Client API 地址'))
    w.hydrus_endpoint = QLineEdit(w.hydrus_config.endpoint)
    layout.addWidget(w.hydrus_endpoint)
    layout.addWidget(QLabel('专用访问 Key（需要导入文件、编辑标签、编辑网址权限）'))
    w.hydrus_key = QLineEdit()
    w.hydrus_key.setEchoMode(QLineEdit.EchoMode.Password)
    w.hydrus_key.setPlaceholderText('已保存时留空；Key 仅存本机凭据管理器')
    layout.addWidget(w.hydrus_key)
    w.hydrus_test = QPushButton('测试连接并读取标签服务')
    w.hydrus_test.clicked.connect(w.test_hydrus)
    layout.addWidget(w.hydrus_test)
    layout.addWidget(QLabel('目标本地标签服务'))
    w.hydrus_service = QComboBox()
    if w.hydrus_config.service_key:
        w.hydrus_service.addItem(w.hydrus_config.service_name or '已保存的本地标签服务', w.hydrus_config.service_key)
    layout.addWidget(w.hydrus_service)
    w.hydrus_auto = QCheckBox('处理完成后自动同步到 Hydrus（图片、已保存标签、确认来源）')
    w.hydrus_auto.setChecked(w.hydrus_config.auto_sync)
    layout.addWidget(w.hydrus_auto)
    save = QPushButton('保存 Hydrus 设置')
    save.clicked.connect(w.save_hydrus)
    layout.addWidget(save)
    w.hydrus_connection_status = QLabel('尚未测试连接；自动同步默认关闭')
    w.hydrus_connection_status.setWordWrap(True)
    layout.addWidget(w.hydrus_connection_status)
    hint = QLabel('“更多 → Hydrus”提供选中同步、批量补同步和重试。正式标签只追加，补标签成功后会清理程序记录的待处理标记。')
    hint.setWordWrap(True)
    layout.addWidget(hint)
    layout.addStretch()
    w.settings_tabs.addTab(page, 'Hydrus')
    w.manual_controls.extend([w.hydrus_endpoint, w.hydrus_key, w.hydrus_service, w.hydrus_auto, w.hydrus_test, save])
    menu = w.more_menu.addMenu('Hydrus')
    w.hydrus_actions = {}
    for key, name, callback in (
            ('url_import', '从网址导入…', w.open_url_import),
            ('selected', '同步选中图片（重新核对入库）', lambda: w.start_hydrus(selected=True)),
            ('all', '批量补同步已完成项目', w.start_hydrus),
            ('recheck', '重新核对入库（全部已完成项目）', lambda: w.start_hydrus(force=True)),
            ('failed', '重试失败 / 待标签 / 未完成同步', lambda: w.start_hydrus(failed=True)),
            ('records', '查看同步记录', w.show_hydrus_records)):
        action = menu.addAction(name)
        action.triggered.connect(callback)
        w.hydrus_actions[key] = action
    w.hydrus_endpoint.textChanged.connect(w.hydrus_address_changed)


class HydrusController:
    def hydrus_address_changed(self):
        try:
            changed = local_endpoint(self.hydrus_endpoint.text()) != local_endpoint(self.hydrus_config.endpoint)
        except ValueError:
            changed = True
        if changed:
            self.hydrus_service.clear()
        self.hydrus_connection_status.setText('连接设置已修改，请重新测试并保存')

    def hydrus_form(self):
        return HydrusSettings(local_endpoint(self.hydrus_endpoint.text()), self.hydrus_service.currentData() or '',
                              self.hydrus_service.currentText(), self.hydrus_auto.isChecked())

    def test_hydrus(self):
        if self.task_running():
            return
        try:
            settings = self.hydrus_form()
        except ValueError as exc:
            self.hydrus_connection_status.setText(str(exc))
            return
        def received(result):
            old = self.hydrus_service.currentData()
            self.hydrus_service.clear()
            for service in result['services']:
                self.hydrus_service.addItem(service['name'], service['service_key'])
            if self.hydrus_service.findData(old) >= 0:
                self.hydrus_service.setCurrentIndex(self.hydrus_service.findData(old))
            self.hydrus_connection_status.setText(f"连接成功 · API {result['version']} · 请选择标签服务并保存")
        self.hydrus_connection_status.setText('正在测试连接…')
        self.background(connection_job, (settings, self.hydrus_key.text()), received,
                        lambda error: self.hydrus_connection_status.setText(error))

    def save_hydrus(self):
        if self.task_running():
            return
        try:
            settings = self.hydrus_form()
            save_settings(self.hydrus_profiles, settings, self.hydrus_key.text().strip())
            self.hydrus_config = settings
            self.hydrus_key.clear()
            self.hydrus_connection_status.setText('已保存；自动同步' + ('已开启' if settings.auto_sync else '已关闭'))
            self.refresh_hydrus_picture()
            self.update_workspace_controls()
        except Exception as exc:
            message = str(exc) if isinstance(exc, ValueError) else 'Hydrus 设置保存失败，请检查本机凭据管理器和配置目录'
            self.hydrus_connection_status.setText(message)

    def update_hydrus_controls(self, busy, has_root):
        if not hasattr(self, 'hydrus_actions'):
            return
        for key, action in self.hydrus_actions.items():
            action.setEnabled(not busy and (key == 'url_import' or has_root)
                              and (key == 'records' or bool(self.hydrus_config.service_key))
                              and (key != 'selected' or self.current_picture() is not None))

    def refresh_hydrus_picture(self):
        if not hasattr(self, 'hydrus_picture_status'):
            return
        self.hydrus_picture_status.setVisible(bool(self.hydrus_config.service_key))
        text = 'Hydrus：未同步'
        picture = self.current_picture()
        path, fp = (picture.path, picture.fingerprint) if picture else (None, '')
        if self.preview_override and self.preview_override[1].local_path:
            candidate = self.preview_override[1]
            path, fp = candidate.local_path, candidate.fingerprint
        if self.store and picture and self.store.connection.execute("SELECT 1 FROM sqlite_master WHERE name='hydrus_jobs'").fetchone():
            row = self.store.connection.execute('SELECT fingerprint,status,reason FROM hydrus_jobs WHERE target=? AND path=?',
                                               (self.hydrus_config.target, str(path))).fetchone()
            if row:
                text = 'Hydrus：' + (row[1] if not fp or row[0] == fp else '图片已变化，需补同步')
                self.hydrus_picture_status.setToolTip(row[2])
        self.hydrus_picture_status.setText(text)

    def open_url_import(self):
        if self.task_running():
            self.note("请等待当前任务结束后再导入网址")
            return
        try:
            self.hydrus_config.validate()
            key = access_key(self.hydrus_config)
        except Exception as exc:
            self.note(str(exc) if isinstance(exc, ValueError) else "无法读取 Hydrus 访问 Key，请重新保存设置")
            self.open_settings(3)
            return
        from .url_import_ui import UrlImportDialog
        UrlImportDialog(self.hydrus_config, key, self).exec()

    def start_hydrus(self, checked=False, selected=False, failed=False, pending=False, force=False):
        if self.task_running() or not self.root:
            return
        try:
            self.hydrus_config.validate()
        except ValueError as exc:
            self.note(str(exc))
            self.open_settings(3)
            return
        paths = None
        if selected:
            picture = self.current_picture()
            if not picture:
                return
            paths = [self.preview_override[1].local_path if self.preview_override else picture.path]
        self.cancelled[0] = False
        self.background(sync_job, (self.root, self.hydrus_config, self.cancelled, paths, failed, selected or force, pending), self.hydrus_finished)

    def hydrus_finished(self, summary):
        counts = ' · '.join(f'{status} {count}' for status, count in summary['counts'].items()) or '没有需要同步的项目'
        self.note('Hydrus 同步' + {'stopped':'已中断','paused':'已暂停'}.get(summary['status'],'完成') + '：' + counts)
        if summary['report']:
            self.note('Hydrus 同步报告：' + summary['report'])
        if summary['error']:
            self.note(summary['error'])
        self.hydrus_connection_status.setText('最近同步：' + counts)
        self.refresh_hydrus_picture()

    def queue_hydrus(self, pictures):
        if not self.hydrus_config.auto_sync or not self.root:
            return
        try:
            store = SyncStore(self.root)
            try:
                for picture in pictures:
                    previous = store.job(self.hydrus_config.target, picture.path)
                    payload = previous['payload'] if previous and previous['fingerprint'] == picture.fingerprint else {}
                    store.record_sync(self.hydrus_config.target, picture.path, picture.fingerprint, '待同步', '', payload)
            finally:
                store.close()
            QTimer.singleShot(0, self.dispatch_hydrus_pending)
        except Exception:
            self.note('Hydrus 入队失败；本地处理结果已保留，可通过批量补同步重新提交')

    def dispatch_hydrus_pending(self):
        if (self.ui_closed or not self.root or not self.store or not self.hydrus_config.auto_sync or self.task_running()
                or self.batch_active or self.automation_hold or self.settings_dialog.isVisible()
                or QApplication.activeModalWidget() is not None):
            return False
        if not self.store.connection.execute("SELECT 1 FROM sqlite_master WHERE name='hydrus_jobs'").fetchone():
            return False
        pending = self.store.connection.execute("SELECT 1 FROM hydrus_jobs WHERE target=? AND status='待同步' LIMIT 1",
                                                (self.hydrus_config.target,)).fetchone()
        if pending:
            self.start_hydrus(pending=True)
            return True
        return False

    def show_hydrus_records(self):
        if not self.root or self.task_running():
            return
        store = SyncStore(self.root)
        try:
            rows = store.connection.execute('SELECT path,status,reason,updated FROM hydrus_jobs WHERE target=? ORDER BY updated DESC',
                                           (self.hydrus_config.target,)).fetchall()
        finally:
            store.close()
        dialog = QDialog(self)
        dialog.setWindowTitle('Hydrus 同步记录')
        dialog.resize(950, 500)
        layout = QVBoxLayout(dialog)
        table = QTableWidget(len(rows), 4)
        table.setHorizontalHeaderLabels(['图片路径', '同步状态', '原因', '更新时间'])
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                table.setItem(i, j, cell)
        table.setColumnWidth(0, 280)
        table.setColumnWidth(2, 390)
        layout.addWidget(table)
        close = QPushButton('关闭')
        close.clicked.connect(dialog.close)
        layout.addWidget(close)
        dialog.exec()
