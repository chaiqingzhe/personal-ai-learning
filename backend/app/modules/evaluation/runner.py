"""评估编排：数据集 → 候选模型 → 指标 → 报告（项目书 7.6 / 16.2）。

执行顺序刻意写死，便于复现：

1. 按 ``request`` 加载数据集（DB 只读，或 inline，或 CLI 文件）；
2. ``filter_min_samples`` 做最小样本过滤（总量不足直接 422）；
3. ``time_split`` 做时间切分，得到 ``train`` / ``test``；不切分时
   ``train`` 为空，``test`` 是全集（滚动评估，预测只看该条之前的事件）；
4. 每个候选模型在 ``test`` 上滚动预测，再在三个冷启动子集上各算一遍；
5. 组装报告 + 告警（ECE 超限、单调性破坏、覆盖率偏移、样本不足、
   可选后端缺失）。

**不做**的事：不训练、不写库、不发网络请求、不改任何生产状态。整个类只在
admin 离线接口、CLI 与测试里被调用。
"""

from __future__ import annotations

import time
from typing import Mapping, Sequence

from app.kernel.db.database import Database
from app.modules.evaluation.adapters import backend_adapter
from app.modules.evaluation.baselines import (
    BASELINE_FACTORIES,
    Prediction,
    ProbabilityBaseline,
)
from app.modules.evaluation.contracts import (
    COVERAGE_TOLERANCE,
    ECE_ABS_LIMIT,
    MIN_COVERAGE_SAMPLE,
    MIN_SWITCH_SAMPLE,
    BackendNotReady,
    ColdStartSplit,
    EvaluationReport,
    EvaluationRequest,
    EvaluationRunner,
    ModelResult,
    OptionalDependencyMissing,
)
from app.modules.evaluation.dataset import (
    DatasetError,
    EvalDataset,
    EvalRecord,
    load_eval_dataset,
)
from app.modules.evaluation.metrics import compute_metrics


