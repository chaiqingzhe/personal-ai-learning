"""Tests for ``platform`` growth overview / report (12.3).

The suite seeds the isolated SQLite file directly (ORM models of the owning
modules are only imported by tests, never by ``platform``) and drives the
endpoints through ``TestClient`` with the dev-auth headers.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.modules.attempts.models import AttemptEvent, UserKnowledgeState
from app.modules.planning.models import CapacityLedger, Task
from app.modules.platform.models import GrowthSnapshot

BASE = "/api/v1/platform"

#: 2026-12-04 is a Friday → its ISO week starts Monday 2026-11-30.
END = "2026-12-04"
WEEK_START = "2026-11-30T00:00:00+08:00"
WEEK_END = "2026-12-05T00:00:00+08:00"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def headers(
    *,
    space_id: UUID,
    user_id: UUID,
    role: str = "member",
) -> dict[str, str]:
    return {
        "X-Role": role,
        "X-Space-Id": str(space_id),
        "X-User-Id": str(user_id),
    }


def sh(day: str, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    """Asia/Shanghai wall clock → UTC aware (the DB stores naive UTC on SQLite)."""

    return datetime.fromisoformat(
        f"{day}T{hour:02d}:{minute:02d}:{second:02d}+08:00"
    ).astimezone(UTC)


def run(coro: Any) -> Any:
    return asyncio.run(coro)


def seed(app: Any, rows: list[Any]) -> None:
    async def _do() -> None:
        async with app.state.db.session() as session:
            for row in rows:
                session.add(row)

    run(_do())


def count_rows(app: Any, model: Any) -> int:
    async def _do() -> int:
        async with app.state.db.session() as session:
            return int(
                (
                    await session.execute(select(func.count()).select_from(model))
                ).scalar_one()
            )

    return run(_do())


def attempt(
    *,
    space_id: UUID,
    user_id: UUID,
    created_at: datetime,
    evidence_type: str = "E1",
    knowledge_point_id: UUID | None = None,
    question_id: UUID | None = None,
) -> AttemptEvent:
    return AttemptEvent(
        space_id=space_id,
        user_id=user_id,
        question_id=question_id or uuid4(),
        question_version=1,
        evidence_type=evidence_type,
        hint_level_used="L0",
        is_correct=True,
        evidence_weight=1.0,
        weight_source="v1_prior",
        client_attempt_id=uuid4(),
        knowledge_point_id=knowledge_point_id,
        created_at=created_at,
    )


def knowledge_state(
    *,
    user_id: UUID,
    evid_a: float,
    evid_b: float,
    independent_sample_count: int,
    mastery_level: str,
    knowledge_point_id: UUID | None = None,
    as_of: datetime | None = None,
) -> UserKnowledgeState:
    return UserKnowledgeState(
        user_id=user_id,
        knowledge_point_id=knowledge_point_id or uuid4(),
        evid_a=evid_a,
        evid_b=evid_b,
        as_of=as_of or datetime.now(UTC),
        prior_alpha=1.0,
        prior_beta=1.0,
        half_life_days=45.0,
        independent_sample_count=independent_sample_count,
        mastery_level=mastery_level,
    )


def task(
    *,
    space_id: UUID,
    user_id: UUID,
    created_at: datetime,
    status: str = "pending",
    completed_at: datetime | None = None,
) -> Task:
    return Task(
        space_id=space_id,
        user_id=user_id,
        task_type="review",
        title="练习",
        status=status,
        payload={},
        created_at=created_at,
        completed_at=completed_at,
    )


# ---------------------------------------------------------------------------
# empty data
# ---------------------------------------------------------------------------
def test_overview_empty_data_returns_zeros(client: TestClient) -> None:
    space_id, user_id = uuid4(), uuid4()
    response = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["period"] == "week"
    assert body["start"] == WEEK_START
    assert body["end"] == WEEK_END
    assert body["evidence"]["total"] == 0
    assert body["evidence"]["by_type"] == {
        f"E{index}": 0 for index in range(1, 7)
    }
    assert body["mastery"]["count"] == 0
    assert body["mastery"]["avg_mastery_prob"] == 0.0
    assert body["mastery"]["level_counts"] == {
        "unmastered": 0,
        "preliminary": 0,
        "basic": 0,
        "proficient": 0,
        "transfer": 0,
    }
    assert body["tasks"] == {
        "planned": 0,
        "done": 0,
        "avg_minutes": 0.0,
        "used_minutes": 0,
    }
    assert body["streak_days"] == 0
    assert body["weak_points"] == []
    assert body["top_gains"] == []
    assert body["snapshot_at"]

    report = client.get(
        f"{BASE}/growth/report?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    )
    assert report.status_code == 200, report.text
    suggestions = report.json()["suggestions"]
    assert any("没有作答记录" in item for item in suggestions)


# ---------------------------------------------------------------------------
# counts / averages
# ---------------------------------------------------------------------------
def test_overview_counts_evidence_and_mastery(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    rows: list[Any] = [
        attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 9, i))
        for i in range(3)
    ]
    rows += [
        attempt(
            space_id=space_id,
            user_id=user_id,
            created_at=sh(END, 10, i),
            evidence_type="E2",
        )
        for i in range(2)
    ]
    weak_point = uuid4()
    strong_point = uuid4()
    rows += [
        knowledge_state(
            user_id=user_id,
            evid_a=0.0,
            evid_b=3.0,
            independent_sample_count=2,
            mastery_level="unmastered",
            knowledge_point_id=weak_point,
        ),
        knowledge_state(
            user_id=user_id,
            evid_a=3.0,
            evid_b=0.0,
            independent_sample_count=3,
            mastery_level="proficient",
            knowledge_point_id=strong_point,
        ),
    ]
    seed(app, rows)

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    assert body["evidence"]["total"] == 5
    assert body["evidence"]["by_type"]["E1"] == 3
    assert body["evidence"]["by_type"]["E2"] == 2
    assert body["evidence"]["by_type"]["E3"] == 0

    mastery = body["mastery"]
    assert mastery["count"] == 2
    assert mastery["avg_mastery_prob"] == pytest.approx(0.5, abs=1e-4)
    assert mastery["level_counts"]["unmastered"] == 1
    assert mastery["level_counts"]["proficient"] == 1

    assert [item["knowledge_point_id"] for item in body["weak_points"]] == [
        str(weak_point)
    ]
    assert body["weak_points"][0]["mastery_prob"] == pytest.approx(0.2, abs=1e-4)
    assert body["weak_points"][0]["independent_sample_count"] == 2
    assert str(strong_point) not in str(body["weak_points"])


def test_weak_points_carry_traceable_attempts(client: TestClient, app: Any) -> None:
    """Z8：薄弱点必须能点回具体作答，且只回本人的证据。"""

    space_id, user_id = uuid4(), uuid4()
    kp, question = uuid4(), uuid4()
    older = attempt(
        space_id=space_id,
        user_id=user_id,
        created_at=sh(END, 9, 0),
        knowledge_point_id=kp,
        question_id=question,
    )
    newer = attempt(
        space_id=space_id,
        user_id=user_id,
        created_at=sh(END, 11, 0),
        evidence_type="E2",
        knowledge_point_id=kp,
        question_id=question,
    )
    other_user = attempt(
        space_id=space_id,
        user_id=uuid4(),
        created_at=sh(END, 12, 0),
        knowledge_point_id=kp,
        question_id=question,
    )
    seed(
        app,
        [
            older,
            newer,
            other_user,
            knowledge_state(
                user_id=user_id,
                evid_a=0.0,
                evid_b=3.0,
                independent_sample_count=2,
                mastery_level="unmastered",
                knowledge_point_id=kp,
            ),
        ],
    )

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    weak = body["weak_points"][0]
    assert weak["knowledge_point_id"] == str(kp)
    assert [item["attempt_id"] for item in weak["attempts"]] == [
        str(newer.attempt_id),
        str(older.attempt_id),
    ]
    assert weak["attempts"][0]["question_id"] == str(question)
    assert weak["attempts"][0]["evidence_type"] == "E2"
    assert all(item["attempt_id"] != str(other_user.attempt_id) for item in weak["attempts"])
    assert weak["attempts"][0]["created_at"].startswith("2026-12-04T03:00")  # UTC


def test_weak_point_without_evidence_keeps_empty_attempts(
    client: TestClient, app: Any
) -> None:
    """没有对应作答时给空数组，不是 null——前端据此显示「暂无作答」而不是报错。"""

    space_id, user_id = uuid4(), uuid4()
    kp = uuid4()
    seed(
        app,
        [
            knowledge_state(
                user_id=user_id,
                evid_a=0.0,
                evid_b=3.0,
                independent_sample_count=2,
                mastery_level="unmastered",
                knowledge_point_id=kp,
            )
        ],
    )

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    assert body["weak_points"][0]["attempts"] == []


# ---------------------------------------------------------------------------
# week boundary (Asia/Shanghai, half-open Monday 00:00 → end + 1 day)
# ---------------------------------------------------------------------------
def test_overview_week_boundary_is_shanghai_half_open(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            # Monday 2026-11-30 00:00 +08:00 → included (first instant).
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-11-30")),
            # Sunday 2026-11-29 23:59:59 +08:00 → previous week, excluded.
            attempt(
                space_id=space_id,
                user_id=user_id,
                created_at=sh("2026-11-29", 23, 59, 59),
            ),
            # Friday 2026-12-04 23:59:59 +08:00 → last included instant.
            attempt(
                space_id=space_id,
                user_id=user_id,
                created_at=sh(END, 23, 59, 59),
            ),
            # Saturday 2026-12-05 00:00 +08:00 → outside the window.
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-12-05")),
        ],
    )

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    assert body["start"] == WEEK_START
    assert body["end"] == WEEK_END
    assert body["evidence"]["total"] == 2


def test_overview_day_and_month_windows(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            attempt(
                space_id=space_id, user_id=user_id, created_at=sh("2026-12-03", 12)
            ),
            attempt(
                space_id=space_id, user_id=user_id, created_at=sh(END, 12)
            ),
        ],
    )
    head = headers(space_id=space_id, user_id=user_id)

    day = client.get(
        f"{BASE}/growth/overview?period=day&end={END}", headers=head
    ).json()
    assert day["start"] == "2026-12-04T00:00:00+08:00"
    assert day["end"] == WEEK_END
    assert day["evidence"]["total"] == 1

    month = client.get(
        f"{BASE}/growth/overview?period=month&end={END}", headers=head
    ).json()
    assert month["start"] == "2026-12-01T00:00:00+08:00"
    assert month["end"] == WEEK_END
    assert month["evidence"]["total"] == 2


# ---------------------------------------------------------------------------
# tasks + capacity ledger
# ---------------------------------------------------------------------------
def test_overview_tasks_and_capacity_minutes(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            task(
                space_id=space_id,
                user_id=user_id,
                created_at=sh(END, 9),
                status="done",
                completed_at=sh(END, 9, 30),
            ),
            task(
                space_id=space_id,
                user_id=user_id,
                created_at=sh(END, 10),
                status="done",
                completed_at=sh(END, 10, 50),
            ),
            task(space_id=space_id, user_id=user_id, created_at=sh(END, 11)),
            # Created before the window → never planned in this week.
            task(
                space_id=space_id,
                user_id=user_id,
                created_at=sh("2026-11-29", 9),
                status="done",
                completed_at=sh("2026-11-29", 9, 30),
            ),
            CapacityLedger(user_id=user_id, day=date(2026, 12, 1), used_minutes=25),
            CapacityLedger(user_id=user_id, day=date(2026, 12, 2), used_minutes=35),
            CapacityLedger(user_id=user_id, day=date(2026, 11, 29), used_minutes=999),
        ],
    )

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    assert body["tasks"]["planned"] == 3
    assert body["tasks"]["done"] == 2
    assert body["tasks"]["avg_minutes"] == pytest.approx(40.0)
    assert body["tasks"]["used_minutes"] == 60


def test_overview_streak_days_counts_consecutive_days(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-12-02", 8)),
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-12-03", 8)),
            attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 8)),
            # Gap on 2026-12-01 breaks the streak.
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-11-30", 8)),
        ],
    )
    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()
    assert body["streak_days"] == 3


# ---------------------------------------------------------------------------
# validation + isolation + read-only
# ---------------------------------------------------------------------------
def test_overview_invalid_period_returns_422(client: TestClient) -> None:
    space_id = uuid4()
    head = headers(space_id=space_id, user_id=uuid4())

    assert client.get(f"{BASE}/growth/overview?period=quarter", headers=head).status_code == 422
    assert client.get(f"{BASE}/growth/report?period=year", headers=head).status_code == 422
    assert (
        client.get(f"{BASE}/growth/overview?period=week&end=2026-13-01", headers=head).status_code
        == 422
    )


def test_overview_is_user_and_space_isolated(client: TestClient, app: Any) -> None:
    space_id = uuid4()
    me, other_user, other_space = uuid4(), uuid4(), uuid4()
    seed(
        app,
        [
            attempt(space_id=space_id, user_id=me, created_at=sh(END, 9)),
            attempt(space_id=space_id, user_id=other_user, created_at=sh(END, 9)),
            attempt(space_id=other_space, user_id=me, created_at=sh(END, 9)),
            knowledge_state(
                user_id=other_user,
                evid_a=0.0,
                evid_b=9.0,
                independent_sample_count=9,
                mastery_level="unmastered",
            ),
            task(
                space_id=space_id,
                user_id=other_user,
                created_at=sh(END, 9),
                status="done",
                completed_at=sh(END, 9, 10),
            ),
        ],
    )

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=me),
    ).json()

    assert body["evidence"]["total"] == 1
    assert body["mastery"]["count"] == 0
    assert body["tasks"]["planned"] == 0
    assert body["weak_points"] == []


def test_overview_does_not_write(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 9)),
            knowledge_state(
                user_id=user_id,
                evid_a=1.0,
                evid_b=1.0,
                independent_sample_count=1,
                mastery_level="preliminary",
            ),
            task(space_id=space_id, user_id=user_id, created_at=sh(END, 9)),
            CapacityLedger(user_id=user_id, day=date(2026, 12, 1), used_minutes=10),
        ],
    )
    models = [AttemptEvent, UserKnowledgeState, Task, CapacityLedger, GrowthSnapshot]
    before = {model.__name__: count_rows(app, model) for model in models}

    for url in (
        f"{BASE}/growth/overview?period=week&end={END}",
        f"{BASE}/growth/report?period=month&end={END}",
    ):
        response = client.get(url, headers=headers(space_id=space_id, user_id=user_id))
        assert response.status_code == 200, response.text

    after = {model.__name__: count_rows(app, model) for model in models}
    assert before == after


# ---------------------------------------------------------------------------
# report suggestions
# ---------------------------------------------------------------------------
def test_report_suggestions_follow_weak_point_rule(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    weak_point = uuid4()
    strong_point = uuid4()
    seed(
        app,
        [
            attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 9)),
            knowledge_state(
                user_id=user_id,
                evid_a=0.0,
                evid_b=3.0,
                independent_sample_count=2,
                mastery_level="unmastered",
                knowledge_point_id=weak_point,
            ),
            knowledge_state(
                user_id=user_id,
                evid_a=3.0,
                evid_b=0.0,
                independent_sample_count=4,
                mastery_level="proficient",
                knowledge_point_id=strong_point,
            ),
            # Independent samples below the threshold → not "weak" yet.
            knowledge_state(
                user_id=user_id,
                evid_a=0.0,
                evid_b=5.0,
                independent_sample_count=1,
                mastery_level="unmastered",
            ),
            task(space_id=space_id, user_id=user_id, created_at=sh(END, 9)),
            task(
                space_id=space_id,
                user_id=user_id,
                created_at=sh(END, 9, 30),
                status="done",
                completed_at=sh(END, 9, 40),
            ),
        ],
    )
    head = headers(space_id=space_id, user_id=user_id)
    overview = client.get(
        f"{BASE}/growth/overview?period=week&end={END}", headers=head
    ).json()
    report = client.get(
        f"{BASE}/growth/report?period=week&end={END}", headers=head
    ).json()

    suggestions = report["suggestions"]
    assert suggestions
    joined = " | ".join(suggestions)
    assert str(weak_point) in joined
    assert str(strong_point) not in joined
    assert "掌握度" in joined
    assert "没有作答记录" not in joined
    assert any("任务" in item for item in suggestions)

    # Everything else is the overview payload.
    for key in (
        "period",
        "start",
        "end",
        "evidence",
        "mastery",
        "tasks",
        "streak_days",
        "weak_points",
        "top_gains",
    ):
        assert report[key] == overview[key]


# ---------------------------------------------------------------------------
# snapshot rebuild (admin, real rows, idempotent upsert)
# ---------------------------------------------------------------------------
def admin_head(space_id: UUID, user_id: UUID) -> dict[str, str]:
    return headers(space_id=space_id, user_id=user_id, role="admin")


def snapshot_rows(app: Any, user_id: UUID | None = None) -> list[GrowthSnapshot]:
    async def _do() -> list[GrowthSnapshot]:
        async with app.state.db.session() as session:
            statement = select(GrowthSnapshot).order_by(
                GrowthSnapshot.period_start.desc()
            )
            if user_id is not None:
                statement = statement.where(GrowthSnapshot.user_id == user_id)
            return list((await session.scalars(statement)).all())

    return run(_do())


def update_state(
    app: Any,
    *,
    user_id: UUID,
    knowledge_point_id: UUID,
    evid_a: float,
    evid_b: float,
) -> None:
    """Move one knowledge point's evidence (simulates new attempts between periods)."""

    async def _do() -> None:
        async with app.state.db.session() as session:
            row = await session.scalar(
                select(UserKnowledgeState).where(
                    UserKnowledgeState.user_id == user_id,
                    UserKnowledgeState.knowledge_point_id == knowledge_point_id,
                )
            )
            assert row is not None
            row.evid_a = evid_a
            row.evid_b = evid_b
            row.as_of = datetime.now(UTC)

    run(_do())


