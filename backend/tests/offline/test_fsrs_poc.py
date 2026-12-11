"""FSRS 离线 PoC 的回归测试（**不依赖 fsrs / torch / pandas 已安装**）。

覆盖范围对应项目书 6.2.4 / 13.3 与 ``docs/integrations/fsrs_poc.md``：

* rating 映射各档 + 非法 rating；
* 序列构造（排序 / 去重 / 会话合并）；
* 校准曲线与 ECE / MCE / log loss / Brier 的数值断言（合成数据，手算可复算）；
* 固定间隔基线（Laplace 平滑口径）与 FSRS 的对比；
* 参数 JSON 结构校验（发布门）；
* 缺 ``fsrs-optimizer``/``torch`` 时 CLI 的可读错误与退出码，``--dry-run`` 可跑；
* 隔离扫描（``app``/``migrations``/``alembic``/``scripts`` 不得 import
  ``torch``/``fsrs``/``offline``，``pyproject.toml`` 不得声明）；
* ``backend/offline/fsrs/out/`` 不得含运行产物（所有输出都写 ``tmp_path``）。

运行：``cd backend && uv run pytest tests/offline/test_fsrs_poc.py -q``。
"""

from __future__ import annotations

import copy
import csv
import importlib
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:  # 允许从仓库根目录直接 pytest
    sys.path.insert(0, str(BACKEND_ROOT))

from offline.fsrs import __version__ as FSRS_VERSION  # noqa: E402
from offline.fsrs import baseline as baseline_module  # noqa: E402
from offline.fsrs import calibration, cli, dataset, isolation, optimizer, params, pipeline  # noqa: E402
from offline.fsrs.builtin import DEFAULT_PARAMS, PARAM_NAMES, replay_sequences  # noqa: E402
from offline.fsrs.rating import (  # noqa: E402
    RATING_REASONS,
    decide_rating,
    map_attempts,
    rating_table,
    slow_profile_for,
)
from offline.fsrs.records import (  # noqa: E402
    AttemptRow,
    Observation,
    RatingMappingError,
    ReviewRecord,
    ReviewSequence,
    SequenceBuildResult,
    validate_rating,
)

OUT_DIR = BACKEND_ROOT / "offline" / "fsrs" / "out"
UTC = timezone.utc


# --------------------------------------------------------------------------- helpers
def dt(day: int, hour: int = 0) -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=day, hours=hour)


def attempt(**overrides) -> AttemptRow:
    fields = dict(
        attempt_id="a1",
        user_id="u1",
        question_id="q1",
        created_at=dt(0),
        is_correct=True,
        evidence_type="E1",
        knowledge_point_id="kp1",
    )
    fields.update(overrides)
    return AttemptRow(**fields)


def record(card_id: str, rating: int, day: int, **overrides) -> ReviewRecord:
    fields = dict(card_id=card_id, rating=rating, review_time=dt(day))
    fields.update(overrides)
    return ReviewRecord(**fields)


def sequence(card_id: str, pairs: list[tuple[int, int]], **record_kwargs) -> ReviewSequence:
    return ReviewSequence(
        card_id=card_id,
        records=tuple(
            record(card_id, rating, day, **record_kwargs) for rating, day in pairs
        ),
    )


def obs(predicted: float, actual: int, elapsed: float = 1.0) -> Observation:
    return Observation(predicted=predicted, actual=actual, rating=3, elapsed_days=elapsed)


ATTEMPT_HEADER = [
    "attempt_id",
    "user_id",
    "question_id",
    "knowledge_point_id",
    "created_at",
    "is_correct",
    "evidence_type",
    "hint_level_used",
    "is_retest",
    "duration_ms",
]


def write_attempt_csv(path: Path, cards: int = 3, reviews: int = 3) -> Path:
    rows = []
    for card in range(cards):
        kp = f"kp{card:02d}"
        for step in range(reviews):
            rows.append(
                {
                    "attempt_id": f"c{card:02d}-{step}",
                    "user_id": "u1",
                    "question_id": f"q{card:02d}",
                    "knowledge_point_id": kp,
                    "created_at": dt(step * 3 + card).isoformat(),
                    "is_correct": 1 if step % 2 == 0 else 0,
                    "evidence_type": "E1" if step % 2 == 0 else "E4",
                    "hint_level_used": "L0",
                    "is_retest": 0,
                    "duration_ms": 12_000,
                }
            )
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=ATTEMPT_HEADER)
        writer.writeheader()
        writer.writerows(rows)
    return path


def write_raw_csv(path: Path, header: list[str], rows: list[list[str]]) -> Path:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows(rows)
    return path


@pytest.fixture(scope="module")
def poc(tmp_path_factory) -> pipeline.PocResult:
    """跑一次完整流水线（fit_mode=none，绝不触发 torch/fsrs）。"""

    out_dir = tmp_path_factory.mktemp("fsrs_poc")
    sequences = [
        sequence(
            f"kp:u1:kp{card:02d}",
            [(3, 0), (3, 2), (2, 5), (1, 9 + card)],
            evidence_type="E1",
        )
        for card in range(6)
    ]
    return pipeline.run_poc(
        sequences,
        out_dir=out_dir,
        fit_mode="none",
        n_bins=5,
        min_events=1,
    )


