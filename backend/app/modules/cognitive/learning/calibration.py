"""概率校准（Platt / isotonic），纯 Python 实现。

**为什么需要它**：``behavior_pattern`` 输出的是 Wilson 区间的点估计，
``task_completion`` 输出的是 Logistic 拟合值——两者都**没有经过校准**，
``calibration_status`` 只能是 ``uncalibrated``（A.4/A.8）。校准做的事：
拿历史「预测 vs 结果」配对，学一个单调映射，让「说 0.8 就真有 8 成」。

两个方法（都只学 1 个自由度，样本需求低，适合本项目规模）：

* **Platt scaling**：``p' = sigmoid(a * logit(p) + b)``，牛顿法（IRLS）拟
  合，加 L2；学出 ``a <= 0`` 说明标签反向，退回恒等（宁可不校准也不乱校准）。
* **Isotonic（PAV）**：保序回归，块内取均值、块间单调；完全非参数，
  但小样本容易过拟合，所以只在样本充足且 CV 更好时才选它。

**选型规则（防止「越校准越糟」）**：2 折交叉验证比 Brier，只有严格
更优才替换 identity；样本数低于 ``MIN_SAMPLES`` 一律 identity。
这条规则是「变聪明」的护栏——没证据就不动。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

from app.modules.cognitive.learning import metrics

__all__ = [
    "MIN_SAMPLES",
    "CalibrationChoice",
    "IsotonicModel",
    "PlattParameters",
    "choose_calibration",
    "fit_isotonic",
    "fit_platt",
]

#: 少于这么多配对样本一律不校准（identity），避免过拟合。
MIN_SAMPLES = 200

_PROB_EPS = 1e-6


def _clip(p: float) -> float:
    return min(1.0 - _PROB_EPS, max(_PROB_EPS, float(p)))


def _logit(p: float) -> float:
    value = _clip(p)
    return math.log(value / (1.0 - value))


def _sigmoid(z: float) -> float:
    if z >= 0:
        return 1.0 / (1.0 + math.exp(-z))
    exp_z = math.exp(z)
    return exp_z / (1.0 + exp_z)


@dataclass(frozen=True, slots=True)
class PlattParameters:
    """``p' = sigmoid(slope * logit(p) + intercept)``。"""

    slope: float = 1.0
    intercept: float = 0.0

    def apply(self, p: float) -> float:
        return _sigmoid(self.slope * _logit(p) + self.intercept)

    def as_dict(self) -> dict[str, float]:
        return {"slope": self.slope, "intercept": self.intercept}


def fit_platt(
    y_true: Sequence[int],
    probs: Sequence[float],
    *,
    l2: float = 1.0,
    max_iter: int = 100,
    tol: float = 1e-9,
) -> PlattParameters:
    """牛顿法（IRLS）拟合 Platt 参数；退化时返回恒等映射。"""

    if len(y_true) != len(probs) or not y_true:
        return PlattParameters()

    zs = [_logit(p) for p in probs]
    slope, intercept = 1.0, 0.0
    for _ in range(max_iter):
        g_slope = g_intercept = 0.0
        h_ss = h_si = h_ii = 0.0
        for z, yi in zip(zs, y_true, strict=True):
            q = _sigmoid(slope * z + intercept)
            residual = q - float(yi)
            weight = q * (1.0 - q)
            g_slope += residual * z
            g_intercept += residual
            h_ss += weight * z * z
            h_si += weight * z
            h_ii += weight

        h_ss += l2
        h_ii += l2
        det = h_ss * h_ii - h_si * h_si
        if abs(det) < 1e-12:
            break
        step_slope = (h_ii * g_slope - h_si * g_intercept) / det
        step_intercept = (h_ss * g_intercept - h_si * g_slope) / det
        slope -= step_slope
        intercept -= step_intercept
        if abs(step_slope) + abs(step_intercept) < tol:
            break

    if not math.isfinite(slope) or not math.isfinite(intercept) or slope <= 0.0:
        # 标签与预测反向 / 数值退化：宁可不校准
        return PlattParameters()
    return PlattParameters(slope=slope, intercept=intercept)


@dataclass(frozen=True, slots=True)
class IsotonicModel:
    """保序回归：``points`` 按 x 升序、y 单调不减，块内是加权均值。"""

    points: tuple[tuple[float, float, int], ...] = ()

    def apply(self, p: float) -> float:
        points = self.points
        if not points:
            return _clip(p)
        value = _clip(p)
        if value <= points[0][0]:
            return points[0][1]
        if value >= points[-1][0]:
            return points[-1][1]
        for index in range(1, len(points)):
            x0, y0, _ = points[index - 1]
            x1, y1, _ = points[index]
            if value <= x1:
                if x1 <= x0:
                    return y1
                ratio = (value - x0) / (x1 - x0)
                return y0 + ratio * (y1 - y0)
        return points[-1][1]

    def as_dict(self) -> dict[str, object]:
        return {"points": [[x, y, n] for x, y, n in self.points]}

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> IsotonicModel:
        raw = payload.get("points") or []
        points: list[tuple[float, float, int]] = []
        for item in raw:  # type: ignore[union-attr]
            x, y, n = item
            points.append((float(x), float(y), int(n)))
        return cls(points=tuple(points))


