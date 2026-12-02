from __future__ import annotations

import re
import json
import os
import tempfile
import time
import errno
import math
from dataclasses import dataclass
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs, urljoin, urlparse

import imagehash
import keyring
import httpx
from playwright.sync_api import Error as PlaywrightError, TimeoutError as PlaywrightTimeout, sync_playwright

from .image_io import normalized_image

from .core import Candidate, Picture, download_candidate, inspect_picture
from .danbooru import DANBOORU_TIMEOUT, DanbooruClient, get_account
from .gelbooru import gelbooru_metadata
from .native_login import BROWSERS, ensure_native_closed, native_channel, open_native_login
from .tags import TAG_SOURCE_PRIORITY, danbooru_metadata
from .booru import BOORU_SITES, normalize_booru_url

SERVICE = "image-upgrader-saucenao"
SITES = {
    "X": ("x.com", "twitter.com"),
    "Pixiv": ("pixiv.net",),
    "Bilibili": ("bilibili.com", "b23.tv"),
    "Danbooru": ("danbooru.donmai.us",),
    **BOORU_SITES,
}
LOGIN_URLS = {
    "X": "https://x.com/login",
    "Pixiv": "https://www.pixiv.net/",
    "Bilibili": "https://www.bilibili.com/",
    "Danbooru": "https://danbooru.donmai.us/session/new",
    "Gelbooru": "https://gelbooru.com/index.php?page=account&s=login&code=00",
    "yande.re": "https://yande.re/user/login",
    "Konachan": "https://konachan.com/user/login",
    "SauceNAO": "https://saucenao.com/",
}


@dataclass(frozen=True)
class SearchResult:
    url: str
    platform: str
    similarity: float
    title: str = ""
    urls: tuple[str, ...] = ()
    engine: str = "SauceNAO"


