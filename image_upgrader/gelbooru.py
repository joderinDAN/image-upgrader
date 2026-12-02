"""Gelbooru's documented post and tag APIs and optional local credentials."""
import json
import re
from pathlib import PurePosixPath
from urllib.parse import parse_qs, urlparse

import httpx
import keyring

from .booru import normalize_booru_url
from .core import system_proxy
from .tags import SourceMetadata, Tag

SERVICE = "image-upgrader-gelbooru"
ACCOUNT = "api-account"
API_URL = "https://gelbooru.com/index.php"
TAG_TYPES = {"1": "artist", "3": "copyright", "4": "character",
             "artist": "artist", "copyright": "copyright", "character": "character"}


def account_params(user_id, key):
    user_id, key = user_id.strip(), key.strip()
    if not re.fullmatch(r"[1-9][0-9]*", user_id) or not key or any(c.isspace() for c in key):
        raise ValueError("请填写数字形式的 Gelbooru User ID 和有效的 API Key")
    return {"user_id": user_id, "api_key": key}


def get_account():
    raw = keyring.get_password(SERVICE, ACCOUNT)
    if not raw:
        return {}
    try:
        account = json.loads(raw)
        return account_params(account["user_id"], account["api_key"])
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Gelbooru API 配置无效，请重新设置") from exc


def set_account(user_id, key):
    keyring.set_password(SERVICE, ACCOUNT, json.dumps(account_params(user_id, key)))


def clear_account():
    if keyring.get_password(SERVICE, ACCOUNT):
        keyring.delete_password(SERVICE, ACCOUNT)


def _records(client, account, kind, **params):
    # Gelbooru documents query credentials. Send them only to its fixed API host.
    query = {"page": "dapi", "s": kind, "q": "index", "json": "1", **params, **account}
    try:
        response = client.get(API_URL, params=query)
    except httpx.TransportError:
        raise httpx.TransportError("Gelbooru API 网络连接失败") from None
    status = response.status_code
    if status >= 500:
        raise httpx.HTTPStatusError(f"Gelbooru 标签接口暂时不可用（HTTP {status}）",
                                    request=response.request, response=response)
    if status == 429:
        raise ValueError("Gelbooru 标签接口限流（HTTP 429），请稍后重试")
    if status in (401, 403):
        raise ValueError(f"Gelbooru 标签接口拒绝访问（HTTP {status}），请检查 Gelbooru API 账号和作品权限")
    if status != 200:
        raise ValueError(f"Gelbooru 标签接口请求失败（HTTP {status}）")
    try:
        payload = response.json()
    except ValueError:
        raise ValueError("Gelbooru 标签接口未返回 JSON，请检查 API 账号、作品权限或站点验证") from None
    if isinstance(payload, dict):
        if str(payload.get("success")).lower() == "false":
            raise ValueError("Gelbooru 标签接口拒绝请求，请检查 API 账号和作品权限")
        attributes = payload.get("@attributes", {})
        empty = isinstance(attributes, dict) and str(attributes.get("count")) == "0"
        payload = payload.get(kind, [] if empty else None)
    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list):
        raise ValueError("Gelbooru 作品或标签数据格式不正确")
    return payload


def _classify(client, account, names):
    categories = {}
    for start in range(0, len(names), 50):
        group = names[start:start + 50]
        for entry in _records(client, account, "tag", names=" ".join(group), limit=len(group)):
            if isinstance(entry, dict) and entry.get("name") in group:
                categories[entry["name"]] = TAG_TYPES.get(str(entry.get("type", "")).lower(), "general")
    return [Tag(name, categories.get(name, "general")) for name in names]


def gelbooru_metadata(url):
    canonical = normalize_booru_url(url, "Gelbooru")
    if not canonical:
        raise ValueError("请提供 Gelbooru 具体作品网址或 IQDB 的 MD5 作品链接")
    query = parse_qs(urlparse(canonical).query)
    identifier = query.get("id", [None])[0]
    md5 = query.get("md5", [None])[0]
    params = {"id": identifier} if identifier else {"tags": f"md5:{md5}"}
    account = get_account()
    with httpx.Client(timeout=30, proxy=system_proxy(), follow_redirects=False) as client:
        posts = _records(client, account, "post", limit=2, **params)
        raw_tags = _post_tags(posts, identifier, md5)
        tags = _classify(client, account, list(dict.fromkeys(raw_tags.split())))
    return SourceMetadata(canonical, "Gelbooru", tags)


def _post_tags(payload, identifier, md5):
    posts = []
    for post in payload:
        if not isinstance(post, dict) or not re.fullmatch(r"[1-9][0-9]*", str(post.get("id", ""))):
            continue
        image_hash = str(post.get("md5") or PurePosixPath(str(post.get("image") or "")).stem).lower()
        if (identifier and str(post["id"]) == identifier) or (md5 and image_hash == md5):
            posts.append(post)
    if len(posts) != 1:
        raise ValueError("Gelbooru 未返回唯一匹配的作品，请检查作品链接和访问权限")
    raw_tags = posts[0].get("tags")
    if not isinstance(raw_tags, str):
        raise ValueError("Gelbooru 作品未提供有效的标签字段")
    return raw_tags
