"""pyBKT 影子预测（A5）：带版本的预测 → 后续独立作答 → 三档基线比较。

三条硬边界（与 ``docs/A-后端与学习资源接入.md`` A5 / CONTRACTS §6 对齐）：

1. **旁路只读**：本模块只写 ``shadow_predictions``；不读也不写
   ``user_knowledge_states`` / ``tasks`` / 画像，绝不改 ``due_at``。
2. **只采独立作答**：结果回填只接受 E1/E4/E5 且未看解析
   （``viewed_solution_before_answer=False``）、提示等级 L0/L1 的事件；
   自评（E6 主观）、E2/E3（看解析/提示后作答）一律排除。
3. **版本锁**：每条预测固化 ``model_version`` / ``feature_version`` /
   ``predicted_at``，后补结果不重算预测；同一个 ``model_version`` 才可比较。

模型口径（V1 影子，不训练）：

* 维度 = ``knowledge_point_id``（单技能）；同一 (用户, 考点) 的历史作答按时间
  前向更新 BKT 隐状态，预测下一次作答正确概率；
* ``pyBKT`` 未安装时使用**默认参数前向推理**（``bkt_default_forward``），
  ``model_version`` 仍锁 ``pybkt>=1.5,<2``，等离线拟合后替换参数而不改表结构；
* 基线 = 同考点历史正确率的 Laplace 平滑 ``(correct+1)/(n+2)``，命名
  ``laplace_rate``，用于和三档（seqEnd5 / queNum5 / double_cold）比较。

三档阈值直接引用项目书/CONTRACTS §6 的数值（在 ``evaluation.contracts`` 里
有权威常量）；本模块不 import 该离线模块（边界规则只允许 contracts），
数值在此复制并由 ``tests/modules/test_shadow_predictions.py`` 断言与
``evaluation.contracts`` 一致，防止漂移。
"""

from __future__ import annotations

import importlib.util
import logging
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from importlib import metadata
from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID

logger = logging.getLogger(__name__)

#: 惰性缓存的 pyBKT 模型（固定默认参数，不拟合；进程内复用）。
_PYBKT_MODEL: tuple[BktParams, Any] | None = None
_PYBKT_LOCK = threading.RLock()

from sqlalchemy import String, cast, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Unauthorized
from app.modules.attempts import models
from app.modules.attempts.shadow_models import ShadowPrediction
from app.modules.attempts.timeutil import as_utc

# ---------------------------------------------------------------------------
# 版本锁
# ---------------------------------------------------------------------------
PYBKT_VERSION_RANGE = ">=1.5,<2"
#: requirements-eval.txt 锁定值（2026-12-08 安装验证通过）。
PYBKT_PINNED_VERSION = "1.5.0"
SHADOW_MODEL_NAME = "pybkt_shadow"
SHADOW_MODEL_VERSION = (
    f"{SHADOW_MODEL_NAME}:pybkt=={PYBKT_PINNED_VERSION}:bkt_forward_v1"
)
#: pyBKT 不可用时的降级实现版本（纯 Python 前向公式，默认参数）。
SHADOW_FALLBACK_MODEL_VERSION = (
    f"{SHADOW_MODEL_NAME}:pybkt{PYBKT_VERSION_RANGE}:bkt_forward_v1_fallback"
)
SHADOW_FEATURE_VERSION = "kp_single_skill:v1"
ENGINE_PYBKT = "pybkt"
ENGINE_FALLBACK = "bkt_default_forward"
#: pyBKT 单技能影子模型使用的固定标签（所有用户共享同一套默认参数）。
SHADOW_SKILL = "shadow_skill"
SHADOW_LEARNER = "shadow_learner"

#: 项目书 16.2 / ``evaluation.contracts`` 的切换门槛；测试断言两处一致。
SHADOW_ECE_ABS_LIMIT = 0.05
SHADOW_ECE_RELATIVE_IMPROVEMENT = 0.15
SHADOW_COVERAGE_TOLERANCE = 0.08
SHADOW_MIN_SWITCH_SAMPLE = 500
SHADOW_COLD_START_SPLITS: tuple[str, ...] = ("seqEnd5", "queNum5", "double_cold")
SHADOW_SEQ_COLD_LENGTH = 5
SHADOW_ITEM_COLD_MAX = 5

