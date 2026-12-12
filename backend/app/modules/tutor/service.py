"""Default tutor engine: deterministic L0–L4 ladder + LLM conversation.

Design notes
------------
* **The ladder never calls an LLM.** Level decisions come from
  :mod:`app.modules.tutor.progress` and :mod:`app.modules.tutor.ladder`; the LLM
  only writes the *reply text* for the level it has been given.
* One transaction per phase: read session/turns → (optional) LLM call → write
  turns/session. A slow gateway never holds a database transaction open.
* ``attempt_events`` is never written here (CONTRACTS §4): the tutor exposes
  ``evidence_type`` / ``e3_required`` so the attempts module writes the event,
  and asks ``planning.LearningTaskService`` for the delayed retest. When that
  module is absent it publishes ``attempt.e3`` instead.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Sequence
from typing import Any
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import CachePolicy, LLMClient, Message, TaskType
from app.kernel.errors import AppError, Forbidden, NotFound, Unauthorized, ValidationFailed
from app.modules.tutor.contracts import (
    CostLine,
    CostReport,
    LLMConfigInput,
    LLMConfigView,
    LadderAction,
    Policy,
    ProgressReason,
    ProgressReport,
    ProgressVerdict,
    RubricResult,
    SessionStatus,
    SolutionResult,
    SolutionView,
    TutorSessionView,
    TutorService,
    TutorTurnResult,
    TurnInput,
    TurnRecordView,
    TurnRole,
)
from app.modules.tutor.ladder import (
    LEVELS,
    HintLadder,
    LadderConfig,
    LadderDecision,
    level_index,
)
from app.modules.tutor.models import (
    SpaceLLMConfig,
    TutorProgressEvent,
    TutorSession,
    TutorTurn,
)
from app.modules.tutor.billing import CostAccountant, utcnow
from app.modules.tutor.progress import ProgressDetector, TurnSnapshot
from app.modules.tutor.prompts import DEGRADED_REPLY, build_tutor_messages
from app.modules.tutor.rubric import RubricEvaluator

logger = logging.getLogger(__name__)

EVENT_HINT_OFFERED = "tutor.hint_offered"
EVENT_HINT_DECLINED = "tutor.hint_declined"
EVENT_HINT_ACCEPTED = "tutor.hint_accepted"
EVENT_SOLUTION_VIEWED = "tutor.solution_viewed"
EVENT_PAUSED = "tutor.paused"
#: Degraded replacement for a missing planning module (CONTRACTS §4 / 7.5).
EVENT_ATTEMPT_E3 = "attempt.e3"

L0_REPLY = "我在看你的思路，先自己往下走一步；需要提示时随时告诉我。"
L4_NOTICE = "本次为完整答案视图，仅此一次；查看后这次作答按 E3 计，并会安排一次变式/延迟复测。"

DEFAULT_RUBRIC_THRESHOLD = 0.6

_LLM_UNAVAILABLE_CODES: frozenset[str] = frozenset(
    {"llm_unavailable", "budget_exceeded", "llm_disabled", "llm_bad_request"}
)

#: Roles that carry conversation content back into a prompt. ``SYSTEM`` is a
#: tutor-delivered explanation (accepted hint), so it participates as well (#5).
_HISTORY_ROLES: frozenset[str] = frozenset(
    {TurnRole.USER.value, TurnRole.ASSISTANT.value, TurnRole.SYSTEM.value}
)


class DefaultTutorService(TutorService):
    """Concrete tutor service registered as ``TutorService`` on startup."""

    def __init__(
        self,
        *,
        db: Any,
        config: Any,
        events: Any | None = None,
        settings: Any | None = None,
        services: Any | None = None,
        llm: LLMClient | None = None,
        question_service: Any | None = None,
        retest_trigger: Any | None = None,
        rubric_evaluator: RubricEvaluator | None = None,
        now_fn=utcnow,
    ) -> None:
        self.db = db
        self.config = config
        self.events = events
        self.settings = settings
        self.services = services
        self._llm = llm
        self._question_service = question_service
        self._retest_trigger = retest_trigger
        self._rubric = rubric_evaluator or RubricEvaluator()
        self._ladder = HintLadder()
        self._now_fn = now_fn

    # ------------------------------------------------------------------ config
    def _section(self, space_id: UUID, section: str) -> dict[str, Any]:
        if self.config is None:
            return {}
        value = self.config.get(space_id, section)
        return dict(value) if isinstance(value, dict) else {}

    def _ladder_config(self, space_id: UUID, *, auto_hint: bool) -> LadderConfig:
        section = self._section(space_id, "tutor")
        progress = section.get("progress")
        if isinstance(progress, dict) and "consecutive_triggers" in progress:
            section = {**section, "consecutive_triggers": progress["consecutive_triggers"]}
        # The learner's session flag can be on, and the space may have enabled
        # auto hints globally (`tutor.auto_hint`, e.g. 学段/空间默认).
        effective_auto = bool(auto_hint) or bool(section.get("auto_hint", False))
        return LadderConfig.from_section(section, auto_hint=effective_auto)

    def _detector(self, space_id: UUID) -> ProgressDetector:
        return ProgressDetector(self._section(space_id, "tutor"))

    def _rubric_threshold(self, space_id: UUID) -> float:
        rubric_cfg = self._section(space_id, "tutor").get("rubric")
        if isinstance(rubric_cfg, dict):
            value = rubric_cfg.get("confidence_threshold")
            try:
                return float(value)
            except (TypeError, ValueError):
                return DEFAULT_RUBRIC_THRESHOLD
        return DEFAULT_RUBRIC_THRESHOLD

    # ---------------------------------------------------------------- identity
    @staticmethod
    def _require_space(ctx: RequestContext) -> UUID:
        if ctx.space_id is None:
            raise Unauthorized("space_required", "访问 tutor 接口需要 space_id")
        return ctx.space_id

    @staticmethod
    def _require_user(ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "访问 tutor 接口需要 user_id")
        return ctx.user_id

    # ------------------------------------------------------------- persistence
    async def _fetch_row(self, ctx: RequestContext, session_id: UUID) -> TutorSession:
        space_id = self._require_space(ctx)
        # N3: a session belongs to exactly one learner, so the owner filter is
        # mandatory — not "only when the caller happens to carry a user_id".
        # Space-only contexts (dev headers, service tokens) used to read any
        # session in the space; they now fail with 401 user_required instead.
        user_id = self._require_user(ctx)
        async with self.db.session() as session:
            statement = select(TutorSession).where(
                TutorSession.id == session_id,
                TutorSession.space_id == space_id,
                TutorSession.user_id == user_id,
            )
            row = (await session.execute(statement)).scalars().first()
        if row is None:
            raise NotFound("tutor_session_not_found", "导师会话不存在")
        return row

    async def _merge(self, row: TutorSession, **values: Any) -> TutorSession:
        async with self.db.session() as session:
            merged = await session.merge(row)
            for key, value in values.items():
                setattr(merged, key, value)
            await session.flush()
            # ``updated_at`` is generated by the database (onupdate=now()), so it
            # must be reloaded before the session closes, otherwise reading it
            # afterwards raises DetachedInstanceError.
            await session.refresh(merged)
        return merged

    async def _recent_turns(self, session_id: UUID, *, limit: int = 40) -> list[TutorTurn]:
        async with self.db.session() as session:
            rows = (
                await session.execute(
                    select(TutorTurn)
                    .where(TutorTurn.session_id == session_id)
                    .order_by(TutorTurn.turn_index.desc(), TutorTurn.created_at.desc())
                    .limit(limit)
                )
            ).scalars().all()
        return list(reversed(rows))

    async def _next_turn_index(self, session_id: UUID) -> int:
        async with self.db.session() as session:
            value = (
                await session.execute(
                    select(func.max(TutorTurn.turn_index)).where(
                        TutorTurn.session_id == session_id
                    )
                )
            ).scalar()
        return int(value or 0) + 1

    #: How many times a colliding ``turn_index`` is re-allocated (N6a).
    _TURN_INDEX_RETRIES = 3

    async def _add_turn(
        self,
        *,
        session_id: UUID,
        turn_index: int | None,
        role: TurnRole,
        content: str,
        hint_level: str | None,
        degraded: bool = False,
        progress_flag: str | None = None,
        rubric: dict[str, Any] | None = None,
        error_type: str | None = None,
        step_records: list[dict[str, Any]] | None = None,
        duration_ms: int | None = None,
        expected_duration_ms: int | None = None,
    ) -> TutorTurn:
        """Append one turn, returning the row (its ``turn_index`` may be bumped).

        ``turn_index`` is allocated as ``max + 1``. Two requests racing on the
        same session can therefore pick the same number; the unique index
        ``(session_id, turn_index)`` rejects the loser, which retries with a
        freshly computed index instead of duplicating a slot (N6a).
        """

        index = turn_index
        for attempt in range(self._TURN_INDEX_RETRIES):
            if index is None:
                index = await self._next_turn_index(session_id)
            turn = TutorTurn(
                session_id=session_id,
                turn_index=index,
                role=role.value,
                content=content,
                hint_level=hint_level,
                degraded=degraded,
                progress_flag=progress_flag,
                rubric=rubric,
                error_type=error_type,
                step_records=step_records,
                duration_ms=duration_ms,
                expected_duration_ms=expected_duration_ms,
            )
            try:
                async with self.db.session() as session:
                    session.add(turn)
                    await session.flush()
            except IntegrityError:
                if attempt + 1 >= self._TURN_INDEX_RETRIES:
                    raise
                logger.warning(
                    "回合序号冲突，重新分配（session=%s index=%s）", session_id, index
                )
                index = None
                continue
            return turn
        raise AssertionError("unreachable: turn index retries exhausted")

    async def _record_progress_events(
        self,
        *,
        session_id: UUID,
        user_id: UUID,
        turn_index: int,
        reasons: Sequence[ProgressReason],
    ) -> None:
        if not reasons:
            return
        async with self.db.session() as session:
            for reason in reasons:
                session.add(
                    TutorProgressEvent(
                        session_id=session_id,
                        user_id=user_id,
                        turn_index=turn_index,
                        no_progress_reason=reason.value,
                    )
                )

    def _view(self, row: TutorSession, cfg: LadderConfig) -> TutorSessionView:
        return TutorSessionView(
            session_id=row.id,
            space_id=row.space_id,
            user_id=row.user_id,
            question_id=row.question_id,
            policy=row.policy,
            solution_view=cfg.solution_view,
            max_hint_level=cfg.max_hint_level,
            current_hint_level=row.current_hint_level,
            paused=row.paused,
            status=row.status,
            no_progress_streak=row.no_progress_streak,
            hint_offered=row.hint_offered,
            hint_declined=row.hint_declined,
            auto_hint=row.auto_hint,
            viewed_solution_before_answer=row.viewed_solution_before_answer,
            force_e3=row.force_e3,
            max_hint_level_used=row.max_hint_level_used,
            retest_pending=row.retest_pending,
            selection_reason=row.selection_reason,
            material=row.selection_material,
            node_id=row.node_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    # ------------------------------------------------------------ integrations
    def _llm_client(self) -> LLMClient | None:
        if self._llm is not None:
            return self._llm
        if self.services is not None:
            try:
                return self.services.get(LLMClient, requester="tutor")
            except Exception:  # noqa: BLE001 - ServiceNotFound
                return None
        return None

    def _resolve_question_service(self) -> Any | None:
        if self._question_service is not None:
            return self._question_service
        contract = _load_contract("app.modules.questions.contracts", "QuestionBankService")
        if contract is None or self.services is None:
            return None
        try:
            return self.services.get(contract, requester="tutor")
        except Exception:  # noqa: BLE001
            return None

    def _resolve_graph_service(self) -> Any | None:
        """``knowledge`` 契约：课程节点是否存在且在该空间可见。"""

        if self.services is None:
            return None
        contract = _load_contract("app.modules.knowledge.contracts", "KnowledgeGraphService")
        if contract is None:
            return None
        try:
            return self.services.get(contract, requester="tutor")
        except Exception:  # noqa: BLE001 - 极简装配下没有图谱服务
            return None

    def _resolve_retest_trigger(self) -> Any | None:
        if self._retest_trigger is not None:
            return self._retest_trigger
        contract = _load_contract(
            "app.modules.planning.contracts", "LearningTaskService"
        )
        if contract is None or self.services is None:
            return None
        try:
            return self.services.get(contract, requester="tutor")
        except Exception:  # noqa: BLE001
            return None

    async def _question_info(
        self,
        ctx: RequestContext,
        question_id: UUID | None,
    ) -> Any | None:
        if question_id is None:
            return None
        service = self._resolve_question_service()
        if service is None:
            return None
        try:
            return await service.get_question(ctx, question_id)
        except Exception as exc:  # noqa: BLE001 - questions owns its errors
            logger.warning("读取题目失败（question_id=%s）：%s", question_id, exc)
            return None

    async def _trigger_retest(
        self,
        ctx: RequestContext,
        *,
        session_id: UUID,
        question_id: UUID | None,
        question: Any | None,
        reason: str = "E3",
        publish_fallback: bool = True,
    ) -> tuple[bool, str, bool]:
        """Ask planning for a delayed retest; fall back to an ``attempt.e3`` event.

        Returns ``(created, reason, retryable)``. ``retryable`` is False only when
        the call can never succeed: the session has no question at all, or the
        question really carries no knowledge point, so there is nothing to
        schedule a retest against. A *failed read* of a question that does exist
        stays retryable — otherwise one transient question-service error would
        throw away the obligation N1 just introduced.
        """

        knowledge_point_id = _knowledge_point_id(question)
        trigger = self._resolve_retest_trigger()
        retryable = True
        if trigger is not None and ctx.user_id is not None and knowledge_point_id is not None:
            try:
                await trigger.create_retest_task(
                    ctx,
                    user_id=ctx.user_id,
                    knowledge_point_id=knowledge_point_id,
                    due_at=None,
                    reason=reason,
                )
                return True, reason, True
            except Exception:  # noqa: BLE001 - planning failure must not block
                logger.warning("创建延迟复测任务失败，降级为事件", exc_info=True)
        elif knowledge_point_id is None and question_id is None:
            # No question at all (free-form session): nothing to schedule against.
            retryable = False
            logger.warning("会话没有关联题目，无法安排复测（session=%s）", session_id)
        elif knowledge_point_id is None and question is not None:
            # We *know* the question and it really has no knowledge point: permanent.
            retryable = False
            logger.warning(
                "题目没有知识点，无法安排复测（session=%s question=%s）",
                session_id,
                question_id,
            )
        payload = {
            "session_id": str(session_id),
            "space_id": str(ctx.space_id) if ctx.space_id else None,
            "user_id": str(ctx.user_id) if ctx.user_id else None,
            "question_id": str(question_id) if question_id else None,
            "evidence_type": "E3",
            "reason": reason,
            "request_id": ctx.request_id,
        }
        if publish_fallback and self.events is not None:
            await self.events.publish(EVENT_ATTEMPT_E3, payload)
        # N1: an event nobody consumes is a dead letter. Make the missing retest
        # visible in monitoring, and let the caller persist ``retest_pending`` so
        # the next tutor interaction retries it. Only the *first* failure is an
        # ERROR: retries pass ``publish_fallback=False``, and a planning outage
        # that lasts for days must not log one ERROR per turn.
        if retryable and publish_fallback:
            logger.error(
                "复测任务未创建（planning 不可用或调用失败），已记为待补建：session=%s reason=%s",
                session_id,
                reason,
            )
        elif retryable:
            logger.debug("待补建的复测仍未创建：session=%s reason=%s", session_id, reason)
        return False, reason, retryable

    async def _retry_pending_retest(
        self, ctx: RequestContext, row: TutorSession
    ) -> TutorSession:
        """N1: retry a retest obligation that planning could not create earlier.

        Called at the start of ``respond`` / ``accept_hint``. When it still cannot
        be created the flag stays set (the obligation is durable, not lost), and
        the fallback event is *not* republished — the first failure already
        published it.
        """

        if not row.retest_pending:
            return row
        question = await self._question_info(ctx, row.question_id)
        created, _, retryable = await self._trigger_retest(
            ctx,
            session_id=row.id,
            question_id=row.question_id,
            question=question,
            publish_fallback=False,
        )
        if not created and retryable:
            return row
        if not created:
            # The question has no knowledge point: nothing can ever be scheduled,
            # so stop retrying instead of logging an ERROR on every turn.
            logger.warning("待补建的复测无法创建（题目无知识点），已清除标记：session=%s", row.id)
            return await self._merge(row, retest_pending=False)
        logger.info("待补建的复测任务已创建：session=%s", row.id)
        return await self._merge(row, retest_pending=False)

    async def _publish(self, topic: str, payload: dict[str, Any]) -> None:
        if self.events is not None:
            await self.events.publish(topic, payload)

    # ------------------------------------------------------------------- chat
    @staticmethod
    def _task_type_for_level(level: str) -> TaskType:
        index = level_index(level)
        if index <= 1:
            return TaskType.TUTOR_ECONOMY
        if index == 2:
            return TaskType.TUTOR_MAIN
        return TaskType.TUTOR_QUALITY

    async def _compose_reply(
        self,
        ctx: RequestContext,
        *,
        level: str,
        message: str,
        history: Sequence[TutorTurn],
        question: Any | None,
        error_type: str | None,
    ) -> tuple[str, str, bool]:
        """Return ``(reply, source, degraded)``.

        L0 never calls the model (observe only, zero cost — project book 14.5).
        Every failure degrades to :data:`DEGRADED_REPLY`; no local answer is ever
        fabricated (7.1 step 6).
        """

        if level_index(level) <= 0:
            return L0_REPLY, "rule", False
        llm = self._llm_client()
        if llm is None:
            return DEGRADED_REPLY, "degraded", True
        question_stem = _first_attr(question, ("stem", "content", "question_text", "text", "prompt"))
        # #5: an accepted hint is stored as ``SYSTEM`` because it is delivered on
        # consent rather than as a reply to a learner message. It is still the
        # tutor's own words, so it must come back to the model as an *assistant*
        # message — replayed as ``system`` it would read like an instruction, and
        # the two role filters (here and ``prompts.trim_history``) used to drop it
        # entirely, so the model kept re-explaining without seeing its own
        # explanation. Degraded turns are canned text, not content: skip them.
        history_messages = [
            Message(
                role=(
                    TurnRole.ASSISTANT.value
                    if turn.role == TurnRole.SYSTEM.value
                    else turn.role
                ),
                content=turn.content,
            )
            for turn in history
            if turn.role in _HISTORY_ROLES and not turn.degraded
        ][-12:]
        messages = build_tutor_messages(
            level=level,
            learner_message=message,
            question_stem=str(question_stem) if question_stem else None,
            history=history_messages,
            error_type=error_type,
        )
        try:
            response = await llm.chat(
                ctx,
                messages,
                task_type=self._task_type_for_level(level),
                temperature=None,
                max_tokens=None,
                cache_policy=CachePolicy.NONE,
            )
        except AppError as exc:
            if exc.code in _LLM_UNAVAILABLE_CODES:
                logger.warning("导师回复降级（%s）", exc.code)
                return DEGRADED_REPLY, "degraded", True
            raise
        except Exception:  # noqa: BLE001 - a model bug must not 500 the turn
            logger.exception("导师回复生成失败，降级为友好失败")
            return DEGRADED_REPLY, "degraded", True
        content = response.content or ""
        if not content.strip():
            # N8: an empty answer is not an explanation. Passing the canned text
            # off as source="llm" would write a "normal" turn that nothing can
            # later tell apart from a real one.
            logger.warning("导师回复为空，降级为友好失败")
            return DEGRADED_REPLY, "degraded", True
        degraded = response.fallback_from is not None
        return content, "llm", degraded

    # --------------------------------------------------------------- sessions
    async def create_session(
        self,
        ctx: RequestContext,
        *,
        question_id: UUID | None = None,
        selection_reason: str | None = None,
        material: dict[str, Any] | None = None,
        node_id: UUID | None = None,
    ) -> TutorSessionView:
        space_id = self._require_space(ctx)
        user_id = self._require_user(ctx)
        if question_id is not None:
            service = self._resolve_question_service()
            if service is not None:
                try:
                    info = await service.get_question(ctx, question_id)
                except Exception:  # noqa: BLE001
                    info = None
                if info is None:
                    raise NotFound("question_not_found", "题目不存在或不可见")
        if node_id is not None:
            # 节点必须存在、且没被当前空间的 override 移除（``knowledge.get_node``
            # 负责这两条）；知识图本身是全局共享的，这里不做 stage/topic 归属校验。
            # 不留下一个指向空气的会话。
            graph = self._resolve_graph_service()
            if graph is None:
                # 校验不了就不假装挂上了：宁可让用户重试，也不写一个假 node_id。
                raise ValidationFailed(
                    "knowledge_unavailable",
                    "知识图谱服务暂不可用，无法确认这个课程节点，请稍后重试",
                )
            await graph.get_node(ctx, node_id)
        cfg = self._ladder_config(space_id, auto_hint=False)
        row = TutorSession(
            space_id=space_id,
            user_id=user_id,
            question_id=question_id,
            policy=cfg.policy if cfg.policy in {p.value for p in Policy} else Policy.ADAPTIVE_L0L3.value,
            current_hint_level="L0",
            paused=False,
            status=SessionStatus.ACTIVE.value,
            auto_hint=bool(cfg.auto_hint),
            max_hint_level_used="L0",
            selection_reason=(selection_reason.strip() or None)
            if selection_reason is not None
            else None,
            selection_material=material,
            node_id=node_id,
        )
        async with self.db.session() as session:
            session.add(row)
            await session.flush()
            await session.refresh(row)
        return self._view(row, cfg)

    async def get_session(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> TutorSessionView:
        row = await self._fetch_row(ctx, session_id)
        cfg = self._ladder_config(row.space_id, auto_hint=row.auto_hint)
        return self._view(row, cfg)

    async def list_turns(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        after_index: int | None = None,
    ) -> list[TurnRecordView]:
        """Persisted turns, oldest first (B3 验收 4).

        ``_fetch_row`` enforces space *and* user scope, so another learner's
        dialogue is never readable even with a guessed session id.
        ``after_index`` lets the client poll for only the new tail.
        """
        await self._fetch_row(ctx, session_id)
        statement = select(TutorTurn).where(TutorTurn.session_id == session_id)
        if after_index is not None:
            statement = statement.where(TutorTurn.turn_index > after_index)
        statement = statement.order_by(TutorTurn.turn_index.asc())
        async with self.db.session() as session:
            rows = (await session.execute(statement)).scalars().all()
        return [
            TurnRecordView(
                turn_id=row.id,
                turn_index=row.turn_index,
                role=row.role,
                content=row.content,
                hint_level=row.hint_level,
                degraded=row.degraded,
                created_at=row.created_at,
            )
            for row in rows
        ]

    # ------------------------------------------------------------------ turns
    async def respond(
        self,
        ctx: RequestContext,
        session_id: UUID,
        turn: TurnInput,
    ) -> TutorTurnResult:
        space_id = self._require_space(ctx)
        user_id = self._require_user(ctx)
        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        # N1: a retest that planning could not create last time is retried now —
        # only for a request that was actually accepted, never as a side effect of
        # a rejected turn.
        row = await self._retry_pending_retest(ctx, row)

        cfg = self._ladder_config(space_id, auto_hint=row.auto_hint)
        history = await self._recent_turns(session_id)
        last_user = next((item for item in reversed(history) if item.role == TurnRole.USER.value), None)
        detector = self._detector(space_id)
        submitted = (
            bool(turn.submitted)
            if turn.submitted is not None
            else bool(turn.error_type or turn.step_records)
        )
        current = TurnSnapshot.build(
            error_type=turn.error_type,
            step_records=turn.step_records,
            duration_ms=turn.duration_ms,
            expected_duration_ms=turn.expected_duration_ms,
            submitted=submitted,
            hint_level=row.current_hint_level,
        )
        previous = (
            TurnSnapshot.build(
                error_type=last_user.error_type,
                step_records=last_user.step_records,
                duration_ms=last_user.duration_ms,
                expected_duration_ms=last_user.expected_duration_ms,
                hint_level=last_user.hint_level or "L0",
            )
            if last_user is not None
            else None
        )
        verdict = detector.detect(previous, current, streak=row.no_progress_streak)

        previous_level = row.current_hint_level
        if row.paused:
            # Paused = automatic intervention off; still record the round.
            decision_level = previous_level
            decision_action = LadderAction.STAY
            requires_consent = False
            decision_force_e3 = False
            offered_level: str | None = None
            downgraded = False
        else:
            decision = self._ladder.on_no_progress(
                previous_level,
                streak=verdict.streak,
                config=cfg,
                declined=row.hint_declined,
                auto_hint=row.auto_hint,
            )
            if not verdict.no_progress and row.no_progress_streak >= 1 and level_index(previous_level) >= 1:
                # Learner is moving again after being stuck: 自主推进 → L1.
                downgrade = self._ladder.on_progress(previous_level, config=cfg)
                if downgrade.action is LadderAction.DOWNGRADE:
                    decision = downgrade
            decision_level = decision.next_level
            decision_action = decision.action
            requires_consent = decision.requires_consent
            decision_force_e3 = decision.force_e3
            offered_level = decision.next_level if decision.action is LadderAction.OFFER else None
            downgraded = decision.action is LadderAction.DOWNGRADE

        applied = decision_action in (LadderAction.ESCALATE, LadderAction.OFFER)
        new_streak = 0 if (applied or downgraded) else verdict.streak
        # An offer only *asks*; it must never raise the level by itself.
        new_level = previous_level if decision_action is LadderAction.OFFER else decision_level

        question = await self._question_info(ctx, row.question_id)
        # N4: compose *before* persisting anything. A non-degraded ``AppError``
        # (egress blocked, content refused) used to leave an orphan USER turn and a
        # ``turn_index`` hole behind, with the level never updated — the session
        # then claimed a round that never got an answer. Nothing is written until
        # the model actually answered (or degraded, which is a valid answer).
        reply, source, degraded = await self._compose_reply(
            ctx,
            level=new_level,
            message=turn.message,
            history=history,
            question=question,
            error_type=turn.error_type,
        )

        if degraded:
            # #11: the fallback text is not a hint. Advancing the level here would
            # tell the ladder — and the next prompt — that the learner already got
            # L(n) when all they got was "AI 服务暂时不可用". Keep the level, keep
            # the no-progress streak (so the *same* escalation is retried on the
            # next turn instead of being silently consumed), and do not pretend an
            # offer was delivered.
            new_level = previous_level
            new_streak = verdict.streak
            applied = False
            offered_level = None
            decision_force_e3 = False

        level_forces_e3 = previous_level in ("L3", "L4")
        force_e3 = row.force_e3 or decision_force_e3 or level_forces_e3
        # #7: ``row.force_e3`` is an obligation on the *next submitted* attempt
        # (viewing the solution, or the ladder reaching L3/L4). Once the learner
        # actually turns work in and this turn is graded at E3 strength, the
        # obligation is discharged — otherwise it would stick for the whole
        # session with no way back. The level-derived clause is deliberately not
        # discharged: at L3/L4 every attempt must stay E3.
        force_e3_after = (
            False
            if (submitted and row.force_e3 and not decision_force_e3 and not level_forces_e3)
            else force_e3
        )
        max_used = max((new_level, previous_level, row.max_hint_level_used), key=level_index)

        turn_index = await self._next_turn_index(session_id)
        user_turn = await self._add_turn(
            session_id=session_id,
            turn_index=turn_index,
            role=TurnRole.USER,
            content=turn.message,
            hint_level=previous_level,
            progress_flag=",".join(verdict.reason_values()) or None,
            error_type=turn.error_type,
            step_records=turn.step_records,
            duration_ms=turn.duration_ms,
            expected_duration_ms=turn.expected_duration_ms,
        )
        # N6a: ``_add_turn`` re-allocates the index when it collides, so the caller
        # must use what was actually written. Taking the pre-read ``turn_index``
        # here put the progress events on someone else's turn and could place the
        # assistant reply *before* this turn's user message.
        turn_index = user_turn.turn_index
        await self._record_progress_events(
            session_id=session_id,
            user_id=user_id,
            turn_index=turn_index,
            reasons=verdict.reasons,
        )

        assistant_turn = await self._add_turn(
            session_id=session_id,
            turn_index=turn_index + 1,
            role=TurnRole.ASSISTANT,
            content=reply,
            hint_level=new_level,
            degraded=degraded,
        )

        # N1: the ladder may itself demand an E3 retest (``decision.force_e3``).
        # This used to fire after the merge and ignored the outcome; record the
        # obligation the same way ``accept_hint`` / ``view_solution`` do, so a
        # planning outage cannot silently drop it.
        retest_triggered: bool | None = None
        retest_retryable = False
        if decision_force_e3 and not row.force_e3:
            retest_triggered, _, retest_retryable = await self._trigger_retest(
                ctx,
                session_id=session_id,
                question_id=row.question_id,
                question=question,
            )
        updated = await self._merge(
            row,
            current_hint_level=new_level,
            no_progress_streak=new_streak,
            hint_offered=bool(offered_level),
            force_e3=force_e3_after,
            max_hint_level_used=max_used,
            attempt_submitted=bool(row.attempt_submitted or submitted),
            retest_pending=(
                row.retest_pending
                if retest_triggered is None
                else bool(retest_retryable and not retest_triggered)
            ),
        )
        if offered_level is not None:
            await self._publish(
                EVENT_HINT_OFFERED,
                {"session_id": str(session_id), "offered_level": offered_level, "reason": "no_progress"},
            )

        return TutorTurnResult(
            session_id=session_id,
            turn_id=assistant_turn.id,
            reply=reply,
            reply_source=source,
            hint_level=new_level,
            previous_hint_level=previous_level,
            progress=ProgressVerdict(
                no_progress=verdict.no_progress,
                reasons=verdict.reasons,
                streak=new_streak,
                escalated=applied,
            ),
            upgrade_offered=bool(offered_level),
            offered_level=offered_level,
            evidence_type=self._evidence_type(new_level, force_e3=force_e3),
            e3_required=force_e3 or level_index(new_level) >= 2,
            degraded=degraded,
            paused=bool(updated.paused),
            force_e3=force_e3,
        )

    # ------------------------------------------------------------------ hints
    async def accept_hint(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        target_level: str | None = None,
    ) -> TutorTurnResult:
        """Deliver the requested hint level.

        #11: when the model cannot answer, the learner gets the canned fallback
        and the level stays put — a request that was never fulfilled must not
        look like a hint that was delivered. The request still counts as consent
        (``hint_declined`` clears, the offer flag clears), so the ladder is
        re-armed for a retry once the model is back.
        """

        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        space_id = self._require_space(ctx)
        cfg = self._ladder_config(space_id, auto_hint=row.auto_hint)
        target = str(target_level or "").strip().upper() or None
        if target is not None and target not in LEVELS:
            raise ValidationFailed("invalid_hint_level", "target_level 必须是 L1–L4")
        if target == "L4":
            if cfg.max_hint_level < 4:
                raise Forbidden("l4_not_enabled_for_space", "该 space 未开放 L4")
            if row.l4_consumed:
                raise AppError("l4_already_used", "L4 单次有效，本会话已使用", status_code=409)

        previous_level = row.current_hint_level
        decision = self._ladder.on_consent(
            previous_level,
            config=cfg,
            target_level=target,
        )
        if decision.action is LadderAction.STAY:
            raise Forbidden(
                "hint_level_not_allowed",
                "当前条件不允许升级到该等级",
                details={"reason": decision.reason, "max_hint_level": cfg.max_hint_level},
            )

        # N1: retry a lost retest only after the request passed every guard, so a
        # rejected hint request never creates a planning task.
        row = await self._retry_pending_retest(ctx, row)
        new_level = decision.next_level
        force_e3 = row.force_e3 or decision.force_e3
        question = await self._question_info(ctx, row.question_id)
        if new_level == "L4":
            reply, source, degraded = L4_NOTICE, "rule", False
        else:
            history = await self._recent_turns(session_id)
            reply, source, degraded = await self._compose_reply(
                ctx,
                level=new_level,
                message=f"请给我 L{level_index(new_level)} 的讲解。",
                history=history,
                question=question,
                error_type=None,
            )
        if degraded:
            # #11: same rule as ``respond`` — an explicit request that never got an
            # explanation must not raise the level either. The request still counts
            # as consent: ``hint_declined`` clears and the offer flag clears, so the
            # ladder stays armed and the learner can retry once the model is back.
            new_level = previous_level
            force_e3 = row.force_e3
        turn_index = await self._next_turn_index(session_id)
        system_turn = await self._add_turn(
            session_id=session_id,
            turn_index=turn_index,
            role=TurnRole.SYSTEM,
            content=reply,
            hint_level=new_level,
            degraded=degraded,
        )
        # N1: keep the E3 retest obligation on the session until planning can
        # actually create the task, instead of publishing an event nobody reads.
        retest_triggered: bool | None = None
        retest_retryable = False
        if decision.force_e3 and not degraded:
            retest_triggered, _, retest_retryable = await self._trigger_retest(
                ctx,
                session_id=session_id,
                question_id=row.question_id,
                question=question,
            )
        updated = await self._merge(
            row,
            current_hint_level=new_level,
            hint_offered=False,
            hint_declined=False,
            no_progress_streak=row.no_progress_streak if degraded else 0,
            force_e3=force_e3,
            l4_consumed=bool(row.l4_consumed or new_level == "L4"),
            max_hint_level_used=max((new_level, row.max_hint_level_used), key=level_index),
            retest_pending=(
                row.retest_pending
                if retest_triggered is None
                else bool(retest_retryable and not retest_triggered)
            ),
        )
        if not degraded:
            # Nothing was delivered, so nothing should look like an accepted hint.
            await self._publish(
                EVENT_HINT_ACCEPTED,
                {
                    "session_id": str(session_id),
                    "level": new_level,
                    "reason": decision.reason,
                },
            )
        return TutorTurnResult(
            session_id=session_id,
            turn_id=system_turn.id,
            reply=reply,
            reply_source=source,
            hint_level=new_level,
            previous_hint_level=previous_level,
            progress=ProgressVerdict(False, (), 0, False),
            upgrade_offered=False,
            offered_level=None,
            evidence_type=self._evidence_type(new_level, force_e3=force_e3),
            e3_required=force_e3 or level_index(new_level) >= 2,
            degraded=degraded,
            paused=bool(updated.paused),
            force_e3=force_e3,
        )

    async def decline_hint(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> TutorSessionView:
        """Refuse hints for the rest of this question (#10).

        Scope is deliberately the whole question (项目书 252): the automatic
        ladder goes silent until the learner explicitly asks again — that
        explicit ask goes through :meth:`accept_hint`, which clears the flag.
        """

        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        cfg = self._ladder_config(row.space_id, auto_hint=row.auto_hint)
        updated = await self._merge(row, hint_declined=True, hint_offered=False)
        await self._publish(
            EVENT_HINT_DECLINED,
            {"session_id": str(session_id), "level": row.current_hint_level},
        )
        return self._view(updated, cfg)

    async def pause(
        self,
        ctx: RequestContext,
        session_id: UUID,
        *,
        paused: bool = True,
    ) -> TutorSessionView:
        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        cfg = self._ladder_config(row.space_id, auto_hint=row.auto_hint)
        updated = await self._merge(row, paused=bool(paused))
        await self._publish(
            EVENT_PAUSED,
            {"session_id": str(session_id), "paused": bool(paused)},
        )
        return self._view(updated, cfg)

    # --------------------------------------------------------------- solution
    async def view_solution(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> SolutionResult:
        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        cfg = self._ladder_config(row.space_id, auto_hint=row.auto_hint)
        allowed, reason = self._solution_eligible(row, cfg)
        if not allowed:
            raise Forbidden(
                "solution_not_available",
                "当前策略下还不能查看解析",
                details={"solution_view": cfg.solution_view, "reason": reason},
            )
        question = await self._question_info(ctx, row.question_id)
        if row.question_id is not None and question is None:
            # The session points at a question but nothing came back: the question
            # service failed. That is retryable, so it must not be reported as
            # "this question has no solution" (the learner would give up on an
            # outage that clears by itself).
            raise AppError(
                "question_unavailable",
                "题库暂时不可用，请稍后再试",
                status_code=503,
            )
        solution = _render_solution(question)
        if solution is None:
            # #9: free-form sessions have no question, and some questions have no
            # solution on file. Marking the session as "solution viewed" would
            # fabricate an E3 obligation for an answer the learner never saw, and
            # poison every later E3 decision in this session.
            raise AppError(
                "solution_unavailable",
                "这道题暂时没有可查看的解析",
                status_code=409,
            )
        # Viewing the solution is itself the E3 trigger (2.1-B / 261–263).
        retest_triggered, retest_reason, retest_retryable = await self._trigger_retest(
            ctx,
            session_id=session_id,
            question_id=row.question_id,
            question=question,
        )
        updated = await self._merge(
            row,
            viewed_solution_before_answer=True,
            force_e3=True,
            # N1: a failed retest is remembered, not dropped into an event nobody
            # consumes; the next turn retries it. A retest that can never be
            # scheduled (no knowledge point) is not remembered at all.
            retest_pending=bool(retest_retryable and not retest_triggered),
        )
        await self._publish(
            EVENT_SOLUTION_VIEWED,
            {
                "session_id": str(session_id),
                "question_id": str(row.question_id) if row.question_id else None,
                "hint_level": updated.current_hint_level,
            },
        )
        return SolutionResult(
            session_id=session_id,
            question_id=row.question_id,
            available=solution is not None,
            solution=str(solution) if solution is not None else None,
            solution_view=cfg.solution_view,
            evidence_type="E3",
            e3_required=True,
            retest_triggered=retest_triggered,
            retest_reason=retest_reason,
        )

    def _solution_eligible(
        self,
        row: TutorSession,
        cfg: LadderConfig,
    ) -> tuple[bool, str]:
        if row.viewed_solution_before_answer:
            return True, "already_viewed"
        policy = cfg.solution_view
        if policy == SolutionView.ON_REQUEST.value:
            return True, "on_request"
        if policy == SolutionView.AFTER_HINT_LADDER.value:
            if level_index(row.max_hint_level_used) >= 2:
                return True, "hint_ladder_completed"
            return False, "hint_ladder_not_completed"
        if policy == SolutionView.AFTER_ATTEMPT.value:
            if row.attempt_submitted:
                return True, "attempt_submitted"
            return False, "attempt_required"
        # Unknown policy: behave like ``after_attempt`` (fail closed).
        return bool(row.attempt_submitted), "unknown_policy_requires_attempt"

    # --------------------------------------------------------------- progress
    async def progress(
        self,
        ctx: RequestContext,
        session_id: UUID,
    ) -> ProgressReport:
        row = await self._fetch_row(ctx, session_id)
        async with self.db.session() as session:
            total = (
                await session.execute(
                    select(func.count(TutorProgressEvent.id)).where(
                        TutorProgressEvent.session_id == session_id
                    )
                )
            ).scalar()
            last = (
                await session.execute(
                    select(TutorProgressEvent.no_progress_reason)
                    .where(TutorProgressEvent.session_id == session_id)
                    .order_by(TutorProgressEvent.turn_index.desc(), TutorProgressEvent.created_at.desc())
                    .limit(1)
                )
            ).scalar()
        return ProgressReport(
            session_id=session_id,
            current_hint_level=row.current_hint_level,
            no_progress_streak=row.no_progress_streak,
            total_no_progress_events=int(total or 0),
            last_reason=str(last) if last else None,
            paused=row.paused,
            status=row.status,
        )

    # ----------------------------------------------------------------- rubric
    async def evaluate_self_explanation(
        self,
        ctx: RequestContext,
        session_id: UUID,
        self_explanation: str,
    ) -> RubricResult:
        row = await self._fetch_row(ctx, session_id)
        if row.status != SessionStatus.ACTIVE.value:
            raise AppError("session_closed", "该导师会话已关闭", status_code=409)
        space_id = self._require_space(ctx)
        cfg = self._ladder_config(space_id, auto_hint=row.auto_hint)
        question = await self._question_info(ctx, row.question_id)
        evaluator = RubricEvaluator(threshold=self._rubric_threshold(space_id))
        verdict = await evaluator.evaluate(
            ctx,
            self._llm_client(),
            self_explanation=self_explanation,
            question_stem=str(
                _first_attr(question, ("stem", "content", "question_text", "text", "prompt")) or ""
            )
            or None,
            error_taxonomy=_as_sequence(_first_attr(question, ("error_taxonomy",))),
            solution_steps=_render_steps(_first_attr(question, ("solution_steps",))) or None,
        )
        previous_level = row.current_hint_level
        # The rubric only matters when it is satisfied: then the learner has
        # restated the root cause + the path → back to L0. An unsatisfied or
        # degraded verdict changes nothing (never a punitive downgrade).
        decision = (
            self._ladder.on_progress(previous_level, config=cfg, rubric=verdict)
            if verdict.satisfied
            else LadderDecision(
                action=LadderAction.STAY,
                current_level=previous_level,
                next_level=previous_level,
                reason="rubric_not_satisfied",
            )
        )
        downgraded = decision.action is LadderAction.DOWNGRADE
        new_level = decision.next_level if downgraded else previous_level

        async with self.db.session() as session:
            last_turn = (
                await session.execute(
                    select(TutorTurn)
                    .where(
                        TutorTurn.session_id == session_id,
                        TutorTurn.role == TurnRole.USER.value,
                    )
                    .order_by(TutorTurn.turn_index.desc())
                    .limit(1)
                )
            ).scalars().first()
            if last_turn is not None:
                last_turn.rubric = {
                    "root_cause_match": verdict.root_cause_match,
                    "path_coherent": verdict.path_coherent,
                    "confidence": verdict.confidence,
                    "satisfied": verdict.satisfied,
                    "degraded": verdict.degraded,
                    "raw": verdict.raw,
                }
            await session.execute(
                update(TutorSession)
                .where(TutorSession.id == session_id)
                .values(
                    current_hint_level=new_level,
                    no_progress_streak=0 if downgraded else row.no_progress_streak,
                )
            )
        return RubricResult(
            session_id=session_id,
            verdict=verdict,
            hint_level=new_level,
            previous_hint_level=previous_level,
            downgraded=downgraded,
        )

    # --------------------------------------------------------- cost & config
    async def list_monthly_cost(self, ctx: RequestContext, *, month: str | None = None) -> CostReport:
        space_id = self._require_space(ctx)
        target = month or self._now().strftime("%Y-%m")
        if len(target) != 7 or target[4] != "-":
            raise ValidationFailed("invalid_month", "month 必须是 YYYY-MM")
        accountant = self._accountant()
        lines: list[CostLine] = []
        if accountant is not None:
            for usage in await accountant.report(space_id, target):
                lines.append(
                    CostLine(
                        month=usage.month,
                        cost_class=usage.cost_class,
                        used_credits=usage.used_credits,
                        limit_credits=usage.limit_credits,
                        unpriced_calls=usage.unpriced_calls,
                    )
                )
        return CostReport(
            space_id=space_id,
            month=target,
            lines=tuple(lines),
            total_credits=round(sum(line.used_credits for line in lines), 6),
        )

    def _accountant(self) -> Any | None:
        from app.modules.tutor.billing import CostAccountant

        if self.db is None:
            return None
        return CostAccountant(self.db, self.config, now_fn=self._now_fn)

    def _now(self):
        return self._now_fn()

    async def update_llm_config(
        self,
        ctx: RequestContext,
        payload: LLMConfigInput,
        *,
        is_admin: bool | None = None,
    ) -> LLMConfigView:
        space_id = self._require_space(ctx)
        # S2：HTTP 层已按数据库 platform_role / space owner 判权并传入 is_admin；
        # 直接调用服务（如测试）时保留 role claim 兜底语义。
        allowed = (
            (ctx.role or "").strip().lower() in ("owner", "admin")
            if is_admin is None
            else bool(is_admin)
        )
        if not allowed:
            raise Forbidden("config_requires_admin", "只有 space 管理员可以修改模型配置")
        if not payload.model_alias.strip():
            raise ValidationFailed("invalid_model_alias", "model_alias 不能为空")
        async with self.db.session() as session:
            row = (
                await session.execute(
                    select(SpaceLLMConfig).where(SpaceLLMConfig.space_id == space_id)
                )
            ).scalars().first()
            if row is None:
                row = SpaceLLMConfig(
                    space_id=space_id,
                    model_alias=payload.model_alias.strip(),
                    fallback_alias=payload.fallback_alias,
                    max_tokens=payload.max_tokens,
                    temperature=payload.temperature,
                    enabled=payload.enabled,
                )
                session.add(row)
            else:
                row.model_alias = payload.model_alias.strip()
                row.fallback_alias = payload.fallback_alias
                row.max_tokens = payload.max_tokens
                row.temperature = payload.temperature
                row.enabled = payload.enabled
            await session.flush()
            await session.refresh(row)
        return LLMConfigView(
            space_id=row.space_id,
            model_alias=row.model_alias,
            fallback_alias=row.fallback_alias,
            max_tokens=row.max_tokens,
            temperature=row.temperature,
            enabled=row.enabled,
            updated_at=row.updated_at,
        )

    # -------------------------------------------------------------- helpers
    @staticmethod
    def _evidence_type(level: str, *, force_e3: bool) -> str:
        if force_e3 or level_index(level) >= 2:
            return "E3"
        if level_index(level) == 1:
            return "E2"
        return "E1"


def _load_contract(module_path: str, attribute: str) -> type | None:
    """Import an optional sibling contract; ``None`` until that module exists."""

    try:
        module = importlib.import_module(module_path)
    except Exception:  # noqa: BLE001 - module not built yet
        return None
    contract = getattr(module, attribute, None)
    return contract if contract is not None else None


def _first_attr(obj: Any, names: Sequence[str]) -> Any:
    if obj is None:
        return None
    for name in names:
        value = getattr(obj, name, None)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return None


def _as_sequence(value: Any) -> list[str] | None:
    if value is None:
        return None
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _render_steps(value: Any) -> list[str]:
    """Render ``solution_steps`` (list of dicts, per ``QuestionInfo``) as lines."""

    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else [value]
    rendered: list[str] = []
    for index, item in enumerate(items, start=1):
        if isinstance(item, dict):
            text = _first_attr(
                item,
                ("text", "content", "description", "step", "title", "explanation", "prompt"),
            )
            if text is None:
                text = "；".join(f"{key}: {val}" for key, val in item.items())
            rendered.append(f"{index}. {text}")
        else:
            rendered.append(f"{index}. {item}")
    return rendered


def _render_solution(question: Any) -> str | None:
    """Question-bank supplied solution, never generated by the model."""

    if question is None:
        return None
    steps = _render_steps(_first_attr(question, ("solution_steps",)))
    if steps:
        return "\n".join(steps)
    answer = _first_attr(
        question,
        ("solution", "solution_text", "answer", "analysis", "explanation"),
    )
    if answer is None:
        return None
    if isinstance(answer, dict):
        text = "\n".join(f"{key}: {value}" for key, value in answer.items())
    elif isinstance(answer, (list, tuple)):
        text = "\n".join(str(item) for item in answer)
    else:
        text = str(answer)
    # An empty container (``answer=[]`` / ``{}``) renders to ``""``; that is "no
    # solution on file", not a blank solution to show (and mark as viewed).
    return text.strip() or None


def _knowledge_point_id(question: Any) -> UUID | None:
    """``QuestionInfo`` exposes ``knowledge_point_ids`` (a tuple)."""

    single = _first_attr(question, ("knowledge_point_id", "knowledge_id"))
    if isinstance(single, UUID):
        return single
    many = _first_attr(question, ("knowledge_point_ids",))
    if isinstance(many, (list, tuple)) and many:
        first = many[0]
        return first if isinstance(first, UUID) else None
    return None


__all__ = [
    "DEFAULT_RUBRIC_THRESHOLD",
    "DefaultTutorService",
    "EVENT_ATTEMPT_E3",
    "EVENT_HINT_ACCEPTED",
    "EVENT_HINT_DECLINED",
    "EVENT_HINT_OFFERED",
    "EVENT_SOLUTION_VIEWED",
    "L0_REPLY",
    "L4_NOTICE",
]