def test_snapshot_rebuild_writes_real_row_and_lists_it(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 9)),
            attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 10)),
        ],
    )
    head = admin_head(space_id, user_id)

    # Nothing rebuilt yet → real (empty) list, not an error.
    assert client.get(f"{BASE}/growth/snapshots", headers=head).json() == []

    response = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week&end={END}", headers=head
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "ok"
    assert body["created"] == 1
    assert body["updated"] == 0
    assert body["total"] == 1
    assert body["period_type"] == "week"
    assert body["period_start"] == "2026-11-29T16:00:00+00:00"
    assert body["period_start_local"] == WEEK_START
    assert body["period_end_local"] == WEEK_END
    assert body["schema_version"] >= 1
    assert body["snapshot_id"]

    rows = client.get(f"{BASE}/growth/snapshots", headers=head).json()
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == body["snapshot_id"]
    assert row["user_id"] == str(user_id)
    assert row["period_type"] == "week"
    assert row["period_start"] == "2026-11-29T16:00:00+00:00"
    payload = row["payload"]
    assert payload["period"] == "week"
    assert payload["start"] == WEEK_START
    assert payload["end"] == WEEK_END
    assert payload["evidence"]["total"] == 2
    # Snapshot payload is the overview payload + per-point mastery for deltas.
    assert payload["mastery_points"] == []
    assert "top_gains" in payload

    # The stored payload is exactly what the read-only overview computes now.
    overview = client.get(
        f"{BASE}/growth/overview?period=week&end={END}", headers=head
    ).json()
    for key in ("period", "start", "end", "evidence", "mastery", "tasks"):
        assert payload[key] == overview[key]


