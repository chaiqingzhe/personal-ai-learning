"""FSRS 离线 PoC 命令行。

基本用法（在 ``backend/`` 下执行）::

    uv run python -m offline.fsrs.cli --input data/attempts.csv --out out --dry-run
    uv run python -m offline.fsrs.cli --from-sqlite dev.db --out offline/fsrs/out
    uv run python -m offline.fsrs.cli --check-isolation

退出码约定（便于 CI 断言）：

* ``0`` —— 跑通（不代表"可以启用 FSRS"，看报告里的 ``verdict``）；
* ``2`` —— 数据/依赖问题：缺 ``fsrs-optimizer``、输入缺列、时间格式非法等；
* ``1`` —— 隔离检查失败 / 未预期异常。

``--dry-run`` 的语义：**不拟合、不要求 torch/fsrs**，用 FSRS-4.5 默认参数把
整条流水线（映射 → 序列 → 校准 → 基线 → JSON）跑一遍。缺依赖时它也是唯一
能跑通的模式，且输出 JSON 里 ``guardrails.dry_run = true``、``notes`` 写明
"不得用于生产"。

**默认输出目录**：不给 ``--out`` 时写到系统临时目录下的 ``fsrs-poc-out/``，
而不是源码树里的 ``backend/offline/fsrs/out/``。原因是 PoC 产物（参数 JSON、
校准 CSV、导出 CSV）不应污染仓库，``tests/offline/test_fsrs_poc.py`` 有一条
断言 ``out/`` 只有 ``.gitkeep``。需要落盘到指定位置就显式 ``--out``。
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from . import __version__
from .dataset import (
    CARD_UNITS,
    build_sequences,
    build_sequences_from_review_log,
    detect_input_kind,
    load_attempts,
    load_review_log,
)
from .export import export_attempts_from_sqlite, write_attempts_csv
from .isolation import isolation_report
from .optimizer import INSTALL_HINT, OptimizerUnavailable
from .pipeline import DEFAULT_TEST_FRACTION, MIN_EVENTS_FOR_PERSONAL_FIT, run_poc
from .rating import SLOW_RATIO_DEFAULT
from .records import RatingMappingError, SequenceBuildResult

PROG = "python -m offline.fsrs.cli"
EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE_DATA = 2


def _backend_root() -> Path:
    """``backend/`` 根目录（cli.py 在 ``backend/offline/fsrs/``）。"""

    return Path(__file__).resolve().parents[2]


def default_out_dir() -> Path:
    """不给 ``--out`` 时的落盘位置：系统临时目录，不写源码树。"""

    return Path(tempfile.gettempdir()) / "fsrs-poc-out"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "FSRS 离线 PoC：attempt_events → rating 映射 → 校准曲线/ECE → "
            "固定间隔基线对比 → 参数 JSON（不写数据库）。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            f"  {PROG} --input attempts.csv --out offline/fsrs/out --dry-run\n"
            f"  {PROG} --from-sqlite dev.db --fit optimizer --out offline/fsrs/out\n"
            f"  {PROG} --check-isolation\n"
        ),
    )
    source = parser.add_argument_group("输入")
    source.add_argument(
        "--input",
        metavar="PATH",
        help="CSV/JSONL；attempt 形态或 review-log 形态（自动识别）",
    )
    source.add_argument(
        "--from-sqlite",
        metavar="DB",
        help="直接从 SQLite 的 attempt_events 只读导出（只读，不写库）",
    )
    source.add_argument("--space-id", default=None, help="--from-sqlite 时过滤 space")
    source.add_argument("--user-id", default=None, help="--from-sqlite 时过滤 user")
    source.add_argument("--limit", type=int, default=None, help="--from-sqlite 时限制条数")

    output = parser.add_argument_group("输出")
    output.add_argument(
        "--out",
        metavar="DIR",
        default=None,
        help="输出目录（默认：系统临时目录下的 fsrs-poc-out，不写源码树）",
    )
    output.add_argument("--no-write", action="store_true", help="只打印摘要，不写文件")
    output.add_argument("--json", action="store_true", help="把参数 JSON 打到 stdout")

    fitting = parser.add_argument_group("拟合")
    fitting.add_argument(
        "--fit",
        choices=("optimizer", "auto", "builtin", "none"),
        default="optimizer",
        help=(
            "optimizer=必须装 fsrs-optimizer（默认，缺依赖退出码 2）；"
            "auto=缺依赖时回落纯 Python 拟合；builtin=强制纯 Python；none=默认参数"
        ),
    )
    fitting.add_argument(
        "--dry-run",
        action="store_true",
        help="演示流程：不拟合、不要求 fsrs/torch，用 FSRS-4.5 默认参数跑通",
    )
    fitting.add_argument(
        "--passes", type=int, default=2, help="builtin 拟合的坐标下降轮数（默认 2）"
    )
    fitting.add_argument(
        "--cross-check-upstream",
        action="store_true",
        help=(
            "与官方 py-fsrs(6.x) 对拍自研核（需在离线 venv 安装 fsrs，"
            "requirements-offline.txt 已登记）；上游缺失时报告写 unavailable，"
            "不影响自研主流程"
        ),
    )

    mapping = parser.add_argument_group("映射与评估")
    mapping.add_argument(
        "--card-unit",
        choices=CARD_UNITS,
        default="kp",
        help="卡片粒度：kp=按知识点（默认，缺 kp 退回题目）；question=按题目",
    )
    mapping.add_argument(
        "--session-window",
        type=float,
        default=600.0,
        help="同卡会话合并窗口（秒，默认 600；0 表示不合并）",
    )
    mapping.add_argument(
        "--slow-ratio",
        type=float,
        default=SLOW_RATIO_DEFAULT,
        help=f"耗时异常倍数（默认 {SLOW_RATIO_DEFAULT}× 用户中位数）",
    )
    mapping.add_argument(
        "--e6-policy",
        choices=("exclude", "good"),
        default="exclude",
        help="E6（项目/实践）处置：exclude=排除（默认）；good=按对错映射",
    )
    mapping.add_argument(
        "--test-fraction", type=float, default=DEFAULT_TEST_FRACTION, help="测试卡片占比"
    )
    mapping.add_argument("--n-bins", type=int, default=10, help="校准分箱数")
    mapping.add_argument(
        "--min-events",
        type=int,
        default=MIN_EVENTS_FOR_PERSONAL_FIT,
        help=f"个人参数拟合门槛（默认 {MIN_EVENTS_FOR_PERSONAL_FIT}）",
    )
    mapping.add_argument(
        "--desired-retention",
        type=float,
        default=None,
        metavar="P",
        help=(
            "目标保持率（默认 0.9；生产从 spaces.settings.scheduler_poc.desired_retention "
            "读取，不硬编码）"
        ),
    )

    misc = parser.add_argument_group("其它")
    misc.add_argument(
        "--check-isolation",
        action="store_true",
        help=(
            "只做隔离检查（app/migrations/alembic/scripts 不得 import "
            "torch/fsrs/offline；生产依赖清单不得含它们）"
        ),
    )
    misc.add_argument("--quiet", action="store_true", help="只输出错误")
    misc.add_argument("--version", action="version", version=f"{PROG} {__version__}")
    return parser


def _load(args: argparse.Namespace) -> tuple[SequenceBuildResult, str]:
    """按输入来源构造序列；返回 ``(result, 描述)``。"""

    if args.input and args.from_sqlite:
        raise RatingMappingError("--input 与 --from-sqlite 只能二选一")
    if not args.input and not args.from_sqlite:
        raise RatingMappingError("必须提供 --input 或 --from-sqlite（或用 --check-isolation）")

    if args.from_sqlite:
        rows = export_attempts_from_sqlite(
            args.from_sqlite,
            space_id=args.space_id,
            user_id=args.user_id,
            limit=args.limit,
        )
        if not rows:
            raise RatingMappingError(
                "attempt_events 里没有匹配的行；检查 --space-id/--user-id 或库是否已 seed"
            )
        build = build_sequences(
            rows,
            card_unit=args.card_unit,
            session_window_seconds=args.session_window,
            slow_ratio=args.slow_ratio,
            e6_policy=args.e6_policy,
        )
        description = f"sqlite:{args.from_sqlite}（{len(rows)} 条 attempt_events）"
        if not args.no_write:
            target = Path(args.out) / "attempts_export.csv"
            write_attempts_csv(rows, target)
            description += f" -> {target}"
        return build, description

    path = Path(args.input)
    kind = detect_input_kind(path)
    if kind == "attempts":
        rows = load_attempts(path)
        build = build_sequences(
            rows,
            card_unit=args.card_unit,
            session_window_seconds=args.session_window,
            slow_ratio=args.slow_ratio,
            e6_policy=args.e6_policy,
        )
        return build, f"{path}（attempt 形态，{len(rows)} 行）"

    records = load_review_log(path)
    build = build_sequences_from_review_log(
        records, session_window_seconds=args.session_window
    )
    return build, f"{path}（review-log 形态，{len(records)} 行）"


def _print_isolation() -> int:
    report = isolation_report(_backend_root())
    if report["ok"]:
        imports = report["imports"]
        by_root = imports["by_root"]
        scope = " + ".join(
            f"{Path(root).name}/** {count} 个文件" for root, count in by_root.items()
        )
        print(
            "[offline-fsrs] 隔离检查通过："
            f"{scope}共 {imports['files_checked']} 个文件无 torch/fsrs/offline import；"
            "pyproject/uv.lock 无 torch/fsrs；Dockerfile 未引用 requirements-offline.txt；"
            ".dockerignore 已排除 offline/ 与 requirements-*.txt；"
            "requirements-offline.txt 按真实依赖行声明 fsrs 与 torch。"
        )
        return EXIT_OK
    print("[offline-fsrs] 隔离检查失败：", file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False, indent=2), file=sys.stderr)
    return EXIT_ERROR


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.check_isolation:
        return _print_isolation()

    if args.out is None:
        args.out = str(default_out_dir())

    try:
        build, description = _load(args)
    except (FileNotFoundError, RatingMappingError, RuntimeError, ValueError) as exc:
        print(f"[offline-fsrs] 输入错误：{exc}", file=sys.stderr)
        return EXIT_USAGE_DATA

    if not args.quiet:
        print(f"[offline-fsrs] 输入：{description}")
        stats = build.stats
        print(
            "[offline-fsrs] 序列："
            f"{stats.get('cards', 0)} 张卡 / {stats.get('kept_records', 0)} 条记录 "
            f"（丢弃重复 {stats.get('dropped_duplicates', 0)}，"
            f"会话合并 {stats.get('merged_sessions', 0)}，"
            f"E6 排除 {stats.get('excluded_e6', 0)}）"
        )

    if build.review_count < 2:
        print(
            "[offline-fsrs] 记录太少：每张卡至少需要 2 条复习才能算校准指标",
            file=sys.stderr,
        )
        return EXIT_USAGE_DATA

    try:
        result = run_poc(
            build.sequences,
            out_dir=args.out,
            fit_mode=args.fit,
            dry_run=args.dry_run,
            desired_retention=(
                0.9 if args.desired_retention is None else args.desired_retention
            ),
            desired_retention_source=(
                "cli-default" if args.desired_retention is None else "cli"
            ),
            n_bins=args.n_bins,
            test_fraction=args.test_fraction,
            min_events=args.min_events,
            build_stats=build.stats,
            write_outputs=not args.no_write,
            cross_check_upstream=args.cross_check_upstream,
        )
    except OptimizerUnavailable as exc:
        print(f"[offline-fsrs] {exc}", file=sys.stderr)
        print(
            "[offline-fsrs] 提示：加 --dry-run 可在没有 fsrs-optimizer/torch 的机器上跑通流程；"
            "或加 --fit builtin 使用纯 Python 兜底拟合。",
            file=sys.stderr,
        )
        return EXIT_USAGE_DATA
    except (RatingMappingError, ValueError) as exc:
        print(f"[offline-fsrs] 处理失败：{exc}", file=sys.stderr)
        return EXIT_USAGE_DATA

    if not args.quiet:
        print(result.summary)
        if result.params_path:
            print(f"[offline-fsrs] 参数 JSON：{result.params_path}")
        if result.calibration_path:
            print(f"[offline-fsrs] 校准曲线 CSV：{result.calibration_path}")

    if args.json:
        print(json.dumps(result.payload, ensure_ascii=False, indent=2))

    return EXIT_OK


def main_with_guard(argv: Sequence[str] | None = None) -> int:  # pragma: no cover
    """给 ``__main__`` 用：未预期异常映射到退出码 1，且打印安装提示上下文。"""

    try:
        return main(argv)
    except SystemExit:
        raise
    except OptimizerUnavailable as exc:  # pragma: no cover - main 已捕获
        print(f"[offline-fsrs] {exc}\n{INSTALL_HINT}", file=sys.stderr)
        return EXIT_USAGE_DATA
    except Exception as exc:  # noqa: BLE001
        print(f"[offline-fsrs] 未预期异常：{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main_with_guard())