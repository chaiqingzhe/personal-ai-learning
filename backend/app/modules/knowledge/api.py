"""HTTP routes; mounted automatically under ``/api/v1/knowledge``."""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request, status

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Forbidden, NotFound, ServiceNotFound
from app.kernel.http.security import space_guard
from app.modules.knowledge.contracts import KnowledgeGraphService
from app.modules.knowledge.mapping import (
    KnowledgeNodeQuestionStore,
    QuestionLinkSpec,
)
from app.modules.knowledge.schemas import (
    CapabilityCreate,
    CapabilityLayer,
    CapabilityLinkCreate,
    CapabilityLinkDeleted,
    CapabilityLinkOut,
    CapabilityListResponse,
    CapabilityOut,
    ChunkLinkRequest,
    ChunkLinkResponse,
    EdgeWeightUpdate,
    GraphImportRequest,
    GraphImportResponse,
    GraphSearchResponse,
    GraphStatsResponse,
    GraphTreeResponse,
    KnowledgeEdgeCreate,
    KnowledgeEdgeDeleted,
    KnowledgeEdgeOut,
    KnowledgeNodeCreate,
    KnowledgeNodeDeleted,
    KnowledgeNodeListResponse,
    KnowledgeNodeOut,
    KnowledgeNodeUpdate,
    NodeQuestionItem,
    NodeQuestionLinkRequest,
    NodeQuestionsResponse,
    NodeQuestionWriteResponse,
    PrerequisiteResponse,
    QuestionCapabilitiesResponse,
    QuestionNodesResponse,
)
from app.modules.knowledge.service import (
    DEFAULT_MAX_DEPTH,
    DEFAULT_TREE_DEPTH,
    MAX_DEPTH_LIMIT,
    SqlKnowledgeGraphService,
    SqlKnowledgeStore,
)

router = APIRouter()

RequireContext = Annotated[RequestContext, Depends(space_guard)]

# Roles allowed to mutate the public graph / capability taxonomy.
WRITE_ROLES: frozenset[str] = frozenset({"admin", "teacher", "owner"})
SPACE_WRITE_ROLES: frozenset[str] = frozenset({"teacher", "owner"})


async def _db_roles(
    request: Request, ctx: RequestContext
) -> tuple[str | None, str | None]:
    """从数据库读 ``(platform_role, space_role)``。

    返回 ``(None, None)`` 表示 identity 查不到这个用户（例如 dev header 造的
    临时身份），调用方才回退到 JWT/header 的 role claim。只要 DB 里有用户行，
    就以 DB 为准——S2：授权不再信任 token 里的 role 字符串。
    """

    from app.modules.identity.contracts import IdentityService

    if ctx.user_id is None:
        return None, None
    try:
        identity = request.app.state.ctx.with_module("knowledge").get_service(
            IdentityService
        )
        user = await identity.get_user(ctx, ctx.user_id)
    except Exception:  # noqa: BLE001 - identity 不可用/dev 身份 → claim 兜底
        return None, None

    space_role: str | None = None
    if ctx.space_id is not None:
        try:
            membership = await identity.get_membership(
                ctx, ctx.space_id, ctx.user_id
            )
        except Exception:  # noqa: BLE001 - 读成员失败按非成员处理
            membership = None
        if membership is not None and membership.status == "active":
            space_role = membership.role
    return (user.platform_role or "").strip().lower(), space_role


async def require_editor(request: Request, ctx: RequireContext) -> RequestContext:
    """写接口要求平台 admin 或 space owner/teacher（以 DB 为准，S2）。"""

    platform_role, space_role = await _db_roles(request, ctx)
    if platform_role is None:
        # DB 里查不到该用户：保留 dev header / 测试夹具的 role claim 语义。
        allowed = (ctx.role or "").strip().lower() in WRITE_ROLES
    else:
        allowed = platform_role == "admin" or space_role in SPACE_WRITE_ROLES
    if not allowed:
        raise Forbidden(
            "write_requires_role",
            "该接口需要 admin / teacher / owner 角色",
            details={
                "role": ctx.role,
                "platform_role": platform_role,
                "space_role": space_role,
                "required": sorted(WRITE_ROLES),
            },
        )
    return ctx


