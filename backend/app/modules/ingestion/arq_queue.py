"""Optional ARQ dispatch for parse tasks (default off).

The database stays the single source of truth. ARQ is only an *accelerator*:
when ``APP_ARQ_ENABLED`` is false, or when Redis is not configured/reachable,
every helper here returns ``False`` and the caller keeps the historical
``BackgroundTasks`` + DB-polling behaviour.

No import of ``arq`` happens at module import time, so the API still boots when
the optional package is missing; the import is deferred to the first real
enqueue attempt.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from app.adapters.redis_store import safe_url
from app.kernel.config.settings import Settings

logger = logging.getLogger(__name__)

#: Must match the task function name in ``arq_worker.WorkerSettings.functions``.
ARQ_PARSE_TASK_FUNCTION = "process_parse_task"

PoolFactory = Callable[[str], Awaitable[Any]]


async def _default_pool_factory(url: str) -> Any:
    """Create an ARQ pool lazily (imports ``arq`` on first use only)."""

    from arq import create_pool
    from arq.connections import RedisSettings

    return await create_pool(RedisSettings.from_dsn(url))


async def _close_pool(pool: Any) -> None:
    closer = getattr(pool, "aclose", None)
    if not callable(closer):
        return
    try:
        await closer()
    except Exception:  # noqa: BLE001 - closing is best effort
        logger.debug("关闭 ARQ 连接池失败", exc_info=True)


async def enqueue_parse_task(
    task_id: UUID | str,
    *,
    settings: Settings | None = None,
    pool_factory: PoolFactory | None = None,
) -> bool:
    """Try to enqueue one parse task; never raises.

    Returns ``True`` only when a job was actually created. Any configuration or
    Redis failure is logged and returns ``False`` so the request handler can fall
    back to the in-process ``BackgroundTasks`` path and the import still succeeds.
    """

    active = settings or Settings()
    if not bool(getattr(active, "arq_enabled", False)):
        return False

    url = getattr(active, "redis_url", None)
    if not url:
        logger.warning(
            "APP_ARQ_ENABLED 已开启但 APP_REDIS_URL 为空，任务 %s 回退 DB 轮询", task_id
        )
        return False

    factory = pool_factory or _default_pool_factory
    try:
        pool = await factory(str(url))
    except Exception:  # noqa: BLE001 - Redis down must not break the import
        logger.warning(
            "ARQ 连接 Redis 失败（%s），任务 %s 回退 DB 轮询",
            safe_url(str(url)),
            task_id,
            exc_info=True,
        )
        return False

    try:
        job = await pool.enqueue_job(ARQ_PARSE_TASK_FUNCTION, str(task_id))
    except Exception:  # noqa: BLE001 - enqueue failure is non-fatal by design
        logger.warning(
            "ARQ 入队失败（%s），任务 %s 回退 DB 轮询",
            safe_url(str(url)),
            task_id,
            exc_info=True,
        )
        return False
    finally:
        await _close_pool(pool)

    if job is None:
        logger.info("ARQ 未创建新任务（job 已存在）: task=%s", task_id)
        return False
    return True


__all__ = ["ARQ_PARSE_TASK_FUNCTION", "PoolFactory", "enqueue_parse_task"]
