"""A2: course/public node isolation, node→question mapping, chunk provenance.

Covers the acceptance items of ``docs/A-后端与学习资源接入.md`` A2:

* two courses that reuse one ``code`` cross-upsert into their own rows and
  deleting one course leaves the other untouched;
* a public concept and a course node may share a ``code``;
* stage/space retrieval hides another space's course node but keeps public
  concepts globally visible;
* node ↔ question mapping is idempotent, reports invalid/missing questions and
  is space isolated;
* scan placeholders never reach the chunk index, Markdown headings report a
  section/page locator (never a fake bbox), and the 20 MiB upload error tells
  the user to split by chapter or enter manually.
"""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.document import DocNode
from app.kernel.db.database import Database
from app.kernel.errors import NotFound
from app.modules.ingestion import repository as ingestion_repo
from app.modules.ingestion.chunking import build_chunks
from app.modules.ingestion.models import KnowledgeChunk, SourceDocument
from app.modules.ingestion.state import PayloadTooLarge
from app.modules.ingestion.upload import assert_upload_allowed
from app.modules.knowledge.contracts import NewKnowledgeNode
from app.modules.knowledge.mapping import (
    KnowledgeNodeQuestionStore,
    QuestionLinkSpec,
)
from app.modules.knowledge.models import KnowledgeNode, KnowledgeNodeQuestion
from app.modules.knowledge.service import SqlKnowledgeGraphService
from app.modules.knowledge.writer import SqlKnowledgeGraphWriter


def ctx(space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=uuid4(),
        space_id=space_id or uuid4(),
        role="teacher",
        request_id="test",
        trace_id="trace",
    )


def course_node(
    *,
    code: str,
    topic_id: UUID,
    space_id: UUID,
    name: str,
    source_ref: str,
    stage_tag: str = "college",
) -> NewKnowledgeNode:
    return NewKnowledgeNode(
        stage_tag=stage_tag,
        subject="math",
        code=code,
        name=name,
        source_ref=source_ref,
        scope="course",
        space_id=space_id,
        topic_id=topic_id,
    )


def public_node(code: str, name: str, *, stage_tag: str = "college") -> NewKnowledgeNode:
    return NewKnowledgeNode(
        stage_tag=stage_tag,
        subject="math",
        code=code,
        name=name,
        source_ref="public-import",
    )


# ---------------------------------------------------------------------------
# Course identity
# ---------------------------------------------------------------------------
async def test_two_courses_same_code_do_not_overwrite_or_delete_each_other(
    db: Database,
) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    ctx_a, ctx_b = ctx(), ctx()
    topic_a, topic_b = uuid4(), uuid4()
    ref_a, ref_b = f"curriculum:{topic_a}", f"curriculum:{topic_b}"

    (id_a,) = await writer.upsert_nodes(
        ctx_a,
        [course_node(code="intro", topic_id=topic_a, space_id=ctx_a.space_id, name="A-导论", source_ref=ref_a)],
    )
    (id_b,) = await writer.upsert_nodes(
        ctx_b,
        [course_node(code="intro", topic_id=topic_b, space_id=ctx_b.space_id, name="B-导论", source_ref=ref_b)],
    )
    assert id_a != id_b

    # Cross upsert: rewriting A must not touch B.
    (id_a_again,) = await writer.upsert_nodes(
        ctx_a,
        [course_node(code="intro", topic_id=topic_a, space_id=ctx_a.space_id, name="A-导论-改", source_ref=ref_a)],
    )
    assert id_a_again == id_a
    async with db.session() as session:
        row_a = await session.get(KnowledgeNode, id_a)
        row_b = await session.get(KnowledgeNode, id_b)
        assert (row_a.name, row_a.source_ref, row_a.topic_id) == ("A-导论-改", ref_a, topic_a)
        assert (row_b.name, row_b.source_ref, row_b.topic_id) == ("B-导论", ref_b, topic_b)
        assert row_a.scope == row_b.scope == "course"

    # Deleting B's course leaves A's node (same code) intact.
    removed = await writer.delete_by_source(ctx_b, ref_b)
    assert removed == 1
    async with db.session() as session:
        assert await session.get(KnowledgeNode, id_a) is not None
        assert await session.get(KnowledgeNode, id_b) is None


async def test_same_space_two_topics_same_code_coexist(db: Database) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    context = ctx()
    topic_a, topic_b = uuid4(), uuid4()
    (id_a,) = await writer.upsert_nodes(
        context,
        [course_node(code="intro", topic_id=topic_a, space_id=context.space_id, name="甲", source_ref=f"curriculum:{topic_a}")],
    )
    (id_b,) = await writer.upsert_nodes(
        context,
        [course_node(code="intro", topic_id=topic_b, space_id=context.space_id, name="乙", source_ref=f"curriculum:{topic_b}")],
    )
    assert id_a != id_b

    await writer.delete_by_source(context, f"curriculum:{topic_a}")
    async with db.session() as session:
        assert await session.get(KnowledgeNode, id_a) is None
        assert await session.get(KnowledgeNode, id_b) is not None


