from __future__ import annotations

import csv
import json
import os
import shutil
import stat
import uuid
from dataclasses import asdict, replace
from pathlib import Path

from .batch_store import BatchStore, candidate_from, encode, picture_from, timestamp
from .core import BACKUP_DIR, fingerprint
from .tags import Tag, TagResult, tag_from_text, unique_lines

TAG_PENDING = {"未处理", "处理中", "额度暂停", "访问暂停", "已核验"}


def sidecar(path):
    return Path(str(path) + ".txt")


def decode_result(raw):
    value = json.loads(raw) if isinstance(raw, str) else dict(raw)
    value["picture"] = picture_from(value["picture"])
    value["tags"] = [Tag(**tag) for tag in value.get("tags", [])]
    value["candidates"] = [candidate_from(c) for c in value.get("candidates", [])]
    return TagResult(**value)


def read_lines(path):
    if path.is_symlink():
        raise ValueError("标签 TXT 是链接文件，请人工核对")
    if not path.exists():
        return []
    try:
        return unique_lines(path.read_text(encoding="utf-8-sig").splitlines())
    except UnicodeError as exc:
        raise ValueError("已有标签 TXT 不是有效 UTF-8，已保留原文件，请转换编码后重试") from exc


class TagStore(BatchStore):
    """Tag checkpoints never write image results or image replacement checkpoints."""
    def __init__(self, root):
        super().__init__(Path(root))
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS tag_batches (id TEXT PRIMARY KEY,status TEXT,updated TEXT,report TEXT);
            CREATE TABLE IF NOT EXISTS tag_items (batch_id TEXT,path TEXT,data TEXT,PRIMARY KEY(batch_id,path));
            CREATE TABLE IF NOT EXISTS tag_records (path TEXT PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS tag_edits (path TEXT PRIMARY KEY,added TEXT,removed TEXT);
            CREATE TABLE IF NOT EXISTS tag_writes (id TEXT PRIMARY KEY,data TEXT,state TEXT);
        """)
        self.connection.commit()

    def result(self, path):
        row = self.connection.execute("SELECT data FROM tag_records WHERE path=?", (str(path),)).fetchone()
        return decode_result(row[0]) if row else None

    def record(self, result, batch=None, commit=True):
        raw = encode(result)
        self.connection.execute("REPLACE INTO tag_records VALUES (?,?)", (str(result.picture.path), raw))
        if batch:
            self.connection.execute("REPLACE INTO tag_items VALUES (?,?,?)", (batch, str(result.picture.path), raw))
        self.track_retry(result.picture,'tag',result.status,result.reason,batch or '',result.source_url)
        if commit:
            self.connection.commit()

    def create_tag_batch(self, pictures):
        batch = "tags-" + uuid.uuid4().hex[:12]
        self.connection.execute("INSERT INTO tag_batches VALUES (?,?,?,?)", (batch, "running", timestamp(), ""))
        for picture in pictures:
            self.record(TagResult(picture), batch, commit=False)
        self.connection.commit()
        return batch

    def tag_items(self, batch):
        return [decode_result(row[0]) for row in self.connection.execute("SELECT data FROM tag_items WHERE batch_id=? ORDER BY rowid", (batch,))]

    def tag_batch_status(self, batch, status, report=""):
        self.connection.execute("UPDATE tag_batches SET status=?,updated=?,report=? WHERE id=?", (status, timestamp(), report, batch))
        self.connection.commit()

    def unfinished_tags(self):
        for (batch,) in self.connection.execute("SELECT id FROM tag_batches WHERE status IN ('running','paused','stopped') ORDER BY rowid DESC"):
            if any(item.status in TAG_PENDING for item in self.tag_items(batch)):
                return batch
        return None

    def needs_tags(self, picture, retry=False):
        previous = self.result(picture.path)
        unchanged = previous and previous.picture.fingerprint == picture.fingerprint
        if retry:
            return bool(unchanged and previous.status in ({"失败"} if retry == "failed" else {"待人工"}))
        if not unchanged:
            return True
        if previous.status == "已保存":
            path = sidecar(picture.path)
            return not (path.is_file() and fingerprint(path) == previous.sidecar_hash)
        return previous.status in TAG_PENDING

    def edits(self, path):
        row = self.connection.execute("SELECT added,removed FROM tag_edits WHERE path=?", (str(path),)).fetchone()
        return (json.loads(row[0]), json.loads(row[1])) if row else ([], [])

    def link_paths(self, original, current):
        if original == current:
            return
        added, removed = self.edits(original)
        if not self.connection.execute("SELECT 1 FROM tag_edits WHERE path=?", (str(current),)).fetchone():
            self.connection.execute("REPLACE INTO tag_edits VALUES (?,?,?)", (str(current), encode(added), encode(removed)))
        self.connection.commit()

    def _finish_write(self, operation, data):
        result = decode_result(data["result"])
        path = sidecar(result.picture.path)
        if fingerprint(result.picture.path) != result.picture.fingerprint or fingerprint(path) != data["after"]:
            raise ValueError("图片或标签文件已变化，保留文件供人工核对")
        result.status, result.sidecar_hash = "已保存", data["after"]
        self.record(result, data.get("batch"), commit=False)
        if data.get("edits") is not None:
            self.connection.execute("REPLACE INTO tag_edits VALUES (?,?,?)", (str(result.picture.path), encode(data["edits"][0]), encode(data["edits"][1])))
        self.connection.execute("UPDATE tag_writes SET state='committed' WHERE id=?", (operation,))
        self.connection.commit()
        return result

    def write_tags(self, result, batch=None, manual_lines=None, inherited=None, hook=None):
        picture, path = result.picture, sidecar(result.picture.path)
        for candidate in result.candidates if manual_lines is None else []:
            if candidate.fingerprint and (not candidate.local_path or not candidate.local_path.is_file() or fingerprint(candidate.local_path)!=candidate.fingerprint):
                raise ValueError('用于标签核验的候选已变化或被清理，请重新获取后保存')
        if fingerprint(picture.path) != picture.fingerprint:
            raise ValueError("图片在标签保存前已变化，请重新扫描")
        if path.exists() and (path.is_symlink() or not path.stat().st_mode & stat.S_IWRITE):
            raise ValueError("标签 TXT 为只读或链接文件，已保留原文件")
        before = fingerprint(path) if path.is_file() else None
        existing = read_lines(path)
        added, removed = self.edits(picture.path)
        automatic = unique_lines(tag.text for tag in result.tags)
        edits = None
        if manual_lines is not None:
            lines = unique_lines(manual_lines)
            edits = (unique_lines(added + [line for line in lines if line not in automatic]),
                     unique_lines([line for line in removed if line not in lines] + [line for line in automatic + existing if line not in lines]))
        else:
            old_lines = read_lines(sidecar(inherited)) if inherited and inherited != picture.path else []
            lines = unique_lines(line for line in existing + old_lines + automatic + added if line not in removed)
        original_tags = {tag.text: tag for tag in result.tags}
        saved = replace(result, tags=[original_tags.get(line, tag_from_text(line)) for line in lines], manual=manual_lines is not None or result.manual)
        operation = uuid.uuid4().hex
        folder = self.root / BACKUP_DIR / "tags" / operation
        folder.mkdir(parents=True)
        staged = folder / "pending.txt"
        staged.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        data = {"result": asdict(saved), "before": before, "after": fingerprint(staged), "staged": str(staged),
                "backup": str(folder / "previous.txt"), "batch": batch, "edits": edits}
        self.connection.execute("INSERT INTO tag_writes VALUES (?,?,?)", (operation, encode(data), "prepared"))
        self.connection.commit()
        if hook:
            hook("prepared")
        try:
            if (fingerprint(path) if path.is_file() else None) != before or fingerprint(picture.path) != picture.fingerprint:
                raise ValueError("图片或标签 TXT 在保存过程中被修改，已保留原文件")
            if before is not None:
                shutil.copyfile(path, data["backup"])
                if fingerprint(Path(data["backup"])) != before:
                    raise ValueError("标签备份校验失败")
            if inherited and inherited != picture.path and sidecar(inherited).is_file():
                shutil.copyfile(sidecar(inherited), folder / "original-path.txt")
            if hook:
                hook("backed_up")
            if (fingerprint(path) if path.is_file() else None) != before or fingerprint(picture.path) != picture.fingerprint:
                raise ValueError("图片或标签 TXT 在提交前被修改，已保留原文件")
            os.replace(staged, path)
            if hook:
                hook("installed")
            return self._finish_write(operation, data)
        except Exception:
            # An installed file is reconciled at startup; an uninstalled failed write is never retried blindly.
            if path.is_file() and fingerprint(path) == data["after"]:
                return self._finish_write(operation, data)
            self.connection.execute("UPDATE tag_writes SET state='aborted' WHERE id=?", (operation,))
            self.connection.commit()
            staged.unlink(missing_ok=True)
            raise

    def recover_tags(self):
        conflicts = []
        for operation, raw in self.connection.execute("SELECT id,data FROM tag_writes WHERE state='prepared'").fetchall():
            data = json.loads(raw)
            result = decode_result(data["result"])
            path, staged = sidecar(result.picture.path), Path(data["staged"])
            actual = fingerprint(path) if path.is_file() else None
            image_ok = result.picture.path.is_file() and fingerprint(result.picture.path) == result.picture.fingerprint and not path.is_symlink()
            if actual == data["after"] and image_ok:
                self._finish_write(operation, data)
            elif actual == data["before"] and image_ok and staged.is_file() and fingerprint(staged) == data["after"]:
                if actual is not None:
                    shutil.copyfile(path, data["backup"])
                os.replace(staged, path)
                self._finish_write(operation, data)
            else:
                conflicts.append(str(path))
                self.connection.execute("UPDATE tag_writes SET state='conflict' WHERE id=?", (operation,))
                self.record(replace(result, status="待人工", reason="中断标签写入出现外部文件变化，已保留所有文件"), data.get("batch"))
                continue
            staged.unlink(missing_ok=True)
        self.connection.commit()
        return conflicts

    def export_tags(self, batch):
        folder = self.root / BACKUP_DIR / "reports"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"{batch}-tags.csv"
        with path.open("w", encoding="utf-8-sig", newline="") as output:
            writer = csv.writer(output)
            writer.writerow(["图片", "标签状态", "原因", "来源", "相似度", "核验方式", "标签", "TXT", "溯源服务"])
            for item in self.tag_items(batch):
                writer.writerow([str(item.picture.path), item.status, item.reason, item.source_url, item.similarity,
                                 "人工确认" if item.manual else "自动核验", " | ".join(t.text for t in item.tags), str(sidecar(item.picture.path)), item.search_engine])
        return path
