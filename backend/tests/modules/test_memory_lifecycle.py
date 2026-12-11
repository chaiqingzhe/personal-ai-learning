"""阶段 4：记忆生命周期（状态迁移 / 软删 / 恢复 / 源删除传播）测试。

直接驱动 ``MemoryLifecycleService`` 与 ``propagate_source_deletion``，用隔离
SQLite（``app`` fixture）；读路径用 ``SqlMemoryFacade`` 的默认口径验证可见性。
"""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Conflict, NotFound, ValidationFailed
from app.modules.memory.cognitive_contracts import ContractContext, ResourceNotFound
from app.modules.memory.facade import SqlMemoryFacade
from app.modules.memory.lifecycle.propagation import propagate_source_deletion
from app.modules.memory.lifecycle.service import MemoryLifecycleService
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryDeletionLog,
    MemoryEvidence,
    MemoryRevision,
    UserMemoryFact,
)
from app.modules.memory.service import SqlMemoryService


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class LifecycleEnv:
    user: RequestContext
    other: RequestContext
    user_id: UUID
    other_id: UUID
    space_id: UUID
    event_a: UUID
    event_b: UUID
    a_state: UUID
    a_archive: UUID
    a_terminal: UUID
    a_proposed: UUID
    a_slot_free: UUID
    a_slot_taken: UUID
    a_delete: UUID
    a_evidence: UUID
    legacy_state: UUID
    legacy_delete: UUID
    legacy_evidence: UUID
    facade: SqlMemoryFacade


def _assertion(
    user_id: UUID,
    space_id: UUID,
    now: datetime,
    *,
    subject_key: str,
    status: str = "accepted",
    valid_to: datetime | None = None,
    legacy_fact_id: UUID | None = None,
    version: int = 1,
) -> MemoryAssertion:
    return MemoryAssertion(
        # 与 ``build_legacy_assertion`` 一致：旧事实镜像断言的 ``id`` 就是 fact.id。
        id=legacy_fact_id or uuid4(),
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
        valid_from=now - timedelta(hours=2),
        valid_to=valid_to,
        recorded_at=now - timedelta(hours=2),
        updated_at=now - timedelta(hours=2),
        version=version,
        review_required=False,
        created_by="user",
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
        evidence_hash=hashlib.sha256(f"evidence:{content}".encode("utf-8")).hexdigest(),
        source_event_ids=[str(uuid4())],
        confidence=0.8,
        status="active",
    )


@pytest.fixture
def env(app) -> LifecycleEnv:  # noqa: ANN001
    now = datetime.now(UTC)
    user_id, other_id, space_id = uuid4(), uuid4(), uuid4()
    event_a, event_b = uuid4(), uuid4()

    fact_state = _fact(user_id, space_id, content="生命周期-状态断言")
    fact_delete = _fact(user_id, space_id, content="生命周期-待删除断言")
    fact_evidence = _fact(user_id, space_id, content="生命周期-证据断言")

    a_state = _assertion(
        user_id, space_id, now, subject_key="lifecycle.state", legacy_fact_id=fact_state.id
    )
    a_archive = _assertion(user_id, space_id, now, subject_key="lifecycle.archive")
    a_terminal = _assertion(
        user_id,
        space_id,
        now,
        subject_key="lifecycle.terminal",
        status="retracted",
        valid_to=now - timedelta(hours=1),
    )
    a_proposed = _assertion(
        user_id, space_id, now, subject_key="lifecycle.proposed", status="proposed"
    )
    a_slot_free = _assertion(
        user_id,
        space_id,
        now,
        subject_key="lifecycle.slot",
        status="archived",
        valid_to=now - timedelta(hours=1),
    )
    a_slot_taken = _assertion(user_id, space_id, now, subject_key="lifecycle.slot")
    a_delete = _assertion(
        user_id, space_id, now, subject_key="lifecycle.delete", legacy_fact_id=fact_delete.id
    )
    a_evidence = _assertion(
        user_id,
        space_id,
        now,
        subject_key="lifecycle.evidence",
        legacy_fact_id=fact_evidence.id,
    )

    evidence_a = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_evidence.id,
        user_id=user_id,
        source_kind="attempt_event",
        event_id=event_a,
        evidence_role="supports",
        position=0,
        status="valid",
    )
    evidence_b = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_evidence.id,
        user_id=user_id,
        source_kind="attempt_event",
        event_id=event_b,
        evidence_role="supports",
        position=1,
        status="valid",
    )

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all([fact_state, fact_delete, fact_evidence])
            await session.flush()
            session.add_all(
                [
                    a_state,
                    a_archive,
                    a_terminal,
                    a_proposed,
                    a_slot_free,
                    a_slot_taken,
                    a_delete,
                    a_evidence,
                ]
            )
            await session.flush()
            session.add_all([evidence_a, evidence_b])

    _run(_seed())
    return LifecycleEnv(
        user=RequestContext(
            user_id=user_id,
            space_id=space_id,
            role="student",
            request_id="lifecycle-user",
            trace_id="lifecycle-user",
        ),
        other=RequestContext(
            user_id=other_id,
            space_id=space_id,
            role="student",
            request_id="lifecycle-other",
            trace_id="lifecycle-other",
        ),
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        event_a=event_a,
        event_b=event_b,
        a_state=a_state.id,
        a_archive=a_archive.id,
        a_terminal=a_terminal.id,
        a_proposed=a_proposed.id,
        a_slot_free=a_slot_free.id,
        a_slot_taken=a_slot_taken.id,
        a_delete=a_delete.id,
        a_evidence=a_evidence.id,
        legacy_state=fact_state.id,
        legacy_delete=fact_delete.id,
        legacy_evidence=fact_evidence.id,
        facade=SqlMemoryFacade(app.state.db),
    )


