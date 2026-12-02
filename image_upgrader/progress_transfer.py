"""Import a read-only snapshot of old progress by exact image content, not file name."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import time
import uuid
from dataclasses import asdict, replace
from pathlib import Path

from .batch_store import BatchItemResult, PENDING_STATUSES, encode, timestamp
from .core import BACKUP_DIR, Candidate, Picture, fingerprint, inspect_picture, scan
from .tag_store import TAG_PENDING, TagStore, decode_result, sidecar
from .image_io import ImageDecodeError


def copy_checked(source, target, check, notify):
    """Copy only the import's new temporary file; cancellation is chunk bounded."""
    size, copied, last = source.stat().st_size, 0, 0
    with source.open("rb") as reader, target.open("xb") as writer:
        for chunk in iter(lambda: reader.read(1024 * 1024), b""):
            check()
            writer.write(chunk)
            copied += len(chunk)
            if time.monotonic() - last >= .25:
                notify(f"复制备份/候选：{source.name} · {copied / 1024**2:.1f}/{size / 1024**2:.1f} MiB")
                last = time.monotonic()
    check()


def _choose(records, picture, current_path, signature, source_root=None, destination_root=None):
    if not records:
        return None, False
    named = [r for r in records if Path(current_path(r)).name.casefold() == picture.path.name.casefold()]
    relative = [r for r in records if source_root and destination_root
                and Path(current_path(r)).is_relative_to(source_root)
                and Path(current_path(r)).relative_to(source_root) == picture.path.relative_to(destination_root)]
    choices = relative or named or records
    if len(choices) == 1 or len({signature(r) for r in choices}) == 1:
        return choices[0], False
    return None, True


