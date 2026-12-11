"""每日认知周期：学习 + 重算，一次跑完（闭环心跳）。

## 为什么需要这个文件

``DailyLearningJob`` 与 ``RecomputeJob`` 各自可用，但**没有任何东西把它们连起来**：

```
DailyLearningJob  → 产出推断 / 检出漂移 → 把受影响推断置 stale
（空档）          ← 没有人触发重算 → stale 永远滞留
RecomputeJob      → 只有人手调一次
```

``run_daily_cycle`` 把两步合成一个原子周期：

1. ``DailyLearningJob.run()`` —— 学新数据、产出推断、检出漂移、置 stale
2. ``RecomputeJob.run()`` —— 收口 stale（重算或恢复）

## 调度接线（不新增队列，任务书 16 章）

本模块**不引入新队列**。三种接法任选：

| 方式 | 做法 |
|---|---|
| **cron / systemd timer**（推荐） | 每天一次调 ``run_daily_cycle`` |
| 现有 ARQ worker | 加一个 ``daily_cognitive_cycle`` 任务，cron 触发 |
| 人肉/运维 | ``POST /api/v1/cognitive/jobs/daily-cycle`` |

**注意**：当前**没有**默认启用任何自动调度。``arq_enabled`` 默认 ``False``，
认知模块也没有注册 ARQ 任务。所以「每天自动学习」需要显式接一次 cron 或 ARQ。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.kernel.db.database import Database
from app.modules.cognitive.jobs import DailyLearningJob, LearningRunReport
from app.modules.cognitive.recompute import RecomputeJob, RecomputeReport

__all__ = ["CYCLE_VERSION", "CycleReport", "run_daily_cycle"]

CYCLE_VERSION = "cognitive-daily-cycle-v1"


@dataclass(slots=True)
class CycleReport:
    """一个完整周期的结果。"""

    as_of: datetime
    dry_run: bool
    learning: dict[str, object] = field(default_factory=dict)
    recompute: dict[str, object] = field(default_factory=dict)
    healthy: bool = True
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "version": CYCLE_VERSION,
            "as_of": self.as_of.isoformat(),
            "dry_run": self.dry_run,
            "healthy": self.healthy,
            "learning": dict(self.learning),
            "recompute": dict(self.recompute),
            "notes": list(self.notes),
        }


async def run_daily_cycle(
    db: Database,
    *,
    as_of: datetime | None = None,
    dry_run: bool = False,
    limit_users: int = 500,
    events_per_user: int = 2000,
) -> CycleReport:
    """跑一个完整周期：先学习，再收口 stale。

    顺序**不可颠倒**：学习负责产生 stale，重算负责收口。反过来跑会先处理
    上一轮残留，再做新的失效，导致每轮都有 stale 跨周期滞留。
    """

    moment = as_of or datetime.now(UTC)
    report = CycleReport(as_of=moment, dry_run=dry_run)

    learning: LearningRunReport = await DailyLearningJob(db).run(
        as_of=moment,
        dry_run=dry_run,
        limit_users=limit_users,
        events_per_user=events_per_user,
    )
    report.learning = learning.as_dict()
    if learning.failures:
        report.healthy = False

    recompute: RecomputeReport = await RecomputeJob(db).run(
        as_of=moment,
        dry_run=dry_run,
        limit_users=limit_users,
        events_per_user=events_per_user,
    )
    report.recompute = recompute.as_dict()
    if recompute.failed:
        report.healthy = False

    residual = _residual_stale(recompute)
    if residual:
        report.notes.append(
            f"周期结束仍有 {residual} 条 stale 未收口（重算 skipped/failed）"
        )
        report.healthy = False

    if dry_run:
        report.notes.append("dry_run：未写库，仅统计")

    return report


def _residual_stale(recompute: RecomputeReport) -> int:
    """估算未收口的 stale 条数（scanned 减去已收口）。"""

    handled = recompute.restored + recompute.superseded
    return max(0, recompute.scanned - handled)
