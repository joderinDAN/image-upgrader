"""Task-oriented desktop layout. Processing and persistence stay in Window's existing jobs."""
from __future__ import annotations

import re
from pathlib import Path

from collections import Counter

from PySide6.QtCore import Qt
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import (QAbstractItemView,QCheckBox,QComboBox,QDialog,QFrame,
    QHBoxLayout,QHeaderView,QLabel,QLineEdit,QListWidget,QMenu,QProgressBar,QPushButton,
    QSizePolicy,QSplitter,QTabBar,QTabWidget,QTableWidget,QTableWidgetItem,QTextEdit,QToolButton,
    QVBoxLayout,QWidget)

from .batch_store import BatchStore
from .reason import (FAILURE_ORDER, IMAGE_ORDER, REASON_LABELS, TAG_ORDER,
                     image_reason_group, reason_matches, tag_reason_group)
from .scope import filter_matches, image_category, needs_work, tag_category
from .sources import LOGIN_URLS
from .tag_store import TagStore, decode_result
from .theme import WindowTheme


def button(text,callback,parent=None,primary=False):
    widget=QPushButton(text,parent)
    widget.setAutoDefault(False)
    if primary:widget.setObjectName('primary')
    widget.clicked.connect(callback)
    return widget


def card():
    widget=QFrame();widget.setObjectName('card')
    layout=QVBoxLayout(widget);layout.setContentsMargins(12,12,12,12)
    return widget,layout


