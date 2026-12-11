"""A3 共享判分契约测试：三态 / 幂等 / 重启复测 / 入口一致 / 不泄题。

覆盖：

* ``app.kernel.grading`` 的客观自动判分、主观待审核、自评低权重三态；
* 练习 ``POST /attempts`` 服务端判分：客观 → E1、待审核不写证据、
  自评/看解析 → E3 且不增加独立计数；同一 ``client_attempt_id`` 重放只写一次；
* 作答事务提交后重启：新 ``PlanningService`` 实例仍能从已落库任务恢复复测，
  首页（``tasks_today``）与练习（``due_tasks``）对同一任务结果一致；
* 复测作答通过 ``task_id`` / ``parent_attempt_id`` 关联指定任务；
* 学生版取题（测评 DTO / 诊断下一题 / 服务端判分响应）不含标准答案与解析。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, fields
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import EvidenceType, HintLevel
from app.kernel.grading import GradingSource, resolve_grading
from app.modules.assessment.contracts import (
    AssessmentItemView,
    AssessmentView,
)
from app.modules.attempts.models import AttemptEvent
from app.modules.identity.models import Space, SpaceMembership, User
from app.modules.planning.models import Task
from app.modules.planning.tasks import PlanningService
from app.modules.questions.models import Question

ATTEMPTS = "/api/v1/attempts"
DIAGNOSIS = "/api/v1/diagnosis"


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID) -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": "owner",
    }


@dataclass(slots=True)
class GradingEnv:
    app: Any
    client: TestClient
    user_id: UUID
    space_id: UUID
    knowledge_point_id: UUID
    choice_id: UUID
    subjective_id: UUID
    headers: dict[str, str]


@pytest.fixture
def env(app, client) -> GradingEnv:  # noqa: ANN001
    user_id, space_id = uuid4(), uuid4()
    knowledge_point_id, choice_id, subjective_id = uuid4(), uuid4(), uuid4()
    joined = datetime.now(UTC)

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@grading.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="共享判分空间",
                        stage_tag="middle",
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
                    Question(
                        id=choice_id,
                        scope="space",
                        space_id=space_id,
                        stage_tag="middle",
                        subject="math",
                        question_type="choice",
                        stem="1 + 1 = ?",
                        answer={"value": "2"},
                        solution_steps=[{"step": 1, "detail": "标准解析"}],
                        error_taxonomy=[],
                        knowledge_point_ids=[str(knowledge_point_id)],
                        difficulty=0.5,
                        quality_grade="A",
                        status="published",
                        version=1,
                        source="manual",
                        created_by=user_id,
                    ),
                    Question(
                        id=subjective_id,
                        scope="space",
                        space_id=space_id,
                        stage_tag="middle",
                        subject="math",
                        question_type="subjective",
                        stem="请说明解题思路",
                        answer={"rubric": "言之成理"},
                        solution_steps=[{"step": 1, "detail": "标准解析"}],
                        error_taxonomy=[],
                        knowledge_point_ids=[str(knowledge_point_id)],
                        difficulty=0.5,
                        quality_grade="A",
                        status="published",
                        version=1,
                        source="manual",
                        created_by=user_id,
                    ),
                ]
            )

    _run(_seed())
    return GradingEnv(
        app=app,
        client=client,
        user_id=user_id,
        space_id=space_id,
        knowledge_point_id=knowledge_point_id,
        choice_id=choice_id,
        subjective_id=subjective_id,
        headers=_headers(user_id, space_id),
    )


def _count_attempts(env: GradingEnv, *, question_id: UUID | None = None) -> int:
    async def _query() -> int:
        async with env.app.state.db.session() as session:
            stmt = select(func.count()).select_from(AttemptEvent).where(
                AttemptEvent.user_id == env.user_id
            )
            if question_id is not None:
                stmt = stmt.where(AttemptEvent.question_id == question_id)
            return int((await session.execute(stmt)).scalar_one())

    return _run(_query())


def _body(env: GradingEnv, **overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "question_id": str(env.choice_id),
        "question_version": 1,
        "client_attempt_id": str(uuid4()),
        "submitted_answer": "2",
    }
    body.update(overrides)
    return body


# --------------------------------------------------------------- 1. 纯契约三态
def test_shared_grading_contract_three_states() -> None:
    objective = resolve_grading("choice", {"value": "2"}, "2")
    assert objective.source is GradingSource.OBJECTIVE_AUTO
    assert objective.is_correct is True
    assert objective.evidence_type is EvidenceType.E1
    assert objective.independent is True

    pending = resolve_grading("subjective", {"rubric": "x"}, "自由作答")
    assert pending.source is GradingSource.PENDING_REVIEW
    assert pending.is_correct is None
    assert pending.evidence_type is None
    assert pending.independent is False

    self_report = resolve_grading(
        "choice", {"value": "2"}, None, self_report=True
    )
    assert self_report.source is GradingSource.SELF_REPORT
    assert self_report.evidence_type is EvidenceType.E3
    assert self_report.evidence_weight == pytest.approx(0.20)
    assert self_report.independent is False

    viewed = resolve_grading(
        "choice", {"value": "2"}, "2", viewed_solution=True
    )
    assert viewed.evidence_type is EvidenceType.E3
    assert viewed.independent is False

    hinted = resolve_grading(
        "choice", {"value": "2"}, "2", hint_level=HintLevel.L3
    )
    assert hinted.evidence_type is EvidenceType.E3


# ------------------------------------- 2. 练习入口三态 / 不增加独立计数 / 幂等
def test_attempt_server_grading_states_and_idempotency(env: GradingEnv) -> None:
    client_id = str(uuid4())

    first = env.client.post(
        ATTEMPTS, headers=env.headers, json=_body(env, client_attempt_id=client_id)
    )
    assert first.status_code == 200, first.text
    recorded = first.json()
    assert recorded["status"] == "recorded"
    assert recorded["grading_source"] == "objective_auto"
    assert recorded["evidence_type"] == "E1"
    assert recorded["evidence_weight"] == pytest.approx(1.0)
    assert recorded["independent"] is True
    assert recorded["attempt"]["metadata"]["from_cache"] is False
    assert recorded["knowledge_state_changes"][0]["independent_sample_count"] == 1

    # 同一 client_attempt_id 重放（即使换了答案）只生效一次。
    replay = env.client.post(
        ATTEMPTS,
        headers=env.headers,
        json=_body(
            env, client_attempt_id=client_id, submitted_answer="错误答案"
        ),
    )
    assert replay.status_code == 200, replay.text
    replayed = replay.json()
    assert replayed["attempt"]["attempt_id"] == recorded["attempt"]["attempt_id"]
    assert replayed["attempt"]["metadata"]["from_cache"] is True
    assert replayed["is_correct"] is True
    assert _count_attempts(env, question_id=env.choice_id) == 1

    # 主观题 → 待审核：不写证据、不进入状态。
    pending = env.client.post(
        ATTEMPTS,
        headers=env.headers,
        json=_body(env, question_id=str(env.subjective_id), submitted_answer="自由作答"),
    )
    assert pending.status_code == 200, pending.text
    pending_body = pending.json()
    assert pending_body["status"] == "pending_review"
    assert pending_body["grading_source"] == "pending_review"
    assert pending_body["is_correct"] is None
    assert pending_body["attempt"] is None
    assert _count_attempts(env, question_id=env.subjective_id) == 0

    # 自评「会做」→ E3 低权重，独立计数不增加。
    self_report = env.client.post(
        ATTEMPTS,
        headers=env.headers,
        json=_body(
            env,
            submitted_answer=None,
            self_report=True,
            evidence_type=None,
        ),
    )
    assert self_report.status_code == 200, self_report.text
    self_body = self_report.json()
    assert self_body["status"] == "recorded"
    assert self_body["grading_source"] == "self_report"
    assert self_body["evidence_type"] == "E3"
    assert self_body["evidence_weight"] == pytest.approx(0.20)
    assert self_body["independent"] is False
    assert self_body["knowledge_state_changes"][0]["independent_sample_count"] == 1

    # 看解析后答对 → E3，同样不增加独立计数。
    viewed = env.client.post(
        ATTEMPTS,
        headers=env.headers,
        json=_body(env, viewed_solution_before_answer=True),
    )
    assert viewed.status_code == 200, viewed.text
    viewed_body = viewed.json()
    assert viewed_body["evidence_type"] == "E3"
    assert viewed_body["independent"] is False
    assert viewed_body["knowledge_state_changes"][0]["independent_sample_count"] == 1
    # objective + self_report(E3) + viewed(E3) 三条事件，独立计数仍为 1。
    assert _count_attempts(env, question_id=env.choice_id) == 3


# ------------------------- 3. 重启后复测恢复 / 两入口一致 / 任务关联
def test_retest_recovers_after_restart_and_entries_agree(env: GradingEnv) -> None:
    # 原事件（复测的 parent_attempt_id）。
    original = env.client.post(ATTEMPTS, headers=env.headers, json=_body(env))
    assert original.status_code == 200, original.text
    parent_id = original.json()["attempt"]["attempt_id"]

    # E3（看解析后答对）作答事务提交后，planning 订阅自动入队 24h 复测任务。
    e3 = env.client.post(
        ATTEMPTS,
        headers=env.headers,
        json=_body(env, viewed_solution_before_answer=True),
    )
    assert e3.status_code == 200, e3.text
    assert e3.json()["evidence_type"] == "E3"

    async def _load_and_expire_retest() -> Task:
        async with env.app.state.db.session() as session:
            rows = list(
                (
                    await session.execute(
                        select(Task).where(
                            Task.user_id == env.user_id,
                            Task.task_type == "retest",
                        )
                    )
                ).scalars()
            )
            assert len(rows) == 1, [row.id for row in rows]
            task = rows[0]
            # 模拟时间推进到 due（重启后仍从已提交任务恢复）。
            task.due_at = datetime.now(UTC) - timedelta(minutes=1)
            await session.flush()
            return task

    retest_task = _run(_load_and_expire_retest())
    retest_id = retest_task.id
    assert retest_task.payload["question_id"] == str(env.choice_id)
    assert retest_task.payload["is_retest"] is True

    # 模拟重启：全新的 PlanningService 实例（同库）读已提交任务。
    fresh = PlanningService(db=env.app.state.db, config=env.app.state.config)
    ctx = RequestContext(
        user_id=env.user_id,
        space_id=env.space_id,
        role="owner",
        request_id="test:retest",
        trace_id="test:retest",
    )
    today = _run(fresh.tasks_today(ctx))
    due_items = _run(fresh.due_tasks(ctx))
    today_ids = {task.task_id for task in today}
    due_ids = {task.task_id for task in due_items}
    assert retest_id in today_ids, [task.task_id for task in today]
    assert retest_id in due_ids, [task.task_id for task in due_items]
    by_id = {task.task_id: task for task in [*today, *due_items]}
    assert by_id[retest_id].payload["question_id"] == str(env.choice_id)

    # 复测作答关联指定任务与 parent_attempt_id；重放仍只写一次。
    body = _body(
        env,
        client_attempt_id=str(uuid4()),
        is_retest=True,
        parent_attempt_id=parent_id,
        task_id=str(retest_id),
        tutor_session_id=str(uuid4()),
    )
    retest = env.client.post(ATTEMPTS, headers=env.headers, json=body)
    assert retest.status_code == 200, retest.text
    retest_body = retest.json()
    assert retest_body["status"] == "recorded"
    assert retest_body["independent"] is True  # E4/E5 复测仍属独立证据
    assert retest_body["task_id"] == str(retest_id)
    attempt = retest_body["attempt"]
    assert attempt["parent_attempt_id"] == parent_id
    assert attempt["external_task_id"] == str(retest_id)
    assert attempt["step_records"]["task_id"] == str(retest_id)
    assert attempt["step_records"]["grading_source"] == "objective_auto"
    assert attempt["question_version"] == 1

    replay = env.client.post(ATTEMPTS, headers=env.headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.json()["attempt"]["attempt_id"] == attempt["attempt_id"]
    # E1 + E3(看解析) + E4(复测) 三条事件。
    assert _count_attempts(env, question_id=env.choice_id) == 3


# ------------------------------------------------ 4. 学生版取题 / DTO 不泄题
def test_student_views_never_expose_standard_answer(env: GradingEnv) -> None:
    # 测评 DTO 字段层面没有标准答案/解析；``answer`` 只承载学生作答。
    item_fields = {item.name for item in fields(AssessmentItemView)}
    assert "solution_steps" not in item_fields
    assert "standard_answer" not in item_fields
    assert "expected_answer" not in item_fields
    view_fields = {item.name for item in fields(AssessmentView)}
    assert "solution_steps" not in view_fields
    assert "answer" not in view_fields

    # 服务端判分响应也不回传标准答案/解析。
    response = env.client.post(ATTEMPTS, headers=env.headers, json=_body(env))
    assert response.status_code == 200, response.text
    payload = response.json()
    serialized = str(payload)
    assert "solution_steps" not in serialized
    assert "标准解析" not in serialized
    assert payload["is_correct"] is True

    # 诊断下一题投影只有题干/题型，不含答案或解析。
    created = env.client.post(
        f"{DIAGNOSIS}/sessions",
        headers=env.headers,
        json={"stage_tag": "middle"},
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]
    question = env.client.get(
        f"{DIAGNOSIS}/sessions/{session_id}/next-question",
        headers=env.headers,
    )
    assert question.status_code == 200, question.text
    if question.json() is not None:
        keys = set(question.json())
        assert "answer" not in keys
        assert "solution_steps" not in keys
