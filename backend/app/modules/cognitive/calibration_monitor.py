"""校准监控：从台账回填 outcome，算分层校准，判定是否降级。

**这是 T8 的核心缺口修复**：``calibration_status`` 之前恒为 ``uncalibrated``，
既从不验证也从不降级。本文件做三件事：

1. **回填 outcome**（只回填能得到真值的配对，绝不编造）：
   * ``task_completion_probability``：查 ``TASKS_READ`` 拿任务现状——
     ``done`` → 1.0；``pending/in_progress/postponed`` 且 ``due_at < as_of``
     → 0.0（到期未完成）；未到期 / 已取消 / 任务已不存在 → **跳过不配对**。
   * ``behavior_pattern``：用该推断 ``computed_at`` **之后**同维度同分组的
     后续事件重算实测成功率；后续样本 < ``BEHAVIOR_MIN_FOLLOWUP`` → 跳过。
2. **分层校准**：时段桶 / 证据量桶 / task_type 三个维度分别算 ECE、Brier
   与覆盖率（边际覆盖 ≠ 条件覆盖）。
3. **判定降级**：门槛复用 ``evaluation.contracts`` 的公开常量
   （``ECE_ABS_LIMIT`` / ``COVERAGE_TOLERANCE`` / ``MIN_COVERAGE_SAMPLE``），
   **不重定义**。``CALIBRATED`` 只在真的过门槛时给，默认宁可 ``UNCALIBRATED``。

design note：覆盖率用 ``binned_coverage``（箱内实测率 vs 箱内平均区间）而不是
逐条命中——0/1 结局落在概率空间区间内部恒为假，逐条口径会退化成常数 0。
逐条值仍写进报告的 ``coverage_point_in_interval`` 备查。
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select

from app.kernel.db.database import Database
from app.modules.cognitive.calibration import (
    CALIBRATION_VERSION,
    CalibrationPair,
    IntervalPair,
    binned_coverage,
    brier_score,
    coverage,
    coverage_deviation,
    expected_calibration_error,
    maximum_calibration_error,
    stratify,
)
from app.modules.cognitive.enums import (
    CalibrationStatus,
    InferenceStatus,
    InferenceTaskType,
)
from app.modules.cognitive.features import (
    _WEEKDAYS,
    _hour_bucket,
    _hint_bucket,
    weighted_accuracy,
)
from app.modules.cognitive.models import InferenceLedger
from app.modules.cognitive.sources import (
    EventSourceUnavailable,
    SqlEventSource,
    TASKS_READ,
)
from app.modules.evaluation.contracts import (
    COVERAGE_TOLERANCE,
    ECE_ABS_LIMIT,
    MIN_COVERAGE_SAMPLE,
)

__all__ = [
    "BEHAVIOR_MIN_FOLLOWUP",
    "CALIBRATION_METHOD",
    "DEFAULT_MIN_PAIRS",
    "NOMINAL_COVERAGE",
    "CalibrationMonitor",
    "CalibrationReport",
]

#: 写进 ``CalibrationInfo.method`` 的口径标识（``calibrated`` 时必填）。
CALIBRATION_METHOD = CALIBRATION_VERSION

#: 默认最小配对数。与 ``MIN_COVERAGE_SAMPLE`` 对齐：不到这个量，覆盖率本身没意义。
DEFAULT_MIN_PAIRS = MIN_COVERAGE_SAMPLE

#: 行为规律回填所需的最小后续样本数。
BEHAVIOR_MIN_FOLLOWUP = 5

#: 区间标称水平（与 ``task_completion`` 的 90% 区间一致）。
NOMINAL_COVERAGE = 0.90

#: 单轮最多评估多少条台账记录（防监控自己变成重活）。
MAX_LEDGER_ROWS = 5000

#: 单轮最多评估多少条行为规律（比任务推断贵：每条都要扫事件历史）。
MAX_PATTERN_ROWS = 500

#: 回填行为规律时每用户取多少条历史事件。
BEHAVIOR_EVENT_WINDOW = 2000

#: 回填时视为「仍然开放」的任务状态。
OPEN_TASK_STATUSES = frozenset({"pending", "in_progress", "postponed"})

#: 回填时视为「已完成」的任务状态。
DONE_TASK_STATUSES = frozenset({"done"})


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _finite(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


@dataclass(frozen=True, slots=True)
class _Observation:
    """一条已回填 outcome 的观测（报告的中间表示）。"""

    predicted: float
    outcome: float
    lower: float | None
    upper: float | None
    computed_at: datetime
    evidence_n: int
    task_type: str
    subject_id: str = ""
    #: 产出该推断的 ``model_version``（版本隔离用，见 ``evaluate``）
    model_version: str = ""


@dataclass(frozen=True, slots=True)
class CalibrationReport:
    """一轮校准评估的结果（可观测、可序列化）。"""

    as_of: datetime
    status: CalibrationStatus  # calibrated / uncalibrated / insufficient_data
    ece: float | None
    mce: float | None
    brier: float | None
    coverage: float | None
    coverage_deviation: float | None
    n_pairs: int
    by_stratum: dict[str, dict[str, float | None]]
    downgrade_reasons: tuple[str, ...]
    #: 逐条口径的覆盖率（0/1 结局下通常为 0，仅备查）
    coverage_point_in_interval: float | None = None
    #: 参与覆盖率计算的非空箱数
    coverage_bins: int = 0
    #: 被跳过、未参与配对的台账条数
    skipped: int = 0
    #: 属于**其它 model_version**、未参与判定的配对数（版本隔离）
    other_version_pairs: int = 0
    #: 判定所依据的模型版本
    evaluated_version: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "as_of": self.as_of.isoformat(),
            "status": self.status.value,
            "calibration_version": CALIBRATION_VERSION,
            "method": CALIBRATION_METHOD,
            "ece": self.ece,
            "mce": self.mce,
            "brier": self.brier,
            "coverage": self.coverage,
            "coverage_method": "binned_mean_interval",
            "coverage_point_in_interval": self.coverage_point_in_interval,
            "coverage_bins": self.coverage_bins,
            "coverage_deviation": self.coverage_deviation,
            "nominal_coverage": NOMINAL_COVERAGE,
            "n_pairs": self.n_pairs,
            "evaluated_version": self.evaluated_version,
            "other_version_pairs": self.other_version_pairs,
            "skipped": self.skipped,
            "by_stratum": {
                key: dict(value) for key, value in self.by_stratum.items()
            },
            "downgrade_reasons": list(self.downgrade_reasons),
            "thresholds": {
                "ece_abs_limit": ECE_ABS_LIMIT,
                "coverage_tolerance": COVERAGE_TOLERANCE,
                "min_coverage_sample": float(MIN_COVERAGE_SAMPLE),
            },
        }


def _sample_bucket(n: int) -> str:
    """证据量桶（用推断自己的 ``evidence_sufficiency.n``）。"""

    if n < 5:
        return "n<5"
    if n <= 15:
        return "5-15"
    if n <= 40:
        return "16-40"
    return "n>40"


def _time_bucket(moment: datetime) -> str:
    return _hour_bucket(moment)


def _stratum_labels(dimension: str, events: Sequence[object]) -> list[str | None]:
    """给一段事件打上该维度的分组标签（与 ``features`` 同口径）。

    ``streak`` 依赖**连续失败的历史状态**，只能按整条历史顺序累计后再取
    后缀——这会让「后缀里的标签」带上 ``computed_at`` 之前的失败计数，
    属于已知近似（模块文档已声明）。
    """

    labels: list[str | None] = []
    if dimension == "hour_bucket":
        for event in events:
            moment = _as_utc(getattr(event, "created_at", None))
            labels.append(_time_bucket(moment) if moment else None)
    elif dimension == "weekday":
        for event in events:
            moment = _as_utc(getattr(event, "created_at", None))
            labels.append(_WEEKDAYS[moment.weekday()] if moment else None)
    elif dimension == "hint_reliance":
        for event in events:
            labels.append(_hint_bucket(event))  # type: ignore[arg-type]
    elif dimension == "streak":
        failures = 0
        for event in events:
            if failures >= 3:
                labels.append("3+")
            elif failures >= 2:
                labels.append("2+")
            else:
                labels.append(None)
            failures = 0 if getattr(event, "is_correct", False) else failures + 1
    else:
        labels = [None for _ in events]
    return labels


#: 分层维度：名称 -> 取标签的函数。
_STRATUM_DIMENSIONS = (
    ("time_bucket", lambda item: _time_bucket(item.computed_at)),
    ("sample_bucket", lambda item: _sample_bucket(item.evidence_n)),
    ("task_type", lambda item: item.task_type),
    ("model_version", lambda item: item.model_version),
)


def _undercoverage(coverage_value: float | None) -> bool:
    """欠覆盖：coverage 低于 ``nominal − tolerance``（危险方向）。

    单侧判据的欠覆盖侧。``coverage_value`` 为 ``None`` 时视为不欠覆盖
    （无数据可判，由 ``MIN_COVERAGE_SAMPLE`` 兜住）。
    """

    if coverage_value is None:
        return False
    return coverage_value < NOMINAL_COVERAGE - COVERAGE_TOLERANCE


def _overcoverage(coverage_value: float | None) -> bool:
    """过覆盖：coverage 高于 ``nominal + tolerance``（保守方向，只提示）。"""

    if coverage_value is None:
        return False
    return coverage_value > NOMINAL_COVERAGE + COVERAGE_TOLERANCE


def _interval_pairs(items: Sequence[_Observation]) -> list[IntervalPair]:
    return [
        IntervalPair(
            predicted=item.predicted,
            lower=item.lower,
            upper=item.upper,
            outcome=item.outcome,
        )
        for item in items
        if item.lower is not None and item.upper is not None
    ]


def _strata(observations: Sequence[_Observation]) -> dict[str, dict[str, float | None]]:
    """三个维度分别算 ECE / Brier / 覆盖率；键形如 ``time_bucket:上午6-12``。"""

    table: dict[str, dict[str, float | None]] = {}
    for name, key_of in _STRATUM_DIMENSIONS:
        groups = stratify(observations, key_of)
        for label, items in groups.items():
            if name == "model_version" and not label:
                continue  # 老行/合成观测没有版本号：不硬造一个「空版本」层
            bucket = list(items)  # type: ignore[arg-type]
            pairs = [CalibrationPair(o.predicted, o.outcome) for o in bucket]
            intervals = _interval_pairs(bucket)
            cov: float | None = None
            if intervals:
                cov, _ = binned_coverage(intervals, NOMINAL_COVERAGE)
            table[f"{name}:{label}"] = {
                "n": float(len(bucket)),
                "ece": expected_calibration_error(pairs),
                "brier": brier_score(pairs),
                "coverage": cov,
                "coverage_deviation": coverage_deviation(cov, NOMINAL_COVERAGE),
            }
    return table


def _build_report(
    moment: datetime,
    observations: Sequence[_Observation],
    skipped: int,
    min_pairs: int,
    failure: str | None,
    model_version: str | None = None,
) -> CalibrationReport:
    """按任务书判定树定状态（+ 条件覆盖校验 + **版本隔离**）。

    版本隔离：不同 ``model_version`` 的配对**不得**混在一起算 ECE——换版本后
    旧任务的 active 记录仍在台账里（新版本不会 supersede 别的序列），混池会把
    「上一代模型的坏校准」记到这一代头上。判定只用单一版本，其余版本的条数
    记在 ``other_version_pairs``，并仍出现在 ``by_stratum`` 里供对比。
    """

    versions = sorted({o.model_version for o in observations if o.model_version})
    if model_version is not None:
        current_version: str | None = model_version
    elif versions:
        newest = max(observations, key=lambda o: (o.computed_at, o.model_version))
        current_version = newest.model_version or None
    else:
        current_version = None
    if current_version is None:
        gated = list(observations)
    else:
        gated = [o for o in observations if o.model_version == current_version]
    other_version_pairs = len(observations) - len(gated)

    pairs = [CalibrationPair(o.predicted, o.outcome) for o in gated]
    intervals = _interval_pairs(gated)
    ece = expected_calibration_error(pairs)
    mce = maximum_calibration_error(pairs)
    brier = brier_score(pairs)
    cov, cov_bins = binned_coverage(intervals, NOMINAL_COVERAGE)
    deviation = coverage_deviation(cov, NOMINAL_COVERAGE)
    point_cov, _ = coverage(intervals, NOMINAL_COVERAGE)
    by_stratum = _strata(observations)
    n_pairs = len(gated)

    reasons: list[str] = []
    if failure is not None:
        status = CalibrationStatus.INSUFFICIENT_DATA
        reasons.append(f"监控执行失败：{failure}")
    elif n_pairs < min_pairs:
        status = CalibrationStatus.INSUFFICIENT_DATA
        reasons.append(
            f"配对样本 {n_pairs} < min_pairs={min_pairs}（不足以谈校准）"
        )
    elif ece is None:
        status = CalibrationStatus.INSUFFICIENT_DATA
        reasons.append("ECE 无法计算（无可用的有限数值配对）")
    elif ece > ECE_ABS_LIMIT:
        status = CalibrationStatus.UNCALIBRATED
        reasons.append(f"ece={ece:.4f} > {ECE_ABS_LIMIT}")
    elif _undercoverage(cov) and n_pairs >= MIN_COVERAGE_SAMPLE:
        # **单侧判据**：只惩罚「欠覆盖」（coverage < nominal − tolerance）。
        #
        # 为什么必须单侧：``binned_coverage`` 的取值是 ``k/非空箱数``，
        # 实测非空箱中位数恒为 8，刻度 1/8=0.125 > COVERAGE_TOLERANCE=0.08。
        # 于是 8 箱时 ``k=8``（coverage=1.0，区间最宽、最保守、最不可能骗人）
        # 的偏差是 0.100 → 会被判 uncalibrated；而 ``k=7``（0.875）反而通过。
        # 那等于「惩罚保守、奖励刚好偏一点」，与 16.2 防「假装很确定」的
        # 本意相反。
        #
        # 欠覆盖才是危险方向：模型声称 90% 区间却只覆盖 60%，是在骗人。
        # 过覆盖只是保守（区间宽、信息量低），记录 note 但不降级。
        status = CalibrationStatus.UNCALIBRATED
        reasons.append(
            f"coverage_under={cov:.4f} < "
            f"{NOMINAL_COVERAGE - COVERAGE_TOLERANCE:.4f}"
            f"（nominal={NOMINAL_COVERAGE}, tol={COVERAGE_TOLERANCE}）"
        )
    else:
        status = CalibrationStatus.CALIBRATED
        if _overcoverage(cov):
            # 过覆盖：保守，可接受，但要留痕（区间可能宽到没有信息量）
            reasons.append(
                f"coverage_over={cov:.4f} > "
                f"{NOMINAL_COVERAGE + COVERAGE_TOLERANCE:.4f}"
                "（保守方向，不降级；仅提示区间可能过宽）"
            )
        for key, value in by_stratum.items():
            condition_cov = value.get("coverage")
            size = value.get("n") or 0.0
            # **条件覆盖也走单侧判据**：只罚欠覆盖。
            # 双侧会把「某分层区间偏宽（保守）」当成缺陷降级，与边际层的
            # 方向性错误同源（见 _undercoverage 的注释）。
            if (
                _undercoverage(condition_cov)
                and size >= MIN_COVERAGE_SAMPLE
            ):
                status = CalibrationStatus.UNCALIBRATED
                reasons.append(
                    f"conditional_coverage_under[{key}]: "
                    f"coverage={condition_cov:.4f} < "
                    f"{NOMINAL_COVERAGE - COVERAGE_TOLERANCE:.4f}"
                    f"（n={size:.0f}）"
                )
            elif _overcoverage(condition_cov) and size >= MIN_COVERAGE_SAMPLE:
                reasons.append(
                    f"conditional_coverage_over[{key}]: "
                    f"coverage={condition_cov:.4f}（保守方向，不降级）"
                )

    return CalibrationReport(
        as_of=moment,
        status=status,
        ece=ece,
        mce=mce,
        brier=brier,
        coverage=cov,
        coverage_deviation=deviation,
        n_pairs=n_pairs,
        by_stratum=by_stratum,
        downgrade_reasons=tuple(reasons),
        coverage_point_in_interval=point_cov,
        coverage_bins=cov_bins,
        skipped=skipped,
        other_version_pairs=other_version_pairs,
        evaluated_version=current_version,
    )


class CalibrationMonitor:
    """从台账回填 outcome → 算分层校准 → 判定是否降级。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def evaluate(
        self,
        *,
        as_of: datetime | None = None,
        min_pairs: int = DEFAULT_MIN_PAIRS,
        model_version: str | None = None,
    ) -> CalibrationReport:
        """跑一轮评估。

        任何一步失败都降级为 ``INSUFFICIENT_DATA`` 并在
        ``downgrade_reasons`` 里写明原因——**不得**因为「算不出来」就默认
        ``calibrated``。
        """

        moment = _as_utc(as_of) or datetime.now(UTC)
        threshold = max(1, int(min_pairs))
        observations: list[_Observation] = []
        skipped = 0
        failure: str | None = None
        try:
            async with self._db.session() as session:
                rows = await self._ledger_rows(session, moment)
                if rows:
                    task_obs, task_skipped = await self._task_observations(
                        session, rows, moment
                    )
                    pattern_obs, pattern_skipped = await self._pattern_observations(
                        session, rows
                    )
                    observations = task_obs + pattern_obs
                    skipped = task_skipped + pattern_skipped
        except Exception as exc:  # noqa: BLE001 - 监控失败不得静默放行
            failure = f"{type(exc).__name__}: {exc}"
        return _build_report(
            moment, observations, skipped, threshold, failure, model_version
        )

    # ------------------------------------------------------------- 台账读取
    async def _ledger_rows(self, session, moment: datetime) -> list[InferenceLedger]:
        """取可作为评估对象的台账行（未软删、**当前有效**、不晚于 ``as_of``）。

        只收 ``active``：``stale`` 是「待重算复核」的旧结论，
        ``repository._supersede_active`` 只把 **active** 置 ``superseded``，
        所以 stale 会与新写的 active **并存**。若把 stale 也算进来，同一个任务
        的同一个 outcome 会被计两次（重复样本 → ECE 置信度虚高）。
        """

        stmt = (
            select(InferenceLedger)
            .where(
                InferenceLedger.deleted_at.is_(None),
                InferenceLedger.task_type.in_(
                    [
                        InferenceTaskType.TASK_COMPLETION_PROBABILITY.value,
                        InferenceTaskType.BEHAVIOR_PATTERN.value,
                    ]
                ),
                InferenceLedger.status == InferenceStatus.ACTIVE.value,
                InferenceLedger.computed_at <= moment,
            )
            .order_by(InferenceLedger.computed_at.desc())
            .limit(MAX_LEDGER_ROWS)
        )
        rows = list((await session.execute(stmt)).scalars().all())
        # 双保险：同 (user, series) 理论上只有一条 active；若并发写出两条，
        # 保留最新那条，避免同一主体重复配对。
        latest: dict[tuple[UUID, str], InferenceLedger] = {}
        for row in rows:
            key = (row.user_id, row.series_key)
            kept = latest.get(key)
            if kept is None or (_as_utc(row.computed_at) or moment) > (
                _as_utc(kept.computed_at) or moment
            ):
                latest[key] = row
        return list(latest.values())

    # ------------------------------------------- ① task_completion 的 outcome
    async def _task_observations(
        self, session, rows: Sequence[InferenceLedger], moment: datetime
    ) -> tuple[list[_Observation], int]:
        """按任务现状回填 0/1；拿不到真值一律跳过（不猜）。"""

        targets = [
            row
            for row in rows
            if row.task_type == InferenceTaskType.TASK_COMPLETION_PROBABILITY.value
        ]
        if not targets:
            return [], 0

        wanted: list[UUID] = []
        for row in targets:
            try:
                wanted.append(UUID(str(row.subject_id)))
            except (TypeError, ValueError):
                continue
        if not wanted:
            return [], len(targets)

        stmt = select(
            TASKS_READ.c.id,
            TASKS_READ.c.user_id,
            TASKS_READ.c.status,
            TASKS_READ.c.due_at,
            TASKS_READ.c.completed_at,
        ).where(TASKS_READ.c.id.in_(wanted))
        try:
            task_rows = (await session.execute(stmt)).all()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"读取 planning tasks 失败：{exc}") from exc

        tasks = {(row.user_id, str(row.id)): row for row in task_rows}

        observations: list[_Observation] = []
        skipped = 0
        for row in targets:
            value = row.value_json or {}
            predicted = _finite(value.get("p_done"))
            interval = value.get("interval") or {}
            if predicted is None:
                skipped += 1
                continue
            task = tasks.get((row.user_id, str(row.subject_id)))
            if task is None:
                skipped += 1
                continue
            outcome = self._task_outcome(task, moment)
            if outcome is None:
                skipped += 1
                continue
            observations.append(
                _Observation(
                    predicted=predicted,
                    outcome=outcome,
                    lower=_finite(interval.get("lower")),
                    upper=_finite(interval.get("upper")),
                    computed_at=_as_utc(row.computed_at) or moment,
                    evidence_n=int(row.evidence_n or 0),
                    task_type=row.task_type,
                    subject_id=str(row.subject_id),
                    model_version=str(row.model_version or ""),
                )
            )
        return observations, skipped

    @staticmethod
    def _task_outcome(task, moment: datetime) -> float | None:
        """``done`` → 1.0；到期未完成 → 0.0；其余 → ``None``（跳过）。"""

        status = str(task.status or "").strip().lower()
        if status in DONE_TASK_STATUSES:
            completed = _as_utc(task.completed_at)
            if completed is not None and completed > moment:
                # 完成时间在观测点之后：此刻还不算完成（防前视）
                return None
            return 1.0
        if status in OPEN_TASK_STATUSES:
            due = _as_utc(task.due_at)
            if due is not None and due < moment:
                return 0.0
            return None
        return None

    # ---------------------------------------------- ② behavior_pattern 的 outcome
    async def _pattern_observations(
        self, session, rows: Sequence[InferenceLedger]
    ) -> tuple[list[_Observation], int]:
        """用 ``computed_at`` 之后同维度同分组的后续事件重算实测率。

        ``streak`` 维度的分组标签按整条历史累计后再取后缀（已知近似，
        见 :func:`_stratum_labels`）。后续样本 < ``BEHAVIOR_MIN_FOLLOWUP``
        → 跳过，不配对。
        """

        targets = [
            row
            for row in rows
            if row.task_type == InferenceTaskType.BEHAVIOR_PATTERN.value
        ]
        if not targets:
            return [], 0

        histories: dict[UUID, tuple] = {}
        observations: list[_Observation] = []
        skipped = 0
        for row in targets[:MAX_PATTERN_ROWS]:
            value = row.value_json or {}
            dimension = str(value.get("dimension") or "")
            stratum = str(value.get("stratum") or "")
            predicted = _finite(value.get("observed_rate"))
            stamp = _as_utc(row.computed_at)
            if not dimension or not stratum or predicted is None or stamp is None:
                skipped += 1
                continue

            history = histories.get(row.user_id)
            if history is None:
                history = await self._history(session, row.user_id)
                histories[row.user_id] = history

            labels = _stratum_labels(dimension, history)
            follow = [
                event
                for event, label in zip(history, labels)
                if label == stratum
                and (_as_utc(getattr(event, "created_at", None)) or stamp) > stamp
            ]
            if len(follow) < BEHAVIOR_MIN_FOLLOWUP:
                skipped += 1
                continue

            rate = weighted_accuracy(follow, default=0.0)[0]
            interval = value.get("interval") or {}
            observations.append(
                _Observation(
                    predicted=predicted,
                    outcome=min(1.0, max(0.0, float(rate))),
                    lower=_finite(interval.get("lower")),
                    upper=_finite(interval.get("upper")),
                    computed_at=stamp,
                    evidence_n=int(row.evidence_n or 0),
                    task_type=row.task_type,
                    subject_id=str(row.subject_id),
                    model_version=str(row.model_version or ""),
                )
            )
        return observations, skipped

    async def _history(self, session, user_id: UUID) -> tuple:
        """该用户最近的事件（升序）；事件源不可用 → 空（下游按样本不足跳过）。"""

        try:
            page = await SqlEventSource(session).list_recent_events(
                user_id, limit=BEHAVIOR_EVENT_WINDOW
            )
        except EventSourceUnavailable:
            return ()
        return page.events