def build_workspace(w):
    w.theme_controller=WindowTheme(w)
    main=QWidget();main.setObjectName('mainContent');w.setCentralWidget(main)
    layout=QVBoxLayout(main);layout.setContentsMargins(18,12,18,12);layout.setSpacing(10)
    heading=QHBoxLayout()
    title=QLabel('图片溯源');title.setObjectName('appTitle');heading.addWidget(title)
    caption=QLabel('高清替换 · 标签整理');caption.setObjectName('muted');heading.addWidget(caption)
    heading.addStretch()
    w.connection_button=button('连接：未配置',lambda:w.open_settings(0));w.connection_button.setObjectName('connection')
    heading.addWidget(w.connection_button)
    w.settings_button=button('设置',lambda:w.open_settings(0));heading.addWidget(w.settings_button)
    layout.addLayout(heading)
    w.workspaces=QTabBar();w.workspaces.setObjectName('workspaces');w.workspaces.setExpanding(False)
    for name in ('批量处理','手动处理','人工复核'):w.workspaces.addTab(name)
    layout.addWidget(w.workspaces)

    folder_row=QHBoxLayout();folder_row.addWidget(QLabel('图片目录'))
    w.folder=QLineEdit();w.folder.setReadOnly(True);w.folder.setPlaceholderText('选择要整理的图片目录')
    folder_row.addWidget(w.folder,1)
    w.choose_button=button('选择目录',w.choose_folder);folder_row.addWidget(w.choose_button)
    w.manual_controls.append(w.choose_button)
    w.rescan_button=button('重新扫描',lambda:w.start_scan(refresh_queue=True));folder_row.addWidget(w.rescan_button)
    w.rescan_button.setToolTip('发现新增图片并加入未完成任务；继续处理沿用现有任务列表')
    w.manual_controls.append(w.rescan_button)
    w.more_button=QToolButton();w.more_button.setText('更多');w.more_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    w.more_menu=QMenu(w.more_button);w.more_button.setMenu(w.more_menu);folder_row.addWidget(w.more_button)
    w.more_actions={}
    for key,text,action in (('report','导出处理报告',w.export),('transfer','导入旧目录处理记录',w.import_old_progress),
                            ('dedup','图片查重…',w.open_dedup),('efficiency','效率统计',w.show_efficiency),
                            ('cache','清理本目录候选缓存',w.clear_candidate_cache)):
        entry=w.more_menu.addAction(text);entry.triggered.connect(action);w.more_actions[key]=entry
    layout.addLayout(folder_row)

    w.task_toolbar=QWidget();row=QHBoxLayout(w.task_toolbar);row.setContentsMargins(0,0,0,0)
    w.mode_holder=QWidget();mode_layout=QHBoxLayout(w.mode_holder);mode_layout.setContentsMargins(0,0,0,0)
    mode_layout.addWidget(QLabel('处理方式'))
    w.processing_mode=QComboBox()
    for name,mode in (('高清替换','image'),('只打标签','tag'),('高清替换＋标签','combined')):w.processing_mode.addItem(name,mode)
    mode_layout.addWidget(w.processing_mode);row.addWidget(w.mode_holder)
    w.task_hint=QLabel('逐张查询来源，核对画面后处理');w.task_hint.setObjectName('contextHint');row.addWidget(w.task_hint,1)
    w.task_hint.setWordWrap(True)
    w.primary_button=button('开始处理',w.primary_task,primary=True);row.addWidget(w.primary_button)
    w.stop_button=button('停止',w.stop_task);row.addWidget(w.stop_button)
    w.manual_controls.append(w.processing_mode)
    layout.addWidget(w.task_toolbar)

    w.manual_toolbar=QWidget();row=QHBoxLayout(w.manual_toolbar);row.setContentsMargins(0,0,0,0)
    w.manual=QLineEdit();w.manual.setPlaceholderText('查询后选择来源，或粘贴作品网址');row.addWidget(w.manual,1)
    w.manual_buttons={}
    for key,text,action in (('search','查询来源',w.search),('fetch','获取候选',w.fetch),('replace','确认替换',w.replace)):
        entry=button(text,action,primary=key=='replace');row.addWidget(entry);w.manual_buttons[key]=entry
        w.manual_controls.append(entry)
    w.manual_controls.append(w.manual)
    manual_more=QToolButton();manual_more.setText('图片操作');manual_more.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    menu=QMenu(manual_more);manual_more.setMenu(menu);row.addWidget(manual_more)
    w.image_actions={}
    for key,text,action in (('source','打开来源页',w.open_source),('import','导入另存的原图',w.import_image),
                            ('search_iqdb','用 IQDB 查来源',w.search_iqdb),
                            ('skip','跳过当前图片',w.skip),('read_tags','读取所选来源标签',w.read_source_tags),
                            ('refresh_tags','重新获取当前图片标签',w.refresh_tags)):
        entry=menu.addAction(text);entry.triggered.connect(action);w.image_actions[key]=entry
    layout.addWidget(w.manual_toolbar)

    w.review_toolbar=QWidget();row=QHBoxLayout(w.review_toolbar);row.setContentsMargins(0,0,0,0)
    row.addWidget(QLabel('复核内容'));w.review_kind=QComboBox();w.review_kind.addItems(['图片替换','图片标签']);row.addWidget(w.review_kind)
    w.review_hint=QLabel('查看待人工队列，逐项确认或暂过');w.review_hint.setObjectName('contextHint');row.addWidget(w.review_hint,1)
    w.review_button=button('开始复核',w.open_current_review,primary=True);row.addWidget(w.review_button)
    w.manual_controls.extend([w.review_kind,w.review_button]);layout.addWidget(w.review_toolbar)

    splitter=QSplitter();splitter.setChildrenCollapsible(False);w.main_splitter=splitter
    library,left=card();library.setMinimumWidth(210);library.setMaximumWidth(340)
    library_title=QHBoxLayout();library_title.addWidget(QLabel('图片列表'));library_title.addStretch()
    w.file_count=QLabel('0 张');w.file_count.setObjectName('muted');library_title.addWidget(w.file_count);left.addLayout(library_title)
    w.filter_button=QToolButton();w.filter_button.setText('筛选：全部图片')
    w.filter_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
    w.filter_menu=QMenu(w.filter_button);w.filter_menu.setToolTipsVisible(True)
    w.filter_button.setMenu(w.filter_menu)
    w.filter_menu.aboutToShow.connect(w.rebuild_filter_menu)
    w.file_search=QLineEdit();w.file_search.setPlaceholderText('筛选文件名')
    left.addWidget(w.filter_button);left.addWidget(w.file_search)
    w.files=QListWidget();w.files.setTextElideMode(Qt.TextElideMode.ElideMiddle);left.addWidget(w.files,1)
    w.files.setUniformItemSizes(True)
    w.files.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    w.files.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    splitter.addWidget(library)
    w.manual_controls.extend([w.filter_button,w.file_search])

    preview,center=card()
    title_row=QHBoxLayout();w.picture_heading=QLabel('选择图片，查看本地与候选对比');title_row.addWidget(w.picture_heading,1)
    w.hydrus_picture_status=QLabel('Hydrus：未启用');title_row.addWidget(w.hydrus_picture_status)
    w.hydrus_picture_status.hide()
    w.restore_button=button('恢复原图',w.restore);title_row.addWidget(w.restore_button);w.manual_controls.append(w.restore_button)
    center.addLayout(title_row)
    pictures=QHBoxLayout();w.before,w.after=QLabel('选择图片后显示预览'),QLabel('获取候选后显示预览')
    for name,label in (('本地图片',w.before),('候选图片',w.after)):
        column=QVBoxLayout();heading=QLabel(name);heading.setAlignment(Qt.AlignmentFlag.AlignCenter);column.addWidget(heading)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter);label.setMinimumSize(170,120);label.setWordWrap(True)
        # Preview dimensions must follow the layout, rather than resize neighbouring panels.
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        column.addWidget(label,1);pictures.addLayout(column,1)
    center.addLayout(pictures,1)
    w.comparison_status=QLabel('请选择本地图片和候选图片以查看对比');w.comparison_status.setWordWrap(True);center.addWidget(w.comparison_status)
    w.candidate_source=QLineEdit();w.candidate_source.setReadOnly(True);w.candidate_source.setPlaceholderText('候选来源');center.addWidget(w.candidate_source)
    w.details=QTabWidget();w.details.setMinimumHeight(185);w.details.setMaximumHeight(195)
    w.comparison=QTableWidget(5,4);w.comparison.setHorizontalHeaderLabels(['属性','本地图片','候选图片','变化'])
    w.comparison.verticalHeader().hide();w.comparison.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    w.comparison.verticalHeader().setDefaultSectionSize(25)
    w.comparison.horizontalHeader().setFixedHeight(27)
    w.comparison.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
    w.comparison.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.ResizeToContents)
    for index,name in enumerate(('分辨率','格式','文件大小','宽高比','像素总量')):w.comparison.setItem(index,0,QTableWidgetItem(name))
    w.details.addTab(w.comparison,'图片信息')
    tags=QWidget();tag_row=QHBoxLayout(tags);tag_row.setContentsMargins(6,6,6,6)
    w.tag_editor=QTextEdit();w.tag_editor.setPlaceholderText('每行一个标签；可使用 artist:、character:、copyright: 前缀')
    tag_row.addWidget(w.tag_editor,2)
    tag_info=QVBoxLayout();w.tag_status=QLabel('选择图片查看标签');w.tag_status.setWordWrap(True)
    w.tag_origin=QLabel();w.tag_origin.setWordWrap(True);tag_info.addWidget(w.tag_status);tag_info.addWidget(w.tag_origin)
    save=button('保存标签（人工确认）',w.save_current_tags);tag_info.addWidget(save);tag_row.addLayout(tag_info,1)
    w.details.addTab(tags,'标签');center.addWidget(w.details)
    w.manual_controls.extend([w.tag_editor,save]);splitter.addWidget(preview)

    w.source_panel,right=card();w.source_panel.setMinimumWidth(220);w.source_panel.setMaximumWidth(380)
    right.addWidget(QLabel('来源结果'));w.sources=QListWidget();right.addWidget(w.sources,1)
    right.addWidget(QLabel('候选图片'));w.options=QListWidget();right.addWidget(w.options,1);splitter.addWidget(w.source_panel)
    for entry in (w.sources,w.options):
        entry.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        entry.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
    splitter.setStretchFactor(1,1);splitter.setSizes([240,760,280]);layout.addWidget(splitter,1)
    from PySide6.QtCore import QTimer
    splitter.splitterMoved.connect(lambda *_:QTimer.singleShot(0,w.refresh_previews))

    w.progress=QProgressBar();w.progress.setTextVisible(False);layout.addWidget(w.progress)
    footer=QHBoxLayout();w.batch_status=QLabel('选择目录后开始处理 · 自动核对画面 · 始终备份原图')
    w.batch_status.setWordWrap(True);footer.addWidget(w.batch_status,1)
    w.log_toggle=QToolButton();w.log_toggle.setText('运行详情');w.log_toggle.setCheckable(True)
    w.log_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon);w.log_toggle.setArrowType(Qt.ArrowType.RightArrow)
    footer.addWidget(w.log_toggle);layout.addLayout(footer)
    w.run_details=QWidget();run=QVBoxLayout(w.run_details);run.setContentsMargins(0,0,0,0)
    w.efficiency_status=QLabel('效率：等待任务');run.addWidget(w.efficiency_status)
    w.log=QTextEdit();w.log.setReadOnly(True);w.log.setMaximumHeight(115);run.addWidget(w.log)
    layout.addWidget(w.run_details);w.run_details.hide()

    build_settings(w)
    w.files.currentRowChanged.connect(w.select_picture)
    w.sources.currentRowChanged.connect(w.select_source);w.options.currentRowChanged.connect(w.select_candidate)
    w.manual.textChanged.connect(w.update_workspace_controls)
    w.file_search.textChanged.connect(w.filter_files)
    w.workspaces.currentChanged.connect(w.workspace_changed);w.review_kind.currentIndexChanged.connect(w.reload_review_queue)
    w.processing_mode.currentIndexChanged.connect(w.processing_mode_changed)
    w.log_toggle.toggled.connect(w.toggle_run_details)
    w.workspace_changed(0)


