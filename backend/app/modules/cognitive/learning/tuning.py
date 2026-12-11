"""调参 + 校准：把「学到的参数」限制在可验证的范围内（带护栏）。

流程（每一步都可被测试断言）::

    事件流 → dataset.walk_forward（严格无前视）
          → 对每个候选 min_support 算 Brier/AUC/ECE
          → 选 Brier 最小的候选
          → **护栏**：相对基线改善不到 MIN_BRIER_GAIN 就拒绝，保留原值
          → 对最终预测器做 2 折 CV 校准（Platt / isotonic / identity）

护栏存在的理由：没有它，「学习」就是随机游走——参数每天抖一次，指标噪声
被当成进步。拒绝时报告 ``accepted=False``，下游继续用旧参数。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from app.modules.cognitive.features import EventView
from app.modules.cognitive.learning import dataset, metrics, params
from app.modules.cognitive.learning.calibration import (
    CalibrationChoice,
    choose_calibration,
)

__all__ = [
    "DEFAULT_CANDIDATES",
    "TuningResult",
    "tune",
]

#: 候选支持度门槛（覆盖「几乎不用规律」到「要求很严」）。
DEFAULT_CANDIDATES: tuple[int, ...] = (3, 5, 8, 10, 15, 20, 30)

#: 至少这么多配对样本才谈得上「学习」。
MIN_PAIRS = 400


@dataclass(frozen=True, slots=True)
class TuningResult:
    """一次调参的结论 + 依据。"""

    min_support: int
    baseline_min_support: int
    brier: float
    brier_baseline: float
    auc: float
    ece: float
    n_pairs: int
    accepted: bool
    calibration: CalibrationChoice | None = None
    candidate_metrics: dict[int, dict[str, float]] = field(default_factory=dict)
    notes: tuple[str, ...] = ()

    @property
    def gain(self) -> float:
        return self.brier_baseline - self.brier

    def as_dict(self) -> dict[str, object]:
        return {
            "min_support": self.min_support,
            "baseline_min_support": self.baseline_min_support,
            "brier": self.brier,
            "brier_baseline": self.brier_baseline,
            "gain": self.gain,
            "auc": self.auc,
            "ece": self.ece,
            "n_pairs": self.n_pairs,
            "accepted": self.accepted,
            "calibration": (
                self.calibration.as_dict() if self.calibration else None
            ),
            "candidates": {
                str(key): value for key, value in self.candidate_metrics.items()
            },
            "notes": list(self.notes),
        }

    def to_learned_params(self, *, trained_at: str | None = None) -> params.LearnedParams:
        """转成可落盘的学习产物（校准器一并带上）。"""

        return params.LearnedParams(
            trained_at=trained_at,
            min_support=self.min_support,
            calibration=(
                self.calibration.as_dict() if self.calibration else None
            ),
            metrics={
                "brier": self.brier,
                "brier_baseline": self.brier_baseline,
                "auc": self.auc,
                "ece": self.ece,
                "n_pairs": float(self.n_pairs),
            },
            n_pairs=self.n_pairs,
            accepted=self.accepted,
            notes=self.notes,
        )


def _collect(
    histories: Sequence[Sequence[EventView]],
    *,
    candidates: Sequence[int],
    min_history: int,
    max_pairs: int,
) -> tuple[list[int], dict[int, list[float]]]:
    """一趟遍历同时算出所有候选的概率序列（避免重复 walk-forward）。"""

    labels: list[int] = []
    probs: dict[int, list[float]] = {value: [] for value in candidates}
    for events in histories:
        samples = dataset.build_samples(events)
        if len(samples) <= min_history:
            continue
        for stats, sample in dataset.walk_forward(
            samples, min_history=min_history
        ):
            labels.append(1 if sample.is_correct else 0)
            for value in candidates:
                probs[value].append(stats.rate(sample, min_support=value))
            if len(labels) >= max_pairs:
                return labels, probs
    return labels, probs


def tune(
    histories: Sequence[Sequence[EventView]],
    *,
    candidates: Sequence[int] = DEFAULT_CANDIDATES,
    baseline_min_support: int = params.DEFAULT_MIN_SUPPORT,
    min_history: int = dataset.MIN_HISTORY,
    max_pairs: int = 50_000,
) -> TuningResult:
    """在历史数据上调 ``min_support`` 并拟合校准器。"""

    unique = tuple(sorted({int(item) for item in candidates} | {baseline_min_support}))
    labels, probs = _collect(
        histories,
        candidates=unique,
        min_history=min_history,
        max_pairs=max_pairs,
    )
    n = len(labels)
    if n < MIN_PAIRS:
        return TuningResult(
            min_support=baseline_min_support,
            baseline_min_support=baseline_min_support,
            brier=0.0,
            brier_baseline=0.0,
            auc=0.5,
            ece=0.0,
            n_pairs=n,
            accepted=False,
            notes=(f"样本不足（{n} < {MIN_PAIRS}），保留原参数",),
        )

    candidate_metrics = {
        value: metrics.evaluate(labels, values) for value, values in probs.items()
    }
    baseline_brier = candidate_metrics[baseline_min_support]["brier"]
    best_value = min(
        candidate_metrics, key=lambda item: candidate_metrics[item]["brier"]
    )
    best_brier = candidate_metrics[best_value]["brier"]

    # 护栏（产品级，别只看指标）：
    # Brier 会系统性奖励「少用规律」——`min_support` 越大，规律越少，预测越
    # 接近全局率，在弱信号数据上 Brier 反而更低。若放任指标选参数，学习会
    # 一路把门槛推高直到把规律关掉（实测随机数据最优是 30）。
    # 所以只允许**朝更敏感方向**移动，且必须显著更好：
    #   * best < baseline 且改善 >= MIN_BRIER_GAIN → 接受
    #   * best >= baseline → 保持基线（拒绝「学成更保守」）
    accepted = (
        best_value < baseline_min_support
        and best_brier <= baseline_brier - params.LearnedParams.MIN_BRIER_GAIN
    )
    chosen = best_value if accepted else baseline_min_support
    chosen_probs = probs[chosen]
    choice = choose_calibration(labels, chosen_probs)
    after = metrics.evaluate(labels, [choice.apply(p) for p in chosen_probs])

    notes: list[str] = [
        f"候选 {len(unique)} 个，最优 min_support={best_value}（Brier {best_brier:.4f}）",
        f"基线 min_support={baseline_min_support}（Brier {baseline_brier:.4f}）",
        (
            (
                f"护栏通过：min_support {baseline_min_support}→{chosen}，"
                f"改善 {baseline_brier - best_brier:.4f}"
                if accepted
                else (
                    "护栏拒绝：最优候选更保守（会关掉规律），保留基线参数"
                    if best_value > baseline_min_support
                    else "护栏拒绝：改善不足，保留基线参数"
                )
            )
        ),
        f"校准选择 {choice.method}（CV Brier {choice.cv_brier:.4f}，"
        f"ECE {metrics.ece(labels, chosen_probs):.4f} → {choice.ece_after:.4f}）",
    ]
    return TuningResult(
        min_support=chosen,
        baseline_min_support=baseline_min_support,
        brier=best_brier if accepted else baseline_brier,
        brier_baseline=baseline_brier,
        auc=candidate_metrics[chosen]["auc"],
        ece=after["ece"],
        n_pairs=n,
        accepted=accepted,
        calibration=choice,
        candidate_metrics=candidate_metrics,
        notes=tuple(notes),
    )
