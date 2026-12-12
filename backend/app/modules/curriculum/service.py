"""Curriculum service: topic -> outline -> knowledge graph -> study path.

This module owns no learning engine. Mastery estimation, selection, spacing
and tutoring all live elsewhere; curriculum only converts an unfamiliar topic
into nodes and prerequisite edges the rest of the system already understands.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Sequence
from uuid import UUID, uuid4

from sqlalchemy import (
    DateTime,
    Integer,
    String,
    Uuid,
    column,
    delete,
    func,
    or_,
    select,
    table,
)

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMClient, Message, TaskType
from app.kernel.contracts.selector import (
    QuestionCandidate,
    QuestionSelector,
    SelectionLimits,
)
from app.kernel.db.database import Database
from app.kernel.db.types import JSONB
from app.kernel.errors import Conflict, NotFound, ServiceNotFound, ValidationFailed
from app.modules.attempts.contracts import KnowledgeStateService
from app.modules.identity.contracts import IdentityService
from app.modules.curriculum.models import (
    CurriculumJob,
    CurriculumOutline,
    CurriculumTopic,
)
from app.modules.curriculum.progress import (
    SOURCE_STATES,
    SOURCE_UNAVAILABLE,
    SOURCE_UNMAPPED,
    first_unmastered,
    is_mastered,
)
from app.modules.curriculum.prompts import PROMPT_VERSION, build_outline_messages
from app.modules.curriculum.schemas import (
    CourseNextNode,
    CourseNextProgress,
    CourseNextQuestion,
    CourseNextResponse,
    CourseNextResume,
    CourseNextSource,
    MaterializeResponse,
    Outline,
    OutlineResponse,
    PathNode,
    PathResponse,
    TopicCreateRequest,
    TopicListResponse,
    TopicResponse,
)
from app.modules.questions.contracts import QuestionBankService
from app.modules.curriculum.validation import OutlineInvalid, validate_outline
from app.modules.knowledge.contracts import (
    KnowledgeGraphWriter,
    NewKnowledgeEdge,
    NewKnowledgeNode,
)
from app.modules.knowledge.contracts import dependency_depth, learning_path

logger = logging.getLogger(__name__)

MAX_GENERATE_ATTEMPTS = 2
RAW_EXCERPT = 400

#: 大纲 JSON 通常 1.5k–3k tokens；沿用空间默认 800 会被截断，落成
#: ``outline_unparseable``（2026-12-12 初中空间实测：模型答了 36s 但 JSON 半截）。
#: 这里显式要一个足够的上限，qwen-plus 等模型均支持 ≥4k 输出。
OUTLINE_MAX_TOKENS = 4096

#: A node counts as "already mastered" only with at least two independent
#: evidence samples (the estimator's provisional threshold) and a posterior at
#: or above this probability. One lucky answer must not skip a prerequisite.
COURSE_MASTERY_MIN_SAMPLES = 2
COURSE_MASTERY_THRESHOLD = 0.60
DEFAULT_NEXT_QUESTION_LIMIT = 3

#: Read-only Core mirrors (same pattern as planning's ``ATTEMPT_EVENTS_READ``):
#: curriculum resolves a course node, its textbook chunks and its approved
#: question mapping, but never imports ``knowledge``/``ingestion`` internals or
#: queries the ``questions`` table. Question visibility stays in the
#: ``QuestionBankService`` contract.
_COURSE_NODE_READ = table(
    "knowledge_nodes",
    column("id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
    column("topic_id", Uuid(as_uuid=True)),
    column("code", String(160)),
)
_CHUNK_LINK_READ = table(
    "knowledge_chunk_links",
    column("id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
    column("chunk_id", Uuid(as_uuid=True)),
    column("node_id", Uuid(as_uuid=True)),
)
_CHUNK_READ = table(
    "knowledge_chunks",
    column("id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
    column("title", String(512)),
    column("source_version", String(64)),
    column("source_page", Integer),
    column("source_bbox", JSONB),
    column("locator_precision", String(16)),
)
_NODE_QUESTION_READ = table(
    "knowledge_node_questions",
    column("node_id", Uuid(as_uuid=True)),
    column("question_id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
    column("review_status", String(16)),
    column("locator", String(512)),
)
#: 删除课程时判断节点是否被别的课程共享（只读 id/topic_id）。
_NODE_OWNER_READ = table(
    "knowledge_nodes",
    column("id", Uuid(as_uuid=True)),
    column("topic_id", Uuid(as_uuid=True)),
)
#: Z2「恢复本人上次节点」：只读 ``tutor_sessions`` 的 node_id / 更新时间，
#: 不 import tutor 模块内部（会话归属仍由 tutor 自己负责）。
_SESSION_READ = table(
    "tutor_sessions",
    column("id", Uuid(as_uuid=True)),
    column("space_id", Uuid(as_uuid=True)),
    column("user_id", Uuid(as_uuid=True)),
    column("node_id", Uuid(as_uuid=True)),
    column("updated_at", DateTime(timezone=True)),
)

#: Presentation preferences. These only change ``reason`` wording; node choice
#: and question selection never read them.
STYLE_HINTS: dict[str, str] = {
    "concise": "讲解从简，先给结论再给要点。",
    "detailed": "按概念、示例、易错点展开讲解。",
    "socratic": "用提问引导，先让学生说出自己的思路。",
    "exam": "围绕考点与常见题型组织讲解。",
}


def _chunk_locator(page: int | None, precision: str, title: str | None) -> str | None:
    """Human-readable locator; never upgrades a page locator to a fake bbox."""

    if page is not None:
        return f"p.{page}" + (" (bbox)" if precision == "bbox" else "")
    return title or None


def _strip_fences(text: str) -> str:
    """Remove a surrounding json fence when the model adds one anyway."""

    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    lines = stripped.splitlines()
    if lines and lines[0].startswith("```"):
        lines = lines[1:]
    if lines and lines[-1].strip() == "```":
        lines = lines[:-1]
    return "\n".join(lines).strip()


class CurriculumService:
    """Owns curriculum topics; delegates all graph work to ``knowledge``."""

    def __init__(self, db: Database, services: object | None = None) -> None:
        self._db = db
        self._services = services

    # ------------------------------------------------------------------ topics
    async def create_topic(
        self, ctx: RequestContext, req: TopicCreateRequest
    ) -> TopicResponse:
        space_id = self._require_space(ctx)
        # 空间的学段是权威口径：前端写死 college 时这里拦下，别种下学段错位的课。
        identity = self._optional_service(IdentityService)
        if identity is not None:
            info = await identity.get_space(ctx, space_id)
            if info.stage_tag != req.stage_tag:
                raise ValidationFailed(
                    code="stage_mismatch",
                    message="课程学段与空间学段不一致",
                    details={
                        "space_stage_tag": info.stage_tag,
                        "requested_stage_tag": req.stage_tag,
                    },
                )
        topic = CurriculumTopic(
            id=uuid4(),
            space_id=space_id,
            created_by=ctx.user_id,
            title=req.title.strip(),
            stage_tag=req.stage_tag,
            subject=req.subject,
            goal=req.goal,
            status="draft",
            graph_version=0,
        )
        async with self._db.session() as session:
            session.add(topic)
            await session.commit()
            await session.refresh(topic)
            return TopicResponse.model_validate(topic)

    async def list_topics(self, ctx: RequestContext) -> TopicListResponse:
        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            rows = (
                await session.scalars(
                    select(CurriculumTopic)
                    .where(CurriculumTopic.space_id == space_id)
                    .order_by(CurriculumTopic.created_at.desc())
                )
            ).all()
        return TopicListResponse(
            items=[TopicResponse.model_validate(row) for row in rows],
            total=len(rows),
        )

    async def get_topic(self, ctx: RequestContext, topic_id: UUID) -> TopicResponse:
        topic = await self._load_topic(ctx, topic_id)
        return TopicResponse.model_validate(topic)

    async def delete_topic(self, ctx: RequestContext, topic_id: UUID) -> None:
        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            topic = await session.scalar(
                select(CurriculumTopic).where(
                    CurriculumTopic.id == topic_id,
                    CurriculumTopic.space_id == space_id,
                )
            )
            if topic is None:
                raise NotFound("curriculum_topic_not_found", "学习主题不存在")
            await session.execute(
                delete(CurriculumJob).where(CurriculumJob.topic_id == topic_id)
            )
            await session.execute(
                delete(CurriculumOutline).where(CurriculumOutline.topic_id == topic_id)
            )
            version = topic.graph_version
            node_map = dict(topic.node_map) if isinstance(topic.node_map, dict) else {}
            await session.delete(topic)
            await session.commit()

        # Materialised nodes are ordinary graph rows; drop them too or they
        # outlive the topic and pollute later learning paths. 但别的课程共享的
        # 节点不能带走（同 stage/subject + 同 code 会复用同一行）。
        if version > 0 and not await self._nodes_shared(node_map, topic_id):
            try:
                await self._writer().delete_by_source(ctx, f"curriculum:{topic_id}")
            except Exception:  # noqa: BLE001 - the topic row is already gone
                logger.exception("删除课程图谱节点失败 topic=%s", topic_id)

    # ---------------------------------------------------------------- generate
    async def generate_outline(
        self, ctx: RequestContext, topic_id: UUID
    ) -> OutlineResponse:
        topic = await self._load_topic(ctx, topic_id)
        llm = self._llm_client()
        job_id = await self._open_job(topic_id)
        raw = ""
        try:
            outline, raw, model = await self._ask_model(llm, ctx, topic)
            validate_outline(outline)
            response = await self._store_outline(topic, outline, model)
            await self._close_job(job_id, "done")
            return response
        except OutlineInvalid as exc:
            await self._fail_topic(topic, str(exc))
            await self._close_job(job_id, "failed", str(exc))
            raise ValidationFailed(
                code="invalid_outline",
                message="模型产出的大纲不可用",
                details={"reasons": exc.reasons, "raw_excerpt": raw[:RAW_EXCERPT]},
            ) from exc
        except ValidationFailed as exc:
            # ``_ask_model`` raises this when the model output stays unparseable
            # after the retry. Record the failure before propagating, otherwise
            # the topic stays ``draft`` and the job stays ``running`` forever.
            await self._fail_topic(topic, str(exc))
            await self._close_job(job_id, "failed", str(exc))
            raise
        except Exception as exc:  # noqa: BLE001 - degrade instead of 500
            logger.exception("大纲生成失败")
            await self._fail_topic(topic, str(exc))
            await self._close_job(job_id, "failed", str(exc))
            raise ValidationFailed(
                code="outline_generation_failed",
                message="大纲生成失败，请重试",
                details={"reason": str(exc)[:RAW_EXCERPT]},
            ) from exc

    # ------------------------------------------------------------- materialize
    async def materialize(
        self, ctx: RequestContext, topic_id: UUID
    ) -> MaterializeResponse:
        topic = await self._load_topic(ctx, topic_id)
        outline = await self._latest_outline(topic_id)
        if outline is None:
            raise Conflict("outline_missing", "请先生成大纲")
        writer = self._writer()
        parsed = Outline.model_validate(outline.payload)

        specs = [
            NewKnowledgeNode(
                stage_tag=topic.stage_tag,
                subject=topic.subject,
                code=node.code,
                name=node.name,
                summary=node.summary or None,
                difficulty=node.difficulty,
                source_ref=f"curriculum:{topic.id}",
                # Course nodes are isolated per (space, topic): regenerating or
                # deleting this topic can never touch another course that
                # happens to use the same code.
                scope="course",
                space_id=topic.space_id,
                topic_id=topic.id,
            )
            for node in parsed.nodes
        ]
        node_ids = await writer.upsert_nodes(ctx, specs)
        by_code = {node.code: node_ids[i] for i, node in enumerate(parsed.nodes)}
        edges = [
            NewKnowledgeEdge(from_node_id=by_code[prereq], to_node_id=by_code[node.code])
            for node in parsed.nodes
            for prereq in node.prereqs
            if prereq in by_code and node.code in by_code
        ]
        edges_written = await writer.upsert_prerequisite_edges(ctx, edges)

        async with self._db.session() as session:
            row = await session.get(CurriculumTopic, topic_id)
            if row is not None:
                row.status = "ready"
                row.error = None
                row.graph_version = (row.graph_version or 0) + 1
                # 大纲 code -> 落图节点 id；学习路径/next 读它判断「哪些 code 已进图谱」。
                row.node_map = {
                    node.code: str(node_id)
                    for node, node_id in zip(parsed.nodes, node_ids, strict=False)
                }
                await session.commit()
                version = row.graph_version
            else:  # pragma: no cover - deleted concurrently
                version = 0
        return MaterializeResponse(
            topic_id=topic_id,
            nodes_written=len(node_ids),
            edges_written=edges_written,
            graph_version=version,
        )

    # ------------------------------------------------------------ study path
    async def learning_path(
        self,
        ctx: RequestContext,
        topic_id: UUID,
        target_codes: Sequence[str] | None = None,
    ) -> PathResponse:
        topic = await self._load_topic(ctx, topic_id)
        outline = await self._latest_outline(topic_id)
        if outline is None:
            raise Conflict("outline_missing", "请先生成大纲")
        parsed = Outline.model_validate(outline.payload)
        codes = [node.code for node in parsed.nodes]
        targets = list(target_codes) if target_codes else list(codes)
        edges = [
            (prereq, node.code) for node in parsed.nodes for prereq in node.prereqs
        ]
        ordered = learning_path(targets, codes, edges)
        depth = dependency_depth(codes, edges) if codes else {}
        lookup = {node.code: node for node in parsed.nodes}
        node_ids = self._path_node_ids(topic, ordered)
        mastery_source, states = await self._path_states(ctx, node_ids)
        counts = await self._path_question_counts(ctx, node_ids)
        mastered: dict[str, bool] = {}
        nodes: list[PathNode] = []
        for code in ordered:
            if code not in lookup:
                continue
            node_id = node_ids.get(code)
            view = states.get(node_id) if node_id is not None else None
            prob = getattr(view, "mastery_prob", None) if view is not None else None
            level = getattr(view, "mastery_level", None) if view is not None else None
            samples = getattr(view, "independent_sample_count", None) if view is not None else None
            mastered[code] = is_mastered(prob, samples)
            nodes.append(
                PathNode(
                    code=code,
                    name=lookup[code].name,
                    difficulty=lookup[code].difficulty,
                    depth=depth.get(code, 0),
                    knowledge_point_id=node_id,
                    mastery_level=level if isinstance(level, str) else None,
                    mastery_prob=float(prob) if prob is not None else None,
                    mastered=mastered[code],
                    question_count=counts.get(node_id, 0) if node_id is not None else 0,
                )
            )
        return PathResponse(
            topic_id=topic.id,
            ordered_codes=list(ordered),
            nodes=nodes,
            total=len(nodes),
            mastery_source=mastery_source,
            start_code=first_unmastered([node.code for node in nodes], mastered),
        )

    # ----------------------------------------------------- course next step
    async def course_next(
        self,
        ctx: RequestContext,
        topic_id: UUID,
        *,
        style: str | None = None,
        question_limit: int = DEFAULT_NEXT_QUESTION_LIMIT,
    ) -> CourseNextResponse:
        """Read-only "what to learn next" card for the course page.

        Everything is derived from rows already in the database:

        * the ordered path comes from the stored outline (same helper as
          :meth:`learning_path`);
        * ``completed``/start node come from persisted independent evidence
          (``KnowledgeStateService``), never from process memory, so a refresh
          or a reload yields the same answer;
        * textbook provenance comes from ``knowledge_chunk_links`` /
          ``knowledge_chunks``;
        * questions come from the approved node mapping and are filtered by the
          shared AQSE selector (``QuestionSelector``).

        ``style`` only rewrites ``reason``; it cannot move the node or change
        the question set.
        """

        topic = await self._load_topic(ctx, topic_id)
        outline = await self._latest_outline(topic_id)
        if outline is None:
            raise Conflict("outline_missing", "请先生成大纲")
        parsed = Outline.model_validate(outline.payload)
        codes = [node.code for node in parsed.nodes]
        code_set = set(codes)
        edges = [(prereq, node.code) for node in parsed.nodes for prereq in node.prereqs]
        ordered = [code for code in learning_path(codes, codes, edges) if code in code_set]
        lookup = {node.code: node for node in parsed.nodes}

        node_ids = await self._course_node_ids(ctx, topic.id)
        states = await self._course_states(ctx, node_ids)
        mastered = {
            code
            for code, node_id in node_ids.items()
            if self._is_mastered(states.get(node_id))
        }
        total = len(ordered)
        completed = sum(1 for code in ordered if code in mastered)

        next_code = next((code for code in ordered if code not in mastered), None)
        next_node: CourseNextNode | None = None
        sources: list[CourseNextSource] = []
        questions: list[CourseNextQuestion] = []
        gap_reason: str | None = None

        if next_code is not None:
            node = lookup[next_code]
            position = ordered.index(next_code) + 1
            node_id = node_ids.get(next_code)
            next_node = CourseNextNode(
                node_id=node_id,
                code=node.code,
                name=node.name,
                summary=node.summary or None,
                difficulty=node.difficulty,
                position=position,
            )
            if node_id is not None:
                sources = await self._node_sources(ctx, node_id)
            questions, gap_reason = await self._node_questions(
                ctx, topic, next_code, node_id, question_limit
            )

        reason = self._next_reason(
            next_node,
            skipped=(next_node.position - 1) if next_node is not None else completed,
            total=total,
            style=style,
            gap_reason=gap_reason,
        )
        normalized_style = self._normalize_style(style)
        resume = await self._resume_node(ctx, ordered, lookup, node_ids)
        progress = CourseNextProgress(
            completed=completed,
            total=total,
            current=next_code,
            percent=int(round(completed * 100 / total)) if total else 0,
            # 有掌握进度，或者有「上次学到的节点」→ 这次算恢复，不算从头开始。
            resumed=completed > 0 or resume is not None,
        )
        return CourseNextResponse(
            topic_id=topic.id,
            graph_version=topic.graph_version,
            next_node=next_node,
            reason=reason,
            sources=sources,
            questions=questions,
            content_gap=gap_reason is not None,
            content_gap_reason=gap_reason,
            progress=progress,
            resume=resume,
            style=normalized_style,
        )

        # ------------------------------------------------------- path helpers
    def _path_node_ids(self, topic: CurriculumTopic, codes: list[str]) -> dict[str, UUID]:
        """大纲 code → 图谱节点 id；坏条目/过期 code 一律当作未映射。"""

        raw = getattr(topic, "node_map", None)
        if not isinstance(raw, dict) or not raw:
            return {}
        out: dict[str, UUID] = {}
        for code in codes:
            value = raw.get(code)
            if value is None:
                continue
            try:
                out[code] = value if isinstance(value, UUID) else UUID(str(value))
            except (ValueError, TypeError):
                continue
        return out

    async def _nodes_shared(self, node_map: dict[str, object], topic_id: UUID) -> bool:
        """这些节点是否还被别的课程引用（被引用就跳过删除）。

        以 ``curriculum_topics.node_map`` 为唯一事实源：真实部署里节点行与映射
        同源，单测里图谱写入器是假体、没有 ``knowledge_nodes`` 行，但 node_map
        照样落库，因此这里不查图谱表。
        """

        ids = set()
        for value in node_map.values():
            try:
                ids.add(value if isinstance(value, UUID) else UUID(str(value)))
            except (ValueError, TypeError):
                continue
        if not ids:
            return False
        async with self._db.session() as session:
            rows = (
                await session.scalars(
                    select(CurriculumTopic.node_map).where(
                        CurriculumTopic.id != topic_id
                    )
                )
            ).all()
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            for value in raw.values():
                try:
                    other = value if isinstance(value, UUID) else UUID(str(value))
                except (ValueError, TypeError):
                    continue
                if other in ids:
                    return True
        return False

    async def _path_question_counts(
        self, ctx: RequestContext, node_ids: dict[str, UUID]
    ) -> dict[UUID, int]:
        """每个节点已审核题数（一次查询）；读失败按 0 处理，避免整页 500。"""

        if not node_ids:
            return {}
        space_id = self._require_space(ctx)
        try:
            async with self._db.session() as session:
                rows = (
                    await session.execute(
                        select(
                            _NODE_QUESTION_READ.c.node_id,
                            func.count(_NODE_QUESTION_READ.c.question_id),
                        )
                        .where(
                            _NODE_QUESTION_READ.c.space_id == space_id,
                            _NODE_QUESTION_READ.c.review_status == "approved",
                            _NODE_QUESTION_READ.c.node_id.in_(
                                list(dict.fromkeys(node_ids.values()))
                            ),
                        )
                        .group_by(_NODE_QUESTION_READ.c.node_id)
                    )
                ).all()
        except Exception:  # noqa: BLE001 - 计数失败不影响路径本身
            logger.warning("统计节点题数失败，按 0 处理", exc_info=True)
            return {}
        return {node_id: int(count) for node_id, count in rows}

    async def _path_states(
        self, ctx: RequestContext, node_ids: dict[str, UUID]
    ) -> tuple[str, dict[UUID, object]]:
        """读本人掌握状态；服务缺失/出错时返回 unavailable，而不是「全部未掌握」。"""

        if not node_ids:
            return SOURCE_UNMAPPED, {}
        if ctx.user_id is None:
            return SOURCE_UNAVAILABLE, {}
        service = self._optional_service(KnowledgeStateService)
        if service is None:
            return SOURCE_UNAVAILABLE, {}
        wanted = tuple(dict.fromkeys(node_ids.values()))
        try:
            views = await service.list_states(
                ctx, ctx.user_id, knowledge_point_ids=wanted
            )
        except Exception:  # noqa: BLE001 - 读失败不假装没学过
            logger.warning("读取学习状态失败，路径标记为 unavailable", exc_info=True)
            return SOURCE_UNAVAILABLE, {}
        states: dict[UUID, object] = {}
        for view in views:
            point_id = getattr(view, "knowledge_point_id", None)
            if point_id is not None:
                states[point_id] = view
        return SOURCE_STATES, states

    # ----------------------------------------------------- course-next helpers
    async def _resume_node(
        self,
        ctx: RequestContext,
        ordered: list[str],
        lookup: dict[str, object],
        node_ids: dict[str, UUID],
    ) -> CourseNextResume | None:
        """Z2：本人上次在这个主题里学过的节点。

        来源是已落库的 ``tutor_sessions``（node_id + updated_at），因此刷新、
        换设备、重进页面都能恢复；只按 (space, user) 过滤，绝不跨人/跨空间。
        节点不在当前大纲里（换了版本）时返回 ``None``，而不是指向野节点。
        """

        user_id = ctx.user_id
        space_id = self._require_space(ctx)
        if user_id is None or not node_ids:
            return None
        by_node = {node_id: code for code, node_id in node_ids.items()}
        async with self._db.session() as session:
            row = (
                await session.execute(
                    select(
                        _SESSION_READ.c.id,
                        _SESSION_READ.c.node_id,
                        _SESSION_READ.c.updated_at,
                    )
                    .where(
                        _SESSION_READ.c.space_id == space_id,
                        _SESSION_READ.c.user_id == user_id,
                        _SESSION_READ.c.node_id.in_(list(by_node)),
                    )
                    .order_by(
                        _SESSION_READ.c.updated_at.desc(),
                        _SESSION_READ.c.id.desc(),
                    )
                    .limit(1)
                )
            ).first()
        if row is None or row.node_id not in by_node:
            return None
        code = by_node[row.node_id]
        if code not in lookup or code not in ordered:
            return None
        node = lookup[code]
        return CourseNextResume(
            code=code,
            name=str(getattr(node, "name", code)),
            position=ordered.index(code) + 1,
            session_id=row.id,
            last_active_at=row.updated_at,
        )

    async def _course_node_ids(
        self, ctx: RequestContext, topic_id: UUID
    ) -> dict[str, UUID]:
        """Map outline code → materialised course node id for this topic."""

        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            rows = (
                await session.execute(
                    select(_COURSE_NODE_READ.c.code, _COURSE_NODE_READ.c.id)
                    .where(
                        _COURSE_NODE_READ.c.space_id == space_id,
                        _COURSE_NODE_READ.c.topic_id == topic_id,
                    )
                    .order_by(_COURSE_NODE_READ.c.code)
                )
            ).all()
        return {code: node_id for code, node_id in rows}

    async def _course_states(
        self, ctx: RequestContext, node_ids: dict[str, UUID]
    ) -> dict[UUID, object]:
        if not node_ids or ctx.user_id is None:
            return {}
        service = self._optional_service(KnowledgeStateService)
        if service is None:
            return {}
        try:
            views = await service.list_states(
                ctx,
                ctx.user_id,
                knowledge_point_ids=tuple(dict.fromkeys(node_ids.values())),
            )
        except Exception:  # noqa: BLE001 - a read miss degrades to "no evidence"
            logger.warning("读取学习状态失败，按无证据处理", exc_info=True)
            return {}
        result: dict[UUID, object] = {}
        for view in views:
            point_id = getattr(view, "knowledge_point_id", None)
            if point_id is not None:
                result[point_id] = view
        return result

    @staticmethod
    def _is_mastered(state: object | None) -> bool:
        if state is None:
            return False
        samples = int(getattr(state, "independent_sample_count", 0) or 0)
        mastery = float(getattr(state, "mastery_prob", 0.0) or 0.0)
        return samples >= COURSE_MASTERY_MIN_SAMPLES and mastery >= COURSE_MASTERY_THRESHOLD

    async def _node_sources(
        self, ctx: RequestContext, node_id: UUID
    ) -> list[CourseNextSource]:
        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            chunk_ids = (
                await session.scalars(
                    select(_CHUNK_LINK_READ.c.chunk_id)
                    .where(
                        _CHUNK_LINK_READ.c.space_id == space_id,
                        _CHUNK_LINK_READ.c.node_id == node_id,
                    )
                    .order_by(_CHUNK_LINK_READ.c.id)
                )
            ).all()
            if not chunk_ids:
                return []
            rows = (
                await session.execute(
                    select(
                        _CHUNK_READ.c.id,
                        _CHUNK_READ.c.title,
                        _CHUNK_READ.c.source_version,
                        _CHUNK_READ.c.source_page,
                        _CHUNK_READ.c.source_bbox,
                        _CHUNK_READ.c.locator_precision,
                    )
                    .where(
                        _CHUNK_READ.c.space_id == space_id,
                        _CHUNK_READ.c.id.in_(chunk_ids),
                    )
                    .order_by(_CHUNK_READ.c.id)
                )
            ).all()
        sources: list[CourseNextSource] = []
        for chunk_id, title, version, page, bbox, precision in rows:
            page_value = int(page) if page is not None else None
            sources.append(
                CourseNextSource(
                    chunk_id=chunk_id,
                    locator=_chunk_locator(page_value, precision or "", title),
                    href=f"/library/search?chunk={chunk_id}",
                    page=page_value,
                    bbox=list(bbox) if bbox else None,
                    precision=precision or "page",
                    source_version=version,
                    title=title,
                )
            )
        return sources

    async def _node_questions(
        self,
        ctx: RequestContext,
        topic: CurriculumTopic,
        code: str,
        node_id: UUID | None,
        limit: int,
    ) -> tuple[list[CourseNextQuestion], str | None]:
        """Return (student-safe questions, content-gap reason) for one node."""

        if node_id is None:
            return [], "课程节点尚未物化，无法定位题目"
        bank = self._optional_service(QuestionBankService)
        if bank is None:
            return [], "题库服务未注册，暂时无法取题"
        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            mapped = (
                await session.scalars(
                    select(_NODE_QUESTION_READ.c.question_id)
                    .where(
                        _NODE_QUESTION_READ.c.node_id == node_id,
                        _NODE_QUESTION_READ.c.review_status == "approved",
                        or_(
                            _NODE_QUESTION_READ.c.space_id.is_(None),
                            _NODE_QUESTION_READ.c.space_id == space_id,
                        ),
                    )
                    .order_by(_NODE_QUESTION_READ.c.question_id)
                )
            ).all()
        infos: dict[UUID, object] = {}
        if mapped:
            for question_id in mapped:
                try:
                    infos[question_id] = await bank.get_question(ctx, question_id)
                except Exception:  # noqa: BLE001 - invisible/removed questions are skipped
                    continue
        else:
            # A2 的 knowledge_node_questions 映射为空时，回退到题目自身的
            # knowledge_point_ids（Wave 2-E 批量映射的产物），否则导入题只能
            # 靠人工二次建映射才能进入课程 next。
            try:
                fallback = await bank.list_candidates(
                    ctx,
                    stage_tag=topic.stage_tag,
                    knowledge_point_ids=(node_id,),
                    limit=max(1, min(limit * 10, 50)),
                )
            except Exception:  # noqa: BLE001 - a read miss degrades to "no content"
                fallback = []
            # 回退路径必须与 A2 审核语义对齐：只展示公共/本空间且已发布的题，
            # 空间草稿、个人题、未发布公共题不得进入课程 next。
            infos = {
                info.question_id: info
                for info in fallback
                if getattr(info, "scope", None) in {"public", "space"}
                and getattr(info, "status", None) == "published"
            }
        if not infos:
            return [], "映射的题目不存在或当前账号不可见"

        candidates = [
            QuestionCandidate(
                question_id=question_id,
                difficulty=(
                    float(info.difficulty)
                    if getattr(info, "difficulty", None) is not None
                    else 0.5
                ),
                knowledge_point_ids=(node_id,),
                stage_tag=getattr(info, "stage_tag", None),
                quality_grade=getattr(info, "quality_grade", None),
                statistical_difficulty=getattr(
                    info, "statistical_difficulty", None
                ),
            )
            for question_id, info in infos.items()
        ]
        selected_ids = await self._select_questions(ctx, candidates, limit)
        if not selected_ids:
            return [], "题目未通过质量、难度或先修筛选"
        return [
            CourseNextQuestion(
                question_id=question_id,
                version=int(infos[question_id].version),
                stem=infos[question_id].stem,
                question_type=infos[question_id].question_type,
                difficulty=infos[question_id].difficulty,
                quality_grade=infos[question_id].quality_grade,
            )
            for question_id in selected_ids
            if question_id in infos
        ], None

    async def _select_questions(
        self,
        ctx: RequestContext,
        candidates: list[QuestionCandidate],
        limit: int,
    ) -> list[UUID]:
        """AQSE selection when wired; deterministic fallback otherwise."""

        limit = max(1, int(limit))
        selector = self._optional_service(QuestionSelector)
        if selector is not None:
            selected = await selector.select(
                ctx,
                candidates,
                limits=SelectionLimits(
                    count=limit,
                    require_stage_match=True,
                    extra={"task_type": "new"},
                ),
            )
            return [item.question_id for item in selected[:limit]]
        # No selector registered (minimal embedded app): keep the same
        # deterministic order for repeated calls.
        rank = {"A": 0, "B": 1, "C": 2}
        ordered = sorted(
            candidates,
            key=lambda item: (
                rank.get((item.quality_grade or "").upper(), 3),
                item.difficulty,
                str(item.question_id),
            ),
        )
        return [item.question_id for item in ordered[:limit]]

    @staticmethod
    def _normalize_style(style: str | None) -> str | None:
        if not isinstance(style, str):
            return None
        candidate = style.strip().lower()
        return candidate if candidate in STYLE_HINTS else None

    def _next_reason(
        self,
        next_node: CourseNextNode | None,
        *,
        skipped: int,
        total: int,
        style: str | None,
        gap_reason: str | None,
    ) -> str:
        if next_node is None:
            reason = "全部节点已有独立掌握证据，可直接进入复习或综合练习。"
        else:
            parts = [f"下一步学习「{next_node.name}」（{next_node.position}/{total}）。"]
            if skipped > 0:
                parts.append(f"先修的 {skipped} 个节点已掌握，已跳过。")
            else:
                parts.append("当前没有先修的独立掌握证据，从第一节点开始。")
            normalized = self._normalize_style(style)
            if normalized in ("detailed", "socratic") and next_node.summary:
                parts.append(f"本节要点：{next_node.summary}")
            if normalized is not None:
                parts.append(STYLE_HINTS[normalized])
            reason = " ".join(parts)
        if gap_reason is not None:
            reason = f"{reason} 暂无可用题目：{gap_reason}。"
        return reason

    def _optional_service(self, contract: type) -> object | None:
        """Resolve an optional cross-module contract; absence degrades safely."""

        services = self._services
        if services is None:
            return None
        try:
            impl = services.get(contract, requester="curriculum")
        except Exception:  # noqa: BLE001 - optional collaborator
            return None
        return impl if isinstance(impl, contract) else None

    # --------------------------------------------------------------- internals
    def _require_space(self, ctx: RequestContext) -> UUID:
        if ctx.space_id is None:
            raise ValidationFailed("space_required", "缺少 space 上下文")
        return ctx.space_id

    async def _load_topic(
        self, ctx: RequestContext, topic_id: UUID
    ) -> CurriculumTopic:
        space_id = self._require_space(ctx)
        async with self._db.session() as session:
            topic = await session.scalar(
                select(CurriculumTopic).where(
                    CurriculumTopic.id == topic_id,
                    CurriculumTopic.space_id == space_id,
                )
            )
        if topic is None:
            raise NotFound("curriculum_topic_not_found", "学习主题不存在")
        return topic

    async def _latest_outline(self, topic_id: UUID) -> CurriculumOutline | None:
        async with self._db.session() as session:
            return await session.scalar(
                select(CurriculumOutline)
                .where(CurriculumOutline.topic_id == topic_id)
                .order_by(CurriculumOutline.version.desc())
                .limit(1)
            )

    async def _ask_model(
        self, llm: LLMClient, ctx: RequestContext, topic: CurriculumTopic
    ) -> tuple[Outline, str, str | None]:
        messages = [
            Message(role=item["role"], content=item["content"])
            for item in build_outline_messages(
                title=topic.title,
                stage_tag=topic.stage_tag,
                subject=topic.subject,
                goal=topic.goal,
            )
        ]
        last_raw = ""
        last_error: Exception | None = None
        for attempt in range(1, MAX_GENERATE_ATTEMPTS + 1):
            response = await llm.chat(
                ctx,
                messages,
                task_type=TaskType.QUESTION_GEN,
                temperature=0.2,
                max_tokens=OUTLINE_MAX_TOKENS,
            )
            last_raw = response.content or ""
            try:
                payload = json.loads(_strip_fences(last_raw))
                return Outline.model_validate(payload), last_raw, response.model
            except Exception as exc:  # noqa: BLE001 - retry once then fail
                last_error = exc
                logger.warning("大纲第 %s 次解析失败：%s", attempt, exc)
        raise ValidationFailed(
            code="outline_unparseable",
            message="模型输出不是合法大纲 JSON",
            details={"raw_excerpt": last_raw[:RAW_EXCERPT]},
        ) from last_error

    async def _store_outline(
        self, topic: CurriculumTopic, outline: Outline, model: str | None
    ) -> OutlineResponse:
        async with self._db.session() as session:
            current = await session.scalar(
                select(func.max(CurriculumOutline.version)).where(
                    CurriculumOutline.topic_id == topic.id
                )
            )
            version = int(current or 0) + 1
            row = CurriculumOutline(
                id=uuid4(),
                topic_id=topic.id,
                version=version,
                payload=outline.model_dump(),
                model=model,
                prompt_version=PROMPT_VERSION,
            )
            session.add(row)
            stored = await session.get(CurriculumTopic, topic.id)
            if stored is not None:
                stored.status = "ready"
                stored.error = None
                # 新大纲 = 新 code 集合；旧映射必须立刻失效，否则新 code 会
                # 借旧节点报「已掌握」（见 test_regenerate_without_materialize…）。
                stored.node_map = None
            await session.commit()
            await session.refresh(row)
            return OutlineResponse(
                topic_id=topic.id,
                version=row.version,
                title=outline.title,
                nodes=outline.nodes,
                model=row.model,
                prompt_version=row.prompt_version,
                created_at=row.created_at,
            )

    async def _fail_topic(self, topic: CurriculumTopic, error: str) -> None:
        async with self._db.session() as session:
            row = await session.get(CurriculumTopic, topic.id)
            if row is not None:
                row.status = "failed"
                row.error = error[:1000]
                await session.commit()

    async def _open_job(self, topic_id: UUID) -> UUID:
        async with self._db.session() as session:
            job = CurriculumJob(
                id=uuid4(),
                topic_id=topic_id,
                status="running",
                attempts=1,
                started_at=datetime.now(timezone.utc),
            )
            session.add(job)
            await session.commit()
            return job.id

    async def _close_job(
        self, job_id: UUID, status: str, error: str | None = None
    ) -> None:
        async with self._db.session() as session:
            job = await session.get(CurriculumJob, job_id)
            if job is None:
                return
            job.status = status
            job.last_error = error[:1000] if error else None
            job.finished_at = datetime.now(timezone.utc)
            await session.commit()

    def _llm_client(self) -> LLMClient:
        services = self._services
        if services is None:
            raise ServiceNotFound(message="LLMClient 未注册")
        client = services.get(LLMClient, requester="curriculum")
        if client is None:  # pragma: no cover - registry raises first
            raise ServiceNotFound(message="LLMClient 未注册")
        return client

    def _writer(self) -> KnowledgeGraphWriter:
        services = self._services
        if services is None:
            raise ServiceNotFound(message="KnowledgeGraphWriter 未注册")
        writer = services.get(KnowledgeGraphWriter, requester="curriculum")
        if writer is None:  # pragma: no cover
            raise ServiceNotFound(message="KnowledgeGraphWriter 未注册")
        return writer
