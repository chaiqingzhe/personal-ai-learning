"""A1–A5 整合端到端：资源包离线校验 → 候选导入/发布 → 共享判分 →

课程 next → 节点↔题目映射。

全部走真实 HTTP 契约与真实数据库（``tests/conftest.py`` 的 ``client`` /
``app`` fixture 对子目录生效）；唯一直接写库的是「测试前置」：用户/空间、
课程大纲（生成大纲需要外部模型，故按现有 A4 测试同款方式落库）与只读断言。
不对业务逻辑做 monkeypatch，也不放宽断言。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from app.modules.curriculum.models import CurriculumOutline
from app.modules.identity.models import Space, SpaceMembership, User
from app.modules.knowledge.models import KnowledgeNode
from app.modules.questions import resource_package as rp
from app.modules.questions.models import Question

QUESTIONS = "/api/v1/questions"
ATTEMPTS = "/api/v1/attempts"
CURRICULUM = "/api/v1/curriculum"
KNOWLEDGE = "/api/v1/knowledge"


# --------------------------------------------------------------------- helpers
def _run(coro):  # noqa: ANN001 - 与仓库其他同步测试同款小助手
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _seed_identity(app, stage: str) -> tuple[UUID, UUID, UUID]:
    """一个学生（space owner）与一个平台管理员（identity.platform_role）。"""

    from datetime import UTC, datetime

    student_id, admin_id, space_id = uuid4(), uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def run() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=student_id,
                        email=f"{student_id}@learning-flow.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=admin_id,
                        email=f"{admin_id}@learning-flow.test",
                        password_hash="x",
                        is_active=True,
                        platform_role="admin",
                    ),
                    Space(
                        id=space_id,
                        name="整合验证空间",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=student_id,
                        status="active",
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=student_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_id,
                        user_id=admin_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )

    _run(run())
    return student_id, admin_id, space_id


def _create_topic(
    client: TestClient, headers: dict[str, str], stage: str
) -> UUID:
    response = client.post(
        f"{CURRICULUM}/topics",
        headers=headers,
        json={"title": "整合验证课程", "stage_tag": stage, "subject": "math"},
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


def _outline_payload() -> dict[str, Any]:
    return {
        "title": "两节点课程",
        "nodes": [
            {
                "code": "a",
                "name": "前置节点",
                "summary": "先修概念",
                "difficulty": 1,
                "prereqs": [],
            },
            {
                "code": "b",
                "name": "进阶节点",
                "summary": "依赖前置节点",
                "difficulty": 2,
                "prereqs": ["a"],
            },
        ],
    }


def _seed_outline(app, topic_id: UUID) -> None:
    async def run() -> None:
        async with app.state.db.session() as session:
            session.add(
                CurriculumOutline(
                    id=uuid4(),
                    topic_id=topic_id,
                    version=1,
                    payload=_outline_payload(),
                    model="test",
                    prompt_version="v1",
                )
            )

    _run(run())


def _materialize(client: TestClient, headers: dict[str, str], topic_id: UUID) -> None:
    response = client.post(
        f"{CURRICULUM}/topics/{topic_id}/materialize", headers=headers
    )
    assert response.status_code == 200, response.text


def _topic_node_ids(app, topic_id: UUID) -> dict[str, UUID]:
    async def run() -> dict[str, UUID]:
        from sqlalchemy import select

        async with app.state.db.session() as session:
            rows = (
                await session.execute(
                    select(KnowledgeNode.code, KnowledgeNode.id).where(
                        KnowledgeNode.topic_id == topic_id
                    )
                )
            ).all()
        return {code: node_id for code, node_id in rows}

    return _run(run())


def _package_hashes(root: Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _write_package(package: Path, node_a: UUID) -> None:
    item_dir = package / "middle"
    item_dir.mkdir(parents=True)
    items = [
        {
            "idempotency_key": "src-a:math:1",
            "scope": "public",
            "stage_tag": "middle",
            "subject": "math",
            "question_type": "choice",
            "stem": "1+1 等于多少？",
            "options": [
                {"key": "A", "text": "2"},
                {"key": "B", "text": "3"},
            ],
            "answer": {"value": "A"},
            "solution_steps": [{"step": 1, "text": "两个 1 相加得 2。"}],
            "difficulty": 0.4,
            "knowledge_point_ids": [str(node_a)],
            "status": "pending",
            "source": "import",
            "source_ref": {
                "source_id": "src-a",
                "source_version": "2024-01",
                "original_id": "src-a:math:1",
            },
        },
        {
            "idempotency_key": "src-a:math:2",
            "scope": "public",
            "stage_tag": "middle",
            "subject": "math",
            "question_type": "choice",
            "stem": "2+2 等于多少？",
            "options": [
                {"key": "A", "text": "4"},
                {"key": "B", "text": "5"},
            ],
            "answer": {"value": "B"},
            "solution_steps": [{"step": 1, "text": "答案选 B。"}],
            "difficulty": 0.45,
            "status": "pending",
            "source": "import",
            "source_ref": {
                "source_id": "src-a",
                "source_version": "2024-01",
                "original_id": "src-a:math:2",
            },
        },
    ]
    (item_dir / "questions.json").write_text(
        json.dumps({"items": items}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _question_status(app, question_id: str) -> str:
    async def run() -> str:
        async with app.state.db.session() as session:
            row = await session.get(Question, UUID(question_id))
            assert row is not None
            return row.status

    return _run(run())


def _post_attempt(
    client: TestClient,
    headers: dict[str, str],
    question_id: str,
    question_version: int,
    *,
    client_attempt_id: UUID,
    submitted_answer: Any | None = None,
    self_report: bool = False,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "question_id": question_id,
        "question_version": question_version,
        "client_attempt_id": str(client_attempt_id),
    }
    if submitted_answer is not None:
        body["submitted_answer"] = submitted_answer
    if self_report:
        body["self_report"] = True
    response = client.post(ATTEMPTS, headers=headers, json=body)
    assert response.status_code == 200, response.text
    return response.json()


# ------------------------------------------------------------------------ test
def test_learning_flow_end_to_end(
    app, client: TestClient, tmp_path: Path
) -> None:
    profiles = app.state.config.get(None, "stage_profiles")
    stage = next(iter(profiles))
    assert stage in rp.STAGES, f"stage_profiles 首项需可映射到 A1 学段：{stage!r}"

    student_id, admin_id, space_id = _seed_identity(app, stage)
    student = _headers(student_id, space_id, role="owner")
    admin = _headers(admin_id, space_id)

    # 课程与两节点 a→b（大纲需要模型生成，这里只预置其持久化产物）。
    topic_id = _create_topic(client, student, stage)
    _seed_outline(app, topic_id)
    _materialize(client, student, topic_id)
    nodes = _topic_node_ids(app, topic_id)
    assert set(nodes) == {"a", "b"}
    node_a, node_b = nodes["a"], nodes["b"]

    # -------------------------------------------------- 1) A1 资源包离线校验
    package = tmp_path / "pkg"
    _write_package(package, node_a)
    before = _package_hashes(package)

    rights = tmp_path / "rights.json"
    rights.write_text(
        json.dumps(
            {
                "src-a": {
                    "source_verified": True,
                    "rights_scope": "licensed",
                    "license": "internal-license",
                    "upstream_version": "2024-01",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.json"
    snapshot = rp.build_snapshot(package, manifest_path, rights_path=rights)
    assert snapshot.items == 2

    manifest = rp.parse_manifest(manifest_path)
    assert len(manifest.sources) == 1
    source = manifest.sources[0]
    assert source.source_verified is True
    assert source.rights_scope == "licensed"
    assert source.stage_tag == "middle"

    result = rp.validate_package(package, manifest_path, tmp_path / "out")
    assert result.input_ok is True
    assert result.report["counts"]["accepted"] == 2
    assert result.report["counts"]["unmapped"] == 1
    assert all(
        row["status"] == "ok" for row in result.report["files_checksums"]
    )
    assert _package_hashes(package) == before, "校验不得修改资源包原件"

    assets = rp.load_assets(result.assets_path)
    assert len(assets) == 2
    mapped_item = next(
        record["item"] for record in assets if record["item"]["knowledge_point_ids"]
    )
    unmapped_item = next(
        record["item"] for record in assets if not record["item"]["knowledge_point_ids"]
    )
    assert mapped_item["knowledge_point_ids"] == [str(node_a)]
    assert unmapped_item["knowledge_point_ids"] == []

    # ---------------------------------- 2) 导入 = 候选（pending），发布后可见
    imported = client.post(
        f"{QUESTIONS}/import",
        headers=admin,
        json={
            "idempotency_key": "a1-e2e-batch",
            "items": [record["item"] for record in assets],
        },
    )
    assert imported.status_code == 200, imported.text
    body = imported.json()
    assert body["created"] == 2
    assert body["duplicate"] == 0
    assert body["failed"] == 0
    question_a = body["items"][0]["question_id"]
    question_b = body["items"][1]["question_id"]
    assert body["items"][0]["status"] == body["items"][1]["status"] == "created"

    assert _question_status(app, question_a) == "pending"
    assert _question_status(app, question_b) == "pending"

    listed = client.get(f"{QUESTIONS}/", headers=student)
    assert listed.status_code == 200, listed.text
    assert question_a not in {
        item["question_id"] for item in listed.json()["items"]
    }
    hidden = client.get(f"{QUESTIONS}/{question_a}", headers=student)
    assert hidden.status_code == 404

    published: dict[str, dict[str, Any]] = {}
    for question_id in (question_a, question_b):
        response = client.post(
            f"{QUESTIONS}/{question_id}/publish",
            headers=admin,
            json={"note": "独立校验通过"},
        )
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["status"] == "published"
        assert payload["version"] == 2
        assert payload["source_ref"]["review_status"] == "approved"
        published[question_id] = payload

    visible = client.get(f"{QUESTIONS}/", headers=student)
    assert visible.status_code == 200, visible.text
    visible_ids = {item["question_id"] for item in visible.json()["items"]}
    assert {question_a, question_b} <= visible_ids

    student_view = client.get(
        f"{QUESTIONS}/", headers=student, params={"view": "student"}
    )
    assert student_view.status_code == 200, student_view.text
    projection = next(
        item
        for item in student_view.json()["items"]
        if item["question_id"] == question_a
    )
    assert projection["answer"] == {}
    assert projection["solution_steps"] == []
    single_view = client.get(
        f"{QUESTIONS}/{question_a}", headers=student, params={"view": "student"}
    )
    assert single_view.status_code == 200, single_view.text
    assert single_view.json()["answer"] == {}
    assert single_view.json()["solution_steps"] == []

    # ------------------------------------------- 3) 服务端判分 / 幂等 / 自评
    version = published[question_a]["version"]
    first_cid = uuid4()
    first = _post_attempt(
        client,
        student,
        question_a,
        version,
        client_attempt_id=first_cid,
        submitted_answer={"value": "A"},
    )
    assert first["status"] == "recorded"
    assert first["grading_source"] == "objective_auto"
    assert first["is_correct"] is True
    assert first["evidence_type"] == "E1"
    assert first["independent"] is True
    attempt_id = first["attempt"]["attempt_id"]

    replay = _post_attempt(
        client,
        student,
        question_a,
        version,
        client_attempt_id=first_cid,
        submitted_answer={"value": "A"},
    )
    assert replay["attempt"]["attempt_id"] == attempt_id
    assert replay["metadata"]["from_cache"] is True

    second_cid = uuid4()
    second = _post_attempt(
        client,
        student,
        question_a,
        version,
        client_attempt_id=second_cid,
        submitted_answer={"value": "A"},
    )
    assert second["attempt"]["attempt_id"] != attempt_id

    state = client.get(
        f"{ATTEMPTS}/states/knowledge/{node_a}", headers=student
    )
    assert state.status_code == 200, state.text
    assert state.json()["independent_sample_count"] == 2

    self_cid = uuid4()
    self_report = _post_attempt(
        client,
        student,
        question_a,
        version,
        client_attempt_id=self_cid,
        self_report=True,
    )
    assert self_report["status"] == "recorded"
    assert self_report["grading_source"] == "self_report"
    assert self_report["independent"] is False
    assert self_report["evidence_type"] == "E3"

    state_after = client.get(
        f"{ATTEMPTS}/states/knowledge/{node_a}", headers=student
    )
    assert state_after.status_code == 200, state_after.text
    assert state_after.json()["independent_sample_count"] == 2, (
        "self_report 不得增加独立计数"
    )

    events = client.get(ATTEMPTS, headers=student)
    assert events.status_code == 200, events.text
    rows = events.json()["items"]
    assert events.json()["total"] == 3
    by_client = [row["client_attempt_id"] for row in rows]
    assert by_client.count(str(first_cid)) == 1
    assert by_client.count(str(second_cid)) == 1
    assert by_client.count(str(self_cid)) == 1

    # ------------------------------------- 5) 节点↔题目映射（HTTP 双向一致）
    link = client.post(
        f"{KNOWLEDGE}/nodes/{node_b}/questions",
        headers=student,
        json={"question_ids": [question_b], "review_status": "approved"},
    )
    assert link.status_code == 201, link.text
    assert link.json()["created"] == 1
    assert link.json()["missing_nodes"] == []
    assert link.json()["question_ids"] == [question_b]

    repeated = client.post(
        f"{KNOWLEDGE}/nodes/{node_b}/questions",
        headers=student,
        json={"question_ids": [question_b], "review_status": "approved"},
    )
    assert repeated.status_code == 201, repeated.text
    assert repeated.json()["created"] == 0
    assert repeated.json()["existing"] == 1

    by_node = client.get(
        f"{KNOWLEDGE}/nodes/{node_b}/questions", headers=student
    )
    assert by_node.status_code == 200, by_node.text
    assert by_node.json()["node_id"] == str(node_b)
    assert [item["question_id"] for item in by_node.json()["items"]] == [question_b]

    by_question = client.get(
        f"{KNOWLEDGE}/questions/{question_b}/nodes", headers=student
    )
    assert by_question.status_code == 200, by_question.text
    assert [UUID(value) for value in by_question.json()["node_ids"]] == [node_b]

    # ------------------------------------------ 4) 课程 next：跳过 a，落在 b
    first_next = client.get(
        f"{CURRICULUM}/topics/{topic_id}/next",
        headers=student,
        params={"limit": 3},
    )
    assert first_next.status_code == 200, first_next.text
    next_body = first_next.json()
    assert next_body["next_node"]["code"] == "b"
    assert next_body["next_node"]["node_id"] == str(node_b)
    assert next_body["next_node"]["position"] == 2
    assert [item["question_id"] for item in next_body["questions"]] == [question_b]
    assert all(
        "answer" not in item and "solution_steps" not in item
        for item in next_body["questions"]
    )
    assert next_body["progress"] == {
        "completed": 1,
        "total": 2,
        "current": "b",
        "percent": 50,
        "resumed": True,
    }
    assert next_body["content_gap"] is False

    second_next = client.get(
        f"{CURRICULUM}/topics/{topic_id}/next",
        headers=student,
        params={"limit": 3},
    )
    assert second_next.status_code == 200, second_next.text
    assert second_next.json() == next_body, "重复请求应可恢复且完全一致"