def test_snapshot_rebuild_is_idempotent_upsert(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    head = admin_head(space_id, user_id)
    seed(app, [attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 9))])
    url = f"{BASE}/growth/snapshots/rebuild?period_type=week&end={END}"

    first = client.post(url, headers=head).json()
    assert (first["created"], first["updated"], first["total"]) == (1, 0, 1)
    assert count_rows(app, GrowthSnapshot) == 1

    # A new attempt in the same week only changes the payload of the same row.
    seed(app, [attempt(space_id=space_id, user_id=user_id, created_at=sh(END, 10))])
    second = client.post(url, headers=head).json()
    assert (second["created"], second["updated"], second["total"]) == (0, 1, 1)
    assert second["snapshot_id"] == first["snapshot_id"]
    assert count_rows(app, GrowthSnapshot) == 1

    rows = client.get(f"{BASE}/growth/snapshots", headers=head).json()
    assert len(rows) == 1
    assert rows[0]["payload"]["evidence"]["total"] == 2


def test_snapshot_rebuild_requires_admin_and_user(client: TestClient) -> None:
    space_id, user_id = uuid4(), uuid4()
    url = f"{BASE}/growth/snapshots/rebuild?period_type=week&end={END}"

    member = client.post(url, headers=headers(space_id=space_id, user_id=user_id))
    assert member.status_code == 403, member.text

    # admin role but no user subject → 401 before the admin gate.
    anonymous = client.post(
        url, headers={"X-Role": "admin", "X-Space-Id": str(space_id)}
    )
    assert anonymous.status_code == 401, anonymous.text

    ok = client.post(url, headers=admin_head(space_id, user_id))
    assert ok.status_code == 200, ok.text


