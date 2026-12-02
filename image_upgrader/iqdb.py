from __future__ import annotations

import io
import re
import time
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from .image_io import normalized_image

from .core import system_proxy
from .saucenao import SearchOutcome
from .sources import SearchResult, platform_for
from .booru import BOORU_SITES, normalize_booru_url

ENDPOINT = "https://iqdb.org/"
QUERY_INTERVAL = 60.0
PARSER_REVISION = 2


class Element:
    def __init__(self, tag="root", attrs=()):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def text(self):
        if self.tag in ("script", "style"):
            return ""
        return " ".join(child.text() if isinstance(child, Element) else child for child in self.children)

    def find(self, tag=None):
        for child in self.children:
            if isinstance(child, Element):
                if tag is None or child.tag == tag:
                    yield child
                yield from child.find(tag)


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Element()
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        # IQDB uses HTML4; honor omitted cell/row closing tags without crossing table boundaries.
        closable = {"td", "th"} if tag in ("td", "th") else {"tr"} if tag == "tr" else set()
        for index in range(len(self.stack)-1, 0, -1):
            if self.stack[index].tag == "table":
                break
            if self.stack[index].tag in closable:
                self.stack = self.stack[:index]
                break
        node = Element(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "wbr"}:
            self.stack.append(node)

    def handle_endtag(self, tag):
        for index in range(len(self.stack)-1, 0, -1):
            if self.stack[index].tag == tag:
                self.stack = self.stack[:index]
                break

    def handle_data(self, data):
        self.stack[-1].children.append(data)


def parse_results(html, minimum=80):
    parser = PageParser()
    parser.feed(html)
    text = re.sub(r"\s+", " ", parser.root.text())
    if re.search(r"captcha|verify (?:that )?you are human|checking your browser|bot ?check.*fail|cloudflare ray id", text, re.I):
        return SearchOutcome([], "IQDB 要求网站验证，请在普通浏览器检查后稍后重试；批次进度已保留", "blocked", "IQDB")
    if re.search(r"too many (?:queries|requests)|rate.?limit|query limit|flood detected", text, re.I):
        return SearchOutcome([], "IQDB 提示访问过于频繁，稍后自动重试", "limited", "IQDB")
    results = []
    seen = {}
    for table in parser.root.find("table"):
        # A layout table can contain multiple result tables. Never combine their scores/links.
        if next(table.find("table"), None) is not None:
            continue
        contents = re.sub(r"\s+", " ", table.text())
        match = re.search(r"(\d+(?:\.\d+)?)\s*%\s*similarity|similarity\s*:?\s*(\d+(?:\.\d+)?)\s*%", contents, re.I)
        if not match:
            continue
        similarity = float(match.group(1) or match.group(2))
        if not 0 <= similarity <= 100:
            continue
        urls = []
        for link in table.find("a"):
            try:
                url = urljoin(ENDPOINT, link.attrs.get("href") or "")
                parsed = urlparse(url)
            except ValueError:
                continue
            host = (parsed.hostname or "").lower()
            if parsed.scheme not in ("http", "https") or not host or parsed.username or host == "iqdb.org" or host.endswith(".iqdb.org"):
                continue
            if platform_for(url) == "Danbooru" and not re.search(r"/(?:posts|post/show)/\d+", parsed.path):
                continue
            if platform_for(url) == "Danbooru":
                identifier = re.search(r"/(?:posts|post/show)/(\d+)", parsed.path).group(1)
                url = f"https://danbooru.donmai.us/posts/{identifier}"
            if platform_for(url) in BOORU_SITES:
                url = normalize_booru_url(url, platform_for(url))
                if not url:
                    continue
            if url.startswith("http:"):
                url = "https:" + url[5:]
            if url not in urls:
                urls.append(url)
        if not urls:
            continue
        # Legacy/current aliases for the same primary post must not consume the first five slots.
        if urls[0] in seen:
            index = seen[urls[0]]
            previous = results[index]
            combined = tuple(dict.fromkeys((*previous.urls, *urls)))
            results[index] = SearchResult(previous.url, previous.platform, max(previous.similarity, similarity),
                                          previous.title, combined, "IQDB")
            continue
        seen[urls[0]] = len(results)
        heading = next(table.find("th"), None)
        title = re.sub(r"\s+", " ", heading.text()).strip() if heading else "IQDB 匹配"
        results.append(SearchResult(urls[0], platform_for(urls[0]), similarity, title, tuple(urls), "IQDB"))
    if results:
        results = results[:5]
        eligible = [r for r in results if r.similarity >= minimum]
        if not eligible:
            message = f"IQDB 找到结果，但前5条最高相似度仅 {max(r.similarity for r in results):g}%，低于 {minimum:g}%；自动模式不下载，请人工核对"
        elif not any(platform_for(url) != "其他" for r in eligible for url in r.urls):
            message = "IQDB 找到达标结果，但站点暂不支持自动取图；可打开作品另存原图后导入"
        else:
            message = "IQDB 查询完成"
        return SearchOutcome(results, message, "results", "IQDB")
    if re.search(r"no relevant matches|no matches found|no match found", text, re.I):
        return SearchOutcome([], "IQDB 未找到来源", "not_found", "IQDB")
    if (re.search(r"queue\(\s*['\"]?\d+", html, re.I)
            or re.search(r"temporarily unavailable|server (?:is )?(?:busy|overloaded)|try again later", text, re.I)):
        return SearchOutcome([], "IQDB 服务繁忙或排队结果尚未返回，等待后重试", "retry", "IQDB")
    errors = [node.text().strip() for node in parser.root.find()
              if "err" in (node.attrs.get("class") or "").split() and node.text().strip()]
    if errors:
        reason = re.sub(r"\s+", " ", errors[0])[:200]
        return SearchOutcome([], f"IQDB 返回错误：{reason}；本地图片已保留", "error", "IQDB")
    if re.search(r"unsupported (?:image|file)|invalid (?:image|file)|unable to (?:read|decode)|can't read|image (?:is )?too large|no (?:valid )?(?:image|file) (?:was )?(?:uploaded|provided)", text, re.I):
        return SearchOutcome([], "IQDB 未接受上传的图片，请检查图片是否损坏或稍后重试", "error", "IQDB")
    return SearchOutcome([], "IQDB 未返回可识别的查询结果，可能是验证页或网页结构变化；请稍后重试", "blocked", "IQDB")


