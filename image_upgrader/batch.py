from __future__ import annotations

import errno
import re
import time
from collections import Counter
from contextlib import ExitStack
from dataclasses import asdict, dataclass, fields, replace
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urlparse

from .batch_store import BatchItemResult, BatchStore, PENDING_STATUSES, candidate_from, encode
from .core import BACKUP_DIR, EXTENSIONS, Picture, fingerprint, inspect_picture
from .folder_progress import scan_with_progress
from .matching import choose_candidate
from .saucenao import SearchOutcome
from .sources import DanbooruTemporarilyUnavailable, SearchResult, SourceSessionManager, platform_for, source_priority
from .search_router import with_iqdb
from .booru import BOORU_SITES, normalize_booru_url
from .iqdb import PARSER_REVISION
from .efficiency import Metrics, export_metrics
from .local_pipeline import LocalPipeline
from .retry import RetrySpec
from .scope import IMAGE_DONE, SCOPED_TAG_WORK


@dataclass(frozen=True)
class BatchOptions:
    similarity: float = 80.0
    query_interval: float = 8.0
    write_tags: bool = False
    local_pipeline: bool = True


def options_from_stored(stored):
    """Ignore fields written by a newer version so an older build can resume."""
    allowed = {field.name for field in fields(BatchOptions)}
    return BatchOptions(**{key: value for key, value in stored.items() if key in allowed})


class BatchHalt(Exception):
    def __init__(self, status, reason):
        self.status, self.reason = status, reason
        super().__init__(reason)


class BatchControl:
    def __init__(self):
        self.event = Event()
        self.action = "paused"

    def request(self, action="paused"):
        self.action = action
        self.event.set()

    def check(self):
        if self.event.is_set():
            raise BatchHalt(self.action, "用户暂停" if self.action == "paused" else "用户停止")

    def wait(self, seconds):
        self.check()
        if seconds > 0:
            self.event.wait(seconds)
        self.check()


def canonical_url(url: str) -> str:
    parsed = urlparse(url)
    platform = platform_for(url)
    if platform in BOORU_SITES:
        return normalize_booru_url(url, platform) or url
    if platform == "Pixiv":
        match = re.search(r"/artworks/(\d+)", parsed.path)
        identifier = match.group(1) if match else (parse_qs(parsed.query).get("illust_id") or [""])[0]
        if identifier.isdigit():
            return f"https://www.pixiv.net/artworks/{identifier}"
    if platform == "Danbooru":
        match = re.search(r"/(?:posts|post/show)/(\d+)", parsed.path)
        if match:
            return f"https://danbooru.donmai.us/posts/{match.group(1)}"
    if platform == "X":
        match = re.search(r"/status/(\d+)", parsed.path)
        if match:
            return f"https://x.com/i/status/{match.group(1)}"
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}" if platform != "其他" else url


def qualified_sources(results, threshold=80):
    sources = {}
    for result in results[:5]:
        if result.similarity < threshold:
            continue
        for raw in result.urls or (result.url,):
            platform = platform_for(raw)
            if platform == "其他" or platform in BOORU_SITES and not normalize_booru_url(raw, platform):
                continue
            url = canonical_url(raw)
            sources[url] = max(sources.get(url, 0), result.similarity)
    return sorted(sources.items(), key=lambda item: source_priority(platform_for(item[0]), item[1]))


def safe_reason(exc):
    return re.sub(r"(?im)^.*(?:cookie|authorization|api_key|password)\s*[:=].*$", "[敏感信息已隐藏]",
                  str(exc).split("Call log:", 1)[0].strip())


