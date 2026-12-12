"""``attempts`` 模块实现：证据唯一写入口 + 账号级状态维护。

包含三块：

1. :class:`StateRepository` —— ``user_knowledge_states`` 的读写与重算；
2. :class:`SqlEvidenceEventStore` —— kernel ``EvidenceEventStore`` 的唯一实现，
   ``attempt_events`` 的唯一写入口（事务内「事件 + 状态」一起提交）；
3. :class:`SqlKnowledgeStateService` —— 跨模块只读服务（``KnowledgeStateService``）。

并发（项目书 7.4 / 1677–1680）：

* 进程内按 ``(user_id, knowledge_point_id)`` 用 :class:`asyncio.Lock` 串行；
* PostgreSQL 下在同一事务内额外取 ``pg_advisory_xact_lock(hashtext(user:kp))``，
  多实例部署时才真正生效（SQLite 无 advisory lock，进程内锁已足够测试）；
* 幂等：``UNIQUE(space_id, user_id, client_attempt_id)`` + 冲突回查。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import String, cast, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.context import ModuleContext
from app.kernel.contracts.config import ConfigRegistryProtocol
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.estimator import (
    CognitiveStateEstimator,
    MasteryLevel,
)
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    AttemptEventOut,
    EvidenceEventStore,
    EvidenceType,
    HintLevel,
    WeightSource,
)
from app.kernel.contracts.evidence import (
    HintLevel as EvidenceHintLevel,
)
from app.kernel.db.database import Database
from app.kernel.grading import GradingResult, GradingSource, resolve_grading
from app.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    ServiceNotFound,
    ValidationFailed,
)
from app.kernel.events import EventBus, Events
from app.modules.attempts import models
from app.modules.attempts.shadow import ShadowPredictionService
from app.modules.attempts.contracts import KnowledgeStateService, KnowledgeStateView
from app.modules.attempts.estimator import (
    ESTIMATOR_VERSION,
    BetaState,
    EvidenceSample,
    MappingConfig,
    Prior,
    UNIFORM_PRIOR,
    apply_sample,
    flags_for_state,
    half_life_days_from_config,
    interval,
    map_mastery_level,
    mapping_config_from_config,
    mastery_probability,
    replay,
    uncertainty,
)
from app.modules.attempts.evidence import (
    coerce_event,
    is_objective_evidence,
    resolve_weights,
    validate_event,
)
from app.modules.attempts.timeutil import as_utc, utcnow
from app.modules.identity.contracts import IdentityService
from app.modules.questions.contracts import QuestionBankService, QuestionInfo

logger = logging.getLogger(__name__)

#: 允许跨用户查看/重算的上下文角色（平台 admin 或 space owner）。
ADMIN_ROLES: frozenset[str] = frozenset({"admin", "owner"})

#: 单次重算/更正时按考点加载历史事件的上限，防止异常账号把请求拖死。
MAX_REPLAY_EVENTS = 20_000

#: 证据重放采样默认只回看最近 N 天，避免老账号全历史扫描（P0 性能项）。
DEFAULT_SAMPLE_WINDOW_DAYS = 30

#: 单次采样硬上限（无论调用方传入多大都夹到该值），与时间窗一起构成双保险。
MAX_SAMPLE_LIMIT = 5_000

#: E3 复测降权标记（planning 复测任务 payload 的 ``retest_degraded``）。
#:
#: 与 ``expected_duration_ms`` / E6 的 ``objective`` 同一先例：V1 不新增列，
#: 标记随 ``step_records`` 落库（不改 kernel 契约、不建迁移）。Store 见到
#: ``is_retest=True`` + 该标记 → 权威写 ``weight_source=degraded``，权重按
#: ``resolve_weights`` 基础 −0.10（E4 0.90→0.80、E5 0.95→0.85）。
RETEST_DEGRADED_MARKER = "retest_degraded"


def is_degraded_retest(event: AttemptEventIn) -> bool:
    """是否为「无变式」的降级复测（``is_retest`` + 标记 / 显式 degraded）。"""

    if not bool(event.is_retest):
        return False
    if event.weight_source is WeightSource.DEGRADED:
        return True
    records = event.step_records
    return isinstance(records, dict) and records.get(RETEST_DEGRADED_MARKER) is True


def apply_retest_degradation(event: AttemptEventIn) -> AttemptEventIn:
    """把 ``retest_degraded`` 标记翻成权威的 ``weight_source=degraded``。

    调用方只能声明「这条复测没有变式」（任务 payload 的 ``retest_degraded``），
    折扣与落库权重仍由 Store 的 ``resolve_weights`` 决定，客户端照旧不能自打
    ``evidence_weight``。非复测事件带该标记不生效（E1/E2 等口径不变）。
    """

    if event.weight_source is WeightSource.DEGRADED or not is_degraded_retest(event):
        return event
    return replace(event, weight_source=WeightSource.DEGRADED)


def is_admin_context(ctx: RequestContext) -> bool:
    """平台 admin 或 space owner 视为管理员。"""

    return (ctx.role or "").strip().lower() in ADMIN_ROLES


@dataclass(frozen=True, slots=True)
class StateSnapshot:
    """一次写入后的状态投影（内部用，不跨模块）。"""

    user_id: UUID
    knowledge_point_id: UUID
    mastery_prob: float
    uncertainty: float
    independent_sample_count: int
    mastery_level: MasteryLevel
    as_of: datetime
    provisional: bool
    unstable: bool


def snapshot_to_view(snapshot: StateSnapshot) -> KnowledgeStateView:
    return KnowledgeStateView(
        user_id=snapshot.user_id,
        knowledge_point_id=snapshot.knowledge_point_id,
        mastery_prob=snapshot.mastery_prob,
        uncertainty=snapshot.uncertainty,
        independent_sample_count=snapshot.independent_sample_count,
        mastery_level=snapshot.mastery_level.value,
        as_of=snapshot.as_of,
        provisional=snapshot.provisional,
    )


# ---------------------------------------------------------------------------
# 进程内按 key 的串行锁
# ---------------------------------------------------------------------------


class _KeyedLocks:
    """按字符串 key 复用 ``asyncio.Lock``；按 key 排序获取避免死锁。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    @asynccontextmanager
    async def hold(self, keys: Iterable[str]):
        ordered = sorted(set(keys))
        locks: list[asyncio.Lock] = []
        async with self._guard:
            for key in ordered:
                locks.append(self._locks.setdefault(key, asyncio.Lock()))
        for lock in locks:
            await lock.acquire()
        try:
            yield
        finally:
            for lock in reversed(locks):
                lock.release()


# ---------------------------------------------------------------------------
# 状态仓储
# ---------------------------------------------------------------------------


