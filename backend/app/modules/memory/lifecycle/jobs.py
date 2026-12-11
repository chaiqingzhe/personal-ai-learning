"""记忆作业台账（``memory_job``）与清理 dry-run。

DP-4（保留期）**尚未确认**，因此这里只有「统计 + 台账」：

* :func:`enqueue` —— 入队（``dedupe_key`` 对非终态作业幂等）；
* :func:`run_cleanup_dry_run` —— 统计已过保留期的软删断言并写一条
  ``status='dry_run'`` 的作业，**绝不** DELETE/UPDATE 业务行；
* :func:`run_cleanup` —— ``dry_run=False`` 直接 422 ``physical_cleanup_disabled``，
  不写任何行（生产物理清理必须等负责人确认保留期后另行实现）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.errors import ValidationFailed
from app.modules.memory.lifecycle.states import DEFAULT_RETENTION_DAYS
from app.modules.memory.models import JOB_TYPES, MemoryAssertion, MemoryJob

#: 终态集合：命中这些状态的作业不再参与 ``dedupe_key`` 去重。
TERMINAL_JOB_STATUSES: frozenset[str] = frozenset(
    {"succeeded", "failed", "dead", "cancelled"}
)

#: dry-run 计划里最多回传的候选 id 数（统计值不受此限制）。
MAX_CANDIDATE_IDS = 100


@dataclass(slots=True)
class CleanupPlan:
    """清理 dry-run 结果；``candidate_ids`` 只是预览，不代表已删除。"""

    job_id: UUID
    candidate_count: int
    retention_days: int
    cutoff: datetime
    candidate_ids: list[UUID] = field(default_factory=list)


async def enqueue(
    session: AsyncSession,
    *,
    job_type: str,
    user_id: UUID | None = None,
    payload: dict[str, object] | None = None,
    priority: int = 100,
    dedupe_key: str | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 5,
) -> MemoryJob:
    """写入一条待执行作业；``dedupe_key`` 命中非终态作业时返回已有行。"""

    if job_type not in JOB_TYPES:
        raise ValidationFailed(
            "invalid_job_type",
            f"job_type 必须是 {JOB_TYPES} 之一",
            details={"allowed": list(JOB_TYPES)},
        )

    if dedupe_key is not None:
        existing = (
            await session.execute(
                select(MemoryJob)
                .where(
                    MemoryJob.dedupe_key == dedupe_key,
                    MemoryJob.status.not_in(TERMINAL_JOB_STATUSES),
                )
                .order_by(MemoryJob.created_at.desc(), MemoryJob.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    job = MemoryJob(
        job_type=job_type,
        user_id=user_id,
        status="pending",
        priority=int(priority),
        payload=dict(payload or {}),
        dedupe_key=dedupe_key,
        max_attempts=int(max_attempts),
        run_after=run_after or datetime.now(UTC),
    )
    session.add(job)
    await session.flush()
    return job


async def run_cleanup_dry_run(
    session: AsyncSession,
    *,
    user_id: UUID | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> CleanupPlan:
    """统计 ``deleted_at <= now - retention_days`` 的断言，只写 dry-run 台账。"""

    moment = now or datetime.now(UTC)
    cutoff = moment - timedelta(days=int(retention_days))
    conditions = [
        MemoryAssertion.deleted_at.is_not(None),
        MemoryAssertion.deleted_at <= cutoff,
    ]
    if user_id is not None:
        conditions.append(MemoryAssertion.user_id == user_id)

    candidate_count = int(
        (
            await session.execute(
                select(func.count()).select_from(MemoryAssertion).where(*conditions)
            )
        ).scalar_one()
    )
    candidate_ids = list(
        (
            await session.execute(
                select(MemoryAssertion.id)
                .where(*conditions)
                .order_by(MemoryAssertion.deleted_at.asc(), MemoryAssertion.id.asc())
                .limit(MAX_CANDIDATE_IDS)
            )
        )
        .scalars()
        .all()
    )

    job = MemoryJob(
        job_type="cleanup",
        user_id=user_id,
        status="dry_run",
        payload={"retention_days": int(retention_days), "dry_run": True},
        attempts=1,
        run_after=moment,
        started_at=moment,
        finished_at=moment,
        last_error=None,
    )
    session.add(job)
    await session.flush()

    return CleanupPlan(
        job_id=job.id,
        candidate_count=candidate_count,
        retention_days=int(retention_days),
        cutoff=cutoff,
        candidate_ids=candidate_ids,
    )


async def run_cleanup(
    session: AsyncSession,
    *,
    dry_run: bool = True,
    user_id: UUID | None = None,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    now: datetime | None = None,
) -> CleanupPlan:
    """清理入口；DP-4 未确认前只允许 dry-run。"""

    if not dry_run:
        raise ValidationFailed(
            "physical_cleanup_disabled",
            "DP-4 未确认，禁止物理清理",
        )
    return await run_cleanup_dry_run(
        session,
        user_id=user_id,
        retention_days=retention_days,
        now=now,
    )


__all__ = [
    "CleanupPlan",
    "MAX_CANDIDATE_IDS",
    "TERMINAL_JOB_STATUSES",
    "enqueue",
    "run_cleanup",
    "run_cleanup_dry_run",
]