def import_progress(source_root, destination_root, cancelled=None, notify=None, *, include_scan=False,
                    scanned=None, cancel_check=None):
    source_root, destination_root = Path(source_root).resolve(), Path(destination_root).resolve()
    source_path = source_root / BACKUP_DIR / "progress.sqlite3"
    if not source_path.is_file() or source_path.is_symlink():
        raise ValueError("所选旧目录中没有 .image_upgrader_backups/progress.sqlite3；请选择保留处理记录的旧图片目录")
    notify = notify or (lambda message: None)
    def interrupted():
        return bool(cancelled and cancelled[0] or cancel_check and cancel_check())

    def check():
        if interrupted():
            raise RuntimeError("已中断导入，未提交的处理记录已回滚")
    check()
    notify("导入 1/5：打开处理记录数据库，检查未完成操作")
    destination = TagStore(destination_root)
    try:
        source = sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True, timeout=5)
    except Exception:
        destination.close()
        raise
    operation = "import-" + uuid.uuid4().hex
    operation_root = destination_root / BACKUP_DIR / "imports" / operation
    candidate_root = destination_root / BACKUP_DIR / "cache" / operation
    summary = dict(images=0, tags=0, backups=0, candidates=0, unmatched=0, ambiguous=0, existing=0, warnings=[])
    committed = False
    try:
        source.set_progress_handler(interrupted, 1000)
        destination.connection.set_progress_handler(interrupted, 1000)
        source.execute("BEGIN")
        tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "results" not in tables:
            raise ValueError("旧目录进度数据库不兼容")
        for table, terminal in [("replacement_journal",("committed","rolled_back","aborted")),
                                ("tag_writes",("committed","aborted"))]:
            for connection in (source,destination.connection):
                exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name=?",(table,)).fetchone()
                if exists and connection.execute(f"SELECT 1 FROM {table} WHERE state NOT IN ({','.join('?' for _ in terminal)}) LIMIT 1",terminal).fetchone():
                    raise ValueError("源目录或新目录存在未完成/冲突的文件操作，请先在对应目录恢复并处理冲突，再导入记录")

        def locate(raw):
            if not raw:
                return None
            path = Path(raw)
            possibilities = [path]
            if BACKUP_DIR in path.parts:
                possibilities.append(source_root.joinpath(*path.parts[path.parts.index(BACKUP_DIR):]))
            for candidate in possibilities:
                if candidate.is_file() and not candidate.is_symlink() and candidate.resolve().is_relative_to(source_root):
                    return candidate
            return None

        assets, asset_info, copied_fingerprints = {}, {}, {}
        def copy_asset(raw, expected=None, backup=False, index=0):
            check()
            old = locate(raw)
            if old is None:
                return None
            key = str(old.resolve())
            signature = (old.stat().st_size, old.stat().st_mtime_ns)
            try:
                cached = asset_info.get(key)
                info = cached[1] if cached and cached[0] == signature else inspect_picture(old, check=check)
                asset_info[key] = (signature, info)
            except (ImageDecodeError, ValueError):
                return None
            if expected and info.fingerprint != expected:
                return None
            if not backup and key in assets:
                return assets[key]
            check()
            target = (operation_root / f"backups/{index}/original{old.suffix}" if backup else candidate_root / f"{info.fingerprint}.download")
            target.parent.mkdir(parents=True,exist_ok=True)
            if not target.exists():
                staged = target.with_name(target.name + ".part")
                copy_checked(old, staged, check, notify)
                if fingerprint(staged, check=check) != info.fingerprint:
                    raise ValueError("导入备份/候选时源文件发生变化，导入已回滚")
                os.replace(staged,target)
            copied_fingerprints[target] = info.fingerprint
            asset_info[str(target.resolve())] = ((target.stat().st_size,target.stat().st_mtime_ns),replace(info,path=target))
            if not backup:
                assets[key] = target
            return target

        def candidates(values):
            result=[]
            for candidate in values:
                try:
                    target = copy_asset(candidate.local_path)
                    if target:
                        info=asset_info[str(target.resolve())][1]
                        result.append(replace(candidate,local_path=target,managed=True,width=info.width,height=info.height,format=info.format))
                except (ValueError,OSError) as exc:
                    if isinstance(exc,OSError): raise
            summary["candidates"] += len(result)
            return result

        images, original_keys, image_by_path, updated_by_path = {}, set(), {}, {}
        notify("导入 2/5：读取旧目录的最新图片和标签记录")
        read_count, last_notice = 0, 0
        def reading():
            nonlocal read_count, last_notice
            read_count += 1
            if read_count == 1 or time.monotonic() - last_notice >= .25:
                notify(f"导入 2/5：已读取 {read_count} 条旧记录")
                last_notice = time.monotonic()
        if "batch_items" in tables:
            for raw, updated in source.execute("""SELECT data,updated FROM batch_items
                    WHERE rowid IN (SELECT MAX(rowid) FROM batch_items GROUP BY original) ORDER BY rowid DESC"""):
                check()
                reading()
                item=BatchItemResult.from_json(raw)
                if str(item.picture.path) in original_keys: continue
                original_keys.add(str(item.picture.path))
                fp=item.after_fingerprint if item.status=="已替换" else item.picture.fingerprint
                if fp:
                    images.setdefault(fp,[]).append(item)
                    image_by_path[str(item.picture.path)] = item
                    updated_by_path[str(item.picture.path)] = updated
        for row in source.execute("SELECT * FROM results ORDER BY updated_at DESC"):
            check()
            reading()
            old,fp,status,url,size,new_size,current,backup,reason,updated=row
            if not fp: continue
            previous=image_by_path.get(old)
            if previous and (previous.status==status or updated < updated_by_path[old]): continue
            path=Path(old)
            width,height=(int(v) for v in size.split('×')) if size and '×' in size else (0,0)
            if status=="已替换":
                target=locate(current)
                if not target: continue
                info=inspect_picture(target, check=check)
                after=info.fingerprint
            else:
                after=""
            item=BatchItemResult(Picture(path,width,height,"",fp),status,reason,current_path=current or old,
                                backup=backup or "",after_fingerprint=after,source_url=url or "")
            if previous:
                previous_fp=previous.after_fingerprint if previous.status=="已替换" else previous.picture.fingerprint
                images[previous_fp]=[value for value in images.get(previous_fp,[]) if value is not previous]
            images.setdefault(after or fp,[]).insert(0,item)

        tag_records, edits = {}, {}
        if "tag_records" in tables:
            for path,raw in source.execute("SELECT path,data FROM tag_records"):
                check()
                reading()
                item=decode_result(raw)
                tag_records.setdefault(item.picture.fingerprint,[]).append(item)
        if "tag_edits" in tables:
            edits={path:(added,removed) for path,added,removed in source.execute("SELECT path,added,removed FROM tag_edits")}
        query_cache = ({fp:raw for fp,raw in source.execute("SELECT fingerprint,data FROM batch_cache WHERE kind='query'")}
                       if "batch_cache" in tables else {})
        skipped = []
        match_root = destination_root
        if scanned is None:
            notify("导入 3/5：扫描新目录并校验图片指纹（只扫描一次）")
            pictures, last_notice = [], 0
            def on_skip(path, reason):
                skipped.append((str(path), reason))
                notify(f"导入扫描跳过：{path}；{reason}")
            for picture in scan(destination_root, on_skip=on_skip, check=check):
                pictures.append(picture)
                if len(pictures) == 1 or time.monotonic() - last_notice >= .25:
                    notify(f"导入 3/5：已扫描 {len(pictures)} 张 · {picture.path}")
                    last_notice = time.monotonic()
        else:
            pictures = scanned
            match_root = source_root
        check()
        notify(f"导入 3/5：使用已扫描的 {len(pictures)} 张图片，跳过 {len(skipped)} 项")
        destination.connection.execute("INSERT INTO batches VALUES (?,?,?,?,?,?)",
            (operation,"completed",encode({"similarity":80,"query_interval":8,"write_tags":False}),timestamp(),timestamp(),""))
        verified={}
        last_notice = 0
        for index,picture in enumerate(pictures):
            check()
            if index == 0 or index + 1 == len(pictures) or time.monotonic() - last_notice >= .25:
                notify(f"导入 4/5：匹配旧处理记录 {index + 1}/{len(pictures)} · {picture.path.name}")
                last_notice = time.monotonic()
            previous=destination.result_for(picture)
            legacy=destination.get(picture.path)
            existing=previous and previous.status not in PENDING_STATUSES or legacy and legacy[0]==picture.fingerprint and legacy[1] not in PENDING_STATUSES
            item,ambiguous=_choose(images.get(picture.fingerprint,[]),picture,
                lambda r:r.current_path or r.picture.path,
                lambda r:(r.status,r.picture.fingerprint,r.source_url,r.after_fingerprint),source_root,match_root)
            migrated_tag=None
            old_tag,tag_ambiguous=_choose(tag_records.get(picture.fingerprint,[]),picture,
                lambda r:r.picture.path, lambda r:encode({**asdict(r),"picture":None,"candidates":[],"edits":edits.get(str(r.picture.path))}),source_root,match_root)
            current_tag=destination.result(picture.path)
            if old_tag and (not current_tag or current_tag.picture.fingerprint!=picture.fingerprint or current_tag.status=="未处理" and not current_tag.tags and not current_tag.manual):
                migrated_tag=replace(old_tag,picture=picture,candidates=candidates(old_tag.candidates))
                if migrated_tag.status in TAG_PENDING:
                    migrated_tag.status="未处理"
                if migrated_tag.status=="已保存" and (sidecar(picture.path).is_symlink() or not sidecar(picture.path).is_file() or fingerprint(sidecar(picture.path),check=check)!=migrated_tag.sidecar_hash):
                    migrated_tag.status="待人工"
                    migrated_tag.reason="已迁移标签记录，但新路径 TXT 缺失或已变化；保留现有文件，请核对后点击保存标签"
                destination.record(migrated_tag,commit=False)
                if str(old_tag.picture.path) in edits and not destination.connection.execute("SELECT 1 FROM tag_edits WHERE path=?",(str(picture.path),)).fetchone():
                    destination.connection.execute("INSERT INTO tag_edits VALUES (?,?,?)",(str(picture.path),*edits[str(old_tag.picture.path)]))
                summary["tags"]+=1
                verified[picture.path]=picture.fingerprint
            if existing:
                summary["existing"]+=1
            elif item:
                target=str(picture.path)
                if item.status=="已替换":
                    original=picture.path.with_suffix(item.picture.path.suffix) if item.picture.path.suffix else picture.path
                    old_picture=replace(item.picture,path=original)
                    backup=copy_asset(item.backup,item.picture.fingerprint,backup=True,index=index)
                    selected=(replace(item.selected,local_path=picture.path,width=picture.width,height=picture.height,format=picture.format,managed=True) if item.selected else
                              Candidate("",item.source_url,"其他",width=picture.width,height=picture.height,format=picture.format,local_path=picture.path,managed=True))
                    if backup:
                        old_picture=replace(asset_info[str(backup.resolve())][1],path=original)
                        summary["backups"]+=1
                    else:
                        summary["warnings"].append(f"{picture.path.name}：旧备份缺失、无法校验或指纹不符，已迁移状态但不能恢复原图")
                    imported=replace(item,picture=old_picture,current_path=target,backup=str(backup) if backup else "",selected=selected,candidates=[])
                else:
                    imported=replace(item,picture=picture,current_path=target,backup="",selected=None,candidates=candidates(item.candidates),
                                     status="待处理" if item.status in PENDING_STATUSES else item.status)
                imported.reason = "从旧目录导入记录；" + imported.reason
                effective_tag=migrated_tag or current_tag
                if effective_tag and effective_tag.picture.fingerprint==picture.fingerprint: imported.tag_result=asdict(effective_tag)
                else: imported.tag_result=None
                protected=None
                if imported.picture.path != picture.path:
                    protected=destination.connection.execute("SELECT * FROM results WHERE original=?",(str(imported.picture.path),)).fetchone()
                    if imported.picture.path.exists():
                        summary["warnings"].append(f"{picture.path.name}：恢复原图的位置已存在文件，已保留；需处理重名后才能恢复")
                destination.write_result(operation,imported,commit=False)
                if protected:
                    destination.connection.execute("REPLACE INTO results VALUES (?,?,?,?,?,?,?,?,?,?)",protected)
                summary["images"]+=1
                verified[picture.path]=picture.fingerprint
                cached=query_cache.get(item.picture.fingerprint)
                if cached and not destination.cache_get(item.picture.fingerprint,"query"):
                    destination.connection.execute("INSERT INTO batch_cache VALUES (?,?,?)",(item.picture.fingerprint,"query",cached))
            elif ambiguous or tag_ambiguous:
                summary["ambiguous"]+=1
                summary["warnings"].append(f"{picture.path.name}：同内容存在不同旧记录，无法唯一确定，未覆盖当前状态")
            elif not old_tag:
                summary["unmatched"]+=1
        check()
        notify("导入 5/5：重新核验图片和已复制文件，准备提交记录")
        to_verify = {**copied_fingerprints, **verified}
        last_notice = 0
        for index,(path,expected) in enumerate(to_verify.items()):
            check()
            if time.monotonic() - last_notice >= .25 or index + 1 == len(to_verify):
                notify(f"导入 5/5：提交前核验 {index + 1}/{len(to_verify)} · {path.name}")
                last_notice = time.monotonic()
            if fingerprint(path, check=check)!=expected:
                raise ValueError("新目录中的图片或已复制文件在导入期间发生变化，导入记录已回滚，请重新扫描后重试")
        check()
        destination.connection.commit()
        committed=True
        notify("导入记录已提交，正在刷新列表（复用已校验图片，不再扫描）")
        return (summary, pictures, skipped) if include_scan else summary
    except sqlite3.OperationalError as exc:
        check()
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise ValueError("处理记录数据库正被其他程序占用，请关闭同时访问该目录的程序后重试；未提交记录已回滚") from exc
        raise
    finally:
        source.set_progress_handler(None, 0)
        destination.connection.set_progress_handler(None, 0)
        source.close()
        try:
            if not committed:
                destination.connection.rollback()
                notify("正在清理本次导入临时副本，未提交记录已回滚")
                for folder,parent in [(operation_root,"imports"),(candidate_root,"cache")]:
                    if folder.exists():
                        allowed=(destination_root/BACKUP_DIR/parent).resolve()
                        if not folder.resolve().is_relative_to(allowed):
                            raise ValueError("导入临时目录超出允许范围，已保留文件")
                        shutil.rmtree(folder)
        finally:
            destination.close()
