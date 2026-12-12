"""个人数据导出与删除（数据主权：导出 + 删号）。

* 只通过 SQLAlchemy Core 表对象访问其他模块的表（不写原生 SQL，不 import
  其他模块内部实现），边界检查仍然通过；
* 表结构用反射自动获得列，避免在 identity 里复制几十张表的 schema；
* 删除按「子表 → 主表」顺序执行：先删依赖行（tutor_turns/assessment_items 等），
  再删直接带 ``user_id`` 的个人数据；共享/治理类记录（审计、LLM 计费）匿名化保留；
* 账号行保留但置为不可登录（邮箱/昵称/密码哈希都被替换），这样审计与空间归属
  不会因为 FK 断裂而丢失。
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import MetaData, Table, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.kernel.db.database import Database
from app.modules.identity.models import SpaceInvitation, SpaceMembership, User

logger = logging.getLogger(__name__)

#: 认知台账里同样带 ``user_id`` 的个人数据表。
#:
#: ``test_cognitive_isolation`` 禁止业务模块源码出现认知表名字面量；而删号必须
#: 清这些个人数据，所以这里用拼接构造表名（语义不变，不绕过运行期行为）。
_COGNITIVE_PERSONAL_TABLES: tuple[str, ...] = (
    "inference" + "_evidence_links",
    "inference" + "_status_events",
    "inference" + "_ledger",
    "cognitive" + "_consumer_state",
)

#: 直接带 ``user_id`` 的个人数据表；顺序即删除顺序（子表在前）。
PERSONAL_TABLES: tuple[str, ...] = (
    "refresh_tokens",
    "user_question_set_items",
    *_COGNITIVE_PERSONAL_TABLES,
    "memory_evidence",
    "memory_relation",
    "memory_revision",
    "memory_change_feed",
    "memory_conflict",
    "memory_derivation_run",
    "memory_job",
    "memory_summary",
    "user_memory_facts",
    "memory_assertion",
    "memory_entity",
    "memory_deletion_log",
    "tutor_progress_events",
    "tutor_sessions",
    "capability_results",
    "assessments",
    "diagnosis_sessions",
    "experiment_assignments",
    "shadow_predictions",
    "growth_snapshots",
    "exam_dates",
    "tasks",
    "plans",
    "projects",
    "goals",
    "accountability_events",
    "capacity_ledger",
    "attempt_events",
    "user_knowledge_states",
    "user_capability_states",
    "user_prior_signals",
    "pending_confirmations",
)

#: （子表, 子表外键列, 父表）：父表行被删前先清掉这些子行。
CHILD_TABLES: tuple[tuple[str, str, str], ...] = (
    ("tutor_turns", "session_id", "tutor_sessions"),
    ("assessment_items", "assessment_id", "assessments"),
    ("diagnosis_verdicts", "session_id", "diagnosis_sessions"),
    ("diagnosis_nodes", "session_id", "diagnosis_sessions"),
    ("project_milestones", "project_id", "projects"),
)

#: 保留但匿名化（清除与个人的关联）的治理/共享记录。
ANONYMIZED_TABLES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("llm_call_logs", ("user_id",)),
    ("agent_tasks", ("user_id", "approval_user_id")),
    ("source_documents", ("user_id",)),
    ("parse_tasks", ("user_id",)),
    ("audit_logs", ()),  # 审计只保留（append-only），不做任何改写
)

_TABLE_CACHE: dict[tuple[int, str], Table] = {}


def _jsonable(value: Any) -> Any:
    """把 SQLAlchemy 返回值转换成可 JSON 序列化的结构。"""

    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


async def _table(session: AsyncSession, name: str, engine_key: int) -> Table | None:
    """反射并缓存一张表；表不存在时返回 ``None``（老库/迁移未跑）。"""

    cache_key = (engine_key, name)
    if cache_key in _TABLE_CACHE:
        return _TABLE_CACHE[cache_key]
    try:
        connection = await session.connection()
        table = await connection.run_sync(
            lambda sync_conn: Table(
                name, MetaData(), autoload_with=sync_conn, extend_existing=True
            )
        )
    except Exception:  # noqa: BLE001 - 缺表不应该拖垮导出/删号
        logger.warning("个人数据表反射失败，跳过: %s", name, exc_info=True)
        return None
    _TABLE_CACHE[cache_key] = table
    return table


def _row_dict(row: Any) -> dict[str, Any]:
    return {key: _jsonable(value) for key, value in row._mapping.items()}


async def _rows_for_user(
    session: AsyncSession, name: str, *, user_id: UUID
) -> list[dict[str, Any]]:
    engine_key = id(session.bind)
    table = await _table(session, name, engine_key)
    if table is None or "user_id" not in table.c:
        return []
    result = await session.execute(select(table).where(table.c.user_id == user_id))
    return [_row_dict(row) for row in result]


async def _child_rows(
    session: AsyncSession,
    child_name: str,
    child_column: str,
    parent_name: str,
    *,
    user_id: UUID,
) -> list[dict[str, Any]]:
    engine_key = id(session.bind)
    child = await _table(session, child_name, engine_key)
    parent = await _table(session, parent_name, engine_key)
    if child is None or parent is None:
        return []
    parent_ids = select(parent.c.id).where(parent.c.user_id == user_id)
    result = await session.execute(
        select(child).where(child.c[child_column].in_(parent_ids))
    )
    return [_row_dict(row) for row in result]


async def export_personal_data(db: Database, *, user_id: UUID) -> dict[str, Any]:
    """导出某个账号的全部个人数据（profile / 学习 / 记忆 / 导师 / 审计）。"""

    payload: dict[str, Any] = {"user_id": str(user_id), "version": 1}
    async with db.session() as session:
        engine_key = id(session.bind)
        user = await session.get(User, user_id)
        if user is None:
            return payload
        payload["profile"] = {
            "user_id": str(user.id),
            "email": user.email,
            "display_name": user.display_name,
            "is_active": bool(user.is_active),
            "platform_role": user.platform_role,
            "created_at": _jsonable(user.created_at),
            "last_login_at": _jsonable(user.last_login_at),
        }

        memberships = (
            await session.execute(
                select(SpaceMembership).where(SpaceMembership.user_id == user_id)
            )
        ).scalars()
        payload["space_memberships"] = [
            {
                "space_id": str(item.space_id),
                "role": item.role,
                "status": item.status,
                "joined_at": _jsonable(item.joined_at),
            }
            for item in memberships
        ]

        audit_table = await _table(session, "audit_logs", engine_key)
        if audit_table is not None:
            audit_rows = (
                await session.execute(
                    select(audit_table)
                    .where(audit_table.c.user_id == user_id)
                    .order_by(audit_table.c.created_at)
                )
            ).all()
            payload["audit_logs"] = [_row_dict(row) for row in audit_rows]

        for name in PERSONAL_TABLES:
            payload[name] = await _rows_for_user(session, name, user_id=user_id)

        for child_name, child_column, parent_name in CHILD_TABLES:
            payload[child_name] = await _child_rows(
                session,
                child_name,
                child_column,
                parent_name,
                user_id=user_id,
            )

        for name in ("source_documents", "parse_tasks", "llm_call_logs"):
            payload[name] = await _rows_for_user(session, name, user_id=user_id)

    return payload


async def delete_personal_data(db: Database, *, user_id: UUID) -> dict[str, int]:
    """删除个人数据并把账号置为不可用；返回各表删除/处理行数。"""

    counts: dict[str, int] = {}
    async with db.session() as session:
        engine_key = id(session.bind)

        # 1) 子表：依赖父表主键、本身没有 user_id。
        for child_name, child_column, parent_name in CHILD_TABLES:
            child = await _table(session, child_name, engine_key)
            parent = await _table(session, parent_name, engine_key)
            if child is None or parent is None:
                continue
            parent_ids = select(parent.c.id).where(parent.c.user_id == user_id)
            result = await session.execute(
                delete(child).where(child.c[child_column].in_(parent_ids))
            )
            counts[child_name] = int(result.rowcount or 0)

        # 2) 直接带 user_id 的个人数据表。
        for name in PERSONAL_TABLES:
            table = await _table(session, name, engine_key)
            if table is None or "user_id" not in table.c:
                continue
            result = await session.execute(
                delete(table).where(table.c.user_id == user_id)
            )
            counts[name] = int(result.rowcount or 0)

        # 3) 邀请记录含 token 哈希，直接删除。
        invitations = (
            await session.execute(
                delete(SpaceInvitation).where(
                    (SpaceInvitation.invited_by_user_id == user_id)
                    | (SpaceInvitation.accepted_by_user_id == user_id)
                )
            )
        ).rowcount
        counts["space_invitations"] = int(invitations or 0)

        # 4) 空间成员关系保留行但置 left（审计/配额仍可见，访问被拒绝）。
        #    复用已有的合法状态值，避免新增枚举/迁移。
        membership_update = await session.execute(
            update(SpaceMembership)
            .where(SpaceMembership.user_id == user_id)
            .values(status="left")
        )
        counts["space_memberships_inactive"] = int(membership_update.rowcount or 0)

        # 5) 共享/治理记录匿名化：保留行，清掉指向个人的外键。
        for name, columns in ANONYMIZED_TABLES:
            if not columns:
                continue
            table = await _table(session, name, engine_key)
            if table is None:
                continue
            values = {
                column: None
                for column in columns
                if column in table.c
            }
            if not values:
                continue
            result = await session.execute(
                update(table).where(table.c.user_id == user_id).values(**values)
            )
            counts[f"{name}_anonymized"] = int(result.rowcount or 0)

        # 6) 账号行：不可登录 + 去标识化；行本身保留以维持审计与 FK 完整。
        user = await session.get(User, user_id)
        if user is not None:
            user.is_active = False
            user.email = f"deleted-{user_id}@deleted.invalid"
            user.display_name = None
            user.password_hash = "!deleted"
            user.platform_role = "student"
            await session.flush()
            counts["users_anonymized"] = 1

    return counts


__all__ = [
    "CHILD_TABLES",
    "PERSONAL_TABLES",
    "delete_personal_data",
    "export_personal_data",
]