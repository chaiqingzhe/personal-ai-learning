"""ARQ optional channel: default-off, enqueue path and graceful degradation.

No test here touches a real Redis: the queue pool is always a stand-in, and the
API-level test monkeypatches the enqueue helper while leaving the rest of the
ingestion request path untouched.
"""

from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.kernel.config.settings import Settings
from app.main import create_app
from app.modules.ingestion import api as ingestion_api
from app.modules.ingestion import arq_worker
from app.modules.ingestion.arq_queue import (
    ARQ_PARSE_TASK_FUNCTION,
    enqueue_parse_task,
)


def _settings(tmp_path, **overrides) -> Settings:
    values = {
        "env": "test",
        "database_url": f"sqlite+aiosqlite:///{tmp_path / 'arq.db'}",
        "jwt_secret": "test-only-secret-that-is-at-least-32-bytes",
        "jwt_algorithm": "HS256",
        "arq_enabled": False,
        "redis_url": None,
    }
    values.update(overrides)
    return Settings(**values)


class _FakePool:
    def __init__(self) -> None:
        self.enqueued: list[tuple[str, ...]] = []
        self.closed = False

    async def enqueue_job(self, function: str, *args: str):
        self.enqueued.append((function, *args))
        return SimpleNamespace(job_id="job-1")

    async def aclose(self) -> None:
        self.closed = True


# -------------------------------------------------------------------- switch
async def test_enqueue_is_noop_when_arq_disabled(tmp_path) -> None:
    """Default off: no pool is created and no Redis I/O happens."""

    settings = _settings(
        tmp_path, arq_enabled=False, redis_url="redis://127.0.0.1:6399/0"
    )
    calls: list[str] = []

    async def factory(url: str):
        calls.append(url)
        raise AssertionError("disabled switch must not connect to Redis")

    assert await enqueue_parse_task(uuid4(), settings=settings, pool_factory=factory) is False
    assert calls == []


async def test_enqueue_is_noop_when_redis_url_missing(tmp_path) -> None:
    settings = _settings(tmp_path, arq_enabled=True, redis_url=None)
    calls: list[str] = []

    async def factory(url: str):
        calls.append(url)
        raise AssertionError("empty redis_url must not connect")

    assert await enqueue_parse_task(uuid4(), settings=settings, pool_factory=factory) is False
    assert calls == []


# ---------------------------------------------------------------- degradation
async def test_enqueue_swallows_connection_failure(tmp_path) -> None:
    """Enabled but Redis down: return False instead of raising."""

    settings = _settings(
        tmp_path, arq_enabled=True, redis_url="redis://127.0.0.1:6399/0"
    )

    async def factory(url: str):
        raise OSError("connection refused")

    assert await enqueue_parse_task(uuid4(), settings=settings, pool_factory=factory) is False


async def test_enqueue_swallows_job_failure_and_closes_pool(tmp_path) -> None:
    settings = _settings(
        tmp_path, arq_enabled=True, redis_url="redis://127.0.0.1:6399/0"
    )

    class _BrokenPool(_FakePool):
        async def enqueue_job(self, function: str, *args: str):
            raise RuntimeError("enqueue boom")

    pool = _BrokenPool()

    async def factory(url: str):
        return pool

    assert await enqueue_parse_task(uuid4(), settings=settings, pool_factory=factory) is False
    assert pool.closed is True


# -------------------------------------------------------------------- enqueue
async def test_enqueue_sends_task_to_arq(tmp_path) -> None:
    settings = _settings(
        tmp_path, arq_enabled=True, redis_url="redis://127.0.0.1:6399/0"
    )
    task_id = uuid4()
    pool = _FakePool()

    async def factory(url: str):
        assert url == settings.redis_url
        return pool

    assert await enqueue_parse_task(task_id, settings=settings, pool_factory=factory) is True
    assert pool.enqueued == [(ARQ_PARSE_TASK_FUNCTION, str(task_id))]
    assert pool.closed is True


# --------------------------------------------------------------------- worker
async def test_process_parse_task_reuses_shared_pipeline() -> None:
    seen: list[str] = []

    class _Pipeline:
        async def process_task(self, task_id: str):
            seen.append(str(task_id))
            return SimpleNamespace(id=task_id, status="succeeded")

    task_id = str(uuid4())
    ctx = {arq_worker.RUNTIME_KEY: SimpleNamespace(pipeline=_Pipeline())}

    result = await arq_worker.process_parse_task(ctx, task_id)

    assert seen == [task_id]
    assert result == {"task_id": task_id, "status": "succeeded"}
    assert arq_worker.process_parse_task in arq_worker.WorkerSettings.functions


async def test_process_parse_task_requires_startup_runtime() -> None:
    with pytest.raises(RuntimeError):
        await arq_worker.process_parse_task({}, str(uuid4()))


# ------------------------------------------------------------------------ API
def _doc_payload(text: str) -> dict:
    return {
        "name": "arq.md",
        "mime": "text/markdown",
        "content_base64": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


def test_api_enqueues_when_arq_enabled(tmp_path, monkeypatch) -> None:
    """The HTTP 202 path calls the enqueue helper and skips the local fallback."""

    settings = _settings(
        tmp_path, arq_enabled=True, redis_url="redis://127.0.0.1:6399/0"
    )
    application = create_app(settings=settings)
    asyncio.run(application.state.db.create_all())

    calls: list[str] = []

    async def fake_enqueue(task_id, *, settings=None, pool_factory=None) -> bool:
        calls.append(str(task_id))
        return True

    monkeypatch.setattr(ingestion_api, "enqueue_parse_task", fake_enqueue)
    headers = {
        "X-Space-Id": str(uuid4()),
        "X-User-Id": str(uuid4()),
        "X-Role": "owner",
    }
    try:
        with TestClient(application) as client:
            created = client.post(
                "/api/v1/ingestion/documents",
                json=_doc_payload("ARQ 入队测试文本"),
                headers=headers,
            )
            assert created.status_code == 201, created.text
            document = created.json()

            submitted = client.post(
                f"/api/v1/ingestion/documents/{document['id']}/parse",
                json={},
                headers=headers,
            )
            assert submitted.status_code == 202, submitted.text
            task_id = submitted.json()["task_id"]

            # Enqueue helper was consulted with this exact task id.
            assert calls == [task_id]
            # No BackgroundTasks ran: the task is still waiting for the ARQ worker.
            task = client.get(
                f"/api/v1/ingestion/parse-tasks/{task_id}", headers=headers
            )
            assert task.status_code == 200, task.text
            assert task.json()["status"] == "queued"
    finally:
        asyncio.run(application.state.db.dispose())
