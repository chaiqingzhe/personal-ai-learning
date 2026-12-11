"""认知周期命令行入口（供 cron / systemd timer 调用）。

用法::

    # 跑一个完整周期（学习 + 收口 stale）
    python -m app.modules.cognitive --once

    # 只看统计，不写库
    python -m app.modules.cognitive --once --dry-run

    # 指定时间点（回溯/补跑）
    python -m app.modules.cognitive --once --as-of 2026-01-10T20:00:00Z

    # 只看指标快照（不跑周期、不写库）
    python -m app.modules.cognitive --metrics

退出码：
* ``0`` —— 周期健康（``healthy=True``）；``--metrics`` 时为无告警
* ``1`` —— 周期不健康（有失败或残留 stale），cron 可据此告警
* ``2`` —— 参数错误 / 无法连接数据库

``--metrics`` 与 ``--once`` 的区别：前者是**只读体检**，随时可跑（含生产），
用于「周期之外发现跑着但有问题」；后者会真的写台账。两者退出码语义一致。

**cron 示例**（每天凌晨 3:17，避免整点争抢）::

    17 3 * * * cd /app && python -m app.modules.cognitive --once >> /var/log/cognitive.log 2>&1

不新增队列，不复用 ARQ：认知周期是**幂等**的，跑两次结果一致（``inference_key``
去重），因此用最笨的 cron 也不会重复产出。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime

from app.kernel.config.settings import Settings
from app.kernel.db.database import Database
from app.modules.cognitive.cycle import run_daily_cycle
from app.modules.cognitive.metrics import MetricsCollector
from app.modules.cognitive.sources import EventSourceUnavailable


def _parse_as_of(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip().replace("Z", "+00:00")
    try:
        value = datetime.fromisoformat(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"--as-of 不是合法 ISO-8601：{exc}") from exc
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _emit(payload: dict[str, object]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


async def _run(args: argparse.Namespace) -> int:
    settings = Settings()
    db = Database(settings.database_url)
    try:
        report = await run_daily_cycle(
            db,
            as_of=_parse_as_of(args.as_of),
            dry_run=args.dry_run,
            limit_users=args.limit_users,
            events_per_user=args.events_per_user,
        )
    except EventSourceUnavailable as exc:
        # 最常见的两个原因：库还没跑迁移、或连错库。
        # cron 场景下不能让 traceback 刷日志，给结构化错误 + 退出码 2。
        _emit(
            {
                "ok": False,
                "code": "event_source_unavailable",
                "message": str(exc),
                "hint": "确认已执行 `alembic upgrade head`，且 APP_DATABASE_URL 指向正确实例",
            }
        )
        return 2
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一收敛
        _emit(
            {
                "ok": False,
                "code": type(exc).__name__,
                "message": str(exc),
            }
        )
        return 2
    finally:
        await db.dispose()

    payload = report.as_dict()
    payload["ok"] = True
    _emit(payload)
    return 0 if payload.get("healthy") else 1


async def _run_metrics() -> int:
    """只打印指标快照并退出。**只读**，不写库，不依赖迁移是否最新。"""

    settings = Settings()
    db = Database(settings.database_url)
    try:
        payload = (await MetricsCollector(db).snapshot()).as_dict()
    except Exception as exc:  # noqa: BLE001 - CLI 边界统一收敛
        _emit({"ok": False, "code": type(exc).__name__, "message": str(exc)})
        return 2
    finally:
        await db.dispose()

    payload["ok"] = True
    _emit(payload)
    return 0 if payload.get("healthy") else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.modules.cognitive",
        description="认知模块每日周期（学习 + 收口 stale）",
    )
    parser.add_argument("--once", action="store_true", help="跑一个周期后退出")
    parser.add_argument(
        "--metrics",
        action="store_true",
        help="只打印指标快照 JSON 并退出（只读，不跑周期）",
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    parser.add_argument("--as-of", default=None, help="基准时间（ISO-8601，默认现在）")
    parser.add_argument("--limit-users", type=int, default=500)
    parser.add_argument("--events-per-user", type=int, default=2000)
    args = parser.parse_args(argv)

    if args.metrics:
        return asyncio.run(_run_metrics())

    if not args.once:
        parser.error("必须指定 --once 或 --metrics（本入口只支持单次执行）")

    return asyncio.run(_run(args))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