INDEPENDENT_OUTCOME_TYPES: frozenset[str] = frozenset({"E1", "E4", "E5"})
INDEPENDENT_HINT_LEVELS: frozenset[str] = frozenset({"L0", "L1"})

BASELINE_NAME = "laplace_rate"


# ---------------------------------------------------------------------------
# BKT 前向推理（默认参数，未拟合）
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class BktParams:
    """V1 默认参数；离线 pyBKT 拟合完成后替换数值、版本号保持不变。"""

    p_init: float = 0.30
    p_learn: float = 0.15
    p_slip: float = 0.10
    p_guess: float = 0.25


DEFAULT_BKT_PARAMS = BktParams()


def pybkt_available() -> bool:
    """``pyBKT`` 是否按锁定版本安装可用（缓存；版本不符视为不可用）。"""

    return _pybkt_available_cached()


@lru_cache(maxsize=1)
def _pybkt_available_cached() -> bool:
    try:
        if importlib.util.find_spec("pyBKT") is None:
            return False
        installed = metadata.version("pyBKT")
    except (ImportError, ValueError, metadata.PackageNotFoundError):
        return False
    if installed != PYBKT_PINNED_VERSION:
        logger.warning(
            "pyBKT==%s 与锁定版本 %s 不一致，影子降级为纯公式",
            installed,
            PYBKT_PINNED_VERSION,
        )
        return False
    return True


def current_engine() -> str:
    return ENGINE_PYBKT if pybkt_available() else ENGINE_FALLBACK


def model_version_for(engine: str) -> str:
    """引擎与模型版本一一绑定：fallback 不得冒充 pyBKT 结果。"""

    return SHADOW_MODEL_VERSION if engine == ENGINE_PYBKT else SHADOW_FALLBACK_MODEL_VERSION


def active_model_version() -> str:
    return model_version_for(current_engine())


