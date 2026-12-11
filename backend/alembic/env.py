"""Alembic environment: async engine, metadata from the kernel Base."""

from __future__ import annotations

import asyncio
import logging
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from app.kernel.db.base import Base

logger = logging.getLogger("alembic.env")

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Importing the registry imports every ``module.py`` (and therefore its models)
# so autogenerate sees all tables registered on Base.metadata.
try:
    from app.kernel.registry import ModuleRegistry

    ModuleRegistry(strict=False)
except Exception:  # noqa: BLE001 - migrations must still run for a broken module
    logger.warning("加载业务模块元数据失败", exc_info=True)

target_metadata = Base.metadata


def _database_url() -> str:
    """Read the URL from env first, then alembic.ini."""

    return (
        os.environ.get("APP_DATABASE_URL")
        or os.environ.get("ALEMBIC_DATABASE_URL")
        or config.get_main_option("sqlalchemy.url")
        or "sqlite+aiosqlite:///./dev.db"
    )


def _escape_percent(url: str) -> str:
    return url.replace("%", "%%")


#: Index prefixes owned by PostgreSQL-only migrations (see
#: ``migrations/sql/006_indexes.sql``). They exist in the database but not in
#: ``Base.metadata``, so autogenerate must ignore them instead of proposing a
#: ``drop_index`` on every revision.
PG_ONLY_INDEX_PREFIXES = ("ix_pg_",)

#: PostgreSQL-only columns created by dialect-guarded revisions (``003`` adds
#: ``knowledge_chunks.embedding_vec halfvec(1024)``). They exist in the
#: database but not in ``Base.metadata``, so autogenerate must ignore them
#: instead of proposing ``drop_column`` on every revision.
PG_ONLY_COLUMNS: frozenset[tuple[str, str]] = frozenset(
    {
        ("knowledge_chunks", "embedding_vec"),
        ("memory_assertion", "embedding_vec"),
    }
)


def include_object(
    object_: object,
    name: str | None,
    type_: str,
    reflected: bool,
    compare_to: object,
) -> bool:
    """Filter dialect-specific objects out of autogenerate comparisons."""

    if type_ == "index" and name and name.startswith(PG_ONLY_INDEX_PREFIXES):
        return False
    if type_ == "column" and name:
        table = getattr(object_, "table", None)
        table_name = getattr(table, "name", None)
        if (table_name, name) in PG_ONLY_COLUMNS:
            return False
    return True


def run_migrations_offline() -> None:
    """Emit SQL without opening a DB connection."""

    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    configuration = config.get_section(config.config_ini_section, {})
    configuration["sqlalchemy.url"] = _escape_percent(_database_url())
    connectable = async_engine_from_config(
        configuration,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()