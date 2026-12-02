"""Shared immutable cache and measurements. Each owner opens its own database connection."""
from __future__ import annotations

import csv
import json
import os
import shutil
import sqlite3
import time
import uuid
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Lock

from .core import fingerprint, inspect_picture

METRIC_NAMES={'query':'来源查询（含等待）','service_wait':'限速/冷却等待','download':'原图下载（含站点等待）',
              'verification_wait':'查询验证窗口等待（包含在查询时间内）',
              'comparison':'画面比较主流程','local_compute':'后台解码/哈希计算','replacement':'备份与替换',
              'tag_write':'标签保存','query_request':'查询任务（含内部重试）','query_local_hit':'本目录查询命中','query_shared_hit':'跨目录查询命中',
              'candidates_shared_hit':'跨目录候选命中','tags_shared_hit':'跨目录标签命中','state_shared_hit':'跨目录结论复用',
              'feature_hit':'图片特征复用','shared_unavailable':'共享缓存不可用','shared_write_failed':'共享缓存写入失败'}


class Metrics:
    def __init__(self, previous=None):
        self.lock = Lock()
        self.started = time.perf_counter()
        self.seconds = Counter((previous or {}).get('seconds', {}))
        self.counts = Counter((previous or {}).get('counts', {}))
        self.elapsed = (previous or {}).get('elapsed', 0)

    def add(self, name, seconds=0, count=0):
        with self.lock:
            self.seconds[name] += max(0, seconds)
            self.counts[name] += count

    @contextmanager
    def measure(self, name):
        start = time.perf_counter()
        try:
            yield
        finally:
            self.add(name, time.perf_counter()-start, 1)

    def snapshot(self):
        with self.lock:
            counts = dict(self.counts)
            hits = counts.get('query_local_hit', 0)+counts.get('query_shared_hit', 0)
            return {'elapsed': self.elapsed+time.perf_counter()-self.started, 'seconds':dict(self.seconds),
                    'counts':counts, 'query_hit_rate':hits/max(1, hits+counts.get('query_request', 0))}


class SharedCache:
    """Only source facts and immutable downloads are shared, never backups or manual edits."""
    TTL = {'query':7*86400, 'candidates':30*86400, 'tags':7*86400, 'observation':30*86400}

    def __init__(self, root):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.root/'index.sqlite3', timeout=15)
        self.connection.execute('PRAGMA journal_mode=WAL')
        self.connection.execute('CREATE TABLE IF NOT EXISTS entries (fp TEXT,kind TEXT,data TEXT,expires REAL,used REAL,PRIMARY KEY(fp,kind))')
        self.connection.commit()

    def close(self):
        self.connection.close()

    def get(self, fp, kind):
        row = self.connection.execute('SELECT data,expires FROM entries WHERE fp=? AND kind=?', (fp,kind)).fetchone()
        if not row or row[1] < time.time():
            return None
        try:
            value = json.loads(row[0])
            for raw in value.get('candidates', []):
                path = Path(raw['local_path']).resolve()
                expected = value.get('_files', {}).get(str(path))
                if not path.is_relative_to(self.root/'blobs') or not path.is_file() or fingerprint(path) != expected:
                    return None
            value.pop('_files', None)
        except (ValueError, OSError, KeyError, TypeError):
            return None
        self.connection.execute('UPDATE entries SET used=? WHERE fp=? AND kind=?', (time.time(),fp,kind))
        self.connection.commit()
        return value

    def put(self, fp, kind, value):
        # Round-trip also detaches mutable caller data. No credentials or per-path results are accepted here.
        from .batch_store import encode
        value = json.loads(encode(value))
        if kind == 'query' and value.get('status') not in ('results','not_found'):
            return
        ttl = 86400 if (kind == 'query' and value.get('status') == 'not_found' or kind=='observation' and value.get('status')=='未找到来源') else self.TTL[kind]
        if kind == 'candidates':
            folder = self.root/'blobs'
            folder.mkdir(exist_ok=True)
            files = {}
            for raw in value.get('candidates', []):
                source = Path(raw['local_path'])
                info = inspect_picture(source)
                if raw.get('fingerprint') and raw['fingerprint']!=info.fingerprint:
                    raise ValueError('候选内容已变化，不写入共享缓存')
                raw['fingerprint']=info.fingerprint
                target = folder/(info.fingerprint+source.suffix.lower())
                if not target.is_file() or fingerprint(target) != info.fingerprint:
                    pending = folder/(uuid.uuid4().hex+'.tmp')
                    try:
                        shutil.copyfile(source, pending)
                        if fingerprint(pending) != info.fingerprint:
                            raise ValueError('候选在写入共享缓存时发生变化')
                        os.replace(pending, target)
                    finally:
                        pending.unlink(missing_ok=True)
                raw['local_path'], raw['managed'] = str(target), True
                files[str(target)] = info.fingerprint
            # An inaccessible source is not a successful download to be shared.
            value['done'] = list(dict.fromkeys(c['source_url'] for c in value.get('candidates', [])))
            value['errors'], value['_files'] = [], files
        self.connection.execute('REPLACE INTO entries VALUES (?,?,?,?,?)', (fp,kind,encode(value),time.time()+ttl,time.time()))
        self.connection.commit()

    def clear(self):
        # Remove only index rows. Existing preview/worker readers may still own blob paths.
        self.connection.execute('DELETE FROM entries')
        self.connection.commit()

    def prune(self, max_bytes=2*1024**3):
        self.connection.execute('DELETE FROM entries WHERE expires<?', (time.time(),))
        rows = self.connection.execute("SELECT fp,data FROM entries WHERE kind='candidates' ORDER BY used DESC").fetchall()
        used, retained = 0, set()
        for fp, raw in rows:
            paths = [Path(c['local_path']) for c in json.loads(raw).get('candidates', [])]
            size = sum(p.stat().st_size for p in paths if p.is_file() and str(p) not in retained)
            if used+size > max_bytes:
                self.connection.execute("DELETE FROM entries WHERE fp=? AND kind='candidates'", (fp,))
            else:
                used += size
                retained.update(map(str, paths))
        self.connection.commit()
        # Grace period protects an active reader in another app process from concurrent eviction.
        folder = self.root/'blobs'
        if folder.exists():
            for path in folder.iterdir():
                if path.is_file() and str(path) not in retained and path.stat().st_mtime < time.time()-86400:
                    path.unlink(missing_ok=True)


def shared_root(profiles):
    return Path(profiles).resolve().parent/'shared-cache'


def export_metrics(report, snapshot):
    destination = Path(report).with_name(Path(report).stem+'-efficiency.csv')
    with destination.open('w', newline='', encoding='utf-8-sig') as file:
        writer = csv.writer(file)
        writer.writerow(['项目','秒数','次数','比例'])
        writer.writerow(['批次耗时',round(snapshot['elapsed'],3),'',''])
        for name in sorted(set(snapshot['seconds'])|set(snapshot['counts'])):
            writer.writerow([METRIC_NAMES.get(name,name),round(snapshot['seconds'].get(name,0),3),snapshot['counts'].get(name,0),''])
        writer.writerow(['查询缓存命中率','','',f"{snapshot['query_hit_rate']:.2%}"])
    return str(destination)
