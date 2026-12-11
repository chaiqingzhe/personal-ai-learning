"""端到端编排：序列 → 切分 → 拟合 → 校准 / 基线 → 参数 JSON。

**不落库**：只写 ``<out>/fsrs_params.json`` 和 ``<out>/fsrs_calibration.csv``。
不建表、不写 ``user_knowledge_states``、不碰 ``scheduler_poc`` 开关。

切分口径：按**卡片最后一次复习时间**排序，取最后 ``test_fraction`` 的卡做测试。
按卡切分（而不是按行切）是必须的——同一张卡的历史横跨训练/测试会泄漏状态，
让 ECE/Brier 虚低，PoC 就失去了否决策略的能力。

判定口径（对应项目书 13.3 的否决条件）：

* 校准曲线倒挂（``bin_monotonic.ok = False``）→ ``fail``：回退固定间隔。
* rating 档位通过率倒挂（``rating_monotonic.ok = False``）→ ``fail``：映射错误。
* 观测数 < 门槛（默认 400 条 **E1/E4**）→ ``insufficient_data``：**不判定通过**，
  参数仅作流水线演示，禁止写入生产。
* ECE 不达标（相对 ``interval_bucket`` 基线降幅 < 15%，或绝对值 > 0.05）→
  ``fail``：项目书 13.3 / CONTRACTS.md 的验收口径是"ECE 相对降幅 ≥15%
  **且** 绝对值 ≤0.05"，两个条件同时成立才算达标。
* 否则 ``pass``（仍需影子运行与异常回退测试，见文档 §6）。

``evaluation.verdict / verdict_reason / comparison`` 三个字段是机器可读的
判定结果：回归测试与 V2 导入脚本只认它们，不解析 ``summary`` 文本。
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Sequence

from . import baseline as baseline_module
from . import calibration
from .builtin import replay_sequences
from .optimizer import FitResult, fit
from .params import build_payload, default_params_path, write_payload
from .records import RatingMappingError, ReviewSequence

__all__ = [
    "DEFAULT_TEST_FRACTION",
    "ECE_ABSOLUTE_MAX",
    "ECE_RELATIVE_IMPROVEMENT_MIN",
    "E1_E4_EVIDENCE",
    "MIN_EVENTS_FOR_PERSONAL_FIT",
    "CALIBRATION_FILENAME",
    "PocResult",
    "compare_with_reference",
    "count_e1_e4_observations",
    "run_poc",
    "split_sequences",
]

#: 单 space 累计 ≥ 400 条 E1/E4 才允许拟合个人参数（项目书 13.3）。
MIN_EVENTS_FOR_PERSONAL_FIT: Final[int] = 400

#: 计入 400 条门槛的证据类型：项目书写的是"E1/E4"，E2/E3/E5 不计入门槛。
E1_E4_EVIDENCE: Final[tuple[str, ...]] = ("E1", "E4")

#: 项目书 13.3 / CONTRACTS.md：ECE 相对基线降幅 ≥15% 且绝对值 ≤0.05。
ECE_RELATIVE_IMPROVEMENT_MIN: Final[float] = 0.15
ECE_ABSOLUTE_MAX: Final[float] = 0.05

#: 测试集卡片占比。
DEFAULT_TEST_FRACTION: Final[float] = 0.2

CALIBRATION_FILENAME: Final[str] = "fsrs_calibration.csv"


@dataclass(frozen=True, slots=True)
class PocResult:
    payload: dict[str, Any]
    evaluation: dict[str, Any]
    fit_result: FitResult
    params_path: Path | None
    calibration_path: Path | None
    verdict: str
    summary: str

    @property
    def ok(self) -> bool:
        return self.verdict == "pass"


def split_sequences(
    sequences: Sequence[ReviewSequence],
    *,
    test_fraction: float = DEFAULT_TEST_FRACTION,
) -> tuple[list[ReviewSequence], list[ReviewSequence]]:
    """按卡片最后一次复习时间切分（时间靠后的卡进测试集）。"""

    if not 0.0 <= test_fraction < 1.0:
        raise RatingMappingError(f"test_fraction 必须在 [0,1)，收到 {test_fraction!r}")
    if not sequences:
        return [], []

    ordered = sorted(
        sequences,
        key=lambda sequence: (sequence.records[-1].review_time, sequence.card_id),
    )
    if test_fraction == 0.0 or len(ordered) < 2:
        return ordered, []

    test_cards = max(1, int(round(len(ordered) * test_fraction)))
    test_cards = min(test_cards, len(ordered) - 1)
    return ordered[:-test_cards], ordered[-test_cards:]


def count_e1_e4_observations(sequences: Sequence[ReviewSequence]) -> tuple[int, int]:
    """统计"可作为观测的 E1/E4 条数"与"带证据标签的观测数"。

    一条复习记录只有在同卡存在前序时才是观测（第一条没有预测也没有间隔，
    ``replay_sequences`` 同样跳过），所以从下标 1 开始数。
    外部 review-log 形态没有 ``evidence_type``（空字符串），此时
    ``tagged == 0``，调用方应退回"按总观测数计"。
    """

    e1e4 = 0
    tagged = 0
    for sequence in sequences:
        for record in sequence.records[1:]:
            evidence = str(record.evidence_type).strip().upper()
            if not evidence:
                continue
            tagged += 1
            if evidence in E1_E4_EVIDENCE:
                e1e4 += 1
    return e1e4, tagged


def compare_with_reference(
    evaluation: dict[str, Any],
    baseline_compare: dict[str, Any],
) -> dict[str, Any]:
    """把 FSRS 指标与两个基线逐项对齐，并给出 13.3 的 ECE 验收判定。

    ``relative_improvement = (baseline - fsrs) / baseline``（正数=FSRS 更好）。
    参考基线固定为 ``interval_bucket``（现行固定间隔策略自己的保持率曲线）；
    ``constant`` 只作下限对照，不参与判定。
    """

    block: dict[str, Any] = {}
    for name in ("constant", "interval_bucket"):
        metrics = baseline_compare[name]["metrics"]
        item: dict[str, Any] = {}
        for metric in ("log_loss", "brier", "ece"):
            candidate = float(evaluation[metric])
            reference = float(metrics[metric])
            if reference > 0:
                improvement: float | None = (reference - candidate) / reference
            else:
                improvement = 0.0 if candidate == 0.0 else None
            item[metric] = {
                "fsrs": round(candidate, 6),
                "baseline": round(reference, 6),
                "relative_improvement": (
                    None if improvement is None else round(improvement, 6)
                ),
            }
        block[name] = item

    ece = float(evaluation["ece"])
    relative = block["interval_bucket"]["ece"]["relative_improvement"]
    relative_ok = relative is not None and relative >= ECE_RELATIVE_IMPROVEMENT_MIN
    absolute_ok = ece <= ECE_ABSOLUTE_MAX
    block["criteria"] = {
        "reference_baseline": "interval_bucket",
        "ece_relative_improvement_min": ECE_RELATIVE_IMPROVEMENT_MIN,
        "ece_absolute_max": ECE_ABSOLUTE_MAX,
        "ece_relative_ok": bool(relative_ok),
        "ece_absolute_ok": bool(absolute_ok),
        "passes": bool(relative_ok and absolute_ok),
    }
    return block


def _write_calibration_csv(bins: Sequence[calibration.Bin], path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["bin", "lower", "upper", "count", "mean_predicted", "mean_actual"])
        for bin_ in bins:
            writer.writerow(
                [
                    bin_.index,
                    f"{bin_.lower:.3f}",
                    f"{bin_.upper:.3f}",
                    bin_.count,
                    "" if bin_.mean_predicted is None else f"{bin_.mean_predicted:.6f}",
                    "" if bin_.mean_actual is None else f"{bin_.mean_actual:.6f}",
                ]
            )
    return path


def _rate(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.4f}"


def run_poc(
    sequences: Sequence[ReviewSequence],
    *,
    out_dir: str | Path | None = None,
    fit_mode: str = "none",
    dry_run: bool = False,
    desired_retention: float = 0.9,
    desired_retention_source: str = "cli",
    n_bins: int = 10,
    test_fraction: float = DEFAULT_TEST_FRACTION,
    min_events: int = MIN_EVENTS_FOR_PERSONAL_FIT,
    build_stats: dict[str, int] | None = None,
    write_outputs: bool = True,
    cross_check_upstream: bool = False,
    generated_at: datetime | None = None,
) -> PocResult:
    """跑一遍完整 PoC，返回结构化结果（以及可选的落盘路径）。"""

    if not sequences:
        raise RatingMappingError("没有可用的复习序列：输入数据为空或全被去重/排除")

    effective_mode = "none" if dry_run else fit_mode
    train, test = split_sequences(sequences, test_fraction=test_fraction)
    if not test:
        # 只有一张卡时无法切分：训练/测试同集合，报告里必须写明。
        train, test = list(sequences), list(sequences)

    fit_result = fit(train, mode=effective_mode)
    params = fit_result.params

    observations_train = replay_sequences(train, params)
    observations_test = replay_sequences(test, params)
    if not observations_test:
        observations_test = observations_train

    evaluation = dict(calibration.summarize(observations_test, n_bins=n_bins))
    rating_pairs = calibration.rating_pass_pairs(test)
    if not rating_pairs:
        rating_pairs = calibration.rating_pass_pairs(sequences)
    rating_monotonic = calibration.rating_monotonicity(rating_pairs).as_dict()
    rating_rates = calibration.rating_pass_rates(rating_pairs)
    evaluation["rating_monotonic"] = rating_monotonic
    evaluation["rating_pass_rates"] = {
        str(rating): value for rating, value in sorted(rating_rates.items())
    }
    evaluation["mean_elapsed_days"] = round(
        sum(obs.elapsed_days for obs in observations_test) / len(observations_test), 6
    ) if observations_test else 0.0

    baseline_train = observations_train or observations_test
    baseline_compare = baseline_module.compare_baselines(
        baseline_train, observations_test, n_bins=n_bins
    )
    comparison = compare_with_reference(evaluation, baseline_compare)
    criteria = comparison["criteria"]

    reviews = sum(len(sequence) for sequence in sequences)
    cards = len(sequences)

    e1e4_observations, evidence_tagged = count_e1_e4_observations(sequences)
    total_observations = sum(max(len(item.records) - 1, 0) for item in sequences)
    gate_basis = "e1_e4_observations"
    if evidence_tagged == 0:
        # 外部 review-log 形态没有 evidence_type：退回按全部观测数计，并写明口径。
        e1e4_observations = total_observations
        gate_basis = "observations_fallback"
    enough_data = e1e4_observations >= min_events

    bin_monotonic = evaluation["bin_monotonic"]
    assert isinstance(bin_monotonic, dict)

    if not bin_monotonic.get("ok") or not rating_monotonic.get("ok"):
        verdict = "fail"
        verdict_reason = "monotonicity"
    elif not enough_data:
        verdict = "insufficient_data"
        verdict_reason = "below_min_events"
    elif not criteria["passes"]:
        verdict = "fail"
        verdict_reason = "ece_criterion"
    else:
        verdict = "pass"
        verdict_reason = "criteria_met"
    evaluation["verdict"] = verdict
    evaluation["verdict_reason"] = verdict_reason
    evaluation["ece_relative_improvement"] = comparison["interval_bucket"]["ece"][
        "relative_improvement"
    ]

    notes: list[str] = []
    if dry_run:
        notes.append(
            "dry-run：未拟合，使用 FSRS-4.5 默认参数跑通全流程；输出不得用于生产。"
        )
    if dry_run is False and effective_mode == "none":
        notes.append("fit_mode=none：使用 FSRS-4.5 默认参数（未拟合）。")
    if fit_result.source == "builtin-coordinate-descent":
        notes.append(
            "参数来自纯 Python 兜底拟合（builtin-coordinate-descent），"
            "不是 fsrs-optimizer 的结果；生产参数必须由 fsrs-optimizer 产出。"
        )
    if fit_result.detail.get("fallback_reason"):
        notes.append(f"fsrs-optimizer 不可用，已回落兜底拟合：{fit_result.detail['fallback_reason']}")
    if not enough_data:
        notes.append(
            f"E1/E4 观测数 {e1e4_observations} < 门槛 {min_events}（项目书 13.3："
            "单 space 累计 ≥400 条 E1/E4 才允许拟合个人参数；"
            f"计数口径={gate_basis}，全部观测 {total_observations}，"
            f"测试集观测 {len(observations_test)}）；"
            "当前参数只能用于流程验证，不得写入生产。"
        )
    if not criteria["passes"]:
        notes.append(
            "ECE 未达 13.3 门槛（相对 interval_bucket 基线降幅 ≥"
            f"{criteria['ece_relative_improvement_min']:.0%} 且绝对值 ≤{ECE_ABSOLUTE_MAX}）："
            f"实际相对降幅={evaluation['ece_relative_improvement']}，"
            f"实际 ECE={evaluation['ece']}。"
        )
    if not test or len(test) == len(sequences):
        notes.append("卡片数不足 2，训练/测试未真正切分，指标偏乐观。")
    if baseline_train is observations_test and not observations_train:
        notes.append("训练观测为空，基线被迫在测试集上拟合，指标偏乐观。")
    notes.append(
        "同保持率下的实际复习量（复习量对比）本 PoC 未实现，需影子运行后再评。"
    )
    notes.append("先修抑制（apply_structural_boost）与 FSRS 叠加，不在本 PoC 范围内。")

    training = {
        "cards": cards,
        "reviews": reviews,
        "train_cards": len(train),
        "test_cards": len(test),
        "observations_train": len(observations_train),
        "observations_test": len(observations_test),
        "observations_e1_e4": e1e4_observations,
        "dropped_duplicates": int((build_stats or {}).get("dropped_duplicates", 0)),
        "merged_sessions": int((build_stats or {}).get("merged_sessions", 0)),
    }
    guardrails = {
        "min_events_for_personal_fit": int(min_events),
        "reviews": reviews,
        "observations": len(observations_test),
        "e1_e4_observations": e1e4_observations,
        "enough_data_basis": gate_basis,
        "enough_data": bool(enough_data),
        "dry_run": bool(dry_run),
        "writes_database": False,
        "note": "本脚本只写 JSON/CSV，不建表、不写库（V2 才建 fsrs_params 表）。",
    }

    payload = build_payload(
        params=params,
        source=fit_result.source,
        fitted=fit_result.fitted,
        desired_retention=desired_retention,
        desired_retention_source=desired_retention_source,
        training=training,
        evaluation=evaluation,
        baseline=baseline_compare,
        comparison=comparison,
        guardrails=guardrails,
        notes=notes,
        detail=fit_result.detail,
        generated_at=generated_at,
    )

    if cross_check_upstream:
        # 懒 import：只有显式开启对拍时才加载 upstream 模块（其内部再懒加载 fsrs）。
        from .upstream import cross_check as _cross_check

        payload["upstream_cross_check"] = _cross_check(
            sequences, params, desired_retention=desired_retention
        )

    params_path: Path | None = None
    calibration_path: Path | None = None
    if write_outputs:
        out_root = Path(out_dir) if out_dir is not None else None
        params_path = write_payload(payload, default_params_path(out_root))
        calibration_path = _write_calibration_csv(
            calibration.calibration_bins(observations_test, n_bins=n_bins),
            (out_root or default_params_path(out_root).parent) / CALIBRATION_FILENAME,
        )

    summary = _render_summary(payload, fit_result)
    if cross_check_upstream:
        summary = summary + "\n" + _render_upstream_summary(
            payload.get("upstream_cross_check", {})
        )
    return PocResult(
        payload=payload,
        evaluation=evaluation,
        fit_result=fit_result,
        params_path=params_path,
        calibration_path=calibration_path,
        verdict=verdict,
        summary=summary,
    )


def _render_summary(payload: dict[str, Any], fit_result: FitResult) -> str:
    evaluation = payload["evaluation"]
    baseline = payload["baseline"]
    comparison = payload["comparison"]
    fsrs_ll = float(evaluation["log_loss"])
    fsrs_brier = float(evaluation["brier"])
    const_ll = float(baseline["constant"]["metrics"]["log_loss"])
    bucket_ll = float(baseline["interval_bucket"]["metrics"]["log_loss"])
    const_brier = float(baseline["constant"]["metrics"]["brier"])
    bucket_brier = float(baseline["interval_bucket"]["metrics"]["brier"])
    ece_improvement = comparison["interval_bucket"]["ece"]["relative_improvement"]

    def delta(candidate: float, reference: float) -> str:
        if reference <= 0:
            return "n/a"
        return f"{(reference - candidate) / reference * 100:+.1f}%"

    lines = [
        "== FSRS 离线 PoC ==",
        f"参数来源        : {payload['source']}（fitted={payload['fitted']}）",
        f"卡片/复习条数   : {payload['training']['cards']} / {payload['training']['reviews']}",
        f"测试观测数      : {evaluation['observations']}"
        f"（E1/E4 {payload['training'].get('observations_e1_e4', 0)}，"
        f"门槛 {payload['guardrails']['min_events_for_personal_fit']}）",
        f"保持率(预测/实际): {_rate(evaluation['mean_predicted'])} / {_rate(evaluation['mean_actual'])}",
        f"log loss        : FSRS {fsrs_ll:.4f} | 常数基线 {const_ll:.4f} ({delta(fsrs_ll, const_ll)}) "
        f"| 间隔分箱基线 {bucket_ll:.4f} ({delta(fsrs_ll, bucket_ll)})",
        f"Brier           : FSRS {fsrs_brier:.4f} | 常数基线 {const_brier:.4f} ({delta(fsrs_brier, const_brier)}) "
        f"| 间隔分箱基线 {bucket_brier:.4f} ({delta(fsrs_brier, bucket_brier)})",
        f"ECE / MCE       : {evaluation['ece']:.4f} / {evaluation['mce']:.4f}"
        f"（相对间隔基线 {_pct(ece_improvement)}；门槛 ≥+15% 且 ECE ≤0.05）",
        f"校准单调性      : {'OK' if evaluation['bin_monotonic']['ok'] else 'FAIL'}"
        f"（检查 {evaluation['bin_monotonic']['checked']} 箱）",
        f"rating 单调性   : {'OK' if evaluation['rating_monotonic']['ok'] else 'FAIL'}"
        f"（检查 {evaluation['rating_monotonic']['checked']} 档）",
        f"结论            : {evaluation['verdict']}（{evaluation.get('verdict_reason', '-')}）",
        f"参数来源细节    : {fit_result.detail.get('reason') or fit_result.detail.get('note') or '-'}",
    ]
    return "\n".join(lines)


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value * 100:+.1f}%"


def _metric(value: Any) -> str:
    if value is None:
        return "n/a"
    return f"{float(value):.3e}"


def _render_upstream_summary(block: dict[str, Any]) -> str:
    """对拍摘要的一行（与 ``_render_summary`` 的列宽风格保持一致）。"""

    status = str(block.get("status", "unavailable"))
    if status == "ok":
        first = block.get("first_step") or {}
        multi = block.get("multi_step") or {}
        return (
            f"上游对拍        : ok（fsrs {block.get('upstream_version')}，"
            f"{block.get('samples')} 步）首步 S rel={_metric(first.get('stability_max_rel_diff'))}"
            f" / R abs={_metric(first.get('retrievability_max_abs_diff'))}"
            f"；多步 S rel={_metric(multi.get('stability_max_rel_diff'))}"
            "（D 更新族差异，见报告 notes）"
        )
    if status == "insufficient_data":
        return "上游对拍        : insufficient_data（没有 ≥2 条记录的序列，未产生对拍步）"
    notes = block.get("notes") or []
    reason = str(notes[0]).splitlines()[0] if notes else "-"
    return f"上游对拍        : unavailable（{reason}）"