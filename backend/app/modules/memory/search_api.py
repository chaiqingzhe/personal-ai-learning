"""记忆检索 HTTP 路由（阶段 5A）：``POST /api/v1/memory/search``。

只暴露断言三路召回（关键词 / FTS / 向量）+ RRF + token 预算；**5A 不实现
摘要召回**。请求里出现 ``include_summaries`` 会被接受但忽略，响应固定返回
``summaries: []``（5B 再接入摘要 lane）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ValidationFailed
from app.kernel.http.security import require_user
from app.modules.memory.retriever.retriever import MemoryRetriever
from app.modules.memory.subject_scope import normalize_academic_subject

router = APIRouter()


class SearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str
    top_k: int = Field(default=20, ge=1, le=100)
    budget_tokens: int = Field(default=1200, ge=1)
    academic_subject: str | None = None
    knowledge_point_id: UUID | None = None
    valid_at: datetime | None = None
    #: 5A 接受但忽略；摘要召回由 5B 实现。
    include_summaries: bool = False
    summary_budget_tokens: int = Field(default=400, ge=0, le=1000)


class SearchHitOut(BaseModel):
    assertion_id: UUID
    content: str
    assertion_type: str
    status: str
    confidence: float
    authority_level: str
    origin_type: str
    subject_type: str
    academic_subject: str | None = None
    knowledge_point_id: UUID | None = None
    valid_from: datetime
    valid_to: datetime | None = None
    recorded_at: datetime
    score: float
    routes: list[str]
    route_scores: dict[str, float]
    estimated_tokens: int


class BudgetOut(BaseModel):
    budget_tokens: int
    used_tokens: int
    candidate_count: int
    returned_count: int
    truncated: bool
    dropped_count: int


class SummaryBudgetOut(BaseModel):
    budget_tokens: int
    used_tokens: int
    truncated: bool


class SearchOut(BaseModel):
    request_id: str
    items: list[SearchHitOut]
    summaries: list[Any] = Field(default_factory=list)
    routes: dict[str, Any]
    budget: BudgetOut
    summary_budget: SummaryBudgetOut


def _retriever(request: Request) -> MemoryRetriever:
    # 5A 不要求注册单例：按请求构造（无状态；pgvector 列探测每次一次 SELECT）。
    return MemoryRetriever(request.app.state.db)


@router.post("/search", response_model=SearchOut)
async def search(
    payload: SearchIn,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> SearchOut:
    if payload.valid_at is not None and (
        payload.valid_at.tzinfo is None or payload.valid_at.utcoffset() is None
    ):
        raise ValidationFailed(
            "validation_failed",
            "valid_at 必须带时区（UTC）",
            details={"field": "valid_at", "reason": "timezone_required"},
        )

    academic_subject = (
        None
        if payload.academic_subject is None
        else normalize_academic_subject(payload.academic_subject)
    )

    result = await _retriever(request).search(
        ctx,
        payload.query,
        top_k=payload.top_k,
        budget_tokens=payload.budget_tokens,
        valid_at=payload.valid_at,
        academic_subject=academic_subject,
        knowledge_point_id=payload.knowledge_point_id,
    )

    return SearchOut(
        request_id=ctx.request_id,
        items=[
            SearchHitOut(
                assertion_id=hit.assertion_id,
                content=hit.content,
                assertion_type=hit.assertion_type,
                status=hit.status,
                confidence=hit.confidence,
                authority_level=hit.authority_level,
                origin_type=hit.origin_type,
                subject_type=hit.subject_type,
                academic_subject=hit.academic_subject,
                knowledge_point_id=hit.knowledge_point_id,
                valid_from=hit.valid_from,
                valid_to=hit.valid_to,
                recorded_at=hit.recorded_at,
                score=hit.score,
                routes=list(hit.routes),
                route_scores=dict(hit.route_scores),
                estimated_tokens=hit.estimated_tokens,
            )
            for hit in result.items
        ],
        # 5A：摘要 lane 未实现，显式空数组而不是伪造内容。
        summaries=[],
        routes=result.routes,
        budget=BudgetOut(
            budget_tokens=result.budget.budget_tokens,
            used_tokens=result.budget.used_tokens,
            candidate_count=result.budget.candidate_count,
            returned_count=result.budget.returned_count,
            truncated=result.budget.truncated,
            dropped_count=result.budget.dropped_count,
        ),
        summary_budget=SummaryBudgetOut(
            budget_tokens=payload.summary_budget_tokens,
            used_tokens=0,
            truncated=False,
        ),
    )


__all__ = ["router"]
