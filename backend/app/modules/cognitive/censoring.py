"""DP-9 删失派生（任务完成时间的右删失与观测下界）。

规则来源：``docs/cognitive/audit/02-data-quality.md`` §6。原文要求
「认知侧派生并版本化」，且明确 **不得把 ``None`` 当作 ``False``**（那会系统性
低估完成概率，方向固定）。

三种状态：

============  ======================================================
``censored``  含义
============  ======================================================
``False``     已观测到完成，``observed_hours`` 是真实耗时
``True``      到期未完成（右删失），``observed_hours`` 只是**下界**
``None``      未到期 / 不可判定，既不删失也没有观测
============  ======================================================

``available=False`` 表示**派生所需字段本身缺失**（``created_at`` 或
``due_at``），此时 ``censored`` 必须保持 ``None``，调用方须
``abstained(reason=censoring_unavailable)`` 而不是静默降级。

时间一律 UTC：所有入参先归一到 UTC；**naive datetime 直接抛 ``ValueError``**。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

__all__ = [
    "CENSORING_VERSION",
    "DONE_STATUS",
    "OPEN_TASK_STATUSES",
    "CensoringResult",
    "derive_censoring",
    "to_utc",
]

#: 删失派生口径版本；必须并入 ``feature_version``。
CENSORING_VERSION = "censor-v1"

#: 「未完成」的开放状态集合。
OPEN_TASK_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "postponed"}
)

#: 已完成状态码。
DONE_STATUS = "done"


@dataclass(frozen=True, slots=True)
class CensoringResult:
    """一次删失派生的结果（不可变、可序列化）。"""

    available: bool
    censored: bool | None
    observed_hours: float | None
    censoring_version: str = CENSORING_VERSION
    reason: str | None = None

    @property
    def is_lower_bound(self) -> bool:
        return self.censored is True

    @property
    def usable_as_duration(self) -> bool:
        return (
            self.available
            and self.censored is False
            and self.observed_hours is not None
        )


def to_utc(value: datetime, *, field: str = "datetime") -> datetime:
    """归一为 UTC aware；naive 抛 ``ValueError``。"""

    if not isinstance(value, datetime):
        raise TypeError(f"{field} 必须是 datetime，收到 {type(value).__name__}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(
            f"{field} 必须带时区（naive datetime 不接受）"
        )
    return value.astimezone(UTC)


def _normalize_status(status: str | None) -> str:
    if not isinstance(status, str):
        return ""
    return status.strip().lower()


def derive_censoring(
    *,
    due_at: datetime | None,
    completed_at: datetime | None,
    status: str,
    created_at: datetime | None,
    as_of: datetime,
) -> CensoringResult:
    """按 02 报告 §6 派生删失标记。

    判定顺序（**严格按此顺序，前面的规则优先**）：

    1. ``created_at is None`` 或 ``due_at is None`` → ``available=False``、
       ``censored=None``，``reason`` 说明缺哪个字段；
    2. ``status == "done"`` 且 ``completed_at is not None`` → ``censored=False``；
    3. ``due_at < as_of`` 且 ``status ∈ {pending, in_progress, postponed}`` →
       ``censored=True``（右删失，``observed_hours`` 是下界）；
    4. 其余 → ``censored=None``（尚未到期）。
    """

    missing: list[str] = []
    if created_at is None:
        missing.append("created_at")
    if due_at is None:
        missing.append("due_at")
    if missing:
        return CensoringResult(
            available=False,
            censored=None,
            observed_hours=None,
            reason=(
                "派生删失所需字段缺失："
                + "、".join(missing)
                + "；censored 保持 None，调用方须"
                " abstained(reason=censoring_unavailable)"
            ),
        )

    created = to_utc(created_at, field="created_at")
    due = to_utc(due_at, field="due_at")
    moment = to_utc(as_of, field="as_of")
    normalized = _normalize_status(status)

    if normalized == DONE_STATUS and completed_at is not None:
        finished = to_utc(completed_at, field="completed_at")
        hours = (finished - created).total_seconds() / 3600.0
        note = None
        if hours < 0.0:
            hours = 0.0
            note = "completed_at 早于 created_at，耗时已钳到 0.0（数据异常）"
        return CensoringResult(
            available=True,
            censored=False,
            observed_hours=hours,
            reason=note,
        )

    if due < moment and normalized in OPEN_TASK_STATUSES:
        hours = (moment - created).total_seconds() / 3600.0
        if hours < 0.0:
            hours = 0.0
        return CensoringResult(
            available=True,
            censored=True,
            observed_hours=hours,
            reason="到期未完成：observed_hours 只是观测下界，不是真实耗时",
        )

    reason = None
    if normalized == DONE_STATUS and completed_at is None:
        reason = "status=done 但 completed_at 缺失，无法判定耗时"
    elif due >= moment:
        reason = "任务尚未到期，既不删失也不可判定"
    return CensoringResult(
        available=True,
        censored=None,
        observed_hours=None,
        reason=reason,
    )
