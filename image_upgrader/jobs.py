"""Background jobs. Profiles are injected so the window module owns that setting."""
from __future__ import annotations

import re
import sqlite3
import time
from dataclasses import asdict, replace
from pathlib import Path

from PySide6.QtCore import QObject, Signal, Slot

from .batch import BatchOptions, canonical_url
from .batch_store import BatchItemResult, candidate_from
from .core import EXTENSIONS, import_candidate, inspect_picture
from .efficiency import Metrics, SharedCache, shared_root
from .folder_progress import scan_with_progress
from .iqdb import IQDBClient, PARSER_REVISION
from .progress_transfer import import_progress
from .search_router import with_iqdb
from .sources import SearchResult, SourceSessionManager, fetch_work, open_login
from .tag_store import TagStore
from .tags import TagResult


def safe_error(exc: Exception) -> str:
    message = str(exc).split("Call log:", 1)[0].strip()
    return re.sub(r"(?im)^.*(?:cookie|authorization|api_key|api-key|password)\s*[:=].*$",
                  "[敏感请求信息已隐藏]", message)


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


def scan_job(root, cancelled, progress, profiles):
    found, skipped = [], []
    def on_skip(path, reason):
        skipped.append((str(path), reason))
        if path.suffix.lower() in EXTENSIONS and reason != "隐藏或链接文件":
            progress(f"扫描跳过：{path}；{reason}")
    store = TagStore(root)
    try:
        store.connect_shared(profiles, Metrics())
        inherited = []
        found = scan_with_progress(store, on_skip, lambda: cancelled[0], progress)
        for picture in found:
            if cancelled[0]:
                break
            previous = store.get(picture.path)
            if store.shared and store.result_for(picture) is None and not (previous and previous[0] == picture.fingerprint):
                try: known = store.shared.get(picture.fingerprint, 'observation')
                except (OSError, sqlite3.Error): known = None
                if known:
                    inherited.append(BatchItemResult(picture, known['status'], known['reason'] + '；扫描时按完整指纹关联共享结论'))
        if inherited and not cancelled[0]:
            batch = store.create_batch(BatchOptions(), [item.picture for item in inherited])
            for item in inherited: store.write_result(batch, item, commit=False)
            store.set_batch_status(batch, 'completed')
            progress(f'已为 {len(inherited)} 张图片关联跨目录结论；原图备份与人工标签仍按路径保留')
    finally: store.close()
    return found, skipped


def transfer_job(source, destination, cancelled, progress):
    return import_progress(source, destination, cancelled, progress, include_scan=True)


def rescan_job(root, cancelled, progress, profiles):
    """Only an explicit rescan extends existing task queues; use already inspected pictures."""
    pictures, skipped = scan_job(root, cancelled, progress, profiles)
    if cancelled[0]:
        return pictures, skipped
    store = TagStore(root)
    try:
        for write_tags in (False, True):
            if cancelled[0]: break
            batch = store.unfinished_batch(write_tags=write_tags)
            if batch:
                store.append_new_items(batch, pictures)
        batch = store.unfinished_tags()
        if batch and not cancelled[0]:
            known = {item.picture.path for item in store.tag_items(batch)}
            for picture in pictures:
                if cancelled[0]: break
                if picture.path not in known and store.needs_tags(picture):
                    store.record(TagResult(picture), batch, commit=False)
                    known.add(picture.path)
            store.connection.commit()
        progress('重新扫描完成；发现的新图片已加入对应未完成任务，继续时将直接恢复队列')
    finally:
        store.close()
    return pictures, skipped


def search_job(picture, pool, cancelled, progress, profiles):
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
    cache = None
    try:
        wait(0)
        fp = inspect_picture(picture.path).fingerprint
        cache_key = 'iqdb:' + fp if isinstance(pool, IQDBClient) else fp
        try:
            cache = SharedCache(shared_root(profiles))
            saved = cache.get(cache_key, 'query')
        except (OSError, sqlite3.Error):
            saved = None
            progress('共享缓存暂不可用，继续直接查询')
        if saved and (saved.get('engine') != 'IQDB' or saved.get('iqdb_parser_revision') == PARSER_REVISION):
            from .saucenao import SearchOutcome
            progress('复用跨目录查询缓存，不消耗 API 次数')
            return SearchOutcome([SearchResult(**r) for r in saved['results']], saved['message'], saved['status'], saved.get('engine', 'SauceNAO'))
        result = with_iqdb(pool).search(picture.path, progress=progress, wait=wait)
        if cache and result.status in ('results', 'not_found'):
            value = asdict(result)
            if result.engine == 'IQDB': value['iqdb_parser_revision'] = PARSER_REVISION
            try: cache.put(cache_key, 'query', value)
            except (OSError, sqlite3.Error): progress('查询已完成，共享缓存未能保存')
        return result
    finally:
        if cache: cache.close()


def fetch_job(url, picture, progress, profiles):
    progress(f"正在访问作品并下载候选：{url}")
    try: cache = SharedCache(shared_root(profiles))
    except (OSError, sqlite3.Error):
        progress('共享缓存暂不可用，继续下载候选')
        return fetch_work(url, picture, profiles)
    try:
        try: saved = cache.get(picture.fingerprint, 'candidates') or {}
        except (OSError, sqlite3.Error): saved = {}
        matching = [candidate_from(c) for c in saved.get('candidates', []) if canonical_url(c['source_url']) == canonical_url(url)]
        if matching:
            progress('复用已校验文件指纹的跨目录候选缓存')
            folder = picture.path.parent / '.image_upgrader_backups' / 'cache' / picture.fingerprint
            folder.mkdir(parents=True, exist_ok=True)
            return [replace(c, local_path=import_candidate(c.local_path, folder, c.source_url).local_path) for c in matching]
        candidates = fetch_work(url, picture, profiles)
        value = {'candidates': [c for c in saved.get('candidates', []) if canonical_url(c['source_url']) != canonical_url(url)] + [asdict(c) for c in candidates]}
        try: cache.put(picture.fingerprint, 'candidates', value)
        except (OSError, ValueError, sqlite3.Error): progress('候选已下载，共享缓存未能保存')
        return candidates
    finally:
        cache.close()


def import_job(path, picture, source_url, progress):
    progress(f"正在导入候选图片：{path}")
    return [import_candidate(Path(path), picture.path.parent, source_url)]


def login_job(platform, stop, progress, profiles):
    if platform == "X":
        progress("请在 X 专用窗口中手动登录；登录阶段不由自动化控制。完成后关闭该专用窗口，再返回程序获取候选。普通浏览器已有登录不会自动转入此窗口")
    if platform == "SauceNAO":
        progress("此入口用于 SauceNAO 专用窗口网页登录，完成后关闭此登录窗口。随后勾选“SauceNAO 浏览器连接”查询；若查询窗口再次要求验证，请在那里手动完成并保持查询窗口打开。网页登录不等于 API Key 认证成功")
        open_login(platform, profiles, stop)
        return platform
    progress(f"请在打开的网站中登录 {platform}，完成后关闭浏览器窗口；若任务仍未结束，点击“结束登录任务”")
    open_login(platform, profiles, stop)
    return platform


def tag_metadata_job(picture, url, progress, profiles):
    progress("读取来源标签：" + url)
    with SourceSessionManager(profiles) as sessions:
        metadata = sessions.metadata(url)
    return TagResult(picture, "待人工", "仅读取来源标签，未核验画面；保存前请人工确认", tags=metadata.tags,
                     source_url=url, platform=metadata.platform, scope=metadata.scope)
