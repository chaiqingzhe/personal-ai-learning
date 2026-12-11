"""校准与覆盖率指标（纯 Python，无 numpy/scipy）。

**为什么需要本文件**（任务书 T8 / 11 章）：审计确认 ``calibration_status``
恒为 ``uncalibrated``，但**没有任何逻辑根据实际表现改它**——系统自称
「未校准」，却从不验证、也从不降级。要改这个状态，先必须有可复现的
度量口径；本文件只做这件事，**不做 I/O、不碰数据库**。

口径要点：

* 空输入一律返回 ``None``（**不是 0**）。0 会被读成「完美校准」，这与
  「没有数据」在语义上完全相反，是本项目反复踩过的坑。
* ECE / MCE / 可靠性曲线都用**等宽分箱**；ECE 按箱内样本量加权，
  MCE 取最大单箱偏差（比 ECE 更保守，记录用）。
* ``coverage`` 逐条判定「实际结果是否落在区间内」；对 0/1 结局 + 概率空间
  区间，逐条命中率会退化成常数（0），所以另给 ``binned_coverage``：
  先按预测分箱、再用**箱内实测率**作为真值的离线代理（与项目书 16.2
  「区间实际覆盖真值的比例」同口径）。监控用后者，两者都在报告里。
* 分层（``stratify``）是「边际覆盖 ≠ 条件覆盖」的落地方式：同一批配对
  按维度切开分别算 ECE / 覆盖率，才能发现「整体还行、某个时段全错」。

所有函数对退化输入（单箱、空箱、极端概率 0/1、lower>upper）都不崩。
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass

__all__ = [
    "BIN_COUNT",
    "CALIBRATION_VERSION",
    "CalibrationPair",
    "IntervalPair",
    "ReliabilityBin",
    "binned_coverage",
    "brier_score",
    "coverage",
    "coverage_deviation",
    "expected_calibration_error",
    "log_loss",
    "maximum_calibration_error",
    "reliability_curve",
    "stratify",
]

#: 度量口径版本。改动分箱/加权方式必须升版本，否则跨版本数字不可比。
#: 校准口径版本。
#:
#: **v2**：覆盖率判据从「双侧偏差」改为**单侧欠覆盖**。原因：``binned_coverage``
#: 的取值是 ``k/非空箱数``，实测非空箱中位数恒为 8，刻度 1/8=0.125 大于
#: ``COVERAGE_TOLERANCE=0.08``，导致 ``coverage=1.0``（区间最宽、最保守）
#: 的偏差 0.100 被判失败，而 ``coverage=0.875`` 反而通过——奖励「刚好偏一点」、
#: 惩罚保守，方向与 16.2 防「假装很确定」相反。
#:
#: 判定规则变更属于「口径变化」，按任务书 12 章必须升版本号，否则跨版本
#: 的校准状态不可比。
CALIBRATION_VERSION = "calibration-v2"

#: 默认分箱数（等宽）。
BIN_COUNT = 10

_LOG_EPS = 1e-12


@dataclass(frozen=True, slots=True)
class CalibrationPair:
    """一对 (预测, 实际结果)。"""

    predicted: float  # 预测概率/率
    outcome: float  # 实际 0 或 1（行为规律可用后续实测率，见模块文档）
    stratum: str = "all"  # 分层标签（时段桶 / 样本量桶 / task_type）


@dataclass(frozen=True, slots=True)
class IntervalPair:
    """带区间的预测：``(predicted, lower, upper, outcome)``。

    单独立一个 dataclass 而不是塞进 :class:`CalibrationPair`，是因为
    「有没有区间」决定能不能算覆盖率——混在一起会让「区间缺失」被静默
    当成「区间无限宽」，覆盖率虚高。
    """

    predicted: float
    lower: float
    upper: float
    outcome: float
    stratum: str = "all"


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    """一个等宽分箱的统计量（``[lower, upper)``，最后一箱右闭）。"""

    lower: float
    upper: float
    count: int
    mean_predicted: float
    mean_outcome: float

    @property
    def gap(self) -> float:
        """``|实测 − 预测|``，即该箱的校准偏差。"""

        return abs(self.mean_outcome - self.mean_predicted)


def _finite(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


def _clip01(value: float) -> float:
    return min(1.0, max(0.0, value))


def _check_bins(bins: int) -> int:
    if not isinstance(bins, int) or bins < 1:
        raise ValueError("bins 必须是 >=1 的整数")
    return bins


def _point_pairs(
    pairs: Iterable[CalibrationPair] | None,
) -> list[tuple[float, float]]:
    """清洗配对：丢弃非数值/非有限项，预测与结果都夹到 ``[0, 1]``。"""

    cleaned: list[tuple[float, float]] = []
    for item in pairs or ():
        predicted = _finite(getattr(item, "predicted", None))
        outcome = _finite(getattr(item, "outcome", None))
        if predicted is None or outcome is None:
            continue
        cleaned.append((_clip01(predicted), _clip01(outcome)))
    return cleaned


def brier_score(pairs: Iterable[CalibrationPair] | None) -> float | None:
    """Brier 分数：``mean[(p − y)²]``，越小越好；空输入返回 ``None``。"""

    cleaned = _point_pairs(pairs)
    if not cleaned:
        return None
    return sum((predicted - outcome) ** 2 for predicted, outcome in cleaned) / len(
        cleaned
    )


def log_loss(pairs: Iterable[CalibrationPair] | None) -> float | None:
    """二元交叉熵（自然对数）；``p`` 夹到 ``[eps, 1-eps]`` 防 log(0)。"""

    cleaned = _point_pairs(pairs)
    if not cleaned:
        return None
    total = 0.0
    for predicted, outcome in cleaned:
        prob = min(1.0 - _LOG_EPS, max(_LOG_EPS, predicted))
        total += -(
            outcome * math.log(prob) + (1.0 - outcome) * math.log1p(-prob)
        )
    return total / len(cleaned)


def _bucket_index(predicted: float, bins: int) -> int:
    return min(int(_clip01(predicted) * bins), bins - 1)


def reliability_curve(
    pairs: Iterable[CalibrationPair] | None, bins: int = BIN_COUNT
) -> tuple[ReliabilityBin, ...]:
    """可靠性曲线：只返回**非空**箱，按箱下标升序。

    空箱不返回（而不是返回 count=0 的箱）：空箱的 ``mean_*`` 没有定义，
    填 0 会在画图与加权时引入虚假点。
    """

    count = _check_bins(bins)
    cleaned = _point_pairs(pairs)
    if not cleaned:
        return ()

    buckets: dict[int, list[tuple[float, float]]] = {}
    for predicted, outcome in cleaned:
        buckets.setdefault(_bucket_index(predicted, count), []).append(
            (predicted, outcome)
        )

    width = 1.0 / count
    curve: list[ReliabilityBin] = []
    for index in sorted(buckets):
        items = buckets[index]
        size = len(items)
        curve.append(
            ReliabilityBin(
                lower=index * width,
                upper=min(1.0, (index + 1) * width),
                count=size,
                mean_predicted=sum(p for p, _ in items) / size,
                mean_outcome=sum(y for _, y in items) / size,
            )
        )
    return tuple(curve)


def expected_calibration_error(
    pairs: Iterable[CalibrationPair] | None, bins: int = BIN_COUNT
) -> float | None:
    """ECE = ``Σ (n_b / N) · |实测率_b − 平均预测_b|``；空输入 ``None``。"""

    curve = reliability_curve(pairs, bins)
    if not curve:
        return None
    total = sum(item.count for item in curve)
    if total <= 0:  # pragma: no cover - curve 保证 count>=1
        return None
    return sum(item.gap * item.count for item in curve) / total


def maximum_calibration_error(
    pairs: Iterable[CalibrationPair] | None, bins: int = BIN_COUNT
) -> float | None:
    """MCE = ``max_b |实测率_b − 平均预测_b|``；空输入 ``None``。"""

    curve = reliability_curve(pairs, bins)
    if not curve:
        return None
    return max(item.gap for item in curve)


def coverage(
    pairs_with_interval: Iterable[IntervalPair] | None, nominal: float
) -> tuple[float | None, int]:
    """逐条覆盖率：结果是否落在 ``[lower, upper]`` 内。

    返回 ``(覆盖率, 参与配对数)``；无有效配对返回 ``(None, 0)``。
    ``lower > upper`` 时自动交换（不抛错：上游写反了也照样能评估，避免
    因为一个字段顺序把整轮监控打断）。

    **对 0/1 结局的局限**：概率空间区间装不下 0 或 1，逐条命中率通常为 0。
    需要「区间覆盖率」的业务口径时用 :func:`binned_coverage`。
    """

    if not 0.0 < float(nominal) < 1.0:
        raise ValueError("nominal 必须在 (0, 1) 开区间内")

    hits = 0
    total = 0
    for item in pairs_with_interval or ():
        lower = _finite(getattr(item, "lower", None))
        upper = _finite(getattr(item, "upper", None))
        outcome = _finite(getattr(item, "outcome", None))
        if lower is None or upper is None or outcome is None:
            continue
        low, high = (lower, upper) if lower <= upper else (upper, lower)
        total += 1
        if low <= outcome <= high:
            hits += 1
    if total == 0:
        return None, 0
    return hits / total, total


def binned_coverage(
    pairs_with_interval: Iterable[IntervalPair] | None,
    nominal: float,
    bins: int = BIN_COUNT,
) -> tuple[float | None, int]:
    """分箱覆盖率：箱内**实测率**是否落在箱内**平均区间**里。

    这是项目书 16.2「区间实际覆盖真值的比例」的离线代理（与
    ``evaluation.metrics.posterior_coverage`` 同口径，此处独立实现）：
    0/1 结局落在概率空间区间内部的概率恒为 0，逐条比对没有信息量。

    返回 ``(覆盖率, 非空箱数)``；无有效配对返回 ``(None, 0)``。
    """

    if not 0.0 < float(nominal) < 1.0:
        raise ValueError("nominal 必须在 (0, 1) 开区间内")

    count = _check_bins(bins)
    buckets: dict[int, list[tuple[float, float, float]]] = {}
    for item in pairs_with_interval or ():
        predicted = _finite(getattr(item, "predicted", None))
        lower = _finite(getattr(item, "lower", None))
        upper = _finite(getattr(item, "upper", None))
        outcome = _finite(getattr(item, "outcome", None))
        if predicted is None or lower is None or upper is None or outcome is None:
            continue
        low, high = (lower, upper) if lower <= upper else (upper, lower)
        buckets.setdefault(_bucket_index(predicted, count), []).append(
            (_clip01(outcome), _clip01(low), _clip01(high))
        )

    if not buckets:
        return None, 0

    hits = 0
    for items in buckets.values():
        size = len(items)
        observed = sum(y for y, _, _ in items) / size
        mean_low = sum(low for _, low, _ in items) / size
        mean_high = sum(high for _, _, high in items) / size
        if min(mean_low, mean_high) <= observed <= max(mean_low, mean_high):
            hits += 1
    return hits / len(buckets), len(buckets)


def coverage_deviation(coverage_value: float | None, nominal: float) -> float | None:
    """覆盖率与标称质量的**绝对**偏差（项目书 16.2：≤ 8 个百分点）。"""

    if coverage_value is None:
        return None
    value = _finite(coverage_value)
    if value is None:
        return None
    return abs(_clip01(value) - float(nominal))


def stratify(
    pairs: Iterable[object] | None,
    key_of: Callable[[object], str] | None = None,
) -> dict[str, tuple[object, ...]]:
    """按 ``key_of(item)`` 分层；``key_of`` 省略时读 ``item.stratum``。

    返回 ``dict[分层标签, 该层配对元组]``，键按字典序排序（可复现）。
    """

    if key_of is None:

        def key_of(item: object) -> str:  # type: ignore[misc]
            label = getattr(item, "stratum", "all")
            return str(label) if label is not None else "all"

    grouped: dict[str, list[object]] = {}
    for item in pairs or ():
        label = str(key_of(item))
        grouped.setdefault(label, []).append(item)
    return {label: tuple(grouped[label]) for label in sorted(grouped)}
