"""阶段 4：生命周期 HTTP 路由测试（最小 FastAPI app + 依赖覆盖）。

不依赖 ``module.py`` 注册：直接把 ``lifecycle.api.router`` 挂到只含
``app.state.db`` 的最小应用上，``require_user`` 用 ``dependency_overrides``
固定为测试身份；错误体用 kernel 同构的 ``AppError`` 处理器转 JSON。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import AppError
from app.kernel.http.security import require_user
from app.modules.memory.lifecycle.api import router as lifecycle_router
from app.modules.memory.models import MemoryAssertion, MemoryEvidence, UserMemoryFact

PREFIX = "/api/v1/memory"


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class ApiEnv:
    user: RequestContext
    user_id: UUID
    space_id: UUID
    event_a: UUID
    event_b: UUID
    a_state: UUID
    a_archive: UUID
    a_delete: UUID
    a_evidence: UUID
    a_old_deleted: UUID


def _assertion(
    user_id: UUID,
    space_id: UUID,
    now: datetime,
    *,
    subject_key: str,
    status: str = "accepted",
    deleted_at: datetime | None = None,
    legacy_fact_id: UUID | None = None,
) -> MemoryAssertion:
    return MemoryAssertion(
        id=uuid4(),
        user_id=user_id,
        space_id=space_id,
        assertion_type="preference",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="user",
        subject_id=str(user_id),
        subject_key=subject_key,
        predicate="prefers",
        object_value="x",
        object_type="text",
        content=f"断言 {subject_key}",
        confidence=0.8,
        status=status,
        valid_from=now - timedelta(days=60),
        recorded_at=now - timedelta(days=60),
        updated_at=now - timedelta(days=60),
        version=1,
        created_by="user",
        deleted_at=deleted_at,
        deleted_by="user" if deleted_at is not None else None,
        delete_reason="user_request" if deleted_at is not None else None,
        legacy_fact_id=legacy_fact_id,
    )


def _fact(user_id: UUID, space_id: UUID, *, content: str) -> UserMemoryFact:
    return UserMemoryFact(
        id=uuid4(),
        user_id=user_id,
        space_id=space_id,
        fact_type="preference",
        content=content,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        evidence_hash=hashlib.sha256(f"ev:{content}".encode("utf-8")).hexdigest(),
        source_event_ids=[str(uuid4())],
        confidence=0.8,
        status="active",
    )


@pytest.fixture
def env(app) -> ApiEnv:  # noqa: ANN001
    now = datetime.now(UTC)
    user_id, space_id = uuid4(), uuid4()
    event_a, event_b = uuid4(), uuid4()

    fact_state = _fact(user_id, space_id, content="API-状态断言")
    fact_delete = _fact(user_id, space_id, content="API-待删除断言")

    a_state = _assertion(
        user_id, space_id, now, subject_key="api.state", legacy_fact_id=fact_state.id
    )
    a_archive = _assertion(user_id, space_id, now, subject_key="api.archive")
    a_delete = _assertion(
        user_id, space_id, now, subject_key="api.delete", legacy_fact_id=fact_delete.id
    )
    a_evidence = _assertion(user_id, space_id, now, subject_key="api.evidence")
    a_old_deleted = _assertion(
        user_id,
        space_id,
        now,
        subject_key="api.old-deleted",
        deleted_at=now - timedelta(days=31),
    )

    evidence = [
        MemoryEvidence(
            id=uuid4(),
            assertion_id=a_evidence.id,
            user_id=user_id,
            source_kind="attempt_event",
            event_id=event_a,
            evidence_role="supports",
            position=0,
            status="valid",
        ),
        MemoryEvidence(
            id=uuid4(),
            assertion_id=a_evidence.id,
            user_id=user_id,
            source_kind="attempt_event",
            event_id=event_b,
            evidence_role="supports",
            position=1,
            status="valid",
        ),
    ]

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all([fact_state, fact_delete])
            await session.flush()
            session.add_all([a_state, a_archive, a_delete, a_evidence, a_old_deleted])
            await session.flush()
            session.add_all(evidence)

    _run(_seed())
    return ApiEnv(
        user=RequestContext(
            user_id=user_id,
            space_id=space_id,
            role="student",
            request_id="api-lifecycle",
            trace_id="api-lifecycle",
        ),
        user_id=user_id,
        space_id=space_id,
        event_a=event_a,
        event_b=event_b,
        a_state=a_state.id,
        a_archive=a_archive.id,
        a_delete=a_delete.id,
        a_evidence=a_evidence.id,
        a_old_deleted=a_old_deleted.id,
    )


@pytest.fixture
def api_client(app, env) -> TestClient:  # noqa: ANN001
    application = FastAPI()
    application.state.db = app.state.db
    application.include_router(lifecycle_router, prefix=PREFIX)
    application.dependency_overrides[require_user] = lambda: env.user

    @application.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:  # noqa: ARG001
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "error": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                    "request_id": env.user.request_id,
                }
            },
        )

    with TestClient(application) as client:
        yield client


def _transition_url(assertion_id: UUID) -> str:
    return f"{PREFIX}/lifecycle/assertions/{assertion_id}/transitions"


# ------------------------------------------------------------------ 迁移
def test_transitions_route_happy_path_and_conflicts(api_client: TestClient, env: ApiEnv) -> None:
    response = api_client.post(
        _transition_url(env.a_state),
        json={
            "target_status": "retracted",
            "expected_version": 1,
            "reason": "user retracted",
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"] == env.user.request_id
    assert body["assertion_id"] == str(env.a_state)
    assert body["status"] == "retracted"
    assert body["version"] == 2
    assert body["valid_to"] is not None

    illegal = api_client.post(
        _transition_url(env.a_state),
        json={"target_status": "accepted", "expected_version": 2},
    )
    assert illegal.status_code == 409
    assert illegal.json()["error"]["code"] == "invalid_transition"

    mismatch = api_client.post(
        _transition_url(env.a_archive),
        json={"target_status": "archived", "expected_version": 99},
    )
    assert mismatch.status_code == 409
    assert mismatch.json()["error"]["code"] == "version_mismatch"


# --------------------------------------------------------- 软删 / 日志 / 恢复
def test_delete_restore_and_deletion_logs(api_client: TestClient, env: ApiEnv) -> None:
    deleted = api_client.post(
        f"{PREFIX}/lifecycle/assertions/{env.a_delete}/delete",
        json={"expected_version": 1, "reason": "user_request"},
    )
    assert deleted.status_code == 200
    body = deleted.json()
    assert body["assertion_id"] == str(env.a_delete)
    assert body["deletion_log_id"] is not None
    assert body["deleted_at"] is not None

    listed = api_client.get(
        f"{PREFIX}/lifecycle/deletion-logs",
        params={"target_type": "assertion", "target_id": str(env.a_delete)},
    )
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert len(items) == 1
    assert items[0]["request_kind"] == "soft_delete"
    assert items[0]["propagation_status"] == "applied"
    assert items[0]["detail"]["retention_days"] == 30

    restored = api_client.post(
        f"{PREFIX}/lifecycle/assertions/{env.a_delete}/restore",
        json={},
    )
    assert restored.status_code == 200
    assert restored.json()["status"] == "accepted"
    assert restored.json()["version"] == 3

    listed_again = api_client.get(
        f"{PREFIX}/lifecycle/deletion-logs",
        params={"target_type": "assertion", "target_id": str(env.a_delete)},
    )
    # 仓储按 requested_at 倒序返回（最新在前）。
    assert [item["request_kind"] for item in listed_again.json()["items"]] == [
        "correction",
        "soft_delete",
    ]


# -------------------------------------------------------------- 源删除传播
def test_source_deletions_route_dry_run_then_apply(api_client: TestClient, env: ApiEnv) -> None:
    dry = api_client.post(
        f"{PREFIX}/lifecycle/source-deletions",
        json={"event_ids": [str(env.event_a)], "dry_run": True},
    )
    assert dry.status_code == 200
    dry_body = dry.json()
    assert dry_body["dry_run"] is True
    assert dry_body["evidence_tombstoned"] == 1
    assert dry_body["assertions_invalidated"] == 0

    applied = api_client.post(
        f"{PREFIX}/lifecycle/source-deletions",
        json={"event_ids": [str(env.event_a), str(env.event_b)]},
    )
    assert applied.status_code == 200
    body = applied.json()
    assert body["event_count"] == 2
    assert body["evidence_tombstoned"] == 2
    assert body["assertions_affected"] == 1
    assert body["assertions_invalidated"] == 1
    assert body["invalidated_assertion_ids"] == [str(env.a_evidence)]

    replay = api_client.post(
        f"{PREFIX}/lifecycle/source-deletions",
        json={"event_ids": [str(env.event_a), str(env.event_b)]},
    )
    assert replay.status_code == 200
    replay_body = replay.json()
    assert replay_body["event_count"] == 0
    assert replay_body["evidence_tombstoned"] == 0
    assert replay_body["assertions_invalidated"] == 0


def test_source_deletions_route_requires_ids(api_client: TestClient) -> None:
    response = api_client.post(f"{PREFIX}/lifecycle/source-deletions", json={})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_failed"


# --------------------------------------------------------------- 清理 dry-run
def test_cleanup_dry_run_route(api_client: TestClient, env: ApiEnv) -> None:
    response = api_client.post(
        f"{PREFIX}/lifecycle/jobs/cleanup-dry-run",
        json={},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["request_id"] == env.user.request_id
    assert body["job_id"] is not None
    assert body["candidate_count"] == 1
    assert body["candidate_ids"] == [str(env.a_old_deleted)]
    assert body["retention_days"] == 30
    assert body["cutoff"] is not None
