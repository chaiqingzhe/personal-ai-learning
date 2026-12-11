"""提供方契约测试：模型形状、枚举、游标、scope_hash 与错误码。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.kernel.contracts.evidence import EvidenceType
from app.modules.memory.cognitive_contracts import (
    ASSERTION_NOT_FOUND,
    CAPABILITY_UNSUPPORTED,
    CONTRACT_VERSION,
    INVALID_CURSOR,
    SCOPE_HASH_TEST_VECTORS,
    SCOPE_HASH_VECTOR_1_SHA256,
    USER_REQUIRED,
    AssertionStatus,
    AssertionView,
    AuthorityLevel,
    CapabilityReport,
    CapabilityStatus,
    CapabilityUnsupportedError,
    ChangeKind,
    ChangePage,
    ContractCapabilities,
    ContractValidationFailed,
    EventFilters,
    EventPage,
    EventView,
    EvidenceLink,
    EvidenceRole,
    InvalidCursor,
    MemoryInterface,
    MemoryReadService,
    OriginType,
    PayloadProvenance,
    ResourceNotFound,
    SourceKind,
    SummaryStatus,
    SummaryTier,
    UserRequiredError,
    can_support_accepted,
    canonical_scope_hash,
    decode_change_cursor,
    decode_event_cursor,
    encode_change_cursor,
    encode_event_cursor,
    normalize_assertion_status,
)

EVENT_REQUIRED_FIELDS = (
    "event_id",
    "user_id",
    "evidence_type",
    "occurred_at",
    "recorded_at",
    "payload_hash",
    "event_schema_version",
)

ASSERTION_REQUIRED_FIELDS = (
    "assertion_id",
    "subject_type",
    "subject_id",
    "predicate",
    "object_type",
    "assertion_type",
    "origin_type",
    "source_kinds",
    "authority_level",
    "confidence",
    "status",
    "valid_from",
    "recorded_at",
    "updated_at",
    "content",
    "schema_version",
)


def test_event_view_shape_is_strict(make_event):
    event = make_event()
    dumped = event.model_dump()

    assert set(EVENT_REQUIRED_FIELDS) <= set(dumped)
    for missing in EVENT_REQUIRED_FIELDS:
        broken = dict(dumped)
        broken.pop(missing)
        with pytest.raises(ValidationError):
            EventView(**broken)

    with pytest.raises(ValidationError):
        EventView(**dumped, unexpected_field=True)
    with pytest.raises(ValidationError):
        event.event_id = uuid4()


def test_assertion_view_shape_is_strict(make_assertion):
    assertion = make_assertion()
    dumped = assertion.model_dump()

    assert set(ASSERTION_REQUIRED_FIELDS) <= set(dumped)
    for missing in ASSERTION_REQUIRED_FIELDS:
        broken = dict(dumped)
        broken.pop(missing)
        with pytest.raises(ValidationError):
            AssertionView(**broken)

    with pytest.raises(ValidationError):
        AssertionView(**dumped, unexpected_field=True)
    with pytest.raises(ValidationError):
        assertion.status = AssertionStatus.REJECTED


def test_page_models_require_items():
    with pytest.raises(ValidationError):
        EventPage()
    with pytest.raises(ValidationError):
        ChangePage()

    assert EventPage(items=[]).items == []
    assert ChangePage(items=[]).items == []


def test_assertion_status_canonical_values():
    assert {item.value for item in AssertionStatus} == {
        "proposed",
        "accepted",
        "conflicted",
        "superseded",
        "rejected",
        "retracted",
        "archived",
        "deleted",
    }
    assert normalize_assertion_status("active") is AssertionStatus.ACCEPTED
    assert normalize_assertion_status("archived") is AssertionStatus.ARCHIVED
    assert normalize_assertion_status("accepted") is AssertionStatus.ACCEPTED
    with pytest.raises(ValueError):
        normalize_assertion_status("activee")


def test_other_canonical_enum_values():
    assert {item.value for item in AuthorityLevel} == {
        "official",
        "verified",
        "self_report",
        "model_inference",
    }
    assert {item.value for item in SourceKind} == {
        "attempt_event",
        "user_utterance",
        "system_observation",
        "ai_extraction",
    }
    assert {item.value for item in EvidenceRole} == {
        "supports",
        "contradicts",
        "context",
    }
    assert {item.value for item in OriginType} == {
        "user_stated",
        "system_observed",
        "ai_inferred",
    }
    assert {item.value for item in SummaryTier} == {"short", "mid", "long"}
    assert {item.value for item in SummaryStatus} == {
        "active",
        "stale",
        "superseded",
    }
    assert {item.value for item in PayloadProvenance} == {
        "parsed",
        "fallback",
        "absent",
    }
    assert {item.value for item in CapabilityStatus} == {
        "supported",
        "unsupported",
        "degraded",
    }
    assert {item.value for item in MemoryInterface} == {
        "MR-0",
        "MR-1",
        "MR-2",
        "MR-3",
        "MR-4",
        "MR-5",
        "MR-6",
    }


def test_change_kind_canonical_values():
    assert {item.value for item in ChangeKind} == {
        "event_corrected",
        "event_deleted",
        "message_deleted",
        "events_erased",
        "assertion_created",
        "assertion_accepted",
        "assertion_superseded",
        "assertion_conflicted",
        "assertion_rejected",
        "assertion_retracted",
        "assertion_archived",
        "assertion_deleted",
        "summary_rebuilt",
        "memory_erased",
    }


@pytest.mark.parametrize("payload,expected", SCOPE_HASH_TEST_VECTORS)
def test_scope_hash_test_vectors(payload, expected):
    assert canonical_scope_hash(payload) == expected


def test_scope_hash_normalizes_key_order_utc_and_whitespace():
    equivalent = {
        "include_archived": False,
        "filters": {
            "question_ids": [],
            "evidence_type": "E1",
            "knowledge_point_ids": [
                UUID("22222222-2222-2222-2222-222222222222")
            ],
        },
        "as_of": datetime(
            2026, 12, 11, 0, 30, tzinfo=timezone(timedelta(hours=8))
        ),
        "user_id": "11111111-1111-1111-1111-111111111111",
    }

    assert canonical_scope_hash(equivalent) == SCOPE_HASH_VECTOR_1_SHA256


def test_scope_hash_rejects_naive_datetime():
    with pytest.raises(ValueError):
        canonical_scope_hash({"as_of": datetime(2026, 1, 1)})


def test_event_cursor_roundtrip_normalizes_to_utc():
    moment = datetime(
        2026, 12, 10, 16, 30, tzinfo=timezone(timedelta(hours=8))
    )
    event_id = uuid4()
    cursor = encode_event_cursor(moment, event_id)

    assert cursor.startswith("mce1.")
    decoded = decode_event_cursor(cursor)
    assert decoded.event_id == event_id
    assert decoded.recorded_at == moment
    assert decoded.recorded_at.isoformat() == "2026-12-10T08:30:00+00:00"


def test_change_cursor_roundtrip_and_monotonic_value():
    cursor = encode_change_cursor(42)

    assert cursor.startswith("mcc1.")
    assert decode_change_cursor(cursor).change_seq == 42


@pytest.mark.parametrize(
    "cursor",
    [
        "",
        "garbage",
        "mce1.",
        "mce1.!!!",
        "mce1.bm90LWpzb24",
        "mce1.eyJ2IjoyfQ",
    ],
)
def test_invalid_event_cursor_is_rejected(cursor):
    with pytest.raises(InvalidCursor):
        decode_event_cursor(cursor)


def test_cursor_prefixes_are_not_interchangeable():
    with pytest.raises(InvalidCursor):
        decode_event_cursor(encode_change_cursor(1))
    with pytest.raises(InvalidCursor):
        decode_change_cursor(encode_event_cursor(datetime.now(timezone.utc), uuid4()))


def test_cursor_encoders_reject_invalid_inputs():
    with pytest.raises(InvalidCursor):
        encode_event_cursor(datetime(2026, 1, 1), uuid4())
    with pytest.raises(InvalidCursor):
        encode_change_cursor(-1)


async def test_capability_report_shape(provider, ctx_a):
    assert isinstance(provider, ContractCapabilities)
    assert isinstance(provider, MemoryReadService)

    report = await provider.get(ctx_a)

    assert isinstance(report, CapabilityReport)
    assert report.contract_version == CONTRACT_VERSION
    assert set(report.interfaces) == set(MemoryInterface)
    assert all(
        status is CapabilityStatus.SUPPORTED
        for status in report.interfaces.values()
    )
    assert report.change_feed_available is True


def test_ai_extraction_alone_cannot_support_accepted():
    assert can_support_accepted([]) is False
    assert can_support_accepted([SourceKind.AI_EXTRACTION]) is False
    assert (
        can_support_accepted(
            [SourceKind.AI_EXTRACTION, SourceKind.AI_EXTRACTION]
        )
        is False
    )
    for kind in (
        SourceKind.ATTEMPT_EVENT,
        SourceKind.USER_UTTERANCE,
        SourceKind.SYSTEM_OBSERVATION,
    ):
        assert can_support_accepted([kind]) is True
    assert (
        can_support_accepted(
            [SourceKind.AI_EXTRACTION, SourceKind.USER_UTTERANCE]
        )
        is True
    )


def test_error_codes_and_exception_codes():
    assert USER_REQUIRED == "user_required"
    assert INVALID_CURSOR == "invalid_cursor"
    assert CAPABILITY_UNSUPPORTED == "capability_unsupported"
    assert ASSERTION_NOT_FOUND == "assertion_not_found"

    assert InvalidCursor("bad").code == INVALID_CURSOR
    assert InvalidCursor("bad").status_code == 422
    assert CapabilityUnsupportedError("unsupported").code == CAPABILITY_UNSUPPORTED
    assert UserRequiredError("no user").status_code == 401
    assert ContractValidationFailed("bad limit").code == "validation_failed"

    missing = ResourceNotFound("assertion", uuid4())
    assert missing.code == ASSERTION_NOT_FOUND
    assert missing.status_code == 404


def test_evidence_link_shape(make_link):
    event_id = uuid4()
    link = make_link(event_id=event_id)

    assert link.source_kind is SourceKind.ATTEMPT_EVENT
    assert link.event_id == event_id
    assert link.evidence_role is EvidenceRole.SUPPORTS

    with pytest.raises(ValidationError):
        EvidenceLink(source_kind=SourceKind.ATTEMPT_EVENT)
    with pytest.raises(ValidationError):
        make_link(event_id=event_id, relevance_score=1.5)


def test_event_filters_shape():
    filters = EventFilters(
        knowledge_point_ids=[],
        question_ids=[],
        evidence_type=EvidenceType.E2,
    )

    assert filters.evidence_type is EvidenceType.E2
    with pytest.raises(ValidationError):
        EventFilters(unknown=True)
