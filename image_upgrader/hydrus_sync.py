"""Independent, resumable outgoing Hydrus sync; never writes image/tag result states."""
from __future__ import annotations

import csv
import hashlib
import json
import shutil
import tempfile
import uuid
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

from .batch import BatchControl, BatchHalt
from .batch_store import encode, timestamp
from .core import BACKUP_DIR, fingerprint, inspect_picture, scan
from .hydrus import HydrusClient, access_key
from .tag_store import TagStore, sidecar

IMAGE_DONE = {'已替换', '无需替换', '分辨率相同', '未找到来源'}
IMAGE_SYNC_RESULTS = IMAGE_DONE | {'查询失败', '无法访问', '处理失败', '待人工', '名称冲突'}
TAG_SYNC_RESULTS = {'已保存', '失败', '待人工', '无可用标签'}


class SyncStore(TagStore):
    def __init__(self, root):
        super().__init__(root)
        self.connection.executescript('''
            CREATE TABLE IF NOT EXISTS hydrus_jobs (
                target TEXT,path TEXT,fingerprint TEXT,status TEXT,reason TEXT,payload TEXT,updated TEXT,
                PRIMARY KEY(target,path));
            CREATE TABLE IF NOT EXISTS hydrus_deliveries (
                target TEXT,fingerprint TEXT,digest TEXT,PRIMARY KEY(target,fingerprint,digest));
            CREATE TABLE IF NOT EXISTS hydrus_sync_meta (name TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS hydrus_workflow_markers (
                target TEXT,fingerprint TEXT,tags TEXT,PRIMARY KEY(target,fingerprint));
        ''')
        if not self.connection.execute("SELECT 1 FROM hydrus_sync_meta WHERE name='nonempty_tags_v1'").fetchone():
            for target,path,raw in self.connection.execute("SELECT target,path,payload FROM hydrus_jobs WHERE status='已同步'").fetchall():
                payload = json.loads(raw)
                if not any(str(tag).strip() for tag in payload.get('tags', [])):
                    payload['tags_done'] = False
                    self.connection.execute("UPDATE hydrus_jobs SET status='等待标签',reason=?,payload=?,updated=? WHERE target=? AND path=? AND payload=?",
                        ('旧记录仅同步了图片，尚无有效标签；请补标签后重试同步，已有图库图片保留',encode(payload),timestamp(),target,path,raw))
            self.connection.execute("INSERT OR IGNORE INTO hydrus_sync_meta VALUES ('nonempty_tags_v1')")
        self.connection.commit()

    def job(self, target, path):
        row = self.connection.execute('SELECT fingerprint,status,reason,payload FROM hydrus_jobs WHERE target=? AND path=?',
                                      (target, str(path))).fetchone()
        return {'fingerprint': row[0], 'status': row[1], 'reason': row[2], 'payload': json.loads(row[3])} if row else None

    def record_sync(self, target, path, fp, status, reason='', payload=None):
        self.connection.execute('REPLACE INTO hydrus_jobs VALUES (?,?,?,?,?,?,?)',
            (target, str(path), fp, status, reason, encode(payload or {}), timestamp()))
        self.connection.commit()

    def delivered(self, target, fp, digest):
        return self.connection.execute('SELECT 1 FROM hydrus_deliveries WHERE target=? AND fingerprint=? AND digest=?',
                                       (target, fp, digest)).fetchone() is not None

    def mark_delivered(self, target, fp, digest):
        self.connection.execute('INSERT OR IGNORE INTO hydrus_deliveries VALUES (?,?,?)', (target, fp, digest))
        self.connection.commit()

    def forget_deliveries(self, target, fp):
        self.connection.execute('DELETE FROM hydrus_deliveries WHERE target=? AND fingerprint=?', (target, fp))
        self.connection.commit()

    def workflow_markers(self, target, fp):
        row = self.connection.execute('SELECT tags FROM hydrus_workflow_markers WHERE target=? AND fingerprint=?',
                                      (target, fp)).fetchone()
        return json.loads(row[0]) if row else []

    def save_workflow_markers(self, target, fp, tags):
        self.connection.execute('REPLACE INTO hydrus_workflow_markers VALUES (?,?,?)', (target, fp, encode(tags)))
        self.connection.commit()


