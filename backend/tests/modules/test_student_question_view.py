"""学生版取题投影：``view=student`` 不返回标准答案与解析。

锁定 A3 验收的一条边界：练习页取题不得泄题；默认视图保持兼容。
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

BASE = "/api/v1/questions"

CREATE: dict[str, Any] = {
    "question_type": "choice",
    "stem": "1+1 等于几？",
    "options": [
        {"key": "A", "text": "2"},
        {"key": "B", "text": "3"},
    ],
    "answer": {"value": "A"},
    "solution_steps": [{"step": 1, "detail": "标准解析：1+1=2"}],
}


def _headers() -> dict[str, str]:
    return {
        "X-User-Id": str(uuid4()),
        "X-Space-Id": str(uuid4()),
        "X-Role": "student",
    }


@pytest.fixture()
def question(client: TestClient) -> tuple[dict[str, Any], dict[str, str]]:
    headers = _headers()
    response = client.post(f"{BASE}/", headers=headers, json=CREATE)
    assert response.status_code == 201, response.text
    return response.json(), headers


def test_default_view_keeps_answer(client: TestClient, question) -> None:
    created, headers = question
    response = client.get(f"{BASE}/{created['question_id']}", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["answer"] == {"value": "A"}
    assert body["solution_steps"]


def test_single_question_student_view_hides_answer(
    client: TestClient, question
) -> None:
    created, headers = question
    response = client.get(
        f"{BASE}/{created['question_id']}",
        headers=headers,
        params={"view": "student"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stem"] == CREATE["stem"]
    assert body["options"] == CREATE["options"]
    assert body["answer"] == {}
    assert body["solution_steps"] == []


def test_list_student_view_hides_answer(client: TestClient, question) -> None:
    created, headers = question

    default = client.get(f"{BASE}/", headers=headers)
    assert default.status_code == 200, default.text
    default_item = next(
        item
        for item in default.json()["items"]
        if item["question_id"] == created["question_id"]
    )
    assert default_item["answer"] == {"value": "A"}

    student = client.get(f"{BASE}/", headers=headers, params={"view": "student"})
    assert student.status_code == 200, student.text
    student_item = next(
        item
        for item in student.json()["items"]
        if item["question_id"] == created["question_id"]
    )
    assert student_item["answer"] == {}
    assert student_item["solution_steps"] == []


def test_invalid_view_is_rejected(client: TestClient, question) -> None:
    created, headers = question
    response = client.get(
        f"{BASE}/{created['question_id']}",
        headers=headers,
        params={"view": "teacher"},
    )
    assert response.status_code == 422


def _space_headers(space_id: str, role: str = "student", user_id: Any = None) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id or uuid4()),
        "X-Space-Id": space_id,
        "X-Role": role,
    }


async def _seed_published_space_question(db: Any, space_id: str) -> str:
    """直接落一条已发布的 space 题：POST 建不了 space 题（要 active 成员）。"""

    from app.modules.questions.models import Question

    question_id = uuid4()
    async with db.session() as session:
        session.add(
            Question(
                id=question_id,
                scope="space",
                space_id=UUID(space_id),
                stage_tag="middle",
                subject="math",
                question_type="choice",
                stem=CREATE["stem"],
                options=CREATE["options"],
                answer={"value": "A"},
                solution_steps=[{"step": 1, "detail": "标准解析：1+1=2"}],
                error_taxonomy=[],
                knowledge_point_ids=[],
                quality_grade="B",
                status="published",
                source="manual",
                version=1,
                created_by=uuid4(),
            )
        )
        await session.commit()
    return str(question_id)


def test_detail_default_view_hides_answer_from_other_students(
    client: TestClient, question, db
) -> None:
    """B4-D1：列表擦干净了，单条详情也不能把标准答案递出去。"""

    _, author = question
    space_id = author["X-Space-Id"]
    question_id = asyncio.run(_seed_published_space_question(db, space_id))
    peer = _space_headers(space_id)
    response = client.get(f"{BASE}/{question_id}", headers=peer)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["stem"] == CREATE["stem"]
    assert body["answer"] == {}
    assert body["solution_steps"] == []


def test_author_still_sees_own_draft_answer(client: TestClient) -> None:
    headers = _headers()
    created = client.post(
        f"{BASE}/", headers=headers, json={**CREATE, "status": "draft"}
    )
    assert created.status_code == 201, created.text
    response = client.get(f"{BASE}/{created.json()['question_id']}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["answer"] == {"value": "A"}


def test_unpublished_question_is_invisible_to_other_students(
    client: TestClient,
) -> None:
    """B4-D2：未发布的题对学员按「不存在」处理，别在单条接口上开后门。"""

    author = _headers()
    created = client.post(
        f"{BASE}/", headers=author, json={**CREATE, "status": "pending"}
    )
    assert created.status_code == 201, created.text
    peer = _space_headers(author["X-Space-Id"])
    response = client.get(f"{BASE}/{created.json()['question_id']}", headers=peer)
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "question_not_found"
