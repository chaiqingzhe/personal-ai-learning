"""Redis adapter + kill-switch mirror + pgvector migration ``003`` tests.

Everything here runs **offline**:

* the Redis adapter is exercised with ``InMemoryKV`` and an injected fake client
  (no socket is opened); a fake ``redis`` is enough because :class:`RedisKV`
  connects lazily and only through the injected factory;
* the Alembic tests render SQL for an ``asyncpg`` URL (offline ``--sql`` mode)
  and run a real ``upgrade head`` against a throw-away SQLite file, asserting
  the pgvector revision is a no-op there.

No real Redis/PostgreSQL server is required or contacted.
"""

from __future__ import annotations

import asyncio
import io
import logging
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

from app.adapters.redis_store import (
    InMemoryKV,
    RedisKV,
    RedisUnavailable,
    build_kv,
    decode_bool,
    encode_bool,
    safe_url,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.config import (
    KillSwitchLevel,
    ToolCallRequest,
    ToolPolicy,
)
from app.kernel.contracts.context import RequestContext
from app.modules.platform.audit import SqlAuditService
from app.modules.platform.confirmations import SqlPendingConfirmationService
from app.modules.platform.pii import RegexPiiScrubber
from app.modules.platform.tool_executor import DefaultToolExecutor

BACKEND_ROOT = Path(__file__).resolve().parents[2]
NEW_REVISION = "003_pgvector_embedding_vec"
PREVIOUS_REVISION = "002_postgres_hardening"
INITIAL_REVISION = "6551151e80a5"
HNSW_INDEX = "ix_pg_knowledge_chunks_embedding_vec_hnsw"


# ---------------------------------------------------------------------------
# fake redis client (``redis.asyncio`` shape, in-memory, no network)
# ---------------------------------------------------------------------------
class FakeRedisPipeline:
    def __init__(self, client: FakeRedisClient) -> None:
        self._client = client
        self._ops: list[tuple[str, tuple, dict]] = []

    def _queue(self, name: str, args: tuple, kwargs: dict) -> FakeRedisPipeline:
        self._ops.append((name, args, kwargs))
        return self

    def get(self, key: str) -> FakeRedisPipeline:
        return self._queue("get", (key,), {})

    def set(self, key: str, value: str, *, ex: int | None = None) -> FakeRedisPipeline:
        return self._queue("set", (key, value), {"ex": ex})

    def delete(self, *keys: str) -> FakeRedisPipeline:
        return self._queue("delete", tuple(keys), {})

    def incrby(self, key: str, amount: int) -> FakeRedisPipeline:
        return self._queue("incrby", (key, amount), {})

    def expire(self, key: str, seconds: int) -> FakeRedisPipeline:
        return self._queue("expire", (key, seconds), {})

    async def execute(self) -> list[object]:
        results: list[object] = []
        for name, args, kwargs in self._ops:
            results.append(await getattr(self._client, name)(*args, **kwargs))
        self._ops.clear()
        return results


class FakeRedisClient:
    """Just enough of ``redis.asyncio.Redis`` for the adapter contract."""

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.calls: list[str] = []
        self.fail = False
        self.closed = False

    def _guard(self) -> None:
        if self.fail:
            raise ConnectionError("fake redis is down")

    async def ping(self) -> bool:
        self.calls.append("ping")
        self._guard()
        return True

    async def get(self, key: str) -> str | None:
        self.calls.append("get")
        self._guard()
        return self.data.get(key)

    async def set(self, key: str, value: str, *, ex: int | None = None) -> bool:
        self.calls.append("set")
        self._guard()
        self.data[key] = str(value)
        return True

    async def delete(self, *keys: str) -> int:
        self.calls.append("delete")
        self._guard()
        removed = 0
        for key in keys:
            if self.data.pop(key, None) is not None:
                removed += 1
        return removed

    async def incrby(self, key: str, amount: int) -> int:
        self.calls.append("incrby")
        self._guard()
        value = int(self.data.get(key, "0")) + int(amount)
        self.data[key] = str(value)
        return value

    async def expire(self, key: str, seconds: int) -> bool:
        self.calls.append("expire")
        self._guard()
        return key in self.data

    def pipeline(self) -> FakeRedisPipeline:
        return FakeRedisPipeline(self)

    async def aclose(self) -> None:
        self.closed = True


class UnavailableKV:
    """Every operation fails, like a Redis instance that just went away."""

    async def get(self, key: str) -> str | None:
        raise RedisUnavailable("redis down")

    async def set(self, key: str, value: object, *, ex: int | None = None) -> bool:
        raise RedisUnavailable("redis down")

    async def delete(self, *keys: str) -> int:
        raise RedisUnavailable("redis down")

    async def incr(self, key: str, amount: int = 1) -> int:
        raise RedisUnavailable("redis down")

    async def expire(self, key: str, seconds: int) -> bool:
        raise RedisUnavailable("redis down")

    def pipeline(self):
        raise RedisUnavailable("redis down")

    async def health(self) -> bool:
        return False

    async def aclose(self) -> None:
        return None


# ---------------------------------------------------------------------------
# KV adapter
# ---------------------------------------------------------------------------
async def test_inmemory_kv_covers_get_set_delete_incr_expire() -> None:
    kv = InMemoryKV()
    assert await kv.get("missing") is None
    assert await kv.set("name", "alice") is True
    assert await kv.get("name") == "alice"

    assert await kv.incr("counter") == 1
    assert await kv.incr("counter", 4) == 5
    assert await kv.get("counter") == "5"

    assert await kv.expire("name", 60) is True
    assert await kv.expire("missing", 60) is False
    # TTL <= 0 deletes immediately (Redis semantics), no sleeping needed.
    assert await kv.set("short", "lived", ex=1) is True
    assert await kv.expire("short", 0) is True
    assert await kv.get("short") is None

    assert await kv.delete("name", "missing") == 1
    assert await kv.get("name") is None


async def test_inmemory_kv_pipeline_preserves_order() -> None:
    kv = InMemoryKV()
    pipe = kv.pipeline()
    pipe.set("a", "1").incr("a").get("a").delete("a")
    results = await pipe.execute()
    assert results == [True, 2, "2", 1]
    assert await kv.get("a") is None


async def test_inmemory_kv_incr_is_atomic_under_concurrency() -> None:
    kv = InMemoryKV()
    results = await asyncio.gather(*(kv.incr("counter") for _ in range(200)))
    assert sorted(results) == list(range(1, 201))
    assert await kv.get("counter") == "200"


async def test_redis_kv_connects_lazily_and_fails_typed() -> None:
    attempts: list[int] = []

    def factory():
        attempts.append(1)
        raise RedisUnavailable("client missing")

    kv = RedisKV("redis://127.0.0.1:6379/0", client_factory=factory)
    # Constructing the adapter must not touch the network or import a client.
    assert attempts == []
    assert await kv.health() is False
    assert attempts == [1]
    with pytest.raises(RedisUnavailable):
        await kv.get("killswitch.all_writes")


async def test_redis_kv_delegates_to_injected_client() -> None:
    client = FakeRedisClient()
    kv = RedisKV("redis://localhost:6379/0", client_factory=lambda: client)

    assert await kv.set("killswitch.all_writes", encode_bool(True)) is True
    assert await kv.get("killswitch.all_writes") == "1"
    assert await kv.incr("counter") == 1
    assert await kv.incr("counter", 4) == 5
    assert await kv.get("counter") == "5"
    assert await kv.expire("killswitch.all_writes", 30) is True
    assert await kv.delete("killswitch.all_writes", "absent") == 1

    pipe = kv.pipeline()
    pipe.set("a", "1")
    pipe.get("a")
    assert await pipe.execute() == [True, "1"]

    assert await kv.health() is True
    assert client.calls[-1] == "ping"
    await kv.aclose()
    assert client.closed is True


async def test_redis_kv_operation_errors_become_redis_unavailable() -> None:
    client = FakeRedisClient()
    client.fail = True
    kv = RedisKV("redis://localhost:6379/0", client_factory=lambda: client)
    with pytest.raises(RedisUnavailable):
        await kv.get("x")
    with pytest.raises(RedisUnavailable):
        await kv.pipeline().get("x").execute()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("1", True),
        ("0", False),
        ("true", True),
        ("FALSE", False),
        (b"1", True),
        (b"0", False),
        ("", None),
        ("garbage", None),
    ],
)
def test_decode_bool(raw: object, expected: bool | None) -> None:
    assert decode_bool(raw) is expected


