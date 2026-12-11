"""``diagnosis`` 模块实现：第 0 层先验服务 + 第 1 层诊断会话。

两个实现：

* :class:`SqlPriorSignalService` —— 读 ``user_prior_signals``，按 4.4 降级链
  返回 :class:`Prior`；``attempts`` 的 ``StateRepository`` 通过
  ``prior_provider`` 回调消费（依赖倒置，见 ``attempts/module.py``）。
* :class:`SqlDiagnosisService` —— 诊断会话生命周期。每题作答只经 kernel
  ``EvidenceEventStore.record`` 写 ``attempt_events``（``E1`` / ``L0``），
  **本模块不直接触碰 attempts 的表**；停诊结论写 ``diagnosis_verdicts``，
  一律 ``provisional=True``。

会话内后验 = 第 0 层先验 + 本次 session 内的 E1 序列（见 ``stats.py``）。
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.context import ModuleContext
from app.kernel.contracts.config import ConfigRegistryProtocol
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import (
    AttemptEventIn,
    EvidenceEventStore,
    EvidenceType,
    HintLevel,
)
from app.kernel.db.database import Database
from app.kernel.grading import GradingSource, resolve_grading
from app.kernel.errors import (
    Conflict,
    Forbidden,
    NotFound,
    ServiceNotFound,
    ValidationFailed,
)
from app.modules.diagnosis import models, stop_rules
from app.modules.diagnosis.contracts import (
    PRIOR_PRIORITY,
    PRIOR_SOURCES,
    AnswerResult,
    DiagnosisService,
    DiagnosisSessionView,
    DiagnosisVerdictView,
    NextQuestionView,
    Prior,
    PriorSignalService,
)
from app.modules.diagnosis.prior import resolve_prior
from app.modules.diagnosis.selection import (
    DEFAULT_GAMMA,
    MAX_PER_KNOWLEDGE_POINT,
    MAX_QUESTIONS_PER_SESSION,
    predicted_probability,
    select_question,
)
from app.modules.diagnosis.stats import (
    estimate_mean,
    posterior_for,
    verdict_level,
)
from app.modules.diagnosis.stop_rules import (
    DEFAULT_HALF_WIDTH_THRESHOLD,
    DEFAULT_MAX_SESSION_MS,
    DEFAULT_PREDICTION_STREAK,
    DEFAULT_QUESTION_BUDGET,
    STOP_USER,
    NodeRecord,
    StopDecision,
)
from app.modules.identity.contracts import IdentityService
from app.modules.questions.contracts import QuestionBankService

logger = logging.getLogger(__name__)

#: 配置段名；缺省时使用本文件的默认值（不强制改 kernel defaults）。
CONFIG_SECTION = "diagnosis"

#: 单次诊断的题量硬上限（4.4：单 session ≤20 题）。
SESSION_QUESTION_CAP = MAX_QUESTIONS_PER_SESSION

#: 同用户同学段的 session 上限（4.4：初始诊断最多 3 个 session）。
DEFAULT_MAX_SESSIONS = 3


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_user(ctx: RequestContext) -> UUID:
    if ctx.user_id is None:
        raise Forbidden("user_required", "该接口需要登录用户")
    return ctx.user_id


def _require_space(ctx: RequestContext) -> UUID:
    if ctx.space_id is None:
        raise Forbidden("space_required", "该接口需要 space 上下文")
    return ctx.space_id


def _as_int(value: object, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def _as_float(value: object, default: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return default
    return default


# ---------------------------------------------------------------------------
# 第 0 层：先验信号服务
# ---------------------------------------------------------------------------


class SqlPriorSignalService(PriorSignalService):
    """``user_prior_signals`` 的读写 + 降级链（4.4 第 0 层）。"""

    def __init__(
        self,
        db: Database,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._clock = clock or utcnow

    async def get_prior(self, user_id: UUID, knowledge_point_id: UUID) -> Prior:
        """按 ``imported → self_report → graph_topology → peer_aggregate →
        llm_draft → uniform`` 返回第一条可用先验。"""

        async with self._db.session() as session:
            result = await session.execute(
                select(models.UserPriorSignal).where(
                    models.UserPriorSignal.user_id == user_id,
                    models.UserPriorSignal.knowledge_point_id == knowledge_point_id,
                )
            )
            rows = list(result.scalars().all())
        signals: dict[str, models.UserPriorSignal] = {
            row.source: row for row in rows if row.source in PRIOR_SOURCES
        }
        return resolve_prior(signals)

    async def record_signal(
        self,
        user_id: UUID,
        knowledge_point_id: UUID,
        *,
        source: str,
        payload: Mapping[str, object] | None = None,
        confidence: float | None = None,
        version: str | None = None,
    ) -> None:
        """写入/覆盖一档信号；``uniform`` 是兜底虚拟档，不允许落库。"""

        normalized = (source or "").strip()
        if normalized not in PRIOR_PRIORITY:
            raise ValidationFailed(
                "invalid_prior_source",
                "先验来源必须是 imported / self_report / graph_topology / "
                "peer_aggregate / llm_draft 之一（uniform 为兜底，不落库）",
                details={"source": source},
            )
        payload_dict = dict(payload or {})
        if confidence is not None:
            confidence = min(1.0, max(0.0, float(confidence)))
        version_value = (version or "").strip() or f"{normalized}:v1"
        async with self._db.session() as session:
            result = await session.execute(
                select(models.UserPriorSignal).where(
                    models.UserPriorSignal.user_id == user_id,
                    models.UserPriorSignal.knowledge_point_id == knowledge_point_id,
                    models.UserPriorSignal.source == normalized,
                )
            )
            row = result.scalars().first()
            if row is None:
                session.add(
                    models.UserPriorSignal(
                        user_id=user_id,
                        knowledge_point_id=knowledge_point_id,
                        source=normalized,
                        confidence=confidence,
                        payload=payload_dict,
                        version=version_value,
                    )
                )
                return
            row.payload = payload_dict
            row.confidence = confidence
            row.version = version_value


# ---------------------------------------------------------------------------
# 第 1 层：诊断会话服务
# ---------------------------------------------------------------------------


class SqlDiagnosisService(DiagnosisService):
    """节点化诊断会话：创建、答题、停诊、结论、下一题。"""

    def __init__(
        self,
        db: Database,
        *,
        config: ConfigRegistryProtocol,
        module_ctx: ModuleContext | None = None,
        identity: IdentityService | None = None,
        questions: QuestionBankService | None = None,
        evidence: EvidenceEventStore | None = None,
        prior_service: PriorSignalService | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._module_ctx = module_ctx
        self._identity = identity
        self._questions = questions
        self._evidence = evidence
        self._prior = prior_service
        self._clock = clock or utcnow

    # -- 依赖解析 -----------------------------------------------------------
    def _require_identity(self) -> IdentityService:
        if self._identity is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "identity_service_unavailable",
                    "diagnosis 需要 IdentityService 校验成员关系",
                )
            self._identity = self._module_ctx.get_service(IdentityService)
        return self._identity

    def _require_questions(self) -> QuestionBankService:
        if self._questions is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "question_service_unavailable",
                    "diagnosis 需要 QuestionBankService 取候选题目",
                )
            self._questions = self._module_ctx.get_service(QuestionBankService)
        return self._questions

    def _require_evidence(self) -> EvidenceEventStore:
        if self._evidence is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "evidence_store_unavailable",
                    "diagnosis 需要 EvidenceEventStore 写入 E1 证据",
                )
            self._evidence = self._module_ctx.get_service(EvidenceEventStore)
        return self._evidence

    def _prior_service(self) -> PriorSignalService:
        if self._prior is None:
            if self._module_ctx is None:
                raise ServiceNotFound(
                    "prior_signal_service_unavailable",
                    "diagnosis 需要 PriorSignalService 取第 0 层先验",
                )
            self._prior = self._module_ctx.get_service(PriorSignalService)
        return self._prior

    # -- 配置 ---------------------------------------------------------------
    def _settings(self, space_id: UUID | None) -> Mapping[str, object]:
        section = self._config.get(space_id, CONFIG_SECTION, None)
        return section if isinstance(section, Mapping) else {}

    def _int_setting(self, space_id: UUID | None, key: str, default: int) -> int:
        return _as_int(self._settings(space_id).get(key, default), default)

    def _float_setting(
        self, space_id: UUID | None, key: str, default: float
    ) -> float:
        return _as_float(self._settings(space_id).get(key, default), default)

    # -- 投影 ---------------------------------------------------------------
    @staticmethod
    def _view(row: models.DiagnosisSession) -> DiagnosisSessionView:
        return DiagnosisSessionView(
            session_id=row.id,
            space_id=row.space_id,
            user_id=row.user_id,
            stage_tag=row.stage_tag,
            status=row.status,
            question_budget=int(row.question_budget),
            asked_count=int(row.asked_count),
            max_sessions=int(row.max_sessions),
            started_at=as_utc(row.started_at) or utcnow(),
            ended_at=as_utc(row.ended_at),
            provisional=bool(row.provisional),
            stopped_reason=row.stopped_reason,
            verdict=row.verdict,
        )

    @staticmethod
    def _verdict_view(row: models.DiagnosisVerdict) -> DiagnosisVerdictView:
        return DiagnosisVerdictView(
            knowledge_point_id=row.knowledge_point_id,
            level=row.level,
            mastery_estimate=float(row.mastery_estimate),
            uncertainty=float(row.uncertainty),
            is_provisional=bool(row.is_provisional),
            unstable=False,
        )

    # -- 读 ---------------------------------------------------------------
    async def _get_owned(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        session_id: UUID,
    ) -> models.DiagnosisSession:
        user_id = _require_user(ctx)
        row = await session.get(models.DiagnosisSession, session_id)
        if row is None or row.space_id != ctx.space_id:
            raise NotFound(
                "diagnosis_session_not_found",
                "诊断会话不存在或不在当前 space",
                details={"session_id": str(session_id)},
            )
        if row.user_id != user_id:
            raise Forbidden(
                "diagnosis_session_owner_only",
                "只能访问自己的诊断会话",
                details={"session_id": str(session_id)},
            )
        return row

    @staticmethod
    async def _load_nodes(
        session: AsyncSession,
        session_id: UUID,
    ) -> list[models.DiagnosisNode]:
        result = await session.execute(
            select(models.DiagnosisNode)
            .where(models.DiagnosisNode.session_id == session_id)
            .order_by(
                models.DiagnosisNode.order.asc(),
                models.DiagnosisNode.created_at.asc(),
            )
        )
        return list(result.scalars().all())

    @staticmethod
    def _node_records(
        nodes: Sequence[models.DiagnosisNode],
    ) -> list[NodeRecord]:
        # 待审核节点（``is_correct=None``）不进入停诊规则，避免把未判定当答错。
        return [
            NodeRecord(
                knowledge_point_id=node.knowledge_point_id,
                is_correct=bool(node.is_correct),
                predicted_probability=(
                    float(node.predicted_probability)
                    if node.predicted_probability is not None
                    else None
                ),
                duration_ms=(
                    int(node.duration_ms) if node.duration_ms is not None else None
                ),
            )
            for node in nodes
            if node.is_correct is not None
        ]

    async def _p_k(
        self,
        user_id: UUID,
        knowledge_point_id: UUID,
        nodes: Sequence[models.DiagnosisNode],
        *,
        prior: Prior | None = None,
    ) -> float:
        prior_value = prior or await self._prior_service().get_prior(
            user_id, knowledge_point_id
        )
        results = [
            bool(node.is_correct)
            for node in nodes
            if node.knowledge_point_id == knowledge_point_id
            and node.is_correct is not None
        ]
        return estimate_mean(prior_value, results)

    # -- 结论 -------------------------------------------------------------
    async def _compute_verdicts(
        self,
        user_id: UUID,
        nodes: Sequence[models.DiagnosisNode],
        *,
        provisional: bool,
    ) -> list[DiagnosisVerdictView]:
        grouped: dict[UUID, list[models.DiagnosisNode]] = {}
        for node in nodes:
            if node.is_correct is None:
                # 待审核不参与结论；只统计有明确判定的节点。
                continue
            grouped.setdefault(node.knowledge_point_id, []).append(node)
        views: list[DiagnosisVerdictView] = []
        for knowledge_point_id in sorted(grouped, key=str):
            items = grouped[knowledge_point_id]
            prior = await self._prior_service().get_prior(user_id, knowledge_point_id)
            posterior = posterior_for(
                prior, [bool(item.is_correct) for item in items]
            )
            results = [bool(item.is_correct) for item in items]
            unstable = (
                len(results) >= 2 and results[-1] != results[-2]
            )
            views.append(
                DiagnosisVerdictView(
                    knowledge_point_id=knowledge_point_id,
                    level=verdict_level(
                        posterior.estimate, posterior.half_width
                    ),
                    mastery_estimate=posterior.estimate,
                    uncertainty=posterior.half_width,
                    is_provisional=provisional,
                    unstable=unstable,
                )
            )
        return views

    async def _finalize(
        self,
        session: AsyncSession,
        row: models.DiagnosisSession,
        *,
        reason: str,
        nodes: Sequence[models.DiagnosisNode],
    ) -> None:
        """写停诊状态 + 每知识点三档结论（``provisional=True``）。"""

        now = self._clock()
        row.status = "stopped"
        row.ended_at = as_utc(now)
        row.stopped_reason = reason
        row.provisional = True

        verdict_views = await self._compute_verdicts(
            row.user_id, nodes, provisional=True
        )
        for view in verdict_views:
            session.add(
                models.DiagnosisVerdict(
                    session_id=row.id,
                    knowledge_point_id=view.knowledge_point_id,
                    mastery_estimate=view.mastery_estimate,
                    uncertainty=view.uncertainty,
                    level=view.level,
                    is_provisional=True,
                )
            )
        records = self._node_records(nodes)
        row.verdict = {
            "stopped_reason": reason,
            "asked_count": int(row.asked_count),
            "duration_ms": stop_rules.total_duration_ms(records),
            "provisional": True,
            "bands": [
                {
                    "knowledge_point_id": str(view.knowledge_point_id),
                    "level": view.level,
                    "unstable": view.unstable,
                }
                for view in verdict_views
            ],
            "unstable": any(view.unstable for view in verdict_views),
        }

    # -- 停诊判定 ---------------------------------------------------------
    async def _evaluate_stop(
        self,
        row: models.DiagnosisSession,
        nodes: Sequence[models.DiagnosisNode],
        *,
        space_id: UUID,
    ) -> StopDecision:
        records = self._node_records(nodes)
        key_kp = stop_rules.key_knowledge_point(records)
        key_half_width: float | None = None
        if key_kp is not None:
            prior = await self._prior_service().get_prior(row.user_id, key_kp)
            posterior = posterior_for(
                prior,
                [
                    bool(node.is_correct)
                    for node in nodes
                    if node.knowledge_point_id == key_kp
                    and node.is_correct is not None
                ],
            )
            key_half_width = posterior.half_width
        return stop_rules.evaluate(
            records,
            asked_count=int(row.asked_count),
            question_budget=int(row.question_budget),
            key_half_width=key_half_width,
            half_width_threshold=self._float_setting(
                space_id,
                "credible_interval_half_width",
                DEFAULT_HALF_WIDTH_THRESHOLD,
            ),
            streak_length=self._int_setting(
                space_id, "prediction_streak", DEFAULT_PREDICTION_STREAK
            ),
            duration_limit_ms=self._int_setting(
                space_id, "max_session_seconds", DEFAULT_MAX_SESSION_MS // 1000
            )
            * 1000,
        )

    # -- 会话生命周期 -------------------------------------------------------
    async def create_session(
        self,
        ctx: RequestContext,
        *,
        stage_tag: str | None = None,
    ) -> DiagnosisSessionView:
        user_id = _require_user(ctx)
        space_id = _require_space(ctx)
        identity = self._require_identity()
        await identity.ensure_member(ctx, space_id)

        stage = (stage_tag or "").strip()
        if not stage:
            try:
                space = await identity.get_space(ctx, space_id)
            except Exception:  # noqa: BLE001 - 学段缺失由下面统一报 422
                space = None
            stage = str(getattr(space, "stage_tag", "") or "").strip()
        if not stage:
            raw = self._config.get(space_id, "stage_tag", None)
            stage = (
                str(raw.get("stage_tag") or "").strip()
                if isinstance(raw, Mapping)
                else str(raw or "").strip()
            )
        if not stage:
            raise ValidationFailed(
                "stage_context_required",
                "当前请求缺少可用的学段上下文（space 的 stage_tag）",
            )

        budget = min(
            SESSION_QUESTION_CAP,
            max(
                1,
                self._int_setting(
                    space_id, "question_budget", DEFAULT_QUESTION_BUDGET
                ),
            ),
        )
        max_sessions = max(
            1,
            self._int_setting(space_id, "max_sessions", DEFAULT_MAX_SESSIONS),
        )
        now = as_utc(self._clock()) or utcnow()

        async with self._db.session() as session:
            used = await session.scalar(
                select(func.count())
                .select_from(models.DiagnosisSession)
                .where(
                    models.DiagnosisSession.user_id == user_id,
                    models.DiagnosisSession.stage_tag == stage,
                )
            )
            if int(used or 0) >= max_sessions:
                raise Conflict(
                    "diagnosis_session_limit_reached",
                    "同阶段诊断会话次数已达上限",
                    details={
                        "max_sessions": max_sessions,
                        "used": int(used or 0),
                        "stage_tag": stage,
                    },
                )
            active = (
                await session.execute(
                    select(models.DiagnosisSession)
                    .where(
                        models.DiagnosisSession.user_id == user_id,
                        models.DiagnosisSession.stage_tag == stage,
                        models.DiagnosisSession.status == "active",
                    )
                    .order_by(models.DiagnosisSession.started_at.desc())
                )
            ).scalars().first()
            if active is not None:
                raise Conflict(
                    "diagnosis_session_active_exists",
                    "同阶段已有进行中的诊断会话",
                    details={"session_id": str(active.id)},
                )
            row = models.DiagnosisSession(
                space_id=space_id,
                user_id=user_id,
                stage_tag=stage,
                status="active",
                question_budget=budget,
                asked_count=0,
                max_sessions=max_sessions,
                started_at=now,
                ended_at=None,
                verdict=None,
                provisional=True,
                stopped_reason=None,
            )
            session.add(row)
            await session.flush()
            return self._view(row)

    async def get_session(
        self, ctx: RequestContext, session_id: UUID
    ) -> DiagnosisSessionView:
        _require_space(ctx)
        await self._require_identity().ensure_member(ctx, _require_space(ctx))
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            return self._view(row)

    async def next_question(
        self, ctx: RequestContext, session_id: UUID
    ) -> NextQuestionView | None:
        space_id = _require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            if row.status != "active":
                raise Conflict(
                    "diagnosis_session_not_active",
                    "诊断会话已结束，不能再出题",
                    details={"status": row.status},
                )
            if int(row.asked_count) >= int(row.question_budget):
                raise Conflict(
                    "diagnosis_session_budget_exhausted",
                    "诊断会话题量预算已用尽",
                    details={"question_budget": int(row.question_budget)},
                )
            nodes = await self._load_nodes(session, session_id)
            stage_tag = row.stage_tag
            user_id = row.user_id

        candidates = await self._require_questions().list_candidates(
            ctx, stage_tag=stage_tag, limit=200
        )
        knowledge_points = {
            kp for candidate in candidates for kp in candidate.knowledge_point_ids
        }
        p_by_knowledge_point: dict[UUID, float] = {}
        for knowledge_point_id in knowledge_points:
            p_by_knowledge_point[knowledge_point_id] = await self._p_k(
                user_id, knowledge_point_id, nodes
            )
        counts: Counter[UUID] = Counter(
            node.knowledge_point_id for node in nodes
        )
        decision = select_question(
            candidates,
            p_by_knowledge_point=p_by_knowledge_point,
            asked_question_ids={
                node.question_id for node in nodes if node.question_id is not None
            },
            per_knowledge_point_counts=counts,
            asked_question_types={
                node.question_type
                for node in nodes
                if isinstance(node.question_type, str)
            },
            max_per_knowledge_point=max(
                1,
                self._int_setting(
                    space_id,
                    "max_per_knowledge_point",
                    MAX_PER_KNOWLEDGE_POINT,
                ),
            ),
            gamma=self._float_setting(space_id, "gamma", DEFAULT_GAMMA),
        )
        if decision is None:
            return None
        question = decision.question
        return NextQuestionView(
            question_id=question.question_id,
            version=int(question.version),
            stem=question.stem,
            question_type=question.question_type,
            difficulty=question.difficulty,
            knowledge_point_ids=tuple(question.knowledge_point_ids),
            predicted_probability=decision.predicted_probability,
        )

    async def answer(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        question_id: UUID,
        is_correct: bool | None = None,
        submitted_answer: object | None = None,
        duration_ms: int | None = None,
        task_id: UUID | None = None,
        tutor_session_id: UUID | None = None,
    ) -> AnswerResult:
        user_id = _require_user(ctx)
        space_id = _require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)

        # 阶段 1：会话状态与去重（只读事务，避免与证据写入争 SQLite 写锁）。
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            if row.status != "active":
                raise Conflict(
                    "diagnosis_session_not_active",
                    "诊断会话已结束，不能继续作答",
                    details={"status": row.status},
                )
            if int(row.asked_count) >= int(row.question_budget):
                raise Conflict(
                    "diagnosis_session_budget_exhausted",
                    "诊断会话题量预算已用尽",
                    details={"question_budget": int(row.question_budget)},
                )
            nodes = await self._load_nodes(session, session_id)
            if any(node.question_id == question_id for node in nodes):
                raise Conflict(
                    "diagnosis_question_already_answered",
                    "该题已在本会话作答过（诊断题不重复出）",
                    details={"question_id": str(question_id)},
                )

        # 阶段 2：题目作用域与主知识点（questions 契约）。
        info = await self._require_questions().get_question_for_attempt(
            ctx, question_id
        )
        knowledge_point_ids = tuple(info.knowledge_point_ids)
        if not knowledge_point_ids:
            raise ValidationFailed(
                "question_without_knowledge_point",
                "诊断题必须关联至少一个知识点",
                details={"question_id": str(question_id)},
            )
        knowledge_point_id = knowledge_point_ids[0]

        # 阶段 3：预测通过概率（选题时的 q_j，供停诊规则③使用）。
        prior = await self._prior_service().get_prior(
            user_id, knowledge_point_id
        )
        p_k = await self._p_k(
            user_id, knowledge_point_id, nodes, prior=prior
        )
        probability = predicted_probability(
            p_k,
            info.difficulty,
            gamma=self._float_setting(space_id, "gamma", DEFAULT_GAMMA),
        )
        elapsed = (
            max(0, int(duration_ms)) if duration_ms is not None else None
        )

        # 阶段 4：共享判分（三态）。主观/无法判定 → pending_review，不写证据。
        if submitted_answer is not None:
            verdict = resolve_grading(
                info.question_type, info.answer, submitted_answer
            )
            grading_source = verdict.source
            resolved_correct = verdict.is_correct
            evidence_type = verdict.evidence_type
        else:
            if is_correct is None:
                raise ValidationFailed(
                    "answer_required",
                    "请提供 is_correct 或 submitted_answer",
                    details={"question_id": str(question_id)},
                )
            grading_source = GradingSource.OBJECTIVE_AUTO
            resolved_correct = bool(is_correct)
            evidence_type = EvidenceType.E1
        pending = grading_source is GradingSource.PENDING_REVIEW
        step_records: dict[str, object] = {
            "source": "diagnosis",
            "session_id": str(session_id),
            "question_version": int(info.version),
            "grading_source": grading_source.value,
        }
        if task_id is not None:
            step_records["task_id"] = str(task_id)
        if tutor_session_id is not None:
            step_records["tutor_session_id"] = str(tutor_session_id)

        # 阶段 5：唯一写入口——kernel EvidenceEventStore（pending 不写）。
        if not pending:
            await self._require_evidence().record(
                ctx,
                AttemptEventIn(
                    space_id=space_id,
                    user_id=user_id,
                    question_id=question_id,
                    question_version=int(info.version),
                    evidence_type=evidence_type or EvidenceType.E1,
                    hint_level_used=HintLevel.L0,
                    client_attempt_id=uuid5(
                        NAMESPACE_URL,
                        f"diagnosis:{session_id}:{question_id}",
                    ),
                    is_correct=bool(resolved_correct),
                    viewed_solution_before_answer=False,
                    duration_ms=elapsed,
                    step_records=step_records,
                    external_task_id=(
                        str(task_id) if task_id is not None else None
                    ),
                ),
            )

        # 阶段 6：落节点、累计题量、按规则判定停诊。
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            if row.status != "active":
                raise Conflict(
                    "diagnosis_session_not_active",
                    "诊断会话已结束，不能继续作答",
                    details={"status": row.status},
                )
            nodes = await self._load_nodes(session, session_id)
            node = models.DiagnosisNode(
                session_id=session_id,
                knowledge_point_id=knowledge_point_id,
                question_id=question_id,
                question_type=info.question_type,
                difficulty=info.difficulty,
                order=int(row.asked_count),
                answered=True,
                is_correct=resolved_correct,
                duration_ms=elapsed,
                predicted_probability=probability,
            )
            session.add(node)
            row.asked_count = int(row.asked_count) + 1
            decision = await self._evaluate_stop(
                row, [*nodes, node], space_id=space_id
            )
            if decision.should_stop:
                await self._finalize(
                    session,
                    row,
                    reason=decision.reason or stop_rules.STOP_BUDGET,
                    nodes=[*nodes, node],
                )
            await session.flush()
            return AnswerResult(
                session=self._view(row),
                stopped=bool(decision.should_stop),
                stop_reason=decision.reason,
                question_id=question_id,
                is_correct=resolved_correct,
                grading_source=grading_source.value,
            )

    async def stop(
        self, ctx: RequestContext, session_id: UUID
    ) -> DiagnosisSessionView:
        space_id = _require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            if row.status == "active":
                nodes = await self._load_nodes(session, session_id)
                await self._finalize(
                    session, row, reason=STOP_USER, nodes=nodes
                )
                await session.flush()
            return self._view(row)

    async def verdict(
        self, ctx: RequestContext, session_id: UUID
    ) -> tuple[DiagnosisSessionView, list[DiagnosisVerdictView]]:
        space_id = _require_space(ctx)
        await self._require_identity().ensure_member(ctx, space_id)
        async with self._db.session() as session:
            row = await self._get_owned(session, ctx, session_id)
            result = await session.execute(
                select(models.DiagnosisVerdict)
                .where(models.DiagnosisVerdict.session_id == session_id)
                .order_by(
                    models.DiagnosisVerdict.created_at.asc(),
                    models.DiagnosisVerdict.knowledge_point_id.asc(),
                )
            )
            stored = list(result.scalars().all())
            view = self._view(row)
            if stored:
                return view, [self._verdict_view(item) for item in stored]
            nodes = await self._load_nodes(session, session_id)
        views = await self._compute_verdicts(
            row.user_id, nodes, provisional=True
        )
        return view, views


__all__ = [
    "CONFIG_SECTION",
    "DEFAULT_MAX_SESSIONS",
    "SESSION_QUESTION_CAP",
    "SqlDiagnosisService",
    "SqlPriorSignalService",
    "as_utc",
    "utcnow",
]