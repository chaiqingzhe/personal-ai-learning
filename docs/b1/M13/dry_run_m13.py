# -*- coding: utf-8 -*-
r"""M13 导入预演（dry-run，**只读源题库、只写 M13\**）。

明确边界：
- 不连数据库、不起 8000 端口、不写 dev.db、不改任何源 JSON；
- 预演对象是「A 线导入器会吃到的数据形态」，不是真实导入；
- 真导入需用户单独授权（SQLite/端口/写库动作）。

输出：
  M13\预演问题清单.csv   结构性问题逐条（缺必填字段 / 幂等键重复 / 空题干 / 空选项 / 空答案）
  M13\预演统计.json      全部分类计数 + 与 manifest 对账 + 工时估算
  M13\M13_导入预演报告.md 结论与阻塞项
"""
import csv
import json
import re
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(r"D:\资料库\学习资源库\题库")
OUT = Path(r"D:\deep工作区\b1\M13")
ISSUES = OUT / "预演问题清单.csv"
STATS = OUT / "预演统计.json"

REQUIRED = ("idempotency_key", "stem", "options", "answer", "question_type", "status")
TRIAL_BATCHES = 184
TRIAL_SECONDS = 2419.7
TRIAL_CREATED = 183396


def nonempty_str(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8-sig"))
    files = sorted(p for p in ROOT.rglob("*.json") if p.name not in ("manifest.json", "index.json"))
    assert len(files) == sum(s["files"] for s in manifest["stages"].values())

    counts = Counter()
    per_stage = Counter()
    status_c = Counter()
    qtype_c = Counter()
    keys = Counter()
    issue_rows = []
    mid_math = Counter()

    for path in files:
        rel = path.relative_to(ROOT).as_posix()
        stage = rel.split("/")[0]
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except UnicodeDecodeError:
            counts["文件非UTF8"] += 1
            issue_rows.append(["文件非UTF8", rel, "", "", "无法按 UTF-8 解码"])
            continue
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            counts["顶层结构异常"] += 1
            issue_rows.append(["顶层结构异常", rel, "", "", "不是 dict 或 items 不是 list"])
            continue
        for idx, item in enumerate(data["items"]):
            per_stage[stage] += 1
            if not isinstance(item, dict):
                counts["item非对象"] += 1
                issue_rows.append(["item非对象", rel, idx, "", "items 元素不是对象"])
                continue
            qid = item.get("idempotency_key")
            keys[str(qid)] += 1
            missing = [f for f in REQUIRED if f not in item]
            if missing:
                counts["缺必填字段"] += 1
                issue_rows.append(["缺必填字段", rel, idx, qid, "缺 " + "/".join(missing)])
            if not nonempty_str(item.get("stem")):
                counts["空题干"] += 1
                issue_rows.append(["空题干", rel, idx, qid, "stem 为空或非字符串"])
            opts = item.get("options")
            qtype = str(item.get("question_type", ""))
            if not isinstance(opts, list) or not opts:
                counts["空选项"] += 1
                counts["空选项_题型_" + qtype] += 1
                issue_rows.append(["空选项", rel, idx, qid, "options 为空或非列表"])
            elif all(isinstance(o, dict) and not nonempty_str(o.get("text")) for o in opts):
                counts["选项文本全空"] += 1
                issue_rows.append(["选项文本全空", rel, idx, qid, "所有选项 text 为空"])
            ans = item.get("answer")
            if not isinstance(ans, dict) or "value" not in ans:
                counts["答案结构异常"] += 1
                issue_rows.append(["答案结构异常", rel, idx, qid, "answer 不是含 value 的对象"])
            st = str(item.get("status", ""))
            status_c[st] += 1
            qtype_c[str(item.get("question_type", ""))] += 1
            sr = item.get("source_ref") if isinstance(item.get("source_ref"), dict) else {}
            for f in ("dataset", "source_type"):
                if not nonempty_str(sr.get(f)):
                    counts[f"source_ref缺{f}"] += 1
            steps = item.get("solution_steps")
            if not isinstance(steps, list) or not steps:
                counts["缺解析"] += 1
            ids = item.get("knowledge_point_ids")
            if isinstance(ids, list) and ids:
                counts["有UUID知识点"] += 1
            if stage == "初中" and rel.split("/")[3] == "数学":
                mid_math["items"] += 1
                mid_math["缺解析"] += (not isinstance(steps, list) or not steps)

    dups = {k: v for k, v in keys.items() if v > 1 and k not in ("None",)}
    counts["幂等键重复的键数"] = len(dups)
    counts["幂等键重复的多余条数"] = sum(v - 1 for v in dups.values())
    counts["文件数"] = len(files)
    counts["题目数"] = sum(per_stage.values())

    with ISSUES.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["问题类别", "源文件相对路径", "items索引(从0起)", "题目幂等键", "说明"])
        w.writerows(issue_rows)

    per_1000 = TRIAL_SECONDS / TRIAL_CREATED * 1000
    batches = -(-counts["题目数"] // 1000)
    stats = {
        "source_files": len(files),
        "source_items": counts["题目数"],
        "items_by_stage": dict(per_stage),
        "manifest_items": manifest["total"],
        "reconciles_with_manifest": counts["题目数"] == manifest["total"],
        "structure_issues": {k: v for k, v in counts.items() if k not in ("文件数", "题目数")},
        "status_distribution": dict(status_c),
        "question_type_distribution": dict(qtype_c),
        "middle_math": dict(mid_math),
        "import_estimate": {
            "basis": "M3 全量试导基线：183,396 created / 2,419.7 s / 184 批",
            "seconds_per_1000": round(per_1000, 2),
            "batches_of_1000": batches,
            "estimated_seconds": round(batches * per_1000, 1),
            "estimated_minutes": round(batches * per_1000 / 60, 1),
        },
        "dry_run_scope": "只读 + 文件校验；未连库、未起端口、未写 dev.db",
    }
    STATS.write_text(json.dumps(stats, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(stats, ensure_ascii=False, indent=2)[:2000])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())