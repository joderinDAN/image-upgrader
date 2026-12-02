from __future__ import annotations

import csv
import json
import os
import time
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field, is_dataclass, replace
from datetime import datetime
from pathlib import Path

import numpy as np

from .core import BACKUP_DIR, FORMATS, Candidate, Picture, ProgressStore, fingerprint, import_candidate, inspect_picture, is_upgrade

RETRY_STATUSES = {"待人工", "无法访问", "处理失败", "查询失败", "名称冲突", "已跳过"}
FAILED_STATUSES = {"无法访问", "处理失败", "查询失败", "名称冲突"}
PENDING_STATUSES = {"待处理", "搜索中", "获取候选", "比较中", "替换中", "额度暂停", "访问暂停"}


def timestamp():
    return datetime.now().isoformat(timespec="seconds")


def encode(value):
    def serialize(item):
        if isinstance(item, Path):
            return str(item)
        if isinstance(item, np.generic):
            return item.item()
        if is_dataclass(item) and not isinstance(item, type):
            return asdict(item)
        raise TypeError(f"无法保存的数据类型：{type(item).__name__}")
    return json.dumps(value, ensure_ascii=False, default=serialize)


def picture_from(value):
    return Picture(**{**value, "path": Path(value["path"])})


def candidate_from(value):
    return Candidate(**{**value, "local_path": Path(value["local_path"]) if value.get("local_path") else None})


@dataclass
class BatchItemResult:
    picture: Picture
    status: str
    reason: str = ""
    candidates: list[Candidate] = field(default_factory=list)
    selected: Candidate | None = None
    current_path: str = ""
    backup: str = ""
    after_fingerprint: str = ""
    source_url: str = ""
    similarity: float = 0
    evidence: list = field(default_factory=list)
    source_results: list = field(default_factory=list)
    source_errors: list[str] = field(default_factory=list)
    tag_result: dict | None = None
    search_engine: str = "SauceNAO"

    def __post_init__(self):
        self.candidates = list(self.candidates)
        self.evidence = list(self.evidence)
        self.source_results = list(self.source_results)

    @classmethod
    def from_json(cls, data):
        value = json.loads(data)
        value["picture"] = picture_from(value["picture"])
        value["candidates"] = [candidate_from(c) for c in value.get("candidates", [])]
        value["selected"] = candidate_from(value["selected"]) if value.get("selected") else None
        return cls(**value)


