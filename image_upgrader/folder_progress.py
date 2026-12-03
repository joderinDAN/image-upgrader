"""Reuse unchanged image inspections and discover portable child-folder progress."""

import hashlib
import json
import sqlite3
import time

from .core import BACKUP_DIR, Picture, filesystem_signature, inspect_picture, scan
from .progress_transfer import import_progress


class ScanCancelled(Exception):
    pass


def _child_signature(folder, pictures):
    database = folder / BACKUP_DIR / "progress.sqlite3"
    wal = database.with_name(database.name + "-wal")
    try:
        wal_signature = filesystem_signature(wal)
    except FileNotFoundError:
        wal_signature = None
    # Opening a WAL database read-only can create an empty WAL without changing records.
    if wal_signature and wal_signature[0] <= 32:
        wal_signature = None
    manifest = (filesystem_signature(database), wal_signature,
                sorted((str(p.path.relative_to(folder)), p.fingerprint) for p in pictures))
    return hashlib.sha256(json.dumps(manifest).encode()).hexdigest()


def cached_scan(store, on_skip, cancelled, notify):
    """Scan with the shared scan_index cache, without importing child-folder records."""
    root, db = store.root, store.connection
    db.execute("""CREATE TABLE IF NOT EXISTS scan_index (
        path TEXT PRIMARY KEY, signature TEXT NOT NULL, width INTEGER, height INTEGER,
        format TEXT, fingerprint TEXT NOT NULL)""")
    db.execute("""CREATE TABLE IF NOT EXISTS nested_progress (
        folder TEXT PRIMARY KEY, signature TEXT NOT NULL)""")
    cached = {row[0]: row[1:] for row in db.execute("SELECT * FROM scan_index")}
    changes, seen = [], set()
    reused = 0

    def check():
        if cancelled():
            raise ScanCancelled

    def inspect_entry(path):
        nonlocal reused
        relative = str(path.relative_to(root))
        signature = json.dumps(filesystem_signature(path))
        row = cached.get(relative)
        if row and row[0] == signature:
            seen.add(relative)
            reused += 1
            return Picture(path, *row[1:])
        picture = inspect_picture(path, check=check)
        if json.dumps(filesystem_signature(path)) != signature:
            raise ValueError("图片在扫描期间发生变化，请重新扫描")
        seen.add(relative)
        changes.append((relative, signature, picture.width, picture.height, picture.format, picture.fingerprint))
        return picture

    pictures, last_notice = [], 0
    try:
        for picture in scan(root, on_skip, cancelled, inspect_entry=inspect_entry):
            pictures.append(picture)
            if time.monotonic() - last_notice >= .25:
                notify(f"已扫描 {len(pictures)} 张：{picture.path}")
                last_notice = time.monotonic()
    except ScanCancelled:
        return pictures, reused
    if cancelled():
        return pictures, reused
    with db:
        db.executemany("REPLACE INTO scan_index VALUES (?,?,?,?,?,?)", changes)
        db.executemany("DELETE FROM scan_index WHERE path=?", [(path,) for path in cached.keys() - seen])
    return pictures, reused


def scan_with_progress(store, on_skip, cancelled, notify):
    pictures, reused = cached_scan(store, on_skip, cancelled, notify)
    if cancelled():
        return pictures
    root, db = store.root, store.connection

    # Resolve each directory's marker and its ancestors at most once per scan.
    markers = {root: ()}

    def child_markers(folder):
        if folder not in markers:
            parent_markers = child_markers(folder.parent)
            backup = folder / BACKUP_DIR
            database = backup / "progress.sqlite3"
            is_marker = database.is_file() and database.resolve() == database
            markers[folder] = (folder, *parent_markers) if is_marker else parent_markers
        return markers[folder]

    folders = {}
    for picture in pictures:
        if cancelled():
            return pictures
        for folder in child_markers(picture.path.parent):
            folders.setdefault(folder, []).append(picture)

    previous = dict(db.execute("SELECT folder, signature FROM nested_progress"))
    for folder in sorted(folders, key=lambda path: -len(path.parts)):
        if cancelled():
            return pictures
        relative = str(folder.relative_to(root))
        try:
            signature = _child_signature(folder, folders[folder])
            if previous.get(relative) == signature:
                continue
            notify(f"正在读取子文件夹处理记录：{relative}")
            result = import_progress(folder, root, notify=notify, scanned=folders[folder], cancel_check=cancelled)
        except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
            if cancelled():
                return pictures
            notify(f"无法读取子文件夹处理记录：{relative}；{exc}")
            continue
        with db:
            db.execute("REPLACE INTO nested_progress VALUES (?,?)", (relative, signature))
        notify(f"子文件夹 {relative} 已关联 {result['images']} 条图片记录、{result['tags']} 条标签记录")
        for warning in result["warnings"]:
            notify(f"{relative}：{warning}")
    notify(f"扫描完成，共 {len(pictures)} 张，复用 {reused} 张未变化图片的检查结果")
    return pictures
