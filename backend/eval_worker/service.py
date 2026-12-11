"""标定编排：开关 → 读取 → 样本门槛 → 拟合 → 校验 → 回写。

降级是主路径：任何一步不满足都返回 ``skipped`` 并在报告里写原因，不写库、
不抛给 CLI。只有 ``config.calibration_enabled`` 为真且拟合成功才进入回写。
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from app.kernel.db.database import Database
from eval_worker.config import WorkerConfig
from eval_worker.models.base import (
    CalibrationBackend,
    FitFailed,
    FitOutcome,
    ItemEstimate,
    MissingDependency,
    eligible_items,
    insufficient_estimates,
    item_stats,
)
from eval_worker.models.registry import backend_for
from eval_worker.records import LoadResult
from eval_worker.repository import AttemptRepository
from eval_worker.store import WriteResult, write_estimates

logger = logging.getLogger("eval_worker")


@dataclass(frozen=True, slots=True)
class RunReport:
    status: str  # disabled | skipped | ok
    reason: str | None
    mode: str
    model: str
    model_version: str | None = None
    scale: str | None = None
    counts: Mapping[str, int] = field(default_factory=dict)
    items: tuple[Mapping[str, Any], ...] = ()
    warnings: tuple[str, ...] = ()
    metrics: Mapping[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    generated_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )

    @property
    def wrote(self) -> bool:
        return int(self.counts.get("written", 0)) > 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "mode": self.mode,
            "model": self.model,
            "model_version": self.model_version,
            "scale": self.scale,
            "counts": dict(self.counts),
            "items": [dict(item) for item in self.items],
            "warnings": list(self.warnings),
            "metrics": dict(self.metrics),
            "duration_ms": round(self.duration_ms, 3),
            "generated_at": self.generated_at.isoformat(),
        }


def _log(message: str, *args: object) -> None:
    logger.info(message, *args)


def _validate_estimate(
    estimate: ItemEstimate, *, min_attempts: int, min_users: int
) -> ItemEstimate:
    """服务端最后一道门槛：模型返回的参数必须有限且样本仍达标。"""

    if not estimate.valid:
        return estimate
    difficulty = estimate.difficulty
    if difficulty is None or not math.isfinite(float(difficulty)):
        return ItemEstimate(
            item_id=estimate.item_id,
            sample_size=estimate.sample_size,
            user_count=estimate.user_count,
            metrics=estimate.metrics,
            valid=False,
            reason="invalid_parameter",
        )
    if estimate.sample_size < min_attempts or estimate.user_count < min_users:
        return ItemEstimate(
            item_id=estimate.item_id,
            sample_size=estimate.sample_size,
            user_count=estimate.user_count,
            metrics=estimate.metrics,
            valid=False,
            reason="sample_insufficient",
        )
    return estimate


def _merge_estimates(
    outcome: FitOutcome,
    *,
    stats: Mapping[str, tuple[int, int, int]],
    eligible: Mapping[str, tuple[int, int, int]],
    min_attempts: int,
    min_users: int,
) -> list[ItemEstimate]:
    by_item = {estimate.item_id: estimate for estimate in outcome.estimates}
    merged: list[ItemEstimate] = []
    for item_id, (count, users, _correct) in stats.items():
        estimate = by_item.get(item_id)
        if estimate is None:
            estimate = ItemEstimate(
                item_id=item_id,
                sample_size=count,
                user_count=users,
                valid=False,
                reason=(
                    "sample_insufficient" if item_id not in eligible else "not_estimated"
                ),
            )
        merged.append(
            _validate_estimate(
                estimate, min_attempts=min_attempts, min_users=min_users
            )
        )
    # 模型可能返回了 stats 里没有的题目（正常不会）；保留下来但不写库。
    known = set(stats)
    for estimate in outcome.estimates:
        if estimate.item_id not in known:
            merged.append(
                ItemEstimate(
                    item_id=estimate.item_id,
                    sample_size=estimate.sample_size,
                    user_count=estimate.user_count,
                    metrics=estimate.metrics,
                    valid=False,
                    reason="unknown_question",
                )
            )
    return merged


def _item_payload(
    estimate: ItemEstimate,
    *,
    write: WriteResult | None,
    manual_difficulty: float | None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "question_id": estimate.item_id,
        "valid": bool(estimate.valid),
        "reason": estimate.reason,
        "sample_size": estimate.sample_size,
        "user_count": estimate.user_count,
        "difficulty": estimate.difficulty,
        "manual_difficulty": manual_difficulty,
    }
    if write is not None:
        payload["write_action"] = write.action
        payload["write_reason"] = write.reason
    if estimate.metrics:
        payload["metrics"] = dict(estimate.metrics)
    return payload


async def run_calibration(
    config: WorkerConfig,
    *,
    db: Database | None = None,
    backend: CalibrationBackend | None = None,
) -> RunReport:
    """执行一次标定；``db``/``backend`` 仅用于测试注入。"""

    config = config.validate()
    started = time.perf_counter()

    if not config.calibration_enabled:
        _log("标定开关关闭（APP_CALIBRATION_ENABLED=false），不读不写")
        return RunReport(
            status="disabled",
            reason="calibration_disabled",
            mode=config.mode,
            model=config.model,
            counts={"written": 0, "unchanged": 0, "skipped": 0},
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )

    owns_db = db is None
    database = db or Database(config.database_url)
    try:
        loaded: LoadResult = await AttemptRepository(database).load(
            mode=config.mode,
            space_id=config.space_id,
            exclude_user_ids=config.exclude_user_ids,
            exclude_email_suffixes=config.exclude_email_suffixes,
            max_records=config.max_records,
        )
        warnings: list[str] = []
        if loaded.truncated:
            warnings.append(
                f"命中导出上限 max_records={config.max_records}，"
                "本次只覆盖截断后的样本"
            )
        if loaded.excluded_test_accounts or loaded.excluded_user_ids:
            _log(
                "已排除测试账号：邮箱后缀 %d 条，显式 ID %d 条",
                loaded.excluded_test_accounts,
                loaded.excluded_user_ids,
            )

        stats = item_stats(loaded.attempts)
        eligible = eligible_items(
            loaded.attempts,
            min_attempts=config.min_attempts,
            min_users=config.min_users,
        )
        base_counts = {
            "responses": len(loaded.attempts),
            "questions": len(stats),
            "eligible_questions": len(eligible),
            "excluded_test_accounts": loaded.excluded_test_accounts,
            "excluded_user_ids": loaded.excluded_user_ids,
            "written": 0,
            "unchanged": 0,
            "skipped": 0,
        }

        if not loaded.attempts:
            _log("没有符合口径的独立作答，跳过（不写库）")
            return RunReport(
                status="skipped",
                reason="no_eligible_attempts",
                mode=config.mode,
                model=config.model,
                counts=base_counts,
                warnings=tuple(warnings),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        if not eligible:
            skipped_estimates = insufficient_estimates(stats, eligible)
            _log(
                "样本不足：%d 道题均未达到 min_attempts=%d / min_users=%d，跳过",
                len(stats),
                config.min_attempts,
                config.min_users,
            )
            return RunReport(
                status="skipped",
                reason="insufficient_sample",
                mode=config.mode,
                model=config.model,
                counts={**base_counts, "skipped": len(skipped_estimates)},
                items=tuple(
                    _item_payload(
                        estimate,
                        write=None,
                        manual_difficulty=(
                            loaded.questions[estimate.item_id].manual_difficulty
                            if estimate.item_id in loaded.questions
                            else None
                        ),
                    )
                    for estimate in skipped_estimates
                ),
                warnings=tuple(warnings),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        adapter = backend or backend_for(config.model)
        if not adapter.available():
            hint = adapter.requirement
            _log("后端 %s 依赖不可用（%s），跳过（不写库）", config.model, hint)
            return RunReport(
                status="skipped",
                reason="dependency_missing",
                mode=config.mode,
                model=config.model,
                model_version=adapter.model_version,
                scale=adapter.scale,
                counts={**base_counts, "skipped": len(eligible)},
                warnings=tuple(
                    [*warnings, f"{config.model} 依赖缺失：{hint}"]
                ),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        try:
            outcome = adapter.fit(
                loaded.attempts,
                min_attempts=config.min_attempts,
                min_users=config.min_users,
                epochs=config.epochs,
                seed=config.seed,
            )
        except MissingDependency as exc:
            _log("后端 %s 依赖缺失：%s", config.model, exc)
            return RunReport(
                status="skipped",
                reason="dependency_missing",
                mode=config.mode,
                model=config.model,
                model_version=adapter.model_version,
                scale=adapter.scale,
                counts={**base_counts, "skipped": len(eligible)},
                warnings=tuple([*warnings, str(exc)]),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        except FitFailed as exc:
            _log("后端 %s 模型失败：%s", config.model, exc.reason)
            return RunReport(
                status="skipped",
                reason=f"model_error:{exc.reason}",
                mode=config.mode,
                model=config.model,
                model_version=adapter.model_version,
                scale=adapter.scale,
                counts={**base_counts, "skipped": len(eligible)},
                warnings=tuple([*warnings, str(exc)]),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )
        except Exception as exc:  # noqa: BLE001 - 模型异常必须降级而非中断服务
            logger.exception("后端 %s 未预期异常", config.model)
            return RunReport(
                status="skipped",
                reason=f"model_error:{type(exc).__name__}",
                mode=config.mode,
                model=config.model,
                model_version=adapter.model_version,
                scale=adapter.scale,
                counts={**base_counts, "skipped": len(eligible)},
                warnings=tuple([*warnings, f"模型异常：{type(exc).__name__}: {exc}"]),
                duration_ms=(time.perf_counter() - started) * 1000.0,
            )

        estimates = _merge_estimates(
            outcome,
            stats=stats,
            eligible=eligible,
            min_attempts=config.min_attempts,
            min_users=config.min_users,
        )
        warnings.extend(outcome.warnings)
        if outcome.status != "ok":
            warnings.append(f"模型返回 {outcome.status}：{outcome.reason}")

        writes: dict[str, WriteResult] = {}
        if outcome.status == "ok" and any(item.valid for item in estimates):
            if config.dry_run:
                _log("dry-run：不回写（%d 条有效结果）", sum(item.valid for item in estimates))
            result_rows = await write_estimates(
                database,
                estimates,
                model_name=outcome.model_name,
                model_version=outcome.model_version,
                scale=outcome.scale,
                dry_run=config.dry_run,
            )
            writes = {item.item_id: item for item in result_rows}
        else:
            _log("模型未产出有效结果（status=%s），不写库", outcome.status)

        counts = dict(base_counts)
        for estimate in estimates:
            write = writes.get(estimate.item_id)
            if write is not None and write.action == "written":
                counts["written"] += 1
            elif write is not None and write.action == "unchanged":
                counts["unchanged"] += 1
            else:
                counts["skipped"] += 1

        items = tuple(
            _item_payload(
                estimate,
                write=writes.get(estimate.item_id),
                manual_difficulty=(
                    loaded.questions[estimate.item_id].manual_difficulty
                    if estimate.item_id in loaded.questions
                    else None
                ),
            )
            for estimate in estimates
        )

        if config.dry_run and any(item.valid for item in estimates):
            status = "dry_run"
            reason = "dry_run"
        elif counts["written"] > 0 or counts["unchanged"] > 0:
            status = "ok"
            reason = None
        else:
            status = "skipped"
            reason = "no_valid_estimate"

        _log(
            "标定完成：status=%s written=%d unchanged=%d skipped=%d",
            status,
            counts["written"],
            counts["unchanged"],
            counts["skipped"],
        )
        return RunReport(
            status=status,
            reason=reason,
            mode=config.mode,
            model=outcome.model_name,
            model_version=outcome.model_version,
            scale=outcome.scale,
            counts=counts,
            items=items,
            warnings=tuple(dict.fromkeys(warnings)),
            metrics=dict(outcome.metrics),
            duration_ms=(time.perf_counter() - started) * 1000.0,
        )
    finally:
        if owns_db:
            await database.dispose()


__all__ = ["RunReport", "run_calibration"]
