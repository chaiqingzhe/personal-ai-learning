"""每日闭环：学参数 → 产推断 → 收尾 stale（一条命令跑完三段）。

Usage（在 ``backend/`` 下）::

    APP_DATABASE_URL=sqlite+aiosqlite:///./app.db \
        python -m scripts.cognitive_daily --dry-run

    python -m scripts.cognitive_daily              # 真正写库 + 更新参数文件

顺序与理由：

1. **learn（默认关闭，需 AL2 授权）**：用截至今天的事件重估 ``min_support``
   与校准器。任务书 1.2 规定 AL2 需项目负责人明确授权，因此本步**默认不执行**；
   必须同时满足「``APP_COGNITIVE_LEARNING_ENABLED=1``」与「传 ``--enable-learning``」
   才会真正拟合。
2. **daily**：用（可能是新的）参数产行为规律 / 变化信号，检出漂移则置 stale
3. **recompute**：把上一轮留下的 stale 重算——新 active + 旧 superseded

三段都不删记录、都不写业务表；整轮失败只影响本轮，下一轮自动重来。
调度复用现有机制（cron / ARQ / DB 轮询），**不新增队列**。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

import app.modules.attempts.models  # noqa: F401,E402  注册 attempt_events
import app.modules.cognitive.models  # noqa: F401,E402  注册 cognitive 四表
from app.kernel.db.database import Database  # noqa: E402
from app.modules.cognitive.jobs import DailyLearningJob  # noqa: E402
from app.modules.cognitive.recompute import RecomputeJob  # noqa: E402
from app.modules.cognitive.learning.params import (  # noqa: E402
    learning_allowed,
)
from scripts.cognitive_learn import learn as learn_params  # noqa: E402
from scripts.cognitive_learn import render as render_learn  # noqa: E402


async def run_cycle(
    db: Database,
    *,
    as_of: datetime,
    dry_run: bool,
    enable_learning: bool = False,
    limit_users: int,
    events_per_user: int,
    params_path: Path | None = None,
) -> dict[str, object]:
    summary: dict[str, object] = {"as_of": as_of.isoformat(), "dry_run": dry_run}

    # ---- 步骤 1：参数学习（AL2，默认关闭） --------------------------------
    # 任务书 1.2：AL2 未授权前不得拟合任何模型。因此必须**同时**满足
    # 「配置闸门打开」与「显式传 --enable-learning」才执行。
    if enable_learning and learning_allowed():
        learn_run = await learn_params(
            db,
            limit_users=limit_users,
            events_per_user=events_per_user,
            dry_run=dry_run,
            params_path=params_path,
        )
        summary["learn"] = {
            "skipped": False,
            "users": learn_run.users,
            "accepted": bool(learn_run.result and learn_run.result.accepted),
            "min_support": learn_run.result.min_support if learn_run.result else None,
            "brier": learn_run.result.brier if learn_run.result else None,
            "saved": str(learn_run.saved) if learn_run.saved else None,
            "error": learn_run.error,
        }
        summary["learn_report"] = render_learn(learn_run)
    else:
        summary["learn"] = {
            "skipped": True,
            "reason": (
                "AL2 未授权：需同时设置 APP_COGNITIVE_LEARNING_ENABLED=1 "
                "并传入 --enable-learning"
            ),
        }
        summary["learn_report"] = "（跳过参数学习：AL2 未授权，全部使用内置常量）"

    daily = DailyLearningJob(db)
    daily_report = await daily.run(
        as_of=as_of,
        dry_run=dry_run,
        limit_users=limit_users,
        events_per_user=events_per_user,
    )
    summary["daily"] = daily_report.as_dict()

    recompute = RecomputeJob(db)
    recompute_report = await recompute.run(
        as_of=as_of,
        dry_run=dry_run,
        limit_users=limit_users,
        events_per_user=events_per_user,
    )
    summary["recompute"] = recompute_report.as_dict()
    return summary


async def _main(args: argparse.Namespace) -> int:
    url = os.environ.get("APP_DATABASE_URL") or args.database_url
    as_of = (
        datetime.fromisoformat(args.as_of).replace(tzinfo=UTC)
        if args.as_of
        else datetime.now(UTC)
    )
    db = Database(url)
    try:
        summary = await run_cycle(
            db,
            as_of=as_of,
            dry_run=args.dry_run,
        enable_learning=getattr(args, "enable_learning", False),
            limit_users=args.limit_users,
            events_per_user=args.events_per_user,
            params_path=Path(args.params_path) if args.params_path else None,
        )
    finally:
        await db.dispose()

    learn = summary["learn"]
    daily = summary["daily"]
    recompute = summary["recompute"]
    assert isinstance(learn, dict) and isinstance(daily, dict) and isinstance(recompute, dict)

    print(f"=== 认知每日闭环 {summary['as_of']} (dry_run={summary['dry_run']}) ===")
    print(
        f"[learn]     users={learn['users']} accepted={learn['accepted']} "
        f"min_support={learn['min_support']} brier={learn['brier']}"
    )
    print(
        f"[daily]     scanned={daily['users_scanned']} written={daily['patterns_written']} "
        f"signals={daily['change_signals']} stale_marked={daily['stale_marked']} "
        f"failures={daily['failures']}"
    )
    print(
        f"[recompute] scanned={recompute['scanned']} recomputed={recompute['recomputed']} "
        f"superseded={recompute['superseded']} restored={recompute['restored']} "
        f"skipped={recompute['skipped']} failed={recompute['failed']}"
    )
    if learn.get("error"):
        print(f"  学习未完成：{learn['error']}")
        return 2
    if daily.get("failures") or recompute.get("failed"):
        return 1
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="认知模块每日闭环（学→产→收尾）")
    parser.add_argument(
        "--database-url",
        default="sqlite+aiosqlite:///./app.db",
        help="数据库连接串（也可用环境变量 APP_DATABASE_URL）",
    )
    parser.add_argument("--as-of", default=None, help="ISO 时间，默认当前 UTC")
    parser.add_argument("--limit-users", type=int, default=200)
    parser.add_argument("--events-per-user", type=int, default=2000)
    parser.add_argument(
        "--enable-learning",
        action="store_true",
        help="启用参数学习（AL2）。需同时设置 APP_COGNITIVE_LEARNING_ENABLED=1",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--params-path",
        default=None,
        help="学习产物写入位置（默认 learning/learned_params.json）",
    )
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
