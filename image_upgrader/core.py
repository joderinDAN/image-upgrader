from __future__ import annotations

import csv
import hashlib
import os
import shutil
import sqlite3
import tempfile
from urllib.request import getproxies
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterator

import httpx
from PIL import UnidentifiedImageError

from .image_io import decode, open_checked

EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
FORMATS = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
BACKUP_DIR = ".image_upgrader_backups"


def system_proxy() -> str | None:
    proxies = getproxies()
    return proxies.get("https") or proxies.get("http")


@dataclass(frozen=True)
class Picture:
    path: Path
    width: int
    height: int
    format: str
    fingerprint: str


@dataclass(frozen=True)
class Candidate:
    url: str
    source_url: str
    platform: str
    similarity: float = 0.0
    width: int = 0
    height: int = 0
    format: str = ""
    local_path: Path | None = None
    match_score: float = 0.0
    managed: bool = False
    fingerprint: str = ""


def filesystem_signature(path: Path):
    stat = path.stat()
    return (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_dev, stat.st_ino)


def fingerprint(path: Path, check=None) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            if check:
                check()
            digest.update(chunk)
    return digest.hexdigest()


def inspect_picture(path: Path, check=None) -> Picture:
    if check:
        check()
    with open_checked(path) as image:
        width, height, image_format = image.width, image.height, image.format
        decode(image)
        if check:
            check()
        if image.getexif().get(274) in (5, 6, 7, 8):
            width, height = height, width
    return Picture(path, width, height, image_format, fingerprint(path, check=check))


def scan(root: Path, on_skip: Callable[[Path, str], None] | None = None,
         cancelled: Callable[[], bool] | None = None, check=None, *, inspect_entry=None) -> Iterator[Picture]:
    root = root.resolve()
    for folder, dirs, files in os.walk(root, followlinks=False):
        if check:
            check()
        if cancelled and cancelled():
            return
        parent = Path(folder)
        kept = []
        for name in dirs:
            path = parent / name
            if name.startswith(".") or name == BACKUP_DIR or path.is_symlink():
                if on_skip:
                    on_skip(path, "备份、隐藏或链接目录")
                continue
            try:
                hidden = os.name == "nt" and bool(path.stat().st_file_attributes & 2)
            except OSError as exc:
                if on_skip:
                    on_skip(path, f"无法读取目录属性：{exc}")
                continue
            if hidden:
                if on_skip:
                    on_skip(path, "备份、隐藏或链接目录")
            else:
                kept.append(name)
        dirs[:] = kept
        for name in files:
            if check:
                check()
            if cancelled and cancelled():
                return
            path = parent / name
            if path.suffix.lower() not in EXTENSIONS:
                continue
            if path.is_symlink() or name.startswith("."):
                if on_skip:
                    on_skip(path, "隐藏或链接文件")
                continue
            try:
                hidden = os.name == "nt" and bool(path.stat().st_file_attributes & 2)
            except OSError as exc:
                if on_skip:
                    on_skip(path, f"无法读取文件属性：{exc}")
                continue
            if hidden:
                if on_skip:
                    on_skip(path, "隐藏或链接文件")
                continue
            try:
                if inspect_entry is not None:
                    yield inspect_entry(path)
                else:
                    yield inspect_picture(path, check=check) if check else inspect_picture(path)
            except (OSError, ValueError, UnidentifiedImageError) as exc:
                if on_skip:
                    on_skip(path, str(exc))


def is_upgrade(old: Picture, new: Picture, *, allow_equal=False) -> bool:
    return new.width >= old.width and new.height >= old.height and (allow_equal or new.width > old.width or new.height > old.height)


def download_candidate(url: str, source_url: str, platform: str, folder: Path,
                       similarity: float = 0.0, headers: dict[str, str] | None = None, *, timeout=30) -> Candidate:
    handle, filename = tempfile.mkstemp(prefix=".image_upgrader_", suffix=".download", dir=folder)
    os.close(handle)
    path = Path(filename)
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers, proxy=system_proxy()) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
                with path.open("wb") as output:
                    for chunk in response.iter_bytes():
                        output.write(chunk)
        info = inspect_picture(path)
        return Candidate(url, source_url, platform, similarity, info.width, info.height, info.format, path)
    except Exception:
        path.unlink(missing_ok=True)
        raise


