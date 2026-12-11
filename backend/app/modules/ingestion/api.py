"""HTTP routes mounted at ``/api/v1/ingestion``.

The write endpoints intentionally stay thin: they validate, create rows and hand
the task id back (202). External submission/polling always happens in
``DocumentPipeline.process_task`` via ``BackgroundTasks`` or the worker CLI, never
inside the request thread.
"""

from __future__ import annotations

import base64
import binascii
import logging
from typing import Any
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.document import DocumentParser, SourceRef
from app.kernel.contracts.retrieval import (
    RetrievalFilters,
    RetrievalScope,
    RetrievalService,
)
from app.kernel.errors import Forbidden, ValidationFailed
from app.kernel.http.security import require_user, space_guard
from app.modules.ingestion.arq_queue import enqueue_parse_task
from app.modules.ingestion.factory import build_pipeline, build_retrieval
from app.modules.ingestion.confirmations import is_parse_failure_row
from app.modules.ingestion.pipeline import DocumentPipeline, DocumentRecord, TaskSnapshot
from app.modules.ingestion.retrieval import (
    HybridRetrievalService,
    aggregate_retrieval_metrics,
)
from app.modules.ingestion.schemas import (
    ChunkDetailOut,
    ChunkOut,
    DocumentCreateRequest,
    DocumentListResponse,
    DocumentOut,
    EmbedResponse,
    ParseRequest,
    ParseSubmitOut,
    ParseTaskListResponse,
    ParseTaskOut,
    PendingConfirmationListResponse,
    PendingConfirmationOut,
    SearchFilters,
    SearchRequest,
    SearchResponse,
)
from app.modules.ingestion.models import SourceDocument
from app.modules.ingestion.repository import get_chunk_scoped
from app.modules.ingestion.state import TaskStatus
from app.modules.platform.contracts import PendingConfirmationService

logger = logging.getLogger(__name__)

router = APIRouter()


# ----------------------------------------------------------------- dependencies
def _pipeline(request: Request) -> DocumentPipeline:
    cached = getattr(request.app.state, "ingestion_pipeline", None)
    if isinstance(cached, DocumentPipeline):
        return cached
    module_ctx = request.app.state.ctx.with_module("ingestion")
    if module_ctx.services.has(DocumentParser):
        service = module_ctx.services.get(DocumentParser, requester="ingestion")
        if isinstance(service, DocumentPipeline):
            request.app.state.ingestion_pipeline = service
            return service
    pipeline = build_pipeline(
        request.app.state.db,
        request.app.state.config,
        services=module_ctx.services,
    )
    request.app.state.ingestion_pipeline = pipeline
    return pipeline


def _retrieval(request: Request) -> HybridRetrievalService:
    cached = getattr(request.app.state, "ingestion_retrieval", None)
    if isinstance(cached, HybridRetrievalService):
        return cached
    module_ctx = request.app.state.ctx.with_module("ingestion")
    if module_ctx.services.has(RetrievalService):
        service = module_ctx.services.get(RetrievalService, requester="ingestion")
        if isinstance(service, HybridRetrievalService):
            request.app.state.ingestion_retrieval = service
            return service
    retrieval = build_retrieval(
        request.app.state.db,
        request.app.state.config,
        services=module_ctx.services,
    )
    request.app.state.ingestion_retrieval = retrieval
    return retrieval


async def _advance(pipeline: DocumentPipeline, task_id: UUID) -> None:
    """Background wrapper: never let a parse bug poison the request cycle."""

    try:
        await pipeline.process_task(task_id)
    except Exception:  # noqa: BLE001 - surfaced through task state/logs
        logger.exception("后台解析推进失败: task=%s", task_id)


# --------------------------------------------------------------------- helpers
def _public_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    """Never echo the full source text back; expose only its size."""

    cleaned = dict(metadata)
    raw_text = cleaned.pop("text", None)
    if isinstance(raw_text, str):
        cleaned["text_chars"] = len(raw_text)
    return cleaned


def _document_out(record: DocumentRecord) -> DocumentOut:
    return DocumentOut(
        id=record.id,
        space_id=record.space_id,
        user_id=record.user_id,
        name=record.name,
        mime=record.mime,
        size_bytes=record.size_bytes,
        sha256=record.sha256,
        storage_uri=record.storage_uri,
        status=record.status,
        parse_generation=record.parse_generation,
        index_version=record.index_version,
        metadata=_public_metadata(record.metadata),
        created_at=record.created_at,
        updated_at=record.updated_at,
        reused=record.reused,
    )


