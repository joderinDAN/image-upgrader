"""Duplicate detection and restorable removal. No Qt imports."""
from __future__ import annotations

import csv
import json
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

import imagehash
import numpy as np
from PIL import Image

from .core import BACKUP_DIR, Picture, ProgressStore, filesystem_signature, fingerprint
from .folder_progress import ScanCancelled, cached_scan
from .image_io import normalized_image, original_ratio

GRAY = 32
SIDECAR_SUFFIX = ".txt"


def timestamp():
    return datetime.now().isoformat(timespec="seconds")


@dataclass(frozen=True)
class Preset:
    name: str
    phash: int
    dhash: int
    ratio: float
    pixel: float


PRESETS = {
    "strict": Preset("严格", 4, 4, 0.01, 0.03),
    "standard": Preset("标准", 6, 6, 0.01, 0.05),
    "loose": Preset("宽松", 10, 10, 0.02, 0.08),
}
DEFAULT_PRESET = "standard"


@dataclass(frozen=True)
class DedupFeature:
    path: Path
    signature: str
    fingerprint: str
    width: int
    height: int
    format: str
    size: int
    mtime_ns: int
    phash: int
    dhash: int
    ratio: float
    pixels: bytes

    @property
    def pixel_array(self):
        return np.frombuffer(self.pixels, dtype=np.uint8).reshape(GRAY, GRAY)

    @property
    def pixel_count(self):
        return self.width * self.height


@dataclass(frozen=True)
class DedupGroup:
    anchor: DedupFeature
    members: tuple[DedupFeature, ...]
    exact: bool
    reclaimable: int


@dataclass
class DedupResult:
    groups: list[DedupGroup]
    scanned: int
    skipped: list[tuple[str, str]]
    cancelled: bool = False


@dataclass(frozen=True)
class DeletionResult:
    path: str
    backup: str
    ok: bool
    reason: str = ""


@dataclass(frozen=True)
class DeletionRecord:
    id: int
    batch: str
    path: str
    fingerprint: str
    backup: str
    sidecar: str
    sidecar_backup: str
    state: str
    updated: str


class DedupCancelled(Exception):
    pass


def format_size(size):
    for unit in ("B", "KiB", "MiB", "GiB"):
        if size < 1024 or unit == "GiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.2f} {unit}"
        size /= 1024


def feature_signature(path):
    return json.dumps(filesystem_signature(path))


def feature_from_picture(picture: Picture) -> DedupFeature:
    stat = picture.path.stat()
    with normalized_image(picture.path, (512, 512)) as image:
        phash = int(str(imagehash.phash(image)), 16)
        dhash = int(str(imagehash.dhash(image)), 16)
        ratio = original_ratio(image)
        gray = image.convert("L").resize((GRAY, GRAY), Image.Resampling.LANCZOS)
        pixels = gray.tobytes()
    return DedupFeature(picture.path, feature_signature(picture.path), picture.fingerprint,
                        picture.width, picture.height, picture.format, stat.st_size, stat.st_mtime_ns,
                        phash, dhash, ratio, pixels)


def feature_for_path(template: DedupFeature, picture: Picture) -> DedupFeature:
    if picture.path == template.path:
        return template
    stat = picture.path.stat()
    return replace(template, path=picture.path, signature=feature_signature(picture.path),
                   width=picture.width, height=picture.height, format=picture.format,
                   size=stat.st_size, mtime_ns=stat.st_mtime_ns, fingerprint=picture.fingerprint)


def phash_distance(first: DedupFeature, second: DedupFeature) -> int:
    return (first.phash ^ second.phash).bit_count()


def pair_matches(first: DedupFeature, second: DedupFeature, preset: Preset) -> bool:
    if first.fingerprint == second.fingerprint:
        return True
    if not first.ratio or not second.ratio:
        return False
    if abs(first.ratio / second.ratio - 1) > preset.ratio + 1e-12:
        return False
    if phash_distance(first, second) > preset.phash:
        return False
    if (first.dhash ^ second.dhash).bit_count() > preset.dhash:
        return False
    left = first.pixel_array.astype(np.int16)
    right = second.pixel_array.astype(np.int16)
    return float(np.abs(left - right).mean() / 255) <= preset.pixel


