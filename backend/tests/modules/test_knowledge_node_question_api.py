"""A2 HTTP surface: ``/knowledge/nodes/{id}/questions`` and reverse lookup.

The mapping stores question UUIDs only; the ``questions`` table is never
imported. Write needs admin/teacher/owner, reads need an authenticated space.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.kernel.config.settings import Settings
from app.kernel.db.database import Database
from app.kernel.registry import ModuleRegistry
from app.main import create_app
from app.modules.knowledge.models import KnowledgeNode
from app.modules.knowledge.module import module as knowledge_module

BASE = "/api/v1/knowledge"
SPACE_ID = uuid4()
OTHER_SPACE_ID = uuid4()
USER_ID = uuid4()


def headers(role: str = "teacher", space_id: UUID = SPACE_ID) -> dict[str, str]:
    return {
        "X-User-Id": str(USER_ID),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


@pytest.fixture
def api_app(settings: Settings) -> Iterator[FastAPI]:
    registry = ModuleRegistry(specs=[knowledge_module])
    application = create_app(settings=settings, registry=registry)
    asyncio.run(application.state.db.create_all())
    try:
        yield application
    finally:
        asyncio.run(application.state.db.dispose())


@pytest.fixture
def api(api_app: FastAPI) -> Iterator[TestClient]:
    with TestClient(api_app) as client:
        yield client


def _error_code(response) -> str:  # noqa: ANN001 - 与仓库其他 API 测试同款
    return response.json()["error"]["code"]


def _create_public_node(api: TestClient, code: str = "node-1") -> str:
    response = api.post(
        f"{BASE}/nodes",
        json={"stage_tag": "middle", "subject": "math", "code": code, "name": "知识点"},
        headers=headers(),
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _create_course_node(
    api_app: FastAPI, space_id: UUID, code: str = "course-node"
) -> str:
    """Course nodes come from curriculum materialisation, not the CRUD API."""

    async def seed() -> str:
        async with api_app.state.db.session() as session:
            row = KnowledgeNode(
                stage_tag="middle",
                subject="math",
                code=code,
                name="课程知识点",
                scope="course",
                space_id=space_id,
                topic_id=uuid4(),
                source_ref=f"curriculum:{uuid4()}",
            )
            session.add(row)
            await session.commit()
            return str(row.id)

    return asyncio.run(seed())


def _link(
    api: TestClient,
    node_id: str,
    question_ids: list[str],
    *,
    role: str = "teacher",
    space_id: UUID = SPACE_ID,
    body_space_id: UUID | None = None,
    **extra,
) -> object:
    payload: dict = {"question_ids": question_ids, **extra}
    if body_space_id is not None:
        payload["space_id"] = str(body_space_id)
    return api.post(
        f"{BASE}/nodes/{node_id}/questions",
        json=payload,
        headers=headers(role, space_id),
    )


def test_write_is_idempotent_and_reads_by_node_and_question(api: TestClient) -> None:
    node_id = _create_public_node(api)
    q1, q2 = str(uuid4()), str(uuid4())

    first = _link(
        api,
        node_id,
        [q1, q2, q1],
        locator="p.12#3",
        review_status="approved",
    )
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["created"] == 2
    assert body["existing"] == 0
    assert set(body["question_ids"]) == {q1, q2}
    assert body["missing_nodes"] == []

    again = _link(api, node_id, [q1]).json()
    assert (again["created"], again["existing"]) == (0, 1)

    listed = api.get(
        f"{BASE}/nodes/{node_id}/questions", headers=headers()
    )
    assert listed.status_code == 200, listed.text
    items = listed.json()["items"]
    assert {item["question_id"] for item in items} == {q1, q2}
    assert all(item["locator"] == "p.12#3" for item in items)
    assert all(item["review_status"] == "approved" for item in items)

    reverse = api.get(f"{BASE}/questions/{q1}/nodes", headers=headers())
    assert reverse.status_code == 200, reverse.text
    assert reverse.json()["node_ids"] == [node_id]


def test_cross_space_course_node_is_404_and_reverse_lookup_is_filtered(
    api: TestClient, api_app: FastAPI
) -> None:
    node_id = _create_course_node(api_app, SPACE_ID)
    question_id = str(uuid4())
    assert _link(api, node_id, [question_id]).status_code == 201

    # Owner space sees the mapping; another space gets 404 / empty reverse.
    assert (
        api.get(f"{BASE}/nodes/{node_id}/questions", headers=headers()).status_code
        == 200
    )
    hidden = api.get(
        f"{BASE}/nodes/{node_id}/questions",
        headers=headers(space_id=OTHER_SPACE_ID),
    )
    assert hidden.status_code == 404

    forbidden_write = _link(
        api, node_id, [question_id], space_id=OTHER_SPACE_ID
    )
    assert forbidden_write.status_code == 404

    empty = api.get(
        f"{BASE}/questions/{question_id}/nodes",
        headers=headers(space_id=OTHER_SPACE_ID),
    )
    assert empty.status_code == 200
    assert empty.json()["node_ids"] == []


def test_space_id_body_must_match_header(api: TestClient) -> None:
    node_id = _create_public_node(api)
    response = _link(api, node_id, [str(uuid4())], body_space_id=OTHER_SPACE_ID)
    assert response.status_code == 403
    assert _error_code(response) == "space_mismatch"


def test_invalid_uuid_is_422_and_missing_node_is_404(api: TestClient) -> None:
    node_id = _create_public_node(api)
    invalid = _link(api, node_id, ["not-a-uuid"])
    assert invalid.status_code == 422

    missing = _link(api, str(uuid4()), [str(uuid4())])
    assert missing.status_code == 404
    assert _error_code(missing) == "node_not_found"

    assert (
        api.get(
            f"{BASE}/nodes/{uuid4()}/questions", headers=headers()
        ).status_code
        == 404
    )


def test_write_requires_editor_but_reads_allow_members(api: TestClient) -> None:
    node_id = _create_public_node(api)
    denied = _link(api, node_id, [str(uuid4())], role="student")
    assert denied.status_code == 403
    assert _error_code(denied) == "write_requires_role"

    assert (
        api.get(
            f"{BASE}/nodes/{node_id}/questions", headers=headers("member")
        ).status_code
        == 200
    )
    assert (
        api.get(f"{BASE}/questions/{uuid4()}/nodes", headers=headers("member")).status_code
        == 200
    )
