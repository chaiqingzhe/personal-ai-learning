"""fsrs-optimizer（BSD-3-Clause）适配器：把作答序列当复习日志。

口径（必须写清楚，避免与 IRT 的 b 混淆）：

* 卡片 = ``(user_id, question_id)``；同一用户对同一题的多次作答按时间排序；
* rating：答对 → 3（Good），答错 → 1（Again）；
* 用 ``fsrs_optimizer.Trainer`` 在全部卡片上拟合 FSRS-6 的 21 个权重；
* 每张卡取**首次复习**的初始难度 ``D0 = w4 - exp(w5*(rating-1)) + 1``，
  对同一题跨用户取均值，再线性映射到 logit 尺度：
  ``b = (mean_d0 - 5.5) * 0.8``（``fsrs_d0_linear_v1``）。

这是「记忆难度」到「题目难度」的单调近似，不是 IRT 等价物；报告里通过
``model_version`` / ``params.scale`` / ``metrics.scale`` 显式标注，下游
不得把它与 ``pyirt-1pl-v1`` 直接混用。少于 2 次作答的卡片无法形成训练
行，若全库都没有重复作答则降级为 ``skipped``（fsrs 的诚实边界）。
"""

from __future__ import annotations

import math
from typing import Any, ClassVar, Sequence

from eval_worker.models.base import (
    CalibrationBackend,
    FitFailed,
    FitOutcome,
    ItemEstimate,
    MissingDependency,
    eligible_items,
    insufficient_estimates,
    item_stats,
    module_available,
)
from eval_worker.records import AttemptRecord

_INSTALL_HINT = "uv pip install -r eval_worker/requirements.txt"

FSRS_SCALE = "fsrs_d0_linear_v1"
_D0_CENTER = 5.5
_D0_SCALE = 0.8
_MAX_SEQ_LEN = 64


def _rating(correct: bool) -> int:
    return 3 if correct else 1


def _days_between(later: Any, earlier: Any) -> int:
    seconds = (later - earlier).total_seconds()
    return max(0, int(round(seconds / 86400.0)))


def _build_training_frame(
    responses: Sequence[AttemptRecord],
) -> tuple[Any, list[list[AttemptRecord]], int]:
    """返回 ``(DataFrame, 每卡首次记录, 跳过卡片数)``；pandas 延迟导入。"""

    import pandas as pd  # noqa: PLC0415
    from fsrs_optimizer import lineToTensor  # noqa: PLC0415

    cards: dict[tuple[str, str], list[AttemptRecord]] = {}
    for item in responses:
        cards.setdefault((item.user_id, item.question_id), []).append(item)
    for records in cards.values():
        records.sort(key=lambda value: value.created_at)

    rows: list[dict[str, Any]] = []
    first_records: list[list[AttemptRecord]] = []
    skipped_cards = 0
    for records in cards.values():
        if len(records) < 2:
            skipped_cards += 1
            continue
        ratings = [_rating(value.correct) for value in records]
        times = [value.created_at for value in records]
        intervals = [0]
        for index in range(1, len(records)):
            intervals.append(_days_between(times[index], times[index - 1]))
        first_records.append(records)

        for index in range(1, len(records)):
            if index + 1 > _MAX_SEQ_LEN:
                break
            t_history = ",".join(str(intervals[pos]) for pos in range(index + 1))
            r_history = ",".join(str(ratings[pos]) for pos in range(index + 1))
            rows.append(
                {
                    "t_history": t_history,
                    "r_history": r_history,
                    "delta_t": float(intervals[index]),
                    "y": 1.0 if ratings[index] > 1 else 0.0,
                    "tensor": lineToTensor((t_history, r_history)),
                }
            )

    frame = pd.DataFrame(rows)
    return frame, first_records, skipped_cards


