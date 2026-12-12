r"""把「题干/选项明确提到配图、但库里没有任何图片行」的题目补一条缺图占位行。

背景：题库来源 JSON 里只有少数题目标了 ``needs_asset``，但实际有 4,000+ 道题的
题干写着「如图 / 下图 / 图中」，库里既没有图片行也没有占位行，练习页会直接
展示一道「嘴上说看图、实际无图」的题。

口径与落库细节见 :mod:`app.modules.questions.asset_gap`：只认明确指图说法
（``图片``不算），只处理当前没有任何 asset 行的 ``published`` 题目，插入
``status='missing'`` / ``role='needs_asset'`` 占位行，``source_ref.reason``
为 ``stem_mentions_figure``，并记下命中的词。幂等，可反复跑。

用法（backend 目录下）::

    python -m scripts.mark_missing_figure_assets --dry-run
    python -m scripts.mark_missing_figure_assets --limit 50 --dry-run
    python -m scripts.mark_missing_figure_assets
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from uuid import UUID

from app.kernel.config.settings import Settings
from app.modules.ingestion.worker import build_runtime
from app.modules.questions.asset_gap import mark_missing_figure_assets

DEFAULT_SPACE_ID = UUID("b5d64f4c509747168bb3805227fadd7a")
REPORT = Path(r"D:\deep工作区\gap_fix\verify\figure_gap_marking.json")


async def main(space_id: UUID, *, dry_run: bool, limit: int | None, report_path: Path) -> int:
    settings = Settings()
    database, _config, _pipeline = build_runtime(settings)
    try:
        async with database.session() as session:
            result = await mark_missing_figure_assets(
                session, space_id=space_id, limit=limit, dry_run=dry_run
            )
            if not dry_run and result.created:
                await session.commit()
        summary = {
            "space_id": str(space_id),
            "dry_run": dry_run,
            "scanned": result.scanned,
            "matched": result.matched,
            "created": result.created,
            "by_subject": result.by_subject,
            "samples": result.samples,
        }
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(
            json.dumps({key: value for key, value in summary.items() if key != "samples"}, ensure_ascii=False),
            flush=True,
        )
        return 0
    finally:
        await database.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--space", default=str(DEFAULT_SPACE_ID))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--report", default=str(REPORT))
    args = parser.parse_args()
    sys.exit(
        asyncio.run(
            main(
                UUID(args.space),
                dry_run=args.dry_run,
                limit=args.limit,
                report_path=Path(args.report),
            )
        )
    )