from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import imagehash
import numpy as np
from PIL import Image

from .core import Candidate, Picture
from .sources import source_priority
from .image_io import normalized_image as normalized, original_ratio


@dataclass(frozen=True)
class CandidateAssessment:
    phash_distance: int
    dhash_distance: int
    ratio_error: float
    pixel_error: float
    matched: bool


def assess(first: Path, second: Path, group=False) -> CandidateAssessment:
    with normalized(first) as a, normalized(second) as b:
        ratio_error = abs(original_ratio(b) / original_ratio(a) - 1)
        phash = int(imagehash.phash(a) - imagehash.phash(b))
        dhash = int(imagehash.dhash(a) - imagehash.dhash(b))
        small_a = np.asarray(a.resize((128, 128), Image.Resampling.LANCZOS), dtype=np.float32)
        small_b = np.asarray(b.resize((128, 128), Image.Resampling.LANCZOS), dtype=np.float32)
        error = float(np.abs(small_a - small_b).mean() / 255)
    bound, pixel_bound = (4, .03) if group else (6, .05)
    return CandidateAssessment(phash, dhash, ratio_error, error,
                               ratio_error <= .01 + 1e-12 and phash <= bound and dhash <= bound and error <= pixel_bound)


def choose_candidate(local: Picture, candidates: list[Candidate], assessor=None):
    compare = assessor or assess
    if candidates and all((candidate.width, candidate.height) == (local.width, local.height)
                          for candidate in candidates):
        return None, "分辨率相同", "来源图片与本地图片分辨率完全相同，保留本地图", []
    evidence = [compare(local.path, candidate.local_path) for candidate in candidates]
    matched = [i for i, result in enumerate(evidence) if result.matched]
    if not matched:
        return None, "待人工", "候选画面未通过保守内容核验", evidence
    groups: list[list[int]] = []
    for index in matched:
        for group in groups:
            if compare(candidates[group[0]].local_path, candidates[index].local_path, group=True).matched:
                group.append(index)
                break
        else:
            groups.append([index])
    if len(groups) != 1:
        return None, "待人工", "存在多个不同画面组，无法明确对应图片", evidence
    eligible = [i for i in groups[0] if candidates[i].width >= local.width and candidates[i].height >= local.height
                and (candidates[i].width > local.width or candidates[i].height > local.height)]
    if not eligible:
        if any((candidates[i].width, candidates[i].height) == (local.width, local.height) for i in groups[0]):
            return None, "分辨率相同", "明确匹配的来源与本地图分辨率相同，无更大候选", evidence
        return None, "无需替换", "明确匹配的候选均未满足尺寸条件", evidence
    selected = max(eligible, key=lambda i: (candidates[i].width * candidates[i].height,
                   -source_priority(candidates[i].platform, candidates[i].similarity), candidates[i].similarity, -i))
    return candidates[selected], "可替换", "画面明确且尺寸提升", evidence