class FsrsOptimizerBackend(CalibrationBackend):
    """fsrs-optimizer 记忆难度 → 题目难度（单调线性映射）。"""

    name: ClassVar[str] = "fsrs"
    model_version: ClassVar[str] = "fsrs-d0-linear-v1"
    scale: ClassVar[str] = FSRS_SCALE
    requirement: ClassVar[str] = "fsrs-optimizer>=6.4,<6.5（依赖 torch/pandas）"

    @classmethod
    def available(cls) -> bool:
        return (
            module_available("fsrs_optimizer")
            and module_available("torch")
            and module_available("pandas")
        )

    def fit(
        self,
        responses: Sequence[AttemptRecord],
        *,
        min_attempts: int,
        min_users: int,
        epochs: int = 1500,
        seed: int = 20260101,
    ) -> FitOutcome:
        if not self.available():
            raise MissingDependency(
                self.name, module="fsrs_optimizer/torch/pandas", hint=_INSTALL_HINT
            )

        stats = item_stats(responses)
        eligible = eligible_items(
            responses, min_attempts=min_attempts, min_users=min_users
        )
        skipped = insufficient_estimates(stats, eligible)
        if not eligible:
            return FitOutcome(
                model_name=self.name,
                model_version=self.model_version,
                scale=self.scale,
                estimates=tuple(skipped),
                status="skipped",
                reason="insufficient_sample",
            )

        used = [item for item in responses if item.question_id in eligible]

        try:
            import torch  # noqa: PLC0415
            from fsrs_optimizer import DEFAULT_PARAMETER, Trainer  # noqa: PLC0415

            torch.manual_seed(seed)
            frame, first_records, skipped_cards = _build_training_frame(used)
            if frame.empty:
                raise FitFailed(
                    self.name,
                    reason=(
                        "fsrs_requires_repeated_reviews:"
                        f"cards={len(first_records) + skipped_cards},"
                        f"cards_with_1_review={skipped_cards}"
                    ),
                )
            n_epoch = max(1, min(10, int(epochs) // 100 or 1))
            trainer = Trainer(
                frame,
                None,
                list(DEFAULT_PARAMETER),
                n_epoch=n_epoch,
                lr=4e-2,
                batch_size=256,
                max_seq_len=_MAX_SEQ_LEN,
            )
            fitted = trainer.train(verbose=False)
            weights = [float(value) for value in fitted]
        except (MissingDependency, FitFailed):
            raise
        except ImportError as exc:
            raise MissingDependency(
                self.name, module="fsrs_optimizer/torch/pandas", hint=_INSTALL_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 训练失败统一降级
            raise FitFailed(
                self.name, reason=f"fsrs_fit_failed:{type(exc).__name__}: {exc}"
            ) from exc

        if len(weights) < 6:
            raise FitFailed(
                self.name, reason=f"fsrs_weights_too_short:{len(weights)}"
            )

        # 每张卡首次复习的 D0；同一题跨卡片（跨账号）取均值。
        d0_by_item: dict[str, list[float]] = {}
        for records in first_records:
            first = records[0]
            rating = _rating(first.correct)
            d0 = weights[4] - math.exp(weights[5] * (rating - 1)) + 1.0
            d0 = max(1.0, min(10.0, d0))
            d0_by_item.setdefault(first.question_id, []).append(d0)

        difficulty_by_item: dict[str, float] = {}
        mean_d0_by_item: dict[str, float] = {}
        for item_id, values in d0_by_item.items():
            mean_d0 = sum(values) / len(values)
            mean_d0_by_item[item_id] = mean_d0
            mapped = (mean_d0 - _D0_CENTER) * _D0_SCALE
            difficulty_by_item[item_id] = max(-8.0, min(8.0, mapped))

        estimates = list(skipped)
        for item_id, (count, users_count, correct) in stats.items():
            if item_id not in difficulty_by_item:
                if item_id in eligible:
                    estimates.append(
                        ItemEstimate(
                            item_id=item_id,
                            sample_size=count,
                            user_count=users_count,
                            valid=False,
                            reason="model_missing_item",
                        )
                    )
                continue
            estimates.append(
                ItemEstimate(
                    item_id=item_id,
                    difficulty=round(difficulty_by_item[item_id], 6),
                    sample_size=count,
                    user_count=users_count,
                    metrics={
                        "p_correct": round(correct / count, 6) if count else None,
                        "mean_d0": round(mean_d0_by_item[item_id], 6),
                        "scale": self.scale,
                    },
                    valid=True,
                )
            )

        return FitOutcome(
            model_name=self.name,
            model_version=self.model_version,
            scale=self.scale,
            estimates=tuple(estimates),
            metrics={
                "epochs": float(n_epoch),
                "seed": float(seed),
                "responses_used": float(len(used)),
                "cards": float(len(first_records)),
                "cards_skipped_no_repeat": float(skipped_cards),
                "frames": float(len(frame)),
                "weights": [round(value, 6) for value in weights],
                "scale": self.scale,
                "scale_note": (
                    "D0∈[1,10] 经 b=(D0-5.5)*0.8 映射到 logit；"
                    "是记忆难度的单调近似，不可与 pyirt-1pl-v1 直接混用"
                ),
            },
            warnings=(
                "fsrs 难度来自记忆模型 D0，不是 IRT 区分度/猜测参数下的 b；"
                "跨模型比较只允许看秩相关",
            ),
        )


__all__ = ["FSRS_SCALE", "FsrsOptimizerBackend"]
