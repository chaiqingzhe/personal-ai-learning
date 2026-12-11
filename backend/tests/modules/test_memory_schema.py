"""``memory`` 阶段 2 存储层测试（建表、I3 部分唯一索引、时间区间、迁移、枚举）。

不经过 service/api（那是后续串行任务的写入面），只验证 DDL 与模型声明在
``create_all`` 路径和 Alembic 路径下都成立。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.kernel.db.base import Base
from app.kernel.db.database import Database
from app.modules.memory import models
from app.modules.memory.models import MemoryAssertion, MemoryChangeFeed

BACKEND_ROOT = Path(__file__).resolve().parents[2]

EXPECTED_TABLES = (
    "memory_assertion",
    "memory_evidence",
    "memory_revision",
    "memory_entity",
    "memory_relation",
    "memory_conflict",
    "memory_derivation_run",
    "memory_summary",
    "memory_change_feed",
    "memory_deletion_log",
    "memory_job",
)


def _assertion(user_id: UUID | None = None, **overrides: object) -> MemoryAssertion:
    payload: dict[str, object] = {
        "user_id": user_id or uuid4(),
        "assertion_type": "preference",
        "origin_type": "user_stated",
        "authority_level": "self_report",
        "subject_key": "subject-1",
        "predicate": "prefers",
        "content": "喜欢通过动手项目学习",
    }
    payload.update(overrides)
    return MemoryAssertion(**payload)


# --------------------------------------------------------------- 1. 建表可查
async def test_memory_tables_exist_and_are_queryable(db: Database) -> None:
    for name in EXPECTED_TABLES:
        assert name in Base.metadata.tables
    async with db.session() as session:
        for name in EXPECTED_TABLES:
            result = await session.execute(text(f"SELECT COUNT(*) FROM {name}"))
            assert int(result.scalar_one()) == 0


async def test_models_can_round_trip_an_assertion(db: Database) -> None:
    user_id = uuid4()
    async with db.session() as session:
        session.add(_assertion(user_id=user_id))
        await session.flush()
    async with db.session() as session:
        row = (
            await session.execute(
                select(MemoryAssertion).where(MemoryAssertion.user_id == user_id)
            )
        ).scalar_one()
    assert row.status == "proposed"
    assert row.confidence_calibrated is False
    assert row.version == 1
    assert row.schema_version == 1


# ------------------------------------------------- 2. I3 部分唯一索引（SQLite）
async def test_i3_partial_unique_index_rejects_two_accepted_slots(
    db: Database,
) -> None:
    user_id = uuid4()

    async def insert_duplicate() -> None:
        async with db.session() as session:
            session.add_all(
                [
                    _assertion(user_id=user_id, status="accepted"),
                    _assertion(user_id=user_id, status="accepted"),
                ]
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        await insert_duplicate()


async def test_i3_partial_unique_index_allows_non_accepted_duplicates(
    db: Database,
) -> None:
    user_id = uuid4()
    async with db.session() as session:
        session.add_all(
            [
                _assertion(user_id=user_id, status="proposed"),
                _assertion(user_id=user_id, status="proposed"),
            ]
        )
        await session.flush()
    async with db.session() as session:
        rows = (
            await session.execute(
                select(MemoryAssertion).where(MemoryAssertion.user_id == user_id)
            )
        ).scalars().all()
    assert len(rows) == 2


async def test_i3_slot_is_freed_by_soft_delete(db: Database) -> None:
    """``deleted_at IS NULL`` 是 I3 的严格超集：软删行不再占槽。"""

    user_id = uuid4()
    now = datetime.now(UTC)
    async with db.session() as session:
        session.add(
            _assertion(
                user_id=user_id,
                deleted_at=now,
                deleted_by="user",
                delete_reason="user_request",
            )
        )
        await session.flush()
    async with db.session() as session:
        session.add(_assertion(user_id=user_id))
        await session.flush()


# ------------------------------------------------------- 3. 时间区间 CHECK
async def test_valid_range_rejects_non_positive_interval(db: Database) -> None:
    now = datetime.now(UTC)

    async def insert_bad_interval() -> None:
        async with db.session() as session:
            session.add(_assertion(valid_from=now, valid_to=now))
            await session.flush()

    with pytest.raises(IntegrityError):
        await insert_bad_interval()


async def test_valid_range_allows_open_ended_interval(db: Database) -> None:
    async with db.session() as session:
        session.add(_assertion(valid_from=datetime.now(UTC), valid_to=None))
        await session.flush()
    async with db.session() as session:
        rows = (await session.execute(select(MemoryAssertion))).scalars().all()
    assert len(rows) == 1
    assert rows[0].valid_to is None


# ------------------------------------------------------------ 4. 迁移对称性
def _sqlite_tables(path: Path) -> set[str]:
    with closing(sqlite3.connect(path)) as connection:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    return {row[0] for row in rows}


def _run_alembic(database_url: str, *args: str) -> None:
    """在独立子进程中执行 alembic，隔离其 ``fileConfig`` 日志副作用。

    ``alembic/env.py`` 调用 ``fileConfig`` 且 ``disable_existing_loggers=True``；
    在 pytest 进程内直接调 ``command.upgrade`` 会禁用 ``app.*`` logger，导致同一
    进程后续 ``caplog`` 测试拿到空日志（与 ``test_calibration_contract`` 同因）。
    """

    env = {**os.environ, "APP_DATABASE_URL": database_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_migration_upgrade_downgrade_upgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "mig_mem.db"
    url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    _run_alembic(url, "upgrade", "head")
    assert set(EXPECTED_TABLES) <= _sqlite_tables(db_path)

    # 014（检索索引，SQLite no-op）与 013（旧表去重哈希 + 空证据 CHECK）只回滚
    # 自己的列/索引/约束；012 的 11 张表必须仍在。按 revision 名回滚，避免
    # 「head 之后每加一个迁移就要改 -1 次数」的硬编码漂移。
    _run_alembic(url, "downgrade", "013_legacy_fact_dedupe")
    assert set(EXPECTED_TABLES) <= _sqlite_tables(db_path)

    # 降到 011 才会执行 012 的 downgrade（真正删掉 11 张表）。
    _run_alembic(url, "downgrade", "011_merge_calibration_tutor")
    assert set(EXPECTED_TABLES).isdisjoint(_sqlite_tables(db_path))
    # 012 只删自己的表，旧表必须还在。
    assert "user_memory_facts" in _sqlite_tables(db_path)

    _run_alembic(url, "upgrade", "head")
    assert set(EXPECTED_TABLES) <= _sqlite_tables(db_path)


# ---------------------------------------------------------------- 5. 枚举取值
def test_contract_enum_values_are_verbatim() -> None:
    assert models.ASSERTION_STATUSES == (
        "proposed",
        "accepted",
        "conflicted",
        "superseded",
        "rejected",
        "retracted",
        "archived",
        "deleted",
    )
    assert models.AUTHORITY_LEVELS == (
        "official",
        "verified",
        "self_report",
        "model_inference",
    )
    assert models.SOURCE_KINDS == (
        "attempt_event",
        "user_utterance",
        "system_observation",
        "ai_extraction",
    )
    assert models.EVIDENCE_ROLES == ("supports", "contradicts", "context")
    assert models.MEMORY_TIERS == ("short", "mid", "long")
    assert models.CHANGE_KINDS == (
        "event_corrected",
        "event_deleted",
        "message_deleted",
        "events_erased",
        "assertion_created",
        "assertion_accepted",
        "assertion_superseded",
        "assertion_conflicted",
        "assertion_rejected",
        "assertion_retracted",
        "assertion_archived",
        "assertion_deleted",
        "summary_rebuilt",
        "memory_erased",
    )
    assert models.ORIGIN_TYPES == ("user_stated", "system_observed", "ai_inferred")
    assert models.ASSERTION_TYPES == (
        "fact",
        "preference",
        "goal",
        "observation",
        "summary",
    )


async def test_enum_check_rejects_unknown_change_kind(db: Database) -> None:
    async def insert_bad_kind() -> None:
        async with db.session() as session:
            session.add(
                MemoryChangeFeed(
                    user_id=uuid4(),
                    change_seq=1,
                    kind="not_a_kind",
                    target_type="assertion",
                )
            )
            await session.flush()

    with pytest.raises(IntegrityError):
        await insert_bad_kind()
