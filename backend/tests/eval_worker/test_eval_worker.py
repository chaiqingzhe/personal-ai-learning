"""eval_worker（Wave 2-D）非重型测试：口径、降级、回写与幂等。

全部用合成 SQLite 数据；不 import torch / py-irt / edmine / fsrs-optimizer。
真实 py-irt fit 由独立 torch venv 跑（见交付报告的命令）。
"""

from __future__ import annotations

import math
import random
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.kernel.db.database import Database
from app.modules.attempts.models import AttemptEvent
from app.modules.identity.models import User
from app.modules.questions.models import CalibrationParam, Question
from eval_worker.config import WorkerConfig
from eval_worker.models.base import (
    IRT_LOGIT_SCALE,
    CalibrationBackend,
    FitOutcome,
    ItemEstimate,
    eligible_items,
    item_stats,
    latest_responses,
)
from eval_worker.models.builtin_1pl import Builtin1PLBackend
from eval_worker.records import AttemptRecord
from eval_worker.service import run_calibration
from eval_worker.store import write_estimates

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SPACE_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
SPACE_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
BASE_TIME = datetime(2026, 1, 1, tzinfo=timezone.utc)


# --------------------------------------------------------------------- fixtures
@pytest_asyncio.fixture
async def db(tmp_path: Path) -> Database:
    database = Database(f"sqlite+aiosqlite:///{tmp_path / 'eval_worker.db'}")
    await database.create_all()
    try:
        yield database
    finally:
        await database.drop_all()
        await database.dispose()


def _base_url(db: Database) -> str:
    return db.url


def _config(db: Database, **overrides) -> WorkerConfig:
    values = {
        "database_url": _base_url(db),
        "calibration_enabled": True,
        "mode": "public",
        "model": "builtin-1pl",
        "min_attempts": 50,
        "min_users": 2,
        "max_records": 5000,
    }
    values.update(overrides)
    return WorkerConfig(**values)


async def _seed_question(
    db: Database,
    *,
    scope: str = "public",
    space_id: UUID | None = None,
    status: str = "published",
    difficulty: float | None = 0.66,
    owner_user_id: UUID | None = None,
) -> UUID:
    async with db.session() as session:
        question = Question(
            scope=scope,
            space_id=space_id,
            owner_user_id=owner_user_id,
            stage_tag="middle",
            question_type="choice",
            stem="1 + 1 = ?",
            quality_grade="B",
            status=status,
            source="manual",
            difficulty=difficulty,
        )
        session.add(question)
        await session.flush()
        return question.id


async def _seed_user(db: Database, email: str) -> UUID:
    async with db.session() as session:
        user = User(email=email, password_hash="x", is_active=True)
        session.add(user)
        await session.flush()
        return user.id


async def _add_attempts(
    db: Database,
    *,
    question_id: UUID,
    user_ids: list[UUID],
    count: int,
    space_id: UUID = SPACE_A,
    evidence_type: str = "E1",
    viewed_solution: bool = False,
    start_offset: int = 0,
) -> None:
    async with db.session() as session:
        for index in range(count):
            session.add(
                AttemptEvent(
                    space_id=space_id,
                    user_id=user_ids[index % len(user_ids)],
                    question_id=question_id,
                    question_version=1,
                    evidence_type=evidence_type,
                    hint_level_used="L0",
                    viewed_solution_before_answer=viewed_solution,
                    is_correct=(index % 2 == 0),
                    evidence_weight=1.0,
                    weight_source="v1_prior",
                    client_attempt_id=uuid4(),
                    created_at=BASE_TIME + timedelta(minutes=start_offset + index),
                )
            )


async def _count_rows(db: Database, model) -> int:
    async with db.session() as session:
        return int((await session.execute(select(func.count()).select_from(model))).scalar_one())