def clamp_probability(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else value


def _formula_forward_probability(
    history: Iterable[bool],
    params: BktParams = DEFAULT_BKT_PARAMS,
) -> float:
    """纯 Python BKT 前向公式（pyBKT 不可用时的降级实现）。"""

    p = clamp_probability(params.p_init)
    for correct in history:
        if correct:
            numerator = p * (1.0 - params.p_slip)
            denominator = numerator + (1.0 - p) * params.p_guess
        else:
            numerator = p * params.p_slip
            denominator = numerator + (1.0 - p) * (1.0 - params.p_guess)
        observed = numerator / denominator if denominator > 0.0 else p
        p = observed + (1.0 - observed) * params.p_learn
        p = clamp_probability(p)
    return clamp_probability(p * (1.0 - params.p_slip) + (1.0 - p) * params.p_guess)


def _pybkt_model(params: BktParams) -> Any:
    """惰性构建一次 pyBKT 单技能模型（固定默认参数，不做 EM 拟合）。"""

    global _PYBKT_MODEL
    cached = _PYBKT_MODEL
    if cached is not None and cached[0] == params:
        return cached[1]
    with _PYBKT_LOCK:
        cached = _PYBKT_MODEL
        if cached is not None and cached[0] == params:
            return cached[1]
        import numpy as np
        import pandas as pd
        from pyBKT.models import Model

        fixed = {
            SHADOW_SKILL: {
                "prior": params.p_init,
                "learns": np.array([params.p_learn]),
                "guesses": np.array([params.p_guess]),
                "slips": np.array([params.p_slip]),
                "forgets": np.array([0.0]),
            }
        }
        model = Model(seed=42, num_fits=1, parallel=False)
        model.fit(
            data=pd.DataFrame(
                {
                    "user_id": [SHADOW_LEARNER],
                    "skill_name": [SHADOW_SKILL],
                    "correct": [0],
                }
            ),
            fixed=fixed,
        )
        _PYBKT_MODEL = (params, model)
        return model


def _pybkt_forward_probability(
    history: Iterable[bool],
    params: BktParams = DEFAULT_BKT_PARAMS,
) -> float:
    """用 pyBKT 自带的 one-step 预测做前向推理（默认参数，不拟合）。"""

    import pandas as pd

    values = [bool(item) for item in history]
    # 追加一行探针：该行 ``correct_predictions`` 即“历史之后下一次作答”的概率。
    rows = [*values, False]
    data = pd.DataFrame(
        {
            "user_id": [SHADOW_LEARNER] * len(rows),
            "skill_name": [SHADOW_SKILL] * len(rows),
            "correct": [1 if item else 0 for item in rows],
        }
    )
    model = _pybkt_model(params)
    with _PYBKT_LOCK:
        predictions = model.predict(data=data)
    return clamp_probability(float(predictions["correct_predictions"].iloc[-1]))


def predict_with_engine(
    history: Iterable[bool],
    params: BktParams = DEFAULT_BKT_PARAMS,
) -> tuple[float, str]:
    """优先 pyBKT 前向；任何异常都降级公式，保证影子旁路不抛错。"""

    if pybkt_available():
        try:
            return _pybkt_forward_probability(history, params), ENGINE_PYBKT
        except Exception:  # noqa: BLE001 - 影子旁路失败只告警
            logger.warning("pyBKT 前向推理失败，降级纯公式", exc_info=True)
    return _formula_forward_probability(history, params), ENGINE_FALLBACK


def bkt_forward_probability(
    history: Iterable[bool],
    params: BktParams = DEFAULT_BKT_PARAMS,
    *,
    use_pybkt: bool | None = None,
) -> float:
    """按时间顺序前向推理下一次作答正确概率。

    ``use_pybkt=None`` 时自动探测锁定版本；显式 ``False`` 供无 pyBKT 环境单测
    验证降级公式。
    """

    engine = pybkt_available() if use_pybkt is None else use_pybkt
    if engine:
        try:
            return _pybkt_forward_probability(history, params)
        except Exception:  # noqa: BLE001
            logger.warning("pyBKT 前向推理失败，降级纯公式", exc_info=True)
    return _formula_forward_probability(history, params)


def laplace_baseline(history: Iterable[bool]) -> float:
    """规则基线：同考点历史正确率的 Laplace 平滑，无历史时为 0.5。"""

    values = list(history)
    correct = sum(1 for value in values if value)
    return (correct + 1.0) / (len(values) + 2.0)


def is_independent_outcome(
    *,
    evidence_type: str,
    viewed_solution_before_answer: bool,
    hint_level_used: str,
) -> bool:
    """独立作答口径：E1/E4/E5 + 未看解析 + L0/L1（自评 E6、E2/E3 排除）。"""

    return (
        evidence_type in INDEPENDENT_OUTCOME_TYPES
        and not viewed_solution_before_answer
        and hint_level_used in INDEPENDENT_HINT_LEVELS
    )


def event_is_independent(event: models.AttemptEvent) -> bool:
    return is_independent_outcome(
        evidence_type=str(event.evidence_type),
        viewed_solution_before_answer=bool(event.viewed_solution_before_answer),
        hint_level_used=str(event.hint_level_used),
    )


def _involves(event: models.AttemptEvent, knowledge_point_id: UUID) -> bool:
    if event.knowledge_point_id == knowledge_point_id:
        return True
    return str(knowledge_point_id) in (event.knowledge_point_ids or ())


def _involves_sql(knowledge_point_id: UUID):  # noqa: ANN202 - 内部查询片段
    return or_(
        models.AttemptEvent.knowledge_point_id == knowledge_point_id,
        cast(models.AttemptEvent.knowledge_point_ids, String).like(
            f'%"{knowledge_point_id}"%'
        ),
    )


# ---------------------------------------------------------------------------
# 预测 / 结果回填（服务）
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class ResolvedPrediction:
    """对比用的一行（预测 + 已回填结果），不依赖 ORM。"""

    predicted_prob: float
    baseline_prob: float
    correct: bool
    user_seq_index: int | None = None
    item_count: int | None = None


def split_membership(sample: ResolvedPrediction) -> tuple[str, ...]:
    """三档冷启动口径（CONTRACTS §6 / 项目书 16.2）。"""

    splits = ["all"]
    seq_cold = (
        sample.user_seq_index is not None
        and sample.user_seq_index <= SHADOW_SEQ_COLD_LENGTH
    )
    item_cold = (
        sample.item_count is not None and sample.item_count <= SHADOW_ITEM_COLD_MAX
    )
    if seq_cold:
        splits.append("seqEnd5")
    if item_cold:
        splits.append("queNum5")
    if seq_cold and item_cold:
        splits.append("double_cold")
    return tuple(splits)


def _roc_auc(labels: Sequence[bool], probabilities: Sequence[float]) -> float | None:
    """秩公式 AUC（无第三方依赖；与 evaluation.metrics.roc_auc 口径一致）。"""

    count = len(labels)
    positives = sum(1 for label in labels if label)
    negatives = count - positives
    if count == 0 or positives == 0 or negatives == 0:
        return None
    pairs = sorted(zip(probabilities, labels), key=lambda item: item[0])
    rank_sum = 0.0
    index = 0
    while index < count:
        end = index
        while end + 1 < count and pairs[end + 1][0] == pairs[index][0]:
            end += 1
        average_rank = (index + 1 + end + 1) / 2.0
        rank_sum += average_rank * sum(1 for _, label in pairs[index : end + 1] if label)
        index = end + 1
    return (rank_sum - positives * (positives + 1) / 2.0) / (positives * negatives)


def _expected_calibration_error(
    labels: Sequence[bool],
    probabilities: Sequence[float],
    *,
    bins: int = 10,
) -> float | None:
    if not labels:
        return None
    buckets: list[list[tuple[float, bool]]] = [[] for _ in range(bins)]
    for probability, label in zip(probabilities, labels):
        bucket = min(bins - 1, max(0, int(probability * bins)))
        buckets[bucket].append((probability, label))
    total = len(labels)
    error = 0.0
    for items in buckets:
        if not items:
            continue
        average_probability = sum(item[0] for item in items) / len(items)
        average_label = sum(1 for item in items if item[1]) / len(items)
        error += (len(items) / total) * abs(average_probability - average_label)
    return error


def _calibration_is_monotonic(
    labels: Sequence[bool],
    probabilities: Sequence[float],
    *,
    bins: int = 10,
) -> bool:
    """分箱实际通过率单调不减（空箱跳过）；破单调即否决。"""

    buckets: list[list[bool]] = [[] for _ in range(bins)]
    for probability, label in zip(probabilities, labels):
        bucket = min(bins - 1, max(0, int(probability * bins)))
        buckets[bucket].append(label)
    rates = [
        sum(1 for label in items if label) / len(items)
        for items in buckets
        if items
    ]
    return all(earlier <= later for earlier, later in zip(rates, rates[1:]))


@dataclass(frozen=True, slots=True)
class SplitComparison:
    split: str
    sample_count: int
    candidate_auc: float | None
    baseline_auc: float | None
    candidate_ece: float | None
    baseline_ece: float | None
    ece_relative_improvement: float | None
    monotonic: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "split": self.split,
            "sample_count": self.sample_count,
            "candidate_auc": self.candidate_auc,
            "baseline_auc": self.baseline_auc,
            "candidate_ece": self.candidate_ece,
            "baseline_ece": self.baseline_ece,
            "ece_relative_improvement": self.ece_relative_improvement,
            "monotonic": self.monotonic,
        }