def test_safe_url_masks_password() -> None:
    masked = safe_url("redis://user:secret@cache:6379/0")
    assert "secret" not in masked
    assert masked.endswith("@cache:6379/0")
    assert safe_url(None) == ""


async def test_build_kv_without_url_is_memory() -> None:
    kv = await build_kv(SimpleNamespace(redis_url=None))
    assert isinstance(kv, InMemoryKV)
    assert await kv.health() is True


async def test_build_kv_probes_and_uses_redis_when_healthy() -> None:
    client = FakeRedisClient()
    kv = await build_kv(
        SimpleNamespace(redis_url="redis://localhost:6379/0"),
        client_factory=lambda: client,
    )
    assert isinstance(kv, RedisKV)
    assert client.calls == ["ping"]
    await kv.aclose()


async def test_build_kv_degrades_with_warning_when_probe_fails(caplog) -> None:
    def factory():
        raise RedisUnavailable("connection refused")

    with caplog.at_level(logging.WARNING, logger="app.adapters.redis_store"):
        kv = await build_kv(
            SimpleNamespace(redis_url="redis://localhost:6379/0"),
            client_factory=factory,
        )
    assert isinstance(kv, InMemoryKV)
    assert any("降级" in record.message for record in caplog.records)


# ---------------------------------------------------------------------------
# kill-switch double write / priority read / fallback
# ---------------------------------------------------------------------------
def make_ctx(space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=uuid4(),
        space_id=space_id or uuid4(),
        role="owner",
        request_id="req-redis-vector",
        trace_id="trace-redis-vector",
    )