def _service(app) -> MemoryLifecycleService:  # noqa: ANN001
    return MemoryLifecycleService(app.state.db)


def _ctx(env: LifecycleEnv) -> ContractContext:
    return ContractContext(
        user_id=env.user_id, request_id="lifecycle-test", space_id=env.space_id
    )


async def _count(app, model) -> int:  # noqa: ANN001
    async with app.state.db.session() as session:
        return int(
            (await session.execute(select(func.count()).select_from(model))).scalar_one()
        )


async def _revisions(app, assertion_id: UUID) -> list[MemoryRevision]:  # noqa: ANN001
    async with app.state.db.session() as session:
        return list(
            (
                await session.execute(
                    select(MemoryRevision)
                    .where(MemoryRevision.assertion_id == assertion_id)
                    .order_by(MemoryRevision.revision_no.asc())
                )
            )
            .scalars()
            .all()
        )


async def _changes(app, target_id: UUID) -> list[MemoryChangeFeed]:  # noqa: ANN001
    async with app.state.db.session() as session:
        return list(
            (
                await session.execute(
                    select(MemoryChangeFeed)
                    .where(MemoryChangeFeed.target_id == target_id)
                    .order_by(MemoryChangeFeed.change_seq.asc())
                )
            )
            .scalars()
            .all()
        )


async def _logs(app, target_id: UUID) -> list[MemoryDeletionLog]:  # noqa: ANN001
    async with app.state.db.session() as session:
        return list(
            (
                await session.execute(
                    select(MemoryDeletionLog)
                    .where(MemoryDeletionLog.target_id == target_id)
                    .order_by(MemoryDeletionLog.requested_at.asc())
                )
            )
            .scalars()
            .all()
        )


async def _load_assertion(app, assertion_id: UUID) -> MemoryAssertion:  # noqa: ANN001
    async with app.state.db.session() as session:
        row = await session.get(MemoryAssertion, assertion_id)
        assert row is not None
        return row


async def _legacy_status(app, fact_id: UUID) -> str:  # noqa: ANN001
    async with app.state.db.session() as session:
        fact = await session.get(UserMemoryFact, fact_id)
        assert fact is not None
        return fact.status


async def _evidence_status(app, assertion_id: UUID) -> list[str]:  # noqa: ANN001
    async with app.state.db.session() as session:
        rows = (
            await session.execute(
                select(MemoryEvidence)
                .where(MemoryEvidence.assertion_id == assertion_id)
                .order_by(MemoryEvidence.position.asc())
            )
        ).scalars()
        return [row.status for row in rows]


def _visible_ids(env: LifecycleEnv) -> set[UUID]:
    page = _run(env.facade.list_assertions(_ctx(env)))
    return {item.assertion_id for item in page.items}