def safe_url(url):
    try:
        parsed = urlsplit(url)
        return bool(parsed.scheme in ('http', 'https') and parsed.hostname and not parsed.username and not parsed.password)
    except ValueError:
        return False


def sync_payload(store, picture, only_completed=True):
    image = store.result_for(picture)
    tags = store.result(picture.path)
    if tags and tags.picture.fingerprint != picture.fingerprint:
        tags = None
    legacy = store.get(picture.path) if image is None else None
    image_status = image.status if image else legacy[1] if legacy and legacy[0] == picture.fingerprint else ''
    tags_ready = bool(tags and tags.status == '已保存')
    if only_completed and image_status not in IMAGE_SYNC_RESULTS and not (tags and tags.status in TAG_SYNC_RESULTS):
        return None
    lines, urls, tag_hash = [], [], ''
    if tags_ready:
        txt = sidecar(picture.path)
        if txt.is_symlink() or not txt.is_file() or fingerprint(txt) != tags.sidecar_hash:
            raise ValueError('已保存的标签 TXT 缺失或发生变化，请在标签面板确认保存后重试同步')
        lines = list(dict.fromkeys(tag.text for tag in tags.tags if tag.value.strip()))
        tag_hash = tags.sidecar_hash
        if tags.source_url:
            urls.append(tags.source_url)
    # Do not associate every search hit or an unverified equal-size result with the file.
    if image and (image.status == '已替换' or image.status in IMAGE_DONE and
                  ('人工确认' in image.reason or any(e.get('matched') for e in image.evidence if isinstance(e, dict)))):
        if image.source_url:
            urls.append(image.source_url)
    payload = {'tags': lines, 'urls': list(dict.fromkeys(url for url in urls if safe_url(url))), 'tag_hash': tag_hash}
    if not lines:
        payload['markers'] = ['标签:未被标签']
        no_source = image_status == '未找到来源' or (tags and tags.status == '无可用标签' and tags.reason == '没有找到来源')
        if no_source and not payload['urls'] and not (tags and tags.source_results):
            payload['markers'].append('标签:无来源')
    payload['digest'] = hashlib.sha256(encode(payload).encode('utf-8')).hexdigest()
    return payload


