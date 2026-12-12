"""``DocumentPipeline`` — the only mapping from raw source to structured chunks.

Design rules enforced here (project book 7.2 / DOMAIN_MAP §7.4):

* The web request only validates, creates ``source_documents``/``parse_tasks``
  and returns a ``task_id``; all external work happens in :meth:`process_task`,
  which is a single idempotent advance driven by ``BackgroundTasks`` or
  ``python -m app.modules.ingestion.worker``.
* One active task per ``(document, parse_generation)``: the idempotency key and
  a partial unique index make duplicate submission a database error, and
  :meth:`enqueue` reuses the existing row instead of creating a second one.
* Every state change goes through :func:`assert_transition`.
* PII scrub is a hard precondition for external providers; the adapter receives
  masked text only. ``pii_policy.allow_external_raw`` is the single explicit
  exception and is off by default.
* Budget checks read the space's ``budget`` section; exceeding it fails the task
  as ``budget_exceeded`` (never silently).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.parse import (
    LOCAL_DOCUMENT_CHANNEL,
    LOCAL_TEXT_CHANNEL,
    ParseProvider,
    ParseProviderRegistry,
    ParseSource,
    ProviderDisabled,
    is_text_source,
    supported_document_mime,
)
from app.kernel.config.registry import ConfigRegistry
from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.document import (
    DocNode,
    DocumentParser,
    ParsedDocument,
    SourceRef,
)
from app.kernel.contracts.llm import EmbedPurpose, LLMClient
from app.kernel.db.database import Database
from app.kernel.errors import Conflict, Forbidden, ValidationFailed
from app.modules.ingestion import repository as repo
from app.modules.ingestion.chunking import build_chunks
from app.modules.ingestion.confirmations import ParseFailureQueue
from app.modules.ingestion.models import ParseTask, SourceDocument
from app.modules.ingestion.options import (
    as_utc,
    backoff_for_attempt,
    budget_policy,
    chunking_policy,
    month_start,
    now_utc,
    parse_policy as configured_parse_policy,
    parse_profile as configured_parse_profile,
    pii_policy,
    polling_policy,
    stage_tag as configured_stage_tag,
)
from app.modules.ingestion.page_type import (
    PAGE_TYPES,
    classify_page_type,
    page_type_rules,
)
from app.modules.ingestion.pii import PiiGate
from app.modules.ingestion.routing import RouteDecision, select_route
from app.modules.ingestion.state import (
    DocumentNotFound,
    EmbeddingUnavailable,
    InvalidTaskTransition,
    ParseFailed,
    ProviderUnavailable,
    TaskNotFound,
    TaskStatus,
    assert_transition,
    is_terminal,
)
from app.modules.ingestion.storage import (
    ObjectStorage,
    build_object_storage,
    object_key,
    storage_key_from_uri,
)
from app.modules.ingestion.upload import assert_upload_allowed
from app.modules.platform.contracts import EgressPolicy, resolve_egress_policy

logger = logging.getLogger(__name__)

_CONTINUE = "continue"
_STOP = "stop"
_MAX_STEPS_PER_CALL = 16

#: 未注册 ``EgressPolicy``（独立单测 / 未装配 platform）时只告警一次。
_EGRESS_FALLBACK_WARNED = False


def _warn_missing_egress_policy() -> None:
    """Log once that the egress gate is missing and this call is let through.

    ``platform.startup`` always binds it in production; the fallback exists only
    so a pipeline constructed in isolation (unit test) keeps working.
    """

    global _EGRESS_FALLBACK_WARNED
    if _EGRESS_FALLBACK_WARNED:
        return
    _EGRESS_FALLBACK_WARNED = True
    logger.warning(
        "EgressPolicy 未注册（platform 模块未启动？）：本次外发按「仅记录日志并放行」降级；"
        "生产启动必须由 platform.startup 绑定 external_egress 白名单"
    )


@dataclass(frozen=True, slots=True)
class TaskSnapshot:
    """Detached view of one parse task (safe to return from a closed session)."""

    id: UUID
    space_id: UUID
    user_id: UUID | None
    document_id: UUID
    parse_generation: int
    channel: str
    status: str
    attempt_count: int
    max_attempts: int
    external_task_id: str | None
    cost_credits: float
    parser_confidence: float | None
    next_poll_at: datetime | None
    last_error: str | None
    payload: dict[str, Any]
    created_at: datetime
    updated_at: datetime

    @classmethod
    def from_task(cls, task: ParseTask) -> "TaskSnapshot":
        return cls(
            id=task.id,
            space_id=task.space_id,
            user_id=task.user_id,
            document_id=task.document_id,
            parse_generation=task.parse_generation,
            channel=task.channel,
            status=task.status,
            attempt_count=task.attempt_count,
            max_attempts=task.max_attempts,
            external_task_id=task.external_task_id,
            cost_credits=float(task.cost_credits or 0.0),
            parser_confidence=task.parser_confidence,
            next_poll_at=as_utc(task.next_poll_at),
            last_error=task.last_error,
            payload=copy.deepcopy(task.payload or {}),
            created_at=as_utc(_loaded(task, "created_at")) or now_utc(),
            updated_at=as_utc(_loaded(task, "updated_at")) or now_utc(),
        )


@dataclass(frozen=True, slots=True)
class DocumentRecord:
    """Detached source-document view used by the API layer."""

    id: UUID
    space_id: UUID
    user_id: UUID | None
    name: str
    mime: str
    size_bytes: int
    sha256: str
    storage_uri: str | None
    status: str
    parse_generation: int
    index_version: int
    metadata: dict[str, Any]
    created_at: datetime
    updated_at: datetime
    reused: bool = False

    @classmethod
    def from_document(cls, document: SourceDocument, *, reused: bool = False) -> "DocumentRecord":
        return cls(
            id=document.id,
            space_id=document.space_id,
            user_id=document.user_id,
            name=document.name,
            mime=document.mime,
            size_bytes=document.size_bytes,
            sha256=document.sha256,
            storage_uri=document.storage_uri,
            status=document.status,
            parse_generation=document.parse_generation,
            index_version=document.index_version,
            metadata=copy.deepcopy(document.doc_metadata or {}),
            created_at=as_utc(_loaded(document, "created_at")) or now_utc(),
            updated_at=as_utc(_loaded(document, "updated_at")) or now_utc(),
            reused=reused,
        )


class DocumentPipeline(DocumentParser):
    """Cloud-routed asynchronous document parsing with a hard PII gate."""

    def __init__(
        self,
        db: Database,
        config: ConfigRegistry,
        *,
        provider_registry: ParseProviderRegistry | None = None,
        provider_overrides: dict[str, ParseProvider] | None = None,
        scrubber: Any | None = None,
        scrubber_resolver: Any | None = None,
        llm_resolver: Any | None = None,
        clock: Any | None = None,
        storage: ObjectStorage | None = None,
        confirmation_resolver: Any | None = None,
    ) -> None:
        self._db = db
        self._config = config
        self._providers = provider_registry or ParseProviderRegistry(config)
        self._provider_overrides = dict(provider_overrides or {})
        self._gate = PiiGate(scrubber=scrubber, resolver=scrubber_resolver)
        self._llm_resolver = llm_resolver
        self._clock = clock or now_utc
        #: Injected store (tests / alternate deployments); otherwise built lazily
        #: per space from ``parse_storage`` so a hot config update is picked up.
        self._storage = storage
        self._storage_by_space: dict[str, ObjectStorage] = {}
        #: Parse failure → pending_confirmation bridge (P0-12). Late-bound so the
        #: platform service may register after ingestion startup.
        self._parse_failures = ParseFailureQueue(confirmation_resolver)

    # ------------------------------------------------------------------ config
    def provider_registry(self) -> ParseProviderRegistry:
        return self._providers

    def object_storage(self, space_id: UUID) -> ObjectStorage:
        """Return the configured object store for one space (cached per space)."""

        if self._storage is not None:
            return self._storage
        cached_key = str(space_id)
        cached = self._storage_by_space.get(cached_key)
        if cached is not None:
            return cached
        storage = build_object_storage(self._config, space_id)
        self._storage_by_space[cached_key] = storage
        return storage

    def parse_config(self, space_id: UUID) -> dict[str, Any]:
        """Effective, secret-free routing/provider/budget view for diagnostics."""

        routing = self._config.get(space_id, "parse_routing", {})
        providers = self._providers.section(space_id)
        budget = budget_policy(self._config, space_id)
        pii = pii_policy(self._config, space_id)
        parse_policy = configured_parse_policy(self._config, space_id)
        provider_rows: list[dict[str, Any]] = []
        for channel, conf in sorted(providers.items()):
            if not isinstance(conf, dict):
                continue
            provider_rows.append(
                {
                    "channel": channel,
                    "enabled": bool(conf.get("enabled", False)),
                    "adapter": conf.get("adapter"),
                    "free_tier": bool(conf.get("free_tier", False)),
                    "capabilities": list(conf.get("capabilities") or []),
                    "formats": list(conf.get("formats") or []),
                    "pricing": conf.get("pricing"),
                    "compliance": conf.get("compliance"),
                }
            )
        return {
            "stage_tag": configured_stage_tag(self._config, space_id),
            "parse_profile": configured_parse_profile(self._config, space_id),
            "routing": _sanitize(copy.deepcopy(routing) if isinstance(routing, dict) else {}),
            "providers": provider_rows,
            "local_channel": LOCAL_TEXT_CHANNEL,
            "local_document_channel": LOCAL_DOCUMENT_CHANNEL,
            "parse_policy": _sanitize(parse_policy),
            "budget": _sanitize(budget),
            "pii_policy": _sanitize(pii),
            "config_version": self._config.get_version(),
        }

    # ------------------------------------------------------------ local parse
    def _local_document_eligible(self, document: SourceDocument) -> bool:
        """Whether ``local_document`` should be tried before any cloud channel."""

        policy = configured_parse_policy(self._config, document.space_id)
        if not policy.get("local_first", True):
            return False
        if not policy.get("local_channels"):
            return False
        kind = supported_document_mime(document.mime or "", document.name or "")
        if kind is None:
            return False
        allowed = policy.get("local_mimes") or []
        mime = (document.mime or "").lower()
        if not allowed:
            # An explicitly emptied list means "no local MIME types", not
            # "everything" — otherwise a space could never switch local parsing
            # off through ``local_mimes``.
            return False
        return mime in allowed or (not mime and kind in {"pdf", "docx"})

    def _fallback_usable(self, space_id: UUID, channel: str, local_result: bool) -> bool:
        """Whether a quality escalation may actually run this channel.

        Checks the policy switch *and* provider resolution, because a fallback
        that is configured but disabled (the shipped default for every cloud
        channel) must produce ``needs_cloud_parse`` instead of a confusing
        ``provider_disabled`` after a pointless re-route.
        """

        if local_result:
            policy = configured_parse_policy(self._config, space_id)
            if not policy.get("escalate_to_cloud", True):
                return False
        try:
            self._resolve_provider(space_id, channel)
        except ProviderDisabled:
            return False
        return True

    async def _read_source_bytes(
        self, space_id: UUID, document: SourceDocument
    ) -> bytes | None:
        """Load the original bytes for an in-process parser (never for egress)."""

        uri = document.storage_uri
        if not uri:
            return None
        key = storage_key_from_uri(uri)
        if not key:
            return None
        try:
            storage = self.object_storage(space_id)
            return await asyncio.to_thread(storage.get, key)
        except Exception:  # noqa: BLE001 - missing object is a skipped channel
            logger.warning(
                "读取对象存储失败，跳过本地解析: document=%s key=%s",
                document.id,
                key,
                exc_info=True,
            )
            return None


    def config_snapshot(self, space_id: UUID) -> dict[str, Any]:
        return {
            "routing": self._config.get(space_id, "parse_routing", {}),
            "parse_profile": configured_parse_profile(self._config, space_id),
            "stage_tag": configured_stage_tag(self._config, space_id),
        }

    # -------------------------------------------------------------- documents
    async def create_document(
        self,
        ctx: RequestContext,
        *,
        name: str,
        mime: str,
        content: bytes | None,
        storage_uri: str | None,
        metadata: dict[str, Any] | None = None,
    ) -> DocumentRecord:
        space_id = _require_space(ctx)
        if content is None and not storage_uri:
            raise ValidationFailed(
                "missing_content",
                "必须提供 content_base64 或 storage_uri",
            )
        text_source = is_text_source(mime, name)
        if content is not None:
            # Size ceiling + binary mime whitelist run before any storage write.
            assert_upload_allowed(
                self._config,
                space_id,
                mime=mime,
                name=name,
                size_bytes=len(content),
            )
            sha256 = hashlib.sha256(content).hexdigest()
            size_bytes = len(content)
        else:
            sha256 = hashlib.sha256(f"uri:{storage_uri}".encode("utf-8")).hexdigest()
            size_bytes = 0

        doc_metadata: dict[str, Any] = dict(metadata or {})
        page_type = classify_page_type(
            mime=mime,
            name=name,
            head=content[:64] if content is not None else None,
            metadata=doc_metadata,
            rules=page_type_rules(self._config, space_id),
        )
        doc_metadata["page_type"] = page_type
        doc_metadata["binary"] = not text_source

        text: str | None = None
        if content is not None and text_source:
            text = content.decode("utf-8", errors="replace")
            doc_metadata["text"] = text
            doc_metadata["page_count"] = text.count("\f") + 1
        elif content is None and text_source:
            doc_metadata.setdefault("page_count", int(doc_metadata.get("page_count", 1) or 1))

        async with self._db.session() as session:
            existing = await repo.get_document_by_sha(session, space_id, sha256)
            if existing is not None:
                return DocumentRecord.from_document(existing, reused=True)
            stored_key: str | None = None
            storage: ObjectStorage | None = None
            if content is not None and not text_source and not storage_uri:
                # Original bytes never go into the database: the object store is
                # the only home for binary payloads (project book 12.1).
                storage = self.object_storage(space_id)
                key = object_key(
                    space_id,
                    sha256,
                    mime=mime,
                    name=name,
                )
                try:
                    storage_uri = await asyncio.to_thread(
                        storage.put,
                        key,
                        content,
                        content_type=mime,
                    )
                except OSError as exc:
                    # A read-only/full volume must be a readable 503, not an
                    # opaque 500: the caller can retry elsewhere or fix storage.
                    raise ProviderUnavailable(
                        "storage_write_failed",
                        f"对象存储写入失败（{type(exc).__name__}）：{exc}",
                        details={
                            "backend": getattr(storage, "backend", "unknown"),
                            "key": key,
                        },
                    ) from exc
                stored_key = key
            document = SourceDocument(
                space_id=space_id,
                user_id=ctx.user_id,
                name=name[:512],
                mime=(mime or "application/octet-stream")[:128],
                size_bytes=size_bytes,
                sha256=sha256,
                storage_uri=storage_uri,
                status="pending",
                parse_generation=1,
                index_version=1,
                doc_metadata=doc_metadata,
            )
            session.add(document)
            try:
                await session.flush()
            except IntegrityError:
                # Concurrent upload of the same bytes: reuse the winner. The
                # object we just wrote is an orphan — remove it best-effort.
                await session.rollback()
                if storage is not None and stored_key is not None:
                    try:
                        await asyncio.to_thread(storage.delete, stored_key)
                    except Exception:  # noqa: BLE001 - cleanup must not mask the race
                        logger.warning("清理并发上传的孤儿对象失败: key=%s", stored_key)
                existing = await repo.get_document_by_sha(session, space_id, sha256)
                if existing is not None:
                    return DocumentRecord.from_document(existing, reused=True)
                raise
            return DocumentRecord.from_document(document)

    async def get_document(self, ctx: RequestContext, document_id: UUID) -> DocumentRecord:
        space_id = _require_space(ctx)
        async with self._db.session() as session:
            document = await repo.get_document(session, space_id, document_id)
            if document is None:
                raise DocumentNotFound("document_not_found", "源文档不存在")
            return DocumentRecord.from_document(document)

    async def list_documents(
        self,
        ctx: RequestContext,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[DocumentRecord], int]:
        """Return one page of documents plus the unpaginated total (UX-P2-7)."""
        space_id = _require_space(ctx)
        async with self._db.session() as session:
            rows = await repo.list_documents(session, space_id, limit=limit, offset=offset)
            total = await repo.count_documents(session, space_id)
            return [DocumentRecord.from_document(row) for row in rows], total

    # ------------------------------------------------------------------ tasks
    async def enqueue(
        self,
        ctx: RequestContext,
        source: SourceRef,
        *,
        parse_generation: int | None = None,
        profile: str | None = None,
    ) -> TaskSnapshot:
        """Validate + create (or reuse) the task; never calls an external API."""

        space_id = _require_space(ctx)
        document_id = _parse_uuid(source.source_id)
        now = self._clock()

        async with self._db.session() as session:
            document = await repo.get_document(session, space_id, document_id)
            if document is None:
                raise DocumentNotFound("document_not_found", "源文档不存在")

            generation = int(parse_generation or document.parse_generation or 1)
            if generation < 1:
                raise ValidationFailed("invalid_parse_generation", "parse_generation 必须 ≥ 1")
            if generation > document.parse_generation:
                document.parse_generation = generation
                document.status = "pending"

            key = _idempotency_key(source, generation)
            existing = await repo.get_task_by_key(session, key)
            if existing is not None:
                return TaskSnapshot.from_task(existing)

            routing_section = self._config.get(space_id, "parse_routing", {})
            page_type = _page_type(document, self._config, space_id)
            decision = select_route(
                routing_section if isinstance(routing_section, dict) else {},
                requested_profile=profile,
                parse_profile=configured_parse_profile(self._config, space_id),
                stage=configured_stage_tag(self._config, space_id),
                mime=document.mime,
                page_count=_page_count(document),
                page_type=page_type,
                config_version=self._config.get_version(),
            )
            policy = polling_policy(self._config, space_id)
            task = ParseTask(
                space_id=space_id,
                user_id=document.user_id or ctx.user_id,
                document_id=document.id,
                parse_generation=generation,
                channel=decision.selected,
                status=TaskStatus.QUEUED.value,
                attempt_count=0,
                max_attempts=max(1, int(policy.get("max_attempts", 5))),
                idempotency_key=key,
                next_poll_at=now,
                payload={
                    "router_decision": decision.to_payload(),
                    "page_type": page_type,
                    "source_kind": "text" if _document_text(document) is not None else "binary",
                    "source": {
                        "type": source.source_type,
                        "id": source.source_id,
                        "sha256": source.sha256 or document.sha256,
                    },
                },
            )
            session.add(task)
            try:
                await session.flush()
            except IntegrityError:
                # Concurrent duplicate submission: the unique idempotency key is
                # the arbiter, so return the task that won the race.
                await session.rollback()
                existing = await repo.get_task_by_key(session, key)
                if existing is not None:
                    return TaskSnapshot.from_task(existing)
                raise

            if await self._preflight_budget(session, document, task, decision, now):
                return TaskSnapshot.from_task(task)
            return TaskSnapshot.from_task(task)

    async def process_task(self, task_id: UUID | str) -> TaskSnapshot:
        """Advance one task as far as possible without waiting — idempotent."""

        identifier = _parse_uuid(str(task_id))
        async with self._db.session() as session:
            task = await repo.get_task(session, identifier)
            if task is None:
                raise TaskNotFound("parse_task_not_found", "解析任务不存在")
            if is_terminal(task.status):
                # Already terminal: reconcile the pending-confirmation queue only
                # (idempotent by task id), never run another provider call.
                snapshot = TaskSnapshot.from_task(task)
            else:
                now = self._clock()
                if task.next_poll_at is not None and as_utc(task.next_poll_at) > now:
                    snapshot = TaskSnapshot.from_task(task)
                else:
                    document = await repo.get_document(
                        session, task.space_id, task.document_id
                    )
                    if document is None:
                        self._fail_task(
                            task, None, "document_missing", "源文档已被删除", now
                        )
                        snapshot = TaskSnapshot.from_task(task)
                    else:
                        for _ in range(_MAX_STEPS_PER_CALL):
                            if is_terminal(task.status):
                                break
                            now = self._clock()
                            if self._sla_exceeded(session, task, now):
                                break
                            if (
                                task.next_poll_at is not None
                                and as_utc(task.next_poll_at) > now
                            ):
                                break
                            if task.status == TaskStatus.QUEUED.value:
                                action = await self._step_submit(
                                    session, task, document, now
                                )
                            elif task.status == TaskStatus.SUBMITTED.value:
                                assert_transition(
                                    task.status, TaskStatus.POLLING.value
                                )
                                task.status = TaskStatus.POLLING.value
                                action = await self._step_poll(
                                    session, task, document, now
                                )
                            elif task.status == TaskStatus.POLLING.value:
                                action = await self._step_poll(
                                    session, task, document, now
                                )
                            else:
                                break
                            if action == _STOP:
                                break
                        snapshot = TaskSnapshot.from_task(task)
        # The session has committed here: creating the confirmation on its own
        # session cannot fight the task transaction for the SQLite write lock.
        await self._record_parse_failure(snapshot)
        return snapshot

    async def retry(self, ctx: RequestContext, task_id: UUID) -> TaskSnapshot:
        space_id = _require_space(ctx)
        async with self._db.session() as session:
            task = await repo.get_task_scoped(session, space_id, task_id)
            if task is None:
                raise TaskNotFound("parse_task_not_found", "解析任务不存在")
            if task.status not in (TaskStatus.FAILED.value, TaskStatus.CANCELLED.value):
                raise InvalidTaskTransition(
                    "task_not_retryable",
                    f"任务状态 {task.status} 不可重试",
                    details={"status": task.status},
                )
            if task.attempt_count >= task.max_attempts:
                raise Conflict(
                    "retry_exhausted",
                    "任务已达到最大尝试次数，不再自动重试",
                    details={
                        "attempt_count": task.attempt_count,
                        "max_attempts": task.max_attempts,
                    },
                )
            assert_transition(task.status, TaskStatus.QUEUED.value)
            task.status = TaskStatus.QUEUED.value
            task.external_task_id = None
            task.last_error = None
            task.next_poll_at = self._clock()
            payload = dict(task.payload or {})
            payload["manual_retry_count"] = int(payload.get("manual_retry_count", 0)) + 1
            task.payload = payload
            document = await repo.get_document(session, space_id, task.document_id)
            if document is not None:
                document.status = "pending"
            await session.flush()
            return TaskSnapshot.from_task(task)

    async def get_task(self, ctx: RequestContext, task_id: UUID) -> TaskSnapshot:
        space_id = _require_space(ctx)
        async with self._db.session() as session:
            task = await repo.get_task_scoped(session, space_id, task_id)
            if task is None:
                raise TaskNotFound("parse_task_not_found", "解析任务不存在")
            return TaskSnapshot.from_task(task)

    async def list_tasks(
        self,
        ctx: RequestContext,
        *,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[TaskSnapshot]:
        space_id = _require_space(ctx)
        async with self._db.session() as session:
            rows = await repo.list_tasks(
                session, space_id, status=status, limit=limit, offset=offset
            )
            return [TaskSnapshot.from_task(row) for row in rows]

    # -------------------------------------------------------------- kernel API
    async def parse(
        self,
        ctx: RequestContext,
        source: SourceRef,
        *,
        parse_generation: int = 1,
    ) -> ParsedDocument:
        """Submit (idempotently) and drive the task until terminal."""

        snapshot = await self.enqueue(
            ctx,
            source,
            parse_generation=parse_generation,
        )
        for _ in range(_MAX_STEPS_PER_CALL * 2):
            if is_terminal(snapshot.status):
                break
            snapshot = await self.process_task(snapshot.id)
            next_poll = as_utc(snapshot.next_poll_at)
            if not is_terminal(snapshot.status) and next_poll is not None:
                if next_poll > self._clock():
                    break
        if snapshot.status != TaskStatus.SUCCEEDED.value:
            error_code = str((snapshot.payload or {}).get("error_code") or "parse_failed")
            raise ParseFailed(
                error_code,
                snapshot.last_error or "文档解析失败",
                details={"task_id": str(snapshot.id), "status": snapshot.status},
            )
        return await self._load_parsed(snapshot, source)

    # ------------------------------------------------------------------ steps
    async def _step_submit(
        self,
        session: AsyncSession,
        task: ParseTask,
        document: SourceDocument,
        now: datetime,
    ) -> str:
        policy = polling_policy(self._config, task.space_id)
        decision = _decision(task)
        text = _document_text(document)
        text_source = is_text_source(document.mime, document.name)
        candidates: list[str] = []
        # Local-first: a PDF/DOCX is parsed in-process before any cloud channel is
        # even resolved. Escalation (quality → fallback) happens in ``_step_poll``;
        # once a task has been escalated we must NOT prepend the local channel
        # again, or the cloud retry would never be reached.
        escalated = bool((task.payload or {}).get("confidence_retry_used"))
        local_blocked = bool((task.payload or {}).get("local_parse_skipped"))
        if not escalated and not local_blocked and self._local_document_eligible(document):
            candidates.append(LOCAL_DOCUMENT_CHANNEL)
        for candidate in (task.channel, decision.get("fallback")):
            if isinstance(candidate, str) and candidate and candidate not in candidates:
                candidates.append(candidate)
        if text_source and LOCAL_TEXT_CHANNEL not in candidates:
            candidates.append(LOCAL_TEXT_CHANNEL)
        if not candidates:
            self._fail_task(task, document, "routing_missing", "没有可用的解析通道", now)
            return _STOP

        skipped: dict[str, str] = {}
        chosen: tuple[str, ParseProvider, dict[str, Any]] | None = None
        for channel in candidates:
            try:
                provider = self._resolve_provider(task.space_id, channel)
            except ProviderDisabled as exc:
                skipped[channel] = exc.reason
                continue
            # Binary sources are no longer rejected here: a cloud vision channel
            # receives ``source.text is None`` + the object-storage URI and
            # decides for itself (see http_json.submit). Channels that only
            # understand text raise ProviderDisabled on submit and are skipped.
            chosen = (channel, provider, self._channel_conf(task.space_id, channel))
            break

        if chosen is None:
            task.payload = {
                **dict(task.payload or {}),
                "channel_skipped": skipped,
            }
            self._fail_task(
                task,
                document,
                "provider_disabled",
                f"没有可用解析通道：{skipped or 'none_configured'}",
                now,
            )
            return _STOP

        channel, provider, channel_conf = chosen
        task.channel = channel
        payload = dict(task.payload or {})
        payload["channel_used"] = channel
        payload["channel_skipped"] = skipped
        task.payload = payload

        egress_text = text
        if _provider_external(provider):
            # external_egress 白名单：真正 submit 之前的硬闸门（项目书 12.4）。
            # 拒绝时把任务置 failed（不抛给 HTTP/worker），保留可审计的
            # egress_denied 明细；provider.submit 一次都不会被调用。
            try:
                self._assert_egress_allowed(task)
            except Forbidden as exc:
                payload = dict(task.payload or {})
                payload["egress_denied"] = dict(exc.details or {})
                task.payload = payload
                self._fail_task(task, document, exc.code, exc.message, now)
                return _STOP
            if text is None:
                # 二进制来源无法在本地脱敏（对象存储里是原始字节）。默认**拒绝
                # 外发**：要放行必须显式设 ``pii_policy.allow_unscrubbed_binary``
                # （或 ``allow_external_raw``）——否则扫描件/照片里的姓名、学校、
                # 学号会原样发给外部供应商。
                policy_binary = pii_policy(self._config, task.space_id)
                binary_allowed = bool(
                    policy_binary.get("allow_unscrubbed_binary", False)
                    or policy_binary.get("allow_external_raw", False)
                )
                if not binary_allowed:
                    self._fail_task(
                        task,
                        document,
                        "pii_binary_unscrubbed",
                        "二进制文件无法在本地脱敏，默认拒绝外发；"
                        "如需放行请显式开启 pii_policy.allow_unscrubbed_binary",
                        now,
                    )
                    return _STOP
                payload = dict(task.payload or {})
                payload["pii"] = {
                    "scrubbed": False,
                    "binary": True,
                    "raw_allowed": binary_allowed,
                    "policy": "allow_unscrubbed_binary",
                }
                payload["binary_egress"] = {
                    "mime": document.mime,
                    "storage_uri": document.storage_uri,
                    "gate": "external_egress",
                }
                task.payload = payload
                egress_text = None
                # 放行不是静默的：运维开了 allow_unscrubbed_binary 就必须能在
                # 日志里看到「这一次真的把未脱敏字节发出去了」（项目书 12.4）。
                logger.warning(
                    "二进制文件未脱敏外发已放行（pii_policy.allow_unscrubbed_binary=true）："
                    "document=%s channel=%s mime=%s storage_uri=%s",
                    document.id,
                    channel,
                    document.mime,
                    document.storage_uri,
                )
            else:
                policy_pii = pii_policy(self._config, task.space_id)
                ctx = _task_context(task)
                try:
                    outcome = self._gate.scrub(
                        ctx,
                        text,
                        allow_external_raw=bool(
                            policy_pii.get("allow_external_raw", False)
                        ),
                        policy_name=(
                            "scrub_required"
                            if policy_pii.get("scrub_required", True)
                            else "optional"
                        ),
                    )
                except Exception as exc:  # PiiScrubRequired and anything unexpected
                    self._fail_task(
                        task,
                        document,
                        "pii_scrubbed_required",
                        str(exc),
                        now,
                    )
                    return _STOP
                repo.add_pii_log(
                    session,
                    space_id=task.space_id,
                    document_id=document.id,
                    entity_count=outcome.entity_count,
                    policy=outcome.policy,
                )
                payload = dict(task.payload or {})
                payload["pii"] = {
                    "scrubbed": outcome.scrubbed,
                    "pii_found": outcome.pii_found,
                    "entity_count": outcome.entity_count,
                    "policy": outcome.policy,
                    "raw_allowed": outcome.raw_allowed,
                }
                task.payload = payload
                egress_text = outcome.text

        content_bytes: bytes | None = None
        if channel == LOCAL_DOCUMENT_CHANNEL:
            # Local parsers run in-process, so they may see the raw bytes. This
            # branch is unreachable for external channels by construction.
            content_bytes = await self._read_source_bytes(task.space_id, document)

        source = ParseSource(
            source_type="document",
            source_id=str(document.id),
            name=document.name,
            mime=document.mime,
            size_bytes=int(document.size_bytes or 0),
            sha256=document.sha256,
            uri=document.storage_uri,
            text=egress_text,
            page_count=_page_count(document),
            metadata={
                "parse_generation": task.parse_generation,
                "channel": channel,
                "page_type": _page_type(document, self._config, task.space_id),
                "storage_key": storage_key_from_uri(document.storage_uri),
                "binary": _document_text(document) is None,
            },
            content=content_bytes,
        )

        next_attempt = int(task.attempt_count or 0) + 1
        if next_attempt > int(task.max_attempts or 1):
            self._fail_task(task, document, "max_attempts_exceeded", "提交次数已达上限", now)
            return _STOP
        task.attempt_count = next_attempt

        try:
            external_task_id = await asyncio.to_thread(provider.submit, source, channel_conf)
        except ProviderDisabled as exc:
            payload = dict(task.payload or {})
            skipped[channel] = exc.reason
            payload["channel_skipped"] = skipped
            if channel == LOCAL_DOCUMENT_CHANNEL:
                # Corrupt/unsupported bytes: do not retry the same local parse on
                # every advance, but let a configured cloud channel try once.
                payload["local_parse_skipped"] = exc.reason
            task.payload = payload
            remaining = [candidate for candidate in candidates if candidate not in skipped]
            if not remaining:
                self._fail_task(
                    task,
                    document,
                    "provider_disabled",
                    f"提交时所有通道均不可用：{skipped}",
                    now,
                )
                return _STOP
            task.channel = remaining[0]
            task.status = TaskStatus.QUEUED.value
            task.next_poll_at = now
            return _CONTINUE
        except Exception as exc:  # noqa: BLE001 - provider failure is retryable
            logger.warning("解析提交失败: task=%s channel=%s", task.id, channel, exc_info=True)
            retry_now = self._retry_or_fail(
                task,
                document,
                code="submit_failed",
                message=str(exc),
                now=now,
                policy=policy,
            )
            return _CONTINUE if retry_now else _STOP

        assert_transition(task.status, TaskStatus.SUBMITTED.value)
        task.status = TaskStatus.SUBMITTED.value
        task.external_task_id = external_task_id
        task.next_poll_at = now
        task.last_error = None
        document.status = "parsing"
        payload = dict(task.payload or {})
        payload["submit"] = {
            "attempt": task.attempt_count,
            "external_task_id": external_task_id,
            "provider_channel": getattr(provider, "channel", channel),
        }
        task.payload = payload
        await session.flush()
        return _CONTINUE

    async def _step_poll(
        self,
        session: AsyncSession,
        task: ParseTask,
        document: SourceDocument,
        now: datetime,
    ) -> str:
        policy = polling_policy(self._config, task.space_id)
        if not task.external_task_id:
            task.status = TaskStatus.QUEUED.value
            task.next_poll_at = now
            return _CONTINUE

        try:
            provider = self._resolve_provider(task.space_id, task.channel)
        except ProviderDisabled as exc:
            self._fail_task(task, document, "provider_disabled", str(exc), now)
            return _STOP

        next_attempt = int(task.attempt_count or 0) + 1
        if next_attempt > int(task.max_attempts or 1):
            self._fail_task(task, document, "max_attempts_exceeded", "轮询次数已达上限", now)
            return _STOP
        task.attempt_count = next_attempt

        try:
            result = await asyncio.to_thread(provider.poll, task.external_task_id)
        except ProviderDisabled as exc:
            self._fail_task(task, document, "provider_disabled", str(exc), now)
            return _STOP
        except Exception as exc:  # noqa: BLE001
            logger.warning("解析轮询失败: task=%s", task.id, exc_info=True)
            retry_now = self._retry_or_fail(
                task,
                document,
                code="poll_failed",
                message=str(exc),
                now=now,
                policy=policy,
            )
            return _CONTINUE if retry_now else _STOP

        payload = dict(task.payload or {})
        payload["last_poll"] = {
            "status": result.status,
            "attempt": task.attempt_count,
            "error": result.error,
        }
        router_payload = dict(payload.get("router_decision") or {})
        if result.confidence is not None:
            router_payload["confidence"] = result.confidence
            payload["router_decision"] = router_payload
        poll_cost = max(0.0, float(result.cost_credits or 0.0))
        if poll_cost:
            # Some providers bill failed polls too; record every poll cost.
            task.cost_credits = float(task.cost_credits or 0.0) + poll_cost
            payload["last_poll"]["cost_credits"] = poll_cost
        task.payload = payload
        await session.flush()

        if result.status == "pending":
            task.status = TaskStatus.POLLING.value
            task.next_poll_at = now + timedelta(
                seconds=result.retry_after_seconds
                if result.retry_after_seconds is not None
                else backoff_for_attempt(task.attempt_count, policy)
            )
            task.parser_confidence = result.confidence
            if task.attempt_count >= int(task.max_attempts or 1):
                self._fail_task(
                    task,
                    document,
                    "max_attempts_exceeded",
                    "外部解析在最大尝试次数内未完成",
                    now,
                )
            return _STOP

        if result.status in ("failed", "cancelled"):
            message = result.error or f"外部解析状态 {result.status}"
            code = "provider_cancelled" if result.status == "cancelled" else "provider_failed"
            if task.attempt_count >= int(task.max_attempts or 1):
                self._fail_task(task, document, code, message, now)
            else:
                assert_transition(task.status, TaskStatus.QUEUED.value)
                task.status = TaskStatus.QUEUED.value
                task.external_task_id = None
                task.next_poll_at = now + timedelta(
                    seconds=backoff_for_attempt(task.attempt_count, policy)
                )
                task.last_error = f"{code}: {message}"[:1024]
                payload["retry_reason"] = code
                task.payload = payload
                next_poll = as_utc(task.next_poll_at)
                return _CONTINUE if next_poll is not None and next_poll <= self._clock() else _STOP
            return _STOP

        # ---- succeeded
        cost = poll_cost
        task.parser_confidence = result.confidence

        budget = budget_policy(self._config, task.space_id)
        per_doc = _float_or_none(budget.get("per_doc_max_credits"))
        if per_doc is not None and float(task.cost_credits or 0.0) > per_doc:
            self._fail_task(
                task,
                document,
                "budget_exceeded",
                f"单文档累计成本 {float(task.cost_credits or 0.0):.4f} 超过上限 {per_doc}",
                now,
                extra={
                    "cost": float(task.cost_credits or 0.0),
                    "per_doc_max_credits": per_doc,
                },
            )
            return _STOP
        monthly = _float_or_none((budget.get("monthly_credits") or {}).get("parse"))
        if monthly is not None:
            spent = await repo.monthly_parse_spend(
                session, task.space_id, month_start(now)
            )
            if spent > monthly:
                reroute = self._handle_monthly_exceeded(task, document, budget, spent, monthly, now)
                if reroute:
                    return _CONTINUE
                return _STOP

        decision = _decision(task)
        quality = result.payload.get("quality") if isinstance(result.payload, dict) else None
        quality = dict(quality) if isinstance(quality, dict) else {}
        if quality:
            payload = dict(task.payload or {})
            payload["quality"] = quality
            task.payload = payload
        local_result = not _provider_external(provider)
        min_confidence = _float_or_none(decision.get("min_confidence"))
        confidence = result.confidence
        accept_with_review = False
        if (
            min_confidence is not None
            and confidence is not None
            and confidence < min_confidence
        ):
            fallback = decision.get("fallback")
            already_retried = bool((task.payload or {}).get("confidence_retry_used"))
            fallback_usable = (
                isinstance(fallback, str)
                and fallback
                and fallback != task.channel
                and not already_retried
                and self._fallback_usable(task.space_id, fallback, local_result)
            )
            if fallback_usable:
                assert_transition(task.status, TaskStatus.QUEUED.value)
                task.status = TaskStatus.QUEUED.value
                task.channel = fallback
                task.external_task_id = None
                task.next_poll_at = now
                payload = dict(task.payload or {})
                payload["confidence_retry_used"] = True
                payload["fallback_reason"] = (
                    "local_quality" if local_result and quality.get("needs_cloud") else "low_confidence"
                )
                payload["first_confidence"] = confidence
                payload["router_decision"] = {
                    **decision,
                    "reason": f"{decision.get('reason', '')}:low_confidence_fallback",
                    "selected": fallback,
                    "fallback_reason": payload["fallback_reason"],
                }
                task.payload = payload
                await session.flush()
                return _CONTINUE
            if local_result:
                # Local extraction is best-effort: a low-confidence result with no
                # *usable* cloud fallback is kept, but every node is flagged for
                # human review instead of failing the whole upload or inventing
                # content. A fallback that exists in config but is disabled must
                # not turn a scanned PDF into "provider_disabled".
                accept_with_review = True
                payload = dict(task.payload or {})
                payload["quality_escalation"] = {
                    "available": False,
                    "reason": (
                        "escalation_disabled"
                        if not configured_parse_policy(
                            self._config, task.space_id
                        ).get("escalate_to_cloud", True)
                        else "no_usable_cloud_fallback"
                    ),
                    "configured_fallback": fallback,
                    "quality": quality,
                }
                task.payload = payload
                logger.warning(
                    "本地解析置信度偏低且无云回退通道，结果标记待人工确认: task=%s "
                    "confidence=%s min=%s needs_cloud=%s",
                    task.id,
                    confidence,
                    min_confidence,
                    bool(quality.get("needs_cloud")),
                )
            else:
                self._fail_task(
                    task,
                    document,
                    "low_confidence",
                    f"解析置信度 {confidence} 低于阈值 {min_confidence}，无可用回退通道",
                    now,
                    extra={"confidence": confidence, "min_confidence": min_confidence},
                )
                return _STOP

        nodes = _normalize_nodes(result.payload, task.document_id)
        if not nodes and local_result and quality.get("needs_cloud"):
            self._fail_task(
                task,
                document,
                "needs_cloud_parse",
                "本地解析未提取到可用文本层（疑似扫描件），需要 OCR 或启用云解析通道；"
                "系统不会凭空生成内容",
                now,
                extra={"quality": quality},
            )
            return _STOP
        if accept_with_review:
            nodes = [
                DocNode(
                    node_id=node.node_id,
                    node_type=node.node_type,
                    content=node.content,
                    page_no=node.page_no,
                    source_bbox=node.source_bbox,
                    source_page=node.source_page,
                    metadata={**node.metadata, "needs_review": True},
                )
                for node in nodes
            ]
        if not nodes:
            self._fail_task(
                task,
                document,
                "empty_parse_result",
                "解析结果没有任何有效节点",
                now,
            )
            return _STOP

        pii_state = dict((task.payload or {}).get("pii") or {})
        if pii_state.get("scrubbed"):
            ctx = _task_context(task)
            nodes = [
                DocNode(
                    node_id=node.node_id,
                    node_type=node.node_type,
                    content=self._gate.restore(ctx, node.content),
                    page_no=node.page_no,
                    source_bbox=node.source_bbox,
                    source_page=node.source_page,
                    metadata=node.metadata,
                )
                for node in nodes
            ]

        chunk_policy = chunking_policy(self._config, task.space_id)
        latex_chunk_type = str(chunk_policy.get("latex_chunk_type", "latex_heavy"))
        drafts = build_chunks(
            nodes,
            title=_document_title(nodes, document.name),
            max_chars=int(chunk_policy.get("max_chars", 800)),
            overlap_chars=int(chunk_policy.get("overlap_chars", 80)),
            latex_chunk_type=latex_chunk_type,
            latex_heavy=bool(decision.get("latex_heavy", False)),
        )
        if not drafts:
            self._fail_task(
                task,
                document,
                "empty_chunks",
                "解析结果切块后为空",
                now,
            )
            return _STOP

        index_version = int(document.index_version or 1) + 1
        await repo.replace_chunks(
            session,
            space_id=task.space_id,
            source_id=document.id,
            parse_generation=task.parse_generation,
            index_version=index_version,
            drafts=drafts,
        )
        document.index_version = index_version
        document.status = "parsed"
        document.parse_generation = task.parse_generation
        document.doc_metadata = {
            **dict(document.doc_metadata or {}),
            "page_count": int(result.payload.get("page_count") or _page_count(document)),
            "chunk_count": len(drafts),
            "parse_quality": quality or None,
            "parse_warnings": list(quality.get("warnings") or []) if quality else [],
            "parser": quality.get("parser") if quality else task.channel,
            "needs_review_chunks": sum(
                1 for node in nodes if node.metadata.get("needs_review")
            ),
        }

        assert_transition(task.status, TaskStatus.SUCCEEDED.value)
        task.status = TaskStatus.SUCCEEDED.value
        task.next_poll_at = None
        task.last_error = None
        payload = dict(task.payload or {})
        created_at = as_utc(task.created_at)
        elapsed_ms = (
            round(max(0.0, (now - created_at).total_seconds() * 1000), 1)
            if created_at is not None
            else None
        )
        payload["result"] = {
            "nodes": [_node_to_payload(node) for node in nodes],
            "page_bboxes": list(result.payload.get("page_bboxes") or []),
            "page_count": int(result.payload.get("page_count") or _page_count(document)),
            "channel_used": task.channel,
            "provider": quality.get("parser") if quality else task.channel,
            "confidence": confidence,
            "cost_credits": cost,
            "elapsed_ms": elapsed_ms,
            "attempts": int(task.attempt_count or 0),
            "external_task_id": task.external_task_id,
            "pii_scrubbed": bool(pii_state.get("scrubbed")),
            "chunk_count": len(drafts),
            "index_version": index_version,
            "quality": quality or None,
        }
        task.payload = payload
        await session.flush()
        return _STOP

    # ---------------------------------------------------------------- helpers
    def _egress_policy(self) -> EgressPolicy | None:
        """Lazily resolve the platform gate; ``None`` only in isolated unit runs."""

        return resolve_egress_policy(self._config)

    def _assert_egress_allowed(self, task: ParseTask) -> None:
        """Refuse an external parse submit unless ``external_egress`` allows it.

        ``channel`` is the logical egress channel (``doc_parse``), not the parse
        provider name; ``purpose`` is the effective parse profile, falling back
        to ``import`` when the space has none configured.
        """

        policy = self._egress_policy()
        if policy is None:
            _warn_missing_egress_policy()
            return
        purpose = configured_parse_profile(self._config, task.space_id) or "import"
        policy.assert_allowed(
            _task_context(task),
            channel="doc_parse",
            purpose=str(purpose),
        )

    def _resolve_provider(self, space_id: UUID, channel: str) -> ParseProvider:
        override = self._provider_overrides.get(channel)
        if override is not None:
            return override
        return self._providers.resolve(space_id, channel)

    def _channel_conf(self, space_id: UUID, channel: str) -> dict[str, Any]:
        section = self._providers.section(space_id)
        conf = section.get(channel)
        return conf if isinstance(conf, dict) else {}

    def _sla_exceeded(self, session: AsyncSession, task: ParseTask, now: datetime) -> bool:
        policy = polling_policy(self._config, task.space_id)
        created = as_utc(task.created_at) or now
        age = now - created
        max_age = timedelta(hours=float(policy.get("max_task_age_hours", 24)))
        max_total = timedelta(seconds=float(policy.get("max_total_seconds", 1800)))
        if age > max_age or age > max_total:
            self._fail_task(
                task,
                None,
                "sla_exceeded",
                f"解析任务超过 SLA（age={age.total_seconds():.0f}s）",
                now,
            )
            return True
        return False

    async def _preflight_budget(
        self,
        session: AsyncSession,
        document: SourceDocument,
        task: ParseTask,
        decision: RouteDecision,
        now: datetime,
    ) -> bool:
        budget = budget_policy(self._config, task.space_id)
        per_doc = _float_or_none(budget.get("per_doc_max_credits"))
        monthly = _float_or_none((budget.get("monthly_credits") or {}).get("parse"))
        estimate = 0.0
        estimate_known = False
        try:
            provider = self._resolve_provider(task.space_id, task.channel)
            estimate_fn = getattr(provider, "estimate_credits", None)
            if callable(estimate_fn):
                source = ParseSource(
                    source_type="document",
                    source_id=str(document.id),
                    name=document.name,
                    mime=document.mime,
                    size_bytes=int(document.size_bytes or 0),
                    sha256=document.sha256,
                    uri=document.storage_uri,
                    text=_document_text(document),
                    page_count=_page_count(document),
                )
                estimate = max(
                    0.0,
                    float(
                        estimate_fn(source, self._channel_conf(task.space_id, task.channel))
                        or 0.0
                    ),
                )
                estimate_known = True
        except ProviderDisabled as exc:
            task.payload = {
                **dict(task.payload or {}),
                "preflight": {"provider_unavailable": exc.reason},
            }

        spent = await repo.monthly_parse_spend(session, task.space_id, month_start(now))
        task.payload = {
            **dict(task.payload or {}),
            "budget": {
                "estimate_credits": estimate,
                "estimate_known": estimate_known,
                "month_spend": spent,
                "monthly_limit": monthly,
                "per_doc_max_credits": per_doc,
                "on_exceed": budget.get("on_exceed"),
                "warn_at": budget.get("warn_at"),
            },
        }

        if per_doc is not None and estimate > per_doc:
            self._fail_task(
                task,
                document,
                "budget_exceeded",
                f"预估成本 {estimate} 超过单文档上限 {per_doc}",
                now,
                extra={"estimate": estimate, "per_doc_max_credits": per_doc},
            )
            return True
        if monthly is not None and spent + estimate > monthly:
            if self._handle_monthly_exceeded(task, document, budget, spent, monthly, now):
                return False
            return True
        return False

    def _handle_monthly_exceeded(
        self,
        task: ParseTask,
        document: SourceDocument | None,
        budget: dict[str, Any],
        spent: float,
        monthly: float,
        now: datetime,
    ) -> bool:
        """Apply ``on_exceed``. Returns ``True`` when the task was re-routed."""

        on_exceed = str(budget.get("on_exceed") or "")
        if on_exceed == "degrade_to_free_tier":
            free_channel = self._free_tier_channel(task.space_id)
            if free_channel and free_channel != task.channel:
                previous = task.channel
                task.channel = free_channel
                task.status = TaskStatus.QUEUED.value
                task.external_task_id = None
                task.next_poll_at = now
                task.payload = {
                    **dict(task.payload or {}),
                    "budget_reroute": {
                        "from": previous,
                        "to": free_channel,
                        "month_spend": spent,
                        "monthly_limit": monthly,
                    },
                }
                return True
        self._fail_task(
            task,
            document,
            "budget_exceeded",
            f"月度解析预算已用尽（{spent:.4f}/{monthly}），on_exceed={on_exceed or 'unset'}",
            now,
            extra={"month_spend": spent, "monthly_limit": monthly, "on_exceed": on_exceed},
        )
        return False

    def _free_tier_channel(self, space_id: UUID) -> str | None:
        for channel, conf in self._providers.section(space_id).items():
            if not isinstance(conf, dict):
                continue
            if bool(conf.get("free_tier", False)) and bool(conf.get("enabled", False)):
                return str(channel)
        return None

    def _retry_or_fail(
        self,
        task: ParseTask,
        document: SourceDocument | None,
        *,
        code: str,
        message: str,
        now: datetime,
        policy: dict[str, Any],
    ) -> bool:
        """Schedule a retry; return ``True`` when the new poll is already due."""

        if int(task.attempt_count or 0) >= int(task.max_attempts or 1):
            self._fail_task(
                task,
                document,
                "max_attempts_exceeded",
                f"{code}: {message}",
                now,
                extra={"last_error_code": code},
            )
            return False
        if task.status != TaskStatus.QUEUED.value:
            assert_transition(task.status, TaskStatus.QUEUED.value)
        task.status = TaskStatus.QUEUED.value
        task.external_task_id = None
        task.last_error = f"{code}: {message}"[:1024]
        task.next_poll_at = now + timedelta(
            seconds=backoff_for_attempt(int(task.attempt_count or 1), policy)
        )
        task.payload = {**dict(task.payload or {}), "retry_reason": code}
        return as_utc(task.next_poll_at) <= self._clock()

    def _fail_task(
        self,
        task: ParseTask,
        document: SourceDocument | None,
        code: str,
        message: str,
        now: datetime,
        *,
        extra: dict[str, Any] | None = None,
    ) -> None:
        if task.status != TaskStatus.FAILED.value:
            assert_transition(task.status, TaskStatus.FAILED.value)
        task.status = TaskStatus.FAILED.value
        task.last_error = f"{code}: {message}"[:1024]
        task.next_poll_at = None
        payload = dict(task.payload or {})
        payload["error_code"] = code
        payload["error"] = message[:500]
        if extra:
            payload["error_details"] = extra
        task.payload = payload
        if document is not None:
            document.status = "failed"

    async def _record_parse_failure(self, snapshot: TaskSnapshot) -> None:
        """Mirror a terminal parse failure into the L3 confirmation queue (P0-12).

        Runs *after* the task transaction commits and is idempotent by
        ``task_id``. A queue outage is logged, never allowed to change the task
        state: the database row is the source of truth.
        """

        if snapshot.status != TaskStatus.FAILED.value:
            return
        ctx = RequestContext(
            user_id=snapshot.user_id,
            space_id=snapshot.space_id,
            role="worker",
            request_id=f"parse-task:{snapshot.id}",
            trace_id=str(snapshot.id),
        )
        try:
            await self._parse_failures.record(ctx, snapshot)
        except Exception:  # noqa: BLE001 - belt and braces around the queue
            logger.warning(
                "解析失败待确认写入未预期异常：task=%s", snapshot.id, exc_info=True
            )

    async def _load_parsed(self, snapshot: TaskSnapshot, source: SourceRef) -> ParsedDocument:
        result = dict((snapshot.payload or {}).get("result") or {})
        nodes = _normalize_nodes(result, snapshot.document_id)
        async with self._db.session() as session:
            document = await repo.get_document(
                session, snapshot.space_id, snapshot.document_id
            )
            root_sha256 = (
                source.sha256
                or (document.sha256 if document is not None else "")
                or ""
            )
        router_decision = dict((snapshot.payload or {}).get("router_decision") or {})
        first_bbox = nodes[0].source_bbox if nodes else None
        return ParsedDocument(
            doc_id=str(snapshot.document_id),
            source_ref=source,
            parse_generation=snapshot.parse_generation,
            nodes=nodes,
            root_sha256=root_sha256,
            channel_used=str(result.get("channel_used") or snapshot.channel),
            router_decision=router_decision,
            page_bboxes=list(result.get("page_bboxes") or []),
            external_task_id=snapshot.external_task_id,
            cost_credits=float(result.get("cost_credits") or snapshot.cost_credits or 0.0),
            pii_scrubbed=bool(result.get("pii_scrubbed")),
            parser_confidence=snapshot.parser_confidence,
            source_page=nodes[0].page_no if nodes else None,
            source_bbox=first_bbox,
        )

    # --------------------------------------------------------------- embedding
    async def embed_chunk(
        self,
        ctx: RequestContext,
        chunk_id: UUID,
        *,
        force: bool = False,
    ) -> tuple[UUID, int]:
        """Embed one chunk and mirror the vector into ``embedding_vec``.

        Idempotent: the same chunk, same model and same dimension returns the
        existing vector without a second provider call (and thus without a second
        bill). ``force=True`` re-embeds after a model change.
        """

        space_id = _require_space(ctx)
        llm = self._resolve_llm()
        if llm is None:
            raise EmbeddingUnavailable(
                "embedding_provider_unavailable",
                "当前部署未注册 LLMClient.embed 提供者，无法生成向量",
                details={"hint": "由 tutor/LLM 网关模块注册 LLMClient 后可用"},
            )
        expected = self._embedding_settings(space_id)
        async with self._db.session() as session:
            chunk = await repo.get_chunk_scoped(session, space_id, chunk_id)
            if chunk is None:
                from app.modules.ingestion.state import ChunkNotFound

                raise ChunkNotFound("chunk_not_found", "知识块不存在")
            if (
                not force
                and chunk.embedding
                and chunk.embedding_dim == expected["dim"]
                and chunk.embedding_model == expected["model"]
            ):
                return chunk.id, int(chunk.embedding_dim or len(chunk.embedding))
            try:
                vectors = await llm.embed(
                    ctx, [chunk.content], purpose=EmbedPurpose.DOCUMENT
                )
            except Exception as exc:  # noqa: BLE001 - normalize provider failures
                await self._record_embedding_failure(chunk_id, exc)
                raise EmbeddingUnavailable(
                    "embedding_failed",
                    f"embedding 提供者调用失败：{exc}",
                ) from exc
            if not vectors or not vectors[0]:
                await self._record_embedding_failure(
                    chunk_id, "embedding_empty_response"
                )
                raise EmbeddingUnavailable(
                    "embedding_empty_response",
                    "embedding 提供者返回空向量",
                )
            vector = [float(value) for value in vectors[0]]
            expected_dim = int(expected["dim"] or 0)
            if expected_dim > 0 and len(vector) != expected_dim:
                message = (
                    f"向量维度 {len(vector)} 与配置 llm.embedding.dim="
                    f"{expected_dim} 不一致（模型 {expected['model']}）"
                )
                await self._record_embedding_failure(chunk_id, message)
                raise EmbeddingUnavailable(
                    "embedding_dim_mismatch",
                    message,
                    details={
                        "expected_dim": expected_dim,
                        "actual_dim": len(vector),
                        "model": expected["model"],
                    },
                )
            if expected_dim <= 0:
                # No configured dimension: accept the provider's and record it, so
                # the pgvector cast uses the real width instead of failing on 0.
                logger.warning(
                    "llm.embedding.dim 未配置，按提供者返回维度记账: chunk=%s dim=%s",
                    chunk_id,
                    len(vector),
                )
            version = await repo.current_index_version(session, space_id) + 1
            chunk.embedding = vector
            chunk.embedding_model = expected["model"]
            chunk.embedding_dim = len(vector)
            chunk.embedded_at = now_utc()
            chunk.embedding_error = None
            chunk.index_version = version
            document = await repo.get_document(session, space_id, chunk.source_id)
            if document is not None:
                document.index_version = max(int(document.index_version or 1), version)
            await session.flush()
            wrote_vec = await repo.write_embedding_vec(session, chunk.id, vector)
            if not wrote_vec and self._is_postgres():
                document = await repo.get_document(session, space_id, chunk.source_id)
                if document is not None:
                    document.doc_metadata = {
                        **dict(document.doc_metadata or {}),
                        "pgvector_write_failed": True,
                        "pgvector_write_failed_at": now_utc().isoformat(),
                    }
            return chunk.id, len(vector)

    async def _record_embedding_failure(self, chunk_id: UUID, error: Any) -> None:
        """Persist the failure in a fresh session so the rollback cannot erase it."""

        message = str(error)[:512]
        try:
            async with self._db.session() as session:
                await repo.set_embedding_error(session, chunk_id, message)
        except Exception:  # noqa: BLE001 - diagnostics must never mask the error
            logger.warning("记录 embedding 失败信息时出错: chunk=%s", chunk_id, exc_info=True)

    def _embedding_settings(self, space_id: UUID) -> dict[str, Any]:
        conf = self._config.get(space_id, "llm", {}) or {}
        embedding = conf.get("embedding") if isinstance(conf, dict) else None
        embedding = embedding if isinstance(embedding, dict) else {}
        model = embedding.get("model_alias")
        dim = embedding.get("dim")
        try:
            dimension = int(dim)
        except (TypeError, ValueError):
            dimension = 0
        return {
            "model": str(model) if isinstance(model, str) and model else "embed",
            "dim": dimension or 0,
        }

    def _is_postgres(self) -> bool:
        dialect = getattr(getattr(self._db, "engine", None), "dialect", None)
        return getattr(dialect, "name", "") == "postgresql"

    def _resolve_llm(self) -> LLMClient | None:
        if self._llm_resolver is None:
            return None
        try:
            return self._llm_resolver()
        except Exception:  # noqa: BLE001
            logger.warning("LLMClient 解析失败，embedding 不可用", exc_info=True)
            return None


# --------------------------------------------------------------------- helpers
def _loaded(instance: Any, name: str) -> Any:
    """Read an attribute without triggering a sync lazy load of a server default.

    ``updated_at`` carries ``onupdate=func.now()``, so SQLAlchemy expires it after
    an UPDATE flush; touching it from async code outside a greenlet would raise
    ``MissingGreenlet``. The loaded-state dict simply omits it, and callers fall
    back to "now" in snapshots.
    """

    try:
        state = sa_inspect(instance)
        return state.dict.get(name)
    except Exception:  # noqa: BLE001 - detached/plain objects
        return getattr(instance, name, None)


def _require_space(ctx: RequestContext) -> UUID:
    if ctx.space_id is None:
        from app.modules.ingestion.state import MissingSpace

        raise MissingSpace("space_required", "访问该接口需要 space_id")
    return ctx.space_id


def _parse_uuid(value: str) -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValidationFailed("invalid_uuid", f"非法 UUID: {value!r}") from exc


def _idempotency_key(source: SourceRef, parse_generation: int) -> str:
    return f"{source.source_type}:{source.source_id}:{parse_generation}"


def _document_text(document: SourceDocument) -> str | None:
    value = (document.doc_metadata or {}).get("text")
    return value if isinstance(value, str) else None


def _page_count(document: SourceDocument) -> int:
    metadata = document.doc_metadata or {}
    value = metadata.get("page_count")
    try:
        count = int(value)
    except (TypeError, ValueError):
        count = 0
    if count > 0:
        return count
    text = _document_text(document)
    return (text.count("\f") + 1) if text else 1


def _page_type(
    document: SourceDocument,
    config: ConfigRegistry | None = None,
    space_id: UUID | None = None,
) -> str:
    """Effective page type for one document (metadata first, then classifier)."""

    metadata = document.doc_metadata or {}
    explicit = metadata.get("page_type")
    if isinstance(explicit, str) and explicit in PAGE_TYPES:
        return explicit
    rules = page_type_rules(config, space_id) if config is not None else None
    return classify_page_type(
        mime=document.mime,
        name=document.name,
        head=None,
        metadata=metadata,
        rules=rules,
    )


def _decision(task: ParseTask) -> dict[str, Any]:
    decision = (task.payload or {}).get("router_decision")
    return dict(decision) if isinstance(decision, dict) else {}


def _provider_external(provider: ParseProvider) -> bool:
    return bool(getattr(provider, "external", True))


def _task_context(task: ParseTask) -> RequestContext:
    return RequestContext(
        user_id=task.user_id,
        space_id=task.space_id,
        role="worker",
        request_id=f"parse-task:{task.id}",
        trace_id=str(task.id),
    )


def _normalize_nodes(payload: dict[str, Any], document_id: UUID) -> list[DocNode]:
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_nodes, list):
        return []
    nodes: list[DocNode] = []
    for index, item in enumerate(raw_nodes):
        if not isinstance(item, dict):
            continue
        content = item.get("content")
        if not isinstance(content, str) or not content.strip():
            continue
        page_no = item.get("page_no", item.get("source_page", 1))
        try:
            page = max(1, int(page_no))
        except (TypeError, ValueError):
            page = 1
        node_id = item.get("node_id")
        if not isinstance(node_id, str) or not node_id:
            node_id = hashlib.sha256(
                f"{document_id}:{index}:{content}".encode("utf-8")
            ).hexdigest()[:24]
        metadata = item.get("metadata")
        nodes.append(
            DocNode(
                node_id=node_id,
                node_type=str(item.get("node_type") or "text")[:32],
                content=content,
                page_no=page,
                source_bbox=_parse_bbox(item.get("source_bbox")),
                source_page=page,
                metadata=metadata if isinstance(metadata, dict) else {},
            )
        )
    return nodes


def _parse_bbox(value: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        return tuple(float(item) for item in value)  # type: ignore[return-value]
    except (TypeError, ValueError):
        return None


def _node_to_payload(node: DocNode) -> dict[str, Any]:
    return {
        "node_id": node.node_id,
        "node_type": node.node_type,
        "content": node.content,
        "page_no": node.page_no,
        "source_page": node.source_page,
        "source_bbox": list(node.source_bbox) if node.source_bbox else None,
        "metadata": node.metadata,
    }


def _document_title(nodes: list[DocNode], fallback: str) -> str:
    """Chunk 标题一律用文档名（``source_documents.name``）。

    早先用「第一个 heading 节点的文本」猜标题，但本地 PDF 解析把每行文本都
    当成一个 node（叠加水印/页眉），猜出来的常是「网」「SHIJIE LISHI」这类
    噪声，写进 ``knowledge_chunks.title`` 后既污染关键词检索（标题路 LIKE），
    又让引用显示成无意义字符串。文档名（书名 + 册次）才是稳定的出处标识；
    章节标题仍然保留在 chunk 正文里，信息不丢。
    """

    del nodes  # 保留签名，避免调用点大改；标题不再从节点猜。
    return fallback[:512]


def _float_or_none(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sanitize(value: Any) -> Any:
    """Drop secret-looking keys recursively for the diagnostics endpoint."""

    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(
                marker in lowered
                for marker in (
                    "secret",
                    "token",
                    "password",
                    "credential",
                    "key",
                    "authorization",
                )
            ):
                continue
            cleaned[key] = _sanitize(item)
        return cleaned
    if isinstance(value, list):
        return [_sanitize(item) for item in value]
    return value


__all__ = ["DocumentPipeline", "DocumentRecord", "TaskSnapshot"]