def test_snapshot_rebuild_invalid_period_and_window_return_422(
    client: TestClient,
) -> None:
    space_id, user_id = uuid4(), uuid4()
    head = admin_head(space_id, user_id)

    invalid_period = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=quarter", headers=head
    )
    assert invalid_period.status_code == 422, invalid_period.text

    # week must start on Monday: Wednesday is not a period start.
    misaligned = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week"
        "&start=2026-12-02&end=2026-12-04",
        headers=head,
    )
    assert misaligned.status_code == 422, misaligned.text

    inverted = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week"
        "&start=2026-11-30&end=2026-11-20",
        headers=head,
    )
    assert inverted.status_code == 422, inverted.text

    bad_date = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=week&end=2026-13-01", headers=head
    )
    assert bad_date.status_code == 422, bad_date.text


def test_snapshot_rebuild_window_boundaries_for_day_week_month(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            # Sunday 2026-11-29 23:59:59 → previous week, excluded.
            attempt(
                space_id=space_id,
                user_id=user_id,
                created_at=sh("2026-11-29", 23, 59, 59),
            ),
            # Monday 2026-11-30 00:00 +08:00 → first included instant.
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-11-30")),
            # Friday 2026-12-04 23:59:59 → last included instant.
            attempt(
                space_id=space_id, user_id=user_id, created_at=sh(END, 23, 59, 59)
            ),
            # Saturday 2026-12-05 00:00 +08:00 → outside the window.
            attempt(space_id=space_id, user_id=user_id, created_at=sh("2026-12-05")),
        ],
    )
    head = admin_head(space_id, user_id)
    base = f"{BASE}/growth/snapshots/rebuild"

    week = client.post(f"{base}?period_type=week&end={END}", headers=head).json()
    assert week["created"] == 1
    week_payload = snapshot_rows(app, user_id)[0].payload
    assert week_payload["start"] == WEEK_START
    assert week_payload["end"] == WEEK_END
    assert week_payload["evidence"]["total"] == 2

    day = client.post(f"{base}?period_type=day&end={END}", headers=head).json()
    assert day["period_start_local"] == "2026-12-04T00:00:00+08:00"
    assert day["period_end_local"] == WEEK_END
    assert day["created"] == 1  # different period_type → a new row

    month = client.post(f"{base}?period_type=month&end={END}", headers=head).json()
    assert month["period_start_local"] == "2026-12-01T00:00:00+08:00"
    assert month["period_end_local"] == WEEK_END

    # start + end of the same week is accepted when start is the Monday.
    aligned = client.post(
        f"{base}?period_type=week&start=2026-11-30&end={END}", headers=head
    )
    assert aligned.status_code == 200, aligned.text
    assert aligned.json()["updated"] == 1  # same row as the first week rebuild

    listing = client.get(f"{BASE}/growth/snapshots", headers=head).json()
    # Ordered by period_start desc: day (12-04) > month (12-01) > week (11-30).
    assert [row["period_type"] for row in listing] == ["day", "month", "week"]
    only_week = client.get(
        f"{BASE}/growth/snapshots?period_type=week", headers=head
    ).json()
    assert len(only_week) == 1
    assert only_week[0]["payload"]["evidence"]["total"] == 2


