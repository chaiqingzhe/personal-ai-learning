"""字面文本相似度薄封装（阶段 3B 治理 / 冲突检测）。

本文件是**全仓唯一允许 import ``rapidfuzz`` 的地方**，业务模块只能通过这里
的 ``normalize_text`` / ``similarity`` / ``is_near_duplicate`` 间接使用它，不得
直接依赖 rapidfuzz（见 ``docs/memory/reuse-evaluation.md`` 的 D1/D3 裁决）。

边界说明：这里只做**字面级**比较，不是语义判定。中文同义改写（「可导一定连续
但不一定可微…」vs「导数与微分的定义…」）实测只有 ~43 分，可能被误判为无关。
因此调用方必须把本模块当作「重复提交 / 错别字」级别的近重复检测器，语义近重复
仍属于 embedding 的职责，两者不可混用。

空串与纯空白是正常输入而非异常：``similarity`` 返回 0.0，``is_near_duplicate``
返回 ``False``，任何情况下都不抛异常。
"""

from __future__ import annotations

import math
import unicodedata
from typing import TypeGuard

from rapidfuzz import fuzz

#: 近重复默认阈值（0..100）。低于它只算「相似」，不算「重复」。
DEFAULT_THRESHOLD = 95.0


def normalize_text(text: str) -> str:
    """NFKC 规范化 → 折叠空白 → 去首尾 → casefold。

    ``NFKC`` 把全角字母/数字、连字与兼容字符折叠成常见形式（``Ａ`` → ``A``、
    ``ﬁ`` → ``fi``）；``split()`` 把任意连续空白（含全角空格 ``\\u3000``）折叠
    成单个半角空格；``casefold`` 做大小写无关比较。空输入返回 ``""``。
    """

    if not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    return " ".join(normalized.split()).strip().casefold()


def _is_real_number(value: object) -> TypeGuard[float]:
    """True for ``int``/``float`` but not ``bool`` (a bool is not a threshold)."""

    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _clamp_threshold(threshold: object) -> float:
    """Clamp a threshold to ``[0, 100]``; invalid values fall back to default."""

    if not _is_real_number(threshold):
        return DEFAULT_THRESHOLD
    value = float(threshold)
    if math.isnan(value):
        return DEFAULT_THRESHOLD
    return max(0.0, min(100.0, value))


def _score(left_normalized: str, right_normalized: str) -> float:
    """``fuzz.WRatio`` on already-normalized text, clamped to ``[0, 100]``."""

    return max(0.0, min(100.0, float(fuzz.WRatio(left_normalized, right_normalized))))


def similarity(left: str, right: str) -> float:
    """Return literal similarity in ``0..100`` (0.0 when either side is blank)."""

    left_text = normalize_text(left)
    right_text = normalize_text(right)
    if not left_text or not right_text:
        return 0.0
    return _score(left_text, right_text)


def is_near_duplicate(
    left: str,
    right: str,
    *,
    threshold: float = DEFAULT_THRESHOLD,
) -> bool:
    """True when literal similarity reaches ``threshold`` (blank ⇒ ``False``).

    ``threshold`` is clamped to ``[0, 100]``; non-numeric / NaN thresholds fall
    back to :data:`DEFAULT_THRESHOLD`.
    """

    limit = _clamp_threshold(threshold)
    left_text = normalize_text(left)
    right_text = normalize_text(right)
    if not left_text or not right_text:
        return False
    return _score(left_text, right_text) >= limit


__all__ = [
    "DEFAULT_THRESHOLD",
    "is_near_duplicate",
    "normalize_text",
    "similarity",
]