def make_call() -> ToolCallRequest:
    return ToolCallRequest(
        tool_name="record_note",
        intent="测试写入",
        args={"target_id": "question-1"},
        agent_name="auditor",
        workflow_id=uuid4(),
        node_id="node-1",
        deterministic_target_id="question-1",
    )


def record_policy() -> ToolPolicy:
    return ToolPolicy(
        tool_name="record_note",
        allowed_roles=("owner",),
        idempotency_key_template=(
            "{workflow_id}:{node_id}:{tool_name}:{deterministic_target_id}"
        ),
        enabled=True,
    )


async def build_executor(db, kv) -> SimpleNamespace:
    config = ConfigRegistry()
    executor = DefaultToolExecutor(
        db=db,
        config=config,
        scrubber=RegexPiiScrubber(db),
        audit=SqlAuditService(db),
        confirmations=SqlPendingConfirmationService(db),
        kv=kv,
    )
    executor.register_policy(record_policy())

    async def _record(ctx: RequestContext, args: dict):
        return {"ok": True, "target_id": args.get("target_id")}

    executor.register_tool("record_note", _record)
    return SimpleNamespace(executor=executor, config=config, kv=kv)


async def test_killswitch_double_writes_memory_and_redis(db) -> None:
    kv = InMemoryKV()
    stack = await build_executor(db, kv)
    ctx = make_ctx()

    await stack.executor.set_killswitch(
        ctx, KillSwitchLevel.TOOL, "record_note", True
    )
    assert await kv.get("killswitch.tool.record_note") == "1"
    state = stack.executor.killswitch_state(ctx.space_id)
    assert state["redis_enabled"] is True
    assert state["redis_mirror"]["killswitch.tool.record_note"] is True

    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"

    await stack.executor.set_killswitch(
        ctx, KillSwitchLevel.TOOL, "record_note", False
    )
    assert await kv.get("killswitch.tool.record_note") == "0"
    allowed = await stack.executor.invoke(ctx, make_call())
    assert allowed.allowed is True


