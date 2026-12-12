"""存量题库规范化标签回填（019 迁移配套脚本）。

做四件事，全部幂等、可重复执行：

1. 给 ``questions`` 的 8 个标签列（grade / semester / edition / domain /
   chapter / unit / subject_family / ability_level）做规范化回填；
2. 给还没有知识点映射的题补知识点：先用来源知识点名 / 章节名 / 题干匹配
   现有图谱节点，匹配不到就生成「粗粒度知识点」节点（如「医学（medical_护理学）」
   →「内科学」），保证**每题至少一个知识点**；
3. 把「题目 → 知识点」写进 ``knowledge_node_questions``，并把节点 id 写回
   ``questions.knowledge_point_ids``（与既有映射同构）；
4. 按 Bloom 层级写 ``question_capability_links``（能力图第一版口径）。

规则集中在 ``app.modules.questions.tagging``，与导入链路共用同一套函数；本
脚本只负责「读库 → 算标签 → 批量写库 → 出报表」。

用法（在 ``backend/`` 下）::

    uv run python -m scripts.backfill_question_tags --dry-run     # 只统计不写库
    uv run python -m scripts.backfill_question_tags               # 全量回填
    uv run python -m scripts.backfill_question_tags --limit 5000  # 小批量试跑

报表写到 ``--report``（默认 ``var/backfill_question_tags.json``）。

注意：这是**运维脚本**，直接用 sqlite3 批量读写 ``dev.db``（201k 题、1.5GB，
ORM 逐行写会慢一个数量级）。产品运行时的导入链路走 ORM（见
``SqlQuestionService._create_in_session``），两边使用同一套 tagging 规则。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import uuid
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Sequence

from app.modules.questions.tagging import (
    GENERIC_LABELS,
    KnowledgeIndex,
    KnowledgeNodeRef,
    build_question_tags,
    clean_coarse_label,
    normalize_label,
    split_labels,
    subject_display_name,
)

DEFAULT_DB = Path("./dev.db")
DEFAULT_REPORT = Path("var/backfill_question_tags.json")

#: Bloom 六层的稳定 code（写 ``capability_dimensions``）。
ABILITY_CODES: Mapping[str, str] = {
    "识记": "bloom.remember",
    "理解": "bloom.understand",
    "应用": "bloom.apply",
    "分析": "bloom.analyze",
    "评价": "bloom.evaluate",
    "创造": "bloom.create",
}

#: 自动生成的知识点节点的 graph_version（与人工整理图谱区分开）。
AUTO_GRAPH_VERSION = "auto-tagging-2026.12"
#: 自动节点 license 说明：只有标题级标签，不含教材正文。
AUTO_LICENSE = "内部规则生成的题目知识点标签，不含教材正文；仅内用，不外发/不商用"
#: 自动链接的 review_status：机器生成，待人工抽检。
AUTO_REVIEW_STATUS = "pending"
#: 粗粒度节点名最大长度（与 knowledge_nodes.name 的 String(200) 对齐）。
MAX_NODE_NAME = 200
#: 自动节点的来源标记（写进 knowledge_nodes.source_ref）。
AUTO_SOURCE_PREFIX = "auto-tagging"
#: 自动链接的来源标记（写进 knowledge_node_questions.source_ref）。
AUTO_LINK_SOURCE = '{"source": "auto-tagging", "version": "2026.12"}'

_GENERIC_NORMALIZED = frozenset(normalize_label(item) for item in GENERIC_LABELS)


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _uuid32() -> str:
    return uuid.uuid4().hex


def _slug(text: str, max_length: int = 32) -> str:
    """ASCII slug；含非 ASCII 字符时追加短哈希，保证 code 唯一且稳定。"""

    ascii_slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")
    has_non_ascii = any(ord(char) > 127 for char in text)
    if has_non_ascii or not ascii_slug:
        digest = hashlib.md5(text.encode("utf-8")).hexdigest()[:8]
        return f"{(ascii_slug or 'h')[:max_length]}_{digest}"
    return ascii_slug[:max_length]


@dataclass
class NodeSpec:
    """待创建的粗粒度知识点节点。"""

    stage_tag: str
    subject: str
    name: str
    code: str
    parent_key: str | None  # 父节点的 key（"auto:..." 或已存在的 node id）


@dataclass
class QuestionPlan:
    """一道题的回填计划。"""

    question_id: str
    stage_tag: str
    subject: str
    tags: dict[str, Any]
    ability_level: str
    #: 现有映射保留时为空；否则是节点 key 列表（"auto:..." 或节点 id）。
    node_keys: list[str] = field(default_factory=list)
    tier: str = "existing"


def _subject_root_name(stage_tag: str, subject: str) -> str:
    """学科根节点显示名：优先细粒度中文名（如「数据结构」），否则学科大类。"""

    return subject_display_name(subject)[:MAX_NODE_NAME]


def _auto_root_spec(stage_tag: str, subject: str) -> NodeSpec:
    return NodeSpec(
        stage_tag=stage_tag,
        subject=subject,
        name=_subject_root_name(stage_tag, subject),
        code=f"auto_{_slug(stage_tag)}_{_slug(subject)}",
        parent_key=None,
    )


def _auto_child_spec(
    stage_tag: str,
    subject: str,
    label: str,
    parent_key: str,
) -> NodeSpec:
    digest = hashlib.md5(
        f"{stage_tag}|{subject}|{normalize_label(label)}".encode("utf-8")
    ).hexdigest()[:8]
    return NodeSpec(
        stage_tag=stage_tag,
        subject=subject,
        name=label[:MAX_NODE_NAME],
        code=f"auto_{_slug(stage_tag)}_{_slug(subject)}_{digest}",
        parent_key=parent_key,
    )


def _load_nodes(conn: sqlite3.Connection) -> list[KnowledgeNodeRef]:
    rows = conn.execute(
        "select id, code, name, stage_tag, subject, parent_id from knowledge_nodes"
    ).fetchall()
    return [
        KnowledgeNodeRef(
            id=row[0],
            code=row[1],
            name=row[2] or "",
            stage_tag=row[3] or "",
            subject=row[4] or "",
            parent_id=row[5],
        )
        for row in rows
    ]


def _ensure_capability_dimensions(
    conn: sqlite3.Connection, *, dry_run: bool
) -> dict[str, str]:
    """确保 Bloom 六层能力维度存在；返回 ``{能力层级: capability_id}``。"""

    existing = {
        row[0]: row[1]
        for row in conn.execute(
            "select code, id from capability_dimensions"
        ).fetchall()
    }
    result: dict[str, str] = {}
    to_insert: list[tuple[str, str, str, int]] = []
    for ordinal, level in enumerate(("识记", "理解", "应用", "分析", "评价", "创造"), start=1):
        code = ABILITY_CODES[level]
        if code in existing:
            result[level] = existing[code]
            continue
        capability_id = _uuid32()
        result[level] = capability_id
        to_insert.append((capability_id, code, level, ordinal))
    if to_insert and not dry_run:
        conn.executemany(
            "insert into capability_dimensions "
            "(id, code, name, layer, parent_id, description, ordinal, "
            " created_at, updated_at, schema_version) "
            "values (?, ?, ?, 'generic_cognitive', null, ?, ?, ?, ?, 1)",
            [
                (
                    capability_id,
                    code,
                    level,
                    f"Bloom 能力层级：{level}（{_bloom_description(level)}）",
                    ordinal,
                    _now(),
                    _now(),
                )
                for capability_id, code, level, ordinal in to_insert
            ],
        )
    return result


def _bloom_description(level: str) -> str:
    return {
        "识记": "能回忆事实、术语与基本概念",
        "理解": "能解释、举例、比较，把握概念含义",
        "应用": "能在新情境中运用规则、方法或公式",
        "分析": "能拆解结构、辨别要素关系与因果",
        "评价": "能依据标准判断、论证与批判",
        "创造": "能综合要素形成新方案、模型或作品",
    }[level]


def _resolve_question(
    *,
    stage_tag: str,
    subject: str,
    stem: str,
    options: Any,
    source_ref: Mapping[str, Any],
    index: KnowledgeIndex,
    tags: dict[str, Any],
) -> tuple[list[str], str]:
    """返回 ``(节点 key 列表, 匹配层级)``；key 可以是节点 id 或 ``auto:...`` 描述。

    层级（从准到粗）：kp_name → chapter → unit → stem → textbook → coarse →
    subject。最后一档保证每题至少一个知识点节点。
    """

    kp_labels = split_labels(source_ref.get("knowledge_points"))
    chapter = source_ref.get("chapter")
    unit = source_ref.get("unit")
    domain = source_ref.get("domain")

    matched = index.match_labels(kp_labels, stage_tag=stage_tag, subject=subject)
    if matched:
        return [node.id for node in matched], "kp_name"
    for tier, label in (("chapter", chapter), ("unit", unit)):
        if not label:
            continue
        matched = index.match_labels([label], stage_tag=stage_tag, subject=subject)
        if matched:
            return [node.id for node in matched], tier

    text = stem
    if isinstance(options, (list, dict)):
        text = f"{stem} {json.dumps(options, ensure_ascii=False)}"
    matched = index.match_text(text, stage_tag=stage_tag, subject=subject)
    if matched:
        return [node.id for node in matched], "stem"

    root = index.textbook_root(
        stage_tag=stage_tag,
        subject=subject,
        grade=tags["grade"],
        semester=tags["semester"],
    )
    if root is not None:
        return [root.id], "textbook"

    coarse = clean_coarse_label(chapter, unit, domain)
    if coarse and normalize_label(coarse) not in _GENERIC_NORMALIZED:
        return [f"auto-child:{stage_tag}|{subject}|{coarse}"], "coarse"
    return [f"auto-root:{stage_tag}|{subject}"], "subject"


def _build_auto_nodes(
    conn: sqlite3.Connection,
    specs: Mapping[str, NodeSpec],
    *,
    dry_run: bool,
) -> dict[str, str]:
    """创建缺失的自动节点；返回 ``{spec key: node id}``。"""

    existing = {
        row[0]: row[1]
        for row in conn.execute(
            "select code, id from knowledge_nodes where graph_version = ?",
            (AUTO_GRAPH_VERSION,),
        ).fetchall()
    }
    resolved: dict[str, str] = {}
    # 不同 key 可能落到同一个 code（同一标签的不同写法归一后相同），按 code 去重，
    # 否则会撞 knowledge_nodes 的 (stage_tag, code, graph_version) 唯一索引。
    planned: dict[str, tuple[str, NodeSpec]] = {}
    for key, spec in specs.items():
        node_id = existing.get(spec.code)
        if node_id is None and spec.code in planned:
            node_id = planned[spec.code][0]
        if node_id is None:
            node_id = _uuid32()
            planned[spec.code] = (node_id, spec)
        resolved[key] = node_id
    to_insert = list(planned.values())

    if to_insert and not dry_run:
        # 父节点先建：auto-root 没有 parent，auto-child 的 parent 是 auto-root。
        ordered = sorted(
            to_insert, key=lambda pair: 0 if pair[1].parent_key is None else 1
        )
        rows: list[tuple[Any, ...]] = []
        for node_id, spec in ordered:
            parent_id: str | None = None
            if spec.parent_key is not None:
                parent_id = resolved.get(spec.parent_key)
            rows.append(
                (
                    node_id,
                    spec.stage_tag,
                    spec.subject,
                    spec.code,
                    spec.name,
                    parent_id,
                    f"{AUTO_SOURCE_PREFIX}:{spec.subject}",
                    AUTO_LICENSE,
                    AUTO_GRAPH_VERSION,
                    0,
                    "{}",
                    _now(),
                    _now(),
                    1,
                    "public",
                )
            )
        conn.executemany(
            "insert into knowledge_nodes "
            "(id, stage_tag, subject, code, name, parent_id, source_ref, license_ref, "
            " graph_version, ordinal, metadata, created_at, updated_at, schema_version, scope) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
    return resolved


def _sync_auto_root_names(conn: sqlite3.Connection) -> int:
    """把已有自动根节点的显示名同步成最新规则（只改名，不重建节点/链接）。"""

    rows = conn.execute(
        "select id, subject, name from knowledge_nodes "
        "where graph_version = ? and parent_id is null",
        (AUTO_GRAPH_VERSION,),
    ).fetchall()
    updates = [
        (subject_display_name(subject)[:MAX_NODE_NAME], node_id)
        for node_id, subject, name in rows
        if name != subject_display_name(subject)[:MAX_NODE_NAME]
    ]
    if updates:
        conn.executemany("update knowledge_nodes set name=? where id=?", updates)
    return len(updates)


def _load_distinct(conn: sqlite3.Connection, sql: str) -> set[str]:
    return {row[0] for row in conn.execute(sql).fetchall()}


def run(
    *,
    db_path: Path,
    report_path: Path,
    limit: int | None,
    dry_run: bool,
) -> int:
    started = time.time()
    conn = sqlite3.connect(str(db_path))
    conn.execute("pragma journal_mode=wal")
    conn.execute("pragma synchronous=normal")
    conn.execute("pragma temp_store=memory")

    nodes = _load_nodes(conn)
    index = KnowledgeIndex(nodes)
    print(
        f"节点索引：{len(nodes)} 个知识点节点，{len(index.groups())} 个学段-学科分组"
    )

    capability_ids = _ensure_capability_dimensions(conn, dry_run=dry_run)
    existing_links = _load_distinct(
        conn, "select distinct question_id from knowledge_node_questions"
    )
    existing_cap_links = _load_distinct(
        conn, "select distinct question_id from question_capability_links"
    )
    print(
        f"能力维度 {len(capability_ids)} 个；已有知识点链接题 {len(existing_links)}；"
        f"已有能力链接题 {len(existing_cap_links)}"
    )

    sql = (
        "select id, stage_tag, subject, question_type, stem, options, source_ref, "
        "knowledge_point_ids from questions"
    )
    if limit:
        sql += f" limit {int(limit)}"
    cursor = conn.execute(sql)

    plans: list[QuestionPlan] = []
    auto_specs: dict[str, NodeSpec] = {}
    tier_counts: Counter[str] = Counter()
    ability_counts: Counter[str] = Counter()
    grade_counts: Counter[str] = Counter()
    family_counts: Counter[str] = Counter()
    unresolved_subjects: Counter[str] = Counter()
    kp_before = 0
    kp_after = 0

    for row in cursor:
        (
            qid,
            stage_tag,
            subject,
            question_type,
            stem,
            options_json,
            source_ref_json,
            kp_json,
        ) = row
        stage_tag = stage_tag or "middle"
        subject = subject or "general"
        try:
            source_ref = json.loads(source_ref_json or "{}")
            if not isinstance(source_ref, dict):
                source_ref = {}
        except json.JSONDecodeError:
            source_ref = {}
        try:
            options = json.loads(options_json) if options_json else None
        except json.JSONDecodeError:
            options = options_json

        tags = build_question_tags(
            stage_tag=stage_tag,
            subject=subject,
            question_type=question_type,
            source_ref=source_ref,
            stem=stem,
        )
        tag_columns = tags.as_columns()
        ability_counts[tags.ability_level] += 1
        grade_counts[tags.grade] += 1
        family_counts[tags.subject_family] += 1
        if tags.subject_family == "general" and subject != "general":
            unresolved_subjects[subject] += 1

        existing_kp = bool(kp_json and kp_json not in ("[]", "null"))
        if existing_kp:
            kp_before += 1
            kp_after += 1
            tier = "existing"
            node_keys: list[str] = []
        else:
            node_keys, tier = _resolve_question(
                stage_tag=stage_tag,
                subject=subject,
                stem=stem or "",
                options=options,
                source_ref=source_ref,
                index=index,
                tags=tag_columns,
            )
            for key in node_keys:
                if key.startswith("auto-child:"):
                    _prefix, payload = key.split(":", 1)
                    child_stage, child_subject, label = payload.split("|", 2)
                    root_key = f"auto-root:{child_stage}|{child_subject}"
                    auto_specs.setdefault(
                        root_key, _auto_root_spec(child_stage, child_subject)
                    )
                    auto_specs.setdefault(
                        key,
                        _auto_child_spec(
                            child_stage,
                            child_subject,
                            label,
                            parent_key=root_key,
                        ),
                    )
                elif key.startswith("auto-root:"):
                    _prefix, payload = key.split(":", 1)
                    child_stage, child_subject = payload.split("|", 1)
                    auto_specs.setdefault(
                        key, _auto_root_spec(child_stage, child_subject)
                    )
            if node_keys:
                kp_after += 1
        tier_counts[tier] += 1

        plans.append(
            QuestionPlan(
                question_id=qid,
                stage_tag=stage_tag,
                subject=subject,
                tags=tag_columns,
                ability_level=tags.ability_level,
                node_keys=node_keys,
                tier=tier,
            )
        )

    total = len(plans)
    print(
        f"读取题目 {total} 道；知识点命中率 {kp_before/max(total,1):.1%} → "
        f"{kp_after/max(total,1):.1%}；待建自动节点 {len(auto_specs)} 个"
    )

    # 自动节点要拿到真实 id 之后才能写链接。
    auto_ids = (
        _build_auto_nodes(conn, auto_specs, dry_run=dry_run) if auto_specs else {}
    )
    if not dry_run:
        renamed = _sync_auto_root_names(conn)
        if renamed:
            print(f"同步自动节点显示名：{renamed} 个")

    def _to_node_ids(node_keys: Sequence[str]) -> list[str]:
        result: list[str] = []
        for key in node_keys:
            if key.startswith("auto-"):
                node_id = auto_ids.get(key)
                if node_id:
                    result.append(node_id)
            else:
                result.append(key)
        return list(dict.fromkeys(result))

    # ------------------------------------------------------------- 写库
    update_sql = (
        "update questions set grade=?, semester=?, edition=?, domain=?, chapter=?, "
        "unit=?, subject_family=?, ability_level=? where id=?"
    )
    update_rows = [
        (
            plan.tags["grade"],
            plan.tags["semester"],
            plan.tags["edition"],
            plan.tags["domain"],
            plan.tags["chapter"],
            plan.tags["unit"],
            plan.tags["subject_family"],
            plan.tags["ability_level"],
            plan.question_id,
        )
        for plan in plans
    ]

    kp_update_rows: list[tuple[str, str]] = []
    link_rows: list[tuple[Any, ...]] = []
    cap_rows: list[tuple[Any, ...]] = []
    now = _now()
    for plan in plans:
        node_ids = _to_node_ids(plan.node_keys)
        if plan.tier != "existing" and node_ids:
            kp_update_rows.append(
                (json.dumps(node_ids, ensure_ascii=False), plan.question_id)
            )
            for node_id in node_ids:
                link_rows.append((_uuid32(), node_id, plan.question_id))
        if plan.question_id not in existing_cap_links:
            capability_id = capability_ids.get(plan.ability_level)
            if capability_id:
                cap_rows.append(
                    (_uuid32(), plan.question_id, capability_id, 1.0, "rule:bloom")
                )

    if dry_run:
        print("[dry-run] 不写库。")
    else:
        conn.executemany(update_sql, update_rows)
        conn.commit()
        if kp_update_rows:
            conn.executemany(
                "update questions set knowledge_point_ids=? where id=?",
                kp_update_rows,
            )
        if link_rows:
            conn.executemany(
                "insert or ignore into knowledge_node_questions "
                "(id, node_id, question_id, space_id, source_ref, locator, "
                " review_status, created_at, updated_at) "
                "values (?, ?, ?, null, ?, null, ?, ?, ?)",
                [
                    (row[0], row[1], row[2], AUTO_LINK_SOURCE, AUTO_REVIEW_STATUS, now, now)
                    for row in link_rows
                ],
            )
        if cap_rows:
            conn.executemany(
                "insert or ignore into question_capability_links "
                "(id, question_id, capability_id, weight, source, created_at, updated_at) "
                "values (?, ?, ?, ?, ?, ?, ?)",
                [
                    (row[0], row[1], row[2], row[3], row[4], now, now)
                    for row in cap_rows
                ],
            )
        conn.commit()
        print(
            f"写库完成：标签 {len(update_rows)} 题，知识点 {len(kp_update_rows)} 题 / "
            f"链接 {len(link_rows)} 行，能力链接 {len(cap_rows)} 行"
        )

    # ------------------------------------------------------------- 报表
    report = {
        "generated_at": _now(),
        "duration_seconds": round(time.time() - started, 1),
        "db": str(db_path),
        "dry_run": dry_run,
        "questions": total,
        "knowledge_point_coverage": {
            "before": kp_before,
            "after": kp_after,
            "before_ratio": round(kp_before / max(total, 1), 4),
            "after_ratio": round(kp_after / max(total, 1), 4),
        },
        "tiers": dict(tier_counts),
        "ability_levels": dict(ability_counts),
        "grades": dict(grade_counts),
        "subject_families": dict(family_counts),
        "auto_nodes": len(auto_specs),
        "auto_graph_version": AUTO_GRAPH_VERSION,
        "unresolved_subjects": dict(unresolved_subjects.most_common(50)),
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"报表：{report_path}")

    if not dry_run:
        total_db = conn.execute("select count(*) from questions").fetchone()[0]
        with_kp = conn.execute(
            "select count(*) from questions where knowledge_point_ids is not null "
            "and knowledge_point_ids != '[]'"
        ).fetchone()[0]
        with_grade = conn.execute(
            "select count(*) from questions where grade is not null"
        ).fetchone()[0]
        with_ability = conn.execute(
            "select count(*) from questions where ability_level is not null"
        ).fetchone()[0]
        with_link = conn.execute(
            "select count(distinct question_id) from knowledge_node_questions"
        ).fetchone()[0]
        with_cap_link = conn.execute(
            "select count(distinct question_id) from question_capability_links"
        ).fetchone()[0]
        node_count = conn.execute("select count(*) from knowledge_nodes").fetchone()[0]
        print(
            f"复核：题目 {total_db}，年级 {with_grade} ({with_grade/total_db:.1%})，"
            f"知识点列 {with_kp} ({with_kp/total_db:.1%})，知识点链接题 {with_link} "
            f"({with_link/total_db:.1%})，能力层级 {with_ability} "
            f"({with_ability/total_db:.1%})，能力链接题 {with_cap_link} "
            f"({with_cap_link/total_db:.1%})，节点总数 {node_count}"
        )
    conn.close()
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.backfill_question_tags",
        description=(
            "回填 questions 的年级/学期/版本/领域/章节/单元/学科大类/能力层级标签，"
            "补齐未映射题目的知识点并写能力链接；幂等，可重复执行。"
        ),
    )
    parser.add_argument("--db", default=str(DEFAULT_DB), help="SQLite 数据库路径")
    parser.add_argument(
        "--report", default=str(DEFAULT_REPORT), help="回填报表 JSON 输出路径"
    )
    parser.add_argument(
        "--limit", type=int, default=None, help="只处理前 N 道题（试跑）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    db_path = Path(args.db)
    if not db_path.exists():
        print(f"数据库不存在：{db_path}", file=sys.stderr)
        return 2
    return run(
        db_path=db_path,
        report_path=Path(args.report),
        limit=args.limit,
        dry_run=args.dry_run,
    )


if __name__ == "__main__":
    raise SystemExit(main())