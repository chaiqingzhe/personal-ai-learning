"""断言变化 → 摘要 stale 联动（阶段 5B）。

只把 ``status='active'`` 的账号级 / 对应学科摘要置 ``stale``：

* 不物理删除、不改 ``source_assertion_ids``、不改 ``valid_to``；
* 不标记 ``superseded`` / 已软删的摘要；
* 重复调用幂等（已 stale 的行不再变化）。
"""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.memory.models import MemorySummary
from app.modules.memory.subject_scope import normalize_academic_subject

__all__ = ["mark_summaries_stale"]


async def mark_summaries_stale(
    session: AsyncSession,
    user_id: UUID,
    academic_subject: str | None = None,
    reason: str = "assertion_changed",
) -> int:
    """把账号级（以及给定学科）的 active 摘要置 stale；返回影响行数。"""

    del reason  # 无专用列；保留参数供调用方表达原因。

    conditions: list[object] = [
        MemorySummary.user_id == user_id,
        MemorySummary.status == "active",
        MemorySummary.deleted_at.is_(None),
    ]
    scopes: list[object] = [
        and_(
            MemorySummary.scope_type == "user",
            MemorySummary.scope_key == f"user:{user_id}",
        )
    ]
    if academic_subject is not None:
        try:
            subject = normalize_academic_subject(academic_subject)
        except Exception:  # noqa: BLE001 - 脏数据不应阻塞写路径
            subject = ""
        if subject:
            scopes.append(
                and_(
                    MemorySummary.scope_type == "subject",
                    MemorySummary.scope_key == f"subject:{subject}",
                )
            )
    conditions.append(or_(*scopes))

    result = await session.execute(
        update(MemorySummary)
        .where(*conditions)
        .values(status="stale", updated_at=datetime.now(UTC))
    )
    return int(result.rowcount or 0)
