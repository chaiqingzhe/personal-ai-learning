"""Apply/revert an explicit question→knowledge-point mapping plan.

This is the operator entry point for Wave 2-E: after a small batch of questions
is imported, run one plan file to fill ``questions.knowledge_point_ids`` without
guessing. The plan is JSON::

    {
      "source": "internal-seed:middle-math-linear-function-v1",
      "stage_tag": "middle",
      "subject": "math",
      "graph_version": "internal-seed-2026.12",
      "targets": {"import_batch": "wave2e-demo"},
      "entries": {
        "wave2e-demo:0": ["middle.math.linear_function.definition"],
        "wave2e-demo:1": ["middle.math.linear_function.slope"],
        "wave2e-demo:2": []
      }
    }

``entries`` must cover every targeted question; a question without an entry is
explicitly marked ``unmapped`` with reason ``not_in_plan``. Empty ``node_codes``
means “cannot determine” and is also recorded as ``unmapped``.

Examples (run from ``backend/``)::

    uv run python -m scripts.map_question_knowledge --plan plan.json --dry-run
    uv run python -m scripts.map_question_knowledge --plan plan.json
    uv run python -m scripts.map_question_knowledge --plan plan.json --revert

Exit codes: ``0`` success, ``2`` bad plan/input, ``1`` unexpected failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from uuid import UUID, uuid4

from app.kernel.config.settings import Settings
from app.kernel.contracts.context import RequestContext
from app.kernel.db.database import Database
from app.kernel.errors import AppError
from app.modules.knowledge.service import SqlKnowledgeGraphService
from app.modules.questions.knowledge_mapping import (
    QuestionKnowledgeMapper,
    load_mapping_plan,
)

logger = logging.getLogger("questions.map_knowledge")

PROG = "python -m scripts.map_question_knowledge"

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_BAD_INPUT = 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description=(
            "按显式计划为导入题批量写 questions.knowledge_point_ids；"
            "幂等、可撤销、公共题只映射公共节点，空间题只映射本空间课程节点。"
        ),
    )
    parser.add_argument("--plan", required=True, help="映射计划 JSON 文件")
    parser.add_argument(
        "--space-id",
        default=None,
        help="空间 id；处理空间题时必须给出，公共题可省略（只看公共节点）",
    )
    parser.add_argument(
        "--user-id",
        default=None,
        help="操作者 id；默认生成一个仅用于审计的临时 id",
    )
    parser.add_argument(
        "--database-url",
        default=None,
        help="覆盖 Settings.database_url（测试/离线库使用）",
    )
    parser.add_argument("--revert", action="store_true", help="撤销本计划写入的映射")
    parser.add_argument("--dry-run", action="store_true", help="只计算报告，不写库")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="允许覆盖题目上已有的人工映射（默认保留并跳过）",
    )
    parser.add_argument("--json", action="store_true", help="输出 JSON 报告")
    parser.add_argument("--quiet", action="store_true", help="失败时不打印堆栈")
    return parser


async def _run(args: argparse.Namespace) -> dict:
    plan = load_mapping_plan(args.plan)
    settings = Settings()
    database = Database(args.database_url or settings.database_url)
    try:
        knowledge = SqlKnowledgeGraphService(database)
        mapper = QuestionKnowledgeMapper(database, knowledge)
        ctx = RequestContext(
            user_id=UUID(args.user_id) if args.user_id else uuid4(),
            space_id=UUID(args.space_id) if args.space_id else None,
            role="admin",
            request_id=f"map-question-knowledge:{uuid4()}",
            trace_id=str(uuid4()),
        )
        report = await mapper.apply(
            ctx,
            plan,
            dry_run=args.dry_run,
            revert=args.revert,
            overwrite=args.overwrite,
        )
        return report.as_dict()
    finally:
        await database.dispose()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")

    args = build_parser().parse_args(argv)
    try:
        payload = asyncio.run(_run(args))
    except (AppError, ValueError) as exc:
        print(f"计划或参数无效：{exc}", file=sys.stderr)
        return EXIT_BAD_INPUT
    except Exception as exc:  # noqa: BLE001 - CLI boundary
        if args.quiet:
            print(f"映射失败：{exc}", file=sys.stderr)
        else:
            logger.exception("question knowledge mapping 异常退出")
        return EXIT_FAILURE

    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        counts = payload["counts"]
        prefix = "dry-run（未写库）" if payload["dry_run"] else "映射完成"
        suffix = " / 已撤销" if payload["reverted"] else ""
        print(f"{prefix}{suffix}")
        print(f"  source={payload['plan_source']}")
        print(
            "  scanned={scanned} mapped={mapped} unchanged={unchanged} "
            "unmapped={unmapped} skipped={skipped} reverted={reverted}".format(
                **counts
            )
        )
        for item in payload["items"]:
            if item["status"] in {"unmapped", "skipped"}:
                print(
                    f"  - {item['question_id']} [{item['status']}] "
                    f"{item['reason'] or ''}"
                )
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
