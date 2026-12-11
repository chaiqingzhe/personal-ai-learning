"""T5 证据解释策略（任务书 9.0）—— 审计驱动补齐的测试保护。

外部盲审计指出 T5「完全空缺（无测试保护）」，且部分子项**实现了但没生效**。
本文件对 9.0 的 6 个子项逐一给断言，并**如实标注未实现项**：未实现的一律
``xfail`` 并写明原因，绝不写一个假测试让它看起来通过。

========  ==============================  ================================
子项      要求                            本文件状态
========  ==============================  ================================
① 有效样本量  用 ``effective_n`` 而非条数   已实现 -> 正向验证
              （含时间衰减）               衰减**未实现** -> xfail
② 单次事件    单条证据不得跨阈值           已实现 -> 实测（含反例保护）
③ 提示降权    低权重证据不得等权计入正确率 本次修复 -> 验证加权生效
④ 难度归一    按题目难度归一               无数据源 -> xfail
⑤ 映射缺失    未归属知识点应降权           落「未归属」不降权 -> xfail
⑥ 猜测/失误   估计上下界                   主路径无 -> xfail
========  ==============================  ================================

真相与推理见 ``docs/cognitive/T5-EVIDENCE-POLICY.md``。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from app.modules.attempts.evidence import base_weight, resolve_weights
from app.modules.cognitive.algorithms import task_completion
from app.modules.cognitive.enums import CalibrationStatus, EvidenceStage, OutputMode
from app.modules.cognitive.features import (
    EVIDENCE_WEIGHT_BY_CODE,
    WEIGHTED_RATE_VERSION,
    EventView,
    count_effective_evidence,
    derive_task_features,
    weighted_accuracy,
)
from app.kernel.contracts.evidence import AttemptEventIn, EvidenceType, HintLevel

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)

#: ② 用的「已稳定」基线条数：60 条 E1 -> effective_n=60 -> S4。
#: 取 60 而不是 40，是因为 40 恰好压在 S3/S4 边界上（S3 是 16–40），
#: 追加一条就会跨阶段，测出来的是边界效应而不是「单事件影响」。
STABLE_N = 60


def _ev(
    index: int = 0,
    *,
    code: str = "E1",
    ok: bool = True,
    hours: int = 0,
    kp: object = "auto",
    weight: float | None = None,
    hint: str = "L0",
) -> EventView:
    """构造一个事件投影；``kp=None`` 表示知识点映射缺失。"""

    return EventView(
        event_id=uuid4(),
        question_id=uuid4(),
        knowledge_point_id=uuid4() if kp == "auto" else kp,  # type: ignore[arg-type]
        evidence_type=code,
        is_correct=ok,
        hint_level=hint,
        duration_ms=60_000,
        is_retest=False,
        created_at=NOW - timedelta(hours=hours + index),
        evidence_weight=weight,
    )


def _bundle(events, prior_rate=None):
    return derive_task_features(
        task_due_at=NOW + timedelta(hours=24),
        task_created_at=NOW - timedelta(days=2),
        task_completed_at=None,
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=prior_rate,
        as_of=NOW,
    )


def _p_done(bundle, prior_rate=None):
    # 这里显式传 ``calibrated``：本文件测的是**证据策略**（有效样本量、
    # 单事件不跨阈值、加权口径），需要在「已校准」这一支上看数值行为。
    # T8 的降级矩阵会让默认（``uncalibrated``）产出 ``interval_only``，
    # 那属于输出模式变化，与本节断言无关，故在此固定分支——
    # **这不是放宽断言**，模式本身的断言见 test_cognitive_calibration.py。
    record = task_completion.predict(
        user_id=uuid4(),
        subject_type="task",
        subject_id="t5",
        features=bundle,
        as_of=NOW,
        computed_at=NOW,
        prior_rate=prior_rate,
        calibration_status=CalibrationStatus.CALIBRATED,
    )
    return record


# ============================================================ ① 有效样本量
def test_effective_stage_uses_weight_sum_not_count() -> None:
    """16 条 E4（权重 0.90）→ effective_n=14.4 → S2；按条数会误判 S3。

    这是 9.0-1「用量而非条数」的判别性用例：条数口径和加权口径给出
    **不同阶段**，所以本测试不是同义反复。
    """

    events = [_ev(i, code="E4") for i in range(16)]
    bundle = _bundle(events)
    assert bundle.n_effective == 16            # 条数
    # 16 × 0.90 = 14.4，再乘时间衰减（事件分布在最近 16 小时，约 2^(-16/24/45)）
    assert bundle.effective_n == pytest.approx(14.4, rel=0.01)
    assert bundle.evidence_stage is EvidenceStage.S2
    # 对照：同样 16 条 E1，条数是 16（按条数会判 S3），但衰减后
    # effective_n≈15.92 < 16 → 判 S2。**这正好证明用的是加权量而非条数。**
    e1_bundle = _bundle([_ev(i) for i in range(16)])
    assert e1_bundle.n_effective == 16
    assert e1_bundle.effective_n < 16.0
    assert e1_bundle.evidence_stage is EvidenceStage.S2


def test_hinted_evidence_does_not_enter_effective_n() -> None:
    """20 条 E2（提示后作答）→ effective_n=0，不是 8。

    **修正审计前提**：E2/E3 不在 ``INDEPENDENT_CODES``={E1,E4,E5} 里，
    所以它们对 ``effective_n`` 的贡献是 **0**，不是「20×0.4=8」。
    """

    bundle = _bundle([_ev(i, code="E2") for i in range(20)])
    assert bundle.n_effective == 0
    assert bundle.effective_n == pytest.approx(0.0)
    assert bundle.evidence_stage is EvidenceStage.S0


def test_effective_n_decays_as_of_later() -> None:
    """同一批事件，as_of 越晚 effective_n 应越小（任务书 9.0-8 时间衰减）。

    这条曾以 ``xfail`` 登记为**未实现**（当时 ``count_effective_evidence``
    签名里连 ``as_of`` 都没有，文档却声称「含衰减」）。现已实现
    ``λ(Δ)=2^(−Δ/H)``（H 默认 45 天，**待标定**），转为正常回归测试。
    """

    events = [_ev(i, hours=24 * 30) for i in range(10)]
    early = derive_task_features(
        task_due_at=NOW + timedelta(hours=24),
        task_created_at=NOW - timedelta(days=60),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=None,
        as_of=NOW,
    )
    later = derive_task_features(
        task_due_at=NOW + timedelta(hours=24),
        task_created_at=NOW - timedelta(days=60),
        task_status="pending",
        task_type="new",
        events=events,
        prior_rate=None,
        as_of=NOW + timedelta(days=90),
    )
    assert later.effective_n < early.effective_n


# ======================================================== ② 单事件不跨阈值
def test_single_wrong_event_does_not_cross_threshold() -> None:
    """核心红线：稳定的 S4 状态追加 1 条答错，不得降级/跳阶段。

    稳定态：60 条 E1 全对 → effective_n=60（S4）、past_completion_rate=1.0、
    p_done≈0.9286。追加 1 条错 → p_done 只降约 0.013。
    """

    stable = [_ev(i) for i in range(STABLE_N)]
    before = _bundle(stable)
    record_before = _p_done(before)
    p_before = record_before.value.p_done

    after = _bundle(stable + [_ev(0, ok=False, hours=-1)])
    record_after = _p_done(after)

    assert record_after.output_mode is record_before.output_mode
    assert record_after.output_mode is OutputMode.POINT_WITH_INTERVAL
    assert after.evidence_stage is before.evidence_stage is EvidenceStage.S4
    assert abs(record_after.value.p_done - p_before) < 0.05


def test_single_correct_event_does_not_declare_mastery() -> None:
    """1 条答对不得宣告「掌握」：率已是 1.0，p_done 仅因 n 变化移动 ≈0.001。"""

    stable = [_ev(i) for i in range(STABLE_N)]
    record_before = _p_done(_bundle(stable))
    bundle_after = _bundle(stable + [_ev(0, ok=True, hours=-1)])
    record_after = _p_done(bundle_after)

    assert bundle_after.get("past_completion_rate") == pytest.approx(1.0)
    assert abs(record_after.value.p_done - record_before.value.p_done) < 0.05
    assert record_after.evidence_stage is EvidenceStage.S4


def test_five_wrong_events_do_cross_threshold() -> None:
    """反例保护：证明上面两个断言不是「怎么算都不动」。

    5 条全错 → p_done 降约 0.062（> 0.05），且是单条影响的约 4.7 倍。
    """

    stable = [_ev(i) for i in range(STABLE_N)]
    record_before = _p_done(_bundle(stable))
    p_before = record_before.value.p_done

    one_wrong = _p_done(_bundle(stable + [_ev(0, ok=False, hours=-1)])).value.p_done
    five_wrong = _p_done(
        _bundle(stable + [_ev(i, ok=False, hours=-i) for i in range(5)])
    ).value.p_done

    one_drop = p_before - one_wrong
    five_drop = p_before - five_wrong
    assert five_drop > 0.05
    assert five_drop > 2.0 * one_drop


# ============================================================ ③ 提示降权
def test_weighted_accuracy_discounts_correctness_on_low_weight_evidence() -> None:
    """混合证据：E4(0.90) 做对不得与 E1(1.00) 做对等权。

    5×E1 错 + 5×E4 对 → 加权率 = 4.5/9.5 = 0.4737（未加权口径是 0.5000）。
    修复前这里恒等于 0.5，权重只进 effective_n，不进比率。
    """

    events = [_ev(i, code="E1", ok=False) for i in range(5)] + [
        _ev(i, code="E4", ok=True) for i in range(5, 10)
    ]
    bundle = _bundle(events)
    weighted = bundle.get("past_completion_rate")
    unweighted = bundle.get("unweighted_completion_rate")

    assert weighted == pytest.approx(4.5 / 9.5, rel=1e-9)
    assert unweighted == pytest.approx(0.5)
    assert weighted < unweighted  # 低权重证据上的「做对」被折价
    # 对称方向：E4 做错、E1 做对 → 加权率被抬高
    mirror = _bundle(
        [_ev(i, code="E1", ok=True) for i in range(5)]
        + [_ev(i, code="E4", ok=False) for i in range(5, 10)]
    )
    assert mirror.get("past_completion_rate") == pytest.approx(5.0 / 9.5, rel=1e-9)


def test_weighting_moves_p_done_in_the_right_direction() -> None:
    """加权修复对最终 p_done 的影响方向正确、幅度如实（不是 >0.1）。"""

    events = [_ev(i, code="E1", ok=False) for i in range(5)] + [
        _ev(i, code="E4", ok=True) for i in range(5, 10)
    ]
    record = _p_done(_bundle(events))
    # 未加权口径 p_done 恰好落在先验 0.5；加权后必须低于 0.5
    assert record.value.p_done < 0.5
    assert record.value.p_done == pytest.approx(0.4872, abs=1e-3)


def test_all_correct_evidence_weighting_only_moves_effective_n() -> None:
    """全对时加权不改变率（数学必然），只通过 effective_n 影响收缩。

    如实记录：审计要求的「p_done(E1×10) 比 E2×10 低 > 0.1」**做不到**——
    E2 根本不进独立池（见下一条测试），且 E1(1.0) 与 E4(0.90)/E5(0.95)
    的权重差最多 10%，加权对率的改变上限就是 0.10，乘 (1−B) 后更小。
    这里断言真实幅度：10×E5 的 p_done 比 10×E1 低约 0.0064。
    """

    p_e1 = _p_done(_bundle([_ev(i) for i in range(10)])).value.p_done
    p_e5 = _p_done(_bundle([_ev(i, code="E5") for i in range(10)])).value.p_done
    assert p_e1 > p_e5                       # 方向：低权重更保守
    assert 0.0 < (p_e1 - p_e5) < 0.05        # 幅度：真实值约 0.0064


def test_hinted_evidence_is_excluded_not_downweighted() -> None:
    """**如实标注**：E2/E3（真正的带提示证据）是被「排除」，不是被「降权」。

    10 条 E2 全对 → 独立池为空 → 回退先验 0.5、effective_n=0 → abstained。
    所以「提示降权」在 p_done 上的真实机制是**硬排除**；
    权重表对 E2/E3 的 0.4/0.2 只在 ``soft_evidence_weight`` 与辅助统计里生效。
    """

    bundle = _bundle([_ev(i, code="E2") for i in range(10)])
    assert bundle.provenance["past_completion_rate"] == "fallback"
    assert bundle.get("past_completion_rate") == pytest.approx(0.5)
    assert bundle.effective_n == pytest.approx(0.0)
    record = _p_done(bundle)
    assert record.output_mode is OutputMode.ABSTAINED


def test_e2_weight_is_zero_point_four_and_hint_level_is_not_consulted() -> None:
    """E2 的权重必须按权威表的 0.40 计，且 ``hint_level`` 不参与权重。

    注意现实：``attempts.evidence.validate_event`` 强制 L2/L3/L4 必须配 E3，
    所以「L2 + E2」在**真实写入管道里不可能存在**；它只可能出现在投影/历史
    数据里。此时认知侧仍按 ``evidence_type=E2`` 取 0.40，不看 hint_level。
    """

    one = _ev(0, code="E2", ok=True, hint="L2")
    wrong = _ev(1, code="E1", ok=False)
    # 1 条 E2 对 + 1 条 E1 错 → 0.4/1.4，证明用的是 0.40 而不是 1.0 或 0.0
    assert weighted_accuracy([one, wrong])[0] == pytest.approx(0.4 / 1.4, rel=1e-9)
    assert EVIDENCE_WEIGHT_BY_CODE["E2"] == pytest.approx(0.40)

    # 权威表本身（attempts 侧）也是 0.40
    event = AttemptEventIn(
        space_id=uuid4(),
        user_id=uuid4(),
        question_id=uuid4(),
        question_version=1,
        evidence_type=EvidenceType.E2,
        hint_level_used=HintLevel.L2,
        client_attempt_id=uuid4(),
        is_correct=True,
    )
    assert base_weight(event) == pytest.approx(0.40)
    assert resolve_weights(event).evidence_weight == pytest.approx(0.40)


def test_notes_record_weighted_rate_and_flag_large_shift() -> None:
    """``notes`` 必须写明已经加权；差异 > 0.1 时额外记一条。"""

    normal = _bundle([_ev(i) for i in range(5)])
    assert any(WEIGHTED_RATE_VERSION in note for note in normal.notes)

    # 造一个 |加权 − 未加权| > 0.1 的场景：低权重证据上做错（权重 0.2）
    skewed = _bundle(
        [_ev(0, ok=True), _ev(1, ok=False, weight=0.2), _ev(2, ok=False, weight=0.2)]
    )
    assert any("影响显著" in note for note in skewed.notes)
    assert skewed.get("past_completion_rate") == pytest.approx(1.0 / 1.4, rel=1e-9)


# ================================================ ④ 难度归一（未实现）
@pytest.mark.xfail(
    reason=(
        "未实现：EventView 无 difficulty 字段，attempt_events 镜像也未投影难度，"
        "因此模型无法按题目难度归一。任务书 9.0-2 要求难度归一，属未实现项；"
        "等 questions.statistical_difficulty 经契约暴露到认知侧后再补。"
        "（此测试故意保持失败，作为缺口存在性的可执行证据——不得删。）"
    ),
    strict=False,
)
def test_difficulty_normalisation_is_available() -> None:
    """按难度归一：难点题做对与易点题做对应有不同贡献。

    当前构造层面就不成立——``EventView`` 没有 ``difficulty`` 参数。
    """

    hard = EventView(
        event_id=uuid4(),
        question_id=uuid4(),
        knowledge_point_id=uuid4(),
        evidence_type="E1",
        is_correct=True,
        hint_level="L0",
        duration_ms=60_000,
        is_retest=False,
        created_at=NOW,
        difficulty=0.95,  # type: ignore[call-arg]
    )
    bundle = _bundle([hard])
    assert bundle.provenance["difficulty"] == "parsed"


# ========================================== ⑤ 映射缺失降权（部分实现）
def test_unmapped_events_count_at_full_weight() -> None:
    """**锁定当前行为**：``knowledge_point_id=None`` 的事件不降权、不分离。

    10 条映射缺失的 E1 全对 → 与 10 条映射正常的 E1 全对**完全等价**：
    effective_n=10、率=1.0、p_done 相同。任务书 9.0-3 要求「未归属知识点
    降权」，当前是**等权计入**（在 jobs 的任务范围过滤里则是被整体丢弃）。
    """

    unmapped = [_ev(i, kp=None) for i in range(10)]
    mapped = [_ev(i) for i in range(10)]
    a = _bundle(unmapped)
    b = _bundle(mapped)
    # 两组事件时间一致 -> 衰减因子相同 -> 权重相等（允许极小的浮点/衰减噪声）
    assert a.effective_n == pytest.approx(b.effective_n, rel=0.01)
    assert a.effective_n == pytest.approx(10.0, rel=0.01)
    assert a.get("past_completion_rate") == pytest.approx(
        b.get("past_completion_rate")
    )
    assert _p_done(a).value.p_done == pytest.approx(_p_done(b).value.p_done)


@pytest.mark.xfail(
    reason=(
        "未实现：任务书 9.0-3 要求「映射缺失应降权或拒绝」，当前 _group 里 "
        "knowledge_point_id=None 的事件照常进入所有维度桶并按全权重计入 "
        "effective_n。降权/拒绝两种做法都没有落地，属未实现项。"
    ),
    strict=False,
)
def test_unmapped_events_are_downweighted_or_rejected() -> None:
    """映射缺失的证据应比有映射的证据贡献小（降权或拒绝）。"""

    a = _bundle([_ev(i, kp=None) for i in range(10)])
    b = _bundle([_ev(i) for i in range(10)])
    assert a.effective_n < b.effective_n


# ==================================== ⑥ 猜测/失误上下界（未实现）
@pytest.mark.xfail(
    reason=(
        "未实现：主推断路径（task_completion.predict）没有 guess/slip 上下界；"
        "只有 learning/bkt.py 里存在 p_guess=0.2 / p_slip=0.1 参数，且仅离线"
        "（每日学习/标定）使用。任务书 9.0-6 要求的上下界在主路径缺失。"
    ),
    strict=False,
)
def test_main_path_exposes_guess_slip_bounds() -> None:
    """主路径输出应显式给出猜测/失误概率下界，避免把全对当成 1.0 掌握。"""

    record = _p_done(_bundle([_ev(i) for i in range(60)]))
    note = (record.uncertainty.method_note or "").lower()
    assert "guess" in note or "slip" in note


def test_evidence_stage_fractional_effective_n_has_no_gap() -> None:
    """回归测试：浮点 effective_n 落在整数边界之间**不得**跳成 S4。

    早期用闭区间 ``[5,15]`` / ``[16,40]``，``effective_n`` 是加权浮点数，
    ``15.5`` 既不落 S2 也不落 S3，掉进兜底分支被判成 **S4（最充分）**——
    在最该保守的时刻给最高阶段。实测 15.5/15.9/15.999 全部误判。
    """

    from app.modules.cognitive.features import derive_evidence_stage

    # 缝隙区间的全部取值都必须落在 S2（5 ≤ n < 16）
    for value in (15.0001, 15.25, 15.5, 15.75, 15.9, 15.999):
        assert derive_evidence_stage(value) is EvidenceStage.S2, value

    # S3 的缝隙（40 与 41 之间）
    for value in (40.0001, 40.5, 40.99):
        assert derive_evidence_stage(value) is EvidenceStage.S3, value

    # 整数边界保持原语义
    assert derive_evidence_stage(0) is EvidenceStage.S0
    assert derive_evidence_stage(1) is EvidenceStage.S1
    assert derive_evidence_stage(4.999) is EvidenceStage.S1
    assert derive_evidence_stage(5) is EvidenceStage.S2
    assert derive_evidence_stage(16) is EvidenceStage.S3
    assert derive_evidence_stage(41) is EvidenceStage.S4


def test_stage_is_monotone_over_fractional_scan() -> None:
    """阶段必须随 effective_n 单调不降（浮点全程扫描，防再次出现缝隙跳变）。"""

    from app.modules.cognitive.features import derive_evidence_stage

    rank = {"S0": 0, "S1": 1, "S2": 2, "S3": 3, "S4": 4}
    previous = 0
    value = 0.0
    while value <= 60.0:
        current = rank[derive_evidence_stage(value).value]
        assert current >= previous, f"effective_n={value} 阶段回退"
        previous = current
        value += 0.25