class BKTree:
    """Exact Hamming-distance index for 64-bit perceptual hashes."""

    def __init__(self):
        self.root = None

    def add(self, key, value):
        if self.root is None:
            self.root = [key, [value], {}]
            return
        node = self.root
        while True:
            distance = (key ^ node[0]).bit_count()
            if distance == 0:
                node[1].append(value)
                return
            child = node[2].get(distance)
            if child is None:
                node[2][distance] = [key, [value], {}]
                return
            node = child

    def search(self, key, radius):
        if self.root is None:
            return []
        found, stack = [], [self.root]
        while stack:
            node = stack.pop()
            distance = (key ^ node[0]).bit_count()
            if distance <= radius:
                found.extend(node[1])
            lower, upper = distance - radius, distance + radius
            for child_distance, child in node[2].items():
                if lower <= child_distance <= upper:
                    stack.append(child)
        return found


class DedupStore(ProgressStore):
    def __init__(self, root):
        self.root = Path(root)
        super().__init__(self.root)
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS dedup_features (
                path TEXT PRIMARY KEY, signature TEXT NOT NULL, fingerprint TEXT NOT NULL,
                width INTEGER, height INTEGER, format TEXT, size INTEGER, mtime_ns INTEGER,
                phash TEXT NOT NULL, dhash TEXT NOT NULL, ratio REAL NOT NULL,
                pixels BLOB NOT NULL, updated TEXT);
            CREATE TABLE IF NOT EXISTS dedup_deletions (
                id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT NOT NULL, path TEXT NOT NULL,
                fingerprint TEXT NOT NULL, backup TEXT NOT NULL, sidecar TEXT,
                sidecar_backup TEXT, state TEXT NOT NULL, updated TEXT);
        """)
        self.connection.commit()

    def cached_feature(self, picture: Picture):
        row = self.connection.execute(
            "SELECT signature,fingerprint,width,height,format,size,mtime_ns,phash,dhash,ratio,pixels"
            " FROM dedup_features WHERE path=?", (str(picture.path),)).fetchone()
        if not row:
            return None
        signature, fingerprint_value, width, height, fmt, size, mtime_ns, phash, dhash, ratio, pixels = row
        if signature != feature_signature(picture.path) or fingerprint_value != picture.fingerprint:
            return None
        return DedupFeature(picture.path, signature, fingerprint_value, width, height, fmt, size, mtime_ns,
                            int(phash, 16), int(dhash, 16), ratio, pixels)

    def save_feature(self, feature: DedupFeature):
        self.connection.execute(
            "REPLACE INTO dedup_features VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (str(feature.path), feature.signature, feature.fingerprint, feature.width, feature.height,
             feature.format, feature.size, feature.mtime_ns, f"{feature.phash:016x}", f"{feature.dhash:016x}",
             feature.ratio, feature.pixels, timestamp()))
        self.connection.commit()

    def prune_features(self, keep):
        stale = [(path,) for (path,) in self.connection.execute("SELECT path FROM dedup_features")
                 if path not in keep]
        if stale:
            self.connection.executemany("DELETE FROM dedup_features WHERE path=?", stale)
            self.connection.commit()

    def deletion_records(self, state="committed"):
        return [DeletionRecord(*row) for row in self.connection.execute(
            "SELECT id,batch,path,fingerprint,backup,sidecar,sidecar_backup,state,updated"
            " FROM dedup_deletions WHERE state=? ORDER BY id DESC", (state,))]


def _collect_features(pictures, store, progress, cancelled, skipped):
    by_fingerprint = {}
    for picture in pictures:
        by_fingerprint.setdefault(picture.fingerprint, []).append(picture)
    features = []
    for index, group in enumerate(by_fingerprint.values()):
        if cancelled():
            raise DedupCancelled
        picture = group[0]
        try:
            feature = store.cached_feature(picture)
            if feature is None:
                feature = feature_from_picture(picture)
                store.save_feature(feature)
        except (OSError, ValueError) as exc:
            for item in group:
                skipped.append((str(item.path), f"无法计算查重特征：{exc}"))
            continue
        features.append((feature, [feature_for_path(feature, item) for item in group]))
        if index % 25 == 0:
            progress(f"计算查重特征 {index + 1}/{len(by_fingerprint)}")
    return features


def _group_features(features, preset, progress, cancelled):
    if not features:
        return []
    tree = BKTree()
    adjacency = {feature.fingerprint: set() for feature, _ in features}
    for index, (feature, _) in enumerate(features):
        if cancelled():
            raise DedupCancelled
        for other_index in tree.search(feature.phash, preset.phash):
            other = features[other_index][0]
            if other.fingerprint != feature.fingerprint and pair_matches(feature, other, preset):
                adjacency[feature.fingerprint].add(other.fingerprint)
                adjacency[other.fingerprint].add(feature.fingerprint)
        tree.add(feature.phash, index)
        if index % 25 == 0:
            progress(f"比对查重特征 {index + 1}/{len(features)}")
    by_fingerprint = {feature.fingerprint: (feature, members) for feature, members in features}
    ordered = sorted(features, key=lambda item: (-item[0].pixel_count, -item[0].size, str(item[0].path)))
    assigned, groups = set(), []
    for feature, members in ordered:
        if feature.fingerprint in assigned:
            continue
        assigned.add(feature.fingerprint)
        selected = list(members)
        for other_fingerprint in adjacency[feature.fingerprint]:
            if other_fingerprint in assigned:
                continue
            other_feature, other_members = by_fingerprint[other_fingerprint]
            if pair_matches(feature, other_feature, preset):
                assigned.add(other_fingerprint)
                selected.extend(other_members)
        if len(selected) < 2:
            continue
        all_members = tuple(sorted(selected, key=lambda item: (-item.pixel_count, -item.size, str(item.path))))
        anchor = all_members[0]
        exact = len({member.fingerprint for member in all_members}) == 1
        reclaimable = sum(member.size for member in all_members) - anchor.size
        groups.append(DedupGroup(anchor, all_members, exact, max(0, reclaimable)))
    groups.sort(key=lambda group: (-len(group.members), -group.reclaimable, str(group.anchor.path)))
    return groups


def scan_duplicates(root, preset_key, store, progress=None, cancelled=None) -> DedupResult:
    progress = progress or (lambda message: None)
    cancelled = cancelled or (lambda: False)
    root = Path(root).resolve()
    skipped = []
    try:
        pictures, _ = cached_scan(store, lambda path, reason: skipped.append((str(path), reason)),
                                  cancelled, progress)
    except ScanCancelled:
        return DedupResult([], 0, skipped, True)
    if cancelled():
        return DedupResult([], len(pictures), skipped, True)
    preset = PRESETS.get(preset_key, PRESETS[DEFAULT_PRESET])
    progress(f"已扫描 {len(pictures)} 张图片，开始计算查重特征")
    try:
        features = _collect_features(pictures, store, progress, cancelled, skipped)
        groups = _group_features(features, preset, progress, cancelled)
    except DedupCancelled:
        return DedupResult([], len(pictures), skipped, True)
    if not cancelled():
        store.prune_features({str(feature.path) for feature, _ in features})
    progress(f"查重完成：{len(groups)} 组重复图片")
    return DedupResult(groups, len(pictures), skipped)


def _validate_keep(groups, features):
    if not groups:
        return
    selected = {str(Path(feature.path).resolve()) for feature in features}
    emptied = [index for index, group in enumerate(groups, 1)
               if all(str(Path(member.path).resolve()) in selected for member in group.members)]
    if emptied:
        raise ValueError("以下分组会被全部删除，每组至少保留一张：" +
                         "、".join(f"组{index}" for index in emptied))


def delete_files(root, features, store, run_id, groups=None):
    root = Path(root).resolve()
    _validate_keep(groups, features)
    results = []
    for feature in features:
        try:
            record = move_to_backup(root, feature, run_id, store)
            results.append(DeletionResult(record.path, record.backup, True))
        except Exception as exc:
            results.append(DeletionResult(str(feature.path), "", False, str(exc)))
    return results


def move_to_backup(root, feature, run_id, store) -> DeletionRecord:
    root = Path(root).resolve()
    path = Path(feature.path)
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("文件不在所选目录内")
    if path.is_symlink() or resolved.is_symlink():
        raise ValueError("链接文件不参与删除")
    if not resolved.is_file():
        raise FileNotFoundError(f"文件不存在：{resolved}")
    if fingerprint(resolved) != feature.fingerprint:
        raise ValueError("文件在查重后发生变化，已保留")
    backup = root / BACKUP_DIR / "dedup" / run_id / resolved.relative_to(root)
    if backup.exists():
        raise FileExistsError(f"备份位置已存在：{backup}")
    sidecar = Path(str(resolved) + SIDECAR_SUFFIX)
    sidecar_backup = Path(str(backup) + SIDECAR_SUFFIX)
    cursor = store.connection.execute(
        "INSERT INTO dedup_deletions (batch,path,fingerprint,backup,sidecar,sidecar_backup,state,updated)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (run_id, str(resolved), feature.fingerprint, str(backup), str(sidecar), str(sidecar_backup),
         "prepared", timestamp()))
    operation = cursor.lastrowid
    store.connection.commit()
    moved_image = moved_sidecar = False
    try:
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.rename(resolved, backup)
        moved_image = True
        if sidecar.is_file():
            os.rename(sidecar, sidecar_backup)
            moved_sidecar = True
        store.connection.execute("UPDATE dedup_deletions SET state='committed',updated=? WHERE id=?",
                                 (timestamp(), operation))
        store.connection.commit()
    except Exception:
        if moved_sidecar and sidecar_backup.is_file() and not sidecar.exists():
            os.rename(sidecar_backup, sidecar)
        if moved_image and backup.is_file() and not resolved.exists():
            os.rename(backup, resolved)
        store.connection.execute("UPDATE dedup_deletions SET state='aborted',updated=? WHERE id=?",
                                 (timestamp(), operation))
        store.connection.commit()
        raise
    return DeletionRecord(operation, run_id, str(resolved), feature.fingerprint, str(backup),
                          str(sidecar), str(sidecar_backup), "committed", timestamp())


def recover_deletions(store):
    conflicts = []
    rows = store.connection.execute(
        "SELECT id,batch,path,fingerprint,backup,sidecar,sidecar_backup,state,updated"
        " FROM dedup_deletions WHERE state='prepared'").fetchall()
    for record in (DeletionRecord(*row) for row in rows):
        backup, original = Path(record.backup), Path(record.path)
        if backup.is_file() and not original.exists():
            state = "committed"
        elif not backup.exists() and original.exists():
            state = "aborted"
        else:
            state = "conflict"
            conflicts.append(record.path)
        store.connection.execute("UPDATE dedup_deletions SET state=?,updated=? WHERE id=?",
                                 (state, timestamp(), record.id))
    store.connection.commit()
    return conflicts


def restore_deletion(root, record, store):
    root = Path(root).resolve()
    original, backup = Path(record.path), Path(record.backup)
    if not original.resolve().is_relative_to(root):
        raise ValueError("记录路径不在所选目录内")
    if not backup.is_file():
        raise FileNotFoundError("备份文件不存在")
    if original.exists() or original.is_symlink():
        raise FileExistsError("原路径已有文件，未恢复")
    if fingerprint(backup) != record.fingerprint:
        raise ValueError("备份内容已变化，未恢复")
    sidecar = Path(record.sidecar) if record.sidecar else None
    sidecar_backup = Path(record.sidecar_backup) if record.sidecar_backup else None
    if sidecar and (sidecar.exists() or sidecar.is_symlink()):
        raise FileExistsError("原标签 TXT 已存在，未恢复")
    original.parent.mkdir(parents=True, exist_ok=True)
    os.rename(backup, original)
    try:
        if sidecar and sidecar_backup and sidecar_backup.is_file():
            os.rename(sidecar_backup, sidecar)
    except Exception:
        os.rename(original, backup)
        raise
    store.connection.execute("UPDATE dedup_deletions SET state='restored',updated=? WHERE id=?",
                             (timestamp(), record.id))
    store.connection.commit()


def export_report(result, destination):
    destination = Path(destination)
    with destination.open("w", newline="", encoding="utf-8-sig") as stream:
        writer = csv.writer(stream)
        writer.writerow(["组号", "路径", "分辨率", "格式", "文件大小", "修改时间", "类型",
                         "与锚点pHash距离", "建议", "备份位置"])
        for index, group in enumerate(result.groups, 1):
            for member in group.members:
                kind = "完全相同" if member.fingerprint == group.anchor.fingerprint else "相似"
                suggested = "保留（锚点）" if member.path == group.anchor.path else ""
                writer.writerow([index, str(member.path), f"{member.width}×{member.height}", member.format,
                                 member.size, datetime.fromtimestamp(member.mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M"),
                                 kind, phash_distance(group.anchor, member), suggested, ""])
        for path, reason in result.skipped:
            writer.writerow(["跳过", path, "", "", "", "", "", "", "", reason])
    return destination
