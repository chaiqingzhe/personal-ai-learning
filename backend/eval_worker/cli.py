"""eval_worker 命令行入口。

用法::

    cd backend
    python -m eval_worker --check-backends          # 只看依赖可用性
    python -m eval_worker --enable --report /tmp/calibration.json
    python -m eval_worker --enable --space-id <uuid> --mode space
    python -m eval_worker --enable --model py-edmine --dry-run

开关：默认读 ``APP_CALIBRATION_ENABLED``（默认 false）。``--enable`` 只对
本次进程生效，等价于把该环境变量设为 true。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence

from eval_worker.config import (
    DEFAULT_MAX_RECORDS,
    DEFAULT_MIN_ATTEMPTS,
    DEFAULT_MIN_USERS,
    DEFAULT_MODEL,
    MODEL_CHOICES,
    MODES,
    ConfigError,
    WorkerConfig,
)
from eval_worker.models.registry import describe_backends
from eval_worker.service import RunReport, run_calibration

logger = logging.getLogger("eval_worker")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m eval_worker",
        description=(
            "独立标定服务：只读已判分独立作答，用 py-irt / edmine / fsrs-optimizer "
            "估计题目难度并回写 calibration_params。默认降级（不写库）。"
        ),
        epilog=(
            "数据口径：E1/E4/E5、未看答案、非测试账号、published；"
            "public 模式只标定公共题，space 模式严格空间隔离。"
            "样本不足阈值默认 50 条独立作答/题（APP_CALIBRATION_MIN_ATTEMPTS）。"
        ),
    )
    parser.add_argument("--database-url", default=None, help="默认 APP_DATABASE_URL")
    parser.add_argument(
        "--model",
        default=None,
        choices=MODEL_CHOICES,
        help=f"默认 {DEFAULT_MODEL}（别名：edmine / fsrs-optimizer）",
    )
    parser.add_argument("--mode", default=None, choices=MODES, help="默认 public")
    parser.add_argument("--space-id", default=None, help="space 模式必填")
    parser.add_argument(
        "--min-attempts",
        type=int,
        default=None,
        help=f"单题最少独立作答条数（默认 {DEFAULT_MIN_ATTEMPTS}）",
    )
    parser.add_argument(
        "--min-users",
        type=int,
        default=None,
        help=f"单题最少不同账号数（默认 {DEFAULT_MIN_USERS}）",
    )
    parser.add_argument(
        "--max-records",
        type=int,
        default=None,
        help=f"单次导出行数上限（默认 {DEFAULT_MAX_RECORDS}）",
    )
    parser.add_argument("--epochs", type=int, default=None, help="训练轮数（默认 1500）")
    parser.add_argument(
        "--enable",
        action="store_true",
        help="本次运行强制开启回写（等价 APP_CALIBRATION_ENABLED=true）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只拟合、不写库")
    parser.add_argument("--report", default=None, help="把运行报告写成 JSON")
    parser.add_argument(
        "--check-backends",
        action="store_true",
        help="打印后端可用性与版本探测结果后退出",
    )
    parser.add_argument("--quiet", action="store_true", help="只输出错误与报告路径")
    return parser


def _config_from_args(args: argparse.Namespace) -> WorkerConfig:
    overrides: dict[str, Any] = {}
    for key in (
        "database_url",
        "model",
        "mode",
        "space_id",
        "min_attempts",
        "min_users",
        "max_records",
        "epochs",
    ):
        value = getattr(args, key)
        if value is not None:
            overrides[key] = value
    if args.enable:
        overrides["calibration_enabled"] = True
    return WorkerConfig.from_env(**overrides).validate()


def _print_summary(report: RunReport) -> None:
    counts = report.counts
    print(
        f"status={report.status} reason={report.reason or '-'} "
        f"mode={report.mode} model={report.model} "
        f"version={report.model_version or '-'} "
        f"responses={counts.get('responses', 0)} "
        f"questions={counts.get('questions', 0)} "
        f"eligible={counts.get('eligible_questions', 0)} "
        f"written={counts.get('written', 0)} "
        f"unchanged={counts.get('unchanged', 0)} "
        f"skipped={counts.get('skipped', 0)} "
        f"elapsed={report.duration_ms:.1f}ms"
    )
    for item in report.items:
        if item.get("write_action") == "written" or item.get("valid"):
            print(
                "  {qid}  b={b}  n={n}  users={u}  {action}".format(
                    qid=item.get("question_id"),
                    b=item.get("difficulty"),
                    n=item.get("sample_size"),
                    u=item.get("user_count"),
                    action=item.get("write_action") or item.get("reason") or "",
                )
            )
    for warning in report.warnings:
        print(f"  warning: {warning}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.check_backends:
        print(json.dumps(describe_backends(), ensure_ascii=False, indent=2))
        return 0

    logging.basicConfig(
        level=logging.WARNING if args.quiet else logging.INFO,
        format="%(levelname)s %(name)s: %(message)s",
    )

    try:
        config = _config_from_args(args)
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        return 1

    try:
        report = asyncio.run(run_calibration(config))
    except Exception as exc:  # noqa: BLE001 - CLI 只输出一行可读原因
        message = (str(exc) or type(exc).__name__).splitlines()[0]
        print(f"标定失败：{message}", file=sys.stderr)
        return 1

    if not args.quiet:
        _print_summary(report)

    if args.report:
        out_path = Path(args.report)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"报告已写入 {out_path}")
    return 0


__all__ = ["build_parser", "main"]
