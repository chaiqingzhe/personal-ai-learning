"""``attempts`` 模块描述符（注册器自动发现 ``app.modules.attempts.module``）。

启动时注册三个跨模块服务，并订阅 ``review.scheduled``：

* ``EvidenceEventStore`` —— ``attempt_events`` 唯一写入口；
* ``CognitiveStateEstimator`` —— Beta 后验 + 五级映射（纯函数实现）；
* ``KnowledgeStateService`` —— 账号级状态只读接口（planning/tutor 共用）。

排程联动：planning 算完 ``next_review_at`` 只广播事件、不写本模块的表；
``user_knowledge_states`` 归 attempts 所有，因此在 ``startup`` 订阅
``review.scheduled`` 把 ``sched_step`` / ``next_review_at`` / 调度口径回写
（账号级状态，``space_id`` 仅作来源，行不存在时不凭空建状态）。
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter

from app.kernel.context import ModuleContext
from app.kernel.contracts.estimator import CognitiveStateEstimator
from app.kernel.contracts.evidence import EvidenceEventStore
from app.kernel.events import EventBus
from app.modules.attempts import events as attempt_events
from app.modules.attempts import models as _models  # noqa: F401 - 注册三张表
from app.modules.attempts import shadow_models as _shadow_models  # noqa: F401 - 注册影子预测表
from app.modules.attempts.api import router as api_router
from app.modules.attempts.contracts import KnowledgeStateService
from app.modules.attempts.estimator import BetaCognitiveStateEstimator
from app.modules.attempts.service import (
    SqlEvidenceEventStore,
    SqlKnowledgeStateService,
    StateRepository,
)
from app.modules.attempts.timeutil import as_utc
from app.modules.diagnosis.contracts import PriorSignalService

logger = logging.getLogger(__name__)


def _parse_uuid(value: Any) -> UUID | None:
    if isinstance(value, UUID):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return UUID(value.strip())
    except (TypeError, ValueError):
        return None


def _parse_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return as_utc(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return as_utc(datetime.fromisoformat(value.strip()))
    except ValueError:
        return None


def _diagnosis_prior_provider(
    ctx: ModuleContext,
) -> Callable[[UUID, UUID], Any]:
    """第 0 层先验的依赖倒置注入点（项目书 4.4 / 723–728）。

    返回的 provider 为 ``Callable[[UUID, UUID], Prior | Awaitable[Prior | None]
    | None]``：:class:`StateRepository` 会 await 可等待结果（诊断侧要查
    ``user_prior_signals``）。服务缺失/实现异常时返回 ``None``，由仓储回落
    ``Beta(1,1)``——先验失败不能阻断证据写入。
    """

    def provider(user_id: UUID, knowledge_point_id: UUID) -> Any:
        try:
            service = ctx.get_service(PriorSignalService)
        except Exception:  # noqa: BLE001 - 先验是增强项，缺失不能影响作答
            logger.warning("diagnosis 先验服务不可用，回落 Beta(1,1)", exc_info=True)
            return None
        getter = getattr(service, "get_prior", None)
        if not callable(getter):
            return None
        return getter(user_id, knowledge_point_id)

    return provider


class ReviewScheduledHandler:
    """把 planning 的 ``review.scheduled`` 回写到 ``user_knowledge_states``。

    payload 以 ``planning/scheduler.py`` 的实际发布字段为准：
    ``user_id`` / ``knowledge_point_id`` / ``step`` / ``next_review_at`` /
    ``reason`` / ``algorithm`` / ``version``（``space_id`` 只作来源记录）。
    """

    def __init__(self, *, db: Any, repository: StateRepository) -> None:
        self._db = db
        self._repository = repository

    async def __call__(self, payload: Mapping[str, Any] | None) -> None:
        try:
            if not isinstance(payload, Mapping):
                logger.warning(
                    "review.scheduled 载荷不是映射，忽略：%r", payload
                )
                return
            user_id = _parse_uuid(payload.get("user_id"))
            knowledge_point_id = _parse_uuid(payload.get("knowledge_point_id"))
            next_review_at = _parse_datetime(payload.get("next_review_at"))
            step = payload.get("step")
            if (
                user_id is None
                or knowledge_point_id is None
                or next_review_at is None
                or not isinstance(step, int)
                or isinstance(step, bool)
                or step < 0
            ):
                logger.warning(
                    "review.scheduled 载荷字段不完整，忽略：user=%r kp=%r "
                    "step=%r next_review_at=%r",
                    payload.get("user_id"),
                    payload.get("knowledge_point_id"),
                    step,
                    payload.get("next_review_at"),
                )
                return
            reason = payload.get("reason")
            algorithm = payload.get("algorithm")
            version = payload.get("version")
            async with self._db.session() as session:
                applied = await self._repository.apply_schedule(
                    session,
                    user_id=user_id,
                    knowledge_point_id=knowledge_point_id,
                    step=step,
                    next_review_at=next_review_at,
                    algorithm=algorithm if isinstance(algorithm, str) else None,
                    version=version if isinstance(version, str) else None,
                    reason=reason if isinstance(reason, str) else None,
                )
            if not applied:
                # 状态行只由证据产生（attempts/service._get_or_create_row）：
                # 不为了排程事件凭空建行，只提示上游数据不一致。
                logger.warning(
                    "review.scheduled 找不到对应的知识状态行，忽略：user=%s kp=%s "
                    "space=%s",
                    user_id,
                    knowledge_point_id,
                    payload.get("space_id"),
                )
        except Exception:  # noqa: BLE001 - 订阅者失败不能污染排程/作答主流程
            logger.exception("review.scheduled 订阅者执行失败")


class AttemptsModule:
    name = "attempts"
    version = "0.1.0"
    # ``diagnosis`` 只提供先验回调（PriorSignalService），本模块反过来不参与
    # 它的依赖，因此 DAG 无环：identity → questions → diagnosis → attempts。
    depends_on: tuple[str, ...] = ("identity", "questions", "diagnosis")
    router: APIRouter | None = api_router

    def __init__(self) -> None:
        # startup 幂等：注册表只启动一次，但测试/嵌入式装配可能重复调用。
        self._wired_events: EventBus | None = None
        self._unsubscribe: list[Callable[[], None]] = []

    async def startup(self, ctx: ModuleContext) -> None:
        estimator = BetaCognitiveStateEstimator()
        repository = StateRepository(
            config=ctx.config,
            estimator=estimator,
            prior_provider=_diagnosis_prior_provider(ctx),
        )
        store = SqlEvidenceEventStore(
            ctx.db,
            config=ctx.config,
            events=ctx.events,
            estimator=estimator,
            module_ctx=ctx,
            state_repository=repository,
        )
        knowledge_states = SqlKnowledgeStateService(
            ctx.db,
            state_repository=repository,
        )
        ctx.register_service(EvidenceEventStore, store)
        ctx.register_service(CognitiveStateEstimator, estimator)
        ctx.register_service(KnowledgeStateService, knowledge_states)
        self._wire_events(ctx, repository)

    def _wire_events(self, ctx: ModuleContext, repository: StateRepository) -> None:
        """订阅 ``review.scheduled``；同一总线重复 startup 不重复订阅。"""

        if self._wired_events is ctx.events:
            return
        self._wired_events = ctx.events
        handler = ReviewScheduledHandler(db=ctx.db, repository=repository)
        self._unsubscribe = [
            ctx.events.subscribe(attempt_events.REVIEW_SCHEDULED, handler)
        ]
        logger.info(
            "attempts 已订阅事件：%s", attempt_events.REVIEW_SCHEDULED
        )

    async def shutdown(self) -> None:
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        self._wired_events = None


module = AttemptsModule()