async def test_public_concept_and_course_node_share_a_code(db: Database) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    small = ctx()
    topic_id = uuid4()

    (public_id,) = await writer.upsert_nodes(small, [public_node("intro", "公共导论")])
    (course_id,) = await writer.upsert_nodes(
        small,
        [course_node(code="intro", topic_id=topic_id, space_id=small.space_id, name="课程导论", source_ref=f"curriculum:{topic_id}")],
    )
    assert public_id != course_id

    # Rewriting the public concept keeps both rows independent.
    await writer.upsert_nodes(small, [public_node("intro", "公共导论-改")])
    async with db.session() as session:
        public_row = await session.get(KnowledgeNode, public_id)
        course_row = await session.get(KnowledgeNode, course_id)
        assert (public_row.scope, public_row.name) == ("public", "公共导论-改")
        assert (course_row.scope, course_row.name) == ("course", "课程导论")


# ---------------------------------------------------------------------------
# Retrieval isolation (space + stage)
# ---------------------------------------------------------------------------
async def test_cross_space_and_stage_retrieval_isolation(db: Database) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    graph = SqlKnowledgeGraphService(db)
    ctx_a, ctx_b = ctx(), ctx()
    topic_a, topic_b = uuid4(), uuid4()

    (public_id,) = await writer.upsert_nodes(ctx_a, [public_node("shared", "公共概念")])
    (course_a,) = await writer.upsert_nodes(
        ctx_a,
        [course_node(code="intro", topic_id=topic_a, space_id=ctx_a.space_id, name="A-导论", source_ref=f"curriculum:{topic_a}")],
    )
    (course_b,) = await writer.upsert_nodes(
        ctx_b,
        [course_node(code="intro", topic_id=topic_b, space_id=ctx_b.space_id, name="B-导论", source_ref=f"curriculum:{topic_b}")],
    )
    (high_a,) = await writer.upsert_nodes(
        ctx_a,
        [course_node(code="intro", topic_id=uuid4(), space_id=ctx_a.space_id, name="A-高中导论", source_ref="curriculum:high", stage_tag="high")],
    )

    assert set(await graph.node_ids_for_stage(ctx_a, "college")) == {public_id, course_a}
    assert set(await graph.node_ids_for_stage(ctx_b, "college")) == {public_id, course_b}
    assert set(await graph.node_ids_for_stage(ctx_a, "high")) == {high_a}

    # Public concept is visible everywhere; another space's course node is not.
    assert (await graph.get_node(ctx_b, public_id)).node_id == public_id
    with pytest.raises(NotFound):
        await graph.get_node(ctx_b, course_a)

    # A repository-created public row (legacy shape, no scope set) stays visible.
    legacy_id = uuid4()
    async with db.session() as session:
        session.add(
            KnowledgeNode(
                id=legacy_id,
                stage_tag="college",
                subject="math",
                code="legacy",
                name="旧数据",
            )
        )
        await session.commit()
    assert legacy_id in set(await graph.node_ids_for_stage(ctx_b, "college"))


# ---------------------------------------------------------------------------
# Node ↔ question mapping
# ---------------------------------------------------------------------------
async def test_node_question_mapping_is_idempotent_and_reportable(
    db: Database,
) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    context = ctx()
    (node_id,) = await writer.upsert_nodes(context, [public_node("intro", "导论")])
    store = KnowledgeNodeQuestionStore(db)
    q1, q2, q3 = uuid4(), uuid4(), uuid4()

    async def checker(ids):
        return {item for item in ids if item in {q1, q3}}

    report = await store.upsert_for_node(
        context,
        node_id,
        [
            QuestionLinkSpec(question_id=q1, locator="p.12#3", source_ref="book:1"),
            QuestionLinkSpec(question_id=str(q1)),  # duplicate in the same call
            QuestionLinkSpec(question_id=q2),  # unknown to the checker
            QuestionLinkSpec(question_id="not-a-uuid"),  # invalid
        ],
        question_checker=checker,
    )
    assert report.created == 1
    assert report.existing == 0
    assert report.stored_question_ids == [q1]
    assert report.missing_questions == [q2]
    assert report.invalid_question_ids == ["not-a-uuid"]

    # Second write of the same pair is idempotent.
    again = await store.upsert_for_node(
        context, node_id, [QuestionLinkSpec(question_id=q1)], question_checker=checker
    )
    assert (again.created, again.existing) == (0, 1)

    async with db.session() as session:
        count = await session.scalar(
            select(func.count()).select_from(KnowledgeNodeQuestion)
        )
    assert count == 1

    assert await store.questions_for_node(context, node_id) == [q1]
    assert await store.nodes_for_question(context, q1) == [node_id]

    # A missing node is reported instead of raising.
    missing = await store.upsert_for_node(
        context, uuid4(), [QuestionLinkSpec(question_id=q1)]
    )
    assert missing.missing_nodes and missing.created == 0