def fit_isotonic(
    y_true: Sequence[int], probs: Sequence[float]
) -> IsotonicModel:
    """PAV（pool adjacent violators）拟合保序回归。"""

    if len(y_true) != len(probs) or not y_true:
        return IsotonicModel()

    pairs = sorted(
        ((_clip(p), int(v)) for p, v in zip(probs, y_true, strict=True)),
        key=lambda item: item[0],
    )
    # 1) 同 x 先聚合，避免重复点破坏单调约束
    grouped: list[tuple[float, float, int]] = []
    for x, value in pairs:
        if grouped and abs(grouped[-1][0] - x) < 1e-12:
            px, py, pn = grouped[-1]
            grouped[-1] = (px, (py * pn + value) / (pn + 1), pn + 1)
        else:
            grouped.append((x, float(value), 1))

    # 2) PAV：违规（前块均值 > 后块均值）就合并
    blocks: list[list[float]] = []
    for x, mean, n in grouped:
        blocks.append([x, mean, float(n)])
        while len(blocks) >= 2 and blocks[-2][1] > blocks[-1][1]:
            x2, y2, n2 = blocks.pop()
            x1, y1, n1 = blocks.pop()
            total = n1 + n2
            blocks.append(
                [
                    (x1 * n1 + x2 * n2) / total,
                    (y1 * n1 + y2 * n2) / total,
                    total,
                ]
            )
    return IsotonicModel(
        points=tuple((x, y, int(n)) for x, y, n in blocks)
    )


@dataclass(frozen=True, slots=True)
class CalibrationChoice:
    """选定的校准器 + 决策依据（写进 ``CalibrationInfo`` 用）。"""

    method: str = "identity"
    platt: PlattParameters | None = None
    isotonic: IsotonicModel | None = None
    cv_brier: float = 0.0
    cv_brier_identity: float = 0.0
    ece_after: float = 0.0
    n: int = 0

    @property
    def calibrated(self) -> bool:
        return self.method != "identity"

    def apply(self, p: float) -> float:
        if self.method == "platt" and self.platt is not None:
            return self.platt.apply(p)
        if self.method == "isotonic" and self.isotonic is not None:
            return self.isotonic.apply(p)
        return _clip(p)

    def as_dict(self) -> dict[str, object]:
        return {
            "method": self.method,
            "platt": self.platt.as_dict() if self.platt else None,
            "isotonic": self.isotonic.as_dict() if self.isotonic else None,
            "cv_brier": self.cv_brier,
            "cv_brier_identity": self.cv_brier_identity,
            "ece_after": self.ece_after,
            "n": self.n,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, object]) -> CalibrationChoice:
        platt_raw = payload.get("platt")
        isotonic_raw = payload.get("isotonic")
        return cls(
            method=str(payload.get("method") or "identity"),
            platt=(
                PlattParameters(
                    slope=float(platt_raw["slope"]),  # type: ignore[index]
                    intercept=float(platt_raw["intercept"]),  # type: ignore[index]
                )
                if isinstance(platt_raw, dict)
                else None
            ),
            isotonic=(
                IsotonicModel.from_dict(isotonic_raw)
                if isinstance(isotonic_raw, dict)
                else None
            ),
            cv_brier=float(payload.get("cv_brier") or 0.0),
            cv_brier_identity=float(payload.get("cv_brier_identity") or 0.0),
            ece_after=float(payload.get("ece_after") or 0.0),
            n=int(payload.get("n") or 0),
        )


def _two_fold_brier(
    y_true: Sequence[int], probs: Sequence[float], fit, apply
) -> float:
    """按奇偶分 2 折：在训练折拟合、在验证折算 Brier。"""

    total_sq = 0.0
    count = 0
    for fold in (0, 1):
        train = [
            i for i in range(len(probs)) if i % 2 == fold
        ]
        valid = [
            i for i in range(len(probs)) if i % 2 != fold
        ]
        if not valid:
            continue
        trainer = fit([y_true[i] for i in train], [probs[i] for i in train])
        for i in valid:
            predicted = apply(trainer, probs[i])
            total_sq += (predicted - y_true[i]) ** 2
            count += 1
    return total_sq / count if count else 0.0


def choose_calibration(
    y_true: Sequence[int],
    probs: Sequence[float],
    *,
    min_samples: int = MIN_SAMPLES,
) -> CalibrationChoice:
    """2 折 CV 选校准器；样本不足或没有显著更优 → identity。"""

    n = len(y_true)
    if n != len(probs) or n == 0:
        return CalibrationChoice(n=n)

    identity_brier = metrics.brier(y_true, probs)
    if n < min_samples:
        return CalibrationChoice(
            method="identity",
            cv_brier=identity_brier,
            cv_brier_identity=identity_brier,
            ece_after=metrics.ece(y_true, probs),
            n=n,
        )

    platt_brier = _two_fold_brier(
        y_true,
        probs,
        lambda ys, ps: fit_platt(ys, ps),
        lambda model, p: model.apply(p),
    )
    isotonic_brier = _two_fold_brier(
        y_true,
        probs,
        lambda ys, ps: fit_isotonic(ys, ps),
        lambda model, p: model.apply(p),
    )

    best_method = "identity"
    best_brier = identity_brier
    for method, value in (
        ("platt", platt_brier),
        ("isotonic", isotonic_brier),
    ):
        if value < best_brier - 1e-6:
            best_method, best_brier = method, value

    if best_method == "identity":
        return CalibrationChoice(
            method="identity",
            cv_brier=identity_brier,
            cv_brier_identity=identity_brier,
            ece_after=metrics.ece(y_true, probs),
            n=n,
        )

    platt = fit_platt(y_true, probs)
    isotonic = fit_isotonic(y_true, probs)
    choice = CalibrationChoice(
        method=best_method,
        platt=platt,
        isotonic=isotonic,
        cv_brier=best_brier,
        cv_brier_identity=identity_brier,
        n=n,
    )
    ece_after = metrics.ece(y_true, [choice.apply(p) for p in probs])
    return CalibrationChoice(
        method=choice.method,
        platt=choice.platt,
        isotonic=choice.isotonic,
        cv_brier=choice.cv_brier,
        cv_brier_identity=choice.cv_brier_identity,
        ece_after=ece_after,
        n=n,
    )