class SyncSession:
    def __init__(self, root, settings, control=None, notify=None, emit=None, client_factory=HydrusClient):
        settings.validate()
        self.root, self.settings = Path(root).resolve(), settings
        self.store = SyncStore(self.root)
        self.control = control or BatchControl()
        self.notify, self.emit = notify or (lambda _: None), emit or (lambda _: None)
        self.client_factory, self.client, self.connection_error = client_factory, None, ''
        self.results = []

    def connection(self):
        if self.connection_error:
            raise ValueError(self.connection_error)
        if self.client is None:
            try:
                self.client = self.client_factory(self.settings, access_key(self.settings))
                self.client.verify_target()
            except Exception as exc:
                self.connection_error = str(exc) if isinstance(exc, ValueError) else 'Hydrus 连接初始化失败，请重新测试连接'
                raise ValueError(self.connection_error) from None
        return self.client

    def checked_file(self, path, fp, payload):
        self.control.check()
        if not path.is_file() or path.is_symlink() or fingerprint(path) != fp:
            raise ValueError('图片在同步过程中发生变化，保留本地文件，请重新扫描后补同步')
        if payload.get('tag_hash') and (not sidecar(path).is_file() or sidecar(path).is_symlink()
                                      or fingerprint(sidecar(path)) != payload['tag_hash']):
            raise ValueError('标签 TXT 在同步过程中发生变化，请人工确认后重试')

    def record(self, path, fp, status, reason, payload):
        self.store.record_sync(self.settings.target, path, fp, status, reason, payload)
        value = {'path': str(path), 'fingerprint': fp, 'status': status, 'reason': reason}
        self.results.append(value)
        self.notify(f'Hydrus · {path.name}：{status} {reason}')
        self.emit({'kind': 'hydrus', **value})
        return value

    def sync_path(self, path, only_completed=True, force=False, expected=None):
        path = Path(path).absolute()
        fp, payload = expected or '', {}
        try:
            self.control.check()
            relative = path.relative_to(self.root)
            if any(part.startswith('.') for part in relative.parts) or any(p.is_symlink() for p in (path, *path.parents) if p != self.root.parent):
                raise ValueError('不向 Hydrus 同步隐藏、备份目录或链接文件')
            picture = inspect_picture(path)
            fp = picture.fingerprint
            if expected and expected != fp:
                fp = expected
                raise ValueError('失败记录对应的图片已变化，请重新扫描并使用批量补同步')
            payload = sync_payload(self.store, picture, only_completed)
            if payload is None:
                return None
            previous = self.store.job(self.settings.target, path)
            old = previous['payload'] if previous and previous['fingerprint'] == fp else {}
            markers = payload.get('markers', [])
            previous_markers = self.store.workflow_markers(self.settings.target, fp)
            status = '已入库待标签' if markers else '已同步'
            if force:
                self.store.forget_deliveries(self.settings.target, fp)
            if not force and old.get('imported'):
                payload['imported'] = True
            if not force and old.get('digest') == payload['digest']:
                for key in ('tags_done', 'urls_done'):
                    payload[key] = old.get(key, False)
            if markers:
                payload['tags_done'] = False
            if not force and self.store.delivered(self.settings.target, fp, payload['digest']):
                payload.update(imported=True, tags_done=bool(payload['tags']), urls_done=True)
                if previous_markers == markers:
                    return self.record(path, fp, status, '内容与元数据未变化，复用同步记录', payload)
            self.store.record_sync(self.settings.target, path, fp, '同步中', '', payload)
            self.checked_file(path, fp, payload)
            client = self.connection()
            self.checked_file(path, fp, payload)
            if not payload.get('imported'):
                # Hydrus reads its own immutable copy, not a file another application may edit mid-import.
                folder = self.root / BACKUP_DIR / 'hydrus-staging'
                folder.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix='sync-', dir=folder) as temporary:
                    staged = Path(temporary) / ('image' + path.suffix)
                    shutil.copyfile(path, staged)
                    if fingerprint(staged) != fp:
                        raise ValueError('Hydrus 导入临时副本校验失败，原图已保留')
                    client.import_file(staged, fp)
                payload['imported'] = True
                self.store.record_sync(self.settings.target, path, fp, '同步中', '', payload)
            self.checked_file(path, fp, payload)
            if payload['tags'] and not payload.get('tags_done'):
                client.add_tags(fp, payload['tags'])
                payload['tags_done'] = True
                self.store.record_sync(self.settings.target, path, fp, '同步中', '', payload)
            if force or previous_markers != markers:
                self.checked_file(path, fp, payload)
                client.update_workflow_tags(fp, markers, [tag for tag in previous_markers if tag not in markers])
                self.store.save_workflow_markers(self.settings.target, fp, markers)
            self.checked_file(path, fp, payload)
            if not payload.get('urls_done'):
                client.associate_urls(fp, payload['urls'])
                payload['urls_done'] = True
                self.store.record_sync(self.settings.target, path, fp, '同步中', '', payload)
            self.checked_file(path, fp, payload)
            self.store.mark_delivered(self.settings.target, fp, payload['digest'])
            reason = '已添加待处理标签 ' + '、'.join(markers) if markers else '图片、已保存标签和确认来源已提交'
            return self.record(path, fp, status, reason, payload)
        except BatchHalt:
            if fp:
                self.record(path, fp, '待同步', '任务已暂停或停止，可重试同步', payload)
            raise
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (ValueError, OSError)) else 'Hydrus 同步异常，请检查连接与权限'
            return self.record(path, fp, '失败', reason, payload)

    def finish(self):
        report, error = '', ''
        try:
            if self.results:
                folder = self.root / BACKUP_DIR / 'reports'
                folder.mkdir(parents=True, exist_ok=True)
                path = folder / ('hydrus-' + uuid.uuid4().hex[:12] + '.csv')
                with path.open('w', encoding='utf-8-sig', newline='') as output:
                    writer = csv.DictWriter(output, ['path', 'fingerprint', 'status', 'reason'])
                    writer.writeheader()
                    writer.writerows(self.results)
                report = str(path)
        except OSError:
            error = 'Hydrus CSV 报告保存失败，同步记录仍保留在数据库中'
        finally:
            try:
                if self.client:
                    self.client.close()
            finally:
                self.store.close()
        return {'counts': dict(Counter(item['status'] for item in self.results)), 'report': report, 'error': error}


