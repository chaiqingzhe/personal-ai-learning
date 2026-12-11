"""学科/知识点断言 HTTP 路由（阶段 5A）。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | ``/assertions`` | 创建学科级/知识点级断言（201；幂等重放 200） |
| GET | ``/assertions`` | 列表（默认 accepted + 当前有效 + 未软删） |
| GET | ``/assertions/{id}`` | 单条读取（跨账号/软删统一 404） |

账号级原始事实继续走旧 ``POST /facts``；本接口只写治理表，不写
``user_memory_facts``，因此不会出现在旧 ``GET /facts`` 里（有意边界）。
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ServiceNotFound
from app.kernel.http.security import require_user
from app.modules.memory.cognitive_contracts import AuthorityLevel, OriginType
from app.modules.memory.contracts import MemoryService
from app.modules.memory.read_service import AssertionRecord, MemoryAssertionReader
from app.modules.memory.service import SqlMemoryService

router = APIRouter()

#: 与 ``schemas.FACT_TYPE_RE`` 同口径（但新接口各自定义，避免争用 schemas.py）。
_FACT_TYPE_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")


class EvidenceSummaryOut(BaseModel):
    count: int = 0
    roles: dict[str, int] = Field(default_factory=dict)
    source_kinds: list[str] = Field(default_factory=list)


class AssertionCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str
    academic_subject: str = Field(min_length=1, max_length=64)
    knowledge_point_id: UUID | None = None
    fact_type: str = Field(default="other", max_length=48)
    predicate: str = Field(min_length=1, max_length=120)
    content: str = Field(min_length=1, max_length=4000)
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    source_event_ids: list[UUID] = Field(default_factory=list)

    @field_validator("fact_type")
    @classmethod
    def _validate_fact_type(cls, value: str) -> str:
        text = value.strip()
        if not _FACT_TYPE_RE.match(text):
            raise ValueError("fact_type 必须是 snake_case slug（如 preference/goal）")
        return text

    @field_validator("content")
    @classmethod
    def _strip_content(cls, value: str) -> str:
        text = value.strip()
        if not text:
            raise ValueError("content 不能为空")
        return text


class AssertionOut(BaseModel):
    request_id: str
    id: UUID
    user_id: UUID
    space_id: UUID | None = None
    subject_type: str
    subject_id: str | None = None
    subject_key: str
    academic_subject: str | None = None
    knowledge_point_id: UUID | None = None
    predicate: str
    fact_type: str | None = None
    assertion_type: str
    content: str
    confidence: float
    status: str
    valid_from: datetime
    valid_to: datetime | None = None
    version: int
    legacy_fact_id: UUID | None = None
    evidence_summary: EvidenceSummaryOut


class AssertionListOut(BaseModel):
    request_id: str
    items: list[AssertionOut]
    total: int
    limit: int
    offset: int


def _service(request: Request) -> SqlMemoryService:
    module_ctx = request.app.state.ctx.with_module("memory")
    service = module_ctx.get_service(MemoryService)
    if not isinstance(service, SqlMemoryService):
        raise ServiceNotFound(
            "memory_service_unavailable", "SqlMemoryService 实现未注册"
        )
    return service


def _reader(request: Request) -> MemoryAssertionReader:
    return MemoryAssertionReader(request.app.state.db)


def _knowledge_point_id(row: Any) -> UUID | None:
    if row.subject_type != "knowledge_point" or not row.subject_id:
        return None
    try:
        return UUID(str(row.subject_id))
    except (ValueError, TypeError, AttributeError):
        return None


def _assertion_out(record: AssertionRecord, request_id: str) -> AssertionOut:
    row = record.assertion
    summary = record.evidence_summary
    return AssertionOut(
        request_id=request_id,
        id=row.id,
        user_id=row.user_id,
        space_id=row.space_id,
        subject_type=row.subject_type,
        subject_id=row.subject_id,
        subject_key=row.subject_key,
        academic_subject=row.academic_subject,
        knowledge_point_id=_knowledge_point_id(row),
        predicate=row.predicate,
        fact_type=row.fact_type,
        assertion_type=row.assertion_type,
        content=row.content,
        confidence=float(row.confidence),
        status=row.status,
        valid_from=row.valid_from,
        valid_to=row.valid_to,
        version=int(row.version),
        legacy_fact_id=row.legacy_fact_id,
        evidence_summary=EvidenceSummaryOut(
            count=summary.count,
            roles={role.value: count for role, count in summary.roles.items()},
            source_kinds=[kind.value for kind in summary.source_kinds],
        ),
    )


@router.post(
    "/assertions",
    response_model=AssertionOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_assertion(
    payload: AssertionCreateIn,
    request: Request,
    response: Response,
    ctx: RequestContext = Depends(require_user),
) -> AssertionOut:
    service = _service(request)
    assertion, created = await service.create_assertion(
        ctx,
        scope=payload.scope,
        academic_subject=payload.academic_subject,
        knowledge_point_id=payload.knowledge_point_id,
        fact_type=payload.fact_type,
        predicate=payload.predicate,
        content=payload.content,
        confidence=payload.confidence,
        source_event_ids=payload.source_event_ids,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    record = await _reader(request).get_assertion(ctx, assertion.id)
    return _assertion_out(record, ctx.request_id)


@router.get("/assertions", response_model=AssertionListOut)
async def list_assertions(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    status_filter: str | None = Query(default=None, alias="status"),
    valid_at: datetime | None = Query(default=None),
    as_of: datetime | None = Query(default=None),
    subject: str | None = Query(default=None),
    academic_subject: str | None = Query(default=None),
    subject_type: str | None = Query(default=None),
    knowledge_point_id: UUID | None = Query(default=None),
    predicate: str | None = Query(default=None),
    fact_type: str | None = Query(default=None),
    authority_min: AuthorityLevel | None = Query(default=None),
    origin_type: OriginType | None = Query(default=None),
    updated_since: datetime | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
) -> AssertionListOut:
    records, total = await _reader(request).list_assertions(
        ctx,
        status=status_filter,
        valid_at=valid_at,
        as_of=as_of,
        subject=subject,
        academic_subject=academic_subject,
        subject_type=subject_type,
        knowledge_point_id=knowledge_point_id,
        predicate=predicate,
        fact_type=fact_type,
        authority_min=authority_min,
        origin_type=origin_type,
        updated_since=updated_since,
        limit=limit,
        offset=offset,
    )
    return AssertionListOut(
        request_id=ctx.request_id,
        items=[_assertion_out(record, ctx.request_id) for record in records],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/assertions/{assertion_id}", response_model=AssertionOut)
async def get_assertion(
    assertion_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> AssertionOut:
    record = await _reader(request).get_assertion(ctx, assertion_id)
    return _assertion_out(record, ctx.request_id)


__all__ = ["router"]
