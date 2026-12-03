"""Classify image/tag states and match the left-list filter."""
from __future__ import annotations

from .batch_store import FAILED_STATUSES, PENDING_STATUSES
from .tag_store import TAG_PENDING as TAG_PENDING_STATUSES

IMAGE_DONE = {"已替换", "无需替换", "分辨率相同", "未找到来源", "已跳过", "已恢复"}
IMAGE_FAILED = set(FAILED_STATUSES)
IMAGE_MANUAL = {"待人工"}
IMAGE_PENDING = set(PENDING_STATUSES)

TAG_DONE = {"已保存", "无可用标签"}
TAG_FAILED = {"失败"}
TAG_MANUAL = {"待人工"}
TAG_PENDING = set(TAG_PENDING_STATUSES)

SCOPED_TAG_WORK = TAG_PENDING | TAG_FAILED | TAG_MANUAL

_FILTER_CATEGORY = {1: "pending", 2: "done", 3: "manual", 4: "failed"}


def _category(status, done, failed, manual, pending):
    if status in done:
        return "done"
    if status in failed:
        return "failed"
    if status in manual:
        return "manual"
    if status in pending:
        return "pending"
    # Missing/unknown state is conservative: keep it out of "done".
    return "pending"


def image_category(status):
    return _category(status, IMAGE_DONE, IMAGE_FAILED, IMAGE_MANUAL, IMAGE_PENDING)


def tag_category(status):
    return _category(status, TAG_DONE, TAG_FAILED, TAG_MANUAL, TAG_PENDING)


def needs_work(image_status, tag_status, mode):
    if mode == "image":
        return image_category(image_status) != "done"
    if mode == "tag":
        return tag_category(tag_status) != "done"
    return image_category(image_status) != "done" or tag_category(tag_status) != "done"


def filter_matches(image_status, tag_status, mode, group):
    """Filter groups: 0 all, 1 pending, 2 done, 3 manual, 4 failed."""
    if group == 0:
        return True
    image = image_category(image_status)
    tag = tag_category(tag_status)
    if mode == "image":
        return image == _FILTER_CATEGORY[group]
    if mode == "tag":
        return tag == _FILTER_CATEGORY[group]
    if group == 2:
        return image == "done" and tag == "done"
    target = _FILTER_CATEGORY[group]
    # Combined mode matches either dimension, so a failure does not hide a
    # pending tag (or the other way around).
    return target in (image, tag)