def sync_directory(root, settings, cancelled, notify, paths=None, failed_only=False, force=False,
                   pending_only=False, client_factory=HydrusClient):
    control = BatchControl()
    # Background manual tasks use the existing cancellable flag, batch wrappers use BatchControl directly.
    original_check = control.check
    def check():
        if cancelled[0]:
            control.request('stopped')
        original_check()
    control.check = check
    session = SyncSession(root, settings, control, notify, client_factory=client_factory)
    status = 'completed'
    try:
        if failed_only or pending_only:
            items = [(Path(path), fp) for path, fp in session.store.connection.execute(
                "SELECT path,fingerprint FROM hydrus_jobs WHERE target=? AND " +
                ("status='待同步'" if pending_only else "status IN ('失败','待同步','同步中','等待标签','已入库待标签')") + " ORDER BY rowid",
                (settings.target,)).fetchall()]
        else:
            items = ((Path(path), None) for path in paths) if paths is not None else ((picture.path, picture.fingerprint) for picture in scan(Path(root), cancelled=lambda: cancelled[0]))
        for path, expected in items:
            control.check()
            session.sync_path(path, only_completed=paths is None and not failed_only and not pending_only, force=force, expected=expected)
        control.check()
    except BatchHalt:
        status = 'stopped'
    finally:
        summary = session.finish()
    return {**summary, 'status': status}


class HydrusBatchAdapter:
    """Sync after durable item commits, in the same worker, with separate DB ownership."""
    def __init__(self, runner, settings, client_factory=HydrusClient):
        self.runner, self.settings, self.client_factory = runner, settings, client_factory
        self.emit, self.notify, self.session = lambda _: None, lambda _: None, None
        self.record_failures = 0

    def forward(self, event):
        self.emit(event)
        if event['kind'] not in ('item', 'tag_item') or event.get('combined'):
            return
        item = event['item']
        tag_status = (item.tag_result or {}).get('status') if event['kind'] == 'item' else item.status
        if tag_status not in TAG_SYNC_RESULTS and (event['kind'] == 'tag_item' or item.status not in IMAGE_SYNC_RESULTS):
            return
        try:
            if self.session is None:
                self.session = SyncSession(self.runner.root, self.settings, self.runner.control,
                                           self.notify, self.emit, self.client_factory)
            path = getattr(item, 'current_path', '') or item.picture.path
            self.session.sync_path(path, only_completed=False)
        except BatchHalt:
            raise
        except Exception:
            self.record_failures += 1
            self.notify('Hydrus 同步记录暂时不可用；原图片/标签结果已保存，可稍后批量补同步')

    def run(self):
        self.runner.emit, self.runner.notify = self.forward, self.notify
        try:
            summary = self.runner.run()
        finally:
            try:
                synced = self.session.finish() if self.session else {'counts': {}, 'report': '', 'error': ''}
            except Exception:
                synced = {'counts': {}, 'report': '', 'error': 'Hydrus 同步收尾失败；原处理结果已保留，请查看同步记录'}
        summary['hydrus'] = synced
        if self.record_failures:
            synced['counts']['失败'] = synced['counts'].get('失败', 0) + self.record_failures
            synced['error'] = '部分 Hydrus 同步记录无法保存；原处理结果已保留，请稍后批量补同步'
        return summary
