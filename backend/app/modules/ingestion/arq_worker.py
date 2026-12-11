"""ARQ worker for ingestion parse tasks (optional channel, default off).

Run with::

    arq app.modules.ingestion.arq_worker.WorkerSettings

The worker reuses :class:`~app.modules.ingestion.pipeline.DocumentPipeline` —
the exact state machine the DB-polling worker drives — so there is no duplicated
parse/business logic. The database remains the source of truth; ARQ only decides
*when* ``process_task`` runs.

Enable the API-side enqueue with ``APP_ARQ_ENABLED=true`` and a usable
``APP_REDIS_URL``. When either is missing the API falls back to the historical
``BackgroundTasks`` + DB-polling path and this worker simply stays idle.
"""

from __future__ import annotations

import logging

from arq.connections import RedisSettings

from app.kernel.config.settings import Settings
from app.modules.ingestion.worker import WorkerRuntime, build_worker_runtime

logger = logging.getLogger(__name__)

#: Key inside ARQ's per-worker ``ctx`` dict.
RUNTIME_KEY = "ingestion_runtime"

DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"


def redis_settings_from_env() -> RedisSettings:
    """Build ARQ Redis settings; fall back to localhost when unset.

    A missing ``APP_REDIS_URL`` must not make this module unimportable (tests and
    ``python -m compileall`` import it). ARQ itself will retry the connection and
    log a clear error if Redis is not running.
    """

    url = Settings().redis_url
    if not url:
        logger.warning(
            "APP_REDIS_URL 为空，ARQ worker 使用默认 %s；生产请显式配置",
            DEFAULT_REDIS_URL,
        )
        url = DEFAULT_REDIS_URL
    return RedisSettings.from_dsn(url)


async def startup(ctx: dict) -> None:
    """Boot the same module registry the production DB worker uses."""

    runtime = await build_worker_runtime(with_services=True)
    ctx[RUNTIME_KEY] = runtime
    logger.info("ARQ ingestion worker 已启动")


async def shutdown(ctx: dict) -> None:
    runtime: WorkerRuntime | None = ctx.pop(RUNTIME_KEY, None)
    if runtime is not None:
        await runtime.aclose()


async def process_parse_task(ctx: dict, task_id: str) -> dict[str, str]:
    """Advance one parse task via the shared pipeline (idempotent)."""

    runtime: WorkerRuntime | None = ctx.get(RUNTIME_KEY)
    if runtime is None:
        raise RuntimeError("ARQ worker 运行时未初始化（on_startup 未执行）")
    snapshot = await runtime.pipeline.process_task(task_id)
    logger.info("ARQ 解析任务推进: task=%s status=%s", snapshot.id, snapshot.status)
    return {"task_id": str(snapshot.id), "status": snapshot.status}


class WorkerSettings:
    """ARQ entry point: ``arq app.modules.ingestion.arq_worker.WorkerSettings``."""

    functions = [process_parse_task]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = redis_settings_from_env()
    max_jobs = 10
    job_timeout = 300
    keep_result = 3600


__all__ = [
    "DEFAULT_REDIS_URL",
    "RUNTIME_KEY",
    "WorkerSettings",
    "process_parse_task",
    "redis_settings_from_env",
    "shutdown",
    "startup",
]