class BatchStore(ProgressStore):
    def __init__(self, root: Path):
        super().__init__(root)
        self.root = root
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS batches (
                id TEXT PRIMARY KEY, status TEXT, options TEXT, created TEXT, updated TEXT, report TEXT);
            CREATE TABLE IF NOT EXISTS batch_items (
                batch_id TEXT, original TEXT, fingerprint TEXT, status TEXT, current_path TEXT,
                after_fingerprint TEXT, data TEXT, updated TEXT, PRIMARY KEY(batch_id,original));
            CREATE INDEX IF NOT EXISTS batch_current_path ON batch_items(current_path);
            CREATE INDEX IF NOT EXISTS batch_original_path ON batch_items(original);
            CREATE TABLE IF NOT EXISTS batch_cache (
                fingerprint TEXT, kind TEXT, data TEXT, PRIMARY KEY(fingerprint,kind));
            CREATE TABLE IF NOT EXISTS replacement_journal (
                id TEXT PRIMARY KEY, batch_id TEXT, data TEXT, state TEXT, updated TEXT);
            CREATE TABLE IF NOT EXISTS efficiency_metrics (batch TEXT,mode TEXT,data TEXT,PRIMARY KEY(batch,mode));
            CREATE TABLE IF NOT EXISTS retry_queue (path TEXT,mode TEXT,fp TEXT,kind TEXT,platform TEXT,attempts INTEGER,
                due REAL,reason TEXT,last_batch TEXT,PRIMARY KEY(path,mode));
            CREATE TABLE IF NOT EXISTS watch_queue (path TEXT PRIMARY KEY,signature TEXT,state TEXT,mode TEXT);
        """)
        self.connection.commit()
        self.shared = self.metrics = None
        self.cache_bypass = set()

    def connect_shared(self, profiles, metrics):
        from .efficiency import SharedCache, shared_root
        self.metrics = metrics
        try:
            self.shared = SharedCache(shared_root(profiles))
        except (OSError, sqlite3.Error):
            metrics.add('shared_unavailable',count=1)

    def close(self):
        try:
            if self.shared:
                self.shared.close()
                self.shared = None
        finally:
            super().close()

    def cache_get(self, fp, kind, measure=True):
        self.last_cache_level='none'
        row = self.connection.execute("SELECT data FROM batch_cache WHERE fingerprint=? AND kind=?", (fp, kind)).fetchone()
        value = json.loads(row[0]) if row else None
        if value and kind == 'candidates' and any(not Path(c['local_path']).is_file() for c in value.get('candidates',[])):
            value = None
        if value:
            self.last_cache_level='local'
            if measure and self.metrics and kind == 'query':
                self.metrics.add('query_local_hit',count=1)
            return value
        if self.shared and (fp,kind) not in self.cache_bypass:
            try:
                value = self.shared.get(fp,kind)
            except (OSError, ValueError, sqlite3.Error):
                value = None
            if measure and value and self.metrics:
                self.metrics.add('query_shared_hit' if kind == 'query' else kind+'_shared_hit',count=1)
            if value:
                self.last_cache_level='shared'
                if kind=='candidates':
                    folder=self.root/BACKUP_DIR/'cache'/fp
                    folder.mkdir(parents=True,exist_ok=True)
                    for raw in value.get('candidates',[]):
                        copied=import_candidate(Path(raw['local_path']),folder,raw['source_url'])
                        raw['local_path'],raw['managed']=str(copied.local_path),True
                self.connection.execute('REPLACE INTO batch_cache VALUES (?,?,?)',(fp,kind,encode(value)))
                self.connection.commit()
            return value
        return None

    def cache_put(self, fp, kind, value):
        self.connection.execute("REPLACE INTO batch_cache VALUES (?,?,?)", (fp, kind, encode(value)))
        self.connection.commit()
        if self.shared:
            try:
                self.shared.put(fp,kind,value)
            except (OSError, ValueError, sqlite3.Error):
                if self.metrics:
                    self.metrics.add('shared_write_failed',count=1)

    def invalidate_cache(self, fp, kind):
        self.connection.execute('DELETE FROM batch_cache WHERE fingerprint=? AND kind=?',(fp,kind))
        self.cache_bypass.add((fp,kind))
        self.connection.commit()

    def metrics_get(self, batch, mode):
        row=self.connection.execute('SELECT data FROM efficiency_metrics WHERE batch=? AND mode=?',(batch,mode)).fetchone()
        return json.loads(row[0]) if row else None

    def metrics_save(self, batch, mode, data):
        self.connection.execute('REPLACE INTO efficiency_metrics VALUES (?,?,?)',(batch,mode,encode(data)))
        self.connection.commit()

    def track_retry(self, picture, mode, status, reason, batch='', source=''):
        from .retry import classify, platform_in
        failed = status in (FAILED_STATUSES|{'访问暂停'} if mode == 'image' else {'失败','访问暂停'})
        if failed:
            old=self.connection.execute('SELECT attempts,last_batch,fp FROM retry_queue WHERE path=? AND mode=?',(str(picture.path),mode)).fetchone()
            attempts=(old[0]+int(old[1]!=batch) if old and old[2]==picture.fingerprint else 1)
            self.connection.execute('REPLACE INTO retry_queue VALUES (?,?,?,?,?,?,?,?,?)',
                                    (str(picture.path),mode,picture.fingerprint,classify(reason),platform_in(reason,source),attempts,
                                     time.time()+min(900,60*2**min(attempts-1,4)),reason,batch))
        elif status not in PENDING_STATUSES|{'未处理','处理中','已核验'}:
            self.connection.execute('DELETE FROM retry_queue WHERE path=? AND mode=?',(str(picture.path),mode))

    def retry_paths(self, spec, mode='image', due_only=False):
        rows=self.connection.execute('SELECT path,reason,platform,attempts,due FROM retry_queue WHERE mode=? ORDER BY rowid',(mode,)).fetchall()
        return [Path(path) for path,reason,platform,attempts,due in rows if spec.matches(reason,platform)
                and (not due_only or attempts<4 and due<=time.time()) and Path(path).is_file()]

    def backfill_retries(self):
        for (raw,) in self.connection.execute('SELECT data FROM batch_items WHERE rowid IN (SELECT MAX(rowid) FROM batch_items GROUP BY original)').fetchall():
            item=BatchItemResult.from_json(raw)
            if item.status in FAILED_STATUSES|{'访问暂停'} and not self.connection.execute("SELECT 1 FROM retry_queue WHERE path=? AND mode='image'",(str(item.picture.path),)).fetchone():
                self.track_retry(item.picture,'image',item.status,item.reason+'；'+'；'.join(item.source_errors),'legacy',item.source_url)
        for path,fp,status,source,reason in self.connection.execute('SELECT original,fingerprint,status,source_url,reason FROM results').fetchall():
            if status in FAILED_STATUSES and not self.connection.execute("SELECT 1 FROM retry_queue WHERE path=? AND mode='image'",(path,)).fetchone():
                self.track_retry(Picture(Path(path),0,0,'',fp),'image',status,reason,'legacy',source)
        if self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='tag_records'").fetchone():
            from .tag_store import decode_result
            for (raw,) in self.connection.execute('SELECT data FROM tag_records').fetchall():
                item=decode_result(raw)
                if item.status in {'失败','访问暂停'} and not self.connection.execute("SELECT 1 FROM retry_queue WHERE path=? AND mode='tag'",(str(item.picture.path),)).fetchone():
                    self.track_retry(item.picture,'tag',item.status,item.reason,'legacy',item.source_url)
        self.connection.commit()

    def enqueue_watch(self, items, mode):
        for path,signature in items:
            self.connection.execute('REPLACE INTO watch_queue VALUES (?,?,?,?)',(str(path),encode(signature),'queued',mode))
        self.connection.commit()

    def watch_pending(self):
        return self.connection.execute("SELECT path,signature,mode FROM watch_queue WHERE state='queued' ORDER BY rowid").fetchall()

    def watch_finish(self, paths):
        # Do not consume a newer write that arrived while an earlier version was being processed.
        for path,signature in paths:
            self.connection.execute("DELETE FROM watch_queue WHERE path=? AND signature=?",(path,signature))
        self.connection.commit()

    def result_for(self, picture: Picture):
        rows = self.connection.execute(
            "SELECT data FROM batch_items WHERE original=? OR current_path=? ORDER BY rowid DESC",
            (str(picture.path), str(picture.path))).fetchall()
        for row in rows:
            item = BatchItemResult.from_json(row[0])
            expected = item.after_fingerprint if item.status == "已替换" else item.picture.fingerprint
            if expected == picture.fingerprint:
                return item
        return None

    def needs_processing(self, picture, retry=False):
        retry_statuses = (FAILED_STATUSES if retry == "failed" else {"待人工"}
                          if retry == "manual" else RETRY_STATUSES)
        item = self.result_for(picture)
        if item:
            return item.status in retry_statuses if retry else item.status in PENDING_STATUSES
        old = self.get(picture.path)
        if old and old[0] == picture.fingerprint:
            return old[1] in retry_statuses if retry else old[1] in PENDING_STATUSES
        return not retry

    def create_batch(self, options, pictures):
        batch = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8]
        self.connection.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
                                (batch, "running", encode(options), timestamp(), timestamp(), ""))
        for picture in pictures:
            self.write_result(batch, BatchItemResult(picture, "待处理"), commit=False)
        self.connection.commit()
        return batch

    def unfinished_batch(self, write_tags=None):
        for (batch,) in self.connection.execute("SELECT id FROM batches WHERE status IN ('running','paused','stopped') ORDER BY created DESC,rowid DESC"):
            if write_tags is not None and bool(self.batch_options(batch).get('write_tags',False)) != write_tags:
                continue
            if any(item.status in PENDING_STATUSES or (item.tag_result or {}).get("status") in
                   {"未处理", "处理中", "已核验", "额度暂停", "访问暂停"} for item in self.items(batch)):
                return batch
        return None

    def append_new_items(self, batch, pictures):
        known = {item.picture.path for item in self.items(batch)}
        for picture in pictures:
            if picture.path not in known and self.needs_processing(picture):
                self.write_result(batch, BatchItemResult(picture, "待处理"), commit=False)
                known.add(picture.path)
        self.connection.commit()

    def batch_options(self, batch):
        return json.loads(self.connection.execute("SELECT options FROM batches WHERE id=?", (batch,)).fetchone()[0])

    def items(self, batch):
        return [BatchItemResult.from_json(row[0]) for row in self.connection.execute(
            "SELECT data FROM batch_items WHERE batch_id=? ORDER BY rowid", (batch,))]

    def review_items(self):
        return [BatchItemResult.from_json(row[0]) for row in self.connection.execute(
            "SELECT data FROM batch_items WHERE status='待人工' AND rowid IN (SELECT MAX(rowid) FROM batch_items GROUP BY original) ORDER BY rowid")]

    def latest_item(self, path):
        row = self.connection.execute("SELECT data FROM batch_items WHERE original=? ORDER BY rowid DESC LIMIT 1", (str(path),)).fetchone()
        return BatchItemResult.from_json(row[0]) if row else None

    def write_result(self, batch, item: BatchItemResult, commit=True):
        picture = item.picture
        current = item.current_path or str(picture.path)
        self.connection.execute("REPLACE INTO batch_items VALUES (?,?,?,?,?,?,?,?)",
                                (batch, str(picture.path), picture.fingerprint, item.status, current,
                                 item.after_fingerprint, encode(item), timestamp()))
        selected = item.selected
        new_size = f"{selected.width}×{selected.height}" if selected else ""
        self.connection.execute("REPLACE INTO results VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (str(picture.path), picture.fingerprint, item.status,
                                 item.source_url or (selected.source_url if selected else ""),
                                 f"{picture.width}×{picture.height}", new_size,
                                 item.current_path, item.backup, item.reason, timestamp()))
        self.track_retry(picture,'image',item.status,item.reason+'；'+'；'.join(item.source_errors),batch,item.source_url)
        if commit:
            self.connection.commit()
        if self.shared and item.status in {'已替换','无需替换','分辨率相同','未找到来源'}:
            try:
                self.shared.put(item.after_fingerprint or picture.fingerprint,'observation',
                                {'status':'无需替换' if item.status=='已替换' else item.status,
                                 'reason':'相同内容已有高清替换记录；当前文件独立保留' if item.status=='已替换' else item.reason})
                if item.after_fingerprint:
                    for kind in ('query','candidates'):
                        value=self.cache_get(picture.fingerprint,kind,measure=False)
                        if value:
                            self.shared.put(item.after_fingerprint,kind,value)
            except (OSError,ValueError,sqlite3.Error):
                pass

    def set_batch_status(self, batch, status, report=""):
        self.connection.execute("UPDATE batches SET status=?,updated=?,report=? WHERE id=?",
                                (status, timestamp(), report, batch))
        self.connection.commit()

    def journal_state(self, operation, state):
        self.connection.execute("UPDATE replacement_journal SET state=?,updated=? WHERE id=?",
                                (state, timestamp(), operation))
        self.connection.commit()

    def _finalize(self, operation, batch, data):
        old = picture_from(data["picture"])
        candidate = candidate_from(data["candidate"])
        if fingerprint(Path(data["target"])) != data["after"] or fingerprint(Path(data["backup"])) != old.fingerprint:
            raise ValueError("替换文件或备份校验失败，请保留文件并人工核对")
        selected = replace(candidate, local_path=Path(data["target"]), managed=True)
        item = BatchItemResult(old, "已替换", "已校验原图指纹并保存备份", selected=selected,
                               current_path=data["target"], backup=data["backup"],
                               after_fingerprint=data["after"], source_url=selected.source_url,
                               similarity=selected.similarity)
        previous = self.connection.execute("SELECT data FROM batch_items WHERE batch_id=? AND original=?", (batch, str(old.path))).fetchone()
        if previous:
            saved = BatchItemResult.from_json(previous[0])
            item.evidence, item.source_results, item.source_errors = saved.evidence, saved.source_results, saved.source_errors
            item.candidates, item.tag_result = saved.candidates, saved.tag_result
            item.search_engine = saved.search_engine
        self.write_result(batch, item, commit=False)
        self.journal_state(operation, "committed")
        return item

    def recover(self):
        conflicts = []
        for operation, batch, raw, state in self.connection.execute(
            "SELECT id,batch_id,data,state FROM replacement_journal WHERE state NOT IN ('committed','rolled_back','aborted') ORDER BY rowid").fetchall():
            data = json.loads(raw)
            old = picture_from(data["picture"])
            target, backup, staged = (Path(data[key]) for key in ("target", "backup", "staged"))
            def matches(path, fp):
                return path.is_file() and fingerprint(path) == fp
            installed = matches(target, data["after"])
            backup_ok = matches(backup, old.fingerprint)
            if installed and backup_ok and (target == old.path or not old.path.exists()):
                self._finalize(operation, batch, data)
            elif not backup.exists() and matches(old.path, old.fingerprint):
                self.write_result(batch, BatchItemResult(old, "待处理", "中断发生在备份之前"))
                self.journal_state(operation, "rolled_back")
            elif backup_ok and not old.path.exists() and not target.exists():
                os.rename(backup, old.path)
                self.write_result(batch, BatchItemResult(old, "待处理", "已从中断的替换恢复原文件"))
                self.journal_state(operation, "rolled_back")
            else:
                conflicts.append(str(old.path))
                self.journal_state(operation, "conflict")
                continue
            if staged.exists() and matches(staged, data["after"]):
                staged.unlink()
        return conflicts

    def replace_safely(self, batch, old: Picture, candidate: Candidate, hook=None, *, allow_equal=False):
        staged_candidate = import_candidate(candidate.local_path, old.path.parent, candidate.source_url)
        staged = staged_candidate.local_path
        operation = uuid.uuid4().hex
        prepared = False
        try:
            new = inspect_picture(staged)
            if candidate.fingerprint and new.fingerprint!=candidate.fingerprint:
                raise ValueError('候选在核验后发生变化，保留原图，请重新获取候选')
            candidate = replace(candidate, width=new.width, height=new.height, format=new.format)
            if not is_upgrade(old, new, allow_equal=allow_equal):
                raise ValueError("候选尺寸不符合替换条件")
            if fingerprint(old.path) != old.fingerprint:
                raise ValueError("原文件在扫描后发生变化")
            suffixes = {".jpg", ".jpeg"} if new.format == "JPEG" else {FORMATS[new.format]}
            target = old.path if old.path.suffix.lower() in suffixes else old.path.with_suffix(FORMATS[new.format])
            backup = self.root / BACKUP_DIR / batch / old.path.relative_to(self.root)
            if target != old.path and target.exists():
                raise FileExistsError(f"目标文件已存在：{target}")
            backup.parent.mkdir(parents=True, exist_ok=True)
            if backup.exists():
                raise FileExistsError(f"备份位置已存在：{backup}")
            data = {"picture": asdict(old), "candidate": asdict(candidate), "target": str(target),
                    "backup": str(backup), "staged": str(staged), "after": new.fingerprint}
            self.connection.execute("INSERT INTO replacement_journal VALUES (?,?,?,?,?)",
                                    (operation, batch, encode(data), "prepared", timestamp()))
            self.connection.commit()
            prepared = True
            if hook:
                hook("prepared")
            if fingerprint(old.path) != old.fingerprint:
                self.journal_state(operation, "aborted")
                raise ValueError("原文件在替换前发生变化")
            os.rename(old.path, backup)
            self.journal_state(operation, "backed_up")
            if hook:
                hook("backed_up")
            if os.name == "nt":
                os.rename(staged, target)
            else:
                os.link(staged, target)
                staged.unlink()
            self.journal_state(operation, "installed")
            if hook:
                hook("installed")
            return self._finalize(operation, batch, data)
        except Exception:
            if prepared:
                self.recover()
                state = self.connection.execute("SELECT state FROM replacement_journal WHERE id=?", (operation,)).fetchone()[0]
                if state == "committed":
                    return self._finalize(operation, batch, data)
            raise
        finally:
            state = self.connection.execute("SELECT state FROM replacement_journal WHERE id=?", (operation,)).fetchone() if prepared else None
            if not prepared or state and state[0] in ("aborted", "rolled_back"):
                staged.unlink(missing_ok=True)

    def export_batch(self, batch):
        folder = self.root / BACKUP_DIR / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        report = folder / f"{batch}.csv"
        with report.open("w", newline="", encoding="utf-8-sig") as stream:
            writer = csv.writer(stream)
            writer.writerow(["原路径", "当前路径", "处理结果", "来源", "来源相似度", "原分辨率", "新分辨率", "备份", "原因", "来源访问问题", "内容核验证据", "标签状态", "标签原因", "标签", "溯源服务"])
            for item in self.items(batch):
                candidate = item.selected
                writer.writerow([item.picture.path, item.current_path, item.status, item.source_url,
                                 item.similarity, f"{item.picture.width}×{item.picture.height}",
                                 f"{candidate.width}×{candidate.height}" if candidate else "", item.backup, item.reason,
                                 "；".join(item.source_errors), encode(item.evidence),
                                 (item.tag_result or {}).get("status", "未启用"), (item.tag_result or {}).get("reason", ""),
                                 encode((item.tag_result or {}).get("tags", [])), item.search_engine])
        return report

    def prune_cache(self, clear_review=False):
        retained = set()
        retained_fps = set()
        for raw, in self.connection.execute("SELECT data FROM batch_items WHERE rowid IN (SELECT MAX(rowid) FROM batch_items GROUP BY original)"):
            item = BatchItemResult.from_json(raw)
            tag_status = (item.tag_result or {}).get("status")
            tag_keep = tag_status in {"未处理", "处理中", "额度暂停", "访问暂停", "已核验"} or tag_status == "待人工" and not clear_review
            if not tag_keep and (item.status not in PENDING_STATUSES | {"待人工"} or clear_review and item.status == "待人工"):
                continue
            retained_fps.add(item.picture.fingerprint)
            retained.update(str(c.local_path) for c in item.candidates if c.local_path)
        if self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='tag_records'").fetchone():
            for (raw,) in self.connection.execute("SELECT data FROM tag_records"):
                value = json.loads(raw)
                if value["status"] in {"未处理", "处理中", "额度暂停", "访问暂停", "已核验"} or value["status"] == "待人工" and not clear_review:
                    retained_fps.add(value["picture"]["fingerprint"])
                    retained.update(c["local_path"] for c in value.get("candidates", []) if c.get("local_path"))
        for fp, raw in self.connection.execute("SELECT fingerprint,data FROM batch_cache WHERE kind='candidates'").fetchall():
            if fp in retained_fps:
                retained.update(str(c["local_path"]) for c in json.loads(raw).get("candidates", []) if c.get("local_path"))
            else:
                self.connection.execute("DELETE FROM batch_cache WHERE fingerprint=? AND kind='candidates'", (fp,))
        root = self.root / BACKUP_DIR / "cache"
        if root.exists():
            for path in root.rglob("*"):
                if path.is_file() and str(path) not in retained:
                    path.unlink()
        self.connection.commit()
