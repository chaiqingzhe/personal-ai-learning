"""eval_worker 运行配置（只读环境变量，不依赖 pydantic）。

刻意不复用 ``app.kernel.config.settings.Settings``：独立镜像只装 worker
依赖，避免把主 API 的配置栈整包带进来。所有开关都用与主应用相同的
``APP_*`` 环境变量，保证 compose 里只维护一份 ``.env``。

降级规则：任何非法配置都在 ``validate()`` 里转成 ``ConfigError``，由 CLI
打印一行可读原因并退出 1；不确定的值一律回退到保守默认（开关关闭）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from uuid import UUID

#: 每个题目参与标定的最少「独立作答」条数（项目书建议 >=50，可配置）。
DEFAULT_MIN_ATTEMPTS = 50
#: 至少多少个不同账号作答过该题；单账号刷题不能形成题目难度。
DEFAULT_MIN_USERS = 2
#: 单次导出上限，防止误连生产库时把整表拉进内存。
DEFAULT_MAX_RECORDS = 50000

MODES = ("public", "space")
MODELS = ("py-irt", "py-edmine", "fsrs", "builtin-1pl")
#: 现场常用别名（上游包名 / 简称），统一归一到 MODELS。
MODEL_ALIASES = {
    "pyirt": "py-irt",
    "py_irt": "py-irt",
    "edmine": "py-edmine",
    "pyedmine": "py-edmine",
    "fsrs-optimizer": "fsrs",
    "fsrs_optimizer": "fsrs",
    "builtin": "builtin-1pl",
}
MODEL_CHOICES = tuple(MODELS) + tuple(MODEL_ALIASES)
DEFAULT_DATABASE_URL = "sqlite+aiosqlite:///./dev.db"
DEFAULT_MODE = "public"
DEFAULT_MODEL = "py-irt"
DEFAULT_EPOCHS = 1500

#: 测试账号默认后缀。没有 ``users.is_test`` 列，因此用显式、可配置的
#: 邮箱后缀排除；生产可在 ``APP_CALIBRATION_EXCLUDE_EMAIL_SUFFIXES`` 覆盖。
DEFAULT_EXCLUDE_EMAIL_SUFFIXES = (
    "@example.com",
    "@example.org",
    "@test.local",
    "@localhost",
    "@invalid",
)


class ConfigError(ValueError):
    """配置非法（CLI 打印一行原因，退出码 1）。"""


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "y", "on"}:
        return True
    if value in {"0", "false", "no", "n", "off"}:
        return False
    return default


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError:
        return default


def _env_list(name: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    if not raw:
        return ()
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _parse_uuids(values: tuple[str, ...], *, field_name: str) -> frozenset[str]:
    parsed: set[str] = set()
    for raw in values:
        try:
            parsed.add(str(UUID(raw)))
        except ValueError as exc:
            raise ConfigError(f"{field_name} 含非法 UUID：{raw!r}") from exc
    return frozenset(parsed)


@dataclass(frozen=True, slots=True)
class WorkerConfig:
    """一次标定任务的全部输入（不含任何模型对象）。"""

    database_url: str = DEFAULT_DATABASE_URL
    calibration_enabled: bool = False
    mode: str = DEFAULT_MODE
    space_id: str | None = None
    model: str = DEFAULT_MODEL
    min_attempts: int = DEFAULT_MIN_ATTEMPTS
    min_users: int = DEFAULT_MIN_USERS
    max_records: int = DEFAULT_MAX_RECORDS
    exclude_user_ids: frozenset[str] = field(default_factory=frozenset)
    exclude_email_suffixes: tuple[str, ...] = DEFAULT_EXCLUDE_EMAIL_SUFFIXES
    dry_run: bool = False
    #: 模型训练轮数（py-irt / edmine / fsrs 共用；只影响精度，不影响口径）。
    epochs: int = DEFAULT_EPOCHS
    seed: int = 20260101

    def validate(self) -> "WorkerConfig":
        if self.mode not in MODES:
            raise ConfigError(f"mode 只能是 {'/'.join(MODES)}，收到 {self.mode!r}")
        alias = MODEL_ALIASES.get(self.model)
        if alias is not None:
            return replace(self, model=alias).validate()
        if self.model not in MODELS:
            raise ConfigError(
                f"model 只能是 {'/'.join(MODELS)}，收到 {self.model!r}"
            )
        if self.min_attempts < 1:
            raise ConfigError("min_attempts 必须 >= 1")
        if self.min_users < 1:
            raise ConfigError("min_users 必须 >= 1")
        if self.max_records < 1:
            raise ConfigError("max_records 必须 >= 1")
        if self.epochs < 1:
            raise ConfigError("epochs 必须 >= 1")
        if self.mode == "space":
            if not self.space_id:
                raise ConfigError(
                    "space 模式必须给出 --space-id / APP_CALIBRATION_SPACE_ID；"
                    "空间题严格按 space 隔离，禁止跨空间混合标定"
                )
            try:
                UUID(self.space_id)
            except ValueError as exc:
                raise ConfigError(f"space_id 不是合法 UUID：{self.space_id!r}") from exc
        return self

    @classmethod
    def from_env(cls, **overrides: object) -> "WorkerConfig":
        """从环境变量构造；``overrides`` 只用于 CLI 显式传参。"""

        exclude_ids = _parse_uuids(
            _env_list("APP_CALIBRATION_EXCLUDE_USER_IDS"),
            field_name="APP_CALIBRATION_EXCLUDE_USER_IDS",
        )
        suffixes = _env_list("APP_CALIBRATION_EXCLUDE_EMAIL_SUFFIXES")
        config = cls(
            database_url=os.getenv("APP_DATABASE_URL", DEFAULT_DATABASE_URL),
            calibration_enabled=_env_bool("APP_CALIBRATION_ENABLED", False),
            mode=os.getenv("APP_CALIBRATION_MODE", DEFAULT_MODE),
            space_id=os.getenv("APP_CALIBRATION_SPACE_ID") or None,
            model=os.getenv("APP_CALIBRATION_MODEL", DEFAULT_MODEL),
            min_attempts=_env_int("APP_CALIBRATION_MIN_ATTEMPTS", DEFAULT_MIN_ATTEMPTS),
            min_users=_env_int("APP_CALIBRATION_MIN_USERS", DEFAULT_MIN_USERS),
            max_records=_env_int("APP_CALIBRATION_MAX_RECORDS", DEFAULT_MAX_RECORDS),
            exclude_user_ids=exclude_ids,
            exclude_email_suffixes=tuple(suffixes) or DEFAULT_EXCLUDE_EMAIL_SUFFIXES,
            dry_run=_env_bool("APP_CALIBRATION_DRY_RUN", False),
            epochs=_env_int("APP_CALIBRATION_EPOCHS", DEFAULT_EPOCHS),
        )
        return replace(config, **overrides)


__all__ = [
    "ConfigError",
    "DEFAULT_EXCLUDE_EMAIL_SUFFIXES",
    "DEFAULT_MAX_RECORDS",
    "DEFAULT_MIN_ATTEMPTS",
    "DEFAULT_MIN_USERS",
    "MODEL_ALIASES",
    "MODEL_CHOICES",
    "MODELS",
    "MODES",
    "WorkerConfig",
]
