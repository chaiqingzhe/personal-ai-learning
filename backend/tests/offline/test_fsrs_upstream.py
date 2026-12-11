"""自研 FSRS-4.5 核与上游 py-fsrs 6.x 的对拍测试（离线专用）。

口径：

* 参数映射 17 → 21：``w0..w16`` 原样，``w17=w18=w19=0``、``w20=0.5``；
* 首步 S/R 与上游同公式，允许浮点运算顺序的极小误差（<=1e-6；实测约 1e-16）；
* D 更新族不同（4.5 的 ``D - w6*(G-3)`` vs 6.x 线性阻尼），首步起就有差异，
  并在多步中反馈进 S 导致发散——这是模型族差异，报告里必须写明。

合成序列只用整数天间隔（1/3/7 天），避开上游 ``datetime.days`` 向下取整与
``<1 天`` 的 short-term 分支，使首步对拍可以严格比对公式一致性。
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

BACKEND_ROOT = Path(__file__).resolve().parents[2]
if str(BACKEND_ROOT) not in sys.path:  # 允许从仓库根目录直接 pytest
    sys.path.insert(0, str(BACKEND_ROOT))

from offline.fsrs import params, pipeline, upstream  # noqa: E402
from offline.fsrs.builtin import DEFAULT_PARAMS  # noqa: E402
from offline.fsrs.records import (  # noqa: E402
    RatingMappingError,
    ReviewRecord,
    ReviewSequence,
)

UTC = timezone.utc
BASE = datetime(2026, 1, 1, tzinfo=UTC)

#: ``fsrs`` 是可选离线依赖（requirements-offline.txt），CI 的
#: ``uv sync --frozen`` 默认不安装。只有真正需要调用上游调度器的对拍用例
#: 才跳过；参数映射与「上游缺失时降级」这类纯逻辑用例必须继续跑。
requires_upstream = pytest.mark.skipif(
    not upstream.upstream_available(),
    reason="离线 FSRS 对拍需要可选依赖 fsrs（CI 默认不安装）",
)


def _sequence(card_id: str, pairs: list[tuple[int, int]]) -> ReviewSequence:
    """``pairs`` 是 ``(rating, day)``；同一序列的相邻间隔即 elapsed 天数。"""

    records = tuple(
        ReviewRecord(
            card_id=card_id,
            rating=rating,
            review_time=BASE + timedelta(days=day),
        )
        for rating, day in pairs
    )
    return ReviewSequence(card_id=card_id, records=records)


#: 三条合成序列：覆盖 rating 1/2/3/4，elapsed 均为 1/3/7 天。
SEQUENCES = [
    _sequence("c-all-ratings", [(3, 0), (2, 1), (4, 4), (1, 11)]),
    _sequence("c-again-first", [(1, 0), (3, 1), (2, 4), (4, 11)]),
    _sequence("c-first-step-only", [(4, 0), (3, 2)]),
]


# ----------------------------------------------------------------- 参数映射
def test_adapt_45_params_maps_to_21_with_decay_half() -> None:
    adapted = upstream.adapt_45_params(DEFAULT_PARAMS)

    assert upstream.UPSTREAM_PARAM_COUNT == 21
    assert len(adapted) == 21
    assert adapted[:17] == tuple(float(value) for value in DEFAULT_PARAMS)
    # 关闭短期分支，并把检索曲线对齐到 DECAY=-0.5 / FACTOR=19/81。
    assert adapted[17] == 0.0
    assert adapted[18] == 0.0
    assert adapted[19] == 0.0
    assert adapted[20] == 0.5


def test_adapt_45_params_rejects_wrong_length_and_non_finite() -> None:
    with pytest.raises(RatingMappingError):
        upstream.adapt_45_params(DEFAULT_PARAMS[:-1])

    bad = list(DEFAULT_PARAMS)
    bad[3] = float("nan")
    with pytest.raises(RatingMappingError):
        upstream.adapt_45_params(bad)


@requires_upstream
def test_upstream_available_reports_pinned_version() -> None:
    assert upstream.upstream_available() is True
    version = upstream.upstream_version()
    assert version is not None
    assert version.startswith("6.")


# ------------------------------------------------------------------- 对拍
@requires_upstream
def test_cross_check_first_step_stability_and_retrievability_match() -> None:
    report = upstream.cross_check(SEQUENCES, DEFAULT_PARAMS)

    assert report["available"] is True
    assert report["status"] == "ok"
    assert report["samples"] > 0

    first = report["first_step"]
    assert first["stability_max_rel_diff"] is not None
    # 首步 S 与上游逐项一致，只允许 float 运算顺序差异（实测 ~1e-16）。
    assert first["stability_max_rel_diff"] <= 1e-6
    assert first["retrievability_max_abs_diff"] <= 1e-6
    # D 更新族不同，首步即出现差异；这里只要求“被如实报告”，不假装一致。
    assert first["difficulty_max_abs_diff"] is not None
    assert first["difficulty_max_abs_diff"] >= 0.0


@requires_upstream
def test_cross_check_multi_step_diverges_and_notes_explain_difficulty_family() -> None:
    report = upstream.cross_check(SEQUENCES, DEFAULT_PARAMS)

    assert report["status"] == "ok"
    assert report["samples"] > 0

    multi = report["multi_step"]
    assert multi["stability_max_rel_diff"] is not None
    # 首步之后，D 的差异反馈进 S 公式，S 必然偏离 1e-6 以上。
    assert multi["stability_max_rel_diff"] > 1e-6

    joined = "\n".join(report["notes"])
    assert "线性阻尼" in joined
    assert "w6" in joined
    assert "模型族差异" in joined


def test_cross_check_unavailable_when_upstream_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(upstream, "upstream_available", lambda: False)
    monkeypatch.setattr(upstream, "upstream_version", lambda: None)

    report = upstream.cross_check(SEQUENCES, DEFAULT_PARAMS)

    assert report["available"] is False
    assert report["status"] == "unavailable"
    assert report["upstream_version"] is None
    assert report["samples"] == 0
    assert any("requirements-offline.txt" in note for note in report["notes"])


@requires_upstream
def test_cross_check_insufficient_data_when_all_sequences_too_short() -> None:
    short = [_sequence("only-one", [(3, 0)])]
    report = upstream.cross_check(short, DEFAULT_PARAMS)

    assert report["status"] == "insufficient_data"
    assert report["samples"] == 0


# --------------------------------------------------------------- 流水线接入
def test_pipeline_attaches_cross_check_block_and_summary() -> None:
    result = pipeline.run_poc(
        SEQUENCES,
        fit_mode="none",
        write_outputs=False,
        min_events=1,
        cross_check_upstream=True,
    )

    block = result.payload["upstream_cross_check"]
    assert block["status"] in {"ok", "unavailable"}
    assert "上游对拍" in result.summary


def test_pipeline_omits_cross_check_block_by_default() -> None:
    result = pipeline.run_poc(
        SEQUENCES, fit_mode="none", write_outputs=False, min_events=1
    )

    assert "upstream_cross_check" not in result.payload
    assert "上游对拍" not in result.summary


def test_pipeline_cross_check_payload_still_passes_schema(tmp_path: Path) -> None:
    result = pipeline.run_poc(
        SEQUENCES,
        out_dir=tmp_path,
        fit_mode="none",
        min_events=1,
        cross_check_upstream=True,
    )

    assert result.params_path is not None
    written = params.load_payload(result.params_path)
    assert "upstream_cross_check" in written
    assert written["upstream_cross_check"]["status"] in {"ok", "unavailable"}