EditorContext = Annotated[RequestContext, Depends(require_editor)]


def _module_context(request: Request) -> Any:
    return request.app.state.ctx.with_module("knowledge")


def _store(request: Request) -> SqlKnowledgeStore:
    """Resolve the write/read store; fall back to the app database."""

    try:
        return _module_context(request).get_service(SqlKnowledgeStore)
    except ServiceNotFound:  # pragma: no cover - startup registers it
        return SqlKnowledgeStore(request.app.state.db)


def _graph(request: Request) -> KnowledgeGraphService:
    """Resolve the read-only graph contract; fall back to a direct instance."""

    try:
        return _module_context(request).get_service(KnowledgeGraphService)
    except ServiceNotFound:  # pragma: no cover - startup registers it
        return SqlKnowledgeGraphService(request.app.state.db)


def _mapping(request: Request) -> KnowledgeNodeQuestionStore:
    """Resolve the node ↔ question store; fall back to the app database."""

    try:
        return _module_context(request).get_service(KnowledgeNodeQuestionStore)
    except ServiceNotFound:  # pragma: no cover - startup registers it
        return KnowledgeNodeQuestionStore(request.app.state.db)


@router.get("/ping")
async def ping(
    ctx: RequireContext,
) -> dict[str, str | None]:
    """Smoke route proving the module is mounted and the space guard works."""

    return {
        "module": "knowledge",
        "status": "ok",
        "space_id": str(ctx.space_id) if ctx.space_id else None,
    }


