"""把事件流做成可回测的 walk-forward 样本（纯 Python，O(N)）。

回测口径（关键，别改错）：

* 只算**独立证据**（``E1/E4/E5``，与 ``features.count_effective_evidence`` 同口径）
* 对第 ``i`` 条事件，**只用前 i 条**（``min_history`` 条起步）预测它——严格
  无前视，任何「用未来数据」的做法都会让指标虚高
* 前缀统计增量维护（每步 O(1)），不做切片，避免 O(N²)

这里只负责**造样本**，不负责打分；打分在 :mod:`tuning`。
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field

from app.modules.cognitive.features import EventView, _hour_bucket

__all__ = [
    "INDEPENDENT_EVIDENCE_TYPES",
    "MIN_HISTORY",
    "PrefixStats",
    "build_samples",
    "hour_bucket",
    "is_independent",
    "walk_forward",
]

#: 计入规律的证据类型（``features.count_effective_evidence`` 同口径）。
INDEPENDENT_EVIDENCE_TYPES: frozenset[str] = frozenset({"E1", "E4", "E5"})

#: 前缀至少要这么多条才产生一个可评估样本（与 change_signal 的 MIN_WINDOW 同量级）。
MIN_HISTORY = 20

#: 收缩强度：小样本向全局率收缩，避免「一个桶只有 2 条就乱猜」。
DEFAULT_SHRINK = 5.0


def is_independent(event: EventView) -> bool:
    return (event.evidence_type or "").upper() in INDEPENDENT_EVIDENCE_TYPES


def hour_bucket(moment) -> str:
    """与 ``features`` 保持同一口径（凌晨/上午/下午/晚上）。"""

    return _hour_bucket(moment)


def build_samples(events: Sequence[EventView]) -> tuple[EventView, ...]:
    """过滤独立证据并按时间升序（同一时刻按 event_id 稳定排序）。"""

    usable = [item for item in events if is_independent(item)]
    usable.sort(key=lambda item: (item.created_at, str(item.event_id)))
    return tuple(usable)


@dataclass(slots=True)
class PrefixStats:
    """前缀增量统计：按时段桶 + 全局的（成功数，总数）。"""

    by_bucket: dict[str, list[int]] = field(default_factory=dict)
    total: list[int] = field(default_factory=lambda: [0, 0])

    def add(self, event: EventView) -> None:
        bucket = self.by_bucket.setdefault(hour_bucket(event.created_at), [0, 0])
        hit = 1 if event.is_correct else 0
        bucket[0] += hit
        bucket[1] += 1
        self.total[0] += hit
        self.total[1] += 1

    def remove(self, event: EventView) -> None:
        bucket = self.by_bucket.get(hour_bucket(event.created_at))
        hit = 1 if event.is_correct else 0
        if bucket is not None:
            bucket[0] -= hit
            bucket[1] -= 1
            if bucket[1] <= 0:
                self.by_bucket.pop(hour_bucket(event.created_at), None)
        self.total[0] -= hit
        self.total[1] -= 1

    def copy(self) -> PrefixStats:
        """快照：``walk_forward`` 每步返回它，避免调用方拿到同一对象。"""

        return PrefixStats(
            by_bucket={key: [item[0], item[1]] for key, item in self.by_bucket.items()},
            total=[self.total[0], self.total[1]],
        )

    @property
    def n(self) -> int:
        return self.total[1]

    def global_rate(self) -> float:
        """拉普拉斯平滑后的全局成功率（前缀为空时给 0.5）。"""

        successes, total = self.total
        return (successes + 1.0) / (total + 2.0)

    def rate(self, event: EventView, *, min_support: int, shrink: float = DEFAULT_SHRINK) -> float:
        """预测该事件答对的概率（时段桶规律 + 向全局率收缩）。"""

        bucket = self.by_bucket.get(hour_bucket(event.created_at))
        base = self.global_rate()
        if bucket is None or bucket[1] < min_support:
            return base
        successes, total = bucket
        return (successes + shrink * base) / (total + shrink)


def walk_forward(
    samples: Sequence[EventView],
    *,
    min_history: int = MIN_HISTORY,
    max_history: int = 2000,
) -> Iterator[tuple[PrefixStats, EventView]]:
    """逐条产出 ``(前 i 条的历史统计, 第 i 条样本)``。

    每步返回的是 :meth:`PrefixStats.copy` 快照，因此调用方可以安全地
    ``list()`` 或缓存结果（实测：直接 yield 同一对象时，``list()`` 后所有
    历史统计都会变成最终值，无前视断言会假通过）。
    """

    stats = PrefixStats()
    window: deque[EventView] = deque()
    limit = max(1, max_history)
    for index, sample in enumerate(samples):
        if index >= min_history:
            yield stats.copy(), sample
        stats.add(sample)
        window.append(sample)
        while len(window) > limit:
            stats.remove(window.popleft())