@dataclass(frozen=True, slots=True)
class ShadowReport:
    model_version: str
    sample_count: int
    splits: Mapping[str, SplitComparison]
    decision: str
    reasons: tuple[str, ...] = ()
    thresholds: Mapping[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_version": self.model_version,
            "sample_count": self.sample_count,
            "splits": {
                name: comparison.to_dict() for name, comparison in self.splits.items()
            },
            "decision": self.decision,
            "reasons": list(self.reasons),
            "thresholds": dict(self.thresholds),
        }


def _compare_split(split: str, samples: Sequence[ResolvedPrediction]) -> SplitComparison:
    labels = [sample.correct for sample in samples]
    candidate = [sample.predicted_prob for sample in samples]
    baseline = [sample.baseline_prob for sample in samples]
    candidate_ece = _expected_calibration_error(labels, candidate)
    baseline_ece = _expected_calibration_error(labels, baseline)
    improvement: float | None = None
    if candidate_ece is not None and baseline_ece not in (None, 0.0):
        improvement = (baseline_ece - candidate_ece) / baseline_ece
    return SplitComparison(
        split=split,
        sample_count=len(samples),
        candidate_auc=_roc_auc(labels, candidate),
        baseline_auc=_roc_auc(labels, baseline),
        candidate_ece=candidate_ece,
        baseline_ece=baseline_ece,
        ece_relative_improvement=improvement,
        monotonic=_calibration_is_monotonic(labels, candidate),
    )


