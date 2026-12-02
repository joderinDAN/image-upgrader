from __future__ import annotations

import os
import json
import re
from math import gcd
from collections import Counter, OrderedDict
from dataclasses import asdict,replace
import shutil
import sqlite3
import sys
import threading
import time
import uuid
import webbrowser
from pathlib import Path

from PIL import ImageQt

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot, Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QApplication, QComboBox, QFileDialog, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QMainWindow, QMessageBox, QProgressBar, QPushButton,
    QAbstractItemView, QDialog, QHeaderView, QInputDialog, QSplitter, QTableWidget, QTableWidgetItem,
    QTextEdit, QVBoxLayout, QWidget, QCheckBox, QTabWidget)

from .core import EXTENSIONS, Candidate, Picture, ProgressStore, import_candidate, inspect_picture, is_upgrade, replace_picture, restore_picture
from .sources import LOGIN_URLS, SearchResult, display_sources, fetch_work, get_api_key, metadata_cache_key, open_login, platform_for, set_api_key
from .saucenao import SauceNAOKeyPool
from .search_router import with_iqdb
from .key_dialog import ApiKeyDialog
from .batch import BatchControl, BatchOptions, BatchRunner,canonical_url
from .batch_store import BatchItemResult, BatchStore, PENDING_STATUSES,candidate_from
from .booru import normalize_booru_url
from .danbooru import get_account, set_account, clear_account
from . import gelbooru
from .native_login import ensure_native_closed
from .tag_store import TAG_PENDING, TagStore, decode_result, read_lines, sidecar
from .tagger import TagRunner
from .tags import TAG_SOURCE_PRIORITY, Tag,TagResult,tag_from_text
from .sources import SourceSessionManager
from .progress_transfer import import_progress
from .folder_progress import scan_with_progress
from .efficiency import Metrics, SharedCache, shared_root
from .efficiency_ui import RetryDialog, stats_text
from .retry import RetrySpec,network_available
from .review import ReviewDialog
from .watch import WatchService
from .workspace_ui import WorkspaceController,build_workspace
from .hydrus import HydrusSettings,load_settings
from .hydrus_ui import HydrusController
from .hydrus_sync import HydrusBatchAdapter
from .image_io import normalized_image

PROFILES = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "ImageUpgrader" / "profiles"
APP_VERSION = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()


def safe_error(exc: Exception) -> str:
    message = str(exc).split("Call log:", 1)[0].strip()
    return re.sub(r"(?im)^.*(?:cookie|authorization|api_key|api-key|password)\s*[:=].*$",
                  "[敏感请求信息已隐藏]", message)


def format_file_size(path: Path | None) -> str:
    try:
        size = path.stat().st_size if path else None
    except OSError:
        size = None
    if size is None:
        return "—"
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024


def picture_attributes(picture: Picture | Candidate | None) -> list[str]:
    if picture is None:
        return ["—"] * 5
    width, height = picture.width, picture.height
    divisor = gcd(width, height)
    ratio = f"{width // divisor}:{height // divisor}（{width / height:.3f}）" if divisor and height else "—"
    path = picture.path if isinstance(picture, Picture) else picture.local_path
    return [f"{width} × {height} px", picture.format, format_file_size(path), ratio,
            f"{width * height / 1_000_000:.2f} MP"]


class Job(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(str)

    def __init__(self, action, *args):
        super().__init__()
        self.action, self.args = action, args

    @Slot()
    def run(self):
        try:
            result = self.action(*self.args, self.progress.emit)
        except Exception as exc:
            self.failed.emit(safe_error(exc))
        else:
            self.done.emit(result)


class BatchJob(QObject):
    done = Signal(object)
    failed = Signal(str)
    progress = Signal(str)
    event = Signal(object)

    def __init__(self, runner):
        super().__init__()
        self.runner = runner
        self.runner.emit = self.event.emit
        self.runner.notify = self.progress.emit

    @Slot()
    def run(self):
        try:
            self.done.emit(self.runner.run())
        except Exception as exc:
            self.failed.emit(safe_error(exc))


def scan_job(root, cancelled, progress):
    found, skipped = [], []
    def on_skip(path, reason):
        skipped.append((str(path), reason))
        if path.suffix.lower() in EXTENSIONS and reason != "隐藏或链接文件":
            progress(f"扫描跳过：{path}；{reason}")
    store=TagStore(root)
    try:
        store.connect_shared(PROFILES,Metrics())
        inherited=[]
        found = scan_with_progress(store, on_skip, lambda: cancelled[0], progress)
        for picture in found:
            if cancelled[0]:
                break
            previous=store.get(picture.path)
            if store.shared and store.result_for(picture) is None and not (previous and previous[0]==picture.fingerprint):
                try:known=store.shared.get(picture.fingerprint,'observation')
                except (OSError,sqlite3.Error):known=None
                if known:
                    inherited.append(BatchItemResult(picture,known['status'],known['reason']+'；扫描时按完整指纹关联共享结论'))
        if inherited and not cancelled[0]:
            batch=store.create_batch(BatchOptions(),[item.picture for item in inherited])
            for item in inherited:store.write_result(batch,item,commit=False)
            store.set_batch_status(batch,'completed')
            progress(f'已为 {len(inherited)} 张图片关联跨目录结论；原图备份与人工标签仍按路径保留')
    finally:store.close()
    return found, skipped


def transfer_job(source, destination, cancelled, progress):
    return import_progress(source, destination, cancelled, progress, include_scan=True)


def rescan_job(root, cancelled, progress):
    """Only an explicit rescan extends existing task queues; use already inspected pictures."""
    pictures, skipped = scan_job(root, cancelled, progress)
    if cancelled[0]:
        return pictures, skipped
    store = TagStore(root)
    try:
        for write_tags in (False, True):
            if cancelled[0]:break
            batch = store.unfinished_batch(write_tags=write_tags)
            if batch:
                store.append_new_items(batch, pictures)
        batch = store.unfinished_tags()
        if batch and not cancelled[0]:
            known = {item.picture.path for item in store.tag_items(batch)}
            for picture in pictures:
                if cancelled[0]:break
                if picture.path not in known and store.needs_tags(picture):
                    store.record(TagResult(picture), batch, commit=False)
                    known.add(picture.path)
            store.connection.commit()
        progress('重新扫描完成；发现的新图片已加入对应未完成任务，继续时将直接恢复队列')
    finally:
        store.close()
    return pictures, skipped


def search_job(picture, pool, cancelled, progress):
    from .iqdb import IQDBClient, PARSER_REVISION

    progress(f"正在查询：{picture.path.name}")
    def wait(seconds):
        deadline = time.monotonic() + seconds
        while True:
            if cancelled[0]:
                raise RuntimeError("用户已中断来源查询")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(.1, remaining))
    cache=None
    try:
        wait(0)
        fp=inspect_picture(picture.path).fingerprint
        cache_key = 'iqdb:' + fp if isinstance(pool, IQDBClient) else fp
        try:
            cache=SharedCache(shared_root(PROFILES))
            saved=cache.get(cache_key,'query')
        except (OSError,sqlite3.Error):
            saved=None
            progress('共享缓存暂不可用，继续直接查询')
        if saved and (saved.get('engine')!='IQDB' or saved.get('iqdb_parser_revision')==PARSER_REVISION):
            from .saucenao import SearchOutcome
            progress('复用跨目录查询缓存，不消耗 API 次数')
            return SearchOutcome([SearchResult(**r) for r in saved['results']],saved['message'],saved['status'],saved.get('engine','SauceNAO'))
        result=with_iqdb(pool).search(picture.path, progress=progress, wait=wait)
        if cache and result.status in ('results','not_found'):
            value=asdict(result)
            if result.engine=='IQDB':value['iqdb_parser_revision']=PARSER_REVISION
            try:cache.put(cache_key,'query',value)
            except (OSError,sqlite3.Error):progress('查询已完成，共享缓存未能保存')
        return result
    finally:
        if cache:cache.close()


