"""py-irt（nd-ball/py-irt，MIT）1PL 适配器。

真实拟合流程（py-irt 0.8.x）：

1. 把 ``attempt_events`` 聚合成每用户一行的 JSONL：
   ``{"subject_id": "...", "responses": {"item_id": 1/0}}``；
2. ``IrtConfig(model_type="1pl", epochs=..., seed=...)``；
3. ``IrtModelTrainer(...).train(device="cpu")``；
4. ``trainer.best_params["diff"]`` 按 ``item_ids`` 映射回题目 UUID。

torch / py_irt 只在 ``fit()`` 内 import；模块导入期零副作用。
"""

from __future__ import annotations

import json
import math
import tempfile
from pathlib import Path
from typing import Any, ClassVar, Sequence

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


def _write_subject_jsonl(
    responses: Sequence[AttemptRecord], path: Path
) -> dict[str, dict[str, int]]:
    grouped: dict[str, dict[str, int]] = {}
    for item in responses:
        grouped.setdefault(item.user_id, {})[item.question_id] = item.label
    with path.open("w", encoding="utf-8") as handle:
        for subject_id, answers in grouped.items():
            handle.write(
                json.dumps(
                    {"subject_id": subject_id, "responses": answers},
                    ensure_ascii=False,
                )
            )
            handle.write("\n")
    return grouped


def _as_float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return number


class PyIrtBackend(CalibrationBackend):
    """py-irt 1PL（贝叶斯变分推断）后端。"""

    name: ClassVar[str] = "py-irt"
    model_version: ClassVar[str] = "pyirt-1pl-v1"
    scale: ClassVar[str] = IRT_LOGIT_SCALE
    requirement: ClassVar[str] = "py-irt>=0.8,<0.9（依赖 torch）"

    @classmethod
    def available(cls) -> bool:
        return module_available("py_irt") and module_available("torch")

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
                self.name, module="py_irt/torch", hint=_INSTALL_HINT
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

        try:
            import torch  # noqa: PLC0415 - 重型依赖，只在真正拟合时导入
            from py_irt.config import IrtConfig  # noqa: PLC0415
            from py_irt.training import IrtModelTrainer  # noqa: PLC0415

            torch.manual_seed(seed)
            with tempfile.TemporaryDirectory(prefix="eval-worker-pyirt-") as tmp:
                data_path = Path(tmp) / "responses.jsonl"
                grouped = _write_subject_jsonl(used, data_path)
                config = IrtConfig(
                    model_type="1pl",
                    epochs=int(epochs),
                    seed=int(seed),
                    log_every=max(int(epochs), 1),
                )
                trainer = IrtModelTrainer(
                    data_path=data_path, config=config, verbose=False
                )
                trainer.train(device="cpu")
                params = trainer.best_params or getattr(trainer, "last_params", None)
        except ImportError as exc:
            raise MissingDependency(
                self.name, module="py_irt/torch", hint=_INSTALL_HINT
            ) from exc
        except Exception as exc:  # noqa: BLE001 - 第三方训练失败统一降级
            raise FitFailed(
                self.name, reason=f"py_irt_fit_failed:{type(exc).__name__}: {exc}"
            ) from exc

        if not params:
            raise FitFailed(self.name, reason="py_irt_returned_no_params")

        raw_diff = params.get("diff") or params.get("difficulty") or []
        item_ids = params.get("item_ids") or {}
        ability = params.get("ability") or []
        subject_ids = params.get("subject_ids") or {}

        difficulty_by_item: dict[str, float] = {}
        for index, value in enumerate(raw_diff):
            item_id = item_ids.get(index, item_ids.get(str(index)))
            number = _as_float(value)
            if item_id is None or number is None:
                continue
            difficulty_by_item[str(item_id)] = max(-8.0, min(8.0, number))

        abilities: dict[str, float] = {}
        for index, value in enumerate(ability):
            subject_id = subject_ids.get(index, subject_ids.get(str(index)))
            number = _as_float(value)
            if subject_id is not None and number is not None:
                abilities[str(subject_id)] = number

        log_loss = 0.0
        for item in used:
            probability = sigmoid(
                abilities.get(item.user_id, 0.0)
                - difficulty_by_item.get(item.question_id, 0.0)
            )
            probability = min(max(probability, 1e-12), 1 - 1e-12)
            log_loss -= item.label * math.log(probability) + (1 - item.label) * math.log(
                1.0 - probability
            )
        log_loss /= len(used)

        estimates = list(skipped)
        for item_id, (count, users, correct) in stats.items():
            if item_id not in difficulty_by_item:
                if item_id in eligible:
                    estimates.append(
                        ItemEstimate(
                            item_id=item_id,
                            sample_size=count,
                            user_count=users,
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
            metrics={
                "epochs": float(epochs),
                "seed": float(seed),
                "responses_used": float(len(used)),
                "subjects_used": float(len(grouped)),
                "items_fitted": float(len(difficulty_by_item)),
                "log_loss": round(log_loss, 6),
                "model_type": "1pl",
            },
        )


__all__ = ["PyIrtBackend"]
