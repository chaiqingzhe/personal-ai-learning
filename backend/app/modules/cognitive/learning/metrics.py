"""离线评估指标（纯 Python，无 numpy / scipy）。

「模型有没有变聪明」必须可度量。这里只实现四件事：

* **判别力**：AUC（Mann-Whitney U，秩和法，O(n log n)，并列取平均秩）
* **准确度**：Brier score（越低越好）、log loss
* **可信度**：ECE + 可靠性曲线（等宽分箱）
* **汇总**：``evaluate`` 一次给出全部指标

**为什么 ECE 是主指标**：认知输出会被上层拿来排优先级，
「判别力高但过度自信」比「判别力一般但诚实」更危险——A.8 要求
``calibration_status != uncalibrated`` 时必须给 ECE，本文件就是它的产地。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

__all__ = [
    "ReliabilityBin",
    "auc",
    "brier",
    "calibration_report",
    "ece",
    "evaluate",
    "log_loss",
]

_EPS = 1e-12


def _pairs(
    y_true: Sequence[int], probs: Sequence[float]
) -> list[tuple[float, int]]:
    if len(y_true) != len(probs):
        raise ValueError("y_true 与 probs 长度必须一致")
    return [(float(p), int(y)) for p, y in zip(probs, y_true, strict=True)]


def auc(y_true: Sequence[int], probs: Sequence[float]) -> float:
    """ROC AUC（并列分数取平均秩）。只有单一类时返回 0.5（无信息）。"""

    pairs = _pairs(y_true, probs)
    n_pos = sum(1 for _, y in pairs if y == 1)
    n_neg = len(pairs) - n_pos
    if n_pos == 0 or n_neg == 0:
        return 0.5

    ordered = sorted(pairs, key=lambda item: item[0])
    rank_sum_pos = 0.0
    index = 0
    total = len(ordered)
    while index < total:
        end = index
        while end + 1 < total and ordered[end + 1][0] == ordered[index][0]:
            end += 1
        # 并列组共用平均秩（1-based）
        average_rank = (index + 1 + end + 1) / 2.0
        for cursor in range(index, end + 1):
            if ordered[cursor][1] == 1:
                rank_sum_pos += average_rank
        index = end + 1

    u_stat = rank_sum_pos - n_pos * (n_pos + 1) / 2.0
    return u_stat / (n_pos * n_neg)


def brier(y_true: Sequence[int], probs: Sequence[float]) -> float:
    """Brier score：``mean((p - y)^2)``，0 最好、1 最差。"""

    pairs = _pairs(y_true, probs)
    if not pairs:
        return 0.0
    return sum((p - y) ** 2 for p, y in pairs) / len(pairs)


def log_loss(y_true: Sequence[int], probs: Sequence[float]) -> float:
    """二元 log loss（概率裁剪到 [eps, 1-eps]，避免 log(0)）。"""

    pairs = _pairs(y_true, probs)
    if not pairs:
        return 0.0
    total = 0.0
    for p, y in pairs:
        clipped = min(1.0 - _EPS, max(_EPS, p))
        total -= math.log(clipped) if y == 1 else math.log(1.0 - clipped)
    return total / len(pairs)


@dataclass(frozen=True, slots=True)
class ReliabilityBin:
    """可靠性曲线的一个分箱。"""

    lower: float
    upper: float
    count: int
    mean_predicted: float
    mean_actual: float

    @property
    def gap(self) -> float:
        return abs(self.mean_predicted - self.mean_actual)


def calibration_report(
    y_true: Sequence[int], probs: Sequence[float], *, bins: int = 10
) -> tuple[ReliabilityBin, ...]:
    """等宽分箱的可靠性曲线（首箱含 0、末箱含 1）。空箱不输出。"""

    pairs = _pairs(y_true, probs)
    if not pairs or bins < 1:
        return ()
    buckets: list[list[tuple[float, int]]] = [[] for _ in range(bins)]
    for p, y in pairs:
        idx = int(min(bins - 1, max(0.0, p) * bins))
        buckets[idx].append((p, y))
    result: list[ReliabilityBin] = []
    for idx, bucket in enumerate(buckets):
        if not bucket:
            continue
        n = len(bucket)
        result.append(
            ReliabilityBin(
                lower=idx / bins,
                upper=(idx + 1) / bins,
                count=n,
                mean_predicted=sum(p for p, _ in bucket) / n,
                mean_actual=sum(y for _, y in bucket) / n,
            )
        )
    return tuple(result)


def ece(y_true: Sequence[int], probs: Sequence[float], *, bins: int = 10) -> float:
    """期望校准误差：各箱 ``|mean_pred - mean_actual|`` 按样本量加权。"""

    pairs = _pairs(y_true, probs)
    if not pairs:
        return 0.0
    curve = calibration_report(y_true, probs, bins=bins)
    total = len(pairs)
    return sum(item.gap * item.count for item in curve) / total


def evaluate(
    y_true: Sequence[int], probs: Sequence[float], *, bins: int = 10
) -> dict[str, float]:
    """一次给出全部指标（供报告与护栏判定）。"""

    return {
        "n": float(len(y_true)),
        "auc": auc(y_true, probs),
        "brier": brier(y_true, probs),
        "log_loss": log_loss(y_true, probs),
        "ece": ece(y_true, probs, bins=bins),
    }
