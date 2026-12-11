"""SQL implementations of the knowledge graph contract and persistence helpers.

Two objects live here:

* :class:`SqlKnowledgeGraphService` implements the public
  :class:`~app.modules.knowledge.contracts.KnowledgeGraphService` contract that
  other modules resolve from ``ModuleContext``. It is strictly read-only and
  applies ``space_graph_overrides`` before answering.
* :class:`SqlKnowledgeStore` holds the read/write helpers used by this module's
  HTTP layer (CRUD, graph import, capability links, stats). It is registered as
  a concrete service as well so routes share a single instance.

The authoritative "is the prerequisite satisfied?" decision stays in
``SchedulerKernel.prereq_gap()`` (6.2.2); this module only owns edges.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Sequence
from uuid import UUID, uuid4

from sqlalchemy import Uuid, and_, column, delete, func, or_, select, table, update
from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, Forbidden, NotFound, ValidationFailed
from app.modules.knowledge.contracts import KnowledgeGraphService, KnowledgeNodeInfo
from app.modules.knowledge.models import (
    CAPABILITY_LAYERS,
    RELATION_TYPES,
    CapabilityDimension,
    KnowledgeChunkLink,
    KnowledgeEdge,
    KnowledgeNode,
    KnowledgeNodeQuestion,
    QuestionCapabilityLink,
    SpaceGraphOverride,
)

logger = logging.getLogger(__name__)

DEFAULT_MAX_DEPTH = 3
MAX_DEPTH_LIMIT = 10
MAX_PAGE = 200

# P1-7 graph browser: tree depth is capped at three levels (project book 3.4).
DEFAULT_TREE_DEPTH = 3
MAX_TREE_DEPTH = 3
MAX_TREE_NODES = 2000

# P1-8 chunk ↔ graph bridge. ``ingestion`` owns ``knowledge_chunks``; this
# module only reads ``(id, space_id)`` to prove the chunk belongs to the request
# space. Using a lightweight table clause (not a mapped class, not an import of
# ``ingestion.models``) keeps the module boundary intact.
_CHUNK_TABLE = table(
    "knowledge_chunks",
    column("id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
)
#: Sentinel: the ingestion table is unavailable, so ownership cannot be proven.
_UNVERIFIABLE = object()

PREREQUISITE = "prerequisite"
OVERRIDE_ADD = "add"
OVERRIDE_REMOVE = "remove"

_CUSTOM_PREREQS_KEY = "custom_prereqs"
# Imported nodes of a new ``graph_version`` record which other versions of the
# same ``(stage_tag, code)`` already exist, so the history is walkable from the
# current row alone (the old rows are kept, this is the signpost).
_PREVIOUS_VERSIONS_KEY = "previous_graph_versions"


def clamp_page(limit: int, offset: int) -> tuple[int, int]:
    """Clamp pagination to the module's public bounds."""

    return max(1, min(int(limit), MAX_PAGE)), max(0, int(offset))


def as_uuid(value: Any) -> UUID | None:
    """Best-effort UUID coercion for JSONB payloads."""

    if isinstance(value, UUID):
        return value
    if isinstance(value, str):
        try:
            return UUID(value)
        except (ValueError, TypeError, AttributeError):
            return None
    return None


@dataclass(frozen=True, slots=True)
class _Override:
    """Effective space override for one node.

    ``remove`` hides a node unless an ``add`` override also targets it; an
    explicit ``add`` cancels the removal (documented precedence, deterministic
    regardless of row timestamps).
    """

    removed: bool = False
    added: bool = False
    custom_prereqs: tuple[UUID, ...] = ()

    @property
    def hidden(self) -> bool:
        return self.removed and not self.added


