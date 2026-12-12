"""题目缺图补齐：给「题干/选项指图但没有图片行」的题目插入缺图占位行。

历史题库来自 qbank JSON，只有少数题目标了 ``needs_asset``；大量数学/物理题
题干写着「如图」「下图」「图中」，但既没有图片行也没有占位行，练习页会把
一道需要看图的题当成纯文字题展示。

这里的口径（与前端 ``QuestionAssets.tsx`` 的占位渲染对齐）：

* 只扫描 ``published`` 且**当前没有任何 asset 行**的题目，避免覆盖真实图片；
* 指图说法来自 :func:`app.modules.questions.assets.figure_references`
  （``如图``/``下图``/``图中``/``图 N`` 等明确说法，``图片``不算）；
* 命中的题目插入 ``status='missing'`` / ``role='needs_asset'`` 的
  :class:`~app.modules.questions.models.QuestionAsset`，``source_ref``
  记下命中的词，便于人工复核与后续替换成 ``bound``。

幂等：插入后题目就有 asset 行了，重复执行不会重复插入。
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from uuid import UUID

from sqlalchemy import exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.questions.assets import FIGURE_REFERENCE_REASON, figure_references
from app.modules.questions.models import Question, QuestionAsset


@dataclass(frozen=True)
class FigureGapResult:
    """``mark_missing_figure_assets`` 的统计结果（也用于干跑预览）。"""

    scanned: int
    matched: int
    created: int
    by_subject: dict[str, int] = field(default_factory=dict)
    samples: list[dict] = field(default_factory=list)


def _options_text(options: object) -> str:
    if not options:
        return ""
    if isinstance(options, str):
        return options
    try:
        return json.dumps(options, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(options)


async def mark_missing_figure_assets(
    session: AsyncSession,
    *,
    space_id: UUID,
    limit: int | None = None,
    dry_run: bool = False,
) -> FigureGapResult:
    """扫描并（除非 ``dry_run``）插入缺图占位行；不 commit，由调用方决定。"""

    stmt = (
        select(Question.id, Question.subject, Question.stem, Question.options)
        .where(
            # 公共题库行的 space_id 为 NULL，但资产行本身属于某个空间；两种都要扫。
            or_(Question.space_id == space_id, Question.space_id.is_(None)),
            Question.status == "published",
            ~exists().where(QuestionAsset.question_id == Question.id),
        )
        .order_by(Question.id)
    )
    rows = (await session.execute(stmt)).all()

    matched: list[tuple[UUID, str, list[str]]] = []
    for question_id, subject, stem, options in rows:
        hits = figure_references(stem) + figure_references(_options_text(options))
        if not hits:
            continue
        deduped: list[str] = []
        for hit in hits:
            if hit not in deduped:
                deduped.append(hit)
        matched.append((question_id, subject or "unknown", deduped))
    if limit is not None:
        matched = matched[:limit]

    by_subject: Counter[str] = Counter(item[1] for item in matched)
    created = 0
    if not dry_run:
        for question_id, _subject, hits in matched:
            session.add(
                QuestionAsset(
                    question_id=question_id,
                    asset_kind="image",
                    status="missing",
                    role="needs_asset",
                    source_ref={"reason": FIGURE_REFERENCE_REASON, "matched": hits},
                )
            )
            created += 1
    samples = [
        {"question_id": str(question_id), "subject": subject, "matched": hits}
        for question_id, subject, hits in matched[:20]
    ]
    return FigureGapResult(
        scanned=len(rows),
        matched=len(matched),
        created=created,
        by_subject=dict(by_subject.most_common()),
        samples=samples,
    )