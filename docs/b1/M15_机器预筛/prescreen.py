#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""B1 内容预筛（只读）：把能机器判的先判掉，只把分歧项和"最该抽的样本"留给人。

判据来源：
- M11 题级清单 `docs/b1/M11/题级_候选_A档.csv`（7,119 题，A 档且命中章/节）
- M11 章级清单 `docs/b1/M11/章级_候选.csv`（31 个章/节节点）
- M7 资源底座 `docs/b1/M7/资源底座.csv`（册节点code → MD 相对路径/文本状态）
- `backend/dev.db` 的 `questions`（**只读**：`mode=ro`）
- 教材衍生文本 `D:\\资料库\\学习资源库\\资料库\\**\\*.md`（只读）

机器能证明的：
1. 答案结构：选择题答案字母是否落在 options 里、填空题空数 vs 答案段数、答案是否空洞；
2. 章级第二证据源：章/节标题能否在正文里命中（补 M11 §四「目录页码只有 0.77%」的缺口）；
3. 教材文本的公式缺陷行：PUA 私用区字符、`犪` 类数学变体、裸 `$`、孤立 `√`。

机器**不能**证明的：图。三册人教数学 MD 的图片引用是 0，图只能人工看 PDF。

另外产出一份"每章最该抽的 40 条"：按风险排序（涉图 > 结构不一致 > 其他），
把 M11 里写的「待人工抽检 40 条」从随机抽样变成定向抽样。

用法（任意 cwd）：
    python prescreen.py --out 输出目录
退出码：0 = 跑完；2 = 缺关键输入。
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]
DEFAULT_DB = REPO / "backend" / "dev.db"
DEFAULT_CHECKLIST = REPO / "docs" / "b1" / "M11" / "题级_候选_A档.csv"
DEFAULT_CHAPTERS = REPO / "docs" / "b1" / "M11" / "章级_候选.csv"
DEFAULT_BASE = REPO / "docs" / "b1" / "M7" / "资源底座.csv"
DEFAULT_LIBRARY = Path(r"D:\资料库\学习资源库\资料库")
LIBRARY_FALLBACKS = (
    Path(r"D:\资料库\学习资源库\资料库"),
    Path(r"D:\资料库\学习资源库"),
    Path(r"D:\资料库"),
)
FIGURE_RE = re.compile(r"如图|下图|上图|图中|图\s*\d|如右图|如左图|下表|如下表")
BLANK_RE = re.compile(r"_{2,}|＿{2,}")
PUA_RE = re.compile(r"[\ue000-\uf8ff]")
MATH_VARIANT_RE = re.compile(r"[犪-犳]")
SAMPLES_PER_CHAPTER = 40
RISK_WEIGHT = {
    "needs_figure": 30,
    "choice_answer_not_in_options": 20,
    "blank_count_mismatch": 20,
    "choice_no_options": 20,
    "answer_hollow": 10,
    "answer_unparsable": 10,
    "not_in_db": 99,
}


def norm(text: str) -> str:
    text = unicodedata.normalize("NFKC", text or "")
    text = re.sub(r"[\s\u2002\u2003\u3000\u200b]+", "", text)
    return text.replace("_", "").replace("＿", "")


def load_answer(raw: str):
    if raw is None:
        return "", False
    raw = raw.strip()
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return raw, False
        if isinstance(data, dict) and "value" in data:
            return data["value"], True
        return raw, False
    return raw, True


def load_options(raw: str):
    if not raw:
        return {}
    raw = raw.strip()
    if raw in ("[]", "{}", "null", "None"):
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    if isinstance(data, list):
        return {chr(ord("A") + i): str(v) for i, v in enumerate(data)}
    if isinstance(data, dict):
        return {str(k): str(v) for k, v in data.items()}
    return {}


def is_hollow(value: str) -> bool:
    text = re.sub(r"[\s，。、；;,.!?！？]", "", value or "")
    return text in ("", "略", "见解析", "同上", "无")


