"""``evaluation`` 模块测试：指标数值、三档口径、基线对拍、API 与 CLI。

全部用**合成数据**：不联网、不依赖任何可选库（pyBKT / py-irt / PyEdmine）、
不需要 GPU、不需要 torch。数值断言尽量手算，避免变成「实现的自拍照」。
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.modules.evaluation.adapters import (
    PyBKTAdapter,
    PyEdmineAdapter,
    PyIrtAdapter,
    backend_adapter,
    describe_backends,
    requirement_line,
)
from app.modules.evaluation.baselines import (
    MajorityBaseline,
    RuleBetaBaseline,
    decay_factor,
)
from app.modules.evaluation.cli import main as cli_main
from app.modules.evaluation.contracts import (
    COLD_START_SPLITS,
    SUPPORTED_MODELS,
    BackendNotReady,
    ColdStartSplit,
    DatasetSource,
    EvaluationRequest,
)
from app.modules.evaluation.dataset import (
    DatasetError,
    EvalDataset,
    load_records_from_csv,
    load_records_from_file,
    load_records_from_jsonl,
    records_from_mappings,
)
from app.modules.evaluation.metrics import (
    beta_interval,
    bootstrap_interval,
    brier_score,
    calibration_bins,
    calibration_monotonicity,
    cohens_kappa,
    compute_metrics,
    expected_calibration_error,
    log_loss,
    posterior_coverage,
    roc_auc,
)
from app.modules.evaluation.runner import OfflineEvaluationRunner

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
BASE = "/api/v1/evaluation"
SPACE_ID = UUID("11111111-1111-1111-1111-111111111111")
USER_ID = UUID("22222222-2222-2222-2222-222222222222")
KP_ID = UUID("33333333-3333-3333-3333-333333333333")
QUESTION_IDS = (
    UUID("44444444-4444-4444-4444-444444444444"),
    UUID("55555555-5555-5555-5555-555555555555"),
    UUID("66666666-6666-6666-6666-666666666666"),
)


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def headers(role: str = "admin", space_id: UUID = SPACE_ID) -> dict[str, str]:
    return {
        "X-User-Id": str(USER_ID),
        "X-Space-Id": str(space_id),
        "X-Role": role,
    }


def load_fixture(name: str) -> EvalDataset:
    return EvalDataset(
        name=name,
        source="json",
        records=load_records_from_file(FIXTURES / name),
    )


def row(
    user: str,
    question: str,
    correct: bool,
    minute: int,
    *,
    kp: str = "kp1",
    evidence: str = "E1",
) -> dict[str, object]:
    stamp = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc) + timedelta(minutes=minute)
    return {
        "userId": user,
        "questionId": question,
        "knowledgePointId": kp,
        "evidenceType": evidence,
        "isCorrect": correct,
        "createdAt": stamp.isoformat(),
    }


def inline_request(
    records,
    *,
    models: tuple[str, ...] = ("rule_beta", "majority"),
    train_fraction: float | None = 0.7,
    resamples: int = 50,
) -> EvaluationRequest:
    mappings = tuple(
        record.to_dict() if hasattr(record, "to_dict") else dict(record)
        for record in records
    )
    return EvaluationRequest(
        dataset_source=DatasetSource.INLINE,
        dataset_name="inline",
        records=mappings,
        models=models,
        train_fraction=train_fraction,
        bootstrap_resamples=resamples,
    )


# ---------------------------------------------------------------------------
# 1. 指标：手算数值
# ---------------------------------------------------------------------------
def test_metrics_auc_known_values() -> None:
    # 正类 0.35/0.8，负类 0.1/0.4：3 对正确、1 对逆序 → 0.75
    assert roc_auc([0, 0, 1, 1], [0.1, 0.4, 0.35, 0.8]) == pytest.approx(0.75)
    # 完全并列 → 0.5（平均秩）
    assert roc_auc([1, 0], [0.5, 0.5]) == pytest.approx(0.5)
    # 完全可分 → 1.0
    assert roc_auc([0, 1], [0.2, 0.9]) == pytest.approx(1.0)
    # 单一类别 → 无定义
    assert roc_auc([1, 1, 1], [0.2, 0.3, 0.4]) is None


def test_metrics_log_loss_and_brier_known_values() -> None:
    # −ln(0.9) = 0.10536051565782628
    assert log_loss([1, 0], [0.9, 0.1]) == pytest.approx(0.10536051565782628)
    # mean[(0.1)², (0.1)²] = 0.01
    assert brier_score([1, 0], [0.9, 0.1]) == pytest.approx(0.01)
    # 概率被夹住，不抛 math domain error（−ln(1e-12) ≈ 27.631）
    assert log_loss([1], [0.0]) == pytest.approx(27.631021115928547)


def test_metrics_ece_known_value() -> None:
    labels = [1, 1, 0, 0]
    probs = [0.95, 0.85, 0.15, 0.05]
    # 每箱 1 条：|1−0.95| + |1−0.85| + |0−0.15| + |0−0.05| = 0.4 → /4 = 0.10
    assert expected_calibration_error(labels, probs, n_bins=10) == pytest.approx(0.10)
    # 分箱明细：4 条 → 4 个非空箱，各自 count=1
    bins = calibration_bins(labels, probs, n_bins=10)
    assert len(bins) == 4
    assert [item.index for item in bins] == [0, 1, 8, 9]
    assert all(item.count == 1 for item in bins)


def test_metrics_calibration_monotonicity_perfect() -> None:
    labels = [0, 0, 1, 1]
    probs = [0.05, 0.05, 0.95, 0.95]
    report = calibration_monotonicity(calibration_bins(labels, probs))
    assert report.monotonic is True
    assert report.violations == ()
    # 完美校准的极端形态：ECE = 0.05（每箱 conf 与 acc 差 0.05）
    assert expected_calibration_error(labels, probs) == pytest.approx(0.05)


def test_metrics_calibration_monotonicity_reversed_warns() -> None:
    # 反向校准：高置信度箱子实测通过率反而低 → 破单调
    labels = [0, 0, 1, 1]
    probs = [0.9, 0.9, 0.1, 0.1]
    report = calibration_monotonicity(calibration_bins(labels, probs))
    assert report.monotonic is False
    assert len(report.violations) == 1
    previous_conf, previous_obs, current_conf, current_obs = report.violations[0]
    assert previous_conf < current_conf
    assert previous_obs > current_obs


def test_metrics_bootstrap_reproducible() -> None:
    labels = [1, 0, 1, 1, 0, 0, 1, 0, 1, 0, 1, 1]
    probs = [0.9, 0.2, 0.7, 0.6, 0.4, 0.3, 0.8, 0.1, 0.55, 0.45, 0.65, 0.75]
    first = bootstrap_interval(labels, probs, roc_auc, resamples=200, seed=7)
    second = bootstrap_interval(labels, probs, roc_auc, resamples=200, seed=7)
    assert first == second  # 固定种子 → 逐位一致
    assert first.estimate == pytest.approx(roc_auc(labels, probs))
    assert first.lower is not None and first.upper is not None
    assert first.lower <= first.upper
    assert 0.0 <= first.lower <= 1.0 and 0.0 <= first.upper <= 1.0
    # 重采样次数够时给出区间，而不是 None
    assert first.resamples >= 20


def test_metrics_posterior_coverage_and_kappa() -> None:
    # 单箱：5 正 5 负 → 实测 0.5，区间 [0.2, 0.8] 盖住 → 覆盖率 1.0
    labels = [1] * 5 + [0] * 5
    probs = [0.5] * 10
    assert posterior_coverage(labels, probs, [0.2] * 10, [0.8] * 10) == pytest.approx(1.0)
    # 过度自信：同一批样本，窄区间 [0.7, 0.9] 不含 0.5 → 覆盖率 0
    assert posterior_coverage(labels, probs, [0.7] * 10, [0.9] * 10) == pytest.approx(0.0)

    # 两箱一命中一落空 → 0.5
    two_bins = [1, 1, 0, 0]
    two_probs = [0.9, 0.9, 0.1, 0.1]
    low = [0.5, 0.5, 0.2, 0.2]
    high = [1.0, 1.0, 0.4, 0.4]
    # 0.9 箱：实测 1.0 ∈ [0.5, 1.0] → 命中；0.1 箱：实测 0.0 ∉ [0.2, 0.4]
    assert posterior_coverage(two_bins, two_probs, low, high) == pytest.approx(0.5)

    # κ：po=0.75, pe=0.5 → 0.5
    assert cohens_kappa([1, 1, 0, 0], [1, 1, 0, 1]) == pytest.approx(0.5)
    # 双方都恒定同类 → 无定义
    assert cohens_kappa([1, 1], [1, 1]) is None


def test_metrics_compute_metrics_carries_intervals() -> None:
    labels = [0, 0, 1, 1]
    probs = [0.1, 0.4, 0.35, 0.8]
    metrics = compute_metrics(
        labels,
        probs,
        lower=[0.0] * 4,
        upper=[1.0] * 4,
        nominal_coverage=0.90,
        bins=4,
        resamples=50,
        seed=1,
    )
    assert metrics["auc"] == pytest.approx(0.75)
    assert metrics["sample_size"] == 4.0
    assert metrics["posterior_coverage"] == pytest.approx(1.0)
    assert metrics["posterior_coverage_nominal"] == pytest.approx(0.90)
    assert metrics["coverage_deviation"] == pytest.approx(0.10)
    assert metrics["calibration_monotonic"] == 1.0
    for key in ("log_loss", "brier", "ece", "mce", "auc_lower", "ece_lower"):
        assert key in metrics


# ---------------------------------------------------------------------------
# 2. 数据集：加载、切分、过滤
# ---------------------------------------------------------------------------
def test_dataset_time_split() -> None:
    rows = [row("u1", "q1", index % 2 == 0, index * 5) for index in range(10)]
    dataset = EvalDataset(
        name="split", source="inline", records=records_from_mappings(rows)
    )
    assert len(dataset.records) == 10

    train, test = dataset.time_split(fraction=0.5)
    assert len(train.records) == 5
    assert len(test.records) == 5
    # 时间有序、无重叠、order 不被重算
    assert max(record.created_at for record in train.records) < min(
        record.created_at for record in test.records
    )
    assert [record.order for record in test.records] == [6, 7, 8, 9, 10]
    assert set(train.records).isdisjoint(set(test.records))

    cutoff = dataset.records[7].created_at
    at_train, at_test = dataset.time_split(at=cutoff)
    assert len(at_train.records) == 7
    assert len(at_test.records) == 3

    # 不切分：train 空、test 全集（滚动评估）
    no_train, everything = dataset.time_split(fraction=None)
    assert no_train.records == ()
    assert len(everything.records) == 10


def test_dataset_min_samples_filter() -> None:
    rows = [
        row("u1", "q1", True, 0),
        row("u1", "q1", False, 5),
        row("u1", "q2", True, 10),
        row("u2", "q3", True, 15),
    ]
    dataset = EvalDataset(
        name="filter", source="inline", records=records_from_mappings(rows)
    )

    filtered = dataset.filter_min_samples(min_samples_per_user=2)
    assert {record.user_id for record in filtered.records} == {"u1"}
    assert len(filtered.records) == 3

    by_item = dataset.filter_min_samples(min_samples_per_item=2)
    assert {record.question_id for record in by_item.records} == {"q1"}

    with pytest.raises(DatasetError) as info:
        dataset.filter_min_samples(min_samples=10)
    assert "min_samples=10" in str(info.value)


def test_dataset_file_loaders(tmp_path: Path) -> None:
    jsonl_path = tmp_path / "records.jsonl"
    jsonl_path.write_text(
        "\n".join(
            json.dumps(item)
            for item in [
                row("u1", "q1", True, 0),
                row("u1", "q2", False, 5),
                row("u2", "q1", True, 10),
            ]
        ),
        encoding="utf-8",
    )
    records = load_records_from_jsonl(jsonl_path)
    assert len(records) == 3
    assert [record.order for record in records if record.user_id == "u1"] == [1, 2]

    csv_path = tmp_path / "records.csv"
    csv_path.write_text(
        "userId,questionId,evidenceType,isCorrect,createdAt\n"
        "u1,q1,E1,true,2026-06-01T09:00:00Z\n"
        "u1,q2,E4,0,2026-06-01T09:10:00Z\n",
        encoding="utf-8",
    )
    csv_records = load_records_from_csv(csv_path)
    assert [record.is_correct for record in csv_records] == [True, False]
    assert [record.evidence_type for record in csv_records] == ["E1", "E4"]

    # Windows / Excel 导出的 BOM 头不能把第一行弄坏
    bom_path = tmp_path / "bom.jsonl"
    bom_path.write_text(
        json.dumps(row("u1", "q1", True, 0)) + "\n",
        encoding="utf-8-sig",
    )
    assert len(load_records_from_jsonl(bom_path)) == 1


def test_dataset_rejects_bad_rows() -> None:
    with pytest.raises(DatasetError) as info:
        load_records_from_file(FIXTURES / "eval_invalid.json")
    assert "isCorrect" in str(info.value)

    with pytest.raises(DatasetError):
        records_from_mappings([{"questionId": "q1", "isCorrect": True}])
    with pytest.raises(DatasetError):
        records_from_mappings([{"userId": "u1", "isCorrect": True}])
    with pytest.raises(DatasetError):
        records_from_mappings([{"userId": "u1", "questionId": "q1", "isCorrect": True, "evidenceType": "E9"}])


# ---------------------------------------------------------------------------
# 3. 冷启动三档（fixture 手工设计，期望值可手算）
# ---------------------------------------------------------------------------
def test_cold_start_seq_end_5() -> None:
    dataset = load_fixture("eval_cold_start.json")
    assert len(dataset.records) == 20

    # 全量口径：u1 7 条、u2 7 条、u3 6 条 → 各自前 5 条 = 15 条
    whole = dataset.cold_start_subset(ColdStartSplit.SEQ_END_5)
    assert len(whole.records) == 15
    assert all(record.order <= 5 for record in whole.records)

    train, test = dataset.time_split(fraction=0.7)
    assert (len(train.records), len(test.records)) == (14, 6)
    seq = test.cold_start_subset(ColdStartSplit.SEQ_END_5, train=train)
    assert [record.order for record in seq.records] == [1, 2, 3, 4, 5]


def test_cold_start_que_num_5() -> None:
    dataset = load_fixture("eval_cold_start.json")
    train, test = dataset.time_split(fraction=0.7)

    # 训练集计数：q_hot=10、q_coldA=2、q_coldB=2 → 只有后两者算「冷题目」
    counts = train.item_counts()
    assert counts["q_hot"] == 10
    assert counts["q_coldA"] == 2
    assert counts["q_coldB"] == 2

    que = test.cold_start_subset(ColdStartSplit.QUE_NUM_5, train=train)
    assert {record.question_id for record in que.records} == {"q_coldA", "q_coldB"}
    assert [record.order for record in que.records] == [1, 2, 3, 5, 6]


def test_cold_start_double_cold() -> None:
    dataset = load_fixture("eval_cold_start.json")
    train, test = dataset.time_split(fraction=0.7)

    double = test.cold_start_subset(ColdStartSplit.DOUBLE_COLD, train=train)
    # order 6 是冷题目但已超过前 5 次交互 → 排除
    assert [record.order for record in double.records] == [1, 2, 3, 5]
    assert all(record.order <= 5 for record in double.records)
    assert all(
        record.question_id in {"q_coldA", "q_coldB"} for record in double.records
    )

    seq = test.cold_start_subset(ColdStartSplit.SEQ_END_5, train=train)
    que = test.cold_start_subset(ColdStartSplit.QUE_NUM_5, train=train)
    # 三档互不相同，说明口径真的在起作用（不是同一份子集换名字）
    assert len({seq.records, que.records, double.records}) == 3


def test_cold_start_boundaries_exactly_five() -> None:
    """边界值：刚好 5 条算冷、第 6 条不算；题目恰好出现 5 次算冷、6 次不算。"""

    rows = [
        row("u1", "q1", True, index * 5) for index in range(5)
    ] + [
        row("u2", "q1", True, index * 5 + 1) for index in range(6)
    ]
    dataset = EvalDataset(
        name="boundary", source="inline", records=records_from_mappings(rows)
    )
    seq = dataset.cold_start_subset(ColdStartSplit.SEQ_END_5)
    assert len(seq.records) == 10  # u1 刚好 5 条全留；u2 的 6 条只留前 5
    assert max(record.order for record in seq.records) == 5

    train = EvalDataset(
        name="train",
        source="inline",
        records=records_from_mappings(
            [row("u1", "q5", True, index) for index in range(5)]
            + [row("u1", "q6", False, 100 + index) for index in range(6)]
        ),
    )
    test = EvalDataset(
        name="test",
        source="inline",
        records=records_from_mappings(
            [row("u2", "q5", True, 200), row("u2", "q6", True, 205)]
        ),
    )
    assert train.item_counts() == {"q5": 5, "q6": 6}
    que = test.cold_start_subset(ColdStartSplit.QUE_NUM_5, train=train)
    assert [record.question_id for record in que.records] == ["q5"]


def test_cold_start_without_train_falls_back_to_evaluated_set() -> None:
    dataset = load_fixture("eval_cold_start.json")
    subset = dataset.cold_start_subset(ColdStartSplit.QUE_NUM_5)
    assert subset.notes != dataset.notes
    assert any("无训练集" in note for note in subset.notes)
    # 全集里 q_coldA=5、q_coldB=4、q_hot=11 → q_hot 不算冷
    assert {record.question_id for record in subset.records} == {"q_coldA", "q_coldB"}


# ---------------------------------------------------------------------------
# 4. 基线：与生产公式逐点对拍
# ---------------------------------------------------------------------------
def test_rule_beta_matches_production_formula() -> None:
    """用 ``attempts.estimator`` 的纯函数复算同一序列，逐点比对概率。"""

    from app.kernel.contracts.evidence import EVIDENCE_WEIGHTS_BY_CODE
    from app.modules.attempts import estimator as production

    rows = [
        row("u1", "q1", True, 0, evidence="E1"),
        row("u1", "q2", False, 60, evidence="E1"),  # 1 小时后
        row("u1", "q3", True, 60 + 24 * 60 * 3, evidence="E4"),  # 3 天后
        row("u1", "q1", True, 60 + 24 * 60 * 3 + 5, evidence="E2"),  # 不进后验
        row("u1", "q2", True, 60 + 24 * 60 * 10, evidence="E5"),  # 10 天后
        row("u1", "q3", False, 60 + 24 * 60 * 40, evidence="E1"),  # 40 天后
    ]
    records = records_from_mappings(rows)
    predictions = RuleBetaBaseline().predict(records)
    assert len(predictions) == len(records)

    state = production.BetaState()
    for index, record in enumerate(records):
        alpha, beta = production.posterior(state, record.created_at)
        expected = alpha / (alpha + beta)
        assert predictions[index].probability == pytest.approx(expected, abs=1e-12)
        # 区间也要一致（metrics 里复写的 beta_interval）
        expected_low, expected_high = production.interval(state, record.created_at)
        assert predictions[index].lower == pytest.approx(expected_low, abs=1e-5)
        assert predictions[index].upper == pytest.approx(expected_high, abs=1e-5)
        state = production.apply_sample(
            state,
            production.EvidenceSample(
                evidence_type=production.EvidenceType(record.evidence_type),
                is_correct=record.is_correct,
                evidence_weight=EVIDENCE_WEIGHTS_BY_CODE[record.evidence_type],
                occurred_at=record.created_at,
            ),
        )

    # 衰减函数也逐点一致
    for delta in (0.0, 1.0, 45.0, 90.0):
        assert decay_factor(delta, 45.0) == pytest.approx(
            production.decay_factor(delta, 45.0),
            abs=1e-15,
        )


def test_rule_beta_predicts_before_update() -> None:
    # 第一条记录没有任何证据 → Beta(1,1) → 0.5，且区间几乎是整条 [0,1]
    records = records_from_mappings([row("u1", "q1", True, 0)])
    prediction = RuleBetaBaseline().predict(records)[0]
    assert prediction.probability == pytest.approx(0.5)
    # Beta(1,1) 的 [5%, 95%] 分位就是 [0.05, 0.95]
    assert prediction.lower == pytest.approx(0.05, abs=1e-3)
    assert prediction.upper == pytest.approx(0.95, abs=1e-3)
    assert prediction.nominal_coverage == pytest.approx(0.90)


def test_majority_baseline_is_constant() -> None:
    dataset = load_fixture("eval_basic.json")
    records = dataset.records
    baseline = MajorityBaseline()
    predictions = baseline.predict(records)
    expected_rate = sum(1 for record in records if record.is_correct) / len(records)
    assert all(item.probability == pytest.approx(expected_rate) for item in predictions)
    assert baseline.provides_interval is False
    assert baseline.majority_label(records) == (
        1 if expected_rate >= 0.5 else 0
    )
    # 全负样本 → 多数类 0
    negative = records_from_mappings(
        [row("u1", "q1", False, 0), row("u1", "q2", False, 5)]
    )
    assert MajorityBaseline().majority_label(negative) == 0


# ---------------------------------------------------------------------------
# 5. 可选后端：缺失即 skipped，绝不抛
# ---------------------------------------------------------------------------
def test_optional_backends_degrade_to_skipped() -> None:
    dataset = load_fixture("eval_basic.json")

    async def _run() -> None:
        request = inline_request(
            dataset.records,
            models=("rule_beta", "pybkt", "py_irt", "pyedmine"),
            resamples=20,
        )
        report = await OfflineEvaluationRunner().run(request)
        for name in ("py_irt", "pyedmine"):
            result = report.model(name)
            assert result is not None
            assert result.status == "skipped"
            assert result.reason
        pybkt_result = report.model("pybkt")
        assert pybkt_result is not None
        if PyBKTAdapter().is_available():
            # 装了 pyBKT：有训练切分就真拟合；没有则仍是 skipped。
            assert pybkt_result.status in {"ok", "skipped"}
        else:
            assert pybkt_result.status == "skipped"
        assert report.model("rule_beta").status == "ok"
        assert any("已跳过" in warning for warning in report.warnings)

    asyncio.run(_run())


def test_optional_backend_availability_and_hints() -> None:
    for name in ("pybkt", "py_irt", "pyedmine"):
        adapter = backend_adapter(name)
        assert isinstance(adapter.is_available(), bool)
        descriptor = adapter.describe()
        expected = "fit_predict" if name == "pybkt" else "v1_interface_only"
        assert descriptor["model_implementation"] == expected
        assert descriptor["status"] in {"available", "missing"}
        assert descriptor["install_hint"]
        assert descriptor["license"]

    backends = describe_backends()
    assert {item["name"] for item in backends} == {"pybkt", "py_irt", "pyedmine"}
    # 安装说明来自 requirements-eval.txt，而不是代码里写死的版本
    assert requirement_line("pyBKT")
    assert requirement_line("py-irt")
    assert requirement_line("PyEdmine")
    assert "requirements-eval.txt" in describe_backends()[0]["install_hint"]


def test_optional_backend_data_conversion() -> None:
    records = load_records_from_file(FIXTURES / "eval_basic.json")
    evaluated, history = records[:8], records[8:]

    for adapter_cls, expected_prefix in (
        (PyBKTAdapter, "long_table"),
        (PyIrtAdapter, "triples"),
        (PyEdmineAdapter, "triples"),
    ):
        adapter = adapter_cls()
        payload = adapter.convert(evaluated, history=history)
        assert payload["backend"] == adapter.name
        assert payload["format"].startswith(expected_prefix)
        assert payload["counts"]["interactions"] == 12
        assert payload["counts"]["evaluated"] == 8
        assert len(payload["rows"]) == 12
        assert all(len(item) == 3 for item in payload["rows"])
        assert sum(
            1 for item in payload["interactions"] if item["is_evaluated"]
        ) == 8

    # pyBKT 用技能列，py-irt / PyEdmine 用题目列
    pybkt_rows = PyBKTAdapter().convert(evaluated, history=history)["rows"]
    assert pybkt_rows[0][1] == "kp1"
    py_irt_rows = PyIrtAdapter().convert(evaluated, history=history)["rows"]
    assert py_irt_rows[0][1] in {"q1", "q2", "q3"}


def test_pybkt_requires_train_history() -> None:
    """没有训练切分时拒绝用测试集自训：必须降级而不是前视泄漏。"""

    records = load_fixture("eval_basic.json").records
    with pytest.raises(BackendNotReady) as excinfo:
        PyBKTAdapter().predict(records)
    assert excinfo.value.reason == "pybkt_requires_train_split"


@pytest.mark.skipif(
    not PyBKTAdapter().is_available(),
    reason="pyBKT 未安装（离线评估可选依赖）",
)
def test_pybkt_fits_and_predicts_on_synthetic_data() -> None:
    """装了 pyBKT 就真拟合、真预测：长度对齐、概率合法、不是常数 0.5。"""

    rows = []
    for user in ("u1", "u2", "u3", "u4"):
        for skill in ("kp1", "kp2"):
            for index in range(8):
                rows.append(
                    {
                        "userId": user,
                        "questionId": f"q_{user}_{skill}_{index}",
                        "knowledgePointId": skill,
                        "evidenceType": "E1",
                        "isCorrect": (index + len(user) + len(skill)) % 3 != 0,
                        "createdAt": (
                            datetime(2026, 1, 1, tzinfo=timezone.utc)
                            + timedelta(minutes=index)
                        ).isoformat(),
                    }
                )
    records = records_from_mappings(rows)
    train, test = records[:56], records[56:]
    predictions = PyBKTAdapter().predict(test, history=train)
    assert len(predictions) == len(test)
    assert all(0.0 <= item.probability <= 1.0 for item in predictions)
    assert len({round(item.probability, 6) for item in predictions}) > 1


# ---------------------------------------------------------------------------
# 6. Runner 编排
# ---------------------------------------------------------------------------
def test_runner_report_structure() -> None:
    dataset = load_fixture("eval_cold_start.json")

    async def _run() -> None:
        report = await OfflineEvaluationRunner().run(
            inline_request(dataset.records, resamples=30)
        )
        assert report.sample_count == 20
        assert report.train_count == 14
        assert report.test_count == 6
        assert report.cold_start_splits == tuple(
            split.value for split in COLD_START_SPLITS
        )
        rule = report.model("rule_beta")
        assert rule is not None and rule.status == "ok"
        assert set(rule.cold_start) == {
            "seqEnd5",
            "queNum5",
            "double_cold",
        }
        assert rule.cold_start["seqEnd5"]["sample_size"] == 5.0
        assert rule.cold_start["queNum5"]["sample_size"] == 5.0
        assert rule.cold_start["double_cold"]["sample_size"] == 4.0
        for key in (
            "auc",
            "log_loss",
            "brier",
            "ece",
            "posterior_coverage",
            "calibration_monotonic",
        ):
            assert key in rule.metrics
        payload = report.to_dict()
        json.dumps(payload, ensure_ascii=False)  # 必须可直接落盘
        assert payload["metrics_version"] == report.metrics_version
        assert payload["models"][0]["status"] == "ok"

    asyncio.run(_run())


def test_runner_empty_dataset_raises_readable_error() -> None:
    request = EvaluationRequest(
        dataset_source=DatasetSource.INLINE,
        records=(),
        models=("rule_beta",),
    )
    with pytest.raises(DatasetError) as info:
        asyncio.run(OfflineEvaluationRunner().run(request))
    assert "评估数据集为空" in str(info.value)


def test_runner_rejects_unknown_model() -> None:
    with pytest.raises(ValueError) as info:
        EvaluationRequest(models=("nope",))
    assert "不支持的评估模型" in str(info.value)


def test_runner_warns_when_sample_is_small() -> None:
    dataset = load_fixture("eval_basic.json")

    async def _run() -> None:
        report = await OfflineEvaluationRunner().run(
            inline_request(dataset.records, resamples=20)
        )
        assert any("500" in warning for warning in report.warnings)

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. CLI
# ---------------------------------------------------------------------------
def test_cli_end_to_end(tmp_path: Path) -> None:
    dataset_path = tmp_path / "eval.json"
    dataset_path.write_text(
        (FIXTURES / "eval_basic.json").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    out_path = tmp_path / "report.json"

    code = cli_main(
        [
            "--dataset",
            str(dataset_path),
            "--models",
            "rule_beta,majority",
            "--out",
            str(out_path),
            "--bootstrap-resamples",
            "30",
        ]
    )
    assert code == 0
    assert out_path.is_file()
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    assert payload["dataset_source"] == "json"
    assert payload["sample_count"] == 12
    assert {item["model_name"] for item in payload["models"]} == {
        "rule_beta",
        "majority",
    }
    assert payload["cold_start_splits"] == ["seqEnd5", "queNum5", "double_cold"]


def test_cli_help_and_failure_exit_codes(tmp_path: Path, capsys) -> None:
    with pytest.raises(SystemExit) as info:
        cli_main(["--help"])
    assert info.value.code == 0
    assert "seqEnd5" in capsys.readouterr().out

    # 文件不存在 → 退出码 1（不是异常冒泡）
    assert cli_main(["--dataset", str(tmp_path / "missing.json")]) == 1
    # 未知模型 → 退出码 1
    assert (
        cli_main(
            [
                "--dataset",
                str(FIXTURES / "eval_basic.json"),
                "--models",
                "nope",
            ]
        )
        == 1
    )
    # 非法口径 → 退出码 1
    assert (
        cli_main(
            [
                "--dataset",
                str(FIXTURES / "eval_basic.json"),
                "--cold-start-splits",
                "seqEnd9",
            ]
        )
        == 1
    )


# ---------------------------------------------------------------------------
# 8. HTTP（TestClient）
# ---------------------------------------------------------------------------
def test_api_baselines_lists_backends(client) -> None:
    response = client.get(f"{BASE}/baselines", headers=headers())
    assert response.status_code == 200
    payload = response.json()
    assert payload["mode"] == "offline"
    assert payload["metrics_version"]
    assert len(payload["backends"]) == 3
    assert {item["name"] for item in payload["backends"]} == {
        "pybkt",
        "py_irt",
        "pyedmine",
    }
    implementations = {
        item["name"]: item["model_implementation"] for item in payload["backends"]
    }
    assert implementations["pybkt"] == "fit_predict"
    assert implementations["py_irt"] == "v1_interface_only"
    assert implementations["pyedmine"] == "v1_interface_only"


def test_api_run_requires_admin(client) -> None:
    body = {
        "dataset_source": "inline",
        "records": [
            {
                "userId": "u1",
                "questionId": "q1",
                "evidenceType": "E1",
                "isCorrect": True,
                "createdAt": "2026-06-01T09:00:00Z",
            }
        ],
    }
    response = client.post(f"{BASE}/run", json=body, headers=headers(role="member"))
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "admin_required"

    teacher = client.post(f"{BASE}/run", json=body, headers=headers(role="teacher"))
    assert teacher.status_code == 403


def test_api_empty_inline_dataset_is_422(client) -> None:
    response = client.post(
        f"{BASE}/run",
        json={"dataset_source": "inline", "records": []},
        headers=headers(),
    )
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_dataset"
    assert "评估数据集为空" in error["message"]


def test_api_rejects_file_path_and_unknown_model(client) -> None:
    file_response = client.post(
        f"{BASE}/run",
        json={"dataset_source": "db", "dataset_path": "C:/tmp/x.json"},
        headers=headers(),
    )
    assert file_response.status_code == 422
    assert file_response.json()["error"]["code"] == "file_source_not_allowed"

    model_response = client.post(
        f"{BASE}/run",
        json={"dataset_source": "inline", "models": ["nope"], "records": []},
        headers=headers(),
    )
    assert model_response.status_code == 422
    assert model_response.json()["error"]["code"] == "unsupported_model"


def test_api_run_with_inline_records(client) -> None:
    payload = json.loads((FIXTURES / "eval_cold_start.json").read_text(encoding="utf-8"))
    body = {
        "dataset_source": "inline",
        "models": ["rule_beta", "majority"],
        "bootstrap_resamples": 30,
        "train_fraction": 0.7,
        "records": payload,
    }
    response = client.post(f"{BASE}/run", json=body, headers=headers())
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["sample_count"] == 20
    assert data["dataset_source"] == "inline"
    assert data["dataset_name"] == "inline"
    assert [item["model_name"] for item in data["models"]] == [
        "rule_beta",
        "majority",
    ]
    assert data["models"][0]["cold_start"]["double_cold"]["sample_size"] == 4.0
    # 多数类给常数概率 → 所有并列，AUC 恰好 0.5（而不是 None）
    assert data["models"][1]["metrics"]["auc"] == pytest.approx(0.5)


def _seed_attempt_events(app, count: int = 12) -> None:
    """往 ``attempt_events`` 写合成事件（测试专用；模拟真实导出前状态）。"""

    from app.modules.attempts.models import AttemptEvent

    async def _run() -> None:
        base = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
        async with app.state.db.session() as session:
            for index in range(count):
                session.add(
                    AttemptEvent(
                        space_id=SPACE_ID,
                        user_id=USER_ID,
                        question_id=QUESTION_IDS[index % 3],
                        question_version=1,
                        evidence_type="E1",
                        hint_level_used="L0",
                        viewed_solution_before_answer=False,
                        is_correct=(index % 2 == 0),
                        evidence_weight=1.0,
                        weight_source="v1_prior",
                        client_attempt_id=uuid4(),
                        is_retest=False,
                        knowledge_point_id=KP_ID,
                        created_at=base + timedelta(minutes=5 * index),
                    )
                )

    asyncio.run(_run())


def test_api_run_from_database(app, client) -> None:
    _seed_attempt_events(app, 12)

    response = client.post(
        f"{BASE}/run",
        json={
            "dataset_source": "db",
            "models": ["rule_beta", "majority"],
            "train_fraction": 0.5,
            "bootstrap_resamples": 20,
            "min_samples": 5,
        },
        headers=headers(),
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["dataset_source"] == "db"
    assert data["sample_count"] == 12
    assert data["train_count"] == 6
    assert data["test_count"] == 6
    assert data["models"][0]["status"] == "ok"
    assert data["models"][0]["sample_count"] == 6


def test_api_run_db_scoped_by_space(app, client) -> None:
    _seed_attempt_events(app, 6)
    other_space = UUID("99999999-9999-9999-9999-999999999999")

    response = client.post(
        f"{BASE}/run",
        json={"dataset_source": "db", "models": ["majority"], "min_samples": 0},
        headers=headers(space_id=other_space),
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_dataset"


def test_api_ping_and_unknown_subroute(client) -> None:
    ping = client.get(f"{BASE}/ping", headers=headers())
    assert ping.status_code == 200
    assert ping.json()["mode"] == "offline"

    missing = client.post(f"{BASE}/nope", headers=headers())
    assert missing.status_code in {404, 405}