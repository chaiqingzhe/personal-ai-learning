"""无模型的规则摘要（阶段 5B）：纯字符串拼接，单测可断言。

按 ``academic_subject`` 分组、组内按 ``fact_type`` 取 Top N 条已确认事实，
不推断、不编造；没有候选断言时也返回一条“暂无已确认记忆”。
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence

from app.modules.memory.models import MemoryAssertion

#: ``fact_type`` 的中文标签与固定展示顺序。
FACT_TYPE_LABELS: tuple[tuple[str, str], ...] = (
    ("preference", "偏好"),
    ("goal", "目标"),
    ("difficulty", "困难"),
    ("constraint", "约束"),
    ("habit", "习惯"),
    ("style", "风格"),
    ("other", "其他"),
)
_LABEL_BY_TYPE = dict(FACT_TYPE_LABELS)

#: 未提供学科时的占位。
_UNSCOPED_LABEL = "未分学科"

__all__ = ["FACT_TYPE_LABELS", "render_rule_summary"]


def _top_by_fact_type(
    rows: Sequence[MemoryAssertion],
    *,
    top_n: int,
) -> list[tuple[str, list[str]]]:
    """组内按受控 ``fact_type`` 分组，各取前 ``top_n`` 条内容。"""

    buckets: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        fact_type = row.fact_type if row.fact_type in _LABEL_BY_TYPE else "other"
        bucket = buckets[fact_type]
        if len(bucket) < top_n:
            bucket.append(row.content.strip())
    return [
        (label, buckets[fact_type])
        for fact_type, label in FACT_TYPE_LABELS
        if buckets.get(fact_type)
    ]


def _section(label: str, rows: Sequence[MemoryAssertion], top_n: int) -> str:
    parts = [
        f"{fact_label}：{'、'.join(contents)}"
        for fact_label, contents in _top_by_fact_type(rows, top_n=top_n)
    ]
    if not parts:
        return f"{label}（{len(rows)} 条）。"
    return f"{label}（{len(rows)} 条）：{'；'.join(parts)}。"


def render_rule_summary(
    candidates: Iterable[MemoryAssertion],
    *,
    scope_type: str,
    academic_subject: str | None = None,
    top_n: int = 5,
) -> str:
    """生成规则摘要；结果只依赖输入断言集合与固定模板。"""

    rows = list(candidates)
    if not rows:
        if scope_type == "subject":
            subject = academic_subject or _UNSCOPED_LABEL
            return f"学科记忆（{subject}）：暂无已确认记忆。"
        return "账号级记忆：该账号暂无已确认记忆。"

    if scope_type == "subject":
        subject = academic_subject or _UNSCOPED_LABEL
        return "".join(
            [
                f"学科记忆（{subject}）：共 {len(rows)} 条已确认事实。",
                _section("该学科", rows, top_n),
            ]
        )

    grouped: dict[str, list[MemoryAssertion]] = defaultdict(list)
    for row in rows:
        grouped[row.academic_subject or _UNSCOPED_LABEL].append(row)

    lines = [f"账号级记忆：共 {len(rows)} 条已确认事实。"]
    for subject in sorted(grouped):
        lines.append(_section(f"学科：{subject}", grouped[subject], top_n))
    return "".join(lines)
