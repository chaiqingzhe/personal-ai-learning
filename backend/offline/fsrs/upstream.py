"""上游 py-fsrs 对拍：自研 FSRS-4.5 核 vs 官方 ``fsrs`` 6.x。

为什么需要这个模块：

* 自研核（``builtin.py``）必须能在没有 torch / fsrs 的生产机与 CI 上跑；但
  它是否**忠实实现了 FSRS-4.5** 需要一份独立证据。官方 ``py-fsrs``（MIT，
  无 torch）就是这份证据。
* 对拍口径必须诚实：首步（引入后的第一次复习）S/R 与上游同公式，可以严格
  比对；但上游 6.x 的 ``_next_difficulty`` 已从 4.5 的 ``D - w6*(G-3)`` 改成
  线性阻尼，D 从首步起就不同，并在多步中反馈进 S 公式导致发散。这是**模型
  族差异**，不是实现 bug——报告里写清楚，而不是用放宽阈值掩盖。

隔离边界：本模块只出现在 ``backend/offline/**``。``fsrs`` 在 ``cross_check``
内部才通过 ``importlib`` 懒加载，模块顶层不 import，所以 ``import
offline.fsrs.cli`` 不会把 ``fsrs`` 拉进 ``sys.modules``；生产 ``app/**`` 仍被
``isolation.py`` 禁止 import fsrs。
"""

from __future__ import annotations

import importlib
import importlib.metadata
import importlib.util
import math
import re
from typing import Any, Final, Sequence

from . import builtin
from .records import RatingMappingError, ReviewSequence, elapsed_days

__all__ = [
    "UPSTREAM_INSTALL_HINT",
    "UPSTREAM_MODULE",
    "UPSTREAM_PARAM_COUNT",
    "UPSTREAM_PINNED_RANGE",
    "adapt_45_params",
    "cross_check",
    "upstream_available",
    "upstream_version",
]

#: 上游包名 / import 名（py-fsrs）。
UPSTREAM_MODULE: Final[str] = "fsrs"

#: 对拍锁定的上游版本区间（与 requirements-offline.txt 一致）。
UPSTREAM_PINNED_RANGE: Final[str] = ">=6.0,<7.0"

#: 上游 FSRS-6 参数个数（4.5 的 17 个 + 短期/衰减 4 个）。
UPSTREAM_PARAM_COUNT: Final[int] = 21

#: w20：让上游 ``_DECAY = -w20 = -0.5``、``_FACTOR = 19/81``，与自研核对齐。
_UPSTREAM_DECAY_PARAMETER: Final[float] = 0.5

UPSTREAM_INSTALL_HINT: Final[str] = (
    "未检测到可用的 py-fsrs（fsrs>=6.0,<7.0）。上游对拍只能在离线 venv 里跑：\n"
    "  cd backend\n"
    "  python -m venv .venv-offline\n"
    "  .venv-offline/bin/python -m pip install -r requirements-offline.txt   "
    "# Windows: .venv-offline\\Scripts\\python -m pip install -r requirements-offline.txt\n"
    "requirements-offline.txt 已登记 fsrs>=6.0,<7.0；生产镜像不得安装。"
)

_VERSION_RE: Final = re.compile(r"^(\d+)(?:\.(\d+))?")


def _parse_major_minor(version: str) -> tuple[int, int]:
    match = _VERSION_RE.match(version.strip())
    if match is None:
        raise ValueError(f"无法解析 fsrs 版本号：{version!r}")
    return int(match.group(1)), int(match.group(2) or 0)


def _version_in_range(version: str) -> bool:
    major, minor = _parse_major_minor(version)
    return (6, 0) <= (major, minor) < (7, 0)


def upstream_version() -> str | None:
    """返回已安装的 fsrs 版本号；未安装或无法解析返回 ``None``（不抛错）。"""

    try:
        spec = importlib.util.find_spec(UPSTREAM_MODULE)
    except (ImportError, ValueError):
        return None
    if spec is None:
        return None
    try:
        return importlib.metadata.version(UPSTREAM_MODULE)
    except importlib.metadata.PackageNotFoundError:
        return None


def upstream_available() -> bool:
    """``fsrs`` 是否已安装且版本落在 ``UPSTREAM_PINNED_RANGE`` 内。

    任何探测异常都视为不可用，绝不向上抛——上游缺失时自研路径仍要能跑。
    """

    version = upstream_version()
    if version is None:
        return False
    try:
        return _version_in_range(version)
    except ValueError:
        return False


