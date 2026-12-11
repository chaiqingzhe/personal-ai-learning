"""E2E 专用后端启动器：只放宽登录限流阈值，其余行为与生产一致。

为什么需要它
------------
登录失败限流（``backend/app/modules/identity/throttle.py``）是**进程内**计数：
同一个 IP 15 分钟内失败 20 次、同一个邮箱失败 5 次就会被 429 锁住。
E2E 用例里刻意包含「密码错误」「邮箱不存在」这两种失败，于是：

* 第一次跑：绿；
* 连着跑七八次（改一行等 25 秒的重跑节奏）：替身账号被锁 15 分钟，
  所有需要登录的用例一起红，红的原因和被测功能毫无关系。

所以 E2E 后端把阈值拉高到 1000：限流**代码路径**照跑（用例仍然验证
「邮箱存在/不存在对外表现一致」这个安全属性），只是不会在测试里积累到触发点。

刻意不用下面这些做法
--------------------
* 不在生产代码里加 ``APP_DISABLE_THROTTLE`` 开关——为测试在生产路径上开洞，
  一旦配置漂移就是真漏洞；
* 不在用例里吞掉 429——那会把「限流坏了」也一起吞掉；
* 不每次跑都重启后端——``reuseExistingServer`` 的复用价值就没了。

用法（Playwright 的 webServer 已经这么调）：
    cd backend && .venv/bin/python -m scripts.serve_e2e
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI

from app.main import app as application

#: 阈值放到足够大：用例内的失败次数远小于它，但限流逻辑仍然真实执行。
RELAXED_AUTH_LIMITS = {
    "login_max_failures": 1000,
    "ip_max_failures": 1000,
}

_original_lifespan = application.router.lifespan_context


@asynccontextmanager
async def _relaxed_lifespan(app: FastAPI) -> AsyncIterator[None]:
    """先跑应用原本的 startup（建连接池、挂模块），再覆盖限流阈值。

    顺序很重要：``ConfigRegistry`` 的 startup 会从库里加载配置版本，
    在它之前设置的 override 可能被覆盖掉。
    """

    async with _original_lifespan(app) as state:  # type: ignore[misc]
        app.state.config.set_override(None, "auth", RELAXED_AUTH_LIMITS)
        yield state


application.router.lifespan_context = _relaxed_lifespan  # type: ignore[assignment]


def main() -> None:
    host = os.environ.get("E2E_BACKEND_HOST", "127.0.0.1")
    port = int(os.environ.get("E2E_BACKEND_PORT", "8001"))
    uvicorn.run(application, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()