# ---------------------------------------------------------------- 1. rating 映射
@pytest.mark.parametrize(
    ("evidence", "is_correct", "hint", "expected_rating", "expected_reason"),
    [
        ("E1", True, "L0", 3, "e1_independent_correct"),
        ("E1", False, "L0", 1, "e1_independent_wrong"),
        ("E1", True, "L3", 2, "e1_but_hinted_downgraded"),
        ("E2", True, "L1", 2, "e2_hint_assisted"),
        ("E2", False, "L1", 1, "e2_hint_assisted_wrong"),
        ("E3", True, "L2", 2, "e3_guided_correct"),
        ("E3", False, "L2", 1, "e3_guided_wrong"),
        ("E4", True, "L0", 4, "e4_delayed_retest_pass"),
        ("E4", False, "L0", 1, "e4_delayed_retest_fail"),
        ("E5", True, "L0", 4, "e5_variant_pass"),
        ("E5", False, "L0", 1, "e5_variant_fail"),
    ],
)
def test_rating_tiers_follow_project_table(
    evidence: str,
    is_correct: bool,
    hint: str,
    expected_rating: int,
    expected_reason: str,
) -> None:
    decision = decide_rating(
        attempt(
            evidence_type=evidence,
            is_correct=is_correct,
            hint_level_used=hint,
        )
    )
    assert decision is not None
    assert decision.rating == expected_rating
    assert decision.reason == expected_reason
    assert decision.label in {"Again", "Hard", "Good", "Easy"}


def test_rating_reasons_are_declared_in_machine_readable_table() -> None:
    table_reasons = {row["reason"] for row in rating_table()}
    emitted = {
        RATING_REASONS["E1"][True],
        RATING_REASONS["E1"][False],
        RATING_REASONS["E2"][True],
        RATING_REASONS["E2"][False],
        RATING_REASONS["E3"][True],
        RATING_REASONS["E3"][False],
        RATING_REASONS["E4"][True],
        RATING_REASONS["E4"][False],
        RATING_REASONS["E5"][True],
        RATING_REASONS["E5"][False],
        "e1_independent_slow",
        "e1_but_hinted_downgraded",
    }
    assert emitted <= table_reasons
    for row in rating_table():
        assert row["rating"] in (None, 1, 2, 3, 4)
        assert row["reason"] in table_reasons


def test_slow_e1_is_downgraded_only_with_enough_reference_samples() -> None:
    reference = [attempt(attempt_id=f"r{i}", duration_ms=10_000) for i in range(5)]
    profile = slow_profile_for(reference, ratio=2.0)
    assert profile.sample_count == 5

    slow = decide_rating(attempt(duration_ms=25_000, attempt_id="slow"), slow=profile)
    normal = decide_rating(attempt(duration_ms=15_000, attempt_id="normal"), slow=profile)
    assert (slow.rating, slow.reason) == (2, "e1_independent_slow")
    assert (normal.rating, normal.reason) == (3, "e1_independent_correct")

    # 参考样本 < 5 条时不做耗时降级（不拿 3 条样本的中位数当标准）。
    tiny = slow_profile_for(reference[:3], ratio=2.0)
    assert tiny.threshold_for("u1") is None
    assert decide_rating(attempt(duration_ms=99_000), slow=tiny).rating == 3


@pytest.mark.parametrize("bad", [0, 5, -1, 2.5, True, False, "abc", "3.5", None])
def test_invalid_ratings_are_rejected(bad) -> None:
    with pytest.raises(RatingMappingError):
        validate_rating(bad, where="review.rating")


@pytest.mark.parametrize(("raw", "expected"), [("2", 2), (4, 4), (2.0, 2)])
def test_valid_rating_coercions(raw, expected: int) -> None:
    assert validate_rating(raw) == expected


def test_unknown_evidence_is_an_explicit_error_not_silently_dropped() -> None:
    with pytest.raises(RatingMappingError):
        decide_rating(attempt(evidence_type="E7"))


def test_e6_is_excluded_by_default_and_can_opt_in() -> None:
    e6 = attempt(evidence_type="E6", is_correct=True, attempt_id="e6")
    assert decide_rating(e6) is None
    opted = decide_rating(e6, e6_policy="good")
    assert opted is not None
    assert (opted.rating, opted.reason) == (3, "e6_opt_in_correct")

    rated, stats = map_attempts([e6], e6_policy="exclude")
    assert rated == []
    assert stats["excluded_e6"] == 1


# ------------------------------------------------------------- 2. 序列构造
def test_build_sequences_sorts_dedups_and_counts() -> None:
    rows = [
        attempt(attempt_id="a-day2", created_at=dt(2), is_correct=False),
        attempt(attempt_id="a-day0", created_at=dt(0), is_correct=True),
        attempt(
            attempt_id="a-day1a", created_at=dt(1), is_correct=True, duration_ms=10_000
        ),
        attempt(
            attempt_id="a-day1b", created_at=dt(1), is_correct=True, duration_ms=10_000
        ),
    ]
    built = dataset.build_sequences(rows, session_window_seconds=600)
    assert isinstance(built, SequenceBuildResult)
    assert built.stats["dropped_duplicates"] == 1
    assert built.stats["kept_records"] == 3
    assert built.stats["cards"] == 1

    only = built.sequences[0]
    assert only.card_id == "kp:u1:kp1"
    # day0 正确(Good) → day1 正确(Good) → day2 错误(Again)
    assert [r.rating for r in only.records] == [3, 3, 1]
    assert [r.attempt_id for r in only.records] == ["a-day0", "a-day1a", "a-day2"]