def md_path_for(rel: str) -> Path | None:
    rel = (rel or "").replace("/", "\\")
    if not rel:
        return None
    candidates = [base / rel for base in LIBRARY_FALLBACKS]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def scan_markdown(path: Path) -> dict:
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    hits = {"pua": [], "variant": [], "dollar": [], "sqrt": []}
    cjk = re.compile(r"[\u4e00-\u9fff]")
    for idx, line in enumerate(lines, 1):
        # 纯 ASCII 行（字体表/符号表，如 `!"#$%&'`）不是公式缺陷，跳过
        if not cjk.search(line):
            continue
        if PUA_RE.search(line):
            hits["pua"].append(idx)
        if MATH_VARIANT_RE.search(line):
            hits["variant"].append(idx)
        if line.count("$") % 2 == 1:
            hits["dollar"].append(idx)
        if re.search(r"√\s*(?![0-9a-zA-Z(（])", line):
            hits["sqrt"].append(idx)
    return {
        "ok": True,
        "bytes": path.stat().st_size,
        "lines": len(lines),
        "image_refs": len(re.findall(r"!\[[^\]]*\]\([^)]*\)", text)),
        "pua_lines": hits["pua"],
        "variant_lines": hits["variant"],
        "dollar_lines": hits["dollar"],
        "sqrt_lines": hits["sqrt"],
        "text": text,
        "samples": {
            "variant": [(n, lines[n - 1].strip()[:120]) for n in hits["variant"][:5]],
            "pua": [(n, lines[n - 1].strip()[:120]) for n in hits["pua"][:5]],
            "dollar": [(n, lines[n - 1].strip()[:120]) for n in hits["dollar"][:5]],
        },
    }


def book_prefix(node_code: str) -> str:
    """`middle.math.renjiao.7a.c03.s01` -> `middle.math.renjiao.7a`。"""
    match = re.match(r"^(.+?\.[a-z0-9]+?)(?:\.(?:c|s)\d+)+$", node_code or "")
    return match.group(1) if match else (node_code or "")


def chapter_of_node(node_code: str) -> str:
    """`middle.math.renjiao.7a.c03.s01` -> `middle.math.renjiao.7a.c03`。"""
    match = re.match(r"^(.+?\.c\d+)", node_code or "")
    return match.group(1) if match else (node_code or "")