async def test_killswitch_prefers_redis_mirror(db) -> None:
    kv = InMemoryKV()
    stack = await build_executor(db, kv)
    ctx = make_ctx()

    # Another worker flipped the switch: this process's memory does not know it.
    await kv.set("killswitch.tool.record_note", encode_bool(True))
    assert stack.executor.killswitch_state()["memory_overrides"] == {}

    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"
    assert "killswitch.tool.record_note" in blocked.error_message

    # Clearing the mirror releases the gate without touching local memory.
    await kv.set("killswitch.tool.record_note", encode_bool(False))
    allowed = await stack.executor.invoke(ctx, make_call())
    assert allowed.allowed is True


async def test_killswitch_falls_back_when_redis_is_down(db) -> None:
    stack = await build_executor(db, UnavailableKV())
    ctx = make_ctx()

    # The Redis write fails but must not break the flip: memory still blocks.
    result = await stack.executor.set_killswitch(
        ctx, KillSwitchLevel.TOOL, "record_note", True
    )
    assert result["enabled"] is True
    assert stack.executor.killswitch_state()["redis_mirror"] == {}

    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"

    await stack.executor.set_killswitch(
        ctx, KillSwitchLevel.TOOL, "record_note", False
    )
    allowed = await stack.executor.invoke(ctx, make_call())
    assert allowed.allowed is True


async def test_killswitch_without_kv_keeps_legacy_semantics(db) -> None:
    stack = await build_executor(db, None)
    ctx = make_ctx()

    state = stack.executor.killswitch_state(ctx.space_id)
    assert state["redis_enabled"] is False
    assert state["redis_mirror"] == {}
    assert (await stack.executor.invoke(ctx, make_call())).allowed is True

    await stack.executor.set_killswitch(ctx, KillSwitchLevel.GLOBAL, None, True)
    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"

    await stack.executor.set_killswitch(ctx, KillSwitchLevel.GLOBAL, None, False)
    assert (await stack.executor.invoke(ctx, make_call())).allowed is True


async def test_killswitch_mirror_does_not_mask_registry_flags(db) -> None:
    kv = InMemoryKV()
    stack = await build_executor(db, kv)
    ctx = make_ctx()

    # A switch written straight into the config registry still wins.
    stack.config.set_override(ctx.space_id, "killswitch", {"tool.record_note": True})
    blocked = await stack.executor.invoke(ctx, make_call())
    assert blocked.allowed is False
    assert blocked.error_code == "killswitch"


# ---------------------------------------------------------------------------
# Alembic revision 003 — chain, offline SQL, SQLite no-op
# ---------------------------------------------------------------------------
def alembic_config(output_buffer: io.StringIO | None = None) -> Config:
    """Config without an ini file: avoids ``fileConfig`` clobbering pytest logs."""

    cfg = Config(output_buffer=output_buffer)
    cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    cfg.set_main_option("sqlalchemy.url", "sqlite+aiosqlite:///./dev.db")
    return cfg


def _revision_chain(script: ScriptDirectory) -> list[str]:
    """``head → … → base`` 可达的 revision 序列（不写死最新 head）。

    存在 merge revision（``down_revision`` 是元组）时，单向链会提前截断，
    因此按「从 head 出发的可达集合」广度优先展开。
    """

    head = script.get_current_head()
    assert head is not None
    chain: list[str] = []
    seen: set[str] = set()
    queue: list[str] = [head]
    while queue:
        revision = queue.pop(0)
        if revision in seen:
            continue
        seen.add(revision)
        chain.append(revision)
        down = script.get_revision(revision).down_revision
        if isinstance(down, str):
            queue.append(down)
        elif down:
            queue.extend(down)
    return chain


def test_revision_chain_links_003_to_002() -> None:
    """003 必须在链上（head 不早于 003），且其下逐级接到 002 / 初始版本。"""

    script = ScriptDirectory.from_config(alembic_config())
    chain = _revision_chain(script)
    # 后续 revision（004/005…）可以继续加，但 003 不能被绕过或摘掉。
    assert NEW_REVISION in chain
    assert chain.index(NEW_REVISION) < len(chain) - 1, "003 之下必须还有父 revision"
    revision = script.get_revision(NEW_REVISION)
    assert revision.down_revision == PREVIOUS_REVISION
    assert script.get_revision(PREVIOUS_REVISION).down_revision == INITIAL_REVISION