class BatchRunner:
    def __init__(self, root, pool, profiles, control=None, options=None, batch_id=None,
                 retry=False, emit=None, notify=None, source_factory=SourceSessionManager, pictures=None,
                 scoped=False):
        self.root, self.pool, self.profiles = Path(root).resolve(), with_iqdb(pool), profiles
        self.control = control or BatchControl()
        self.options = options or BatchOptions()
        self.batch_id, self.retry = batch_id, retry
        self.emit, self.notify = emit or (lambda data: None), notify or (lambda message: None)
        self.source_factory = source_factory
        self.requested_pictures = pictures
        self.scoped = scoped
        self.metrics = Metrics()
        self.invalid_pictures={}

    def setup_efficiency(self, mode):
        self.metric_mode = mode
        self.metrics = Metrics(self.store.metrics_get(self.batch_id,mode) if self.batch_id else None)
        self.store.connect_shared(self.profiles,self.metrics)
        self.pipeline = LocalPipeline(self.metrics,getattr(self.options,'local_pipeline',True))

    def measured_wait(self, seconds):
        with self.metrics.measure('service_wait'):
            self.control.wait(seconds)

    def checkpoint_metrics(self):
        snapshot=self.metrics.snapshot()
        if self.batch_id:
            self.store.metrics_save(self.batch_id,self.metric_mode,snapshot)
        self.emit({'kind':'metrics','metrics':snapshot})
        return snapshot

    def close_efficiency(self, report):
        self.pipeline.close()
        data=self.checkpoint_metrics()
        extra=export_metrics(report,data) if report else ''
        if self.store.shared:
            try:
                self.store.shared.prune()
            except OSError:
                pass
        return data,extra

    def selected_scan(self):
        if self.requested_pictures is None:
            def on_skip(path, reason):
                if path.suffix.lower() in EXTENSIONS and reason != "隐藏或链接文件":
                    self.notify(f"扫描跳过：{path}；{reason}")
            yield from scan_with_progress(self.store, on_skip, self.control.event.is_set, self.notify)
        else:
            for value in self.requested_pictures:
                self.control.check()
                path=value.path if hasattr(value,'path') else Path(value)
                if path.resolve().is_relative_to(self.root) and path.is_file() and not path.is_symlink():
                    try:
                        yield inspect_picture(path)
                    except (OSError,ValueError) as exc:
                        self.invalid_pictures[str(path)]='图片文件无法解码，请检查复制是否完成：'+safe_reason(exc)
                        yield Picture(path,0,0,'',fingerprint(path))

    def stage(self, picture, status, **kwargs):
        kwargs.setdefault("search_engine", getattr(self, "query_engine", "SauceNAO"))
        if self.options.write_tags:
            kwargs.setdefault("tag_result", {"status": "未处理"})
        item = BatchItemResult(picture, status, **kwargs)
        self.store.write_result(self.batch_id, item)
        self.emit({"kind": "item", "item": item})
        return item

    def _query(self, picture):
        cached = self.store.cache_get(picture.fingerprint, "query",measure=False)
        if cached and cached.get("engine") == "IQDB" and cached.get("iqdb_parser_revision") != PARSER_REVISION:
            self.notify("旧版 IQDB 查询缓存需要更新，重新查询以补全作品链接")
            cached = None
        if cached:
            self.metrics.add('query_'+self.store.last_cache_level+'_hit',count=1)
            self.query_engine = cached.get("engine", "SauceNAO")
            return SearchOutcome([SearchResult(**result) for result in cached["results"]], cached["message"], cached["status"], self.query_engine)
        while True:
            self.control.check()
            verification=[None]
            def query_progress(message):
                if '上传请求遇到网站验证' in message and verification[0] is None:
                    verification[0]=time.monotonic()
                self.notify(message)
            try:
                with self.metrics.measure('query'):
                    self.metrics.add('query_request',count=1)
                    outcome = self.pool.search(picture.path, minimum=self.options.similarity, progress=query_progress,
                                               interval=self.options.query_interval, wait=self.measured_wait)
            finally:
                if verification[0] is not None:
                    self.metrics.add('verification_wait',time.monotonic()-verification[0],1)
            self.query_engine = outcome.engine
            if outcome.status == "blocked":
                self.stage(picture, "访问暂停", reason=outcome.message)
                raise BatchHalt("paused", outcome.message)
            if outcome.status == "limited" or outcome.status == "error" and self.pool.availability()[0] == "invalid":
                kind, seconds = self.pool.availability()
                if kind != "short":
                    self.stage(picture, "额度暂停", reason=outcome.message)
                    raise BatchHalt("paused", outcome.message)
                self.notify(f"{outcome.engine} 短期冷却，约 {int(seconds) + 1} 秒后继续；可暂停或停止")
                self.control.wait(seconds + .1)
                continue
            if outcome.status in ("results", "not_found"):
                value = asdict(outcome)
                if outcome.engine == "IQDB":
                    value["iqdb_parser_revision"] = PARSER_REVISION
                self.store.cache_put(picture.fingerprint, "query", value)
            return outcome

    def _process(self, picture, sessions):
        result = self._process_image(picture, sessions)
        result.search_engine = getattr(self, "query_engine", "SauceNAO")
        if self.options.write_tags:
            result.tag_result = {"status": "未处理"}
            self.store.write_result(self.batch_id, result)
            return self._finish_tags(result, sessions)
        return result

    def _finish_tags(self, result, sessions):
        from .tag_store import TagStore
        from .tags import TAG_SOURCE_PRIORITY, TagResult
        from .tagger import collect_candidates, evaluate_tags
        current = (replace(result.picture, path=Path(result.current_path), width=result.selected.width, height=result.selected.height,
                           format=result.selected.format, fingerprint=result.after_fingerprint) if result.status == "已替换" else result.picture)
        reference = replace(result.picture, path=Path(result.backup)) if result.status == "已替换" else result.picture
        tags = TagStore(self.root)
        tags.connect_shared(self.profiles,self.metrics)
        tags.assessor = self.pipeline.assess
        tags.pipeline = self.pipeline
        try:
            self.control.check()
            if fingerprint(reference.path) != reference.fingerprint:
                raise ValueError("用于标签核验的本地图或备份已变化，请重新核对")
            tags.link_paths(result.picture.path, current.path)
            if not result.source_results:
                cached=self.store.cache_get(reference.fingerprint,'query')
                if cached:
                    result.source_results=list(cached['results'])
            candidates = [candidate for candidate in result.candidates if candidate.local_path and candidate.local_path.is_file()]
            covered = {candidate.source_url for candidate in candidates}
            failed_urls = {error.partition('：')[0] for error in result.source_errors}
            missing = [(url, score) for url, score in qualified_sources([SearchResult(**v) for v in result.source_results])
                       if platform_for(url) in TAG_SOURCE_PRIORITY and url not in covered
                       and (url not in failed_urls or platform_for(url) == "Gelbooru")]
            errors = []
            if missing:
                candidates, errors = collect_candidates(tags, reference, missing, sessions, self.control, self.notify,
                                                        existing=candidates,
                                                        retry_urls={url for url, _ in missing if platform_for(url) == "Gelbooru"})
            proposed = evaluate_tags(tags, reference, current, candidates, sessions, self.control, result.source_results)
            if proposed.status != "已核验" and errors:
                proposed.reason += "；" + "；".join(dict.fromkeys(errors))
            if result.status == "未找到来源" and not result.source_results:
                proposed = replace(proposed, status="无可用标签", reason="没有找到来源")
            tags.record(proposed, self.batch_id)
            self.control.check()
            if proposed.status == "已核验":
                proposed = tags.write_tags(proposed, self.batch_id, inherited=result.picture.path)
        except BatchHalt:
            raise
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                raise BatchHalt("paused", "磁盘空间不足，图片结果已保存，标签待续跑") from exc
            proposed = replace(tags.result(current.path) or TagResult(current), picture=current, search_engine=result.search_engine, status="失败", reason=safe_reason(exc))
            tags.record(proposed, self.batch_id)
        except Exception as exc:
            proposed = tags.result(current.path) or TagResult(current)
            proposed = replace(proposed, picture=current, search_engine=result.search_engine, status="失败", reason=safe_reason(exc))
            tags.record(proposed, self.batch_id)
        finally:
            tags.close()
        result.tag_result = asdict(proposed)
        self.emit({"kind": "tag_item", "item": proposed, "combined": True})
        return result

    def _process_image(self, picture, sessions):
        if fingerprint(picture.path) != picture.fingerprint:
            raise ValueError("原文件在扫描后发生变化，请重新扫描后人工核对")
        if not self.retry and not self.options.write_tags and self.store.shared:
            observation=self.store.shared.get(picture.fingerprint,'observation')
            if observation:
                self.metrics.add('state_shared_hit',count=1)
                return BatchItemResult(picture,observation['status'],observation['reason']+'；按完整内容指纹复用跨目录结论')
        self.pipeline.prefetch(picture.path)
        self.stage(picture, "搜索中")
        outcome = self._query(picture)
        self.control.check()
        if outcome.status == "error":
            return BatchItemResult(picture, "查询失败", outcome.message)
        if not outcome.results:
            return BatchItemResult(picture, "未找到来源", outcome.message)
        source_results = [asdict(result) for result in outcome.results]
        sources = qualified_sources(outcome.results, self.options.similarity)
        if not sources:
            reason = (f"前5条来源最高相似度 {max(r.similarity for r in outcome.results):g}%，低于{self.options.similarity:g}%"
                      if not any(r.similarity >= self.options.similarity for r in outcome.results[:5])
                      else "达标来源暂不支持自动取图，可打开作品另存原图后导入")
            return BatchItemResult(picture, "待人工", reason, source_results=source_results)
        saved = self.store.cache_get(picture.fingerprint, "candidates") or {}
        candidates, done = [], set(saved.get("done", []))
        errors = list(saved.get("errors", []))
        if isinstance(self.retry,RetrySpec):
            retried=[error for error in errors if self.retry.matches(error)]
            done.difference_update(error.split('：',1)[0] for error in retried)
            errors=[error for error in errors if error not in retried]
        for value in saved.get("candidates", []):
            candidate = candidate_from(value)
            if candidate.local_path and candidate.local_path.is_file():
                info = inspect_picture(candidate.local_path)
                if candidate.fingerprint and candidate.fingerprint!=info.fingerprint:
                    done.discard(candidate.source_url)
                    continue
                candidates.append(replace(candidate, width=info.width, height=info.height, format=info.format, managed=True,fingerprint=info.fingerprint))
            else:
                done.discard(candidate.source_url)
        folder = self.root / BACKUP_DIR / "cache" / picture.fingerprint
        folder.mkdir(parents=True, exist_ok=True)
        for url, similarity in sources:
            self.control.check()
            if url in done:
                continue
            self.stage(picture, "获取候选", candidates=candidates, source_url=url, similarity=similarity, source_results=source_results)
            self.notify(f"获取候选：{picture.path.name} | {url}")
            try:
                with self.metrics.measure('download'):
                    fetched = sessions.fetch(url, picture, folder=folder, retry=True)
                candidates.extend(replace(candidate, similarity=similarity, managed=True) for candidate in fetched)
                for candidate in fetched:
                    self.pipeline.prefetch(candidate.local_path)
            except BatchHalt:
                raise
            except DanbooruTemporarilyUnavailable as exc:
                message = f"{url}：{safe_reason(exc)}"
                errors.append(message)
                self.notify("来源访问问题：" + message)
                continue
            except OSError as exc:
                if exc.errno == errno.ENOSPC:
                    raise BatchHalt("paused", "磁盘空间不足，请清理后继续") from exc
                errors.append(f"{url}：{safe_reason(exc)}")
            except Exception as exc:
                errors.append(f"{url}：{safe_reason(exc)}")
            if errors and errors[-1].startswith(url + "："):
                self.notify("来源访问问题：" + errors[-1])
            done.add(url)
            self.store.cache_put(picture.fingerprint, "candidates", {"candidates": candidates, "done": list(done), "errors": errors})
            self.stage(picture, "获取候选", candidates=candidates, source_results=source_results)
        self.control.check()
        if not candidates:
            return BatchItemResult(picture, "无法访问", "；".join(errors) or "没有可下载图片", source_results=source_results, source_errors=errors)
        self.stage(picture, "比较中", candidates=candidates, source_results=source_results)
        with self.metrics.measure('comparison'):
            selected, status, reason, evidence = choose_candidate(picture, candidates,assessor=self.pipeline.assess)
        self.control.check()
        if selected:
            self.stage(picture, "替换中", candidates=candidates, selected=selected, evidence=evidence,
                       source_url=selected.source_url, similarity=selected.similarity, source_results=source_results, source_errors=errors)
            self.control.check()
            try:
                with self.metrics.measure('replacement'):
                    item = self.store.replace_safely(self.batch_id, picture, selected)
            except FileExistsError as exc:
                return BatchItemResult(picture, "名称冲突", safe_reason(exc) + "；已保留原图，请核对同名文件后重试失败项",
                                       candidates=candidates, selected=selected, evidence=evidence,
                                       source_results=source_results, source_errors=errors,
                                       source_url=selected.source_url, similarity=selected.similarity)
            item.evidence, item.source_results, item.source_errors = evidence, source_results, errors
            item.candidates = candidates
            return item
        return BatchItemResult(picture, status, reason, candidates=candidates, evidence=evidence, source_results=source_results, source_errors=errors)

    def run(self):
        self.store = BatchStore(self.root)
        self.setup_efficiency('image')
        status, reason = "completed", ""
        report = ""
        try:
            conflicts = self.store.recover()
            from .tag_store import TagStore
            tag_store = TagStore(self.root)
            try:
                conflicts += tag_store.recover_tags()
            finally:
                tag_store.close()
            if conflicts:
                raise RuntimeError("有中断替换需要人工核对，保留原图和备份：" + "；".join(conflicts))
            if self.batch_id:
                self.options = options_from_stored(self.store.batch_options(self.batch_id))
                if self.options.similarity == 90:
                    self.options = replace(self.options, similarity=80)
                    self.store.connection.execute("UPDATE batches SET options=? WHERE id=?", (encode(self.options), self.batch_id))
                    self.store.connection.commit()
                # Continue the persisted queue. Discovering new paths is an explicit rescan action.
                self.control.check()
            else:
                pictures,carry = [],[]
                for picture in self.selected_scan():
                    previous=self.store.result_for(picture)
                    if self.scoped:
                        # The window already selected this picture; decide which
                        # dimension still needs work without re-scanning the folder.
                        if self.options.write_tags and previous and previous.status in IMAGE_DONE:
                            if (previous.tag_result or {}).get('status','未处理') in SCOPED_TAG_WORK:
                                carry.append(previous)
                        elif previous and previous.status in IMAGE_DONE and not self.options.write_tags:
                            pass
                        elif not (self.options.write_tags and previous and previous.status in IMAGE_DONE):
                            pictures.append(picture)
                        self.emit({"kind": "scan", "count": len(pictures)})
                        continue
                    accepted=(picture.path in self.store.retry_paths(self.retry) if isinstance(self.retry,RetrySpec)
                              else self.store.needs_processing(picture,self.retry))
                    if (not self.retry and self.options.write_tags and previous and previous.status not in PENDING_STATUSES
                            and (previous.tag_result or {}).get('status','未处理') in {'未处理','处理中','已核验','额度暂停','访问暂停'}):
                        accepted=True
                        carry.append(previous)
                    if accepted:
                        pictures.append(picture)
                    self.emit({"kind": "scan", "count": len(pictures)})
                self.control.check()
                if self.retry and not isinstance(self.retry,RetrySpec):
                    for fp in {picture.fingerprint for picture in pictures}:
                        for kind in ('query','candidates'):
                            self.store.invalidate_cache(fp,kind)
                self.batch_id = self.store.create_batch(self.options, pictures)
                for previous in carry:self.store.write_result(self.batch_id,previous)
            self.store.set_batch_status(self.batch_id, "running")
            items = self.store.items(self.batch_id)
            self.emit({"kind": "queue", "batch_id": self.batch_id, "items": items, "scoped": self.scoped})
            tag_work = SCOPED_TAG_WORK if self.scoped else {"未处理", "处理中", "额度暂停", "访问暂停", "已核验"}
            pending = [item for item in items if item.status in PENDING_STATUSES or self.options.write_tags
                       and (item.tag_result or {}).get("status", "未处理") in tag_work]
            with ExitStack() as stack:
                sessions = stack.enter_context(self.source_factory(self.profiles, wait=self.measured_wait)) if pending else None
                if sessions:
                    sessions.candidate_ready=self.pipeline.prefetch
                for item in pending:
                    self.control.check()
                    try:
                        if str(item.picture.path) in self.invalid_pictures:
                            result=BatchItemResult(item.picture,'处理失败',self.invalid_pictures[str(item.picture.path)])
                        else:
                            result = (self._finish_tags(item, sessions) if item.status not in PENDING_STATUSES
                                      else self._process(item.picture, sessions))
                    except BatchHalt:
                        raise
                    except OSError as exc:
                        if exc.errno == errno.ENOSPC:
                            raise BatchHalt("paused", "磁盘空间不足") from exc
                        result = BatchItemResult(item.picture, "处理失败", safe_reason(exc))
                    except Exception as exc:
                        result = BatchItemResult(item.picture, "处理失败", safe_reason(exc))
                    self.store.write_result(self.batch_id, result)
                    self.emit({"kind": "item", "item": result})
                    self.notify(f"{item.picture.path.name}：{result.status} {result.reason}")
                    self.checkpoint_metrics()
                    if self.store.recover():
                        raise BatchHalt("paused", "发现文件冲突，请人工核对中断替换")
                    self.control.check()
        except BatchHalt as exc:
            status, reason = exc.status, exc.reason
        except Exception as exc:
            status, reason = "paused", safe_reason(exc)
            self.notify(f"批处理已暂停：{reason}")
        finally:
            try:
                if self.batch_id:
                    if status in ("completed", "stopped"):
                        report = str(self.store.export_batch(self.batch_id))
                    self.store.set_batch_status(self.batch_id, status, report)
                    self.store.prune_cache()
                metrics,metrics_report=self.close_efficiency(report)
            finally:
                self.store.close()
        store = BatchStore(self.root)
        try:
            final_items = store.items(self.batch_id) if self.batch_id else []
            counts = dict(Counter(item.status for item in final_items))
            tag_counts = dict(Counter((item.tag_result or {}).get("status", "未处理") for item in final_items)) if self.options.write_tags else {}
        finally:
            store.close()
        return {"batch_id": self.batch_id, "status": status, "reason": reason, "counts": counts, "report": report, "tag_counts": tag_counts,
                'metrics':metrics,'metrics_report':metrics_report}
