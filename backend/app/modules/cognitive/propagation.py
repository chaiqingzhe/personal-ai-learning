"""漂移检出后的失效传播（任务书 13.4 / T13）。

闭环的第一段::

    变化信号 detected=True
        → StalePropagator.mark_stale_*   把受影响的 active 推断置 stale
        → RecomputeJob 下一轮重算         → 新 active + 旧 stale 置 superseded

三条硬约束：

1. **状态只走 ``InferenceLedgerRepository.transition``**：禁止直接 UPDATE
   ``status``，否则 ``inference_status_events`` 缺失，审计链断裂。
2. **``stale`` 只能从 ``active`` 来**（``enums.STATUS_TRANSITIONS``）：本模块
   只扫 ``active``，已经 stale / superseded / revoked / expired 的记录不再处理。
3. **严格按 ``ctx.user_id`` 过滤**（fail-closed）：不提供「跨用户批量」入口，
   ``ctx.user_id`` 为空直接拒绝（401 语义）。

单条失败不阻塞整批：``Conflict``（并发下状态已变）与 ``NotFound``（并发软删）
都跳过；其余异常向上抛——那是真正的实现/DB 故障，不该被静默吞掉。
"""

from __future__ import annotations

from collections.abc import Sequence
from uuid import UUID

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound
from app.modules.cognitive.enums import InferenceStatus, InferenceTaskType
from app.modules.cognitive.repository import InferenceLedgerRepository

__all__ = [
    "STALE_REASON_CHANGE_DETECTED",
    "STALE_REASON_DRIFT_SUBJECT",
    "StalePropagator",
]

#: 变化信号检出后的失效原因（任务书 13.4 固定值）。
STALE_REASON_CHANGE_DETECTED = "change_detected"

#: 按 subject 传播时的默认原因（调用方可传更具体的措辞）。
STALE_REASON_DRIFT_SUBJECT = "change_detected_subject"

#: 单页读取上限（``repository.list`` 的硬上限就是 200）。
_PAGE_LIMIT = 200

#: 单次传播的处理上限（防御性：避免一次 run 把整个库的 active 全扫一遍）。
_MAX_PER_CALL = 2000


class StalePropagator:
    """把 ``active`` 推断置 ``stale``（只做状态迁移，不做重算）。"""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._repo = InferenceLedgerRepository(db)

    # ------------------------------------------------------------------ 入口
    async def mark_stale_by_user(
        self,
        ctx: RequestContext,
        *,
        reason: str,
        task_types: Sequence[InferenceTaskType] | None = None,
    ) -> tuple[UUID, ...]:
        """把该用户所有 ``active`` 推断置 ``stale``，返回被改动的 id 元组。

        ``task_types=None`` 表示全部类型；给了就逐个类型收集（仓储的
        ``list`` 只接受单个 ``task_type``）。
        """

        user_id = _require_user(ctx)
        targets: list[UUID] = []
        if task_types is None:
            targets.extend(await self._collect_active(ctx, user_id, task_type=None))
        else:
            for task_type in _dedupe_task_types(task_types):
                targets.extend(
                    await self._collect_active(ctx, user_id, task_type=task_type)
                )
        return await self._to_stale(ctx, targets, reason)

    async def mark_stale_by_subject(
        self,
        ctx: RequestContext,
        *,
        subject_type: str,
        subject_id: str,
        reason: str,
    ) -> tuple[UUID, ...]:
        """只把某个 ``(subject_type, subject_id)`` 下的 ``active`` 置 ``stale``。"""

        user_id = _require_user(ctx)
        targets = await self._collect_active(
            ctx, user_id, task_type=None, subject_type=subject_type, subject_id=subject_id
        )
        return await self._to_stale(ctx, targets, reason)

    # ---------------------------------------------------------------- 内部
    async def _collect_active(
        self,
        ctx: RequestContext,
        user_id: UUID,
        *,
        task_type: InferenceTaskType | None,
        subject_type: str | None = None,
        subject_id: str | None = None,
    ) -> list[UUID]:
        """游标翻页收集 active 的 ``inference_id``（只读，按 ctx.user_id 过滤）。"""

        found: list[UUID] = []
        cursor: str | None = None
        while len(found) < _MAX_PER_CALL:
            page = await self._repo.list(
                ctx,
                task_type=task_type,
                subject_type=subject_type,
                subject_id=subject_id,
                status_in=(InferenceStatus.ACTIVE,),
                cursor=cursor,
                limit=_PAGE_LIMIT,
            )
            for item in page.items:
                found.append(item.inference_id)
            cursor = page.next_cursor
            if cursor is None or not page.items:
                break
        return found

    async def _to_stale(
        self, ctx: RequestContext, targets: Sequence[UUID], reason: str
    ) -> tuple[UUID, ...]:
        """逐条迁移到 ``stale``；单条失败（并发改写）跳过，不阻塞整批。"""

        changed: list[UUID] = []
        seen: set[UUID] = set()
        for inference_id in targets:
            if inference_id in seen:
                continue
            seen.add(inference_id)
            try:
                await self._repo.transition(
                    ctx,
                    inference_id,
                    to_status=InferenceStatus.STALE,
                    reason=reason,
                    actor_type="system",
                )
            except (Conflict, NotFound):
                continue
            changed.append(inference_id)
        return tuple(changed)


def _require_user(ctx: RequestContext) -> UUID:
    """身份只来自 ctx；缺失即拒绝（不跨用户操作）。"""

    if ctx.user_id is None:
        raise NotFound("inference_not_found", "推断不存在")
    return ctx.user_id


def _dedupe_task_types(
    task_types: Sequence[InferenceTaskType],
) -> tuple[InferenceTaskType, ...]:
    """去重且保持给定顺序（``task_type`` 是可哈希 Enum）。"""

    ordered: list[InferenceTaskType] = []
    for item in task_types:
        if item not in ordered:
            ordered.append(item)
    return tuple(ordered)