def test_offline_upgrade_renders_halfvec_and_hnsw(monkeypatch) -> None:
    monkeypatch.setenv(
        "APP_DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db"
    )
    buffer = io.StringIO()
    command.upgrade(alembic_config(buffer), "head", sql=True)
    sql = buffer.getvalue()

    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    assert "ADD COLUMN IF NOT EXISTS embedding_vec halfvec(1024)" in sql
    assert "USING hnsw" in sql
    assert "halfvec_cosine_ops" in sql
    assert "WITH (m = 16, ef_construction = 128)" in sql
    assert HNSW_INDEX in sql
    # Downgrade-only statements must not leak into the upgrade script.
    assert "DROP COLUMN IF EXISTS embedding_vec" not in sql


def test_offline_downgrade_is_symmetric_and_keeps_extension(monkeypatch) -> None:
    monkeypatch.setenv(
        "APP_DATABASE_URL", "postgresql+asyncpg://u:p@localhost:5432/db"
    )
    buffer = io.StringIO()
    command.downgrade(
        alembic_config(buffer),
        f"{NEW_REVISION}:{PREVIOUS_REVISION}",
        sql=True,
    )
    sql = buffer.getvalue()

    assert f"DROP INDEX IF EXISTS {HNSW_INDEX}" in sql
    assert sql.count("DROP COLUMN") == 1
    assert "DROP COLUMN IF EXISTS embedding_vec" in sql
    # The extension is shared infrastructure and must survive the rollback.
    assert "DROP EXTENSION" not in sql.upper()


def test_sqlite_upgrade_head_keeps_vector_revision_noop(tmp_path, monkeypatch) -> None:
    db_path = tmp_path / "migrate.db"
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    buffer = io.StringIO()
    command.upgrade(alembic_config(buffer), "head")

    connection = sqlite3.connect(db_path)
    try:
        columns = [
            row[1] for row in connection.execute("PRAGMA table_info(knowledge_chunks)")
        ]
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]
    finally:
        connection.close()

    # JSONB ``embedding`` still exists; the PG-only halfvec column does not.
    assert "embedding" in columns
    assert "embedding_vec" not in columns
    assert "knowledge_chunks" in tables
    # 迁移到当前 head（不写死：后续 revision 会继续追加），但必须包含 003。
    script = ScriptDirectory.from_config(alembic_config())
    expected_head = script.get_current_head()
    assert expected_head is not None
    assert version == expected_head
    assert NEW_REVISION in _revision_chain(script)
    # Offline SQL is only rendered for PostgreSQL; SQLite emits no vector DDL.
    assert "halfvec" not in buffer.getvalue()


def test_turn_index_migration_refuses_duplicates_without_side_effects(
    tmp_path, monkeypatch
) -> None:
    """009：历史重复行必须「先报错、后改表」，SQLite 不能留下临时表。"""

    db_path = tmp_path / "dup-turns.db"
    monkeypatch.setenv("APP_DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    cfg = alembic_config()
    command.upgrade(cfg, "008_tutor_turn_degraded")

    connection = sqlite3.connect(db_path)
    try:
        for turn_id, role in (("dup1", "user"), ("dup2", "assistant")):
            connection.execute(
                "INSERT INTO tutor_turns"
                " (id, session_id, turn_index, role, content, created_at)"
                " VALUES (?, 's1', 1, ?, 'x', '2026-01-01 00:00:00')",
                (turn_id, role),
            )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(RuntimeError, match="重复"):
        command.upgrade(cfg, "head")

    connection = sqlite3.connect(db_path)
    try:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        version = connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]
    finally:
        connection.close()

    # 失败发生在检查阶段：版本停在 008，没残留临时表，重试不会被卡住。
    assert version == "008_tutor_turn_degraded"
    assert not [name for name in tables if name.startswith("_alembic_tmp")]