def adapt_45_params(params: Sequence[float] | None = None) -> tuple[float, ...]:
    """把 17 个 FSRS-4.5 权重映射成上游 21 个参数。

    映射口径（与 ``builtin.py`` 的检索曲线逐项对齐）：

    * ``w0..w16`` 原样透传；
    * ``w17 = w18 = 0.0``：关闭短期稳定性分支（``e^(w17*(...))`` 恒为 1）；
    * ``w19 = 0.0``：短期稳定性的 S 幂次项也归零；
    * ``w20 = 0.5``：使 ``_DECAY = -0.5``、``_FACTOR = 0.9^(-2) - 1 = 19/81``，
      与自研核 ``DECAY/FACTOR`` 完全一致。
    """

    if params is None:
        values = tuple(float(value) for value in builtin.DEFAULT_PARAMS)
    else:
        try:
            values = tuple(float(value) for value in params)
        except (TypeError, ValueError) as exc:
            raise RatingMappingError(f"FSRS 参数无法转成浮点数：{exc}") from exc

    if len(values) != builtin.PARAM_COUNT:
        raise RatingMappingError(
            f"上游对拍需要 {builtin.PARAM_COUNT} 个 FSRS-4.5 权重，收到 {len(values)} 个"
        )
    for index, value in enumerate(values):
        if not math.isfinite(value):
            raise RatingMappingError(f"FSRS 参数第 {index} 项不是有限数：{value!r}")

    return values + (0.0, 0.0, 0.0, _UPSTREAM_DECAY_PARAMETER)


class _Accumulator:
    """逐步差异的最大值累加器（无样本时字段为 ``None``）。"""

    __slots__ = ("_stability", "_retrievability", "_difficulty")

    def __init__(self) -> None:
        self._stability: float | None = None
        self._retrievability: float | None = None
        self._difficulty: float | None = None

    def add(self, stability: float, retrievability: float, difficulty: float) -> None:
        self._stability = (
            stability if self._stability is None else max(self._stability, stability)
        )
        self._retrievability = (
            retrievability
            if self._retrievability is None
            else max(self._retrievability, retrievability)
        )
        self._difficulty = (
            difficulty if self._difficulty is None else max(self._difficulty, difficulty)
        )

    def as_dict(self) -> dict[str, float | None]:
        return {
            "stability_max_rel_diff": (
                None if self._stability is None else round(self._stability, 12)
            ),
            "retrievability_max_abs_diff": (
                None if self._retrievability is None else round(self._retrievability, 12)
            ),
            "difficulty_max_abs_diff": (
                None if self._difficulty is None else round(self._difficulty, 12)
            ),
        }


def _empty_metrics() -> dict[str, float | None]:
    return {
        "stability_max_rel_diff": None,
        "retrievability_max_abs_diff": None,
        "difficulty_max_abs_diff": None,
    }


def _relative_difference(left: float, right: float) -> float:
    scale = max(abs(left), abs(right), 1e-12)
    return abs(left - right) / scale


def _result(
    *,
    available: bool,
    status: str,
    upstream_version_value: str | None,
    samples: int,
    first_step: dict[str, float | None],
    multi_step: dict[str, float | None],
    notes: list[str],
) -> dict[str, Any]:
    return {
        "available": available,
        "status": status,
        "upstream_version": upstream_version_value,
        "samples": samples,
        "first_step": first_step,
        "multi_step": multi_step,
        "notes": notes,
    }