def _task_out(snapshot: TaskSnapshot) -> ParseTaskOut:
    payload = dict(snapshot.payload or {})
    result = payload.pop("result", None)
    if isinstance(result, dict):
        payload["result_summary"] = {
            key: result.get(key)
            for key in (
                "channel_used",
                "confidence",
                "cost_credits",
                "chunk_count",
                "index_version",
                "page_count",
                "pii_scrubbed",
            )
            if key in result
        }
    router_decision = payload.get("router_decision")
    return ParseTaskOut(
        id=snapshot.id,
        space_id=snapshot.space_id,
        user_id=snapshot.user_id,
        document_id=snapshot.document_id,
        parse_generation=snapshot.parse_generation,
        channel=snapshot.channel,
        status=snapshot.status,
        attempt_count=snapshot.attempt_count,
        max_attempts=snapshot.max_attempts,
        external_task_id=snapshot.external_task_id,
        cost_credits=snapshot.cost_credits,
        parser_confidence=snapshot.parser_confidence,
        next_poll_at=snapshot.next_poll_at,
        last_error=snapshot.last_error,
        router_decision=router_decision if isinstance(router_decision, dict) else {},
        payload=payload,
        created_at=snapshot.created_at,
        updated_at=snapshot.updated_at,
    )


def _decode_content(value: str | None) -> bytes | None:
    if value is None:
        return None
    compact = "".join(value.split())
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValidationFailed(
            "invalid_content_base64",
            "content_base64 不是合法的 base64 文本",
        ) from exc


def _confirmation_service(request: Request) -> Any | None:
    """Resolve the platform confirmation queue, if the module is wired.

    The endpoint stays usable without it (empty list) so an isolated deployment
    degrades readably instead of raising ``ServiceNotFound`` from a GET.
    """

    try:
        services = request.app.state.ctx.with_module("ingestion").services
    except AttributeError:  # pragma: no cover - bare app without kernel state
        return None
    if not services.has(PendingConfirmationService):
        return None
    try:
        return services.get(PendingConfirmationService, requester="ingestion")
    except Exception:  # noqa: BLE001 - read path never 500s on a queue hiccup
        logger.warning("解析待确认服务解析失败，按无数据处理", exc_info=True)
        return None


def _pending_out(row: dict[str, Any]) -> PendingConfirmationOut:
    return PendingConfirmationOut(
        id=str(row.get("id")),
        kind=str(row.get("kind") or ""),
        space_id=str(row.get("space_id")),
        user_id=row.get("user_id"),
        payload=dict(row.get("payload") or {}),
        dedupe_key=str(row.get("dedupe_key") or ""),
        status=str(row.get("status") or ""),
        resolved_at=row.get("resolved_at"),
        resolution_note=row.get("resolution_note"),
        created_at=row.get("created_at"),
    )


def _build_filters(payload: SearchFilters | None) -> RetrievalFilters:
    if payload is None:
        return RetrievalFilters()
    scopes: list[RetrievalScope] = []
    for raw in payload.scopes:
        try:
            scopes.append(RetrievalScope(raw))
        except ValueError as exc:
            raise ValidationFailed(
                "invalid_scope",
                f"未知检索范围 {raw!r}",
                details={"allowed": [item.value for item in RetrievalScope]},
            ) from exc
    return RetrievalFilters(
        scopes=tuple(scopes),
        source_ids=tuple(payload.source_ids),
        stage_tag=payload.stage_tag,
        quality_grade_min=payload.quality_grade_min,
        knowledge_point_ids=tuple(payload.knowledge_point_ids),
        exclude_recent_days=payload.exclude_recent_days,
        extra=dict(payload.extra),
    )


