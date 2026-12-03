from __future__ import annotations

import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Callable

import httpx

from .core import system_proxy
from .image_io import normalized_image
from .sources import SearchResult, platform_for
from .sauce_browser import BrowserAccessError, SauceBrowserClient

SAUCENAO_UPLOAD_LIMIT = 19 * 1024 * 1024


@contextmanager
def upload_image(path, notify=None, limit=SAUCENAO_UPLOAD_LIMIT):
    """Keep small originals; resize oversized files into a temporary JPEG copy."""
    path = Path(path)
    try:
        if path.stat().st_size <= limit:
            yield path
            return
    except OSError:
        yield path
        return
    handle, filename = tempfile.mkstemp(prefix=".image_upgrader_sauce_", suffix=".jpg")
    os.close(handle)
    temporary = Path(filename)
    try:
        chosen = 2048
        for chosen, quality in ((2048, 90), (1024, 85), (512, 80)):
            with normalized_image(path, (chosen, chosen)) as image:
                image.save(temporary, "JPEG", quality=quality)
            if temporary.stat().st_size <= limit:
                break
        if notify:
            notify(f"图片超过 SauceNAO 上传上限，使用最长边 {chosen} 像素的 JPEG 副本查询；原图不变")
        yield temporary
    finally:
        temporary.unlink(missing_ok=True)


def certificate_error(exc):
    return bool(re.search(r"CERTIFICATE_VERIFY_FAILED|certificate verify failed|ERR_CERT_(?:AUTHORITY_INVALID|DATE_INVALID|COMMON_NAME_INVALID|REVOKED)",str(exc),re.I))


def parse_api_keys(value: str | list[str]) -> list[str]:
    values = re.split(r"[\s,;，；]+", value) if isinstance(value, str) else value
    return list(dict.fromkeys(key.strip() for key in values if key.strip()))


@dataclass
class KeyState:
    key: str = field(repr=False)
    blocked_until: float = 0
    disabled: bool = False
    short_remaining: int | None = None
    long_remaining: int | None = None
    cooldown_kind: str = "short"
    daily_exhausted: bool = False
    access_error: str = ""


@dataclass
class SearchOutcome:
    results: list[SearchResult]
    message: str = ""
    status: str = "results"
    engine: str = "SauceNAO"


