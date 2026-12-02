from __future__ import annotations

from dataclasses import dataclass, field

from .core import Candidate, Picture

TAG_SOURCE_PRIORITY = {"Danbooru": 0, "Gelbooru": 1}


@dataclass(frozen=True)
class Tag:
    value: str
    category: str = "general"
    translation: str = ""

    @property
    def text(self):
        return f"{self.category}:{self.value}" if self.category in ("artist", "character", "copyright") else self.value


@dataclass
class SourceMetadata:
    source_url: str
    platform: str
    tags: list[Tag] = field(default_factory=list)
    scope: str = "图片级标签"


@dataclass(frozen=True)
class TagOptions:
    similarity: float = 80
    query_interval: float = 8


@dataclass
class TagResult:
    picture: Picture
    status: str = "未处理"
    reason: str = ""
    tags: list[Tag] = field(default_factory=list)
    source_url: str = ""
    platform: str = ""
    scope: str = ""
    similarity: float = 0
    evidence: list = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    source_results: list = field(default_factory=list)
    sidecar_hash: str = ""
    manual: bool = False
    search_engine: str = "SauceNAO"


def unique_lines(lines):
    return list(dict.fromkeys(line.strip() for line in lines if line.strip()))


def tag_from_text(text):
    category, separator, value = text.partition(":")
    return Tag(value, category) if separator and category in ("artist", "character", "copyright") else Tag(text)


def danbooru_metadata(url, payload):
    tags = []
    for category in ("artist", "character", "copyright", "general"):
        tags.extend(Tag(value, category) for value in str(payload.get(f"tag_string_{category}") or "").split())
    return SourceMetadata(url, "Danbooru", tags)
