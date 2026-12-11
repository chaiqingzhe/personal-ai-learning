"""记忆断言状态机（逐字对齐契约 A.4 的「允许迁移」列）。

本模块只放词表与纯函数，不碰数据库：

* :data:`ASSERTION_TRANSITIONS` —— 与 ``memory-cognitive-contract.md`` A.4 的
  状态迁移表逐条对齐（``deleted`` 是物理删除终态，没有任何入边/出边）；
* :func:`ensure_transition` —— 非法迁移统一抛 ``409 invalid_transition``；
* :data:`DEFAULT_RETENTION_DAYS` —— DP-4 **尚未确认**，仅用于软删恢复窗口与
  dry-run 候选计算，**不得**据此执行生产物理清理；
* :data:`STATUS_TO_LEGACY_FACT_STATUS` —— 规范名 → 旧表 ``active/archived``。

``superseded → conflicted`` 是契约里唯一带 actor 限制的边（仅用户可重开）。
"""

from __future__ import annotations

from app.kernel.errors import Conflict

#: 契约 A.4 状态迁移表（键=当前状态，值=允许的目标状态集合）。
ASSERTION_TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"accepted", "rejected"}),
    "accepted": frozenset({"superseded", "conflicted", "retracted", "archived"}),
    "conflicted": frozenset({"accepted", "superseded"}),
    "superseded": frozenset({"conflicted"}),
    "rejected": frozenset(),
    "retracted": frozenset(),
    "archived": frozenset({"accepted"}),
    "deleted": frozenset(),
}

#: 终态（无出边）。
TERMINAL_STATUSES: frozenset[str] = frozenset({"rejected", "retracted", "deleted"})

#: 失效类目标状态：迁移到这些状态时若 ``valid_to`` 为空则补齐结束时间。
INVALIDATING_STATUSES: frozenset[str] = frozenset(
    {"superseded", "retracted", "rejected", "archived", "deleted"}
)

#: DP-4【待确认】：30 天仅为建议值。这里只用于软删恢复窗口与 dry-run 候选
#: 计算；任何生产物理清理都必须等负责人确认后另行实现。
DEFAULT_RETENTION_DAYS = 30

#: 规范名 → 旧表 ``user_memory_facts.status``（旧表只有 ``active/archived``）。
STATUS_TO_LEGACY_FACT_STATUS: dict[str, str] = {"accepted": "active"}


def ensure_transition(current: str, target: str, *, actor: str) -> None:
    """校验 ``current → target`` 是否合法；非法时抛 ``409 invalid_transition``。

    ``actor`` 目前只影响 ``superseded → conflicted``（契约要求「仅用户可重开」）。
    相同状态的幂等短路由调用方负责（本函数把自环视为非法）。
    """

    allowed = ASSERTION_TRANSITIONS.get(current)
    if allowed is None:
        raise Conflict(
            "invalid_transition",
            f"未知的断言状态 {current!r}",
            details={"from": current, "to": target, "actor": actor},
        )
    if target not in allowed:
        raise Conflict(
            "invalid_transition",
            f"断言状态不能从 {current!r} 迁移到 {target!r}",
            details={
                "from": current,
                "to": target,
                "actor": actor,
                "allowed": sorted(allowed),
            },
        )
    if current == "superseded" and target == "conflicted" and actor != "user":
        raise Conflict(
            "invalid_transition",
            "superseded 只能由用户重开为 conflicted",
            details={"from": current, "to": target, "actor": actor},
        )


__all__ = [
    "ASSERTION_TRANSITIONS",
    "DEFAULT_RETENTION_DAYS",
    "INVALIDATING_STATUSES",
    "STATUS_TO_LEGACY_FACT_STATUS",
    "TERMINAL_STATUSES",
    "ensure_transition",
]