class SauceNAOKeyPool:
    """Serial SauceNAO client with per-key cooldowns and quota failover."""

    def __init__(self, keys: list[str] | str = "", clock: Callable[[], float] = time.time):
        self.clock = clock
        self.states: list[KeyState] = []
        self.active = 0
        self.last_request_at = 0.0
        self.browser_mode = False
        self.browser_profiles = None
        self.access_denied_until = 0.0
        self.access_message = ""
        self.set_keys(keys)

    def set_browser_mode(self, enabled):
        self.browser_mode = bool(enabled)
        self.access_denied_until = 0
        self.access_message = ""

    def _access_blocked(self, message):
        self.access_denied_until = self.clock() + 60
        self.access_message = message
        return SearchOutcome([], message, "blocked")

    def set_keys(self, keys: list[str] | str) -> None:
        existing = {state.key: state for state in self.states}
        current = self.states[self.active].key if self.states else None
        self.states = [existing.get(key, KeyState(key)) for key in parse_api_keys(keys)]
        self.active = next((i for i, state in enumerate(self.states) if state.key == current), 0)

    def keys(self) -> list[str]:
        return [state.key for state in self.states]

    def descriptions(self) -> list[str]:
        result = []
        for index, state in enumerate(self.states):
            if state.disabled:
                description = "认证失败，请更新 Key"
            elif state.access_error:
                description = state.access_error
            elif state.blocked_until > self.clock():
                seconds = max(1, int(state.blocked_until - self.clock()) + 1)
                description = f"额度暂停，约 {seconds} 秒后可重试"
            else:
                description = "可尝试查询"
            if state.short_remaining is not None or state.long_remaining is not None:
                short = state.short_remaining if state.short_remaining is not None else "未知"
                long = state.long_remaining if state.long_remaining is not None else "未知"
                description += f"；最近返回的短期/长期余额：{short}/{long}"
            result.append(f"Key {index + 1}：{description}")
        return result

    @staticmethod
    def _remaining(header: dict, name: str) -> int | None:
        try:
            return int(float(header[name]))
        except (KeyError, ValueError, TypeError, OverflowError):
            return None

    def _cooldown(self, state: KeyState, response: httpx.Response, message: str) -> None:
        state.daily_exhausted = bool((state.long_remaining is not None and state.long_remaining <= 0)
                                    or re.search(r"daily|long.term|24.hour", message, re.I))
        duration = 86400 if state.daily_exhausted else 30
        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                duration = max(duration, float(retry_after))
            except ValueError:
                try:
                    duration = max(duration, parsedate_to_datetime(retry_after).timestamp() - self.clock())
                except (ValueError, TypeError, OverflowError):
                    pass
        state.blocked_until = self.clock() + duration
        state.cooldown_kind = "long" if duration >= 86400 else "short"

    def daily_fallback_ready(self):
        enabled = [state for state in self.states if not state.disabled]
        return bool(enabled) and all(state.daily_exhausted and state.blocked_until > self.clock() for state in enabled)

    def availability(self) -> tuple[str, float]:
        if self.access_denied_until > self.clock():
            return "access", self.access_denied_until - self.clock()
        enabled = [s for s in self.states if not s.disabled]
        if not enabled:
            return "invalid", 0
        if any(s.blocked_until <= self.clock() for s in enabled):
            return "ready", 0
        short = [s for s in enabled if s.cooldown_kind == "short"]
        return ("short" if short else "long", max(0, min(s.blocked_until for s in short or enabled) - self.clock()))

    def _request(self, client: httpx.Client, path: Path, key: str, interval=0, wait=time.sleep) -> httpx.Response:
        for attempt in range(3):
            try:
                wait(0)
                with path.open("rb") as image:
                    if interval and self.last_request_at:
                        wait(max(0, self.last_request_at + interval - self.clock()))
                    self.last_request_at = self.clock()
                    response = client.post("https://saucenao.com/search.php",
                                       data={"api_key": key, "output_type": 2, "numres": 5},
                                       files={"file": (path.name, image, "application/octet-stream")})
                if response.status_code >= 500 and attempt < 2:
                    wait(2 ** (attempt + 1))
                    continue
                return response
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if certificate_error(exc) or attempt == 2:
                    raise
                wait(2 ** (attempt + 1))
        raise RuntimeError("SauceNAO 网络请求失败")

    def search(self, path: Path, minimum: float = 70,
               progress: Callable[[str], None] | None = None, interval=0, wait=None) -> SearchOutcome:
        notify = progress or (lambda message: None)
        with upload_image(path, notify) as upload_path:
            return self._search_prepared(upload_path, minimum, progress, interval, wait)

    def _search_prepared(self, path: Path, minimum: float = 70,
                         progress: Callable[[str], None] | None = None, interval=0, wait=None) -> SearchOutcome:
        notify = progress or (lambda message: None)
        if self.access_denied_until > self.clock():
            return SearchOutcome([], self.access_message, "blocked")
        if not self.states:
            return SearchOutcome([], "请先配置 SauceNAO API Key", "error")
        order = [(self.active + offset) % len(self.states) for offset in range(len(self.states))]
        access_errors = []
        transport = (SauceBrowserClient(self.browser_profiles, progress=notify, wait=wait) if self.browser_mode else
                     httpx.Client(timeout=40, proxy=system_proxy(), headers={"User-Agent":"ImageUpgrader/0.1.29"}))
        with transport as client:
            for index in order:
                state = self.states[index]
                if state.disabled or state.blocked_until > self.clock():
                    continue
                state.daily_exhausted = False
                notify(f"正在使用 SauceNAO Key {index + 1} 查询（共 {len(self.states)} 个）")
                try:
                    response = self._request(client, path, state.key, interval, wait or time.sleep)
                except BrowserAccessError as exc:
                    return self._access_blocked(str(exc))
                except httpx.TransportError as exc:
                    if certificate_error(exc):
                        return self._access_blocked("SauceNAO TLS 证书验证失败，尚未取得 HTTP 响应；请更新依赖中的 certifi>=2026.10.19，并检查系统时间及代理证书。未禁用证书校验，也未将 Key 判为认证失败或额度耗尽")
                    raise
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                header = payload.get("header") or {}
                if not isinstance(header, dict):
                    header = {}
                if not header and (response.status_code == 403 or re.search(
                    r"checking your browser|just a moment|cloudflare ray id|verify (?:that )?you are human",response.text,re.I)):
                    return self._access_blocked("SauceNAO 返回网站访问拦截（HTTP 403/验证页），这不是额度耗尽的证据。可勾选“SauceNAO 浏览器连接”重新查询，在查询窗口手动完成验证并保持窗口打开；若仍被拒绝，请检查网站提示和当前网络。网页登录与 API Key 认证分别判断")
                try:
                    status = int(header.get("status", 0))
                except (ValueError, TypeError):
                    status = -1
                message = str(header.get("message") or "")
                quota_message = bool(re.search(r"limit|quota|too many|excess",message,re.I))
                if status < 0 and re.search(r"(?:please|must|need|not|require).{0,24}(?:log(?:ged)?[ -]?in|sign[ -]?in)|login required|请先登录",message,re.I):
                    return self._access_blocked("SauceNAO API 返回账号登录/访问权限要求，尚未获得查询结果；网页登录与 API Key 认证分别判断。请确认该 Key 的账号及 API 权限，或在浏览器连接的查询窗口完成验证；未判定为额度耗尽")
                # Refused/unauthenticated responses can report placeholder zeros, not usable quota data.
                if header and (response.status_code not in (401,403) or quota_message):
                    state.short_remaining = self._remaining(header, "short_remaining")
                    state.long_remaining = self._remaining(header, "long_remaining")
                exhausted = any(value is not None and value <= 0 for value in (state.short_remaining, state.long_remaining))
                limited = response.status_code == 429 or (status < 0 and (
                    exhausted and response.status_code != 403 or quota_message))
                if response.status_code == 401 or (status < 0 and re.search(
                    r"invalid.*(?:api.?key|key)|(?:api.?key|key).*invalid|authentication", message, re.I
                )):
                    state.disabled = True
                    notify(f"SauceNAO Key {index + 1} 认证失败，正在尝试其他 Key")
                    continue
                if limited:
                    self._cooldown(state, response, message)
                    notify(f"SauceNAO Key {index + 1} 额度暂停，正在尝试其他可用 Key")
                    continue
                if response.status_code == 403:
                    state.access_error = "API 访问被拒绝（HTTP 403），未判定为额度耗尽"
                    access_errors.append(index)
                    notify(f"SauceNAO Key {index + 1} 的 API 访问被拒绝，尝试其他可用 Key")
                    continue
                if response.status_code >= 400:
                    return SearchOutcome([], f"SauceNAO 请求失败（HTTP {response.status_code}），请稍后重试", "error")
                if not header:
                    return SearchOutcome([], "SauceNAO 返回了无法识别的数据，请稍后重试", "error")
                if status < 0:
                    return SearchOutcome([], f"SauceNAO 查询失败（服务状态 {status}），请检查图片或稍后重试", "error")
                self.active = index
                state.access_error = ""
                if exhausted:
                    self._cooldown(state, response, message)
                results = []
                for item in (payload.get("results") or [])[:5]:
                    data = item.get("data") or {}
                    urls = data.get("ext_urls") or []
                    if urls:
                        similarity = float((item.get("header") or {}).get("similarity") or 0)
                        results.append(SearchResult(urls[0], platform_for(urls[0]), similarity, str(data.get("title") or ""), tuple(urls)))
                if not results:
                    return SearchOutcome([], "未找到来源", "not_found")
                warning = "相似度较低，请人工核对" if max(r.similarity for r in results) < minimum else ""
                return SearchOutcome(results, warning)
        if access_errors:
            return self._access_blocked("SauceNAO 可用 Key 的 API 请求被拒绝（HTTP 403），请检查 Key 的 API 权限、账号及网络；未将其标记为额度用尽")
        enabled = [state for state in self.states if not state.disabled]
        if not enabled:
            return SearchOutcome([], "所有 SauceNAO Key 均认证失败，请在管理窗口更新 Key", "error")
        seconds = max(1, int(min(state.blocked_until for state in enabled) - self.clock()) + 1)
        return SearchOutcome([], f"所有可用 SauceNAO Key 均已限额，约 {seconds} 秒后可重试；也可使用已知作品网址", "limited")
