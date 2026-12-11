"""记忆断言生命周期写事务（状态迁移 / 软删 / 恢复 / 删除日志）。

所有方法都：

* 在 ``async with self._db.session()`` 里完成单个工作单元；
* 用 :class:`MemoryRepository`（构造时锁定 ``ctx.user_id``）做账号级读写，
  跨账号一律表现为「不存在」（404，防资源枚举）；
* 与 ``service.py`` 同一审计口径：每次成功变更恰好 +1 ``memory_revision``、
  +1 ``memory_change_feed``、``version += 1``，快照记录 ``before/after``。

DP-4 未确认：本模块**不做任何物理清理**，软删只置 ``deleted_at`` 并写台账；
保留期只用于限制恢复窗口。
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound, ValidationFailed
from app.modules.memory.lifecycle.states import (
    DEFAULT_RETENTION_DAYS,
    INVALIDATING_STATUSES,
    STATUS_TO_LEGACY_FACT_STATUS,
    ensure_transition,
)
from app.modules.memory.models import (
    DELETION_REASONS,
    MemoryAssertion,
    MemoryDeletionLog,
    MemoryRevision,
    UserMemoryFact,
)
from app.modules.memory.repository import MemoryRepository
from app.modules.memory.summary.staleness import mark_summaries_stale

#: 规范名 → 变更流种类（契约 A.4 的 ``change.kind`` 受控词表）。
_CHANGE_KIND_BY_STATUS: dict[str, str] = {
    "accepted": "assertion_accepted",
    "rejected": "assertion_rejected",
    "superseded": "assertion_superseded",
    "conflicted": "assertion_conflicted",
    "retracted": "assertion_retracted",
    "archived": "assertion_archived",
}


def _utc(value: datetime) -> datetime:
    """SQLite 读回的时间可能丢 tzinfo；统一按 UTC 补齐。"""

    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def assertion_snapshot(assertion: MemoryAssertion) -> dict[str, object]:
    """可 JSON 序列化的断言快照（与 ``service._assertion_snapshot`` 同口径）。

    额外带上 ``deleted_at/deleted_by/delete_reason`` 三列：软删与恢复审计必须能
    从 ``before/after`` 看出删除标记的变化（否则两次快照只差 version）。
    """

    return {
        "id": str(assertion.id),
        "user_id": str(assertion.user_id),
        "space_id": None if assertion.space_id is None else str(assertion.space_id),
        "assertion_type": assertion.assertion_type,
        "origin_type": assertion.origin_type,
        "authority_level": assertion.authority_level,
        "subject_type": assertion.subject_type,
        "subject_id": assertion.subject_id,
        "subject_key": assertion.subject_key,
        "predicate": assertion.predicate,
        "object_value": assertion.object_value,
        "object_type": assertion.object_type,
        "content": assertion.content,
        "fact_type": assertion.fact_type,
        "confidence": float(assertion.confidence),
        "status": assertion.status,
        "version": assertion.version,
        "valid_to": (
            assertion.valid_to.isoformat() if assertion.valid_to is not None else None
        ),
        "deleted_at": (
            assertion.deleted_at.isoformat()
            if assertion.deleted_at is not None
            else None
        ),
        "deleted_by": assertion.deleted_by,
        "delete_reason": assertion.delete_reason,
        "legacy_fact_id": (
            None if assertion.legacy_fact_id is None else str(assertion.legacy_fact_id)
        ),
        "created_by": assertion.created_by,
    }


def snapshot_checksum(payload: dict[str, object]) -> str:
    material = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


async def append_assertion_revision(
    session: AsyncSession,
    assertion: MemoryAssertion,
    change_type: str,
    *,
    before: dict[str, object] | None,
    changed_by: str = "user",
    actor_type: str = "user",
    request_id: str | None = None,
) -> MemoryRevision:
    """追加一条修订（``revision_no = MAX+1``，快照 ``before/after``）。

    **刻意不经过** ``MemoryRepository.add_revision``：它在落库前会按
    ``deleted_at IS NULL`` 回查断言，恢复路径（行仍是软删状态）会被误判 404。
    调用方必须先用 ``repo.get_assertion`` 校验归属。
    """

    last_no = (
        await session.execute(
            select(func.coalesce(func.max(MemoryRevision.revision_no), 0)).where(
                MemoryRevision.assertion_id == assertion.id
            )
        )
    ).scalar_one()
    snapshot: dict[str, object] = {
        "before": before,
        "after": assertion_snapshot(assertion),
    }
    revision = MemoryRevision(
        assertion_id=assertion.id,
        revision_no=int(last_no) + 1,
        change_type=change_type,
        snapshot=snapshot,
        changed_by=changed_by,
        actor_type=actor_type,
        request_id=request_id or None,
        checksum=snapshot_checksum(snapshot),
    )
    session.add(revision)
    await session.flush()
    return revision


async def _sync_legacy_fact(
    session: AsyncSession,
    assertion: MemoryAssertion,
    *,
    status: str,
) -> None:
    """同步旧表 ``user_memory_facts.status``（仅同账号、行存在时）。"""

    if assertion.legacy_fact_id is None:
        return
    fact = await session.get(UserMemoryFact, assertion.legacy_fact_id)
    if fact is None or fact.user_id != assertion.user_id:
        return
    fact.status = status
    await session.flush()


class MemoryLifecycleService:
    """生命周期写服务；无状态，按调用取短会话。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ 迁移
    async def transition(
        self,
        ctx: RequestContext,
        assertion_id: UUID,
        target_status: str,
        *,
        expected_version: int,
        reason: str | None = None,
    ) -> MemoryAssertion:
        """状态迁移；相同状态幂等返回（不写修订/变更）。"""

        async with self._db.session() as session:
            repo = MemoryRepository(session, ctx)
            assertion = await repo.get_assertion(assertion_id)
            if assertion is None:
                raise NotFound("memory_assertion_not_found", "记忆断言不存在")

            current = assertion.status
            if current == target_status:
                # 幂等：重复提交同一目标不产生新审计。
                return assertion

            if int(expected_version) != int(assertion.version):
                raise Conflict(
                    "version_mismatch",
                    "断言版本已变化，请重新读取后再试",
                    details={
                        "expected": int(expected_version),
                        "actual": int(assertion.version),
                    },
                )

            ensure_transition(current, target_status, actor="user")

            if target_status == "accepted":
                # I3 槽位：同 (subject_key, predicate) 至多 1 条当前有效 accepted。
                occupied = await repo.find_current_accepted(
                    subject_key=assertion.subject_key,
                    predicate=assertion.predicate,
                )
                if occupied is not None and occupied.id != assertion.id:
                    raise Conflict(
                        "slot_occupied",
                        "同主体/谓词已有另一条当前有效断言",
                        details={
                            "subject_key": assertion.subject_key,
                            "predicate": assertion.predicate,
                            "occupied_by": str(occupied.id),
                        },
                    )

            now = datetime.now(UTC)
            before = assertion_snapshot(assertion)

            if target_status == "accepted":
                assertion.valid_to = None
            elif target_status in INVALIDATING_STATUSES and assertion.valid_to is None:
                assertion.valid_to = now

            assertion.status = target_status
            assertion.updated_by = "user"
            assertion.updated_at = now
            assertion.version = int(assertion.version) + 1

            await append_assertion_revision(
                session,
                assertion,
                self._revision_change_type(current, target_status),
                before=before,
                changed_by="user",
                actor_type="user",
                request_id=ctx.request_id,
            )
            await repo.append_change(
                kind=_CHANGE_KIND_BY_STATUS[target_status],
                target_type="assertion",
                target_id=assertion.id,
                target_version=int(assertion.version),
                detail={"from": current, "to": target_status, "reason": reason},
            )
            await _sync_legacy_fact(
                session,
                assertion,
                status=STATUS_TO_LEGACY_FACT_STATUS.get(target_status, "archived"),
            )
            # 阶段 5B：状态迁移 → 账号级 + 该断言学科摘要置 stale。
            await mark_summaries_stale(
                session, repo.user_id, academic_subject=assertion.academic_subject
            )
            return assertion

    @staticmethod
    def _revision_change_type(current: str, target: str) -> str:
        if target == "accepted" and current == "archived":
            return "restore"
        if target == "superseded":
            return "supersede"
        if target == "conflicted":
            return "conflict"
        if target == "retracted":
            return "retract"
        if target == "archived":
            return "archive"
        return "update"

    # ------------------------------------------------------------------ 软删
    async def soft_delete(
        self,
        ctx: RequestContext,
        assertion_id: UUID,
        *,
        expected_version: int,
        reason: str = "user_request",
    ) -> MemoryDeletionLog | None:
        """软删（保留期后由独立任务清理，DP-4 未确认前不实现物理删除）。

        重复调用返回最近一条 ``soft_delete`` 删除日志（不再写修订/变更/日志）；
        若历史行缺少日志则返回 ``None``（同样不写）。
        """

        if not isinstance(reason, str) or len(reason) > 32 or reason not in DELETION_REASONS:
            raise ValidationFailed(
                "invalid_delete_reason",
                f"reason 必须是 {DELETION_REASONS} 之一且不超过 32 字符",
                details={"allowed": list(DELETION_REASONS)},
            )

        async with self._db.session() as session:
            repo = MemoryRepository(session, ctx)
            assertion = await repo.get_assertion(assertion_id, include_deleted=True)
            if assertion is None:
                raise NotFound("memory_assertion_not_found", "记忆断言不存在")

            if assertion.deleted_at is not None:
                logs = await repo.list_deletion_logs(
                    target_type="assertion",
                    target_id=assertion_id,
                    limit=50,
                )
                for entry in logs:
                    if entry.request_kind == "soft_delete":
                        return entry
                return None

            if int(expected_version) != int(assertion.version):
                raise Conflict(
                    "version_mismatch",
                    "断言版本已变化，请重新读取后再试",
                    details={
                        "expected": int(expected_version),
                        "actual": int(assertion.version),
                    },
                )

            now = datetime.now(UTC)
            before = assertion_snapshot(assertion)

            assertion.deleted_at = now
            assertion.deleted_by = "user"
            assertion.delete_reason = reason
            assertion.updated_by = "user"
            assertion.updated_at = now
            assertion.version = int(assertion.version) + 1

            await append_assertion_revision(
                session,
                assertion,
                "delete",
                before=before,
                changed_by="user",
                actor_type="user",
                request_id=ctx.request_id,
            )
            await repo.append_change(
                kind="assertion_deleted",
                target_type="assertion",
                target_id=assertion.id,
                target_version=int(assertion.version),
                detail={"reason": reason, "deleted_at": now.isoformat()},
            )
            log = await repo.add_deletion_log(
                target_type="assertion",
                target_id=assertion.id,
                request_kind="soft_delete",
                reason=reason,
                requested_by="user",
                effective_at=now,
                detail={
                    "retention_days": DEFAULT_RETENTION_DAYS,
                    "dry_run": False,
                },
            )
            log.propagation_status = "applied"
            # 显式写入精确时间：否则同一秒内的多条日志只能靠随机 id 排序。
            log.requested_at = now
            await session.flush()
            await _sync_legacy_fact(session, assertion, status="archived")
            # 阶段 5B：软删 → 账号级 + 该断言学科摘要置 stale。
            await mark_summaries_stale(
                session, repo.user_id, academic_subject=assertion.academic_subject
            )
            return log

    # ------------------------------------------------------------------ 恢复
    async def restore(
        self,
        ctx: RequestContext,
        assertion_id: UUID,
        *,
        expected_version: int | None = None,
    ) -> MemoryAssertion:
        """保留期内恢复软删断言。

        ``expected_version`` 可选：提供则做乐观锁校验，不提供则跳过（恢复请求
        通常来自「删除后撤回」，客户端未必持有删除后的版本号）。
        """

        async with self._db.session() as session:
            repo = MemoryRepository(session, ctx)
            assertion = await repo.get_assertion(assertion_id, include_deleted=True)
            if assertion is None:
                raise NotFound("memory_assertion_not_found", "记忆断言不存在")

            if assertion.deleted_at is None:
                # 未删：幂等返回。
                return assertion

            if (
                expected_version is not None
                and int(expected_version) != int(assertion.version)
            ):
                raise Conflict(
                    "version_mismatch",
                    "断言版本已变化，请重新读取后再试",
                    details={
                        "expected": int(expected_version),
                        "actual": int(assertion.version),
                    },
                )

            now = datetime.now(UTC)
            deleted_at = _utc(assertion.deleted_at)
            if now - deleted_at > timedelta(days=DEFAULT_RETENTION_DAYS):
                raise Conflict(
                    "retention_expired",
                    "已超过软删保留期，不能恢复",
                    details={
                        "retention_days": DEFAULT_RETENTION_DAYS,
                        "deleted_at": deleted_at.isoformat(),
                    },
                )

            if assertion.status == "accepted":
                occupied = await repo.find_current_accepted(
                    subject_key=assertion.subject_key,
                    predicate=assertion.predicate,
                )
                if occupied is not None and occupied.id != assertion.id:
                    raise Conflict(
                        "slot_occupied",
                        "同主体/谓词已有另一条当前有效断言",
                        details={
                            "subject_key": assertion.subject_key,
                            "predicate": assertion.predicate,
                            "occupied_by": str(occupied.id),
                        },
                    )

            before = assertion_snapshot(assertion)
            from_status = assertion.status

            assertion.deleted_at = None
            assertion.deleted_by = None
            assertion.delete_reason = None
            assertion.updated_by = "user"
            assertion.updated_at = now
            assertion.version = int(assertion.version) + 1

            await append_assertion_revision(
                session,
                assertion,
                "restore",
                before=before,
                changed_by="user",
                actor_type="user",
                request_id=ctx.request_id,
            )
            # 契约 A.4 没有 assertion_restored 种类：不发明新枚举，复用
            # assertion_created 并用 detail.restore 标记（见阶段报告）。
            await repo.append_change(
                kind="assertion_created",
                target_type="assertion",
                target_id=assertion.id,
                target_version=int(assertion.version),
                detail={"restore": True, "from_status": from_status},
            )
            log = await repo.add_deletion_log(
                target_type="assertion",
                target_id=assertion.id,
                request_kind="correction",
                reason="user_request",
                requested_by="user",
                effective_at=now,
                detail={"restore": True},
            )
            log.propagation_status = "applied"
            log.requested_at = now
            await session.flush()
            await _sync_legacy_fact(
                session,
                assertion,
                status=STATUS_TO_LEGACY_FACT_STATUS.get(assertion.status, "archived"),
            )
            # 阶段 5B：恢复 → 摘要仍 stale（需要 rebuild 才更新）。
            await mark_summaries_stale(
                session, repo.user_id, academic_subject=assertion.academic_subject
            )
            return assertion

    # -------------------------------------------------------------- 删除日志
    async def list_deletion_logs(
        self,
        ctx: RequestContext,
        *,
        target_type: str | None = None,
        target_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MemoryDeletionLog]:
        async with self._db.session() as session:
            return await MemoryRepository(session, ctx).list_deletion_logs(
                target_type=target_type,
                target_id=target_id,
                limit=limit,
                offset=offset,
            )


__all__ = [
    "MemoryLifecycleService",
    "append_assertion_revision",
    "assertion_snapshot",
    "snapshot_checksum",
]