# ------------------------------------------------------------ 迁移 / 合法路径
def test_transition_accepted_to_retracted_writes_audit(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    updated = _run(
        _service(app).transition(
            env.user,
            env.a_state,
            "retracted",
            expected_version=1,
            reason="user retracted",
        )
    )
    assert updated.status == "retracted"
    assert updated.version == 2
    assert updated.valid_to is not None

    revisions = _run(_revisions(app, env.a_state))
    assert [row.change_type for row in revisions] == ["retract"]
    assert revisions[0].snapshot["before"]["status"] == "accepted"
    assert revisions[0].snapshot["after"]["status"] == "retracted"

    changes = _run(_changes(app, env.a_state))
    assert [row.kind for row in changes] == ["assertion_retracted"]
    assert changes[0].detail["from"] == "accepted"
    assert changes[0].detail["to"] == "retracted"
    assert changes[0].detail["reason"] == "user retracted"
    assert changes[0].target_version == 2

    assert _run(_legacy_status(app, env.legacy_state)) == "archived"
    assert env.a_state not in _visible_ids(env)


def test_transition_archived_back_to_accepted(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)
    archived = _run(
        service.transition(env.user, env.a_archive, "archived", expected_version=1)
    )
    assert archived.status == "archived"
    assert archived.version == 2
    assert archived.valid_to is not None
    assert env.a_archive not in _visible_ids(env)

    restored = _run(
        service.transition(env.user, env.a_archive, "accepted", expected_version=2)
    )
    assert restored.status == "accepted"
    assert restored.version == 3
    assert restored.valid_to is None
    assert env.a_archive in _visible_ids(env)

    revisions = _run(_revisions(app, env.a_archive))
    assert [row.change_type for row in revisions] == ["archive", "restore"]
    changes = _run(_changes(app, env.a_archive))
    assert [row.kind for row in changes] == [
        "assertion_archived",
        "assertion_accepted",
    ]


# ------------------------------------------------------------------ 非法迁移
def test_illegal_transitions_raise_409(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)

    with pytest.raises(Conflict) as retracted:
        _run(
            service.transition(
                env.user, env.a_terminal, "accepted", expected_version=1
            )
        )
    assert retracted.value.code == "invalid_transition"
    assert retracted.value.status_code == 409

    with pytest.raises(Conflict) as proposed:
        _run(service.transition(env.user, env.a_proposed, "archived", expected_version=1))
    assert proposed.value.code == "invalid_transition"

    with pytest.raises(Conflict):
        _run(service.transition(env.user, env.a_archive, "proposed", expected_version=1))

    assert _run(_revisions(app, env.a_terminal)) == []
    assert _run(_revisions(app, env.a_proposed)) == []
    assert _run(_changes(app, env.a_terminal)) == []


def test_version_mismatch_and_same_status_idempotency(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)

    with pytest.raises(Conflict) as mismatch:
        _run(
            service.transition(
                env.user, env.a_state, "retracted", expected_version=99
            )
        )
    assert mismatch.value.code == "version_mismatch"
    assert mismatch.value.details == {"expected": 99, "actual": 1}

    same = _run(
        service.transition(env.user, env.a_state, "accepted", expected_version=1)
    )
    assert same.id == env.a_state
    assert same.version == 1
    assert _run(_revisions(app, env.a_state)) == []
    assert _run(_changes(app, env.a_state)) == []

    updated = _run(
        service.transition(env.user, env.a_state, "retracted", expected_version=1)
    )
    assert updated.version == 2
    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1


def test_transition_to_accepted_rejects_occupied_slot(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(Conflict) as occupied:
        _run(
            _service(app).transition(
                env.user, env.a_slot_free, "accepted", expected_version=1
            )
        )
    assert occupied.value.code == "slot_occupied"
    assert occupied.value.details["occupied_by"] == str(env.a_slot_taken)


# -------------------------------------------------------------------- 软删
def test_soft_delete_hides_assertion_and_archives_legacy_fact(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    log = _run(_service(app).soft_delete(env.user, env.a_delete, expected_version=1))
    assert log is not None
    assert log.request_kind == "soft_delete"
    assert log.propagation_status == "applied"
    assert log.detail["retention_days"] == 30
    assert log.detail["dry_run"] is False

    row = _run(_load_assertion(app, env.a_delete))
    assert row.deleted_at is not None
    assert row.deleted_by == "user"
    assert row.delete_reason == "user_request"
    assert row.version == 2

    # DB 行仍在（软删，不物理删）。
    assert _run(_count(app, MemoryAssertion)) == 8
    assert env.a_delete not in _visible_ids(env)
    with pytest.raises(ResourceNotFound):
        _run(env.facade.get_assertion(_ctx(env), env.a_delete))

    revisions = _run(_revisions(app, env.a_delete))
    assert [item.change_type for item in revisions] == ["delete"]
    assert revisions[0].snapshot["before"]["deleted_at"] is None
    assert revisions[0].snapshot["before"]["status"] == "accepted"
    assert revisions[0].snapshot["after"]["deleted_at"] is not None

    changes = _run(_changes(app, env.a_delete))
    assert [item.kind for item in changes] == ["assertion_deleted"]

    assert _run(_legacy_status(app, env.legacy_delete)) == "archived"

    # 旧接口可见性：软删行不再出现在任何状态列表，来源/归档接口按不存在处理。
    service = SqlMemoryService(app.state.db)
    active_views, _ = _run(service.list_facts(env.user, status="active"))
    archived_views, _ = _run(service.list_facts(env.user, status="archived"))
    assert env.legacy_delete not in {item.fact_id for item in active_views}
    assert env.legacy_delete not in {item.fact_id for item in archived_views}
    with pytest.raises(NotFound):
        _run(service.get_sources(env.user, env.legacy_delete))
    with pytest.raises(NotFound):
        _run(service.archive_fact(env.user, env.legacy_delete))

    # 幂等：重复软删返回同一日志，不新增任何审计。
    again = _run(_service(app).soft_delete(env.user, env.a_delete, expected_version=1))
    assert again is not None and again.id == log.id
    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1
    assert len(_run(_logs(app, env.a_delete))) == 1


def test_soft_delete_rejects_invalid_reason(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(ValidationFailed) as excinfo:
        _run(
            _service(app).soft_delete(
                env.user, env.a_delete, expected_version=1, reason="because_i_said_so"
            )
        )
    assert excinfo.value.code == "invalid_delete_reason"


# --------------------------------------------------------------------- 恢复
def test_restore_within_retention_restores_visibility(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)
    _run(service.soft_delete(env.user, env.a_delete, expected_version=1))

    restored = _run(service.restore(env.user, env.a_delete))
    assert restored.status == "accepted"
    assert restored.version == 3
    assert restored.deleted_at is None
    assert env.a_delete in _visible_ids(env)
    assert _run(_legacy_status(app, env.legacy_delete)) == "active"

    revisions = _run(_revisions(app, env.a_delete))
    assert [item.change_type for item in revisions] == ["delete", "restore"]
    assert revisions[1].snapshot["before"]["deleted_at"] is not None
    assert revisions[1].snapshot["after"]["deleted_at"] is None

    changes = _run(_changes(app, env.a_delete))
    assert [item.kind for item in changes] == ["assertion_deleted", "assertion_created"]
    assert changes[1].detail == {"restore": True, "from_status": "accepted"}

    logs = _run(_logs(app, env.a_delete))
    assert [item.request_kind for item in logs] == ["soft_delete", "correction"]
    assert logs[1].detail == {"restore": True}
    assert logs[1].propagation_status == "applied"


def test_restore_after_retention_expired_is_409(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)
    _run(service.soft_delete(env.user, env.a_delete, expected_version=1))

    old = datetime.now(UTC) - timedelta(days=31)

    async def _age() -> None:
        async with app.state.db.session() as session:
            await session.execute(
                update(MemoryAssertion)
                .where(MemoryAssertion.id == env.a_delete)
                .values(deleted_at=old)
            )

    _run(_age())

    with pytest.raises(Conflict) as expired:
        _run(service.restore(env.user, env.a_delete))
    assert expired.value.code == "retention_expired"
    assert expired.value.status_code == 409
    assert _run(_load_assertion(app, env.a_delete)).deleted_at is not None


# ------------------------------------------------------------ 源删除传播
def test_source_deletion_propagation_is_incremental_and_idempotent(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    first = _run(
        propagate_source_deletion(
            env.user, event_ids=[env.event_a], db=app.state.db
        )
    )
    assert first.event_count == 1
    assert first.message_count == 0
    assert first.evidence_tombstoned == 1
    assert first.assertions_affected == 1
    assert first.assertions_invalidated == 0
    assert first.invalidated_assertion_ids == []
    assert first.dry_run is False

    after_first = _run(_load_assertion(app, env.a_evidence))
    assert after_first.valid_to is None
    assert after_first.review_required is False
    assert after_first.version == 1
    assert env.a_evidence in _visible_ids(env)
    assert _run(_evidence_status(app, env.a_evidence)) == ["tombstoned", "valid"]
    # 仍有剩余 supports：旧接口仍视为当前有效记忆。
    active_first, _ = _run(
        SqlMemoryService(app.state.db).list_facts(env.user, status="active")
    )
    assert env.legacy_evidence in {item.fact_id for item in active_first}

    changes = _run(_changes(app, env.event_a))
    assert [item.kind for item in changes] == ["event_deleted"]
    logs = _run(_logs(app, env.event_a))
    assert [item.request_kind for item in logs] == ["source_deleted"]
    assert logs[0].target_type == "event"
    assert logs[0].propagation_status == "applied"

    second = _run(
        propagate_source_deletion(
            env.user, event_ids=[env.event_b], db=app.state.db
        )
    )
    assert second.evidence_tombstoned == 1
    assert second.assertions_invalidated == 1
    assert second.invalidated_assertion_ids == [env.a_evidence]

    after_second = _run(_load_assertion(app, env.a_evidence))
    assert after_second.valid_to is not None
    assert after_second.review_required is True
    assert after_second.version == 2
    assert env.a_evidence not in _visible_ids(env)
    # 失效（valid_to 非空）后，旧接口不再把它当作当前记忆返回。
    active_second, _ = _run(
        SqlMemoryService(app.state.db).list_facts(env.user, status="active")
    )
    assert env.legacy_evidence not in {item.fact_id for item in active_second}

    revision_types = [item.change_type for item in _run(_revisions(app, env.a_evidence))]
    assert revision_types == ["update"]
    # 契约 A.5：源删除只发布 event/message 级变更，不写 assertion_* 变更。
    assert _run(_changes(app, env.a_evidence)) == []

    # 幂等：第二次传播同一事件不再新增日志/变更。
    log_count = _run(_count(app, MemoryDeletionLog))
    change_count = _run(_count(app, MemoryChangeFeed))
    third = _run(
        propagate_source_deletion(
            env.user, event_ids=[env.event_b], db=app.state.db
        )
    )
    assert third.event_count == 0
    assert third.evidence_tombstoned == 0
    assert third.assertions_affected == 0
    assert third.assertions_invalidated == 0
    assert _run(_count(app, MemoryDeletionLog)) == log_count
    assert _run(_count(app, MemoryChangeFeed)) == change_count


def test_source_deletion_dry_run_writes_nothing(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    result = _run(
        propagate_source_deletion(
            env.user, event_ids=[env.event_a], dry_run=True, db=app.state.db
        )
    )
    assert result.dry_run is True
    assert result.evidence_tombstoned == 1
    assert result.assertions_affected == 1
    assert result.assertions_invalidated == 0

    assert _run(_evidence_status(app, env.a_evidence)) == ["valid", "valid"]
    assert _run(_count(app, MemoryDeletionLog)) == 0
    assert _run(_count(app, MemoryChangeFeed)) == 0
    assert _run(_count(app, MemoryRevision)) == 0


def test_source_deletion_requires_ids(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    with pytest.raises(ValidationFailed) as excinfo:
        _run(propagate_source_deletion(env.user, db=app.state.db))
    assert excinfo.value.code == "validation_failed"


# ------------------------------------------------------------------ 跨账号
def test_cross_account_mutations_are_not_found(env: LifecycleEnv, app) -> None:  # noqa: ANN001
    service = _service(app)

    with pytest.raises(NotFound):
        _run(
            service.transition(
                env.other, env.a_state, "retracted", expected_version=1
            )
        )
    with pytest.raises(NotFound):
        _run(service.soft_delete(env.other, env.a_delete, expected_version=1))
    with pytest.raises(NotFound):
        _run(service.restore(env.other, env.a_delete))

    assert _run(_revisions(app, env.a_state)) == []
    assert _run(_count(app, MemoryDeletionLog)) == 0