def test_session_window_merges_retry_and_keeps_first_rating() -> None:
    rows = [
        attempt(attempt_id="wrong", created_at=dt(0, 10), is_correct=False),
        attempt(attempt_id="retry", created_at=dt(0, 10) + timedelta(minutes=5), is_correct=True),
    ]
    built = dataset.build_sequences(rows, session_window_seconds=600)
    assert built.stats["merged_sessions"] == 1
    assert built.review_count == 1
    kept = built.sequences[0].records[0]
    assert kept.rating == 1  # 保留首条（答错），不粉饰成重做成功
    assert kept.merged_count == 2

    unmerged = dataset.build_sequences(rows, session_window_seconds=0)
    assert unmerged.review_count == 2
    assert unmerged.stats["merged_sessions"] == 0


def test_card_id_falls_back_to_question_when_kp_missing() -> None:
    row = attempt(knowledge_point_id=None)
    assert dataset.card_id_for(row) == "q:u1:q1"
    assert dataset.card_id_for(row, card_unit="question") == "q:u1:q1"
    with pytest.raises(RatingMappingError):
        dataset.card_id_for(row, card_unit="space")


def test_review_log_input_is_sorted_and_deduplicated(tmp_path: Path) -> None:
    path = write_raw_csv(
        tmp_path / "review_log.csv",
        ["card_id", "rating", "review_time"],
        [
            ["c1", "3", "2026-01-03T00:00:00Z"],
            ["c1", "1", "2026-01-01T00:00:00Z"],
            ["c2", "4", "2026-01-02T00:00:00Z"],
            ["c1", "2", "2026-01-01T00:00:00Z"],  # 同一时刻，重复
        ],
    )
    records = dataset.load_review_log(path)
    built = dataset.build_sequences_from_review_log(records, session_window_seconds=0)
    assert set(built.stats) >= {"dropped_duplicates", "merged_sessions", "cards"}
    assert built.stats["dropped_duplicates"] == 1
    c1 = next(seq for seq in built.sequences if seq.card_id == "c1")
    assert [r.rating for r in c1.records] == [1, 3]
    assert dataset.detect_input_kind(path) == "review_log"


def test_review_log_rejects_out_of_range_rating(tmp_path: Path) -> None:
    path = write_raw_csv(
        tmp_path / "bad.csv",
        ["card_id", "rating", "review_time"],
        [["c1", "9", "2026-01-01T00:00:00Z"]],
    )
    with pytest.raises(RatingMappingError):
        dataset.load_review_log(path)


def test_load_attempts_accepts_documented_column_aliases(tmp_path: Path) -> None:
    path = write_raw_csv(
        tmp_path / "aliases.csv",
        ["id", "user", "question", "kp", "time", "correct", "evidence", "hint", "duration"],
        [["a1", "u1", "q1", "kp1", "2026-01-01T00:00:00Z", "1", "E1", "L0", "9000"]],
    )
    rows = dataset.load_attempts(path)
    assert len(rows) == 1
    assert rows[0].attempt_id == "a1"
    assert rows[0].knowledge_point_id == "kp1"
    assert rows[0].duration_ms == 9000
    assert rows[0].evidence == "E1"
    assert dataset.detect_input_kind(path) == "attempts"


def test_load_attempts_missing_columns_has_readable_error(tmp_path: Path) -> None:
    path = write_raw_csv(
        tmp_path / "broken.csv", ["attempt_id", "user_id"], [["a1", "u1"]]
    )
    with pytest.raises(RatingMappingError) as excinfo:
        dataset.load_attempts(path)
    message = str(excinfo.value)
    assert "缺少 attempt 形态必需列" in message
    assert "created_at" in message


# --------------------------------------------------------- 3. 校准 / ECE 数值
def test_calibration_bins_and_ece_on_synthetic_data() -> None:
    observations = [obs(0.9, 1) for _ in range(10)] + [obs(0.1, 0) for _ in range(10)]
    bins = calibration.calibration_bins(observations, n_bins=10)
    assert len(bins) == 10
    assert bins[9].count == 10
    assert bins[1].count == 10
    assert calibration.expected_calibration_error(bins) == pytest.approx(0.1, abs=1e-9)
    assert calibration.maximum_calibration_error(bins) == pytest.approx(0.1, abs=1e-9)

    # 空箱不参与 ECE / MCE，也不应把结果拉成 0。
    assert sum(1 for bin_ in bins if bin_.count == 0) == 8
    summary = calibration.summarize(observations, n_bins=10)
    assert summary["observations"] == 20
    assert summary["ece"] == pytest.approx(0.1, abs=1e-6)
    assert summary["mean_predicted"] == pytest.approx(0.5, abs=1e-9)
    assert summary["mean_actual"] == pytest.approx(0.5, abs=1e-9)


