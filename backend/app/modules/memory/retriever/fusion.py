"""RRF 融合：把多条路由的排名序列合成一个确定性候选列表。

只做纯计算，不接触数据库、不 import 其他模块：输入是「路由名 → 已按相关
性从高到低排好的 UUID 序列」，输出是带融合分数与各路由贡献的
:class:`FusedCandidate`。同一路由内重复出现的 id 只按第一次出现的名次计分。
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

#: 标准 RRF 的平滑常数；``k`` 越大，排名靠前与靠后的差距越小。
RRF_K = 60


@dataclass(frozen=True, slots=True)
class FusedCandidate:
    """一条融合后的候选及其各路由贡献分。"""

    key: UUID
    score: float
    #: 命中该候选的路由名，按字母序，便于稳定断言与展示。
    routes: tuple[str, ...]
    #: 每个路由贡献的 RRF 分。
    route_scores: dict[str, float]


def _normalize_k(k: Any) -> int:
    """``k`` 非法（非 int / None）或小于 1 时回退 :data:`RRF_K`。"""

    if isinstance(k, bool) or not isinstance(k, int):
        return RRF_K
    return k if k >= 1 else RRF_K


def _normalize_weight(weights: Mapping[str, float] | None, route: str) -> float:
    """缺省 1.0；非数值 / 非有限值 / 负值回退 1.0。"""

    if not weights:
        return 1.0
    try:
        value = float(weights.get(route, 1.0))
    except (TypeError, ValueError):
        return 1.0
    if not math.isfinite(value) or value < 0.0:
        return 1.0
    return value


def reciprocal_rank_fusion(
    ranked: Mapping[str, Sequence[UUID]],
    *,
    k: int = RRF_K,
    weights: Mapping[str, float] | None = None,
) -> list[FusedCandidate]:
    """按标准 RRF 融合多路由排名。

    Args:
        ranked: 路由名 → 已按相关性降序排列的候选 id 序列。
        k: RRF 平滑常数；第 ``rank`` 名贡献 ``weight / (k + rank)``（rank 从 1
            开始）。非法或小于 1 时回退 :data:`RRF_K`。
        weights: 可选的路由权重；缺省 1.0，非法/负值回退 1.0。

    Returns:
        按融合分数降序排列的候选；平分时按 ``str(uuid)`` 升序，保证确定性。
    """

    effective_k = _normalize_k(k)
    scores: dict[UUID, float] = {}
    contributions: dict[UUID, dict[str, float]] = {}

    for route, sequence in (ranked or {}).items():
        weight = _normalize_weight(weights, route)
        seen: set[UUID] = set()
        rank = 0
        for key in sequence:
            if key in seen:
                continue
            seen.add(key)
            rank += 1
            contribution = weight / (effective_k + rank)
            scores[key] = scores.get(key, 0.0) + contribution
            per_route = contributions.setdefault(key, {})
            per_route[route] = per_route.get(route, 0.0) + contribution

    ordered = sorted(scores, key=lambda key: (-scores[key], str(key)))
    return [
        FusedCandidate(
            key=key,
            score=scores[key],
            routes=tuple(sorted(contributions.get(key, {}))),
            route_scores=dict(contributions.get(key, {})),
        )
        for key in ordered
    ]


__all__ = ["RRF_K", "FusedCandidate", "reciprocal_rank_fusion"]
