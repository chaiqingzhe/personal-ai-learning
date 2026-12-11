"""``memory`` 模块对外契约（其他模块只允许 import 本文件）。

V1 只预留**只读**能力：V2 的导师/规划在生成解释与计划时，可以读取当前账号
已被证据支撑的长期记忆，但绝不允许绕过 HTTP 写入口（写路径必须过
``attempt_events`` 证据校验）。

约定：

* 记忆是账号级资源，``RequestContext.user_id`` 是唯一过滤键；``space_id``
  只作来源记录，不参与权限判断；
* 只返回 ``status="active"`` 的事实（归档断言不再参与推理）。

``list_facts`` 是**唯一**的读取实现：签名与返回类型
（``tuple[list[MemoryFactView], int]``）在抽象契约与 SQL 实现之间逐字一致。
本文件只 import kernel 与标准库，不引用任何数据层实现（含 ``TYPE_CHECKING``
分支），以保证其他模块 import 本文件时不会触达 ORM。
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.kernel.contracts.context import RequestContext


@dataclass(frozen=True, slots=True)
class MemoryFactView:
    """一条被证据支撑的记忆断言（只读投影）。

    相对 V1 只新增 ``status`` / ``updated_at`` 两个字段（纯加字段，旧字段语义
    不变）；``status`` 用规范名 ``active`` / ``archived``。
    """

    fact_id: UUID
    user_id: UUID
    space_id: UUID | None
    fact_type: str
    content: str
    confidence: float
    source_event_ids: tuple[UUID, ...]
    status: str
    created_at: datetime
    updated_at: datetime


class MemoryService(ABC):
    """跨模块只读访问当前账号的长期记忆。"""

    @abstractmethod
    async def list_facts(
        self,
        ctx: RequestContext,
        *,
        fact_type: str | None = None,
        status: str = "active",
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[MemoryFactView], int]:
        """返回该账号的记忆断言投影与总数（按创建时间倒序）。

        ``total`` 是**过滤后**的总行数，与 ``limit`` / ``offset`` 无关；
        ``limit`` 由实现收敛到 ``[1, 200]``。
        """


__all__ = ["MemoryFactView", "MemoryService"]