def build_shadow_report(
    samples: Iterable[ResolvedPrediction],
    *,
    model_version: str = SHADOW_MODEL_VERSION,
    min_switch_sample: int = SHADOW_MIN_SWITCH_SAMPLE,
    ece_abs_limit: float = SHADOW_ECE_ABS_LIMIT,
    ece_relative_improvement: float = SHADOW_ECE_RELATIVE_IMPROVEMENT,
) -> ShadowReport:
    """按三档比较候选影子与规则基线；不满足门槛只给结论，不做在线切换。"""

    rows = list(samples)
    grouped: dict[str, list[ResolvedPrediction]] = {"all": rows}
    for split in SHADOW_COLD_START_SPLITS:
        grouped[split] = []
    for row in rows:
        for split in split_membership(row):
            if split != "all":
                grouped[split].append(row)

    comparisons = {
        split: _compare_split(split, grouped[split]) for split in grouped
    }
    reasons: list[str] = []

    if len(rows) < min_switch_sample:
        reasons.append(
            f"样本不足：{len(rows)} < 切换门槛 {min_switch_sample}（仅报告，不做放行）"
        )
        return ShadowReport(
            model_version=model_version,
            sample_count=len(rows),
            splits=comparisons,
            decision="insufficient_sample",
            reasons=tuple(reasons),
            thresholds=_thresholds(ece_abs_limit, ece_relative_improvement),
        )

    for split in SHADOW_COLD_START_SPLITS:
        comparison = comparisons[split]
        if comparison.sample_count == 0:
            reasons.append(f"{split} 无样本，三档无法全胜")
        elif (
            comparison.candidate_auc is None
            or comparison.baseline_auc is None
            or comparison.candidate_auc <= comparison.baseline_auc
        ):
            reasons.append(f"{split} AUC 未严格优于基线")

    overall = comparisons["all"]
    if overall.candidate_ece is None or overall.candidate_ece > ece_abs_limit:
        reasons.append(f"ECE 绝对值超过 {ece_abs_limit}")
    if (
        overall.ece_relative_improvement is None
        or overall.ece_relative_improvement < ece_relative_improvement
    ):
        reasons.append(f"ECE 相对降幅低于 {ece_relative_improvement:.0%}")
    if not overall.monotonic:
        reasons.append("校准单调性被破坏（否决）")

    return ShadowReport(
        model_version=model_version,
        sample_count=len(rows),
        splits=comparisons,
        decision="eligible" if not reasons else "blocked",
        reasons=tuple(reasons),
        thresholds=_thresholds(ece_abs_limit, ece_relative_improvement),
    )


def _thresholds(
    ece_abs_limit: float,
    ece_relative_improvement: float,
) -> dict[str, float]:
    return {
        "ece_abs_limit": ece_abs_limit,
        "ece_relative_improvement": ece_relative_improvement,
        "coverage_tolerance": SHADOW_COVERAGE_TOLERANCE,
        "min_switch_sample": float(SHADOW_MIN_SWITCH_SAMPLE),
    }


