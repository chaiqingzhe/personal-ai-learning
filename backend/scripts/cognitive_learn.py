"""自主学习一轮：从历史事件里学参数 + 校准器，过护栏才落盘。

Usage（在 ``backend/`` 下）::

    APP_DATABASE_URL=sqlite+aiosqlite:///./app.db \
        python -m scripts.cognitive_learn --dry-run      # 只看结论，不写文件

    python -m scripts.cognitive_learn                    # 学完写 learned_params.json
    python -m scripts.cognitive_learn --report out.md    # 额外产出 Markdown 报告

**学会的东西去哪了**：

* ``min_support`` → ``jobs.DailyLearningJob`` 下次跑规律发现时注入
  （文件不存在时行为与以前完全一致；护栏拒绝时保持基线值）
* 校准器**始终随文件落盘**——它是对输出概率的独立改进，不该被
  ``min_support`` 的护栏拒绝连坐
* 校准器 → 随 ``LearnedParams`` 保存，供上层构造 ``CalibrationInfo``
* 护栏拒绝（``accepted=False``）→ 不覆盖已有文件，只打报告

这个脚本**不写台账**、不碰业务表，只读 ``attempt_events``。
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import func, select  # noqa: E402

import app.modules.attempts.models  # noqa: F401,E402  注册 attempt_events
from app.kernel.contracts.context import RequestContext  # noqa: E402
from app.kernel.db.database import Database  # noqa: E402
from app.modules.cognitive.learning import params as learned  # noqa: E402
from app.modules.cognitive.learning import tuning  # noqa: E402
from app.modules.cognitive.sources import (  # noqa: E402
    ATTEMPT_EVENTS_READ,
    EventSourceUnavailable,
    SqlEventSource,
)


@dataclass(slots=True)
class LearnRun:
    users: int = 0
    histories: int = 0
    result: tuning.TuningResult | None = None
    saved: Path | None = None
    error: str | None = None


async def _user_ids(db: Database, limit: int) -> list[UUID]:
    table = ATTEMPT_EVENTS_READ
    stmt = (
        select(table.c.user_id, func.count().label("n"))
        .group_by(table.c.user_id)
        .order_by(func.count().desc())
        .limit(max(1, limit))
    )
    async with db.session() as session:
        rows = (await session.execute(stmt)).all()
    return [row.user_id for row in rows if row.user_id is not None]


async def learn(
    db: Database,
    *,
    limit_users: int,
    events_per_user: int,
    dry_run: bool,
    params_path: Path | None = None,
) -> LearnRun:
    run = LearnRun()
    user_ids = await _user_ids(db, limit_users)
    run.users = len(user_ids)
    if not user_ids:
        run.error = "没有事件数据（attempt_events 为空）"
        return run

    histories = []
    for user_id in user_ids:
        ctx = RequestContext(
            user_id=user_id,
            space_id=None,
            role="system",
            request_id="cognitive-learn",
            trace_id="cognitive-learn",
        )
        del ctx  # 事件门面按 user_id 过滤，这里只为可读性显式构造身份
        try:
            async with db.session() as session:
                page = await SqlEventSource(session).list_events(
                    user_id, limit=events_per_user
                )
        except EventSourceUnavailable as exc:  # 表不存在等结构性错误
            run.error = str(exc)
            return run
        if page.events:
            histories.append(page.events)
    run.histories = len(histories)

    current = learned.load()
    baseline = current.min_support if current else learned.DEFAULT_MIN_SUPPORT
    run.result = tuning.tune(histories, baseline_min_support=baseline)

    # 即使 min_support 护栏拒绝，也要落盘：校准器是独立评估过的改进
    # （ECE 通常显著下降），丢掉它等于白学一轮。``accepted`` 只表示
    # 「min_support 是否变更」。
    if not dry_run:
        run.saved = learned.save(
            run.result.to_learned_params(
                trained_at=datetime.now(UTC).isoformat()
            ),
            params_path,
        )
    return run


def render(run: LearnRun) -> str:
    lines: list[str] = ["# 认知模块自主学习报告", ""]
    lines.append(f"生成时间：{datetime.now(UTC).isoformat()}")
    lines.append(f"用户数：{run.users}　有事件用户：{run.histories}")
    if run.error:
        lines.append(f"\n**未完成**：{run.error}")
        return "\n".join(lines) + "\n"

    result = run.result
    if result is None:
        return "\n".join(lines) + "\n"

    lines.append("")
    lines.append("## 结论")
    lines.append("")
    lines.append(f"- 样本对：{result.n_pairs}")
    lines.append(
        f"- 选定 min_support：**{result.min_support}**"
        f"（基线 {result.baseline_min_support}）"
    )
    lines.append(
        f"- Brier：{result.brier:.4f}（基线 {result.brier_baseline:.4f}，"
        f"改善 {result.gain:+.4f}）"
    )
    lines.append(f"- AUC：{result.auc:.4f}　ECE：{result.ece:.4f}")
    lines.append(
        "- 护栏："
        + (
            "**通过**，已落盘"
            if result.accepted
            else "**拒绝**（min_support 保持基线，校准器仍会落盘）"
        )
    )
    if result.calibration is not None:
        choice = result.calibration
        lines.append(
            f"- 校准器：{choice.method}（CV Brier {choice.cv_brier:.4f} "
            f"vs identity {choice.cv_brier_identity:.4f}）"
        )

    lines.append("")
    lines.append("## 候选对比")
    lines.append("")
    lines.append("| min_support | Brier | AUC | ECE |")
    lines.append("|---|---|---|---|")
    for value, metric in sorted(result.candidate_metrics.items()):
        mark = " ★" if value == result.min_support else ""
        lines.append(
            f"| {value}{mark} | {metric['brier']:.4f} | "
            f"{metric['auc']:.3f} | {metric['ece']:.4f} |"
        )

    lines.append("")
    lines.append("## 依据")
    lines.append("")
    lines.extend(f"- {note}" for note in result.notes)
    if run.saved:
        lines.append(f"- 落盘：`{run.saved}`")
    return "\n".join(lines) + "\n"


async def _main(args: argparse.Namespace) -> int:
    url = os.environ.get("APP_DATABASE_URL") or args.database_url
    db = Database(url)
    try:
        run = await learn(
            db,
            limit_users=args.limit_users,
            events_per_user=args.events_per_user,
            dry_run=args.dry_run,
            params_path=Path(args.params_path) if args.params_path else None,
        )
    finally:
        await db.dispose()

    text = render(run)
    print(text)
    if args.report:
        Path(args.report).write_text(text, encoding="utf-8")
        print(f"报告已写入 {args.report}")
    if run.error:
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="认知模块自主学习（调参 + 校准）")
    parser.add_argument(
        "--database-url",
        default="sqlite+aiosqlite:///./app.db",
        help="数据库连接串（也可用环境变量 APP_DATABASE_URL）",
    )
    parser.add_argument("--limit-users", type=int, default=200)
    parser.add_argument("--events-per-user", type=int, default=2000)
    parser.add_argument("--dry-run", action="store_true", help="只报告，不写参数文件")
    parser.add_argument("--report", default=None, help="把报告写成 Markdown 文件")
    parser.add_argument(
        "--params-path",
        default=None,
        help="学习产物写入位置（默认 app/modules/cognitive/learning/learned_params.json）",
    )
    return asyncio.run(_main(parser.parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