# ------------------------------------------------------------------ data scope
async def test_repository_scope_evidence_and_test_account_filters(db: Database) -> None:
    from eval_worker.repository import AttemptRepository

    public_q = await _seed_question(db)
    draft_q = await _seed_question(db, status="draft")
    space_q = await _seed_question(db, scope="space", space_id=SPACE_A)
    personal_q = await _seed_question(
        db, scope="personal", owner_user_id=uuid4()
    )

    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(3)]
    test_user = await _seed_user(db, "probe@example.com")

    await _add_attempts(db, question_id=public_q, user_ids=users, count=60)
    await _add_attempts(
        db, question_id=public_q, user_ids=users, count=10, evidence_type="E6", start_offset=100
    )
    await _add_attempts(
        db,
        question_id=public_q,
        user_ids=users,
        count=10,
        viewed_solution=True,
        start_offset=200,
    )
    await _add_attempts(
        db, question_id=public_q, user_ids=[test_user], count=10, start_offset=300
    )
    await _add_attempts(db, question_id=draft_q, user_ids=users, count=60, start_offset=400)
    await _add_attempts(
        db, question_id=space_q, user_ids=users, count=60, space_id=SPACE_A, start_offset=500
    )
    await _add_attempts(
        db, question_id=space_q, user_ids=users, count=60, space_id=SPACE_B, start_offset=600
    )
    await _add_attempts(
        db, question_id=personal_q, user_ids=users, count=60, start_offset=700
    )

    loaded_public = await AttemptRepository(db).load(
        mode="public",
        exclude_email_suffixes=("@example.com",),
        max_records=5000,
    )
    assert {item.question_id for item in loaded_public.attempts} == {str(public_q)}
    assert len(loaded_public.attempts) == 60
    assert loaded_public.excluded_test_accounts == 10

    loaded_space = await AttemptRepository(db).load(
        mode="space",
        space_id=str(SPACE_A),
        exclude_email_suffixes=("@example.com",),
        max_records=5000,
    )
    # 空间题严格隔离：只取 SPACE_A 的 60 条，不混入 SPACE_B、公共题或个人题。
    assert {item.question_id for item in loaded_space.attempts} == {str(space_q)}
    assert len(loaded_space.attempts) == 60
    assert {item.space_id for item in loaded_space.attempts} == {str(SPACE_A)}


# ------------------------------------------------------------------- degraded
async def test_switch_off_writes_nothing(db: Database) -> None:
    question_id = await _seed_question(db)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(20)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=60)

    report = await run_calibration(_config(db, calibration_enabled=False))

    assert report.status == "disabled"
    assert report.reason == "calibration_disabled"
    assert await _count_rows(db, CalibrationParam) == 0
    async with db.session() as session:
        question = await session.get(Question, question_id)
        assert question.statistical_difficulty is None
        assert question.difficulty == pytest.approx(0.66)


async def test_zero_samples_is_safe_skip(db: Database) -> None:
    report = await run_calibration(_config(db))

    assert report.status == "skipped"
    assert report.reason == "no_eligible_attempts"
    assert await _count_rows(db, CalibrationParam) == 0


async def test_insufficient_sample_does_not_write(db: Database) -> None:
    question_id = await _seed_question(db)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(5)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=10)

    report = await run_calibration(_config(db, min_attempts=50))

    assert report.status == "skipped"
    assert report.reason == "insufficient_sample"
    assert await _count_rows(db, CalibrationParam) == 0
    async with db.session() as session:
        question = await session.get(Question, question_id)
        assert question.statistical_difficulty is None


class _UnavailableBackend(CalibrationBackend):
    name = "unavailable"
    model_version = "v0"
    scale = "irt_logit"
    requirement = "not installed"

    @classmethod
    def available(cls) -> bool:
        return False

    def fit(self, responses, **kwargs):  # pragma: no cover - 不应被调用
        raise AssertionError("available()=False 时不应调用 fit()")


class _ExplodingBackend(CalibrationBackend):
    name = "exploding"
    model_version = "v0"
    scale = "irt_logit"
    requirement = "always fails"

    def fit(self, responses, **kwargs):
        raise RuntimeError("boom")


class _ConstantBackend(CalibrationBackend):
    name = "constant"
    model_version = "constant-v1"
    scale = "irt_logit"
    requirement = "test double"

    def __init__(self, difficulty: float = 1.23) -> None:
        self._difficulty = difficulty

    def fit(self, responses, *, min_attempts, min_users, epochs, seed):
        stats = item_stats(responses)
        eligible = eligible_items(
            responses, min_attempts=min_attempts, min_users=min_users
        )
        return FitOutcome(
            model_name=self.name,
            model_version=self.model_version,
            scale=self.scale,
            estimates=tuple(
                ItemEstimate(
                    item_id=item_id,
                    difficulty=self._difficulty,
                    sample_size=count,
                    user_count=users,
                    valid=True,
                )
                for item_id, (count, users, _correct) in stats.items()
                if item_id in eligible
            ),
        )


