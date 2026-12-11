"""Beta 分布纯 Python 数学工具（认知算法内部使用）。

**来源说明**：本文件的 ``_beta_continued_fraction`` / ``beta_cdf`` /
``beta_ppf`` / ``beta_interval`` 四个函数是
``app/modules/attempts/estimator.py``（``ESTIMATOR_VERSION = "beta-v1"``）
同名纯函数的**复制**，按模块边界纪律要求不得 ``import
app.modules.attempts``，故在此保留一份独立实现。行为与原实现一致：

* ``beta_cdf`` 用正则化不完全 Beta 函数 ``I_x(a, b)``（Lentz 连分式，
  在 ``x < (a+1)/(a+b+2)`` 时直接展开、否则用对称式 ``1 - I_{1-x}(b, a)``）；
* ``beta_ppf`` 对 CDF 做二分（保证单调，200 次迭代 / 1e-10 容差）；
* ``beta_interval`` 返回 ``mass`` 可信区间的等尾分位（默认 90%）。

无 numpy / scipy / sklearn 依赖。
"""

from __future__ import annotations

import math

__all__ = [
    "CREDIBLE_MASS",
    "beta_cdf",
    "beta_interval",
    "beta_ppf",
    "clamp",
]

#: 默认可信质量（90% 等尾区间）。
CREDIBLE_MASS = 0.90


def clamp(value: float, low: float, high: float) -> float:
    """把 ``value`` 夹到 ``[low, high]``。"""

    return low if value < low else high if value > high else value


def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    """Lentz 连分式（Lentz/NR ``betacf``），用于正则化不完全 Beta。

    来源：``app/modules/attempts/estimator.py::_beta_continued_fraction``。
    """

    max_iter = 300
    eps = 3.0e-12
    fpmin = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < fpmin:
        d = fpmin
    d = 1.0 / d
    h = d
    for m in range(1, max_iter + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < fpmin:
            d = fpmin
        c = 1.0 + aa / c
        if abs(c) < fpmin:
            c = fpmin
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < eps:
            break
    return h


def beta_cdf(x: float, a: float, b: float) -> float:
    """正则化不完全 Beta 函数 ``I_x(a, b)``（即 Beta 分布的 CDF）。

    来源：``app/modules/attempts/estimator.py::beta_cdf``。
    """

    if a <= 0.0 or b <= 0.0:
        raise ValueError("Beta 参数必须为正")
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    log_front = (
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    front = math.exp(log_front)
    if x < (a + 1.0) / (a + b + 2.0):
        return front * _beta_continued_fraction(a, b, x) / a
    return 1.0 - front * _beta_continued_fraction(b, a, 1.0 - x) / b


def beta_ppf(q: float, a: float, b: float, *, tolerance: float = 1e-10) -> float:
    """Beta 分布分位数（对 CDF 二分，保证单调）。

    来源：``app/modules/attempts/estimator.py::beta_ppf``。
    """

    if not 0.0 < q < 1.0:
        raise ValueError("q 必须在 (0, 1)")
    low, high = 0.0, 1.0
    for _ in range(200):
        middle = (low + high) / 2.0
        if beta_cdf(middle, a, b) < q:
            low = middle
        else:
            high = middle
        if high - low < tolerance:
            break
    return (low + high) / 2.0


def beta_interval(
    a: float,
    b: float,
    *,
    mass: float = CREDIBLE_MASS,
) -> tuple[float, float]:
    """``Beta(a, b)`` 的等尾可信区间（默认 ``[5%, 95%]``）。

    来源：``app/modules/attempts/estimator.py::beta_interval``。
    参数非正时退化为 ``(0.0, 1.0)``（最大不确定）。
    """

    if a <= 0.0 or b <= 0.0:
        return 0.0, 1.0
    tail = (1.0 - mass) / 2.0
    return beta_ppf(tail, a, b), beta_ppf(1.0 - tail, a, b)