def test_log_loss_and_brier_numeric() -> None:
    observations = [obs(0.5, 1), obs(0.5, 0), obs(0.25, 0)]
    expected_log_loss = (math.log(2) + math.log(2) - math.log(0.75)) / 3
    expected_brier = (0.25 + 0.25 + 0.0625) / 3
    assert calibration.log_loss(observations) == pytest.approx(expected_log_loss, abs=1e-12)
    assert calibration.brier_score(observations) == pytest.approx(expected_brier, abs=1e-12)
    assert calibration.log_loss([]) == 0.0
    assert calibration.brier_score([]) == 0.0


def test_bin_monotonicity_detects_inversion() -> None:
    # 预测 0.1 的箱实际全过，预测 0.9 的箱实际全挂 → 明确倒挂。
    observations = [obs(0.1, 1) for _ in range(5)] + [obs(0.9, 0) for _ in range(5)]
    bins = calibration.calibration_bins(observations, n_bins=10)
    result = calibration.bin_monotonicity(bins)
    assert result.ok is False
    assert len(result.inversions) == 1
    assert result.inversions[0]["previous_bin"] == 1
    assert result.inversions[0]["bin"] == 9


def test_rating_monotonicity_flags_easy_below_good() -> None:
    pairs = [(3, 1)] * 10 + [(4, 0)] * 10
    rates = calibration.rating_pass_rates(pairs)
    assert rates[3]["pass_rate"] == pytest.approx(1.0)
    assert rates[4]["pass_rate"] == pytest.approx(0.0)
    result = calibration.rating_monotonicity(pairs)
    assert result.ok is False
    assert result.inversions[0]["previous_rating"] == 3
    assert result.inversions[0]["rating"] == 4


def test_rating_pass_pairs_uses_next_outcome() -> None:
    seq = sequence("c1", [(3, 0), (1, 1), (2, 3)])
    pairs = calibration.rating_pass_pairs([seq])
    assert pairs == [(3, 0), (1, 1)]  # 最后一条没有后继


# ------------------------------------------------------- 4. 固定间隔基线
def test_fixed_interval_baseline_uses_laplace_smoothing() -> None:
    train = [obs(0.0, 1, elapsed=0.5) for _ in range(5)] + [
        obs(0.0, 1 if i == 0 else 0, elapsed=100.0) for i in range(6)
    ]
    fast = baseline_module.IntervalBucketBaseline.fit(train)
    p_fast = fast.predict(obs(0.0, 1, elapsed=0.5))
    p_slow = fast.predict(obs(0.0, 0, elapsed=100.0))
    # 5/5 全过 → (5+1)/(5+2)，绝不是 1.0（否则一次失败就是 27.6 nats）。
    assert p_fast == pytest.approx(6 / 7)
    assert p_slow == pytest.approx(2 / 8)
    assert 0.0 < p_fast < 1.0 and 0.0 < p_slow < 1.0

    constant = baseline_module.ConstantBaseline.fit(train)
    assert constant.rate == pytest.approx(7 / 13)

    test = [obs(0.0, 1, elapsed=0.5), obs(0.0, 0, elapsed=100.0)]
    result = baseline_module.compare_baselines(train, test)
    assert result["interval_bucket"]["reference"] is True
    assert result["constant"]["reference"] is False

    metrics = result["interval_bucket"]["metrics"]
    expected_log_loss = -(math.log(p_fast) + math.log(1.0 - p_slow)) / 2
    expected_brier = ((p_fast - 1.0) ** 2 + (p_slow - 0.0) ** 2) / 2
    assert metrics["log_loss"] == pytest.approx(expected_log_loss, abs=1e-6)
    assert metrics["brier"] == pytest.approx(expected_brier, abs=1e-6)
    assert metrics["ece"] == pytest.approx(
        abs(p_fast - 1.0) / 2 + abs(p_slow - 0.0) / 2, abs=1e-6
    )
    assert result["constant"]["metrics"]["log_loss"] == pytest.approx(
        -(math.log(constant.rate) + math.log(1.0 - constant.rate)) / 2, abs=1e-6
    )
    assert result["interval_bucket"]["fit"]["smoothing"] == baseline_module.SMOOTHING


def test_baseline_requires_observations() -> None:
    with pytest.raises(RatingMappingError):
        baseline_module.ConstantBaseline.fit([])
    with pytest.raises(RatingMappingError):
        baseline_module.IntervalBucketBaseline.fit([])


def test_interval_bucket_index_boundaries() -> None:
    index = baseline_module.IntervalBucketBaseline.bucket_index
    assert index(0.0) == 0
    assert index(0.99) == 0
    assert index(1.0) == 1
    assert index(7.0) == 3
    assert index(1_000.0) == len(baseline_module.INTERVAL_LABELS) - 1