class StateRepository:
    """``user_knowledge_states`` 的读、增量写与重算（同一 session 内调用）。"""

    def __init__(
        self,
        *,
        config: ConfigRegistryProtocol,
        estimator: CognitiveStateEstimator,
        clock: Callable[[], datetime] | None = None,
        prior_provider: (
            Callable[[UUID, UUID], Prior | Awaitable[Prior | None] | None] | None
        ) = None,
    ) -> None:
        self._config = config
        self._estimator = estimator
        self._clock = clock or utcnow
        # 冷启动先验（项目书 4.4）扩展点：返回 None 表示无可用先验 → Beta(1,1)。
        # diagnosis 侧需要查库，因此 provider 允许返回可等待对象。
        self._prior_provider = prior_provider

    # -- 配置 ---------------------------------------------------------------
    def mapping_config(self, space_id: UUID | str | None) -> MappingConfig:
        return mapping_config_from_config(self._config, space_id)

    def half_life_days(self, space_id: UUID | str | None) -> float:
        return half_life_days_from_config(self._config, space_id)

    # -- 读 -----------------------------------------------------------------
    @staticmethod
    def beta_state_from_row(row: models.UserKnowledgeState) -> BetaState:
        return BetaState(
            evid_a=float(row.evid_a),
            evid_b=float(row.evid_b),
            as_of=as_utc(row.as_of) if row.as_of is not None else None,
            prior_alpha=float(row.prior_alpha),
            prior_beta=float(row.prior_beta),
            half_life_days=float(row.half_life_days),
            independent_sample_count=int(row.independent_sample_count),
            last_independent_result=row.last_independent_result,
            prev_independent_result=row.prev_independent_result,
        )

    @staticmethod
    def view_for_row(
        row: models.UserKnowledgeState,
        now: datetime,
    ) -> KnowledgeStateView:
        state = StateRepository.beta_state_from_row(row)
        return KnowledgeStateView(
            user_id=row.user_id,
            knowledge_point_id=row.knowledge_point_id,
            mastery_prob=mastery_probability(state, now),
            uncertainty=uncertainty(state, now),
            independent_sample_count=int(row.independent_sample_count),
            mastery_level=str(row.mastery_level),
            as_of=as_utc(row.as_of) if row.as_of is not None else as_utc(now),
            provisional=bool(row.provisional),
        )

    @staticmethod
    def empty_view(
        user_id: UUID,
        knowledge_point_id: UUID,
        now: datetime,
    ) -> KnowledgeStateView:
        """从未产生证据时的空状态（Beta(1,1)，provisional=True）。"""

        state = BetaState(as_of=as_utc(now))
        prob = mastery_probability(state, now)
        lower, _upper = interval(state, now)
        level = map_mastery_level(prob, lower, n_ind=0)
        return KnowledgeStateView(
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            mastery_prob=prob,
            uncertainty=max(0.0, (_upper - lower) / 2.0),
            independent_sample_count=0,
            mastery_level=level.value,
            as_of=as_utc(now),
            provisional=True,
        )

    @staticmethod
    async def get_row(
        session: AsyncSession,
        user_id: UUID,
        knowledge_point_id: UUID,
    ) -> models.UserKnowledgeState | None:
        return await session.get(
            models.UserKnowledgeState, (user_id, knowledge_point_id)
        )

    # -- 事件 → 调度回写 ----------------------------------------------------
    async def apply_schedule(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        step: int,
        next_review_at: datetime | None,
        algorithm: str | None = None,
        version: str | None = None,
        reason: str | None = None,
        now: datetime | None = None,
    ) -> bool:
        """把 planning 广播的排程结果写回账号级状态行。

        ``user_knowledge_states`` 归 attempts 所有，planning 只发
        ``review.scheduled``；行不存在时**不建**（状态只由证据产生），
        返回 ``False`` 让调用方记日志。
        """

        # 单条 UPDATE 完成写回：``rowcount == 0`` 即「行不存在」（不建行），
        # 省掉逐考点「先 SELECT 再改 ORM 对象」的回读（排程事件每考点一条）。
        values: dict[str, Any] = {
            "sched_step": max(0, int(step)),
            "next_review_at": as_utc(next_review_at) if next_review_at else None,
            "updated_at": as_utc(now or self._clock()),
        }
        if algorithm:
            values["scheduler_algorithm"] = str(algorithm)
        if version:
            values["scheduler_version"] = str(version)
        if reason is not None:
            values["schedule_reason"] = str(reason)
        result = await session.execute(
            update(models.UserKnowledgeState)
            .where(
                models.UserKnowledgeState.user_id == user_id,
                models.UserKnowledgeState.knowledge_point_id == knowledge_point_id,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        return bool(result.rowcount)

    # -- 事件 → 证据样本 ----------------------------------------------------
    @staticmethod
    def _event_involves(event: models.AttemptEvent, knowledge_point_id: UUID) -> bool:
        if event.knowledge_point_id == knowledge_point_id:
            return True
        return str(knowledge_point_id) in (event.knowledge_point_ids or ())

    @staticmethod
    def _sample_from_event(event: models.AttemptEvent) -> EvidenceSample:
        return EvidenceSample(
            evidence_type=EvidenceType(event.evidence_type),
            is_correct=bool(event.is_correct),
            evidence_weight=float(event.evidence_weight),
            occurred_at=as_utc(event.created_at),
            objective=is_objective_evidence(event.step_records),
        )

    @staticmethod
    def _involves_any(knowledge_point_ids: Sequence[UUID]):
        """``主考点 IN (...)`` 或 JSON 快照包含任一考点。

        ``attempt_events`` 的 ``(user_id, knowledge_point_id)`` 索引只覆盖主考点，
        多考点题目的次要考点仍要匹配 ``knowledge_point_ids`` 快照：与
        ``list_events`` 同一口径（JSON 文本包含，SQLite/Postgres 都可执行），
        生产可换 JSONB ``@>`` + GIN（本 V1 保持最简）。
        """

        points = list(knowledge_point_ids)
        clauses = [models.AttemptEvent.knowledge_point_id.in_(points)]
        clauses.extend(
            cast(models.AttemptEvent.knowledge_point_ids, String).like(
                f'%"{knowledge_point_id}"%'
            )
            for knowledge_point_id in points
        )
        return or_(*clauses)

    @classmethod
    async def load_samples_many(
        cls,
        session: AsyncSession,
        user_id: UUID,
        knowledge_point_ids: Sequence[UUID],
        *,
        limit: int = MAX_REPLAY_EVENTS,
        window_days: int | None = DEFAULT_SAMPLE_WINDOW_DAYS,
        now: datetime | None = None,
    ) -> dict[UUID, list[EvidenceSample]]:
        """**一次** ``IN`` 查询取多个考点的证据样本（逐考点过滤下推到 SQL）。

        返回 ``{考点: 样本列表}``；每个列表按 ``created_at, attempt_id`` 倒序，
        并截断到 ``limit``（异常账号保护）。被更正事件（``corrects_attempt_id``
        指向的原事件）在重放时视为作废。一次 2 考点作答因此只发 1 条历史查询，
        而不是每考点各扫一遍用户全历史再在 Python 侧过滤。

        ``window_days`` 默认只回看最近 30 天（老账号/压测账号不再全历史扫描），
        传 ``None`` 表示不限时间窗（离线全量重算用）。``limit`` 一律夹到
        :data:`MAX_SAMPLE_LIMIT` 以内，避免调用方传入超大值把进程打满。
        """

        points = tuple(dict.fromkeys(knowledge_point_ids))
        if not points:
            return {}
        effective_limit = max(1, min(int(limit), MAX_SAMPLE_LIMIT))
        clauses = [
            models.AttemptEvent.user_id == user_id,
            cls._involves_any(points),
        ]
        if window_days is not None and int(window_days) > 0:
            anchor = now or utcnow()
            clauses.append(
                models.AttemptEvent.created_at
                >= anchor - timedelta(days=int(window_days))
            )
        result = await session.execute(
            select(models.AttemptEvent)
            .where(*clauses)
            .order_by(
                models.AttemptEvent.created_at.desc(),
                models.AttemptEvent.attempt_id.desc(),
            )
            .limit(effective_limit)
        )
        rows = list(result.scalars().all())
        voided = {row.corrects_attempt_id for row in rows if row.corrects_attempt_id}
        grouped: dict[UUID, list[EvidenceSample]] = {point: [] for point in points}
        for row in rows:
            if row.attempt_id in voided:
                continue
            sample = cls._sample_from_event(row)
            for point in points:
                if cls._event_involves(row, point):
                    grouped[point].append(sample)
        for point, samples in grouped.items():
            if len(samples) > effective_limit:
                grouped[point] = samples[:effective_limit]
        return grouped

    @classmethod
    async def load_samples(
        cls,
        session: AsyncSession,
        user_id: UUID,
        knowledge_point_id: UUID,
        *,
        limit: int = MAX_REPLAY_EVENTS,
        window_days: int | None = DEFAULT_SAMPLE_WINDOW_DAYS,
        now: datetime | None = None,
    ) -> list[EvidenceSample]:
        """单考点样本（``load_samples_many`` 的单点便捷包装）。"""

        return (
            await cls.load_samples_many(
                session,
                user_id,
                (knowledge_point_id,),
                limit=limit,
                window_days=window_days,
                now=now,
            )
        ).get(knowledge_point_id, [])

    @staticmethod
    async def load_rows(
        session: AsyncSession,
        user_id: UUID,
        knowledge_point_ids: Sequence[UUID],
    ) -> dict[UUID, models.UserKnowledgeState]:
        """**一次** ``IN`` 查询取多个考点的状态行（逐考点回读 → 1 条 SQL）。"""

        points = tuple(dict.fromkeys(knowledge_point_ids))
        if not points:
            return {}
        result = await session.execute(
            select(models.UserKnowledgeState).where(
                models.UserKnowledgeState.user_id == user_id,
                models.UserKnowledgeState.knowledge_point_id.in_(points),
            )
        )
        return {row.knowledge_point_id: row for row in result.scalars().all()}

    # -- 写 -----------------------------------------------------------------
    async def _new_row(
        self,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        now: datetime,
        half_life_days: float,
    ) -> models.UserKnowledgeState:
        prior = await self._prior_for(user_id, knowledge_point_id)
        return models.UserKnowledgeState(
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            canonical_concept_id=None,
            evid_a=0.0,
            evid_b=0.0,
            as_of=as_utc(now),
            prior_alpha=prior.alpha,
            prior_beta=prior.beta,
            half_life_days=half_life_days,
            independent_sample_count=0,
            last_independent_result=None,
            prev_independent_result=None,
            unstable=False,
            provisional=True,
            sched_step=0,
            next_review_at=None,
            scheduler_algorithm="fixed_interval",
            scheduler_version="v1",
            schedule_reason=None,
            prior_source=prior.source,
            prior_confidence=prior.confidence,
            prior_version=prior.version,
            estimator_version=ESTIMATOR_VERSION,
            schema_version=1,
            updated_at=as_utc(now),
        )

    async def _prior_for(self, user_id: UUID, knowledge_point_id: UUID) -> Prior:
        if self._prior_provider is None:
            return UNIFORM_PRIOR
        try:
            provided = self._prior_provider(user_id, knowledge_point_id)
            if inspect.isawaitable(provided):
                provided = await provided
        except Exception:  # noqa: BLE001 - 先验失败不能阻断证据写入
            logger.warning("先验提供器失败，回落 Beta(1,1)", exc_info=True)
            return UNIFORM_PRIOR
        return provided or UNIFORM_PRIOR

    async def _get_or_create_row(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        now: datetime,
        space_id: UUID | str | None,
        row: models.UserKnowledgeState | None = None,
    ) -> models.UserKnowledgeState:
        if row is None:
            row = await self.get_row(session, user_id, knowledge_point_id)
        if row is not None:
            return row
        row = await self._new_row(
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            now=now,
            half_life_days=self.half_life_days(space_id),
        )
        session.add(row)
        return row

    def _persist(
        self,
        row: models.UserKnowledgeState,
        state: BetaState,
        *,
        now: datetime,
        mapping: MappingConfig,
    ) -> StateSnapshot:
        """把 Beta 状态写回行；``mastery_level`` 只在这里由映射函数产生。"""

        row.evid_a = float(state.evid_a)
        row.evid_b = float(state.evid_b)
        row.as_of = as_utc(state.as_of or now)
        row.independent_sample_count = int(state.independent_sample_count)
        row.last_independent_result = state.last_independent_result
        row.prev_independent_result = state.prev_independent_result
        row.estimator_version = ESTIMATOR_VERSION
        row.updated_at = as_utc(now)

        moment = as_utc(now)
        prob = mastery_probability(state, moment)
        lower, _upper = interval(state, moment)
        level = map_mastery_level(
            prob,
            lower,
            n_ind=state.independent_sample_count,
            last_independent_result=state.last_independent_result,
            prev_independent_result=state.prev_independent_result,
            cfg=mapping,
            **flags_for_state(state, moment, window_days=mapping.transfer_window_days),
        )
        provisional = (
            state.independent_sample_count < mapping.provisional_min_independent
        )
        unstable = (
            state.last_independent_result is not None
            and state.prev_independent_result is not None
            and state.last_independent_result != state.prev_independent_result
        )
        row.mastery_level = level.value
        row.provisional = provisional
        row.unstable = unstable
        return StateSnapshot(
            user_id=row.user_id,
            knowledge_point_id=row.knowledge_point_id,
            mastery_prob=prob,
            uncertainty=max(0.0, (_upper - lower) / 2.0),
            independent_sample_count=int(state.independent_sample_count),
            mastery_level=level,
            as_of=as_utc(state.as_of or now),
            provisional=provisional,
            unstable=unstable,
        )

    async def apply_event(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        event: models.AttemptEvent,
        now: datetime,
        space_id: UUID | str | None,
        row: models.UserKnowledgeState | None = None,
        history: Sequence[EvidenceSample] | None = None,
    ) -> StateSnapshot:
        """增量：在当前持久状态上叠加一条证据（不重放历史）。

        ``row`` / ``history`` 可由调用方预读（多考点事件用一次 ``IN`` 查询取齐），
        传 ``None`` 时保持逐考点回读的旧行为（单考点调用方无需关心批量）。
        """

        mapping = self.mapping_config(space_id)
        row = await self._get_or_create_row(
            session,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            now=now,
            space_id=space_id,
            row=row,
        )
        state = self.beta_state_from_row(row)
        # 历史标记（E4 通过 / 近 60 天 E5 通过 / E2/E3 存在）来自回看，
        # 但不重算 A/B——「状态只存 A,B,as_of」的增量口径。
        if history is None:
            history = await self.load_samples(
                session, user_id, knowledge_point_id, now=now
            )
        history_state = replay(
            history,
            prior=Prior(alpha=state.prior_alpha, beta=state.prior_beta),
            half_life_days=state.half_life_days,
            now=now,
        )
        state = self._merge_flags(state, history_state)
        state = apply_sample(state, self._sample_from_event(event))
        return self._persist(row, state, now=now, mapping=mapping)

    async def recompute(
        self,
        session: AsyncSession,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        now: datetime,
        space_id: UUID | str | None,
        row: models.UserKnowledgeState | None = None,
        samples: Sequence[EvidenceSample] | None = None,
    ) -> StateSnapshot:
        """从全部历史事件重算（更正 / 管理端重算共用）。

        ``row`` / ``samples`` 允许调用方批量预读（多考点更正一次 ``IN`` 查询）。
        """

        mapping = self.mapping_config(space_id)
        row = await self._get_or_create_row(
            session,
            user_id=user_id,
            knowledge_point_id=knowledge_point_id,
            now=now,
            space_id=space_id,
            row=row,
        )
        if samples is None:
            samples = await self.load_samples(
                session, user_id, knowledge_point_id, now=now
            )
        state = replay(
            samples,
            prior=Prior(alpha=float(row.prior_alpha), beta=float(row.prior_beta)),
            half_life_days=float(row.half_life_days),
            now=now,
        )
        return self._persist(row, state, now=now, mapping=mapping)

    @staticmethod
    def _merge_flags(base: BetaState, history: BetaState) -> BetaState:
        return BetaState(
            evid_a=base.evid_a,
            evid_b=base.evid_b,
            as_of=base.as_of,
            prior_alpha=base.prior_alpha,
            prior_beta=base.prior_beta,
            half_life_days=base.half_life_days,
            independent_sample_count=base.independent_sample_count,
            last_independent_result=base.last_independent_result,
            prev_independent_result=base.prev_independent_result,
            has_e4_pass=history.has_e4_pass,
            last_e5_pass_at=history.last_e5_pass_at,
            last_objective_e6_pass_at=history.last_objective_e6_pass_at,
            has_e2_or_e3=history.has_e2_or_e3,
        )


# ---------------------------------------------------------------------------
# 证据唯一写入口
# ---------------------------------------------------------------------------


class SqlEvidenceEventStore(EvidenceEventStore):
    """``EvidenceEventStore`` 的实现；``attempt_events`` 的唯一写入口。"""

    def __init__(
        self,
        db: Database,
        *,
        config: ConfigRegistryProtocol,
        events: EventBus,
        estimator: CognitiveStateEstimator,
        module_ctx: ModuleContext | None = None,
        identity: IdentityService | None = None,
        questions: QuestionBankService | None = None,
        state_repository: StateRepository | None = None,
        clock: Callable[[], datetime] | None = None,
        prior_provider: (
            Callable[[UUID, UUID], Prior | Awaitable[Prior | None] | None] | None
        ) = None,
    ) -> None:
        self._db = db
        self._config = config
        self._events = events
        self._estimator = estimator
        self._module_ctx = module_ctx
        self._identity = identity
        self._questions = questions
        self._clock = clock or utcnow
        self._dialect = db.engine.dialect.name
        self._locks = _KeyedLocks()
        self._states = state_repository or StateRepository(
            config=config, estimator=estimator, clock=self._clock,
            prior_provider=prior_provider,
        )

    # -- 依赖解析 -----------------------------------------------------------
    def _require_identity(self) -> IdentityService:
        if self._identity is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "identity_service_unavailable",
                    "attempts 需要 IdentityService 校验成员关系",
                )
            self._identity = self._module_ctx.get_service(IdentityService)
        return self._identity

    def _require_questions(self) -> QuestionBankService:
        if self._questions is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "question_service_unavailable",
                    "attempts 需要 QuestionBankService 校验题目作用域",
                )
            self._questions = self._module_ctx.get_service(QuestionBankService)
        return self._questions

    @property
    def state_repository(self) -> StateRepository:
        return self._states

    def _now(self) -> datetime:
        return as_utc(self._clock())

    # -- 公共校验 -----------------------------------------------------------
    @staticmethod
    def _check_context_scope(ctx: RequestContext, event: AttemptEventIn) -> None:
        if ctx.space_id is None:
            raise Forbidden("space_required", "记录作答证据需要 space 上下文")
        if event.space_id != ctx.space_id:
            raise Forbidden(
                "space_mismatch",
                "事件 space_id 必须等于请求上下文 space_id",
                details={
                    "context_space_id": str(ctx.space_id),
                    "event_space_id": str(event.space_id),
                },
            )
        if ctx.user_id is None:
            raise Forbidden("user_required", "记录作答证据需要登录用户")
        if event.user_id != ctx.user_id and not is_admin_context(ctx):
            raise Forbidden(
                "user_mismatch",
                "只能记录自己的作答（管理员例外）",
                details={"event_user_id": str(event.user_id)},
            )

    async def _ensure_target_membership(
        self,
        identity: IdentityService,
        ctx: RequestContext,
        event: AttemptEventIn,
    ) -> None:
        """管理员代录时，被代录用户也必须是该 space 的有效成员。

        ``ensure_member`` 只校验调用者；不做这一步会留下「给非成员写证据」的
        口子（数据库层无 membership 复合外键，见 models.py 的说明）。
        """

        if event.user_id == ctx.user_id:
            return
        membership = await identity.get_membership(
            ctx, event.space_id, event.user_id
        )
        status = getattr(membership, "status", None) if membership else None
        if membership is None or status not in (None, "active"):
            raise Forbidden(
                "target_not_member",
                "被代录用户不是该 space 的有效成员",
                details={"event_user_id": str(event.user_id)},
            )

    def _lock_keys(self, user_id: UUID, knowledge_point_ids: Sequence[UUID]) -> list[str]:
        return [
            f"kp:{user_id}:{knowledge_point_id}"
            for knowledge_point_id in knowledge_point_ids
        ]

    async def _acquire_db_locks(
        self,
        session: AsyncSession,
        user_id: UUID,
        knowledge_point_ids: Sequence[UUID],
    ) -> None:
        """PostgreSQL：事务级 advisory lock（SQLite 无此能力，用进程内锁）。"""

        if self._dialect != "postgresql":
            return
        for knowledge_point_id in sorted(knowledge_point_ids, key=str):
            await session.execute(
                text("SELECT pg_advisory_xact_lock(hashtext(:key))"),
                {"key": f"{user_id}:{knowledge_point_id}"},
            )

    # -- 查询 ---------------------------------------------------------------
    async def _find_by_client_attempt_id(
        self,
        session: AsyncSession,
        event: AttemptEventIn,
    ) -> models.AttemptEvent | None:
        result = await session.execute(
            select(models.AttemptEvent).where(
                models.AttemptEvent.space_id == event.space_id,
                models.AttemptEvent.user_id == event.user_id,
                models.AttemptEvent.client_attempt_id == event.client_attempt_id,
            )
        )
        return result.scalars().first()

    async def _get_event(self, attempt_id: UUID) -> models.AttemptEvent | None:
        async with self._db.session() as session:
            return await session.get(models.AttemptEvent, attempt_id)

    async def get_attempt(
        self,
        ctx: RequestContext,
        attempt_id: UUID,
    ) -> AttemptEventOut:
        """按 id 取单条事件（本人或管理员；跨 space 一律 NotFound）。"""

        row = await self._get_event(attempt_id)
        if row is None or row.space_id != ctx.space_id:
            raise NotFound(
                "attempt_not_found",
                "作答事件不存在或不在当前 space",
                details={"attempt_id": str(attempt_id)},
            )
        if row.user_id != ctx.user_id and not is_admin_context(ctx):
            raise Forbidden(
                "user_out_of_scope",
                "只能查看自己的作答事件",
                details={"attempt_id": str(attempt_id)},
            )
        return self._to_out(row, from_cache=False)

    # -- 构造输出 -----------------------------------------------------------
    @staticmethod
    def _to_out(
        row: models.AttemptEvent,
        *,
        from_cache: bool,
    ) -> AttemptEventOut:
        metadata: dict[str, Any] = {
            "from_cache": from_cache,
            "knowledge_point_ids": list(row.knowledge_point_ids or ()),
        }
        return AttemptEventOut(
            attempt_id=row.attempt_id,
            space_id=row.space_id,
            user_id=row.user_id,
            question_id=row.question_id,
            question_version=int(row.question_version),
            evidence_type=EvidenceType(row.evidence_type),
            hint_level_used=EvidenceHintLevel(row.hint_level_used),
            is_correct=bool(row.is_correct),
            evidence_weight=float(row.evidence_weight),
            weight_source=WeightSource(row.weight_source),
            created_at=as_utc(row.created_at),
            client_attempt_id=row.client_attempt_id,
            viewed_solution_before_answer=bool(row.viewed_solution_before_answer),
            is_retest=bool(row.is_retest),
            parent_attempt_id=row.parent_attempt_id,
            duration_ms=row.duration_ms,
            step_records=row.step_records,
            error_type=row.error_type,
            hint_detail=row.hint_detail,
            parser_confidence=(
                float(row.parser_confidence)
                if row.parser_confidence is not None
                else None
            ),
            external_task_id=row.external_task_id,
            soft_evidence_weight=(
                float(row.soft_evidence_weight)
                if row.soft_evidence_weight is not None
                else None
            ),
            corrects_attempt_id=row.corrects_attempt_id,
            estimator_version=row.estimator_version,
            metadata=metadata,
        )

    def _event_payload(
        self,
        row: models.AttemptEvent,
        snapshots: Sequence[StateSnapshot],
        *,
        corrected: bool,
    ) -> dict[str, Any]:
        return {
            "attempt_id": str(row.attempt_id),
            "space_id": str(row.space_id),
            "user_id": str(row.user_id),
            # planning 的 E3 复测任务必须带题：这里的 question_id 就是待复测的
            # 原题，订阅者会透传给 ``create_retest_task(question_id=...)``。
            "question_id": str(row.question_id),
            "knowledge_point_id": (
                str(row.knowledge_point_id) if row.knowledge_point_id else None
            ),
            "knowledge_point_ids": [
                str(item) for item in (row.knowledge_point_ids or ())
            ],
            "evidence_type": row.evidence_type,
            "is_correct": bool(row.is_correct),
            "is_retest": bool(row.is_retest),
            # 6.2.1 自动排程需要耗时判定 pass / pass_slow（> 2 × 预计）。
            "duration_ms": row.duration_ms,
            "occurred_at": as_utc(row.created_at).isoformat(),
            "corrects_attempt_id": (
                str(row.corrects_attempt_id) if row.corrects_attempt_id else None
            ),
            # E3 写入后必须触发变式/延迟复测入队（项目书 §7.4）；本模块只发布
            # 事件与标记，真正的入队由 planning 订阅 attempt.recorded 完成。
            "requires_variant_retest": row.evidence_type == EvidenceType.E3.value,
            "knowledge_state_changes": [
                {
                    "knowledge_point_id": str(item.knowledge_point_id),
                    "mastery_level": item.mastery_level.value,
                    "mastery_prob": round(item.mastery_prob, 6),
                    "uncertainty": round(item.uncertainty, 6),
                    "independent_sample_count": item.independent_sample_count,
                    "provisional": item.provisional,
                }
                for item in snapshots
            ],
            "corrected": corrected,
        }

    def _build_row(
        self,
        event: AttemptEventIn,
        *,
        info: QuestionInfo | None,
        now: datetime,
        corrects_attempt_id: UUID | None = None,
        stage_tag: str | None = None,
        knowledge_point_ids: Sequence[UUID] = (),
        question_version: int | None = None,
    ) -> models.AttemptEvent:
        # 复测降权：``is_retest`` + ``retest_degraded`` 标记 → degraded（−0.10）。
        # 在这里统一收口，``record`` / ``correct`` 都走同一条权重口径。
        event = apply_retest_degradation(event)
        weights = resolve_weights(event)
        kp_ids = tuple(knowledge_point_ids)
        version = (
            question_version
            if question_version is not None
            else (info.version if info is not None else event.question_version)
        )
        return models.AttemptEvent(
            attempt_id=uuid4(),
            space_id=event.space_id,
            user_id=event.user_id,
            question_id=event.question_id,
            question_version=int(version),
            stage_tag=info.stage_tag if info is not None else stage_tag,
            evidence_type=event.evidence_type.value,
            hint_level_used=event.hint_level_used.value,
            viewed_solution_before_answer=bool(event.viewed_solution_before_answer),
            is_correct=bool(event.is_correct),
            duration_ms=event.duration_ms,
            step_records=event.step_records,
            error_type=event.error_type,
            evidence_weight=weights.evidence_weight,
            weight_source=weights.weight_source.value,
            soft_evidence_weight=weights.soft_evidence_weight,
            hint_detail=event.hint_detail,
            parser_confidence=event.parser_confidence,
            external_task_id=event.external_task_id,
            is_retest=bool(event.is_retest),
            parent_attempt_id=event.parent_attempt_id,
            client_attempt_id=event.client_attempt_id,
            corrects_attempt_id=corrects_attempt_id,
            knowledge_point_id=kp_ids[0] if kp_ids else None,
            knowledge_point_ids=[str(item) for item in kp_ids] or None,
            estimator_version=ESTIMATOR_VERSION,
            created_at=as_utc(now),
        )

    # -- 影子旁路：pyBKT 预测（只写 shadow_predictions） --------------------
    async def _observe_shadow(
        self,
        session: AsyncSession,
        row: models.AttemptEvent,
        knowledge_point_ids: Sequence[UUID],
        histories: dict[UUID, list[Any]],
    ) -> None:
        """独立作答落库后旁路；只写影子表，不触碰 mastery / due_at / 画像。"""

        observer = ShadowPredictionService(self._db)
        await observer.observe_from_samples(
            session,
            space_id=row.space_id,
            user_id=row.user_id,
            knowledge_point_ids=knowledge_point_ids,
            attempt_id=row.attempt_id,
            question_id=row.question_id,
            evidence_type=str(row.evidence_type),
            hint_level_used=str(row.hint_level_used),
            viewed_solution_before_answer=bool(row.viewed_solution_before_answer),
            is_correct=bool(row.is_correct),
            occurred_at=as_utc(row.created_at),
            samples_by_kp=histories,
        )

    # -- 写入口 1：记录作答 -------------------------------------------------
    async def record(
        self,
        ctx: RequestContext,
        event: AttemptEventIn,
    ) -> AttemptEventOut:
        event = coerce_event(event)
        self._check_context_scope(ctx, event)
        identity = self._require_identity()
        await identity.ensure_member(ctx, event.space_id)
        await self._ensure_target_membership(identity, ctx, event)

        questions = self._require_questions()
        info = await questions.get_question_for_attempt(ctx, event.question_id)
        if int(event.question_version) != int(info.version):
            raise Conflict(
                "question_version_stale",
                "题目版本已变更，请刷新题目后重新作答",
                details={
                    "expected_version": int(info.version),
                    "provided_version": int(event.question_version),
                },
            )
        validate_event(event)

        now = self._now()
        knowledge_point_ids = tuple(info.knowledge_point_ids)
        lock_keys = [
            f"client:{event.space_id}:{event.user_id}:{event.client_attempt_id}",
            *self._lock_keys(event.user_id, knowledge_point_ids),
        ]
        async with self._locks.hold(lock_keys):
            async with self._db.session() as check_session:
                existing = await self._find_by_client_attempt_id(check_session, event)
            if existing is not None:
                return self._to_out(existing, from_cache=True)

            snapshots: list[StateSnapshot] = []
            try:
                async with self._db.session() as session:
                    await self._acquire_db_locks(
                        session, event.user_id, knowledge_point_ids
                    )
                    row = self._build_row(
                        event,
                        info=info,
                        now=now,
                        knowledge_point_ids=knowledge_point_ids,
                    )
                    session.add(row)
                    # 一次 IN 查询取齐所有受影响考点：状态行 + 历史样本。
                    # 多考点题目因此不再对每个考点各扫一遍用户全历史。
                    state_rows = await self._states.load_rows(
                        session, event.user_id, knowledge_point_ids
                    )
                    histories = await self._states.load_samples_many(
                        session, event.user_id, knowledge_point_ids, now=now
                    )
                    for knowledge_point_id in knowledge_point_ids:
                        snapshots.append(
                            await self._states.apply_event(
                                session,
                                user_id=event.user_id,
                                knowledge_point_id=knowledge_point_id,
                                event=row,
                                now=now,
                                space_id=event.space_id,
                                row=state_rows.get(knowledge_point_id),
                                history=histories.get(knowledge_point_id),
                            )
                        )
                    try:
                        # SAVEPOINT 隔离：影子失败只回滚影子写入，主作答继续提交。
                        async with session.begin_nested():
                            await self._observe_shadow(
                                session, row, knowledge_point_ids, histories
                            )
                    except Exception:  # noqa: BLE001 - 影子旁路不得影响主流程
                        logger.warning(
                            "影子预测旁路失败 attempt=%s（主作答不受影响）",
                            row.attempt_id,
                            exc_info=True,
                        )
                    payload = self._event_payload(row, snapshots, corrected=False)
            except IntegrityError:
                # 并发下另一个请求抢先写入同一 client_attempt_id：幂等返回。
                async with self._db.session() as check_session:
                    existing = await self._find_by_client_attempt_id(
                        check_session, event
                    )
                if existing is None:
                    raise
                return self._to_out(existing, from_cache=True)

        await self._events.publish(Events.ATTEMPT_RECORDED, payload)
        logger.info(
            "作答证据已入账 attempt=%s user=%s kp=%s evidence=%s",
            row.attempt_id,
            event.user_id,
            len(knowledge_point_ids),
            event.evidence_type.value,
        )
        return self._to_out(row, from_cache=False)

    # -- 写入口 1b：服务端判分（练习作答三态） -----------------------------
    async def record_graded(
        self,
        ctx: RequestContext,
        payload: Any,
    ) -> tuple[AttemptEventOut | None, GradingResult]:
        """按共享判分契约处理一次练习作答。

        * 客观题 → 自动判分并写证据（看解析/提示/复测/变式决定证据等级）；
        * 主观题或无法判定 → ``pending_review``，**不写任何证据**；
        * ``self_report=True`` → 只写低权重 E3，不进入独立计数。

        成功入账时复用 :meth:`record` 的 ``client_attempt_id`` 幂等语义；
        返回 ``(None, result)`` 表示待审核，调用方不应把其计入独立样本。
        """

        info = await self._require_questions().get_question_for_attempt(
            ctx, payload.question_id
        )
        if int(payload.question_version) != int(info.version):
            raise Conflict(
                "question_version_stale",
                "题目版本已变更，请刷新题目后重新作答",
                details={
                    "expected_version": int(info.version),
                    "provided_version": int(payload.question_version),
                },
            )
        step_records = dict(payload.step_records or {})
        result = resolve_grading(
            info.question_type,
            info.answer,
            payload.submitted_answer,
            self_report=bool(getattr(payload, "self_report", False)),
            viewed_solution=bool(payload.viewed_solution_before_answer),
            hint_level=(
                payload.hint_level_used
                or HintLevel.L0
            ),
            is_retest=bool(payload.is_retest),
            is_variant=bool(
                step_records.get("variant_type") or step_records.get("is_variant")
            ),
        )
        if result.pending:
            return None, result

        step_records.update(
            {
                "grading_source": result.source.value,
                "question_version": int(info.version),
                "auto_graded": result.source is GradingSource.OBJECTIVE_AUTO,
                "self_report": result.source is GradingSource.SELF_REPORT,
            }
        )
        event = payload.to_event(
            ctx,
            is_correct=bool(result.is_correct),
            evidence_type=result.evidence_type,
            hint_level_used=payload.hint_level_used or HintLevel.L0,
            step_records=step_records,
        )
        out = await self.record(ctx, event)
        return out, result

    # -- 写入口 2：更正 -----------------------------------------------------
    async def correct(
        self,
        ctx: RequestContext,
        original_attempt_id: UUID,
        event: AttemptEventIn,
    ) -> AttemptEventOut:
        event = coerce_event(event)
        self._check_context_scope(ctx, event)
        identity = self._require_identity()
        await identity.ensure_member(ctx, event.space_id)
        await self._ensure_target_membership(identity, ctx, event)

        original = await self._get_event(original_attempt_id)
        if original is None or original.space_id != ctx.space_id:
            raise NotFound(
                "attempt_not_found",
                "被更正的作答事件不存在或不在当前 space",
                details={"attempt_id": str(original_attempt_id)},
            )
        if original.user_id != event.user_id:
            raise Forbidden(
                "attempt_user_mismatch",
                "更正事件的 user_id 必须与被更正事件一致",
                details={"original_user_id": str(original.user_id)},
            )
        if original.corrects_attempt_id is not None:
            raise Conflict(
                "attempt_already_correction",
                "不能更正一条更正事件",
                details={"attempt_id": str(original_attempt_id)},
            )
        if event.question_id != original.question_id:
            raise ValidationFailed(
                "correction_question_mismatch",
                "更正事件必须针对同一道题",
                details={},
            )
        expected_correct = not bool(original.is_correct)
        if bool(event.is_correct) != expected_correct:
            raise ValidationFailed(
                "correction_must_invert",
                "更正事件的 is_correct 必须与原事件相反（反向事件语义）",
                details={
                    "original_is_correct": bool(original.is_correct),
                    "expected_is_correct": expected_correct,
                },
            )
        validate_event(event)

        # 更正事件继承原事件的 question_version / stage_tag / 知识点快照：
        # 题目后续改版不能改写历史证据的归属。
        knowledge_point_ids = tuple(
            UUID(item)
            for item in (original.knowledge_point_ids or ())
        )
        if not knowledge_point_ids and original.knowledge_point_id is not None:
            knowledge_point_ids = (original.knowledge_point_id,)

        now = self._now()
        lock_keys = [
            f"client:{event.space_id}:{event.user_id}:{event.client_attempt_id}",
            *self._lock_keys(event.user_id, knowledge_point_ids),
        ]
        async with self._locks.hold(lock_keys):
            async with self._db.session() as check_session:
                existing = await self._find_by_client_attempt_id(check_session, event)
            if existing is not None:
                return self._to_out(existing, from_cache=True)

            snapshots: list[StateSnapshot] = []
            try:
                async with self._db.session() as session:
                    await self._acquire_db_locks(
                        session, event.user_id, knowledge_point_ids
                    )
                    row = self._build_row(
                        event,
                        info=None,
                        now=now,
                        corrects_attempt_id=original.attempt_id,
                        stage_tag=original.stage_tag,
                        knowledge_point_ids=knowledge_point_ids,
                        question_version=int(original.question_version),
                    )
                    session.add(row)
                    await session.flush()
                    # 更正事件必须已落库（它对原事件作废）→ 先 flush 再批量读。
                    state_rows = await self._states.load_rows(
                        session, event.user_id, knowledge_point_ids
                    )
                    histories = await self._states.load_samples_many(
                        session, event.user_id, knowledge_point_ids, now=now
                    )
                    for knowledge_point_id in knowledge_point_ids:
                        snapshots.append(
                            await self._states.recompute(
                                session,
                                user_id=event.user_id,
                                knowledge_point_id=knowledge_point_id,
                                now=now,
                                space_id=event.space_id,
                                row=state_rows.get(knowledge_point_id),
                                samples=histories.get(knowledge_point_id),
                            )
                        )
                    payload = self._event_payload(row, snapshots, corrected=True)
            except IntegrityError:
                async with self._db.session() as check_session:
                    existing = await self._find_by_client_attempt_id(
                        check_session, event
                    )
                if existing is None:
                    raise
                return self._to_out(existing, from_cache=True)

        await self._events.publish(Events.ATTEMPT_CORRECTED, payload)
        logger.info(
            "作答更正已入账 attempt=%s corrects=%s",
            row.attempt_id,
            original.attempt_id,
        )
        return self._to_out(row, from_cache=False)

    # -- 列表 ---------------------------------------------------------------
    async def list_events(
        self,
        ctx: RequestContext,
        *,
        question_id: UUID | None = None,
        knowledge_point_id: UUID | None = None,
        is_retest: bool | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[AttemptEventOut], int]:
        """只返回本人事件；管理员可看本 space 全部（项目书 8.2 隔离）。"""

        if ctx.space_id is None:
            raise Forbidden("space_required", "需要 space 上下文")
        if ctx.user_id is None:
            raise Forbidden("user_required", "需要登录用户")
        if limit <= 0 or limit > 200:
            raise ValidationFailed("invalid_limit", "limit 必须在 1..200", details={})
        if offset < 0:
            raise ValidationFailed("invalid_offset", "offset 不能为负数", details={})

        conditions = [models.AttemptEvent.space_id == ctx.space_id]
        if not is_admin_context(ctx):
            conditions.append(models.AttemptEvent.user_id == ctx.user_id)
        if question_id is not None:
            conditions.append(models.AttemptEvent.question_id == question_id)
        if knowledge_point_id is not None:
            # 主考点走索引；多考点题目的次要考点用 JSON 文本包含匹配
            # （SQLite 与 Postgres 都可执行；生产可换 GIN 索引的 jsonb 查询）。
            conditions.append(
                or_(
                    models.AttemptEvent.knowledge_point_id == knowledge_point_id,
                    cast(models.AttemptEvent.knowledge_point_ids, String).like(
                        f'%"{knowledge_point_id}"%'
                    ),
                )
            )
        if is_retest is not None:
            conditions.append(models.AttemptEvent.is_retest == is_retest)

        async with self._db.session() as session:
            total = await session.scalar(
                select(func.count()).select_from(models.AttemptEvent).where(*conditions)
            )
            result = await session.execute(
                select(models.AttemptEvent)
                .where(*conditions)
                .order_by(
                    models.AttemptEvent.created_at.desc(),
                    models.AttemptEvent.attempt_id.desc(),
                )
                .limit(limit)
                .offset(offset)
            )
            rows = list(result.scalars().all())
        return [self._to_out(row, from_cache=False) for row in rows], int(total or 0)


