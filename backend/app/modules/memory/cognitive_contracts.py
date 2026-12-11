"""记忆–认知共同接口契约 v0.2-baseline（提供方侧形状定义）。

对应 ``docs/architecture/memory-cognitive-contract.md`` 附录：

* A.3 标识、时间与 ``scope_hash`` 规范化；
* A.4 统一词表（状态 / 权威等级 / 证据来源 / 断言类型 / 层级 / 变更种类）；
* A.5 MR-0…MR-6 的模型与 Protocol；
* A.9 统一错误码。

本文件只定义**跨模块可见的形状**，不实现存储或查询；写入方仍是 ``memory_*``
表与 ``SourceChangeFeed`` 的所有者。所有模型 ``frozen`` + ``extra=forbid``，
避免消费者误以为可以回写或夹带未约定字段。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from types import MappingProxyType
from typing import Any, Protocol, runtime_checkable
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.kernel.contracts.context import RequestContext
from app.kernel.contracts.evidence import EvidenceType
from app.kernel.errors import AppError

#: 契约版本号；与 ``memory-cognitive-contract.md`` 的基线版本保持一致。
CONTRACT_VERSION = "v0.2-baseline"

# ---------------------------------------------------------------------------
# A.9 统一错误码（模块可扩展，不得改变已有含义）
# ---------------------------------------------------------------------------
USER_REQUIRED = "user_required"
VALIDATION_FAILED = "validation_failed"
EVIDENCE_REQUIRED = "evidence_required"
INVALID_CURSOR = "invalid_cursor"
CAPABILITY_UNSUPPORTED = "capability_unsupported"
VERSION_MISMATCH = "version_mismatch"
IDEMPOTENCY_CONFLICT = "idempotency_conflict"
RATE_LIMITED = "rate_limited"
DEPENDENCY_UNAVAILABLE = "dependency_unavailable"

ASSERTION_NOT_FOUND = "assertion_not_found"
SUMMARY_NOT_FOUND = "summary_not_found"
EVENT_NOT_FOUND = "event_not_found"
MESSAGE_NOT_FOUND = "message_not_found"
CHANGE_NOT_FOUND = "change_not_found"


def not_found_code(entity: str) -> str:
    """A.9 的 ``404 *_not_found``：按实体名生成错误码。"""

    return f"{entity}_not_found"


class ContractError(AppError):
    """契约异常基类；沿用内核 ``AppError`` 的 ``code/status_code/details``。

    第一个位置参数是 ``message``（与 :class:`AppError` 的 ``code`` 首参不同）：
    契约错误码由子类固定，调用方不应有机会覆写含义。
    """

    code = "contract_error"
    status_code = 400

    def __init__(
        self,
        message: str = "契约错误",
        *,
        code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(code=code, message=message, details=details)


class UserRequiredError(ContractError):
    """``ctx.user_id`` 为空时的 fail-closed 结果。"""

    code = USER_REQUIRED
    status_code = 401


class ContractValidationFailed(ContractError):
    """契约参数非法（例如 ``limit`` 越界）。"""

    code = VALIDATION_FAILED
    status_code = 422


class InvalidCursor(ContractError):
    """游标不是服务端编码的不透明字符串，或版本/载荷不合法。"""

    code = INVALID_CURSOR
    status_code = 422


class CapabilityUnsupportedError(ContractError):
    """约定的能力未实现；绝不以空结果冒充。"""

    code = CAPABILITY_UNSUPPORTED
    status_code = 422


class ResourceNotFound(ContractError):
    """按 id 读取不存在或不属于当前账号（统一 404 语义，防枚举）。"""

    code = ASSERTION_NOT_FOUND
    status_code = 404

    def __init__(
        self,
        entity: str,
        resource_id: object,
        *,
        message: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {"entity": entity, "id": str(resource_id)}
        if details:
            payload.update(details)
        super().__init__(
            code=not_found_code(entity),
            message=message or f"{entity} 不存在",
            details=payload,
        )


# ---------------------------------------------------------------------------
# 调用上下文（A.3）
# ---------------------------------------------------------------------------
class ActorType(str, Enum):
    USER = "user"
    SYSTEM = "system"
    JOB = "job"


class ContractModel(BaseModel):
    """所有契约模型的共同配置：只读投影 + 禁止未知字段。"""

    model_config = ConfigDict(frozen=True, extra="forbid")


class ContractContext(ContractModel):
    """A.3 规定的跨模块调用上下文。

    ``user_id`` 只来自认证上下文，绝不接受客户端传入；``actor_type=job`` 的
    离线作业才允许在变更流上跨用户读取（A.5 MR-5）。
    """

    user_id: UUID | None = None
    request_id: str = Field(min_length=1)
    actor_type: ActorType = ActorType.USER
    purpose: str = "memory_contract_read"
    space_id: UUID | None = None

    @classmethod
    def from_request_context(
        cls,
        ctx: RequestContext,
        *,
        actor_type: ActorType = ActorType.USER,
        purpose: str = "memory_contract_read",
    ) -> "ContractContext":
        """把内核 ``RequestContext`` 桥接为契约上下文（actor_type 需显式给）。"""

        return cls(
            user_id=ctx.user_id,
            request_id=ctx.request_id,
            actor_type=actor_type,
            purpose=purpose,
            space_id=ctx.space_id,
        )


# ---------------------------------------------------------------------------
# A.4 统一词表
# ---------------------------------------------------------------------------
class AssertionStatus(str, Enum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    CONFLICTED = "conflicted"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"
    RETRACTED = "retracted"
    ARCHIVED = "archived"
    DELETED = "deleted"


class AuthorityLevel(str, Enum):
    """L0–L3 四值枚举；L4 = ``self_report`` + ``external_unverified``。"""

    OFFICIAL = "official"
    VERIFIED = "verified"
    SELF_REPORT = "self_report"
    MODEL_INFERENCE = "model_inference"


class SourceKind(str, Enum):
    ATTEMPT_EVENT = "attempt_event"
    USER_UTTERANCE = "user_utterance"
    SYSTEM_OBSERVATION = "system_observation"
    AI_EXTRACTION = "ai_extraction"


class EvidenceRole(str, Enum):
    SUPPORTS = "supports"
    CONTRADICTS = "contradicts"
    CONTEXT = "context"


class AssertionType(str, Enum):
    FACT = "fact"
    PREFERENCE = "preference"
    GOAL = "goal"
    OBSERVATION = "observation"
    SUMMARY = "summary"


class OriginType(str, Enum):
    USER_STATED = "user_stated"
    SYSTEM_OBSERVED = "system_observed"
    AI_INFERRED = "ai_inferred"


class SummaryTier(str, Enum):
    SHORT = "short"
    MID = "mid"
    LONG = "long"


class SummaryStatus(str, Enum):
    ACTIVE = "active"
    STALE = "stale"
    SUPERSEDED = "superseded"


class ChangeKind(str, Enum):
    """变更流种类；新事件追加不进入变更流（A.4 / MR-1）。"""

    EVENT_CORRECTED = "event_corrected"
    EVENT_DELETED = "event_deleted"
    MESSAGE_DELETED = "message_deleted"
    EVENTS_ERASED = "events_erased"
    ASSERTION_CREATED = "assertion_created"
    ASSERTION_ACCEPTED = "assertion_accepted"
    ASSERTION_SUPERSEDED = "assertion_superseded"
    ASSERTION_CONFLICTED = "assertion_conflicted"
    ASSERTION_REJECTED = "assertion_rejected"
    ASSERTION_RETRACTED = "assertion_retracted"
    ASSERTION_ARCHIVED = "assertion_archived"
    ASSERTION_DELETED = "assertion_deleted"
    SUMMARY_REBUILT = "summary_rebuilt"
    MEMORY_ERASED = "memory_erased"


class PayloadProvenance(str, Enum):
    """A.5 ``payload_projection`` 每个白名单键的来源标记。"""

    PARSED = "parsed"
    FALLBACK = "fallback"
    ABSENT = "absent"


class CapabilityStatus(str, Enum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    DEGRADED = "degraded"


class MemoryInterface(str, Enum):
    """MR-0…MR-6 接口标识（``ContractCapabilities.get`` 的键）。"""

    MR_0 = "MR-0"
    MR_1 = "MR-1"
    MR_2 = "MR-2"
    MR_3 = "MR-3"
    MR_4 = "MR-4"
    MR_5 = "MR-5"
    MR_6 = "MR-6"


#: 遗留别名（现有 API/数据）→ 规范名（A.4 / DP-10）。
LEGACY_STATUS_ALIASES: Mapping[str, AssertionStatus] = MappingProxyType(
    {
        "active": AssertionStatus.ACCEPTED,
        "archived": AssertionStatus.ARCHIVED,
    }
)

#: 权威等级由高到低；数值越小越权威。
AUTHORITY_RANK: Mapping[AuthorityLevel, int] = MappingProxyType(
    {
        AuthorityLevel.OFFICIAL: 0,
        AuthorityLevel.VERIFIED: 1,
        AuthorityLevel.SELF_REPORT: 2,
        AuthorityLevel.MODEL_INFERENCE: 3,
    }
)

#: 可直接支撑 ``accepted`` 的证据来源；``ai_extraction`` 被刻意排除（A.4）。
ACCEPTED_SUPPORTING_SOURCE_KINDS: frozenset[SourceKind] = frozenset(
    {
        SourceKind.ATTEMPT_EVENT,
        SourceKind.USER_UTTERANCE,
        SourceKind.SYSTEM_OBSERVATION,
    }
)


def normalize_assertion_status(value: str | AssertionStatus) -> AssertionStatus:
    """把规范名或遗留别名（``active`` → ``accepted``）归一为规范枚举。"""

    if isinstance(value, AssertionStatus):
        return value
    alias = LEGACY_STATUS_ALIASES.get(value)
    if alias is not None:
        return alias
    return AssertionStatus(value)


def can_support_accepted(source_kinds: Sequence[SourceKind | str]) -> bool:
    """三源证据校验：仅凭 ``ai_extraction`` 不能支撑 ``accepted``。

    任一 ``attempt_event`` / ``user_utterance`` / ``system_observation`` 存在即
    可进入 ``accepted`` 治理流程（``user_utterance`` 还须绑定原话元数据，由
    ``EvidenceLink`` 的 ``message_id/session_id/utterance_hash`` 强制）。
    """

    kinds = {SourceKind(value) for value in source_kinds}
    return bool(kinds & ACCEPTED_SUPPORTING_SOURCE_KINDS)


def authority_at_least(
    actual: AuthorityLevel,
    minimum: AuthorityLevel,
) -> bool:
    """``actual`` 的权威度是否不低于 ``minimum``（L0 最高）。"""

    return AUTHORITY_RANK[actual] <= AUTHORITY_RANK[minimum]


# ---------------------------------------------------------------------------
# A.5 事件投影与读模型
# ---------------------------------------------------------------------------
class TimeRange(ContractModel):
    """按 ``occurred_at`` 过滤的时间窗；边界为 ``[start, end)``。"""

    start: datetime | None = None
    end: datetime | None = None


class EventFilters(ContractModel):
    """MR-1 的可选过滤条件（``space_id`` 仅来源过滤，不是权限边界）。"""

    knowledge_point_ids: list[UUID] = Field(default_factory=list)
    question_ids: list[UUID] = Field(default_factory=list)
    evidence_type: EvidenceType | None = None
    space_id: UUID | None = None


class PayloadProjectionField(ContractModel):
    """白名单键投影：``value`` + ``provenance``（CP-001 最终确定键集合）。"""

    value: Any = None
    provenance: PayloadProvenance


class EventView(ContractModel):
    """``attempt_events`` 的只读投影；保留 ``payload_hash`` 供完整性核对。"""

    event_id: UUID
    user_id: UUID
    space_id: UUID | None = None
    question_id: UUID | None = None
    knowledge_point_id: UUID | None = None
    evidence_type: EvidenceType
    is_correct: bool | None = None
    occurred_at: datetime
    recorded_at: datetime
    payload_hash: str
    corrects_event_id: UUID | None = None
    event_schema_version: str
    payload_projection: dict[str, PayloadProjectionField] = Field(
        default_factory=dict
    )


class EvidenceSummary(ContractModel):
    """``AssertionView.evidence_summary``：条数、角色分布与来源集合。"""

    count: int = Field(default=0, ge=0)
    roles: dict[EvidenceRole, int] = Field(default_factory=dict)
    source_kinds: list[SourceKind] = Field(default_factory=list)


class AssertionView(ContractModel):
    """记忆断言的只读投影（A.5）。"""

    assertion_id: UUID
    subject_type: str
    subject_id: str
    predicate: str
    object_value: Any = None
    object_type: str
    assertion_type: AssertionType
    origin_type: OriginType
    source_kinds: list[SourceKind]
    authority_level: AuthorityLevel
    confidence: float = Field(ge=0.0, le=1.0)
    confidence_calibrated: bool = False
    status: AssertionStatus
    valid_from: datetime
    valid_to: datetime | None = None
    recorded_at: datetime
    updated_at: datetime
    version: int = Field(default=1, ge=1)
    supersedes_id: UUID | None = None
    conflict_group_id: UUID | None = None
    content: str
    evidence_summary: EvidenceSummary = Field(default_factory=EvidenceSummary)
    review_required: bool = False
    derivation_run_id: UUID | None = None
    schema_version: str


class SummaryView(ContractModel):
    """摘要视图：永远是派生物，不得成为唯一存储。"""

    summary_id: UUID
    tier: SummaryTier
    scope: str
    content: str
    source_assertion_ids: list[UUID] = Field(default_factory=list)
    source_event_count: int = Field(default=0, ge=0)
    generated_at: datetime
    generator_version: str
    status: SummaryStatus = SummaryStatus.ACTIVE


class EvidenceLink(ContractModel):
    """MR-3 的证据链接；``source_kind`` 与来源 id 必须自洽。"""

    source_kind: SourceKind
    event_id: UUID | None = None
    message_id: UUID | None = None
    session_id: str | None = None
    utterance_hash: str | None = None
    evidence_role: EvidenceRole
    quote: str | None = None
    relevance_score: float | None = Field(default=None, ge=0.0, le=1.0)


class ChangeRecord(ContractModel):
    """MR-5 变更条目：不可变、至少一次投递。"""

    change_seq: int = Field(ge=0)
    change_id: UUID
    user_id: UUID
    kind: ChangeKind
    target_type: str
    target_id: UUID
    target_version: int | None = Field(default=None, ge=1)
    effective_at: datetime
    recorded_at: datetime
    detail: dict[str, Any] = Field(default_factory=dict)


class CapabilityReport(ContractModel):
    """MR-0：能力自述；永不因功能缺失而失败。"""

    contract_version: str = CONTRACT_VERSION
    interfaces: dict[MemoryInterface, CapabilityStatus] = Field(
        default_factory=lambda: {
            interface: CapabilityStatus.UNSUPPORTED for interface in MemoryInterface
        }
    )
    event_payload_whitelist_version: str | None = None
    change_feed_available: bool = False


# ---------------------------------------------------------------------------
# 分页返回
# ---------------------------------------------------------------------------
class EventPage(ContractModel):
    items: list[EventView]
    next_cursor: str | None = None
    watermark: datetime | None = None


class ChangePage(ContractModel):
    items: list[ChangeRecord]
    next_cursor: str | None = None
    feed_watermark: int | None = None


class AssertionPage(ContractModel):
    items: list[AssertionView]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


class SummaryPage(ContractModel):
    items: list[SummaryView]
    total: int = Field(ge=0)
    limit: int = Field(ge=1)
    offset: int = Field(ge=0)


# ---------------------------------------------------------------------------
# A.3 不透明游标编解码
# ---------------------------------------------------------------------------
_EVENT_CURSOR_PREFIX = "mce1."
_CHANGE_CURSOR_PREFIX = "mcc1."
_CURSOR_VERSION = 1


@dataclass(frozen=True, slots=True)
class DecodedEventCursor:
    """事件游标解码后的服务端排序位置 ``(recorded_at, event_id)``。"""

    recorded_at: datetime
    event_id: UUID


@dataclass(frozen=True, slots=True)
class DecodedChangeCursor:
    """变更游标解码后的 ``change_seq``。"""

    change_seq: int


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    try:
        return base64.b64decode(
            text + padding,
            altchars=b"-_",
            validate=True,
        )
    except (binascii.Error, ValueError) as exc:
        raise InvalidCursor(
            "游标不是合法的 base64url",
            details={"cursor": text},
        ) from exc


def _encode_cursor(prefix: str, payload: Mapping[str, Any]) -> str:
    material = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return prefix + _b64url_encode(material.encode("utf-8"))


def _decode_cursor_payload(cursor: str, prefix: str) -> Mapping[str, Any]:
    if not isinstance(cursor, str) or not cursor.startswith(prefix):
        raise InvalidCursor(
            "游标格式非法或版本前缀不匹配",
            details={"cursor": str(cursor)[:64]},
        )
    raw = _b64url_decode(cursor[len(prefix) :])
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise InvalidCursor(
            "游标载荷不是合法 JSON",
            details={"cursor": cursor[:64]},
        ) from exc
    if not isinstance(payload, dict):
        raise InvalidCursor(
            "游标载荷必须是 JSON 对象",
            details={"cursor": cursor[:64]},
        )
    if payload.get("v") != _CURSOR_VERSION:
        raise InvalidCursor(
            "游标版本不受支持",
            details={"cursor": cursor[:64], "version": payload.get("v")},
        )
    return payload


def _parse_utc(value: object) -> datetime:
    if not isinstance(value, str):
        raise InvalidCursor("游标时间字段必须是 ISO-8601 字符串")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise InvalidCursor("游标时间字段不是合法 ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InvalidCursor("游标时间字段必须带时区")
    return parsed.astimezone(timezone.utc)


def encode_event_cursor(recorded_at: datetime, event_id: UUID) -> str:
    """编码事件游标；排序键为服务端写入顺序 ``(recorded_at, event_id)``。"""

    if recorded_at.tzinfo is None or recorded_at.utcoffset() is None:
        raise InvalidCursor("事件游标时间必须带时区")
    moment = recorded_at.astimezone(timezone.utc)
    return _encode_cursor(
        _EVENT_CURSOR_PREFIX,
        {
            "v": _CURSOR_VERSION,
            "recorded_at": moment.isoformat().replace("+00:00", "Z"),
            "event_id": str(event_id),
        },
    )


def decode_event_cursor(cursor: str) -> DecodedEventCursor:
    """解码事件游标；任何非法输入都抛 :class:`InvalidCursor`。"""

    payload = _decode_cursor_payload(cursor, _EVENT_CURSOR_PREFIX)
    recorded_at = _parse_utc(payload.get("recorded_at"))
    try:
        event_id = UUID(str(payload.get("event_id")))
    except (ValueError, AttributeError, TypeError) as exc:
        raise InvalidCursor(
            "事件游标缺少合法 event_id",
            details={"cursor": cursor[:64]},
        ) from exc
    return DecodedEventCursor(recorded_at=recorded_at, event_id=event_id)


def encode_change_cursor(change_seq: int) -> str:
    """编码变更游标；``change_seq`` 必须是非负整数。"""

    if not isinstance(change_seq, int) or isinstance(change_seq, bool):
        raise InvalidCursor("change_seq 必须是整数")
    if change_seq < 0:
        raise InvalidCursor("change_seq 不能为负")
    return _encode_cursor(
        _CHANGE_CURSOR_PREFIX,
        {"v": _CURSOR_VERSION, "change_seq": change_seq},
    )


def decode_change_cursor(cursor: str) -> DecodedChangeCursor:
    """解码变更游标；任何非法输入都抛 :class:`InvalidCursor`。"""

    payload = _decode_cursor_payload(cursor, _CHANGE_CURSOR_PREFIX)
    value = payload.get("change_seq")
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise InvalidCursor(
            "变更游标缺少合法 change_seq",
            details={"cursor": cursor[:64]},
        )
    return DecodedChangeCursor(change_seq=value)


# ---------------------------------------------------------------------------
# A.3 scope_hash 规范化
# ---------------------------------------------------------------------------
def _normalize_scope_value(value: Any) -> Any:
    """键排序、UTC 时间、字符串去空白；返回值可直接交给 ``json.dumps``。"""

    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("scope_hash 只接受带时区的时间（统一 UTC）")
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Enum):
        return _normalize_scope_value(value.value)
    if isinstance(value, Mapping):
        ordered = sorted(value.items(), key=lambda item: str(item[0]))
        return {str(key): _normalize_scope_value(item) for key, item in ordered}
    if isinstance(value, (list, tuple)):
        return [_normalize_scope_value(item) for item in value]
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return value
    raise TypeError(f"scope_hash 不支持的载荷类型: {type(value)!r}")


def canonical_scope_hash(payload: Mapping[str, Any]) -> str:
    """``sha256(规范化 JSON)``：键排序、UTC 时间、去空白（A.3）。

    规范化后的 JSON 使用 ``sort_keys`` 与无空格分隔符；时间统一换算到 UTC
    并以 ``Z`` 结尾；字符串两端空白被剥离。相同的逻辑载荷必须得到相同的
    摘要，与键顺序、时区偏移、外层写法无关。
    """

    normalized = _normalize_scope_value(payload)
    material = json.dumps(
        normalized,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


#: 测试向量 1：混合 UUID / UTC 偏移 / 需要去空白的字符串。
SCOPE_HASH_VECTOR_1: Mapping[str, Any] = {
    "user_id": UUID("11111111-1111-1111-1111-111111111111"),
    "as_of": datetime(
        2026, 12, 10, 16, 30, tzinfo=timezone.utc
    ),
    "filters": {
        "knowledge_point_ids": [UUID("22222222-2222-2222-2222-222222222222")],
        "evidence_type": " E1 ",
        "question_ids": [],
    },
    "include_archived": False,
}
SCOPE_HASH_VECTOR_1_SHA256 = (
    "ae725a418db062abf4290a15333959dd2fed2b3c3b7173cc83cfb57a57b7eb1f"
)

#: 测试向量 2：不同字段与类型组合（布尔/嵌套计数）。
SCOPE_HASH_VECTOR_2: Mapping[str, Any] = {
    "scope": "knowledge_point:algebra",
    "population_prior_used": True,
    "valid_until": datetime(2026, 12, 31, 23, 59, 59, tzinfo=timezone.utc),
    "counts": {"n": 12, "effective_n": 10},
}
SCOPE_HASH_VECTOR_2_SHA256 = (
    "e01f68ede165722be11b940a7e574e8a69d83ea51dd5d89008874286d5ed11c2"
)

#: ``(payload, expected_sha256)`` 对，供契约测试直接遍历。
SCOPE_HASH_TEST_VECTORS: tuple[tuple[Mapping[str, Any], str], ...] = (
    (SCOPE_HASH_VECTOR_1, SCOPE_HASH_VECTOR_1_SHA256),
    (SCOPE_HASH_VECTOR_2, SCOPE_HASH_VECTOR_2_SHA256),
)


# ---------------------------------------------------------------------------
# A.5 只读服务 Protocol（MR-0…MR-6）
# ---------------------------------------------------------------------------
@runtime_checkable
class ContractCapabilities(Protocol):
    """MR-0：能力自述。"""

    async def get(self, ctx: ContractContext) -> CapabilityReport: ...


@runtime_checkable
class EvidenceEventReader(Protocol):
    """MR-1：事件读取门面（对 ``attempts`` 权威的只读透传）。"""

    async def list_events(
        self,
        ctx: ContractContext,
        *,
        time_range: TimeRange | None = None,
        after: str | None = None,
        limit: int = 50,
        filters: EventFilters | None = None,
        as_of: datetime | None = None,
    ) -> EventPage: ...

    async def get_events(
        self,
        ctx: ContractContext,
        event_ids: Sequence[UUID],
    ) -> list[EventView]: ...


@runtime_checkable
class MemoryReadService(Protocol):
    """MR-2/3/4：断言、断言证据与摘要的只读访问。"""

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
    ) -> AssertionPage: ...

    async def get_assertion(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> AssertionView: ...

    async def get_assertion_evidence(
        self,
        ctx: ContractContext,
        assertion_id: UUID,
    ) -> list[EvidenceLink]: ...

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
    ) -> SummaryPage: ...


@runtime_checkable
class SourceChangeFeed(Protocol):
    """MR-5/6：源数据变更流与引用反查。"""

    async def get_changes(
        self,
        ctx: ContractContext,
        *,
        after: str | None = None,
        limit: int = 100,
        kinds: Sequence[ChangeKind] | None = None,
        user_id: UUID | None = None,
    ) -> ChangePage: ...

    async def find_references(
        self,
        ctx: ContractContext,
        *,
        event_ids: Sequence[UUID] | None = None,
        message_ids: Sequence[UUID] | None = None,
    ) -> list[UUID]: ...


__all__ = [
    "ACCEPTED_SUPPORTING_SOURCE_KINDS",
    "ASSERTION_NOT_FOUND",
    "AUTHORITY_RANK",
    "ActorType",
    "AssertionPage",
    "AssertionStatus",
    "AssertionType",
    "AssertionView",
    "AuthorityLevel",
    "CHANGE_NOT_FOUND",
    "CONTRACT_VERSION",
    "CapabilityReport",
    "CapabilityStatus",
    "CapabilityUnsupportedError",
    "ChangeKind",
    "ChangePage",
    "ChangeRecord",
    "ContractCapabilities",
    "ContractContext",
    "ContractError",
    "ContractModel",
    "ContractValidationFailed",
    "DecodedChangeCursor",
    "DecodedEventCursor",
    "EVENT_NOT_FOUND",
    "EVIDENCE_REQUIRED",
    "EventFilters",
    "EventPage",
    "EventView",
    "EvidenceEventReader",
    "EvidenceLink",
    "EvidenceRole",
    "EvidenceSummary",
    "INVALID_CURSOR",
    "InvalidCursor",
    "LEGACY_STATUS_ALIASES",
    "MESSAGE_NOT_FOUND",
    "MemoryInterface",
    "MemoryReadService",
    "OriginType",
    "PayloadProjectionField",
    "PayloadProvenance",
    "ResourceNotFound",
    "SCOPE_HASH_TEST_VECTORS",
    "SCOPE_HASH_VECTOR_1",
    "SCOPE_HASH_VECTOR_1_SHA256",
    "SCOPE_HASH_VECTOR_2",
    "SCOPE_HASH_VECTOR_2_SHA256",
    "SUMMARY_NOT_FOUND",
    "SourceChangeFeed",
    "SourceKind",
    "SummaryPage",
    "SummaryStatus",
    "SummaryTier",
    "SummaryView",
    "TimeRange",
    "USER_REQUIRED",
    "UserRequiredError",
    "VALIDATION_FAILED",
    "authority_at_least",
    "can_support_accepted",
    "canonical_scope_hash",
    "decode_change_cursor",
    "decode_event_cursor",
    "encode_change_cursor",
    "encode_event_cursor",
    "normalize_assertion_status",
    "not_found_code",
]