class OfflineEvaluationRunner(EvaluationRunner):
    """``EvaluationRunner`` 的唯一实现（离线）。"""

    def __init__(
        self,
        db: Database | None = None,
        *,
        adapters: Mapping[str, object] | None = None,
    ) -> None:
        self._db = db
        #: 测试可以注入假的适配器；生产留空，用 adapters.py 的真适配器。
        self._adapters = dict(adapters or {})

    # ------------------------------------------------------------------
    # 对外唯一入口
    # ------------------------------------------------------------------
    async def run(self, request: EvaluationRequest) -> EvaluationReport:
        started = time.perf_counter()
        warnings: list[str] = []

        dataset = await load_eval_dataset(self._db, request)
        if dataset.truncated:
            warnings.append(
                f"数据源命中导出上限 max_records={request.max_records}，报告只覆盖"
                "被截断后的样本；请缩小时间窗口后重跑"
            )

        filtered = dataset.filter_min_samples(
            min_samples=request.min_samples,
            min_samples_per_user=request.min_samples_per_user,
            min_samples_per_item=request.min_samples_per_item,
        )
        train, test = filtered.time_split(
            fraction=request.train_fraction,
            at=request.split_at,
        )
        if not test.records:
            raise DatasetError(
                f"时间切分后测试集为空（共 {len(filtered.records)} 条，"
                f"train_fraction={request.train_fraction}）；请增大样本或改用 "
                "--train-fraction 0（不切分）"
            )

        results: list[ModelResult] = []
        for model_name in request.models:
            result = self._evaluate_model(
                model_name,
                request=request,
                test=test,
                train=train,
            )
            results.append(result)
            warnings.extend(result.warnings)

        if len(test.records) < MIN_SWITCH_SAMPLE:
            warnings.append(
                f"评估样本 {len(test.records)} 条 < {MIN_SWITCH_SAMPLE} 条："
                "按项目书 16.2 不满足切流量门槛，本报告只可用于趋势与回归对照"
            )

        duration_ms = (time.perf_counter() - started) * 1000.0
        notes = {
            "dataset_notes": list(dataset.notes),
            "split": {
                "train_fraction": request.train_fraction,
                "split_at": request.split_at.isoformat() if request.split_at else None,
                "train_count": len(train.records),
                "test_count": len(test.records),
            },
            "requested_models": list(request.models),
            "ece_bins": request.ece_bins,
            "bootstrap_resamples": request.bootstrap_resamples,
            "bootstrap_seed": request.bootstrap_seed,
            "half_life_days": request.half_life_days,
        }
        return EvaluationReport(
            dataset_name=dataset.name,
            dataset_source=dataset.source,
            sample_count=len(filtered.records),
            train_count=len(train.records),
            test_count=len(test.records),
            models=tuple(results),
            cold_start_splits=tuple(split.value for split in request.cold_start_splits),
            duration_ms=duration_ms,
            warnings=tuple(dict.fromkeys(warnings)),
            notes=notes,
        )

    # ------------------------------------------------------------------
    # 单模型
    # ------------------------------------------------------------------
    def _predictor(self, model_name: str, request: EvaluationRequest) -> ProbabilityBaseline:
        if model_name == "rule_beta":
            factory = BASELINE_FACTORIES["rule_beta"]
            return factory(  # type: ignore[call-arg]
                half_life_days=request.half_life_days,
                credible_mass=request.credible_mass,
            )
        if model_name == "majority":
            return BASELINE_FACTORIES["majority"]()  # type: ignore[call-arg]
        injected = self._adapters.get(model_name)
        if injected is not None:
            return injected  # type: ignore[return-value]
        return backend_adapter(model_name)

    def _evaluate_model(
        self,
        model_name: str,
        *,
        request: EvaluationRequest,
        test: EvalDataset,
        train: EvalDataset,
    ) -> ModelResult:
        # 不再先跑一次 predict 做「探测」：pyBKT 的 predict 是真实拟合，
        # 探测一次会让同一个训练集拟合两遍。_score 内部已经捕获
        # OptionalDependencyMissing / BackendNotReady 并降级为 skipped。
        predictor = self._predictor(model_name, request)
        return self._score(
            model_name, predictor, request=request, test=test, train=train
        )

    def _score(
        self,
        model_name: str,
        predictor: ProbabilityBaseline,
        *,
        request: EvaluationRequest,
        test: EvalDataset,
        train: EvalDataset,
    ) -> ModelResult:
        try:
            predictions = self._predict(predictor, test.records, train.records)
        except (OptionalDependencyMissing, BackendNotReady) as exc:
            return ModelResult(
                model_name=model_name,
                status="skipped",
                reason=str(exc),
                sample_count=0,
                metrics={},
                cold_start={},
                warnings=(f"{model_name} 已跳过：{exc}",),
            )

        metrics = self._metrics(
            test.records, predictions, request=request
        )
        model_warnings = self._metric_warnings(model_name, metrics, label="全量")
        model_warnings.extend(self._interval_warnings(model_name, predictor, metrics))

        cold_start: dict[str, dict[str, float | None]] = {}
        for split in request.cold_start_splits:
            subset = test.cold_start_subset(
                split,
                train=train if train.records else None,
                seq_length=request.seq_cold_length,
                item_max=request.item_cold_max,
            )
            if not subset.records:
                cold_start[split.value] = {"sample_size": 0.0}
                model_warnings.append(
                    f"{model_name}: 冷启动档 {split.value} 在测试集上没有样本"
                    "（口径与样本量见 docs/integrations/offline_evaluation.md）"
                )
                continue
            history = self._history_for(subset, test=test, train=train)
            try:
                split_predictions = self._predict(
                    predictor, subset.records, history
                )
            except (OptionalDependencyMissing, BackendNotReady) as exc:
                cold_start[split.value] = {"sample_size": 0.0}
                model_warnings.append(f"{model_name}: 冷启动档 {split.value} 跳过：{exc}")
                continue
            cold_start[split.value] = self._metrics(
                subset.records, split_predictions, request=request
            )
            model_warnings.extend(
                self._metric_warnings(
                    model_name, cold_start[split.value], label=split.value
                )
            )

        return ModelResult(
            model_name=model_name,
            status="ok",
            sample_count=len(test.records),
            metrics=metrics,
            cold_start=cold_start,
            warnings=tuple(dict.fromkeys(model_warnings)),
        )

    # ------------------------------------------------------------------
    # 细节
    # ------------------------------------------------------------------
    @staticmethod
    def _predict(
        predictor: ProbabilityBaseline,
        evaluated: Sequence[EvalRecord],
        history: Sequence[EvalRecord],
    ) -> tuple[Prediction, ...]:
        predictions = tuple(predictor.predict(evaluated, history=history))
        if len(predictions) != len(evaluated):
            raise RuntimeError(
                f"模型 {getattr(predictor, 'name', '?')} 返回 {len(predictions)} 条"
                f"预测，但参与评估的记录是 {len(evaluated)} 条"
            )
        return predictions

    @staticmethod
    def _history_for(
        subset: EvalDataset,
        *,
        test: EvalDataset,
        train: EvalDataset,
    ) -> tuple[EvalRecord, ...]:
        """冷启动子集的历史：优先训练集；无切分时用「全集减去子集」。

        刻意**不让测试集互相预热**：三档子集各自独立计算，避免口径互相污染。
        """

        if train.records:
            return train.records
        excluded = set(subset.records)
        return tuple(record for record in test.records if record not in excluded)

    @staticmethod
    def _metrics(
        records: Sequence[EvalRecord],
        predictions: Sequence[Prediction],
        *,
        request: EvaluationRequest,
    ) -> dict[str, float | None]:
        labels = [record.label for record in records]
        probabilities = [item.probability for item in predictions]
        lower = [item.lower for item in predictions]
        upper = [item.upper for item in predictions]
        has_interval = all(item is not None for item in lower) and all(
            item is not None for item in upper
        )
        nominal = None
        for item in predictions:
            if item.nominal_coverage is not None:
                nominal = item.nominal_coverage
                break
        return compute_metrics(
            labels,
            probabilities,
            lower=[float(item) for item in lower] if has_interval else None,
            upper=[float(item) for item in upper] if has_interval else None,
            nominal_coverage=nominal,
            bins=request.ece_bins,
            resamples=request.bootstrap_resamples,
            seed=request.bootstrap_seed,
        )

    @staticmethod
    def _metric_warnings(
        model_name: str,
        metrics: Mapping[str, float | None],
        *,
        label: str,
    ) -> list[str]:
        warnings: list[str] = []
        if metrics.get("auc") is None:
            warnings.append(
                f"{model_name}[{label}]: AUC 不可计算（样本只有单一类别）"
            )
        ece = metrics.get("ece")
        if ece is not None and ece > ECE_ABS_LIMIT:
            warnings.append(
                f"{model_name}[{label}]: ECE={ece:.4f} 超过绝对值上限 "
                f"{ECE_ABS_LIMIT}（项目书 7.6 切换门槛）"
            )
        if metrics.get("calibration_monotonic") == 0.0:
            warnings.append(
                f"{model_name}[{label}]: 校准单调性被破坏"
                f"（{int(metrics.get('monotonic_violations') or 0)} 处逆序），"
                "按 16.2「破单调即否决」"
            )
        deviation = metrics.get("coverage_deviation")
        sample_size = metrics.get("sample_size") or 0.0
        if (
            deviation is not None
            and deviation > COVERAGE_TOLERANCE
            and sample_size >= MIN_COVERAGE_SAMPLE
        ):
            warnings.append(
                f"{model_name}[{label}]: 后验覆盖率 "
                f"{metrics.get('posterior_coverage')} 与标称 "
                f"{metrics.get('posterior_coverage_nominal')} 偏差 "
                f"{deviation:.4f} > {COVERAGE_TOLERANCE}（16.2 口径为 8 个百分点）"
            )
        return warnings

    @staticmethod
    def _interval_warnings(
        model_name: str,
        predictor: ProbabilityBaseline,
        metrics: Mapping[str, float | None],
    ) -> list[str]:
        if getattr(predictor, "provides_interval", False):
            return []
        if metrics.get("posterior_coverage") is None:
            return [
                f"{model_name}: 该基线不提供可信区间，后验覆盖率一项记为 None"
                "（不参与 16.2 的覆盖率判定）"
            ]
        return []


__all__ = ["OfflineEvaluationRunner"]