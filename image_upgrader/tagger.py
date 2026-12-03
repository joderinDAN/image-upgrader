from __future__ import annotations

import errno
from collections import Counter
from dataclasses import asdict, replace

from .batch import BatchHalt, BatchRunner, qualified_sources, safe_reason
from .batch_store import candidate_from
from .core import BACKUP_DIR, fingerprint, inspect_picture
from .matching import assess
from .sources import DanbooruTemporarilyUnavailable, metadata_cache_key, platform_for
from .tag_store import TAG_PENDING, TagStore
from .tags import TAG_SOURCE_PRIORITY, SourceMetadata, Tag, TagOptions, TagResult
from .retry import RetrySpec


def collect_candidates(store, picture, sources, sessions, control, notify, *, existing=(), retry_urls=()):
    saved = store.cache_get(picture.fingerprint, "candidates") or {}
    candidates, done = [], set(saved.get("done", [])) - set(retry_urls)
    errors = [error for error in saved.get("errors", []) if error.split('：', 1)[0] not in retry_urls]
    retry = getattr(store,'retry_spec',None)
    if isinstance(retry,RetrySpec):
        retried=[error for error in errors if retry.matches(error)]
        done.difference_update(error.split('：',1)[0] for error in retried)
        errors=[error for error in errors if error not in retried]
    for raw in saved.get("candidates", []):
        candidate = candidate_from(raw)
        if candidate.local_path and candidate.local_path.is_file():
            info = inspect_picture(candidate.local_path)
            if candidate.fingerprint and candidate.fingerprint!=info.fingerprint:
                done.discard(candidate.source_url)
                continue
            candidates.append(replace(candidate, width=info.width, height=info.height, format=info.format, managed=True,fingerprint=info.fingerprint))
        else:
            done.discard(candidate.source_url)
    paths = {(candidate.source_url, candidate.local_path) for candidate in candidates}
    for candidate in existing:
        if (candidate.source_url, candidate.local_path) not in paths:
            candidates.append(candidate)
    done.update(candidate.source_url for candidate in candidates)
    folder = store.root / BACKUP_DIR / "cache" / picture.fingerprint
    folder.mkdir(parents=True, exist_ok=True)
    for url, similarity in sources:
        control.check()
        if url in done:
            continue
        notify("获取标签候选：" + url)
        try:
            from contextlib import nullcontext
            with store.metrics.measure('download') if store.metrics else nullcontext():
                fetched=sessions.fetch(url,picture,folder=folder,retry=True)
            candidates.extend(replace(c,similarity=similarity,managed=True) for c in fetched)
            if getattr(store,'pipeline',None):
                for candidate in fetched:
                    store.pipeline.prefetch(candidate.local_path)
        except BatchHalt:
            raise
        except DanbooruTemporarilyUnavailable as exc:
            errors.append(f"{url}：{safe_reason(exc)}")
            continue
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise BatchHalt("paused", "磁盘空间不足，请清理后继续") from exc
            errors.append(f"{url}：{safe_reason(exc)}")
        except Exception as exc:
            errors.append(f"{url}：{safe_reason(exc)}")
        done.add(url)
        store.cache_put(picture.fingerprint, "candidates", {"candidates": candidates, "done": list(done), "errors": errors})
    return candidates, errors


def evaluate_tags(store, reference, current, candidates, sessions, control, source_results=None):
    compare=getattr(store,'assessor',None) or assess
    supported = [c for c in candidates if c.platform in TAG_SOURCE_PRIORITY and c.similarity >= 80
                 and c.local_path and c.local_path.is_file()]
    result = TagResult(current, "待人工", "没有相似度达标且可核验的标签来源", candidates=list(supported), source_results=list(source_results or []),
                       search_engine=(source_results or [{}])[0].get("engine", "SauceNAO"))
    if not supported:
        return result
    evidence, matched, groups = [], [], []
    for index, candidate in enumerate(supported):
        control.check()
        evidence.append(asdict(compare(reference.path, candidate.local_path)))
        if evidence[-1]["matched"]:
            matched.append(index)
    result.evidence = evidence
    for index in matched:
        for group in groups:
            if compare(supported[group[0]].local_path, supported[index].local_path, group=True).matched:
                group.append(index)
                break
        else:
            groups.append([index])
    if len(groups) != 1:
        result.reason = "标签来源画面未匹配" if not groups else "标签来源存在多个不同画面组，请人工确认"
        return result
    matched.sort(key=lambda index: TAG_SOURCE_PRIORITY[supported[index].platform])
    urls = list(dict.fromkeys(supported[i].source_url for i in matched))
    failures = []
    for url in urls:
        control.check()
        try:
            key = metadata_cache_key(url)
            cached = store.cache_get(key, "tags")
            if cached:
                metadata = SourceMetadata(**{**cached, "tags": [Tag(**tag) for tag in cached["tags"]]})
            else:
                metadata = sessions.metadata(url)
                store.cache_put(key, "tags", asdict(metadata))
            if not metadata.tags:
                continue
            result.status, result.reason = "已核验", "画面核验通过；" + metadata.scope
            result.tags, result.platform, result.scope, result.source_url = list(metadata.tags), metadata.platform, metadata.scope, url
            result.similarity = max(supported[i].similarity for i in matched if supported[i].source_url == url)
            return result
        except BatchHalt:
            raise
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise BatchHalt("paused", "磁盘空间不足") from exc
            failures.append(safe_reason(exc))
        except Exception as exc:
            failures.append(safe_reason(exc))
    result.status = "失败" if failures else "无可用标签"
    result.reason = "；".join(failures) if failures else "已核验来源没有可用标签"
    return result


