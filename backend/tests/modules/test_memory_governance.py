"""``memory.governance.conflicts`` 测试（阶段 3B：只检测 + 记录，不裁决）。

覆盖：三档分类与阈值边界；账号隔离、状态/时点/软删过滤、自身与 supersedes
排除、``object_value`` 优先、排序确定性；``detect_and_record`` 的落库内容、
幂等、无冲突不写、候选状态不变、他人断言不可见。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Unauthorized
from app.modules.memory.governance import (
    CONFLICT_THRESHOLD,
    DUPLICATE_THRESHOLD,
    ConflictDetector,
    classify_pair,
)
from app.modules.memory.models import MemoryAssertion, MemoryConflict

NOW = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)
SUBJECT_KEY = "preference.learning"
PREDICATE = "prefers"

CANDIDATE_TEXT = "我喜欢在早上学习数学"
DUPLICATE_TEXT = "我喜欢在早上学习数学"
DISTINCT_TEXT = "我喜欢在晚上学习数学"  # 约 90 分：模糊地带
CONFLICT_TEXT = "我讨厌在深夜打游戏"  # 低分：冲突


def _ctx(user_id: UUID | None, space_id: UUID | None = None) -> RequestContext:
    return RequestContext(
        user_id=user_id,
        space_id=space_id,
        role="user",
        request_id="governance-test",
        trace_id="governance-test",
    )


def _assertion(
    user_id: UUID,
    *,
    content: str,
    object_value: str | None = None,
    status: str = "accepted",
    valid_from: datetime | None = None,
    valid_to: datetime | None = None,
    deleted_at: datetime | None = None,
    supersedes_id: UUID | None = None,
    space_id: UUID | None = None,
    assertion_id: UUID | None = None,
) -> MemoryAssertion:
    payload: dict[str, object] = {
        "user_id": user_id,
        "space_id": space_id,
        "assertion_type": "preference",
        "origin_type": "user_stated",
        "authority_level": "self_report",
        "subject_key": SUBJECT_KEY,
        "predicate": PREDICATE,
        "object_value": object_value,
        "content": content,
        "status": status,
        "valid_to": valid_to,
        "supersedes_id": supersedes_id,
    }
    if assertion_id is not None:
        payload["id"] = assertion_id
    if valid_from is not None:
        payload["valid_from"] = valid_from
    if deleted_at is not None:
        payload["deleted_at"] = deleted_at
        payload["deleted_by"] = "user"
        payload["delete_reason"] = "user_request"
    return MemoryAssertion(**payload)


async def _persist(db: Database, *rows: MemoryAssertion) -> None:
    async with db.session() as session:
        session.add_all(rows)
        await session.flush()


# ------------------------------------------------------------ classify_pair
def test_classify_pair_three_tiers() -> None:
    assert classify_pair(DUPLICATE_TEXT, DUPLICATE_TEXT) == "duplicate"
    assert classify_pair(DISTINCT_TEXT, CANDIDATE_TEXT) == "distinct"
    assert classify_pair(CONFLICT_TEXT, CANDIDATE_TEXT) == "conflict"


def test_classify_pair_threshold_constants() -> None:
    assert DUPLICATE_THRESHOLD == 95.0
    assert CONFLICT_THRESHOLD == 85.0


def test_classify_pair_thresholds_are_inclusive() -> None:
    from app.adapters.text_similarity import similarity

    score = similarity(DISTINCT_TEXT, CANDIDATE_TEXT)
    assert 85.0 <= score < 95.0  # 确实落在模糊地带

    # 恰好达到 duplicate 阈值 → duplicate；恰好达到 conflict 阈值 → distinct。
    assert classify_pair(
        DISTINCT_TEXT, CANDIDATE_TEXT, duplicate_threshold=score
    ) == "duplicate"
    assert classify_pair(
        DISTINCT_TEXT,
        CANDIDATE_TEXT,
        duplicate_threshold=100.0,
        conflict_threshold=score,
    ) == "distinct"
    assert classify_pair(
        DISTINCT_TEXT,
        CANDIDATE_TEXT,
        duplicate_threshold=100.0,
        conflict_threshold=score + 0.01,
    ) == "conflict"


# ------------------------------------------------------------------ detect
async def test_detect_isolates_other_accounts(db: Database) -> None:
    owner, other = uuid4(), uuid4()
    candidate = _assertion(owner, content=CANDIDATE_TEXT, status="proposed")
    foreign = _assertion(other, content=CONFLICT_TEXT, status="accepted")
    await _persist(db, candidate, foreign)

    async with db.session() as session:
        detection = await ConflictDetector(session, _ctx(owner)).detect(candidate)

    assert detection.signals == ()
    assert detection.conflict_id is None
    assert detection.action == "none"


async def test_detect_only_compares_current_accepted_undeleted(db: Database) -> None:
    user = uuid4()
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="proposed")
    matching = _assertion(
        user, content=CONFLICT_TEXT, status="accepted", space_id=uuid4()
    )
    proposed = _assertion(user, content=DUPLICATE_TEXT, status="proposed")
    archived = _assertion(
        user,
        content=DUPLICATE_TEXT,
        status="archived",
        valid_from=NOW - timedelta(hours=3),
        valid_to=NOW - timedelta(hours=1),
    )
    expired = _assertion(
        user,
        content=DUPLICATE_TEXT,
        status="accepted",
        valid_from=NOW - timedelta(hours=3),
        valid_to=NOW - timedelta(hours=1),
    )
    deleted = _assertion(
        user, content=DUPLICATE_TEXT, status="accepted", deleted_at=NOW - timedelta(hours=1)
    )
    await _persist(db, candidate, matching, proposed, archived, expired, deleted)

    async with db.session() as session:
        detection = await ConflictDetector(
            session, _ctx(user, space_id=uuid4())
        ).detect(candidate)

    # 只有 accepted + 当前有效 + 未删的 matching 参与比较；且不按 space_id 过滤。
    assert len(detection.signals) == 1
    signal = detection.signals[0]
    assert signal.existing_assertion_id == matching.id
    assert signal.kind == "conflict"


async def test_detect_excludes_candidate_itself(db: Database) -> None:
    user = uuid4()
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="accepted")
    await _persist(db, candidate)

    async with db.session() as session:
        detection = await ConflictDetector(session, _ctx(user)).detect(candidate)

    assert detection.signals == ()


async def test_detect_excludes_supersedes_target(db: Database) -> None:
    user = uuid4()
    superseded_id = uuid4()
    superseded = _assertion(
        user, content=CONFLICT_TEXT, status="accepted", assertion_id=superseded_id
    )
    candidate = _assertion(
        user,
        content=CANDIDATE_TEXT,
        status="proposed",
        supersedes_id=superseded_id,
    )
    await _persist(db, superseded, candidate)

    async with db.session() as session:
        detection = await ConflictDetector(session, _ctx(user)).detect(candidate)

    assert detection.signals == ()


async def test_detect_prefers_object_value_over_content(db: Database) -> None:
    user = uuid4()
    existing = _assertion(
        user,
        content="这段正文与候选完全不同",
        object_value=CANDIDATE_TEXT,
        status="accepted",
    )
    candidate = _assertion(
        user,
        content="候选正文也与现有正文不同",
        object_value=CANDIDATE_TEXT,
        status="proposed",
    )
    await _persist(db, existing, candidate)

    async with db.session() as session:
        detection = await ConflictDetector(session, _ctx(user)).detect(candidate)

    assert len(detection.signals) == 1
    assert detection.signals[0].kind == "duplicate"
    assert detection.signals[0].similarity == pytest.approx(100.0)


class _FakeResult:
    def __init__(self, rows: list[MemoryAssertion]) -> None:
        self._rows = rows

    def scalars(self) -> "_FakeResult":
        return self

    def all(self) -> list[MemoryAssertion]:
        return self._rows


class _FakeSession:
    """只实现 ``execute().scalars().all()``，用于构造多行排序场景。"""

    def __init__(self, rows: list[MemoryAssertion]) -> None:
        self._rows = rows

    async def execute(self, statement: object) -> _FakeResult:  # noqa: ARG002
        return _FakeResult(self._rows)


async def test_detect_orders_conflict_duplicate_distinct_deterministically() -> None:
    user = uuid4()
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="proposed")
    conflict_low = _assertion(
        user,
        content=CONFLICT_TEXT,
        assertion_id=UUID("00000000-0000-0000-0000-000000000001"),
    )
    conflict_high = _assertion(
        user,
        content=CONFLICT_TEXT,
        assertion_id=UUID("00000000-0000-0000-0000-000000000002"),
    )
    duplicate = _assertion(
        user,
        content=DUPLICATE_TEXT,
        assertion_id=UUID("00000000-0000-0000-0000-000000000003"),
    )
    distinct = _assertion(
        user,
        content=DISTINCT_TEXT,
        assertion_id=UUID("00000000-0000-0000-0000-000000000004"),
    )

    # 阈值刻意设成 100 / 60：100 分才算重复，90 分落入模糊地带，21 分算冲突。
    detector = ConflictDetector(
        _FakeSession([duplicate, distinct, conflict_high, conflict_low]),  # type: ignore[arg-type]
        _ctx(user),
        duplicate_threshold=100.0,
        conflict_threshold=60.0,
    )
    detection = await detector.detect(candidate)

    assert [signal.kind for signal in detection.signals] == [
        "conflict",
        "conflict",
        "duplicate",
        "distinct",
    ]
    # 同类按 similarity 降序、再按 id 升序。
    assert [signal.existing_assertion_id for signal in detection.signals[:2]] == [
        conflict_low.id,
        conflict_high.id,
    ]


# -------------------------------------------------------- detect_and_record
async def test_detect_and_record_writes_one_pending_conflict(db: Database) -> None:
    user = uuid4()
    existing = _assertion(user, content=CONFLICT_TEXT, status="accepted")
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="proposed")
    await _persist(db, existing, candidate)

    async with db.session() as session:
        fresh = await session.get(MemoryAssertion, candidate.id)
        assert fresh is not None
        detection = await ConflictDetector(session, _ctx(user)).detect_and_record(fresh)

        assert detection.action == "recorded"
        assert detection.conflict_id is not None
        assert fresh.conflict_group_id == detection.conflict_id
        # DP-3 未确认：只记录，不改状态。
        assert fresh.status == "proposed"
        conflict_id = detection.conflict_id

    async with db.session() as session:
        rows = (await session.execute(select(MemoryConflict))).scalars().all()

    assert len(rows) == 1
    conflict = rows[0]
    assert conflict.id == conflict_id
    assert conflict.kind == "fixed"
    assert conflict.status == "detected"
    assert conflict.subject_key == SUBJECT_KEY
    assert conflict.predicate == PREDICATE
    assert conflict.winner_assertion_id is None
    assert conflict.resolution is None
    assert conflict.resolved_by is None
    assert conflict.resolution_reason is None
    assert list(conflict.assertion_ids) == sorted(
        [str(existing.id), str(candidate.id)]
    )


async def test_detect_and_record_is_idempotent(db: Database) -> None:
    user = uuid4()
    existing = _assertion(user, content=CONFLICT_TEXT, status="accepted")
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="proposed")
    await _persist(db, existing, candidate)

    async with db.session() as session:
        fresh = await session.get(MemoryAssertion, candidate.id)
        assert fresh is not None
        first = await ConflictDetector(session, _ctx(user)).detect_and_record(fresh)

    assert first.action == "recorded"

    async with db.session() as session:
        fresh = await session.get(MemoryAssertion, candidate.id)
        assert fresh is not None
        second = await ConflictDetector(session, _ctx(user)).detect_and_record(fresh)

    assert second.action == "idempotent"
    assert second.conflict_id == first.conflict_id

    async with db.session() as session:
        rows = (await session.execute(select(MemoryConflict))).scalars().all()
    assert len(rows) == 1


async def test_detect_and_record_does_not_write_without_conflict(db: Database) -> None:
    user = uuid4()
    existing = _assertion(user, content=DUPLICATE_TEXT, status="accepted")
    candidate = _assertion(user, content=CANDIDATE_TEXT, status="proposed")
    await _persist(db, existing, candidate)

    async with db.session() as session:
        fresh = await session.get(MemoryAssertion, candidate.id)
        assert fresh is not None
        detection = await ConflictDetector(session, _ctx(user)).detect_and_record(fresh)

    assert detection.action == "none"
    assert detection.conflict_id is None
    assert detection.signals[0].kind == "duplicate"

    async with db.session() as session:
        rows = (await session.execute(select(MemoryConflict))).scalars().all()
    assert rows == []


# ------------------------------------------------------------- authorization
async def test_detector_requires_user_identity(db: Database) -> None:
    candidate = _assertion(uuid4(), content=CANDIDATE_TEXT, status="proposed")

    async with db.session() as session:
        with pytest.raises(Unauthorized) as excinfo:
            await ConflictDetector(session, _ctx(None)).detect(candidate)

    assert excinfo.value.code == "user_required"


async def test_detector_rejects_foreign_candidate(db: Database) -> None:
    owner = uuid4()
    candidate = _assertion(uuid4(), content=CANDIDATE_TEXT, status="proposed")

    async with db.session() as session:
        with pytest.raises(Unauthorized) as excinfo:
            await ConflictDetector(session, _ctx(owner)).detect(candidate)

    assert excinfo.value.code == "assertion_forbidden"