async def test_node_question_mapping_is_space_isolated(db: Database) -> None:
    writer = SqlKnowledgeGraphWriter(db)
    ctx_a, ctx_b = ctx(), ctx()
    topic_id = uuid4()
    (course_id,) = await writer.upsert_nodes(
        ctx_a,
        [course_node(code="intro", topic_id=topic_id, space_id=ctx_a.space_id, name="A-导论", source_ref=f"curriculum:{topic_id}")],
    )
    store = KnowledgeNodeQuestionStore(db)
    question_id = uuid4()
    report = await store.upsert_for_node(
        ctx_a, course_id, [QuestionLinkSpec(question_id=question_id)]
    )
    assert report.created == 1

    assert await store.questions_for_node(ctx_a, course_id) == [question_id]
    assert await store.questions_for_node(ctx_b, course_id) == []
    assert await store.nodes_for_question(ctx_b, question_id) == []


# ---------------------------------------------------------------------------
# Chunk provenance (scan placeholder / locator / upload limit)
# ---------------------------------------------------------------------------
def _drafts(nodes: list[DocNode]):
    return build_chunks(
        nodes,
        title="math.md",
        max_chars=800,
        overlap_chars=0,
        latex_chunk_type="latex_heavy",
        latex_heavy=False,
    )


def test_scan_placeholder_is_not_indexed_and_markdown_heading_has_no_bbox() -> None:
    drafts = _drafts(
        [
            DocNode(
                node_id="h",
                node_type="heading",
                content="第一章 集合",
                page_no=1,
                source_page=1,
                source_bbox=None,
                metadata={"level": 1},
            ),
            DocNode(
                node_id="scan",
                node_type="text",
                content="此页为扫描件/无文本",
                page_no=2,
                source_page=2,
            ),
            DocNode(
                node_id="body",
                node_type="text",
                content="集合是数学中最基本的概念之一。",
                page_no=3,
                source_page=3,
            ),
            DocNode(
                node_id="with-bbox",
                node_type="text",
                content="带坐标的正文。",
                page_no=4,
                source_page=4,
                source_bbox=(10.0, 20.0, 30.0, 40.0),
            ),
            DocNode(
                node_id="item",
                node_type="question",
                content="1. 已知集合 A={1,2}，求子集个数。",
                page_no=5,
                source_page=5,
                metadata={"question_no": 1},
            ),
            DocNode(
                node_id="legit",
                node_type="text",
                content="扫描件说明",
                page_no=6,
                source_page=6,
            ),
        ]
    )
    contents = [draft.content for draft in drafts]
    assert not any("扫描件" in content for content in contents if content != "扫描件说明")
    assert "扫描件说明" in contents  # a real short line is not a placeholder

    heading = next(draft for draft in drafts if draft.content.startswith("第一章"))
    assert heading.locator_precision == "section"
    assert heading.source_bbox is None
    assert heading.source_page == 1

    body = next(draft for draft in drafts if draft.content.startswith("集合是"))
    assert body.locator_precision == "page"
    assert body.source_bbox is None

    boxed = next(draft for draft in drafts if draft.content.startswith("带坐标"))
    assert boxed.locator_precision == "bbox"
    assert boxed.source_bbox == (10.0, 20.0, 30.0, 40.0)

    item = next(draft for draft in drafts if draft.content.startswith("1. 已知"))
    assert item.locator_precision == "item"


async def test_replace_chunks_freezes_source_version(db: Database) -> None:
    space_id = uuid4()
    async with db.session() as session:
        document = SourceDocument(
            space_id=space_id,
            name="math.md",
            sha256="a" * 64,
            status="parsed",
        )
        session.add(document)
        await session.flush()
        drafts = _drafts(
            [
                DocNode(
                    node_id="h",
                    node_type="heading",
                    content="第一章 集合",
                    page_no=1,
                    source_page=1,
                )
            ]
        )
        await ingestion_repo.replace_chunks(
            session,
            space_id=space_id,
            source_id=document.id,
            parse_generation=2,
            index_version=5,
            drafts=drafts,
        )
        await session.commit()
        chunks = (
            await session.scalars(
                select(KnowledgeChunk).where(KnowledgeChunk.space_id == space_id)
            )
        ).all()

    assert len(chunks) == 1
    assert chunks[0].source_version == "2:5"
    assert chunks[0].locator_precision == "section"
    assert chunks[0].source_bbox is None


def test_oversized_upload_suggests_split_or_manual_entry() -> None:
    with pytest.raises(PayloadTooLarge) as excinfo:
        assert_upload_allowed(
            ConfigRegistry(),
            None,
            mime="application/pdf",
            name="big.pdf",
            size_bytes=20 * 1024 * 1024 + 1,
        )
    assert excinfo.value.code == "content_too_large"
    assert "按章拆分" in excinfo.value.message
    assert "人工录入" in excinfo.value.message
