"""P1-20 / P2-3：变式题、相似题、pgvector 读路径与 ``retrieval_metrics``。

覆盖三层：

* **HTTP 集成**（``client`` fixture，真实挂载前缀 + identity 种子）：变式关联唯一、
  admin/teacher 权限、相似题确定性排序、跨 space 不可见、无变式降级；
* **服务层**（隔离 ``db`` fixture）：SQLite 走 JSONB+Python 余弦回退、指标落库、
  RRF 顺序稳定、space 隔离、``find_similar_chunks``、指标聚合；
* **纯逻辑**：pgvector SQL 片段的字符串断言（本机没有 PostgreSQL，绝不假装跑过）。

身份约定与 ``test_questions.py`` 一致：``X-Space-Id`` 必填，平台管理员以 identity
``platform_role='admin'`` 为准。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.retrieval import RetrievalFilters
from app.modules.ingestion.models import (
    KnowledgeChunk,
    RetrievalMetric,
    SourceDocument,
)
from app.modules.ingestion.retrieval import (
    HybridRetrievalService,
    aggregate_retrieval_metrics,
    pgvector_search_statement,
    pgvector_similar_statement,
)
from app.modules.questions.models import QuestionVariant

QUESTIONS = "/api/v1/questions"
INGESTION = "/api/v1/ingestion"


def _run(coro):  # noqa: ANN001 - sync bridge for async helpers
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _create_question(
    client: TestClient,
    headers: dict[str, str],
    **overrides: Any,
) -> dict[str, Any]:
    payload = {
        "question_type": "choice",
        "stem": "默认题干",
        "answer": {"value": "A"},
        **overrides,
    }
    response = client.post(f"{QUESTIONS}/", headers=headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()


# --------------------------------------------------------------------- fixtures
@dataclass(slots=True)
class Env:
    user_id: UUID
    other_id: UUID
    admin_id: UUID
    space_id: UUID
    other_space_id: UUID
    stage: str
    other_stage: str
    user: dict[str, str]
    other: dict[str, str]
    other_in_a: dict[str, str]
    user_in_b: dict[str, str]
    admin: dict[str, str]


@pytest.fixture
def identity_ready() -> None:
    pytest.importorskip("app.modules.identity.contracts")


@pytest.fixture
def env(identity_ready: None, app) -> Env:  # noqa: ANN001
    from app.modules.identity.models import Space, SpaceMembership, User

    profiles = app.state.config.get(None, "stage_profiles")
    stages = list(profiles) or ["middle"]
    stage = stages[0]
    other_stage = stages[1] if len(stages) > 1 else stages[0]

    user_id, other_id, admin_id = uuid4(), uuid4(), uuid4()
    space_id, other_space_id = uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@variant.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@variant.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=admin_id,
                        email=f"{admin_id}@variant.test",
                        password_hash="x",
                        is_active=True,
                        platform_role="admin",
                    ),
                    Space(
                        id=space_id,
                        name="空间 A",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=user_id,
                        status="active",
                    ),
                    Space(
                        id=other_space_id,
                        name="空间 B",
                        stage_tag=other_stage,
                        kind="individual",
                        owner_user_id=other_id,
                        status="active",
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=user_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=other_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=admin_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=other_space_id,
                        user_id=other_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )

    _run(_seed())
    return Env(
        user_id=user_id,
        other_id=other_id,
        admin_id=admin_id,
        space_id=space_id,
        other_space_id=other_space_id,
        stage=stage,
        other_stage=other_stage,
        user=_headers(user_id, space_id),
        other=_headers(other_id, other_space_id),
        other_in_a=_headers(other_id, space_id),
        user_in_b=_headers(user_id, other_space_id),
        admin=_headers(admin_id, space_id, role="admin"),
    )


@pytest.fixture
def config() -> ConfigRegistry:
    return ConfigRegistry()


def _seed_knowledge_nodes(app, stage: str, count: int) -> list[UUID]:  # noqa: ANN001
    from app.modules.knowledge.models import KnowledgeNode

    ids = [uuid4() for _ in range(count)]

    async def _do() -> None:
        async with app.state.db.session() as session:
            for index, node_id in enumerate(ids):
                session.add(
                    KnowledgeNode(
                        id=node_id,
                        stage_tag=stage,
                        subject="math",
                        code=f"kp-{node_id}",
                        name=f"知识点 {index}",
                        ordinal=index,
                    )
                )

    _run(_do())
    return ids


def _insert_attempt_event(app, **overrides: Any) -> None:  # noqa: ANN001
    """Only the ``attempts`` module writes this table; tests may seed it."""

    from app.modules.attempts.models import AttemptEvent

    payload = {
        "space_id": uuid4(),
        "user_id": uuid4(),
        "question_id": uuid4(),
        "question_version": 1,
        "evidence_type": "E1",
        "hint_level_used": "L0",
        "is_correct": True,
        "evidence_weight": 1.0,
        "client_attempt_id": uuid4(),
    }
    payload.update(overrides)

    async def _do() -> None:
        async with app.state.db.session() as session:
            session.add(AttemptEvent(attempt_id=uuid4(), **payload))

    _run(_do())


# --------------------------------------------------------------- variant model
def test_variant_unique_constraint_is_declared() -> None:
    names = {constraint.name for constraint in QuestionVariant.__table__.constraints}
    assert "uq_question_variants_source_variant" in names
    checks = {
        str(constraint.name): str(constraint.sqltext)
        for constraint in QuestionVariant.__table__.constraints
        if constraint.name and str(constraint.name).endswith("variant_type_values")
    }
    assert checks, "缺少 variant_type 值域约束"
    sql = next(iter(checks.values()))
    assert "same_concept" in sql
    assert "transfer" in sql


def test_variant_create_list_and_unique(client: TestClient, env: Env) -> None:
    source = _create_question(client, env.user, stem="原题：一元一次方程")
    variant = _create_question(client, env.user, stem="变式：换数字")

    created = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={
            "variant_question_id": variant["question_id"],
            "variant_type": "new_numbers",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["variant_type"] == "new_numbers"
    assert body["variant_question_id"] == variant["question_id"]
    assert body["question_type"] == "choice"
    assert body["stem_preview"] == "变式：换数字"

    listed = client.get(
        f"{QUESTIONS}/{source['question_id']}/variants", headers=env.user
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["total"] == 1

    duplicate = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={
            "variant_question_id": variant["question_id"],
            "variant_type": "transfer",
        },
    )
    assert duplicate.status_code == 409, duplicate.text
    assert duplicate.json()["error"]["code"] == "variant_already_linked"

    self_link = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={"variant_question_id": source["question_id"]},
    )
    assert self_link.status_code == 422

    invalid_type = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={
            "variant_question_id": variant["question_id"],
            "variant_type": "nonsense",
        },
    )
    assert invalid_type.status_code == 422


def test_variant_creation_requires_curator(client: TestClient, env: Env) -> None:
    source = _create_question(client, env.user, stem="只有 owner/teacher 能连")
    candidate = _create_question(client, env.user, stem="候选变式")

    forbidden = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.other_in_a,
        json={"variant_question_id": candidate["question_id"]},
    )
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["error"]["code"] == "variant_requires_curator"


def test_variant_link_cross_space_is_rejected(client: TestClient, env: Env) -> None:
    source = _create_question(
        client, env.user, stem="A 空间原题", scope="space", status="pending"
    )
    foreign = _create_question(
        client, env.other, stem="B 空间题目", scope="space", status="pending"
    )
    response = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={"variant_question_id": foreign["question_id"]},
    )
    assert response.status_code == 403, response.text
    assert response.json()["error"]["code"] == "question_out_of_scope"

    # 反过来读也看不到：B 空间的题对 A 空间的调用者是 403 question_out_of_scope。
    listed = client.get(
        f"{QUESTIONS}/{foreign['question_id']}/variants", headers=env.user
    )
    assert listed.status_code == 403
    assert listed.json()["error"]["code"] == "question_out_of_scope"


# ------------------------------------------------------------------ similar
def test_similar_ranking_is_deterministic(client: TestClient, env: Env, app) -> None:  # noqa: ANN001
    kp1, kp2, kp3 = _seed_knowledge_nodes(app, env.stage, 3)
    source = _create_question(
        client,
        env.user,
        stem="来源题",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1), str(kp2)],
    )

    def make(stem: str, **overrides: Any) -> str:
        return _create_question(client, env.user, stem=stem, **overrides)[
            "question_id"
        ]

    best = make(
        "A 同级更优质量",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1), str(kp2)],
        quality_evidence={"rule_validated": True},
    )
    larger_delta = make(
        "B 差值大一点",
        question_type="choice",
        difficulty=0.6,
        knowledge_point_ids=[str(kp1), str(kp2)],
    )
    one_point = make(
        "C 只共享一个考点",
        question_type="choice",
        difficulty=0.55,
        knowledge_point_ids=[str(kp1)],
    )
    same_but_c = make(
        "D 与 A 同分但质量 C",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1), str(kp2)],
    )
    make(
        "E 题型不同",
        question_type="fill",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1), str(kp2)],
    )
    make(
        "F 难度超窗",
        question_type="choice",
        difficulty=0.9,
        knowledge_point_ids=[str(kp1), str(kp2)],
    )
    make(
        "G 无共享考点",
        question_type="choice",
        difficulty=0.5,
        knowledge_point_ids=[str(kp3)],
    )

    def similar() -> list[dict[str, Any]]:
        response = client.get(
            f"{QUESTIONS}/{source['question_id']}/similar",
            headers=env.user,
            params={"limit": 10, "cooldown_hours": 0},
        )
        assert response.status_code == 200, response.text
        return response.json()["items"]

    first = similar()
    # 排序键：(-共享考点数, 难度差, 质量等级 A<B<C, question_id)。
    assert [item["question_id"] for item in first] == [
        best,
        same_but_c,
        larger_delta,
        one_point,
    ]
    # 第二轮必须逐字段一致（确定性排序，不依赖扫描顺序）。
    assert similar() == first
    deltas = [item["difficulty_delta"] for item in first]
    assert deltas == [0.0, 0.0, 0.1, 0.05]
    assert [item["shared_knowledge_point_count"] for item in first] == [2, 2, 2, 1]
    assert first[0]["quality_grade"] == "B"
    assert first[1]["quality_grade"] == "C"
    assert all(item["question_id"] != source["question_id"] for item in first)


def test_similar_excludes_recent_answers_and_explicit_ids(
    client: TestClient, env: Env, app
) -> None:  # noqa: ANN001
    kp1 = _seed_knowledge_nodes(app, env.stage, 1)[0]
    source = _create_question(
        client,
        env.user,
        stem="冷却来源",
        difficulty=0.4,
        knowledge_point_ids=[str(kp1)],
    )
    answered = _create_question(
        client,
        env.user,
        stem="刚作答过",
        difficulty=0.45,
        knowledge_point_ids=[str(kp1)],
    )
    other = _create_question(
        client,
        env.user,
        stem="另一道同类题",
        difficulty=0.42,
        knowledge_point_ids=[str(kp1)],
    )
    _insert_attempt_event(
        app,
        space_id=env.space_id,
        user_id=env.user_id,
        question_id=UUID(answered["question_id"]),
    )

    cooled = client.get(
        f"{QUESTIONS}/{source['question_id']}/similar",
        headers=env.user,
    )
    assert cooled.status_code == 200, cooled.text
    cooled_ids = [item["question_id"] for item in cooled.json()["items"]]
    assert answered["question_id"] not in cooled_ids
    assert other["question_id"] in cooled_ids

    no_cooldown = client.get(
        f"{QUESTIONS}/{source['question_id']}/similar",
        headers=env.user,
        params={"cooldown_hours": 0},
    )
    assert answered["question_id"] in [
        item["question_id"] for item in no_cooldown.json()["items"]
    ]

    explicit = client.get(
        f"{QUESTIONS}/{source['question_id']}/similar",
        headers=env.user,
        params=[("cooldown_hours", 0), ("exclude_question_ids", other["question_id"])],
    )
    explicit_ids = [item["question_id"] for item in explicit.json()["items"]]
    assert other["question_id"] not in explicit_ids
    assert answered["question_id"] in explicit_ids


def test_similar_is_space_isolated(client: TestClient, env: Env, app) -> None:  # noqa: ANN001
    kp1 = _seed_knowledge_nodes(app, env.stage, 1)[0]
    source = _create_question(
        client,
        env.user,
        stem="A 空间同知识点",
        scope="space",
        status="pending",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1)],
    )
    same_space = _create_question(
        client,
        env.user,
        stem="A 空间候选",
        scope="space",
        status="pending",
        difficulty=0.52,
        knowledge_point_ids=[str(kp1)],
    )
    foreign = _create_question(
        client,
        env.other,
        stem="B 空间候选",
        scope="space",
        status="pending",
        difficulty=0.5,
        knowledge_point_ids=[str(kp1)],
    )

    response = client.get(
        f"{QUESTIONS}/{source['question_id']}/similar",
        headers=env.user,
        params={"cooldown_hours": 0},
    )
    assert response.status_code == 200, response.text
    ids = [item["question_id"] for item in response.json()["items"]]
    assert same_space["question_id"] in ids
    assert foreign["question_id"] not in ids

    hidden = client.get(
        f"{QUESTIONS}/{foreign['question_id']}/similar", headers=env.user
    )
    assert hidden.status_code == 403
    assert hidden.json()["error"]["code"] == "question_out_of_scope"


# --------------------------------------------------------- variant for retest
def test_variant_for_retest_degrades_without_variant(
    client: TestClient, env: Env
) -> None:
    source = _create_question(client, env.user, stem="E3 复测题")

    degraded = client.post(
        f"{QUESTIONS}/{source['question_id']}/variant-for-retest", headers=env.user
    )
    assert degraded.status_code == 200, degraded.text
    body = degraded.json()
    assert body["degraded"] is True
    assert body["variant_question"] is None
    assert body["variant_type"] is None
    assert body["reason"] == "no_variant_available"


def test_variant_for_retest_returns_linked_variant(
    client: TestClient, env: Env
) -> None:
    source = _create_question(client, env.user, stem="E3 原题", difficulty=0.5)
    variant = _create_question(
        client, env.user, stem="E3 变式", difficulty=0.55
    )
    linked = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={
            "variant_question_id": variant["question_id"],
            "variant_type": "transfer",
        },
    )
    assert linked.status_code == 201, linked.text

    response = client.post(
        f"{QUESTIONS}/{source['question_id']}/variant-for-retest",
        headers=env.user,
        params={"cooldown_hours": 0},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["degraded"] is False
    assert body["reason"] == "variant_selected"
    assert body["variant_type"] == "transfer"
    assert body["variant_question"]["question_id"] == variant["question_id"]


def test_retest_variant_choice_feeds_planning_task_payload(
    app,  # noqa: ANN001 - full app (planning mounted)
    client: TestClient,
    env: Env,
) -> None:
    """``variant-for-retest`` 的结果直接填 planning 复测任务 payload。

    planning 不能 import ``questions`` 内部（跨模块只允许契约），因此「E3 复测
    选题」复用本模块的 HTTP 结果：``degraded`` 写成任务的 ``retest_degraded``，
    变式题 id / ``variant_type`` 原样回填；没有变式时任务只有原题并标降级。
    """

    from app.modules.planning.contracts import LearningTaskService

    source = _create_question(client, env.user, stem="E3 复测原题")
    point = uuid4()
    service = app.state.ctx.get_service(LearningTaskService)
    ctx = RequestContext(
        user_id=env.user_id,
        space_id=env.space_id,
        role="owner",
        request_id="retest-variant",
        trace_id="retest-variant",
    )

    degraded = client.post(
        f"{QUESTIONS}/{source['question_id']}/variant-for-retest", headers=env.user
    )
    assert degraded.status_code == 200, degraded.text
    degraded_choice = degraded.json()
    assert degraded_choice["degraded"] is True

    task = _run(
        service.create_retest_task(
            ctx,
            user_id=env.user_id,
            knowledge_point_id=point,
            question_id=UUID(source["question_id"]),
            variant_type=degraded_choice["variant_type"],  # None → 降级
        )
    )
    assert task.payload["question_id"] == source["question_id"]
    assert task.payload["retest_degraded"] is True

    variant = _create_question(
        client, env.user, stem="E3 复测变式", difficulty=0.55
    )
    linked = client.post(
        f"{QUESTIONS}/{source['question_id']}/variants",
        headers=env.user,
        json={
            "variant_question_id": variant["question_id"],
            "variant_type": "transfer",
        },
    )
    assert linked.status_code == 201, linked.text
    selected = client.post(
        f"{QUESTIONS}/{source['question_id']}/variant-for-retest",
        headers=env.user,
        params={"cooldown_hours": 0},
    )
    assert selected.status_code == 200, selected.text
    choice = selected.json()
    assert choice["degraded"] is False

    upgraded = _run(
        service.create_retest_task(
            ctx,
            user_id=env.user_id,
            knowledge_point_id=point,
            question_id=UUID(choice["variant_question"]["question_id"]),
            variant_type=choice["variant_type"],
        )
    )
    # 仍是同一条 open 任务：只回填变式（幂等）。
    assert upgraded.task_id == task.task_id
    assert upgraded.payload["question_id"] == choice["variant_question"]["question_id"]
    assert upgraded.payload["variant_type"] == "transfer"
    assert upgraded.payload["retest_degraded"] is False


# ------------------------------------------------------------------ retrieval
def _ctx(space_id: UUID | None, *, user_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=space_id,
        role="owner",
        request_id="test-request",
        trace_id="test-trace",
    )


async def _insert_chunks(
    db,
    space_id: UUID,
    chunks: list[dict[str, Any]],
    *,
    name: str = "book.md",
) -> tuple[UUID, list[UUID]]:
    async with db.session() as session:
        document = SourceDocument(
            space_id=space_id,
            user_id=uuid4(),
            name=name,
            mime="text/markdown",
            size_bytes=10,
            sha256=hashlib.sha256(f"{space_id}:{name}:{uuid4()}".encode()).hexdigest(),
            status="parsed",
            parse_generation=1,
            index_version=1,
            doc_metadata={},
        )
        session.add(document)
        await session.flush()
        ids: list[UUID] = []
        for item in chunks:
            content = item["content"]
            row = KnowledgeChunk(
                space_id=space_id,
                source_id=document.id,
                parse_generation=1,
                index_version=1,
                chunk_type=item.get("chunk_type", "text"),
                title=item.get("title"),
                content=content,
                content_hash=hashlib.sha256(content.encode()).hexdigest(),
                source_page=item.get("source_page", 1),
                embedding=item.get("embedding"),
            )
            session.add(row)
            await session.flush()
            ids.append(row.id)
        return document.id, ids


async def _metric_rows(db, space_id: UUID | None = None) -> list[RetrievalMetric]:
    async with db.session() as session:
        stmt = select(RetrievalMetric).order_by(RetrievalMetric.created_at)
        if space_id is not None:
            stmt = stmt.where(RetrievalMetric.space_id == space_id)
        return list((await session.execute(stmt)).scalars().all())


async def test_sqlite_vector_route_falls_back_to_python_cosine(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    _, (a_id, b_id) = await _insert_chunks(
        db,
        space_id,
        [
            {"content": "photosynthesis light reaction", "embedding": [1.0, 0.0]},
            {"content": "dark reaction notes", "embedding": [0.0, 1.0]},
        ],
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})
    result = await retrieval.search_with_meta(
        _ctx(space_id), "photosynthesis light", filters=filters
    )

    assert result.routes["vector"]["status"] == "ok"
    assert result.routes["vector"]["engine"] == "jsonb_python"
    ids = [chunk.chunk_id for chunk in result.chunks]
    assert ids[0] == str(a_id)  # keyword 与向量都为 rank 1
    assert str(b_id) in ids


async def test_retrieval_metric_is_persisted_and_cache_flagged(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    await _insert_chunks(
        db, space_id, [{"content": "metric alpha", "embedding": [1.0, 0.0]}]
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})

    first = await retrieval.search_with_meta(_ctx(space_id), "metric", filters=filters)
    second = await retrieval.search_with_meta(_ctx(space_id), "metric", filters=filters)
    assert first.cached is False and second.cached is True

    rows = await _metric_rows(db, space_id)
    assert len(rows) == 2
    fresh, cached = rows[0], rows[1]
    assert cached.cached is True and cached.route == "cache_hit"
    assert fresh.cached is False
    assert fresh.route in {"keyword", "vector", "hybrid"}
    assert fresh.result_count == len(first.chunks)
    assert fresh.latency_ms >= 0.0
    assert len(fresh.query_hash) == 64
    assert fresh.query_hash == hashlib.sha256(b"metric").hexdigest()


async def test_rrf_order_is_stable_on_fallback(db, config: ConfigRegistry) -> None:
    space_id = uuid4()
    _, (a_id, b_id, c_id) = await _insert_chunks(
        db,
        space_id,
        [
            {"content": "photosynthesis light reaction", "embedding": [1.0, 0.0]},
            {"content": "photosynthesis dark reaction", "embedding": [0.0, 1.0]},
            {"content": "unrelated note", "embedding": [0.5, 0.5]},
        ],
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})

    first = await retrieval.search_with_meta(
        _ctx(space_id), "photosynthesis", filters=filters
    )
    retrieval.invalidate_cache()
    second = await retrieval.search_with_meta(
        _ctx(space_id), "photosynthesis", filters=filters
    )

    assert [chunk.chunk_id for chunk in first.chunks] == [
        chunk.chunk_id for chunk in second.chunks
    ]
    ids = [chunk.chunk_id for chunk in first.chunks]
    assert ids[0] == str(a_id)
    assert set(ids) >= {str(a_id), str(b_id), str(c_id)}
    scores = [chunk.score for chunk in first.chunks]
    assert scores == sorted(scores, reverse=True)
    assert first.routes["vector"]["engine"] == "jsonb_python"


async def test_retrieval_metrics_are_space_scoped(
    db, config: ConfigRegistry
) -> None:
    space_a, space_b = uuid4(), uuid4()
    await _insert_chunks(db, space_a, [{"content": "scope alpha keyword"}], name="a.md")
    await _insert_chunks(db, space_b, [{"content": "scope beta keyword"}], name="b.md")
    retrieval = HybridRetrievalService(db, config)

    await retrieval.search_with_meta(_ctx(space_a), "scope alpha")
    await retrieval.search_with_meta(_ctx(space_b), "scope beta")

    rows_a = await _metric_rows(db, space_a)
    rows_b = await _metric_rows(db, space_b)
    assert len(rows_a) == 1 and len(rows_b) == 1
    assert rows_a[0].space_id == space_a
    assert rows_b[0].space_id == space_b

    summary_a = await aggregate_retrieval_metrics(db, days=7, space_id=space_a)
    assert summary_a["total"] == 1
    assert {route["route"] for route in summary_a["routes"]} == {rows_a[0].route}


async def test_find_similar_chunks_is_space_isolated(
    db, config: ConfigRegistry
) -> None:
    space_a, space_b = uuid4(), uuid4()
    _, (target, close, far) = await _insert_chunks(
        db,
        space_a,
        [
            {"content": "target chunk", "embedding": [1.0, 0.0]},
            {"content": "close chunk", "embedding": [1.0, 0.1]},
            {"content": "far chunk", "embedding": [0.0, 1.0]},
        ],
    )
    _, (foreign,) = await _insert_chunks(
        db,
        space_b,
        [{"content": "foreign chunk", "embedding": [1.0, 0.0]}],
        name="b.md",
    )
    retrieval = HybridRetrievalService(db, config)

    results = await retrieval.find_similar_chunks(space_a, target, top_k=2)
    ids = [chunk.chunk_id for chunk in results]
    assert ids == [str(close), str(far)]
    assert all(chunk.route == "vector_similar" for chunk in results)
    assert results[0].score >= results[1].score
    assert str(foreign) not in ids
    assert results[0].metadata["engine"] == "jsonb_python"

    # 用别 space 的 chunk_id 猜测也不会越界。
    assert await retrieval.find_similar_chunks(space_a, foreign, top_k=2) == []
    metric_rows = await _metric_rows(db, space_a)
    assert [row.route for row in metric_rows] == ["similar_chunk"]


def test_pgvector_statement_renders_expected_sql() -> None:
    space_id = uuid4()
    dialect = postgresql.dialect(paramstyle="named")
    stmt = pgvector_search_statement(
        space_id=space_id,
        query_vector=[1.0, 0.25],
        filters=RetrievalFilters(source_ids=(str(uuid4()),)),
        now=datetime.now(UTC),
        limit=7,
    )
    sql = str(stmt.compile(dialect=dialect))
    assert "FROM knowledge_chunks" in sql
    assert "knowledge_chunks.space_id = :space_id_1" in sql
    assert "embedding_vec <=> CAST(:query_vec AS halfvec)" in sql
    assert "embedding_vec IS NOT NULL" in sql
    assert "ORDER BY" in sql
    assert "LIMIT :param_1" in sql
    assert "knowledge_chunks.source_id IN" in sql

    similar = pgvector_similar_statement(
        space_id=space_id,
        query_vector=[0.5, 0.5],
        limit=3,
        exclude_chunk_id=uuid4(),
    )
    similar_sql = str(similar.compile(dialect=dialect))
    assert "cosine_distance" in similar_sql
    assert "knowledge_chunks.id != :id_1" in similar_sql
    assert "embedding_vec <=> CAST(:query_vec AS halfvec)" in similar_sql
    assert "LIMIT :param_1" in similar_sql


async def test_aggregate_metrics_empty_returns_zeroes(
    db, config: ConfigRegistry
) -> None:
    del config
    summary = await aggregate_retrieval_metrics(db, days=7, space_id=uuid4())
    assert summary["total"] == 0
    assert summary["routes"] == []
    assert summary["cached_rate"] == 0.0
    assert summary["hit_rate"] == 0.0


# ------------------------------------------------------------- metrics endpoint
def _seed_metrics(app, rows: list[dict[str, Any]]) -> None:  # noqa: ANN001
    async def _do() -> None:
        async with app.state.db.session() as session:
            for row in rows:
                session.add(RetrievalMetric(id=uuid4(), **row))

    _run(_do())


def test_retrieval_metrics_endpoint_aggregates_per_route(
    client: TestClient, env: Env, app
) -> None:  # noqa: ANN001
    _seed_metrics(
        app,
        [
            {
                "space_id": env.space_id,
                "query_hash": "a" * 64,
                "route": "hybrid",
                "latency_ms": 10.0,
                "result_count": 3,
                "cached": False,
            },
            {
                "space_id": env.space_id,
                "query_hash": "b" * 64,
                "route": "hybrid",
                "latency_ms": 30.0,
                "result_count": 0,
                "cached": False,
            },
            {
                "space_id": env.space_id,
                "query_hash": "c" * 64,
                "route": "cache_hit",
                "latency_ms": 5.0,
                "result_count": 2,
                "cached": True,
            },
            {
                "space_id": env.other_space_id,
                "query_hash": "d" * 64,
                "route": "keyword",
                "latency_ms": 1.0,
                "result_count": 1,
                "cached": False,
            },
        ],
    )
    response = client.get(
        f"{INGESTION}/retrieval/metrics", headers=env.admin, params={"days": 7}
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 3
    assert body["cached_rate"] == pytest.approx(1 / 3, abs=1e-6)
    assert body["hit_rate"] == pytest.approx(2 / 3, abs=1e-6)
    by_route = {item["route"]: item for item in body["routes"]}
    assert set(by_route) == {"cache_hit", "hybrid"}
    assert by_route["hybrid"]["count"] == 2
    assert by_route["hybrid"]["latency_p95_ms"] == 30.0
    assert by_route["hybrid"]["hit_rate"] == 0.5
    assert by_route["hybrid"]["result_count_avg"] == 1.5
    assert by_route["cache_hit"]["cached_rate"] == 1.0
    assert by_route["cache_hit"]["latency_p50_ms"] == 5.0

    all_spaces = client.get(
        f"{INGESTION}/retrieval/metrics",
        headers=env.admin,
        params={"days": 7, "all_spaces": "true"},
    )
    assert all_spaces.status_code == 200
    assert all_spaces.json()["total"] == 4

    empty_space = client.get(
        f"{INGESTION}/retrieval/metrics",
        headers=_headers(env.admin_id, env.other_space_id, role="admin"),
        params={"days": 1},
    )
    # space B 只有 1 条 keyword 指标；用另一天窗口之外的数据验证 0 口径。
    assert empty_space.json()["total"] == 1


def test_retrieval_metrics_endpoint_requires_admin(
    client: TestClient, env: Env
) -> None:
    forbidden = client.get(
        f"{INGESTION}/retrieval/metrics", headers=env.other_in_a
    )
    assert forbidden.status_code == 403, forbidden.text
    assert forbidden.json()["error"]["code"] == "admin_required"


def test_retrieval_metrics_endpoint_empty_space_returns_zero(
    client: TestClient, env: Env
) -> None:
    response = client.get(
        f"{INGESTION}/retrieval/metrics",
        headers=_headers(env.admin_id, env.other_space_id, role="admin"),
        params={"days": 7},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 0
    assert body["routes"] == []
    assert body["cached_rate"] == 0.0

# ------------------------------------------------- P0 召回回归：旧 chunk 可检索
# 缺陷：SQLite/JSONB 向量路先 ``ORDER BY created_at DESC LIMIT vector_limit``
# 再算余弦，打分窗口外的历史 chunk 永远进不了候选。以下测试固定 created_at，
# 保证“最旧 = 语义最近”这一场景可确定性复现，并覆盖过滤、space 隔离、cap 分批
# 与 index_version 缓存失效。
def _unit_vector(index: int, *, stride: float = 0.02) -> list[float]:
    """2 维单位向量；``index == 0`` 正好是 ``[1.0, 0.0]``（语义最近）。"""

    angle = stride * index
    return [math.cos(angle), math.sin(angle)]


async def _insert_timed_chunks(
    db,
    space_id: UUID,
    specs: list[dict[str, Any]],
    *,
    name: str = "scan.md",
    index_version: int = 1,
    start: datetime | None = None,
    chunk_ids: list[UUID] | None = None,
) -> tuple[UUID, list[UUID]]:
    """插入 chunk，``created_at`` 显式给定以固定新旧顺序。

    旧实现的窗口依赖时间戳，只有时间戳无歧义时缺陷才可复现；这里不依赖
    服务端默认值的秒级精度。

    ``chunk_ids`` 可选：显式钉住主键（默认仍由服务端 ``uuid4`` 生成）。需要断言
    “按 id 升序扫描 / 截断”这类契约的用例必须给固定 id——随机 uuid4 的升序是
    随机的，否则断言会按概率翻车。
    """

    async with db.session() as session:
        document = SourceDocument(
            space_id=space_id,
            user_id=uuid4(),
            name=name,
            mime="text/markdown",
            size_bytes=10,
            sha256=hashlib.sha256(f"{space_id}:{name}:{uuid4()}".encode()).hexdigest(),
            status="parsed",
            parse_generation=1,
            index_version=index_version,
            doc_metadata={},
        )
        session.add(document)
        await session.flush()
        ids: list[UUID] = []
        for offset, item in enumerate(specs):
            content = item["content"]
            row = KnowledgeChunk(
                space_id=space_id,
                source_id=document.id,
                parse_generation=1,
                index_version=index_version,
                chunk_type=item.get("chunk_type", "text"),
                title=item.get("title"),
                content=content,
                content_hash=hashlib.sha256(content.encode()).hexdigest(),
                source_page=item.get("source_page", 1),
                embedding=item.get("embedding"),
            )
            if chunk_ids is not None:
                row.id = chunk_ids[offset]
            if start is not None:
                row.created_at = start + timedelta(minutes=offset)
            session.add(row)
            await session.flush()
            ids.append(row.id)
        return document.id, ids


async def test_vector_route_recalls_oldest_semantically_closest_chunk(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    _, ids = await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"archive scan chunk {index}", "embedding": _unit_vector(index)}
            for index in range(60)
        ],
        start=base,
    )
    # i == 0 是最旧的一行，也是语义最近的一行。旧实现
    # “created_at DESC LIMIT 50” 的窗口是 i59..i10，永远看不到它。
    best_id = str(ids[0])
    retrieval = HybridRetrievalService(db, config)
    result = await retrieval.search_with_meta(
        _ctx(space_id),
        # 与内容无词面重叠：只验证向量路，不受 keyword 路干扰。
        "semantic recall probe",
        filters=RetrievalFilters(extra={"query_embedding": [1.0, 0.0]}),
    )

    assert result.routes["keyword"]["candidates"] == 0
    vector = result.routes["vector"]
    assert vector["status"] == "ok" and vector["engine"] == "jsonb_python"
    assert vector["candidate_total"] == 60
    assert vector["candidate_scanned"] == 60
    assert vector["truncated"] is False
    assert vector["candidates"] == 50  # vector_limit 只截结果，不截候选
    assert result.chunks[0].chunk_id == best_id
    # 证明确实是旧实现的漏召回：DESC 前 50 条内不含 i == 0。
    old_window = {str(ids[index]) for index in range(10, 60)}
    assert best_id not in old_window


async def test_vector_candidates_keep_source_and_chunk_type_filters(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    doc_a, a_ids = await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"doc-a chunk {index}", "embedding": _unit_vector(index)}
            for index in range(30)
        ],
        name="a.md",
        start=base,
    )
    _, b_ids = await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"doc-b chunk {index}", "embedding": _unit_vector(index)}
            for index in range(20)
        ],
        name="b.md",
        start=base + timedelta(hours=1),
    )
    _, heading_ids = await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"heading chunk {index}", "chunk_type": "heading"}
            for index in range(3)
        ],
        name="c.md",
        start=base + timedelta(hours=2),
    )
    retrieval = HybridRetrievalService(db, config)

    by_source = await retrieval.search_with_meta(
        _ctx(space_id),
        "filter probe",
        filters=RetrievalFilters(
            source_ids=(str(doc_a),),
            extra={"query_embedding": [1.0, 0.0]},
        ),
    )
    source_vector = by_source.routes["vector"]
    assert source_vector["candidate_total"] == 30
    assert source_vector["candidate_scanned"] == 30
    a_set = {str(item) for item in a_ids}
    returned = {chunk.chunk_id for chunk in by_source.chunks}
    assert returned <= a_set
    assert {str(item) for item in b_ids}.isdisjoint(returned)
    assert str(a_ids[0]) in returned

    retrieval.invalidate_cache()
    by_type = await retrieval.search_with_meta(
        _ctx(space_id),
        "filter probe",
        filters=RetrievalFilters(
            extra={"query_embedding": [1.0, 0.0], "chunk_type": "heading"}
        ),
    )
    type_vector = by_type.routes["vector"]
    assert type_vector["candidate_total"] == len(heading_ids)
    assert {chunk.chunk_id for chunk in by_type.chunks} == {
        str(item) for item in heading_ids
    }
    assert {str(item) for item in a_ids + b_ids}.isdisjoint(
        {chunk.chunk_id for chunk in by_type.chunks}
    )


async def test_vector_candidates_stay_inside_space(db, config: ConfigRegistry) -> None:
    space_a, space_b = uuid4(), uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    _, a_ids = await _insert_timed_chunks(
        db,
        space_a,
        [
            {"content": f"space-a chunk {index}", "embedding": _unit_vector(index)}
            for index in range(60)
        ],
        name="a.md",
        start=base,
    )
    # B 空间放一条与 query 完全一致的向量：若 space 过滤失效它会抢到第一名。
    _, (b_best,) = await _insert_timed_chunks(
        db,
        space_b,
        [{"content": "space-b best", "embedding": [1.0, 0.0]}],
        name="b.md",
        start=base,
    )
    # 这些用例只关心向量路；关键词路已改成 n-gram 词项召回，"space" 这类常见英文
    # 词会命中合成语料，让融合结果混入关键词路。故显式关掉关键词路。
    config.set_override(space_a, "retrieval", {"keyword_limit": 0})
    retrieval = HybridRetrievalService(db, config)
    result = await retrieval.search_with_meta(
        _ctx(space_a),
        "space isolation probe",
        filters=RetrievalFilters(extra={"query_embedding": [1.0, 0.0]}),
    )

    vector = result.routes["vector"]
    assert vector["candidate_total"] == 60  # 计数也必须 space 内
    assert vector["candidate_scanned"] == 60
    returned = {chunk.chunk_id for chunk in result.chunks}
    assert str(b_best) not in returned
    assert result.chunks[0].chunk_id == str(a_ids[0])


async def test_vector_candidate_cap_batching_matches_single_shot(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"batch chunk {index}", "embedding": _unit_vector(index)}
            for index in range(60)
        ],
        start=base,
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})

    single = await retrieval.search_with_meta(
        _ctx(space_id), "batch probe", filters=filters
    )
    assert single.routes["vector"]["candidate_batches"] == 1
    assert single.routes["vector"]["candidate_scanned"] == 60

    # 小 cap/小批次同样扫全量候选：结果必须与一次性扫描逐元素一致。
    retrieval.invalidate_cache()
    config.set_override(
        space_id,
        "retrieval",
        {"vector_candidate_cap": 10_000, "vector_candidate_batch_size": 2},
    )
    batched = await retrieval.search_with_meta(
        _ctx(space_id), "batch probe", filters=filters
    )
    vector = batched.routes["vector"]
    assert batched.cached is False
    assert vector["candidate_batches"] == 30
    assert vector["candidate_scanned"] == 60
    assert vector["truncated"] is False
    assert [(chunk.chunk_id, chunk.score) for chunk in batched.chunks] == [
        (chunk.chunk_id, chunk.score) for chunk in single.chunks
    ]


async def test_vector_candidate_cap_truncation_is_reported(
    db, config: ConfigRegistry, caplog
) -> None:
    space_id = uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    # 主键必须钉死：cap 截断的契约是「按 id 升序取前 cap 条」，而随机 uuid4 的升序
    # 本身是随机的——旧写法断言“首个插入的 chunk 恰好不在 id 升序前 4 名”，在
    # 60 行里约有 4/60 ≈ 6.7% 概率翻车。``UUID(int=i)`` 让 id 升序 == 插入序，
    # 哪些 chunk 会被纳入、哪些会被 cap 丢掉因此完全确定（与实现契约一致）。
    fixed_ids = [UUID(int=index + 1) for index in range(60)]
    _, ids = await _insert_timed_chunks(
        db,
        space_id,
        [
            {"content": f"capped chunk {index}", "embedding": _unit_vector(index)}
            for index in range(60)
        ],
        start=base,
        chunk_ids=fixed_ids,
    )
    assert ids == fixed_ids
    assert sorted(fixed_ids) == fixed_ids  # id 升序 == 插入序，断言前提成立

    config.set_override(
        space_id,
        "retrieval",
        {"vector_candidate_cap": 4, "vector_candidate_batch_size": 2, "keyword_limit": 0},
    )
    retrieval = HybridRetrievalService(db, config)

    with caplog.at_level(logging.WARNING, logger="app.modules.ingestion.retrieval"):
        result = await retrieval.search_with_meta(
            _ctx(space_id),
            "cap probe",
            filters=RetrievalFilters(extra={"query_embedding": [1.0, 0.0]}),
        )

    vector = result.routes["vector"]
    assert vector["candidate_total"] == 60
    assert vector["candidate_cap"] == 4
    assert vector["candidate_scanned"] == 4
    assert vector["candidate_batches"] == 2
    assert vector["candidate_batch_size"] == 2
    assert vector["truncated"] is True
    assert "vector_candidate_cap" in caplog.text

    # 截断是按 id 升序取的前 cap 条（不是 created_at 窗口）：先对着库独立验一遍
    # “前 4 条”到底是哪些，再把 route 元数据与返回结果对齐。
    async with db.session() as session:
        scanned = list(
            (
                await session.execute(
                    select(KnowledgeChunk.id)
                    .where(KnowledgeChunk.space_id == space_id)
                    .order_by(KnowledgeChunk.id.asc())
                    .limit(4)
                )
            )
            .scalars()
            .all()
        )
    assert scanned == fixed_ids[:4]

    # 被纳入的恰好是这 4 条（keep=vector_limit=50 > cap，扫到的候选全部保留）。
    returned = {chunk.chunk_id for chunk in result.chunks}
    assert returned == {str(item) for item in scanned}
    assert len(result.chunks) == 4
    # 语义最近的是 chunk 0（_unit_vector(0) == [1.0, 0.0]），它在前 4 名内，排第一。
    assert result.chunks[0].chunk_id == str(fixed_ids[0])
    # cap 之外的第一条与最旧的一条永不进入候选 —— 截断的确定性证据。
    assert str(fixed_ids[4]) not in returned
    assert str(fixed_ids[-1]) not in returned


async def test_retrieval_cache_key_includes_index_version(
    db, config: ConfigRegistry
) -> None:
    space_id = uuid4()
    base = datetime(2020, 1, 1, tzinfo=UTC)
    _, (first_id,) = await _insert_timed_chunks(
        db,
        space_id,
        [{"content": "cache v1 chunk", "embedding": [1.0, 0.0]}],
        name="v1.md",
        start=base,
    )
    retrieval = HybridRetrievalService(db, config)
    filters = RetrievalFilters(extra={"query_embedding": [1.0, 0.0]})

    first = await retrieval.search_with_meta(
        _ctx(space_id), "cache probe", filters=filters
    )
    assert first.cached is False and first.index_version == 1
    keys = retrieval.cache.keys()
    assert keys and all(key[0] == str(space_id) for key in keys)
    assert all(key[1] == 1 for key in keys)
    assert first.chunks[0].chunk_id == str(first_id)

    hit = await retrieval.search_with_meta(
        _ctx(space_id), "cache probe", filters=filters
    )
    assert hit.cached is True

    # index_version 变化 → key 变化 → 不复用旧结果，且能看到新 chunk。
    _, (second_id,) = await _insert_timed_chunks(
        db,
        space_id,
        [{"content": "cache v2 chunk", "embedding": [0.0, 1.0]}],
        name="v2.md",
        index_version=2,
        start=base + timedelta(hours=1),
    )
    fresh = await retrieval.search_with_meta(
        _ctx(space_id), "cache probe", filters=filters
    )
    assert fresh.cached is False
    assert fresh.index_version == 2
    assert str(second_id) in {chunk.chunk_id for chunk in fresh.chunks}
    assert any(key[1] == 2 for key in retrieval.cache.keys())