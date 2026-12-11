#!/usr/bin/env python3
"""一键给个人 AI 学习系统装内容：题库导入 + 资料上传解析 + 混合检索验证。

只用标准库（urllib / json / base64），可以直接拷到任何一台能访问后端的机器上跑。

典型用法::

    # 1) 先干跑，看看会导什么
    python docs/examples/build_content.py --dry-run

    # 2) 真跑：导入示例题库 + 上传 docs/examples/materials 下的资料
    python docs/examples/build_content.py \
        --questions docs/examples/questions.college-math.sample.json \
        --materials docs/examples/materials \
        --search 极限

    # 3) 换成自己的数据
    python docs/examples/build_content.py \
        --base-url http://192.168.4.1:8084/api/v1 \
        --email admin@local.lan --password '***' \
        --questions my-questions.json --materials ./my-materials

认证流程与前端一致：``POST /identity/auth/login`` → ``GET /identity/auth/me``
→ ``POST /identity/auth/switch-space``（业务接口只认 token 里的 space）。
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import mimetypes
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "http://192.168.4.1:8084/api/v1"
TEXT_SUFFIXES = {
    ".txt",
    ".md",
    ".markdown",
    ".rst",
    ".csv",
    ".json",
    ".yaml",
    ".yml",
    ".tex",
    ".log",
}
TEXT_MIME = {
    ".md": "text/markdown",
    ".markdown": "text/markdown",
    ".txt": "text/plain",
    ".rst": "text/x-rst",
    ".csv": "text/csv",
    ".json": "application/json",
    ".yaml": "application/x-yaml",
    ".yml": "application/x-yaml",
    ".tex": "text/x-tex",
    ".log": "text/plain",
}


class Api:
    def __init__(self, base_url: str, timeout: float = 60.0) -> None:
        self.base = base_url.rstrip("/")
        self.timeout = timeout
        self.token: str | None = None

    def call(
        self,
        method: str,
        path: str,
        body: Any | None = None,
        *,
        timeout: float | None = None,
    ) -> tuple[int, Any]:
        data = None
        headers = {"accept": "application/json"}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["content-type"] = "application/json; charset=utf-8"
        if self.token:
            headers["authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                raw = response.read().decode("utf-8", "replace")
                return response.status, (json.loads(raw) if raw.strip() else None)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", "replace")
            try:
                payload: Any = json.loads(raw)
            except json.JSONDecodeError:
                payload = raw
            return exc.code, payload
        except urllib.error.URLError as exc:
            raise SystemExit(f"无法连接 {self.base}：{exc.reason}") from exc


def login(api: Api, email: str, password: str) -> dict[str, Any]:
    status, payload = api.call(
        "POST", "/identity/auth/login", {"email": email, "password": password}, timeout=30
    )
    if status != 200:
        raise SystemExit(f"登录失败（{status}）：{payload}")
    api.token = payload["access_token"]
    return payload


def pick_space(api: Api, space_id: str | None) -> dict[str, Any]:
    status, me = api.call("GET", "/identity/auth/me")
    spaces = (me or {}).get("spaces") or []
    if status != 200 or not spaces:
        raise SystemExit(f"读取账号空间失败（{status}）：{me}")
    chosen = None
    for entry in spaces:
        if space_id is None or entry["space"]["space_id"] == space_id:
            chosen = entry
            break
    if chosen is None:
        raise SystemExit(f"该账号没有空间 {space_id}；可选：{[e['space']['space_id'] for e in spaces]}")
    status, token = api.call(
        "POST", "/identity/auth/switch-space", {"space_id": chosen["space"]["space_id"]}
    )
    if status != 200:
        raise SystemExit(f"切换空间失败（{status}）：{token}")
    api.token = token["access_token"]
    return chosen


def load_items(path: str, *, scope: str, stage: str) -> list[dict[str, Any]]:
    with open(path, encoding="utf-8") as handle:
        payload = json.load(handle)
    if isinstance(payload, dict):
        payload = payload.get("items")
    if not isinstance(payload, list) or not payload:
        raise SystemExit(f"{path} 里没有 items 数组")
    items: list[dict[str, Any]] = []
    for index, raw in enumerate(payload, start=1):
        if not isinstance(raw, dict):
            raise SystemExit(f"{path} 第 {index} 条不是对象")
        item = dict(raw)
        item.setdefault("scope", scope)
        item.setdefault("stage_tag", stage)
        item.setdefault("idempotency_key", f"{os.path.basename(path)}#{index}")
        items.append(item)
    return items


def import_questions(api: Api, items: list[dict[str, Any]], dry_run: bool) -> dict[str, Any]:
    preview = [
        {
            "scope": item.get("scope"),
            "stage_tag": item.get("stage_tag"),
            "question_type": item.get("question_type"),
            "stem": str(item.get("stem", ""))[:40],
        }
        for item in items
    ]
    if dry_run:
        print(f"[dry-run] 将导入 {len(items)} 道题：")
        for row in preview:
            print("   ", row)
        return {"created": 0, "duplicate": 0, "failed": 0, "dry_run": True}

    status, result = api.call("POST", "/questions/import", {"items": items})
    if status != 200:
        raise SystemExit(f"导入失败（{status}）：{result}")
    print(
        f"题库导入：created={result['created']} duplicate={result['duplicate']} "
        f"failed={result['failed']}"
    )
    for item in result.get("items", []):
        if item.get("status") == "failed":
            print(f"   ! 第 {item['index']} 条失败：{item.get('error')}")
    return result


def iter_material_files(root: str) -> list[str]:
    if os.path.isfile(root):
        return [root]
    collected: list[str] = []
    for current, _dirs, files in os.walk(root):
        for name in files:
            if os.path.splitext(name)[1].lower() in TEXT_SUFFIXES:
                collected.append(os.path.join(current, name))
    return sorted(collected)


def upload_material(api: Api, path: str, *, space_root: str, dry_run: bool) -> dict[str, Any] | None:
    suffix = os.path.splitext(path)[1].lower()
    mime = TEXT_MIME.get(suffix) or mimetypes.guess_type(path)[0] or "text/plain"
    name = os.path.relpath(path, space_root) if os.path.isdir(space_root) else os.path.basename(path)
    with open(path, "rb") as handle:
        content = handle.read()
    payload = {
        "name": name,
        "mime": mime,
        "content_base64": base64.b64encode(content).decode("ascii"),
        "metadata": {"origin": "build_content.py", "source_path": path},
    }
    if dry_run:
        print(f"[dry-run] 将上传 {name}（{len(content)} 字节，{mime}）")
        return None

    status, document = api.call("POST", "/ingestion/documents", payload, timeout=120)
    if status not in (200, 201):
        print(f"   ! 上传失败（{status}）：{document}")
        return None
    print(
        f"资料上传：{name} → document={document['id'][:8]} "
        f"status={document['status']} reused={document.get('reused')}"
    )
    return document


def parse_document(api: Api, document: dict[str, Any], timeout_s: float) -> dict[str, Any] | None:
    if document.get("status") == "parsed":
        print("   已解析过，跳过")
        return None
    status, task = api.call(
        "POST", f"/ingestion/documents/{document['id']}/parse", {}, timeout=60
    )
    if status != 202:
        print(f"   ! 入队失败（{status}）：{task}")
        return None
    task_id = task["task_id"]
    deadline = time.time() + timeout_s
    current: dict[str, Any] = task
    while time.time() < deadline:
        status, current = api.call("GET", f"/ingestion/parse-tasks/{task_id}")
        if status != 200:
            print(f"   ! 查询任务失败（{status}）：{current}")
            return None
        if current["status"] in {"succeeded", "failed", "cancelled"}:
            break
        time.sleep(1.0)
    summary = (current.get("payload") or {}).get("result_summary") or {}
    print(
        f"   解析任务：status={current['status']} channel={current['channel']} "
        f"chunks={summary.get('chunk_count')} err={current.get('last_error')}"
    )
    return current


def search(api: Api, query: str, top_k: int = 3) -> None:
    status, result = api.call(
        "POST", "/ingestion/retrieval/search", {"query": query, "top_k": top_k}
    )
    if status != 200:
        raise SystemExit(f"检索失败（{status}）：{result}")
    routes = result.get("routes") or {}
    print(f"检索「{query}」：命中 {len(result.get('chunks') or [])} 块，cached={result.get('cached')}")
    for route in ("keyword", "vector", "metadata"):
        info = routes.get(route) or {}
        print(f"   route {route}: {info.get('status')} {info.get('reason') or ''}".rstrip())
    for chunk in result.get("chunks") or []:
        text = " ".join(str(chunk.get("content", "")).split())
        print(f"   - [{chunk.get('score', 0):.4f}] {text[:90]}")


def main() -> int:
    parser = argparse.ArgumentParser(description="给 PAL 装题库与资料（幂等，可重复跑）")
    parser.add_argument("--base-url", default=os.environ.get("PAL_BASE_URL", DEFAULT_BASE_URL))
    parser.add_argument("--email", default=os.environ.get("PAL_EMAIL", "admin@local.lan"))
    parser.add_argument(
        "--password",
        default=os.environ.get("PAL_PASSWORD"),
        help="不传则读环境变量 PAL_PASSWORD，最后交互式输入",
    )
    parser.add_argument("--space", default=os.environ.get("PAL_SPACE_ID"), help="space UUID，默认取第一个")
    parser.add_argument("--scope", default="public", choices=["public", "space", "personal"])
    parser.add_argument("--stage", default=None, help="默认取 space 的 stage_tag")
    parser.add_argument("--questions", action="append", default=[], help="题库 JSON 文件（可多次）")
    parser.add_argument("--materials", action="append", default=[], help="资料目录或文件（可多次）")
    parser.add_argument("--search", default=None, help="导入后跑的检索语句")
    parser.add_argument("--skip-questions", action="store_true")
    parser.add_argument("--skip-materials", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--timeout", type=float, default=120.0, help="单个解析任务等待秒数")
    args = parser.parse_args()

    password = args.password or getpass.getpass(f"{args.email} 的密码：")
    api = Api(args.base_url)
    login(api, args.email, password)
    chosen = pick_space(api, args.space)
    space = chosen["space"]
    stage = args.stage or space["stage_tag"]
    print(
        f"已登录 {args.email}，空间={space['name']}（{space['space_id']}）"
        f" 学段={space['stage_tag']} 角色={chosen.get('role')}"
    )
    if args.scope == "public" and chosen.get("role") not in {"owner", "admin"}:
        print("   ! 当前角色不是 owner/admin，public 题会被后端拒绝；改用 --scope space 或 personal")

    if not args.skip_questions:
        for path in args.questions:
            items = load_items(path, scope=args.scope, stage=stage)
            import_questions(api, items, args.dry_run)

    if not args.skip_materials:
        for root in args.materials:
            files = iter_material_files(root)
            if not files:
                print(f"   ! {root} 下没有可解析的文本资料（支持 {sorted(TEXT_SUFFIXES)}）")
                continue
            for path in files:
                document = upload_material(api, path, space_root=root, dry_run=args.dry_run)
                if document is not None:
                    parse_document(api, document, args.timeout)

    if args.search:
        search(api, args.search)
    print("完成。")
    return 0


if __name__ == "__main__":
    sys.exit(main())