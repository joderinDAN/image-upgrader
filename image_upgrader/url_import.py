"""Import Danbooru/Gelbooru posts and their tags directly into local Hydrus."""
from __future__ import annotations

import re
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qs, urlparse

import httpx

from .booru import normalize_booru_url
from .core import FORMATS, download_candidate, inspect_picture, system_proxy
from .danbooru import DANBOORU_TIMEOUT, DanbooruClient, get_account as get_danbooru_account
from .gelbooru import gelbooru_post as fetch_gelbooru_post
from .hydrus import HydrusClient
from .tags import Tag, danbooru_metadata

USER_AGENT = "ImageUpgrader/0.2.1 (URL import)"
DANBOORU_URL = "https://danbooru.donmai.us"
DANBOORU_HOSTS = {"danbooru.donmai.us", "www.danbooru.donmai.us"}
STATIC_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}


@dataclass(frozen=True)
class PostRef:
    platform: str
    post_id: str
    canonical_url: str


@dataclass(frozen=True)
class FetchedPost:
    ref: PostRef
    tags: list[Tag]
    file_url: str
    path: Path
    image_name: str


@dataclass(frozen=True)
class ImportResult:
    url: str
    platform: str = ""
    post_id: str = ""
    image_name: str = ""
    tag_count: int = 0
    status: str = ""
    reason: str = ""
    fingerprint: str = ""


class ImportCancelled(Exception):
    pass


def split_urls(text):
    found = []
    for line in str(text).splitlines():
        found.extend(re.findall(r"https?://[^\s]+", line))
    return list(dict.fromkeys(found))


def parse_post_url(raw):
    value = raw.strip()
    parsed = urlparse(value)
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username or parsed.password):
        raise ValueError("网址无效或包含登录凭据")
    host = parsed.hostname.lower()
    if host in DANBOORU_HOSTS:
        match = re.search(r"/(?:posts|post/show)/(\d+)(?:/|$)", parsed.path)
        if not match:
            raise ValueError("请粘贴 Danbooru 具体作品网址（/posts/编号）")
        identifier = match.group(1)
        return PostRef("Danbooru", identifier, f"{DANBOORU_URL}/posts/{identifier}")
    canonical = normalize_booru_url(value, "Gelbooru")
    if not canonical:
        raise ValueError("仅支持 Danbooru /posts/编号 和 Gelbooru 作品页或 MD5 链接")
    query = parse_qs(urlparse(canonical).query)
    identifier = (query.get("id") or query.get("md5") or [""])[0]
    return PostRef("Gelbooru", identifier, canonical)


def _static_file_url(url):
    if not isinstance(url, str) or not url.startswith("https://"):
        raise ValueError("作品未提供可访问的 HTTPS 原图地址")
    if PurePosixPath(urlparse(url).path).suffix.lower() not in STATIC_EXTENSIONS:
        raise ValueError("作品不是支持的 JPEG、PNG 或 WebP 静态图片")
    return url


def _reason(exc):
    text = str(exc).split("Call log:", 1)[0].strip()
    text = re.sub(r"(?im)^.*(?:cookie|authorization|api_key|api-key|password)\s*[:=].*$",
                  "[敏感信息已隐藏]", text)
    return text or type(exc).__name__


def _public_danbooru_payload(identifier, wait):
    wait(0)
    with httpx.Client(timeout=DANBOORU_TIMEOUT, proxy=system_proxy(), follow_redirects=False,
                      headers={"User-Agent": USER_AGENT}) as client:
        response = client.get(f"{DANBOORU_URL}/posts/{identifier}.json")
    if response.status_code in (401, 403):
        raise ValueError("Danbooru 作品需要账号权限或被网站验证拦截；请在“设置 → Danbooru 账号”配置 API Key")
    if response.status_code == 429:
        raise ValueError("Danbooru 请求限流，请稍后重试")
    if response.status_code >= 500:
        raise ValueError(f"Danbooru 服务暂时不可用（HTTP {response.status_code}），请稍后重试")
    if response.status_code != 200:
        raise ValueError(f"Danbooru 请求失败（HTTP {response.status_code}）")
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("Danbooru 返回验证页而非作品数据；请配置账号或在普通浏览器确认作品权限") from None
    if not isinstance(payload, dict):
        raise ValueError("Danbooru 作品数据格式不正确")
    return payload


