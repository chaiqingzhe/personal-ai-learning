"""摘要 / 总记忆 HTTP（阶段 5B）。

路由由主 Agent 在 ``module.py`` 统一挂载；本测试在独立 app 上显式
``include_router``，不修改产品装配代码。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.modules.memory.models import MemoryAssertion, MemorySummary

BASE = "/api/v1/memory"


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _error(response):  # noqa: ANN001
    return response.json()["error"]


@dataclass(slots=True)
class ApiEnv:
    user_id: UUID
    other_id: UUID
    space_id: UUID
    user: dict[str, str]
    other: dict[str, str]


def _seed_identity(app, user_id: UUID, other_id: UUID, space_id: UUID) -> None:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.identity.models import Space, SpaceMembership, User

    joined = datetime.now(UTC)
    stage = next(iter(app.state.config.get(None, "stage_profiles")), "middle")

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@memory-insights.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@memory-insights.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="洞察 API 空间",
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
                ]
            )

    _run(_seed())


@pytest.fixture
def env(app) -> ApiEnv:  # noqa: ANN001
    user_id, other_id, space_id = uuid4(), uuid4(), uuid4()
    _seed_identity(app, user_id, other_id, space_id)
    return ApiEnv(
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        user=_headers(user_id, space_id),
        other=_headers(other_id, space_id),
    )


@pytest.fixture
def api_client(app, env):  # noqa: ANN001
    from app.modules.memory.insights_api import router as insights_router

    app.include_router(insights_router, prefix=BASE)
    with TestClient(app) as client:
        yield client


def _seed_summary(
    app,  # noqa: ANN001
    user_id: UUID,
    *,
    status: str = "active",
    tier: str = "long",
    scope_type: str = "user",
    scope_key: str | None = None,
    content: str = "摘要内容",
    generator_version: str = "memory-summary/v1+rule",
    deleted_at: datetime | None = None,
) -> UUID:
    row = MemorySummary(
        user_id=user_id,
        tier=tier,
        scope_type=scope_type,
        scope_key=scope_key or f"user:{user_id}",
        content=content,
        generator_version=generator_version,
        status=status,
        deleted_at=deleted_at,
    )

    async def _insert() -> None:
        async with app.state.db.session() as session:
            session.add(row)

    _run(_insert())
    return row.id


def _seed_assertion(
    app,  # noqa: ANN001
    user_id: UUID,
    *,
    subject: str | None,
    fact_type: str,
    predicate: str,
    content: str = "断言",
    status: str = "accepted",
) -> UUID:
    row = MemoryAssertion(
        user_id=user_id,
        assertion_type="preference" if fact_type == "preference" else "fact",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="subject" if subject else "user",
        subject_id=subject or str(user_id),
        academic_subject=subject,
        subject_key=f"subject:{subject}" if subject else f"user:{user_id}",
        predicate=predicate,
        object_value=content,
        object_type="text",
        content=content,
        fact_type=fact_type,
        confidence=0.6,
        status=status,
        version=1,
        created_by="user",
    )

    async def _insert() -> None:
        async with app.state.db.session() as session:
            session.add(row)

    _run(_insert())
    return row.id


# --------------------------------------------------------------------- auth
def test_endpoints_require_user(api_client: TestClient, env: ApiEnv) -> None:
    assert api_client.get(f"{BASE}/summaries").status_code == 401
    assert api_client.get(f"{BASE}/profile").status_code == 401
    assert (
        api_client.post(
            f"{BASE}/summaries/rebuild",
            headers={"X-Space-Id": str(env.space_id)},
            json={"scope_type": "user", "tier": "long"},
        ).status_code
        == 401
    )


# ----------------------------------------------------------------- summaries
def test_list_summaries_default_hides_stale_and_deleted(
    api_client: TestClient, env: ApiEnv, app
) -> None:  # noqa: ANN001
    active_id = _seed_summary(app, env.user_id, content="当前摘要")
    _seed_summary(
        app, env.user_id, content="过期摘要", status="stale"
    )
    _seed_summary(
        app, env.user_id, content="已删摘要", deleted_at=datetime.now(UTC)
    )

    response = api_client.get(f"{BASE}/summaries", headers=env.user)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["request_id"]
    assert body["total"] == 1
    assert [item["summary_id"] for item in body["items"]] == [str(active_id)]
    assert body["items"][0]["scope_type"] == "user"
    assert body["items"][0]["degraded"] is True

    stale = api_client.get(
        f"{BASE}/summaries", headers=env.user, params={"status": "stale"}
    )
    assert stale.json()["total"] == 1
    assert stale.json()["items"][0]["status"] == "stale"


def test_list_summaries_naive_generated_since_422(
    api_client: TestClient, env: ApiEnv
) -> None:
    response = api_client.get(
        f"{BASE}/summaries",
        headers=env.user,
        params={"generated_since": "2026-12-10T08:00:00"},
    )
    assert response.status_code == 422
    assert _error(response)["details"]["reason"] == "timezone_required"


def test_rebuild_user_without_model_is_degraded(
    api_client: TestClient, env: ApiEnv
) -> None:
    response = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "user", "tier": "long"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["request_id"]
    assert body["degraded"] is True
    assert body["generator_version"].endswith("+rule")
    assert body["scope_key"] == f"user:{env.user_id}"
    assert body["source_assertion_count"] == 0
    assert body["derivation_run_id"]

    listed = api_client.get(f"{BASE}/summaries", headers=env.user)
    assert listed.json()["total"] == 1
    assert listed.json()["items"][0]["summary_id"] == body["summary_id"]


def test_rebuild_validation_errors(api_client: TestClient, env: ApiEnv) -> None:
    missing_subject = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "subject", "tier": "mid"},
    )
    assert missing_subject.status_code == 422
    assert _error(missing_subject)["code"] == "validation_failed"

    bad_scope = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "knowledge_point", "tier": "mid"},
    )
    assert bad_scope.status_code == 422

    bad_tier = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "user", "tier": "forever"},
    )
    assert bad_tier.status_code == 422


def test_rebuild_is_idempotent_without_force(
    api_client: TestClient, env: ApiEnv, app
) -> None:  # noqa: ANN001
    first = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "user", "tier": "long"},
    )
    second = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.user,
        json={"scope_type": "user", "tier": "long"},
    )
    assert second.status_code == 200
    assert second.json()["summary_id"] == first.json()["summary_id"]
    assert second.json()["derivation_run_id"] == first.json()["derivation_run_id"]


# ------------------------------------------------------------------- profile
def test_profile_counts_match_assertions_api(
    api_client: TestClient, env: ApiEnv, app
) -> None:  # noqa: ANN001
    _seed_assertion(
        app, env.user_id, subject="数学", fact_type="preference",
        predicate="preferred_example_order",
    )
    _seed_assertion(
        app, env.user_id, subject="数学", fact_type="goal", predicate="aims_for"
    )
    _seed_assertion(
        app, env.user_id, subject=None, fact_type="preference", predicate="prefers"
    )
    _seed_assertion(
        app, env.user_id, subject="数学", fact_type="goal", predicate="aims_for",
        status="archived",
    )

    assertions = api_client.get(f"{BASE}/assertions", headers=env.user)
    assert assertions.status_code == 200, assertions.text
    assert assertions.json()["total"] == 3

    profile = api_client.get(
        f"{BASE}/profile", headers=env.user, params={"window_days": 0}
    )
    assert profile.status_code == 200, profile.text
    body = profile.json()
    assert body["request_id"]
    assert body["totals"] == {"assertion_count": 3, "subject_count": 1}
    assert body["unscoped"]["assertion_count"] == 1
    assert body["subjects"][0]["academic_subject"] == "数学"
    assert body["subjects"][0]["assertion_count"] == 2
    assert len(body["subjects"][0]["top"]) == 2
    assert body["summary"] is None
    assert body["summary_stale"] is False


def test_profile_empty_account(api_client: TestClient, env: ApiEnv) -> None:
    response = api_client.get(f"{BASE}/profile", headers=env.other)
    assert response.status_code == 200
    body = response.json()
    assert body["totals"] == {"assertion_count": 0, "subject_count": 0}
    assert body["subjects"] == []
    assert body["unscoped"]["assertion_count"] == 0
    assert body["summary"] is None


def test_profile_rejects_bad_window_and_top(
    api_client: TestClient, env: ApiEnv
) -> None:
    assert (
        api_client.get(
            f"{BASE}/profile", headers=env.user, params={"top_per_subject": 0}
        ).status_code
        == 422
    )
    assert (
        api_client.get(
            f"{BASE}/profile", headers=env.user, params={"window_days": -1}
        ).status_code
        == 422
    )


def test_unknown_summary_path_is_404(api_client: TestClient, env: ApiEnv) -> None:
    response = api_client.get(f"{BASE}/summaries/does-not-exist", headers=env.user)
    assert response.status_code == 404


# -------------------------------------------------------------- cross account
def test_cross_account_isolation(api_client: TestClient, env: ApiEnv, app) -> None:  # noqa: ANN001
    _seed_summary(app, env.user_id, content="用户摘要")

    other_list = api_client.get(f"{BASE}/summaries", headers=env.other)
    assert other_list.status_code == 200
    assert other_list.json()["total"] == 0

    other_rebuild = api_client.post(
        f"{BASE}/summaries/rebuild",
        headers=env.other,
        json={"scope_type": "user", "tier": "long"},
    )
    assert other_rebuild.status_code == 200
    assert other_rebuild.json()["scope_key"] == f"user:{env.other_id}"

    mine = api_client.get(f"{BASE}/summaries", headers=env.user)
    assert mine.json()["total"] == 1
    assert mine.json()["items"][0]["content"] == "用户摘要"
