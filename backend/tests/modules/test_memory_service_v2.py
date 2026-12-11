"""``memory`` 阶段 2 服务层测试（R1 契约 / R4 幂等 / R5 DDL / 修订与变更流）。

覆盖任务书 E 的 6 项：

1. 20 个并发 ``create_fact`` 只落 1 行（部分唯一索引兜底）；
2. 重复提交不新增 revision / change_feed；
3. create / archive 各写 1 条 revision + 1 条 change_feed，``change_seq`` 严格递增；
4. ``source_event_ids=[]`` 被 DDL（SQLite CHECK）拒绝；
5. 跨账号读 / 改仍是 404（不泄露资源存在性）；
6. 契约签名与返回类型一致（``isinstance`` + 经契约类型 ``await`` 返回 tuple）。

证据事件按 ``attempts.models.AttemptEvent`` 直接种子（本模块只读），身份按
``test_questions.py`` / ``test_memory.py`` 的方式种 identity 表。
"""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import NotFound
from app.modules.memory.contracts import MemoryFactView, MemoryService
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryRevision,
    UserMemoryFact,
)
from app.modules.memory.service import SqlMemoryService


def _run(coro):  # noqa: ANN001
    return asyncio.run(coro)


@dataclass(slots=True)
class MemoryEnv:
    user: RequestContext
    other: RequestContext
    user_id: UUID
    other_id: UUID
    space_id: UUID
    event_a: UUID
    event_b: UUID