# ------------------------------------------------------- 5. 参数 JSON 结构
def test_params_payload_structure(poc: pipeline.PocResult) -> None:
    payload = poc.payload
    assert params.PARAMS_SCHEMA_VERSION == payload["schema_version"] == 1
    assert len(payload["params"]) == len(DEFAULT_PARAMS) == 17
    assert payload["param_names"] == list(PARAM_NAMES)
    assert payload["desired_retention"]["value"] == pytest.approx(0.9)
    assert payload["algorithm"] == "fsrs-4.5"
    assert payload["fitted"] is False  # fit_mode=none
    assert payload["source"] == "builtin-default"
    assert payload["guardrails"]["writes_database"] is False
    assert payload["guardrails"]["dry_run"] is False
    assert payload["training"]["cards"] == 6
    assert payload["training"]["observations_e1_e4"] == (
        payload["training"]["observations_train"]
        + payload["training"]["observations_test"]
    )
    assert payload["training"]["observations_e1_e4"] == 18
    assert payload["rating_mapping"]
    criteria = payload["comparison"]["criteria"]
    assert criteria["reference_baseline"] == "interval_bucket"
    assert isinstance(criteria["passes"], bool)
    assert payload["evaluation"]["verdict"] in {
        "pass",
        "fail",
        "insufficient_data",
    }
    assert payload["evaluation"]["verdict_reason"]
    # 落盘文件必须能通过发布门校验。
    written = params.load_payload(poc.params_path)
    assert written["params"] == payload["params"]


def test_params_validator_rejects_malformed_payload(poc: pipeline.PocResult) -> None:
    base = poc.payload

    def drop_param(payload: dict) -> None:
        payload["params"] = payload["params"][:-1]

    cases = [
        ("schema_version", lambda p: p.__setitem__("schema_version", 2)),
        ("params_length", drop_param),
        ("param_names", lambda p: p.__setitem__("param_names", list(reversed(p["param_names"])))),
        ("rating_mapping", lambda p: p["rating_mapping"][0].__setitem__("rating", 9)),
        ("criteria", lambda p: p["comparison"]["criteria"].__setitem__("passes", "yes")),
        ("missing_notes", lambda p: p.pop("notes")),
    ]
    for name, mutate in cases:
        tampered = copy.deepcopy(base)
        mutate(tampered)
        with pytest.raises(params.ParamsSchemaError):
            params.validate_payload(tampered)


def test_params_write_is_atomic_and_roundtrips(poc: pipeline.PocResult, tmp_path: Path) -> None:
    target = tmp_path / "nested" / "params.json"
    written = params.write_payload(poc.payload, target)
    assert written == target
    assert json.loads(target.read_text(encoding="utf-8"))["schema_version"] == 1
    # 不允许残留临时文件
    assert [p.name for p in target.parent.iterdir()] == ["params.json"]


# --------------------------------------------------- 6. 流水线判定与输出隔离
def test_pipeline_writes_outputs_only_under_requested_dir(
    poc: pipeline.PocResult, tmp_path: Path
) -> None:
    assert poc.params_path is not None and poc.params_path.is_file()
    assert poc.calibration_path is not None and poc.calibration_path.is_file()
    assert poc.params_path.parent == poc.calibration_path.parent
    assert OUT_DIR not in poc.params_path.parents

    header = poc.calibration_path.read_text(encoding="utf-8").splitlines()[0]
    assert header == "bin,lower,upper,count,mean_predicted,mean_actual"


def test_repo_out_dir_contains_only_gitkeep() -> None:
    files = sorted(path.name for path in OUT_DIR.iterdir() if path.is_file())
    assert files == [".gitkeep"], f"out/ 里出现了运行产物：{files}"
    assert not any(path.is_dir() for path in OUT_DIR.iterdir())


def test_backend_tree_has_no_stray_sqlite_databases() -> None:
    # 白名单三类「不是产品代码写出来的杂散库」：
    #   * ``backend/dev.db``：gitignore 掉的本机开发库（真实导入/演练会写它）；
    #   * ``pytest-of-*`` / ``tmpXXXXXXXX``：pytest 或 ``tempfile`` 的临时根——
    #     某些环境没把 TEMP 指到系统临时目录时，它们会落在 cwd，里面只有夹具 .db。
    # 其余任何 *.db 仍然一票否决。
    allowed_files = {BACKEND_ROOT / "dev.db"}
    temp_dir_pattern = re.compile(r"^(pytest-of-.+|tmp[0-9a-z_]{6,})$")
    offenders: list[str] = []
    for path in BACKEND_ROOT.rglob("*.db"):
        if ".venv" in path.parts or ".git" in path.parts:
            continue
        if path.resolve() in allowed_files:
            continue
        relative = path.relative_to(BACKEND_ROOT)
        if temp_dir_pattern.match(relative.parts[0]):
            continue
        offenders.append(str(path))
    assert offenders == [], f"backend/ 下不应有 *.db：{offenders}"