async def test_missing_dependency_is_safe_skip(db: Database) -> None:
    question_id = await _seed_question(db)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(20)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=60)

    report = await run_calibration(_config(db), backend=_UnavailableBackend())

    assert report.status == "skipped"
    assert report.reason == "dependency_missing"
    assert await _count_rows(db, CalibrationParam) == 0


async def test_model_exception_is_safe_skip(db: Database) -> None:
    question_id = await _seed_question(db)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(20)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=60)

    report = await run_calibration(_config(db), backend=_ExplodingBackend())

    assert report.status == "skipped"
    assert report.reason == "model_error:RuntimeError"
    assert await _count_rows(db, CalibrationParam) == 0


# ------------------------------------------------------------------- writing
async def test_successful_write_is_idempotent_and_keeps_manual_difficulty(
    db: Database,
) -> None:
    question_id = await _seed_question(db, difficulty=0.66)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(20)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=60)

    first = await run_calibration(_config(db), backend=Builtin1PLBackend())
    assert first.status == "ok"
    assert first.counts["written"] == 1

    async with db.session() as session:
        question = await session.get(Question, question_id)
        assert question.difficulty == pytest.approx(0.66)
        assert question.statistical_difficulty is not None
        rows = list(
            (
                await session.execute(
                    select(CalibrationParam).where(
                        CalibrationParam.object_id == question_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1
    assert rows[0].is_active is True
    assert rows[0].is_valid is True
    assert rows[0].model_name == "builtin-1pl"
    assert rows[0].sample_size == 60
    assert rows[0].params["difficulty"] == pytest.approx(
        question.statistical_difficulty, abs=1e-6
    )

    second = await run_calibration(_config(db), backend=Builtin1PLBackend())
    assert second.status == "ok"
    assert second.counts["written"] == 0
    assert second.counts["unchanged"] == 1
    assert await _count_rows(db, CalibrationParam) == 1


async def test_new_result_deactivates_previous_version(db: Database) -> None:
    question_id = await _seed_question(db)
    users = [await _seed_user(db, f"u{i}@school.cn") for i in range(20)]
    await _add_attempts(db, question_id=question_id, user_ids=users, count=60)

    await run_calibration(_config(db), backend=Builtin1PLBackend())
    report = await run_calibration(
        _config(db, model="builtin-1pl"), backend=_ConstantBackend(1.23)
    )
    assert report.counts["written"] == 1

    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(CalibrationParam)
                    .where(CalibrationParam.object_id == question_id)
                    .order_by(CalibrationParam.created_at.asc())
                )
            )
            .scalars()
            .all()
        )
        question = await session.get(Question, question_id)
    assert len(rows) == 2
    assert [row.is_active for row in rows] == [False, True]
    assert rows[1].model_version == "constant-v1"
    assert rows[1].params["difficulty"] == pytest.approx(1.23)
    assert question.statistical_difficulty == pytest.approx(1.23)
    assert question.difficulty == pytest.approx(0.66)


# ------------------------------------------------------- 尺度隔离（回写列）
async def test_non_irt_scale_writes_params_but_not_statistical_difficulty(
    db: Database,
) -> None:
    question_id = await _seed_question(db, difficulty=0.66)
    async with db.session() as session:
        question = await session.get(Question, question_id)
        question.statistical_difficulty = 0.42  # 既有 IRT 结果，必须保持
    estimate = ItemEstimate(
        item_id=str(question_id),
        difficulty=1.5,
        sample_size=60,
        user_count=20,
        valid=True,
    )

    first = await write_estimates(
        db,
        [estimate],
        model_name="fsrs",
        model_version="fsrs-d0-linear-v1",
        scale="fsrs_d0_linear_v1",
    )
    assert first[0].action == "written"

    async with db.session() as session:
        question = await session.get(Question, question_id)
        rows = list(
            (
                await session.execute(
                    select(CalibrationParam).where(
                        CalibrationParam.object_id == question_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert question.statistical_difficulty == pytest.approx(0.42)
    assert question.difficulty == pytest.approx(0.66)
    assert len(rows) == 1
    assert rows[0].is_active is True
    assert rows[0].params["scale"] == "fsrs_d0_linear_v1"
    assert rows[0].params["difficulty"] == pytest.approx(1.5)

    second = await write_estimates(
        db,
        [estimate],
        model_name="fsrs",
        model_version="fsrs-d0-linear-v1",
        scale="fsrs_d0_linear_v1",
    )
    assert second[0].action == "unchanged"
    assert await _count_rows(db, CalibrationParam) == 1
    async with db.session() as session:
        question = await session.get(Question, question_id)
    assert question.statistical_difficulty == pytest.approx(0.42)


async def test_irt_scale_updates_statistical_difficulty_and_is_idempotent(
    db: Database,
) -> None:
    question_id = await _seed_question(db)
    estimate = ItemEstimate(
        item_id=str(question_id),
        difficulty=0.88,
        sample_size=60,
        user_count=20,
        valid=True,
    )

    first = await write_estimates(
        db,
        [estimate],
        model_name="py-irt",
        model_version="pyirt-1pl-v1",
        scale=IRT_LOGIT_SCALE,
    )
    assert first[0].action == "written"

    async with db.session() as session:
        question = await session.get(Question, question_id)
    assert question.statistical_difficulty == pytest.approx(0.88)
    assert question.difficulty == pytest.approx(0.66)
    assert await _count_rows(db, CalibrationParam) == 1

    second = await write_estimates(
        db,
        [estimate],
        model_name="py-irt",
        model_version="pyirt-1pl-v1",
        scale=IRT_LOGIT_SCALE,
    )
    assert second[0].action == "unchanged"
    assert await _count_rows(db, CalibrationParam) == 1
    async with db.session() as session:
        rows = list(
            (
                await session.execute(
                    select(CalibrationParam).where(
                        CalibrationParam.object_id == question_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1 and rows[0].is_active is True


# ----------------------------------------------------------- 1PL 参数恢复
def test_builtin_1pl_recovers_known_item_difficulties() -> None:
    rng = random.Random(20260101)
    true_difficulty = {
        f"q{i}": value
        for i, value in enumerate([-1.5, -1.0, -0.6, -0.2, 0.1, 0.4, 0.8, 1.2, 1.6, 2.0])
    }
    users = {f"u{i}": rng.gauss(0, 1) for i in range(80)}
    responses: list[AttemptRecord] = []
    for user_id, ability in users.items():
        for item_id, difficulty in true_difficulty.items():
            probability = 1.0 / (1.0 + math.exp(-(ability - difficulty)))
            responses.append(
                AttemptRecord(
                    attempt_id=f"{user_id}-{item_id}",
                    space_id=None,
                    user_id=user_id,
                    question_id=item_id,
                    correct=rng.random() < probability,
                    created_at=BASE_TIME,
                )
            )

    outcome = Builtin1PLBackend().fit(
        responses, min_attempts=50, min_users=2, epochs=400, seed=20260101
    )
    estimated = {
        item.item_id: item.difficulty
        for item in outcome.estimates
        if item.valid and item.difficulty is not None
    }
    assert len(estimated) == len(true_difficulty)
    errors = [
        abs(estimated[item_id] - value) for item_id, value in true_difficulty.items()
    ]
    assert sum(errors) / len(errors) < 0.35
    assert max(errors) < 0.8


def test_latest_response_dedupes_same_user_item() -> None:
    rows = [
        AttemptRecord("a", None, "u1", "q1", False, BASE_TIME),
        AttemptRecord(
            "b", None, "u1", "q1", True, BASE_TIME + timedelta(minutes=1)
        ),
        AttemptRecord("c", None, "u2", "q1", False, BASE_TIME),
    ]
    deduped = latest_responses(rows)
    assert len(deduped) == 2
    kept = {(item.user_id, item.question_id): item for item in deduped}
    assert kept[("u1", "q1")].correct is True


# --------------------------------------------------------------- 主应用隔离
def test_main_app_and_worker_do_not_import_heavy_modules() -> None:
    code = (
        "import sys\n"
        "import app.main\n"
        "import eval_worker\n"
        "import eval_worker.service\n"
        "import eval_worker.models.registry\n"
        "bad = [m for m in ('torch','py_irt','edmine','fsrs_optimizer') if m in sys.modules]\n"
        "assert not bad, bad\n"
        "print('isolated-ok')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=BACKEND_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "isolated-ok" in result.stdout
