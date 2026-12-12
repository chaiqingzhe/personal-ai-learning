"""Config defaults, space overrides, TTL versions and listeners."""

from __future__ import annotations

from uuid import uuid4

import pytest

from app.kernel.config.registry import ConfigRegistry, deep_merge
from app.kernel.config.settings import Settings

REQUIRED_SECTIONS = {
    "stage_tag",
    "scheduler",
    "tutor",
    "aqse",
    "question_types",
    "llm",
    "parse_profile",
    "capacity",
    "parse_routing",
    "budget",
    "pii_policy",
}


def test_defaults_contain_all_project_book_sections() -> None:
    registry = ConfigRegistry()
    defaults = registry.defaults
    assert REQUIRED_SECTIONS <= set(defaults)
    assert defaults["stage_tag"] == "middle"
    assert defaults["scheduler"]["intervals_days"] == [1, 3, 7, 14, 30, 60]
    assert defaults["budget"]["monthly_credits"]["parse"] == 100
    assert defaults["pii_policy"]["allow_external_raw"] is False
    assert set(defaults["parse_routing"]) >= {"k12", "exam_scan", "college"}
    assert set(defaults["stage_profiles"]) >= {"middle", "high", "college"}


def test_default_embedding_batch_respects_gateway_input_limit() -> None:
    """DashScope text-embedding-v3 拒绝超过 10 条 input 的请求（400）。

    默认值必须落在网关上限内，否则真实 embedding 全部失败；批量并发由
    ``llm.embedding.concurrency`` 提供，不靠放大单请求条数。
    """

    embedding = ConfigRegistry().defaults["llm"]["embedding"]
    assert 1 <= embedding["batch_size"] <= 10
    assert embedding["concurrency"] >= 1


def test_space_override_deep_merges_and_does_not_leak() -> None:
    registry = ConfigRegistry()
    space = uuid4()
    other = uuid4()
    base = registry.get(space, "scheduler")

    version = registry.set_override(
        space,
        "scheduler",
        {"interval_scale": 1.0, "intervals_days": [1, 2]},
    )
    assert version >= 2

    overridden = registry.get(space, "scheduler")
    assert overridden["interval_scale"] == 1.0
    assert overridden["intervals_days"] == [1, 2]
    assert overridden["half_life_days"] == base["half_life_days"]

    untouched = registry.get(other, "scheduler")
    assert untouched["interval_scale"] == base["interval_scale"]
    assert untouched["intervals_days"] == base["intervals_days"]

    # Callers must not be able to mutate the registry.
    overridden["interval_scale"] = 999
    assert registry.get(space, "scheduler")["interval_scale"] == 1.0


def test_missing_section_and_default() -> None:
    registry = ConfigRegistry()
    assert registry.get(None, "does_not_exist") == {}
    assert registry.get(None, "does_not_exist", default={"x": 1}) == {"x": 1}


def test_deep_merge_is_recursive() -> None:
    merged = deep_merge(
        {"a": {"b": 1, "c": 2}, "items": [1]},
        {"a": {"b": 3}, "items": [2]},
    )
    assert merged == {"a": {"b": 3, "c": 2}, "items": [2]}


def test_version_ttl_and_listener() -> None:
    now = [100.0]
    source = {"version": 1}
    registry = ConfigRegistry(
        ttl_seconds=1.0,
        clock=lambda: now[0],
        version_source=lambda: source["version"],
    )
    seen: list[int] = []
    registry.register_listener(seen.append)

    assert registry.get_version() == 1
    source["version"] = 2
    now[0] += 0.5
    assert registry.get_version() == 1  # still inside TTL
    assert seen == []

    now[0] += 0.6
    assert registry.get_version() == 2
    assert seen == [2]
    # Same version again must not notify twice.
    now[0] += 2.0
    assert registry.get_version() == 2
    assert seen == [2]


def test_set_override_notifies_listener_immediately() -> None:
    registry = ConfigRegistry()
    seen: list[int] = []
    registry.register_listener(seen.append)
    space = uuid4()
    new_version = registry.set_override(space, "tutor", {"max_hint_level": 4})
    assert seen == [new_version]
    assert registry.get(space, "tutor")["max_hint_level"] == 4
    assert registry.get(None, "tutor")["max_hint_level"] == 2


