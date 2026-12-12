r"""把 knowledge_chunks.title 统一成所属文档名（修掉水印标题「网」等噪声）。

旧逻辑取第一个 heading 节点的文本当 chunk 标题，本地 PDF 的首行常是水印/页眉，
于是 79k 个 chunk 的 title 全是「网」「SHIJIE LISHI」这种串，既污染关键词检索
（标题路 LIKE），又让引用展示成无意义字符串。pipeline 已改为直接用文档名；
本脚本把存量行刷成同一口径（不改 content，不影响已有向量）。

用法（backend 目录下）::

    python -m scripts.normalize_chunk_titles --dry-run
    python -m scripts.normalize_chunk_titles
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import func, select, update

from app.kernel.config.settings import Settings
from app.modules.ingestion.models import KnowledgeChunk, SourceDocument
from app.modules.ingestion.worker import build_runtime

DEFAULT_SPACE_ID = UUID("b5d64f4c509747168bb3805227fadd7a")
REPORT = Path(r"D:\deep工作区\gap_fix\verify\chunk_title_normalization.json")


async def main(space_id: UUID, *, dry_run: bool, report_path: Path) -> int:
    settings = Settings()
    database, _config, _pipeline = build_runtime(settings)
    try:
        async with database.session() as session:
            mapping = {
                document_id: name
                for document_id, name in (
                    await session.execute(
                        select(SourceDocument.id, SourceDocument.name).where(
                            SourceDocument.space_id == space_id
                        )
                    )
                ).all()
            }
            rows = (
                await session.execute(
                    select(
                        KnowledgeChunk.title,
                        KnowledgeChunk.source_id,
                        func.count(),
                    )
                    .where(KnowledgeChunk.space_id == space_id)
                    .group_by(KnowledgeChunk.title, KnowledgeChunk.source_id)
                )
            ).all()
            stale = [
                (title, source_id, count)
                for title, source_id, count in rows
                if source_id in mapping and title != mapping[source_id]
            ]
            affected = sum(count for _title, _source_id, count in stale)
            print(
                f"chunks={sum(count for _t, _s, count in rows)} stale_title_groups={len(stale)} "
                f"stale_rows={affected} dry_run={dry_run}",
                flush=True,
            )
            if not dry_run:
                for document_id, name in mapping.items():
                    await session.execute(
                        update(KnowledgeChunk)
                        .where(
                            KnowledgeChunk.space_id == space_id,
                            KnowledgeChunk.source_id == document_id,
                            KnowledgeChunk.title != name,
                        )
                        .values(title=name)
                    )
                await session.commit()
        summary = {
            "space_id": str(space_id),
            "dry_run": dry_run,
            "documents": len(mapping),
            "stale_title_groups": len(stale),
            "stale_rows": affected,
            "sample_stale": [
                {"title": title, "document": mapping[source_id], "rows": count}
                for title, source_id, count in stale[:10]
            ],
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(summary, ensure_ascii=False), flush=True)
        return 0
    finally:
        await database.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--space", default=str(DEFAULT_SPACE_ID))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--report", default=str(REPORT))
    args = parser.parse_args()
    sys.exit(
        asyncio.run(
            main(UUID(args.space), dry_run=args.dry_run, report_path=Path(args.report))
        )
    )