"""把旧 ``user_memory_facts`` 回填到 ``memory_assertion`` + ``memory_evidence``。

阶段 2 之前创建的历史事实只有旧表行，没有治理表镜像；``memory_evidence`` 更是
在本次回填前没有任何写入路径（MR-3 / MR-6 因此是 ``degraded``）。本脚本对
**尚无镜像**（``memory_assertion.legacy_fact_id`` 无对应行）的事实补建：

* ``memory_assertion``：字段映射与 ``service.create_fact`` 共用
  :func:`app.modules.memory.service.build_legacy_assertion`，两条路径得到同一
  ``subject_key`` / ``content_hash`` 口径；
* ``memory_evidence``：按 ``source_event_ids`` 逐个写
  ``source_kind='attempt_event'`` / ``evidence_role='supports'`` / ``status='valid'``，
  ``(assertion_id, event_id)`` 已有则跳过。

两遍扫描：

1. 无镜像的 fact → 建镜像 + 证据（``inserted`` / ``evidence_inserted``）；
2. 已有镜像的 fact（含阶段 2 第二批之前 service 写过镜像但没写证据的历史行）→
   只补缺失证据（``evidence_backfilled``）。

幂等：重复运行不会产生重复行；已有镜像的事实计为 ``skipped``。``--dry-run``
只统计不写库。归档/删除路径不受本脚本影响（不删证据）。

Usage (from ``backend/``)::

    uv run python -m scripts.backfill_memory_assertions --dry-run
    uv run python -m scripts.backfill_memory_assertions
    uv run python -m scripts.backfill_memory_assertions --database-url sqlite+aiosqlite:///./dev.db
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass, field
from typing import Iterable
from uuid import UUID

from sqlalchemy import select

from app.kernel.config.settings import Settings
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.modules.memory.models import MemoryAssertion, MemoryEvidence, UserMemoryFact
from app.modules.memory.repository import MemoryRepository
from app.modules.memory.service import build_legacy_assertion

REQUEST_ID = "memory-backfill"


@dataclass(slots=True)
class BackfillStats:
    """回填计数；证据行数按来源路径分开统计（都不是事实数）。"""

    scanned: int = 0
    inserted: int = 0
    skipped: int = 0
    failed: int = 0
    evidence_inserted: int = 0
    evidence_backfilled: int = 0
    failures: list[tuple[str, str]] = field(default_factory=list)


def _parse_event_ids(values: Iterable[object]) -> list[UUID]:
    """与仓储同口径解析 ``source_event_ids``（去重 + 保序 + 剔除非法值）。"""

    parsed: list[UUID] = []
    seen: set[UUID] = set()
    for raw in values:
        try:
            value = raw if isinstance(raw, UUID) else UUID(str(raw))
        except (ValueError, TypeError, AttributeError):
            continue
        if value in seen:
            continue
        seen.add(value)
        parsed.append(value)
    return parsed


async def backfill(db: Database, *, dry_run: bool) -> BackfillStats:
    """两遍扫描：先补缺镜像者，再给已有镜像补缺失证据。"""

    stats = BackfillStats()
    async with db.session() as session:
        facts = list(
            (
                await session.execute(
                    select(UserMemoryFact).order_by(
                        UserMemoryFact.created_at.asc(),
                        UserMemoryFact.id.asc(),
                    )
                )
            )
            .scalars()
            .all()
        )

    failed_ids: set[UUID] = set()

    # 第一遍：无镜像 → 建镜像 + 逐 event 证据。
    for fact in facts:
        stats.scanned += 1
        event_ids = _parse_event_ids(fact.source_event_ids or ())
        try:
            async with db.session() as session:
                existing = (
                    await session.execute(
                        select(MemoryAssertion.id).where(
                            MemoryAssertion.legacy_fact_id == fact.id
                        )
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    stats.skipped += 1
                    continue
                if dry_run:
                    stats.inserted += 1
                    stats.evidence_inserted += len(event_ids)
                    continue

                ctx = RequestContext(
                    user_id=fact.user_id,
                    space_id=fact.space_id,
                    role="system",
                    request_id=REQUEST_ID,
                    trace_id=REQUEST_ID,
                )
                repo = MemoryRepository(session, ctx)
                assertion = build_legacy_assertion(fact)
                await repo.add_assertion(assertion)
                evidence = await repo.ensure_event_evidence(
                    assertion.id, event_ids
                )
                stats.inserted += 1
                stats.evidence_inserted += len(evidence)
        except Exception as exc:  # noqa: BLE001 - 逐条失败不阻断其余事实
            failed_ids.add(fact.id)
            _record_failure(stats, fact.id, exc)

    # 第二遍：已有镜像（含旧 service 只写镜像、未写证据的行）→ 补缺失证据。
    for fact in facts:
        if fact.id in failed_ids:
            continue
        event_ids = _parse_event_ids(fact.source_event_ids or ())
        try:
            async with db.session() as session:
                assertion_id = (
                    await session.execute(
                        select(MemoryAssertion.id).where(
                            MemoryAssertion.legacy_fact_id == fact.id
                        )
                    )
                ).scalar_one_or_none()
                if assertion_id is None:
                    # 第一遍 dry-run 或失败：没有可补证据的镜像。
                    continue
                if dry_run:
                    existing_ids = set(
                        (
                            await session.execute(
                                select(MemoryEvidence.event_id).where(
                                    MemoryEvidence.assertion_id == assertion_id
                                )
                            )
                        )
                        .scalars()
                        .all()
                    )
                    stats.evidence_backfilled += sum(
                        1 for item in event_ids if item not in existing_ids
                    )
                    continue

                ctx = RequestContext(
                    user_id=fact.user_id,
                    space_id=fact.space_id,
                    role="system",
                    request_id=REQUEST_ID,
                    trace_id=REQUEST_ID,
                )
                repo = MemoryRepository(session, ctx)
                created = await repo.ensure_event_evidence(
                    assertion_id, event_ids
                )
                stats.evidence_backfilled += len(created)
        except Exception as exc:  # noqa: BLE001
            _record_failure(stats, fact.id, exc)
    return stats


def _record_failure(
    stats: BackfillStats, fact_id: UUID, exc: Exception
) -> None:
    reason = f"{type(exc).__name__}: {exc}"
    stats.failed += 1
    stats.failures.append((str(fact_id), reason))
    print(f"FAILED fact={fact_id}: {reason}", file=sys.stderr, flush=True)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="scripts.backfill_memory_assertions",
        description="回填 user_memory_facts 到 memory_assertion + memory_evidence（幂等）",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="覆盖 APP_DATABASE_URL；默认用 Settings()",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    return parser


async def _main(args: argparse.Namespace) -> int:
    url = args.database_url or Settings().database_url
    db = Database(url)
    try:
        stats = await backfill(db, dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001 - 建表/连接失败给出可执行提示
        print(
            f"回填无法开始（数据库不可读或缺少 memory_* / user_memory_facts 表）：{exc}",
            file=sys.stderr,
        )
        return 2
    finally:
        await db.dispose()

    print(
        f"scanned={stats.scanned} inserted={stats.inserted} "
        f"skipped={stats.skipped} failed={stats.failed} "
        f"evidence_inserted={stats.evidence_inserted} "
        f"evidence_backfilled={stats.evidence_backfilled} dry_run={args.dry_run}"
    )
    return 1 if stats.failed else 0


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(list(argv) if argv is not None else None)
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