def cross_check(
    sequences: Sequence[ReviewSequence],
    params: Sequence[float] | None = None,
    *,
    desired_retention: float = 0.9,
) -> dict[str, Any]:
    """用同一初始状态、同一 elapsed 序列跑自研核与上游 ``Scheduler`` 并对比。

    返回结构化报告（见任务约定的字段）。上游缺失时返回 ``status="unavailable"``
    并附安装提示，**不抛错**；上游可用但无任何可对拍步骤时返回
    ``status="insufficient_data"``。
    """

    version = upstream_version()

    if not upstream_available():
        return _result(
            available=False,
            status="unavailable",
            upstream_version_value=version,
            samples=0,
            first_step=_empty_metrics(),
            multi_step=_empty_metrics(),
            notes=[UPSTREAM_INSTALL_HINT],
        )

    adapted = adapt_45_params(params)
    values = adapted[: builtin.PARAM_COUNT]

    try:
        module = importlib.import_module(UPSTREAM_MODULE)
        Scheduler = module.Scheduler
        UpstreamCard = module.Card
        Rating = module.Rating
        State = module.State

        scheduler = Scheduler(
            parameters=adapted,
            desired_retention=desired_retention,
            learning_steps=(),
            relearning_steps=(),
            enable_fuzzing=False,
        )
    except Exception as exc:  # noqa: BLE001 - 上游 API 不稳定，统一降级为不可用
        return _result(
            available=True,
            status="unavailable",
            upstream_version_value=version,
            samples=0,
            first_step=_empty_metrics(),
            multi_step=_empty_metrics(),
            notes=[
                f"上游 fsrs 可用但初始化对拍调度器失败：{type(exc).__name__}: {exc}",
                "常见原因：拟合参数超出 py-fsrs 6.x 的权重上下界"
                "（本 PoC 兜底拟合的边界更宽）。可先用 FSRS-4.5 默认参数对拍。",
                UPSTREAM_INSTALL_HINT,
            ],
        )

    first = _Accumulator()
    multi = _Accumulator()
    samples = 0
    short_term_steps = 0
    fractional_steps = 0
    card_index = 0

    try:
        for sequence in sequences:
            records = sequence.records
            if len(records) < 2:
                continue
            card_index += 1

            first_record = records[0]
            state = builtin.introduce(first_record.rating, values)
            card = UpstreamCard(
                card_id=card_index,
                state=State.Review,
                step=None,
                stability=state.stability,
                difficulty=state.difficulty,
                due=first_record.review_time,
                last_review=first_record.review_time,
            )
            previous_time = first_record.review_time

            for step_index, record in enumerate(records[1:]):
                elapsed = elapsed_days(previous_time, record.review_time)
                if elapsed < 1.0:
                    short_term_steps += 1
                if abs(elapsed - round(elapsed)) > 1e-9:
                    fractional_steps += 1

                builtin_retrievability = builtin.retrieval_probability(
                    elapsed, state.stability
                )
                upstream_retrievability = scheduler.get_card_retrievability(
                    card, current_datetime=record.review_time
                )

                next_state = builtin.review(state, record.rating, elapsed, values)
                card, _review_log = scheduler.review_card(
                    card,
                    Rating(record.rating),
                    review_datetime=record.review_time,
                )

                stability_diff = _relative_difference(
                    next_state.stability, float(card.stability)
                )
                retrievability_diff = abs(
                    builtin_retrievability - float(upstream_retrievability)
                )
                difficulty_diff = abs(
                    next_state.difficulty - float(card.difficulty)
                )

                (first if step_index == 0 else multi).add(
                    stability_diff, retrievability_diff, difficulty_diff
                )
                samples += 1
                state = next_state
                previous_time = record.review_time
    except Exception as exc:  # noqa: BLE001 - 对拍失败不应让主流程崩溃
        return _result(
            available=True,
            status="unavailable",
            upstream_version_value=version,
            samples=samples,
            first_step=first.as_dict(),
            multi_step=multi.as_dict(),
            notes=[
                f"上游 fsrs 对拍过程中出错：{type(exc).__name__}: {exc}",
                "已保留出错前采集的样本；主流程（自研核）不受影响。",
            ],
        )

    if samples == 0:
        return _result(
            available=True,
            status="insufficient_data",
            upstream_version_value=version,
            samples=0,
            first_step=first.as_dict(),
            multi_step=multi.as_dict(),
            notes=[
                f"没有可对拍的复习步骤：{len(sequences)} 条序列都少于 2 条记录。",
            ],
        )

    notes = [
        "首步（引入后的第一次复习）的稳定性与检索率与上游走同一公式，"
        "允许浮点运算顺序带来的极小误差；难度从首步起就会不同。",
        "D 更新族差异（上游 FSRS-6 线性阻尼 vs 自研 FSRS-4.5 的 D - w6*(G-3)）："
        "难度每步不同会反馈进下一步的稳定性公式，因此多步 S 会发散。"
        "这是模型族差异，不是实现 bug。",
    ]
    if fractional_steps:
        notes.append(
            f"上游 get_card_retrievability 用 datetime.days 向下取整为整天，自研核"
            f"用连续天数；{fractional_steps} 步为非整天间隔，会额外引入检索率/稳定性差异。"
        )
    if short_term_steps:
        notes.append(
            f"{short_term_steps} 步间隔 <1 天：上游会走 short-term 分支（自研核没有），"
            "这些步的差异不代表长期模型差异。"
        )

    return _result(
        available=True,
        status="ok",
        upstream_version_value=version,
        samples=samples,
        first_step=first.as_dict(),
        multi_step=multi.as_dict(),
        notes=notes,
    )
