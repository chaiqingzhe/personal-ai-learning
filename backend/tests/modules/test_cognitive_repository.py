"""台账仓储层测试：幂等、同序列唯一 active、状态机、反查、游标分页、软删正交。

**T 项对应关系（修正后）**：

* T2 幂等 —— ``test_insert_is_idempotent``、``test_same_series_keeps_single_active``
* T3 状态机 —— ``test_status_machine_rejects_illegal_transition``
* T4 隔离 —— ``test_cross_user_invisible``
* T14 软删与清理（**不是 T5**）—— ``test_soft_delete_is_orthogonal_to_status``
* 反查 —— ``test_find_by_events_and_soft_delete_unlinks``（对应 A.6 反查，非 T7 评估）
* 游标分页 —— ``test_cursor_pagination``（基础设施测试，**不冒充 T8 校准覆盖**）

**未覆盖的 T 项（如实登记，见 ``COVERAGE.md``）**：
T5 证据解释策略、T7 评估、T8 校准与覆盖、T9 依赖与版本、T10 可合并性、
T16 故障注入、T19 安全隐私、T20 性能与资源。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import Conflict
from app.modules.cognitive.enums import InferenceStatus, RecomputeState
from app.modules.cognitive.features import EventView, derive_task_features
from app.modules.cognitive.algorithms import task_completion
from app.modules.cognitive.repository import InferenceLedgerRepository

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)


def _ctx(user_id=None) -> RequestContext:
    return RequestContext(
        user_id=user_id or uuid4(),
        space_id=uuid4(),
        role="member",
        request_id="req-1",
        trace_id="trace-1",
    )


def _events(user_id, count: int = 20) -> list[EventView]:
    return [
        EventView(
            event_id=uuid4(),
            question_id=uuid4(),
            knowledge_point_id=uuid4(),
            evidence_type="E1",
            is_correct=(index % 3 != 0),
            hint_level="L0",
            duration_ms=60_000 * (index % 5 + 1),
            is_retest=False,
            created_at=NOW - timedelta(hours=count - index),
        )
        for index in range(count)
    ]


def _record(user_id, subject_id: str = "task-1", events=None):
    events = events if events is not None else _events(user_id)
    features = derive_task_features(
        task_due_at=NOW + timedelta(hours=12),
        task_created_at=NOW - timedelta(days=1),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=0.5,
        as_of=NOW,
    )
    return task_completion.predict(
        user_id=user_id,
        subject_type="task",
        subject_id=subject_id,
        features=features,
        as_of=NOW,
        computed_at=NOW,
    )


@pytest.mark.asyncio
async def test_insert_is_idempotent(db) -> None:
    """T2：同 inference_key 重复提交返回同一 id。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    record = _record(ctx.user_id)

    first, created_first = await repo.insert(ctx, record)
    second, created_second = await repo.insert(ctx, record)

    assert created_first is True
    assert created_second is False
    assert first.inference_id == second.inference_id


@pytest.mark.asyncio
async def test_same_series_keeps_single_active(db) -> None:
    """T2：同 series_key 至多一条 active（新记录把旧的置 superseded）。

    同输入同版本重复计算是幂等的（inference_key 相同），所以要产生「同序列
    不同记录」，必须换版本（这里换 ``model_version``）。这也验证了 A.6 的
    设计意图：版本升级产生新记录，旧记录 ``superseded`` 而非覆盖。
    """

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    events = _events(ctx.user_id)

    base = _record(ctx.user_id, "task-x", events)
    bumped = base.model_copy(
        update={
            "model": base.model.model_copy(update={"model_version": "2.0.0"}),
            "inference_key": "d" * 64,
        }
    )

    first, _ = await repo.insert(ctx, base)
    second, _ = await repo.insert(ctx, bumped)

    assert first.inference_id != second.inference_id
    page = await repo.list(ctx, status_in=(InferenceStatus.ACTIVE,))
    same_series = [item for item in page.items if item.series_key == second.series_key]
    assert len(same_series) == 1
    assert same_series[0].inference_id == second.inference_id