def fetch_job(url, picture, progress):
    progress(f"正在访问作品并下载候选：{url}")
    try:cache=SharedCache(shared_root(PROFILES))
    except (OSError,sqlite3.Error):
        progress('共享缓存暂不可用，继续下载候选')
        return fetch_work(url,picture,PROFILES)
    try:
        try:saved=cache.get(picture.fingerprint,'candidates') or {}
        except (OSError,sqlite3.Error):saved={}
        matching=[candidate_from(c) for c in saved.get('candidates',[]) if canonical_url(c['source_url'])==canonical_url(url)]
        if matching:
            progress('复用已校验文件指纹的跨目录候选缓存')
            folder=picture.path.parent/'.image_upgrader_backups'/'cache'/picture.fingerprint
            folder.mkdir(parents=True,exist_ok=True)
            return [replace(c,local_path=import_candidate(c.local_path,folder,c.source_url).local_path) for c in matching]
        candidates=fetch_work(url,picture,PROFILES)
        value={'candidates':[c for c in saved.get('candidates',[]) if canonical_url(c['source_url'])!=canonical_url(url)]+[asdict(c) for c in candidates]}
        try:cache.put(picture.fingerprint,'candidates',value)
        except (OSError,ValueError,sqlite3.Error):progress('候选已下载，共享缓存未能保存')
        return candidates
    finally:
        cache.close()


def import_job(path, picture, source_url, progress):
    progress(f"正在导入候选图片：{path}")
    return [import_candidate(Path(path), picture.path.parent, source_url)]


def login_job(platform, stop, progress):
    if platform == "X":
        progress("请在 X 专用窗口中手动登录；登录阶段不由自动化控制。完成后关闭该专用窗口，再返回程序获取候选。普通浏览器已有登录不会自动转入此窗口")
    if platform == "SauceNAO":
        progress("此入口用于 SauceNAO 专用窗口网页登录，完成后关闭此登录窗口。随后勾选“SauceNAO 浏览器连接”查询；若查询窗口再次要求验证，请在那里手动完成并保持查询窗口打开。网页登录不等于 API Key 认证成功")
        open_login(platform, PROFILES, stop)
        return platform
    progress(f"请在打开的网站中登录 {platform}，完成后关闭浏览器窗口；若任务仍未结束，点击“结束登录任务”")
    open_login(platform, PROFILES, stop)
    return platform


def tag_metadata_job(picture, url, progress):
    progress("读取来源标签：" + url)
    with SourceSessionManager(PROFILES) as sessions:
        metadata = sessions.metadata(url)
    return TagResult(picture, "待人工", "仅读取来源标签，未核验画面；保存前请人工确认", tags=metadata.tags,
                     source_url=url, platform=metadata.platform, scope=metadata.scope)


