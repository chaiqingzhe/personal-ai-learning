"""BKT（Bayesian Knowledge Tracing）纯 Python 实现 + 坐标上升极大似然。

开源参考：pyBKT（[CAHLR/xBKT](https://github.com/CAHLR/xBKT) 系）用
numpy/scipy 做 EM；本项目不引依赖。

**为什么这里是网格坐标上升而不是 EM**：手写 EM 的 forward-backward 极易
在「ξ 是否为联合概率」「第一步是否该转移」上出错（本项目实测两种错法都会
把 P(T) 推到饱和、log 似然反降）。EM 的单调性是理论保证，一旦实现有偏就
变成「越迭代越差」且难以察觉。这里改用**坐标上升 + 局部网格，目标函数直接
是 log 似然，只接受严格改进**——单调性由构造保证，可被测试直接验证。

四个可学习参数（钳制到 [0.01, 0.99]）：

======  ================================================
P(L0)   初始已掌握概率
P(T)    每次作答后「未掌握 → 掌握」的转移概率
P(G)    未掌握却答对的概率（guess）
P(S)    已掌握却答错的概率（slip）
======  ================================================

**用途边界（DP-6，硬约束）**：BKT 后验只能当**特征 / 基线对照**——

* 与规则模型比 AUC / Brier，证明「学到的参数真的更准」
* 把 ``P(correct)`` 喂给校准层做融合

**永不**把 BKT 后验写进 ``inference_ledger.value`` 当权威掌握度。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace

__all__ = [
    "BKTParams",
    "fit",
    "fit_sequences",
    "log_likelihood",
    "predict_correct",
]

_LOW = 0.01
_HIGH = 0.99
_FLOOR = 1e-300


def _clamp(value: float) -> float:
    if not math.isfinite(value):
        return _LOW
    return min(_HIGH, max(_LOW, value))


@dataclass(frozen=True, slots=True)
class BKTParams:
    """BKT 四参数。"""

    p_init: float = 0.3
    p_transit: float = 0.1
    p_guess: float = 0.2
    p_slip: float = 0.1

    def clamped(self) -> BKTParams:
        return BKTParams(
            p_init=_clamp(self.p_init),
            p_transit=_clamp(self.p_transit),
            p_guess=_clamp(self.p_guess),
            p_slip=_clamp(self.p_slip),
        )

    def as_dict(self) -> dict[str, float]:
        return {
            "p_init": self.p_init,
            "p_transit": self.p_transit,
            "p_guess": self.p_guess,
            "p_slip": self.p_slip,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> BKTParams:
        return cls(
            p_init=float(payload.get("p_init", 0.3)),
            p_transit=float(payload.get("p_transit", 0.1)),
            p_guess=float(payload.get("p_guess", 0.2)),
            p_slip=float(payload.get("p_slip", 0.1)),
        ).clamped()


def _emission(params: BKTParams, observation: int) -> tuple[float, float]:
    """``(未掌握下观测的似然, 掌握下观测的似然)``。"""

    if observation == 1:
        return params.p_guess, 1.0 - params.p_slip
    return 1.0 - params.p_guess, params.p_slip


def _forward(
    params: BKTParams, sequence: Sequence[int]
) -> tuple[list[list[float]], float]:
    """scaling 前向：返回逐步归一化的 alpha（可直接当后验）与 log 似然。

    **第一个观测之前不做转移**：``P(L0)`` 的语义是「作答前已掌握」，
    若第一步也转移，``P(L0)`` 与 ``P(T)`` 就不可辨识，拟合会把学习率推到饱和。
    """

    alpha = [1.0 - params.p_init, params.p_init]
    log_likelihood = 0.0
    stored: list[list[float]] = []
    for index, observation in enumerate(sequence):
        if index > 0:
            alpha = [
                alpha[0] * (1.0 - params.p_transit),
                alpha[0] * params.p_transit + alpha[1],
            ]
        emit = _emission(params, observation)
        alpha = [alpha[0] * emit[0], alpha[1] * emit[1]]
        scale = alpha[0] + alpha[1]
        if scale <= _FLOOR:
            scale = _FLOOR
        alpha = [alpha[0] / scale, alpha[1] / scale]
        log_likelihood += math.log(scale)
        stored.append(alpha)
    return stored, log_likelihood


def log_likelihood(
    params: BKTParams, sequences: Sequence[Sequence[int]]
) -> float:
    """全部序列的对数似然（拟合的目标函数，可被测试直接断言）。"""

    total = 0.0
    for sequence in sequences:
        if sequence:
            total += _forward(params, sequence)[1]
    return total


#: 每个参数的局部网格宽度（相对当前值的比例）。
_STEP_SCHEDULE: tuple[float, ...] = (0.5, 0.25, 0.12, 0.06)

#: 每个参数每轮的候选点个数（含端点）。
_GRID_POINTS = 7


def _candidates(current: float, width: float) -> list[float]:
    span = max(width, 0.02)
    low = max(_LOW, current - span)
    high = min(_HIGH, current + span)
    if high <= low:
        return [current]
    return [
        low + (high - low) * index / (_GRID_POINTS - 1)
        for index in range(_GRID_POINTS)
    ]


def fit_sequences(
    sequences: Sequence[Sequence[int]],
    *,
    init: BKTParams | None = None,
    rounds: int = 6,
    max_sequences: int = 400,
) -> tuple[BKTParams, float]:
    """坐标上升搜索四参数；返回 ``(params, log_likelihood)``。

    **单调性由构造保证**：只有 log 似然严格上升才接受候选，
    所以返回值的似然一定 >= 初值，可被测试逐轮断言。
    大样本按 ``max_sequences`` 截断（按给定顺序，调用方负责打散）。
    """

    usable = [list(item) for item in sequences if item][:max_sequences]
    if not usable:
        return (init or BKTParams()).clamped(), 0.0

    best = (init or BKTParams()).clamped()
    best_ll = log_likelihood(best, usable)
    names = ("p_init", "p_transit", "p_guess", "p_slip")

    for width in _STEP_SCHEDULE[:rounds]:
        improved = False
        for name in names:
            current = getattr(best, name)
            for candidate in _candidates(current, width * current or width):
                trial = replace(best, **{name: _clamp(candidate)})
                trial_ll = log_likelihood(trial, usable)
                if trial_ll > best_ll + 1e-9:
                    best, best_ll = trial, trial_ll
                    improved = True
        if not improved:
            break
    return best, best_ll


def fit(
    sequence: Sequence[int] | Sequence[Sequence[int]],
    **kwargs: object,
) -> tuple[BKTParams, float]:
    """便捷入口：单序列或序列列表都接受。"""

    if sequence and isinstance(sequence[0], int):
        sequences: list[Sequence[int]] = [sequence]  # type: ignore[list-item]
    else:
        sequences = list(sequence)  # type: ignore[arg-type]
    return fit_sequences(sequences, **kwargs)  # type: ignore[arg-type]


def predict_correct(params: BKTParams, history: Sequence[int]) -> float:
    """给定历史作答，预测「下一次答对」的概率。

    先做一步转移（每次作答后都可能学会），再按 guess / slip 合成。
    """

    if not history:
        mastered = params.p_init
    else:
        alphas, _ = _forward(params, history)
        # alphas[-1] == [P(未掌握), P(掌握)]，顺序别写反（写反会让
        # 「连对」预测概率低于「连错」，是实测踩过的坑）
        not_learned, learned = alphas[-1]
        mastered = not_learned * params.p_transit + learned
    mastered = _clamp(mastered)
    return mastered * (1.0 - params.p_slip) + (1.0 - mastered) * params.p_guess
