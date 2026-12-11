"""学科级 / 知识点级断言写路径（阶段 5A，SQLite 服务层）。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Conflict, NotFound, ValidationFailed
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryRevision,
    UserMemoryFact,
)
from app.modules.memory.read_service import MemoryAssertionReader
from app.modules.memory.service import SqlMemoryService


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class SubjectEnv:
    user: RequestContext
    other: RequestContext
    user_id: UUID
    other_id: UUID
    space_id: UUID
    kp1: UUID
    kp2: UUID
    kp3: UUID
    event_kp1: UUID
    event_multi: UUID
    event_other: UUID
    event_extra: UUID


@pytest.fixture
def env(app) -> SubjectEnv:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.attempts.models import AttemptEvent
    from app.modules.identity.models import Space, SpaceMembership, User

    user_id, other_id = uuid4(), uuid4()
    space_id = uuid4()
    kp1, kp2, kp3 = uuid4(), uuid4(), uuid4()
    joined = datetime.now(UTC)
    stage = next(iter(app.state.config.get(None, "stage_profiles")), "middle")

    def _event(
        owner: UUID,
        *,
        knowledge_point_id: UUID,
        knowledge_point_ids: list[str] | None = None,
        created_at: datetime,
    ) -> AttemptEvent:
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
            knowledge_point_id=knowledge_point_id,
            knowledge_point_ids=knowledge_point_ids,
            created_at=created_at,
        )

    now = datetime.now(UTC)
    events = [
        _event(user_id, knowledge_point_id=kp1, created_at=now - timedelta(hours=4)),
        _event(
            user_id,
            knowledge_point_id=kp2,
            knowledge_point_ids=[str(kp2), str(kp3)],
            created_at=now - timedelta(hours=3),
        ),
        _event(other_id, knowledge_point_id=kp1, created_at=now - timedelta(hours=2)),
        _event(user_id, knowledge_point_id=kp2, created_at=now - timedelta(hours=1)),
    ]

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@memory-subject.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@memory-subject.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="学科记忆空间",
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
    return SubjectEnv(
        user=RequestContext(
            user_id=user_id,
            space_id=space_id,
            role="student",
            request_id="subject-user",
            trace_id="subject-user",
        ),
        other=RequestContext(
            user_id=other_id,
            space_id=space_id,
            role="student",
            request_id="subject-other",
            trace_id="subject-other",
        ),
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        kp1=kp1,
        kp2=kp2,
        kp3=kp3,
        event_kp1=events[0].attempt_id,
        event_multi=events[1].attempt_id,
        event_other=events[2].attempt_id,
        event_extra=events[3].attempt_id,
    )


def _service(app) -> SqlMemoryService:  # noqa: ANN001
    return SqlMemoryService(app.state.db)


async def _count(app, model) -> int:  # noqa: ANN001
    async with app.state.db.session() as session:
        return int(
            (await session.execute(select(func.count()).select_from(model))).scalar_one()
        )


def _create(app, ctx: RequestContext, **overrides):  # noqa: ANN001
    payload = {
        "scope": "subject",
        "academic_subject": "数学",
        "knowledge_point_id": None,
        "fact_type": "preference",
        "predicate": "preferred_example_order",
        "content": "偏好先看例题再练习",
        "confidence": 0.6,
    }
    payload.update(overrides)
    return _run(_service(app).create_assertion(ctx, **payload))


# ------------------------------------------------------------- 学科级写入
def test_subject_write_persists_triple_and_audit(env: SubjectEnv, app) -> None:  # noqa: ANN001
    assertion, created = _create(
        app, env.user, academic_subject=" 数学 ", source_event_ids=[env.event_kp1]
    )

    assert created is True
    assert assertion.subject_type == "subject"
    assert assertion.subject_id == "数学"
    assert assertion.subject_key == "subject:数学"
    assert assertion.academic_subject == "数学"
    assert assertion.predicate == "preferred_example_order"
    assert assertion.fact_type == "preference"
    assert assertion.assertion_type == "preference"
    assert assertion.status == "accepted"
    assert assertion.version == 1
    assert assertion.space_id == env.space_id
    assert assertion.origin_type == "user_stated"
    assert assertion.authority_level == "self_report"
    assert assertion.created_by == "user"

    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1
    # 新接口不写旧表。
    assert _run(_count(app, UserMemoryFact)) == 0


def test_subject_write_keeps_evidence_error_contract(env: SubjectEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(ValidationFailed) as exc:
        _create(app, env.user, source_event_ids=[])
    assert exc.value.code == "evidence_required"
    assert exc.value.details["reason"] == "empty_source_event_ids"

    fake = uuid4()
    with pytest.raises(ValidationFailed) as exc:
        _create(app, env.user, source_event_ids=[env.event_kp1, fake])
    assert exc.value.code == "evidence_required"
    assert exc.value.details["reason"] == "unknown_source_event_ids"
    assert exc.value.details["missing"] == [str(fake)]

    with pytest.raises(ValidationFailed) as exc:
        _create(app, env.user, source_event_ids=[env.event_other])
    assert exc.value.code == "evidence_required"
    assert exc.value.details["reason"] == "foreign_source_event_ids"
    assert exc.value.details["foreign"] == [str(env.event_other)]

    assert _run(_count(app, MemoryAssertion)) == 0


# ----------------------------------------------------------- 知识点级写入
def test_knowledge_point_write_hits_single_kp_evidence(env: SubjectEnv, app) -> None:  # noqa: ANN001
    assertion, created = _create(
        app,
        env.user,
        scope="knowledge_point",
        academic_subject="数学",
        knowledge_point_id=env.kp1,
        fact_type="difficulty",
        predicate="difficulty_in",
        content="在函数定义上容易混淆",
        source_event_ids=[env.event_kp1],
    )

    assert created is True
    assert assertion.subject_type == "knowledge_point"
    assert assertion.subject_id == str(env.kp1)
    assert assertion.subject_key == f"knowledge_point:{env.kp1}"
    assert assertion.academic_subject == "数学"


def test_knowledge_point_write_hits_multi_kp_evidence(env: SubjectEnv, app) -> None:  # noqa: ANN001
    assertion, created = _create(
        app,
        env.user,
        scope="knowledge_point",
        academic_subject="数学",
        knowledge_point_id=env.kp3,
        fact_type="goal",
        predicate="aims_for",
        content="先补三角恒等变换",
        source_event_ids=[env.event_multi],
    )

    assert created is True
    assert assertion.subject_id == str(env.kp3)
    assert assertion.subject_key == f"knowledge_point:{env.kp3}"


def test_knowledge_point_write_rejects_mismatched_evidence(env: SubjectEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(ValidationFailed) as exc:
        _create(
            app,
            env.user,
            scope="knowledge_point",
            academic_subject="数学",
            knowledge_point_id=env.kp2,
            fact_type="goal",
            predicate="aims_for",
            content="知识点不一致",
            source_event_ids=[env.event_kp1],
        )
    assert exc.value.code == "validation_failed"
    assert exc.value.details["reason"] == "knowledge_point_evidence_mismatch"
    assert _run(_count(app, MemoryAssertion)) == 0


# ---------------------------------------------------------------- I3 槽位
def test_i3_same_content_and_evidence_is_idempotent(env: SubjectEnv, app) -> None:  # noqa: ANN001
    first, created = _create(app, env.user, source_event_ids=[env.event_kp1])
    assert created is True

    second, created_again = _create(app, env.user, source_event_ids=[env.event_kp1])
    assert created_again is False
    assert second.id == first.id
    assert _run(_count(app, MemoryAssertion)) == 1
    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1


def test_i3_same_slot_different_content_conflicts(env: SubjectEnv, app) -> None:  # noqa: ANN001
    _create(app, env.user, source_event_ids=[env.event_kp1])

    with pytest.raises(Conflict) as exc:
        _create(app, env.user, content="另一条不同的偏好", source_event_ids=[env.event_kp1])
    assert exc.value.code == "slot_occupied"
    assert "occupied_by" in exc.value.details
    assert _run(_count(app, MemoryAssertion)) == 1


def test_i3_same_content_different_evidence_conflicts(env: SubjectEnv, app) -> None:  # noqa: ANN001
    _create(app, env.user, source_event_ids=[env.event_kp1])

    with pytest.raises(Conflict) as exc:
        _create(app, env.user, source_event_ids=[env.event_extra])
    assert exc.value.code == "slot_occupied"


# ---------------------------------------------------------------- 跨账号
def test_cross_account_read_is_not_found(env: SubjectEnv, app) -> None:  # noqa: ANN001
    assertion, _ = _create(app, env.user, source_event_ids=[env.event_kp1])

    reader = MemoryAssertionReader(app.state.db)
    with pytest.raises(NotFound) as exc:
        _run(reader.get_assertion(env.other, assertion.id))
    assert exc.value.code == "assertion_not_found"


def test_cross_account_write_with_foreign_event_is_rejected(env: SubjectEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(ValidationFailed) as exc:
        _create(app, env.other, source_event_ids=[env.event_kp1])
    assert exc.value.code == "evidence_required"
    assert exc.value.details["reason"] == "foreign_source_event_ids"
