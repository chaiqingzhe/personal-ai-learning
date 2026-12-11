"""纯 Python 1PL（Rasch）联合极大似然，用于无 torch 环境的可复现验证。

它**不是** py-irt 的替代品：没有贝叶斯先验、没有变分推断、没有可信区间；
只提供点估计。生产默认后端仍是 py-irt；本适配器存在的意义是：

* 主 venv（无 torch）能跑「已知参数恢复」回归测试；
* 现场排障时可以区分「数据/口径问题」与「重型依赖问题」。

模型：``P(correct) = sigmoid(theta_user - b_item)``，b 越大越难。
可识别性：每轮把 ``theta`` 中心化为均值 0，同时把同一常数从 ``b`` 中减去
（``theta - b`` 不变），因此 b 的报告口径是「以本次样本用户平均能力为 0」。
"""

from __future__ import annotations

import math
from typing import ClassVar, Sequence

from eval_worker.models.base import (
    IRT_LOGIT_SCALE,
    CalibrationBackend,
    FitOutcome,
    ItemEstimate,
    eligible_items,
    insufficient_estimates,
    item_stats,
    latest_responses,
    sigmoid,
)
from eval_worker.records import AttemptRecord

_PARAM_LIMIT = 8.0
_RIDGE = 1e-6


def _clip(value: float, limit: float = _PARAM_LIMIT) -> float:
    return max(-limit, min(limit, value))


def _logit(probability: float) -> float:
    p = min(max(probability, 1e-3), 1.0 - 1e-3)
    return math.log(p / (1.0 - p))


def fit_1pl(
    responses: Sequence[AttemptRecord],
    *,
    epochs: int = 300,
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
    """联合 MLE；返回 ``(difficulty, ability, metrics)``。"""

    pairs = [
        (item.user_id, item.question_id, item.label) for item in responses
    ]
    if not pairs:
        raise ValueError("没有可用于拟合的响应")

    item_bucket: dict[str, list[int]] = {}
    for _user, item_id, label in pairs:
        item_bucket.setdefault(item_id, []).append(label)

    difficulty = {
        item_id: _clip(_logit(sum(labels) / len(labels)))
        for item_id, labels in item_bucket.items()
    }
    ability: dict[str, float] = {}
    for user_id, _item_id, _label in pairs:
        ability.setdefault(user_id, 0.0)

    converged = False
    iterations = 0
    for iterations in range(1, epochs + 1):
        grad_b = {item_id: 0.0 for item_id in difficulty}
        hess_b = {item_id: _RIDGE for item_id in difficulty}
        grad_t = {user_id: 0.0 for user_id in ability}
        hess_t = {user_id: _RIDGE for user_id in ability}

        for user_id, item_id, label in pairs:
            probability = sigmoid(ability[user_id] - difficulty[item_id])
            residual = label - probability
            weight = probability * (1.0 - probability)
            grad_t[user_id] += residual
            hess_t[user_id] += weight
            grad_b[item_id] -= residual
            hess_b[item_id] += weight

        max_delta = 0.0
        for user_id, step in (
            (user_id, grad_t[user_id] / hess_t[user_id]) for user_id in ability
        ):
            updated = _clip(ability[user_id] + 0.8 * step)
            max_delta = max(max_delta, abs(updated - ability[user_id]))
            ability[user_id] = updated
        for item_id, step in (
            (item_id, grad_b[item_id] / hess_b[item_id]) for item_id in difficulty
        ):
            updated = _clip(difficulty[item_id] + 0.8 * step)
            max_delta = max(max_delta, abs(updated - difficulty[item_id]))
            difficulty[item_id] = updated

        # theta 均值固定为 0；对应地从 b 中减去同一常数，概率不变。
        mean_theta = sum(ability.values()) / len(ability)
        for user_id in ability:
            ability[user_id] -= mean_theta
        for item_id in difficulty:
            difficulty[item_id] = _clip(difficulty[item_id] - mean_theta)

        if max_delta < 1e-7:
            converged = True
            break

    log_loss = 0.0
    for user_id, item_id, label in pairs:
        probability = min(
            max(sigmoid(ability[user_id] - difficulty[item_id]), 1e-12), 1 - 1e-12
        )
        log_loss -= label * math.log(probability) + (1 - label) * math.log(
            1.0 - probability
        )
    log_loss /= len(pairs)

    metrics = {
        "iterations": float(iterations),
        "converged": 1.0 if converged else 0.0,
        "log_loss": round(log_loss, 6),
        "responses_used": float(len(pairs)),
        "items_fitted": float(len(difficulty)),
        "users_fitted": float(len(ability)),
    }
    return difficulty, ability, metrics


class Builtin1PLBackend(CalibrationBackend):
    """无第三方依赖的 1PL 点估计（测试与排障用）。"""

    name: ClassVar[str] = "builtin-1pl"
    model_version: ClassVar[str] = "builtin-1pl-v1"
    scale: ClassVar[str] = IRT_LOGIT_SCALE
    requirement: ClassVar[str] = "（纯 Python，无第三方依赖）"

    def fit(
        self,
        responses: Sequence[AttemptRecord],
        *,
        min_attempts: int,
        min_users: int,
        epochs: int = 300,
        seed: int = 20260101,
    ) -> FitOutcome:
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

        used = latest_responses(
            [item for item in responses if item.question_id in eligible]
        )
        try:
            difficulty, _ability, metrics = fit_1pl(used, epochs=epochs)
        except Exception as exc:  # noqa: BLE001 - 纯数值失败也降级
            from eval_worker.models.base import FitFailed

            raise FitFailed(self.name, reason=f"{type(exc).__name__}: {exc}") from exc

        estimates = list(skipped)
        for item_id, (count, users, correct) in stats.items():
            if item_id not in difficulty:
                continue
            estimates.append(
                ItemEstimate(
                    item_id=item_id,
                    difficulty=round(float(difficulty[item_id]), 6),
                    sample_size=count,
                    user_count=users,
                    metrics={
                        "p_correct": round(correct / count, 6) if count else None,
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
            metrics=metrics,
        )


__all__ = ["Builtin1PLBackend", "fit_1pl"]
