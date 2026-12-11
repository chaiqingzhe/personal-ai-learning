"""HTTP 路由，自动挂载于 ``/api/v1/memory``。

记忆是**账号级**资源，所有接口都用 ``require_user``（space + user 都必须存在），
但过滤键只有 ``user_id``：同一账号在不同 space 看到的是同一份记忆。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | ``/memory/facts`` | 创建断言（证据校验；重复提交幂等 → 200） |
| GET | ``/memory/facts`` | 列表（默认 active；``status=archived`` 可查归档） |
| POST | ``/memory/facts/{id}/archive`` | 归档（幂等） |
| GET | ``/memory/facts/{id}/sources`` | 回查证据事件 |
"""

from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, Response, status

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import ServiceNotFound
from app.kernel.http.security import require_user
from app.modules.memory.cognitive_bridge import CognitiveBridge
from app.modules.memory.contracts import MemoryFactView, MemoryService
from app.modules.memory.schemas import (
    MemoryFactCreateIn,
    MemoryFactListOut,
    MemoryFactOut,
    MemoryFactSourcesOut,
    MemoryInferenceRefOut,
    MemorySourceEventOut,
)
from app.modules.memory.service import SourceEventView, SqlMemoryService

router = APIRouter()


def _service(request: Request) -> SqlMemoryService:
    module_ctx = request.app.state.ctx.with_module("memory")
    service = module_ctx.get_service(MemoryService)
    if not isinstance(service, SqlMemoryService):
        raise ServiceNotFound(
            "memory_service_unavailable", "SqlMemoryService 实现未注册"
        )
    return service


def _fact_out(fact: MemoryFactView) -> MemoryFactOut:
    return MemoryFactOut(
        id=fact.fact_id,
        user_id=fact.user_id,
        space_id=fact.space_id,
        fact_type=fact.fact_type,
        content=fact.content,
        source_event_ids=list(fact.source_event_ids),
        confidence=float(fact.confidence),
        status=fact.status,
        created_at=fact.created_at,
        updated_at=fact.updated_at,
    )


def _bridge(request: Request) -> CognitiveBridge | None:
    """可选认知桥；模块未启动/未注册时返回 None，不影响记忆读路径。"""

    try:
        return request.app.state.ctx.with_module("memory").get_service(CognitiveBridge)
    except ServiceNotFound:
        return None


def _inference_ref(record: Any) -> MemoryInferenceRefOut:
    if hasattr(record, "model_dump"):
        data = record.model_dump(mode="json")
    elif is_dataclass(record):
        data = asdict(record)
    else:
        data = dict(record)
    return MemoryInferenceRefOut(
        inference_id=UUID(str(data["inference_id"])),
        task_type=str(data.get("task_type") or ""),
        output_mode=str(data.get("output_mode") or ""),
        status=str(data.get("status") or ""),
        as_of=data["as_of"],
        computed_at=data["computed_at"],
        value=data.get("value"),
        caveats=[str(item) for item in (data.get("caveats") or ())],
    )


def _source_out(event: SourceEventView) -> MemorySourceEventOut:
    return MemorySourceEventOut(
        attempt_id=event.attempt_id,
        space_id=event.space_id,
        question_id=event.question_id,
        knowledge_point_id=event.knowledge_point_id,
        evidence_type=event.evidence_type,
        is_correct=event.is_correct,
        created_at=event.created_at,
    )


@router.post(
    "/facts",
    response_model=MemoryFactOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_fact(
    payload: MemoryFactCreateIn,
    request: Request,
    response: Response,
    ctx: RequestContext = Depends(require_user),
) -> MemoryFactOut:
    """创建记忆断言；无证据 / 伪造 id / 引用他人证据一律 422 ``evidence_required``。"""

    service = _service(request)
    fact, created = await service.create_fact(
        ctx,
        fact_type=payload.fact_type,
        content=payload.content,
        confidence=payload.confidence,
        source_event_ids=payload.source_event_ids,
    )
    if not created:
        # 幂等重放：同一断言不产生第二行。
        response.status_code = status.HTTP_200_OK
    return _fact_out(SqlMemoryService._to_view(fact))


@router.get("/facts", response_model=MemoryFactListOut)
async def list_facts(
    request: Request,
    ctx: RequestContext = Depends(require_user),
    status_filter: str = Query(default="active", alias="status"),
    fact_type: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> MemoryFactListOut:
    items, total = await _service(request).list_facts(
        ctx,
        fact_type=fact_type,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    return MemoryFactListOut(
        items=[_fact_out(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("/facts/{fact_id}/archive", response_model=MemoryFactOut)
async def archive_fact(
    fact_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> MemoryFactOut:
    service = _service(request)
    fact = await service.archive_fact(ctx, fact_id)
    return _fact_out(SqlMemoryService._to_view(fact))


@router.get("/facts/{fact_id}/sources", response_model=MemoryFactSourcesOut)
async def fact_sources(
    fact_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> MemoryFactSourcesOut:
    """回查证据事件（按事件时间升序），证明该断言不是凭空生成的。"""

    fact, events = await _service(request).get_sources(ctx, fact_id)
    refs: list[MemoryInferenceRefOut] = []
    bridge = _bridge(request)
    if bridge is not None:
        try:
            records = await bridge.inferences_for_fact(ctx, fact_id)
        except Exception:  # 认知侧故障不得反向阻塞记忆读取
            records = ()
        refs = [_inference_ref(record) for record in records]
    return MemoryFactSourcesOut(
        fact_id=fact.id,
        source_event_ids=[UUID(value) for value in (fact.source_event_ids or ())],
        events=[_source_out(event) for event in events],
        inference_refs=refs,
    )