def save_candidate_bytes(data: bytes, url: str, source_url: str, platform: str, folder: Path) -> Candidate:
    handle, filename = tempfile.mkstemp(prefix=".image_upgrader_", suffix=".download", dir=folder)
    os.close(handle)
    path = Path(filename)
    try:
        path.write_bytes(data)
        info = inspect_picture(path)
        return Candidate(url, source_url, platform, width=info.width, height=info.height,
                         format=info.format, local_path=path,fingerprint=info.fingerprint)
    except Exception:
        path.unlink(missing_ok=True)
        raise


def import_candidate(source: Path, folder: Path, source_url: str = "") -> Candidate:
    """Copy a user-saved image into a disposable candidate file."""
    handle, filename = tempfile.mkstemp(prefix=".image_upgrader_", suffix=".download", dir=folder)
    os.close(handle)
    temporary = Path(filename)
    try:
        shutil.copyfile(source, temporary)
        info = inspect_picture(temporary)
        return Candidate(str(source), source_url, "本地导入", width=info.width,
                         height=info.height, format=info.format, local_path=temporary,fingerprint=info.fingerprint)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def replace_picture(old: Picture, candidate: Candidate, root: Path, batch: str, *, allow_equal=False) -> tuple[Path, Path]:
    if not candidate.local_path or not candidate.local_path.exists():
        raise ValueError("候选图片尚未完整下载")
    new = inspect_picture(candidate.local_path)
    if not is_upgrade(old, new, allow_equal=allow_equal):
        raise ValueError("候选图片分辨率未达到替换条件")
    if fingerprint(old.path) != old.fingerprint:
        raise ValueError("原文件在扫描后发生变化")
    target = old.path if old.path.suffix.lower() in ({".jpg", ".jpeg"} if new.format == "JPEG" else {FORMATS[new.format]}) else old.path.with_suffix(FORMATS[new.format])
    if target != old.path and target.exists():
        raise FileExistsError(f"目标文件已存在：{target}")
    backup = root / BACKUP_DIR / batch / old.path.relative_to(root)
    backup.parent.mkdir(parents=True, exist_ok=True)
    if backup.exists():
        raise FileExistsError(f"备份文件已存在：{backup}")
    shutil.move(str(old.path), str(backup))
    try:
        os.replace(candidate.local_path, target)
    except Exception:
        shutil.move(str(backup), str(old.path))
        raise
    return target, backup


def restore_picture(original: Path, replacement: Path, backup: Path) -> None:
    if not backup.is_file():
        raise FileNotFoundError("备份文件不存在")
    if original.exists() and original != replacement:
        raise FileExistsError("原文件位置已有文件")
    held = None
    if replacement.exists():
        handle, filename = tempfile.mkstemp(prefix=".image_upgrader_restore_", dir=replacement.parent)
        os.close(handle)
        held = Path(filename)
        held.unlink()
        shutil.move(str(replacement), str(held))
    try:
        shutil.move(str(backup), str(original))
    except Exception:
        if held:
            shutil.move(str(held), str(replacement))
        raise
    if held:
        held.unlink(missing_ok=True)


class ProgressStore:
    def __init__(self, root: Path):
        self.path = root / BACKUP_DIR / "progress.sqlite3"
        self.path.parent.mkdir(exist_ok=True)
        self.connection = sqlite3.connect(self.path)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("""CREATE TABLE IF NOT EXISTS results (
            original TEXT PRIMARY KEY, fingerprint TEXT, status TEXT, source_url TEXT,
            old_size TEXT, new_size TEXT, replacement TEXT, backup TEXT, reason TEXT,
            updated_at TEXT)""")
        self.connection.commit()

    def get(self, path: Path):
        return self.connection.execute("SELECT fingerprint,status FROM results WHERE original=?", (str(path),)).fetchone()

    def save(self, original: Path, fp: str, status: str, source_url: str = "",
             old_size: str = "", new_size: str = "", replacement: str = "",
             backup: str = "", reason: str = "") -> None:
        self.connection.execute("REPLACE INTO results VALUES (?,?,?,?,?,?,?,?,?,?)",
                                (str(original), fp, status, source_url, old_size, new_size,
                                 replacement, backup, reason, datetime.now().isoformat(timespec="seconds")))
        self.connection.commit()

    def rows(self):
        return self.connection.execute("SELECT * FROM results ORDER BY updated_at,original").fetchall()

    def export_csv(self, destination: Path) -> None:
        with destination.open("w", newline="", encoding="utf-8-sig") as output:
            writer = csv.writer(output)
            writer.writerow(["原路径", "扫描指纹", "处理结果", "来源网址", "原分辨率", "新分辨率", "替换路径", "备份路径", "原因", "时间"])
            writer.writerows(self.rows())

    def close(self) -> None:
        self.connection.close()