class TagRunner(BatchRunner):
    def __init__(self, *args, pictures=None, refresh=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.options = TagOptions()
        self.requested_pictures, self.refresh = pictures, refresh
        self._refreshed_urls = set()

    def stage(self, picture, status, **kwargs):
        result = TagResult(picture, status if status in ("额度暂停", "访问暂停") else "处理中", kwargs.get("reason", ""),
                           search_engine=getattr(self, "query_engine", "SauceNAO"))
        self.store.record(result, self.batch_id)
        self.emit({"kind": "tag_item", "item": result})
        return result

    def _process_tag(self, picture, sessions):
        if fingerprint(picture.path) != picture.fingerprint:
            raise ValueError("图片在扫描后发生变化，请重新扫描")
        self.pipeline.prefetch(picture.path)
        self.stage(picture, "处理中")
        outcome = self._query(picture)
        if outcome.status == "error":
            return TagResult(picture, "失败", outcome.message)
        if not outcome.results:
            return TagResult(picture, "无可用标签", "没有找到来源")
        sources = [(url, similarity) for url, similarity in qualified_sources(outcome.results)
                   if platform_for(url) in TAG_SOURCE_PRIORITY]
        if not sources:
            return TagResult(picture, "待人工", "没有≥80%的 Danbooru/Gelbooru 标签来源", source_results=[asdict(r) for r in outcome.results])
        if self.refresh or self.retry and not isinstance(self.retry,RetrySpec):
            for url, _ in sources:
                if url not in self._refreshed_urls:
                    self.store.invalidate_cache(metadata_cache_key(url), 'tags')
                    self._refreshed_urls.add(url)
            self.store.connection.commit()
        candidates, errors = collect_candidates(self.store, picture, sources, sessions, self.control, self.notify)
        if not candidates:
            return TagResult(picture, "失败", "；".join(errors) or "候选图片无法访问", source_results=[asdict(r) for r in outcome.results])
        with self.metrics.measure('comparison'):
            result = evaluate_tags(self.store, picture, picture, candidates, sessions, self.control, [asdict(r) for r in outcome.results])
        self.store.record(result, self.batch_id)
        self.control.check()
        if result.status == "已核验":
            with self.metrics.measure('tag_write'):
                result = self.store.write_tags(result, self.batch_id)
        return result

    def run(self):
        self.store = TagStore(self.root)
        self.setup_efficiency('tag')
        self.store.assessor,self.store.pipeline,self.store.retry_spec=self.pipeline.assess,self.pipeline,self.retry
        status, reason, report = "completed", "", ""
        try:
            if self.store.recover() or self.store.recover_tags():
                raise BatchHalt("paused", "发现中断操作冲突，请人工核对保留的文件")
            scanned = []
            if not self.batch_id:
                for picture in self.selected_scan():
                    if self.scoped and self.requested_pictures is not None:
                        accepted=True
                    else:
                        accepted=(picture.path in self.store.retry_paths(self.retry,'tag') if isinstance(self.retry,RetrySpec)
                                  else self.refresh or self.store.needs_tags(picture,self.retry))
                    if accepted:
                        scanned.append(picture)
                    self.emit({"kind": "scan", "count": len(scanned)})
                self.control.check()
                self.batch_id = self.store.create_tag_batch(scanned)
            self.control.check()
            if self.refresh or self.retry and not isinstance(self.retry,RetrySpec):
                for picture in scanned:
                    for kind in ('query','candidates'):
                        self.store.invalidate_cache(picture.fingerprint,kind)
            self.store.tag_batch_status(self.batch_id, "running")
            items = self.store.tag_items(self.batch_id)
            self.emit({"kind": "tag_queue", "items": items, "batch_id": self.batch_id, "scoped": self.scoped})
            pending = [item for item in items if item.status in TAG_PENDING]
            if pending:
                with self.source_factory(self.profiles, wait=self.measured_wait) as sessions:
                    sessions.candidate_ready=self.pipeline.prefetch
                    for item in pending:
                        self.control.check()
                        try:
                            if str(item.picture.path) in self.invalid_pictures:
                                result=TagResult(item.picture,'失败',self.invalid_pictures[str(item.picture.path)])
                            else:
                                result = self._process_tag(item.picture, sessions)
                            result.search_engine = getattr(self, "query_engine", "SauceNAO")
                        except BatchHalt:
                            raise
                        except OSError as exc:
                            if exc.errno == errno.ENOSPC:
                                raise BatchHalt("paused", "磁盘空间不足") from exc
                            result = replace(self.store.result(item.picture.path) or item, status="失败", reason=safe_reason(exc))
                        except Exception as exc:
                            result = replace(self.store.result(item.picture.path) or item, status="失败", reason=safe_reason(exc))
                        self.store.record(result, self.batch_id)
                        self.emit({"kind": "tag_item", "item": result})
                        self.notify(f"{item.picture.path.name}：标签{result.status} {result.reason}")
                        self.checkpoint_metrics()
                        self.control.check()
        except BatchHalt as exc:
            status, reason = exc.status, exc.reason
        except Exception as exc:
            status, reason = "paused", safe_reason(exc)
        finally:
            try:
                if self.batch_id:
                    if status in ("completed", "stopped"):
                        report = str(self.store.export_tags(self.batch_id))
                    self.store.tag_batch_status(self.batch_id, status, report)
                counts = dict(Counter(item.status for item in self.store.tag_items(self.batch_id))) if self.batch_id else {}
                self.store.prune_cache()
                metrics,metrics_report=self.close_efficiency(report)
            finally:
                self.store.close()
        return {"batch_id": self.batch_id, "status": status, "reason": reason, "report": report, "counts": counts, "tag_mode": True,
                'metrics':metrics,'metrics_report':metrics_report}
