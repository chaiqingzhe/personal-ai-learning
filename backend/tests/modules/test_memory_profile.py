"""总记忆聚合 ``GET /profile`` 的读模型（阶段 5B，纯 SQL）。

覆盖：按学科分组、``unscoped``、``window_days``、``top_per_subject``、空账号、
与 ``GET /assertions`` 的计数一致性、active/stale 摘要。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from app.kernel.contracts.context import RequestContext
from app.modules.memory.models import MemoryAssertion, MemorySummary
from app.modules.memory.profile import MemoryProfileService
from app.modules.memory.read_service import MemoryAssertionReader


def _ctx(user_id: UUID) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=uuid4(),
        role="student",
        request_id="profile-test",
        trace_id="profile-test",
    )


async def _add(
    db,
    user_id: UUID,
    *,
    subject: str | None,
    fact_type: str,
    predicate: str,
    content: str,
    status: str = "accepted",
    valid_to: datetime | None = None,
    deleted_at: datetime | None = None,
    recorded_at: datetime | None = None,
    updated_at: datetime | None = None,
) -> UUID:
    row = MemoryAssertion(
        user_id=user_id,
        assertion_type="preference" if fact_type == "preference" else "fact",
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="subject" if subject else "user",
        subject_id=subject or str(user_id),
        academic_subject=subject,
        subject_key=f"subject:{subject}" if subject else f"user:{user_id}",
        predicate=predicate,
        object_value=content,
        object_type="text",
        content=content,
        fact_type=fact_type,
        confidence=0.6,
        status=status,
        version=1,
        created_by="user",
        valid_to=valid_to,
        deleted_at=deleted_at,
        deleted_by="user" if deleted_at else None,
        delete_reason="user_request" if deleted_at else None,
    )
    if recorded_at is not None:
        row.recorded_at = recorded_at
    if updated_at is not None:
        row.updated_at = updated_at
    async with db.session() as session:
        session.add(row)
    return row.id


async def test_profile_groups_and_top_n(db) -> None:
    user_id, other_id = uuid4(), uuid4()
    await _add(
        db, user_id, subject="数学", fact_type="preference",
        predicate="preferred_example_order", content="数学偏好",
    )
    await _add(
        db, user_id, subject="数学", fact_type="difficulty",
        predicate="difficulty_in", content="函数容易混淆",
    )
    await _add(
        db, user_id, subject="物理", fact_type="goal",
        predicate="aims_for", content="想弄懂受力分析",
    )
    await _add(
        db, user_id, subject=None, fact_type="preference",
        predicate="prefers", content="账号级偏好",
    )
    await _add(
        db, user_id, subject=None, fact_type="goal",
        predicate="aims_for", content="账号级目标",
    )
    # 以下都不应计入
    await _add(
        db, user_id, subject="数学", fact_type="goal", predicate="aims_for",
        content="归档", status="archived",
    )
    await _add(
        db, user_id, subject="数学", fact_type="habit", predicate="has_habit",
        content="过期", valid_to=datetime.now(UTC),
    )
    await _add(
        db, user_id, subject="数学", fact_type="style", predicate="learning_style",
        content="已软删", deleted_at=datetime.now(UTC),
    )
    await _add(
        db, other_id, subject="数学", fact_type="goal", predicate="aims_for",
        content="他人",
    )

    profile = await MemoryProfileService(db).profile(
        _ctx(user_id), window_days=0, top_per_subject=1
    )

    assert profile.totals.assertion_count == 5
    assert profile.totals.subject_count == 2
    by_subject = {group.academic_subject: group for group in profile.subjects}
    math = by_subject["数学"]
    assert math.assertion_count == 2
    assert math.by_fact_type == {"preference": 1, "difficulty": 1}
    assert len(math.top) == 1
    assert by_subject["物理"].assertion_count == 1

    assert profile.unscoped.assertion_count == 2
    assert profile.unscoped.by_fact_type == {"preference": 1, "goal": 1}
    assert profile.unscoped.top == []
    assert profile.summary is None
    assert profile.summary_stale is False


async def test_profile_window_days(db) -> None:
    user_id = uuid4()
    now = datetime.now(UTC)
    await _add(
        db, user_id, subject="数学", fact_type="preference", predicate="prefers",
        content="最近", recorded_at=now - timedelta(days=1),
    )
    await _add(
        db, user_id, subject="数学", fact_type="goal", predicate="aims_for",
        content="很久以前", recorded_at=now - timedelta(days=400),
    )

    default_window = await MemoryProfileService(db).profile(
        _ctx(user_id), window_days=30
    )
    assert default_window.totals.assertion_count == 1

    unlimited = await MemoryProfileService(db).profile(
        _ctx(user_id), window_days=0
    )
    assert unlimited.totals.assertion_count == 2


async def test_profile_matches_assertions_reader_count(db) -> None:
    user_id = uuid4()
    await _add(
        db, user_id, subject="数学", fact_type="preference", predicate="prefers",
        content="偏好",
    )
    await _add(
        db, user_id, subject=None, fact_type="goal", predicate="aims_for",
        content="目标",
    )
    await _add(
        db, user_id, subject="数学", fact_type="goal", predicate="aims_for",
        content="归档", status="archived",
    )

    ctx = _ctx(user_id)
    _, total = await MemoryAssertionReader(db).list_assertions(ctx, limit=500)
    profile = await MemoryProfileService(db).profile(ctx, window_days=0)

    assert profile.totals.assertion_count == total == 2


async def test_profile_empty_account(db) -> None:
    user_id = uuid4()

    profile = await MemoryProfileService(db).profile(_ctx(user_id))

    assert profile.totals.assertion_count == 0
    assert profile.totals.subject_count == 0
    assert profile.subjects == []
    assert profile.unscoped.assertion_count == 0
    assert profile.unscoped.by_fact_type == {}
    assert profile.summary is None
    assert profile.summary_stale is False


async def test_profile_exposes_active_and_stale_summary(db) -> None:
    user_id = uuid4()
    scope_key = f"user:{user_id}"
    async with db.session() as session:
        session.add(
            MemorySummary(
                user_id=user_id,
                tier="long",
                scope_type="user",
                scope_key=scope_key,
                content="当前摘要",
                generator_version="memory-summary/v1+rule",
                status="active",
            )
        )
        session.add(
            MemorySummary(
                user_id=user_id,
                tier="long",
                scope_type="user",
                scope_key=scope_key,
                content="旧摘要",
                generator_version="memory-summary/v1+rule",
                status="stale",
            )
        )

    profile = await MemoryProfileService(db).profile(_ctx(user_id))

    assert profile.summary is not None
    assert profile.summary.content == "当前摘要"
    assert profile.summary_stale is True
