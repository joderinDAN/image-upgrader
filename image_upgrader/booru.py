"""Concrete work URLs for the additional boards returned by IQDB."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

BOORU_SITES = {
    "Gelbooru": ("gelbooru.com",),
    "yande.re": ("yande.re",),
    "Konachan": ("konachan.com", "konachan.net"),
}


def normalize_booru_url(url, platform):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or parsed.username or parsed.password:
        return None
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if host not in BOORU_SITES.get(platform, ()):
        return None
    if platform == "Gelbooru":
        query = parse_qs(parsed.query)
        if parsed.path not in ("/", "/index.php") or query.get("page") != ["post"]:
            return None
        identifier = (query.get("id") or [""])[0]
        if query.get("s") == ["view"] and re.fullmatch(r"[1-9]\d*", identifier):
            return f"https://gelbooru.com/index.php?page=post&s=view&id={identifier}"
        md5 = (query.get("md5") or [""])[0]
        if query.get("s") == ["list"] and re.fullmatch(r"[a-fA-F0-9]{32}", md5):
            return f"https://gelbooru.com/index.php?page=post&s=list&md5={md5.lower()}"
        return None
    match = re.match(r"/post/show/([1-9]\d*)(?:/|$)", parsed.path)
    return f"https://{host}/post/show/{match.group(1)}" if match else None
