"""标定结果回写（唯一写库点）。

写入规则（与任务书逐条对应）：

* 只有 ``is_valid=True`` 的估计才写 ``calibration_params``；
* 同 object 的新结果 ``is_active=True``，并把它之前所有 active 行置
  ``False``（同一 object 永远最多一条 active）；
* 参数/样本量无明显变化时**不新增版本**（重复运行幂等，按尺度分别判定）；
* **只有 ``scale == "irt_logit"`` 的模型**才更新
  ``questions.statistical_difficulty``；fsrs 的 ``fsrs_d0_linear_v1`` 等
  非 IRT 尺度只写 ``calibration_params`` 供审计/调度，绝不污染 IRT 列；
* ``questions.difficulty``（人工/导入难度）永不触碰；
* 样本不足、依赖缺失、模型异常由上层直接跳过，本模块不会被调用。

幂等判定容差 ``1e-2``：py-irt/edmine 的随机优化在 CPU 上重跑会有微小
抖动，完全相等会让台账每次运行都长一行；1e-2 在 IRT logit 尺度上远小于
任何有教学意义的难度差。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import select

from app.kernel.db.database import Database
from app.modules.questions.models import CalibrationParam, Question
from eval_worker.models.base import IRT_LOGIT_SCALE, ItemEstimate

_IDEMPOTENT_TOLERANCE = 1e-2


@dataclass(frozen=True, slots=True)
class WriteResult:
    item_id: str
    action: str  # written | unchanged | skipped
    reason: str | None = None


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


def _same_difficulty(left: Any, right: float) -> bool:
    number = _number(left)
    return number is not None and abs(number - right) <= _IDEMPOTENT_TOLERANCE


def _row_difficulty(row: CalibrationParam) -> float | None:
    params = row.params if isinstance(row.params, dict) else {}
    return _number(params.get("difficulty"))


def _row_scale(row: CalibrationParam) -> str | None:
    params = row.params if isinstance(row.params, dict) else {}
    value = params.get("scale")
    return value if isinstance(value, str) else None


async def write_estimates(
    db: Database,
    estimates: Sequence[ItemEstimate],
    *,
    model_name: str,
    model_version: str,
    scale: str,
    dry_run: bool = False,
) -> list[WriteResult]:
    valid = [item for item in estimates if item.valid and item.difficulty is not None]
    if dry_run:
        return [
            WriteResult(item.item_id, "skipped", "dry_run") for item in valid
        ]
    if not valid:
        return []

    results: list[WriteResult] = []
    async with db.session() as session:
        for estimate in valid:
            difficulty = float(estimate.difficulty)  # type: ignore[arg-type]
            try:
                question_id = UUID(estimate.item_id)
            except ValueError:
                results.append(
                    WriteResult(estimate.item_id, "skipped", "invalid_question_id")
                )
                continue

            question = await session.get(Question, question_id)
            if question is None:
                results.append(
                    WriteResult(estimate.item_id, "skipped", "question_missing")
                )
                continue

            active_rows = list(
                (
                    await session.execute(
                        select(CalibrationParam).where(
                            CalibrationParam.object_type == "question",
                            CalibrationParam.object_id == question_id,
                            CalibrationParam.is_active.is_(True),
                        )
                    )
                )
                .scalars()
                .all()
            )

            # 只有 IRT 尺度才有资格改 statistical_difficulty；非 IRT 尺度的
            # 幂等只比较台账本身，不能拿 IRT 列做“相同”的证据。
            writes_irt_difficulty = scale == IRT_LOGIT_SCALE
            unchanged = len(active_rows) == 1 and all(
                row.model_name == model_name
                and row.model_version == model_version
                and row.sample_size == estimate.sample_size
                and _row_scale(row) == scale
                and _same_difficulty(_row_difficulty(row), difficulty)
                and (
                    not writes_irt_difficulty
                    or _same_difficulty(question.statistical_difficulty, difficulty)
                )
                for row in active_rows
            )
            if unchanged:
                results.append(WriteResult(estimate.item_id, "unchanged"))
                continue

            for row in active_rows:
                row.is_active = False

            metrics = dict(estimate.metrics)
            metrics.setdefault("scale", scale)
            session.add(
                CalibrationParam(
                    object_type="question",
                    object_id=question_id,
                    model_name=model_name,
                    model_version=model_version,
                    params={
                        "difficulty": round(difficulty, 6),
                        "scale": scale,
                        "user_count": estimate.user_count,
                    },
                    sample_size=estimate.sample_size,
                    metrics=metrics,
                    is_valid=True,
                    is_active=True,
                )
            )
            # 尺度隔离：只有 IRT logit 才写统计难度列；question.difficulty
            # 保持人工值不变。fsrs 等非 IRT 结果只留在 calibration_params。
            if writes_irt_difficulty:
                question.statistical_difficulty = round(difficulty, 6)
            results.append(WriteResult(estimate.item_id, "written"))

    return results


__all__ = ["WriteResult", "write_estimates"]