@pytest.fixture
def env(app, client: TestClient) -> MemoryEnv:  # noqa: ANN001
    pytest.importorskip("app.modules.identity.contracts")
    from app.modules.attempts.models import AttemptEvent
    from app.modules.identity.models import Space, SpaceMembership, User

    user_id, other_id = uuid4(), uuid4()
    space_id = uuid4()
    joined = datetime.now(UTC)
    stage = next(iter(app.state.config.get(None, "stage_profiles")), "middle")

    def _event(owner: UUID, created_at: datetime) -> AttemptEvent:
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
            knowledge_point_id=uuid4(),
            created_at=created_at,
        )

    now = datetime.now(UTC)
    event_a = _event(user_id, now - timedelta(minutes=5))
    event_b = _event(other_id, now - timedelta(minutes=4))

    async def _seed() -> None:
        async with app.state.db.session() as session:
            session.add_all(
                [
                    User(
                        id=user_id,
                        email=f"{user_id}@memory-v2.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    User(
                        id=other_id,
                        email=f"{other_id}@memory-v2.test",
                        password_hash="x",
                        is_active=True,
                    ),
                    Space(
                        id=space_id,
                        name="记忆服务层空间",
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
                    event_a,
                    event_b,
                ]
            )

    _run(_seed())
    return MemoryEnv(
        user=RequestContext(
            user_id=user_id,
            space_id=space_id,
            role="student",
            request_id="v2-user",
            trace_id="v2-user",
        ),
        other=RequestContext(
            user_id=other_id,
            space_id=space_id,
            role="student",
            request_id="v2-other",
            trace_id="v2-other",
        ),
        user_id=user_id,
        other_id=other_id,
        space_id=space_id,
        event_a=event_a.attempt_id,
        event_b=event_b.attempt_id,
    )


def _service(app) -> SqlMemoryService:  # noqa: ANN001
    return SqlMemoryService(app.state.db)


def _create(app, ctx: RequestContext, *, evidence: list[UUID], content: str = "并发断言"):  # noqa: ANN001
    return _run(
        _service(app).create_fact(
            ctx,
            fact_type="preference",
            content=content,
            confidence=0.8,
            source_event_ids=evidence,
        )
    )


async def _count(app, model) -> int:  # noqa: ANN001
    async with app.state.db.session() as session:
        return int(
            (await session.execute(select(func.count()).select_from(model))).scalar_one()
        )


# ------------------------------------------------------- ① 并发幂等（R4）
def test_concurrent_create_creates_exactly_one_row(env: MemoryEnv, app) -> None:  # noqa: ANN001
    service = _service(app)

    async def _fan_out() -> list[tuple[UserMemoryFact, bool]]:
        return await asyncio.gather(
            *[
                service.create_fact(
                    env.user,
                    fact_type="preference",
                    content="并发断言",
                    confidence=0.8,
                    source_event_ids=[env.event_a],
                )
                for _ in range(20)
            ]
        )

    results = _run(_fan_out())
    assert sum(1 for _, created in results if created) == 1
    assert len({fact.id for fact, _ in results}) == 1
    assert _run(_count(app, UserMemoryFact)) == 1
    # 只有胜出的那一次写了修订与变更。
    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1
    assert _run(_count(app, MemoryAssertion)) == 1


# --------------------------------------------- ② 重复提交不重复写审计
def test_duplicate_submit_writes_no_second_revision_or_change(
    env: MemoryEnv, app
) -> None:  # noqa: ANN001
    first, created = _create(app, env.user, evidence=[env.event_a])
    assert created is True
    second, created_again = _create(app, env.user, evidence=[env.event_a])
    assert created_again is False
    assert second.id == first.id

    assert _run(_count(app, UserMemoryFact)) == 1
    assert _run(_count(app, MemoryRevision)) == 1
    assert _run(_count(app, MemoryChangeFeed)) == 1


# ------------------------------------- ③ create/archive 修订与变更流
def test_create_and_archive_append_revision_and_change(env: MemoryEnv, app) -> None:  # noqa: ANN001
    service = _service(app)
    fact, created = _create(app, env.user, evidence=[env.event_a])
    assert created is True

    async def _fetch() -> tuple[list[MemoryRevision], list[MemoryChangeFeed]]:
        async with app.state.db.session() as session:
            revisions = (
                await session.execute(
                    select(MemoryRevision)
                    .where(MemoryRevision.assertion_id == fact.id)
                    .order_by(MemoryRevision.revision_no.asc())
                )
            ).scalars().all()
            changes = (
                await session.execute(
                    select(MemoryChangeFeed).order_by(
                        MemoryChangeFeed.change_seq.asc()
                    )
                )
            ).scalars().all()
            return list(revisions), list(changes)

    revisions, changes = _run(_fetch())
    assert len(revisions) == 1
    assert revisions[0].change_type == "create"
    assert revisions[0].actor_type == "user"
    assert revisions[0].snapshot["before"] is None
    assert revisions[0].snapshot["after"]["status"] == "accepted"
    assert len(changes) == 1
    assert changes[0].kind == "assertion_created"
    create_seq = changes[0].change_seq

    archived = _run(service.archive_fact(env.user, fact.id))
    assert archived.status == "archived"

    revisions, changes = _run(_fetch())
    assert [row.change_type for row in revisions] == ["create", "archive"]
    assert revisions[1].snapshot["before"]["status"] == "accepted"
    assert revisions[1].snapshot["after"]["status"] == "archived"
    assert [row.kind for row in changes] == [
        "assertion_created",
        "assertion_archived",
    ]
    assert changes[1].change_seq > create_seq

    # 重复归档：幂等，不新增修订与变更。
    _run(service.archive_fact(env.user, fact.id))
    assert _run(_count(app, MemoryRevision)) == 2
    assert _run(_count(app, MemoryChangeFeed)) == 2


# ----------------------------------------------- ④ 空证据被 DDL 拒绝
def test_empty_source_event_ids_rejected_by_ddl(app) -> None:  # noqa: ANN001
    async def _insert() -> None:
        async with app.state.db.session() as session:
            session.add(
                UserMemoryFact(
                    user_id=uuid4(),
                    fact_type="other",
                    content="空证据断言",
                    source_event_ids=[],
                    content_hash="deadbeef",
                    evidence_hash="deadbeef",
                    confidence=0.5,
                    status="active",
                )
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        _run(_insert())


# ------------------------------------------------- ⑤ 跨账号读 / 改 404
def test_cross_account_read_and_write_are_not_found(env: MemoryEnv, app) -> None:  # noqa: ANN001
    service = _service(app)
    fact, _ = _create(app, env.user, evidence=[env.event_a])

    rows, total = _run(service.list_facts(env.other))
    assert rows == []
    assert total == 0

    with pytest.raises(NotFound):
        _run(service.archive_fact(env.other, fact.id))
    with pytest.raises(NotFound):
        _run(service.get_sources(env.other, fact.id))


# --------------------------------------------- ⑥ 契约签名与返回类型
def test_contract_list_facts_signature_and_tuple_return(env: MemoryEnv, app, client) -> None:  # noqa: ANN001
    _create(app, env.user, evidence=[env.event_a])

    service = app.state.services.get(MemoryService, requester="test")
    assert isinstance(service, MemoryService)

    # 抽象契约与实现逐字同签名（R1：不许两套行为/两个返回类型）。
    assert inspect.signature(SqlMemoryService.list_facts) == inspect.signature(
        MemoryService.list_facts
    )

    # 经契约类型直接 await：返回 ``(list[MemoryFactView], int)``。
    rows, total = _run(service.list_facts(env.user))
    assert isinstance(rows, list)
    assert isinstance(total, int)
    assert total == 1
    assert isinstance(rows[0], MemoryFactView)

    # 只读投影（旧调用面）是同一查询的别名：字段口径仍是 MemoryFactView。
    views = _run(service.list_fact_views(env.user))
    assert len(views) == 1
    assert isinstance(views[0], MemoryFactView)
    assert views[0].fact_id == rows[0].fact_id
    assert views[0].status == "active"
    assert views[0].source_event_ids == (env.event_a,)
