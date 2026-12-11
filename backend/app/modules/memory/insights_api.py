"""摘要 / 总记忆 HTTP 路由（阶段 5B）。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET  | ``/summaries`` | 摘要列表（默认 active + 当前有效 + 未软删） |
| POST | ``/summaries/rebuild`` | 手动重建账号级 / 学科级摘要 |
| GET  | ``/profile`` | 总记忆聚合（只读、纯 SQL） |

路由由主 Agent 在 ``module.py`` 统一挂载；本文件不修改产品装配代码。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ServiceNotFound, ValidationFailed
from app.kernel.http.security import require_user
from app.modules.memory.models import MEMORY_TIERS, SUMMARY_STATUSES, MemorySummary
from app.modules.memory.profile import (
    MAX_TOP_PER_SUBJECT,
    MemoryProfileService,
    ProfileGroup,
)
from app.modules.memory.summary import queries
from app.modules.memory.summary.generator import MemorySummaryService, is_degraded

router = APIRouter()


# --------------------------------------------------------------------- models
class SummaryOut(BaseModel):
    summary_id: UUID
    tier: str
    scope_type: str
    scope: str
    content: str
    source_assertion_ids: list[UUID] = Field(default_factory=list)
    source_event_count: int = 0
    generated_at: datetime
    generator_version: str
    status: str
    degraded: bool = False


class SummaryListOut(BaseModel):
    request_id: str
    items: list[SummaryOut]
    total: int
    limit: int
    offset: int


class SummaryRebuildIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope_type: str
    academic_subject: str | None = Field(default=None, max_length=64)
    tier: str
    force: bool = False


class SummaryRebuildOut(BaseModel):
    request_id: str
    summary_id: UUID
    tier: str
    scope_type: str
    scope_key: str
    generator_version: str
    degraded: bool
    source_assertion_count: int
    generated_at: datetime
    derivation_run_id: UUID | None = None


class ProfileTopOut(BaseModel):
    assertion_id: UUID
    predicate: str
    content: str
    confidence: float
    valid_from: datetime
    updated_at: datetime


class ProfileGroupOut(BaseModel):
    academic_subject: str | None = None
    assertion_count: int = 0
    by_fact_type: dict[str, int] = Field(default_factory=dict)
    top: list[ProfileTopOut] = Field(default_factory=list)


class ProfileTotalsOut(BaseModel):
    assertion_count: int = 0
    subject_count: int = 0


class ProfileOut(BaseModel):
    request_id: str
    window_days: int
    summary: SummaryOut | None = None
    summary_stale: bool = False
    subjects: list[ProfileGroupOut] = Field(default_factory=list)
    unscoped: ProfileGroupOut
    totals: ProfileTotalsOut


# -------------------------------------------------------------------- helpers
def _summary_service(request: Request) -> MemorySummaryService:
    """优先取模块注册的单例；未注册时按当前 db/services 构造（测试/灰度兼容）。"""

    module_ctx = request.app.state.ctx.with_module("memory")
    try:
        registered = module_ctx.get_service(MemorySummaryService)
    except ServiceNotFound:
        registered = None
    if isinstance(registered, MemorySummaryService):
        return registered
    return MemorySummaryService(request.app.state.db, module_ctx.services)


def _ensure_aware(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationFailed(
            "validation_failed",
            f"{field_name} 必须带时区（UTC）",
            details={"field": field_name, "reason": "timezone_required"},
        )
    return value.astimezone(UTC)


def _utc(value: datetime) -> datetime:
    """SQLite 读回的时间可能丢 tzinfo；统一按 UTC 补齐（不抛 422）。"""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _summary_out(row: MemorySummary) -> SummaryOut:
    return SummaryOut(
        summary_id=row.id,
        tier=row.tier,
        scope_type=row.scope_type,
        scope=row.scope_key,
        content=row.content,
        source_assertion_ids=[UUID(str(item)) for item in (row.source_assertion_ids or ())],
        source_event_count=int(row.source_event_count),
        generated_at=_utc(row.generated_at),
        generator_version=row.generator_version,
        status=row.status,
        degraded=is_degraded(row),
    )


def _group_out(group: ProfileGroup) -> ProfileGroupOut:
    return ProfileGroupOut(
        academic_subject=group.academic_subject,
        assertion_count=group.assertion_count,
        by_fact_type=dict(group.by_fact_type),
        top=[
            ProfileTopOut(
                assertion_id=item.assertion_id,
                predicate=item.predicate,
                content=item.content,
                confidence=item.confidence,
                valid_from=item.valid_from,
                updated_at=item.updated_at,
            )
            for item in group.top
        ],
    )


# ---------------------------------------------------------------------- routes
@router.get("/summaries", response_model=SummaryListOut)
async def list_summaries(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    status_filter: str | None = Query(default=None, alias="status"),
    tier: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    scope_type: str | None = Query(default=None),
    generated_since: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> SummaryListOut:
    if status_filter is not None and status_filter not in SUMMARY_STATUSES:
        raise ValidationFailed(
            "validation_failed",
            f"status 必须是 {SUMMARY_STATUSES} 之一",
            details={"status": status_filter, "allowed": list(SUMMARY_STATUSES)},
        )
    if tier is not None and tier not in MEMORY_TIERS:
        raise ValidationFailed(
            "validation_failed",
            f"tier 必须是 {MEMORY_TIERS} 之一",
            details={"tier": tier, "allowed": list(MEMORY_TIERS)},
        )
    generated_since = _ensure_aware(generated_since, "generated_since")
    assert ctx.user_id is not None  # require_user 已保证

    async with request.app.state.db.session() as session:
        rows, total = await queries.list_summaries(
            session,
            ctx.user_id,
            status=status_filter,
            tier=tier,
            scope=scope,
            scope_type=scope_type,
            generated_since=generated_since,
            limit=limit,
            offset=offset,
        )
    return SummaryListOut(
        request_id=ctx.request_id,
        items=[_summary_out(row) for row in rows],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/summaries/rebuild", response_model=SummaryRebuildOut)
async def rebuild_summary(
    payload: SummaryRebuildIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SummaryRebuildOut:
    result = await _summary_service(request).rebuild(
        ctx,
        scope_type=payload.scope_type,
        academic_subject=payload.academic_subject,
        tier=payload.tier,
        force=payload.force,
    )
    summary = result.summary
    return SummaryRebuildOut(
        request_id=ctx.request_id,
        summary_id=summary.id,
        tier=summary.tier,
        scope_type=summary.scope_type,
        scope_key=summary.scope_key,
        generator_version=summary.generator_version,
        degraded=result.degraded,
        source_assertion_count=len(summary.source_assertion_ids or ()),
        generated_at=_utc(summary.generated_at),
        derivation_run_id=result.derivation_run_id,
    )


@router.get("/profile", response_model=ProfileOut)
async def get_profile(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    window_days: int = Query(default=365, ge=0),
    top_per_subject: int = Query(default=5, ge=1, le=MAX_TOP_PER_SUBJECT),
) -> ProfileOut:
    profile = await MemoryProfileService(request.app.state.db).profile(
        ctx,
        window_days=window_days,
        top_per_subject=top_per_subject,
    )
    summary = profile.summary
    return ProfileOut(
        request_id=ctx.request_id,
        window_days=profile.window_days,
        summary=_summary_out(summary) if summary is not None else None,
        summary_stale=profile.summary_stale,
        subjects=[_group_out(group) for group in profile.subjects],
        unscoped=_group_out(profile.unscoped),
        totals=ProfileTotalsOut(
            assertion_count=profile.totals.assertion_count,
            subject_count=profile.totals.subject_count,
        ),
    )


__all__ = ["router"]
