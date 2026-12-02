"""Optional official account authentication, separate from SauceNAO search keys."""
from __future__ import annotations

import json
import time

import httpx
import keyring

from .core import download_candidate, system_proxy

SERVICE = "image-upgrader-danbooru"
ACCOUNT = "api-account"
BASE = "https://danbooru.donmai.us"
DANBOORU_TIMEOUT = 8


def get_account():
    raw = keyring.get_password(SERVICE, ACCOUNT)
    if not raw:
        return None
    value = json.loads(raw)
    if not isinstance(value, dict) or not value.get("username") or not value.get("key"):
        raise ValueError("Danbooru 账号配置损坏，请重新配置")
    return value


def set_account(username, key):
    if not username.strip() or not key.strip():
        raise ValueError("请填写 Danbooru 用户名及该账号的 API Key")
    keyring.set_password(SERVICE, ACCOUNT, json.dumps({"username": username.strip(), "key": key.strip()}))


def clear_account():
    if keyring.get_password(SERVICE, ACCOUNT):
        keyring.delete_password(SERVICE, ACCOUNT)


class DanbooruClient:
    def __init__(self, account, wait=time.sleep):
        self.wait, self.last_request = wait, None
        self.client = httpx.Client(timeout=DANBOORU_TIMEOUT, proxy=system_proxy(), follow_redirects=False,
                                   auth=(account["username"], account["key"]),
                                   headers={"User-Agent": f"ImageUpgrader (Danbooru user {account['username']})"})
        self.verified = False
        self.posts = {}

    def close(self):
        self.client.close()

    def get(self, endpoint):
        if self.last_request is not None:
            self.wait(max(0, 1 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        response = self.client.get(BASE + endpoint)
        if response.status_code in (401, 403):
            raise ValueError("Danbooru 账号认证、作品权限或 Cloudflare 验证被拒绝；请检查账号 API Key，并在普通浏览器确认作品权限。不会回退游客访问")
        if response.status_code == 429:
            raise ValueError("Danbooru 账号访问限流，请稍后重试；不会切换游客身份继续请求")
        if response.status_code >= 500:
            raise httpx.HTTPStatusError(f"Danbooru 服务暂时不可用（HTTP {response.status_code}，{endpoint}）；请稍后重试标签",
                                        request=response.request, response=response)
        response.raise_for_status()
        if not 200 <= response.status_code < 300:
            raise ValueError("Danbooru API 请求被重定向，请在普通浏览器检查账号和站点状态")
        try:
            payload = response.json()
        except ValueError as exc:
            raise ValueError("Danbooru 返回验证页而非作品数据；请在普通浏览器检查网站状态，或另存原图后导入") from exc
        if not isinstance(payload, dict):
            raise ValueError("Danbooru 返回的数据格式不正确")
        return payload

    def post(self, identifier):
        if not self.verified:
            profile = self.get("/profile.json")
            if not isinstance(profile.get("id"), int) or profile["id"] <= 0:
                raise ValueError("Danbooru 未确认已登录账号，请重新配置用户名和 API Key")
            self.client.headers["User-Agent"] = f"ImageUpgrader (Danbooru user #{profile['id']})"
            self.verified = True
        if identifier not in self.posts:
            self.posts[identifier] = self.get(f"/posts/{identifier}.json")
        return self.posts[identifier]

    def fetch(self, identifier, source_url, folder):
        payload = self.post(identifier)
        # file_url is the original; never substitute large_file_url or preview_file_url.
        original = payload.get("file_url")
        if not isinstance(original, str) or not original.startswith("https://"):
            raise ValueError("Danbooru 账号无权获取原图或作品未提供原图地址")
        if payload.get("file_ext") not in ("jpg", "jpeg", "png", "webp"):
            raise ValueError("Danbooru 作品不是支持的静态图片")
        # A separate downloader prevents account credentials from reaching a CDN or redirect target.
        candidate = download_candidate(original, source_url, "Danbooru", folder,
                                       headers={"User-Agent": self.client.headers["User-Agent"], "Referer": source_url},
                                       timeout=DANBOORU_TIMEOUT)
        return [candidate]