def test_failed_listener_does_not_break_reads() -> None:
    registry = ConfigRegistry()
    registry.register_listener(lambda _version: 1 / 0)
    registry.set_override(uuid4(), "tutor", {"max_hint_level": 4})
    assert registry.get_version() >= 2


def test_zero_argument_listener_is_supported() -> None:
    registry = ConfigRegistry()
    calls: list[int] = []
    registry.register_listener(lambda: calls.append(1))
    registry.set_override(uuid4(), "tutor", {"max_hint_level": 4})
    assert calls == [1]


def test_dict_override_deep_merges_and_bumps_version() -> None:
    registry = ConfigRegistry()
    space = uuid4()
    version_1 = registry.set_override(space, "scheduler", {"interval_scale": 2.0})
    version_2 = registry.set_override(space, "scheduler", {"half_life_days": 30})
    assert version_2 == version_1 + 1

    section = registry.get(space, "scheduler")
    assert section["interval_scale"] == 2.0  # 先前覆盖保留
    assert section["half_life_days"] == 30  # 新覆盖合并
    assert section["intervals_days"] == [1, 3, 7, 14, 30, 60]  # 默认值仍在


def test_scalar_and_list_overrides_replace_defaults() -> None:
    registry = ConfigRegistry()
    space = uuid4()
    other = uuid4()

    assert registry.get(space, "stage_tag") == "middle"
    version_1 = registry.set_override(space, "stage_tag", "college")
    assert registry.get(space, "stage_tag") == "college"

    version_2 = registry.set_override(space, "question_types", ["choice"])
    assert registry.get(space, "question_types") == ["choice"]
    assert version_2 == version_1 + 1

    # 非 dict 覆盖是替换而不是合并。
    registry.set_override(space, "question_types", ["choice", "fill"])
    assert registry.get(space, "question_types") == ["choice", "fill"]
    registry.set_override(space, "stage_tag", "vocational")
    assert registry.get(space, "stage_tag") == "vocational"

    # 跨 space 与默认 space 仍然隔离。
    assert registry.get(other, "stage_tag") == "middle"
    assert registry.get(None, "stage_tag") == "middle"
    assert registry.get(other, "question_types") == ["choice", "fill", "simple_calc"]
    assert registry.get(space, "parse_profile") == "textbook"


def test_scalar_and_list_overrides_notify_listeners() -> None:
    registry = ConfigRegistry()
    space = uuid4()
    seen: list[int] = []
    registry.register_listener(seen.append)

    version_1 = registry.set_override(space, "question_types", ["choice"])
    version_2 = registry.set_override(space, "stage_tag", "college")
    assert seen == [version_1, version_2]


def test_falsy_non_dict_overrides_are_applied() -> None:
    registry = ConfigRegistry()
    space = uuid4()

    registry.set_override(space, "question_types", [])
    assert registry.get(space, "question_types") == []
    registry.set_override(space, "stage_tag", "")
    assert registry.get(space, "stage_tag") == ""


def test_dict_override_on_scalar_section_replaces_default() -> None:
    registry = ConfigRegistry()
    space = uuid4()

    registry.set_override(space, "stage_tag", {"stage_tag": "college"})
    assert registry.get(space, "stage_tag") == {"stage_tag": "college"}


def test_get_returns_deep_copy_for_list_sections() -> None:
    registry = ConfigRegistry()
    space = uuid4()
    registry.set_override(space, "question_types", ["choice"])

    overridden = registry.get(space, "question_types")
    overridden.append("fill")
    assert registry.get(space, "question_types") == ["choice"]

    defaults = registry.get(None, "question_types")
    defaults.append("proof")
    assert registry.get(None, "question_types") == ["choice", "fill", "simple_calc"]


def test_replace_override_accepts_non_dict_and_does_not_merge() -> None:
    registry = ConfigRegistry()
    space = uuid4()

    registry.set_override(space, "question_types", ["choice", "fill"])
    registry.replace_override(space, "question_types", ["proof"])
    assert registry.get(space, "question_types") == ["proof"]

    registry.set_override(space, "scheduler", {"interval_scale": 2.0})
    registry.replace_override(space, "scheduler", {"max_interval_days": 30})
    section = registry.get(space, "scheduler")
    assert section["max_interval_days"] == 30
    assert section["interval_scale"] == 0.8  # 先前覆盖被整体替换，回到默认值


