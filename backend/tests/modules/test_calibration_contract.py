"""Wave 1 标定结果契约测试（不涉及算法）。

覆盖任务单要求：

* ``calibration_params`` 列契约与 ORM 读写（JSON 参数/指标、样本量、有效/启用标记）；
* ``questions.statistical_difficulty`` 可空、默认 NULL，且不影响人工 ``difficulty``；
* 配置开关默认关闭，可通过环境变量开启；
* 迁移在临时 SQLite 上可升级/降级，旧行不受影响。
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import Float

from app.kernel.config.settings import Settings
from app.kernel.db.database import Database
from app.modules.questions.models import CalibrationParam, Question

BACKEND_ROOT = Path(__file__).resolve().parents[2]
PARENT_REVISION = "009_shadow_predictions"


def _head_revision() -> str:
    """当前迁移链 head（动态解析，避免每次加迁移都改测试常量）。"""

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(
        Config(str(BACKEND_ROOT / "alembic.ini"))
    ).get_heads()
    assert len(heads) == 1, f"期望单 head，实际 {heads}"
    return heads[0]

CALIBRATION_COLUMNS = {
    "id",
    "object_type",
    "object_id",
    "model_name",
    "model_version",
    "params",
    "sample_size",
    "metrics",
    "is_valid",
    "is_active",
    "created_at",
}


# --------------------------------------------------------------------- helpers
def _run_alembic(database_url: str, *args: str) -> None:
    """在独立子进程中执行 alembic，隔离其 ``fileConfig`` 日志副作用。

    ``alembic/env.py`` 默认调用 ``fileConfig`` 且 ``disable_existing_loggers=True``；
    若在 pytest 进程内直接调用 ``command.upgrade``，会禁用 ``app.*`` logger，
    导致后续 ``caplog`` 测试失效。子进程执行让日志配置只影响子进程。
    """

    env = {**os.environ, "APP_DATABASE_URL": database_url}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *args],
        cwd=BACKEND_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def _columns(path: Path, table: str) -> dict[str, sqlite3.Row]:
    with sqlite3.connect(path) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
    return {row["name"]: row for row in rows}


def _table_exists(path: Path, table: str) -> bool:
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
    return row is not None


def _alembic_version(path: Path) -> str:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT version_num FROM alembic_version"
        ).fetchone()[0]


def _alembic_versions(path: Path) -> set[str]:
    """读出全部 current revision。

    017 是 merge revision（``016_merge_memory_cognitive`` + ``013_tutor_session_node``）。
    从 017 降到 009 时，alembic 只沿 009 所在那条支路回溯，另一条支路的
    ``013_tutor_session_node`` 仍留在 ``alembic_version`` 里，所以降级后版本表
    可能有两行——这是合并拓扑下的正确结果，不能只读一行（行序不保证）。
    """

    with sqlite3.connect(path) as connection:
        rows = connection.execute("SELECT version_num FROM alembic_version").fetchall()
    return {row[0] for row in rows}


# --------------------------------------------------------------- 列契约 / ORM
def test_calibration_columns_exist_with_expected_nullability() -> None:
    table = CalibrationParam.__table__

    assert CALIBRATION_COLUMNS <= set(table.c.keys())
    assert table.c.object_type.nullable is False
    assert table.c.object_id.nullable is False
    assert table.c.model_name.nullable is False
    assert table.c.model_version.nullable is False
    assert table.c.params.nullable is False
    assert table.c.metrics.nullable is False
    assert table.c.sample_size.nullable is True
    assert table.c.is_valid.nullable is False
    assert table.c.is_active.nullable is False
    assert table.c.created_at.nullable is False


def test_statistical_difficulty_is_nullable_float_defaulting_to_null() -> None:
    column = Question.__table__.c.statistical_difficulty

    assert isinstance(column.type, Float)
    assert column.nullable is True
    assert column.default is None
    assert column.server_default is None


async def test_calibration_orm_roundtrip_keeps_manual_difficulty_separate(
    db: Database,
) -> None:
    async with db.session() as session:
        question = Question(
            scope="public",
            stage_tag="middle",
            question_type="choice",
            stem="1 + 1 = ?",
            quality_grade="B",
            status="published",
            source="manual",
        )
        session.add(question)
        await session.flush()
        question_id = question.id
        # 未回写时统计难度就是 NULL，人工难度也不被自动填充。
        assert question.difficulty is None
        assert question.statistical_difficulty is None

        calibration = CalibrationParam(
            object_type="question",
            object_id=question_id,
            model_name="py-irt",
            model_version="1pl-v1",
            params={"difficulty": 0.31},
            sample_size=128,
            metrics={"rmse": 0.04},
        )
        session.add(calibration)
        await session.flush()
        calibration_id = calibration.id
        assert calibration.is_valid is True
        assert calibration.is_active is True
        assert calibration.created_at is not None

        question.difficulty = 0.6
        question.statistical_difficulty = 0.58
        await session.flush()

    async with db.session() as session:
        stored_question = await session.get(Question, question_id)
        stored_calibration = await session.get(CalibrationParam, calibration_id)

    assert stored_question is not None
    assert stored_calibration is not None
    assert stored_question.difficulty == pytest.approx(0.6)
    assert stored_question.statistical_difficulty == pytest.approx(0.58)
    assert stored_calibration.params == {"difficulty": 0.31}
    assert stored_calibration.metrics == {"rmse": 0.04}
    assert stored_calibration.sample_size == 128
    assert stored_calibration.is_valid is True
    assert stored_calibration.is_active is True


# ------------------------------------------------------------------ 配置开关
def test_calibration_switch_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("APP_CALIBRATION_ENABLED", raising=False)
    assert Settings(_env_file=None).calibration_enabled is False


def test_calibration_switch_can_be_enabled_by_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("APP_CALIBRATION_ENABLED", "true")
    assert Settings(_env_file=None).calibration_enabled is True


# ----------------------------------------------------------- 迁移可升可降
def test_migration_upgrade_then_downgrade_preserves_legacy_rows(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "calibration_migration.db"
    database_url = f"sqlite+aiosqlite:///{db_path.as_posix()}"

    _run_alembic(database_url, "upgrade", PARENT_REVISION)
    assert _alembic_version(db_path) == PARENT_REVISION
    assert "statistical_difficulty" not in _columns(db_path, "questions")
    assert not _table_exists(db_path, "calibration_params")

    # 升级前写一条「旧数据」：人工 difficulty 必须在后续升降级中保持原值。
    question_id = uuid4().hex
    space_id = uuid4().hex
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            INSERT INTO questions (
                id, scope, space_id, stage_tag, subject, question_type, stem,
                answer, solution_steps, error_taxonomy, knowledge_point_ids,
                difficulty, quality_grade, status, version, source
            ) VALUES (
                ?, 'space', ?, 'middle', 'math', 'choice', '1 + 1 = ?',
                '{}', '[]', '[]', '[]', 0.42, 'B', 'published', 1, 'manual'
            )
            """,
            (question_id, space_id),
        )

    _run_alembic(database_url, "upgrade", "head")
    assert _alembic_version(db_path) == _head_revision()

    question_columns = _columns(db_path, "questions")
    assert "statistical_difficulty" in question_columns
    added = question_columns["statistical_difficulty"]
    assert added["notnull"] == 0
    assert added["dflt_value"] is None

    calibration_columns = _columns(db_path, "calibration_params")
    assert CALIBRATION_COLUMNS <= set(calibration_columns)

    with sqlite3.connect(db_path) as connection:
        difficulty, statistical = connection.execute(
            "SELECT difficulty, statistical_difficulty FROM questions WHERE id = ?",
            (question_id,),
        ).fetchone()
    assert difficulty == pytest.approx(0.42)
    assert statistical is None

    _run_alembic(database_url, "downgrade", PARENT_REVISION)
    # 从 017 merge revision 降到 PARENT_REVISION 时，alembic 把 calibration 这条支路
    # （010_calibration_params ← 009_shadow_predictions）回退掉；另一条支路
    # ``009_tutor_turn_index_unique`` / ``013_tutor_session_node`` 不会被回退，
    # 会作为额外 current revision 留在版本表里。这里只要求版本集合落在预期集合内，
    # 真正的契约由下面的列/表断言保证。
    assert _alembic_versions(db_path) <= {
        PARENT_REVISION,
        "009_tutor_turn_index_unique",
        "013_tutor_session_node",
    }
    assert "statistical_difficulty" not in _columns(db_path, "questions")
    assert not _table_exists(db_path, "calibration_params")

    with sqlite3.connect(db_path) as connection:
        legacy_difficulty = connection.execute(
            "SELECT difficulty FROM questions WHERE id = ?", (question_id,)
        ).fetchone()[0]
    assert legacy_difficulty == pytest.approx(0.42)
