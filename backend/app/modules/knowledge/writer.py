"""SQL implementation of the knowledge graph write contract.

Only this module may write ``knowledge_nodes`` / ``knowledge_edges``. Other
modules build curricula through :class:`KnowledgeGraphWriter` so the module
boundary and the space isolation rules stay in one place.
"""

from __future__ import annotations

from typing import Sequence
from uuid import UUID, uuid4

from sqlalchemy import delete, inspect, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import ValidationFailed
from app.modules.knowledge.contracts import (
    KnowledgeGraphWriter,
    NewKnowledgeEdge,
    NewKnowledgeNode,
)
from app.modules.knowledge.graph_algo import CycleDetected, detect_cycles
from app.modules.knowledge.models import (
    KnowledgeEdge,
    KnowledgeNode,
    KnowledgeNodeQuestion,
)

PREREQUISITE = "prerequisite"

PUBLIC_SCOPE = "public"
COURSE_SCOPE = "course"
_DELETE_CASCADE_BATCH = 500


def _batched(items: Sequence[UUID], size: int) -> list[Sequence[UUID]]:
    return [items[start : start + size] for start in range(0, len(items), size)]


async def _has_mapping_table(session: AsyncSession) -> bool:
    """True when ``knowledge_node_questions`` exists in the connected schema."""

    table_name = KnowledgeNodeQuestion.__tablename__

    def check(sync_session: object) -> bool:
        connection = sync_session.connection()  # type: ignore[attr-defined]
        return inspect(connection).has_table(table_name)

    return bool(await session.run_sync(check))


