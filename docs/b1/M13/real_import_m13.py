"""B1 / M13 真实导入（授权后执行，2026-12-11）。

只读源题库 ``D:\\资料库\\学习资源库\\题库``，只写 ``backend/dev.db``（经真实 HTTP API），
不修改仓库代码。切片：大学（college）前 500 条，保持 ``status=pending``。

用法（先起服务，见 run_real_import.ps1）：
    python real_import_m13.py --base http://127.0.0.1:8027 --limit 500
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

BANK = Path(r"D:\资料库\学习资源库\题库\大学")
OUT_DIR = Path(r"D:\deep工作区\b1\M13")
EMAIL = "admin@local.dev"
PASSWORD = "B1-import-2026!"
SPACE_ID = "b5d64f4c509747168bb3805227fadd7a"  # dev.db 既有「本地空间」，admin 为 owner
BATCH = 100


def load_slice(limit: int, offset: int = 0) -> tuple[list[dict], list[str]]:
    items: list[dict] = []
    files: list[str] = []
    seen = 0
    for path in sorted(BANK.rglob("*.json")):
        if path.name in {"index.json", "manifest.json"}:
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        rows = payload.get("items") or []
        if not rows:
            continue
        for row in rows:
            if seen < offset:
                seen += 1
                continue
            if len(items) >= limit:
                return items, files
            items.append(row)
            seen += 1
        files.append(str(path))
        if len(items) >= limit:
            return items, files
    return items, files


def login(client: httpx.Client) -> str:
    response = client.post(
        "/api/v1/identity/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
    )
    response.raise_for_status()
    access = response.json()["access_token"]
    switched = client.post(
        "/api/v1/identity/auth/switch-space",
        json={"space_id": SPACE_ID},
        headers={"Authorization": f"Bearer {access}"},
    )
    switched.raise_for_status()
    return switched.json()["access_token"]


def post_batch(client: httpx.Client, token: str, batch_no: int, rows: list[dict]) -> dict:
    response = client.post(
        "/api/v1/questions/import",
        headers={"Authorization": f"Bearer {token}"},
        json={"idempotency_key": f"b1-m13-college-slice:{batch_no}", "items": rows},
        timeout=120.0,
    )
    response.raise_for_status()
    return response.json()


def _db_pending_college() -> int:
    """直接查 dev.db，交叉验证 API 与落库一致（只读）。"""

    import sqlite3

    path = Path(r"D:\deep工作区\projects\personal-ai-learning\backend\dev.db")
    with sqlite3.connect(path) as connection:
        row = connection.execute(
            "select count(*) from questions where stage_tag='college' and status='pending'"
        ).fetchone()
    return int(row[0])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", default="http://127.0.0.1:8027")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()

    started = time.time()
    rows, files = load_slice(args.limit, args.offset)
    if len(rows) != args.limit:
        print(f"切片不足：{len(rows)} < {args.limit}", file=sys.stderr)
        return 2
    for row in rows:
        row.pop("id", None)  # 源里的内部 id 不入库，幂等键才是身份
        row["status"] = "pending"  # B1 红线：导入后必须保持 pending

    with httpx.Client(base_url=args.base, timeout=120.0) as client:
        token = login(client)
        first: list[dict] = []
        for offset in range(0, len(rows), BATCH):
            chunk = rows[offset : offset + BATCH]
            result = post_batch(client, token, offset // BATCH, chunk)
            first.append(
                {
                    "batch": offset // BATCH,
                    "created": result["created"],
                    "duplicate": result["duplicate"],
                    "failed": result["failed"],
                    "errors": [i for i in result["items"] if i["status"] == "failed"][:3],
                }
            )
        replay: list[dict] = []
        for offset in range(0, min(len(rows), BATCH), BATCH):
            chunk = rows[offset : offset + BATCH]
            result = post_batch(client, token, offset // BATCH, chunk)
            replay.append(
                {
                    "batch": offset // BATCH,
                    "created": result["created"],
                    "duplicate": result["duplicate"],
                    "failed": result["failed"],
                }
            )

        listing = client.get(
            "/api/v1/questions/",
            params={"stage_tag": "college", "status": "pending", "limit": 1},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )
        listing.raise_for_status()
        total_pending_college = listing.json()["total"]
        sample = client.get(
            "/api/v1/questions/",
            params={"stage_tag": "college", "status": "pending", "limit": 5},
            headers={"Authorization": f"Bearer {token}"},
            timeout=60.0,
        )
        sample.raise_for_status()
        sample_items = sample.json()["items"]

    created = sum(b["created"] for b in first)
    failed = sum(b["failed"] for b in first)
    duplicates = sum(b["duplicate"] for b in first)
    report = {
        "run_at": datetime.now(timezone.utc).isoformat(),
        "database": r"backend\dev.db",
        "slice": {
            "stage_tag": "college",
            "limit": args.limit,
            "files": files,
            "idempotency_key_sample": [r["idempotency_key"] for r in rows[:3]],
            "statuses": sorted({r["status"] for r in rows}),
            "types": sorted({r["question_type"] for r in rows}),
        },
        "batches": first,
        "first_pass": {"created": created, "duplicate": duplicates, "failed": failed},
        "replay": replay,
        "replay_totals": {
            "created": sum(b["created"] for b in replay),
            "duplicate": sum(b["duplicate"] for b in replay),
            "failed": sum(b["failed"] for b in replay),
        },
        "api_visible_pending_college": total_pending_college,
        "db_pending_college": _db_pending_college(),
        "sample": [
            {
                "question_id": item["question_id"],
                "stem": item["stem"][:40],
                "status": item["status"],
                "stage_tag": item["stage_tag"],
                "subject": item["subject"],
                "scope": item["scope"],
            }
            for item in sample_items
        ],
        "elapsed_seconds": round(time.time() - started, 2),
    }
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out = OUT_DIR / "真实导入结果_20261211.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {
        k: report[k]
        for k in ("first_pass", "replay_totals", "api_visible_pending_college", "elapsed_seconds")
    }
    print(json.dumps(summary, ensure_ascii=False))
    ok = failed == 0 and created + duplicates == args.limit
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
