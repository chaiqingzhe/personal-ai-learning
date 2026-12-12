"""把开源题库包（wrong-notebook-question-bank 格式）导入 ``questions`` 表。

背景：项目原题库只有「初中 + 大学」两段（``stage_tag`` 只有 middle/college），
小学与高中是空的。本脚本把 ``margrop/wrong-notebook-question-bank`` 的 33 个
题库包（22,461 题，来源 MIT / CC-BY-4.0 / CC-BY-NC-4.0 / Apache-2.0）按统一格式
导入，并在导入时就把标签写全：

* ``stage_tag``：小学 → ``primary``，初中 → ``middle``，高中 → ``high``；
* ``grade`` / ``semester`` / ``subject_family`` / ``ability_level``：走
  :func:`app.modules.questions.tagging.build_question_tags`，与产品导入链路同一套规则；
* ``source_ref``：保留题库包 id、原始题目 id、来源仓库、许可、获取日期、原题知识点名；
* ``figureSvg``：题库包自带的内联 SVG 图落盘成 ``question_assets``（role=stem，
  status=bound），刷题页可直接渲染——这是「需要图的题有图」的增量来源。

知识点映射不在这里做：题目先带 ``source_ref.knowledge_points`` 入库，
之后跑 ``python -m scripts.backfill_question_tags`` 复用既有匹配/建节点逻辑
（导入 + 映射分两步，任何一步失败都不影响另一部分）。

用法（在 ``backend/`` 下）::

    uv run python -m scripts.import_open_question_bank \
        --path D:/deep工作区/gap_fix/qbank_staging --dry-run
    uv run python -m scripts.import_open_question_bank \
        --path D:/deep工作区/gap_fix/qbank_staging --report var/import_open_banks.json

脚本直接 sqlite3 批量写 ``dev.db``（201k 题 / 1.5GB，ORM 逐行写慢一个数量级），
与 ``scripts/backfill_question_tags.py`` 同一种运维脚本风格。重复执行幂等：
以「规范化题干」为键去重，已存在的题不会重复插入。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
import time
import unicodedata
import uuid
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from app.modules.questions.assets import asset_storage_relpath, asset_storage_root
from app.modules.questions.tagging import build_question_tags

BACKEND_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = BACKEND_ROOT / "dev.db"
DEFAULT_REPORT = BACKEND_ROOT / "var" / "import_open_banks.json"

#: 题库包学段 → 本项目 ``stage_tag``。
STAGE_TAGS = {
    "primary": "primary",
    "junior_high": "middle",
    "senior_high": "high",
    "college": "college",
}

#: 题库包题型 → 本项目 ``question_type``（与 stage_profiles.question_types 对齐）。
QUESTION_TYPES = {
    "single_choice": "choice",
    "multiple_choice": "choice",
    "fill_blank": "fill",
    "judgment": "judge",
    "judge": "judge",
    "solution": "simple_calc",
    "short_answer": "simple_calc",
    "proof": "proof",
    "essay": "essay",
    "other": "essay",
}

GRADE_NAMES = {
    1: "一年级",
    2: "二年级",
    3: "三年级",
    4: "四年级",
    5: "五年级",
    6: "六年级",
    7: "七年级",
    8: "八年级",
    9: "九年级",
    10: "高一",
    11: "高二",
    12: "高三",
}

_DEDUPE_STRIP_RE = re.compile(r"[^\w\u3400-\u4dbf\u4e00-\u9fff]+")
_WS_RE = re.compile(r"\s+")


def normalize_stem(text: Any) -> str:
    """题干归一：NFKC + 压缩空白（仅用于去重键与展示前的稳定化）。"""

    normalized = unicodedata.normalize("NFKC", str(text or ""))
    return _WS_RE.sub(" ", normalized).strip()


def dedupe_key(stem: str) -> str:
    """去重键：小写 + 去空白/标点，能抓住「同一题不同排版」。"""

    return _DEDUPE_STRIP_RE.sub("", normalize_stem(stem).lower())


def grade_name(raw: Any) -> str | None:
    """题库包的 grade（int / "7" / 已是中文）→ 规范中文年级。"""

    if raw is None or raw == "":
        return None
    text = unicodedata.normalize("NFKC", str(raw)).strip()
    if text in GRADE_NAMES.values():
        return text
    try:
        number = int(float(text))
    except ValueError:
        return text or None
    return GRADE_NAMES.get(number)


def options_payload(raw: Any) -> list[dict[str, str]] | None:
    """把 ``{"A": "..."}`` / ``[{"key":..}]`` / ``["..."]`` 统一成选项列表。"""

    if not raw:
        return None
    if isinstance(raw, Mapping):
        return [
            {"key": str(key), "text": normalize_stem(value)}
            for key, value in raw.items()
        ]
    if isinstance(raw, (list, tuple)):
        payload: list[dict[str, str]] = []
        for index, item in enumerate(raw):
            if isinstance(item, Mapping):
                key = str(item.get("key") or item.get("label") or "")
                text = normalize_stem(item.get("text") or item.get("value") or "")
            else:
                key, text = chr(ord("A") + index), normalize_stem(item)
            if key or text:
                payload.append({"key": key, "text": text})
        return payload or None
    return None


def answer_payload(raw: Any, question_type: str) -> dict[str, Any]:
    """``answer`` 统一成 ``{"value": ...}``；多选存标签列表。"""

    if isinstance(raw, (list, tuple)):
        value: Any = [str(item) for item in raw]
    elif raw is None:
        value = ""
    else:
        value = normalize_stem(raw)
    if question_type == "choice" and isinstance(value, str):
        labels = [ch for ch in value.upper() if ch.isalpha()]
        if len(labels) > 1 and all(ch in "ABCDEFGH" for ch in labels):
            value = labels
    return {"value": value}


def solution_steps(raw: Any) -> list[dict[str, Any]]:
    text = normalize_stem(raw)
    return [{"step": 1, "text": text}] if text else []


def difficulty_value(raw: Any) -> float | None:
    """难度星级（1–5）→ 0.2–1.0 的预设难度；缺失返回 None。"""

    if raw in (None, ""):
        return None
    try:
        stars = float(raw)
    except (TypeError, ValueError):
        return None
    if stars <= 0:
        return None
    return round(min(stars, 5.0) / 5.0, 2)


def build_question_row(
    *,
    bank: Mapping[str, Any],
    collection: Mapping[str, Any],
    stage_tag: str,
    subject: str,
    item: Mapping[str, Any],
    import_batch: str,
) -> dict[str, Any] | None:
    """单题 → ``questions`` 行（不含 id/时间戳，便于单测）。"""

    stem = normalize_stem(item.get("text") or item.get("stem"))
    if len(stem) < 4:
        return None
    raw_type = str(item.get("questionType") or "").strip().lower()
    question_type = QUESTION_TYPES.get(raw_type, "essay")
    grade = grade_name(item.get("grade"))
    semester = normalize_stem(item.get("semester")) or None
    knowledge_points = [
        normalize_stem(name)
        for name in (item.get("knowledgePoints") or [])
        if normalize_stem(name)
    ]
    chapter = normalize_stem(item.get("source")) or None
    source_ref: dict[str, Any] = {
        "dataset": bank.get("id"),
        "dataset_title": (bank.get("meta") or {}).get("title"),
        "source_type": "open_bank",
        "license": collection.get("license") or (bank.get("meta") or {}).get("license"),
        "homepage": collection.get("sourceUrl"),
        "collection": collection.get("source"),
        "stage": (bank.get("meta") or {}).get("stage"),
        "grade": grade,
        "semester": semester,
        "chapter": chapter,
        "knowledge_points": knowledge_points,
        "bank_question_id": item.get("id"),
        "import_key": f"{bank.get('id')}:{item.get('id')}",
        "bulk_import": import_batch,
    }
    tags = build_question_tags(
        stage_tag=stage_tag,
        subject=subject,
        question_type=question_type,
        source_ref=source_ref,
        stem=stem,
    )
    options = options_payload(item.get("options"))
    answer = answer_payload(item.get("answer"), question_type)
    if not answer.get("value") and not options:
        return None
    quality_grade = "B" if answer.get("value") else "C"
    row: dict[str, Any] = {
        "scope": "public",
        "space_id": None,
        "owner_user_id": None,
        "stage_tag": stage_tag,
        "subject": subject,
        "question_type": question_type,
        "stem": stem,
        "options": json.dumps(options, ensure_ascii=False) if options else None,
        "answer": json.dumps(answer, ensure_ascii=False),
        "solution_steps": json.dumps(
            solution_steps(item.get("analysis")), ensure_ascii=False
        ),
        "error_taxonomy": "[]",
        "knowledge_point_ids": "[]",
        "difficulty": difficulty_value(item.get("difficultyStars")),
        "quality_grade": quality_grade,
        "status": "published" if quality_grade == "B" else "pending",
        "version": 1,
        "source": "import",
        "source_ref": json.dumps(source_ref, ensure_ascii=False),
        **tags.as_columns(),
    }
    return row


def question_asset_rows(
    *,
    question_id: str,
    svg: str,
    item_id: Any,
    bank_id: Any,
    asset_root: Path,
) -> tuple[dict[str, Any], Path] | None:
    """内联 SVG → ``question_assets`` 行 + 落盘路径。"""

    payload = svg.encode("utf-8")
    if len(payload) < 32:
        return None
    digest = hashlib.sha256(payload).hexdigest()
    relpath = asset_storage_relpath(digest, ".svg")
    target = asset_root / relpath
    row = {
        "id": uuid.uuid4().hex,
        "question_id": question_id,
        "asset_kind": "image",
        "status": "bound",
        "role": "stem",
        "storage_relpath": relpath,
        "sha256": digest,
        "mime": "image/svg+xml",
        "source_ref": json.dumps(
            {"bank": bank_id, "bank_question_id": item_id, "form": "figureSvg"},
            ensure_ascii=False,
        ),
    }
    return row, target


def iter_bank_files(root: Path) -> Iterable[Path]:
    for path in sorted(root.rglob("*.json")):
        if path.name == "collection.json":
            continue
        yield path


def load_collection(bank_path: Path) -> dict[str, Any]:
    collection_path = bank_path.parent / "collection.json"
    if not collection_path.is_file():
        return {}
    try:
        return json.loads(collection_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}


QUESTION_COLUMNS = (
    "id",
    "scope",
    "space_id",
    "owner_user_id",
    "stage_tag",
    "subject",
    "question_type",
    "stem",
    "options",
    "answer",
    "solution_steps",
    "error_taxonomy",
    "knowledge_point_ids",
    "difficulty",
    "quality_grade",
    "status",
    "version",
    "source",
    "source_ref",
    "created_at",
    "updated_at",
    "schema_version",
    "grade",
    "semester",
    "edition",
    "domain",
    "chapter",
    "unit",
    "subject_family",
    "ability_level",
)
ASSET_COLUMNS = (
    "id",
    "question_id",
    "asset_kind",
    "status",
    "role",
    "storage_relpath",
    "sha256",
    "mime",
    "source_ref",
    "created_at",
    "updated_at",
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--path", required=True, help="题库包 staging 目录")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="dev.db 路径")
    parser.add_argument("--report", default=str(DEFAULT_REPORT), help="报表输出 JSON")
    parser.add_argument("--dry-run", action="store_true", help="只统计不写库")
    parser.add_argument("--limit", type=int, default=None, help="每个题库包最多导入多少题")
    parser.add_argument(
        "--skip-stages",
        default="",
        help="跳过的学段（逗号分隔，primary/junior_high/senior_high）",
    )
    parser.add_argument(
        "--asset-root",
        default=None,
        help="图片落盘根目录（默认 backend/data/question_assets）",
    )
    args = parser.parse_args(argv)

    staging = Path(args.path)
    if not staging.is_dir():
        print(f"staging 目录不存在: {staging}", file=sys.stderr)
        return 2
    db_path = Path(args.db)
    if not db_path.is_file():
        print(f"数据库不存在: {db_path}", file=sys.stderr)
        return 2
    skip_stages = {part.strip() for part in args.skip_stages.split(",") if part.strip()}
    asset_root = Path(args.asset_root) if args.asset_root else asset_storage_root()
    import_batch = datetime.now(timezone.utc).strftime("%Y%m%d")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    connection = sqlite3.connect(str(db_path), timeout=120)
    connection.row_factory = sqlite3.Row
    existing_keys = {
        dedupe_key(row[0])
        for row in connection.execute("select stem from questions")
        if row[0]
    }
    print(f"已有题干去重键: {len(existing_keys)}")

    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "staging": str(staging),
        "dry_run": bool(args.dry_run),
        "banks": [],
        "totals": Counter(),
    }
    question_rows: list[tuple[Any, ...]] = []
    asset_rows: list[tuple[Any, ...]] = []
    asset_files: list[tuple[Path, bytes]] = []
    seen_keys: set[str] = set()

    started = time.perf_counter()
    for bank_path in iter_bank_files(staging):
        try:
            bank = json.loads(bank_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            report["banks"].append(
                {"path": str(bank_path), "error": f"json: {exc}"}
            )
            continue
        meta = bank.get("meta") or {}
        stage = STAGE_TAGS.get(str(meta.get("stage") or "").strip().lower())
        subject = normalize_stem(meta.get("subject")).lower()
        if not stage or not subject:
            report["banks"].append(
                {"path": str(bank_path), "skipped": "unknown stage/subject"}
            )
            continue
        if stage in skip_stages:
            report["banks"].append({"path": str(bank_path), "skipped": "stage filter"})
            continue
        collection = load_collection(bank_path)
        items = bank.get("questions") or []
        if args.limit:
            items = items[: args.limit]
        stats = Counter()
        for item in items:
            stats["input"] += 1
            key = dedupe_key(item.get("text") or "")
            if not key:
                stats["empty_stem"] += 1
                continue
            if key in existing_keys:
                stats["duplicate_existing"] += 1
                continue
            if key in seen_keys:
                stats["duplicate_in_batch"] += 1
                continue
            row = build_question_row(
                bank=bank,
                collection=collection,
                stage_tag=stage,
                subject=subject,
                item=item,
                import_batch=import_batch,
            )
            if row is None:
                stats["invalid"] += 1
                continue
            seen_keys.add(key)
            question_id = uuid.uuid4().hex
            values = {
                **row,
                "id": question_id,
                "created_at": now,
                "updated_at": now,
                "schema_version": 1,
            }
            question_rows.append(
                tuple(values[column] for column in QUESTION_COLUMNS)
            )
            stats["accepted"] += 1
            report["totals"][f"stage:{stage}"] += 1
            report["totals"][f"subject:{subject}"] += 1
            svg = item.get("figureSvg")
            if isinstance(svg, str) and svg.strip():
                asset = question_asset_rows(
                    question_id=question_id,
                    svg=svg,
                    item_id=item.get("id"),
                    bank_id=bank.get("id"),
                    asset_root=asset_root,
                )
                if asset is not None:
                    row_asset, target = asset
                    asset_rows.append(
                        (
                            row_asset["id"],
                            question_id,
                            "image",
                            "bound",
                            "stem",
                            row_asset["storage_relpath"],
                            row_asset["sha256"],
                            "image/svg+xml",
                            row_asset["source_ref"],
                            now,
                            now,
                        )
                    )
                    asset_files.append((target, svg.encode("utf-8")))
                    stats["figure_assets"] += 1
        report["banks"].append(
            {
                "path": str(bank_path.relative_to(staging)),
                "bank_id": bank.get("id"),
                "title": meta.get("title"),
                "license": collection.get("license") or meta.get("license"),
                **dict(stats),
            }
        )

    # created_at/updated_at 在循环里已经按 QUESTION_COLUMNS 顺序补齐。
    insert_rows = question_rows

    elapsed = time.perf_counter() - started
    report["elapsed_seconds"] = round(elapsed, 1)
    report["question_rows"] = len(insert_rows)
    report["asset_rows"] = len(asset_rows)
    report["totals"] = dict(report["totals"])

    if not args.dry_run and insert_rows:
        columns = ", ".join(QUESTION_COLUMNS)
        placeholders = ", ".join("?" for _ in QUESTION_COLUMNS)
        connection.executemany(
            f"insert into questions ({columns}) values ({placeholders})",
            insert_rows,
        )
        if asset_rows:
            for target, payload in asset_files:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
            connection.executemany(
                f"insert into question_assets ({', '.join(ASSET_COLUMNS)}) "
                f"values ({', '.join('?' for _ in ASSET_COLUMNS)})",
                asset_rows,
            )
        connection.commit()

    connection.close()
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    print(
        f"banks={len(report['banks'])} questions={len(insert_rows)} "
        f"assets={len(asset_rows)} elapsed={elapsed:.1f}s dry_run={args.dry_run}"
    )
    print(f"report: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
