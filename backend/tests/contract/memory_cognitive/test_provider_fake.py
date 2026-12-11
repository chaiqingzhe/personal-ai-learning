"""提供方契约测试：内存假实现的过滤、隔离、能力、游标与变更流语义。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.kernel.contracts.evidence import EvidenceType
from app.modules.memory.cognitive_contracts import (
    ASSERTION_NOT_FOUND,
    CAPABILITY_UNSUPPORTED,
    AssertionStatus,
    CapabilityStatus,
    CapabilityUnsupportedError,
    ChangeKind,
    EventFilters,
    InvalidCursor,
    MemoryInterface,
    ResourceNotFound,
    SourceKind,
    EvidenceRole,
    SummaryStatus,
    SummaryTier,
    TimeRange,
)
from app.modules.memory.cognitive_fakes import InMemoryContractProvider

BASE = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)


async def test_list_assertions_defaults_to_accepted_and_current(
    provider, ctx_a, make_assertion
):
    current = make_assertion()
    expired = make_assertion(valid_to=BASE + timedelta(days=1))
    proposed = make_assertion(status=AssertionStatus.PROPOSED)
    archived = make_assertion(status=AssertionStatus.ARCHIVED)
    for assertion in (current, expired, proposed, archived):
        provider.add_assertion(ctx_a.user_id, assertion)

    page = await provider.list_assertions(ctx_a)

    assert [item.assertion_id for item in page.items] == [current.assertion_id]
    assert page.total == 1
    assert page.limit == 50
    assert page.offset == 0


async def test_explicit_status_overrides_default_filter(
    provider, ctx_a, make_assertion
):
    proposed = make_assertion(status=AssertionStatus.PROPOSED)
    provider.add_assertion(ctx_a.user_id, proposed)

    page = await provider.list_assertions(
        ctx_a, status=AssertionStatus.PROPOSED
    )

    assert [item.assertion_id for item in page.items] == [proposed.assertion_id]


async def test_valid_at_uses_historical_validity_window(
    provider, ctx_a, make_assertion
):
    old = make_assertion(
        valid_from=BASE,
        valid_to=BASE + timedelta(days=10),
    )
    new = make_assertion(valid_from=BASE + timedelta(days=10))
    provider.add_assertion(ctx_a.user_id, old)
    provider.add_assertion(ctx_a.user_id, new)

    historical = await provider.list_assertions(
        ctx_a, valid_at=BASE + timedelta(days=5)
    )
    current = await provider.list_assertions(ctx_a)
    later = await provider.list_assertions(
        ctx_a, valid_at=BASE + timedelta(days=20)
    )

    assert [item.assertion_id for item in historical.items] == [old.assertion_id]
    assert [item.assertion_id for item in current.items] == [new.assertion_id]
    assert [item.assertion_id for item in later.items] == [new.assertion_id]


async def test_as_of_excludes_assertions_recorded_later(
    provider, ctx_a, make_assertion
):
    known = make_assertion(recorded_at=BASE)
    later = make_assertion(recorded_at=BASE + timedelta(days=1))
    provider.add_assertion(ctx_a.user_id, known)
    provider.add_assertion(ctx_a.user_id, later)

    page = await provider.list_assertions(
        ctx_a, as_of=BASE + timedelta(hours=12)
    )

    assert [item.assertion_id for item in page.items] == [known.assertion_id]


async def test_assertion_filters_by_authority_and_origin(
    provider, ctx_a, make_assertion
):
    from app.modules.memory.cognitive_contracts import AuthorityLevel, OriginType

    official = make_assertion(
        authority_level=AuthorityLevel.OFFICIAL,
        origin_type=OriginType.SYSTEM_OBSERVED,
        predicate="requires",
    )
    inferred = make_assertion(
        authority_level=AuthorityLevel.MODEL_INFERENCE,
        origin_type=OriginType.AI_INFERRED,
        predicate="prefers",
    )
    provider.add_assertion(ctx_a.user_id, official)
    provider.add_assertion(ctx_a.user_id, inferred)

    page = await provider.list_assertions(
        ctx_a,
        authority_min=AuthorityLevel.VERIFIED,
        origin_type=OriginType.SYSTEM_OBSERVED,
        predicate="requires",
    )

    assert [item.assertion_id for item in page.items] == [official.assertion_id]


async def test_cross_user_reads_are_not_found(
    provider, ctx_a, ctx_b, make_assertion, make_link
):
    event_id = uuid4()
    assertion = make_assertion()
    provider.add_assertion(
        ctx_a.user_id,
        assertion,
        evidence=[make_link(event_id=event_id)],
    )

    with pytest.raises(ResourceNotFound) as missing:
        await provider.get_assertion(ctx_b, assertion.assertion_id)
    assert missing.value.code == ASSERTION_NOT_FOUND
    assert missing.value.status_code == 404

    with pytest.raises(ResourceNotFound):
        await provider.get_assertion_evidence(ctx_b, assertion.assertion_id)

    assert (await provider.list_assertions(ctx_b)).items == []
    assert await provider.find_references(ctx_b, event_ids=[event_id]) == []


async def test_get_assertion_evidence_returns_links(
    provider, ctx_a, make_assertion, make_link
):
    event_id = uuid4()
    message_id = uuid4()
    links = [
        make_link(event_id=event_id),
        make_link(
            source_kind=SourceKind.USER_UTTERANCE,
            message_id=message_id,
            session_id="session-1",
            utterance_hash="utterance-hash",
            evidence_role=EvidenceRole.CONTRADICTS,
            quote="我其实更喜欢先做题",
        ),
    ]
    assertion = make_assertion()
    provider.add_assertion(ctx_a.user_id, assertion, evidence=links)

    result = await provider.get_assertion_evidence(ctx_a, assertion.assertion_id)

    assert [link.source_kind for link in result] == [
        SourceKind.ATTEMPT_EVENT,
        SourceKind.USER_UTTERANCE,
    ]
    assert result[1].message_id == message_id
    assert result[1].evidence_role is EvidenceRole.CONTRADICTS

    with pytest.raises(ResourceNotFound):
        await provider.get_assertion_evidence(ctx_a, uuid4())


async def test_unsupported_capability_raises_instead_of_empty_list(
    provider, ctx_a, make_summary
):
    limited = InMemoryContractProvider(
        interfaces={
            MemoryInterface.MR_4: CapabilityStatus.UNSUPPORTED,
            MemoryInterface.MR_5: CapabilityStatus.UNSUPPORTED,
            MemoryInterface.MR_6: CapabilityStatus.UNSUPPORTED,
        }
    )
    limited.add_summary(ctx_a.user_id, make_summary())
    limited.append_change(
        user_id=ctx_a.user_id,
        kind=ChangeKind.SUMMARY_REBUILT,
        target_type="summary",
        target_id=uuid4(),
        effective_at=BASE,
    )

    report = await limited.get(ctx_a)
    assert report.interfaces[MemoryInterface.MR_4] is CapabilityStatus.UNSUPPORTED
    assert report.change_feed_available is False

    with pytest.raises(CapabilityUnsupportedError) as summaries:
        await limited.list_summaries(ctx_a)
    assert summaries.value.code == CAPABILITY_UNSUPPORTED

    with pytest.raises(CapabilityUnsupportedError):
        await limited.get_changes(ctx_a)

    with pytest.raises(CapabilityUnsupportedError):
        await limited.find_references(ctx_a, event_ids=[uuid4()])


async def test_event_cursor_orders_by_recorded_at_then_event_id(
    provider, ctx_a, make_event
):
    early_a = make_event(
        event_id=UUID(int=1), occurred_at=BASE, recorded_at=BASE
    )
    early_b = make_event(
        event_id=UUID(int=2), occurred_at=BASE, recorded_at=BASE
    )
    late = make_event(
        event_id=UUID(int=3),
        occurred_at=BASE + timedelta(hours=1),
        recorded_at=BASE + timedelta(hours=1),
    )
    for event in (late, early_b, early_a):
        provider.add_event(event)

    first = await provider.list_events(ctx_a, limit=2)
    assert [item.event_id for item in first.items] == [
        UUID(int=1),
        UUID(int=2),
    ]
    assert first.next_cursor is not None
    assert first.watermark == BASE + timedelta(hours=1)

    replay = await provider.list_events(
        ctx_a, limit=2, after=first.next_cursor
    )
    assert [item.event_id for item in replay.items] == [UUID(int=3)]
    assert replay.next_cursor is None

    # 同一游标重复读取结果稳定，且不会重复返回已消费事件。
    repeat = await provider.list_events(ctx_a, after=first.next_cursor)
    assert [item.event_id for item in repeat.items] == [UUID(int=3)]


async def test_get_events_deduplicates_and_hides_foreign_events(
    provider, ctx_a, ctx_b, make_event
):
    own = make_event(event_id=UUID(int=11))
    foreign = make_event(event_id=UUID(int=12), user_id=ctx_b.user_id)
    provider.add_event(own)
    provider.add_event(foreign)

    result = await provider.get_events(
        ctx_a, [own.event_id, foreign.event_id, own.event_id]
    )

    assert [item.event_id for item in result] == [own.event_id]
    assert await provider.get_events(ctx_a, [foreign.event_id]) == []


async def test_event_filters_time_range_and_as_of(
    provider, ctx_a, make_event
):
    knowledge_point_id = uuid4()
    matching = make_event(
        knowledge_point_id=knowledge_point_id,
        evidence_type=EvidenceType.E2,
        occurred_at=BASE,
        recorded_at=BASE,
    )
    other = make_event(
        knowledge_point_id=uuid4(),
        evidence_type=EvidenceType.E1,
        occurred_at=BASE + timedelta(days=1),
        recorded_at=BASE + timedelta(days=1),
    )
    provider.add_event(matching)
    provider.add_event(other)

    page = await provider.list_events(
        ctx_a,
        filters=EventFilters(
            knowledge_point_ids=[knowledge_point_id],
            evidence_type=EvidenceType.E2,
        ),
        time_range=TimeRange(
            start=BASE - timedelta(hours=1),
            end=BASE + timedelta(hours=1),
        ),
        as_of=BASE + timedelta(hours=2),
    )

    assert [item.event_id for item in page.items] == [matching.event_id]
    with pytest.raises(InvalidCursor):
        await provider.list_events(ctx_a, after="not-a-cursor")


async def test_change_feed_is_monotonic_immutable_and_paginates(
    provider, ctx_a
):
    records = [
        provider.append_change(
            user_id=ctx_a.user_id,
            kind=ChangeKind.ASSERTION_CREATED,
            target_type="assertion",
            target_id=uuid4(),
            effective_at=BASE + timedelta(minutes=index),
        )
        for index in range(3)
    ]

    assert [record.change_seq for record in records] == [1, 2, 3]

    first = await provider.get_changes(ctx_a, limit=2)
    assert [record.change_seq for record in first.items] == [1, 2]
    assert first.next_cursor is not None
    assert first.feed_watermark == 3

    second = await provider.get_changes(ctx_a, after=first.next_cursor)
    assert [record.change_seq for record in second.items] == [3]
    assert second.next_cursor is None

    with pytest.raises(ValidationError):
        records[0].change_id = uuid4()


async def test_change_feed_user_scope_and_job_override(
    provider, ctx_a, ctx_b, job_ctx
):
    provider.append_change(
        user_id=ctx_a.user_id,
        kind=ChangeKind.EVENT_CORRECTED,
        target_type="event",
        target_id=uuid4(),
        effective_at=BASE,
    )
    provider.append_change(
        user_id=ctx_b.user_id,
        kind=ChangeKind.MESSAGE_DELETED,
        target_type="message",
        target_id=uuid4(),
        effective_at=BASE,
    )

    own = await provider.get_changes(ctx_a)
    assert {record.user_id for record in own.items} == {ctx_a.user_id}

    all_users = await provider.get_changes(job_ctx)
    assert len(all_users.items) == 2

    only_b = await provider.get_changes(job_ctx, user_id=ctx_b.user_id)
    assert {record.user_id for record in only_b.items} == {ctx_b.user_id}


async def test_find_references_by_event_and_message(
    provider, ctx_a, make_assertion, make_link
):
    event_id = uuid4()
    message_id = uuid4()
    by_event = make_assertion()
    by_message = make_assertion()
    provider.add_assertion(
        ctx_a.user_id,
        by_event,
        evidence=[make_link(event_id=event_id)],
    )
    provider.add_assertion(
        ctx_a.user_id,
        by_message,
        evidence=[
            make_link(
                source_kind=SourceKind.USER_UTTERANCE,
                message_id=message_id,
                session_id="s-1",
                utterance_hash="h-1",
            )
        ],
    )

    assert await provider.find_references(ctx_a, event_ids=[event_id]) == [
        by_event.assertion_id
    ]
    assert await provider.find_references(
        ctx_a, message_ids=[message_id]
    ) == [by_message.assertion_id]
    assert await provider.find_references(ctx_a, event_ids=[uuid4()]) == []


async def test_list_summaries_defaults_and_filters(
    provider, ctx_a, ctx_b, make_summary
):
    active_short = make_summary()
    active_mid = make_summary(tier=SummaryTier.MID)
    stale_mid = make_summary(
        tier=SummaryTier.MID, status=SummaryStatus.STALE
    )
    foreign = make_summary(scope="foreign")
    provider.add_summary(ctx_a.user_id, active_short)
    provider.add_summary(ctx_a.user_id, active_mid)
    provider.add_summary(ctx_a.user_id, stale_mid)
    provider.add_summary(ctx_b.user_id, foreign)

    default_page = await provider.list_summaries(ctx_a)
    assert {item.summary_id for item in default_page.items} == {
        active_short.summary_id,
        active_mid.summary_id,
    }

    mid_page = await provider.list_summaries(ctx_a, tier=SummaryTier.MID)
    assert [item.summary_id for item in mid_page.items] == [active_mid.summary_id]

    stale_page = await provider.list_summaries(
        ctx_a, status=SummaryStatus.STALE
    )
    assert [item.summary_id for item in stale_page.items] == [stale_mid.summary_id]