# ---------------------------------------------------------------------------
# 跨模块只读状态服务
# ---------------------------------------------------------------------------


class SqlKnowledgeStateService(KnowledgeStateService):
    """``KnowledgeStateService`` 实现：账号级状态读接口（懒衰减读时派生）。"""

    def __init__(
        self,
        db: Database,
        *,
        state_repository: StateRepository,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._states = state_repository
        self._clock = clock or utcnow

    def _now(self) -> datetime:
        return as_utc(self._clock())

    async def get_state(
        self,
        ctx: RequestContext,
        user_id: UUID,
        knowledge_point_id: UUID,
    ) -> KnowledgeStateView | None:
        now = self._now()
        async with self._db.session() as session:
            row = await self._states.get_row(session, user_id, knowledge_point_id)
            if row is None:
                return None
            return self._states.view_for_row(row, now)

    async def list_states(
        self,
        ctx: RequestContext,
        user_id: UUID,
        *,
        knowledge_point_ids: tuple[UUID, ...] = (),
    ) -> list[KnowledgeStateView]:
        now = self._now()
        conditions = [models.UserKnowledgeState.user_id == user_id]
        if knowledge_point_ids:
            conditions.append(
                models.UserKnowledgeState.knowledge_point_id.in_(
                    tuple(knowledge_point_ids)
                )
            )
        async with self._db.session() as session:
            result = await session.execute(
                select(models.UserKnowledgeState)
                .where(*conditions)
                .order_by(models.UserKnowledgeState.updated_at.desc())
            )
            rows = list(result.scalars().all())
        return [self._states.view_for_row(row, now) for row in rows]

    # -- 扩展（本模块 REST 用，不属于跨模块契约） ---------------------------
    async def recompute(
        self,
        ctx: RequestContext,
        user_id: UUID,
        knowledge_point_id: UUID,
    ) -> KnowledgeStateView:
        """管理端重算：从事件历史重放 A/B（不改历史行）。"""

        now = self._now()
        async with self._db.session() as session:
            snapshot = await self._states.recompute(
                session,
                user_id=user_id,
                knowledge_point_id=knowledge_point_id,
                now=now,
                space_id=ctx.space_id,
            )
        logger.info(
            "知识点状态已重算 user=%s kp=%s level=%s",
            user_id,
            knowledge_point_id,
            snapshot.mastery_level.value,
        )
        return snapshot_to_view(snapshot)

    async def list_scheduled_states(
        self,
        ctx: RequestContext,
        user_id: UUID,
        *,
        due_before: datetime | None = None,
        knowledge_point_ids: Sequence[UUID] = (),
    ) -> list[dict[str, Any]]:
        """排程读扩展（``user_knowledge_states`` 的权威 ``next_review_at``）。

        只读、只属于本模块的表；不属于跨模块 ``KnowledgeStateService`` 契约
        （契约签名被任务书固定，不得修改）。``planning`` 通过
        ``getattr`` 鸭子类型探测调用，缺省时回落到它自己的任务账本：

        * 6.2.1 ``next_due`` / ``GET /planning/due`` 的权威来源；
        * 自动排程需要的当前 ``sched_step``（6.2.1 更新表）。

        ``knowledge_point_ids`` 给出时用**一次 ``IN`` 查询**只读这些考点（自动
        排程只关心本次作答涉及的 1–3 个考点，不必把该用户全部状态行读回来）；
        省略时保持原语义（全部状态行，``next_due`` 需要全量口径）。

        永远只返回**调用者可以看到的**用户行：管理员可跨用户，普通成员只能
        读自己（与 ``list_events`` 的口径一致）。
        """

        if ctx.user_id is None:
            raise Forbidden("user_required", "需要登录用户")
        if user_id != ctx.user_id and not is_admin_context(ctx):
            raise Forbidden(
                "user_out_of_scope",
                "只能查看自己的排程状态",
                details={"user_id": str(user_id)},
            )
        conditions = [models.UserKnowledgeState.user_id == user_id]
        points = tuple(dict.fromkeys(knowledge_point_ids))
        if points:
            conditions.append(
                models.UserKnowledgeState.knowledge_point_id.in_(points)
            )
        if due_before is not None:
            conditions.append(
                models.UserKnowledgeState.next_review_at.is_not(None)
            )
            conditions.append(
                models.UserKnowledgeState.next_review_at
                <= as_utc(due_before)
            )
        async with self._db.session() as session:
            result = await session.execute(
                select(models.UserKnowledgeState)
                .where(*conditions)
                .order_by(models.UserKnowledgeState.next_review_at.asc())
                .limit(MAX_REPLAY_EVENTS)
            )
            rows = list(result.scalars().all())
        now = self._now()
        return [
            {
                "user_id": str(row.user_id),
                "knowledge_point_id": str(row.knowledge_point_id),
                "sched_step": int(row.sched_step or 0),
                "next_review_at": (
                    as_utc(row.next_review_at) if row.next_review_at else None
                ),
                "mastery_prob": mastery_probability(
                    self._states.beta_state_from_row(row), now
                ),
                "independent_sample_count": int(row.independent_sample_count or 0),
            }
            for row in rows
        ]

    async def list_capability_states(
        self,
        ctx: RequestContext,
        user_id: UUID,
    ) -> list[dict[str, Any]]:
        async with self._db.session() as session:
            result = await session.execute(
                select(models.UserCapabilityState)
                .where(models.UserCapabilityState.user_id == user_id)
                .order_by(models.UserCapabilityState.capability_id)
            )
            rows = list(result.scalars().all())
        return [
            {
                "user_id": str(row.user_id),
                "capability_id": str(row.capability_id),
                "estimate": float(row.estimate),
                "uncertainty": float(row.uncertainty),
                "sample_count": int(row.sample_count),
                "estimator_version": row.estimator_version,
                "as_of": as_utc(row.as_of),
                "schema_version": int(row.schema_version or 1),
            }
            for row in rows
        ]


__all__ = [
    "ADMIN_ROLES",
    "MAX_REPLAY_EVENTS",
    "RETEST_DEGRADED_MARKER",
    "SqlEvidenceEventStore",
    "SqlKnowledgeStateService",
    "StateRepository",
    "StateSnapshot",
    "apply_retest_degradation",
    "is_admin_context",
    "is_degraded_retest",
    "snapshot_to_view",
]