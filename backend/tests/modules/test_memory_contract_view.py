"""``memory`` 契约视图回归（contracts.py 不泄漏 ORM / list_facts 返回视图）。

本文件与既有 18 条功能测试互补，只锁定「契约层只返回视图」这一边界：

1. ``contracts.py`` 源文件不出现数据层模块字样；
2. 经契约类型 ``await list_facts`` 返回 ``(list[MemoryFactView], int)``；
3. ``GET /facts`` 的 item 字段集合与改造前快照一致；
4. ``GET /facts`` 的 ``source_event_ids`` 是字符串数组。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.kernel.contracts.context import RequestContext
from app.modules.memory.contracts import MemoryFactView, MemoryService
from app.modules.memory.service import SqlMemoryService

BASE = "/api/v1/memory"
CONTRACTS_PATH = (
    Path(__file__).resolve().parents[2]
    / "app"
    / "modules"
    / "memory"
    / "contracts.py"
)

#: 改造前 ``MemoryFactOut`` 的字段集合（逐字快照，不得因投影改造而变化）。
EXPECTED_ITEM_KEYS = {
    "id",
    "user_id",
    "space_id",
    "fact_type",
    "content",
    "source_event_ids",
    "confidence",
    "status",
    "created_at",
    "updated_at",
}


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": "student",
    }


@dataclass(slots=True)
class ContractEnv:
    user_id: UUID
    space_id: UUID
    event_id: UUID
    headers: dict[str, str]


@pytest.fixture
def env(app) -> ContractEnv:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.attempts.models import AttemptEvent
    from app.modules.identity.models import Space, SpaceMembership, User

    user_id, space_id, event_id = uuid4(), uuid4(), uuid4()
    joined = datetime.now(UTC)
    stage = next(iter(app.state.config.get(None, "stage_profiles")), "middle")

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@memory-contract.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="契约视图空间",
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
                    AttemptEvent(
                        attempt_id=event_id,
                        space_id=space_id,
                        user_id=user_id,
                        question_id=uuid4(),
                        question_version=1,
                        evidence_type="E1",
                        hint_level_used="L0",
                        is_correct=True,
                        evidence_weight=1.0,
                        client_attempt_id=uuid4(),
                        knowledge_point_id=uuid4(),
                        created_at=datetime.now(UTC),
                    ),
                ]
            )

    _run(_seed())
    return ContractEnv(
        user_id=user_id,
        space_id=space_id,
        event_id=event_id,
        headers=_headers(user_id, space_id),
    )


def _create(client: TestClient, env: ContractEnv) -> Any:
    return client.post(
        f"{BASE}/facts",
        headers=env.headers,
        json={
            "fact_type": "preference",
            "content": "契约视图回归断言",
            "confidence": 0.8,
            "source_event_ids": [str(env.event_id)],
        },
    )


# ------------------------------------------------- ① 契约文件不引用数据层
def test_contracts_source_does_not_reference_orm_models() -> None:
    source = CONTRACTS_PATH.read_text(encoding="utf-8")
    assert "app.modules.memory.models" not in source
    assert "UserMemoryFact" not in source


# --------------------------------------------- ② list_facts 返回视图 + 总数
def test_list_facts_returns_view_tuple(env: ContractEnv, app, client: TestClient) -> None:  # noqa: ANN001
    created = _create(client, env)
    assert created.status_code == 201, created.text

    service = app.state.services.get(MemoryService, requester="test")
    assert isinstance(service, SqlMemoryService)

    ctx = RequestContext(
        user_id=env.user_id,
        space_id=env.space_id,
        role="student",
        request_id="contract-view",
        trace_id="contract-view",
    )
    views, total = _run(service.list_facts(ctx))

    assert isinstance(views, list)
    assert isinstance(total, int)
    assert total == 1
    assert isinstance(views[0], MemoryFactView)
    assert views[0].status == "active"
    assert views[0].updated_at is not None
    assert views[0].source_event_ids == (env.event_id,)


# ------------------------------------------- ③ HTTP item 字段集合快照一致
def test_get_facts_item_matches_snapshot(env: ContractEnv, client: TestClient) -> None:
    created = _create(client, env)
    assert created.status_code == 201, created.text

    body = client.get(f"{BASE}/facts", headers=env.headers).json()
    assert body["total"] == 1
    assert set(body["items"][0]) == EXPECTED_ITEM_KEYS


# ------------------------------------------- ④ source_event_ids 是字符串数组
def test_get_facts_source_event_ids_are_strings(
    env: ContractEnv, client: TestClient
) -> None:
    created = _create(client, env)
    assert created.status_code == 201, created.text

    item = client.get(f"{BASE}/facts", headers=env.headers).json()["items"][0]
    event_ids = item["source_event_ids"]
    assert isinstance(event_ids, list)
    assert event_ids
    assert all(isinstance(value, str) for value in event_ids)
    assert event_ids == [str(env.event_id)]
