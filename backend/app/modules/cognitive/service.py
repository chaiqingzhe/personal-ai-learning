"""认知模块服务层：只读接口与管理接口的实现。

三类职责：

1. :class:`SqlInferenceReadService` —— 上层只读（``InferenceReadService``）；
2. :class:`SqlInferenceStatusService` —— 撤销/重算请求（受权限控制）；
3. :class:`CognitivePipeline` —— 从事件视图跑算法并落台账（影子模式）。

**零侵入**：本模块从不 import 其他业务模块的内部实现，也不向它们的表写入。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import UUID

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import NotFound
from app.modules.cognitive.algorithms import behavior_pattern, task_completion
from app.modules.cognitive.contracts import (
    InferencePage,
    InferenceReadService,
    InferenceRecord,
    InferenceStatusService,
)
from app.modules.cognitive.enums import (
    InferenceStatus,
    InferenceTaskType,
    RecomputeState,
)
from app.modules.cognitive.features import EventView, derive_task_features
from app.modules.cognitive.repository import InferenceLedgerRepository

__all__ = [
    "CognitivePipeline",
    "SqlInferenceReadService",
    "SqlInferenceStatusService",
]


def _now() -> datetime:
    return datetime.now(UTC)


class SqlInferenceReadService(InferenceReadService):
    """只读实现：全部按 ``ctx.user_id`` 过滤，非本人视为不存在。

    **影子模式闸门在本层，不只在 HTTP 层。** 任务书 14.5 要求推断「不进入
    用户可见路径」；若只在 routing 层用 ``require_exposed`` 拦，任何模块都能
    通过 ``ctx.get_service(InferenceReadService)`` 直读台账，红线形同虚设
    （实测：影子模式默认开启时，服务层直读仍能拿到记录）。

    因此本类的每个读方法在 ``exposed=False`` 时**返回空**（不是抛异常）：
    对调用方来说「没有推断」与「不可见」表现一致，不泄露存在性，也不会让
    调用方崩溃。
    """

    def __init__(
        self,
        repo: InferenceLedgerRepository,
        *,
        exposed: bool = False,
    ) -> None:
        self._repo = repo
        #: ``False`` = 影子模式：一切读取返回空。**默认 False（fail-closed）**。
        self._exposed = exposed

    @property
    def exposed(self) -> bool:
        return self._exposed

    async def list_inferences(
        self,
        ctx: RequestContext,
        *,
        task_type: InferenceTaskType | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        status_in: Sequence[InferenceStatus] = (InferenceStatus.ACTIVE,),
        computed_after: datetime | None = None,
        computed_before: datetime | None = None,
        cursor: str | None = None,
        limit: int = 50,
    ) -> InferencePage:
        if not self._exposed:
            return InferencePage(items=(), next_cursor=None)
        return await self._repo.list(
            ctx,
            task_type=task_type,
            subject_type=subject_type,
            subject_id=subject_id,
            status_in=status_in,
            computed_after=computed_after,
            computed_before=computed_before,
            cursor=cursor,
            limit=limit,
        )

    async def get_inference(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
    ) -> InferenceRecord | None:
        if not self._exposed:
            return None
        return await self._repo.get(ctx, inference_id)

    async def find_inferences_by_events(
        self,
        ctx: RequestContext,
        *,
        event_ids: Sequence[UUID],
    ) -> tuple[InferenceRecord, ...]:
        if not self._exposed:
            return ()
        return await self._repo.find_by_events(ctx, event_ids)


class SqlInferenceStatusService(InferenceStatusService):
    """管理接口：撤销与重算请求。

    撤销只允许从 ``active`` / ``stale`` 发起（终态不可再改），重算请求只置
    ``recompute_state=requested``，不在此同步执行（尊重「建议≠指令」）。

    影子模式下这两个接口也**不可用**：推断既然对上层不可见，就不该能被
    上层改动。运维改用 ``/jobs/*``（平台管理员专属）或 CLI。
    """

    def __init__(
        self,
        repo: InferenceLedgerRepository,
        *,
        exposed: bool = False,
    ) -> None:
        self._repo = repo
        self._exposed = exposed

    def _require_exposed(self) -> None:
        if not self._exposed:
            # 与读接口一致：表现为「不存在」，不泄露推断是否真的存在
            raise NotFound("inference_not_found", "推断不存在")

    async def request_revoke(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
        reason: str,
    ) -> InferenceRecord:
        self._require_exposed()
        current = await self._repo.get(ctx, inference_id)
        if current is None:
            raise NotFound("inference_not_found", "推断不存在")
        return await self._repo.transition(
            ctx,
            inference_id,
            to_status=InferenceStatus.REVOKED,
            reason=reason,
            actor_type="user",
        )

    async def request_recompute(
        self,
        ctx: RequestContext,
        *,
        inference_id: UUID,
        reason: str,
    ) -> InferenceRecord:
        self._require_exposed()
        current = await self._repo.get(ctx, inference_id)
        if current is None:
            raise NotFound("inference_not_found", "推断不存在")
        return await self._repo.set_recompute(
            ctx,
            inference_id,
            state=RecomputeState.REQUESTED,
            reason=reason,
        )


class CognitivePipeline:
    """影子模式下的事件 → 推断管线（V1 只跑 2.5 与 2.1）。

    **调用方负责提供事件视图**（经 CP-001 落地的事件读取门面）。在门面
    未就绪前，本管线只被离线脚本/测试驱动，不在在线链路里跑。
    """

    def __init__(self, db: Database) -> None:
        self._repo = InferenceLedgerRepository(db)

    async def run_task_completion(
        self,
        ctx: RequestContext,
        *,
        subject_id: str,
        events: Sequence[EventView],
        task_due_at: datetime | None = None,
        task_created_at: datetime | None = None,
        task_status: str = "pending",
        task_type: str = "new",
        prior_rate: float | None = None,
        as_of: datetime | None = None,
    ) -> tuple[InferenceRecord, bool]:
        """跑任务 2.5 并把结果落台账。"""

        from app.kernel.contracts.context import RequestContext as _Ctx  # noqa: F401

        if ctx.user_id is None:
            raise NotFound("inference_not_found", "推断不存在")
        moment = as_of or _now()
        features = derive_task_features(
            task_due_at=task_due_at,
            task_created_at=task_created_at,
            task_status=task_status,
            task_type=task_type,
            events=events,
            prior_rate=prior_rate,
            as_of=moment,
        )
        record = task_completion.predict(
            user_id=ctx.user_id,
            subject_type="task",
            subject_id=subject_id,
            features=features,
            as_of=moment,
            computed_at=_now(),
            prior_rate=prior_rate,
        )
        return await self._repo.insert(ctx, record)

    async def run_behavior_pattern(
        self,
        ctx: RequestContext,
        *,
        events: Sequence[EventView],
        as_of: datetime | None = None,
    ) -> tuple[tuple[InferenceRecord, bool], ...]:
        """跑任务 2.1 并把每条规律落台账。"""

        if ctx.user_id is None:
            raise NotFound("inference_not_found", "推断不存在")
        moment = as_of or _now()
        records = behavior_pattern.discover(
            user_id=ctx.user_id,
            events=events,
            as_of=moment,
            computed_at=_now(),
        )
        results: list[tuple[InferenceRecord, bool]] = []
        for record in records:
            results.append(await self._repo.insert(ctx, record))
        return tuple(results)