def test_min_events_gate_counts_only_e1_e4() -> None:
    e2_sequences = [
        sequence(f"kp:u1:k{card}", [(3, 0), (3, 2), (3, 4)], evidence_type="E2")
        for card in range(3)
    ]
    e2_result = pipeline.run_poc(
        e2_sequences, fit_mode="none", min_events=1, write_outputs=False
    )
    assert e2_result.payload["guardrails"]["e1_e4_observations"] == 0
    assert e2_result.payload["guardrails"]["enough_data"] is False
    assert e2_result.verdict == "insufficient_data"

    e1_sequences = [
        sequence(f"kp:u1:k{card}", [(3, 0), (3, 2), (3, 4)], evidence_type="E1")
        for card in range(3)
    ]
    counted = pipeline.run_poc(
        e1_sequences, fit_mode="none", min_events=1, write_outputs=False
    )
    assert counted.payload["guardrails"]["e1_e4_observations"] == 6
    assert counted.payload["guardrails"]["enough_data_basis"] == "e1_e4_observations"
    assert counted.payload["guardrails"]["enough_data"] is True


def test_review_log_falls_back_to_total_observations_for_gate() -> None:
    sequences = [
        sequence(f"kp:u1:k{card}", [(3, 0), (3, 2)], evidence_type="")
        for card in range(3)
    ]
    result = pipeline.run_poc(
        sequences, fit_mode="none", min_events=2, write_outputs=False
    )
    guardrails = result.payload["guardrails"]
    assert guardrails["enough_data_basis"] == "observations_fallback"
    assert guardrails["e1_e4_observations"] == 3  # 3 张卡 × 1 条非首条记录
    assert guardrails["enough_data"] is True


def test_split_sequences_never_leaks_a_card_across_splits() -> None:
    sequences = [
        sequence(f"c{i}", [(3, i), (3, i + 1)], evidence_type="E1") for i in range(5)
    ]
    train, test = pipeline.split_sequences(sequences, test_fraction=0.4)
    assert len(test) == 2 and len(train) == 3
    assert {s.card_id for s in train}.isdisjoint({s.card_id for s in test})
    # 测试集是"最后一次复习时间更靠后"的卡
    assert min(s.records[-1].review_time for s in test) > max(
        s.records[-1].review_time for s in train
    )
    with pytest.raises(RatingMappingError):
        pipeline.split_sequences(sequences, test_fraction=1.0)


def test_builtin_fit_degrades_to_defaults_on_small_sample() -> None:
    sequences = [sequence("c1", [(3, 0), (3, 1)], evidence_type="E1")]
    result = optimizer.fit_builtin(sequences, min_reviews=50)
    assert result.fitted is False
    assert result.source == "builtin-default"
    assert len(result.params) == 17
    assert result.detail["reason"] == "insufficient_reviews"


def test_replay_predictions_are_in_unit_interval() -> None:
    sequences = [sequence("c1", [(1, 0), (4, 30), (2, 31), (3, 40)], evidence_type="E1")]
    observations = replay_sequences(sequences)
    assert len(observations) == 3  # 首条没有前序
    for observation in observations:
        assert 0.0 <= observation.predicted <= 1.0
        assert observation.actual in (0, 1)
        assert observation.elapsed_days >= 0.0


# ------------------------------------------------------------------- 7. CLI
def test_cli_help_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--help"])
    assert excinfo.value.code == 0
    output = capsys.readouterr().out
    assert "--dry-run" in output
    assert "--check-isolation" in output


def test_cli_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        cli.main(["--version"])
    assert excinfo.value.code == 0
    assert FSRS_VERSION in capsys.readouterr().out