class Window(HydrusController,WorkspaceController,QMainWindow):
    watch_ready=Signal(object)
    watch_error=Signal(str)
    def __init__(self):
        super().__init__()
        self.setWindowTitle(f"图片溯源与高清替换 v{APP_VERSION}")
        screen=QApplication.primaryScreen()
        available=screen.availableGeometry() if screen else None
        self.resize(min(1320,available.width()-32) if available else 1320,
                    min(900,available.height()-48) if available else 900)
        self.root: Path | None = None
        self.store: ProgressStore | None = None
        self.pictures: list[Picture] = []
        self.results: list[SearchResult] = []
        self.candidates: list[Candidate] = []
        self.cancelled = [False]
        self.login_stop = threading.Event()
        self.batch = uuid.uuid4().hex[:12]
        self.thread = QThread(self)
        self.worker = None
        self._result_callback = None
        self._error_callback = None
        self.batch_active = False
        self.transfer_active = False
        self.batch_control = None
        self.last_batch_id = None
        self.preview_override = None
        self.manual_controls = []
        self.batch_states = {}
        self.tag_mode = False
        self.tag_current = None
        self.tag_snapshot = None
        self.tag_states = {}
        self.watch_service=None
        self.watch_claimed=[]
        self.automation_hold=False
        self.last_metrics={}
        self.login_retry_sites=[]
        self.login_retry_seen=set()
        self.active_job_kind=''
        self.ui_closed=False
        self.task_transition=''
        self.resume_batches={}
        self.review_queue_loaded=False
        self.review_queue_items={}
        self.hydrus_profiles=PROFILES
        hydrus_error=''
        try:
            self.hydrus_config=load_settings(PROFILES)
        except Exception:
            self.hydrus_config=HydrusSettings()
            hydrus_error='Hydrus 配置无法读取，已关闭自动同步，请在设置中重新保存'
        try:
            saved_keys = get_api_key()
            key_error = ""
        except Exception:
            saved_keys = ""
            key_error = "无法读取 SauceNAO Key 配置，请在管理窗口重新设置"
        self.api_pool = with_iqdb(SauceNAOKeyPool(saved_keys))

        build_workspace(self)
        self.update_comparison()
        self.update_key_status()
        self.key_timer = QTimer(self)
        self.key_timer.setInterval(1000)
        self.key_timer.timeout.connect(self.update_key_status)
        self.key_timer.start()
        self.thread.finished.connect(self.worker_finished_ui,Qt.ConnectionType.QueuedConnection)
        self.watch_ready.connect(self.new_watch_items,Qt.ConnectionType.QueuedConnection)
        self.watch_error.connect(self.note,Qt.ConnectionType.QueuedConnection)
        self.automation_timer=QTimer(self)
        self.automation_timer.setInterval(5000)
        self.automation_timer.timeout.connect(self.dispatch_automation)
        self.automation_timer.start()
        if key_error:
            self.note(key_error)
        if hydrus_error:
            self.note(hydrus_error)
        self.lock_batch_controls(False)

    def lock_batch_controls(self, active):
        self.batch_active = active
        self.update_workspace_controls()

    def start_auto(self, retry=False, resume=False, tag_only=False, pictures=None, refresh=False,
                   write_tags=None,fresh=False,stop_requested=False):
        # QPushButton.clicked passes a bool; explicit retry actions pass a mode string.
        if self.task_running():
            self.note("请等待当前任务结束")
            return
        if not self.root:
            self.note("请先选择图片目录")
            return
        if not self.api_pool.states and not stop_requested:
            self.note("请先配置 SauceNAO Key")
            return
        self.automation_hold=False
        if tag_only:
            tag_store = TagStore(self.root)
            try:
                batch_id = tag_store.unfinished_tags() if not retry and not refresh and not fresh and pictures is None else None
            finally:
                tag_store.close()
        else:
            batch_id = self.store.unfinished_batch() if not retry and not fresh and pictures is None and isinstance(self.store, BatchStore) else None
        selected=self.selected_resume() if resume else None
        if selected and not retry and not fresh and pictures is None and (self.processing_mode.currentData()=='tag')==tag_only:
            batch_id=selected[0]
        actual_tags=(self.store.batch_options(batch_id).get('write_tags',False) if batch_id and not tag_only else
                     self.processing_mode.currentData()=='combined' if write_tags is None else write_tags)
        mode='tag' if tag_only else 'combined' if actual_tags else 'image'
        self.processing_mode.blockSignals(True)
        self.processing_mode.setCurrentIndex(self.processing_mode.findData(mode))
        self.processing_mode.blockSignals(False)
        if resume and not batch_id:
            self.note("没有已建立的未完成批次，将重新扫描未完成图片")
        self.cleanup_candidates()
        self.preview_override = None
        self.batch_control = BatchControl()
        if stop_requested:self.batch_control.request('stopped')
        self.task_transition='stopping' if stop_requested else ''
        self.active_job_kind='batch'
        self.tag_mode = tag_only
        self.tag_states = {}
        if tag_only:
            runner = TagRunner(self.root, self.api_pool, PROFILES, self.batch_control, batch_id=batch_id,
                               retry=retry, pictures=pictures, refresh=refresh)
        else:
            runner = BatchRunner(self.root, self.api_pool, PROFILES, self.batch_control,
                                 options=BatchOptions(write_tags=actual_tags), batch_id=batch_id, retry=retry,pictures=pictures)
        if self.hydrus_config.auto_sync:
            runner=HydrusBatchAdapter(runner,self.hydrus_config)
        worker = BatchJob(runner)
        self.worker = worker
        self._result_callback = self.batch_finished
        self._error_callback = self.batch_failed
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        worker.progress.connect(self.note, Qt.ConnectionType.QueuedConnection)
        worker.event.connect(self.batch_event, Qt.ConnectionType.QueuedConnection)
        worker.done.connect(self.handle_result, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self.handle_error, Qt.ConnectionType.QueuedConnection)
        self.thread.finished.connect(worker.deleteLater)
        self.lock_batch_controls(True)
        self.batch_status.setText("正在准备自动处理，完成后会保存本批次 CSV 报告")
        self.thread.start()
        self.update_workspace_controls()

    def resume_auto(self):
        self.start_auto(resume=True)

    def start_tags(self):
        self.start_auto(tag_only=True)

    def resume_tags(self):
        self.start_auto(tag_only=True, resume=True)

    def retry_tag_failed(self):
        self.start_auto(tag_only=True, retry="failed")

    def retry_tag_manual(self):
        self.start_auto(tag_only=True, retry="manual")

    def refresh_tags(self):
        picture = self.tag_current or self.current_picture()
        if picture:
            self.start_auto(tag_only=True, pictures=[picture], refresh=True)

    def show_tags(self, result, lines=None):
        self.tag_current, self.tag_snapshot = result.picture, result
        self.tag_editor.setPlainText("\n".join(lines if lines is not None else [tag.text for tag in result.tags]))
        status = "处理中" if result.status == "已核验" else result.status
        self.tag_status.setText(f"标签：{status} · {'人工确认' if result.manual else '自动核验' if result.status == '已保存' else '尚未保存'}\n{result.reason}")
        self.tag_origin.setText(f"{result.platform} {result.source_url}\n{result.scope}")
        translations = [f"{tag.text}：{tag.translation}" for tag in result.tags if tag.translation]
        self.tag_editor.setToolTip("\n".join(translations))

    def load_tags(self, picture):
        self.tag_current, self.tag_snapshot = None, None
        self.tag_editor.clear()
        self.tag_origin.clear()
        self.tag_status.setText("请选择图片查看标签")
        if not picture or not self.root:
            return
        if not picture.path.is_file() and isinstance(self.store, BatchStore):
            item = self.store.latest_item(picture.path)
            if item and item.current_path and Path(item.current_path).is_file():
                picture = inspect_picture(Path(item.current_path))
        if not picture.path.is_file():
            return
        tags = TagStore(self.root)
        try:
            result = tags.result(picture.path) or TagResult(picture)
            if result.picture.fingerprint != picture.fingerprint:
                result = TagResult(picture, reason="图片已变化，请重新获取标签")
            lines = read_lines(sidecar(picture.path)) if sidecar(picture.path).exists() else None
            self.show_tags(result, lines)
        except Exception as exc:
            self.tag_status.setText("标签读取失败：" + safe_error(exc))
        finally:
            tags.close()

    def save_current_tags(self):
        if self.task_running() or not self.tag_current or not self.root:
            return
        if QMessageBox.question(self, "人工确认标签", "确认所选来源及编辑后的标签适用于当前图片？将备份并保存标签 TXT。") != QMessageBox.StandardButton.Yes:
            return
        tags = TagStore(self.root)
        try:
            result = self.tag_snapshot or TagResult(self.tag_current)
            saved = tags.write_tags(result, manual_lines=self.tag_editor.toPlainText().splitlines())
            self.show_tags(saved)
            self.note("标签已保存：" + str(sidecar(saved.picture.path)))
            self.queue_hydrus([saved.picture])
        except Exception as exc:
            self.note("标签保存失败：" + safe_error(exc))
        finally:
            tags.close()

    def read_source_tags(self):
        picture, url = self.tag_current or self.current_picture(), self.selected_url()
        platform = platform_for(url)
        if not picture or platform not in TAG_SOURCE_PRIORITY:
            self.note("请先选择图片及 Danbooru/Gelbooru 作品来源")
            return
        if platform == "Gelbooru":
            url = normalize_booru_url(url, platform)
            if not url:
                self.note("请粘贴 Gelbooru 作品网址或 IQDB 的 MD5 作品链接")
                return
        def received(result):
            tags = TagStore(self.root)
            try:
                tags.record(result)
            finally:
                tags.close()
            if result.picture == (self.tag_current or self.current_picture()):
                self.show_tags(result)
                self.details.setCurrentIndex(1)
            else:
                self.note("来源标签已读取并记录，请重新选中对应图片查看")
        self.background(tag_metadata_job, (picture, url), received)

    def review_tags(self):
        if not self.root or self.task_running():
            return
        tags = TagStore(self.root)
        try:
            items = [decode_result(raw) for (raw,) in tags.connection.execute("SELECT data FROM tag_records")]
        finally:
            tags.close()
        items = [item for item in items if item.status == "待人工" and item.picture.path.is_file()]
        if not items:
            self.note("没有标签待人工项目")
            return
        self.open_review_dialog(items,tag_mode=True)

    def retry_auto(self):
        self.start_auto(retry="failed")

    def retry_manual(self):
        self.start_auto(retry="manual")

    def configure_gelbooru(self):
        if self.task_running():
            self.note("请等待当前任务结束后配置 Gelbooru API")
            return
        try:
            account = gelbooru.get_account()
        except Exception:
            account = {}
            self.note("无法读取 Gelbooru API 账号，请重新设置")
        dialog = QDialog(self)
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
            self.note("已保存 Gelbooru API 账号，可重试标签任务")
            dialog.accept()
            self.schedule_site_retry("Gelbooru")

        def clear_config():
            try:
                gelbooru.clear_account()
            except Exception:
                QMessageBox.warning(dialog, "移除失败", "无法更新本机凭据管理器")
                return
            self.note("已移除 Gelbooru API 认证")
            dialog.accept()

        save.clicked.connect(save_config)
        clear.clicked.connect(clear_config)
        for button in (settings, save, clear):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        dialog.exec()

    def configure_danbooru(self):
        if self.task_running():
            self.note("请等待当前任务结束后配置 Danbooru 账号")
            return
        try:
            account = get_account() or {}
        except Exception:
            account = {}
            self.note("无法读取 Danbooru 账号，请重新设置")
        dialog = QDialog(self)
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
            self.note("已保存 Danbooru 账号；下次获取候选时验证账号身份并使用官方原图接口")
            dialog.accept()
            self.schedule_site_retry('Danbooru')
        def clear_config():
            try:
                clear_account()
            except Exception:
                QMessageBox.warning(dialog, "移除失败", "无法更新本机凭据管理器")
                return
            self.note("已移除 Danbooru API 认证，将使用原有浏览器会话方式")
            dialog.accept()
        save.clicked.connect(save_config)
        clear.clicked.connect(clear_config)
        for button in (browser, save, clear):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        dialog.exec()

    def pause_auto(self):
        if self.batch_control and self.batch_active:
            self.batch_control.request("paused")
            self.task_transition='pausing'
            self.update_workspace_controls()
            self.automation_hold=True
            self.note("已请求暂停，当前网络步骤或替换完成后保存检查点")

    def stop_auto(self):
        if self.batch_control and self.batch_active:
            self.batch_control.request("stopped")
            self.task_transition='stopping'
            self.update_workspace_controls()
            self.automation_hold=True
            self.note("已请求停止，当前步骤结束后保存进度和报告")

    @Slot(object)
    def batch_event(self, event):
        if event['kind']=='hydrus':
            self.hydrus_connection_status.setText('最近同步：'+event['status']+' '+event['reason'])
            self.refresh_hydrus_picture()
            return
        if event['kind']=='metrics':
            self.last_metrics=event['metrics']
            data=self.last_metrics;counts=data['counts']
            self.efficiency_status.setText(f"效率：累计 {data['elapsed']:.1f} 秒 · 查询缓存 {data['query_hit_rate']:.0%} · 跨目录候选 {counts.get('candidates_shared_hit',0)} 次 · 后台计算 {data['seconds'].get('local_compute',0):.1f} 秒")
            return
        if event["kind"] == "tag_item":
            item = event["item"]
            self.tag_states[str(item.picture.path)] = item.status
            if not event.get("combined"):
                index = next((i for i, p in enumerate(self.pictures) if p.path == item.picture.path), -1)
                if index >= 0:
                    self.files.setCurrentRow(index)
                    self.files.item(index).setText(f"[标签{item.status}] {item.picture.path.relative_to(self.root)}")
                self.batch_states[str(item.picture.path)] = item.status
                done = sum(s not in TAG_PENDING for s in self.batch_states.values())
                self.progress.setValue(done)
                self.batch_status.setText(f"标签处理 {done}/{len(self.pictures)} | " + " · ".join(f"{s} {n}" for s, n in Counter(self.batch_states.values()).items()))
            self.show_tags(item)
            self.details.setCurrentIndex(1)
            return
        if event["kind"] == "scan":
            self.batch_status.setText(f"正在扫描，已找到 {event['count']} 张待处理图片")
            return
        if event["kind"] in ("queue", "tag_queue"):
            self.file_filter.setCurrentIndex(0);self.file_search.clear()
            self.last_batch_id = event["batch_id"]
            self.cleanup_candidates()
            self.files.clear()
            self.pictures = [item.picture for item in event["items"]]
            self.batch_states = {str(item.picture.path): item.status for item in event["items"]}
            for item in event["items"]:
                self.files.addItem(f"[{item.status}] {item.picture.path.relative_to(self.root)}")
            self.progress.setMaximum(max(1, len(self.pictures)))
            self.filter_files()
        else:
            item = event["item"]
            index = next((i for i, picture in enumerate(self.pictures) if picture.path == item.picture.path), -1)
            if index >= 0:
                self.files.setCurrentRow(index)
                self.files.item(index).setText(f"[{item.status}] {item.picture.path.relative_to(self.root)}")
            self.batch_states[str(item.picture.path)] = item.status
            self.cleanup_candidates()
            candidates = [item.selected] if item.selected else item.candidates
            if candidates:
                self.fetched(item.picture, candidates)
            if item.source_results:
                self.results = display_sources([SearchResult(**value) for value in item.source_results])
                self.sources.clear()
                for result in self.results:
                    self.sources.addItem(f"{result.engine} | {result.platform} | {result.similarity:.1f}% | {result.url}")
            if item.source_url:
                self.manual.setText(item.source_url)
            if item.status == "已替换" and item.selected and Path(item.backup).is_file():
                before = replace(item.picture, path=Path(item.backup))
                self.preview_override = (before, item.selected)
                self.show_image(self.before, before.path, "替换前的备份")
                self.show_image(self.after, item.selected.local_path, "替换后的图片")
                self.update_comparison()
            elif item.status == "待人工":
                self.comparison_status.setText("待人工：" + item.reason)
            elif item.status == "分辨率相同":
                self.comparison_status.setText("分辨率相同：保留本地图")
            elif item.status == "名称冲突":
                self.comparison_status.setText(item.reason)
            if item.tag_result and "picture" in item.tag_result:
                self.show_tags(decode_result(item.tag_result))
        counts = Counter(self.batch_states.values())
        done = sum(count for status, count in counts.items() if status not in PENDING_STATUSES)
        self.progress.setValue(done)
        self.batch_status.setText(f"自动处理 {done}/{len(self.pictures)} | " + " · ".join(f"{s} {n}" for s, n in counts.items()))
        if self.tag_states:
            self.batch_status.setText(self.batch_status.text() + " | 标签：" + " · ".join(f"{s} {n}" for s, n in Counter(self.tag_states.values()).items()))

    def batch_finished(self, summary):
        self.lock_batch_controls(False)
        self.last_batch_id = summary["batch_id"]
        status = {"completed": "批次完成", "paused": "批次已暂停", "stopped": "批次已停止"}[summary["status"]]
        counts = " · ".join(f"{s} {n}" for s, n in summary["counts"].items())
        if summary.get("tag_counts"):
            counts += " | 标签：" + " · ".join(f"{s} {n}" for s, n in summary["tag_counts"].items())
        self.batch_status.setText(f"{status} | {counts} | {summary['reason']}")
        self.note(status + "；" + summary["reason"])
        if summary["report"]:
            self.note("本批次报告：" + summary["report"])
        self.update_key_status()
        self.last_metrics=summary.get('metrics',self.last_metrics)
        if summary.get('metrics_report'):
            self.note('效率统计报告：'+summary['metrics_report'])
        if self.watch_claimed and self.store:
            if summary['status']=='completed':
                self.store.watch_finish(self.watch_claimed)
            self.watch_claimed=[]
        if summary['status']!='completed':
            self.automation_hold=True
        if summary.get('hydrus'):
            self.hydrus_finished({**summary['hydrus'],'status':summary['status']})

    def batch_failed(self, error):
        self.lock_batch_controls(False)
        self.note("批处理异常，请检查进度和备份后继续：" + error)
        self.watch_claimed=[]
        self.automation_hold=True

    def review_auto(self):
        if not isinstance(self.store, BatchStore) or self.task_running():
            return
        items = self.store.review_items()
        if not items:
            self.note("没有待人工复核的项目")
            return
        self.open_review_dialog(items)

    def review_tag_lines(self,item,candidate):
        if candidate.platform not in TAG_SOURCE_PRIORITY:
            raise ValueError("该站点已停用标签获取，请选择 Danbooru 或 Gelbooru 来源")
        if item.source_url==candidate.source_url and item.tags:
            return [tag.text for tag in item.tags]
        key = metadata_cache_key(candidate.source_url)
        cached=self.store.cache_get(key,'tags')
        if not cached:
            shared=SharedCache(shared_root(PROFILES))
            try:
                cached=shared.get(key,'tags')
            finally:
                shared.close()
        if not cached:
            raise ValueError('该来源没有缓存标签，请先在主界面读取所选来源标签后复核')
        return [Tag(**tag).text for tag in cached['tags']]

    def open_review_dialog(self,items,tag_mode=False):
        def action(item,candidate,operation,lines):
            current=inspect_picture(item.picture.path)
            if current.fingerprint!=item.picture.fingerprint:
                raise ValueError('原图已变化，请重新扫描')
            info=inspect_picture(candidate.local_path)
            if candidate.fingerprint and info.fingerprint!=candidate.fingerprint:
                raise ValueError('候选在预览后发生变化，请重新获取')
            candidate=replace(candidate,width=info.width,height=info.height,format=info.format)
            if tag_mode:
                original_lines=self.review_tag_lines(item,candidate)
                result=replace(item,tags=[tag_from_text(value) for value in original_lines],source_url=candidate.source_url,
                               platform=candidate.platform,manual=True,reason='人工确认候选及标签')
                self.store.write_tags(result,manual_lines=lines)
            else:
                batch=self.store.create_batch(BatchOptions(),[current])
                if is_upgrade(current,info,allow_equal=True):
                    result=self.store.replace_safely(batch,current,candidate,allow_equal=True)
                else:
                    result=BatchItemResult(current,'无需替换',
                                           '人工确认来源；候选未满足尺寸提升条件',selected=candidate,source_url=candidate.source_url)
                result.reason+='；人工确认'
                result.source_results=item.source_results
                self.store.write_result(batch,result)
                report=self.store.export_batch(batch)
                self.store.set_batch_status(batch,'completed',str(report))
            self.note('人工复核已保存：'+current.path.name)
            synced=replace(current,path=Path(result.current_path),width=info.width,height=info.height,
                           format=info.format,fingerprint=result.after_fingerprint) if not tag_mode and result.status=='已替换' else current
            self.queue_hydrus([synced])
        ReviewDialog(list(items),action,self,tag_mode,self.review_tag_lines if tag_mode else None).exec()
        self.start_scan()

    def retry_by_reason(self):
        if not self.root or self.task_running():
            return
        self.store.backfill_retries()
        dialog=RetryDialog(self.store,self)
        if dialog.exec()==QDialog.DialogCode.Accepted:
            spec=dialog.spec();mode=dialog.mode.currentData()
            paths=self.store.retry_paths(spec,mode)
            if paths:
                self.automation_hold=False
                self.start_auto(retry=spec,tag_only=mode=='tag',pictures=paths)
            else:
                self.note('没有符合所选原因的失败项')

    def show_efficiency(self):
        dialog=QDialog(self);dialog.setWindowTitle('效率统计与共享缓存');dialog.resize(650,520)
        layout=QVBoxLayout(dialog);text=QTextEdit();text.setReadOnly(True);layout.addWidget(text)
        records=QComboBox();records.addItem('当前运行',None)
        if self.store:
            for batch,mode in self.store.connection.execute('SELECT batch,mode FROM efficiency_metrics ORDER BY rowid DESC LIMIT 50'):
                records.addItem(batch+(' 标签' if mode=='tag' else ' 图片'),(batch,mode))
        layout.insertWidget(0,records)
        def refresh():
            key=records.currentData()
            text.setPlainText(stats_text(self.store.metrics_get(*key) if key and self.store else self.last_metrics))
        timer=QTimer(dialog);timer.setInterval(1000);timer.timeout.connect(refresh);timer.start()
        records.currentIndexChanged.connect(refresh)
        clear=QPushButton('清空跨目录共享缓存索引（保留备份与人工记录）')
        clear.setEnabled(not self.task_running())
        def clear_cache():
            cache=SharedCache(shared_root(PROFILES))
            try:cache.clear()
            finally:cache.close()
            self.note('共享缓存索引已清空，现有预览文件不会立即删除')
        clear.clicked.connect(clear_cache);layout.addWidget(clear);refresh();dialog.exec()

    def set_watch(self, enabled):
        if self.watch_service:
            self.watch_service.close();self.watch_service=None
        if enabled:
            if not self.root:
                self.watch_switch.setChecked(False);self.note('请先选择要监控的图片目录');return
            self.automation_hold=False
            self.watch_service=WatchService(self.root,self.watch_ready.emit,self.watch_error.emit)
            self.watch_service.start()
            for path,signature,_ in self.store.watch_pending():
                self.watch_service.watch.known.pop(path,None)
            self.note('正在监控新增图片；文件大小和修改时间稳定至少4秒后加入持久队列。已有图片需手动启动批次')
        else:
            self.note('目录监控已关闭；未处理的新图队列保留')

    def set_network_retry(self, enabled):
        if enabled:
            self.automation_hold=False
            if self.store:self.store.backfill_retries()

    @Slot(object)
    def new_watch_items(self, items):
        if not self.root or not self.store or not self.watch_switch.isChecked():return
        items=[(path,signature) for path,signature in items if Path(path).resolve().is_relative_to(self.root.resolve())]
        self.store.enqueue_watch(items,'tag' if self.watch_mode.currentIndex()==0 else 'combined')
        self.note(f'监控队列新增 {len(items)} 张；当前任务结束后处理')

    def dispatch_automation(self):
        if self.dispatch_hydrus_pending():return
        if (not self.root or not self.store or self.task_running() or self.batch_active or self.transfer_active
                or self.automation_hold or self.settings_dialog.isVisible() or QApplication.activeModalWidget() is not None or not self.api_pool.states):return
        if self.api_pool.availability()[0] in ('access','invalid','long'):return
        if self.retry_site.isChecked():
            for platform in list(self.login_retry_sites):
                if self.retry_logged_site(platform):return
        if self.watch_switch.isChecked():
            queued=self.store.watch_pending()
            ready=[]
            for path,signature,mode in queued:
                try:
                    stat=Path(path).stat()
                    if [stat.st_size,stat.st_mtime_ns]!=json.loads(signature):continue
                    if not ready or ready[0][2]==mode:ready.append((path,signature,mode))
                except OSError:
                    self.store.watch_finish([(path,signature)])
                if len(ready)>=64:break
            if ready:
                self.watch_claimed=[(p,sig) for p,sig,_ in ready]
                self.start_auto(tag_only=ready[0][2]=='tag',write_tags=True,pictures=[Path(p) for p,_,_ in ready])
                return
        if self.retry_network.isChecked() and network_available():
            spec=RetrySpec('network',automatic=True)
            for mode in ('image','tag'):
                paths=self.store.retry_paths(spec,mode,due_only=True)
                if paths:
                    self.start_auto(retry=spec,tag_only=mode=='tag',pictures=paths)
                    return

    def login_finished(self, platform):
        self.note('专用登录任务已结束；网页会话与 API 查询分别验证' if platform=='SauceNAO' else '登录任务已结束，会话已保存在本机')
        self.schedule_site_retry(platform)

    def schedule_site_retry(self,platform):
        if self.retry_site.isChecked() and self.store:
            self.automation_hold=False
            if platform not in self.login_retry_sites:self.login_retry_sites.append(platform)
            self.login_retry_seen={key for key in self.login_retry_seen if key[2]!=platform}
            if platform=='SauceNAO':self.api_pool.set_browser_mode(self.api_pool.browser_mode)
            QTimer.singleShot(500,self.dispatch_automation)

    def retry_logged_site(self, platform):
        if not self.store or self.task_running() or QApplication.activeModalWidget() is not None:return False
        self.store.backfill_retries()
        for kind in ('login','access'):
            spec=RetrySpec(kind,platform)
            for mode in ('image','tag'):
                paths=[p for p in self.store.retry_paths(spec,mode) if (str(p),mode,platform) not in self.login_retry_seen]
                if paths:
                    self.login_retry_seen.update((str(p),mode,platform) for p in paths)
                    self.start_auto(retry=spec,tag_only=mode=='tag',pictures=paths);return True
        if platform in self.login_retry_sites:self.login_retry_sites.remove(platform)
        return False

    def clear_candidate_cache(self):
        if isinstance(self.store, BatchStore) and not self.task_running():
            self.cleanup_candidates()
            self.store.prune_cache(clear_review=True)
            self.select_picture(self.files.currentRow())
            self.note("已清理非待续跑的候选缓存；待人工来源记录保留，可重新获取")

    def update_key_status(self):
        available = sum(not state.disabled and state.blocked_until <= self.api_pool.clock()
                        for state in self.api_pool.states)
        self.key_status.setText(f"SauceNAO：{len(self.api_pool.states)} 个 Key（可尝试 {available} 个）")
        if self.api_pool.daily_fallback_ready():
            self.key_status.setText("SauceNAO 每日额度用尽 → IQDB")
        elif self.api_pool.availability()[0] == "access":
            self.key_status.setText("SauceNAO 连接/访问暂停（非额度耗尽）")
        self.key_status.setToolTip("\n".join(self.api_pool.descriptions()))
        if self.api_pool.availability()[0]=='access':text,state='连接：需要处理','warning'
        elif not self.api_pool.states:text,state='连接：未配置','warning'
        elif self.api_pool.daily_fallback_ready():text,state='连接：IQDB','configured'
        elif self.api_pool.availability()[0]=='invalid':text,state='连接：认证失败','warning'
        elif self.api_pool.availability()[0] in ('short','long'):text,state='连接：额度等待','warning'
        else:text,state=f'连接：已配置 {len(self.api_pool.states)} 个 Key','configured'
        self.connection_button.setText(text)
        if self.connection_button.property('state')!=state:
            self.connection_button.setProperty('state',state)
            self.connection_button.style().unpolish(self.connection_button);self.connection_button.style().polish(self.connection_button)
        self.connection_button.setToolTip(self.key_status.text()+'\n点击打开连接与登录设置')

    def manage_keys(self):
        if self.task_running():
            self.note("请等待当前任务结束后修改 API Key")
            return
        dialog = ApiKeyDialog(self.api_pool, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                set_api_key("\n".join(dialog.values))
            except Exception:
                self.note("无法保存 SauceNAO Key，请检查 Windows 凭据管理器是否可用")
                return
            self.api_pool.set_keys(dialog.values)
            self.update_key_status()
            self.note(f"已保存 {len(dialog.values)} 个 SauceNAO Key，重复 Key 已合并")
            self.schedule_site_retry('SauceNAO')

    @Slot(str)
    def note(self, message):
        self.log.append(message)
        self.statusBar().showMessage(message)
        if self.transfer_active:
            self.transfer_message = message
            self.task_hint.setText(message)

    def task_running(self):
        return self.thread.isRunning()

    def background(self, action, args, callback, on_error=None):
        if self.task_running():
            self.note("请等待当前任务结束")
            return
        worker = Job(action, *args)
        self.active_job_kind='login' if action is login_job else 'transfer' if action is transfer_job else 'scan' if action is scan_job else 'manual'
        self.task_transition=''
        self.worker = worker
        self._result_callback = callback
        self._error_callback = on_error
        worker.moveToThread(self.thread)
        self.thread.started.connect(worker.run)
        worker.progress.connect(self.note, Qt.ConnectionType.QueuedConnection)
        worker.done.connect(self.handle_result, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(self.handle_error, Qt.ConnectionType.QueuedConnection)
        self.thread.finished.connect(worker.deleteLater)
        self.thread.start()
        self.update_workspace_controls()

    @Slot()
    def worker_finished_ui(self):
        self.workspace_finished()

    @Slot(object)
    def handle_result(self, result):
        try:
            if self._result_callback:
                self._result_callback(result)
        except Exception as exc:
            self.note(f"结果处理失败：{exc}")
        finally:
            self._result_callback = None
            self._error_callback = None
            self.thread.quit()

    @Slot(str)
    def handle_error(self, error):
        try:
            if self._error_callback:
                self._error_callback(error)
            else:
                self.note("处理失败：" + error)
        except Exception as exc:
            self.note(f"错误记录失败：{exc}；原始原因：{error}")
        finally:
            self._result_callback = None
            self._error_callback = None
            self.thread.quit()

    def choose_folder(self):
        if self.task_running():
            self.note("请等待当前任务结束后切换文件夹")
            return
        folder = QFileDialog.getExistingDirectory(self, "选择图片文件夹")
        if folder:
            self.watch_switch.setChecked(False)
            self.automation_hold=False
            self.last_metrics={}
            if self.store:
                self.store.close()
            self.root = Path(folder)
            self.store = TagStore(self.root)
            conflicts = self.store.recover()
            conflicts += self.store.recover_tags()
            if conflicts:
                self.note("检测到中断替换冲突，请保留文件并人工核对：" + "；".join(conflicts))
            self.folder.setText(folder)
            self.pictures.clear()
            self.files.clear()
            self.review_queue_loaded=False
            self.refresh_resume_state()
            self.update_workspace_controls()
            self.start_scan()

    def set_sauce_browser(self, enabled):
        if self.task_running():
            self.browser_connection.blockSignals(True)
            self.browser_connection.setChecked(self.api_pool.browser_mode)
            self.browser_connection.blockSignals(False)
            self.note("请先暂停或结束当前任务，再切换 SauceNAO 连接方式")
            return
        self.api_pool.set_browser_mode(enabled)
        self.note("SauceNAO 将在专用查询窗口上传图片；请先关闭另开的专用登录窗口。查询窗口出现验证时请手动完成并保持打开；网页登录与 API Key 认证分别判断" if enabled else "SauceNAO 已切回直接 HTTP 连接")

    def import_old_progress(self):
        if self.task_running():
            self.note("请先结束当前任务再导入处理记录")
            return
        if not self.root:
            self.note("请先选择已移动图片的新目录")
            return
        source=QFileDialog.getExistingDirectory(self,"选择保留 .image_upgrader_backups 的旧图片目录；整目录移动可选当前目录")
        if source:
            self.cancelled[0]=False
            self.lock_transfer_controls(True)
            self.background(transfer_job,(Path(source),self.root,self.cancelled),self.progress_imported,self.transfer_failed)

    def lock_transfer_controls(self, active):
        self.transfer_active=active
        self.transfer_message = "准备导入旧目录处理记录" if active else ""
        self.progress.setRange(0, 0 if active else 1)
        if not active:
            self.progress.setValue(0)
        self.update_workspace_controls()

    def transfer_failed(self, error):
        self.lock_transfer_controls(False)
        self.note("导入处理记录失败："+error)

    def progress_imported(self, result):
        self.lock_transfer_controls(False)
        summary,pictures,skipped=result
        self.scanned((pictures,skipped))
        self.note(f"导入完成：图片状态 {summary['images']}，标签记录 {summary['tags']}，原图备份 {summary['backups']}，待人工候选 {summary['candidates']}；已有记录 {summary['existing']}，未匹配 {summary['unmatched']}，歧义 {summary['ambiguous']}")
        for warning in summary["warnings"]:
            self.note(warning)

    def start_scan(self, refresh_queue=False):
        if not self.root:
            self.note("请先选择文件夹")
            return
        self.cancelled[0] = False
        self.background(rescan_job if refresh_queue else scan_job, (self.root, self.cancelled), self.scanned)

    def scanned(self, result):
        pictures, skipped = result
        self.pictures = pictures
        self.files.clear()
        for picture in pictures:
            previous = self.store.get(picture.path) if self.store else None
            status = previous[1] if previous and previous[0] == picture.fingerprint else "待处理"
            if isinstance(self.store, BatchStore):
                saved = self.store.result_for(picture)
                if saved:
                    status = saved.status
            self.files.addItem(f"[{status}] {picture.path.relative_to(self.root)}  {picture.width}×{picture.height} {picture.format}")
        for path, reason in skipped:
            if self.store:
                self.store.save(Path(path), "", "已跳过", reason=reason)
        self.progress.setMaximum(max(len(pictures), 1))
        self.progress.setValue(len(pictures))
        self.note(f"扫描完成：{len(pictures)} 张，跳过 {len(skipped)} 项")
        self.refresh_file_statuses()

    def stop(self):
        self.cancelled[0] = True
        self.automation_hold=True
        self.task_transition='cancelling'
        self.update_workspace_controls()
        self.note("已请求中断导入；正在结束当前读取/复制并回滚未提交记录" if self.transfer_active
                  else "已请求中断；当前网络请求完成后停止")

    def current_picture(self):
        index = self.files.currentRow()
        return self.pictures[index] if 0 <= index < len(self.pictures) else None

    def select_picture(self, index):
        if self.ui_closed:return
        self.preview_override = None
        self.cleanup_candidates()
        self.results.clear()
        self.sources.clear()
        picture = self.current_picture()
        self.show_image(self.before, picture.path if picture else None,
                        f"本地：{picture.width}×{picture.height}" if picture else "本地图片")
        self.show_image(self.after, None, "候选图片")
        self.update_comparison()
        if not self.batch_active and picture and isinstance(self.store, BatchStore):
            item = self.store.latest_item(picture.path) or self.store.result_for(picture)
            if item and item.status == "已替换" and item.selected and Path(item.backup).is_file() and Path(item.current_path).is_file():
                before = replace(item.picture, path=Path(item.backup))
                candidate = replace(item.selected, local_path=Path(item.current_path), managed=True)
                self.preview_override = (before, candidate)
                self.show_image(self.before, before.path, "替换前备份")
                self.show_image(self.after, candidate.local_path, "替换后图片")
                self.update_comparison()
        self.load_tags(picture)
        if getattr(self,'review_queue_loaded',False) and picture:
            item=self.review_queue_items.get(str(picture.path))
            if item:
                self.fetched(picture,[c for c in item.candidates if c.local_path and c.local_path.is_file()])
                self.results=display_sources([SearchResult(**raw) for raw in item.source_results])
                self.sources.clear()
                for result in self.results:self.sources.addItem(f'{result.platform} | {result.similarity:g}% | {result.url}')
                self.manual.setText(item.source_url or (self.candidates[0].source_url if self.candidates else ''))
        self.update_workspace_controls()
        self.refresh_hydrus_picture()

    def show_image(self, label, path, caption):
        label.setProperty("preview_path", str(path) if path else "")
        label.setProperty("preview_caption", caption)
        try:
            if path and path.exists():
                stat = path.stat()
                key = (str(path), stat.st_size, stat.st_mtime_ns)
                cache = getattr(self, "preview_pixmaps", None)
                if cache is None:
                    cache = self.preview_pixmaps = OrderedDict()
                if key not in cache:
                    with normalized_image(path, (1024, 1024)) as image:
                        cache[key] = QPixmap.fromImage(ImageQt.ImageQt(image))
                cache.move_to_end(key)
                while len(cache) > 4:
                    cache.popitem(last=False)
                pixmap = cache[key]
                label.setPixmap(pixmap.scaled(max(1, label.width() - 8), max(1, label.height() - 8), Qt.AspectRatioMode.KeepAspectRatio,
                                              Qt.TransformationMode.SmoothTransformation))
                label.setToolTip(caption)
                return
        except (OSError, ValueError) as exc:
            caption = f"{caption}：无法预览（{exc}）"
        label.setPixmap(QPixmap())
        label.setText(caption)
        label.setToolTip(caption)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "before"):
            QTimer.singleShot(0, self.refresh_previews)

    def refresh_previews(self):
        if self.ui_closed:return
        for label in (self.before, self.after):
            path = label.property("preview_path")
            if path:
                self.show_image(label, Path(path), label.property("preview_caption") or "")

    def search(self):
        if self.task_running():
            self.note("请等待当前任务结束")
            return
        picture = self.current_picture()
        if not picture:
            self.note("请先选中图片")
        elif not self.api_pool.states:
            self.note("请在“管理 SauceNAO Key”中添加 API Key")
        else:
            self.cancelled[0] = False
            self.background(search_job, (picture, self.api_pool, self.cancelled),
                            lambda result, picture=picture: self.searched(picture, result),
                            lambda error, picture=picture: self.job_failed(picture, "处理失败", error))

    def search_iqdb(self):
        if self.task_running():
            self.note("请等待当前任务结束")
            return
        picture = self.current_picture()
        if not picture:
            self.note("请先选中图片")
            return
        self.cancelled[0] = False
        self.background(search_job, (picture, self.api_pool.iqdb, self.cancelled),
                        lambda result: self.searched(picture, result, record_missing=False),
                        lambda error: self.note("IQDB 查询失败：" + error))

    def searched(self, picture, result, record_missing=True):
        self.update_key_status()
        if picture != self.current_picture():
            self.note("查询已完成；请重新选中原图片查看结果")
            return
        if not record_missing and not result.results:
            self.note(result.message or "IQDB 未找到来源")
            return
        self.results, message = display_sources(result.results), result.message
        self.sources.clear()
        for item in self.results:
            self.sources.addItem(f"{item.engine} | {item.platform} | {item.similarity:.1f}% | {item.title} | {item.url}")
        self.note(message or f"找到 {len(self.results)} 个来源结果；请人工核对")
        if not self.results and self.store:
            status = {"not_found": "未找到来源", "limited": "额度暂停", "blocked":"访问暂停", "error": "查询失败"}.get(result.status, "查询失败")
            self.store.save(picture.path, picture.fingerprint, status, old_size=f"{picture.width}×{picture.height}", reason=message)
            self.update_row(status)

    def select_source(self, index):
        if 0 <= index < len(self.results):
            self.manual.setText(self.results[index].url)

    def selected_url(self):
        return self.manual.text().strip()

    def fetch(self):
        picture, url = self.current_picture(), self.selected_url()
        if not picture or not url:
            self.note("请选择图片和来源网址")
        elif platform_for(url) == "其他":
            self.note("该网址只供手动查看，暂不支持自动获取")
        else:
            self.cleanup_candidates()
            self.background(fetch_job, (url, picture),
                            lambda candidates, picture=picture: self.fetched(picture, candidates),
                            lambda error, picture=picture: self.job_failed(picture, "无法访问", error))

    def job_failed(self, picture, status, error):
        self.update_key_status()
        if self.store:
            self.store.save(picture.path, picture.fingerprint, status, self.selected_url(),
                            f"{picture.width}×{picture.height}", reason=error)
        if picture == self.current_picture():
            self.update_row(status)
        self.note(f"{status}：{error}")

    def fetched(self, picture, candidates):
        if picture != self.current_picture():
            for candidate in candidates:
                if candidate.local_path and not candidate.managed:
                    candidate.local_path.unlink(missing_ok=True)
            self.note("候选下载已完成；请重新选中原图片获取候选")
            return
        self.candidates = list(candidates)
        self.options.clear()
        for item in candidates:
            eligible = bool(picture and item.width >= picture.width and item.height >= picture.height and
                            (item.width > picture.width or item.height > picture.height))
            match = f"匹配 {item.match_score:.2f}" if item.match_score else "手动导入"
            similarity = f"来源 {item.similarity:.1f}% | " if item.similarity else ""
            self.options.addItem(f"{'可替换' if eligible else '尺寸不足'} | {item.width}×{item.height} {item.format} | {similarity}{match}")
        self.note(f"已取得 {len(candidates)} 张候选图片；请预览并确认")
        if candidates:
            self.options.setCurrentRow(0)

    def select_candidate(self, index):
        if 0 <= index < len(self.candidates):
            item = self.candidates[index]
            self.show_image(self.after, item.local_path, f"候选：{item.width}×{item.height} {item.source_url}")
        else:
            self.show_image(self.after, None, "候选图片")
        self.update_comparison()

    def update_comparison(self):
        picture = self.current_picture()
        index = self.options.currentRow()
        candidate = self.candidates[index] if 0 <= index < len(self.candidates) else None
        if self.preview_override:
            picture, candidate = self.preview_override
        before, after = picture_attributes(picture), picture_attributes(candidate)
        differences = ["—"] * 5
        if picture and candidate and picture.width and picture.height:
            width_gain = (candidate.width / picture.width - 1) * 100
            height_gain = (candidate.height / picture.height - 1) * 100
            differences[0] = f"宽 {width_gain:+.0f}% / 高 {height_gain:+.0f}%"
            differences[1] = "相同" if picture.format == candidate.format else f"{picture.format} → {candidate.format}"
            try:
                old_bytes = picture.path.stat().st_size
                new_bytes = candidate.local_path.stat().st_size if candidate.local_path else None
                if old_bytes and new_bytes is not None:
                    differences[2] = f"{(new_bytes / old_bytes - 1) * 100:+.1f}%"
            except OSError:
                pass
            same_ratio = picture.width * candidate.height == picture.height * candidate.width
            differences[3] = "相同" if same_ratio else "比例不同，请核对画面"
            factor = candidate.width * candidate.height / (picture.width * picture.height)
            differences[4] = f"×{factor:.2f}"
            if candidate.width < picture.width or candidate.height < picture.height:
                status = "不可替换：候选图至少一边小于本地图。"
            elif candidate.width == picture.width and candidate.height == picture.height:
                status = "分辨率相同。核对画质后可手动确认替换。"
            else:
                status = "满足尺寸条件：请核对画面一致后，点击“确认替换”。"
            if not same_ratio:
                status += " 注意：两图宽高比不同。"
        elif picture:
            status = "已显示本地图片属性，请选择候选图片进行对比。"
        else:
            status = "请选择本地图片和候选图片以查看对比。"
        if self.preview_override:
            status = "已替换并保留原图备份：当前对比为替换前备份与替换后的文件。"
        for row in range(5):
            for column, value in enumerate((before[row], after[row], differences[row]), start=1):
                cell = QTableWidgetItem(value)
                cell.setToolTip(value)
                self.comparison.setItem(row, column, cell)
        self.comparison_status.setText(status)
        similarity = f"来源 {candidate.similarity:.1f}% | " if candidate and candidate.similarity else ""
        self.candidate_source.setText(f"{candidate.platform} | {similarity}{candidate.source_url}" if candidate else "")
        self.update_workspace_controls()

    def open_source(self):
        if self.selected_url():
            webbrowser.open(self.selected_url())

    def update_row(self, status):
        index = self.files.currentRow()
        picture = self.current_picture()
        if picture and index >= 0:
            self.files.item(index).setText(f"[{status}] {picture.path.relative_to(self.root)}  {picture.width}×{picture.height} {picture.format}")

    def skip(self):
        picture = self.current_picture()
        if picture and self.store:
            if isinstance(self.store, BatchStore):
                batch = self.store.create_batch(BatchOptions(), [picture])
                self.store.write_result(batch, BatchItemResult(picture, "已跳过", "用户跳过", source_url=self.selected_url()))
                self.store.set_batch_status(batch, "completed")
            self.store.save(picture.path, picture.fingerprint, "已跳过", self.selected_url(),
                            f"{picture.width}×{picture.height}")
            self.update_row("已跳过")
            self.note("已跳过")

    def replace(self):
        if self.batch_active:
            self.note("自动处理中，请先暂停")
            return
        picture = self.current_picture()
        index = self.options.currentRow()
        if not picture or not (0 <= index < len(self.candidates)) or not self.root or not self.store:
            self.note("请选择本地图片和已下载的候选图片")
            return
        candidate = self.candidates[index]
        if not candidate.local_path:
            return
        try:
            current = inspect_picture(candidate.local_path)
            if not is_upgrade(picture, current, allow_equal=True):
                self.store.save(picture.path, picture.fingerprint, "无需替换", candidate.source_url,
                                f"{picture.width}×{picture.height}", f"{current.width}×{current.height}", reason="候选图片尺寸不足")
                self.update_row("无需替换")
                self.note("候选图片宽高未同时满足要求")
                return
            question = (f"确认用 {current.width}×{current.height} 的图片替换\n{picture.path}\n"
                        f"原图 {picture.width}×{picture.height} 将保存备份。")
            if QMessageBox.question(self, "确认替换", question) != QMessageBox.StandardButton.Yes:
                return
            if isinstance(self.store, BatchStore):
                batch = self.store.create_batch(BatchOptions(), [picture])
                try:
                    result = self.store.replace_safely(batch, picture, candidate, allow_equal=True)
                    target, backup = Path(result.current_path), Path(result.backup)
                    self.store.set_batch_status(batch, "completed")
                except Exception as exc:
                    status = "名称冲突" if isinstance(exc, FileExistsError) else "处理失败"
                    self.store.write_result(batch, BatchItemResult(picture, status, safe_error(exc), source_url=candidate.source_url))
                    self.store.set_batch_status(batch, "completed")
                    raise
            else:
                target, backup = replace_picture(picture, candidate, self.root, self.batch, allow_equal=True)
            self.store.save(picture.path, picture.fingerprint, "已替换", candidate.source_url,
                            f"{picture.width}×{picture.height}", f"{current.width}×{current.height}",
                            str(target), str(backup))
            row = self.files.currentRow()
            self.cleanup_candidates()
            self.pictures[row] = inspect_picture(target)
            self.files.item(row).setText(f"[已替换] {target.relative_to(self.root)}  {current.width}×{current.height} {current.format}")
            self.select_picture(row)
            self.note(f"替换完成：{target}；备份：{backup}")
            self.queue_hydrus([self.pictures[row]])
        except Exception as exc:
            status = "名称冲突" if isinstance(exc, FileExistsError) else "处理失败"
            self.store.save(picture.path, picture.fingerprint, status, candidate.source_url,
                            f"{picture.width}×{picture.height}", reason=str(exc))
            self.update_row(status)
            self.note(f"替换失败：{exc}")

    def restore(self):
        picture = self.current_picture()
        if not picture or not self.store:
            return
        original_path = picture.path
        saved = self.store.result_for(picture) if isinstance(self.store, BatchStore) else None
        if saved and saved.status == "已替换":
            original_path = saved.picture.path
            row = (saved.current_path, saved.backup)
        else:
            row = self.store.connection.execute("SELECT replacement,backup FROM results WHERE original=?", (str(picture.path),)).fetchone()
        if not row or not all(row):
            self.note("该图片没有可用的替换备份")
            return
        if QMessageBox.question(self, "恢复备份", f"确认恢复 {original_path}？") != QMessageBox.StandardButton.Yes:
            return
        try:
            restore_picture(original_path, Path(row[0]), Path(row[1]))
            restored = inspect_picture(original_path)
            self.store.save(original_path, restored.fingerprint, "已恢复", old_size=f"{restored.width}×{restored.height}")
            self.pictures[self.files.currentRow()] = restored
            tags = TagStore(self.root)
            try:
                tags.link_paths(picture.path, restored.path)
                previous_tags = tags.result(restored.path) or tags.result(picture.path)
                if previous_tags:
                    tags.record(replace(previous_tags, picture=restored, status="未处理", reason="图片已恢复；原路径 TXT 保留，可重新获取或保存标签", sidecar_hash=""))
            finally:
                tags.close()
            self.update_row("已恢复")
            self.select_picture(self.files.currentRow())
            self.note("已从备份恢复")
        except Exception as exc:
            self.note(f"恢复失败：{exc}")

    def export(self):
        if not self.store:
            return
        filename, _ = QFileDialog.getSaveFileName(self, "导出结果报告", str(self.root / "图片处理报告.csv"), "CSV (*.csv)")
        if filename:
            self.store.export_csv(Path(filename))
            self.note(f"报告已导出：{filename}")

    def login(self):
        if self.task_running():
            self.note("请等待当前任务完成；若登录窗口已关闭，请点击“结束登录任务”")
            return
        self.login_stop.clear()
        platform=self.site.currentText()
        self.background(login_job, (platform, self.login_stop),lambda _:self.login_finished(platform))

    def finish_login(self):
        self.login_stop.set()
        self.task_transition='cancelling'
        self.update_workspace_controls()
        self.note("已请求结束登录任务，请稍候")

    def normal_login(self):
        webbrowser.open(LOGIN_URLS[self.site.currentText()])
        self.note("普通浏览器的 SauceNAO 登录状态不会自动转入程序；请勾选浏览器连接，并在查询窗口内手动完成验证" if self.site.currentText() == "SauceNAO" else "请在普通浏览器登录并另存原图，再点击“导入另存的原图”；普通浏览器登录状态不用于自动提取")

    def import_image(self):
        picture = self.current_picture()
        if not picture:
            self.note("请先选择要替换的本地图片")
            return
        filename, _ = QFileDialog.getOpenFileName(self, "导入在浏览器中另存的原图", "", "图片 (*.jpg *.jpeg *.png *.webp)")
        if filename:
            self.cleanup_candidates()
            self.background(import_job, (filename, picture, self.selected_url()),
                            lambda candidates, picture=picture: self.fetched(picture, candidates),
                            lambda error, picture=picture: self.job_failed(picture, "处理失败", error))

    def clear_login(self):
        platform = self.site.currentText()
        path = PROFILES / platform
        try:
            ensure_native_closed(PROFILES, platform)
        except ValueError as exc:
            self.note(str(exc))
            return
        if self.task_running():
            self.note("请先关闭正在运行的登录窗口")
            return
        if QMessageBox.question(self, "清除登录数据", f"清除 {platform} 的本机登录会话？") == QMessageBox.StandardButton.Yes:
            shutil.rmtree(path, ignore_errors=True)
            self.note(f"已清除 {platform} 登录数据")

    def cleanup_candidates(self):
        self.preview_override = None
        for candidate in self.candidates:
            if candidate.local_path and not candidate.managed:
                candidate.local_path.unlink(missing_ok=True)
        self.candidates.clear()
        self.options.clear()
        self.show_image(self.after, None, "候选图片")
        self.update_comparison()

    def closeEvent(self, event):
        if self.ui_closed:
            event.accept();return
        if self.batch_active:
            self.pause_auto()
            self.note("正在保存自动处理进度，任务暂停后可再次关闭窗口")
            event.ignore()
            return
        if self.task_running():
            self.note("请先关闭登录窗口或等待当前任务完成")
            event.ignore()
            return
        self.ui_closed=True
        self.theme_controller.close()
        self.key_timer.stop()
        self.cleanup_candidates()
        self.settings_dialog.close()
        self.automation_timer.stop()
        if self.watch_service:
            self.watch_service.close();self.watch_service=None
        if self.store:
            self.store.close()
        event.accept()


def main():
    app = QApplication(sys.argv)
    window = Window()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
