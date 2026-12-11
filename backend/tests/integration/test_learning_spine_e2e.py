"""Wave 2-E 学习脊柱端到端：导入 → 题↔知识点映射 → 发布/取题 → 判分

→ attempt_events → calibration_params/statistical_difficulty → 掌握度 →
课程 next / 导师上下文。

测试全程使用真实 HTTP 契约与真实临时 SQLite；仅“测试前置”直接写库：用户/
空间、课程大纲（生成大纲依赖外部模型）、标定替身。不 monkeypatch 业务逻辑，
不对生产库或 19 万题做任何回填。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.llm import LLMResponse
from app.kernel.contracts.selector import QuestionCandidate, SelectionLimits
from app.modules.curriculum.models import CurriculumOutline
from app.modules.identity.models import Space, SpaceMembership, User
from app.modules.knowledge.contracts import KnowledgeGraphService
from app.modules.knowledge.importers.taxonomy import import_taxonomy
from app.modules.knowledge.models import KnowledgeNode
from app.modules.planning.selector import AqseQuestionSelector
from app.modules.questions.contracts import QuestionBankService
from app.modules.questions.knowledge_mapping import (
    QuestionKnowledgeMapper,
    parse_mapping_plan,
)
from app.modules.questions.models import CalibrationParam, Question
from app.modules.tutor.service import DefaultTutorService

QUESTIONS = "/api/v1/questions"
ATTEMPTS = "/api/v1/attempts"
CURRICULUM = "/api/v1/curriculum"

GRAPH_VERSION = "internal-seed-2026.12"
TAXONOMY_SOURCE = "internal-seed:middle-math-linear-function-v1"
COURSE_SOURCE = "internal-seed:middle-math-linear-function-course-v1"


def _run(coro):  # noqa: ANN001 - 与仓库其他同步测试同款小助手
    return asyncio.run(coro)


def _headers(user_id: UUID, space_id: UUID, role: str = "student") -> dict[str, str]:
    return {
        "X-User-Id": str(user_id),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def _ctx(user_id: UUID, space_id: UUID | None, role: str = "owner") -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role=role,
        request_id=f"spine-{uuid4()}",
        trace_id=str(uuid4()),
    )


def _seed_identity(
    app, stage: str
) -> tuple[UUID, UUID, UUID, UUID, UUID]:
    """学生/管理员 + 空间 A（学生 owner）+ 空间 B（另一 owner，用于隔离）。"""

    from datetime import UTC, datetime

    student_id, admin_id, space_a, other_id, space_b = (
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
        uuid4(),
    )
    joined = datetime.now(UTC)

    async def run() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=student_id,
                        email=f"{student_id}@spine.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=admin_id,
                        email=f"{admin_id}@spine.test",
                        password_hash="x",
                        is_active=True,
                        platform_role="admin",
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@spine.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_a,
                        name="脊柱验证空间A",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=student_id,
                        status="active",
                    ),
                    Space(
                        id=space_b,
                        name="脊柱验证空间B",
                        stage_tag=stage,
                        kind="individual",
                        owner_user_id=other_id,
                        status="active",
                    ),
                    SpaceMembership(
                        space_id=space_a,
                        user_id=student_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_a,
                        user_id=admin_id,
                        role="student",
                        status="active",
                        joined_at=joined,
                    ),
                    SpaceMembership(
                        space_id=space_b,
                        user_id=other_id,
                        role="owner",
                        status="active",
                        joined_at=joined,
                    ),
                ]
            )

    _run(run())
    return student_id, admin_id, space_a, other_id, space_b


def _seed_public_taxonomy(app, stage: str) -> dict[str, UUID]:
    payload = {
        "meta": {
            "stage_tag": stage,
            "subject": "math",
            "source_ref": TAXONOMY_SOURCE,
            "version": GRAPH_VERSION,
            "license": "internal-seed; not upstream data",
        },
        "nodes": [
            {"code": "middle.math.function.linear", "name": "一次函数"},
            {"code": "middle.math.function.slope", "name": "斜率"},
        ],
        "edges": [
            {
                "from": "middle.math.function.linear",
                "to": "middle.math.function.slope",
                "relation_type": "prerequisite",
            }
        ],
    }
    _run(
        import_taxonomy(
            app.state.db,
            text=json.dumps(payload, ensure_ascii=False),
            fmt="json",
            stage_tag=stage,
            subject="math",
            source_ref=TAXONOMY_SOURCE,
            graph_version=GRAPH_VERSION,
            license_ref="internal-seed; not upstream data",
        )
    )
    return _nodes_by_code(app, stage, "math", {"middle.math.function.linear", "middle.math.function.slope"})


def _nodes_by_code(
    app, stage: str, subject: str, codes: set[str]
) -> dict[str, UUID]:
    async def run() -> dict[str, UUID]:
        async with app.state.db.session() as session:
            rows = (
                await session.execute(
                    select(KnowledgeNode.code, KnowledgeNode.id).where(
                        KnowledgeNode.stage_tag == stage,
                        KnowledgeNode.subject == subject,
                        KnowledgeNode.code.in_(codes),
                    )
                )
            ).all()
        return {code: node_id for code, node_id in rows}

    return _run(run())


def _create_topic(client: TestClient, headers: dict[str, str], stage: str, title: str) -> UUID:
    response = client.post(
        f"{CURRICULUM}/topics",
        headers=headers,
        json={"title": title, "stage_tag": stage, "subject": "math"},
    )
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


def _seed_outline(app, topic_id: UUID, codes: list[str]) -> None:
    async def run() -> None:
        async with app.state.db.session() as session:
            session.add(
                CurriculumOutline(
                    id=uuid4(),
                    topic_id=topic_id,
                    version=1,
                    payload={
                        "title": "一次函数与斜率",
                        "nodes": [
                            {
                                "code": codes[0],
                                "name": "一次函数",
                                "summary": "识别 y=kx+b",
                                "difficulty": 1,
                                "prereqs": [],
                            },
                            {
                                "code": codes[1],
                                "name": "斜率",
                                "summary": "理解斜率 k",
                                "difficulty": 2,
                                "prereqs": [codes[0]],
                            },
                        ],
                    },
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


def _topic_nodes(app, topic_id: UUID) -> dict[str, UUID]:
    async def run() -> dict[str, UUID]:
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


def _import_questions(
    client: TestClient,
    headers: dict[str, str],
    *,
    batch: str,
    scope: str | None,
    stage: str,
    items: list[dict[str, Any]],
) -> list[str]:
    payload_items: list[dict[str, Any]] = []
    for item in items:
        row = {
            "stage_tag": stage,
            "subject": "math",
            "question_type": "choice",
            "options": [
                {"key": "A", "text": "选项A"},
                {"key": "B", "text": "选项B"},
            ],
            "solution_steps": [{"step": 1, "text": "按定义计算。"}],
            "difficulty": 0.4,
            "status": "pending" if scope == "public" else "draft",
            "source": "import",
            **item,
        }
        if scope is not None:
            row["scope"] = scope
        payload_items.append(row)
    response = client.post(
        f"{QUESTIONS}/import",
        headers=headers,
        json={"idempotency_key": batch, "items": payload_items},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["failed"] == 0, body
    assert body["duplicate"] == 0, body
    return [item["question_id"] for item in body["items"]]


def _question_row(app, question_id: str) -> Question:
    async def run() -> Question:
        async with app.state.db.session() as session:
            row = await session.get(Question, UUID(question_id))
            assert row is not None
            return row

    return _run(run())


def _set_question_status(app, question_id: str, status: str) -> None:
    async def run() -> None:
        async with app.state.db.session() as session:
            row = await session.get(Question, UUID(question_id))
            assert row is not None
            row.status = status

    _run(run())


def _post_attempt(
    client: TestClient,
    headers: dict[str, str],
    question_id: str,
    version: int,
    value: str,
) -> dict[str, Any]:
    response = client.post(
        ATTEMPTS,
        headers=headers,
        json={
            "question_id": question_id,
            "question_version": version,
            "client_attempt_id": str(uuid4()),
            "submitted_answer": {"value": value},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _count_attempts(app, question_id: str) -> int:
    async def run() -> int:
        from app.modules.attempts.models import AttemptEvent

        async with app.state.db.session() as session:
            return int(
                await session.scalar(
                    select(func.count())
                    .select_from(AttemptEvent)
                    .where(AttemptEvent.question_id == UUID(question_id))
                )
                or 0
            )

    return _run(run())


def _state(client: TestClient, headers: dict[str, str], node_id: UUID) -> dict[str, Any]:
    response = client.get(f"{ATTEMPTS}/states/knowledge/{node_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


class _RetestSpy:
    def __init__(self) -> None:
        self.calls: list[UUID] = []

    async def create_retest_task(
        self,
        ctx: RequestContext,
        *,
        user_id: UUID,
        knowledge_point_id: UUID,
        due_at: Any = None,
        reason: str = "E3",
    ) -> None:
        self.calls.append(knowledge_point_id)


class _StubLLM:
    """最小 LLM 替身：合入后 accept_hint 只有真正交付讲解才触发 E3。"""

    async def chat(self, ctx: RequestContext, messages: Any, **kwargs: Any) -> LLMResponse:
        return LLMResponse(
            content="我们先回顾一次函数 y=kx+b 中斜率 k 的含义。",
            model="stub",
            provider=None,
            input_tokens=1,
            output_tokens=1,
            latency_ms=0,
            finish_reason="stop",
        )


# ------------------------------------------------------------------------ test
def test_learning_spine_import_map_attempt_calibrate_and_consume(
    app, client: TestClient
) -> None:
    profiles = app.state.config.get(None, "stage_profiles")
    stage = next(iter(profiles))
    student_id, admin_id, space_id, _other_id, _space_b = _seed_identity(app, stage)
    student = _headers(student_id, space_id, role="owner")
    admin = _headers(admin_id, space_id)
    student_ctx = _ctx(student_id, space_id)
    admin_ctx = _ctx(admin_id, None, role="admin")

    # ------------------------------------------------------- 1) 公共 taxonomy seed
    public_nodes = _seed_public_taxonomy(app, stage)
    public_linear = public_nodes["middle.math.function.linear"]
    public_slope = public_nodes["middle.math.function.slope"]

    bank = app.state.ctx.with_module("questions").get_service(QuestionBankService)
    knowledge = app.state.ctx.with_module("knowledge").get_service(
        KnowledgeGraphService
    )
    mapper = QuestionKnowledgeMapper(app.state.db, knowledge)

    # ------------------------------- 2) 公共题导入 → 显式映射 → 发布 → 按知识点取题
    public_batch = "spine-public-demo"
    public_ids = _import_questions(
        client,
        admin,
        batch=public_batch,
        scope="public",
        stage=stage,
        items=[
            {
                "stem": "一次函数 y=2x+1 中，斜率 k 是多少？",
                "answer": {"value": "A"},
                "source_ref": {"source_id": "internal-seed", "original_id": "linear-1"},
            },
            {
                "stem": "无法从题面确定知识点的题目（故意不映射）。",
                "answer": {"value": "B"},
                "source_ref": {"source_id": "internal-seed", "original_id": "unknown-1"},
            },
        ],
    )
    public_mapped_id, public_unmapped_id = public_ids

    public_plan = parse_mapping_plan(
        {
            "source": TAXONOMY_SOURCE,
            "stage_tag": stage,
            "subject": "math",
            "graph_version": GRAPH_VERSION,
            "targets": {"import_batch": public_batch},
            "entries": {
                f"{public_batch}:0": ["middle.math.function.linear"],
                f"{public_batch}:1": [],
            },
        }
    )
    first_map = _run(mapper.apply(admin_ctx, public_plan))
    assert first_map.mapped == 1, first_map.as_dict()
    assert first_map.unmapped == 1, first_map.as_dict()
    first_by_id = {str(item.question_id): item for item in first_map.items}
    assert first_by_id[public_unmapped_id].reason == "no_node_code"

    mapped_row = _question_row(app, public_mapped_id)
    assert [str(item) for item in mapped_row.knowledge_point_ids] == [
        str(public_linear)
    ]
    assert mapped_row.version == 1, "映射是标注，不应制造内容版本"
    unmapped_row = _question_row(app, public_unmapped_id)
    assert unmapped_row.knowledge_point_ids == []
    assert unmapped_row.source_ref["knowledge_mapping"]["status"] == "unmapped"

    # 幂等：重复执行不重复追加、不改变审计中的 previous。
    again = _run(mapper.apply(admin_ctx, public_plan))
    assert again.mapped == 0 and again.unchanged == 1 and again.unmapped == 1
    assert _question_row(app, public_mapped_id).knowledge_point_ids == [
        str(public_linear)
    ]

    published = client.post(
        f"{QUESTIONS}/{public_mapped_id}/publish",
        headers=admin,
        json={"note": "独立校验通过"},
    )
    assert published.status_code == 200, published.text
    public_version = published.json()["version"]
    assert public_version == 2
    assert published.json()["knowledge_point_ids"] == [str(public_linear)]

    # 未映射题仍在 pending，学生不可见；按知识点取题只返回映射题。
    candidates = _run(
        bank.list_candidates(
            student_ctx,
            stage_tag=stage,
            knowledge_point_ids=(public_linear,),
        )
    )
    assert [item.question_id for item in candidates] == [UUID(public_mapped_id)]
    listed = client.get(
        f"{QUESTIONS}/",
        headers=student,
        params={"knowledge_point_id": str(public_linear)},
    )
    assert listed.status_code == 200, listed.text
    listed_ids = {item["question_id"] for item in listed.json()["items"]}
    assert public_mapped_id in listed_ids
    assert public_unmapped_id not in listed_ids

    # ------------------------------------------------ 3) 判分 → attempt_events → 掌握度
    graded = _post_attempt(
        client, student, public_mapped_id, public_version, "A"
    )
    assert graded["is_correct"] is True
    assert graded["evidence_type"] == "E1"
    assert _count_attempts(app, public_mapped_id) == 1
    state = _state(client, student, public_linear)
    assert state["independent_sample_count"] == 1
    assert state["mastery_prob"] > 0.5

    # --------------------------- 4) calibration_params 替身 → statistical_difficulty
    async def calibrate() -> None:
        async with app.state.db.session() as session:
            row = await session.get(Question, UUID(public_mapped_id))
            assert row is not None
            session.add(
                CalibrationParam(
                    id=uuid4(),
                    object_type="question",
                    object_id=row.id,
                    model_name="irt-2pl",
                    model_version="standin-wave2e",
                    params={"difficulty": 0.71, "discrimination": 1.2},
                    sample_size=500,
                    metrics={"rmse": 0.03},
                    is_valid=True,
                    is_active=True,
                )
            )
            row.statistical_difficulty = 0.71
        return None

    _run(calibrate())
    calibrated = _question_row(app, public_mapped_id)
    assert calibrated.statistical_difficulty == 0.71
    assert calibrated.difficulty == 0.4, "统计难度不得覆盖人工难度"
    info = _run(bank.get_question(student_ctx, UUID(public_mapped_id)))
    assert info.difficulty == 0.4
    assert info.statistical_difficulty == 0.71
    assert info.status == "published"

    # 标定值改变后，同一知识点的下一题选择：开关开时变化，关时不变。
    app.state.config.set_override(space_id, "aqse", {"difficulty_range": [0.0, 1.0]})
    selector_off = AqseQuestionSelector(
        config=app.state.config, calibration_enabled=False
    )
    selector_on = AqseQuestionSelector(
        config=app.state.config, calibration_enabled=True
    )
    limits = SelectionLimits(
        count=1,
        difficulty_range=(0.0, 1.0),
        max_per_knowledge_point=1,
    )

    def _candidate(question_id: UUID, difficulty: float, stat: float | None):
        return QuestionCandidate(
            question_id=question_id,
            difficulty=difficulty,
            knowledge_point_ids=(public_linear,),
            stage_tag=stage,
            quality_grade="A",
            statistical_difficulty=stat,
        )

    uncalibrated = _candidate(UUID(int=101), 0.5, None)
    peer = _candidate(UUID(int=102), 0.6, None)
    off_before = _run(selector_off.select(student_ctx, [uncalibrated, peer], limits=limits))
    on_before = _run(selector_on.select(student_ctx, [uncalibrated, peer], limits=limits))
    assert [item.question_id for item in off_before] == [uncalibrated.question_id]
    assert [item.question_id for item in on_before] == [uncalibrated.question_id]

    calibrated_candidate = _candidate(UUID(int=101), 0.5, 2.0)
    off_after = _run(
        selector_off.select(student_ctx, [calibrated_candidate, peer], limits=limits)
    )
    on_after = _run(
        selector_on.select(student_ctx, [calibrated_candidate, peer], limits=limits)
    )
    assert [item.question_id for item in off_after] == [uncalibrated.question_id]
    assert [item.question_id for item in on_after] == [peer.question_id]
    assert on_after[0].metadata["difficulty"] == pytest.approx(0.6, abs=1e-6)
    repeat = _run(
        selector_on.select(student_ctx, [calibrated_candidate, peer], limits=limits)
    )
    assert [item.question_id for item in repeat] == [peer.question_id]

    # ------------------------------------------- 5) 导师上下文消费知识点映射
    app.state.config.set_override(space_id, "tutor", {"max_hint_level": 3})
    spy = _RetestSpy()
    tutor = DefaultTutorService(
        db=app.state.db,
        config=app.state.config,
        question_service=bank,
        retest_trigger=spy,
        llm=_StubLLM(),
    )
    session_view = _run(tutor.create_session(student_ctx, question_id=UUID(public_mapped_id)))
    assert session_view.question_id == UUID(public_mapped_id)
    for target in ("L1", "L2", "L3"):
        _run(tutor.accept_hint(student_ctx, session_view.session_id, target_level=target))
    assert spy.calls == [public_linear], "导师 E3 复测必须使用题目映射的知识点"

    # ------------------------------------- 6) 课程切片：空间题映射 → 掌握度 → next
    topic_a = _create_topic(client, student, stage, "一次函数课程A")
    _seed_outline(app, topic_a, ["linear_function", "slope"])
    _materialize(client, student, topic_a)
    course_nodes = _topic_nodes(app, topic_a)
    assert set(course_nodes) == {"linear_function", "slope"}
    course_linear = course_nodes["linear_function"]
    course_slope_id = course_nodes["slope"]

    # 空间 B 有一个同名隔离节点，空间 A 的计划不得命中它。
    topic_b = _create_topic(
        client,
        _headers(_other_id, _space_b, role="owner"),
        stage,
        "一次函数课程B",
    )
    _seed_outline(app, topic_b, ["other_only", "other_second"])
    _materialize(client, _headers(_other_id, _space_b, role="owner"), topic_b)
    other_nodes = _topic_nodes(app, topic_b)
    assert "other_only" in other_nodes

    course_batch = "spine-course-demo"
    course_ids = _import_questions(
        client,
        student,
        batch=course_batch,
        scope="space",
        stage=stage,
        items=[
            {
                "stem": "一次函数 y=3x-1 的斜率是多少？",
                "answer": {"value": "A"},
                "source_ref": {"source_id": "internal-seed", "original_id": "course-linear"},
            },
            {
                "stem": "直线 y=-2x+5 的斜率是多少？",
                "answer": {"value": "B"},
                "source_ref": {"source_id": "internal-seed", "original_id": "course-slope"},
            },
            {
                "stem": "只能命中另一空间课程节点的题（应隔离）。",
                "answer": {"value": "A"},
                "source_ref": {"source_id": "internal-seed", "original_id": "course-foreign"},
            },
        ],
    )
    course_linear_q, course_slope_q, course_foreign_q = course_ids

    course_plan = parse_mapping_plan(
        {
            "source": COURSE_SOURCE,
            "stage_tag": stage,
            "subject": "math",
            "targets": {"import_batch": course_batch},
            "entries": {
                f"{course_batch}:0": ["linear_function"],
                f"{course_batch}:1": ["slope"],
                f"{course_batch}:2": ["other_only"],
            },
        }
    )
    course_map = _run(mapper.apply(student_ctx, course_plan))
    assert course_map.mapped == 2, course_map.as_dict()
    assert course_map.unmapped == 1, course_map.as_dict()
    course_by_id = {str(item.question_id): item for item in course_map.items}
    assert course_by_id[course_foreign_q].reason == "knowledge_node_not_found"
    assert _question_row(app, course_linear_q).knowledge_point_ids == [
        str(course_linear)
    ]
    assert _question_row(app, course_slope_q).knowledge_point_ids == [
        str(course_slope_id)
    ]
    foreign_row = _question_row(app, course_foreign_q)
    assert foreign_row.knowledge_point_ids == []
    assert foreign_row.source_ref["knowledge_mapping"]["missing_codes"] == ["other_only"]

    # 课程 next 的回退只接受已发布题：先把两道已映射空间题发布。
    _set_question_status(app, course_linear_q, "published")
    _set_question_status(app, course_slope_q, "published")

    # 两次正确作答让“一次函数”达到课程掌握阈值（≥2 独立样本、≥0.60）。
    for value in ("A", "A"):
        _post_attempt(client, student, course_linear_q, 1, value)
    course_state = _state(client, student, course_linear)
    assert course_state["independent_sample_count"] == 2
    assert course_state["mastery_prob"] >= 0.60

    next_body = client.get(
        f"{CURRICULUM}/topics/{topic_a}/next",
        headers=student,
        params={"limit": 3},
    )
    assert next_body.status_code == 200, next_body.text
    payload = next_body.json()
    assert payload["next_node"]["code"] == "slope"
    assert payload["next_node"]["node_id"] == str(course_slope_id)
    assert [item["question_id"] for item in payload["questions"]] == [course_slope_q]
    assert payload["progress"]["completed"] == 1

    # ------------------------------------------------------------- 7) 可撤销
    public_revert = _run(mapper.apply(admin_ctx, public_plan, revert=True))
    assert public_revert.reverted_count == 1
    assert _question_row(app, public_mapped_id).knowledge_point_ids == []
    assert (
        _question_row(app, public_mapped_id).source_ref["knowledge_mapping"]["status"]
        == "reverted"
    )
    # 空间题 A 撤销后恢复为空；未能命中的空间外节点仍只标记未映射。
    course_revert = _run(mapper.apply(student_ctx, course_plan, revert=True))
    assert course_revert.reverted_count == 2
    assert _question_row(app, course_linear_q).knowledge_point_ids == []
    assert _question_row(app, course_slope_q).knowledge_point_ids == []
    revert_by_id = {str(item.question_id): item for item in course_revert.items}
    assert revert_by_id[course_foreign_q].reason == "nothing_to_revert"
    # 再撤一次应幂等。
    second_revert = _run(mapper.apply(student_ctx, course_plan, revert=True))
    assert second_revert.reverted_count == 0
    assert second_revert.skipped == 3