# ---------------------------------------------------------------------------
# top_gains: baseline comparison with the previous same-period snapshot
# ---------------------------------------------------------------------------
def seed_snapshot(
    *,
    user_id: UUID,
    period_type: str,
    period_start: datetime,
    mastery_points: list[dict[str, Any]],
) -> GrowthSnapshot:
    return GrowthSnapshot(
        user_id=user_id,
        period_type=period_type,
        period_start=period_start,
        payload={"mastery_points": mastery_points},
        schema_version=2,
    )


def point(knowledge_point_id: UUID, mastery_prob: float) -> dict[str, Any]:
    return {
        "knowledge_point_id": str(knowledge_point_id),
        "mastery_prob": mastery_prob,
        "mastery_level": "basic",
        "independent_sample_count": 2,
    }


def test_top_gains_is_empty_without_history(client: TestClient, app: Any) -> None:
    space_id, user_id = uuid4(), uuid4()
    seed(
        app,
        [
            knowledge_state(
                user_id=user_id,
                evid_a=3.0,
                evid_b=0.0,
                independent_sample_count=3,
                mastery_level="proficient",
            )
        ],
    )
    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()
    assert body["mastery"]["count"] == 1
    assert body["top_gains"] == []

    # A snapshot of a *different* period type is not a baseline for ``week``.
    seed(
        app,
        [
            seed_snapshot(
                user_id=user_id,
                period_type="day",
                period_start=sh("2026-12-03"),
                mastery_points=[point(uuid4(), 0.1)],
            )
        ],
    )
    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()
    assert body["top_gains"] == []


