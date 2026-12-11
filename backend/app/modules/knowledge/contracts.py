"""Public contracts of the ``knowledge`` module.

Other modules may import **only** this file (see ``_template/README.md``). It
exposes the read-only view of the knowledge graph that planning/tutoring code
needs: node identity, prerequisite closure and stage-scoped node ids.

The authoritative "is the prerequisite satisfied?" decision lives in
``SchedulerKernel.prereq_gap()`` (6.2.2 / 987-1013); this module only supplies
edges and never evaluates mastery.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from uuid import UUID

from app.kernel.contracts.context import RequestContext


@dataclass(frozen=True, slots=True)
class KnowledgeNodeInfo:
    """Immutable snapshot of one knowledge node for cross-module use."""

    node_id: UUID
    stage_tag: str
    subject: str
    code: str
    name: str
    parent_id: UUID | None
    #: ``public``（共享图谱）或 ``course``（某空间课程私有节点）。
    scope: str = "public"
    #: 课程节点所属空间；公共节点为 ``None``。调用方据此做空间隔离判定。
    space_id: UUID | None = None
    #: 课程节点所属课程；公共节点为 ``None``。
    topic_id: UUID | None = None


class KnowledgeGraphService(ABC):
    """Read-only knowledge graph facade registered on ``ModuleContext``."""

    @abstractmethod
    async def get_node(
        self,
        ctx: RequestContext,
        node_id: UUID,
    ) -> KnowledgeNodeInfo:
        """Return one node visible in ``ctx.space_id``.

        Raises:
            NotFound: node missing, or hidden by a ``remove`` space override.
        """

    @abstractmethod
    async def prerequisite_ids(
        self,
        ctx: RequestContext,
        node_id: UUID,
        *,
        max_depth: int = 3,
        graph_version: str | None = None,
    ) -> list[UUID]:
        """Return transitive prerequisites of ``node_id``.

        Only ``relation_type='prerequisite'`` edges are followed, space
        overrides are applied, cycles are skipped and ``max_depth`` truncates
        the walk. The list is ordered by distance from ``node_id`` (nearest
        first) and then by node ``ordinal`` / ``code`` for stable output.

        ``graph_version`` selects the graph version to walk. Omitted means the
        newest version imported for the node's ``stage_tag`` / ``subject`` (the
        same generation ``node_ids_for_stage`` returns), which keeps
        planning/tutoring on the current graph right after a newer version was
        imported. When an explicit version is given and ``node_id`` belongs to
        another version, the same ``(stage_tag, code)`` row of that version is
        used as the starting point, which keeps old versions readable after a
        newer version has been imported. A code missing from the requested
        (implicit) newest version degrades to the node's own version; an
        explicit unknown version raises ``NotFound``. Edges never cross
        versions.
        """

    @abstractmethod
    async def node_ids_for_stage(
        self,
        ctx: RequestContext,
        stage_tag: str,
        *,
        subject: str | None = None,
        graph_version: str | None = None,
    ) -> list[UUID]:
        """Return node ids of one stage (optionally one subject).

        Nodes removed for ``ctx.space_id`` are excluded; ``add`` overrides are
        honoured. Ordering is ``ordinal`` / ``code``.

        ``graph_version`` restricts the answer to one graph version. Omitted
        means the latest version imported for that stage (plus unversioned
        rows, so manually created nodes never disappear), which keeps the
        planning/tutoring callers on the current graph after a new version was
        imported. An explicit value returns exactly that version, allowing
        historical graphs to be inspected.
        """


__all__ = ["KnowledgeGraphService", "KnowledgeNodeInfo"]

@dataclass(frozen=True, slots=True)
class NewKnowledgeNode:
    """One node a writer wants to create or update.

    ``scope`` selects the identity key:

    * ``public`` (default) — ``(stage_tag, subject, code)``; the shared graph.
    * ``course`` — ``(space_id, topic_id, code)``; ``space_id`` falls back to
      ``ctx.space_id`` when omitted. Curriculum passes its topic id so two
      courses can reuse one code without overwriting each other.
    """

    stage_tag: str
    subject: str
    code: str
    name: str
    parent_id: UUID | None = None
    source_ref: str | None = None
    summary: str | None = None
    difficulty: int | None = None
    scope: str = "public"
    space_id: UUID | None = None
    topic_id: UUID | None = None


@dataclass(frozen=True, slots=True)
class NewKnowledgeEdge:
    """One prerequisite edge a writer wants to create or update."""

    from_node_id: UUID
    to_node_id: UUID
    relation_type: str = "prerequisite"
    weight: float = 1.0


class KnowledgeGraphWriter(ABC):
    """Write side of the knowledge graph, for modules that build curricula.

    Registered on ``ModuleContext`` next to :class:`KnowledgeGraphService`.
    Callers must pass the request context: every write is scoped to
    ``ctx.space_id`` and every edge write is rejected when it would introduce
    a cycle.
    """

    @abstractmethod
    async def upsert_nodes(
        self,
        ctx: RequestContext,
        nodes: Sequence[NewKnowledgeNode],
    ) -> list[UUID]:
        """Create or update nodes, returning ids in input order.

        Idempotent on the scope-dependent key:

        * public rows: ``(stage_tag, subject, code)`` — writing the same code
          twice updates the existing row instead of adding a second;
        * course rows: ``(space_id, topic_id, code)`` — another topic with the
          same code gets its own row and is never overwritten or deleted.
        """

    @abstractmethod
    async def upsert_prerequisite_edges(
        self,
        ctx: RequestContext,
        edges: Sequence[NewKnowledgeEdge],
    ) -> int:
        """Create or update prerequisite edges, returning the affected count.

        Raises:
            ValidationFailed: with ``code='prerequisite_cycle'`` when the
                resulting graph would contain a cycle.
        """

    @abstractmethod
    async def validate_acyclic(
        self,
        ctx: RequestContext,
        node_ids: Sequence[UUID],
    ) -> None:
        """Raise ``ValidationFailed(code='prerequisite_cycle')`` on a cycle."""


# --------------------------------------------------------------- graph algorithms
# Re-exported so other modules can use the deterministic DAG helpers without
# importing this module's internals (``check_boundaries.py`` allows only this
# file across module borders). They are pure functions over plain ids.
    @abstractmethod
    async def delete_by_source(self, ctx: RequestContext, source_ref: str) -> int:
        """Delete every node whose ``source_ref`` matches, plus their edges.

        Used to undo a bulk import when the owning record is removed (e.g. a
        deleted curriculum topic). Course rows owned by another space are never
        matched, so deleting one topic cannot touch a parallel course that
        reuses the same ``code``. Returns the number of nodes deleted.
        """


from app.modules.knowledge.graph_algo import (  # noqa: E402
    CycleDetected,
    dependency_depth,
    detect_cycles,
    learning_path,
    topological_sort,
)

__all__ = [
    "CycleDetected",
    "KnowledgeGraphService",
    "KnowledgeGraphWriter",
    "KnowledgeNodeInfo",
    "NewKnowledgeEdge",
    "NewKnowledgeNode",
    "dependency_depth",
    "detect_cycles",
    "learning_path",
    "topological_sort",
]
