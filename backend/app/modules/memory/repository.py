"""``memory`` 模块数据访问层（断言 / 证据 / 冲突 / 修订 / 变更流 / 删除日志）。

设计约束：

* **身份强制注入**：仓储在构造时从 :class:`RequestContext` 取 ``user_id``，
  每个方法都只使用该值；不存在「传入别的 user_id」的入口。
* **fail-closed**：所有按 id 的读取同时带 ``user_id`` 过滤，归属不符或已软删
  一律返回 ``None``（空列表），由上层转 404，防资源枚举。
* **变更流全局单调**：``change_seq`` 跨用户单序列（契约 A.3/A.5）。PostgreSQL
  用 ``memory_change_seq_seq``（``nextval``）；SQLite 用事务内 ``MAX+1``，
  **仅供开发与测试**（SQLite 写事务串行化，不适用于生产并发）。
* 仓储只做 SQL 访问，不实现状态机、证据门与业务校验（那些在 service 层）。
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.errors import NotFound, Unauthorized
from app.modules.memory.models import (
    MemoryAssertion,
    MemoryChangeFeed,
    MemoryConflict,
    MemoryDeletionLog,
    MemoryEvidence,
    MemoryRevision,
)


class MemoryRepository:
    """一个工作单元内的账号级仓储；``user_id`` 在构造时锁定。"""

    def __init__(self, session: AsyncSession, ctx: RequestContext) -> None:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要用户身份")
        self.session = session
        self.ctx = ctx
        self.user_id: UUID = ctx.user_id

    # ------------------------------------------------------------------ 断言
    async def get_assertion(
        self,
        assertion_id: UUID,
        *,
        include_deleted: bool = False,
    ) -> MemoryAssertion | None:
        conditions = [
            MemoryAssertion.id == assertion_id,
            MemoryAssertion.user_id == self.user_id,
        ]
        if not include_deleted:
            conditions.append(MemoryAssertion.deleted_at.is_(None))
        stmt = select(MemoryAssertion).where(*conditions)
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def find_current_accepted(
        self,
        *,
        subject_key: str,
        predicate: str,
    ) -> MemoryAssertion | None:
        """I3 槽位查询：同主体/谓词的当前有效 accepted 断言。"""

        stmt = select(MemoryAssertion).where(
            MemoryAssertion.user_id == self.user_id,
            MemoryAssertion.subject_key == subject_key,
            MemoryAssertion.predicate == predicate,
            MemoryAssertion.status == "accepted",
            MemoryAssertion.valid_to.is_(None),
            MemoryAssertion.deleted_at.is_(None),
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_assertions(
        self,
        *,
        status: str | None = None,
        assertion_type: str | None = None,
        fact_type: str | None = None,
        subject_key: str | None = None,
        subject_type: str | None = None,
        subject_id: str | None = None,
        academic_subject: str | None = None,
        predicate: str | None = None,
        valid_at: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
        include_deleted: bool = False,
    ) -> tuple[list[MemoryAssertion], int]:
        conditions = [MemoryAssertion.user_id == self.user_id]
        if not include_deleted:
            conditions.append(MemoryAssertion.deleted_at.is_(None))
        if status is not None:
            conditions.append(MemoryAssertion.status == status)
        if assertion_type is not None:
            conditions.append(MemoryAssertion.assertion_type == assertion_type)
        if fact_type is not None:
            conditions.append(MemoryAssertion.fact_type == fact_type)
        if subject_key is not None:
            conditions.append(MemoryAssertion.subject_key == subject_key)
        if subject_type is not None:
            conditions.append(MemoryAssertion.subject_type == subject_type)
        if subject_id is not None:
            conditions.append(MemoryAssertion.subject_id == subject_id)
        if academic_subject is not None:
            conditions.append(MemoryAssertion.academic_subject == academic_subject)
        if predicate is not None:
            conditions.append(MemoryAssertion.predicate == predicate)
        if valid_at is not None:
            conditions.append(MemoryAssertion.valid_from <= valid_at)
            conditions.append(
                or_(
                    MemoryAssertion.valid_to.is_(None),
                    MemoryAssertion.valid_to > valid_at,
                )
            )
        total = (
            await self.session.execute(
                select(func.count()).select_from(MemoryAssertion).where(*conditions)
            )
        ).scalar_one()
        rows = (
            (
                await self.session.execute(
                    select(MemoryAssertion)
                    .where(*conditions)
                    .order_by(
                        MemoryAssertion.recorded_at.desc(),
                        MemoryAssertion.id.desc(),
                    )
                    .limit(max(1, min(int(limit), 200)))
                    .offset(max(0, int(offset)))
                )
            )
            .scalars()
            .all()
        )
        return list(rows), int(total)

    async def add_assertion(self, assertion: MemoryAssertion) -> MemoryAssertion:
        self._require_owner(assertion.user_id)
        self.session.add(assertion)
        await self.session.flush()
        return assertion

    # ------------------------------------------------------------------ 证据
    async def list_evidence(
        self,
        assertion_id: UUID,
        *,
        roles: tuple[str, ...] | None = None,
    ) -> list[MemoryEvidence]:
        # 先确认断言属于当前账号；否则表现为「不存在」。
        if await self.get_assertion(assertion_id) is None:
            return []
        conditions = [
            MemoryEvidence.assertion_id == assertion_id,
            MemoryEvidence.user_id == self.user_id,
        ]
        if roles:
            conditions.append(MemoryEvidence.evidence_role.in_(roles))
        stmt = select(MemoryEvidence).where(*conditions).order_by(
            MemoryEvidence.position.asc().nulls_last(),
            MemoryEvidence.created_at.asc(),
            MemoryEvidence.id.asc(),
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def add_evidence(self, evidence: MemoryEvidence) -> MemoryEvidence:
        self._require_owner(evidence.user_id)
        self.session.add(evidence)
        await self.session.flush()
        return evidence

    async def ensure_event_evidence(
        self,
        assertion_id: UUID,
        event_ids: Sequence[UUID | str],
    ) -> list[MemoryEvidence]:
        """为断言补齐 ``attempt_event`` 证据行（``(assertion_id, event_id)`` 去重）。

        幂等：已存在的证据不再插入（不依赖新唯一索引，只做查询判重），因此
        创建路径、镜像补建与历史回填可以重复调用。归档路径不调用本方法删除
        任何证据（历史保留）。
        """

        parsed: list[UUID] = []
        seen: set[UUID] = set()
        for raw in event_ids:
            try:
                value = raw if isinstance(raw, UUID) else UUID(str(raw))
            except (ValueError, TypeError, AttributeError):
                continue
            if value in seen:
                continue
            seen.add(value)
            parsed.append(value)
        if not parsed:
            return []

        existing = set(
            (
                await self.session.execute(
                    select(MemoryEvidence.event_id).where(
                        MemoryEvidence.assertion_id == assertion_id,
                        MemoryEvidence.event_id.in_(parsed),
                    )
                )
            )
            .scalars()
            .all()
        )
        created: list[MemoryEvidence] = []
        for position, event_id in enumerate(parsed):
            if event_id in existing:
                continue
            evidence = MemoryEvidence(
                assertion_id=assertion_id,
                user_id=self.user_id,
                source_kind="attempt_event",
                event_id=event_id,
                evidence_role="supports",
                position=position,
                status="valid",
            )
            self.session.add(evidence)
            created.append(evidence)
        if created:
            await self.session.flush()
        return created

    # ------------------------------------------------------------------ 冲突
    async def get_conflict(self, conflict_id: UUID) -> MemoryConflict | None:
        stmt = select(MemoryConflict).where(
            MemoryConflict.id == conflict_id,
            MemoryConflict.user_id == self.user_id,
        )
        return (await self.session.execute(stmt)).scalar_one_or_none()

    async def list_conflicts(
        self,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MemoryConflict]:
        conditions = [MemoryConflict.user_id == self.user_id]
        if status is not None:
            conditions.append(MemoryConflict.status == status)
        stmt = (
            select(MemoryConflict)
            .where(*conditions)
            .order_by(MemoryConflict.detected_at.desc(), MemoryConflict.id.desc())
            .limit(max(1, min(int(limit), 200)))
            .offset(max(0, int(offset)))
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def add_conflict(self, conflict: MemoryConflict) -> MemoryConflict:
        self._require_owner(conflict.user_id)
        self.session.add(conflict)
        await self.session.flush()
        return conflict

    # ------------------------------------------------------------------ 修订
    async def list_revisions(self, assertion_id: UUID) -> list[MemoryRevision]:
        if await self.get_assertion(assertion_id) is None:
            return []
        stmt = (
            select(MemoryRevision)
            .where(MemoryRevision.assertion_id == assertion_id)
            .order_by(MemoryRevision.revision_no.asc())
        )
        return list((await self.session.execute(stmt)).scalars().all())

    async def add_revision(self, revision: MemoryRevision) -> MemoryRevision:
        """追加一条修订；调用方必须先确认断言属于当前账号。"""

        if await self.get_assertion(revision.assertion_id) is None:
            raise NotFound("memory_assertion_not_found", "记忆断言不存在")
        self.session.add(revision)
        await self.session.flush()
        return revision

    # ---------------------------------------------------------------- 变更流
    async def next_change_seq(self) -> int:
        """分配全局单调 ``change_seq``（允许空洞，但绝不重复）。"""

        dialect = self.session.get_bind().dialect.name
        if dialect == "postgresql":
            value = (
                await self.session.execute(
                    text("SELECT nextval('memory_change_seq_seq')")
                )
            ).scalar_one()
            return int(value)
        # SQLite（开发/测试）：同一事务内 MAX+1；写事务串行化，因此无并发争用。
        current = (
            await self.session.execute(
                select(func.coalesce(func.max(MemoryChangeFeed.change_seq), 0))
            )
        ).scalar_one()
        return int(current) + 1

    async def append_change(
        self,
        *,
        kind: str,
        target_type: str,
        target_id: UUID | None = None,
        target_version: int | None = None,
        effective_at: datetime | None = None,
        detail: dict[str, object] | None = None,
    ) -> MemoryChangeFeed:
        change = MemoryChangeFeed(
            user_id=self.user_id,
            change_seq=await self.next_change_seq(),
            kind=kind,
            target_type=target_type,
            target_id=target_id,
            target_version=target_version,
            detail=dict(detail or {}),
        )
        if effective_at is not None:
            change.effective_at = effective_at
        self.session.add(change)
        await self.session.flush()
        return change

    async def list_changes(
        self,
        *,
        after_seq: int = 0,
        kinds: tuple[str, ...] | None = None,
        limit: int = 100,
    ) -> list[MemoryChangeFeed]:
        """账号级变更流（``change_seq`` 升序）。

        跨用户拉取（``actor_type=job``，MR-5）不在本仓储的账号级入口内；需要时
        由上层用独立作业查询追加。这里始终带 ``user_id`` 过滤，保持隔离红线。
        """

        conditions = [
            MemoryChangeFeed.user_id == self.user_id,
            MemoryChangeFeed.change_seq > int(after_seq),
        ]
        if kinds:
            conditions.append(MemoryChangeFeed.kind.in_(kinds))
        stmt = (
            select(MemoryChangeFeed)
            .where(*conditions)
            .order_by(MemoryChangeFeed.change_seq.asc())
            .limit(max(1, min(int(limit), 500)))
        )
        return list((await self.session.execute(stmt)).scalars().all())

    # -------------------------------------------------------------- 删除日志
    async def add_deletion_log(
        self,
        *,
        target_type: str,
        request_kind: str,
        reason: str,
        requested_by: str,
        target_id: UUID | None = None,
        scope: dict[str, object] | None = None,
        detail: dict[str, object] | None = None,
        effective_at: datetime | None = None,
        backup_purge_due: datetime | None = None,
        residual_risk: str | None = None,
    ) -> MemoryDeletionLog:
        entry = MemoryDeletionLog(
            user_id=self.user_id,
            target_type=target_type,
            target_id=target_id,
            request_kind=request_kind,
            requested_by=requested_by,
            reason=reason,
            scope=dict(scope or {}),
            detail=dict(detail or {}),
            effective_at=effective_at,
            backup_purge_due=backup_purge_due,
            residual_risk=residual_risk,
        )
        self.session.add(entry)
        await self.session.flush()
        return entry

    async def list_deletion_logs(
        self,
        *,
        target_type: str | None = None,
        target_id: UUID | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[MemoryDeletionLog]:
        conditions = [MemoryDeletionLog.user_id == self.user_id]
        if target_type is not None:
            conditions.append(MemoryDeletionLog.target_type == target_type)
        if target_id is not None:
            conditions.append(MemoryDeletionLog.target_id == target_id)
        stmt = (
            select(MemoryDeletionLog)
            .where(*conditions)
            .order_by(
                MemoryDeletionLog.requested_at.desc(),
                MemoryDeletionLog.id.desc(),
            )
            .limit(max(1, min(int(limit), 200)))
            .offset(max(0, int(offset)))
        )
        return list((await self.session.execute(stmt)).scalars().all())

    # ---------------------------------------------------------------- helpers
    def _require_owner(self, user_id: UUID) -> None:
        if user_id != self.user_id:
            raise Unauthorized("user_required", "仓储不允许写入其他账号的数据")


__all__ = ["MemoryRepository"]
