"""检索层学科 / 知识点过滤（阶段 5A，SQLite）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.kernel.contracts.context import RequestContext
from app.modules.memory.models import MemoryAssertion
from app.modules.memory.retriever import MemoryRetriever

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=None,
        role="student",
        request_id="req-memory-subject",
        trace_id="trace-memory-subject",
    )


def _assertion(
    user_id: UUID,
    *,
    content: str,
    subject_key: str,
    subject_type: str = "user",
    subject_id: str | None = None,
    academic_subject: str | None = None,
    predicate: str = "prefers",
    embedding: list[float] | None = None,
    recorded_at: datetime = NOW - timedelta(hours=2),
) -> MemoryAssertion:
    return MemoryAssertion(
        id=uuid4(),
        user_id=user_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type=subject_type,
        subject_id=subject_id if subject_id is not None else str(user_id),
        academic_subject=academic_subject,
        subject_key=subject_key,
        predicate=predicate,
        object_value=content,
        object_type="text",
        content=content,
        fact_type="preference",
        confidence=0.8,
        status="accepted",
        valid_from=NOW - timedelta(days=1),
        valid_to=None,
        recorded_at=recorded_at,
        updated_at=recorded_at,
        version=1,
        review_required=False,
        created_by="user",
        embedding=embedding,
    )


async def _seed(db, *assertions: MemoryAssertion) -> None:  # noqa: ANN001
    async with db.session() as session:
        session.add_all(list(assertions))


async def _matrix(db, user_id: UUID) -> dict[str, UUID]:
    kp = uuid4()
    rows = {
        "math_subject": _assertion(
            user_id,
            content="数学例题偏好",
            subject_key="subject:数学",
            subject_type="subject",
            subject_id="数学",
            academic_subject="数学",
            predicate="preferred_example_order",
            embedding=[1.0, 0.0],
        ),
        "math_kp": _assertion(
            user_id,
            content="数学知识点记忆",
            subject_key=f"knowledge_point:{kp}",
            subject_type="knowledge_point",
            subject_id=str(kp),
            academic_subject="数学",
            predicate="difficulty_in",
            embedding=[0.9, 0.1],
        ),
        "physics": _assertion(
            user_id,
            content="物理例题",
            subject_key="subject:物理",
            subject_type="subject",
            subject_id="物理",
            academic_subject="物理",
            predicate="preferred_example_order",
            embedding=[0.8, 0.2],
        ),
        "unscoped": _assertion(
            user_id,
            content="数学通用记忆",
            subject_key="legacy:unscoped",
            subject_type="user",
            subject_id=str(user_id),
            embedding=[0.7, 0.3],
        ),
    }
    await _seed(db, *rows.values())
    ids = {name: row.id for name, row in rows.items()}
    ids["kp"] = kp
    return ids


async def test_keyword_route_filters_by_academic_subject(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", academic_subject="数学"
    )

    assert {item.assertion_id for item in result.items} == {
        ids["math_subject"],
        ids["math_kp"],
    }
    assert result.routes["keyword"]["status"] == "ok"
    assert result.routes["vector"]["status"] == "skipped"


async def test_keyword_route_filters_by_knowledge_point(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", knowledge_point_id=ids["kp"]
    )

    assert [item.assertion_id for item in result.items] == [ids["math_kp"]]
    hit = result.items[0]
    assert hit.subject_type == "knowledge_point"
    assert hit.academic_subject == "数学"
    assert hit.knowledge_point_id == ids["kp"]


async def test_combined_filters_are_intersection(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    result = await MemoryRetriever(db).search(
        _ctx(user_id),
        "数学",
        academic_subject="数学",
        knowledge_point_id=ids["kp"],
    )

    assert [item.assertion_id for item in result.items] == [ids["math_kp"]]


async def test_no_filters_keeps_existing_behavior(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    result = await MemoryRetriever(db).search(_ctx(user_id), "数学")

    assert {item.assertion_id for item in result.items} == {
        ids["math_subject"],
        ids["math_kp"],
        ids["unscoped"],
    }


async def test_vector_route_carries_subject_filter(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    filtered = await MemoryRetriever(db).search(
        _ctx(user_id),
        "任意查询",
        query_vector=[1.0, 0.0],
        academic_subject="数学",
        budget_tokens=4000,
    )
    assert filtered.routes["vector"]["engine"] == "jsonb_python"
    assert filtered.routes["vector"]["candidates"] == 2
    assert {item.assertion_id for item in filtered.items} == {
        ids["math_subject"],
        ids["math_kp"],
    }

    unfiltered = await MemoryRetriever(db).search(
        _ctx(user_id), "任意查询", query_vector=[1.0, 0.0], budget_tokens=4000
    )
    assert unfiltered.routes["vector"]["candidates"] == 4


async def test_hit_projects_subject_fields(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    ids = await _matrix(db, user_id)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", academic_subject="数学", budget_tokens=4000
    )
    by_id = {item.assertion_id: item for item in result.items}

    subject_hit = by_id[ids["math_subject"]]
    assert subject_hit.subject_type == "subject"
    assert subject_hit.academic_subject == "数学"
    assert subject_hit.knowledge_point_id is None

    kp_hit = by_id[ids["math_kp"]]
    assert kp_hit.subject_type == "knowledge_point"
    assert kp_hit.knowledge_point_id == ids["kp"]


async def test_fts_sql_appends_subject_filters(db, monkeypatch) -> None:  # noqa: ANN001
    retriever = MemoryRetriever(db)
    monkeypatch.setattr(retriever, "_is_postgresql", lambda: True)
    kp = uuid4()

    class _Result:
        def all(self):  # noqa: ANN201
            return []

    class _Session:
        def __init__(self) -> None:
            self.statement = ""
            self.params: dict[str, object] = {}

        async def execute(self, statement, params):  # noqa: ANN001, ANN201
            self.statement = str(statement)
            self.params = dict(params)
            return _Result()

    filtered = _Session()
    ids, meta = await retriever._fts_route(  # noqa: SLF001 - 验证裸 SQL 参数化
        filtered,
        uuid4(),
        "math",
        status="accepted",
        valid_at=None,
        academic_subject="数学",
        knowledge_point_id=kp,
    )
    assert ids == []
    assert meta == {"status": "ok", "candidates": 0}
    assert "academic_subject = :academic_subject" in filtered.statement
    assert "subject_type = 'knowledge_point'" in filtered.statement
    assert "subject_id = :knowledge_point_id" in filtered.statement
    assert filtered.params["academic_subject"] == "数学"
    assert filtered.params["knowledge_point_id"] == str(kp)

    unfiltered = _Session()
    await retriever._fts_route(  # noqa: SLF001
        unfiltered, uuid4(), "math", status="accepted", valid_at=None
    )
    assert "academic_subject" not in unfiltered.statement
    assert "academic_subject" not in unfiltered.params