# prod 的 JWT 密钥校验（S1）要求强密钥；这里提供一个满足要求的测试专用值，
# 让下面几个用例聚焦各自的 CORS 断言，而不是被密钥校验抢先挡住。
_PROD_JWT_SECRET = "test-only-prod-jwt-secret-0123456789abcdef"


def test_prod_rejects_wildcard_cors_origin() -> None:
    """fail-closed：生产环境把通配 CORS 当成启动错误，而不是静默放宽。"""

    with pytest.raises(ValueError, match="CORS 通配"):
        Settings(env="prod", jwt_secret=_PROD_JWT_SECRET, cors_origins=["*"])


def test_prod_rejects_wildcard_cors_origin_even_mixed_with_real_origins() -> None:
    with pytest.raises(ValueError, match="CORS 通配"):
        Settings(
            env="prod",
            jwt_secret=_PROD_JWT_SECRET,
            cors_origins=["https://app.example.com", "*"],
        )


def test_prod_accepts_explicit_cors_origins_and_empty_list() -> None:
    explicit = Settings(
        env="prod",
        jwt_secret=_PROD_JWT_SECRET,
        cors_origins=["https://app.example.com"],
    )
    assert explicit.cors_origins == ["https://app.example.com"]
    # 同源部署：留空即不启用 CORS。
    assert (
        Settings(env="prod", jwt_secret=_PROD_JWT_SECRET, cors_origins=[]).cors_origins
        == []
    )


def test_non_prod_still_allows_wildcard_cors_origin() -> None:
    """只有 prod 才 fail closed；dev/test 保留宽松配置，便于本地联调。"""

    assert Settings(env="dev", cors_origins=["*"]).cors_origins == ["*"]
    assert Settings(env="test", cors_origins=["*"]).cors_origins == ["*"]


def test_stage_profiles_cover_vocational_and_adult() -> None:
    profiles = ConfigRegistry().defaults["stage_profiles"]
    assert {"middle", "high", "college", "vocational", "adult"} <= set(profiles)

    note = "占位：待产品确认，沿用 nearest stage"
    for alias, source in (("vocational", "middle"), ("adult", "college")):
        profile = profiles[alias]
        assert profile["_note"] == note
        assert {k: v for k, v in profile.items() if k != "_note"} == profiles[source]


# ---------------------------------------------------------------------------
# S1：生产环境拒绝弱 JWT 密钥（fail closed，启动即失败）
# ---------------------------------------------------------------------------


def test_prod_rejects_default_dev_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """prod 沿用开发默认 ``dev-insecure-*`` 密钥时必须启动失败。

    CI 会注入 ``APP_JWT_SECRET``（≠ 开发默认值），所以先把该环境变量摘掉，
    否则这里测到的是 CI 的强密钥，prod 自然不报错（2026-12-12 CI 红）。
    """

    monkeypatch.delenv("APP_JWT_SECRET", raising=False)
    with pytest.raises(ValueError, match="APP_JWT_SECRET"):
        Settings(env="prod", _env_file=None)


def test_prod_rejects_dev_insecure_prefixed_secret() -> None:
    with pytest.raises(ValueError, match="APP_JWT_SECRET"):
        Settings(env="prod", _env_file=None, jwt_secret="dev-insecure-anything-here")


def test_prod_rejects_short_jwt_secret() -> None:
    """长度不足 32 的密钥（哪怕不是开发默认值）同样拒绝。"""

    with pytest.raises(ValueError, match="至少需要 32"):
        Settings(env="prod", _env_file=None, jwt_secret="a" * 31)


def test_prod_accepts_strong_jwt_secret() -> None:
    strong = "s" * 32
    settings = Settings(env="prod", _env_file=None, jwt_secret=strong)
    assert settings.jwt_secret == strong
    assert settings.env == "prod"


def test_dev_and_test_keep_weak_default_jwt_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """dev/test 必须保持 fresh checkout 可运行：不因弱密钥被拦。

    同样先摘掉 ``APP_JWT_SECRET``：CI 注入的强密钥会让默认值断言失败。
    """

    monkeypatch.delenv("APP_JWT_SECRET", raising=False)
    for env in ("dev", "test"):
        settings = Settings(env=env, _env_file=None)
        assert settings.jwt_secret == "dev-insecure-secret-change-me", env