def title_in_md(title: str, text: str) -> dict:
    """章/节标题在正文里的命中情况：标题行命中 / 任意位置命中 / 出现次数。"""
    title = (title or "").strip()
    if not title:
        return {"ok": False, "reason": "空标题"}
    heading_hit = 0
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        is_heading = stripped.startswith("#") or stripped.startswith("第") or re.match(
            r"^[0-9]+\.[0-9]+", stripped
        )
        if is_heading and title in stripped:
            heading_hit += 1
    total = text.count(title)
    return {
        "ok": total > 0,
        "heading_hit": heading_hit,
        "occurrences": total,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="B1 内容预筛（只读）")
    parser.add_argument("--db", default=str(DEFAULT_DB))
    parser.add_argument("--checklist", default=str(DEFAULT_CHECKLIST))
    parser.add_argument("--chapters", default=str(DEFAULT_CHAPTERS))
    parser.add_argument("--base", default=str(DEFAULT_BASE))
    parser.add_argument("--out", default=str(HERE.parent))
    args = parser.parse_args(argv)

    db_path = Path(args.db)
    checklist_path = Path(args.checklist)
    chapters_path = Path(args.chapters)
    base_path = Path(args.base)
    for label, path in (("dev.db", db_path), ("题级清单", checklist_path), ("底座", base_path)):
        if not path.exists():
            print(f"[ERR] {label} not found: {path}", file=sys.stderr)
            return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    # ---- 1. 题级清单 ----
    with checklist_path.open(encoding="utf-8-sig", newline="") as fh:
        checklist = list(csv.DictReader(fh))
    ids = [row["题目ID"] for row in checklist]
    node_of = {row["题目ID"]: (row.get("节点code") or "") for row in checklist}
    chapter_title_of = {row["题目ID"]: (row.get("章标题") or "") for row in checklist}
    page_of = {row["题目ID"]: (row.get("页号") or "") for row in checklist}
    book_of = {qid: book_prefix(node_of[qid]) for qid in ids}

    # ---- 2. 底座：册节点code -> MD 路径 / 册名 ----
    with base_path.open(encoding="utf-8-sig", newline="") as fh:
        base = list(csv.DictReader(fh))
    md_of: dict[str, str] = {}
    book_name: dict[str, str] = {}
    for row in base:
        code = (row.get("节点code") or "").strip()
        if not code:
            continue
        md_of[code] = row.get("MD相对路径") or ""
        book_name[code] = (row.get("册名") or "").strip()

    # ---- 3. 章级清单 ----
    with chapters_path.open(encoding="utf-8-sig", newline="") as fh:
        chapters = list(csv.DictReader(fh))

    # ---- 4. 只读 DB ----
    placeholders = ",".join("?" for _ in ids)
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            f"SELECT id, question_type, stem, options, answer FROM questions WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
    finally:
        con.close()
    by_id = {row[0]: row for row in rows}

    # ---- 5. 扫 MD（清单涉及的册）----
    books = sorted({book_of[i] for i in ids if book_of.get(i)})
    md_cache: dict[str, dict] = {}
    for book in books:
        rel = md_of.get(book, "")
        path = md_path_for(rel) if rel else None
        if path is None:
            md_cache[book] = {"ok": False, "error": f"底座无可用 MD（rel={rel!r}）"}
            continue
        md_cache[book] = scan_markdown(path)
        md_cache[book]["path"] = str(path)

    # ---- 6. 逐题机器判 ----
    findings = []
    per_book = defaultdict(Counter)
    reasons = Counter()
    risk_of: dict[str, int] = {}
    for qid in ids:
        row = by_id.get(qid)
        book = book_of.get(qid, "")
        chapter_title = chapter_title_of.get(qid, "")
        chapter_node = chapter_of_node(node_of.get(qid, ""))
        stem_for_row = ""
        if row is None:
            findings.append(
                {
                    "题目ID": qid,
                    "册": book,
                    "册名": book_name.get(book, ""),
                    "章": chapter_title,
                    "原因码": "not_in_db",
                    "详情": "题级清单里有、dev.db 里查不到",
                    "题干前40字": "",
                }
            )
            reasons["not_in_db"] += 1
            risk_of[qid] = RISK_WEIGHT["not_in_db"]
            per_book[book]["total"] += 1
            continue

        _, qtype, stem, options_raw, answer_raw = row
        value, parsed = load_answer(answer_raw)
        options = load_options(options_raw)
        stem_text = stem or ""
        stem_for_row = stem_text[:40]
        risky = 0

        def add(reason: str, detail: str) -> None:
            nonlocal risky
            findings.append(
                {
                    "题目ID": qid,
                    "册": book,
                    "册名": book_name.get(book, ""),
                    "章": chapter_title,
                    "原因码": reason,
                    "详情": detail,
                    "题干前40字": stem_for_row,
                }
            )
            reasons[reason] += 1
            per_book[book][reason] += 1
            risky = max(risky, RISK_WEIGHT.get(reason, 1))

        if not parsed:
            add("answer_unparsable", (answer_raw or "")[:80])
        if is_hollow(str(value)):
            add("answer_hollow", f"答案={value!r}")

        letters = re.findall(r"[A-D]", str(value).upper())
        if qtype in ("choice", "multi"):
            if not options:
                add("choice_no_options", f"答案={value!r} 但 options 为空")
            elif letters and not set(letters) <= set(options.keys()):
                add("choice_answer_not_in_options", f"答案={value!r} 选项={sorted(options)}")

        blanks = len(BLANK_RE.findall(stem_text))
        if blanks and qtype == "fill":
            segments = [s for s in re.split(r"[；;、,，/]", str(value)) if s.strip()]
            if segments and len(segments) != blanks:
                add("blank_count_mismatch", f"题干 {blanks} 空 / 答案 {len(segments)} 段：{value!r}")

        if FIGURE_RE.search(stem_text):
            add("needs_figure", "题干引用图/表，但题库无图字段、衍生文本 0 张图")

        # 信息性统计：题干是否能在教材正文里定位（题库并非教材习题原文，0 命中是预期）
        md = md_cache.get(book) or {}
        if md.get("ok"):
            if norm(stem_text)[:12] in norm(md["text"]):
                per_book[book]["stem_in_md_info"] += 1

        per_book[book]["total"] += 1
        risk_of[qid] = max(risky, 1)

    # ---- 7. 章级证据 ----
    chapter_evidence = []
    for row in chapters:
        node = (row.get("节点code") or "").strip()
        title = (row.get("节点标题") or "").strip()
        book = book_prefix(node)
        md = md_cache.get(book) or {}
        if md.get("ok"):
            info = title_in_md(title, md["text"])
        else:
            info = {"ok": False, "reason": md.get("error", "无 MD")}
        chapter_evidence.append(
            {
                "节点code": node,
                "节点标题": title,
                "册": book,
                "册名": book_name.get(book, ""),
                "层级": (row.get("层级") or "").strip(),
                "题数": (row.get("题数") or "").strip(),
                "标题在正文命中": "是" if info.get("ok") else "否",
                "标题行命中次数": info.get("heading_hit"),
                "全文出现次数": info.get("occurrences"),
                "说明": info.get("reason", ""),
            }
        )
    chapter_hit = sum(1 for row in chapter_evidence if row["标题在正文命中"] == "是")
    chapter_heading = sum(1 for row in chapter_evidence if (row["标题行命中次数"] or 0) > 0)

    # ---- 8. 定向抽检样本：每章按风险排序取 40 ----
    groups: dict[str, list[str]] = defaultdict(list)
    for qid in ids:
        groups[chapter_of_node(node_of.get(qid, ""))].append(qid)
    chapter_title_by_node = {
        (row.get("节点code") or "").strip(): (row.get("节点标题") or "").strip() for row in chapters
    }
    sample_rows = []
    for node, members in sorted(groups.items()):
        ranked = sorted(members, key=lambda qid: (-risk_of.get(qid, 1), qid))
        picked = ranked[:SAMPLES_PER_CHAPTER]
        for index, qid in enumerate(picked, 1):
            row = by_id.get(qid)
            stem_text = (row[2] if row else "") or ""
            answer_text = (row[4] if row else "") or ""
            sample_rows.append(
                {
                    "章节点code": node,
                    "章标题": chapter_title_by_node.get(node, ""),
                    "抽检序号": index,
                    "风险分": risk_of.get(qid, 1),
                    "题目ID": qid,
                    "页号": page_of.get(qid, ""),
                    "题干": stem_text,
                    "答案": answer_text,
                    "人工结论": "",
                    "核验人": "",
                    "核验日期": "",
                }
            )

    # ---- 9. 公式缺陷行样本：每册等距抽 20 行，供人工抽查 ----
    formula_rows = []
    for book, md in md_cache.items():
        if not md.get("ok"):
            continue
        lines = md["text"].splitlines()
        kind_of: dict[int, list[str]] = defaultdict(list)
        for kind, numbers in (
            ("PUA私用区", md["pua_lines"]),
            ("数学变体字", md["variant_lines"]),
            ("$不成对", md["dollar_lines"]),
            ("孤立√", md["sqrt_lines"]),
        ):
            for number in numbers:
                kind_of[number].append(kind)
        ordered = sorted(kind_of)
        if not ordered:
            continue
        step = max(1, len(ordered) // 20)
        picked = ordered[::step][:20]
        for number in picked:
            formula_rows.append(
                {
                    "册": book,
                    "册名": book_name.get(book, ""),
                    "行号": number,
                    "类别": "+".join(kind_of[number]),
                    "原文": lines[number - 1].strip()[:200],
                    "人工结论": "",
                }
            )

    # ---- 10. 输出 ----
    summary = {
        "清单题数": len(ids),
        "题库命中": len(by_id),
        "按册": {book: dict(counter) for book, counter in sorted(per_book.items())},
        "原因码计数": dict(sorted(reasons.items())),
        "涉图题数": reasons.get("needs_figure", 0),
        "抽取样本行数": len(sample_rows),
        "公式缺陷行样本数": len(formula_rows),
        "公式缺陷唯一行数": {
            book: len(
                set(md.get("pua_lines") or [])
                | set(md.get("variant_lines") or [])
                | set(md.get("dollar_lines") or [])
                | set(md.get("sqrt_lines") or [])
            )
            for book, md in md_cache.items()
            if md.get("ok")
        },
        "章级证据": {
            "节点数": len(chapter_evidence),
            "标题在正文命中": chapter_hit,
            "标题在标题行命中": chapter_heading,
        },
        "教材文本": {
            book: {
                key: value
                for key, value in md.items()
                if key not in ("text", "samples")
            }
            for book, md in md_cache.items()
        },
        "公式缺陷行数（册级）": {
            book: {
                "pua": len(md.get("pua_lines") or []),
                "variant": len(md.get("variant_lines") or []),
                "dollar": len(md.get("dollar_lines") or []),
                "sqrt": len(md.get("sqrt_lines") or []),
            }
            for book, md in md_cache.items()
            if md.get("ok")
        },
        "公式缺陷样例": {
            book: md.get("samples") for book, md in md_cache.items() if md.get("ok")
        },
    }
    (out / "预筛结果.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    with (out / "需人工复核.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["题目ID", "册", "册名", "章", "原因码", "详情", "题干前40字"]
        )
        writer.writeheader()
        writer.writerows(findings)

    with (out / "章级证据.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "节点code",
                "节点标题",
                "册",
                "册名",
                "层级",
                "题数",
                "标题在正文命中",
                "标题行命中次数",
                "全文出现次数",
                "说明",
            ],
        )
        writer.writeheader()
        writer.writerows(chapter_evidence)

    with (out / "抽检样本_每章40条.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=[
                "章节点code",
                "章标题",
                "抽检序号",
                "风险分",
                "题目ID",
                "页号",
                "题干",
                "答案",
                "人工结论",
                "核验人",
                "核验日期",
            ],
        )
        writer.writeheader()
        writer.writerows(sample_rows)

    with (out / "公式缺陷行_样本.csv").open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(
            fh, fieldnames=["册", "册名", "行号", "类别", "原文", "人工结论"]
        )
        writer.writeheader()
        writer.writerows(formula_rows)

    print(f"[OK] 题级 {len(ids)} / DB 命中 {len(by_id)} / 复核行 {len(findings)} / 样本 {len(sample_rows)} / 公式样本 {len(formula_rows)}")
    print(f"[OK] 章级证据 {chapter_hit}/{len(chapter_evidence)} 命中正文，{chapter_heading} 命中标题行")
    for reason, count in sorted(reasons.items(), key=lambda kv: -kv[1]):
        print(f"     {reason:32} {count}")
    print(f"[OK] 输出: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())