def platform_for(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for name, domains in SITES.items():
        if any(host == domain or host.endswith("." + domain) for domain in domains):
            return name
    return "其他"


def metadata_cache_key(url):
    prefix = "metadata:gelbooru-v2:" if platform_for(url) == "Gelbooru" else "metadata:"
    return prefix + url


def source_priority(platform: str, similarity: float) -> int:
    return {"Danbooru": 0, "Pixiv": 1, "Bilibili": 2, "X": 3}.get(platform, 4) if similarity >= 80 else 5


def display_sources(results):
    """Expand all links for manual selection, preserving the original API result order in storage."""
    expanded = {}
    for result in results:
        for url in result.urls or (result.url,):
            if url not in expanded or expanded[url].similarity < result.similarity:
                expanded[url] = SearchResult(url, platform_for(url), result.similarity, result.title, result.urls, result.engine)
    return sorted(expanded.values(), key=lambda result: source_priority(result.platform, result.similarity))


def search_saucenao(path: Path, key: str, minimum: float = 70) -> tuple[list[SearchResult], str]:
    from .saucenao import SauceNAOKeyPool
    outcome = SauceNAOKeyPool(key).search(path, minimum)
    return outcome.results, outcome.message


def _extract_pixiv(page, url: str) -> list[str]:
    artwork = None
    for candidate in (url, getattr(page, "url", "")):
        if not isinstance(candidate, str) or platform_for(candidate) != "Pixiv":
            continue
        parsed = urlparse(candidate)
        match = re.search(r"/artworks/(\d+)(?:/|$)", parsed.path)
        legacy_id = (parse_qs(parsed.query).get("illust_id") or [""])[0]
        if match or legacy_id.isdigit():
            artwork = match.group(1) if match else legacy_id
            break
    if not artwork:
        raise ValueError("未识别到 Pixiv 作品编号，请粘贴具体作品网址（/artworks/编号），而非首页或作者主页")
    if platform_for(page.url) != "Pixiv":
        raise ValueError("Pixiv 页面已跳转到登录或验证页面，请先完成自动提取浏览器登录")
    response = page.evaluate("""async endpoint => {
        const response = await fetch(endpoint, {credentials: 'same-origin'});
        return {status: response.status, text: await response.text()};
    }""", f"/ajax/illust/{artwork}/pages")
    if not 200 <= response["status"] < 300:
        raise ValueError(f"Pixiv 页面不可访问（HTTP {response['status']}）")
    try:
        payload = json.loads(response["text"])
    except ValueError as exc:
        raise ValueError("Pixiv 未返回作品数据，请检查自动提取浏览器中的登录状态或网站验证页面") from exc
    if payload.get("error"):
        raise ValueError(str(payload.get("message") or "Pixiv 作品无权访问"))
    body = payload.get("body")
    if not isinstance(body, list):
        raise ValueError("Pixiv 作品数据格式发生变化，无法提取原图")
    images = [item["urls"]["original"] for item in body if item.get("urls", {}).get("original")]
    if not images:
        raise ValueError("Pixiv 作品未返回原图地址，请检查作品权限和登录状态")
    return images


def _extract_x(page) -> list[str]:
    urls = page.locator('article img[src*="pbs.twimg.com/media/"]').evaluate_all(
        "nodes => nodes.map(n => n.currentSrc || n.src)")
    if not urls:
        urls = page.locator('img[src*="pbs.twimg.com/media/"]').evaluate_all(
            "nodes => nodes.map(n => n.currentSrc || n.src)")
    result = []
    for url in urls:
        parsed = urlparse(url)
        base = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
        extension = re.search(r"(?:^|&)format=(\w+)", parsed.query)
        result.append(base + (f"?format={extension.group(1)}&name=orig" if extension else "?name=orig"))
    return list(dict.fromkeys(result))


def _extract_bilibili(page) -> list[str]:
    urls = page.locator('img[src*="hdslb.com"], img[src*="bilibili.com"]').evaluate_all(
        "nodes => nodes.map(n => n.currentSrc || n.src)")
    result = []
    for url in urls:
        if "//" not in url:
            continue
        url = re.sub(r"@[^/?]+$", "", url.split("?")[0])
        if any(part in url for part in ("/bfs/new_dyn/", "/bfs/album/", "/bfs/archive/")):
            result.append(url if url.startswith("http") else "https:" + url)
    return list(dict.fromkeys(result))


def _extract_danbooru(page, url: str) -> list[str]:
    match = re.search(r"/(?:posts|post/show)/(\d+)(?:/|\.json|$)", urlparse(url).path)
    if not match:
        raise ValueError("请粘贴 Danbooru 具体作品网址（/posts/编号）")
    if platform_for(page.url) != "Danbooru":
        raise ValueError("Danbooru 页面已跳转，请先完成登录或网站验证")
    response = page.evaluate("""async endpoint => {
        const response = await fetch(endpoint, {credentials: 'same-origin', signal: AbortSignal.timeout(8000)});
        return {status: response.status, text: await response.text()};
    }""", f"/posts/{match.group(1)}.json")
    if not 200 <= response["status"] < 300:
        raise ValueError(f"Danbooru 作品不可访问（HTTP {response['status']}），请检查权限和登录状态")
    try:
        payload = json.loads(response["text"])
    except ValueError as exc:
        raise ValueError("Danbooru 未返回作品数据，请在自动提取浏览器中完成网站验证") from exc
    if not isinstance(payload, dict) or not payload.get("file_url"):
        raise ValueError("Danbooru 未提供可访问的原图地址，请检查作品权限和登录状态")
    image_url = urljoin(page.url, payload["file_url"])
    extension = str(payload.get("file_ext") or Path(urlparse(image_url).path).suffix.lstrip(".")).lower()
    if extension not in {"jpg", "jpeg", "png", "webp"}:
        raise ValueError("Danbooru 作品不是支持的 JPEG、PNG 或 WebP 静态图片")
    original_link = page.locator("a.image-view-original-link:visible").first
    if original_link.count():
        original_href = original_link.get_attribute("href")
        if not original_href or original_href.startswith("#"):
            raise ValueError("Danbooru 的 View original 链接无效，无法确认原图地址")
        original_url = urljoin(page.url, original_href)
        original_link.click(timeout=10000)
        image_url = original_url
    return [image_url]


def _extract_booru(page, url: str, platform: str) -> list[str]:
    canonical = normalize_booru_url(url, platform)
    if not canonical:
        raise ValueError(f"请提供 {platform} 具体作品网址或 IQDB 返回的 MD5 作品链接")
    if platform_for(page.url) != platform:
        raise ValueError(f"{platform} 页面已跳转，请检查登录状态或网站验证")
    if platform == "Gelbooru":
        # IQDB's alternate MD5 link normally redirects to the concrete post.
        resolved = normalize_booru_url(page.url, platform)
        if not resolved or "s=view&" not in resolved:
            raise ValueError("Gelbooru MD5 链接未定位到具体作品，请在浏览器检查作品是否已删除")
        if "s=view&" in canonical and resolved != canonical:
            raise ValueError("Gelbooru 作品已跳转至其他编号，请检查作品链接")
        originals = page.locator("a").evaluate_all("""nodes => nodes
            .filter(a => /^original image$/i.test(a.textContent.trim()))
            .map(a => a.href)""")
        if len(set(originals)) != 1:
            raise ValueError("Gelbooru 未提供唯一的 Original image 原图地址，请检查作品权限或网站验证")
        image_url = originals[0]
    else:
        identifier = re.search(r"/post/show/(\d+)", canonical).group(1)
        response = page.evaluate("""async endpoint => {
            const r = await fetch(endpoint, {credentials:'same-origin'});
            return {status:r.status, text:await r.text()};
        }""", f"/post.json?tags=id:{identifier}&limit=1")
        if not 200 <= response["status"] < 300:
            raise ValueError(f"{platform} 作品接口不可访问（HTTP {response['status']}）")
        try:
            payload = json.loads(response["text"])
        except ValueError as exc:
            raise ValueError(f"{platform} 返回验证页而非作品数据，请检查网站状态") from exc
        posts = [p for p in payload if isinstance(p, dict) and str(p.get("id")) == identifier] if isinstance(payload, list) else []
        if len(posts) != 1 or not posts[0].get("file_url"):
            raise ValueError(f"{platform} 作品已删除、无权访问或未提供原图；不会使用预览图")
        image_url = posts[0]["file_url"]
    image_url = urljoin(page.url, image_url)
    parsed = urlparse(image_url)
    host = (parsed.hostname or "").lower()
    if (parsed.scheme not in ("https", "http") or parsed.username or parsed.password
            or not any(host == domain or host.endswith('.' + domain) for domain in BOORU_SITES[platform])):
        raise ValueError(f"{platform} 返回的原图地址无效")
    if Path(parsed.path).suffix.lower() not in (".jpg", ".jpeg", ".png", ".webp"):
        raise ValueError(f"{platform} 作品不是支持的 JPEG、PNG 或 WebP 静态图片")
    return ["https:" + image_url[5:] if parsed.scheme == "http" else image_url]


def _score(local: Picture, candidate: Candidate) -> float:
    if not candidate.local_path:
        return 0
    with normalized_image(local.path) as first, normalized_image(candidate.local_path) as second:
        perceptual = 1 - (imagehash.phash(first) - imagehash.phash(second)) / 64
    ratio_a = local.width / local.height
    ratio_b = candidate.width / candidate.height
    ratio = min(ratio_a, ratio_b) / max(ratio_a, ratio_b)
    return round(perceptual * 0.8 + ratio * 0.2, 3)


def _download_danbooru_original(context, image_url: str, source_url: str, folder: Path) -> Candidate:
    return _download_browser_original(context, image_url, source_url, folder, "Danbooru")


def _download_browser_original(context, image_url: str, source_url: str, folder: Path, platform: str) -> Candidate:
    page = context.new_page()
    temporary = None
    try:
        timeout = DANBOORU_TIMEOUT * 1000 if platform == "Danbooru" else 30000
        response = page.goto(image_url, referer=source_url, wait_until="load", timeout=timeout)
        if response is None or not response.ok:
            status = response.status if response else "无响应"
            raise ValueError(f"{platform} 原图无法下载（HTTP {status}），保留本地图片")
        with page.expect_download(timeout=timeout) as pending_download:
            page.evaluate("""url => {
                const link = document.createElement('a');
                link.href = url;
                link.download = 'original';
                document.body.appendChild(link);
                link.click();
                link.remove();
            }""", page.url)
        download = pending_download.value
        handle, filename = tempfile.mkstemp(prefix=".image_upgrader_", suffix=".download", dir=folder)
        os.close(handle)
        temporary = Path(filename)
        download.save_as(str(temporary))
        info = inspect_picture(temporary)
        return Candidate(image_url, source_url, platform, width=info.width,
                         height=info.height, format=info.format, local_path=temporary)
    except Exception:
        if temporary:
            temporary.unlink(missing_ok=True)
        raise
    finally:
        try:
            page.close()
        except PlaywrightError:
            pass


def _launch_site_browser(playwright, platform: str, profiles: Path):
    """Use an installed Windows browser before Playwright's downloaded Chromium."""
    errors = []
    ensure_native_closed(profiles, platform)
    preferred = native_channel(profiles, platform)
    choices = [(preferred, BROWSERS[preferred][0])] if preferred else [("msedge", "edge"), ("chrome", "chrome"), (None, "chromium")]
    for channel, folder in choices:
        profile = profiles / platform / folder
        profile.parent.mkdir(parents=True, exist_ok=True)
        try:
            options = {"channel": channel} if channel else {}
            return playwright.chromium.launch_persistent_context(
                str(profile), headless=False, **options
            )
        except Exception as exc:
            errors.append(f"{channel or 'Playwright Chromium'}: {exc}")
    raise RuntimeError(
        "浏览器无法启动。请先关闭专用登录窗口，确认对应的 Edge/Chrome 可用。"
        "已有专用会话时不会改用其他浏览器的游客会话。也可运行 "
        "`.venv\\Scripts\\python.exe -m playwright install chromium` 下载浏览器。"
        "\n" + "\n".join(errors)
    )


def is_transient_error(exc: Exception) -> bool:
    return (isinstance(exc, (httpx.TransportError, PlaywrightTimeout))
            or isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500
            or bool(re.search(r"HTTP 5\d\d|ETIMEDOUT|ERR_(?:CONNECTION|TIMED_OUT)|ECONNRESET|TimeoutError", str(exc))))


def source_retry_delay(exc, attempt):
    delay = 2 ** (attempt + 1)
    if isinstance(exc, httpx.HTTPStatusError):
        value = exc.response.headers.get('Retry-After', '')
        try:
            delay = max(delay, float(value))
        except ValueError:
            try:
                from email.utils import parsedate_to_datetime
                delay = max(delay, parsedate_to_datetime(value).timestamp() - time.time())
            except (ValueError, TypeError, OverflowError):
                pass
    return delay if math.isfinite(delay) else 2 ** (attempt + 1)


class TransientSourceError(ValueError):
    pass


class DanbooruTemporarilyUnavailable(ValueError):
    pass


class SourceSessionManager:
    def __init__(self, profiles: Path, wait=None):
        self.profiles = profiles
        self.wait = wait or time.sleep
        self.contexts = {}
        self.danbooru = None
        self.danbooru_until = 0
        self.candidate_ready = None

    def __enter__(self):
        self.profiles.mkdir(parents=True, exist_ok=True)
        self.playwright = sync_playwright().start()
        return self

    def __exit__(self, *args):
        if self.danbooru:
            self.danbooru.close()
        for context in self.contexts.values():
            try:
                context.close()
            except PlaywrightError:
                pass
        self.playwright.stop()

    def check_source(self, platform):
        remaining = self.danbooru_until - time.monotonic()
        if platform == "Danbooru" and remaining > 0:
            raise DanbooruTemporarilyUnavailable(f"Danbooru 暂停访问，约 {math.ceil(remaining)} 秒后再探测")

    def defer_source(self, platform, exc):
        if platform == "Danbooru" and (is_transient_error(exc) or isinstance(exc, TransientSourceError)):
            delay = max(120, source_retry_delay(exc, 0))
            self.danbooru_until = time.monotonic() + delay
            reason = str(exc).split("Call log:", 1)[0].strip()
            raise DanbooruTemporarilyUnavailable(f"Danbooru 暂停访问 {math.ceil(delay)} 秒，将继续尝试其他来源。{reason}") from exc

    def fetch(self, url: str, local: Picture, folder: Path | None = None, retry=False) -> list[Candidate]:
        platform = platform_for(url)
        if platform == "其他":
            raise ValueError("该网站暂不支持自动获取，请在浏览器中查看")
        self.check_source(platform)
        for attempt in range(3 if retry else 1):
            try:
                if platform == "Danbooru":
                    account = get_account() if self.danbooru is None else None
                    if account:
                        self.danbooru = DanbooruClient(account, self.wait)
                    if self.danbooru:
                        match = re.search(r"/(?:posts|post/show)/(\d+)(?:/|$)", urlparse(url).path)
                        if not match:
                            raise ValueError("请粘贴 Danbooru 具体作品网址（/posts/编号）")
                        candidates = self.danbooru.fetch(match.group(1), url, folder or local.path.parent)
                        return [Candidate(**{**candidate.__dict__, "match_score": _score(local, candidate)}) for candidate in candidates]
                context = self.contexts.get(platform)
                if context and context.browser and not context.browser.is_connected():
                    self.contexts.pop(platform)
                if platform not in self.contexts:
                    self.contexts[platform] = _launch_site_browser(self.playwright, platform, self.profiles)
                return _fetch_work_context(url, local, self.contexts[platform], folder or local.path.parent,
                                           candidate_ready=self.candidate_ready)
            except Exception as exc:
                self.defer_source(platform, exc)
                if not (is_transient_error(exc) or isinstance(exc, TransientSourceError)) or attempt >= (2 if retry else 0):
                    raise
                self.wait(source_retry_delay(exc, attempt))

    def metadata(self, url):
        platform = platform_for(url)
        match = re.search(r"/(?:artworks|posts|post/show)/(\d+)", urlparse(url).path)
        if platform not in TAG_SOURCE_PRIORITY or (platform != "Gelbooru" and not match):
            raise ValueError("该作品网址不支持获取标签")
        self.check_source(platform)
        identifier = match.group(1) if match else None
        if platform == "Danbooru" and self.danbooru is None:
            account = get_account()
            if account:
                self.danbooru = DanbooruClient(account, self.wait)
        for attempt in range(3):
            page = None
            try:
                if platform == "Gelbooru":
                    return gelbooru_metadata(url)
                if platform == "Danbooru" and self.danbooru:
                    return danbooru_metadata(url, self.danbooru.post(identifier))
                if platform not in self.contexts:
                    self.contexts[platform] = _launch_site_browser(self.playwright, platform, self.profiles)
                page = self.contexts[platform].new_page()
                timeout = DANBOORU_TIMEOUT * 1000 if platform == "Danbooru" else 30000
                navigation = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                if navigation and isinstance(navigation.status, int) and navigation.status >= 500:
                    raise TransientSourceError(f"{platform} 作品页 HTTP {navigation.status}")
                endpoint = f"/posts/{identifier}.json"
                response = page.evaluate("""async ([endpoint, timeout]) => {
                    const r = await fetch(endpoint, {credentials:'same-origin', signal: AbortSignal.timeout(timeout)});
                    return {status:r.status,text:await r.text()};
                }""", [endpoint, timeout])
                if response["status"] >= 500:
                    raise TransientSourceError(f"标签接口 HTTP {response['status']}")
                if not 200 <= response["status"] < 300:
                    raise ValueError(f"标签接口拒绝访问（HTTP {response['status']}），请检查登录和作品权限")
                try:
                    payload = json.loads(response["text"])
                except ValueError as exc:
                    raise ValueError("标签接口返回了验证页，请检查站点登录状态") from exc
                if not isinstance(payload, dict):
                    raise ValueError("标签接口数据格式不正确")
                return danbooru_metadata(url, payload)
            except Exception as exc:
                self.defer_source(platform, exc)
                if attempt == 2 or not (is_transient_error(exc) or isinstance(exc, TransientSourceError)):
                    raise
                self.wait(source_retry_delay(exc, attempt))
            finally:
                if page:
                    try:
                        page.close()
                    except PlaywrightError:
                        pass


def fetch_work(url: str, local: Picture, profiles: Path) -> list[Candidate]:
    with SourceSessionManager(profiles) as sessions:
        return sorted(sessions.fetch(url, local), key=lambda c: c.match_score, reverse=True)


def _fetch_work_context(url: str, local: Picture, context, folder: Path, candidate_ready=None) -> list[Candidate]:
    platform = platform_for(url)
    if platform == "其他":
        raise ValueError("该网站暂不支持自动获取，请在浏览器中查看")
    page = context.new_page()
    try:
        timeout = DANBOORU_TIMEOUT * 1000 if platform == "Danbooru" else 30000
        response = page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        if response and isinstance(response.status, int) and not 200 <= response.status < 300:
            raise ValueError(f"{platform} 作品页不可访问（HTTP {response.status}），请检查登录、权限或网站验证")
        page.wait_for_timeout(1800)
        if platform == "Pixiv":
            urls = _extract_pixiv(page, url)
        elif platform == "X":
            urls = _extract_x(page)
        elif platform == "Bilibili":
            urls = _extract_bilibili(page)
        elif platform == "Danbooru":
            urls = _extract_danbooru(page, url)
        else:
            urls = _extract_booru(page, url, platform)
        if not urls:
            raise ValueError("未从作品页获取图片；请检查登录状态或作品权限")
        headers = {"Referer": url, "User-Agent": "Mozilla/5.0"}
        candidates = []
        download_errors = []
        transient = False
        for image_url in dict.fromkeys(urls):
            candidate = None
            try:
                image_headers = dict(headers)
                cookies = context.cookies([image_url])
                if cookies:
                    image_headers["Cookie"] = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                if platform == "Danbooru":
                    candidate = _download_danbooru_original(context, image_url, url, folder)
                elif platform == "Pixiv" or platform in BOORU_SITES:
                    candidate = _download_browser_original(context, image_url, url, folder, platform)
                else:
                    candidate = download_candidate(image_url, url, platform, folder, headers=image_headers)
                candidates.append(Candidate(**{**candidate.__dict__, "match_score": _score(local, candidate)}))
                if candidate_ready:
                    candidate_ready(candidate.local_path)
            except Exception as exc:
                if candidate and candidate.local_path:
                    candidate.local_path.unlink(missing_ok=True)
                if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
                    raise
                download_errors.append(str(exc).split("Call log:", 1)[0].strip())
                transient = transient or is_transient_error(exc)
                continue
        if not candidates:
            reason = download_errors[0] if download_errors else "未取得可用的原图地址"
            error = TransientSourceError if transient else ValueError
            raise error(f"候选原图下载失败：{reason}")
        return candidates
    finally:
        try:
            page.close()
        except PlaywrightError:
            pass


def open_login(platform: str, profiles: Path, stop: Event | None = None) -> None:
    if platform in ("X", "SauceNAO"):
        open_native_login(platform, profiles, "https://x.com/i/flow/login" if platform == "X" else LOGIN_URLS[platform], stop)
        return
    with sync_playwright() as playwright:
        context = _launch_site_browser(playwright, platform, profiles)
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(LOGIN_URLS[platform], wait_until="domcontentloaded", timeout=30000)
            while not page.is_closed() and not (stop and stop.is_set()):
                try:
                    page.wait_for_timeout(400)
                except PlaywrightError:
                    break
        finally:
            try:
                context.close()
            except PlaywrightError:
                pass


def get_api_key() -> str:
    saved = keyring.get_password(SERVICE, "api-keys")
    if saved:
        keys = json.loads(saved)
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            raise ValueError("SauceNAO Key 配置格式无效")
        return "\n".join(keys)
    return keyring.get_password(SERVICE, "api-key") or ""


def set_api_key(value: str) -> None:
    from .saucenao import parse_api_keys
    keys = parse_api_keys(value)
    if keys:
        keyring.set_password(SERVICE, "api-keys", json.dumps(keys))
    for name in (["api-key"] if keys else ["api-keys", "api-key"]):
        try:
            keyring.delete_password(SERVICE, name)
        except keyring.errors.PasswordDeleteError:
            pass
