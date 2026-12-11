"""MR-1 事件读取门面测试（账号级 / 游标 / pp-v1 投影 / 派生 payload_hash）。

只驱动真实 SQLite 与 ``SqlEvidenceEventReader``，不调用 HTTP 路由（路由注册由
主 Agent 完成）。事件按 ``attempts.models.AttemptEvent`` 直接种子。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from app.modules.memory.cognitive_contracts import (
    ContractContext,
    EventFilters,
    InvalidCursor,
    PayloadProvenance,
    encode_event_cursor,
)
from app.modules.memory.events import PROJECTION_VERSION, SqlEvidenceEventReader

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)

#: CP-001 ``pp-v1`` 的完整键集合（白名单外的键必须不出现）。
EXPECTED_PROJECTION_KEYS = {
    "duration_ms",
    "hint_level_used",
    "viewed_solution_before_answer",
    "is_retest",
    "parent_attempt_id",
    "question_version",
    "stage_tag",
    "knowledge_point_ids",
    "corrects_event_id",
    "occurred_at",
    "step_records.expected_duration_ms",
    "step_records.task_id",
    "step_records.tutor_session_id",
    "step_records.variant_type",
    "step_records.is_variant",
    "step_records.objective",
    "step_records.auto_graded",
}


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class EventsEnv:
    user_id: UUID
    other_id: UUID
    space_a: UUID
    space_b: UUID
    kp1: UUID
    kp2: UUID
    event_min: UUID
    event_full: UUID
    event_other: UUID
    reader: SqlEvidenceEventReader


@pytest.fixture
def env(app) -> EventsEnv:  # noqa: ANN001
    from app.modules.attempts.models import AttemptEvent

    user_id, other_id = uuid4(), uuid4()
    space_a, space_b = uuid4(), uuid4()
    kp1, kp2 = uuid4(), uuid4()

    def _event(
        owner: UUID,
        space: UUID,
        *,
        created_at: datetime,
        knowledge_point_ids: list[str] | None = None,
        duration_ms: int | None = None,
        step_records: dict[str, object] | None = None,
        is_correct: bool = True,
    ) -> AttemptEvent:
        return AttemptEvent(
            attempt_id=uuid4(),
            space_id=space,
            user_id=owner,
            question_id=uuid4(),
            question_version=1,
            evidence_type="E1",
            hint_level_used="L0",
            is_correct=is_correct,
            evidence_weight=1.0,
            client_attempt_id=uuid4(),
            knowledge_point_id=kp1,
            knowledge_point_ids=knowledge_point_ids,
            duration_ms=duration_ms,
            step_records=step_records,
            error_type="calc_slip",
            created_at=created_at,
        )

    events = [
        # 最小事件：多列 NULL，用于验证 ``absent`` 与 ``fallback``。
        _event(
            user_id,
            space_a,
            created_at=NOW - timedelta(hours=2),
            is_correct=False,
        ),
        # 完整事件：另一个 space（账号级读取必须能看到）。
        _event(
            user_id,
            space_b,
            created_at=NOW - timedelta(hours=1),
            knowledge_point_ids=[str(kp1), str(kp2)],
            duration_ms=4200,
            step_records={
                "expected_duration_ms": 9000,
                "task_id": "task-1",
                "is_variant": True,
                "objective": True,
                "unknown_key": "must-not-leak",
            },
        ),
        # 其他账号的事件：任何入口都不得返回。
        _event(other_id, space_a, created_at=NOW - timedelta(minutes=30)),
    ]

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(events)

    _run(_seed())
    return EventsEnv(
        user_id=user_id,
        other_id=other_id,
        space_a=space_a,
        space_b=space_b,
        kp1=kp1,
        kp2=kp2,
        event_min=events[0].attempt_id,
        event_full=events[1].attempt_id,
        event_other=events[2].attempt_id,
        reader=SqlEvidenceEventReader(app.state.db),
    )


def _ctx(env: EventsEnv, user_id: UUID | None = None, space_id: UUID | None = None):  # noqa: ANN202
    return ContractContext(
        user_id=user_id or env.user_id,
        request_id="events-test",
        space_id=space_id or env.space_a,
    )


# ------------------------------------------------------------- 账号级可见性
def test_list_events_is_account_scoped_across_spaces(env: EventsEnv) -> None:
    page = _run(env.reader.list_events(_ctx(env)))
    assert {item.event_id for item in page.items} == {env.event_min, env.event_full}
    # 同一账号在另一个 space 读，结果一致（space 不是权限边界）。
    other_space = _run(env.reader.list_events(_ctx(env, space_id=env.space_b)))
    assert {item.event_id for item in other_space.items} == {
        env.event_min,
        env.event_full,
    }


def test_space_id_is_only_an_optional_filter(env: EventsEnv) -> None:
    page = _run(
        env.reader.list_events(
            _ctx(env),
            filters=EventFilters(space_id=env.space_b),
        )
    )
    assert [item.event_id for item in page.items] == [env.event_full]
    assert page.items[0].space_id == env.space_b


def test_other_users_events_are_invisible(env: EventsEnv) -> None:
    mine = _run(env.reader.list_events(_ctx(env)))
    assert env.event_other not in {item.event_id for item in mine.items}

    theirs = _run(env.reader.list_events(_ctx(env, user_id=env.other_id)))
    assert [item.event_id for item in theirs.items] == [env.event_other]

    assert _run(env.reader.get_events(_ctx(env), [env.event_other])) == []
    assert [
        item.event_id
        for item in _run(
            env.reader.get_events(_ctx(env), [env.event_min, env.event_other])
        )
    ] == [env.event_min]


def test_cursor_pagination_is_stable_and_replayable(env: EventsEnv) -> None:
    first = _run(env.reader.list_events(_ctx(env), limit=1))
    assert [item.event_id for item in first.items] == [env.event_min]
    assert first.next_cursor is not None

    second = _run(env.reader.list_events(_ctx(env), after=first.next_cursor, limit=1))
    assert [item.event_id for item in second.items] == [env.event_full]
    assert second.next_cursor is None

    replay = _run(env.reader.list_events(_ctx(env), after=first.next_cursor, limit=1))
    assert [item.event_id for item in replay.items] == [env.event_full]

    tail_cursor = encode_event_cursor(NOW - timedelta(hours=1), env.event_full)
    tail = _run(env.reader.list_events(_ctx(env), after=tail_cursor, limit=1))
    assert tail.items == []


def test_invalid_cursor_raises_invalid_cursor(env: EventsEnv) -> None:
    with pytest.raises(InvalidCursor) as excinfo:
        _run(env.reader.list_events(_ctx(env), after="mce1.!!!not-base64"))
    assert excinfo.value.code == "invalid_cursor"


def test_occurred_at_is_created_at_fallback(env: EventsEnv) -> None:
    view = _run(env.reader.get_events(_ctx(env), [env.event_min]))[0]
    expected = NOW - timedelta(hours=2)
    assert view.occurred_at == expected
    assert view.recorded_at == expected
    occurred = view.payload_projection["occurred_at"]
    assert occurred.provenance is PayloadProvenance.FALLBACK
    assert occurred.value == expected


# ------------------------------------------------------------- pp-v1 投影
def test_projection_whitelist_and_absent_fields(env: EventsEnv) -> None:
    minimal = _run(env.reader.get_events(_ctx(env), [env.event_min]))[0]
    projection = minimal.payload_projection
    assert set(projection) == EXPECTED_PROJECTION_KEYS

    # 缺失字段标 absent，且不得以 0/False 冒充。
    assert projection["duration_ms"].provenance is PayloadProvenance.ABSENT
    assert projection["duration_ms"].value is None
    assert projection["stage_tag"].provenance is PayloadProvenance.ABSENT
    assert (
        projection["step_records.task_id"].provenance is PayloadProvenance.ABSENT
    )
    # 顶层 is_correct=False 与 absent 可区分。
    assert minimal.is_correct is False

    # knowledge_point_ids 从单考点回退。
    assert projection["knowledge_point_ids"].provenance is PayloadProvenance.FALLBACK
    assert projection["knowledge_point_ids"].value == [env.kp1]

    # 白名单外的列/键完全不出现（不是 absent）。
    for forbidden in ("user_id", "error_type", "client_attempt_id", "hint_detail"):
        assert forbidden not in projection
    assert "step_records.unknown_key" not in projection

    full = _run(env.reader.get_events(_ctx(env), [env.event_full]))[0]
    full_projection = full.payload_projection
    assert full_projection["duration_ms"].provenance is PayloadProvenance.PARSED
    assert full_projection["duration_ms"].value == 4200
    assert full_projection["knowledge_point_ids"].provenance is (
        PayloadProvenance.PARSED
    )
    assert full_projection["knowledge_point_ids"].value == [env.kp1, env.kp2]
    assert (
        full_projection["step_records.expected_duration_ms"].value == 9000
    )
    assert full_projection["step_records.task_id"].value == "task-1"
    assert full_projection["step_records.is_variant"].value is True
    assert full_projection["step_records.objective"].value is True
    assert (
        full_projection["step_records.tutor_session_id"].provenance
        is PayloadProvenance.ABSENT
    )


def test_payload_hash_is_stable_and_derived(env: EventsEnv) -> None:
    first = _run(env.reader.get_events(_ctx(env), [env.event_full]))[0]
    second = _run(env.reader.get_events(_ctx(env), [env.event_full]))[0]
    assert first.payload_hash == second.payload_hash
    assert first.payload_hash.startswith("sha256:")
    assert len(first.payload_hash) == len("sha256:") + 64

    minimal = _run(env.reader.get_events(_ctx(env), [env.event_min]))[0]
    assert minimal.payload_hash != first.payload_hash
    assert PROJECTION_VERSION == "pp-v1"