class ShadowPredictionService:
    """影子预测的读写入口（只写 ``shadow_predictions``）。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    @staticmethod
    def _scope(ctx: RequestContext) -> tuple[UUID, UUID]:
        if ctx.space_id is None:
            raise Unauthorized("space_required", "该接口需要 space_id")
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要用户身份")
        return ctx.space_id, ctx.user_id

    async def _independent_history(
        self,
        session: AsyncSession,
        *,
        space_id: UUID,
        user_id: UUID,
        knowledge_point_id: UUID,
        until: datetime,
        exclude_attempt_id: UUID | None = None,
    ) -> list[models.AttemptEvent]:
        rows = (
            await session.execute(
                select(models.AttemptEvent)
                .where(
                    models.AttemptEvent.space_id == space_id,
                    models.AttemptEvent.user_id == user_id,
                    models.AttemptEvent.evidence_type.in_(
                        tuple(INDEPENDENT_OUTCOME_TYPES)
                    ),
                    _involves_sql(knowledge_point_id),
                )
                .order_by(
                    models.AttemptEvent.created_at.asc(),
                    models.AttemptEvent.attempt_id.asc(),
                )
                .limit(5000)
            )
        ).scalars().all()
        return [
            row
            for row in rows
            if event_is_independent(row)
            and _involves(row, knowledge_point_id)
            and as_utc(row.created_at) <= until
            and (exclude_attempt_id is None or row.attempt_id != exclude_attempt_id)
        ]

    async def _create_prediction(
        self,
        *,
        space_id: UUID,
        user_id: UUID,
        knowledge_point_id: UUID,
        question_id: UUID | None,
        experiment_id: UUID | None,
        moment: datetime,
        exclude_attempt_id: UUID | None = None,
    ) -> ShadowPrediction:
        async with self._db.session() as session:
            history = await self._independent_history(
                session,
                space_id=space_id,
                user_id=user_id,
                knowledge_point_id=knowledge_point_id,
                until=moment,
                exclude_attempt_id=exclude_attempt_id,
            )
            outcomes = [bool(row.is_correct) for row in history]
            probability, engine = predict_with_engine(outcomes)
            item_count = (
                sum(1 for row in history if row.question_id == question_id)
                if question_id is not None
                else None
            )
            prediction = ShadowPrediction(
                space_id=space_id,
                user_id=user_id,
                knowledge_point_id=knowledge_point_id,
                question_id=question_id,
                model_name=SHADOW_MODEL_NAME,
                model_version=model_version_for(engine),
                feature_version=SHADOW_FEATURE_VERSION,
                engine=engine,
                predicted_at=moment,
                predicted_prob=probability,
                baseline_name=BASELINE_NAME,
                baseline_prob=laplace_baseline(outcomes),
                user_seq_index=len(history) + 1,
                item_count=item_count,
                experiment_id=experiment_id,
            )
            session.add(prediction)
            await session.flush()
            await session.refresh(prediction)
        return prediction

    async def record_prediction(
        self,
        ctx: RequestContext,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        question_id: UUID | None = None,
        experiment_id: UUID | None = None,
        now: datetime | None = None,
    ) -> ShadowPrediction:
        """生成一条带版本/时间的影子预测；不触碰 mastery、due_at、画像。"""

        space_id, caller = self._scope(ctx)
        if caller != user_id:
            raise Unauthorized("user_mismatch", "只能为自己的作答生成影子预测")
        return await self._create_prediction(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            question_id=question_id,
            experiment_id=experiment_id,
            moment=as_utc(now or datetime.now(UTC)),
        )

    async def observe_from_samples(
        self,
        session: AsyncSession,
        *,
        space_id: UUID,
        user_id: UUID,
        knowledge_point_ids: Sequence[UUID],
        attempt_id: UUID,
        question_id: UUID | None,
        evidence_type: str,
        hint_level_used: str,
        viewed_solution_before_answer: bool,
        is_correct: bool,
        occurred_at: datetime,
        samples_by_kp: Mapping[UUID, Sequence[Any]],
        experiment_id: UUID | None = None,
    ) -> int:
        """零额外读的接线版：用主事务已加载的**写入前**样本结算 + 生成预测。

        只发 ``UPDATE``/``INSERT``（不发 ``SELECT``），避免把作答读放大；
        调用方应放在 SAVEPOINT 中，失败时只回滚影子写入。
        """

        if not is_independent_outcome(
            evidence_type=evidence_type,
            viewed_solution_before_answer=viewed_solution_before_answer,
            hint_level_used=hint_level_used,
        ):
            return 0
        moment = as_utc(occurred_at)
        points = list(dict.fromkeys(knowledge_point_ids))
        if not points:
            return 0
        # 结算：一条 UPDATE 覆盖本次全部考点（不随考点数增加语句数）。
        await session.execute(
            update(ShadowPrediction)
            .where(
                ShadowPrediction.space_id == space_id,
                ShadowPrediction.user_id == user_id,
                ShadowPrediction.knowledge_point_id.in_(points),
                ShadowPrediction.outcome_attempt_id.is_(None),
                ShadowPrediction.predicted_at < moment,
            )
            .values(
                outcome_attempt_id=attempt_id,
                outcome_evidence_type=evidence_type,
                outcome_correct=bool(is_correct),
                resolved_at=moment,
            )
        )
        rows: list[ShadowPrediction] = []
        for knowledge_point_id in points:
            samples = list(samples_by_kp.get(knowledge_point_id, ()))
            outcomes = [
                bool(sample.is_correct)
                for sample in reversed(samples)
                if getattr(sample, "counts_as_independent", False)
            ]
            probability, engine = predict_with_engine(outcomes)
            rows.append(
                ShadowPrediction(
                    space_id=space_id,
                    user_id=user_id,
                    knowledge_point_id=knowledge_point_id,
                    question_id=question_id,
                    model_name=SHADOW_MODEL_NAME,
                    model_version=model_version_for(engine),
                    feature_version=SHADOW_FEATURE_VERSION,
                    engine=engine,
                    predicted_at=moment,
                    predicted_prob=probability,
                    baseline_name=BASELINE_NAME,
                    baseline_prob=laplace_baseline(outcomes),
                    user_seq_index=len(outcomes) + 1,
                    item_count=None,
                    experiment_id=experiment_id,
                )
            )
        session.add_all(rows)
        await session.flush()
        return len(rows)

    async def observe_independent_attempt(
        self,
        *,
        space_id: UUID,
        user_id: UUID,
        knowledge_point_id: UUID,
        attempt_id: UUID,
        question_id: UUID | None = None,
        evidence_type: str,
        hint_level_used: str,
        viewed_solution_before_answer: bool,
        is_correct: bool,
        occurred_at: datetime,
        experiment_id: UUID | None = None,
    ) -> ShadowPrediction | None:
        """独立作答写入后：先结算旧预测，再基于**写入前**历史生成新预测。

        非独立事件（E3/看解析/提示/self_report）直接返回 ``None``，既不结算
        也不生成；整个过程不触碰 mastery / due_at / 画像。
        """

        if not is_independent_outcome(
            evidence_type=evidence_type,
            viewed_solution_before_answer=viewed_solution_before_answer,
            hint_level_used=hint_level_used,
        ):
            return None
        moment = as_utc(occurred_at)

        async with self._db.session() as session:
            pending = (
                await session.execute(
                    select(ShadowPrediction).where(
                        ShadowPrediction.space_id == space_id,
                        ShadowPrediction.user_id == user_id,
                        ShadowPrediction.knowledge_point_id == knowledge_point_id,
                        ShadowPrediction.outcome_attempt_id.is_(None),
                        ShadowPrediction.predicted_at < moment,
                    )
                )
            ).scalars().all()
            for prediction in pending:
                prediction.outcome_attempt_id = attempt_id
                prediction.outcome_evidence_type = evidence_type
                prediction.outcome_correct = bool(is_correct)
                prediction.resolved_at = moment
            await session.flush()

        return await self._create_prediction(
            space_id=space_id,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            question_id=question_id,
            experiment_id=experiment_id,
            moment=moment,
            exclude_attempt_id=attempt_id,
        )

    async def resolve_outcomes(
        self,
        *,
        model_version: str | None = None,
        now: datetime | None = None,
        limit: int = 500,
    ) -> int:
        """用**之后最早的一条独立作答**回填结果；只更新影子表的 outcome 列。"""

        moment = as_utc(now or datetime.now(UTC))
        resolved = 0
        async with self._db.session() as session:
            conditions = [ShadowPrediction.outcome_attempt_id.is_(None)]
            if model_version is not None:
                conditions.append(ShadowPrediction.model_version == model_version)
            pending = (
                await session.execute(
                    select(ShadowPrediction)
                    .where(*conditions)
                    .order_by(ShadowPrediction.predicted_at.asc())
                    .limit(limit)
                )
            ).scalars().all()

            for prediction in pending:
                candidates = (
                    await session.execute(
                        select(models.AttemptEvent)
                        .where(
                            models.AttemptEvent.space_id == prediction.space_id,
                            models.AttemptEvent.user_id == prediction.user_id,
                            models.AttemptEvent.evidence_type.in_(
                                tuple(INDEPENDENT_OUTCOME_TYPES)
                            ),
                            models.AttemptEvent.created_at
                            > as_utc(prediction.predicted_at),
                            models.AttemptEvent.created_at <= moment,
                            _involves_sql(prediction.knowledge_point_id),
                        )
                        .order_by(
                            models.AttemptEvent.created_at.asc(),
                            models.AttemptEvent.attempt_id.asc(),
                        )
                        .limit(2000)
                    )
                ).scalars().all()
                outcome = next(
                    (
                        row
                        for row in candidates
                        if event_is_independent(row)
                        and _involves(row, prediction.knowledge_point_id)
                    ),
                    None,
                )
                if outcome is None:
                    continue
                prediction.outcome_attempt_id = outcome.attempt_id
                prediction.outcome_evidence_type = str(outcome.evidence_type)
                prediction.outcome_correct = bool(outcome.is_correct)
                prediction.resolved_at = as_utc(outcome.created_at)
                resolved += 1
            await session.flush()
        return resolved

    async def build_report(
        self,
        *,
        model_version: str | None = None,
        space_id: UUID | None = None,
    ) -> ShadowReport:
        """从已回填结果生成三档基线比较报告（只读影子表）。"""

        conditions = [ShadowPrediction.outcome_correct.is_not(None)]
        if model_version is not None:
            conditions.append(ShadowPrediction.model_version == model_version)
        if space_id is not None:
            conditions.append(ShadowPrediction.space_id == space_id)
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(ShadowPrediction)
                    .where(*conditions)
                    .order_by(ShadowPrediction.predicted_at.asc())
                )
            ).scalars().all()
        samples = [
            ResolvedPrediction(
                predicted_prob=float(row.predicted_prob),
                baseline_prob=float(row.baseline_prob),
                correct=bool(row.outcome_correct),
                user_seq_index=row.user_seq_index,
                item_count=row.item_count,
            )
            for row in rows
        ]
        return build_shadow_report(
            samples, model_version=model_version or active_model_version()
        )


__all__ = [
    "BASELINE_NAME",
    "BktParams",
    "DEFAULT_BKT_PARAMS",
    "ENGINE_FALLBACK",
    "ENGINE_PYBKT",
    "INDEPENDENT_HINT_LEVELS",
    "INDEPENDENT_OUTCOME_TYPES",
    "PYBKT_PINNED_VERSION",
    "PYBKT_VERSION_RANGE",
    "ResolvedPrediction",
    "SHADOW_COLD_START_SPLITS",
    "SHADOW_ECE_ABS_LIMIT",
    "SHADOW_ECE_RELATIVE_IMPROVEMENT",
    "SHADOW_FALLBACK_MODEL_VERSION",
    "SHADOW_FEATURE_VERSION",
    "SHADOW_MIN_SWITCH_SAMPLE",
    "SHADOW_MODEL_NAME",
    "SHADOW_MODEL_VERSION",
    "ShadowPredictionService",
    "ShadowReport",
    "SplitComparison",
    "active_model_version",
    "bkt_forward_probability",
    "build_shadow_report",
    "clamp_probability",
    "current_engine",
    "event_is_independent",
    "is_independent_outcome",
    "laplace_baseline",
    "model_version_for",
    "predict_with_engine",
    "pybkt_available",
    "split_membership",
]
