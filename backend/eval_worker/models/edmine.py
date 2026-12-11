"""PyEdmine（PyPI 包名 ``edmine``，MIT）IRT 适配器。

真实拟合流程：直接复用 ``edmine.model.cognitive_diagnosis_model.IRT.IRT``
（EduCDM 的 IRT 实现），把 a / c 冻结成 1PL 等价形式：

* ``a`` 固定为 ``softplus^{-1}(1)``（即 ``softplus(a)=1``）；
* ``c`` 固定为 ``sigmoid(-10) ≈ 0``（无猜测）；
* 只学习 ``theta`` 与 ``b``，用 Adam 做全批二元交叉熵。

导出 ``b`` 后按用户平均能力为 0 做中心化。该模型的 ``b`` 与 py-irt 的
``b`` 同为 logit 尺度，可直接比较。torch / edmine 只在本文件 ``fit()``
内部导入。
"""

from __future__ import annotations

import math
from typing import ClassVar, Sequence

from eval_worker.models.base import (
    IRT_LOGIT_SCALE,
    CalibrationBackend,
    FitFailed,
    FitOutcome,
    ItemEstimate,
    MissingDependency,
    eligible_items,
    insufficient_estimates,
    item_stats,
    latest_responses,
    module_available,
    sigmoid,
)
from eval_worker.records import AttemptRecord

_INSTALL_HINT = "uv pip install -r eval_worker/requirements.txt"
#: softplus^{-1}(1) = ln(e - 1)
_SOFTPLUS_ONE = math.log(math.e - 1.0)


class PyEdmineBackend(CalibrationBackend):
    """edmine 的 IRT（冻结 a/c 后的 1PL 形式）。"""

    name: ClassVar[str] = "py-edmine"
    model_version: ClassVar[str] = "edmine-irt-v1"
    scale: ClassVar[str] = IRT_LOGIT_SCALE
    requirement: ClassVar[str] = "edmine==1.0.0（依赖 torch）"

    @classmethod
    def available(cls) -> bool:
        return module_available("edmine") and module_available("torch")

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
                self.name, module="edmine/torch", hint=_INSTALL_HINT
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

        used = latest_responses(
            [item for item in responses if item.question_id in eligible]
        )
        if not used:
            return FitOutcome(
                model_name=self.name,
                model_version=self.model_version,
                scale=self.scale,
                estimates=tuple(skipped),
                status="skipped",
                reason="no_responses_after_dedupe",
            )

        users = sorted({item.user_id for item in used})
        items = sorted({item.question_id for item in used})
        user_index = {value: index for index, value in enumerate(users)}
        item_index = {value: index for index, value in enumerate(items)}

        try:
            import torch  # noqa: PLC0415
            from edmine.model.cognitive_diagnosis_model.IRT import IRT  # noqa: PLC0415

            torch.manual_seed(seed)
            embed_config = {
                "theta": {"num_item": len(users), "dim_item": 1},
                "a": {"num_item": len(items), "dim_item": 1},
                "b": {"num_item": len(items), "dim_item": 1},
                "c": {"num_item": len(items), "dim_item": 1},
            }
            params = {
                "models_config": {
                    "IRT": {
                        "embed_config": embed_config,
                        "value_range": 0,
                        "a_range": 0,
                        "D": 1.702,
                    }
                },
                "device": "cpu",
            }
            model = IRT(params, {})
            with torch.no_grad():
                model.embed_layer.a.weight.fill_(_SOFTPLUS_ONE)
                model.embed_layer.a.weight.requires_grad_(False)
                model.embed_layer.c.weight.fill_(-10.0)
                model.embed_layer.c.weight.requires_grad_(False)

            batch = {
                "user_id": torch.tensor(
                    [user_index[item.user_id] for item in used], dtype=torch.long
                ),
                "question_id": torch.tensor(
                    [item_index[item.question_id] for item in used], dtype=torch.long
                ),
                "correctness": torch.tensor(
                    [item.label for item in used], dtype=torch.float64
                ),
            }
            optimizer = torch.optim.Adam(
                [p for p in model.parameters() if p.requires_grad], lr=0.05
            )
            previous = float("inf")
            last_loss = previous
            converged = False
            for epoch in range(int(epochs)):
                optimizer.zero_grad()
                output = model.get_predict_loss(batch)
                loss = output["total_loss"]
                loss.backward()
                optimizer.step()
                last_loss = float(loss.detach().cpu().item())
                if abs(previous - last_loss) < 1e-7 and epoch > 20:
                    converged = True
                    break
                previous = last_loss

            with torch.no_grad():
                b_values = (
                    model.embed_layer.b.weight.detach().cpu().squeeze(-1).tolist()
                )
                theta_values = (
                    model.embed_layer.theta.weight.detach().cpu().squeeze(-1).tolist()
                )
        except ImportError as exc:
            raise MissingDependency(
                self.name, module="edmine/torch", hint=_INSTALL_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 训练失败统一降级
            raise FitFailed(
                self.name, reason=f"edmine_fit_failed:{type(exc).__name__}: {exc}"
            ) from exc

        if len(b_values) != len(items):
            raise FitFailed(
                self.name,
                reason=f"edmine_b_length_mismatch:{len(b_values)}!={len(items)}",
            )

        mean_b = sum(b_values) / len(b_values)
        difficulty_by_item = {
            item_id: max(-8.0, min(8.0, float(b_values[index]) - mean_b))
            for item_id, index in item_index.items()
        }
        ability = {
            user_id: float(theta_values[index])
            for user_id, index in user_index.items()
        }

        log_loss = 0.0
        for item in used:
            probability = sigmoid(
                ability[item.user_id] - difficulty_by_item[item.question_id]
            )
            probability = min(max(probability, 1e-12), 1 - 1e-12)
            log_loss -= item.label * math.log(probability) + (1 - item.label) * math.log(
                1.0 - probability
            )
        log_loss /= len(used)

        estimates = list(skipped)
        for item_id, (count, users_count, correct) in stats.items():
            if item_id not in difficulty_by_item:
                continue
            estimates.append(
                ItemEstimate(
                    item_id=item_id,
                    difficulty=round(difficulty_by_item[item_id], 6),
                    sample_size=count,
                    user_count=users_count,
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
            metrics={
                "epochs": float(epochs),
                "seed": float(seed),
                "converged": 1.0 if converged else 0.0,
                "loss": round(last_loss, 6) if math.isfinite(last_loss) else None,
                "responses_used": float(len(used)),
                "subjects_used": float(len(users)),
                "items_fitted": float(len(difficulty_by_item)),
                "log_loss": round(log_loss, 6),
                "model": "edmine.IRT(a=1,c=0)",
            },
        )


__all__ = ["PyEdmineBackend"]