# -------------------------------------------------------------------- endpoints
@router.post(
    "/documents",
    response_model=DocumentOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_document(
    payload: DocumentCreateRequest,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> DocumentOut:
    """Record a source object; text payloads are parsed by the local channel."""

    content = _decode_content(payload.content_base64)
    pipeline = _pipeline(request)
    record = await pipeline.create_document(
        ctx,
        name=payload.name,
        mime=payload.mime,
        content=content,
        storage_uri=payload.storage_uri,
        metadata=payload.metadata,
    )
    return _document_out(record)


@router.get("/documents", response_model=DocumentListResponse)
async def list_documents(
    request: Request,
    limit: int = 50,
    offset: int = 0,
    ctx: RequestContext = Depends(space_guard),
) -> DocumentListResponse:
    pipeline = _pipeline(request)
    records, total = await pipeline.list_documents(
        ctx,
        limit=max(1, min(int(limit), 200)),
        offset=max(0, int(offset)),
    )
    return DocumentListResponse(
        items=[_document_out(record) for record in records],
        count=len(records),
        total=total,
    )


@router.get("/documents/{document_id}", response_model=DocumentOut)
async def get_document(
    document_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> DocumentOut:
    pipeline = _pipeline(request)
    return _document_out(await pipeline.get_document(ctx, document_id))


@router.post(
    "/documents/{document_id}/parse",
    response_model=ParseSubmitOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def submit_parse(
    document_id: UUID,
    payload: ParseRequest,
    background: BackgroundTasks,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> ParseSubmitOut:
    """Enqueue one parse generation and return immediately (no long polling)."""

    pipeline = _pipeline(request)
    record = await pipeline.get_document(ctx, document_id)
    source = SourceRef(
        source_type="document",
        source_id=str(record.id),
        uri=record.storage_uri,
        sha256=record.sha256,
    )
    snapshot = await pipeline.enqueue(
        ctx,
        source,
        parse_generation=payload.parse_generation,
        profile=payload.profile,
    )
    # ARQ is opt-in (APP_ARQ_ENABLED): a disabled/unreachable channel returns
    # False and the historical in-process background advance still runs.
    enqueued = await enqueue_parse_task(
        snapshot.id, settings=getattr(request.app.state, "settings", None)
    )
    if not enqueued:
        background.add_task(_advance, pipeline, snapshot.id)
    return ParseSubmitOut(
        task_id=snapshot.id,
        channel=snapshot.channel,
        status=snapshot.status,
    )


@router.get("/parse-tasks/{task_id}", response_model=ParseTaskOut)
async def get_parse_task(
    task_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> ParseTaskOut:
    pipeline = _pipeline(request)
    return _task_out(await pipeline.get_task(ctx, task_id))


@router.get("/parse-tasks", response_model=ParseTaskListResponse)
async def list_parse_tasks(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = 50,
    offset: int = 0,
    ctx: RequestContext = Depends(space_guard),
) -> ParseTaskListResponse:
    pipeline = _pipeline(request)
    if status_filter is not None and status_filter not in {
        item.value for item in TaskStatus
    }:
        raise ValidationFailed(
            "invalid_task_status",
            f"未知任务状态 {status_filter!r}",
            details={"allowed": [item.value for item in TaskStatus]},
        )
    snapshots = await pipeline.list_tasks(
        ctx,
        status=status_filter,
        limit=max(1, min(int(limit), 200)),
        offset=max(0, int(offset)),
    )
    return ParseTaskListResponse(
        items=[_task_out(snapshot) for snapshot in snapshots],
        count=len(snapshots),
    )


@router.post(
    "/parse-tasks/{task_id}/retry",
    response_model=ParseTaskOut,
    status_code=status.HTTP_202_ACCEPTED,
)
async def retry_parse_task(
    task_id: UUID,
    background: BackgroundTasks,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> ParseTaskOut:
    pipeline = _pipeline(request)
    snapshot = await pipeline.retry(ctx, task_id)
    enqueued = await enqueue_parse_task(
        snapshot.id, settings=getattr(request.app.state, "settings", None)
    )
    if not enqueued:
        background.add_task(_advance, pipeline, snapshot.id)
    return _task_out(snapshot)


@router.post("/retrieval/search", response_model=SearchResponse)
async def search(
    payload: SearchRequest,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> SearchResponse:
    retrieval = _retrieval(request)
    filters = _build_filters(payload.filters)
    result = await retrieval.search_with_meta(
        ctx,
        payload.query,
        top_k=payload.top_k,
        filters=filters,
    )
    chunks = [
        ChunkOut(
            chunk_id=chunk.chunk_id,
            source_id=chunk.source_id,
            content=chunk.content,
            score=chunk.score,
            route=chunk.route,
            source_page=chunk.source_page,
            source_bbox=list(chunk.source_bbox) if chunk.source_bbox else None,
            metadata=chunk.metadata,
        )
        for chunk in result.chunks
    ]
    return SearchResponse(chunks=chunks, routes=result.routes, cached=result.cached)


@router.get("/chunks/{chunk_id}", response_model=ChunkDetailOut)
async def get_chunk(
    chunk_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> ChunkDetailOut:
    """Z7：按 id 读一个材料片段（只读、空间隔离），供「跳到材料位置」落地。

    不存在的 id 与别的空间的 id 都返回 404，避免用 404/403 差异探测他人数据。
    """

    async with request.app.state.db.session() as session:
        chunk = await get_chunk_scoped(session, ctx.space_id, chunk_id)
        if chunk is None:
            from app.kernel.errors import NotFound

            raise NotFound("chunk_not_found", "材料片段不存在")
        document = await session.get(SourceDocument, chunk.source_id)
    return ChunkDetailOut(
        chunk_id=str(chunk.id),
        source_id=str(chunk.source_id),
        document_title=(document.name if document is not None else None),
        content=chunk.content,
        source_page=chunk.source_page,
        source_bbox=list(chunk.source_bbox) if chunk.source_bbox else None,
        locator_precision=chunk.locator_precision,
    )


@router.get("/retrieval/metrics")
async def retrieval_metrics(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    all_spaces: bool = Query(default=False),
    ctx: RequestContext = Depends(space_guard),
) -> dict[str, Any]:
    """Per-route count / P95 latency / hit rate (project book 7.3-09).

    Read-only and admin-only. The default is the caller's own space; a platform
    admin may ask for the cross-space roll-up explicitly (``all_spaces=true``).
    """

    from app.modules.identity.contracts import IdentityService

    # JWT 的 role claim 只含 space 成员角色，真实平台管理员签不出 admin；
    # 以数据库 platform_role 为准（S2），查库失败时回退 role claim（同 platform）。
    # 只经 contracts 跨模块取服务。
    if ctx.user_id is None:
        raise Forbidden("admin_required", "检索指标是平台管理员只读能力")
    platform_role: str | None = None
    try:
        identity = request.app.state.ctx.with_module("identity").get_service(
            IdentityService
        )
        platform_role = (await identity.get_user(ctx, ctx.user_id)).platform_role
    except Exception:  # noqa: BLE001 - identity 不可用 → role claim 兜底
        platform_role = None

    effective_role = platform_role if platform_role is not None else ctx.role
    if (effective_role or "").strip().lower() != "admin":
        raise Forbidden(
            "admin_required",
            "检索指标是平台管理员只读能力",
            details={"platform_role": platform_role, "role": ctx.role},
        )
    scope = None if all_spaces else ctx.space_id
    return await aggregate_retrieval_metrics(
        request.app.state.db,
        days=days,
        space_id=scope,
    )


@router.post("/chunks/{chunk_id}/embed", response_model=EmbedResponse)
async def embed_chunk(
    chunk_id: UUID,
    request: Request,
    ctx: RequestContext = Depends(require_user),
) -> EmbedResponse:
    """Generate a cloud embedding for one chunk (503 when no provider)."""

    pipeline = _pipeline(request)
    chunk_identifier, dim = await pipeline.embed_chunk(ctx, chunk_id)
    return EmbedResponse(chunk_id=chunk_identifier, embedded=True, dim=dim)


@router.get("/pending", response_model=PendingConfirmationListResponse)
async def list_pending_confirmations(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = 50,
    offset: int = 0,
    ctx: RequestContext = Depends(space_guard),
) -> PendingConfirmationListResponse:
    """Parse-failure items waiting for a human (P0-12 / project book 7.2 L3).

    Internal, space-scoped and read-only. Rows created through the legacy-kind
    compatibility shim are recognised by their payload marker. When the platform
    module is not wired the endpoint returns an empty page rather than 500.
    """

    service = _confirmation_service(request)
    lister = getattr(service, "list", None) if service is not None else None
    if not callable(lister):
        return PendingConfirmationListResponse(items=[], count=0)
    rows = await lister(
        ctx,
        status=status_filter,
        limit=max(1, min(int(limit), 200)),
        offset=max(0, int(offset)),
    )
    items = [_pending_out(row) for row in rows if is_parse_failure_row(row)]
    return PendingConfirmationListResponse(items=items, count=len(items))


@router.get("/parse/config")
async def parse_config(
    request: Request,
    ctx: RequestContext = Depends(space_guard),
) -> dict[str, Any]:
    """Effective routing table + provider enable flags (secrets never included)."""

    pipeline = _pipeline(request)
    assert ctx.space_id is not None
    return pipeline.parse_config(ctx.space_id)