"""B4 发布验收用的最小种子数据（真实 PostgreSQL）。

用途：给 Playwright 端到端用例准备一个可重复、可清理的确定数据集：
两个学段（初中 / 大学）各一个空间、三个账号（教师 + 两名学生）、
三道题（初中已发布 / 初中待审 / 大学已发布）。

设计要点：
* **幂等**：先按 ``b4.test`` 邮箱域与 ``B4-`` 空间名前缀删除旧数据，再重建。
* **可追溯**：所有 ID 固定派生（uuid5），重复运行得到同一套 ID，用例断言稳定。
* **不碰生产数据**：只删自己命名空间内的行；其余表一概不动。

用法::

    cd backend
    set B4_PG_DSN=postgresql://app:app@127.0.0.1:55432/learning
    .venv\\Scripts\\python.exe -m scripts.seed_b4_e2e [--write-fixtures]

``--write-fixtures`` 会把空间 / 用户 / 题目 ID 写到
``frontend/e2e/.fixtures.json``，供 Playwright 用例读取。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import pathlib
import uuid
from typing import Any

import asyncpg
import bcrypt

# --- 固定命名空间 -----------------------------------------------------------
_NS = uuid.UUID("6f1a4c1e-6b0a-4b1e-9d3f-2c7d5a9e4b21")

DEFAULT_DSN = "postgresql://app:app@127.0.0.1:55432/learning"


def _env_dsn() -> str:
    """DSN 解析顺序：命名参数 > B4_PG_DSN > E2E_DATABASE_URL > APP_DATABASE_URL > 本机默认。

    CI 里 PostgreSQL 跑在 5432，只设置了 ``E2E_DATABASE_URL``；种子脚本若只认
    本机 55432，seed 步骤会直接连不上。这里补上环境变量回退，并剥掉
    SQLAlchemy 的 ``+asyncpg`` 驱动后缀（asyncpg 只接受 postgresql://）。
    """
    for key in ("B4_PG_DSN", "E2E_DATABASE_URL", "APP_DATABASE_URL"):
        value = os.environ.get(key)
        if value:
            return (
                value.replace("postgresql+asyncpg://", "postgresql://")
                .replace("postgresql+psycopg://", "postgresql://")
            )
    return DEFAULT_DSN


PASSWORD = "B4e2e!pass"

EMAIL_DOMAIN = "b4.test"
SPACE_PREFIX = "B4-"

TEACHER_EMAIL = f"teacher@{EMAIL_DOMAIN}"
MIDDLE_EMAIL = f"student.middle@{EMAIL_DOMAIN}"
COLLEGE_EMAIL = f"student.college@{EMAIL_DOMAIN}"

SPACE_MIDDLE_ID = uuid.uuid5(_NS, "space:middle")
SPACE_COLLEGE_ID = uuid.uuid5(_NS, "space:college")

USER_TEACHER_ID = uuid.uuid5(_NS, "user:teacher")
USER_MIDDLE_ID = uuid.uuid5(_NS, "user:middle")
USER_COLLEGE_ID = uuid.uuid5(_NS, "user:college")

Q_MIDDLE_PUBLISHED_ID = uuid.uuid5(_NS, "question:middle:published")
Q_MIDDLE_PENDING_ID = uuid.uuid5(_NS, "question:middle:pending")
Q_COLLEGE_PUBLISHED_ID = uuid.uuid5(_NS, "question:college:published")
Q_MIDDLE_PERSONAL_ID = uuid.uuid5(_NS, "question:middle:personal")


def _hash_password(password: str) -> str:
    # rounds=4 只为让种子脚本快；验证方 bcrypt.checkpw 与轮数无关。
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=4)).decode("utf-8")


def _question(
    *,
    question_id: uuid.UUID,
    space_id: uuid.UUID,
    owner_id: uuid.UUID,
    stage_tag: str,
    subject: str,
    stem: str,
    status: str,
    correct: str,
    scope: str = "space",
) -> dict[str, Any]:
    options = [
        {"key": "A", "text": f"{stem} —— 选项 A"},
        {"key": "B", "text": f"{stem} —— 选项 B"},
        {"key": "C", "text": f"{stem} —— 选项 C"},
        {"key": "D", "text": f"{stem} —— 选项 D"},
    ]
    return {
        "id": question_id,
        "scope": scope,
        "space_id": space_id if scope == "space" else None,
        "owner_user_id": owner_id,
        "stage_tag": stage_tag,
        "subject": subject,
        "question_type": "choice",
        "stem": stem,
        "options": json.dumps(options, ensure_ascii=False),
        "answer": json.dumps({"value": correct}, ensure_ascii=False),
        "solution_steps": json.dumps(
            [{"step": 1, "text": f"把方程整理后逐项代入，仅 {correct} 成立。"}],
            ensure_ascii=False,
        ),
        "error_taxonomy": json.dumps([], ensure_ascii=False),
        "knowledge_point_ids": json.dumps([], ensure_ascii=False),
        "difficulty": 0.4,
        "quality_grade": "B",
        "status": status,
        "version": 1,
        "source": "manual",
        "created_by": owner_id,
    }


async def _reset(conn: asyncpg.Connection) -> None:
    """删除上一轮种子数据（只限本脚本命名空间）。"""

    # 上一轮的审核用例会产出 scope=public 的题；数据库触发器默认禁止删公共题
    # （guard_public_questions 的提示就是在同一事务里 SET LOCAL 打开管理开关）。
    # 这是测试夹具的重建，不是业务删除，所以显式走这个受控口子。
    await conn.execute("SET LOCAL app.allow_public_question_admin = 'on'")

    emails = [TEACHER_EMAIL, MIDDLE_EMAIL, COLLEGE_EMAIL]
    user_ids = [USER_TEACHER_ID, USER_MIDDLE_ID, USER_COLLEGE_ID]
    space_ids = [SPACE_MIDDLE_ID, SPACE_COLLEGE_ID]
    question_ids = [
        Q_MIDDLE_PUBLISHED_ID,
        Q_MIDDLE_PENDING_ID,
        Q_COLLEGE_PUBLISHED_ID,
        Q_MIDDLE_PERSONAL_ID,
    ]

    # 顺序：先删依赖 users / spaces 的外键子表，再删主体。
    # 这些子表在 017 迁移后都存在，缺表会直接报错——那说明 schema 不对，属于该暴露的问题。
    await conn.execute(
        "delete from refresh_tokens where user_id = any($1::uuid[])", user_ids
    )
    await conn.execute(
        "delete from attempt_events where user_id = any($1::uuid[]) "
        "or question_id = any($2::uuid[])",
        user_ids,
        question_ids,
    )
    await conn.execute(
        "delete from user_knowledge_states where user_id = any($1::uuid[])", user_ids
    )
    await conn.execute(
        "delete from space_invitations where space_id = any($1::uuid[])", space_ids
    )
    await conn.execute(
        "delete from learning_spaces where space_id = any($1::uuid[])", space_ids
    )
    await conn.execute(
        "delete from space_memberships where space_id = any($1::uuid[]) "
        "or user_id = any($2::uuid[])",
        space_ids,
        user_ids,
    )

    await conn.execute("delete from questions where id = any($1::uuid[])", question_ids)
    await conn.execute(
        "delete from questions where created_by = any($1::uuid[])", user_ids
    )
    await conn.execute("delete from spaces where id = any($1::uuid[])", space_ids)
    await conn.execute("delete from users where email = any($1::text[])", emails)


async def _seed(conn: asyncpg.Connection) -> dict[str, Any]:
    password_hash = _hash_password(PASSWORD)

    await conn.executemany(
        """
        insert into users (id, email, password_hash, display_name, is_active,
                           platform_role, schema_version)
        values ($1, $2, $3, $4, true, $5, 1)
        on conflict (id) do nothing
        """,
        [
            (USER_TEACHER_ID, TEACHER_EMAIL, password_hash, "B4 教师", "admin"),
            (USER_MIDDLE_ID, MIDDLE_EMAIL, password_hash, "B4 初中学生", "student"),
            (USER_COLLEGE_ID, COLLEGE_EMAIL, password_hash, "B4 大学学生", "student"),
        ],
    )

    await conn.executemany(
        """
        insert into spaces (id, name, stage_tag, kind, owner_user_id, settings,
                            status, schema_version)
        values ($1, $2, $3, 'class', $4, '{}'::jsonb, 'active', 1)
        on conflict (id) do nothing
        """,
        [
            (SPACE_MIDDLE_ID, f"{SPACE_PREFIX}初中空间", "middle", USER_TEACHER_ID),
            (SPACE_COLLEGE_ID, f"{SPACE_PREFIX}大学空间", "college", USER_TEACHER_ID),
        ],
    )

    await conn.executemany(
        """
        insert into space_memberships (space_id, user_id, role, status, schema_version)
        values ($1, $2, $3, 'active', 1)
        on conflict (space_id, user_id) do nothing
        """,
        [
            (SPACE_MIDDLE_ID, USER_TEACHER_ID, "owner"),
            (SPACE_COLLEGE_ID, USER_TEACHER_ID, "owner"),
            (SPACE_MIDDLE_ID, USER_MIDDLE_ID, "student"),
            (SPACE_COLLEGE_ID, USER_COLLEGE_ID, "student"),
        ],
    )

    rows = [
        _question(
            question_id=Q_MIDDLE_PUBLISHED_ID,
            space_id=SPACE_MIDDLE_ID,
            owner_id=USER_TEACHER_ID,
            stage_tag="middle",
            subject="math",
            stem="B4-FIXTURE 初中已发布：下列哪个是一元一次方程？",
            status="published",
            correct="C",
        ),
        _question(
            question_id=Q_MIDDLE_PENDING_ID,
            space_id=SPACE_MIDDLE_ID,
            owner_id=USER_TEACHER_ID,
            stage_tag="middle",
            subject="math",
            stem="B4-FIXTURE 初中待审：解方程 2x+1=5 的正确步骤是？",
            status="pending",
            correct="A",
        ),
        _question(
            question_id=Q_COLLEGE_PUBLISHED_ID,
            space_id=SPACE_COLLEGE_ID,
            owner_id=USER_TEACHER_ID,
            stage_tag="college",
            subject="math",
            stem="B4-FIXTURE 大学已发布：下列哪个矩阵可逆？",
            status="published",
            correct="B",
        ),
        # 投稿 → 审核 → 发布链路：学生名下的个人题，可被提交为待审稿件。
        _question(
            question_id=Q_MIDDLE_PERSONAL_ID,
            space_id=SPACE_MIDDLE_ID,
            owner_id=USER_MIDDLE_ID,
            stage_tag="middle",
            subject="math",
            stem="B4-FIXTURE 学生个人题：3x-7=2 的解是？",
            status="published",
            correct="D",
            scope="personal",
        ),
    ]
    await conn.executemany(
        """
        insert into questions (id, scope, space_id, owner_user_id, stage_tag, subject,
                               question_type, stem, options, answer, solution_steps,
                               error_taxonomy, knowledge_point_ids, difficulty,
                               quality_grade, status, version, source, created_by)
        values ($1, $2, $3, $4, $5, $6, $7, $8, $9::jsonb, $10::jsonb, $11::jsonb,
                $12::jsonb, $13::jsonb, $14, $15, $16, $17, $18, $19)
        on conflict (id) do nothing
        """,
        [
            (
                r["id"],
                r["scope"],
                r["space_id"],
                r["owner_user_id"],
                r["stage_tag"],
                r["subject"],
                r["question_type"],
                r["stem"],
                r["options"],
                r["answer"],
                r["solution_steps"],
                r["error_taxonomy"],
                r["knowledge_point_ids"],
                r["difficulty"],
                r["quality_grade"],
                r["status"],
                r["version"],
                r["source"],
                r["created_by"],
            )
            for r in rows
        ],
    )

    return {
        "password": PASSWORD,
        "users": {
            "teacher": {"id": str(USER_TEACHER_ID), "email": TEACHER_EMAIL},
            "middle": {"id": str(USER_MIDDLE_ID), "email": MIDDLE_EMAIL},
            "college": {"id": str(USER_COLLEGE_ID), "email": COLLEGE_EMAIL},
        },
        "spaces": {
            "middle": {"id": str(SPACE_MIDDLE_ID), "name": f"{SPACE_PREFIX}初中空间"},
            "college": {"id": str(SPACE_COLLEGE_ID), "name": f"{SPACE_PREFIX}大学空间"},
        },
        "questions": {
            "middle_published": str(Q_MIDDLE_PUBLISHED_ID),
            "middle_pending": str(Q_MIDDLE_PENDING_ID),
            "college_published": str(Q_COLLEGE_PUBLISHED_ID),
            "middle_personal": str(Q_MIDDLE_PERSONAL_ID),
        },
    }


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--write-fixtures", action="store_true")
    parser.add_argument("--dsn", default=_env_dsn())
    args = parser.parse_args()

    conn = await asyncpg.connect(args.dsn)
    try:
        async with conn.transaction():
            await _reset(conn)
            fixtures = await _seed(conn)
    finally:
        await conn.close()

    fixtures["dsn"] = args.dsn
    if args.write_fixtures:
        target = pathlib.Path(__file__).resolve().parents[2] / "frontend" / "e2e" / ".fixtures.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(fixtures, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"fixtures -> {target}")

    print(json.dumps(fixtures, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))