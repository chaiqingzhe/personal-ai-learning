"""``POST/GET /api/v1/memory/assertions``（阶段 5A HTTP）。

路由由主 Agent 在 ``module.py`` 统一挂载；本测试在独立 app 上显式
``include_router``，不修改产品装配代码。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.memory.models import MemoryAssertion

BASE = "/api/v1/memory"


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _error_code(response) -> str:  # noqa: ANN001
    return response.json()["error"]["code"]


@dataclass(slots=True)
class ApiEnv:
    user_id: UUID
    other_id: UUID
    space_id: UUID
    kp1: UUID
    event_a1: UUID
    event_a2: UUID
    event_b: UUID
    user: dict[str, str]
    other: dict[str, str]


@pytest.fixture
def env(app) -> ApiEnv:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.attempts.models import AttemptEvent
    from app.modules.identity.models import Space, SpaceMembership, User

    user_id, other_id = uuid4(), uuid4()
    space_id = uuid4()
    kp1 = uuid4()
    joined = datetime.now(UTC)
    stage = next(iter(app.state.config.get(None, "stage_profiles")), "middle")

    def _event(owner: UUID, kp: UUID, created_at: datetime) -> AttemptEvent:
        return AttemptEvent(
            attempt_id=uuid4(),
            space_id=space_id,
            user_id=owner,
            question_id=uuid4(),
            question_version=1,
            evidence_type="E1",
            hint_level_used="L0",
            is_correct=True,
            evidence_weight=1.0,
            client_attempt_id=uuid4(),
            knowledge_point_id=kp,
            created_at=created_at,
        )

    now = datetime.now(UTC)
    events = [
        _event(user_id, kp1, now - timedelta(hours=3)),
        _event(user_id, uuid4(), now - timedelta(hours=2)),
        _event(other_id, kp1, now - timedelta(hours=1)),
    ]

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@memory-api.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@memory-api.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="断言 API 空间",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=user_id,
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
                    *events,
                ]
            )

    _run(_seed())
    return ApiEnv(
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        kp1=kp1,
        event_a1=events[0].attempt_id,
        event_a2=events[1].attempt_id,
        event_b=events[2].attempt_id,
        user=_headers(user_id, space_id),
        other=_headers(other_id, space_id),
    )


@pytest.fixture
def api_client(app, env):  # noqa: ANN001
    from app.modules.memory.assertions_api import router as assertions_router

    app.include_router(assertions_router, prefix=BASE)
    with TestClient(app) as client:
        yield client


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "scope": "subject",
        "academic_subject": "数学",
        "fact_type": "preference",
        "predicate": "preferred_example_order",
        "content": "偏好先看例题再练习",
        "confidence": 0.6,
    }
    payload.update(overrides)
    return payload


def _create(client: TestClient, headers: dict[str, str], **overrides: Any):  # noqa: ANN001
    return client.post(f"{BASE}/assertions", headers=headers, json=_payload(**overrides))


def _seed_proposed(
    app,  # noqa: ANN001
    *,
    user_id: UUID,
    subject_key: str,
    predicate: str,
    content: str,
) -> UUID:
    row = MemoryAssertion(
        id=uuid4(),
        user_id=user_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="user",
        subject_id=str(user_id),
        subject_key=subject_key,
        predicate=predicate,
        object_value=content,
        object_type="text",
        content=content,
        fact_type="preference",
        confidence=0.5,
        status="proposed",
        version=1,
        review_required=False,
        created_by="user",
    )

    async def _insert() -> None:
        async with app.state.db.session() as session:
            session.add(row)

    _run(_insert())
    return row.id


# --------------------------------------------------------------- 创建
def test_create_subject_assertion_201(env: ApiEnv, api_client: TestClient) -> None:
    response = _create(
        api_client, env.user, source_event_ids=[str(env.event_a1)]
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["request_id"]
    assert body["subject_type"] == "subject"
    assert body["subject_id"] == "数学"
    assert body["subject_key"] == "subject:数学"
    assert body["academic_subject"] == "数学"
    assert body["knowledge_point_id"] is None
    assert body["status"] == "accepted"
    assert body["version"] == 1
    assert body["evidence_summary"] == {
        "count": 1,
        "roles": {"supports": 1},
        "source_kinds": ["attempt_event"],
    }


def test_create_knowledge_point_assertion_201(env: ApiEnv, api_client: TestClient) -> None:
    response = _create(
        api_client,
        env.user,
        scope="knowledge_point",
        knowledge_point_id=str(env.kp1),
        fact_type="difficulty",
        predicate="difficulty_in",
        content="在函数定义上容易混淆",
        source_event_ids=[str(env.event_a1)],
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["subject_type"] == "knowledge_point"
    assert body["subject_id"] == str(env.kp1)
    assert body["knowledge_point_id"] == str(env.kp1)


def test_create_is_idempotent_200(env: ApiEnv, api_client: TestClient) -> None:
    first = _create(api_client, env.user, source_event_ids=[str(env.event_a1)])
    assert first.status_code == 201
    second = _create(api_client, env.user, source_event_ids=[str(env.event_a1)])
    assert second.status_code == 200, second.text
    assert second.json()["id"] == first.json()["id"]


def test_create_conflict_409(env: ApiEnv, api_client: TestClient) -> None:
    assert _create(api_client, env.user, source_event_ids=[str(env.event_a1)]).status_code == 201
    response = _create(
        api_client,
        env.user,
        content="另一条偏好",
        source_event_ids=[str(env.event_a1)],
    )
    assert response.status_code == 409
    assert _error_code(response) == "slot_occupied"


def test_create_validation_errors(env: ApiEnv, api_client: TestClient) -> None:
    no_evidence = _create(api_client, env.user, source_event_ids=[])
    assert no_evidence.status_code == 422
    assert _error_code(no_evidence) == "evidence_required"

    user_scope = _create(api_client, env.user, scope="user")
    assert user_scope.status_code == 422
    assert _error_code(user_scope) == "validation_failed"

    bad_subject = _create(api_client, env.user, academic_subject="数学:代数")
    assert bad_subject.status_code == 422
    assert _error_code(bad_subject) == "invalid_subject"

    bad_predicate = _create(api_client, env.user, predicate="difficulty_in")
    assert bad_predicate.status_code == 422
    assert _error_code(bad_predicate) == "predicate_not_allowed"

    missing_kp = _create(api_client, env.user, scope="knowledge_point")
    assert missing_kp.status_code == 422
    assert _error_code(missing_kp) == "validation_failed"


def test_create_kp_evidence_mismatch_422(env: ApiEnv, api_client: TestClient) -> None:
    response = _create(
        api_client,
        env.user,
        scope="knowledge_point",
        knowledge_point_id=str(uuid4()),
        fact_type="difficulty",
        predicate="difficulty_in",
        source_event_ids=[str(env.event_a1)],
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "validation_failed"
    assert body["error"]["details"]["reason"] == "knowledge_point_evidence_mismatch"


def test_create_requires_user(env: ApiEnv, api_client: TestClient) -> None:
    response = api_client.post(
        f"{BASE}/assertions",
        headers={"X-Space-Id": str(env.space_id)},
        json=_payload(source_event_ids=[str(env.event_a1)]),
    )
    assert response.status_code == 401
    assert _error_code(response) == "user_required"


# --------------------------------------------------------------- 读取
def _seed_filter_matrix(
    client: TestClient, env: ApiEnv
) -> tuple[str, str, str, str]:
    """数学学科 2 条 + 数学知识点 1 条 + 物理学科 1 条。"""

    math_example = _create(
        client, env.user, source_event_ids=[str(env.event_a1)]
    ).json()["id"]
    math_practice = _create(
        client,
        env.user,
        predicate="preferred_practice_mode",
        content="偏好先练习再看解析",
        source_event_ids=[str(env.event_a1)],
    ).json()["id"]
    math_kp = _create(
        client,
        env.user,
        scope="knowledge_point",
        knowledge_point_id=str(env.kp1),
        fact_type="difficulty",
        predicate="difficulty_in",
        content="在函数定义上容易混淆",
        source_event_ids=[str(env.event_a1)],
    ).json()["id"]
    physics = _create(
        client,
        env.user,
        academic_subject="物理",
        fact_type="goal",
        predicate="aims_for",
        content="想弄懂受力分析",
        source_event_ids=[str(env.event_a2)],
    ).json()["id"]
    return math_example, math_practice, math_kp, physics


def test_list_filters_by_academic_subject_subject_type_and_kp(
    env: ApiEnv, api_client: TestClient
) -> None:
    _, _, math_kp, _ = _seed_filter_matrix(api_client, env)

    by_academic = api_client.get(
        f"{BASE}/assertions", headers=env.user, params={"academic_subject": "数学"}
    )
    assert by_academic.status_code == 200, by_academic.text
    assert by_academic.json()["total"] == 3

    by_subject_key = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"subject": "subject:数学"},
    )
    assert by_subject_key.json()["total"] == 2

    by_subject_id = api_client.get(
        f"{BASE}/assertions", headers=env.user, params={"subject": "数学"}
    )
    assert by_subject_id.json()["total"] == 2

    by_type = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"subject_type": "knowledge_point"},
    )
    assert by_type.json()["total"] == 1
    assert by_type.json()["items"][0]["id"] == math_kp

    by_kp = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"knowledge_point_id": str(env.kp1)},
    )
    assert by_kp.json()["total"] == 1
    assert by_kp.json()["items"][0]["knowledge_point_id"] == str(env.kp1)


def test_list_filters_by_fact_type_predicate_and_paginates(
    env: ApiEnv, api_client: TestClient
) -> None:
    _seed_filter_matrix(api_client, env)

    by_fact = api_client.get(
        f"{BASE}/assertions", headers=env.user, params={"fact_type": "preference"}
    )
    assert by_fact.json()["total"] == 2

    by_predicate = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"predicate": "preferred_example_order"},
    )
    assert by_predicate.json()["total"] == 1

    page = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"limit": 1, "offset": 1},
    )
    body = page.json()
    assert body["total"] == 4
    assert body["limit"] == 1
    assert body["offset"] == 1
    assert len(body["items"]) == 1


def test_list_default_hides_proposed_and_soft_deleted(
    env: ApiEnv, api_client: TestClient, app
) -> None:  # noqa: ANN001
    _seed_filter_matrix(api_client, env)
    proposed_id = _seed_proposed(
        app,
        user_id=env.user_id,
        subject_key="subject:数学",
        predicate="prefers",
        content="未确认的偏好",
    )

    default = api_client.get(f"{BASE}/assertions", headers=env.user)
    assert default.json()["total"] == 4
    assert proposed_id not in {item["id"] for item in default.json()["items"]}

    proposed = api_client.get(
        f"{BASE}/assertions", headers=env.user, params={"status": "proposed"}
    )
    assert proposed.json()["total"] == 1

    # 软删：单条 404，列表不再返回。
    target = default.json()["items"][0]["id"]
    deleted = api_client.post(
        f"{BASE}/lifecycle/assertions/{target}/delete",
        headers=env.user,
        json={"expected_version": 1, "reason": "user_request"},
    )
    assert deleted.status_code == 200, deleted.text

    assert (
        api_client.get(f"{BASE}/assertions/{target}", headers=env.user).status_code
        == 404
    )
    after = api_client.get(f"{BASE}/assertions", headers=env.user)
    assert target not in {item["id"] for item in after.json()["items"]}


def test_get_assertion_and_cross_account_404(
    env: ApiEnv, api_client: TestClient
) -> None:
    created = _create(api_client, env.user, source_event_ids=[str(env.event_a1)])
    assertion_id = created.json()["id"]

    mine = api_client.get(f"{BASE}/assertions/{assertion_id}", headers=env.user)
    assert mine.status_code == 200
    assert mine.json()["id"] == assertion_id
    assert mine.json()["request_id"]

    theirs = api_client.get(f"{BASE}/assertions/{assertion_id}", headers=env.other)
    assert theirs.status_code == 404
    assert _error_code(theirs) == "assertion_not_found"

    missing = api_client.get(f"{BASE}/assertions/{uuid4()}", headers=env.user)
    assert missing.status_code == 404
    assert _error_code(missing) == "assertion_not_found"


def test_cross_account_write_with_foreign_event_422(
    env: ApiEnv, api_client: TestClient
) -> None:
    response = _create(
        api_client, env.other, source_event_ids=[str(env.event_a1)]
    )
    assert response.status_code == 422
    body = response.json()
    assert body["error"]["code"] == "evidence_required"
    assert body["error"]["details"]["reason"] == "foreign_source_event_ids"


def test_list_rejects_invalid_pagination_and_timezone(
    env: ApiEnv, api_client: TestClient
) -> None:
    bad_limit = api_client.get(
        f"{BASE}/assertions", headers=env.user, params={"limit": 0}
    )
    assert bad_limit.status_code == 422
    assert _error_code(bad_limit) == "validation_failed"

    naive = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"valid_at": "2026-12-10T08:00:00"},
    )
    assert naive.status_code == 422
    assert _error_code(naive) == "validation_failed"


def test_list_time_filters_are_timezone_safe(
    env: ApiEnv, api_client: TestClient
) -> None:
    """回归：带时区的 valid_at/as_of/updated_since 不得因 NameError 变 500。"""

    _create(api_client, env.user, source_event_ids=[str(env.event_a1)])

    for params in (
        {"valid_at": "2026-12-10T08:00:00+00:00"},
        {"as_of": "2099-01-01T00:00:00+00:00"},
        {"updated_since": "2000-01-01T00:00:00+00:00"},
    ):
        response = api_client.get(
            f"{BASE}/assertions", headers=env.user, params=params
        )
        assert response.status_code == 200, response.text
        assert response.json()["request_id"]

    naive = api_client.get(
        f"{BASE}/assertions",
        headers=env.user,
        params={"valid_at": "2026-12-10T08:00:00"},
    )
    assert naive.status_code == 422
    body = naive.json()
    assert body["error"]["code"] == "validation_failed"
    assert body["error"]["details"]["reason"] == "timezone_required"
