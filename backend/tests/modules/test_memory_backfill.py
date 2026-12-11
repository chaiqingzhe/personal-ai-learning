"""``memory`` 证据写入 + 历史事实回填测试（``scripts.backfill_memory_assertions``）。

覆盖：

1. ``create_fact`` 按 ``source_event_ids`` 逐个写 ``memory_evidence``，幂等 create
   不新增证据行；
2. 回填脚本 dry-run 只统计、实跑写入镜像 + 证据、再跑幂等（``skipped``）；
3. 已有镜像但缺证据的旧行（阶段 2 第二批之前）由第二遍扫描补齐；
4. 回填镜像与 service 新建路径共用同一映射（同内容得到同一 ``subject_key``）。

证据事件按 ``attempts.models.AttemptEvent`` 直接种子（本模块只读，不写
``attempt_events``），与 ``test_memory_service_v2.py`` 同一手法。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from app.kernel.contracts.context import RequestContext
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryEvidence,
    UserMemoryFact,
)
from app.modules.memory.service import (
    SqlMemoryService,
    _content_hash,
    _evidence_hash,
    build_legacy_assertion,
)
from scripts.backfill_memory_assertions import backfill, main


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class BackfillEnv:
    user_id: UUID
    space_id: UUID
    event_a: UUID
    event_b: UUID
    ctx: RequestContext


@pytest.fixture
def env(app) -> BackfillEnv:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.attempts.models import AttemptEvent

    user_id, space_id = uuid4(), uuid4()
    now = datetime.now(UTC)

    def _event(created_at: datetime, evidence_type: str = "E1") -> AttemptEvent:
        return AttemptEvent(
            attempt_id=uuid4(),
            space_id=space_id,
            user_id=user_id,
            question_id=uuid4(),
            question_version=1,
            evidence_type=evidence_type,
            hint_level_used="L0",
            is_correct=True,
            evidence_weight=1.0,
            client_attempt_id=uuid4(),
            knowledge_point_id=uuid4(),
            created_at=created_at,
        )

    event_a = _event(now - timedelta(minutes=5))
    event_b = _event(now - timedelta(minutes=4), evidence_type="E2")

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all([event_a, event_b])

    _run(_seed())
    return BackfillEnv(
        user_id=user_id,
        space_id=space_id,
        event_a=event_a.attempt_id,
        event_b=event_b.attempt_id,
        ctx=RequestContext(
            user_id=user_id,
            space_id=space_id,
            role="student",
            request_id="backfill-user",
            trace_id="backfill-user",
        ),
    )


def _create(
    app,  # noqa: ANN001
    ctx: RequestContext,
    *,
    content: str,
    evidence: list[UUID],
    fact_type: str = "preference",
) -> tuple[UserMemoryFact, bool]:
    return _run(
        SqlMemoryService(app.state.db).create_fact(
            ctx,
            fact_type=fact_type,
            content=content,
            confidence=0.8,
            source_event_ids=evidence,
        )
    )


def _legacy_fact(
    env: BackfillEnv,
    *,
    content: str,
    evidence: list[UUID],
    fact_type: str = "preference",
    status: str = "active",
) -> UserMemoryFact:
    ids = [str(item) for item in evidence]
    return UserMemoryFact(
        user_id=env.user_id,
        space_id=env.space_id,
        fact_type=fact_type,
        content=content,
        source_event_ids=ids,
        content_hash=_content_hash(content),
        evidence_hash=_evidence_hash(ids),
        confidence=0.8,
        status=status,
    )


def _seed_legacy(app, facts: list[UserMemoryFact]) -> None:  # noqa: ANN001
    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(facts)

    _run(_seed())


def _count(app, model) -> int:  # noqa: ANN001
    async def _query() -> int:
        async with app.state.db.session() as session:
            return int(
                (
                    await session.execute(
                        select(func.count()).select_from(model)
                    )
                ).scalar_one()
            )

    return _run(_query())


def _load_evidence(app, assertion_id: UUID) -> list[MemoryEvidence]:  # noqa: ANN001
    async def _query() -> list[MemoryEvidence]:
        async with app.state.db.session() as session:
            return list(
                (
                    await session.execute(
                        select(MemoryEvidence)
                        .where(MemoryEvidence.assertion_id == assertion_id)
                        .order_by(MemoryEvidence.position.asc())
                    )
                )
                .scalars()
                .all()
            )

    return _run(_query())


def _load_assertion(app, legacy_fact_id: UUID) -> MemoryAssertion:  # noqa: ANN001
    async def _query() -> MemoryAssertion:
        async with app.state.db.session() as session:
            row = (
                await session.execute(
                    select(MemoryAssertion).where(
                        MemoryAssertion.legacy_fact_id == legacy_fact_id
                    )
                )
            ).scalar_one_or_none()
            assert row is not None
            return row

    return _run(_query())


# ------------------------------------------- 1. create 写证据 + 幂等不重复
def test_create_fact_writes_evidence_per_source_event(env: BackfillEnv, app) -> None:  # noqa: ANN001
    fact, created = _create(
        app,
        env.ctx,
        content="证据写入断言",
        evidence=[env.event_a, env.event_b],
    )
    assert created is True

    rows = _load_evidence(app, fact.id)
    assert len(rows) == 2
    assert {row.event_id for row in rows} == {env.event_a, env.event_b}
    assert [row.position for row in rows] == [0, 1]
    for row in rows:
        assert row.assertion_id == fact.id
        assert row.user_id == env.user_id
        assert row.source_kind == "attempt_event"
        assert row.evidence_role == "supports"
        assert row.status == "valid"

    again, created_again = _create(
        app,
        env.ctx,
        content="证据写入断言",
        evidence=[env.event_a, env.event_b],
    )
    assert created_again is False
    assert again.id == fact.id
    assert len(_load_evidence(app, fact.id)) == 2


# ---------------------------------- 2. 回填 dry-run / 实跑 / 再跑幂等
def test_backfill_dry_run_then_insert_then_idempotent(
    env: BackfillEnv, app, settings, capsys: pytest.CaptureFixture[str]
) -> None:  # noqa: ANN001
    facts = [
        _legacy_fact(
            env, content="历史断言一", evidence=[env.event_a, env.event_b]
        ),
        _legacy_fact(env, content="历史断言二", evidence=[env.event_a]),
        _legacy_fact(env, content="历史断言三", evidence=[env.event_b]),
    ]
    _seed_legacy(app, facts)

    # dry-run：只统计，不写库（也验证 CLI 入口可正常跑完）。
    stats = _run(backfill(app.state.db, dry_run=True))
    assert (stats.scanned, stats.inserted, stats.skipped, stats.failed) == (3, 3, 0, 0)
    assert stats.evidence_inserted == 4
    assert _count(app, MemoryAssertion) == 0
    assert _count(app, MemoryEvidence) == 0

    assert main(["--database-url", settings.database_url, "--dry-run"]) == 0
    assert "scanned=3 inserted=3 skipped=0 failed=0" in capsys.readouterr().out
    assert _count(app, MemoryAssertion) == 0
    assert _count(app, MemoryEvidence) == 0

    # 实跑：3 个镜像 + 逐 event 证据（2 + 1 + 1）。
    stats = _run(backfill(app.state.db, dry_run=False))
    assert (stats.scanned, stats.inserted, stats.skipped, stats.failed) == (3, 3, 0, 0)
    assert stats.evidence_inserted == 4
    assert _count(app, MemoryAssertion) == 3
    assert _count(app, MemoryEvidence) == 4

    multi = _load_assertion(app, facts[0].id)
    assert multi.id == facts[0].id
    assert {row.event_id for row in _load_evidence(app, multi.id)} == {
        env.event_a,
        env.event_b,
    }

    # 再跑：全部 skipped，行数不变。
    stats = _run(backfill(app.state.db, dry_run=False))
    assert (stats.scanned, stats.inserted, stats.skipped, stats.failed) == (3, 0, 3, 0)
    assert stats.evidence_inserted == 0
    assert _count(app, MemoryAssertion) == 3
    assert _count(app, MemoryEvidence) == 4


# ------------------------- 3. 已有镜像但无证据（旧 service 只写镜像）→ 补证据
def test_backfill_repairs_missing_evidence_for_existing_mirror(
    env: BackfillEnv, app
) -> None:  # noqa: ANN001
    legacy = _legacy_fact(
        env, content="仅有镜像断言", evidence=[env.event_a, env.event_b]
    )
    legacy.id = uuid4()
    _seed_legacy(app, [legacy])

    async def _seed_mirror_only() -> None:
        async with app.state.db.session() as session:
            fact = await session.get(UserMemoryFact, legacy.id)
            assert fact is not None
            session.add(build_legacy_assertion(fact))

    _run(_seed_mirror_only())
    assert _count(app, MemoryAssertion) == 1
    assert _count(app, MemoryEvidence) == 0

    dry = _run(backfill(app.state.db, dry_run=True))
    assert (dry.scanned, dry.inserted, dry.skipped, dry.failed) == (1, 0, 1, 0)
    assert dry.evidence_backfilled == 2
    assert _count(app, MemoryEvidence) == 0

    stats = _run(backfill(app.state.db, dry_run=False))
    assert stats.evidence_backfilled == 2
    assert _count(app, MemoryEvidence) == 2
    assert {row.event_id for row in _load_evidence(app, legacy.id)} == {
        env.event_a,
        env.event_b,
    }

    again = _run(backfill(app.state.db, dry_run=False))
    assert again.evidence_backfilled == 0
    assert _count(app, MemoryEvidence) == 2


# ------------------------- 4. 回填镜像与 service 新建路径映射一致
def test_backfill_mirror_matches_service_create_mapping(env: BackfillEnv, app) -> None:  # noqa: ANN001
    created, is_new = _create(
        app,
        env.ctx,
        content="同内容断言",
        evidence=[env.event_a],
    )
    assert is_new is True
    service_mirror = _load_assertion(app, created.id)

    # 归档状态才能与已存在的 active 事实同槽位共存（部分唯一索引只覆盖 active）。
    legacy = _legacy_fact(
        env,
        content="同内容断言",
        evidence=[env.event_a],
        status="archived",
    )
    _seed_legacy(app, [legacy])

    stats = _run(backfill(app.state.db, dry_run=False))
    assert (stats.scanned, stats.inserted, stats.skipped, stats.failed) == (2, 1, 1, 0)

    backfilled = _load_assertion(app, legacy.id)
    assert backfilled.id == legacy.id
    assert backfilled.legacy_fact_id == legacy.id
    # 同一内容 + 同一证据经两条路径必须得到同一 I3 主体键。
    assert backfilled.subject_key == service_mirror.subject_key
    assert legacy.content_hash == created.content_hash == _content_hash("同内容断言")
    assert backfilled.content == service_mirror.content == "同内容断言"
    assert backfilled.predicate == service_mirror.predicate
    assert backfilled.assertion_type == service_mirror.assertion_type
    assert backfilled.origin_type == service_mirror.origin_type
    assert backfilled.authority_level == service_mirror.authority_level
    assert backfilled.status == "archived"
    assert {row.event_id for row in _load_evidence(app, backfilled.id)} == {
        env.event_a
    }