@pytest.mark.asyncio
async def test_cross_user_invisible(db) -> None:
    """T4：跨账号读取表现为「不存在」（fail-closed）。"""

    repo = InferenceLedgerRepository(db)
    owner = _ctx()
    record, _ = await repo.insert(owner, _record(owner.user_id))

    stranger = _ctx()
    assert await repo.get(stranger, record.inference_id) is None
    page = await repo.list(stranger)
    assert page.items == ()
    assert await repo.find_by_events(stranger, [uuid4()]) == ()


@pytest.mark.asyncio
async def test_status_machine_rejects_illegal_transition(db) -> None:
    """T3：revoked / superseded 终态不可回到 active。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    record, _ = await repo.insert(ctx, _record(ctx.user_id))

    revoked = await repo.transition(
        ctx,
        record.inference_id,
        to_status=InferenceStatus.REVOKED,
        reason="user appeal",
        actor_type="user",
    )
    assert revoked.status is InferenceStatus.REVOKED

    with pytest.raises(Conflict):
        await repo.transition(
            ctx,
            record.inference_id,
            to_status=InferenceStatus.ACTIVE,
            reason="should fail",
        )


@pytest.mark.asyncio
async def test_soft_delete_is_orthogonal_to_status(db) -> None:
    """T14：软删不改 status（软删与状态正交），但对一切读取立即不可见。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    record, _ = await repo.insert(ctx, _record(ctx.user_id))

    deleted = await repo.soft_delete(
        ctx, record.inference_id, deleted_by="user", reason="gdpr"
    )
    assert deleted.status is InferenceStatus.ACTIVE
    assert deleted.deleted_at is not None
    assert deleted.deleted_by == "user"

    assert await repo.get(ctx, record.inference_id) is None
    page = await repo.list(ctx)
    assert all(item.inference_id != record.inference_id for item in page.items)


@pytest.mark.asyncio
async def test_find_by_events_and_soft_delete_unlinks(db) -> None:
    """A.6 反查：find_by_events 命中；软删后连接失效。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    events = _events(ctx.user_id)
    record, _ = await repo.insert(ctx, _record(ctx.user_id, events=events))

    event_ids = [item.event_id for item in events[:3]]
    found = await repo.find_by_events(ctx, event_ids)
    assert len(found) == 1
    assert found[0].inference_id == record.inference_id

    await repo.soft_delete(
        ctx, record.inference_id, deleted_by="user", reason="cleanup"
    )
    assert await repo.find_by_events(ctx, event_ids) == ()


@pytest.mark.asyncio
async def test_cursor_pagination(db) -> None:
    """游标分页：不重不漏（基础设施测试）。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    for index in range(3):
        await repo.insert(ctx, _record(ctx.user_id, f"task-{index}"))

    first = await repo.list(ctx, limit=2)
    assert len(first.items) == 2
    assert first.next_cursor is not None

    second = await repo.list(ctx, limit=2, cursor=first.next_cursor)
    assert len(second.items) == 1
    assert second.next_cursor is None

    seen = {item.inference_id for item in first.items} | {
        item.inference_id for item in second.items
    }
    assert len(seen) == 3


@pytest.mark.asyncio
async def test_invalid_cursor_rejected(db) -> None:
    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    with pytest.raises(Conflict):
        await repo.list(ctx, cursor="not-a-cursor")


@pytest.mark.asyncio
async def test_recompute_state_is_independent(db) -> None:
    """重算标记与 status 正交。"""

    repo = InferenceLedgerRepository(db)
    ctx = _ctx()
    record, _ = await repo.insert(ctx, _record(ctx.user_id))

    marked = await repo.set_recompute(
        ctx,
        record.inference_id,
        state=RecomputeState.REQUESTED,
        reason="version bump",
    )
    assert marked.recompute_state is RecomputeState.REQUESTED
    assert marked.status is InferenceStatus.ACTIVE
