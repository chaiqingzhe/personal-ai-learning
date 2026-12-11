"""「从这里开始」的判定规则（纯函数，无 IO）。

B3 验收 1 要求「同一门课程，两个账号按先修状态从不同位置开始」。这里的判定
口径**不新造阈值**，而是与排程内核「先修是否已满足」保持同一套 (概率, 独立
样本数) 语义：

* ``planning/scheduler.py:83`` ``DEFAULT_PREREQ_FLOOR = 0.35``
* ``planning/scheduler.py:507-516`` 独立样本 < 2 不判 gap；``mastery >= floor`` 视为已满足

两个常量与 planning 的一致性由 ``tests/modules/test_curriculum_progress.py``
钉住（数值漂移会让测试直接红），避免出现「排程认为可以跳过、课程却把人按回
第一个节点」的双口径。

``mastery_level`` 只用于展示：它是 attempts 的**写时**快照（``attempts/service.py:239-254``
只读回原值，``mastery_prob`` 才是读时派生），用它做准入会让半年前的掌握度永远
停留在「已掌握」。
"""

from __future__ import annotations

from typing import Mapping

#: 与 ``planning.scheduler.DEFAULT_PREREQ_FLOOR`` 同一数值（0.35）。
MASTERED_MIN_PROB = 0.35
#: 与 ``planning.scheduler._worst_prereq_gap`` 的 ``independent < 2`` 同一数值。
MASTERED_MIN_INDEPENDENT = 2

#: 读到本人状态，``start_code`` 来自真实判定。
SOURCE_STATES = "states"
#: 这门课还没落图（没有 code→node 映射），无从判定。
SOURCE_UNMAPPED = "unmapped"
#: 掌握度服务未装配或读取失败；不假装「全部未掌握」。
SOURCE_UNAVAILABLE = "unavailable"


def is_mastered(mastery_prob: float | None, independent: int | None) -> bool:
    """该知识点是否已掌握到「可以跳过」的程度。

    证据不足或概率未知一律按未掌握处理：偏差方向只能是「多学一遍」。
    """

    if mastery_prob is None:
        return False
    if int(independent or 0) < MASTERED_MIN_INDEPENDENT:
        return False
    return float(mastery_prob) >= MASTERED_MIN_PROB


def first_unmastered(ordered_codes: list[str], mastered: Mapping[str, bool]) -> str | None:
    """拓扑序里第一个未掌握的 code；全部掌握（或没有节点）时为 ``None``。"""

    for code in ordered_codes:
        if not mastered.get(code, False):
            return code
    return None