# --------------------------------------------------------------------------
# Knowledge nodes
# --------------------------------------------------------------------------
@router.get("/nodes", response_model=KnowledgeNodeListResponse)
async def list_nodes(
    request: Request,
    ctx: RequireContext,
    stage_tag: str | None = Query(default=None, max_length=32),
    subject: str | None = Query(default=None, max_length=64),
    parent_id: UUID | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> KnowledgeNodeListResponse:
    """List visible knowledge nodes with stage / subject / parent filters."""

    items, total = await _store(request).list_nodes(
        stage_tag=stage_tag,
        subject=subject,
        parent_id=parent_id,
        limit=limit,
        offset=offset,
        space_id=ctx.space_id,
    )
    return KnowledgeNodeListResponse(
        items=[KnowledgeNodeOut.model_validate(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/nodes/{node_id}", response_model=KnowledgeNodeOut)
async def get_node(
    request: Request,
    node_id: UUID,
    ctx: RequireContext,
) -> KnowledgeNodeOut:
    """Return one node visible in the request space (404 when trimmed)."""

    await _graph(request).get_node(ctx, node_id)
    record = await _store(request).get_node_record(node_id)
    return KnowledgeNodeOut.model_validate(record)


@router.post(
    "/nodes",
    response_model=KnowledgeNodeOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_node(
    request: Request,
    payload: KnowledgeNodeCreate,
    ctx: EditorContext,
) -> KnowledgeNodeOut:
    """Create a knowledge node (duplicate ``stage_tag + code`` → 409)."""

    record = await _store(request).create_node(payload.model_dump())
    return KnowledgeNodeOut.model_validate(record)


@router.patch("/nodes/{node_id}", response_model=KnowledgeNodeOut)
async def update_node(
    request: Request,
    node_id: UUID,
    payload: KnowledgeNodeUpdate,
    ctx: EditorContext,
) -> KnowledgeNodeOut:
    """Partially update a knowledge node."""

    changes = payload.model_dump(exclude_unset=True)
    record = await _store(request).update_node(node_id, changes)
    return KnowledgeNodeOut.model_validate(record)


@router.delete("/nodes/{node_id}", response_model=KnowledgeNodeDeleted)
async def delete_node(
    request: Request,
    node_id: UUID,
    ctx: EditorContext,
) -> KnowledgeNodeDeleted:
    """Delete a node together with its edges, overrides and child links."""

    await _store(request).delete_node(node_id)
    return KnowledgeNodeDeleted(deleted=True, node_id=node_id)


@router.get(
    "/nodes/{node_id}/prerequisites",
    response_model=PrerequisiteResponse,
)
async def list_prerequisites(
    request: Request,
    node_id: UUID,
    ctx: RequireContext,
    max_depth: int = Query(
        default=DEFAULT_MAX_DEPTH,
        ge=0,
        le=MAX_DEPTH_LIMIT,
    ),
) -> PrerequisiteResponse:
    """Transitive ``prerequisite`` closure (BFS, cycle-safe, depth-limited)."""

    ids = await _graph(request).prerequisite_ids(
        ctx, node_id, max_depth=max_depth
    )
    nodes = await _store(request).nodes_by_ids(ids)
    return PrerequisiteResponse(
        node_id=node_id,
        max_depth=max_depth,
        prerequisite_ids=ids,
        nodes=[KnowledgeNodeOut.model_validate(item) for item in nodes],
    )


@router.get(
    "/nodes/{node_id}/children",
    response_model=KnowledgeNodeListResponse,
)
async def list_children(
    request: Request,
    node_id: UUID,
    ctx: RequireContext,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> KnowledgeNodeListResponse:
    """List direct children of a node."""

    await _graph(request).get_node(ctx, node_id)
    items, total = await _store(request).list_nodes(
        parent_id=node_id,
        limit=limit,
        offset=offset,
        space_id=ctx.space_id,
    )
    return KnowledgeNodeListResponse(
        items=[KnowledgeNodeOut.model_validate(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


# --------------------------------------------------------------------------
# Knowledge edges
# --------------------------------------------------------------------------
@router.post(
    "/edges",
    response_model=KnowledgeEdgeOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_edge(
    request: Request,
    payload: KnowledgeEdgeCreate,
    ctx: EditorContext,
) -> KnowledgeEdgeOut:
    """Create a directed edge; self-loop 400, duplicate triple 409."""

    record = await _store(request).create_edge(payload.model_dump())
    return KnowledgeEdgeOut.model_validate(record)


@router.delete("/edges/{edge_id}", response_model=KnowledgeEdgeDeleted)
async def delete_edge(
    request: Request,
    edge_id: UUID,
    ctx: EditorContext,
) -> KnowledgeEdgeDeleted:
    """Delete one edge."""

    await _store(request).delete_edge(edge_id)
    return KnowledgeEdgeDeleted(deleted=True, edge_id=edge_id)


@router.delete("/graph/edges/{edge_id}", response_model=KnowledgeEdgeDeleted)
async def delete_graph_edge(
    request: Request,
    edge_id: UUID,
    ctx: EditorContext,
) -> KnowledgeEdgeDeleted:
    """P1-7 alias of ``DELETE /edges/{edge_id}`` (same store call, same result)."""

    await _store(request).delete_edge(edge_id)
    return KnowledgeEdgeDeleted(deleted=True, edge_id=edge_id)


@router.post("/graph/edges/{edge_id}/weight", response_model=KnowledgeEdgeOut)
async def update_edge_weight(
    request: Request,
    edge_id: UUID,
    payload: EdgeWeightUpdate,
    ctx: EditorContext,
) -> KnowledgeEdgeOut:
    """Update one prerequisite edge weight (admin / teacher / owner)."""

    record = await _store(request).update_edge_weight(edge_id, payload.weight)
    return KnowledgeEdgeOut.model_validate(record)


# --------------------------------------------------------------------------
# Graph import / stats
# --------------------------------------------------------------------------
@router.post("/graph/import", response_model=GraphImportResponse)
async def import_graph(
    request: Request,
    payload: GraphImportRequest,
    ctx: EditorContext,
) -> GraphImportResponse:
    """Idempotent import: upsert nodes by ``stage_tag + code`` in one transaction."""

    result = await _store(request).import_graph(payload.model_dump())
    return GraphImportResponse.model_validate(result)


@router.get("/graph/stats", response_model=GraphStatsResponse)
async def graph_stats(
    request: Request,
    ctx: RequireContext,
) -> GraphStatsResponse:
    """Return node / edge / capability / override counters."""

    return GraphStatsResponse.model_validate(await _store(request).stats())


# --------------------------------------------------------------------------
# Graph browsing / maintenance (P1-7) + chunk bridge (P1-8)
# --------------------------------------------------------------------------
@router.get("/graph/tree", response_model=GraphTreeResponse)
async def graph_tree(
    request: Request,
    ctx: RequireContext,
    stage_tag: str | None = Query(default=None, max_length=32),
    subject: str | None = Query(default=None, max_length=64),
    max_depth: int = Query(default=DEFAULT_TREE_DEPTH, ge=1, le=DEFAULT_TREE_DEPTH),
) -> GraphTreeResponse:
    """Nested ``parent_id`` tree (≤3 levels), stage/subject scoped, overrides applied."""

    result = await _store(request).graph_tree(
        stage_tag=stage_tag,
        subject=subject,
        space_id=ctx.space_id,
        max_depth=max_depth,
    )
    return GraphTreeResponse.model_validate(result)


@router.get("/graph/search", response_model=GraphSearchResponse)
async def graph_search(
    request: Request,
    ctx: RequireContext,
    q: str = Query(min_length=1, max_length=100),
    stage_tag: str | None = Query(default=None, max_length=32),
    subject: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> GraphSearchResponse:
    """Search knowledge nodes by name / code / description (space overrides applied)."""

    items, total = await _store(request).search_nodes(
        q=q,
        stage_tag=stage_tag,
        subject=subject,
        space_id=ctx.space_id,
        limit=limit,
        offset=offset,
    )
    return GraphSearchResponse.model_validate(
        {
            "q": q,
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
        }
    )


@router.post(
    "/graph/link-chunk",
    response_model=ChunkLinkResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_chunk(
    request: Request,
    payload: ChunkLinkRequest,
    ctx: EditorContext,
) -> ChunkLinkResponse:
    """Link a retrieval chunk to knowledge nodes (idempotent, same space only)."""

    result = await _store(request).link_chunk(
        space_id=ctx.space_id,
        chunk_id=payload.chunk_id,
        node_ids=list(payload.node_ids),
        source=payload.source,
    )
    return ChunkLinkResponse.model_validate(result)


# --------------------------------------------------------------------------
# Explicit node ↔ question mapping (A2)
# --------------------------------------------------------------------------
@router.post(
    "/nodes/{node_id}/questions",
    response_model=NodeQuestionWriteResponse,
    status_code=status.HTTP_201_CREATED,
)
async def link_node_questions(
    request: Request,
    node_id: UUID,
    payload: NodeQuestionLinkRequest,
    ctx: EditorContext,
) -> NodeQuestionWriteResponse:
    """Idempotently map textbook-node UUIDs to question UUIDs.

    Only question ids are stored; duplicates count as ``existing``, unparsable
    ids are reported in ``invalid_question_ids`` (422 if the body itself is not
    UUID-shaped), and an invisible/missing node is a 404.
    """

    if payload.space_id is not None and payload.space_id != ctx.space_id:
        raise Forbidden(
            "space_mismatch",
            "请求空间与 X-Space-Id 不一致",
            details={"space_id": str(payload.space_id)},
        )
    specs = [
        QuestionLinkSpec(
            question_id=question_id,
            locator=payload.locator,
            review_status=payload.review_status,
        )
        for question_id in payload.question_ids
    ]
    report = await _mapping(request).upsert_for_node(
        ctx, node_id, specs, space_id=ctx.space_id
    )
    if report.missing_nodes:
        raise NotFound(
            "node_not_found",
            "知识点不存在或在当前空间不可见",
            details={"node_id": str(node_id)},
        )
    return NodeQuestionWriteResponse(
        node_id=node_id,
        created=report.created,
        existing=report.existing,
        invalid_question_ids=report.invalid_question_ids,
        missing_questions=report.missing_questions,
        missing_nodes=report.missing_nodes,
        question_ids=report.stored_question_ids,
    )


@router.get(
    "/nodes/{node_id}/questions",
    response_model=NodeQuestionsResponse,
)
async def list_node_questions(
    request: Request,
    node_id: UUID,
    ctx: RequireContext,
) -> NodeQuestionsResponse:
    """List question UUIDs mapped to a node (404 when the node is invisible)."""

    await _graph(request).get_node(ctx, node_id)
    rows = await _mapping(request).links_for_node(ctx, node_id)
    return NodeQuestionsResponse(
        node_id=node_id,
        items=[
            NodeQuestionItem(
                question_id=row.question_id,
                locator=row.locator,
                review_status=row.review_status,
                source_ref=row.source_ref,
                created_at=row.created_at,
            )
            for row in rows
        ],
    )


@router.get(
    "/questions/{question_id}/nodes",
    response_model=QuestionNodesResponse,
)
async def question_nodes(
    request: Request,
    question_id: UUID,
    ctx: RequireContext,
) -> QuestionNodesResponse:
    """Reverse lookup: nodes mapped to one question (space filtered)."""

    node_ids = await _mapping(request).nodes_for_question(ctx, question_id)
    return QuestionNodesResponse(question_id=question_id, node_ids=node_ids)


# --------------------------------------------------------------------------
# Capability dimensions and links
# --------------------------------------------------------------------------
@router.get("/capabilities", response_model=CapabilityListResponse)
async def list_capabilities(
    request: Request,
    ctx: RequireContext,
    layer: CapabilityLayer | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> CapabilityListResponse:
    """List the five-layer capability dimensions."""

    items, total = await _store(request).list_capabilities(
        layer=layer, limit=limit, offset=offset
    )
    return CapabilityListResponse(
        items=[CapabilityOut.model_validate(item) for item in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/capabilities",
    response_model=CapabilityOut,
    status_code=status.HTTP_201_CREATED,
)
async def create_capability(
    request: Request,
    payload: CapabilityCreate,
    ctx: EditorContext,
) -> CapabilityOut:
    """Create one capability dimension (duplicate code → 409)."""

    record = await _store(request).create_capability(payload.model_dump())
    return CapabilityOut.model_validate(record)


@router.post(
    "/capabilities/links",
    response_model=CapabilityLinkOut,
    status_code=status.HTTP_201_CREATED,
)
async def link_capability(
    request: Request,
    payload: CapabilityLinkCreate,
    ctx: EditorContext,
) -> CapabilityLinkOut:
    """Link a question to a capability (duplicate pair → 409)."""

    record = await _store(request).link_capability(payload.model_dump())
    return CapabilityLinkOut.model_validate(record)


@router.delete(
    "/capabilities/links/{link_id}",
    response_model=CapabilityLinkDeleted,
)
async def unlink_capability(
    request: Request,
    link_id: UUID,
    ctx: EditorContext,
) -> CapabilityLinkDeleted:
    """Remove one question ↔ capability link."""

    await _store(request).unlink_capability(link_id)
    return CapabilityLinkDeleted(deleted=True, link_id=link_id)


@router.get(
    "/questions/{question_id}/capabilities",
    response_model=QuestionCapabilitiesResponse,
)
async def question_capabilities(
    request: Request,
    question_id: UUID,
    ctx: RequireContext,
) -> QuestionCapabilitiesResponse:
    """List capability dimensions linked to one question."""

    items = await _store(request).capabilities_for_question(question_id)
    return QuestionCapabilitiesResponse.model_validate(
        {"question_id": question_id, "items": items}
    )