def build_settings(w):
    w.settings_dialog=QDialog(w);w.settings_dialog.setWindowTitle('设置');w.settings_dialog.resize(700,540)
    layout=QVBoxLayout(w.settings_dialog);w.settings_tabs=QTabWidget();layout.addWidget(w.settings_tabs,1)
    account=QWidget();box=QVBoxLayout(account)
    label=QLabel('配置查询服务，或在专用窗口登录来源网站。网页登录结果仍由实际请求验证。');label.setWordWrap(True);box.addWidget(label)
    w.key_status=QLabel();w.key_status.setWordWrap(True);box.addWidget(w.key_status)
    keys=button('管理 SauceNAO Key',w.manage_keys);danbooru=button('Danbooru 账号',w.configure_danbooru)
    gelbooru=button('Gelbooru API 账号',w.configure_gelbooru)
    row=QHBoxLayout();row.addWidget(keys);row.addWidget(danbooru);row.addWidget(gelbooru);box.addLayout(row)
    box.addSpacing(18);box.addWidget(QLabel('网站登录'))
    w.site=QComboBox();w.site.addItems(list(LOGIN_URLS));box.addWidget(w.site)
    w.login_button=button('X 专用窗口登录',w.login)
    w.finish_login_button=button('结束登录等待',w.finish_login)
    normal=button('普通浏览器登录',w.normal_login);clear=button('清除本站登录数据',w.clear_login)
    for entry in (w.login_button,w.finish_login_button,normal,clear):box.addWidget(entry)
    w.site.currentTextChanged.connect(lambda site:w.login_button.setText(f'{site} 专用窗口登录' if site in ('X','SauceNAO') else f'{site} 自动提取用浏览器登录'))
    w.browser_connection=QCheckBox('SauceNAO 浏览器连接：在查询窗口完成验证后保持打开')
    w.browser_connection.toggled.connect(w.set_sauce_browser);box.addWidget(w.browser_connection);box.addStretch()
    w.settings_tabs.addTab(account,'连接与登录')
    automation=QWidget();box=QVBoxLayout(automation)
    w.watch_switch=QCheckBox('监控当前目录中的新增图片');w.watch_switch.toggled.connect(w.set_watch)
    w.watch_mode=QComboBox();w.watch_mode.addItems(['只打标签','高清替换＋标签'])
    box.addWidget(w.watch_switch);box.addWidget(w.watch_mode)
    hint=QLabel('文件稳定至少4秒后入队，忙时等待。关闭程序后需重新启用；暂停或停止不会自行重启。')
    hint.setWordWrap(True);box.addWidget(hint);box.addSpacing(20)
    w.retry_network=QCheckBox('自动重试网络失败');w.retry_network.toggled.connect(w.set_network_retry);box.addWidget(w.retry_network)
    w.retry_network.setToolTip('网络可用且到期后最多再试3轮；验证、权限和限流不自动重复请求')
    w.retry_site=QCheckBox('登录结束后，仅重试对应站点的登录/访问失败项');box.addWidget(w.retry_site)
    hint=QLabel('自动功能默认关闭。待人工/失败原因筛选在左侧筛选按钮；报告和效率统计位于主界面的“更多”菜单。')
    hint.setWordWrap(True);box.addWidget(hint);box.addStretch();w.settings_tabs.addTab(automation,'监控与重试')
    maintenance=QWidget();box=QVBoxLayout(maintenance)
    for text,action in (('导入旧目录处理记录',w.import_old_progress),('导出处理报告',w.export),
                         ('清理本目录候选缓存',w.clear_candidate_cache),('效率统计与共享缓存管理',w.show_efficiency)):
        entry=button(text,action);box.addWidget(entry)
        if '效率' not in text:w.manual_controls.append(entry)
    box.addStretch();w.settings_tabs.addTab(maintenance,'记录与缓存')
    from .hydrus_ui import build_hydrus_settings
    build_hydrus_settings(w)
    close=button('返回工作区',w.settings_dialog.close);layout.addWidget(close)
    w.manual_controls.extend([keys,danbooru,gelbooru,w.site,w.login_button,normal,clear,w.browser_connection,w.watch_mode])


