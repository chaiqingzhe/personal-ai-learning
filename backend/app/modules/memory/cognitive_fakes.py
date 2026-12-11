"""记忆–认知契约的**内存假实现**（A.10 提供方测试用）。

实现三个只读服务与能力自述，供认知模块在真实记忆实现尚未接好时独立开发：

* :class:`~app.modules.memory.cognitive_contracts.EvidenceEventReader`（MR-1）
* :class:`~app.modules.memory.cognitive_contracts.MemoryReadService`（MR-2/3/4）
* :class:`~app.modules.memory.cognitive_contracts.SourceChangeFeed`（MR-5/6）
* :class:`~app.modules.memory.cognitive_contracts.ContractCapabilities`（MR-0）

行为与真实实现必须一致的核心语义：

* 默认只返回 ``status=accepted`` 且 ``valid_to IS NULL`` 的断言；
* 跨用户按 id 读取一律 404（``*_not_found``），列表绝不泄露他人数据；
* 未实现的能力抛 ``capability_unsupported``，**绝不返回空列表冒充**；
* 事件游标按 ``(recorded_at, event_id)`` 排序，重复读取同一游标结果稳定；
* 变更流 ``change_seq`` 单调递增，条目为冻结模型。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from uuid import UUID, uuid4

from app.modules.memory.cognitive_contracts import (
    CONTRACT_VERSION,
    ActorType,
    AssertionPage,
    AssertionStatus,
    AssertionView,
    AuthorityLevel,
    CapabilityReport,
    CapabilityStatus,
    CapabilityUnsupportedError,
    ChangeKind,
    ChangePage,
    ChangeRecord,
    ContractContext,
    ContractValidationFailed,
    EventFilters,
    EventPage,
    EventView,
    EvidenceLink,
    MemoryInterface,
    OriginType,
    ResourceNotFound,
    SummaryPage,
    SummaryStatus,
    SummaryTier,
    SummaryView,
    TimeRange,
    UserRequiredError,
    authority_at_least,
    decode_change_cursor,
    decode_event_cursor,
    encode_change_cursor,
    encode_event_cursor,
)

_MAX_PAGE_LIMIT = 500
_MAX_CHANGE_LIMIT = 500


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_aware(value: datetime | None, field_name: str) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        raise ContractValidationFailed(f"{field_name} 必须带时区（UTC）")
    return value


def _validate_limit(limit: int, maximum: int, field_name: str = "limit") -> None:
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise ContractValidationFailed(f"{field_name} 必须是整数")
    if limit < 1 or limit > maximum:
        raise ContractValidationFailed(
            f"{field_name} 必须在 1..{maximum} 之间",
            details={field_name: limit},
        )


def _unique[T](values: Sequence[T]) -> list[T]:
    seen: set[T] = set()
    result: list[T] = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        result.append(value)
    return result


class InMemoryContractProvider:
    """进程内假实现；种子数据通过 ``add_*`` 方法注入。"""

    def __init__(
        self,
        *,
        contract_version: str = CONTRACT_VERSION,
        interfaces: Mapping[MemoryInterface, CapabilityStatus] | None = None,
        event_payload_whitelist_version: str | None = None,
    ) -> None:
        resolved = {
            interface: CapabilityStatus.SUPPORTED for interface in MemoryInterface
        }
        if interfaces:
            resolved.update(interfaces)
        # MR-0 是能力自述本身，永远 supported。
        resolved[MemoryInterface.MR_0] = CapabilityStatus.SUPPORTED
        self._interfaces = resolved
        self._contract_version = contract_version
        self._event_payload_whitelist_version = event_payload_whitelist_version

        self._events: dict[UUID, EventView] = {}
        self._assertions: dict[UUID, AssertionView] = {}
        self._assertion_owners: dict[UUID, UUID] = {}
        self._links: dict[UUID, list[EvidenceLink]] = {}
        self._summaries: dict[UUID, tuple[UUID, SummaryView]] = {}
        self._changes: list[ChangeRecord] = []
        self._next_change_seq = 1

    # ------------------------------------------------------------------ 种子
    def add_event(self, event: EventView) -> EventView:
        """按 ``event_id`` 幂等写入（重复 id 保留首次投影）。"""

        existing = self._events.get(event.event_id)
        if existing is not None:
            return existing
        self._events[event.event_id] = event
        return event

    def add_assertion(
        self,
        user_id: UUID,
        assertion: AssertionView,
        *,
        evidence: Sequence[EvidenceLink] = (),
    ) -> AssertionView:
        """注入一条断言及其证据链接；``user_id`` 是归属键。"""

        existing = self._assertions.get(assertion.assertion_id)
        if existing is not None:
            return existing
        self._assertions[assertion.assertion_id] = assertion
        self._assertion_owners[assertion.assertion_id] = user_id
        self._links[assertion.assertion_id] = list(evidence)
        return assertion

    def add_summary(self, user_id: UUID, summary: SummaryView) -> SummaryView:
        existing = self._summaries.get(summary.summary_id)
        if existing is not None:
            return existing[1]
        self._summaries[summary.summary_id] = (user_id, summary)
        return summary

    def append_change(
        self,
        *,
        user_id: UUID,
        kind: ChangeKind,
        target_type: str,
        target_id: UUID,
        effective_at: datetime,
        recorded_at: datetime | None = None,
        target_version: int | None = None,
        detail: Mapping[str, object] | None = None,
        change_id: UUID | None = None,
    ) -> ChangeRecord:
        """追加一条不可变变更；``change_seq`` 由假实现单调分配。"""

        record = ChangeRecord(
            change_seq=self._next_change_seq,
            change_id=change_id or uuid4(),
            user_id=user_id,
            kind=kind,
            target_type=target_type,
            target_id=target_id,
            target_version=target_version,
            effective_at=effective_at,
            recorded_at=recorded_at or _utc_now(),
            detail=dict(detail or {}),
        )
        self._next_change_seq += 1
        self._changes.append(record)
        return record

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _require_user(ctx: ContractContext) -> UUID:
        if ctx.user_id is None:
            raise UserRequiredError("该接口需要用户身份")
        return ctx.user_id

    def _require_supported(self, interface: MemoryInterface) -> CapabilityStatus:
        status = self._interfaces.get(
            interface, CapabilityStatus.UNSUPPORTED
        )
        if status is CapabilityStatus.UNSUPPORTED:
            raise CapabilityUnsupportedError(
                f"{interface.value} 未实现；不支持的能力不得以空结果冒充",
                details={
                    "interface": interface.value,
                    "status": status.value,
                },
            )
        return status

    # ------------------------------------------------------------------ MR-0
    async def get(self, ctx: ContractContext) -> CapabilityReport:
        """能力自述永不因功能缺失而失败（MR-0）。"""

        return CapabilityReport(
            contract_version=self._contract_version,
            interfaces=dict(self._interfaces),
            event_payload_whitelist_version=self._event_payload_whitelist_version,
            change_feed_available=(
                self._interfaces.get(MemoryInterface.MR_5)
                is not CapabilityStatus.UNSUPPORTED
            ),
        )

    # ------------------------------------------------------------------ MR-1
    async def list_events(
        self,
        ctx: ContractContext,
        *,
        time_range: TimeRange | None = None,
        after: str | None = None,
        limit: int = 50,
        filters: EventFilters | None = None,
        as_of: datetime | None = None,
    ) -> EventPage:
        self._require_supported(MemoryInterface.MR_1)
        user_id = self._require_user(ctx)
        _validate_limit(limit, _MAX_PAGE_LIMIT)
        _ensure_aware(as_of, "as_of")

        position = decode_event_cursor(after) if after is not None else None

        window_start = None
        window_end = None
        if time_range is not None:
            window_start = _ensure_aware(time_range.start, "time_range.start")
            window_end = _ensure_aware(time_range.end, "time_range.end")
            if (
                window_start is not None
                and window_end is not None
                and window_start > window_end
            ):
                raise ContractValidationFailed("time_range.start 不能晚于 end")

        owned = [
            event for event in self._events.values() if event.user_id == user_id
        ]

        selected: list[EventView] = []
        for event in owned:
            if window_start is not None and event.occurred_at < window_start:
                continue
            if window_end is not None and event.occurred_at >= window_end:
                continue
            if as_of is not None and event.recorded_at > as_of:
                continue
            if filters is not None:
                if (
                    filters.knowledge_point_ids
                    and event.knowledge_point_id
                    not in filters.knowledge_point_ids
                ):
                    continue
                if (
                    filters.question_ids
                    and event.question_id not in filters.question_ids
                ):
                    continue
                if (
                    filters.evidence_type is not None
                    and event.evidence_type is not filters.evidence_type
                ):
                    continue
                if (
                    filters.space_id is not None
                    and event.space_id != filters.space_id
                ):
                    continue
            if position is not None and (
                event.recorded_at,
                event.event_id,
            ) <= (position.recorded_at, position.event_id):
                continue
            selected.append(event)

        selected.sort(key=lambda item: (item.recorded_at, item.event_id))
        page = selected[:limit]
        next_cursor = None
        if len(selected) > limit and page:
            last = page[-1]
            next_cursor = encode_event_cursor(last.recorded_at, last.event_id)

        watermark = max(
            (event.recorded_at for event in owned),
            default=None,
        )
        return EventPage(items=page, next_cursor=next_cursor, watermark=watermark)

    async def get_events(
        self,
        ctx: ContractContext,
        event_ids: Sequence[UUID],
    ) -> list[EventView]:
        self._require_supported(MemoryInterface.MR_1)
        user_id = self._require_user(ctx)
        result: list[EventView] = []
        for event_id in _unique(list(event_ids)):
            event = self._events.get(event_id)
            if event is None or event.user_id != user_id:
                # 不属于当前账号的事件一律视为不存在（防枚举）。
                continue
            result.append(event)
        return result

    # ------------------------------------------------------------------ MR-2/3/4
    async def list_assertions(
        self,
        ctx: ContractContext,
        *,
        status: AssertionStatus | None = None,
        valid_at: datetime | None = None,
        as_of: datetime | None = None,
        subject: str | None = None,
        predicate: str | None = None,
        authority_min: AuthorityLevel | None = None,
        origin_type: OriginType | None = None,
        updated_since: datetime | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> AssertionPage:
        self._require_supported(MemoryInterface.MR_2)
        user_id = self._require_user(ctx)
        _validate_limit(limit, _MAX_PAGE_LIMIT)
        if offset < 0:
            raise ContractValidationFailed("offset 不能为负")
        _ensure_aware(valid_at, "valid_at")
        _ensure_aware(as_of, "as_of")
        _ensure_aware(updated_since, "updated_since")

        items = [
            assertion
            for assertion in self._assertions.values()
            if self._assertion_owners.get(assertion.assertion_id) == user_id
        ]

        filtered: list[AssertionView] = []
        for assertion in items:
            if status is None:
                if assertion.status is not AssertionStatus.ACCEPTED:
                    continue
                # ``valid_at`` 表达历史时点，此时由有效区间决定，不再强制
                # 「当前有效」（valid_to IS NULL）。
                if valid_at is None and assertion.valid_to is not None:
                    continue
            elif assertion.status is not status:
                continue

            if valid_at is not None:
                if assertion.valid_from > valid_at:
                    continue
                if assertion.valid_to is not None and valid_at >= assertion.valid_to:
                    continue
            if as_of is not None and assertion.recorded_at > as_of:
                continue
            if subject is not None and subject not in (
                assertion.subject_id,
                assertion.subject_type,
            ):
                continue
            if predicate is not None and assertion.predicate != predicate:
                continue
            if authority_min is not None and not authority_at_least(
                assertion.authority_level, authority_min
            ):
                continue
            if origin_type is not None and assertion.origin_type is not origin_type:
                continue
            if (
                updated_since is not None
                and assertion.updated_at < updated_since
            ):
                continue
            filtered.append(assertion)

        filtered.sort(
            key=lambda item: (item.updated_at, str(item.assertion_id)),
            reverse=True,
        )
        total = len(filtered)
        page = filtered[offset : offset + limit]
        return AssertionPage(items=page, total=total, limit=limit, offset=offset)

    async def get_assertion(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> AssertionView:
        self._require_supported(MemoryInterface.MR_2)
        user_id = self._require_user(ctx)
        assertion = self._assertions.get(assertion_id)
        if assertion is None or self._assertion_owners.get(assertion_id) != user_id:
            raise ResourceNotFound("assertion", assertion_id)
        return assertion

    async def get_assertion_evidence(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> list[EvidenceLink]:
        self._require_supported(MemoryInterface.MR_3)
        user_id = self._require_user(ctx)
        if (
            assertion_id not in self._assertions
            or self._assertion_owners.get(assertion_id) != user_id
        ):
            raise ResourceNotFound("assertion", assertion_id)
        return list(self._links.get(assertion_id, ()))

    async def list_summaries(
        self,
        ctx: ContractContext,
        *,
        tier: SummaryTier | None = None,
        scope: str | None = None,
        generated_since: datetime | None = None,
        status: SummaryStatus | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> SummaryPage:
        self._require_supported(MemoryInterface.MR_4)
        user_id = self._require_user(ctx)
        _validate_limit(limit, _MAX_PAGE_LIMIT)
        if offset < 0:
            raise ContractValidationFailed("offset 不能为负")
        _ensure_aware(generated_since, "generated_since")

        filtered: list[SummaryView] = []
        for owner, summary in self._summaries.values():
            if owner != user_id:
                continue
            if status is None:
                if summary.status is not SummaryStatus.ACTIVE:
                    continue
            elif summary.status is not status:
                continue
            if tier is not None and summary.tier is not tier:
                continue
            if scope is not None and summary.scope != scope:
                continue
            if (
                generated_since is not None
                and summary.generated_at < generated_since
            ):
                continue
            filtered.append(summary)

        filtered.sort(
            key=lambda item: (item.generated_at, str(item.summary_id)),
            reverse=True,
        )
        total = len(filtered)
        page = filtered[offset : offset + limit]
        return SummaryPage(items=page, total=total, limit=limit, offset=offset)

    # ------------------------------------------------------------------ MR-5/6
    async def get_changes(
        self,
        ctx: ContractContext,
        *,
        after: str | None = None,
        limit: int = 100,
        kinds: Sequence[ChangeKind] | None = None,
        user_id: UUID | None = None,
    ) -> ChangePage:
        self._require_supported(MemoryInterface.MR_5)
        _validate_limit(limit, _MAX_CHANGE_LIMIT)

        if ctx.actor_type is ActorType.JOB:
            target_user = user_id
        else:
            target_user = self._require_user(ctx)

        position = decode_change_cursor(after) if after is not None else None
        allowed_kinds = set(kinds) if kinds is not None else None

        selected: list[ChangeRecord] = []
        for record in self._changes:
            if target_user is not None and record.user_id != target_user:
                continue
            if allowed_kinds is not None and record.kind not in allowed_kinds:
                continue
            if position is not None and record.change_seq <= position.change_seq:
                continue
            selected.append(record)

        selected.sort(key=lambda item: item.change_seq)
        page = selected[:limit]
        next_cursor = None
        if len(selected) > limit and page:
            next_cursor = encode_change_cursor(page[-1].change_seq)
        feed_watermark = max(
            (record.change_seq for record in self._changes),
            default=None,
        )
        return ChangePage(
            items=page,
            next_cursor=next_cursor,
            feed_watermark=feed_watermark,
        )

    async def find_references(
        self,
        ctx: ContractContext,
        *,
        event_ids: Sequence[UUID] | None = None,
        message_ids: Sequence[UUID] | None = None,
    ) -> list[UUID]:
        self._require_supported(MemoryInterface.MR_6)
        user_id = self._require_user(ctx)

        event_set = set(event_ids or ())
        message_set = set(message_ids or ())
        if not event_set and not message_set:
            return []

        found: list[UUID] = []
        for assertion_id, owner in self._assertion_owners.items():
            if owner != user_id:
                continue
            for link in self._links.get(assertion_id, ()):
                if (
                    link.event_id in event_set
                    or link.message_id in message_set
                ):
                    found.append(assertion_id)
                    break
        return found


__all__ = ["InMemoryContractProvider"]
