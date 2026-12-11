"""模型适配器公共契约与纯 Python 数据工具。"""

from __future__ import annotations

import importlib.util
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Mapping, Sequence

from eval_worker.records import AttemptRecord

#: IRT 难度的标准尺度：logit（b 参数），越大越难。所有写
#: ``questions.statistical_difficulty`` 的模型都必须显式声明尺度。
IRT_LOGIT_SCALE = "irt_logit"


class MissingDependency(RuntimeError):
    """模型依赖未安装（降级为 skipped，不写库）。"""

    def __init__(self, backend: str, *, module: str, hint: str = "") -> None:
        self.backend = backend
        self.module = module
        self.hint = hint
        message = f"标定后端 {backend!r} 缺少依赖 {module!r}"
        if hint:
            message = f"{message}；安装：{hint}"
        super().__init__(message)


class FitFailed(RuntimeError):
    """依赖在，但模型训练/导出失败（降级为 skipped，不写库）。"""

    def __init__(self, backend: str, *, reason: str) -> None:
        self.backend = backend
        self.reason = reason
        super().__init__(f"标定后端 {backend!r} 拟合失败：{reason}")


@dataclass(frozen=True, slots=True)
class ItemEstimate:
    """单题估计结果。``valid=False`` 时服务端不写任何行。"""

    item_id: str
    difficulty: float | None = None
    sample_size: int = 0
    user_count: int = 0
    metrics: Mapping[str, Any] = field(default_factory=dict)
    valid: bool = True
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class FitOutcome:
    """一次模型拟合的完整产出（含整体降级原因）。"""

    model_name: str
    model_version: str
    scale: str
    estimates: tuple[ItemEstimate, ...] = ()
    metrics: Mapping[str, Any] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    status: str = "ok"
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def module_available(import_name: str) -> bool:
    """``find_spec`` 探测；半残安装/父包缺失一律视为不可用。"""

    try:
        return importlib.util.find_spec(import_name) is not None
    except (ImportError, AttributeError, ModuleNotFoundError, ValueError):
        return False


def sigmoid(value: float) -> float:
    if value >= 0:
        z = math.exp(-value)
        return 1.0 / (1.0 + z)
    z = math.exp(value)
    return z / (1.0 + z)


def latest_responses(responses: Sequence[AttemptRecord]) -> tuple[AttemptRecord, ...]:
    """同一 (user, item) 只保留**最后一次**作答。

    同一账号重复刷同一题不能当作独立证据；IRT 也要求每个 subject-item 至多
    一个响应。若同一用户对同一题既有错误又有正确，取最后一次（最新状态）。
    """

    latest: dict[tuple[str, str], AttemptRecord] = {}
    for item in responses:
        key = (item.user_id, item.question_id)
        current = latest.get(key)
        if current is None or item.created_at >= current.created_at:
            latest[key] = item
    return tuple(latest.values())


def item_stats(
    responses: Sequence[AttemptRecord],
) -> dict[str, tuple[int, int, int]]:
    """question_id → (作答条数, 不同账号数, 正确条数)。"""

    buckets: dict[str, list[Any]] = {}
    for item in responses:
        bucket = buckets.setdefault(item.question_id, [0, set(), 0])
        bucket[0] += 1
        bucket[1].add(item.user_id)
        bucket[2] += 1 if item.correct else 0
    return {
        item_id: (int(values[0]), len(values[1]), int(values[2]))
        for item_id, values in buckets.items()
    }


def eligible_items(
    responses: Sequence[AttemptRecord],
    *,
    min_attempts: int,
    min_users: int,
) -> dict[str, tuple[int, int, int]]:
    """按样本门槛筛出可标定题目。"""

    return {
        item_id: stat
        for item_id, stat in item_stats(responses).items()
        if stat[0] >= min_attempts and stat[1] >= min_users
    }


def insufficient_estimates(
    stats: Mapping[str, tuple[int, int, int]],
    eligible: Mapping[str, tuple[int, int, int]],
) -> list[ItemEstimate]:
    """为样本不足的题目生成 ``valid=False`` 结果（只进报告，不写库）。"""

    output: list[ItemEstimate] = []
    for item_id, (count, users, _correct) in stats.items():
        if item_id in eligible:
            continue
        output.append(
            ItemEstimate(
                item_id=item_id,
                sample_size=count,
                user_count=users,
                valid=False,
                reason="sample_insufficient",
            )
        )
    return output


class CalibrationBackend(ABC):
    """一个标定后端的静态描述 + 拟合入口。"""

    name: ClassVar[str] = "base"
    model_version: ClassVar[str] = "v0"
    scale: ClassVar[str] = IRT_LOGIT_SCALE
    requirement: ClassVar[str] = ""

    @classmethod
    def available(cls) -> bool:
        """依赖是否齐备（不实际 import 重型模块）。"""

        return True

    @abstractmethod
    def fit(
        self,
        responses: Sequence[AttemptRecord],
        *,
        min_attempts: int,
        min_users: int,
        epochs: int,
        seed: int,
    ) -> FitOutcome:
        """训练并返回每题难度；失败抛 :class:`MissingDependency` / :class:`FitFailed`。"""


__all__ = [
    "CalibrationBackend",
    "FitFailed",
    "FitOutcome",
    "IRT_LOGIT_SCALE",
    "ItemEstimate",
    "MissingDependency",
    "eligible_items",
    "insufficient_estimates",
    "item_stats",
    "latest_responses",
    "module_available",
    "sigmoid",
]
