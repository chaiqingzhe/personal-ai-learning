"""共享夹具：契约上下文、内存假实现与投影构造器。"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

import pytest

from app.kernel.contracts.evidence import EvidenceType
from app.modules.memory.cognitive_contracts import (
    ActorType,
    AssertionStatus,
    AssertionType,
    AssertionView,
    AuthorityLevel,
    ContractContext,
    EventView,
    EvidenceLink,
    EvidenceRole,
    EvidenceSummary,
    OriginType,
    SourceKind,
    SummaryStatus,
    SummaryTier,
    SummaryView,
)
from app.modules.memory.cognitive_fakes import InMemoryContractProvider

USER_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
USER_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
BASE_TIME = datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)


@pytest.fixture
def provider() -> InMemoryContractProvider:
    return InMemoryContractProvider()


@pytest.fixture
def ctx_a() -> ContractContext:
    return ContractContext(user_id=USER_A, request_id="req-user-a")


@pytest.fixture
def ctx_b() -> ContractContext:
    return ContractContext(user_id=USER_B, request_id="req-user-b")


@pytest.fixture
def job_ctx() -> ContractContext:
    return ContractContext(
        user_id=None,
        request_id="req-job",
        actor_type=ActorType.JOB,
        purpose="offline_evaluation",
    )


@pytest.fixture
def make_event():
    def _make(
        *,
        event_id: UUID | None = None,
        user_id: UUID = USER_A,
        occurred_at: datetime = BASE_TIME,
        recorded_at: datetime | None = None,
        knowledge_point_id: UUID | None = None,
        question_id: UUID | None = None,
        evidence_type: EvidenceType = EvidenceType.E1,
        is_correct: bool = True,
        payload_hash: str = "payload-hash",
        event_schema_version: str = "v1",
    ) -> EventView:
        from uuid import uuid4

        return EventView(
            event_id=event_id or uuid4(),
            user_id=user_id,
            question_id=question_id,
            knowledge_point_id=knowledge_point_id,
            evidence_type=evidence_type,
            is_correct=is_correct,
            occurred_at=occurred_at,
            recorded_at=recorded_at or occurred_at,
            payload_hash=payload_hash,
            event_schema_version=event_schema_version,
        )

    return _make


@pytest.fixture
def make_assertion():
    def _make(
        *,
        assertion_id=None,
        status: AssertionStatus = AssertionStatus.ACCEPTED,
        valid_from: datetime = BASE_TIME,
        valid_to: datetime | None = None,
        recorded_at: datetime = BASE_TIME,
        updated_at: datetime | None = None,
        authority_level: AuthorityLevel = AuthorityLevel.SELF_REPORT,
        origin_type: OriginType = OriginType.USER_STATED,
        assertion_type: AssertionType = AssertionType.PREFERENCE,
        source_kinds=None,
        predicate: str = "likes",
        subject_type: str = "user",
        subject_id: str | None = None,
        content: str = "用户偏好示例",
        evidence_summary: EvidenceSummary | None = None,
        review_required: bool = False,
    ) -> AssertionView:
        from uuid import uuid4

        kinds = list(source_kinds or [SourceKind.USER_UTTERANCE])
        return AssertionView(
            assertion_id=assertion_id or uuid4(),
            subject_type=subject_type,
            subject_id=subject_id or str(USER_A),
            predicate=predicate,
            object_value=content,
            object_type="text",
            assertion_type=assertion_type,
            origin_type=origin_type,
            source_kinds=kinds,
            authority_level=authority_level,
            confidence=0.6,
            status=status,
            valid_from=valid_from,
            valid_to=valid_to,
            recorded_at=recorded_at,
            updated_at=updated_at or recorded_at,
            content=content,
            evidence_summary=evidence_summary
            or EvidenceSummary(
                count=1,
                roles={EvidenceRole.SUPPORTS: 1},
                source_kinds=kinds,
            ),
            review_required=review_required,
            schema_version="assertion-v1",
        )

    return _make


@pytest.fixture
def make_summary():
    def _make(
        *,
        summary_id=None,
        tier: SummaryTier = SummaryTier.SHORT,
        scope: str = "global",
        content: str = "近期学习摘要",
        source_assertion_ids=None,
        source_event_count: int = 0,
        generated_at: datetime = BASE_TIME,
        generator_version: str = "summary-v1",
        status: SummaryStatus = SummaryStatus.ACTIVE,
    ) -> SummaryView:
        from uuid import uuid4

        return SummaryView(
            summary_id=summary_id or uuid4(),
            tier=tier,
            scope=scope,
            content=content,
            source_assertion_ids=list(source_assertion_ids or ()),
            source_event_count=source_event_count,
            generated_at=generated_at,
            generator_version=generator_version,
            status=status,
        )

    return _make


@pytest.fixture
def make_link():
    def _make(
        *,
        source_kind: SourceKind = SourceKind.ATTEMPT_EVENT,
        event_id: UUID | None = None,
        message_id: UUID | None = None,
        session_id: str | None = None,
        utterance_hash: str | None = None,
        evidence_role: EvidenceRole = EvidenceRole.SUPPORTS,
        quote: str | None = None,
        relevance_score: float | None = None,
    ) -> EvidenceLink:
        return EvidenceLink(
            source_kind=source_kind,
            event_id=event_id,
            message_id=message_id,
            session_id=session_id,
            utterance_hash=utterance_hash,
            evidence_role=evidence_role,
            quote=quote,
            relevance_score=relevance_score,
        )

    return _make