def test_top_gains_orders_filters_and_caps_against_previous_snapshot(
    client: TestClient, app: Any
) -> None:
    space_id, user_id = uuid4(), uuid4()
    a, b, c, d, e, f, g, h = (uuid4() for _ in range(8))
    # Current evidence: prob ≈ (1 + evid_a) / (2 + evid_a + evid_b).
    states = {
        a: (9.0, 0.0),  # base 0.05 → ≈0.9091 (delta ≈ +0.859)
        b: (0.0, 3.0),  # base 0.10 → 0.25   (delta = +0.15, cut by top-5)
        c: (3.0, 3.0),  # base 0.20 → 0.50   (delta = +0.30)
        d: (0.0, 9.0),  # base 0.90 → ≈0.0909 (regression → excluded)
        e: (1.0, 0.0),  # base 0.40 → ≈0.6667 (delta ≈ +0.267)
        f: (0.0, 0.0),  # base 0.60 → 0.5    (regression → excluded)
        g: (9.0, 0.0),  # base 0.70 → ≈0.9091 (delta ≈ +0.209)
        h: (9.0, 0.0),  # base 0.30 → ≈0.9091 (delta ≈ +0.609)
    }
    rows: list[Any] = [
        knowledge_state(
            user_id=user_id,
            evid_a=evid_a,
            evid_b=evid_b,
            independent_sample_count=2,
            mastery_level="basic",
            knowledge_point_id=kp,
        )
        for kp, (evid_a, evid_b) in states.items()
    ]
    baseline = [
        point(a, 0.05),
        point(b, 0.10),
        point(c, 0.20),
        point(d, 0.90),
        point(e, 0.40),
        point(f, 0.60),
        point(g, 0.70),
        point(h, 0.30),
        # Baseline-only point: no current state → never a gain.
        point(uuid4(), 0.01),
    ]
    rows += [
        # Previous week (window [11-23, 11-30)) → the real baseline.
        seed_snapshot(
            user_id=user_id,
            period_type="week",
            period_start=sh("2026-11-23"),
            mastery_points=baseline,
        ),
        # A *later* week must not be used as the baseline.
        seed_snapshot(
            user_id=user_id,
            period_type="week",
            period_start=sh("2026-12-07"),
            mastery_points=[point(a, 0.99)],
        ),
    ]
    seed(app, rows)

    body = client.get(
        f"{BASE}/growth/overview?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()

    gains = body["top_gains"]
    assert len(gains) == 5  # capped at 5
    assert [item["knowledge_point_id"] for item in gains] == [
        str(a),
        str(h),
        str(c),
        str(e),
        str(g),
    ]
    deltas = [item["delta"] for item in gains]
    assert deltas == sorted(deltas, reverse=True)
    assert str(b) not in {item["knowledge_point_id"] for item in gains}

    top = gains[0]
    assert top["delta"] == pytest.approx(0.859091, abs=1e-4)
    assert top["previous_mastery_prob"] == pytest.approx(0.05)
    assert top["mastery_prob"] == pytest.approx(0.909091, abs=1e-4)
    assert top["mastery_level"] == "basic"
    assert top["independent_sample_count"] == 2

    # ``report`` shares the same comparison.
    report = client.get(
        f"{BASE}/growth/report?period=week&end={END}",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()
    assert report["top_gains"] == gains


def test_top_gains_after_rebuilding_two_periods(client: TestClient, app: Any) -> None:
    space_id, user_id, point_id = uuid4(), uuid4(), uuid4()
    seed(
        app,
        [
            knowledge_state(
                user_id=user_id,
                evid_a=0.0,
                evid_b=3.0,  # prob ≈ 0.25
                independent_sample_count=2,
                mastery_level="unmastered",
                knowledge_point_id=point_id,
            )
        ],
    )
    head = admin_head(space_id, user_id)

    first = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=day&end=2026-12-03",
        headers=head,
    )
    assert first.status_code == 200, first.text

    # prob = (1 + evid_a) / (2 + evid_a + evid_b): (0,3) → 0.2, (3,0) → 0.8.
    update_state(
        app, user_id=user_id, knowledge_point_id=point_id, evid_a=3.0, evid_b=0.0
    )  # prob ≈ 0.8

    second = client.post(
        f"{BASE}/growth/snapshots/rebuild?period_type=day&end=2026-12-04",
        headers=head,
    )
    assert second.status_code == 200, second.text
    assert second.json()["created"] == 1

    body = client.get(
        f"{BASE}/growth/overview?period=day&end=2026-12-04",
        headers=headers(space_id=space_id, user_id=user_id),
    ).json()
    assert len(body["top_gains"]) == 1
    gain = body["top_gains"][0]
    assert gain["knowledge_point_id"] == str(point_id)
    assert gain["delta"] == pytest.approx(0.6, abs=1e-3)
    assert gain["previous_mastery_prob"] == pytest.approx(0.2, abs=1e-3)
    assert gain["mastery_prob"] == pytest.approx(0.8, abs=1e-3)

    # The rebuilt snapshot itself carries the same per-point mastery.
    rows = snapshot_rows(app, user_id)
    assert len(rows) == 2
    latest = rows[0].payload
    assert latest["mastery_points"][0]["knowledge_point_id"] == str(point_id)
    assert latest["mastery_points"][0]["mastery_prob"] == pytest.approx(0.8, abs=1e-3)


def test_snapshot_rebuild_and_top_gains_are_user_isolated(
    client: TestClient, app: Any
) -> None:
    space_id = uuid4()
    owner, other = uuid4(), uuid4()
    point_id = uuid4()
    seed(
        app,
        [
            knowledge_state(
                user_id=owner,
                evid_a=3.0,
                evid_b=0.0,
                independent_sample_count=2,
                mastery_level="proficient",
                knowledge_point_id=point_id,
            )
        ],
    )
    owner_head = admin_head(space_id, owner)

    assert (
        client.post(
            f"{BASE}/growth/snapshots/rebuild?period_type=week&end={END}",
            headers=owner_head,
        ).status_code
        == 200
    )

    other_head = admin_head(space_id, other)
    assert client.get(f"{BASE}/growth/snapshots", headers=other_head).json() == []
    other_overview = client.get(
        f"{BASE}/growth/overview?period=week&end={END}", headers=other_head
    ).json()
    assert other_overview["top_gains"] == []
    assert other_overview["mastery"]["count"] == 0  # mastery is account-level

    # The other user's rebuild creates their own row, leaving the owner's row intact.
    assert (
        client.post(
            f"{BASE}/growth/snapshots/rebuild?period_type=week&end={END}",
            headers=other_head,
        ).json()["created"]
        == 1
    )
    assert len(snapshot_rows(app, owner)) == 1
    assert len(snapshot_rows(app, other)) == 1
    assert len(client.get(f"{BASE}/growth/snapshots", headers=owner_head).json()) == 1


def test_overview_does_not_write_growth_snapshots(client: TestClient, app: Any) -> None:
    """Reading overview/report never creates a snapshot, even with history."""

    space_id, user_id, point_id = uuid4(), uuid4(), uuid4()
    seed(
        app,
        [
            knowledge_state(
                user_id=user_id,
                evid_a=1.0,
                evid_b=1.0,
                independent_sample_count=1,
                mastery_level="preliminary",
                knowledge_point_id=point_id,
            ),
            seed_snapshot(
                user_id=user_id,
                period_type="week",
                period_start=sh("2026-11-23"),
                mastery_points=[point(point_id, 0.1)],
            ),
        ],
    )
    before = count_rows(app, GrowthSnapshot)
    head = headers(space_id=space_id, user_id=user_id)

    overview = client.get(
        f"{BASE}/growth/overview?period=week&end={END}", headers=head
    )
    report = client.get(f"{BASE}/growth/report?period=week&end={END}", headers=head)
    assert overview.status_code == 200, overview.text
    assert report.status_code == 200, report.text
    assert overview.json()["top_gains"]
    assert count_rows(app, GrowthSnapshot) == before


def test_overview_window_helper_monday_and_month_start() -> None:
    """The pure helper keeps ``week`` Monday-anchored without a DB."""

    from app.modules.platform.growth import resolve_window

    start, stop = resolve_window("week", date(2026, 12, 4))
    assert start.isoformat() == WEEK_START
    assert stop.isoformat() == WEEK_END
    assert start.weekday() == 0

    # Sunday 2026-12-06 belongs to the same week → same Monday start.
    sunday_start, _ = resolve_window("week", "2026-12-06")
    assert sunday_start.isoformat() == WEEK_START

    month_start, _ = resolve_window("month", date(2026, 12, 4))
    assert month_start.isoformat() == "2026-12-01T00:00:00+08:00"

    day_start, day_stop = resolve_window("day", date(2026, 12, 4))
    assert (day_start.isoformat(), day_stop.isoformat()) == (
        "2026-12-04T00:00:00+08:00",
        WEEK_END,
    )

    with pytest.raises(ValueError):
        resolve_window("quarter", date(2026, 12, 4))