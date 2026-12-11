"""FSRS 只读建议（A5）：只在任务/响应里记「建议下次复习时间/间隔」。

V1 的生产调度仍是 ``planning.intervals`` 的固定间隔（CONTRACTS §5 / §6）：
``due_at`` 只能由调度器写，FSRS **绝不**写 ``due_at``。本模块只把一条带版本
的建议放进任务 ``payload`` 或接口响应：

    {
      "review_suggestion": {
        "algorithm": "fsrs_shadow",
        "model_version": "fsrs-4.5-shadow-v1",
        "params_version": "fsrs_params:absent(offline_poc)",
        "interval_days": 8,
        "suggested_at": "...",
        "next_review_at": "...",
        "source": "offline_fsrs_params" | "fixed_interval_fallback"
      }
    }

离线 FSRS PoC 产出真实参数后，调用方把 ``interval_days`` 传入即可；参数缺失时
回落到 V1 固定间隔，并在 ``source`` 明确标注，不伪造 FSRS 计算。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from app.modules.planning.domain import ensure_utc, utcnow
from app.modules.planning.intervals import (
    DEFAULT_INTERVAL_SCALE,
    DEFAULT_INTERVALS_DAYS,
    effective_interval_days,
)

FSRS_SHADOW_ALGORITHM = "fsrs_shadow"
#: 离线 PoC 版本锁；与 `backend/offline/fsrs/` 的算法版本对齐后升级。
FSRS_SHADOW_MODEL_VERSION = "fsrs-4.5-shadow-v1"
#: ``fsrs_params`` 表在 V1 不存在（DOMAIN_MAP 已标注），故参数来源显式标注。
FSRS_PARAMS_VERSION = "fsrs_params:absent(offline_poc)"
PAYLOAD_KEY = "review_suggestion"

SOURCE_OFFLINE_PARAMS = "offline_fsrs_params"
SOURCE_FIXED_FALLBACK = "fixed_interval_fallback"


@dataclass(frozen=True, slots=True)
class ReviewSuggestion:
    """一条只读的复习建议；不含 ``due_at``，调用方不得据此改任务期限。"""

    interval_days: int
    suggested_at: datetime
    next_review_at: datetime
    source: str
    algorithm: str = FSRS_SHADOW_ALGORITHM
    model_version: str = FSRS_SHADOW_MODEL_VERSION
    params_version: str = FSRS_PARAMS_VERSION

    def to_payload(self) -> dict[str, Any]:
        return {
            "algorithm": self.algorithm,
            "model_version": self.model_version,
            "params_version": self.params_version,
            "interval_days": int(self.interval_days),
            "suggested_at": self.suggested_at.isoformat(),
            "next_review_at": self.next_review_at.isoformat(),
            "source": self.source,
        }


def suggest_review_interval(
    *,
    now: datetime | None = None,
    step: int = 0,
    interval_days: int | None = None,
    intervals: Sequence[int] = DEFAULT_INTERVALS_DAYS,
    scale: float = DEFAULT_INTERVAL_SCALE,
) -> ReviewSuggestion:
    """生成复习建议。

    ``interval_days`` 由离线 FSRS 参数给出时直接使用；否则回落固定间隔表，
    并在 ``source`` 标注 ``fixed_interval_fallback``。
    """

    moment = ensure_utc(now or utcnow())
    if interval_days is None:
        days = effective_interval_days(step, tuple(intervals), scale)
        source = SOURCE_FIXED_FALLBACK
    else:
        days = max(1, int(interval_days))
        source = SOURCE_OFFLINE_PARAMS
    return ReviewSuggestion(
        interval_days=days,
        suggested_at=moment,
        next_review_at=moment + timedelta(days=days),
        source=source,
    )


def with_review_suggestion(
    payload: Mapping[str, Any] | None,
    suggestion: ReviewSuggestion,
) -> dict[str, Any]:
    """返回**新** payload（含建议），不修改入参、不写 ``due_at``。

    任务 ``due_at`` 归调度器所有；本函数只增 ``review_suggestion`` 键，
    调用方把它写进任务 ``payload`` 或响应体即可，不得用它覆盖 ``due_at``。
    """

    merged = dict(payload or {})
    merged[PAYLOAD_KEY] = suggestion.to_payload()
    return merged


__all__ = [
    "FSRS_PARAMS_VERSION",
    "FSRS_SHADOW_ALGORITHM",
    "FSRS_SHADOW_MODEL_VERSION",
    "PAYLOAD_KEY",
    "ReviewSuggestion",
    "SOURCE_FIXED_FALLBACK",
    "SOURCE_OFFLINE_PARAMS",
    "suggest_review_interval",
    "with_review_suggestion",
]
