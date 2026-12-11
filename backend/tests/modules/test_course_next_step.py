"""A4: read-only "next node" card for the course page.

Covers the A4 acceptance items of ``docs/A-后端与学习资源接入.md``:

* two accounts on the same topic get different starting nodes because their
  persisted prerequisite evidence differs (mastered prerequisites are skipped);
* progress is derived from stored evidence, so a repeated request returns the
  same payload (refresh/reload safe);
* questions never carry the standard answer and textbook sources report the
  chunk page / precision / source version;
* a node without a qualified question reports ``content_gap`` with a reason
  instead of inventing one;
* the presentation preference only rewrites ``reason``;
* another space's topic is not readable (404).
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.modules.curriculum.models import CurriculumOutline
from app.modules.identity.models import Space, SpaceMembership, User
from app.modules.ingestion.models import KnowledgeChunk, SourceDocument
from app.modules.knowledge.models import (
    KnowledgeChunkLink,
    KnowledgeNode,
    KnowledgeNodeQuestion,
)
from app.modules.questions.models import Question

CURRICULUM = "/api/v1/curriculum"
ATTEMPTS = "/api/v1/attempts"


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _outline_payload(codes: list[str]) -> dict:
    nodes = [
        {
            "code": codes[0],
            "name": "基础节点",
            "summary": "本节先建立基本概念",
            "difficulty": 1,
            "prereqs": [],
        },
        {
            "code": codes[1],
            "name": "进阶节点",
            "summary": "在基础之上做变形",
            "difficulty": 2,
            "prereqs": [codes[0]],
        },
    ]
    return {"title": f"主题-{codes[0]}", "nodes": nodes}


def _question(
    *,
    space_id: UUID | None,
    stage: str,
    knowledge_point_id: UUID,
    stem: str,
    grade: str = "A",
    difficulty: float = 0.5,
    scope: str = "space",
    status: str = "published",
    owner_user_id: UUID | None = None,
) -> Question:
    return Question(
        id=uuid4(),
        scope=scope,
        space_id=space_id,
        owner_user_id=owner_user_id,
        stage_tag=stage,
        subject="math",
        question_type="choice",
        stem=stem,
        answer={"value": "A"},
        solution_steps=[],
        error_taxonomy=[],
        knowledge_point_ids=[str(knowledge_point_id)],
        difficulty=difficulty,
        quality_grade=grade,
        status=status,
        version=1,
        source="manual",
        created_by=None,
    )


@dataclass(slots=True)
class Env:
    app: object
    client: TestClient
    stage: str
    space_id: UUID
    other_space_id: UUID
    alice: UUID
    bob: UUID
    outsider: UUID
    alice_headers: dict[str, str]
    bob_headers: dict[str, str]
    outsider_headers: dict[str, str]
    topic_id: UUID
    gap_topic_id: UUID
    node_a: UUID
    node_b: UUID
    question_a: UUID
    question_b: UUID


def _insert_outline(db, topic_id: UUID, codes: list[str]) -> None:
    async def run() -> None:
        async with db.session() as session:
            session.add(
                CurriculumOutline(
                    id=uuid4(),
                    topic_id=topic_id,
                    version=1,
                    payload=_outline_payload(codes),
                    model="test",
                    prompt_version="v1",
                )
            )
            await session.commit()

    asyncio.run(run())


def _node_ids(db, topic_id: UUID) -> dict[str, UUID]:
    async def run() -> dict[str, UUID]:
        async with db.session() as session:
            rows = (
                await session.execute(
                    select(KnowledgeNode.code, KnowledgeNode.id).where(
                        KnowledgeNode.topic_id == topic_id
                    )
                )
            ).all()
        return {code: node_id for code, node_id in rows}

    return asyncio.run(run())


def _seed_identity(app, stage: str) -> tuple[UUID, UUID, UUID, UUID, UUID, UUID]:
    alice, bob, outsider = uuid4(), uuid4(), uuid4()
    space_id, other_space_id = uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def run() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=alice,
                        email=f"{alice}@course-next.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=bob,
                        email=f"{bob}@course-next.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=outsider,
                        email=f"{outsider}@course-next.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="课程空间",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=alice,
                        status="active",
                    ),
                    Space(
                        id=other_space_id,
                        name="别的空间",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=outsider,
                        status="active",
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=alice,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=bob,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=other_space_id,
                        user_id=outsider,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )
            await session.commit()

    asyncio.run(run())
    return alice, bob, outsider, space_id, other_space_id, uuid4()


def _create_topic(client: TestClient, headers: dict[str, str], stage: str) -> UUID:
    response = client.post(
        f"{CURRICULUM}/topics",
        headers=headers,
        json={"title": "课程", "stage_tag": stage, "subject": "math"},
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


def _materialize(client: TestClient, headers: dict[str, str], topic_id: UUID) -> None:
    response = client.post(
        f"{CURRICULUM}/topics/{topic_id}/materialize", headers=headers
    )
    assert response.status_code == 200, response.text


def _seed_content(
    app,
    *,
    space_id: UUID,
    stage: str,
    node_a: UUID,
    node_b: UUID,
) -> tuple[UUID, UUID]:
    """Questions, an approved mapping and one textbook chunk for ``node_b``."""

    question_a = _question(
        space_id=space_id,
        stage=stage,
        knowledge_point_id=node_a,
        stem="基础题：1+1=?",
    )
    question_b = _question(
        space_id=space_id,
        stage=stage,
        knowledge_point_id=node_b,
        stem="进阶题：2+3=?",
    )

    async def run() -> None:
        async with app.state.db.session() as session:
            document = SourceDocument(
                id=uuid4(),
                space_id=space_id,
                user_id=None,
                name="教材.pdf",
                mime="application/pdf",
                size_bytes=1,
                sha256="0" * 64,
                status="ready",
                doc_metadata={},
            )
            chunk = KnowledgeChunk(
                id=uuid4(),
                space_id=space_id,
                source_id=document.id,
                parse_generation=1,
                index_version=1,
                chunk_type="text",
                title="第 1 章",
                content="知识点 b 的教材正文",
                content_hash="1" * 64,
                source_version="1:1",
                source_page=12,
                source_bbox=[0.1, 0.2, 0.3, 0.4],
                locator_precision="bbox",
                embedding_model=None,
                embedding_dim=None,
            )
            session.add_all([question_a, question_b, document, chunk])
            await session.flush()
            session.add_all(
                [
                    KnowledgeChunkLink(
                        id=uuid4(),
                        space_id=space_id,
                        chunk_id=chunk.id,
                        node_id=node_b,
                        source="manual",
                    ),
                    KnowledgeNodeQuestion(
                        id=uuid4(),
                        node_id=node_a,
                        question_id=question_a.id,
                        space_id=space_id,
                        source_ref="textbook",
                        locator="p.3#1",
                        review_status="approved",
                    ),
                    KnowledgeNodeQuestion(
                        id=uuid4(),
                        node_id=node_b,
                        question_id=question_b.id,
                        space_id=space_id,
                        source_ref="textbook",
                        locator="p.12#3",
                        review_status="approved",
                    ),
                ]
            )
            await session.commit()

    asyncio.run(run())
    return question_a.id, question_b.id


def _seed_questions(app, questions: list[Question]) -> None:
    async def run() -> None:
        async with app.state.db.session() as session:
            session.add_all(questions)
            await session.commit()

    asyncio.run(run())


def _set_question_status(app, question_id: UUID, status: str) -> None:
    async def run() -> None:
        async with app.state.db.session() as session:
            row = await session.get(Question, question_id)
            assert row is not None
            row.status = status
            await session.commit()

    asyncio.run(run())


def _record_attempt(
    client: TestClient, headers: dict[str, str], question_id: UUID
) -> None:
    body = {
        "question_id": str(question_id),
        "question_version": 1,
        "evidence_type": "E1",
        "hint_level_used": "L0",
        "client_attempt_id": str(uuid4()),
        "is_correct": True,
        "duration_ms": 3000,
    }
    response = client.post(ATTEMPTS, headers=headers, json=body)
    assert response.status_code == 200, response.text


@pytest.fixture
def env(app, client: TestClient) -> Env:
    stage = next(iter(app.state.config.get(None, "stage_profiles")))
    alice, bob, outsider, space_id, other_space_id, _ = _seed_identity(app, stage)
    alice_headers = _headers(alice, space_id, role="owner")
    bob_headers = _headers(bob, space_id)
    outsider_headers = _headers(outsider, other_space_id, role="owner")

    topic_id = _create_topic(client, alice_headers, stage)
    _insert_outline(app.state.db, topic_id, ["a", "b"])
    _materialize(client, alice_headers, topic_id)
    nodes = _node_ids(app.state.db, topic_id)
    question_a, question_b = _seed_content(
        app,
        space_id=space_id,
        stage=stage,
        node_a=nodes["a"],
        node_b=nodes["b"],
    )

    # Alice has two independent correct samples on the prerequisite; Bob has
    # none. Persisted evidence must move Alice's start from "a" to "b".
    _record_attempt(client, alice_headers, question_a)
    _record_attempt(client, alice_headers, question_a)

    # A second topic whose only mapped question is grade C: AQSE's "new"
    # profile requires grade B or better, so this must report a content gap.
    gap_topic_id = _create_topic(client, alice_headers, stage)
    _insert_outline(app.state.db, gap_topic_id, ["g1", "g2"])
    _materialize(client, alice_headers, gap_topic_id)
    gap_nodes = _node_ids(app.state.db, gap_topic_id)
    weak = _question(
        space_id=space_id,
        stage=stage,
        knowledge_point_id=gap_nodes["g1"],
        stem="弱质量题",
        grade="C",
    )

    async def seed_weak() -> None:
        async with app.state.db.session() as session:
            session.add(weak)
            await session.flush()
            session.add(
                KnowledgeNodeQuestion(
                    id=uuid4(),
                    node_id=gap_nodes["g1"],
                    question_id=weak.id,
                    space_id=space_id,
                    review_status="approved",
                )
            )
            await session.commit()

    asyncio.run(seed_weak())

    return Env(
        app=app,
        client=client,
        stage=stage,
        space_id=space_id,
        other_space_id=other_space_id,
        alice=alice,
        bob=bob,
        outsider=outsider,
        alice_headers=alice_headers,
        bob_headers=bob_headers,
        outsider_headers=outsider_headers,
        topic_id=topic_id,
        gap_topic_id=gap_topic_id,
        node_a=nodes["a"],
        node_b=nodes["b"],
        question_a=question_a,
        question_b=question_b,
    )


def _next(client: TestClient, headers: dict[str, str], topic_id: UUID, **params):
    return client.get(f"{CURRICULUM}/topics/{topic_id}/next", headers=headers, params=params)


def test_prerequisite_evidence_moves_the_start_node(env: Env) -> None:
    alice = _next(env.client, env.alice_headers, env.topic_id)
    bob = _next(env.client, env.bob_headers, env.topic_id)
    assert alice.status_code == 200, alice.text
    assert bob.status_code == 200, bob.text
    alice_body, bob_body = alice.json(), bob.json()

    assert alice_body["next_node"]["code"] == "b"
    assert bob_body["next_node"]["code"] == "a"
    assert alice_body["progress"]["completed"] == 1
    assert alice_body["progress"]["resumed"] is True
    assert bob_body["progress"]["completed"] == 0
    assert bob_body["progress"]["resumed"] is False
    assert "已掌握" in alice_body["reason"]
    assert "没有先修的独立掌握证据" in bob_body["reason"]


def test_repeated_request_is_stable(env: Env) -> None:
    first = _next(env.client, env.alice_headers, env.topic_id)
    second = _next(env.client, env.alice_headers, env.topic_id)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()


def test_sources_carry_a_clickable_href(env: Env) -> None:
    """Z7：材料要能「跳到可验证位置」，href 必须落在已知的只读页上。"""

    body = _next(env.client, env.alice_headers, env.topic_id).json()
    assert body["sources"], body
    source = body["sources"][0]
    assert source["href"] == f"/library/search?chunk={source['chunk_id']}"


def test_chunk_detail_serves_the_verifiable_location(env: Env) -> None:
    """Z7：href 的目的页要有真实数据（标题/页号/bbox/精度），且空间隔离。"""

    body = _next(env.client, env.alice_headers, env.topic_id).json()
    chunk_id = body["sources"][0]["chunk_id"]

    response = env.client.get(
        f"/api/v1/ingestion/chunks/{chunk_id}", headers=env.alice_headers
    )
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["chunk_id"] == chunk_id
    assert detail["document_title"] == "教材.pdf"
    assert detail["content"] == "知识点 b 的教材正文"
    assert detail["source_page"] == 12
    assert detail["source_bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert detail["locator_precision"] == "bbox"

    # 别的空间读不到（不区分「不存在」与「不是你的」，避免探测）。
    outsider = env.client.get(
        f"/api/v1/ingestion/chunks/{chunk_id}", headers=env.outsider_headers
    )
    assert outsider.status_code == 404
    missing = env.client.get(
        f"/api/v1/ingestion/chunks/{uuid4()}", headers=env.alice_headers
    )
    assert missing.status_code == 404


def test_questions_have_no_answer_and_sources_carry_provenance(env: Env) -> None:
    body = _next(env.client, env.alice_headers, env.topic_id).json()
    assert [item["question_id"] for item in body["questions"]] == [str(env.question_b)]
    for question in body["questions"]:
        assert "answer" not in question
        assert "solution_steps" not in question

    assert len(body["sources"]) == 1
    source = body["sources"][0]
    assert source["page"] == 12
    assert source["precision"] == "bbox"
    assert source["source_version"] == "1:1"
    assert source["bbox"] == [0.1, 0.2, 0.3, 0.4]
    assert source["locator"] == "p.12 (bbox)"


def test_content_gap_when_no_qualified_question(env: Env) -> None:
    body = _next(env.client, env.bob_headers, env.gap_topic_id).json()
    assert body["content_gap"] is True
    assert body["questions"] == []
    assert body["content_gap_reason"]
    assert "筛选" in body["content_gap_reason"]
    assert "暂无可用题目" in body["reason"]


def test_style_only_changes_reason(env: Env) -> None:
    plain = _next(env.client, env.alice_headers, env.topic_id).json()
    styled = _next(
        env.client, env.alice_headers, env.topic_id, style="socratic"
    ).json()
    assert styled["next_node"] == plain["next_node"]
    assert [item["question_id"] for item in styled["questions"]] == [
        item["question_id"] for item in plain["questions"]
    ]
    assert styled["progress"] == plain["progress"]
    assert styled["reason"] != plain["reason"]
    assert styled["style"] == "socratic"
    assert plain["style"] is None


def test_other_space_topic_is_not_readable(env: Env) -> None:
    response = _next(env.client, env.outsider_headers, env.topic_id)
    assert response.status_code == 404


def test_fallback_questions_require_published_and_non_personal(env: Env) -> None:
    """`questions.knowledge_point_ids` 回退不得绕过发布状态与 personal 隔离。"""

    topic_id = _create_topic(env.client, env.alice_headers, env.stage)
    _insert_outline(env.app.state.db, topic_id, ["d1", "d2"])
    _materialize(env.client, env.alice_headers, topic_id)
    nodes = _node_ids(env.app.state.db, topic_id)

    draft = _question(
        space_id=env.space_id,
        stage=env.stage,
        knowledge_point_id=nodes["d1"],
        stem="空间草稿题",
        status="draft",
    )
    personal = _question(
        space_id=env.space_id,
        stage=env.stage,
        knowledge_point_id=nodes["d2"],
        stem="个人题",
        scope="personal",
        status="published",
        owner_user_id=env.bob,
    )
    public_pending = _question(
        space_id=None,
        stage=env.stage,
        knowledge_point_id=nodes["d2"],
        stem="公共未发布题",
        scope="public",
        status="pending",
    )
    published_space = _question(
        space_id=env.space_id,
        stage=env.stage,
        knowledge_point_id=nodes["d2"],
        stem="空间已发布题",
        status="published",
    )
    _seed_questions(env.app, [draft, personal, public_pending, published_space])

    # Bob 无 d1 掌握证据 → next=d1；draft 未发布必须被回退过滤掉。
    first = _next(env.client, env.bob_headers, topic_id).json()
    assert first["next_node"]["code"] == "d1"
    assert first["questions"] == []

    # 发布后同一回退路径才可见。
    _set_question_status(env.app, draft.id, "published")
    second = _next(env.client, env.bob_headers, topic_id).json()
    assert [item["question_id"] for item in second["questions"]] == [str(draft.id)]

    # 两次作答让 d1 达到掌握阈值，课程 next 落到 d2。
    _record_attempt(env.client, env.bob_headers, draft.id)
    _record_attempt(env.client, env.bob_headers, draft.id)
    third = _next(env.client, env.bob_headers, topic_id).json()
    assert third["next_node"]["code"] == "d2"
    # personal 与公共 pending 都不出现；只有空间已发布题可见。
    assert [item["question_id"] for item in third["questions"]] == [
        str(published_space.id)
    ]

def _seed_session(
    app,
    *,
    space_id: UUID,
    user_id: UUID,
    node_id: UUID,
    updated_at: datetime | None = None,
) -> UUID:
    """落一条 tutor 会话（只关心 Z2 用的 node_id / updated_at）。"""

    from app.modules.tutor.models import TutorSession

    session_id = uuid4()

    async def run() -> None:
        async with app.state.db.session() as session:
            session.add(
                TutorSession(
                    id=session_id,
                    space_id=space_id,
                    user_id=user_id,
                    policy="socratic",
                    node_id=node_id,
                    updated_at=updated_at or datetime.now(UTC),
                )
            )
            await session.commit()

    asyncio.run(run())
    return session_id


def test_resume_returns_last_studied_node(env: Env) -> None:
    """Z2：没有掌握证据时也该恢复「上次学到的节点」，而不是每次都从头。"""

    before = _next(env.client, env.bob_headers, env.topic_id).json()
    assert before["resume"] is None
    assert before["progress"]["resumed"] is False

    session_id = _seed_session(
        env.app,
        space_id=env.space_id,
        user_id=env.bob,
        node_id=env.node_b,
    )

    after = _next(env.client, env.bob_headers, env.topic_id).json()
    assert after["resume"] is not None
    assert after["resume"]["code"] == "b"
    assert after["resume"]["name"] == "进阶节点"
    assert after["resume"]["position"] == 2
    assert after["resume"]["session_id"] == str(session_id)
    # 没有任何已掌握节点，但「上次来过」→ resumed 必须为 True。
    assert after["progress"]["completed"] == 0
    assert after["progress"]["resumed"] is True
    # 恢复不等于改推荐：next 仍按掌握度算（bob 仍从 a 开始）。
    assert after["next_node"]["code"] == "a"


def test_resume_is_per_user(env: Env) -> None:
    """alice 的会话不能出现在 bob 的恢复里（只按 space + user 过滤）。"""

    _seed_session(
        env.app,
        space_id=env.space_id,
        user_id=env.alice,
        node_id=env.node_a,
    )
    alice = _next(env.client, env.alice_headers, env.topic_id).json()
    bob = _next(env.client, env.bob_headers, env.topic_id).json()
    assert alice["resume"]["code"] == "a"
    assert bob["resume"] is None


def test_resume_ignores_nodes_outside_the_outline(env: Env) -> None:
    """会话挂的节点不属于本主题 → 不返回野节点，宁可 null。"""

    _seed_session(
        env.app,
        space_id=env.space_id,
        user_id=env.bob,
        node_id=uuid4(),
    )
    body = _next(env.client, env.bob_headers, env.topic_id).json()
    assert body["resume"] is None


def test_session_kind_separates_micro_lesson_from_question_hint(env: Env) -> None:
    """Z5：同一条会话入口，三件事必须能区分开，前端才不会把微课当提示刷。"""

    lesson = env.client.post(
        "/api/v1/tutor/sessions",
        json={"node_id": str(env.node_a)},
        headers=env.alice_headers,
    )
    assert lesson.status_code == 200, lesson.text
    lesson_body = lesson.json()
    assert lesson_body["content_kind"] == "micro_lesson"
    assert lesson_body["question_id"] is None
    assert lesson_body["node_id"] == str(env.node_a)

    hint = env.client.post(
        "/api/v1/tutor/sessions",
        json={"question_id": str(env.question_a)},
        headers=env.alice_headers,
    )
    assert hint.status_code == 200, hint.text
    assert hint.json()["content_kind"] == "question_hint"

    free = env.client.post("/api/v1/tutor/sessions", headers=env.alice_headers)
    assert free.status_code == 200, free.text
    assert free.json()["content_kind"] == "free"

    # 刷新后（GET 单会话）口径不变：前端恢复会话时仍知道自己在微课还是提示里。
    reread = env.client.get(
        f"/api/v1/tutor/sessions/{lesson_body['session_id']}", headers=env.alice_headers
    )
    assert reread.status_code == 200, reread.text
    assert reread.json()["content_kind"] == "micro_lesson"


def test_path_counts_approved_questions_per_node(env: Env) -> None:
    """Z7：路径每节带已审核题数；0 才允许页面说「暂无配套题」。"""

    response = env.client.get(
        f"{CURRICULUM}/topics/{env.topic_id}/path", headers=env.alice_headers
    )
    assert response.status_code == 200, response.text
    by_code = {node["code"]: node for node in response.json()["nodes"]}
    assert by_code["a"]["question_count"] == 1
    assert by_code["b"]["question_count"] == 1

    gap = env.client.get(
        f"{CURRICULUM}/topics/{env.gap_topic_id}/path", headers=env.alice_headers
    )
    assert gap.status_code == 200, gap.text
    gap_nodes = {node["code"]: node for node in gap.json()["nodes"]}
    # 只有 C 级、且未标 approved 的题不该算作「有题」。
    assert gap_nodes["g1"]["question_count"] == 1
