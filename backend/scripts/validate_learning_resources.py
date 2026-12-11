#!/usr/bin/env python3
"""A1 学习资源包校验/提交 CLI。

用法（在 ``backend/`` 下）::

    python scripts/validate_learning_resources.py snapshot \
        --package ../学习资源库/题库 --out /tmp/manifest.json [--rights /tmp/rights.json]

    python scripts/validate_learning_resources.py validate \
        --package ../学习资源库/题库 --manifest /tmp/manifest.json \
        --out /tmp/a1-report --limit 50 --progress /tmp/a1-progress.json

    python scripts/validate_learning_resources.py submit \
        --report /tmp/a1-report/report.json --base-url http://127.0.0.1:8000/api/v1 \
        --token "$PAL_TOKEN" --batch-size 20 --progress /tmp/a1-submit.json

``snapshot`` 只读资源包、生成可冻结 manifest（无网络/无 DB）；``validate`` 无凭据、
无网络、无 DB，只读输入包并写 ``--out`` 与 ``--progress``，退出码：输入不可用
（manifest 缺失/校验和不符/JSON 非法）2，否则 0。
``submit`` 才联网，只调用 ``POST /questions/import``，不做发布；失败批次写进
progress，重跑只补缺。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.modules.questions.resource_package import (  # noqa: E402
    ACCEPTED_ITEMS_FILENAME,
    ManifestError,
    SnapshotError,
    SubmitError,
    build_snapshot,
    submit_assets,
    validate_package,
)

EXIT_OK = 0
EXIT_SUBMIT_PARTIAL = 1
EXIT_INPUT_UNUSABLE = 2


def _cmd_snapshot(args: argparse.Namespace) -> int:
    try:
        result = build_snapshot(
            args.package, args.out, rights_path=args.rights
        )
    except SnapshotError as exc:
        print(f"输入不可用：{exc}", file=sys.stderr)
        return EXIT_INPUT_UNUSABLE
    stages = " ".join(
        f"{stage}={result.stage_counts.get(stage, 0)}"
        for stage in ("middle", "college")
    )
    print(
        f"files={result.files} items={result.items} sources={result.sources} "
        f"snapshot_id={result.snapshot_id}"
    )
    print(f"stages: {stages}")
    if result.file_errors:
        print(
            "file_errors="
            + ", ".join(f"{path}:{err}" for path, err in result.file_errors.items()),
            file=sys.stderr,
        )
    if result.warnings:
        print(f"warnings={len(result.warnings)}", file=sys.stderr)
    print(f"manifest: {result.manifest_path}")
    return EXIT_OK


def _cmd_validate(args: argparse.Namespace) -> int:
    try:
        result = validate_package(
            args.package,
            args.manifest,
            args.out,
            limit=args.limit,
            progress_path=args.progress,
        )
    except ManifestError as exc:
        print(f"输入不可用：{exc}", file=sys.stderr)
        return EXIT_INPUT_UNUSABLE
    counts = result.report["counts"]
    print(
        "input={input} accepted={accepted} quarantined={quarantined} "
        "duplicate={duplicate} unmapped={unmapped}".format(**counts)
    )
    print(f"report: {result.report_path}")
    print(f"accepted_items: {result.assets_path}")
    if not result.input_ok:
        bad = [
            f"{item['path']}:{item['status']}"
            for item in result.report["files_checksums"]
            if item["status"] != "ok"
        ]
        print("输入文件不可用：" + ", ".join(bad), file=sys.stderr)
        return EXIT_INPUT_UNUSABLE
    return EXIT_OK


def _cmd_submit(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    assets_path = Path(args.assets) if args.assets else report_path.parent / ACCEPTED_ITEMS_FILENAME
    if not report_path.is_file():
        print(f"输入不可用：report 不存在：{report_path}", file=sys.stderr)
        return EXIT_INPUT_UNUSABLE
    token = args.token or os.environ.get("PAL_TOKEN", "")
    try:
        summary = submit_assets(
            assets_path,
            base_url=args.base_url,
            token=token,
            batch_size=args.batch_size,
            progress_path=args.progress,
        )
    except SubmitError as exc:
        print(f"输入不可用：{exc}", file=sys.stderr)
        return EXIT_INPUT_UNUSABLE
    print(
        "batches={batches} done={done_batches} failed_batches={failed_batches} "
        "created={created} duplicate={duplicate} failed={failed}".format(**summary)
    )
    if summary["failed_batches"]:
        print(
            "存在失败批次，已写入 progress；重跑同一命令只补缺。",
            file=sys.stderr,
        )
        return EXIT_SUBMIT_PARTIAL
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="A1 学习资源包离线校验 / 候选导入（不发布）"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    snapshot = sub.add_parser("snapshot", help="扫描资源包生成可冻结 manifest（只读）")
    snapshot.add_argument("--package", required=True, help="资源包根目录（只读）")
    snapshot.add_argument("--out", required=True, help="输出 manifest.json 路径（包外）")
    snapshot.add_argument(
        "--rights", default=None, help="人工核验声明 JSON（source_id → 覆盖字段）"
    )
    snapshot.set_defaults(func=_cmd_snapshot)

    validate = sub.add_parser("validate", help="离线校验资源包（无凭据/无网络/无 DB）")
    validate.add_argument("--package", required=True, help="资源包根目录（只读）")
    validate.add_argument("--manifest", required=True, help="manifest.json 路径")
    validate.add_argument("--out", required=True, help="报告与 accepted 资产输出目录")
    validate.add_argument("--limit", type=int, default=None, help="只处理前 N 个文件")
    validate.add_argument("--progress", default=None, help="断点进度文件（原子写）")
    validate.set_defaults(func=_cmd_validate)

    submit = sub.add_parser("submit", help="把 accepted 资产按批次提交（需要网络）")
    submit.add_argument("--report", required=True, help="validate 产出的 report.json")
    submit.add_argument("--assets", default=None, help="accepted_items.jsonl 路径")
    submit.add_argument("--base-url", required=True, help="例如 http://127.0.0.1:8000/api/v1")
    submit.add_argument("--token", default=None, help="Bearer token（默认读 PAL_TOKEN）")
    submit.add_argument("--batch-size", type=int, default=20)
    submit.add_argument("--progress", default=None, help="提交断点进度文件")
    submit.set_defaults(func=_cmd_submit)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "validate" and args.limit is not None and args.limit < 0:
        parser.error("--limit 不能为负数")
    if args.command == "submit" and args.batch_size <= 0:
        parser.error("--batch-size 必须大于 0")
    try:
        return int(args.func(args))
    except KeyboardInterrupt:  # pragma: no cover - 交互中断
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