class WorkspaceController:
    """GUI-only navigation and action state; all heavy work uses existing jobs."""

    def open_settings(self,index=0):
        self.settings_tabs.setCurrentIndex(index)
        self.settings_dialog.show();self.settings_dialog.raise_();self.settings_dialog.activateWindow()

    def toggle_run_details(self,expanded):
        self.run_details.setVisible(expanded)
        self.log_toggle.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)

    def processing_mode_changed(self):
        self.refresh_resume_state()
        if not self.task_running():self.refresh_file_statuses()
        if self.processing_mode.currentData()=='tag':self.details.setCurrentIndex(1)
        self.update_workspace_controls()

    def workspace_changed(self,index):
        self.update_workspace_controls()
        if index==2 and not self.task_running():self.reload_review_queue()
        elif getattr(self,'review_queue_loaded',False) and not self.task_running():
            self.review_queue_loaded=False
            if self.root:self.start_scan()
        from PySide6.QtCore import QTimer
        QTimer.singleShot(0,self.refresh_previews)

    def reload_review_queue(self):
        if not self.root or self.task_running() or self.workspaces.currentIndex()!=2:return
        if self.review_kind.currentIndex()==0:
            items=self.store.review_items() if isinstance(self.store,BatchStore) else []
        else:
            tags=TagStore(self.root)
            try:
                records=[decode_result(raw) for (raw,) in tags.connection.execute('SELECT data FROM tag_records')]
                items=[item for item in records if item.status=='待人工' and item.picture.path.is_file()]
            finally:tags.close()
        self.review_queue_loaded=True
        self.files.clear();self.pictures=[item.picture for item in items]
        self.review_queue_items={str(item.picture.path):item for item in items}
        for item in items:self.files.addItem(f'[待人工] {item.picture.path.relative_to(self.root)}')
        self.set_status_filter(0);self.filter_files()
        self.review_hint.setText(f'待人工 {len(items)} 项 · 确认后自动进入下一项')
        self.review_button.setEnabled(bool(items))
        self.details.setCurrentIndex(1 if self.review_kind.currentIndex()==1 else 0)
        if items:self.files.setCurrentRow(0)

    def open_current_review(self):
        if self.review_kind.currentIndex()==0:self.review_auto()
        else:self.review_tags()

    def refresh_resume_state(self):
        self.resume_batches={}
        if self.root and isinstance(self.store,BatchStore) and not self.task_running():
            for mode,write_tags in (('image',False),('combined',True)):
                batch=self.store.unfinished_batch(write_tags=write_tags)
                if batch:
                    state=self.store.connection.execute('SELECT status FROM batches WHERE id=?',(batch,)).fetchone()[0]
                    self.resume_batches[mode]=(batch,state,write_tags)
            tags=TagStore(self.root)
            try:
                batch=tags.unfinished_tags()
                if batch:
                    state=tags.connection.execute('SELECT status FROM tag_batches WHERE id=?',(batch,)).fetchone()[0]
                    self.resume_batches['tag']=(batch,state,False)
            finally:tags.close()

    def selected_resume(self):
        mode=self.processing_mode.currentData()
        return getattr(self,'resume_batches',{}).get(mode)

    def start_scoped(self):
        pictures = self.scoped_pictures()
        if not pictures:
            self.note("当前筛选没有可处理的图片")
            return
        mode = self.processing_mode.currentData()
        self.start_auto(pictures=pictures, fresh=True, tag_only=mode == "tag",
                        write_tags=mode == "combined", scoped=True)

    def primary_task(self):
        if self.batch_active:
            self.pause_auto();return
        if self.task_running():return
        if self.scope_active():
            self.start_scoped();return
        mode=self.processing_mode.currentData()
        self.start_auto(resume=bool(self.selected_resume()),fresh=not bool(self.selected_resume()),tag_only=mode=='tag')

    def stop_task(self):
        if self.batch_active:self.stop_auto()
        elif self.task_running():
            if self.active_job_kind=='login':self.finish_login()
            else:self.stop()
        elif self.selected_resume():
            self.start_auto(resume=True,tag_only=self.processing_mode.currentData()=='tag',stop_requested=True)

    def workspace_finished(self):
        if self.ui_closed:return
        if self.transfer_active:
            self.lock_transfer_controls(False)
        self.active_job_kind=''
        self.task_transition=''
        scoped=getattr(self,'scoped_run',False)
        self.scoped_run=False
        self.scoped_paths=set()
        self.scoped_total=0
        self.refresh_resume_state()
        if scoped:
            self.refresh_file_statuses()
        else:
            self.update_workspace_controls();self.filter_files()
        self.refresh_hydrus_picture()
        if self.workspaces.currentIndex()==2 and self.root:self.reload_review_queue()
        self.dispatch_hydrus_pending()

    def _image_reason_text(self, item):
        if item is None:
            return ""
        text = item.reason or ""
        errors = [value for value in (item.source_errors or []) if value]
        if errors:
            text = (text + "；" if text else "") + "；".join(errors)
        return text

    def _tag_info(self, picture, item, tags):
        if tags is None:
            return "", ""
        if item is not None and item.tag_result:
            data = item.tag_result or {}
            return data.get("status", "未处理"), data.get("reason", "")
        expected = item.after_fingerprint if item is not None and item.status == "已替换" else picture.fingerprint
        paths = [picture.path]
        if item is not None and item.current_path and Path(item.current_path) != picture.path:
            paths.append(Path(item.current_path))
        for path in paths:
            saved = tags.result(path)
            if saved and saved.picture.fingerprint == expected:
                return saved.status, saved.reason
        return "未处理", ""

    def _render_file_text(self, picture, image_status, tag_status):
        mode = self.processing_mode.currentData()
        if mode == "tag":
            label = "标签" + (tag_status or "未处理")
        elif mode == "combined":
            label = f"{image_status or '待处理'} · 标签{tag_status or '未处理'}"
        else:
            label = image_status or "待处理"
        return (f"[{label}] {picture.path.relative_to(self.root)}  "
                f"{picture.width}×{picture.height} {picture.format}")

    def set_file_state(self, path, image_status, tag_status, image_text="", tag_text=""):
        self.file_statuses[path] = (image_status, tag_status)
        self.file_reasons[path] = (image_reason_group(image_status, image_text),
                                   tag_reason_group(tag_status, tag_text))
        self.file_reason_text[path] = (image_text, tag_text)

    def _active_dimensions(self):
        mode = self.processing_mode.currentData()
        if mode == "image":
            return ("image",)
        if mode == "tag":
            return ("tag",)
        return ("image", "tag")

    def refresh_file_statuses(self):
        """Rebuild image/tag states and list labels without rescanning."""
        if not self.root or not self.store or self.review_queue_loaded:
            return
        mode = self.processing_mode.currentData()
        tags = TagStore(self.root) if mode in ("tag", "combined") else None
        self.file_statuses = {}
        self.file_reasons = {}
        self.file_reason_text = {}
        try:
            for index, picture in enumerate(self.pictures):
                if index >= self.files.count():
                    break
                item = self.store.result_for(picture) if isinstance(self.store, BatchStore) else None
                if mode == "tag":
                    image_status, image_text = "", ""
                elif item is not None:
                    image_status, image_text = item.status, self._image_reason_text(item)
                else:
                    old = self.store.get(picture.path)
                    image_status = old[1] if old and old[0] == picture.fingerprint else "待处理"
                    image_text = ""
                tag_status, tag_text = self._tag_info(picture, item, tags)
                path = str(picture.path)
                self.set_file_state(path, image_status, tag_status, image_text, tag_text)
                self.files.item(index).setText(self._render_file_text(picture, image_status, tag_status))
                self.files.item(index).setToolTip(str(picture.path))
        finally:
            if tags:
                tags.close()
        self.rebuild_filter_menu()
        self.filter_files()

    def status_filter(self):
        return self.filter_status

    def set_status_filter(self, index, reason=None):
        self.filter_status = index
        self.filter_reason = reason if index in (3, 4) else None
        if self.filter_reason and self.filter_reason[0] not in self._active_dimensions():
            self.filter_reason = None
        self.rebuild_filter_menu()
        self.filter_files()

    def _update_filter_button(self):
        labels = {0: "全部图片", 1: "待处理", 2: "已完成", 3: "待人工", 4: "失败"}
        text = "筛选：" + labels.get(self.filter_status, "全部图片")
        if self.filter_reason:
            dimension, key = self.filter_reason
            text += f" · {'图片' if dimension == 'image' else '标签'}：{REASON_LABELS.get(key, key)}"
        self.filter_button.setText(text)

    def _reason_counts(self, status):
        counts = Counter()
        examples = {}
        target = "manual" if status == 3 else "failed"
        dimensions = self._active_dimensions()
        for picture in self.pictures:
            path = str(picture.path)
            statuses = self.file_statuses.get(path)
            if not statuses:
                continue
            image_status, tag_status = statuses
            groups = self.file_reasons.get(path, ("", ""))
            texts = self.file_reason_text.get(path, ("", ""))
            if "image" in dimensions and image_category(image_status) == target:
                key = groups[0] or "other"
                counts[("image", key)] += 1
                if texts[0]:
                    examples.setdefault(("image", key), [])
                    if texts[0] not in examples[("image", key)]:
                        examples[("image", key)].append(texts[0])
            if "tag" in dimensions and tag_category(tag_status) == target:
                key = groups[1] or "other"
                counts[("tag", key)] += 1
                if texts[1]:
                    examples.setdefault(("tag", key), [])
                    if texts[1] not in examples[("tag", key)]:
                        examples[("tag", key)].append(texts[1])
        return counts, examples

    def rebuild_filter_menu(self):
        if not hasattr(self, "filter_menu"):
            return
        counts_by_status = {3: self._reason_counts(3), 4: self._reason_counts(4)}
        cleared = False
        if (self.filter_reason is not None
                and self.filter_reason not in counts_by_status.get(self.filter_status, ({}, {}))[0]):
            self.filter_reason = None
            cleared = True
        menu = self.filter_menu
        menu.clear()
        group = QActionGroup(menu)
        group.setExclusive(True)

        def add_action(parent, text, status, reason=None, tooltip=""):
            action = parent.addAction(text)
            action.setCheckable(True)
            action.setData((status, reason))
            if tooltip:
                action.setToolTip(tooltip)
            group.addAction(action)
            action.triggered.connect(lambda checked=False, value=action: self.set_status_filter(*value.data()))
            action.setChecked(self.filter_status == status and self.filter_reason == reason)
            return action

        add_action(menu, "全部图片", 0)
        add_action(menu, "待处理", 1)
        add_action(menu, "已完成", 2)
        for status, title, all_text in ((3, "待人工", "全部待人工"), (4, "失败", "全部失败")):
            submenu = menu.addMenu(title)
            submenu.setToolTipsVisible(True)
            add_action(submenu, all_text, status)
            submenu.addSeparator()
            counts, examples = counts_by_status[status]
            ordered = []
            for dimension in ("image", "tag"):
                if dimension not in self._active_dimensions():
                    continue
                order = (IMAGE_ORDER if status == 3 else FAILURE_ORDER) if dimension == "image" else (TAG_ORDER if status == 3 else FAILURE_ORDER)
                for key in order:
                    if (dimension, key) in counts and (dimension, key) not in ordered:
                        ordered.append((dimension, key))
            for pair in counts:
                if pair not in ordered:
                    ordered.append(pair)
            for dimension, key in ordered:
                prefix = "图片" if dimension == "image" else "标签"
                label = f"{prefix}：{REASON_LABELS.get(key, key)} ({counts[(dimension, key)]})"
                tooltip = "原原因：" + "\n".join(examples.get((dimension, key), [])[:3])
                add_action(submenu, label, status, (dimension, key), tooltip)
        self._update_filter_button()
        if cleared:
            self.filter_files()

    def scope_active(self):
        return (self.workspaces.currentIndex() == 0
                and not getattr(self, "review_queue_loaded", False)
                and (self.filter_status != 0 or self.filter_reason is not None
                     or bool(self.file_search.text().strip())))

    def scoped_pictures(self):
        return [self.pictures[index] for index in getattr(self, "scope_indices", [])
                if index < len(self.pictures)]

    def filter_files(self):
        group = self.filter_status
        needle = self.file_search.text().casefold().strip()
        mode = self.processing_mode.currentData()
        active = self.scope_active()
        visible = 0
        self.scope_indices = []
        statuses_by_path = getattr(self, "file_statuses", {})
        reasons_by_path = getattr(self, "file_reasons", {})
        for index in range(self.files.count()):
            item = self.files.item(index)
            picture = self.pictures[index] if index < len(self.pictures) else None
            statuses = statuses_by_path.get(str(picture.path)) if picture else None
            if statuses is not None:
                image_status, tag_status = statuses
                accepted = filter_matches(image_status, tag_status, mode, group)
                work = needs_work(image_status, tag_status, mode)
                if accepted and self.filter_reason:
                    dimension, key = self.filter_reason
                    image_reason, tag_reason = reasons_by_path.get(str(picture.path), ("", ""))
                    accepted = reason_matches(dimension, key, image_status, tag_status,
                                              image_reason, tag_reason)
            else:
                match = re.match(r"^\[([^\]]+)\]", item.text())
                status = match.group(1) if match else "待处理"
                if status.startswith("标签"):
                    status = status[2:]
                done = {"已替换", "无需替换", "分辨率相同", "未找到来源", "已保存", "无可用标签"}
                accepted = (group == 0
                            or group == 1 and status in {"待处理", "未处理"}
                            or group == 2 and status in done
                            or group == 3 and status == "待人工"
                            or group == 4 and status in {"无法访问", "处理失败", "查询失败", "名称冲突", "失败"})
                work = False
            accepted = accepted and (not needle or needle in item.text().casefold())
            if item.isHidden() == accepted:
                item.setHidden(not accepted)
            visible += int(accepted)
            if active and accepted and work:
                self.scope_indices.append(index)
        self.scope_count = len(self.scope_indices)
        self.file_count.setText(f"{visible} / {self.files.count()} 张" if visible != self.files.count() else f"{visible} 张")
        current = self.files.currentItem()
        if not self.task_running() and not self.batch_active and current and current.isHidden():
            self.files.setCurrentRow(next((i for i in range(self.files.count()) if not self.files.item(i).isHidden()), -1))
        self.update_workspace_controls()

    def update_workspace_controls(self):
        if self.ui_closed or not hasattr(self,'primary_button'):return
        busy=self.task_running() or self.batch_active or self.transfer_active
        workspace=self.workspaces.currentIndex();has_root=self.root is not None
        for entry in self.manual_controls:entry.setEnabled(not busy)
        self.files.setEnabled(not self.batch_active and not self.transfer_active)
        self.sources.setEnabled(not self.batch_active and not self.transfer_active)
        self.options.setEnabled(not self.batch_active and not self.transfer_active)
        self.rescan_button.setEnabled(has_root and not busy)
        self.manual_toolbar.setVisible(workspace==1 and not busy)
        self.review_toolbar.setVisible(workspace==2 and not busy)
        self.source_panel.setVisible(workspace in (1,2))
        self.task_toolbar.setVisible(workspace==0 or busy)
        self.mode_holder.setVisible(workspace==0)
        resume=self.selected_resume()
        transition=getattr(self,'task_transition','')
        scope_active=self.scope_active()
        scope_count=getattr(self,'scope_count',0)
        self.primary_button.setText('正在暂停…' if transition=='pausing' else '正在停止…' if transition=='stopping' else '正在结束…' if transition=='cancelling' else
                                    '暂停' if self.batch_active else '导入记录中…' if self.transfer_active else '处理中…' if busy else
                                    f'处理筛选结果 ({scope_count})' if scope_active and scope_count else '没有可处理项' if scope_active else
                                    '继续处理' if resume else '开始处理')
        self.primary_button.setEnabled(has_root and (not busy or self.batch_active) and not transition
                                       and (not scope_active or self.batch_active or scope_count > 0))
        self.stop_button.setVisible(busy or (not scope_active and bool(resume and resume[1] in ('paused','running'))))
        self.stop_button.setText('结束登录等待' if self.active_job_kind=='login' else '中断' if busy and not self.batch_active else '停止')
        self.stop_button.setEnabled(transition not in ('stopping','cancelling'))
        self.finish_login_button.setVisible(self.active_job_kind=='login' and busy)
        self.finish_login_button.setEnabled(self.active_job_kind=='login' and busy and not transition)
        if scope_active and not busy:
            self.task_hint.setText(f'仅处理当前筛选可见的 {scope_count} 张未完成图片')
        else:
            self.task_hint.setText('来源 ≥80% · 自动核对画面 · 原图始终备份' if not busy else
                                   getattr(self,'transfer_message','') or '当前任务结束前，目录和配置暂时锁定；可暂停或停止当前步骤')
        if not busy and not resume and getattr(self,'resume_batches',{}):
            self.task_hint.setText('当前方式与未完成任务不同，将另开任务；原进度保留')
        for key,entry in self.more_actions.items():entry.setEnabled(key=='efficiency' or not busy and (has_root or key=='dedup'))
        for entry in self.image_actions.values():entry.setEnabled(not busy and self.current_picture() is not None)
        self.manual_buttons['search'].setEnabled(not busy and self.current_picture() is not None)
        self.manual_buttons['fetch'].setEnabled(not busy and self.current_picture() is not None and bool(self.selected_url()))
        self.manual_buttons['replace'].setEnabled(not busy and self.options.currentRow()>=0)
        self.review_button.setEnabled(not busy and bool(self.review_queue_items))
        can_restore=False
        picture=self.current_picture()
        if picture and self.store and not busy:
            saved=self.store.result_for(picture) if isinstance(self.store,BatchStore) else None
            if saved and saved.status=='已替换':can_restore=bool(saved.backup and Path(saved.backup).is_file())
            if not can_restore:
                row=self.store.connection.execute('SELECT status,backup FROM results WHERE original=?',(str(picture.path),)).fetchone()
                can_restore=bool(row and row[0]=='已替换' and row[1] and Path(row[1]).is_file())
        self.restore_button.setVisible(can_restore)
        name=picture.path.name if picture else '选择图片，查看本地与候选对比'
        self.picture_heading.setText(name if len(name)<=56 else name[:28]+'…'+name[-26:])
        self.picture_heading.setToolTip(str(picture.path) if picture else '')
        self.update_hydrus_controls(busy,has_root)
