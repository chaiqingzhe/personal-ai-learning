"""记忆契约的只读运维路由（MR-0 / MR-5 / MR-6）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | ``/contract/capabilities`` | 能力自述（契约版本、各接口状态、载荷白名单版本） |
| GET | ``/contract/changes`` | 账号级变更流（``change_seq`` 升序，不透明游标） |
| GET | ``/contract/references`` | 按事件/消息 id 反查引用它们的断言 id |

全部 ``Depends(require_user)``；响应体统一带 ``request_id``；错误体沿用 kernel
``{"error": {"code", "message", "details", "request_id"}}`` 约定。游标是服务端编码的
不透明字符串，客户端不得解析。

主 Agent 在 ``app/modules/memory/module.py`` 需要加的 2 行注册代码（放在
``api_router`` 定义之后、``MemoryModule`` 之前）：

.. code-block:: python

    from app.modules.memory.ops_api import router as ops_router
    api_router.include_router(ops_router)

这样 ``/api/v1/memory/contract/*`` 会随既有 ``router = api_router`` 一起挂载，
无需其他改动。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from app.kernel.contracts.context import RequestContext
from app.kernel.http.security import require_user
from app.modules.memory.cognitive_contracts import (
    ChangeKind,
    ContractContext,
)
from app.modules.memory.facade import MAX_LIMIT, SqlMemoryFacade

router = APIRouter()


class CapabilitiesOut(BaseModel):
    request_id: str
    contract_version: str
    interfaces: dict[str, str]
    event_payload_whitelist_version: str | None = None
    change_feed_available: bool


class ChangeRecordOut(BaseModel):
    change_seq: int
    change_id: UUID
    user_id: UUID
    kind: str
    target_type: str
    target_id: UUID
    target_version: int | None = None
    effective_at: datetime
    recorded_at: datetime
    detail: dict[str, Any]


class ChangesOut(BaseModel):
    request_id: str
    items: list[ChangeRecordOut]
    next_cursor: str | None = None
    feed_watermark: int | None = None


class ReferencesOut(BaseModel):
    request_id: str
    assertion_ids: list[UUID]


def _facade(request: Request) -> SqlMemoryFacade:
    return SqlMemoryFacade(request.app.state.db)


def _contract_ctx(ctx: RequestContext) -> ContractContext:
    return ContractContext.from_request_context(ctx)


@router.get("/contract/capabilities", response_model=CapabilitiesOut)
async def contract_capabilities(
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> CapabilitiesOut:
    report = await _facade(request).get(_contract_ctx(ctx))
    return CapabilitiesOut(
        request_id=ctx.request_id,
        contract_version=report.contract_version,
        interfaces={
            interface.value: status.value
            for interface, status in report.interfaces.items()
        },
        event_payload_whitelist_version=report.event_payload_whitelist_version,
        change_feed_available=report.change_feed_available,
    )


@router.get("/contract/changes", response_model=ChangesOut)
async def contract_changes(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    after: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=MAX_LIMIT),
    kinds: list[ChangeKind] | None = Query(default=None),
) -> ChangesOut:
    page = await _facade(request).get_changes(
        _contract_ctx(ctx),
        after=after,
        limit=limit,
        kinds=kinds,
    )
    return ChangesOut(
        request_id=ctx.request_id,
        items=[
            ChangeRecordOut(
                change_seq=item.change_seq,
                change_id=item.change_id,
                user_id=item.user_id,
                kind=item.kind.value,
                target_type=item.target_type,
                target_id=item.target_id,
                target_version=item.target_version,
                effective_at=item.effective_at,
                recorded_at=item.recorded_at,
                detail=dict(item.detail),
            )
            for item in page.items
        ],
        next_cursor=page.next_cursor,
        feed_watermark=page.feed_watermark,
    )


@router.get("/contract/references", response_model=ReferencesOut)
async def contract_references(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    event_ids: list[UUID] | None = Query(default=None),
    message_ids: list[UUID] | None = Query(default=None),
) -> ReferencesOut:
    assertion_ids = await _facade(request).find_references(
        _contract_ctx(ctx),
        event_ids=event_ids,
        message_ids=message_ids,
    )
    return ReferencesOut(
        request_id=ctx.request_id,
        assertion_ids=assertion_ids,
    )


__all__ = ["router"]
