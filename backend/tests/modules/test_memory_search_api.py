"""``POST /api/v1/memory/search``（阶段 5A HTTP，不接模型）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.memory.models import MemoryAssertion

BASE = "/api/v1/memory"
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": "student",
    }


@dataclass(slots=True)
class SearchEnv:
    user_id: UUID
    space_id: UUID
    kp: UUID
    user: dict[str, str]


def _assertion(
    user_id: UUID,
    *,
    content: str,
    subject_key: str,
    subject_type: str = "user",
    subject_id: str | None = None,
    academic_subject: str | None = None,
    predicate: str = "prefers",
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
        recorded_at=NOW - timedelta(hours=2),
        updated_at=NOW - timedelta(hours=2),
        version=1,
        review_required=False,
        created_by="user",
    )


@pytest.fixture
def env(app) -> SearchEnv:  # noqa: ANN001
    user_id, space_id, kp = uuid4(), uuid4(), uuid4()
    rows = [
        _assertion(
            user_id,
            content="数学例题偏好",
            subject_key="subject:数学",
            subject_type="subject",
            subject_id="数学",
            academic_subject="数学",
            predicate="preferred_example_order",
        ),
        _assertion(
            user_id,
            content="数学知识点记忆",
            subject_key=f"knowledge_point:{kp}",
            subject_type="knowledge_point",
            subject_id=str(kp),
            academic_subject="数学",
            predicate="difficulty_in",
        ),
        _assertion(
            user_id,
            content="物理例题",
            subject_key="subject:物理",
            subject_type="subject",
            subject_id="物理",
            academic_subject="物理",
            predicate="preferred_example_order",
        ),
        _assertion(
            user_id,
            content="数学通用记忆",
            subject_key="legacy:unscoped",
        ),
    ]

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(rows)

    _run(_seed())
    return SearchEnv(
        user_id=user_id,
        space_id=space_id,
        kp=kp,
        user=_headers(user_id, space_id),
    )


@pytest.fixture
def api_client(app, env):  # noqa: ANN001
    from app.modules.memory.search_api import router as search_router

    app.include_router(search_router, prefix=BASE)
    with TestClient(app) as client:
        yield client


def test_search_returns_subject_filtered_hits(env: SearchEnv, api_client: TestClient) -> None:
    response = api_client.post(
        f"{BASE}/search",
        headers=env.user,
        json={"query": "数学", "academic_subject": "数学"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["request_id"]
    assert body["summaries"] == []
    assert {item["academic_subject"] for item in body["items"]} == {"数学"}
    assert len(body["items"]) == 2
    assert body["routes"]["keyword"]["status"] == "ok"
    assert body["routes"]["vector"] == {
        "status": "skipped",
        "reason": "no_query_embedding",
    }


def test_search_filters_by_knowledge_point(env: SearchEnv, api_client: TestClient) -> None:
    response = api_client.post(
        f"{BASE}/search",
        headers=env.user,
        json={"query": "数学", "knowledge_point_id": str(env.kp)},
    )
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["subject_type"] == "knowledge_point"
    assert items[0]["knowledge_point_id"] == str(env.kp)


def test_search_without_filters_keeps_existing_behavior(
    env: SearchEnv, api_client: TestClient
) -> None:
    response = api_client.post(
        f"{BASE}/search", headers=env.user, json={"query": "数学"}
    )
    assert response.status_code == 200
    assert len(response.json()["items"]) == 3


def test_search_ignores_include_summaries(env: SearchEnv, api_client: TestClient) -> None:
    response = api_client.post(
        f"{BASE}/search",
        headers=env.user,
        json={"query": "数学", "include_summaries": True},
    )
    assert response.status_code == 200
    assert response.json()["summaries"] == []
    assert response.json()["summary_budget"] == {
        "budget_tokens": 400,
        "used_tokens": 0,
        "truncated": False,
    }


def test_empty_query_returns_200_empty_result(
    env: SearchEnv, api_client: TestClient
) -> None:
    response = api_client.post(
        f"{BASE}/search", headers=env.user, json={"query": "   "}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["items"] == []
    assert body["summaries"] == []
    assert body["routes"] == {"status": "empty_query"}


def test_search_requires_user(env: SearchEnv, api_client: TestClient) -> None:
    response = api_client.post(
        f"{BASE}/search",
        headers={"X-Space-Id": str(env.space_id)},
        json={"query": "数学"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "user_required"


def test_search_rejects_invalid_params(env: SearchEnv, api_client: TestClient) -> None:
    for top_k in (0, 101):
        response = api_client.post(
            f"{BASE}/search",
            headers=env.user,
            json={"query": "数学", "top_k": top_k},
        )
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "validation_failed"

    bad_subject = api_client.post(
        f"{BASE}/search",
        headers=env.user,
        json={"query": "数学", "academic_subject": "数学:代数"},
    )
    assert bad_subject.status_code == 422
    assert bad_subject.json()["error"]["code"] == "invalid_subject"

    naive = api_client.post(
        f"{BASE}/search",
        headers=env.user,
        json={"query": "数学", "valid_at": "2026-12-10T08:00:00"},
    )
    assert naive.status_code == 422
    assert naive.json()["error"]["code"] == "validation_failed"
