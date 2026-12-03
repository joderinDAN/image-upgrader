"""Normalise free-text image/tag results into filterable reason groups."""
from __future__ import annotations

from .retry import KINDS, classify
from .scope import image_category, tag_category

REASON_LABELS = {
    "multiple_groups": "多个画面组",
    "tag_mismatch": "画面未匹配",
    "tag_unverified": "未核验",
    "content_mismatch": "内容核验未通过",
    "low_similarity": "相似度不足",
    "unsupported_source": "来源不支持自动取图",
    "no_tags": "来源无可用标签",
    "service_status": "查询服务异常",
    **KINDS,
    "other": "其他",
}

IMAGE_ORDER = ("multiple_groups", "content_mismatch", "low_similarity",
               "unsupported_source", "other")
TAG_ORDER = ("multiple_groups", "tag_mismatch", "tag_unverified",
             "low_similarity", "no_tags", "other")
FAILURE_ORDER = ("network", "login", "access", "rate", "service_status", "file", "other")


def _service_status(text):
    return ("服务状态" in text or "SauceNAO 查询失败" in text
            or "IQDB 查询失败" in text)


def image_reason_group(status, reason="", source_errors=()):
    category = image_category(status)
    if category == "manual":
        text = reason or ""
        if "多个不同画面组" in text:
            return "multiple_groups"
        if "保守内容核验" in text:
            return "content_mismatch"
        if "暂不支持自动取图" in text:
            return "unsupported_source"
        if "相似度" in text or "低于" in text:
            return "low_similarity"
        return "other"
    if category == "failed":
        combined = "；".join(value for value in (reason, *source_errors) if value)
        if _service_status(combined):
            return "service_status"
        if status == "名称冲突":
            return "file"
        return classify(combined)
    return None


def tag_reason_group(status, reason=""):
    category = tag_category(status)
    if category == "manual":
        text = reason or ""
        if "多个不同画面组" in text:
            return "multiple_groups"
        if "画面未匹配" in text:
            return "tag_mismatch"
        if "仅读取来源标签，未核验画面" in text:
            return "tag_unverified"
        if "没有相似度达标" in text or "没有≥80%" in text or "相似度" in text:
            return "low_similarity"
        return "other"
    if category == "failed":
        text = reason or ""
        if _service_status(text):
            return "service_status"
        return classify(text)
    return None


def reason_matches(dimension, key, image_status, tag_status, image_reason, tag_reason):
    if dimension == "image":
        category = image_category(image_status)
        return category in ("manual", "failed") and image_reason == key
    category = tag_category(tag_status)
    return category in ("manual", "failed") and tag_reason == key
