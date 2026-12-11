"""记忆模块的模型接入边界（阶段 5B）。

唯一入口是 :class:`app.kernel.contracts.llm.LLMClient`；不 import
``app.adapters.llm_gateway`` / ``app.modules.tutor`` / 任何供应商 SDK。
模型不可用（未注册、启动顺序未就绪）时返回 ``None``，由调用方走规则降级。
"""

from __future__ import annotations

from app.kernel.contracts.llm import LLMClient
from app.kernel.errors import ServiceNotFound

__all__ = ["resolve_llm"]


def resolve_llm(services: object | None) -> LLMClient | None:
    """从服务注册表解析 ``LLMClient``；不可用时返回 ``None``。

    不在 import 时解析、不缓存模块级单例：``has/get`` 开销可忽略，且测试/
    进程内可能重新注册。``services`` 为 ``None``（单测直接构造 service）时也
    返回 ``None``，自动走规则摘要。
    """

    if services is None or not services.has(LLMClient):  # type: ignore[attr-defined]
        return None
    try:
        return services.get(LLMClient, requester="memory")  # type: ignore[attr-defined]
    except ServiceNotFound:
        return None
