"""``memory`` 模块服务实现（唯一写入口，强制证据校验 + 修订/变更流）。

写入三连（任一失败即 422 ``evidence_required``）：

1. ``source_event_ids`` 归一化后非空；
2. 每个 id 都能在同库 ``attempt_events``（只读 Core 镜像）里查到；
3. 这些事件必须属于**当前账号**（账号级记忆不得引用别人的证据）。

通过后事实落 ``user_memory_facts``；``space_id`` 只记录来源。创建是**幂等**的：
同一账号 + 同 ``fact_type`` + 同内容哈希 + 同证据哈希的 active 事实已存在时直接
返回旧行（API 回 200）。幂等由 DB 部分唯一索引
``uq_user_memory_facts_active_dedupe`` 兜底（R4）：先算哈希再插入，撞索引时回读
胜者，不再「取全部候选行再比 Python 集合」。归档同样幂等。

一致性（阶段 2 D）：新建/归档在**同一事务**内写治理表——

* ``memory_assertion``：旧事实的镜像行（``id`` = ``fact.id``，
  ``legacy_fact_id`` = ``fact.id``，``status`` 随旧表 active/accepted 映射）；
* ``memory_evidence``：镜像行按 ``source_event_ids`` 逐个写入
  ``source_kind='attempt_event'`` / ``evidence_role='supports'`` / ``status='valid'``
  的证据（按 ``assertion_id + event_id`` 去重，归档不删证据）；
* ``memory_revision``：``create`` / ``archive``，``snapshot`` 内记录
  ``{"before": ..., "after": ...}`` 前后快照；
* ``memory_change_feed``：``assertion_created`` / ``assertion_archived``，全局
  ``change_seq``（SQLite 事务内 ``MAX+1``，仅供开发/测试）。

重复提交与重复归档**不写**第二条修订/变更。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, NotFound, Unauthorized, ValidationFailed
from app.modules.memory.contracts import MemoryFactView, MemoryService
from app.modules.memory.models import (
    ATTEMPT_EVENTS_READ,
    MEMORY_FACT_STATUSES,
    MemoryAssertion,
    MemoryEvidence,
    MemoryRevision,
    UserMemoryFact,
)
from app.modules.memory.repository import MemoryRepository
from app.modules.memory.subject_scope import (
    SCOPE_KNOWLEDGE_POINT,
    SCOPE_SUBJECT,
    normalize_academic_subject,
    validate_subject_write,
)
from app.modules.memory.summary.staleness import mark_summaries_stale

#: 证据缺失/伪造/越权时的统一错误码（任务书固定 422）。
EVIDENCE_REQUIRED = "evidence_required"

#: ``fact_type`` → ``memory_assertion.assertion_type``（契约只允许 5 个值）。
_ASSERTION_TYPE_BY_FACT_TYPE: dict[str, str] = {
    "preference": "preference",
    "goal": "goal",
    "habit": "observation",
    "constraint": "fact",
    "difficulty": "observation",
    "style": "observation",
    "other": "fact",
}
#: ``fact_type`` → 新写入用的受控谓词；未知 slug 落 ``legacy:<slug>``。
_PREDICATE_BY_FACT_TYPE: dict[str, str] = {
    "preference": "prefers",
    "goal": "aims_for",
    "habit": "has_habit",
    "constraint": "constrained_by",
    "difficulty": "difficulty_in",
    "style": "learning_style",
    "other": "noted",
}


def _normalize_ids(values: Iterable[UUID | str] | None) -> list[UUID]:
    """去重 + 保序 + 剔除非法值（非法值由调用方按「缺失」处理）。"""

    seen: set[UUID] = set()
    result: list[UUID] = []
    for value in values or ():
        try:
            parsed = value if isinstance(value, UUID) else UUID(str(value))
        except (ValueError, TypeError, AttributeError):
            continue
        if parsed in seen:
            continue
        seen.add(parsed)
        result.append(parsed)
    return result


def _normalize_content(content: str) -> str:
    """内容归一化口径：NFKC + 去首尾空白 + 折叠内部连续空白。"""

    return " ".join(unicodedata.normalize("NFKC", content).split())


def _content_hash(content: str) -> str:
    return hashlib.sha256(_normalize_content(content).encode("utf-8")).hexdigest()


def _evidence_hash(event_ids: Iterable[UUID | str]) -> str:
    """证据集合哈希：先按字符串排序再拼接，集合相同则哈希相同。"""

    material = "\x00".join(sorted(str(item) for item in event_ids))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _legacy_subject_key(
    fact_type: str, content: str, event_ids: Iterable[UUID | str]
) -> str:
    """旧接口写入行的 I3 主体键（``fact_type + 内容 + 证据集合`` 的哈希）。

    与旧 service 的幂等判定同构：同内容不同证据 ⇒ 不同槽位 ⇒ 两条断言并存。
    """

    material = "\x00".join(
        (
            fact_type,
            _normalize_content(content),
            ",".join(sorted(str(item) for item in event_ids)),
        )
    )
    return "legacy:" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def build_legacy_assertion(fact: UserMemoryFact) -> MemoryAssertion:
    """旧事实的治理表镜像行（修订/变更流的 FK 父行）。

    唯一映射入口：``service.create_fact`` 与 ``scripts.backfill_memory_assertions``
    共用，确保两条路径得到同一 ``subject_key`` / 同一字段口径。
    """

    predicate = _PREDICATE_BY_FACT_TYPE.get(fact.fact_type)
    if predicate is None:
        predicate = f"legacy:{fact.fact_type}"
    return MemoryAssertion(
        id=fact.id,
        user_id=fact.user_id,
        space_id=fact.space_id,
        assertion_type=_ASSERTION_TYPE_BY_FACT_TYPE.get(fact.fact_type, "fact"),
        origin_type="user_stated",
        authority_level="self_report",
        subject_type="user",
        subject_id=str(fact.user_id),
        subject_key=_legacy_subject_key(
            fact.fact_type, fact.content, fact.source_event_ids or ()
        ),
        predicate=predicate,
        object_value=fact.content,
        object_type="text",
        content=fact.content,
        fact_type=fact.fact_type,
        confidence=float(fact.confidence),
        status="accepted" if fact.status == "active" else fact.status,
        created_by="user",
        legacy_fact_id=fact.id,
    )


def _assertion_snapshot(assertion: MemoryAssertion) -> dict[str, object]:
    """可 JSON 序列化的断言快照（只含稳定列，不读 server default 时间）。"""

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
        "legacy_fact_id": (
            None if assertion.legacy_fact_id is None else str(assertion.legacy_fact_id)
        ),
        "created_by": assertion.created_by,
    }


def _checksum(payload: dict[str, object]) -> str:
    material = json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SourceEventView:
    """``attempt_events`` 只读投影（回查用；``user_id`` 仅内部校验，不对外）。"""

    attempt_id: UUID
    user_id: UUID
    space_id: UUID
    question_id: UUID
    knowledge_point_id: UUID | None
    knowledge_point_ids: tuple[str, ...]
    evidence_type: str
    is_correct: bool
    created_at: datetime


class SqlMemoryService(MemoryService):
    """SQLAlchemy 实现；进程内单例，由 ``module.startup`` 注册。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _require_user(ctx: RequestContext) -> UUID:
        if ctx.user_id is None:
            raise Unauthorized("user_required", "该接口需要用户身份")
        return ctx.user_id

    @staticmethod
    def _to_view(fact: UserMemoryFact) -> MemoryFactView:
        return MemoryFactView(
            fact_id=fact.id,
            user_id=fact.user_id,
            space_id=fact.space_id,
            fact_type=fact.fact_type,
            content=fact.content,
            confidence=float(fact.confidence),
            source_event_ids=tuple(
                UUID(str(value)) for value in (fact.source_event_ids or ())
            ),
            status=fact.status,
            created_at=fact.created_at,
            updated_at=fact.updated_at,
        )

    async def _load_events(
        self,
        session: AsyncSession,
        event_ids: Sequence[UUID],
    ) -> dict[UUID, SourceEventView]:
        if not event_ids:
            return {}
        table = ATTEMPT_EVENTS_READ
        rows = (
            await session.execute(
                select(
                    table.c.attempt_id,
                    table.c.space_id,
                    table.c.user_id,
                    table.c.question_id,
                    table.c.knowledge_point_id,
                    table.c.knowledge_point_ids,
                    table.c.evidence_type,
                    table.c.is_correct,
                    table.c.created_at,
                ).where(table.c.attempt_id.in_(list(event_ids)))
            )
        ).all()
        events: dict[UUID, SourceEventView] = {}
        for row in rows:
            events[row.attempt_id] = SourceEventView(
                attempt_id=row.attempt_id,
                user_id=row.user_id,
                space_id=row.space_id,
                question_id=row.question_id,
                knowledge_point_id=row.knowledge_point_id,
                knowledge_point_ids=tuple(row.knowledge_point_ids or ()),
                evidence_type=row.evidence_type,
                is_correct=bool(row.is_correct),
                created_at=row.created_at,
            )
        return events

    async def _validate_sources(
        self,
        session: AsyncSession,
        user_id: UUID,
        event_ids: Sequence[UUID],
    ) -> dict[UUID, SourceEventView]:
        """证据校验：非空 + 存在 + 归属本账号；任一失败抛 422。"""

        normalized = list(event_ids)
        if not normalized:
            raise ValidationFailed(
                EVIDENCE_REQUIRED,
                "记忆断言必须引用至少一条证据事件（source_event_ids 不能为空）",
                details={"reason": "empty_source_event_ids"},
            )
        events = await self._load_events(session, normalized)
        missing = [str(item) for item in normalized if item not in events]
        foreign = [
            str(item)
            for item in normalized
            if item in events and events[item].user_id != user_id
        ]
        if missing or foreign:
            reason = "unknown_source_event_ids" if missing else "foreign_source_event_ids"
            raise ValidationFailed(
                EVIDENCE_REQUIRED,
                "source_event_ids 必须全部是当前账号在 attempt_events 中可查的证据",
                details={
                    "reason": reason,
                    "missing": missing,
                    "foreign": foreign,
                },
            )
        return events

    async def _load_owned(
        self,
        session: AsyncSession,
        ctx: RequestContext,
        fact_id: UUID,
    ) -> UserMemoryFact:
        user_id = self._require_user(ctx)
        fact = await session.get(UserMemoryFact, fact_id)
        if fact is None or fact.user_id != user_id:
            raise NotFound("memory_fact_not_found", "记忆断言不存在")
        # 软删在治理表上表达（deleted_at），旧表只能看到 status=archived；
        # 契约 A.4 要求 deleted_at 非空即对一切读取不可见，旧接口也必须隐藏。
        assertion = await session.get(MemoryAssertion, fact.id)
        if (
            assertion is not None
            and assertion.user_id == user_id
            and assertion.deleted_at is not None
        ):
            raise NotFound("memory_fact_not_found", "记忆断言不存在")
        return fact

    @staticmethod
    async def _find_active_fact(
        session: AsyncSession,
        user_id: UUID,
        fact_type: str,
        content_hash: str,
        evidence_hash: str,
    ) -> UserMemoryFact | None:
        """幂等槽位回查（与部分唯一索引的键逐列一致）。"""

        stmt = (
            select(UserMemoryFact)
            .where(
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.fact_type == fact_type,
                UserMemoryFact.content_hash == content_hash,
                UserMemoryFact.evidence_hash == evidence_hash,
                UserMemoryFact.status == "active",
            )
            .order_by(
                UserMemoryFact.created_at.desc(),
                UserMemoryFact.id.desc(),
            )
            .limit(1)
        )
        return (await session.execute(stmt)).scalars().first()

    @staticmethod
    async def _ensure_assertion(
        session: AsyncSession,
        repo: MemoryRepository,
        fact: UserMemoryFact,
    ) -> MemoryAssertion:
        """取旧事实的镜像断言；历史行（阶段 2 之前）缺失时补建。"""

        assertion = await session.get(MemoryAssertion, fact.id)
        if assertion is not None:
            return assertion
        assertion = build_legacy_assertion(fact)
        await repo.add_assertion(assertion)
        await repo.ensure_event_evidence(
            assertion.id, _normalize_ids(fact.source_event_ids)
        )
        return assertion

    @staticmethod
    async def _append_revision(
        session: AsyncSession,
        repo: MemoryRepository,
        assertion: MemoryAssertion,
        change_type: str,
        *,
        before: dict[str, object] | None,
        request_id: str | None,
    ) -> MemoryRevision:
        last_no = (
            await session.execute(
                select(func.coalesce(func.max(MemoryRevision.revision_no), 0)).where(
                    MemoryRevision.assertion_id == assertion.id
                )
            )
        ).scalar_one()
        snapshot: dict[str, object] = {
            "before": before,
            "after": _assertion_snapshot(assertion),
        }
        revision = MemoryRevision(
            assertion_id=assertion.id,
            revision_no=int(last_no) + 1,
            change_type=change_type,
            snapshot=snapshot,
            changed_by="user",
            actor_type="user",
            request_id=request_id or None,
            checksum=_checksum(snapshot),
        )
        return await repo.add_revision(revision)

    @staticmethod
    async def _same_assertion(
        session: AsyncSession,
        assertion: MemoryAssertion,
        content: str,
        event_ids: Sequence[UUID],
    ) -> bool:
        """I3 幂等判定：内容归一化相同且有效证据集合相同。"""

        if _normalize_content(assertion.content) != _normalize_content(content):
            return False
        existing = set(
            (
                await session.execute(
                    select(MemoryEvidence.event_id).where(
                        MemoryEvidence.assertion_id == assertion.id,
                        MemoryEvidence.user_id == assertion.user_id,
                        MemoryEvidence.status == "valid",
                        MemoryEvidence.event_id.is_not(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        return existing == set(event_ids)

    # ------------------------------------------------------------------- write
    async def create_assertion(
        self,
        ctx: RequestContext,
        *,
        scope: str,
        academic_subject: str,
        knowledge_point_id: UUID | None = None,
        fact_type: str,
        predicate: str,
        content: str,
        confidence: float = 0.5,
        source_event_ids: Sequence[UUID] | None = None,
    ) -> tuple[MemoryAssertion, bool]:
        """写入学科级 / 知识点级断言；返回 ``(assertion, created)``。

        只写治理表（``memory_assertion`` / ``memory_evidence`` /
        ``memory_revision`` / ``memory_change_feed``），**不写**旧表
        ``user_memory_facts``。证据三连与 ``create_fact`` 共用同一校验，
        错误码仍是 422 ``evidence_required``。
        """

        user_id = self._require_user(ctx)
        subject = normalize_academic_subject(academic_subject)
        validate_subject_write(
            scope=scope,
            fact_type=fact_type,
            predicate=predicate,
            knowledge_point_id=knowledge_point_id,
        )
        text = content.strip()
        if not text:
            raise ValidationFailed("validation_failed", "content 不能为空")
        normalized = _normalize_ids(source_event_ids)

        if scope == SCOPE_SUBJECT:
            subject_type = "subject"
            subject_id = subject
            subject_key = f"subject:{subject}"
        else:
            subject_type = "knowledge_point"
            subject_id = str(knowledge_point_id)
            subject_key = f"knowledge_point:{knowledge_point_id}"

        try:
            async with self._db.session() as session:
                # 1) 证据强约束原样复用：非空 + 存在 + 归属本账号。
                events = await self._validate_sources(session, user_id, normalized)
                # 2) 知识点级附加校验：至少一条证据属于目标知识点。
                if scope == SCOPE_KNOWLEDGE_POINT:
                    target = str(knowledge_point_id)
                    matched = any(
                        event.knowledge_point_id == knowledge_point_id
                        or target in event.knowledge_point_ids
                        for event in events.values()
                    )
                    if not matched:
                        raise ValidationFailed(
                            "validation_failed",
                            "知识点级断言必须至少有 1 条证据属于该知识点",
                            details={
                                "reason": "knowledge_point_evidence_mismatch",
                            },
                        )

                repo = MemoryRepository(session, ctx)
                # 3) I3 幂等 / 冲突（DB 部分唯一索引仍兜底并发）。
                existing = await repo.find_current_accepted(
                    subject_key=subject_key, predicate=predicate
                )
                if existing is not None:
                    if await self._same_assertion(
                        session, existing, text, normalized
                    ):
                        return existing, False
                    raise Conflict(
                        "slot_occupied",
                        "同主体/谓词已有另一条当前有效断言",
                        details={"occupied_by": str(existing.id)},
                    )

                assertion = MemoryAssertion(
                    user_id=user_id,
                    space_id=ctx.space_id,
                    assertion_type=_ASSERTION_TYPE_BY_FACT_TYPE[fact_type],
                    origin_type="user_stated",
                    authority_level="self_report",
                    subject_type=subject_type,
                    subject_id=subject_id,
                    academic_subject=subject,
                    subject_key=subject_key,
                    predicate=predicate,
                    object_value=text,
                    object_type="text",
                    content=text,
                    fact_type=fact_type,
                    confidence=float(confidence),
                    status="accepted",
                    version=1,
                    created_by="user",
                )
                await repo.add_assertion(assertion)
                await repo.ensure_event_evidence(assertion.id, normalized)
                await self._append_revision(
                    session,
                    repo,
                    assertion,
                    "create",
                    before=None,
                    request_id=ctx.request_id,
                )
                await repo.append_change(
                    kind="assertion_created",
                    target_type="assertion",
                    target_id=assertion.id,
                    target_version=assertion.version,
                    detail={
                        "subject_type": subject_type,
                        "subject_key": subject_key,
                        "academic_subject": subject,
                        "source_event_ids": [str(item) for item in normalized],
                    },
                )
                # 阶段 5B：断言变化 → 账号级 + 该学科摘要置 stale。
                await mark_summaries_stale(session, user_id, academic_subject=subject)
                await session.refresh(assertion)
                return assertion, True
        except IntegrityError:
            # 并发撞 I3 部分唯一索引：回读胜者，同内容+同证据 → 200 幂等；
            # 不同内容 → 409 slot_occupied。
            async with self._db.session() as session:
                repo = MemoryRepository(session, ctx)
                existing = await repo.find_current_accepted(
                    subject_key=subject_key, predicate=predicate
                )
                if existing is not None:
                    if await self._same_assertion(
                        session, existing, text, normalized
                    ):
                        return existing, False
                    raise Conflict(
                        "slot_occupied",
                        "同主体/谓词已有另一条当前有效断言",
                        details={"occupied_by": str(existing.id)},
                    )
            raise

    async def create_fact(
        self,
        ctx: RequestContext,
        *,
        fact_type: str,
        content: str,
        confidence: float,
        source_event_ids: Sequence[UUID] | None,
    ) -> tuple[UserMemoryFact, bool]:
        """返回 ``(fact, created)``；重复提交同一条断言时 ``created=False``。"""

        user_id = self._require_user(ctx)
        normalized = _normalize_ids(source_event_ids)
        content_hash = _content_hash(content)
        evidence_hash = _evidence_hash(normalized)

        try:
            async with self._db.session() as session:
                await self._validate_sources(session, user_id, normalized)
                existing = await self._find_active_fact(
                    session, user_id, fact_type, content_hash, evidence_hash
                )
                if existing is not None:
                    return existing, False

                fact = UserMemoryFact(
                    user_id=user_id,
                    space_id=ctx.space_id,
                    fact_type=fact_type,
                    content=content,
                    source_event_ids=[str(item) for item in normalized],
                    content_hash=content_hash,
                    evidence_hash=evidence_hash,
                    confidence=float(confidence),
                    status="active",
                )
                session.add(fact)
                await session.flush()
                await session.refresh(fact)

                repo = MemoryRepository(session, ctx)
                assertion = build_legacy_assertion(fact)
                await repo.add_assertion(assertion)
                await repo.ensure_event_evidence(assertion.id, normalized)
                await self._append_revision(
                    session,
                    repo,
                    assertion,
                    "create",
                    before=None,
                    request_id=ctx.request_id,
                )
                await repo.append_change(
                    kind="assertion_created",
                    target_type="assertion",
                    target_id=fact.id,
                    target_version=assertion.version,
                    detail={
                        "legacy_fact_id": str(fact.id),
                        "source_event_ids": [str(item) for item in normalized],
                    },
                )
                # 阶段 5B：账号级事实变化 → 账号级摘要置 stale。
                await mark_summaries_stale(session, user_id)
                return fact, True
        except IntegrityError:
            # 并发撞部分唯一索引：回读胜者，保持 200 幂等语义（不重复写修订/变更）。
            async with self._db.session() as session:
                existing = await self._find_active_fact(
                    session, user_id, fact_type, content_hash, evidence_hash
                )
                if existing is not None:
                    return existing, False
            raise

    async def archive_fact(
        self,
        ctx: RequestContext,
        fact_id: UUID,
    ) -> UserMemoryFact:
        async with self._db.session() as session:
            fact = await self._load_owned(session, ctx, fact_id)
            if fact.status == "archived":
                return fact

            repo = MemoryRepository(session, ctx)
            assertion = await self._ensure_assertion(session, repo, fact)
            before = _assertion_snapshot(assertion)

            fact.status = "archived"
            await session.flush()
            assertion.status = "archived"
            if assertion.valid_to is None:
                assertion.valid_to = datetime.now(UTC)
            assertion.updated_by = "user"
            await session.flush()

            await self._append_revision(
                session,
                repo,
                assertion,
                "archive",
                before=before,
                request_id=ctx.request_id,
            )
            await repo.append_change(
                kind="assertion_archived",
                target_type="assertion",
                target_id=fact.id,
                target_version=assertion.version,
                detail={"legacy_fact_id": str(fact.id)},
            )
            # 阶段 5B：归档 → 账号级 + 该断言学科摘要置 stale。
            await mark_summaries_stale(
                session, repo.user_id, academic_subject=assertion.academic_subject
            )
            await session.refresh(fact)
            return fact

    # -------------------------------------------------------------------- read
    async def list_facts(
        self,
        ctx: RequestContext,
        *,
        fact_type: str | None = None,
        status: str = "active",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[MemoryFactView], int]:
        """契约实现：账号级列表投影 + 总数（HTTP 层与 ``list_fact_views`` 共用）。"""
        user_id = self._require_user(ctx)
        if status not in MEMORY_FACT_STATUSES:
            raise ValidationFailed(
                "invalid_status",
                f"status 必须是 {MEMORY_FACT_STATUSES} 之一",
                details={"allowed": list(MEMORY_FACT_STATUSES)},
            )
        conditions = [
            UserMemoryFact.user_id == user_id,
            UserMemoryFact.status == status,
        ]
        if fact_type is not None:
            conditions.append(UserMemoryFact.fact_type == fact_type)
        # 与治理表可见性对齐（旧表只有 active/archived，无法表达软删/失效）：
        # * active：隐藏已软删、以及源删除传播后 valid_to 非空的失效断言；
        # * archived：只隐藏已软删行（归档本身 valid_to 非空，不能一并过滤）。
        hidden = exists().where(
            MemoryAssertion.id == UserMemoryFact.id,
            MemoryAssertion.user_id == user_id,
        )
        if status == "active":
            hidden = hidden.where(
                or_(
                    MemoryAssertion.deleted_at.is_not(None),
                    MemoryAssertion.valid_to.is_not(None),
                )
            )
        else:
            hidden = hidden.where(MemoryAssertion.deleted_at.is_not(None))
        conditions.append(~hidden)
        async with self._db.session() as session:
            total = (
                await session.execute(
                    select(func.count())
                    .select_from(UserMemoryFact)
                    .where(*conditions)
                )
            ).scalar_one()
            rows = (
                (
                    await session.execute(
                        select(UserMemoryFact)
                        .where(*conditions)
                        .order_by(
                            UserMemoryFact.created_at.desc(),
                            UserMemoryFact.id.desc(),
                        )
                        .limit(max(1, min(int(limit), 200)))
                        .offset(max(0, int(offset)))
                    )
                )
                .scalars()
                .all()
            )
        return [self._to_view(row) for row in rows], int(total)

    async def list_fact_views(
        self,
        ctx: RequestContext,
        *,
        fact_type: str | None = None,
        status: str = "active",
    ) -> list[MemoryFactView]:
        """``list_facts`` 的兼容别名（同一查询，不分页，只取投影列表）。"""

        views, _ = await self.list_facts(
            ctx,
            fact_type=fact_type,
            status=status,
            limit=200,
            offset=0,
        )
        return views

    async def get_sources(
        self,
        ctx: RequestContext,
        fact_id: UUID,
    ) -> tuple[UserMemoryFact, list[SourceEventView]]:
        """回查证据事件；按 ``created_at`` 升序返回（承诺过的证据链顺序）。"""

        async with self._db.session() as session:
            fact = await self._load_owned(session, ctx, fact_id)
            event_ids = _normalize_ids(fact.source_event_ids)
            events = await self._load_events(session, event_ids)
        ordered = [events[item] for item in event_ids if item in events]
        ordered.sort(key=lambda event: (event.created_at, event.attempt_id))
        return fact, ordered


__all__ = [
    "EVIDENCE_REQUIRED",
    "SourceEventView",
    "SqlMemoryService",
    "build_legacy_assertion",
]
