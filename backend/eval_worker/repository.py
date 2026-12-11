"""``attempt_events`` 只读仓储（与 evaluation.dataset 同思路：独立镜像表）。

数据口径（缺一不可）：

* 只取 **已判分独立作答**：``evidence_type ∈ {E1, E4, E5}``。E2（轻提示）、
  E3（引导/讲解后）、E6（项目/实践成果，含主观自评）全部排除；
* 排除 ``viewed_solution_before_answer = true``（看过答案再答不算独立证据）；
* 排除测试账号：显式用户 ID 列表 + 可配置邮箱后缀（默认 ``@example.com``
  等）；没有新增 ``users.is_test`` 列，因此用显式、可审计的规则；
* 只标定 ``published`` 题目：
  - ``public`` 模式：``scope='public' AND space_id IS NULL``，公共题跨空间
    聚合（题目本身是公共对象，参数不携带任何账号信息）；
  - ``space`` 模式：``scope='space' AND questions.space_id = :space`` 且
    ``attempt_events.space_id = :space``；**严格空间隔离**，绝不跨空间混合。
  - ``personal`` 题一律不标定（个人题样本天然不足，且存在隐私边界）。

本模块只做 ``SELECT``；不建表、不写任何表。``READ_METADATA`` 是独立
``MetaData``，不参与主应用的 ``create_all``。
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    MetaData,
    String,
    Table,
    Uuid,
    false,
    select,
)

from app.kernel.db.database import Database
from eval_worker.records import AttemptRecord, LoadResult, QuestionRecord

#: 计入标定的独立证据类型（与 kernel/contracts/evidence.py 的
#: INDEPENDENT_EVIDENCE_TYPES 对齐；E2/E3/E6 不计入）。
INDEPENDENT_EVIDENCE_TYPES: tuple[str, ...] = ("E1", "E4", "E5")

READ_METADATA = MetaData()

ATTEMPT_EVENTS_READ = Table(
    "attempt_events",
    READ_METADATA,
    Column("attempt_id", Uuid(as_uuid=True), primary_key=True),
    Column("space_id", Uuid(as_uuid=True)),
    Column("user_id", Uuid(as_uuid=True)),
    Column("question_id", Uuid(as_uuid=True)),
    Column("evidence_type", String(2)),
    Column("viewed_solution_before_answer", Boolean),
    Column("is_correct", Boolean),
    Column("created_at", DateTime(timezone=True)),
)

QUESTIONS_READ = Table(
    "questions",
    READ_METADATA,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("scope", String(16)),
    Column("space_id", Uuid(as_uuid=True)),
    Column("status", String(16)),
    Column("difficulty", Float),
    Column("statistical_difficulty", Float),
)

USERS_READ = Table(
    "users",
    READ_METADATA,
    Column("id", Uuid(as_uuid=True), primary_key=True),
    Column("email", String(320)),
)


class AttemptRepository:
    """按空间/公共口径读取标定输入。"""

    def __init__(self, db: Database) -> None:
        self._db = db

    async def load(
        self,
        *,
        mode: str,
        space_id: str | None = None,
        exclude_user_ids: frozenset[str] = frozenset(),
        exclude_email_suffixes: tuple[str, ...] = (),
        max_records: int = 50000,
    ) -> LoadResult:
        attempts = ATTEMPT_EVENTS_READ
        questions = QUESTIONS_READ
        users = USERS_READ

        from_clause = attempts.join(
            questions, questions.c.id == attempts.c.question_id
        ).outerjoin(users, users.c.id == attempts.c.user_id)

        statement = (
            select(
                attempts.c.attempt_id,
                attempts.c.space_id,
                attempts.c.user_id,
                attempts.c.question_id,
                attempts.c.is_correct,
                attempts.c.created_at,
                questions.c.scope,
                questions.c.space_id.label("question_space_id"),
                questions.c.status,
                questions.c.difficulty,
                questions.c.statistical_difficulty,
                users.c.email,
            )
            .select_from(from_clause)
            .where(attempts.c.evidence_type.in_(INDEPENDENT_EVIDENCE_TYPES))
            .where(attempts.c.viewed_solution_before_answer == false())
            .where(questions.c.status == "published")
        )

        if mode == "public":
            statement = statement.where(
                questions.c.scope == "public", questions.c.space_id.is_(None)
            )
        elif mode == "space":
            if not space_id:
                raise ValueError("space 模式必须提供 space_id")
            target = UUID(space_id)
            statement = statement.where(
                questions.c.scope == "space",
                questions.c.space_id == target,
                attempts.c.space_id == target,
            )
        else:
            raise ValueError(f"未知标定模式 {mode!r}")

        statement = statement.order_by(
            attempts.c.created_at.asc(), attempts.c.attempt_id.asc()
        ).limit(int(max_records) + 1)

        async with self._db.session() as session:
            rows = (await session.execute(statement)).all()

        truncated = len(rows) > int(max_records)
        if truncated:
            rows = rows[: int(max_records)]

        suffix_set = tuple(item.lower() for item in exclude_email_suffixes)
        attempts_out: list[AttemptRecord] = []
        questions_out: dict[str, QuestionRecord] = {}
        excluded_test = 0
        excluded_ids = 0

        for row in rows:
            user_id = str(row.user_id)
            if user_id in exclude_user_ids:
                excluded_ids += 1
                continue
            email = (row.email or "").strip().lower()
            if email and any(email.endswith(suffix) for suffix in suffix_set):
                excluded_test += 1
                continue

            question_id = str(row.question_id)
            attempts_out.append(
                AttemptRecord(
                    attempt_id=str(row.attempt_id),
                    space_id=None if row.space_id is None else str(row.space_id),
                    user_id=user_id,
                    question_id=question_id,
                    correct=bool(row.is_correct),
                    created_at=row.created_at,
                    email=email or None,
                )
            )
            questions_out.setdefault(
                question_id,
                QuestionRecord(
                    question_id=question_id,
                    scope=str(row.scope),
                    space_id=(
                        None if row.question_space_id is None else str(row.question_space_id)
                    ),
                    status=str(row.status),
                    manual_difficulty=row.difficulty,
                    statistical_difficulty=row.statistical_difficulty,
                ),
            )

        return LoadResult(
            attempts=tuple(attempts_out),
            questions=questions_out,
            truncated=truncated,
            rows_seen=len(rows),
            excluded_test_accounts=excluded_test,
            excluded_user_ids=excluded_ids,
        )


__all__ = ["AttemptRepository", "INDEPENDENT_EVIDENCE_TYPES", "READ_METADATA"]
