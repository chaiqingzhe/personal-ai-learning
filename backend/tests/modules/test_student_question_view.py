"""学生版取题投影：``view=student`` 不返回标准答案与解析。

锁定 A3 验收的一条边界：练习页取题不得泄题；默认视图保持兼容。
"""

from __future__ import annotations

from typing import Any
from uuid import uuid4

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