def _node_dict(row: KnowledgeNode) -> dict[str, Any]:
    return {
        "id": row.id,
        "stage_tag": row.stage_tag,
        "subject": row.subject,
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "parent_id": row.parent_id,
        "source_ref": row.source_ref,
        "license_ref": row.license_ref,
        "graph_version": row.graph_version,
        "ordinal": row.ordinal,
        "metadata": dict(row.meta or {}),
        "schema_version": row.schema_version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _edge_dict(row: KnowledgeEdge) -> dict[str, Any]:
    return {
        "id": row.id,
        "from_node_id": row.from_node_id,
        "to_node_id": row.to_node_id,
        "relation_type": row.relation_type,
        "weight": row.weight,
        "source_ref": row.source_ref,
        "graph_version": row.graph_version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _capability_dict(row: CapabilityDimension) -> dict[str, Any]:
    return {
        "id": row.id,
        "code": row.code,
        "name": row.name,
        "layer": row.layer,
        "parent_id": row.parent_id,
        "description": row.description,
        "ordinal": row.ordinal,
        "schema_version": row.schema_version,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _link_dict(row: QuestionCapabilityLink) -> dict[str, Any]:
    return {
        "id": row.id,
        "question_id": row.question_id,
        "capability_id": row.capability_id,
        "weight": row.weight,
        "source": row.source,
        "created_at": row.created_at,
        "updated_at": row.updated_at,
    }


def _chunk_link_dict(row: KnowledgeChunkLink) -> dict[str, Any]:
    return {
        "id": row.id,
        "chunk_id": row.chunk_id,
        "node_id": row.node_id,
        "space_id": row.space_id,
        "source": row.source,
        "created_at": row.created_at,
    }


def _tree_node(row: KnowledgeNode) -> dict[str, Any]:
    """Mutable tree payload; ``children`` is filled by the caller."""

    return {
        "id": row.id,
        "stage_tag": row.stage_tag,
        "subject": row.subject,
        "code": row.code,
        "name": row.name,
        "description": row.description,
        "parent_id": row.parent_id,
        "ordinal": row.ordinal,
        "metadata": dict(row.meta or {}),
        "depth": 1,
        "children": [],
    }


# ---------------------------------------------------------------------------
# Single graph write core
#
# Both import entry points call :func:`write_graph` and nothing else:
#
# * ``SqlKnowledgeStore.import_graph`` (the HTTP ``POST /graph/import`` route)
#   converts its JSON payload to specs;
# * ``app.modules.knowledge.importers.taxonomy.import_taxonomy`` (the CLI)
#   converts its parsed ``PreparedGraph`` to the same specs.
#
# Keeping one implementation is what stops the two paths from drifting on
# validation, idempotency and ``graph_version`` semantics.
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class GraphNodeSpec:
    """One node to write, independent of the input format."""

    stage_tag: str
    code: str
    name: str
    subject: str
    description: str | None = None
    parent_code: str | None = None
    ordinal: int | None = None
    metadata: Mapping[str, Any] | None = None
    source_ref: str | None = None
    license_ref: str | None = None
    graph_version: str | None = None

    @property
    def key(self) -> tuple[str, str, str | None]:
        """Natural key: ``graph_version`` is part of it (history is kept)."""

        return (self.stage_tag, self.code, self.graph_version)


@dataclass(frozen=True, slots=True)
class GraphEdgeSpec:
    """One directed edge to write, independent of the input format."""

    from_code: str
    to_code: str
    from_stage_tag: str | None = None
    to_stage_tag: str | None = None
    relation_type: str = PREREQUISITE
    weight: float = 1.0
    source_ref: str | None = None
    graph_version: str | None = None


@dataclass(slots=True)
class GraphWriteResult:
    """Counters and warnings returned by :func:`write_graph`."""

    nodes_created: int = 0
    nodes_updated: int = 0
    edges_created: int = 0
    edges_updated: int = 0
    edges_skipped: int = 0
    warnings: list[dict[str, Any]] = field(default_factory=list)
    nodes_total: int = 0
    edges_total: int = 0


_NodeKey = tuple[str, str, str | None]
_EdgeKey = tuple[UUID, UUID, str, str | None]

_PARENT_WARNING_LIMIT = 10

#: Parent rows are resolved with ``WHERE code IN (...)`` batches instead of one
#: ``session.get`` per imported node (100-node taxonomy: 99 SELECTs → 1).
_PARENT_LOOKUP_BATCH = 500


def _version_equals(column: Any, version: str | None) -> Any:
    """NULL-safe ``graph_version`` predicate (NULL means "unversioned")."""

    return column.is_(None) if version is None else column == version


def _chunks(items: Sequence[Any], size: int) -> list[Sequence[Any]]:
    if size <= 0:
        return [items] if items else []
    return [items[start : start + size] for start in range(0, len(items), size)]


async def _lookup_nodes(
    session: AsyncSession,
    keys: Iterable[_NodeKey],
) -> dict[_NodeKey, KnowledgeNode]:
    wanted = set(keys)
    if not wanted:
        return {}
    stages = {stage for stage, _code, _version in wanted}
    codes = {code for _stage, code, _version in wanted}
    versions = {version for _stage, _code, version in wanted if version is not None}
    statement = select(KnowledgeNode).where(
        KnowledgeNode.scope == "public",
        KnowledgeNode.stage_tag.in_(stages),
        KnowledgeNode.code.in_(codes),
    )
    if versions:
        statement = statement.where(
            or_(
                KnowledgeNode.graph_version.is_(None),
                KnowledgeNode.graph_version.in_(versions),
            )
        )
    else:
        statement = statement.where(KnowledgeNode.graph_version.is_(None))
    rows = (await session.scalars(statement)).all()
    return {
        (row.stage_tag, row.code, row.graph_version): row
        for row in rows
        if (row.stage_tag, row.code, row.graph_version) in wanted
    }


async def _lookup_nodes_by_code(
    session: AsyncSession,
    code: str,
    graph_version: str | None,
) -> list[KnowledgeNode]:
    rows = await session.scalars(
        select(KnowledgeNode).where(
            KnowledgeNode.scope == "public",
            KnowledgeNode.code == code,
            _version_equals(KnowledgeNode.graph_version, graph_version),
        )
    )
    return list(rows.all())


async def _nodes_by_ids(
    session: AsyncSession,
    node_ids: Iterable[UUID],
) -> dict[UUID, KnowledgeNode]:
    """Load nodes by primary key in ``IN (...)`` batches (never per row)."""

    wanted = list(dict.fromkeys(node_ids))
    rows: dict[UUID, KnowledgeNode] = {}
    for chunk in _chunks(wanted, _PARENT_LOOKUP_BATCH):
        found = (
            await session.scalars(
                select(KnowledgeNode).where(KnowledgeNode.id.in_(chunk))
            )
        ).all()
        rows.update({row.id: row for row in found})
    return rows


async def _other_versions(
    session: AsyncSession,
    specs: Sequence[GraphNodeSpec],
) -> dict[tuple[str, str], list[str]]:
    """Versions already stored for the same ``(stage_tag, code)``.

    A row is only created for a *new* ``graph_version``; the versions that came
    before it (and any version imported later) are recorded in
    ``metadata.previous_graph_versions`` so the old generation stays discoverable
    even when the operator no longer has the import log. Unversioned rows are
    ignored: ``NULL`` is "no version", not a generation.
    """

    wanted: dict[tuple[str, str], set[str]] = {}
    for spec in specs:
        if spec.graph_version is None:
            continue
        wanted.setdefault((spec.stage_tag, spec.code), set()).add(spec.graph_version)
    if not wanted:
        return {}
    stages = {stage for stage, _code in wanted}
    codes = {code for _stage, code in wanted}
    rows = (
        await session.execute(
            select(
                KnowledgeNode.stage_tag,
                KnowledgeNode.code,
                KnowledgeNode.graph_version,
            ).where(
                KnowledgeNode.scope == "public",
                KnowledgeNode.stage_tag.in_(stages),
                KnowledgeNode.code.in_(codes),
                KnowledgeNode.graph_version.is_not(None),
            )
        )
    ).all()
    found: dict[tuple[str, str], list[str]] = {}
    for stage, code, version in rows:
        key = (stage, code)
        current = wanted.get(key)
        if current is None or version is None or version in current:
            continue
        bucket = found.setdefault(key, [])
        if version not in bucket:
            bucket.append(str(version))
    for bucket in found.values():
        bucket.sort()
    return found


async def _resolve_node_id(
    session: AsyncSession,
    id_map: dict[_NodeKey, UUID],
    *,
    code: str,
    stage_tag: str | None,
    graph_version: str | None,
    unknown_error: str,
    role: str,
) -> UUID:
    """Resolve one edge endpoint to a node id of exactly ``graph_version``."""

    if stage_tag:
        key = (stage_tag, code, graph_version)
        if key in id_map:
            return id_map[key]
        found = (await _lookup_nodes(session, {key})).get(key)
        if found is not None:
            id_map[key] = found.id
            return found.id
        raise ValidationFailed(
            code=unknown_error,
            message=f"边引用了不存在的知识点 code：{code}",
            details={
                "code": code,
                "stage_tag": stage_tag,
                "graph_version": graph_version,
                "endpoint": role,
            },
        )
    # Legacy payloads may omit the stage on edges: resolve by code, but only
    # within the requested graph version, and refuse ambiguous matches.
    candidates = [
        node_id
        for key, node_id in id_map.items()
        if key[1] == code and key[2] == graph_version
    ]
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        raise ValidationFailed(
            code="ambiguous_code",
            message=f"知识点 code 跨学段重复，需要指定学段：{code}",
            details={"code": code, "graph_version": graph_version},
        )
    rows = await _lookup_nodes_by_code(session, code, graph_version)
    if not rows:
        raise ValidationFailed(
            code=unknown_error,
            message=f"边引用了不存在的知识点 code：{code}",
            details={
                "code": code,
                "graph_version": graph_version,
                "endpoint": role,
            },
        )
    if len(rows) > 1:
        raise ValidationFailed(
            code="ambiguous_code",
            message=f"知识点 code 跨学段重复，需要指定学段：{code}",
            details={"code": code, "graph_version": graph_version},
        )
    row = rows[0]
    id_map[(row.stage_tag, code, graph_version)] = row.id
    return row.id


def _edge_key(row: KnowledgeEdge) -> _EdgeKey:
    return (row.from_node_id, row.to_node_id, row.relation_type, row.graph_version)


async def _lookup_edges(
    session: AsyncSession,
    keys: set[_EdgeKey],
) -> dict[_EdgeKey, KnowledgeEdge]:
    if not keys:
        return {}
    from_ids = {key[0] for key in keys}
    to_ids = {key[1] for key in keys}
    relations = {key[2] for key in keys}
    versions = {key[3] for key in keys if key[3] is not None}
    statement = select(KnowledgeEdge).where(
        KnowledgeEdge.from_node_id.in_(from_ids),
        KnowledgeEdge.to_node_id.in_(to_ids),
        KnowledgeEdge.relation_type.in_(relations),
    )
    if versions:
        statement = statement.where(
            or_(
                KnowledgeEdge.graph_version.is_(None),
                KnowledgeEdge.graph_version.in_(versions),
            )
        )
    else:
        statement = statement.where(KnowledgeEdge.graph_version.is_(None))
    rows = (await session.scalars(statement)).all()
    return {key: row for row in rows if (key := _edge_key(row)) in keys}


async def _write_node_chunk(
    session: AsyncSession,
    chunk: Sequence[GraphNodeSpec],
    result: GraphWriteResult,
    id_map: dict[_NodeKey, UUID],
) -> None:
    existing = await _lookup_nodes(session, (spec.key for spec in chunk))
    # Only rows that do not exist yet need the "where did this generation come
    # from" lookup; it costs one query per chunk, never per node.
    previous_versions = await _other_versions(
        session, [spec for spec in chunk if spec.key not in existing]
    )
    for spec in chunk:
        row = existing.get(spec.key)
        if row is None:
            if not spec.name or not spec.subject:
                raise ValidationFailed(
                    code="invalid_import_node",
                    message="新建导入节点必须包含 subject 与 name",
                    details={"code": spec.code, "stage_tag": spec.stage_tag},
                )
            metadata = dict(spec.metadata or {})
            previous = previous_versions.get((spec.stage_tag, spec.code))
            if previous:
                metadata.setdefault(_PREVIOUS_VERSIONS_KEY, list(previous))
            row = KnowledgeNode(
                stage_tag=spec.stage_tag,
                subject=spec.subject,
                code=spec.code,
                name=spec.name,
                description=spec.description,
                scope="public",
                ordinal=0 if spec.ordinal is None else int(spec.ordinal),
                source_ref=spec.source_ref,
                license_ref=spec.license_ref,
                graph_version=spec.graph_version,
                meta=metadata,
            )
            session.add(row)
            # Keep the row visible to a second spec with the same key in this
            # chunk (duplicate records must not create duplicate rows).
            existing[spec.key] = row
            result.nodes_created += 1
        else:
            if spec.name:
                row.name = spec.name
            if spec.subject:
                row.subject = spec.subject
            if spec.description is not None:
                row.description = spec.description
            if spec.ordinal is not None:
                row.ordinal = int(spec.ordinal)
            row.source_ref = spec.source_ref or row.source_ref
            row.license_ref = spec.license_ref or row.license_ref
            row.graph_version = spec.graph_version
            if spec.metadata is not None:
                metadata = dict(spec.metadata)
                # Re-importing the same version must not erase the history
                # signpost written when this row was created.
                stored = row.meta if isinstance(row.meta, dict) else {}
                kept = stored.get(_PREVIOUS_VERSIONS_KEY)
                if kept and _PREVIOUS_VERSIONS_KEY not in metadata:
                    metadata[_PREVIOUS_VERSIONS_KEY] = list(kept)
                row.meta = metadata
            result.nodes_updated += 1
    await session.flush()
    for spec in chunk:
        row = existing.get(spec.key)
        if row is not None:
            id_map[spec.key] = row.id


async def _apply_parents(
    session: AsyncSession,
    nodes: Sequence[GraphNodeSpec],
    id_map: dict[_NodeKey, UUID],
    result: GraphWriteResult,
    *,
    strict: bool,
) -> None:
    """Link ``parent_code`` inside the *same* graph version.

    Default behaviour is a warning plus a NULL parent (CLI semantics); HTTP
    imports keep the historical strict behaviour by passing ``strict=True`` and
    raising ``parent_missing`` instead.

    Both sides of the parent link are resolved in batches: one
    ``WHERE code IN (...)`` per 500 unresolved parents (they may be history rows
    of the same version) and one ``WHERE id IN (...)`` per 500 children. The
    previous loop issued one SELECT per node, so a 100-deep parent chain cost
    ~99 queries; ordering, cycle safety and the missing-parent warning are
    unchanged because every child is still linked to its own version's row.
    """

    # 1. Parents that were not part of this node batch (history rows of the same
    #    graph_version) are fetched once per 500 keys, not once per node.
    unresolved: dict[_NodeKey, None] = {}
    for spec in nodes:
        if not spec.parent_code or spec.key not in id_map:
            continue
        parent_key = (spec.stage_tag, spec.parent_code, spec.graph_version)
        if parent_key not in id_map:
            unresolved[parent_key] = None
    for batch in _chunks(list(unresolved), _PARENT_LOOKUP_BATCH):
        for key, row in (await _lookup_nodes(session, batch)).items():
            id_map.setdefault(key, row.id)

    # 2. Build the (child, parent) pairs; unknown parents are reported in the
    #    same node order as before.
    missing: list[dict[str, Any]] = []
    links: list[tuple[UUID, UUID]] = []
    for spec in nodes:
        if not spec.parent_code:
            continue
        child_id = id_map.get(spec.key)
        if child_id is None:
            continue
        parent_key = (spec.stage_tag, spec.parent_code, spec.graph_version)
        parent_id = id_map.get(parent_key)
        if parent_id is None:
            missing.append(
                {
                    "code": spec.code,
                    "parent": spec.parent_code,
                    "stage_tag": spec.stage_tag,
                    "graph_version": spec.graph_version,
                }
            )
            continue
        if parent_id == child_id:
            continue
        links.append((child_id, parent_id))

    if links:
        children = await _nodes_by_ids(session, (child_id for child_id, _ in links))
        for child_id, parent_id in links:
            child = children.get(child_id)
            if child is not None and child.parent_id != parent_id:
                child.parent_id = parent_id
    if missing:
        if strict:
            shown = ", ".join(
                f"{item['stage_tag']}:{item['code']}->{item['parent']}"
                for item in missing[:10]
            )
            raise ValidationFailed(
                code="parent_missing",
                message=f"节点引用了不存在的 parent（{len(missing)} 个）：{shown}",
                details={"missing": missing},
            )
        for item in missing[:_PARENT_WARNING_LIMIT]:
            version = item["graph_version"] or "未指定"
            result.warnings.append(
                {
                    "code": "parent_missing",
                    "message": (
                        f"节点 {item['code']} 的 parent {item['parent']} "
                        f"在版本 {version} 中既不在文件里也不在数据库中，"
                        "parent_id 留空"
                    ),
                    "detail": {
                        "code": item["code"],
                        "parent": item["parent"],
                        "graph_version": item["graph_version"],
                    },
                }
            )
    await session.flush()


async def _write_edge_chunk(
    session: AsyncSession,
    chunk: Sequence[GraphEdgeSpec],
    id_map: dict[_NodeKey, UUID],
    result: GraphWriteResult,
    *,
    unknown_code_error: str,
) -> None:
    resolved: list[tuple[GraphEdgeSpec, UUID, UUID, str, str | None]] = []
    for spec in chunk:
        relation_type = spec.relation_type or PREREQUISITE
        if relation_type not in RELATION_TYPES:
            raise ValidationFailed(
                code="invalid_relation_type",
                message=f"不支持的边类型：{relation_type}",
                details={"relation_type": relation_type},
            )
        from_node_id = await _resolve_node_id(
            session,
            id_map,
            code=spec.from_code,
            stage_tag=spec.from_stage_tag,
            graph_version=spec.graph_version,
            unknown_error=unknown_code_error,
            role="from",
        )
        to_node_id = await _resolve_node_id(
            session,
            id_map,
            code=spec.to_code,
            stage_tag=spec.to_stage_tag,
            graph_version=spec.graph_version,
            unknown_error=unknown_code_error,
            role="to",
        )
        if from_node_id == to_node_id:
            raise ValidationFailed(
                code="self_loop",
                message="导入的先修边不能指向自身",
                status_code=400,
                details={"code": spec.from_code},
            )
        resolved.append(
            (spec, from_node_id, to_node_id, relation_type, spec.graph_version)
        )

    existing = await _lookup_edges(
        session,
        {(from_id, to_id, relation, version) for _s, from_id, to_id, relation, version in resolved},
    )
    seen: set[_EdgeKey] = set()
    for spec, from_node_id, to_node_id, relation_type, graph_version in resolved:
        key = (from_node_id, to_node_id, relation_type, graph_version)
        if key in seen:
            result.edges_skipped += 1
            continue
        seen.add(key)
        row = existing.get(key)
        if row is None:
            session.add(
                KnowledgeEdge(
                    from_node_id=from_node_id,
                    to_node_id=to_node_id,
                    relation_type=relation_type,
                    weight=float(spec.weight),
                    source_ref=spec.source_ref,
                    graph_version=graph_version,
                )
            )
            result.edges_created += 1
            continue
        # Same version + same triple: an upstream weight/source correction is
        # applied instead of being silently skipped.
        changed = False
        if float(row.weight) != float(spec.weight):
            row.weight = float(spec.weight)
            changed = True
        if spec.source_ref and spec.source_ref != row.source_ref:
            row.source_ref = spec.source_ref
            changed = True
        if row.graph_version != graph_version:
            row.graph_version = graph_version
            changed = True
        result.edges_updated += int(changed)
        result.edges_skipped += int(not changed)
    await session.flush()


async def _apply_parents_and_edges(
    session: AsyncSession,
    nodes: Sequence[GraphNodeSpec],
    edges: Sequence[GraphEdgeSpec],
    result: GraphWriteResult,
    id_map: dict[_NodeKey, UUID],
    *,
    chunk_size: int,
    strict_parents: bool,
    unknown_code_error: str,
    on_progress: Callable[[str], None] | None,
) -> None:
    await _apply_parents(session, nodes, id_map, result, strict=strict_parents)
    chunk_total = len(edges)
    done = 0
    for chunk in _chunks(list(edges), chunk_size):
        await _write_edge_chunk(
            session, chunk, id_map, result, unknown_code_error=unknown_code_error
        )
        done += len(chunk)
        if on_progress:
            on_progress(
                f"edges {done}/{chunk_total} "
                f"(created={result.edges_created}, "
                f"updated={result.edges_updated}, "
                f"skipped={result.edges_skipped})"
            )


async def _graph_totals(session: AsyncSession) -> tuple[int, int]:
    nodes_total = await session.scalar(
        select(func.count()).select_from(KnowledgeNode)
    )
    edges_total = await session.scalar(
        select(func.count()).select_from(KnowledgeEdge)
    )
    return int(nodes_total or 0), int(edges_total or 0)


async def write_graph(
    db: Database,
    nodes: Sequence[GraphNodeSpec] = (),
    edges: Sequence[GraphEdgeSpec] = (),
    *,
    chunk_size: int = 500,
    atomic: bool = True,
    strict_parents: bool = False,
    dry_run: bool = False,
    unknown_code_error: str = "unknown_code",
    on_progress: Callable[[str], None] | None = None,
) -> GraphWriteResult:
    """The only write path for ``knowledge_nodes`` / ``knowledge_edges``.

    Semantics:

    * the natural node key is ``(stage_tag, code, graph_version)``: importing a
      new ``graph_version`` creates the new version's rows and leaves the old
      ones in place (history), so nodes and edges of a version always carry the
      same ``graph_version`` and an old graph stays readable;
    * within one version, re-importing is idempotent: nodes are updated, edges
      are inserted/updated by ``(from, to, relation, graph_version)`` and a new
      ``weight``/``source_ref`` overwrites the stored value (``edges_updated``);
    * unknown edge endpoints always abort (``unknown_code_error`` selects the
      public code); a missing ``parent_code`` is a warning unless
      ``strict_parents=True`` (HTTP keeps strict behaviour);
    * ``dry_run`` runs the exact same algorithm inside one transaction and rolls
      it back, so preview counters cannot drift from the real import.
    """

    node_specs = list(nodes)
    edge_specs = list(edges)
    size = max(1, int(chunk_size))
    result = GraphWriteResult()
    id_map: dict[_NodeKey, UUID] = {}
    node_chunks = _chunks(node_specs, size)

    def _node_progress(done: int) -> None:
        if on_progress:
            on_progress(
                f"nodes {done}/{len(node_specs)} "
                f"(created={result.nodes_created}, "
                f"updated={result.nodes_updated})"
            )

    if atomic or dry_run:
        async with db.session() as session:
            done = 0
            for chunk in node_chunks:
                await _write_node_chunk(session, chunk, result, id_map)
                done += len(chunk)
                _node_progress(done)
            await _apply_parents_and_edges(
                session,
                node_specs,
                edge_specs,
                result,
                id_map,
                chunk_size=size,
                strict_parents=strict_parents,
                unknown_code_error=unknown_code_error,
                on_progress=on_progress,
            )
            result.nodes_total, result.edges_total = await _graph_totals(session)
            if dry_run:
                # Same work, zero committed writes.
                await session.rollback()
        return result

    # Opt-in weaker mode: one committed transaction per chunk. A failure leaves
    # the chunks before it in place (the CLI documents this explicitly).
    done = 0
    for chunk in node_chunks:
        async with db.session() as session:
            await _write_node_chunk(session, chunk, result, id_map)
        done += len(chunk)
        _node_progress(done)
    async with db.session() as session:
        await _apply_parents(session, node_specs, id_map, result, strict=strict_parents)
    done = 0
    for chunk in _chunks(edge_specs, size):
        async with db.session() as session:
            await _write_edge_chunk(
                session, chunk, id_map, result, unknown_code_error=unknown_code_error
            )
        done += len(chunk)
        if on_progress:
            on_progress(
                f"edges {done}/{len(edge_specs)} "
                f"(created={result.edges_created}, "
                f"updated={result.edges_updated}, "
                f"skipped={result.edges_skipped}) committed"
            )
    async with db.session() as session:
        result.nodes_total, result.edges_total = await _graph_totals(session)
    return result


class SqlKnowledgeGraphService(KnowledgeGraphService):
    """Read-only graph facade with space trimming (8.4 / 2396-2454)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ---------------------------------------------------------------- helpers
    def _visibility_clause(self, space_id: UUID | None) -> Any:
        """SQL predicate matching nodes visible in ``space_id``."""

        if space_id is None:
            return None
        removed = select(SpaceGraphOverride.node_id).where(
            SpaceGraphOverride.space_id == space_id,
            SpaceGraphOverride.override_type == OVERRIDE_REMOVE,
        )
        added = select(SpaceGraphOverride.node_id).where(
            SpaceGraphOverride.space_id == space_id,
            SpaceGraphOverride.override_type == OVERRIDE_ADD,
        )
        # Course nodes are private to their own space; public concepts stay
        # globally visible. Without this a course node of another space would
        # leak into stage listings and prerequisite walks.
        scope_clause = or_(
            KnowledgeNode.scope == "public",
            KnowledgeNode.space_id == space_id,
        )
        return and_(
            scope_clause,
            ~and_(KnowledgeNode.id.in_(removed), KnowledgeNode.id.not_in(added)),
        )

    async def _overrides(
        self,
        session: AsyncSession,
        space_id: UUID | None,
        node_ids: Iterable[UUID],
    ) -> dict[UUID, _Override]:
        ids = tuple(dict.fromkeys(node_ids))
        if space_id is None or not ids:
            return {}
        rows = (
            await session.scalars(
                select(SpaceGraphOverride).where(
                    SpaceGraphOverride.space_id == space_id,
                    SpaceGraphOverride.node_id.in_(ids),
                )
            )
        ).all()
        removed: set[UUID] = set()
        added: set[UUID] = set()
        custom: dict[UUID, list[UUID]] = {}
        for row in rows:
            if row.override_type == OVERRIDE_REMOVE:
                removed.add(row.node_id)
            elif row.override_type == OVERRIDE_ADD:
                added.add(row.node_id)
                payload = row.payload or {}
                values = payload.get(_CUSTOM_PREREQS_KEY) or ()
                bucket = custom.setdefault(row.node_id, [])
                for value in values:
                    parsed = as_uuid(value)
                    if parsed is not None and parsed not in bucket:
                        bucket.append(parsed)
        return {
            node_id: _Override(
                removed=node_id in removed,
                added=node_id in added,
                custom_prereqs=tuple(custom.get(node_id, ())),
            )
            for node_id in ids
        }

    async def _visible_ids(
        self,
        session: AsyncSession,
        space_id: UUID | None,
        node_ids: Iterable[UUID],
    ) -> set[UUID]:
        ids = tuple(dict.fromkeys(node_ids))
        if not ids:
            return set()
        statement = select(KnowledgeNode.id).where(KnowledgeNode.id.in_(ids))
        clause = self._visibility_clause(space_id)
        if clause is not None:
            statement = statement.where(clause)
        return set((await session.scalars(statement)).all())

    async def _ordered_ids(
        self,
        session: AsyncSession,
        node_ids: Iterable[UUID],
    ) -> list[UUID]:
        ids = tuple(dict.fromkeys(node_ids))
        if not ids:
            return []
        rows = (
            await session.execute(
                select(
                    KnowledgeNode.id,
                    KnowledgeNode.ordinal,
                    KnowledgeNode.code,
                )
                .where(KnowledgeNode.id.in_(ids))
                .order_by(
                    KnowledgeNode.ordinal,
                    KnowledgeNode.code,
                    KnowledgeNode.id,
                )
            )
        ).all()
        return [row[0] for row in rows]

    async def _latest_graph_version(
        self,
        session: AsyncSession,
        stage_tag: str,
        subject: str | None = None,
    ) -> str | None:
        """Newest imported ``graph_version`` of one stage (``None`` = legacy).

        "Newest" is the last written row (``updated_at``) with a
        lexicographic ``graph_version`` tie-break, so a re-import of the same
        version and two imports inside one SQLite second stay deterministic.
        """

        statement = select(KnowledgeNode.graph_version).where(
            KnowledgeNode.scope == "public",
            KnowledgeNode.stage_tag == stage_tag,
            KnowledgeNode.graph_version.is_not(None),
        )
        if subject:
            statement = statement.where(KnowledgeNode.subject == subject)
        statement = statement.order_by(
            KnowledgeNode.updated_at.desc(),
            KnowledgeNode.graph_version.desc(),
        ).limit(1)
        return await session.scalar(statement)

    # ------------------------------------------------------------- contract
    async def get_node(
        self,
        ctx: RequestContext,
        node_id: UUID,
    ) -> KnowledgeNodeInfo:
        async with self._db.session() as session:
            row = await session.get(KnowledgeNode, node_id)
            if row is None:
                raise NotFound(
                    code="knowledge_node_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"node_id": str(node_id)},
                )
            visible = await self._visible_ids(session, ctx.space_id, {node_id})
            if node_id not in visible:
                raise NotFound(
                    code="knowledge_node_hidden",
                    message=f"知识点在当前空间不可见：{node_id}",
                    details={"node_id": str(node_id), "space_id": str(ctx.space_id)},
                )
            return KnowledgeNodeInfo(
                node_id=row.id,
                stage_tag=row.stage_tag,
                subject=row.subject,
                code=row.code,
                name=row.name,
                parent_id=row.parent_id,
                scope=row.scope,
                space_id=row.space_id,
                topic_id=row.topic_id,
            )

    async def prerequisite_ids(
        self,
        ctx: RequestContext,
        node_id: UUID,
        *,
        max_depth: int = DEFAULT_MAX_DEPTH,
        graph_version: str | None = None,
    ) -> list[UUID]:
        try:
            depth = int(max_depth)
        except (TypeError, ValueError) as exc:
            raise ValidationFailed(
                code="invalid_max_depth",
                message="max_depth 必须是整数",
            ) from exc
        if depth < 0:
            raise ValidationFailed(
                code="invalid_max_depth",
                message="max_depth 不能为负数",
            )
        depth = min(depth, MAX_DEPTH_LIMIT)

        async with self._db.session() as session:
            row = await session.get(KnowledgeNode, node_id)
            if row is None:
                raise NotFound(
                    code="knowledge_node_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"node_id": str(node_id)},
                )
            if node_id not in await self._visible_ids(
                session, ctx.space_id, {node_id}
            ):
                raise NotFound(
                    code="knowledge_node_hidden",
                    message=f"知识点在当前空间不可见：{node_id}",
                    details={"node_id": str(node_id)},
                )
            if depth == 0:
                return []

            start_id = node_id
            version = graph_version
            if version is None:
                # Omitted: walk the newest graph of this stage/subject, the same
                # generation ``node_ids_for_stage`` returns, so planning and
                # tutoring stay on the current graph right after a re-import.
                # A code that the newest version does not carry falls back to
                # the node's own version instead of failing the caller.
                latest = await self._latest_graph_version(
                    session, row.stage_tag, row.subject
                )
                version = (
                    latest
                    if latest is not None and latest != row.graph_version
                    else row.graph_version
                )
            if version != row.graph_version:
                # The caller holds an id of another version: walk the same
                # (stage_tag, code) in the requested version instead.
                start_id = await session.scalar(
                    select(KnowledgeNode.id).where(
                        KnowledgeNode.scope == "public",
                        KnowledgeNode.stage_tag == row.stage_tag,
                        KnowledgeNode.code == row.code,
                        KnowledgeNode.graph_version == version,
                    )
                )
                if start_id is None:
                    if graph_version is None:
                        # Implicit "latest": degrade to the node's own graph.
                        version = row.graph_version
                        start_id = node_id
                    else:
                        raise NotFound(
                            code="knowledge_graph_version_not_found",
                            message=(
                                f"知识点 {row.code} 在版本 {graph_version} 中不存在"
                            ),
                            details={
                                "code": row.code,
                                "stage_tag": row.stage_tag,
                                "graph_version": graph_version,
                            },
                        )
                elif start_id != node_id and start_id not in await self._visible_ids(
                    session, ctx.space_id, {start_id}
                ):
                    raise NotFound(
                        code="knowledge_node_hidden",
                        message=f"知识点在当前空间不可见：{start_id}",
                        details={"node_id": str(start_id)},
                    )
            version_clause = _version_equals(
                KnowledgeEdge.graph_version, version
            )

            ordered: list[UUID] = []
            visited: set[UUID] = {start_id}
            frontier: list[UUID] = [start_id]
            for _ in range(depth):
                if not frontier:
                    break
                pairs = (
                    await session.execute(
                        select(
                            KnowledgeEdge.from_node_id,
                            KnowledgeEdge.to_node_id,
                        ).where(
                            KnowledgeEdge.to_node_id.in_(tuple(frontier)),
                            KnowledgeEdge.relation_type == PREREQUISITE,
                            version_clause,
                        )
                    )
                ).all()
                candidates: set[UUID] = {pair[0] for pair in pairs}
                # Space overrides may add custom prerequisites to a visible node.
                overrides = await self._overrides(
                    session, ctx.space_id, frontier
                )
                for item in overrides.values():
                    candidates.update(item.custom_prereqs)
                candidates -= visited
                if not candidates:
                    break
                visible = await self._visible_ids(
                    session, ctx.space_id, candidates
                )
                level = await self._ordered_ids(session, visible)
                if not level:
                    break
                ordered.extend(level)
                visited.update(level)
                frontier = level
            return ordered

    async def node_ids_for_stage(
        self,
        ctx: RequestContext,
        stage_tag: str,
        *,
        subject: str | None = None,
        graph_version: str | None = None,
    ) -> list[UUID]:
        async with self._db.session() as session:
            if graph_version is not None:
                version_clause = KnowledgeNode.graph_version == graph_version
            else:
                latest = await self._latest_graph_version(
                    session, stage_tag, subject
                )
                if latest is None:
                    version_clause = KnowledgeNode.graph_version.is_(None)
                else:
                    # Manually created (unversioned) nodes stay visible next to
                    # the latest imported version.
                    version_clause = or_(
                        KnowledgeNode.graph_version == latest,
                        KnowledgeNode.graph_version.is_(None),
                    )
            statement = select(KnowledgeNode.id).where(
                KnowledgeNode.stage_tag == stage_tag,
                version_clause,
            )
            if subject:
                statement = statement.where(KnowledgeNode.subject == subject)
            clause = self._visibility_clause(ctx.space_id)
            if clause is not None:
                statement = statement.where(clause)
            statement = statement.order_by(
                KnowledgeNode.ordinal,
                KnowledgeNode.code,
                KnowledgeNode.id,
            )
            return list((await session.scalars(statement)).all())


class SqlKnowledgeStore:
    """Read/write helpers for the module's HTTP layer (single transaction each)."""

    def __init__(self, db: Database) -> None:
        self._db = db

    # --------------------------------------------------------------- helpers
    @staticmethod
    def _visible_condition(space_id: UUID | None) -> Any:
        if space_id is None:
            return None
        removed = select(SpaceGraphOverride.node_id).where(
            SpaceGraphOverride.space_id == space_id,
            SpaceGraphOverride.override_type == OVERRIDE_REMOVE,
        )
        added = select(SpaceGraphOverride.node_id).where(
            SpaceGraphOverride.space_id == space_id,
            SpaceGraphOverride.override_type == OVERRIDE_ADD,
        )
        scope_clause = or_(
            KnowledgeNode.scope == "public",
            KnowledgeNode.space_id == space_id,
        )
        return and_(
            scope_clause,
            ~and_(KnowledgeNode.id.in_(removed), KnowledgeNode.id.not_in(added)),
        )

    # ------------------------------------------------------------ knowledge
    async def list_nodes(
        self,
        *,
        stage_tag: str | None = None,
        subject: str | None = None,
        parent_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
        space_id: UUID | None = None,
        graph_version: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        limit, offset = clamp_page(limit, offset)
        filters: list[Any] = []
        if stage_tag:
            filters.append(KnowledgeNode.stage_tag == stage_tag)
        if subject:
            filters.append(KnowledgeNode.subject == subject)
        if parent_id is not None:
            filters.append(KnowledgeNode.parent_id == parent_id)
        if graph_version is not None:
            filters.append(KnowledgeNode.graph_version == graph_version)
        visible = self._visible_condition(space_id)
        if visible is not None:
            filters.append(visible)
        async with self._db.session() as session:
            total = await session.scalar(
                select(func.count()).select_from(KnowledgeNode).where(*filters)
            )
            rows = (
                await session.scalars(
                    select(KnowledgeNode)
                    .where(*filters)
                    .order_by(
                        KnowledgeNode.ordinal,
                        KnowledgeNode.code,
                        KnowledgeNode.id,
                    )
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return [_node_dict(row) for row in rows], int(total or 0)

    async def get_node_record(self, node_id: UUID) -> dict[str, Any]:
        async with self._db.session() as session:
            row = await session.get(KnowledgeNode, node_id)
            if row is None:
                raise NotFound(
                    code="knowledge_node_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"node_id": str(node_id)},
                )
            return _node_dict(row)

    async def nodes_by_ids(
        self, node_ids: Sequence[UUID]
    ) -> list[dict[str, Any]]:
        ids = list(dict.fromkeys(node_ids))
        if not ids:
            return []
        async with self._db.session() as session:
            rows = (
                await session.scalars(
                    select(KnowledgeNode).where(KnowledgeNode.id.in_(ids))
                )
            ).all()
        mapping = {row.id: _node_dict(row) for row in rows}
        return [mapping[node_id] for node_id in ids if node_id in mapping]

    async def create_node(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(payload)
        metadata = dict(data.pop("metadata", {}) or {})
        stage_tag = data.get("stage_tag")
        code = data.get("code")
        async with self._db.session() as session:
            duplicate = await session.scalar(
                select(KnowledgeNode.id).where(
                    KnowledgeNode.scope == "public",
                    KnowledgeNode.stage_tag == stage_tag,
                    KnowledgeNode.code == code,
                )
            )
            if duplicate is not None:
                raise Conflict(
                    code="duplicate_node_code",
                    message=f"学段 {stage_tag} 下知识点 code 已存在：{code}",
                    details={"stage_tag": stage_tag, "code": code},
                )
            parent_id = data.get("parent_id")
            if parent_id is not None and await session.get(
                KnowledgeNode, parent_id
            ) is None:
                raise NotFound(
                    code="parent_node_not_found",
                    message=f"父知识点不存在：{parent_id}",
                    details={"parent_id": str(parent_id)},
                )
            row = KnowledgeNode(meta=metadata, **data)
            session.add(row)
            try:
                await session.flush()
            except IntegrityError as exc:  # pragma: no cover - pre-checked
                raise Conflict(
                    code="duplicate_node_code",
                    message=f"知识点 code 冲突：{code}",
                    details={"stage_tag": stage_tag, "code": code},
                ) from exc
            await session.refresh(row)
            return _node_dict(row)

    async def update_node(
        self, node_id: UUID, changes: Mapping[str, Any]
    ) -> dict[str, Any]:
        data = dict(changes)
        unset = object()
        metadata = data.pop("metadata", unset)
        parent_id = data.get("parent_id", unset)
        async with self._db.session() as session:
            row = await session.get(KnowledgeNode, node_id)
            if row is None:
                raise NotFound(
                    code="knowledge_node_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"node_id": str(node_id)},
                )
            next_stage = data.get("stage_tag", row.stage_tag)
            next_code = data.get("code", row.code)
            if (next_stage, next_code) != (row.stage_tag, row.code):
                duplicate = await session.scalar(
                    select(KnowledgeNode.id).where(
                        KnowledgeNode.scope == "public",
                        KnowledgeNode.stage_tag == next_stage,
                        KnowledgeNode.code == next_code,
                        KnowledgeNode.id != node_id,
                    )
                )
                if duplicate is not None:
                    raise Conflict(
                        code="duplicate_node_code",
                        message=f"学段 {next_stage} 下知识点 code 已存在：{next_code}",
                        details={"stage_tag": next_stage, "code": next_code},
                    )
            if parent_id is not unset:
                if parent_id == node_id:
                    raise ValidationFailed(
                        code="self_parent",
                        message="知识点不能把自己设为父节点",
                        status_code=400,
                    )
                if parent_id is not None and await session.get(
                    KnowledgeNode, parent_id
                ) is None:
                    raise NotFound(
                        code="parent_node_not_found",
                        message=f"父知识点不存在：{parent_id}",
                        details={"parent_id": str(parent_id)},
                    )
                row.parent_id = parent_id
            if metadata is not unset:
                row.meta = dict(metadata or {})
            for key, value in data.items():
                if key == "parent_id":
                    continue
                setattr(row, key, value)
            await session.flush()
            await session.refresh(row)
            return _node_dict(row)

    async def delete_node(self, node_id: UUID) -> None:
        async with self._db.session() as session:
            row = await session.get(KnowledgeNode, node_id)
            if row is None:
                raise NotFound(
                    code="knowledge_node_not_found",
                    message=f"知识点不存在：{node_id}",
                    details={"node_id": str(node_id)},
                )
            # SQLite does not enforce ON DELETE CASCADE by default, and the
            # public graph must stay consistent on every dialect.
            await session.execute(
                delete(KnowledgeEdge).where(
                    or_(
                        KnowledgeEdge.from_node_id == node_id,
                        KnowledgeEdge.to_node_id == node_id,
                    )
                )
            )
            await session.execute(
                delete(SpaceGraphOverride).where(
                    SpaceGraphOverride.node_id == node_id
                )
            )
            await session.execute(
                delete(KnowledgeNodeQuestion).where(
                    KnowledgeNodeQuestion.node_id == node_id
                )
            )
            await session.execute(
                update(KnowledgeNode)
                .where(KnowledgeNode.parent_id == node_id)
                .values(parent_id=None)
            )
            await session.delete(row)

    async def create_edge(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        data = dict(payload)
        from_node_id = data.get("from_node_id")
        to_node_id = data.get("to_node_id")
        relation_type = data.get("relation_type", PREREQUISITE)
        if from_node_id == to_node_id:
            raise ValidationFailed(
                code="self_loop",
                message="先修边不能指向自身",
                status_code=400,
                details={"node_id": str(from_node_id)},
            )
        if relation_type not in RELATION_TYPES:
            raise ValidationFailed(
                code="invalid_relation_type",
                message=f"不支持的边类型：{relation_type}",
                details={"relation_type": relation_type},
            )
        async with self._db.session() as session:
            for node_id in (from_node_id, to_node_id):
                if await session.get(KnowledgeNode, node_id) is None:
                    raise NotFound(
                        code="knowledge_node_not_found",
                        message=f"知识点不存在：{node_id}",
                        details={"node_id": str(node_id)},
                    )
            duplicate = await session.scalar(
                select(KnowledgeEdge.id).where(
                    KnowledgeEdge.from_node_id == from_node_id,
                    KnowledgeEdge.to_node_id == to_node_id,
                    KnowledgeEdge.relation_type == relation_type,
                )
            )
            if duplicate is not None:
                raise Conflict(
                    code="duplicate_edge",
                    message="该先修边已存在",
                    details={
                        "from_node_id": str(from_node_id),
                        "to_node_id": str(to_node_id),
                        "relation_type": relation_type,
                    },
                )
            row = KnowledgeEdge(
                from_node_id=from_node_id,
                to_node_id=to_node_id,
                relation_type=relation_type,
                weight=float(data.get("weight", 1.0)),
                source_ref=data.get("source_ref"),
                graph_version=data.get("graph_version"),
            )
            session.add(row)
            await session.flush()
            await session.refresh(row)
            return _edge_dict(row)

    async def delete_edge(self, edge_id: UUID) -> None:
        async with self._db.session() as session:
            row = await session.get(KnowledgeEdge, edge_id)
            if row is None:
                raise NotFound(
                    code="knowledge_edge_not_found",
                    message=f"先修边不存在：{edge_id}",
                    details={"edge_id": str(edge_id)},
                )
            await session.delete(row)

    async def update_edge_weight(
        self,
        edge_id: UUID,
        weight: float,
    ) -> dict[str, Any]:
        """Set one prerequisite weight (P1-7 admin maintenance, 0..100)."""

        value = float(weight)
        if not math.isfinite(value) or value < 0 or value > 100:
            raise ValidationFailed(
                code="invalid_edge_weight",
                message="边权重必须是 0..100 之间的有限数字",
                details={"weight": weight},
            )
        async with self._db.session() as session:
            row = await session.get(KnowledgeEdge, edge_id)
            if row is None:
                raise NotFound(
                    code="knowledge_edge_not_found",
                    message=f"先修边不存在：{edge_id}",
                    details={"edge_id": str(edge_id)},
                )
            row.weight = value
            await session.flush()
            await session.refresh(row)
            return _edge_dict(row)

    # ------------------------------------------------------------ graph browse
    @staticmethod
    def _tree_depth(
        by_id: Mapping[UUID, KnowledgeNode],
        node_id: UUID,
    ) -> int:
        """Depth of ``node_id`` inside the visible set (cycle-safe, capped)."""

        depth = 0
        current: UUID | None = node_id
        seen: set[UUID] = set()
        while current is not None and current in by_id and current not in seen:
            seen.add(current)
            depth += 1
            current = by_id[current].parent_id
            if depth > MAX_TREE_DEPTH * 8:  # defensive; real graphs are shallow
                break
        return depth

    async def graph_tree(
        self,
        *,
        stage_tag: str | None = None,
        subject: str | None = None,
        space_id: UUID | None = None,
        max_depth: int = DEFAULT_TREE_DEPTH,
    ) -> dict[str, Any]:
        """Nested ``parent_id`` tree, at most ``MAX_TREE_DEPTH`` (3) levels deep.

        Deeper nodes are counted in ``dropped`` instead of being returned, and
        the tree never crosses a stage/subject filter (a parent outside the
        filter is treated as a root). Space ``remove`` overrides are applied
        before building, exactly like ``GET /nodes``.
        """

        depth_limit = max(1, min(int(max_depth), MAX_TREE_DEPTH))
        filters: list[Any] = []
        if stage_tag:
            filters.append(KnowledgeNode.stage_tag == stage_tag)
        if subject:
            filters.append(KnowledgeNode.subject == subject)
        visible = self._visible_condition(space_id)
        if visible is not None:
            filters.append(visible)
        async with self._db.session() as session:
            total = await session.scalar(
                select(func.count()).select_from(KnowledgeNode).where(*filters)
            )
            rows = (
                await session.scalars(
                    select(KnowledgeNode)
                    .where(*filters)
                    .order_by(
                        KnowledgeNode.ordinal,
                        KnowledgeNode.code,
                        KnowledgeNode.id,
                    )
                    .limit(MAX_TREE_NODES)
                )
            ).all()
        by_id = {row.id: row for row in rows}
        payload = {row.id: _tree_node(row) for row in rows}
        roots: list[dict[str, Any]] = []
        returned = 0
        dropped = 0
        for row in rows:
            node = payload[row.id]
            depth = self._tree_depth(by_id, row.id)
            node["depth"] = depth
            parent = by_id.get(row.parent_id) if row.parent_id is not None else None
            if parent is None:
                roots.append(node)
                returned += 1
                continue
            if depth > depth_limit:
                dropped += 1
                continue
            payload[parent.id]["children"].append(node)
            returned += 1
        total_value = int(total or 0)
        return {
            "stage_tag": stage_tag,
            "subject": subject,
            "max_depth": depth_limit,
            "total": total_value,
            "returned": returned,
            "dropped": dropped,
            "truncated": total_value > len(rows),
            "roots": roots,
        }

    async def search_nodes(
        self,
        *,
        q: str,
        stage_tag: str | None = None,
        subject: str | None = None,
        space_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        """Case-insensitive substring search over ``name`` / ``code`` / description."""

        limit, offset = clamp_page(limit, offset)
        needle = (q or "").strip()
        if not needle:
            raise ValidationFailed(
                code="search_query_required", message="搜索词 q 不能为空"
            )
        needle = needle[:100]
        pattern = f"%{needle}%"
        filters: list[Any] = [
            or_(
                KnowledgeNode.name.ilike(pattern),
                KnowledgeNode.code.ilike(pattern),
                KnowledgeNode.description.ilike(pattern),
            )
        ]
        if stage_tag:
            filters.append(KnowledgeNode.stage_tag == stage_tag)
        if subject:
            filters.append(KnowledgeNode.subject == subject)
        visible = self._visible_condition(space_id)
        if visible is not None:
            filters.append(visible)
        async with self._db.session() as session:
            total = await session.scalar(
                select(func.count()).select_from(KnowledgeNode).where(*filters)
            )
            rows = (
                await session.scalars(
                    select(KnowledgeNode)
                    .where(*filters)
                    .order_by(
                        KnowledgeNode.stage_tag,
                        KnowledgeNode.subject,
                        KnowledgeNode.ordinal,
                        KnowledgeNode.code,
                    )
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        lowered = needle.casefold()
        items: list[dict[str, Any]] = []
        for row in rows:
            item = _node_dict(row)
            item["matched_fields"] = [
                field_name
                for field_name in ("name", "code", "description")
                if isinstance(getattr(row, field_name), str)
                and lowered in getattr(row, field_name).casefold()
            ]
            items.append(item)
        return items, int(total or 0)

    # ------------------------------------------------------ chunk ↔ graph link
    async def _chunk_space_id(self, chunk_id: UUID) -> Any:
        """Read the chunk's ``space_id`` (read-only; no ingestion model import).

        Returns the UUID, ``None`` when the chunk does not exist, or
        :data:`_UNVERIFIABLE` when the ingestion table is not present.
        """

        async with self._db.session() as session:
            try:
                return await session.scalar(
                    select(_CHUNK_TABLE.c.space_id).where(
                        _CHUNK_TABLE.c.id == chunk_id
                    )
                )
            except (OperationalError, ProgrammingError):  # pragma: no cover
                logger.warning(
                    "knowledge_chunks 表不可用，无法校验知识块归属：chunk_id=%s",
                    chunk_id,
                )
                return _UNVERIFIABLE

    async def link_chunk(
        self,
        *,
        space_id: UUID,
        chunk_id: UUID,
        node_ids: Sequence[UUID],
        source: str = "manual",
    ) -> dict[str, Any]:
        """Link one retrieval chunk to knowledge nodes (idempotent, space-scoped)."""

        chunk_space = await self._chunk_space_id(chunk_id)
        if chunk_space is _UNVERIFIABLE:
            raise ValidationFailed(
                code="chunk_ownership_unverifiable",
                message="无法校验知识块归属（ingestion 表不可用）",
                details={"chunk_id": str(chunk_id)},
            )
        if chunk_space is None:
            raise NotFound(
                code="chunk_not_found",
                message=f"知识块不存在：{chunk_id}",
                details={"chunk_id": str(chunk_id)},
            )
        if chunk_space != space_id:
            raise Forbidden(
                code="chunk_out_of_scope",
                message="知识块不属于当前空间，禁止跨 space 关联",
                details={"chunk_id": str(chunk_id)},
            )
        unique_ids = list(dict.fromkeys(node_ids))
        if not unique_ids:
            raise ValidationFailed(
                code="node_ids_required", message="node_ids 不能为空"
            )
        async with self._db.session() as session:
            for node_id in unique_ids:
                if await session.get(KnowledgeNode, node_id) is None:
                    raise NotFound(
                        code="knowledge_node_not_found",
                        message=f"知识点不存在：{node_id}",
                        details={"node_id": str(node_id)},
                    )
            rows = (
                await session.scalars(
                    select(KnowledgeChunkLink).where(
                        KnowledgeChunkLink.chunk_id == chunk_id,
                        KnowledgeChunkLink.node_id.in_(unique_ids),
                    )
                )
            ).all()
            existing = {row.node_id: row for row in rows}
            created = 0
            links: list[KnowledgeChunkLink] = []
            for node_id in unique_ids:
                row = existing.get(node_id)
                if row is None:
                    row = KnowledgeChunkLink(
                        id=uuid4(),
                        space_id=space_id,
                        chunk_id=chunk_id,
                        node_id=node_id,
                        source=source,
                    )
                    session.add(row)
                    created += 1
                elif row.source != source:
                    row.source = source
                links.append(row)
            await session.flush()
            for row in links:
                await session.refresh(row)
            return {
                "chunk_id": chunk_id,
                "space_id": space_id,
                "node_ids": unique_ids,
                "created": created,
                "existing": len(unique_ids) - created,
                "idempotent": created == 0,
                "links": [_chunk_link_dict(row) for row in links],
            }

    # ----------------------------------------------------------- capabilities
    async def list_capabilities(
        self,
        *,
        layer: str | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[dict[str, Any]], int]:
        limit, offset = clamp_page(limit, offset)
        filters: list[Any] = []
        if layer:
            filters.append(CapabilityDimension.layer == layer)
        async with self._db.session() as session:
            total = await session.scalar(
                select(func.count()).select_from(CapabilityDimension).where(*filters)
            )
            rows = (
                await session.scalars(
                    select(CapabilityDimension)
                    .where(*filters)
                    .order_by(
                        CapabilityDimension.layer,
                        CapabilityDimension.ordinal,
                        CapabilityDimension.code,
                    )
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return [_capability_dict(row) for row in rows], int(total or 0)

    async def create_capability(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        data = dict(payload)
        layer = data.get("layer")
        if layer not in CAPABILITY_LAYERS:
            raise ValidationFailed(
                code="invalid_capability_layer",
                message=f"不支持的能力层级：{layer}",
                details={"layer": layer, "allowed": list(CAPABILITY_LAYERS)},
            )
        async with self._db.session() as session:
            duplicate = await session.scalar(
                select(CapabilityDimension.id).where(
                    CapabilityDimension.code == data.get("code")
                )
            )
            if duplicate is not None:
                raise Conflict(
                    code="duplicate_capability_code",
                    message=f"能力维度 code 已存在：{data.get('code')}",
                    details={"code": data.get("code")},
                )
            parent_id = data.get("parent_id")
            if parent_id is not None and await session.get(
                CapabilityDimension, parent_id
            ) is None:
                raise NotFound(
                    code="parent_capability_not_found",
                    message=f"父能力维度不存在：{parent_id}",
                    details={"parent_id": str(parent_id)},
                )
            row = CapabilityDimension(**data)
            session.add(row)
            await session.flush()
            await session.refresh(row)
            return _capability_dict(row)

    async def upsert_capability(
        self, payload: Mapping[str, Any]
    ) -> tuple[dict[str, Any], bool]:
        """Create or update one capability by unique ``code``.

        Returns ``(row, created)``; used by the seed script so re-running it
        never duplicates capabilities.
        """

        data = dict(payload)
        layer = data.get("layer")
        if layer not in CAPABILITY_LAYERS:
            raise ValidationFailed(
                code="invalid_capability_layer",
                message=f"不支持的能力层级：{layer}",
                details={"layer": layer, "allowed": list(CAPABILITY_LAYERS)},
            )
        async with self._db.session() as session:
            row = await session.scalar(
                select(CapabilityDimension).where(
                    CapabilityDimension.code == data["code"]
                )
            )
            created = row is None
            if row is None:
                row = CapabilityDimension(**data)
                session.add(row)
            else:
                row.name = data.get("name", row.name)
                row.layer = layer
                row.parent_id = data.get("parent_id", row.parent_id)
                row.description = data.get("description", row.description)
                row.ordinal = int(data.get("ordinal", row.ordinal))
            await session.flush()
            await session.refresh(row)
            return _capability_dict(row), created

    async def link_capability(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        data = dict(payload)
        question_id = data.get("question_id")
        capability_id = data.get("capability_id")
        async with self._db.session() as session:
            if await session.get(CapabilityDimension, capability_id) is None:
                raise NotFound(
                    code="capability_not_found",
                    message=f"能力维度不存在：{capability_id}",
                    details={"capability_id": str(capability_id)},
                )
            duplicate = await session.scalar(
                select(QuestionCapabilityLink.id).where(
                    QuestionCapabilityLink.question_id == question_id,
                    QuestionCapabilityLink.capability_id == capability_id,
                )
            )
            if duplicate is not None:
                raise Conflict(
                    code="duplicate_capability_link",
                    message="该题目与能力维度的关联已存在",
                    details={
                        "question_id": str(question_id),
                        "capability_id": str(capability_id),
                    },
                )
            row = QuestionCapabilityLink(
                question_id=question_id,
                capability_id=capability_id,
                weight=float(data.get("weight", 1.0)),
                source=str(data.get("source", "manual")),
            )
            session.add(row)
            await session.flush()
            await session.refresh(row)
            return _link_dict(row)

    async def unlink_capability(self, link_id: UUID) -> None:
        async with self._db.session() as session:
            row = await session.get(QuestionCapabilityLink, link_id)
            if row is None:
                raise NotFound(
                    code="capability_link_not_found",
                    message=f"题目能力关联不存在：{link_id}",
                    details={"link_id": str(link_id)},
                )
            await session.delete(row)

    async def capabilities_for_question(
        self, question_id: UUID
    ) -> list[dict[str, Any]]:
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(QuestionCapabilityLink, CapabilityDimension)
                    .join(
                        CapabilityDimension,
                        CapabilityDimension.id
                        == QuestionCapabilityLink.capability_id,
                    )
                    .where(QuestionCapabilityLink.question_id == question_id)
                    .order_by(
                        CapabilityDimension.layer,
                        CapabilityDimension.ordinal,
                        CapabilityDimension.code,
                    )
                )
            ).all()
        return [
            {
                "link_id": link.id,
                "question_id": link.question_id,
                "capability_id": capability.id,
                "weight": link.weight,
                "source": link.source,
                "capability_code": capability.code,
                "capability_name": capability.name,
                "layer": capability.layer,
                "created_at": link.created_at,
            }
            for link, capability in rows
        ]

    # ---------------------------------------------------------------- import
    async def import_graph(
        self, payload: Mapping[str, Any]
    ) -> dict[str, int]:
        """HTTP import adapter: JSON payload -> :func:`write_graph`.

        Same write core as the taxonomy CLI. The only intentional difference is
        that HTTP keeps strict parent validation (a missing ``parent_code``
        raises ``parent_missing`` instead of only warning), so an API caller
        never receives a silently degraded hierarchy.
        """

        request_stage = payload.get("stage_tag")
        request_subject = payload.get("subject")
        graph_version = payload.get("graph_version")
        source_ref = payload.get("source_ref")
        license_ref = payload.get("license_ref")

        node_specs: list[GraphNodeSpec] = []
        for raw in payload.get("nodes") or ():
            spec = dict(raw)
            stage_tag = spec.get("stage_tag") or request_stage
            code = spec.get("code")
            if not stage_tag or not code:
                raise ValidationFailed(
                    code="invalid_import_node",
                    message="导入节点必须包含 stage_tag 与 code",
                    details={"node": spec},
                )
            node_specs.append(
                GraphNodeSpec(
                    stage_tag=str(stage_tag),
                    code=str(code),
                    name=str(spec.get("name") or ""),
                    subject=str(spec.get("subject") or request_subject or ""),
                    description=spec.get("description"),
                    parent_code=spec.get("parent_code"),
                    ordinal=(
                        None
                        if spec.get("ordinal") is None
                        else int(spec["ordinal"])
                    ),
                    metadata=spec.get("metadata"),
                    source_ref=spec.get("source_ref") or source_ref,
                    license_ref=spec.get("license_ref") or license_ref,
                    graph_version=spec.get("graph_version") or graph_version,
                )
            )

        edge_specs: list[GraphEdgeSpec] = []
        for raw in payload.get("edges") or ():
            spec = dict(raw)
            from_code = spec.get("from_code")
            to_code = spec.get("to_code")
            if not from_code or not to_code:
                raise ValidationFailed(
                    code="invalid_import_edge",
                    message="导入边必须包含 from_code 与 to_code",
                    details={"edge": spec},
                )
            edge_specs.append(
                GraphEdgeSpec(
                    from_code=str(from_code),
                    to_code=str(to_code),
                    from_stage_tag=spec.get("from_stage_tag") or request_stage,
                    to_stage_tag=spec.get("to_stage_tag") or request_stage,
                    relation_type=spec.get("relation_type") or PREREQUISITE,
                    weight=float(spec.get("weight", 1.0)),
                    source_ref=spec.get("source_ref") or source_ref,
                    graph_version=spec.get("graph_version") or graph_version,
                )
            )

        result = await write_graph(
            self._db,
            node_specs,
            edge_specs,
            strict_parents=True,
            unknown_code_error="unknown_code",
        )
        return {
            "created": result.nodes_created,
            "updated": result.nodes_updated,
            "edges_created": result.edges_created,
            "edges_updated": result.edges_updated,
            "edges_skipped": result.edges_skipped,
            "nodes_total": result.nodes_total,
            "edges_total": result.edges_total,
        }

    # ----------------------------------------------------------------- stats
    async def stats(self) -> dict[str, Any]:
        async with self._db.session() as session:
            nodes = await session.scalar(
                select(func.count()).select_from(KnowledgeNode)
            )
            edges = await session.scalar(
                select(func.count()).select_from(KnowledgeEdge)
            )
            capabilities = await session.scalar(
                select(func.count()).select_from(CapabilityDimension)
            )
            links = await session.scalar(
                select(func.count()).select_from(QuestionCapabilityLink)
            )
            overrides = await session.scalar(
                select(func.count()).select_from(SpaceGraphOverride)
            )
            by_stage_rows = (
                await session.execute(
                    select(KnowledgeNode.stage_tag, func.count())
                    .group_by(KnowledgeNode.stage_tag)
                    .order_by(KnowledgeNode.stage_tag)
                )
            ).all()
            by_relation_rows = (
                await session.execute(
                    select(KnowledgeEdge.relation_type, func.count())
                    .group_by(KnowledgeEdge.relation_type)
                    .order_by(KnowledgeEdge.relation_type)
                )
            ).all()
            by_layer_rows = (
                await session.execute(
                    select(CapabilityDimension.layer, func.count())
                    .group_by(CapabilityDimension.layer)
                    .order_by(CapabilityDimension.layer)
                )
            ).all()
        return {
            "nodes": int(nodes or 0),
            "edges": int(edges or 0),
            "capabilities": int(capabilities or 0),
            "question_links": int(links or 0),
            "overrides": int(overrides or 0),
            "by_stage": {str(key): int(count) for key, count in by_stage_rows},
            "by_relation": {
                str(key): int(count) for key, count in by_relation_rows
            },
            "by_layer": {str(key): int(count) for key, count in by_layer_rows},
        }


__all__ = [
    "DEFAULT_MAX_DEPTH",
    "DEFAULT_TREE_DEPTH",
    "MAX_DEPTH_LIMIT",
    "MAX_PAGE",
    "MAX_TREE_DEPTH",
    "GraphEdgeSpec",
    "GraphNodeSpec",
    "GraphWriteResult",
    "SqlKnowledgeGraphService",
    "SqlKnowledgeStore",
    "as_uuid",
    "clamp_page",
    "write_graph",
]