def upload_bytes(path):
    with normalized_image(path, (512, 512)) as image:
        output = io.BytesIO()
        image.save(output, "JPEG", quality=90)
        return output.getvalue()


class IQDBClient:
    def __init__(self, clock=time.time):
        self.clock = clock
        self.last_request_at = None
        self.blocked_until = 0.0

    def availability(self):
        seconds = max(0, self.blocked_until - self.clock())
        return ("long" if seconds >= 86400 else "short", seconds) if seconds else ("ready", 0)

    def _limited(self, response):
        delay = QUERY_INTERVAL
        value = response.headers.get("Retry-After", "")
        try:
            delay = max(delay, float(value))
        except ValueError:
            try:
                delay = max(delay, parsedate_to_datetime(value).timestamp() - self.clock())
            except (ValueError, TypeError, OverflowError):
                pass
        self.blocked_until = self.clock() + delay
        return SearchOutcome([], f"IQDB 访问限流，约 {int(delay)+1} 秒后重试", "limited", "IQDB")

    def search(self, path: Path, minimum=80, progress=None, interval=QUERY_INTERVAL, wait=time.sleep):
        notify = progress or (lambda message: None)
        kind, seconds = self.availability()
        if seconds:
            return SearchOutcome([], f"IQDB 冷却中，约 {int(seconds)+1} 秒后重试", "limited", "IQDB")
        payload = upload_bytes(path)
        with httpx.Client(timeout=45, proxy=system_proxy(), follow_redirects=True,
                          headers={"User-Agent": "ImageUpgrader/0.1.14"}) as client:
            for attempt in range(3):
                try:
                    if self.last_request_at is not None:
                        delay = max(0, self.last_request_at + max(QUERY_INTERVAL, interval) - self.clock())
                        if delay:
                            notify(f"IQDB 查询间隔，等待约 {int(delay)+1} 秒；可暂停或停止")
                            wait(delay)
                    self.last_request_at = self.clock()
                    wait(0)
                    notify("正在使用 IQDB 查询（无需 API Key）")
                    # A regular cookie session is used; validation challenges are reported, not bypassed.
                    response = client.get(ENDPOINT)
                    if response.status_code == 429:
                        return self._limited(response)
                    if response.status_code >= 500:
                        response.raise_for_status()
                    if response.status_code in (401,403) or "botcheck=failed" in str(response.url):
                        return SearchOutcome([], "IQDB 拒绝访问或要求网站验证，请在普通浏览器检查后稍后重试", "blocked", "IQDB")
                    response.raise_for_status()
                    if re.search(r"captcha|verify (?:that )?you are human|checking your browser|cloudflare ray id", response.text, re.I):
                        return SearchOutcome([], "IQDB 首页要求网站验证，请在普通浏览器检查后稍后重试", "blocked", "IQDB")
                    wait(0)
                    response = client.post(ENDPOINT, data={"service[]": ["1","2","3","4","5","6","11","13"]},
                                           files={"file": ("query.jpg", payload, "image/jpeg")})
                    if response.status_code == 429:
                        return self._limited(response)
                    if response.status_code in (401,403) or "botcheck=failed" in str(response.url):
                        return SearchOutcome([], "IQDB 拒绝访问或要求网站验证，请在普通浏览器检查后稍后重试", "blocked", "IQDB")
                    response.raise_for_status()
                    outcome = parse_results(response.text, minimum)
                    if outcome.status == "retry":
                        if attempt == 2:
                            return SearchOutcome([], "IQDB 服务繁忙，3次尝试后仍未返回结果，请稍后重试", "error", "IQDB")
                        notify(f"{outcome.message}（{attempt + 1}/3）")
                        wait(2 ** (attempt+1))
                        continue
                    if outcome.status == "limited":
                        self.blocked_until = self.clock() + QUERY_INTERVAL
                    return outcome
                except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code < 500 or attempt == 2:
                        return SearchOutcome([], "IQDB 网络请求失败，请稍后重试", "error", "IQDB")
                    wait(2 ** (attempt+1))
        return SearchOutcome([], "IQDB 查询失败", "error", "IQDB")
