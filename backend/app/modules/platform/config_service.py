"""DB-backed ``ConfigRegistry`` adapter: hot update, rollback, version history.

The kernel :class:`~app.kernel.config.registry.ConfigRegistry` instance is never
replaced (7.0 single-service rule); this service only backfills it at startup and
mirrors every change into ``config_registry`` / ``config_versions``.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError

from app.kernel.config.registry import ConfigRegistry, deep_merge
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import Forbidden, NotFound, ValidationFailed
from app.modules.platform.config_schema import SECTION_SCHEMAS, assert_section_valid
from app.modules.platform.contracts import AuditService, ConfigAdminService
from app.modules.platform.models import ConfigEntry, ConfigVersion

logger = logging.getLogger(__name__)

SCOPE_GLOBAL = "global"
SCOPE_SPACE = "space"
# ``section`` for change rows that were not triggered by this service (another
# module called ``ConfigRegistry.set_override`` directly). Such a row records a
# whole-tree snapshot and is not a rollback target.
EXTERNAL_SECTION = "*"


def _as_dict(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, dict) else {}


class ConfigService(ConfigAdminService):
    """Persistence + change history for the in-memory config registry."""

    def __init__(
        self,
        db: Database,
        registry: ConfigRegistry,
        *,
        audit: AuditService | None = None,
    ) -> None:
        self._db = db
        self._registry = registry
        self._audit = audit
        self._suppress_listener = False
        self._background: set[asyncio.Task[Any]] = set()
        # 外部快照写入是「合并式」的：一串注册表变动只落一次（或几次）快照，
        # 而不是每个变动各派一个写入任务去抢同一个 MAX(version)+1。
        self._external_pending: asyncio.Task[Any] | None = None
        self._external_dirty = False

    # -- startup ----------------------------------------------------------
    async def backfill(self) -> int:
        """Load every active row and apply it with ``set_override``.

        Runs before the listener is installed so replay does not create phantom
        version rows. A missing table (fresh DB before Alembic) is logged, not
        fatal: the app must still boot with ``defaults.json``.
        """

        loaded = 0
        try:
            async with self._db.session() as session:
                rows = (
                    await session.scalars(
                        select(ConfigEntry)
                        .where(ConfigEntry.is_active.is_(True))
                        .order_by(ConfigEntry.scope.desc(), ConfigEntry.section)
                    )
                ).all()
        except Exception:  # noqa: BLE001 - boot must survive a not-yet-migrated DB
            logger.warning("config_registry 回填跳过：读取失败", exc_info=True)
            return 0
        with self._suppressed():
            for row in rows:
                values = _as_dict(row.value)
                if not values:
                    continue
                self._registry.set_override(row.space_id, row.section, values)
                loaded += 1
        logger.info("config_registry 回填完成: %s 条", loaded)
        return loaded

    def install_listener(self) -> None:
        """Record non-service version changes as whole-tree snapshots."""

        self._registry.register_listener(self._on_version_change)

    # -- reads ------------------------------------------------------------
    async def effective(self, ctx: RequestContext, section: str) -> dict[str, Any]:
        return self._registry.get(ctx.space_id, section)

    async def list_versions(
        self,
        ctx: RequestContext,
        *,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        visibility = [ConfigVersion.space_id.is_(None)]
        if ctx.space_id is not None:
            visibility.append(ConfigVersion.space_id == ctx.space_id)
        async with self._db.session() as session:
            rows = (
                await session.scalars(
                    select(ConfigVersion)
                    .where(or_(*visibility))
                    .order_by(ConfigVersion.version.desc())
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        return [self._version_row(row) for row in rows]

    # -- writes -----------------------------------------------------------
    async def publish(
        self,
        ctx: RequestContext,
        section: str,
        value: dict[str, Any],
        *,
        note: str | None = None,
    ) -> int:
        return await self._apply(ctx, section=section, value=value, note=note)

    async def rollback(self, ctx: RequestContext, version: int) -> int:
        target = await self._load_version(ctx, version)
        if target.section == EXTERNAL_SECTION:
            raise ValidationFailed(
                "config_rollback_external",
                "外部版本快照不能作为回滚目标，请回滚到具体 section 的版本",
            )
        return await self._apply(
            ctx,
            section=target.section,
            value=_as_dict(target.after),
            note=f"rollback to version {version}",
            extra_detail={"rollback_of": version},
        )

    # -- internals --------------------------------------------------------
    async def _apply(
        self,
        ctx: RequestContext,
        *,
        section: str,
        value: dict[str, Any],
        note: str | None,
        extra_detail: dict[str, Any] | None = None,
    ) -> int:
        if ctx.space_id is None:
            raise ValidationFailed("space_required", "配置热更必须带 space_id")
        if not isinstance(value, dict):
            raise ValidationFailed("invalid_config", "配置值必须是 JSON object")
        if section in SECTION_SCHEMAS:
            # Validate the *effective* result (defaults + current override +
            # this patch), so a partial publish is not rejected for fields the
            # defaults already supply. Invalid input never reaches the DB nor
            # the hot registry: the API answers 422 config_schema_invalid with
            # the offending field path.
            effective_preview = deep_merge(
                _as_dict(self._registry.get(ctx.space_id, section)),
                value,
            )
            assert_section_valid(section, effective_preview)
        scope, space_id = SCOPE_SPACE, ctx.space_id
        async with self._db.session() as session:
            row = await session.scalar(
                select(ConfigEntry).where(
                    ConfigEntry.scope == scope,
                    ConfigEntry.space_id == space_id,
                    ConfigEntry.section == section,
                )
            )
            before = _as_dict(row.value) if row is not None else {}
            merged = deep_merge(before, value)
            if row is None:
                session.add(
                    ConfigEntry(
                        key=f"{scope}:{space_id}:{section}",
                        scope=scope,
                        space_id=space_id,
                        section=section,
                        value=merged,
                        version=1,
                        is_active=True,
                        updated_by=ctx.user_id,
                    )
                )
            else:
                row.value = merged
                row.version = int(row.version or 0) + 1
                row.is_active = True
                row.updated_by = ctx.user_id
            version_number = await self._add_version_row(
                session,
                section=section,
                scope=scope,
                space_id=space_id,
                before=before,
                after=merged,
                change_note=note,
                created_by=ctx.user_id,
            )
            await session.flush()

        with self._suppressed():
            registry_version = self._registry.set_override(space_id, section, merged)

        if self._audit is not None:
            detail = {
                "section": section,
                "scope": scope,
                "before": before,
                "after": merged,
                "config_version_row": version_number,
                "registry_version": registry_version,
                "note": note,
            }
            if extra_detail:
                detail.update(extra_detail)
            await self._audit.log(
                ctx,
                action="config.published",
                target_type="config_section",
                target_id=section,
                detail=detail,
            )
        return registry_version

    async def _load_version(self, ctx: RequestContext, version: int) -> ConfigVersion:
        async with self._db.session() as session:
            row = await session.scalar(
                select(ConfigVersion).where(ConfigVersion.version == version)
            )
        if row is None:
            raise NotFound("config_version_not_found", f"配置版本 {version} 不存在")
        if row.space_id is not None and row.space_id != ctx.space_id:
            raise Forbidden("config_version_forbidden", "该配置版本属于其他空间")
        return row

    async def _next_version_number(self, session: Any) -> int:
        current = await session.scalar(select(func.coalesce(func.max(ConfigVersion.version), 0)))
        return int(current or 0) + 1

    async def _add_version_row(
        self,
        session: Any,
        *,
        section: str,
        scope: str,
        space_id: Any,
        before: dict[str, Any],
        after: dict[str, Any],
        change_note: str | None,
        created_by: Any,
        attempts: int = 8,
    ) -> int:
        """插入一行 ``config_versions`` 并返回版本号，撞号时重算重试。

        ``uq_config_versions_version`` 是全表唯一约束，而版本号取自
        ``MAX(version) + 1``：请求线程里的 publish 与后台的外部快照写入者
        （``_write_external_snapshot``）可能同时算出同一个号。没有重试时，
        后台那一侧会把 ``IntegrityError`` 吞掉（只留一条报错日志）而**少记一行变更**，
        请求那一侧则可能把整笔业务事务带崩。用 SAVEPOINT 只回滚这次插入，
        然后重算版本号再试——业务事务的其它写入不受影响。
        """

        last_error: IntegrityError | None = None
        for _ in range(attempts):
            number = await self._next_version_number(session)
            try:
                async with session.begin_nested():
                    session.add(
                        ConfigVersion(
                            version=number,
                            section=section,
                            scope=scope,
                            space_id=space_id,
                            before=before,
                            after=after,
                            change_note=change_note,
                            created_by=created_by,
                        )
                    )
                    await session.flush()
                return number
            except IntegrityError as exc:  # 只可能是 version 撞号
                last_error = exc
        assert last_error is not None
        raise last_error

    def _on_version_change(self, version: int) -> None:
        if self._suppress_listener:
            return
        self._record_external_version(version)

    def _record_external_version(self, version: int) -> None:
        """Snapshot a change that this service did not originate.

        The listener is synchronous and the DB is async, so the write is queued
        on the running loop; if there is no loop (unit tests calling the registry
        directly) the change is only logged.
        """

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            logger.warning("配置版本 %s 变化未落库：无运行中的事件循环", version)
            return
        # 并发合流：已有写入任务在飞时只记一个「还脏」标记，由那个任务循环收尾。
        # 一次建空间/切空间会连续改十来个 section，若不合并，就是十来个写入任务
        # 同时对 config_versions 做 MAX(version)+1，撞号概率随并发线性上升。
        if self._external_pending is not None and not self._external_pending.done():
            self._external_dirty = True
            return
        task = loop.create_task(self._drain_external_snapshots(version))
        self._external_pending = task
        self._background.add(task)

        def _done(finished: asyncio.Task[Any]) -> None:
            self._background.discard(finished)
            if self._external_pending is finished:
                self._external_pending = None

        task.add_done_callback(_done)

    async def _drain_external_snapshots(self, version: int) -> None:
        """把这一串外部注册表变动写成快照行；期间再有变动就补一轮。"""

        while True:
            self._external_dirty = False
            await self._write_external_snapshot(version)
            if not self._external_dirty:
                return

    async def _write_external_snapshot(self, version: int) -> None:
        snapshot = self._registry.snapshot(None)
        try:
            async with self._db.session() as session:
                await self._add_version_row(
                    session,
                    section=EXTERNAL_SECTION,
                    scope=SCOPE_GLOBAL,
                    space_id=None,
                    before={},
                    after=snapshot,
                    change_note=f"external registry version {version}",
                    created_by=None,
                )
        except Exception:  # noqa: BLE001 - never break config reads
            logger.exception("外部配置版本快照写入失败: %s", version)

    @contextmanager
    def _suppressed(self) -> Iterator[None]:
        previous = self._suppress_listener
        self._suppress_listener = True
        try:
            yield
        finally:
            self._suppress_listener = previous

    @staticmethod
    def _version_row(row: ConfigVersion) -> dict[str, Any]:
        return {
            "version": int(row.version),
            "section": row.section,
            "scope": row.scope,
            "space_id": str(row.space_id) if row.space_id else None,
            "before": row.before,
            "after": row.after,
            "change_note": row.change_note,
            "created_by": str(row.created_by) if row.created_by else None,
            "created_at": _iso(row.created_at),
        }


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


__all__ = ["ConfigService", "EXTERNAL_SECTION", "SCOPE_GLOBAL", "SCOPE_SPACE"]