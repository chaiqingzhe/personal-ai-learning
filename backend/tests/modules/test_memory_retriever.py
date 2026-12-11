"""记忆检索层单测（SQLite）：RRF 融合、token 预算、三路召回。

只驱动 ``MemoryRetriever`` 与隔离 SQLite，不启动 HTTP、不跑 alembic。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Unauthorized
from app.modules.memory.models import MemoryAssertion
from app.modules.memory.retriever import (
    RRF_K,
    BudgetReport,
    MemoryRetriever,
    MemorySearchHit,
    apply_token_budget,
    estimate_tokens,
    reciprocal_rank_fusion,
)

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _ctx(user_id: UUID | None) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=None,
        role="student",
        request_id="req-memory-retriever",
        trace_id="trace-memory-retriever",
    )


# ---------------------------------------------------------------------------
# RRF 融合
# ---------------------------------------------------------------------------
def test_rrf_single_route_keeps_rank_order() -> None:
    first, second, third = uuid4(), uuid4(), uuid4()

    fused = reciprocal_rank_fusion({"keyword": [first, second, third]})

    assert [item.key for item in fused] == [first, second, third]
    assert fused[0].score == pytest.approx(1 / (RRF_K + 1))
    assert fused[1].score == pytest.approx(1 / (RRF_K + 2))
    assert fused[0].routes == ("keyword",)


def test_rrf_shared_id_beats_single_route() -> None:
    shared, keyword_only = uuid4(), uuid4()

    fused = reciprocal_rank_fusion(
        {"keyword": [shared, keyword_only], "vector": [shared]}
    )

    assert fused[0].key == shared
    assert set(fused[0].routes) == {"keyword", "vector"}
    assert set(fused[0].route_scores) == {"keyword", "vector"}
    assert fused[0].score == pytest.approx(2 / (RRF_K + 1))
    assert fused[0].score > fused[1].score


def test_rrf_weights_scale_contributions() -> None:
    only = uuid4()

    weighted = reciprocal_rank_fusion({"keyword": [only]}, weights={"keyword": 2.0})
    assert weighted[0].score == pytest.approx(2 / (RRF_K + 1))

    negative = reciprocal_rank_fusion({"keyword": [only]}, weights={"keyword": -3})
    assert negative[0].score == pytest.approx(1 / (RRF_K + 1))


def test_rrf_tie_breaks_on_uuid_string() -> None:
    first, second = UUID(int=1), UUID(int=2)

    fused = reciprocal_rank_fusion({"keyword": [second], "vector": [first]})

    assert [item.key for item in fused] == [first, second]


def test_rrf_dedupes_same_id_within_route() -> None:
    repeated, other = uuid4(), uuid4()

    fused = reciprocal_rank_fusion({"keyword": [repeated, repeated, other]})

    assert [item.key for item in fused] == [repeated, other]
    assert fused[0].score == pytest.approx(1 / (RRF_K + 1))
    assert fused[1].score == pytest.approx(1 / (RRF_K + 2))


def test_rrf_invalid_k_falls_back_to_default() -> None:
    only = uuid4()

    fused = reciprocal_rank_fusion({"keyword": [only]}, k=0)

    assert fused[0].score == pytest.approx(1 / (RRF_K + 1))


# ---------------------------------------------------------------------------
# token 预算
# ---------------------------------------------------------------------------
def test_estimate_tokens_handles_cjk_ascii_and_empty() -> None:
    assert estimate_tokens("") == 0
    assert estimate_tokens("中文字") == 3
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("中ab") == 2


def _hit(tokens: int, content: str = "内容") -> MemorySearchHit:
    return MemorySearchHit(
        assertion_id=uuid4(),
        content=content,
        assertion_type="fact",
        status="accepted",
        confidence=0.5,
        authority_level="self_report",
        origin_type="user_stated",
        valid_from=NOW,
        valid_to=None,
        recorded_at=NOW,
        score=0.1,
        routes=("keyword",),
        route_scores={"keyword": 0.1},
        estimated_tokens=tokens,
    )


def test_apply_token_budget_keeps_whole_items_and_truncates_tail() -> None:
    candidates = [_hit(10), _hit(10), _hit(10)]

    items, report = apply_token_budget(candidates, budget_tokens=25)

    assert [item.estimated_tokens for item in items] == [10, 10]
    assert report.budget_tokens == 25
    assert report.used_tokens == 20
    assert report.candidate_count == 3
    assert report.returned_count == 2
    assert report.truncated is True
    assert report.dropped_count == 1


def test_apply_token_budget_never_truncates_single_content() -> None:
    candidates = [_hit(120, content="超长内容")]

    items, report = apply_token_budget(candidates, budget_tokens=100)

    assert items == []
    assert report.truncated is True
    assert report.dropped_count == 1


def test_apply_token_budget_clamps_budget_to_max() -> None:
    items, report = apply_token_budget([_hit(1)], budget_tokens=999_999)

    assert report.budget_tokens == 4000
    assert len(items) == 1
    assert report.truncated is False


def test_apply_token_budget_clamps_low_budget() -> None:
    items, report = apply_token_budget([_hit(0), _hit(5)], budget_tokens=0)

    assert report.budget_tokens == 1
    assert [item.estimated_tokens for item in items] == [0]
    assert report.truncated is True


# ---------------------------------------------------------------------------
# 检索（SQLite）
# ---------------------------------------------------------------------------
def _assertion(
    user_id: UUID,
    *,
    content: str,
    subject_key: str | None = None,
    status: str = "accepted",
    valid_from: datetime = NOW - timedelta(hours=2),
    valid_to: datetime | None = None,
    recorded_at: datetime = NOW - timedelta(hours=2),
    deleted_at: datetime | None = None,
    embedding: list[float] | None = None,
) -> MemoryAssertion:
    return MemoryAssertion(
        id=uuid4(),
        user_id=user_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="user",
        subject_id=str(user_id),
        subject_key=subject_key or content[:40],
        predicate="prefers",
        object_value=content,
        object_type="text",
        content=content,
        confidence=0.8,
        status=status,
        valid_from=valid_from,
        valid_to=valid_to,
        recorded_at=recorded_at,
        updated_at=recorded_at,
        version=1,
        review_required=False,
        created_by="user",
        deleted_at=deleted_at,
        deleted_by="user" if deleted_at is not None else None,
        delete_reason="user_request" if deleted_at is not None else None,
        embedding=embedding,
    )


async def _seed(db: object, *assertions: MemoryAssertion) -> None:
    async with db.session() as session:  # type: ignore[attr-defined]
        session.add_all(list(assertions))


async def test_search_filters_account_status_liveness(db) -> None:  # noqa: ANN001
    user_id, other_id = uuid4(), uuid4()
    mine = _assertion(user_id, content="喜欢用数学建模")
    proposed = _assertion(
        user_id, content="数学草稿", status="proposed", subject_key="proposed"
    )
    deleted = _assertion(
        user_id,
        content="数学已删除",
        subject_key="deleted",
        deleted_at=NOW - timedelta(hours=1),
    )
    expired = _assertion(
        user_id,
        content="数学已过期",
        subject_key="expired",
        valid_from=NOW - timedelta(hours=5),
        valid_to=NOW - timedelta(hours=1),
        recorded_at=NOW - timedelta(hours=4),
    )
    foreign = _assertion(other_id, content="喜欢用数学建模")
    await _seed(db, mine, proposed, deleted, expired, foreign)

    result = await MemoryRetriever(db).search(_ctx(user_id), "数学")

    assert [item.assertion_id for item in result.items] == [mine.id]


async def test_search_valid_at_uses_interval(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    current = _assertion(user_id, content="当前记忆", subject_key="current")
    historical = _assertion(
        user_id,
        content="历史记忆",
        subject_key="historical",
        valid_from=NOW - timedelta(days=2),
        valid_to=NOW - timedelta(days=1),
        recorded_at=NOW - timedelta(days=2),
    )
    await _seed(db, current, historical)
    retriever = MemoryRetriever(db)

    now_only = await retriever.search(_ctx(user_id), "记忆")
    assert [item.assertion_id for item in now_only.items] == [current.id]

    as_of_past = await retriever.search(
        _ctx(user_id), "记忆", valid_at=NOW - timedelta(days=1, hours=12)
    )
    assert [item.assertion_id for item in as_of_past.items] == [historical.id]


async def test_search_keyword_matches_chinese_substring_and_subject_key(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    by_content = _assertion(
        user_id, content="偏好使用费曼学习法", subject_key="content-case"
    )
    by_subject = _assertion(user_id, content="无关内容", subject_key="费曼笔记-001")
    await _seed(db, by_content, by_subject)

    result = await MemoryRetriever(db).search(_ctx(user_id), "费曼")

    assert {item.assertion_id for item in result.items} == {
        by_content.id,
        by_subject.id,
    }
    assert result.routes["keyword"]["status"] == "ok"


async def test_search_vector_route_orders_by_cosine(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    exact = _assertion(
        user_id, content="向量精确", subject_key="v1", embedding=[1.0, 0.0]
    )
    near = _assertion(
        user_id, content="向量接近", subject_key="v2", embedding=[0.9, 0.1]
    )
    orthogonal = _assertion(
        user_id, content="向量正交", subject_key="v3", embedding=[0.0, 1.0]
    )
    wrong_dim = _assertion(
        user_id, content="维度不符", subject_key="v4", embedding=[1.0]
    )
    await _seed(db, exact, near, orthogonal, wrong_dim)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "任意查询", query_vector=[1.0, 0.0], budget_tokens=4000
    )

    assert result.routes["vector"]["engine"] == "jsonb_python"
    assert result.routes["vector"]["candidates"] == 3
    assert [item.assertion_id for item in result.items] == [
        exact.id,
        near.id,
        orthogonal.id,
    ]


async def test_search_fuses_keyword_and_vector_routes(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    both = _assertion(
        user_id,
        content="数学建模偏好",
        subject_key="both",
        embedding=[1.0, 0.0],
        recorded_at=NOW - timedelta(hours=1),
    )
    keyword_only = _assertion(
        user_id,
        content="数学阅读习惯",
        subject_key="kw",
        embedding=[0.0, 1.0],
        recorded_at=NOW - timedelta(hours=3),
    )
    vector_only = _assertion(
        user_id,
        content="编程偏好",
        subject_key="vec",
        embedding=[0.95, 0.05],
        recorded_at=NOW - timedelta(hours=4),
    )
    await _seed(db, both, keyword_only, vector_only)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", query_vector=[1.0, 0.0], budget_tokens=4000
    )

    assert result.items[0].assertion_id == both.id
    assert set(result.items[0].routes) == {"keyword", "vector"}
    assert result.routes["fused"] == 3
    assert result.routes["returned"] == 3


async def test_search_skips_vector_without_embedder(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    row = _assertion(user_id, content="需要数学", embedding=[1.0, 0.0])
    await _seed(db, row)

    result = await MemoryRetriever(db).search(_ctx(user_id), "数学")

    assert result.routes["vector"] == {
        "status": "skipped",
        "reason": "no_query_embedding",
    }
    assert [item.assertion_id for item in result.items] == [row.id]


async def test_search_uses_injected_embedder(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    row = _assertion(
        user_id, content="需要数学", subject_key="embed", embedding=[1.0, 0.0]
    )
    await _seed(db, row)

    async def _embed(_: str) -> list[float]:
        return [1.0, 0.0]

    result = await MemoryRetriever(db, query_embedder=_embed).search(
        _ctx(user_id), "数学"
    )

    assert result.routes["vector"]["status"] == "ok"
    assert result.routes["vector"]["engine"] == "jsonb_python"
    assert result.routes["vector"]["candidates"] == 1


async def test_search_skips_vector_when_embedder_fails(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    row = _assertion(user_id, content="需要数学", embedding=[1.0, 0.0])
    await _seed(db, row)

    async def _broken(_: str) -> list[float]:
        raise RuntimeError("embedding 服务不可用")

    result = await MemoryRetriever(db, query_embedder=_broken).search(
        _ctx(user_id), "数学"
    )

    assert result.routes["vector"]["status"] == "skipped"
    assert result.routes["vector"]["reason"] == "query_embedding_failed"
    assert [item.assertion_id for item in result.items] == [row.id]


async def test_search_empty_query_returns_empty_result(db) -> None:  # noqa: ANN001
    result = await MemoryRetriever(db).search(_ctx(uuid4()), "   ")

    assert result.items == ()
    assert result.routes == {"status": "empty_query"}
    assert result.budget == BudgetReport(0, 0, 0, 0, False, 0)


async def test_search_requires_user_identity(db) -> None:  # noqa: ANN001
    with pytest.raises(Unauthorized):
        await MemoryRetriever(db).search(_ctx(None), "数学")


async def test_search_rejects_invalid_query_vector(db) -> None:  # noqa: ANN001
    retriever = MemoryRetriever(db)
    for invalid in ([], [float("nan")], ["x"]):
        with pytest.raises(ValueError):
            await retriever.search(_ctx(uuid4()), "数学", query_vector=invalid)


async def test_search_top_k_is_clamped(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    rows = [
        _assertion(
            user_id,
            content=f"数学记忆{index}",
            subject_key=f"k{index}",
            recorded_at=NOW - timedelta(minutes=index),
        )
        for index in range(5)
    ]
    await _seed(db, *rows)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", top_k=2, budget_tokens=4000
    )

    assert len(result.items) == 2
    assert result.routes["keyword"]["candidates"] == 5


async def test_search_budget_reports_truncation(db) -> None:  # noqa: ANN001
    user_id = uuid4()
    rows = [
        _assertion(
            user_id,
            content="数学" + "长内容" * 40,
            subject_key=f"budget-{index}",
            recorded_at=NOW - timedelta(minutes=index),
        )
        for index in range(3)
    ]
    await _seed(db, *rows)

    result = await MemoryRetriever(db).search(
        _ctx(user_id), "数学", budget_tokens=40
    )

    assert result.budget.budget_tokens == 40
    assert result.budget.truncated is True
    assert result.budget.dropped_count == 3
    assert result.items == ()
