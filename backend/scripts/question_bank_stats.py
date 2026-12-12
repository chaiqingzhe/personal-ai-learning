"""题库质量体检：按学段/学科/题型/年级/能力/许可统计，并给新手题做质检。

用法（在 ``backend/`` 下）::

    uv run python -m scripts.question_bank_stats                 # 打印 + 默认报表
    uv run python -m scripts.question_bank_stats --report var/qbank_stats.json

只读 ``dev.db``（或 ``--db`` 指定），不写任何业务表。输出指标：

* 总量 / 学段 / 学科 / 题型 / 年级 / 能力层级 / 质量等级 / 状态分布；
* 答案覆盖（choice 选项与答案标签是否一致、fill/simple_calc 是否空答案）；
* 题干过短（<10 字）与超长（>800 字）占比；
* 知识点链接密度（平均每题知识点数、无知识点题数）与能力链接覆盖；
* 来源许可分布（``source_ref.license``）与开源源占比；
* 图片资源覆盖（有图题 / 缺图占位题）。
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = BACKEND_ROOT / "dev.db"
DEFAULT_REPORT = BACKEND_ROOT / "var" / "question_bank_stats.json"

_CHOICE_LABELS_RE = re.compile(r"^[A-H]+$")


def _rows(conn: sqlite3.Connection, sql: str) -> list[tuple[Any, ...]]:
    return list(conn.execute(sql))


def _expand_labels(value: Any) -> list[str]:
    """答案归一成标签列表：``"AC"`` / ``["A","C"]`` / ``"A C"`` 都拆成单标签。"""

    raw = value if isinstance(value, list) else [value] if value else []
    labels: list[str] = []
    for item in raw:
        text = str(item).strip().upper()
        if not text:
            continue
        if _CHOICE_LABELS_RE.match(text) and len(text) > 1:
            labels.extend(list(text))
        else:
            labels.append(text)
    return labels


def collect(db_path: Path) -> dict[str, Any]:
    conn = sqlite3.connect(str(db_path), timeout=120)
    conn.row_factory = sqlite3.Row
    stats: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "database": str(db_path),
    }

    for name, sql in {
        "total": "select count(*) from questions",
        "by_stage": "select stage_tag, count(*) from questions group by 1 order by 2 desc",
        "by_subject": "select subject, count(*) from questions group by 1 order by 2 desc",
        "by_type": "select question_type, count(*) from questions group by 1 order by 2 desc",
        "by_grade": "select coalesce(grade,'(null)'), count(*) from questions group by 1 order by 2 desc",
        "by_ability": "select coalesce(ability_level,'(null)'), count(*) from questions group by 1 order by 2 desc",
        "by_quality": "select quality_grade, count(*) from questions group by 1 order by 1",
        "by_status": "select status, count(*) from questions group by 1 order by 2 desc",
        "by_license": (
            "select coalesce(json_extract(source_ref,'$.license'),'(none)'), count(*) "
            "from questions group by 1 order by 2 desc"
        ),
        "by_source_type": (
            "select coalesce(json_extract(source_ref,'$.source_type'),'(none)'), count(*) "
            "from questions group by 1 order by 2 desc"
        ),
    }.items():
        rows = _rows(conn, sql)
        stats[name] = dict(rows) if name != "total" else rows[0][0]

    total = stats["total"] or 1

    # ---- 答案/选项质检
    choice_rows = list(
        conn.execute(
            "select options, answer from questions where question_type='choice'"
        )
    )
    choice_total = len(choice_rows)
    choice_missing_options = 0
    choice_bad_answer = 0
    for options_raw, answer_raw in choice_rows:
        options = json.loads(options_raw) if options_raw else []
        try:
            value = (json.loads(answer_raw) or {}).get("value")
        except (json.JSONDecodeError, AttributeError):
            value = None
        labels = _expand_labels(value)
        if not options:
            choice_missing_options += 1
        keys = {
            str(option.get("key")).strip().upper()
            for option in options
            if isinstance(option, dict) and option.get("key")
        }
        if not labels or any(label not in keys for label in labels):
            choice_bad_answer += 1
    stats["choice"] = {
        "total": choice_total,
        "missing_options": choice_missing_options,
        "answer_not_matching_options": choice_bad_answer,
        "missing_options_ratio": round(choice_missing_options / choice_total, 4)
        if choice_total
        else 0.0,
        "bad_answer_ratio": round(choice_bad_answer / choice_total, 4)
        if choice_total
        else 0.0,
    }

    empty_answer = _rows(
        conn,
        "select count(*) from questions where json_extract(answer,'$.value') in ('', null)",
    )[0][0]
    stats["empty_answer"] = empty_answer
    stats["empty_answer_ratio"] = round(empty_answer / total, 4)

    # ---- 题干长度
    short_stem = _rows(
        conn, "select count(*) from questions where length(trim(stem)) < 10"
    )[0][0]
    long_stem = _rows(
        conn, "select count(*) from questions where length(stem) > 800"
    )[0][0]
    stats["stem"] = {
        "shorter_than_10": short_stem,
        "longer_than_800": long_stem,
        "short_ratio": round(short_stem / total, 4),
        "long_ratio": round(long_stem / total, 4),
    }

    # ---- 知识点 / 能力链接
    stats["knowledge"] = {
        "nodes": _rows(conn, "select count(*) from knowledge_nodes")[0][0],
        "node_links": _rows(conn, "select count(*) from knowledge_node_questions")[0][0],
        "questions_without_knowledge": _rows(
            conn, "select count(*) from questions where knowledge_point_ids in ('[]','null','')"
        )[0][0],
        "capability_links": _rows(
            conn, "select count(*) from question_capability_links"
        )[0][0],
    }
    stats["knowledge"]["avg_knowledge_per_question"] = round(
        stats["knowledge"]["node_links"] / total, 2
    )

    # ---- 图片资源
    stats["assets"] = {
        "bound_images": _rows(
            conn, "select count(*) from question_assets where status='bound'"
        )[0][0],
        "bound_questions": _rows(
            conn,
            "select count(distinct question_id) from question_assets where status='bound'",
        )[0][0],
        "missing_placeholder": _rows(
            conn, "select count(*) from question_assets where status='missing'"
        )[0][0],
        "missing_questions": _rows(
            conn,
            "select count(distinct question_id) from question_assets where status='missing'",
        )[0][0],
    }

    # ---- 开源源占比
    stats["open_bank"] = {
        "questions": _rows(
            conn,
            "select count(*) from questions where source_ref like '%open_bank%'",
        )[0][0],
    }
    stats["open_bank"]["ratio"] = round(stats["open_bank"]["questions"] / total, 4)

    conn.close()
    return stats


def render_markdown(stats: dict[str, Any]) -> str:
    lines: list[str] = [
        "# 题库质量体检报告",
        "",
        f"生成时间：{stats['generated_at']}",
        f"数据库：`{stats['database']}`",
        "",
        "## 总量与分布",
        "",
        f"- 题目总数：**{stats['total']:,}**",
        "",
        "| 学段 | 题量 |",
        "| --- | --- |",
    ]
    for stage, count in stats["by_stage"].items():
        lines.append(f"| {stage} | {count:,} |")
    lines += ["", "| 学科 | 题量 |", "| --- | --- |"]
    for subject, count in stats["by_subject"].items():
        lines.append(f"| {subject} | {count:,} |")
    lines += ["", "| 题型 | 题量 |", "| --- | --- |"]
    for qtype, count in stats["by_type"].items():
        lines.append(f"| {qtype} | {count:,} |")
    lines += ["", "| 年级 | 题量 |", "| --- | --- |"]
    for grade, count in list(stats["by_grade"].items())[:12]:
        lines.append(f"| {grade} | {count:,} |")
    lines += ["", "| 能力层级 | 题量 |", "| --- | --- |"]
    for ability, count in stats["by_ability"].items():
        lines.append(f"| {ability} | {count:,} |")
    lines += ["", "| 质量等级 | 题量 |", "| --- | --- |"]
    for grade, count in stats["by_quality"].items():
        lines.append(f"| {grade} | {count:,} |")
    lines += ["", "| 状态 | 题量 |", "| --- | --- |"]
    for status, count in stats["by_status"].items():
        lines.append(f"| {status} | {count:,} |")

    choice = stats["choice"]
    stem = stats["stem"]
    knowledge = stats["knowledge"]
    assets = stats["assets"]
    lines += [
        "",
        "## 质检指标",
        "",
        "| 指标 | 数值 | 说明 |",
        "| --- | --- | --- |",
        f"| 选择题总数 | {choice['total']:,} | 含单选/多选 |",
        f"| 选择题缺选项 | {choice['missing_options']:,}（{choice['missing_options_ratio']:.1%}） | 题干里内嵌选项的旧题源 |",
        f"| 选择题答案与选项不匹配 | {choice['answer_not_matching_options']:,}（{choice['bad_answer_ratio']:.1%}） | 答案标签不在选项 key 里 |",
        f"| 空答案题 | {stats['empty_answer']:,}（{stats['empty_answer_ratio']:.1%}） | `answer.value` 为空 |",
        f"| 题干过短（<10 字） | {stem['shorter_than_10']:,}（{stem['short_ratio']:.1%}） | 可能缺上下文 |",
        f"| 题干超长（>800 字） | {stem['longer_than_800']:,}（{stem['long_ratio']:.1%}） | 阅读题/材料题正常现象 |",
        f"| 无知识点题 | {knowledge['questions_without_knowledge']:,} | 应为 0 |",
        f"| 平均每题知识点 | {knowledge['avg_knowledge_per_question']} | 题目↔知识点链接 {knowledge['node_links']:,} / 节点 {knowledge['nodes']:,} |",
        f"| 能力链接覆盖 | {knowledge['capability_links']:,} | 应等于题目总数 |",
        f"| 有图题 | {assets['bound_questions']:,}（图 {assets['bound_images']:,} 张） | 已绑定可渲染 |",
        f"| 缺图占位题 | {assets['missing_questions']:,} | 只有 needs_asset 标记 |",
        f"| 开源题库题占比 | {stats['open_bank']['questions']:,}（{stats['open_bank']['ratio']:.1%}） | `source_ref.source_type=open_bank` |",
        "",
        "## 许可分布（逐题 `source_ref.license`）",
        "",
        "| 许可 | 题量 |",
        "| --- | --- |",
    ]
    for license_name, count in stats["by_license"].items():
        lines.append(f"| {license_name} | {count:,} |")
    lines += ["", "## 来源类型", "", "| source_type | 题量 |", "| --- | --- |"]
    for source_type, count in stats["by_source_type"].items():
        lines.append(f"| {source_type} | {count:,} |")
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--report", default=str(DEFAULT_REPORT))
    parser.add_argument("--markdown", default=None, help="同时写一份 Markdown 报告")
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在: {db_path}")
        return 2
    stats = collect(db_path)
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(stats, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    if args.markdown:
        markdown_path = Path(args.markdown)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(render_markdown(stats), encoding="utf-8")
    print(f"total={stats['total']} by_stage={stats['by_stage']}")
    print(f"report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
