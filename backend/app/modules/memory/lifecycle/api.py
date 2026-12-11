"""记忆生命周期 HTTP 路由（相对路径，挂载前缀 ``/api/v1/memory``）。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | ``/lifecycle/assertions/{id}/transitions`` | 状态迁移（乐观锁 + 非法迁移 409） |
| POST | ``/lifecycle/assertions/{id}/delete`` | 软删（保留期内可恢复） |
| POST | ``/lifecycle/assertions/{id}/restore`` | 保留期内恢复 |
| POST | ``/lifecycle/source-deletions`` | 源事件/消息删除传播（支持 ``dry_run``） |
| GET | ``/lifecycle/deletion-logs`` | 账号级删除日志 |
| POST | ``/lifecycle/jobs/cleanup-dry-run`` | 清理 dry-run（DP-4 未确认前唯一入口） |

全部 ``Depends(require_user)``；响应统一带 ``request_id``；错误沿用 kernel
``{"error": {code, message, details, request_id}}``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.kernel.contracts.context import RequestContext
from app.kernel.http.security import require_user
from app.modules.memory.lifecycle.jobs import run_cleanup_dry_run
from app.modules.memory.lifecycle.propagation import propagate_source_deletion
from app.modules.memory.lifecycle.service import MemoryLifecycleService

router = APIRouter()


class TransitionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_status: str
    expected_version: int = Field(ge=1)
    reason: str | None = Field(default=None, max_length=200)


class TransitionOut(BaseModel):
    request_id: str
    assertion_id: UUID
    status: str
    version: int
    valid_to: datetime | None
    updated_at: datetime


class DeleteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    reason: str = Field(default="user_request", max_length=32)


class DeleteOut(BaseModel):
    request_id: str
    assertion_id: UUID
    deletion_log_id: UUID | None
    deleted_at: datetime | None


class RestoreIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    #: 可选：提供则做乐观锁校验；不提供则跳过（删除后撤回的客户端未必持有
    #: 删除后的版本号）。
    expected_version: int | None = Field(default=None, ge=1)


class RestoreOut(BaseModel):
    request_id: str
    assertion_id: UUID
    status: str
    version: int


class SourceDeletionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    event_ids: list[UUID] = Field(default_factory=list)
    message_ids: list[UUID] = Field(default_factory=list)
    dry_run: bool = False


class SourceDeletionOut(BaseModel):
    request_id: str
    event_count: int
    message_count: int
    evidence_tombstoned: int
    assertions_affected: int
    assertions_invalidated: int
    invalidated_assertion_ids: list[UUID]
    dry_run: bool


class DeletionLogOut(BaseModel):
    deletion_log_id: UUID
    target_type: str
    target_id: UUID | None
    request_kind: str
    reason: str
    requested_by: str
    requested_at: datetime
    effective_at: datetime | None
    propagation_status: str
    detail: dict[str, Any]


class DeletionLogsOut(BaseModel):
    request_id: str
    items: list[DeletionLogOut]
    limit: int
    offset: int


class CleanupDryRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    retention_days: int = Field(default=30, ge=1, le=3650)


class CleanupDryRunOut(BaseModel):
    request_id: str
    job_id: UUID
    candidate_count: int
    candidate_ids: list[UUID]
    retention_days: int
    cutoff: datetime


def _service(request: Request) -> MemoryLifecycleService:
    return MemoryLifecycleService(request.app.state.db)


@router.post(
    "/lifecycle/assertions/{assertion_id}/transitions",
    response_model=TransitionOut,
)
async def transition_assertion(
    assertion_id: UUID,
    payload: TransitionIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> TransitionOut:
    assertion = await _service(request).transition(
        ctx,
        assertion_id,
        payload.target_status,
        expected_version=payload.expected_version,
        reason=payload.reason,
    )
    return TransitionOut(
        request_id=ctx.request_id,
        assertion_id=assertion.id,
        status=assertion.status,
        version=int(assertion.version),
        valid_to=assertion.valid_to,
        updated_at=assertion.updated_at,
    )


@router.post(
    "/lifecycle/assertions/{assertion_id}/delete",
    response_model=DeleteOut,
)
async def delete_assertion(
    assertion_id: UUID,
    payload: DeleteIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> DeleteOut:
    log = await _service(request).soft_delete(
        ctx,
        assertion_id,
        expected_version=payload.expected_version,
        reason=payload.reason,
    )
    return DeleteOut(
        request_id=ctx.request_id,
        assertion_id=assertion_id,
        deletion_log_id=None if log is None else log.id,
        deleted_at=None if log is None else log.effective_at,
    )


@router.post(
    "/lifecycle/assertions/{assertion_id}/restore",
    response_model=RestoreOut,
)
async def restore_assertion(
    assertion_id: UUID,
    payload: RestoreIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> RestoreOut:
    assertion = await _service(request).restore(
        ctx,
        assertion_id,
        expected_version=payload.expected_version,
    )
    return RestoreOut(
        request_id=ctx.request_id,
        assertion_id=assertion.id,
        status=assertion.status,
        version=int(assertion.version),
    )


@router.post("/lifecycle/source-deletions", response_model=SourceDeletionOut)
async def source_deletions(
    payload: SourceDeletionIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SourceDeletionOut:
    result = await propagate_source_deletion(
        ctx,
        event_ids=payload.event_ids,
        message_ids=payload.message_ids,
        dry_run=payload.dry_run,
        db=request.app.state.db,
    )
    return SourceDeletionOut(
        request_id=ctx.request_id,
        event_count=result.event_count,
        message_count=result.message_count,
        evidence_tombstoned=result.evidence_tombstoned,
        assertions_affected=result.assertions_affected,
        assertions_invalidated=result.assertions_invalidated,
        invalidated_assertion_ids=result.invalidated_assertion_ids,
        dry_run=result.dry_run,
    )


@router.get("/lifecycle/deletion-logs", response_model=DeletionLogsOut)
async def list_deletion_logs(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    target_type: str | None = Query(default=None),
    target_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> DeletionLogsOut:
    rows = await _service(request).list_deletion_logs(
        ctx,
        target_type=target_type,
        target_id=target_id,
        limit=limit,
        offset=offset,
    )
    return DeletionLogsOut(
        request_id=ctx.request_id,
        items=[
            DeletionLogOut(
                deletion_log_id=row.id,
                target_type=row.target_type,
                target_id=row.target_id,
                request_kind=row.request_kind,
                reason=row.reason,
                requested_by=row.requested_by,
                requested_at=row.requested_at,
                effective_at=row.effective_at,
                propagation_status=row.propagation_status,
                detail=dict(row.detail or {}),
            )
            for row in rows
        ],
        limit=limit,
        offset=offset,
    )


@router.post(
    "/lifecycle/jobs/cleanup-dry-run",
    response_model=CleanupDryRunOut,
)
async def cleanup_dry_run(
    payload: CleanupDryRunIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> CleanupDryRunOut:
    async with request.app.state.db.session() as session:
        plan = await run_cleanup_dry_run(
            session,
            user_id=ctx.user_id,
            retention_days=payload.retention_days,
        )
    return CleanupDryRunOut(
        request_id=ctx.request_id,
        job_id=plan.job_id,
        candidate_count=plan.candidate_count,
        candidate_ids=plan.candidate_ids,
        retention_days=plan.retention_days,
        cutoff=plan.cutoff,
    )


__all__ = ["router"]