def _patch_missing_heavy_modules(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import_module = importlib.import_module

    def fake_import_module(name: str, package: str | None = None):
        if name in ("fsrs_optimizer", "fsrs", "torch"):
            raise ImportError(f"No module named {name!r}")
        return real_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", fake_import_module)


def test_cli_missing_optimizer_has_readable_error_and_exit_2(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_missing_heavy_modules(monkeypatch)
    csv_path = write_attempt_csv(tmp_path / "attempts.csv")
    code = cli.main(["--input", str(csv_path), "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "fsrs-optimizer" in captured.err
    assert "requirements-offline.txt" in captured.err
    assert "--dry-run" in captured.err
    assert not (tmp_path / "out" / "fsrs_params.json").exists()


def test_cli_dry_run_works_without_fsrs_or_torch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _patch_missing_heavy_modules(monkeypatch)
    csv_path = write_attempt_csv(tmp_path / "attempts.csv")
    out_dir = tmp_path / "out"
    code = cli.main(["--input", str(csv_path), "--out", str(out_dir), "--dry-run"])
    assert code == 0
    captured = capsys.readouterr()
    assert "参数 JSON" in captured.out
    assert "结论" in captured.out

    payload = params.load_payload(out_dir / "fsrs_params.json")
    assert payload["guardrails"]["dry_run"] is True
    assert payload["source"] == "builtin-default"
    assert payload["fitted"] is False
    assert any("不得用于生产" in note for note in payload["notes"])


def test_cli_rejects_unknown_input_shape(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = write_raw_csv(tmp_path / "weird.csv", ["foo"], [["1"]])
    code = cli.main(["--input", str(path), "--out", str(tmp_path / "out")])
    captured = capsys.readouterr()
    assert code == 2
    assert "既不是 attempt 形态" in captured.err


def test_cli_check_isolation_exits_zero(capsys: pytest.CaptureFixture[str]) -> None:
    code = cli.main(["--check-isolation"])
    captured = capsys.readouterr()
    assert code == 0
    assert "隔离检查通过" in captured.out


def test_cli_default_out_dir_does_not_write_into_repo() -> None:
    default = cli.default_out_dir()
    assert BACKEND_ROOT not in default.parents
    assert default != OUT_DIR


def test_optimizer_status_distinguishes_fitter_from_scheduler() -> None:
    status = optimizer.fsrs_optimizer_status()
    assert status["available"] == status["optimizer_available"]
    assert status["any_available"] in (True, False)
    assert status["modules"]["fsrs_optimizer"]["kind"] == "optimizer"
    assert status["modules"]["fsrs"]["kind"] == "scheduler"
    assert "requirements-offline.txt" in status["install_hint"]


# --------------------------------------------------------------- 8. 隔离证明
def test_isolation_app_imports_are_clean() -> None:
    report = isolation.scan_app_imports(BACKEND_ROOT / "app")
    assert report["ok"] is True, report["violations"]
    assert report["files_checked"] > 0
    assert report["violations"] == []
    assert report["syntax_errors"] == []


def test_isolation_dependency_files_are_clean() -> None:
    report = isolation.scan_dependency_files(BACKEND_ROOT)
    assert report["ok"] is True, report["checks"]
    pyproject = (BACKEND_ROOT / "pyproject.toml").read_text(encoding="utf-8").lower()
    assert "torch" not in pyproject
    assert "fsrs" not in pyproject

    requirements = (BACKEND_ROOT / "requirements-offline.txt").read_text(
        encoding="utf-8"
    ).lower()
    assert "fsrs" in requirements
    assert "torch" in requirements


def test_isolation_scanner_detects_static_and_dynamic_imports(tmp_path: Path) -> None:
    app = tmp_path / "app"
    (app / "pkg").mkdir(parents=True)
    (app / "pkg" / "static_bad.py").write_text(
        "import torch\nfrom fsrs import Scheduler\n", encoding="utf-8"
    )
    (app / "pkg" / "dynamic_bad.py").write_text(
        "import importlib\nimportlib.import_module('torch')\n", encoding="utf-8"
    )
    (app / "pkg" / "fine.py").write_text(
        "import math\n# fsrs 只出现在注释里，不应命中\n", encoding="utf-8"
    )
    report = isolation.scan_app_imports(app)
    assert report["ok"] is False
    rendered = "\n".join(report["violations"])
    assert "禁止导入 'torch'" in rendered
    assert "禁止导入 'fsrs'" in rendered
    assert "禁止动态导入 'torch'" in rendered
    assert len(report["violations"]) == 3


def test_isolation_scan_covers_migrations_alembic_scripts(tmp_path: Path) -> None:
    backend = tmp_path / "backend"
    for name in isolation.PRODUCTION_SCAN_ROOTS:
        (backend / name).mkdir(parents=True)
    (backend / "app" / "fine.py").write_text("import math\n", encoding="utf-8")
    (backend / "migrations" / "bad.py").write_text("import torch\n", encoding="utf-8")
    (backend / "alembic" / "bad.py").write_text(
        "from fsrs import Scheduler\n", encoding="utf-8"
    )
    (backend / "scripts" / "bad.py").write_text(
        "from offline.fsrs import cli\n", encoding="utf-8"
    )

    report = isolation.scan_imports(backend)

    assert report["ok"] is False
    assert report["files_checked"] == 4
    assert {Path(path).name for path in report["by_root"]} == set(
        isolation.PRODUCTION_SCAN_ROOTS
    )
    rendered = "\n".join(report["violations"])
    # 迁移脚本也会进生产镜像（容器入口跑 alembic upgrade head），必须同样被扫到。
    assert "migrations" in rendered
    assert "alembic" in rendered
    assert "scripts" in rendered


def test_isolation_bans_offline_as_import_root(tmp_path: Path) -> None:
    app = tmp_path / "app"
    app.mkdir()
    (app / "leak.py").write_text(
        "from offline.fsrs.pipeline import run_poc\n", encoding="utf-8"
    )

    report = isolation.scan_app_imports(app)

    assert report["ok"] is False
    rendered = "\n".join(report["violations"])
    assert "禁止导入 'offline" in rendered


def test_isolation_production_scan_roots_are_clean_in_repo() -> None:
    report = isolation.scan_imports(BACKEND_ROOT)

    assert report["ok"] is True, report["violations"]
    assert {Path(path).name for path in report["by_root"]} == set(
        isolation.PRODUCTION_SCAN_ROOTS
    )
    app_files = sum(1 for _ in (BACKEND_ROOT / "app").rglob("*.py"))
    # app/ 之外，migrations/alembic/scripts 也进闸门。
    assert report["files_checked"] > app_files


def _minimal_backend(tmp_path: Path, *, dockerignore: str, requirements: str) -> Path:
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "pyproject.toml").write_text(
        "[project]\nname = \"demo\"\n", encoding="utf-8"
    )
    (backend / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (backend / "Dockerfile").write_text(
        "FROM python:3.12-slim\nCOPY . .\n", encoding="utf-8"
    )
    (backend / ".dockerignore").write_text(dockerignore, encoding="utf-8")
    (backend / "requirements-offline.txt").write_text(requirements, encoding="utf-8")
    return backend


def _check(report: dict[str, object], name: str) -> dict[str, object]:
    checks = report["checks"]
    assert isinstance(checks, list)
    return next(item for item in checks if item["name"] == name)


def test_isolation_requirements_comment_only_mentions_are_not_declarations(
    tmp_path: Path,
) -> None:
    backend = _minimal_backend(
        tmp_path,
        dockerignore="offline/\nrequirements-*.txt\n",
        requirements=(
            "# torch 与 fsrs 只写在注释里，不算声明\n"
            "# torch>=2.3\n"
            "\n"
        ),
    )

    report = isolation.scan_dependency_files(backend)

    check = _check(report, "requirements-offline:declares-fsrs-torch")
    assert check["ok"] is False
    assert "torch=未声明" in str(check["detail"])
    assert "fsrs=未声明" in str(check["detail"])


def test_isolation_requirements_parses_real_dependency_lines(tmp_path: Path) -> None:
    backend = _minimal_backend(
        tmp_path,
        dockerignore="offline/\nrequirements-*.txt\n",
        requirements=(
            "# --- 调度（无 torch）---\n"
            "fsrs>=6.0,<7.0\n"
            "-r extra-constraints.txt\n"
            "--index-url https://example.invalid/simple\n"
            "torch>=2.3,<3.0  # 行尾注释不影响解析\n"
            "numpy>=1.26,<3.0\n"
        ),
    )

    parsed = isolation.parse_requirement_names(backend / "requirements-offline.txt")
    assert dict((line, name) for line, name in parsed) == {
        2: "fsrs",
        5: "torch",
        6: "numpy",
    }

    report = isolation.scan_dependency_files(backend)

    check = _check(report, "requirements-offline:declares-fsrs-torch")
    assert check["ok"] is True
    assert "fsrs 在第 2 行" in str(check["detail"])
    assert "torch 在第 5 行" in str(check["detail"])


def test_isolation_dockerignore_must_exclude_offline_and_requirements(
    tmp_path: Path,
) -> None:
    backend = _minimal_backend(
        tmp_path,
        dockerignore="tests/\n*.db\n",
        requirements="fsrs>=6.0\ntorch>=2.3\n",
    )

    report = isolation.scan_dependency_files(backend)

    check = _check(report, "dockerignore:excludes-offline")
    assert check["ok"] is False
    assert "offline" in str(check["detail"])

    (backend / ".dockerignore").write_text(
        "tests/\n*.db\noffline/\nrequirements-*.txt\n", encoding="utf-8"
    )
    fixed = isolation.scan_dependency_files(backend)
    assert fixed["ok"] is True
    assert _check(fixed, "dockerignore:excludes-offline")["ok"] is True


def test_importing_offline_fsrs_does_not_load_heavy_dependencies() -> None:
    code = (
        "import sys\n"
        "import offline.fsrs.cli  # noqa: F401\n"
        "bad = {'torch','fsrs','fsrs_optimizer','tensorflow'} & set(sys.modules)\n"
        "print(sorted(bad))\n"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(BACKEND_ROOT)},
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


# ------------------------------------------------------------- 9. SQLite 导出
def test_sqlite_export_is_readonly_and_filters(tmp_path: Path) -> None:
    db_path = tmp_path / "dev.db"
    connection = sqlite3.connect(db_path)
    try:
        connection.execute(
            """
            CREATE TABLE attempt_events (
                attempt_id TEXT, space_id TEXT, user_id TEXT, question_id TEXT,
                knowledge_point_id TEXT, created_at TEXT, is_correct INTEGER,
                evidence_type TEXT, hint_level_used TEXT, is_retest INTEGER,
                duration_ms INTEGER, viewed_solution_before_answer INTEGER,
                weight_source TEXT, estimator_version TEXT
            )
            """
        )
        rows = [
            (
                "a1", "space", "u1", "q1", "kp1", "2026-01-01T00:00:00+00:00",
                1, "E1", "L0", 0, 9000, 0, "w", "v1",
            ),
            (
                "a2", "other", "u1", "q2", None, "2026-01-02T00:00:00+00:00",
                0, "E4", "L0", 0, 8000, 0, "w", "v1",
            ),
        ]
        connection.executemany(
            "INSERT INTO attempt_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows
        )
        connection.commit()
    finally:
        connection.close()

    from offline.fsrs.export import export_attempts_from_sqlite, write_attempts_csv

    all_rows = export_attempts_from_sqlite(db_path)
    assert [row.attempt_id for row in all_rows] == ["a1", "a2"]
    assert all_rows[1].knowledge_point_id is None

    space_rows = export_attempts_from_sqlite(db_path, space_id="space", limit=1)
    assert [row.attempt_id for row in space_rows] == ["a1"]

    with pytest.raises(ValueError):
        export_attempts_from_sqlite(db_path, limit=0)

    out_csv = write_attempts_csv(all_rows, tmp_path / "attempts.csv")
    assert out_csv.read_text(encoding="utf-8").splitlines()[0].startswith("attempt_id,")


def test_pipeline_rejects_empty_sequences() -> None:
    with pytest.raises(RatingMappingError):
        pipeline.run_poc([], fit_mode="none", write_outputs=False)