def danbooru_post(ref, folder, wait=time.sleep):
    account = get_danbooru_account()
    if account:
        client = DanbooruClient(account, wait)
        try:
            payload = client.post(ref.post_id)
            candidate = client.fetch(ref.post_id, ref.canonical_url, Path(folder))[0]
        finally:
            client.close()
    else:
        payload = _public_danbooru_payload(ref.post_id, wait)
        file_url = _static_file_url(payload.get("file_url"))
        if str(payload.get("file_ext") or "").lower() not in ("jpg", "jpeg", "png", "webp"):
            raise ValueError("Danbooru 作品不是支持的静态图片")
        candidate = download_candidate(file_url, ref.canonical_url, "Danbooru", Path(folder),
                                       headers={"User-Agent": USER_AGENT, "Referer": ref.canonical_url},
                                       timeout=30)
    if not candidate.local_path:
        raise ValueError("Danbooru 原图未下载成功")
    metadata = danbooru_metadata(ref.canonical_url, payload)
    characters = (payload.get("tag_string_character") or "").split()
    name = characters[0] if characters else f"#{ref.post_id}"
    return FetchedPost(ref, metadata.tags, str(payload.get("file_url") or ""), candidate.local_path, name)


def gelbooru_fetch(ref, folder):
    post = fetch_gelbooru_post(ref.canonical_url)
    candidate = download_candidate(post.file_url, post.url, "Gelbooru", Path(folder),
                                   headers={"User-Agent": USER_AGENT, "Referer": post.url}, timeout=30)
    if not candidate.local_path:
        raise ValueError("Gelbooru 原图未下载成功")
    post_id = str(post.post.get("id"))
    actual = PostRef("Gelbooru", post_id, post.url)
    return FetchedPost(actual, post.tags, post.file_url, candidate.local_path, f"#{post_id}")


def fetch_post(ref, folder, wait=time.sleep):
    if ref.platform == "Danbooru":
        return danbooru_post(ref, folder, wait)
    if ref.platform == "Gelbooru":
        return gelbooru_fetch(ref, folder)
    raise ValueError("仅支持 Danbooru 和 Gelbooru 作品网址")


def _import_one(url, fetcher, client, wait):
    ref = None
    try:
        ref = parse_post_url(url)
    except ValueError as exc:
        return ImportResult(url, status="无效网址", reason=str(exc))
    try:
        with tempfile.TemporaryDirectory(prefix="image-upgrader-url-") as folder:
            fetched = fetcher(ref, Path(folder), wait)
            info = inspect_picture(fetched.path)
            suffix = FORMATS.get(info.format)
            path = fetched.path
            if suffix:
                target = path.with_suffix(suffix)
                if target != path:
                    path.rename(target)
                    path = target
            import_status = client.import_file(path, info.fingerprint)
            tags = list(dict.fromkeys(tag.text for tag in fetched.tags if tag.text.strip()))
            warnings = []
            if tags:
                try:
                    client.add_tags(info.fingerprint, tags)
                except Exception as exc:
                    warnings.append("标签写入失败：" + _reason(exc))
                try:
                    client.update_workflow_tags(info.fingerprint, [], ["标签:未被标签", "标签:无来源"])
                except Exception:
                    pass
            try:
                client.associate_urls(info.fingerprint, [fetched.ref.canonical_url])
            except Exception as exc:
                warnings.append("来源网址写入失败：" + _reason(exc))
            if warnings:
                status = "部分完成"
            elif import_status == 2:
                status = "已存在，已追加标签" if tags else "已存在（无标准标签）"
            elif tags:
                status = "已导入"
            else:
                status = "已导入（无标准标签）"
            return ImportResult(url, fetched.ref.platform, fetched.ref.post_id, fetched.image_name,
                                len(tags), status, "；".join(warnings), info.fingerprint)
    except ImportCancelled:
        return ImportResult(url, ref.platform if ref else "", ref.post_id if ref else "",
                            status="已停止", reason="用户停止导入")
    except Exception as exc:
        return ImportResult(url, ref.platform if ref else "", ref.post_id if ref else "",
                            status="失败", reason=_reason(exc))


def import_urls(urls, settings, key, *, stop=None, progress=None, on_result=None,
                fetcher=None, client_factory=HydrusClient, interval=1.0):
    progress = progress or (lambda message: None)
    on_result = on_result or (lambda result: None)
    stop_event = stop or threading.Event()
    fetcher = fetcher or fetch_post
    results = []

    def emit(result):
        results.append(result)
        on_result(result)

    def wait(seconds):
        if stop_event.wait(seconds):
            raise ImportCancelled

    try:
        settings.validate()
        client = client_factory(settings, key)
    except Exception as exc:
        reason = _reason(exc)
        for url in urls:
            emit(ImportResult(url, status="失败", reason="Hydrus 配置无效：" + reason))
        return results
    try:
        try:
            client.verify_target()
        except Exception as exc:
            reason = _reason(exc)
            for url in urls:
                emit(ImportResult(url, status="失败", reason="Hydrus 连接/权限不可用：" + reason))
            return results
        total = len(urls)
        for index, url in enumerate(urls, 1):
            if stop_event.is_set():
                break
            progress(f"正在导入 {index}/{total}：{url}")
            emit(_import_one(url, fetcher, client, wait))
            if index < total:
                try:
                    wait(interval)
                except ImportCancelled:
                    break
    finally:
        try:
            client.close()
        except Exception:
            pass
    return results