class SqlKnowledgeGraphWriter(KnowledgeGraphWriter):
    """Idempotent, cycle-checked writes into the shared graph."""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def upsert_nodes(
        self,
        ctx: RequestContext,
        nodes: Sequence[NewKnowledgeNode],
    ) -> list[UUID]:
        """Create or update nodes keyed by scope.

        ``public`` rows keep the historical ``(stage, subject, code)`` identity;
        ``course`` rows are keyed by ``(space_id, topic_id, code)`` so two
        curriculum topics may reuse the same code side by side.
        """

        if not nodes:
            return []
        ids: list[UUID] = []
        async with self._db.session() as session:
            for spec in nodes:
                scope = spec.scope or PUBLIC_SCOPE
                if scope not in (PUBLIC_SCOPE, COURSE_SCOPE):
                    raise ValidationFailed(
                        code="invalid_node_scope",
                        message=f"不支持的知识点归属：{scope}",
                        details={"scope": scope, "code": spec.code},
                    )
                topic_id = spec.topic_id
                if scope == COURSE_SCOPE and topic_id is None:
                    # A course node without a topic has no stable identity and
                    # would silently overwrite another course row.
                    raise ValidationFailed(
                        code="course_topic_required",
                        message="课程知识点必须携带 topic_id",
                        details={"code": spec.code},
                    )
                if scope == COURSE_SCOPE:
                    space_id = spec.space_id or ctx.space_id
                else:
                    space_id = spec.space_id
                node = await self._find_node(
                    session,
                    scope=scope,
                    stage_tag=spec.stage_tag,
                    subject=spec.subject,
                    code=spec.code,
                    space_id=space_id,
                    topic_id=topic_id,
                )
                if node is None:
                    node = KnowledgeNode(
                        id=uuid4(),
                        stage_tag=spec.stage_tag,
                        subject=spec.subject,
                        code=spec.code,
                        name=spec.name,
                        description=spec.summary,
                        scope=scope,
                        space_id=space_id if scope == COURSE_SCOPE else None,
                        topic_id=topic_id if scope == COURSE_SCOPE else None,
                        parent_id=spec.parent_id,
                        source_ref=spec.source_ref,
                        ordinal=0,
                        meta={"difficulty": spec.difficulty}
                        if spec.difficulty is not None
                        else {},
                    )
                    session.add(node)
                    await session.flush()
                else:
                    node.name = spec.name
                    if spec.summary is not None:
                        node.description = spec.summary
                    if spec.parent_id is not None:
                        node.parent_id = spec.parent_id
                    if spec.source_ref is not None:
                        node.source_ref = spec.source_ref
                    if spec.difficulty is not None:
                        meta = dict(node.meta or {})
                        meta["difficulty"] = spec.difficulty
                        node.meta = meta
                ids.append(node.id)
            await session.commit()
        return ids

    async def upsert_prerequisite_edges(
        self,
        ctx: RequestContext,
        edges: Sequence[NewKnowledgeEdge],
    ) -> int:
        """Create or update prerequisite edges after a cycle check."""

        if not edges:
            return 0
        async with self._db.session() as session:
            existing = await self._load_edges(session)
            planned = list(existing)
            for edge in edges:
                pair = (edge.from_node_id, edge.to_node_id)
                if pair not in planned:
                    planned.append(pair)
            self._assert_acyclic(planned)

            affected = 0
            for edge in edges:
                row = await session.scalar(
                    select(KnowledgeEdge).where(
                        KnowledgeEdge.from_node_id == edge.from_node_id,
                        KnowledgeEdge.to_node_id == edge.to_node_id,
                        KnowledgeEdge.relation_type == edge.relation_type,
                    )
                )
                if row is None:
                    session.add(
                        KnowledgeEdge(
                            id=uuid4(),
                            from_node_id=edge.from_node_id,
                            to_node_id=edge.to_node_id,
                            relation_type=edge.relation_type,
                            weight=edge.weight,
                        )
                    )
                else:
                    row.weight = edge.weight
                affected += 1
            await session.commit()
        return affected

    async def validate_acyclic(
        self,
        ctx: RequestContext,
        node_ids: Sequence[UUID],
    ) -> None:
        """Raise when the prerequisite edges among ``node_ids`` form a cycle."""

        async with self._db.session() as session:
            pairs = await self._load_edges(session)
        self._assert_acyclic(pairs)

    async def delete_by_source(self, ctx: RequestContext, source_ref: str) -> int:
        """Delete every node tagged with ``source_ref`` plus its edges.

        Curriculum materialises a topic into ordinary graph nodes; deleting
        the topic has to take those nodes with it, otherwise they linger as
        orphans that later topics then depend on by accident.

        Matching is by the per-topic ``source_ref`` (``curriculum:<topic_id>``),
        so another course that reuses the same ``code`` is untouched. A
        space-scoped caller additionally never deletes a course row owned by
        another space; legacy rows (``space_id`` NULL) stay deletable.

        Edges and question mappings are removed first because SQLite does not
        enforce ``ON DELETE CASCADE`` by default. Returns the number of nodes
        deleted.
        """

        async with self._db.session() as session:
            statement = select(KnowledgeNode.id).where(
                KnowledgeNode.source_ref == source_ref
            )
            if ctx.space_id is not None:
                statement = statement.where(
                    or_(
                        KnowledgeNode.space_id.is_(None),
                        KnowledgeNode.space_id == ctx.space_id,
                    )
                )
            node_ids = list(await session.scalars(statement))
            if not node_ids:
                return 0
            # The mapping table is part of migration 008. An old database (or a
            # partial-schema diagnostic) may not have it yet; deleting the graph
            # rows must not fail because of that.
            has_mapping = await _has_mapping_table(session)
            for chunk in _batched(node_ids, _DELETE_CASCADE_BATCH):
                if has_mapping:
                    await session.execute(
                        delete(KnowledgeNodeQuestion).where(
                            KnowledgeNodeQuestion.node_id.in_(chunk)
                        )
                    )
                await session.execute(
                    delete(KnowledgeEdge).where(
                        or_(
                            KnowledgeEdge.from_node_id.in_(chunk),
                            KnowledgeEdge.to_node_id.in_(chunk),
                        )
                    )
                )
                await session.execute(
                    delete(KnowledgeNode).where(KnowledgeNode.id.in_(chunk))
                )
            await session.commit()
        return len(node_ids)

    # ------------------------------------------------------------- internals
    async def _find_node(
        self,
        session: AsyncSession,
        *,
        scope: str,
        stage_tag: str,
        subject: str,
        code: str,
        space_id: UUID | None,
        topic_id: UUID | None,
    ) -> KnowledgeNode | None:
        if scope == COURSE_SCOPE:
            statement = select(KnowledgeNode).where(
                KnowledgeNode.scope == COURSE_SCOPE,
                KnowledgeNode.space_id == space_id,
                KnowledgeNode.topic_id == topic_id,
                KnowledgeNode.code == code,
            )
        else:
            statement = select(KnowledgeNode).where(
                KnowledgeNode.scope == PUBLIC_SCOPE,
                KnowledgeNode.stage_tag == stage_tag,
                KnowledgeNode.subject == subject,
                KnowledgeNode.code == code,
            )
        return await session.scalar(statement)

    async def _load_edges(self, session: AsyncSession) -> list[tuple[UUID, UUID]]:
        rows = (
            await session.execute(
                select(KnowledgeEdge.from_node_id, KnowledgeEdge.to_node_id).where(
                    KnowledgeEdge.relation_type == PREREQUISITE
                )
            )
        ).all()
        return [(row[0], row[1]) for row in rows]

    def _assert_acyclic(self, pairs: Sequence[tuple[UUID, UUID]]) -> None:
        nodes: list[UUID] = []
        seen: set[UUID] = set()
        for source, target in pairs:
            for node in (source, target):
                if node not in seen:
                    seen.add(node)
                    nodes.append(node)
        try:
            detect_cycles(nodes, list(pairs))
        except CycleDetected:  # pragma: no cover - detect_cycles returns a list
            raise
        cycles = detect_cycles(nodes, list(pairs))
        if cycles:
            raise ValidationFailed(
                code="prerequisite_cycle",
                message="前置关系存在环，无法构成可学习路径",
                details={
                    "cycles": [
                        [str(node) for node in cycle] for cycle in cycles
                    ]
                },
            )
