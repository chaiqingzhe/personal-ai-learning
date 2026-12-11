"""MR-0/2/3/4/5/6 只读门面测试（能力握手 / 默认过滤 / 时点语义 / 变更流 / 反查）。

直接驱动 ``SqlMemoryFacade`` 与隔离 SQLite，不依赖 HTTP 路由注册。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.modules.memory.cognitive_contracts import (
    ActorType,
    AssertionStatus,
    CapabilityStatus,
    CapabilityUnsupportedError,
    ChangeKind,
    ContractContext,
    EvidenceRole,
    MemoryInterface,
    ResourceNotFound,
    SourceKind,
    SummaryStatus,
)
from app.modules.memory.facade import SqlMemoryFacade
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryEvidence,
    MemorySummary,
)

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class FacadeEnv:
    user_id: UUID
    other_id: UUID
    space_id: UUID
    a_current: UUID
    a_old_current: UUID
    a_proposed: UUID
    a_archived: UUID
    a_deleted: UUID
    a_expired: UUID
    a_other: UUID
    event_support: UUID
    event_contradict: UUID
    event_other: UUID
    message_context: UUID
    summary_active: UUID
    summary_stale: UUID
    summary_deleted: UUID
    facade: SqlMemoryFacade


def _assertion(
    user_id: UUID,
    space_id: UUID,
    *,
    subject_key: str,
    status: str = "accepted",
    valid_from: datetime = NOW - timedelta(hours=2),
    valid_to: datetime | None = None,
    recorded_at: datetime = NOW - timedelta(hours=2),
    updated_at: datetime = NOW - timedelta(hours=2),
    deleted_at: datetime | None = None,
    content: str = "记忆断言",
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
        object_value=content,
        object_type="text",
        content=content,
        confidence=0.8,
        status=status,
        valid_from=valid_from,
        valid_to=valid_to,
        recorded_at=recorded_at,
        updated_at=updated_at,
        version=1,
        review_required=False,
        created_by="user",
        deleted_at=deleted_at,
        deleted_by="user" if deleted_at is not None else None,
        delete_reason="user_request" if deleted_at is not None else None,
    )


@pytest.fixture
def env(app) -> FacadeEnv:  # noqa: ANN001
    user_id, other_id, space_id = uuid4(), uuid4(), uuid4()

    a_current = _assertion(user_id, space_id, subject_key="current")
    a_old_current = _assertion(
        user_id,
        space_id,
        subject_key="old-current",
        valid_from=NOW - timedelta(hours=6),
        recorded_at=NOW - timedelta(hours=5),
        updated_at=NOW - timedelta(hours=5),
        content="较早记录的当前断言",
    )
    a_proposed = _assertion(user_id, space_id, subject_key="proposed", status="proposed")
    a_archived = _assertion(
        user_id,
        space_id,
        subject_key="archived",
        status="archived",
        valid_to=NOW - timedelta(hours=1),
    )
    a_deleted = _assertion(
        user_id,
        space_id,
        subject_key="deleted",
        deleted_at=NOW - timedelta(hours=1),
    )
    a_expired = _assertion(
        user_id,
        space_id,
        subject_key="expired",
        valid_from=NOW - timedelta(hours=5),
        valid_to=NOW - timedelta(hours=1),
        recorded_at=NOW - timedelta(hours=4),
        updated_at=NOW - timedelta(hours=4),
    )
    a_other = _assertion(other_id, space_id, subject_key="other-user")

    event_support, event_contradict, event_other = uuid4(), uuid4(), uuid4()
    message_context = uuid4()
    support = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_current.id,
        user_id=user_id,
        source_kind="attempt_event",
        event_id=event_support,
        evidence_role="supports",
        status="valid",
    )
    contradict = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_current.id,
        user_id=user_id,
        source_kind="attempt_event",
        event_id=event_contradict,
        evidence_role="contradicts",
        status="valid",
    )
    context = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_current.id,
        user_id=user_id,
        source_kind="user_utterance",
        message_id=message_context,
        session_id=uuid4(),
        utterance_hash="a" * 64,
        evidence_role="context",
        status="valid",
    )
    foreign = MemoryEvidence(
        id=uuid4(),
        assertion_id=a_other.id,
        user_id=other_id,
        source_kind="attempt_event",
        event_id=event_other,
        evidence_role="supports",
        status="valid",
    )

    summary_active = MemorySummary(
        id=uuid4(),
        user_id=user_id,
        tier="short",
        scope_type="global",
        scope_key="global",
        content="当前摘要",
        source_assertion_ids=[str(a_current.id)],
        source_event_count=3,
        status="active",
        generator_version="summary-v1",
        valid_from=NOW - timedelta(hours=3),
        generated_at=NOW - timedelta(hours=3),
        recorded_at=NOW - timedelta(hours=3),
    )
    summary_stale = MemorySummary(
        id=uuid4(),
        user_id=user_id,
        tier="mid",
        scope_type="knowledge_point",
        scope_key="kp-1",
        content="过期摘要",
        source_assertion_ids=[str(a_old_current.id)],
        source_event_count=2,
        status="stale",
        generator_version="summary-v1",
        valid_from=NOW - timedelta(hours=4),
        generated_at=NOW - timedelta(hours=4),
        recorded_at=NOW - timedelta(hours=4),
    )
    summary_deleted = MemorySummary(
        id=uuid4(),
        user_id=user_id,
        tier="long",
        scope_type="global",
        scope_key="deleted-scope",
        content="已删除摘要",
        source_assertion_ids=[str(a_current.id)],
        source_event_count=1,
        status="active",
        generator_version="summary-v1",
        valid_from=NOW - timedelta(hours=5),
        generated_at=NOW - timedelta(hours=5),
        recorded_at=NOW - timedelta(hours=5),
        deleted_at=NOW - timedelta(hours=1),
        deleted_by="user",
        delete_reason="user_request",
    )

    changes = [
        MemoryChangeFeed(
            id=uuid4(),
            user_id=user_id,
            change_seq=seq,
            kind=kind,
            target_type="assertion",
            target_id=uuid4(),
            target_version=1,
            effective_at=NOW,
            recorded_at=NOW,
            detail={},
        )
        for seq, kind in enumerate(
            [
                "assertion_created",
                "assertion_accepted",
                "assertion_created",
                "assertion_archived",
                "assertion_superseded",
            ],
            start=1,
        )
    ]
    changes.append(
        MemoryChangeFeed(
            id=uuid4(),
            user_id=other_id,
            change_seq=99,
            kind="assertion_created",
            target_type="assertion",
            target_id=uuid4(),
            target_version=1,
            effective_at=NOW,
            recorded_at=NOW,
            detail={},
        )
    )

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    a_current,
                    a_old_current,
                    a_proposed,
                    a_archived,
                    a_deleted,
                    a_expired,
                    a_other,
                ]
            )
            await session.flush()
            session.add_all([support, contradict, context, foreign])
            session.add_all(
                [summary_active, summary_stale, summary_deleted, *changes]
            )

    _run(_seed())
    return FacadeEnv(
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        a_current=a_current.id,
        a_old_current=a_old_current.id,
        a_proposed=a_proposed.id,
        a_archived=a_archived.id,
        a_deleted=a_deleted.id,
        a_expired=a_expired.id,
        a_other=a_other.id,
        event_support=event_support,
        event_contradict=event_contradict,
        event_other=event_other,
        message_context=message_context,
        summary_active=summary_active.id,
        summary_stale=summary_stale.id,
        summary_deleted=summary_deleted.id,
        facade=SqlMemoryFacade(app.state.db),
    )


def _ctx(env: FacadeEnv, user_id: UUID | None = None) -> ContractContext:
    return ContractContext(
        user_id=user_id or env.user_id,
        request_id="facade-test",
        space_id=env.space_id,
    )


# ---------------------------------------------------------------- MR-0
def test_capability_handshake_shape(env: FacadeEnv) -> None:
    report = _run(env.facade.get(_ctx(env)))
    assert report.contract_version == "v0.2-baseline"
    assert set(report.interfaces) == set(MemoryInterface)
    assert all(
        isinstance(status, CapabilityStatus) for status in report.interfaces.values()
    )
    assert report.interfaces[MemoryInterface.MR_0] is CapabilityStatus.SUPPORTED
    # 摘要读路径完整，但生成器/回填未接入 → 如实标注 degraded。
    assert report.interfaces[MemoryInterface.MR_4] is CapabilityStatus.DEGRADED
    assert report.event_payload_whitelist_version == "pp-v1"
    assert report.change_feed_available is True


# ------------------------------------------------------------- MR-2 默认过滤
def test_default_filters_only_current_accepted(env: FacadeEnv) -> None:
    page = _run(env.facade.list_assertions(_ctx(env)))
    ids = {item.assertion_id for item in page.items}
    assert ids == {env.a_current, env.a_old_current}
    assert page.total == 2
    assert all(item.status is AssertionStatus.ACCEPTED for item in page.items)

    for excluded in (
        env.a_proposed,
        env.a_archived,
        env.a_deleted,
        env.a_expired,
        env.a_other,
    ):
        assert excluded not in ids


def test_explicit_status_filter(env: FacadeEnv) -> None:
    proposed = _run(
        env.facade.list_assertions(
            _ctx(env), status=AssertionStatus.PROPOSED
        )
    )
    assert [item.assertion_id for item in proposed.items] == [env.a_proposed]

    archived = _run(
        env.facade.list_assertions(
            _ctx(env), status=AssertionStatus.ARCHIVED
        )
    )
    assert [item.assertion_id for item in archived.items] == [env.a_archived]


def test_valid_at_uses_business_time(env: FacadeEnv) -> None:
    page = _run(
        env.facade.list_assertions(
            _ctx(env), valid_at=NOW - timedelta(hours=4)
        )
    )
    ids = {item.assertion_id for item in page.items}
    # 业务时点：a_current 尚未生效（valid_from=NOW-2h）；a_expired 仍在区间内。
    assert ids == {env.a_old_current, env.a_expired}
    assert env.a_current not in ids


def test_as_of_uses_recorded_time(env: FacadeEnv) -> None:
    page = _run(
        env.facade.list_assertions(_ctx(env), as_of=NOW - timedelta(hours=3))
    )
    ids = {item.assertion_id for item in page.items}
    # 记录时点：a_current(recorded NOW-2h) 尚未记录；a_old_current(NOW-5h) 可见。
    assert ids == {env.a_old_current}


# ------------------------------------------------------------- MR-2/3 归属
def test_cross_user_assertion_is_404(env: FacadeEnv) -> None:
    with pytest.raises(ResourceNotFound) as excinfo:
        _run(env.facade.get_assertion(_ctx(env), env.a_other))
    assert excinfo.value.code == "assertion_not_found"
    assert excinfo.value.status_code == 404

    with pytest.raises(ResourceNotFound):
        _run(env.facade.get_assertion_evidence(_ctx(env), env.a_other))


def test_evidence_summary_is_aggregated(env: FacadeEnv) -> None:
    view = _run(env.facade.get_assertion(_ctx(env), env.a_current))
    summary = view.evidence_summary
    assert summary.count == 3
    assert summary.roles[EvidenceRole.SUPPORTS] == 1
    assert summary.roles[EvidenceRole.CONTRADICTS] == 1
    assert summary.roles[EvidenceRole.CONTEXT] == 1
    assert set(summary.source_kinds) == {
        SourceKind.ATTEMPT_EVENT,
        SourceKind.USER_UTTERANCE,
    }

    links = _run(env.facade.get_assertion_evidence(_ctx(env), env.a_current))
    assert len(links) == 3
    assert {link.evidence_role for link in links} == {
        EvidenceRole.SUPPORTS,
        EvidenceRole.CONTRADICTS,
        EvidenceRole.CONTEXT,
    }
    context_link = next(
        link for link in links if link.evidence_role is EvidenceRole.CONTEXT
    )
    assert context_link.message_id == env.message_context
    assert context_link.session_id is not None

    listed = _run(env.facade.list_assertions(_ctx(env)))
    current = next(
        item for item in listed.items if item.assertion_id == env.a_current
    )
    assert current.evidence_summary.count == 3


# ---------------------------------------------------------------- MR-4
def test_summaries_default_to_active(env: FacadeEnv) -> None:
    page = _run(env.facade.list_summaries(_ctx(env)))
    assert [item.summary_id for item in page.items] == [env.summary_active]
    assert page.items[0].status is SummaryStatus.ACTIVE
    assert page.items[0].scope == "global"

    stale = _run(
        env.facade.list_summaries(_ctx(env), status=SummaryStatus.STALE)
    )
    assert [item.summary_id for item in stale.items] == [env.summary_stale]


# ---------------------------------------------------------------- MR-5
def test_change_feed_is_monotonic_and_replayable(env: FacadeEnv) -> None:
    first = _run(env.facade.get_changes(_ctx(env), limit=2))
    assert [item.change_seq for item in first.items] == [1, 2]
    assert first.next_cursor is not None
    assert first.feed_watermark == 5

    second = _run(env.facade.get_changes(_ctx(env), after=first.next_cursor, limit=2))
    assert [item.change_seq for item in second.items] == [3, 4]

    replay = _run(env.facade.get_changes(_ctx(env), after=first.next_cursor, limit=2))
    assert [item.change_seq for item in replay.items] == [3, 4]

    third = _run(env.facade.get_changes(_ctx(env), after=second.next_cursor, limit=2))
    assert [item.change_seq for item in third.items] == [5]
    assert third.next_cursor is None

    all_seqs = [
        item.change_seq
        for page in (first, second, third)
        for item in page.items
    ]
    assert all_seqs == [1, 2, 3, 4, 5]
    assert len(set(all_seqs)) == len(all_seqs)
    assert 99 not in all_seqs

    created = _run(
        env.facade.get_changes(
            _ctx(env), kinds=[ChangeKind.ASSERTION_CREATED]
        )
    )
    assert [item.change_seq for item in created.items] == [1, 3]


# ---------------------------------------------------------------- MR-6
def test_find_references_empty_list_is_not_error(env: FacadeEnv) -> None:
    assert _run(env.facade.find_references(_ctx(env))) == []
    assert _run(env.facade.find_references(_ctx(env), event_ids=[uuid4()])) == []
    assert (
        _run(env.facade.find_references(_ctx(env), event_ids=[env.event_support]))
        == [env.a_current]
    )
    assert (
        _run(env.facade.find_references(_ctx(env), message_ids=[env.message_context]))
        == [env.a_current]
    )
    # 他人断言的证据不返回。
    assert _run(env.facade.find_references(_ctx(env), event_ids=[env.event_other])) == []


# ---------------------------------------------------- 不支持能力必须显式失败
def test_unsupported_capability_is_explicit(env: FacadeEnv) -> None:
    job_ctx = ContractContext(
        user_id=None,
        request_id="job-read",
        actor_type=ActorType.JOB,
    )
    with pytest.raises(CapabilityUnsupportedError) as excinfo:
        _run(env.facade.get_changes(job_ctx))
    assert excinfo.value.code == "capability_unsupported"
    assert excinfo.value.status_code == 422

    with pytest.raises(CapabilityUnsupportedError):
        _run(env.facade.get_changes(_ctx(env), user_id=env.other_id))
