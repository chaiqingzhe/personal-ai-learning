"""Configuration sections read by ingestion, with documented fallback defaults.

Everything the module branches on lives here or in ``config_registry``:
routing tables, provider enable flags, budget, polling policy, chunking and RRF
weights. No stage/provider string literal appears in business logic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

DEFAULT_POLLING: dict[str, Any] = {
    "max_attempts": 5,
    "backoff_seconds": [5, 10, 20, 40, 60],
    "max_total_seconds": 1800,
    "max_task_age_hours": 24,
    "worker_batch_size": 50,
}

DEFAULT_CHUNKING: dict[str, Any] = {
    "max_chars": 800,
    "overlap_chars": 80,
    "latex_chunk_type": "latex_heavy",
}

DEFAULT_RETRIEVAL: dict[str, Any] = {
    "rrf_k": 60,
    "route_weights": {"keyword": 1.0, "vector": 1.0, "metadata": 0.5},
    "keyword_limit": 50,
    "vector_limit": 50,
    "metadata_limit": 50,
    "prompt_version": "v1",
    "cache_size": 128,
    "vector_enabled": True,
    "vector_portable_max_chunks": 5000,
    "vector_portable_skip_over_cap": True,
    "min_query_chars": 1,
}

DEFAULT_BUDGET: dict[str, Any] = {
    "monthly_credits": {"parse": 100.0},
    "on_exceed": "degrade_to_free_tier",
    "warn_at": 0.8,
    "per_doc_max_credits": 2.0,
}

DEFAULT_PII_POLICY: dict[str, Any] = {
    "allow_external_raw": False,
    "scrub_required": True,
    # 二进制（扫描件/照片）在本地无法脱敏：默认拒绝外发，只有运维显式放行
    # 才允许把原始字节交给外部解析通道。
    "allow_unscrubbed_binary": False,
}

DEFAULT_PARSE_PREFLIGHT: dict[str, Any] = {
    "estimate_when_unknown": 0.0,
    "free_tier_flag": "free_tier",
}

#: Local-first parsing policy (requirement: parse on the machine, escalate only
#: when local quality is insufficient). Mime types are listed as data so a new
#: locally supported format is a config change, not a code branch.
DEFAULT_PARSE_POLICY: dict[str, Any] = {
    "local_first": True,
    "escalate_to_cloud": True,
    "local_mimes": [
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ],
    "local_channels": ["local_document"],
}


class ConfigReader(Protocol):
    def get(
        self,
        space_id: UUID | str | None,
        section: str,
        default: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...


def merged_section(
    config: ConfigReader,
    space_id: UUID | str | None,
    name: str,
    defaults: dict[str, Any],
) -> dict[str, Any]:
    """Return the configured section merged over ``defaults`` (one level deep).

    ``ConfigRegistry.get`` only applies space overrides for sections that exist
    in ``defaults.json``. Ingestion's optional sections (``parse_polling``,
    ``chunking``, ``retrieval``) intentionally live outside that file, so when
    the adapter supports ``snapshot()`` we read the fully merged snapshot first;
    otherwise we fall back to ``get``.
    """

    value: Any = None
    snapshot = getattr(config, "snapshot", None)
    if callable(snapshot):
        try:
            merged = snapshot(space_id)
            candidate = merged.get(name) if isinstance(merged, dict) else None
            if isinstance(candidate, dict):
                value = candidate
        except Exception:  # noqa: BLE001 - adapters may not implement snapshot
            value = None
    if value is None:
        value = config.get(space_id, name, defaults)
    if not isinstance(value, dict):
        return dict(defaults)
    merged = dict(defaults)
    for key, item in value.items():
        if isinstance(item, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **item}
        else:
            merged[key] = item
    return merged


def polling_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    policy = merged_section(config, space_id, "parse_polling", DEFAULT_POLLING)
    backoff = policy.get("backoff_seconds")
    if not isinstance(backoff, (list, tuple)) or not backoff:
        policy["backoff_seconds"] = list(DEFAULT_POLLING["backoff_seconds"])
    return policy


def chunking_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    return merged_section(config, space_id, "chunking", DEFAULT_CHUNKING)


def retrieval_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    return merged_section(config, space_id, "retrieval", DEFAULT_RETRIEVAL)


def budget_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    return merged_section(config, space_id, "budget", DEFAULT_BUDGET)


def parse_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    """Local-first parsing switches (``parse_policy`` section)."""

    policy = merged_section(config, space_id, "parse_policy", DEFAULT_PARSE_POLICY)
    policy["local_first"] = bool(policy.get("local_first", True))
    policy["escalate_to_cloud"] = bool(policy.get("escalate_to_cloud", True))
    mimes = policy.get("local_mimes")
    policy["local_mimes"] = (
        [str(item).lower() for item in mimes] if isinstance(mimes, (list, tuple)) else []
    )
    channels = policy.get("local_channels")
    policy["local_channels"] = (
        [str(item) for item in channels] if isinstance(channels, (list, tuple)) else []
    )
    return policy


def pii_policy(config: ConfigReader, space_id: UUID | str | None) -> dict[str, Any]:
    policy = merged_section(config, space_id, "pii_policy", DEFAULT_PII_POLICY)
    policy["allow_external_raw"] = bool(policy.get("allow_external_raw", False))
    policy["scrub_required"] = bool(policy.get("scrub_required", True))
    policy["allow_unscrubbed_binary"] = bool(
        policy.get("allow_unscrubbed_binary", False)
    )
    return policy


def stage_tag(config: ConfigReader, space_id: UUID | str | None) -> str | None:
    value = config.get(space_id, "stage_tag", {})
    return value if isinstance(value, str) and value else None


def parse_profile(config: ConfigReader, space_id: UUID | str | None) -> str | None:
    """Resolve the profile for the current stage from configuration.

    Precedence: ``stage_profiles[stage_tag].parse_profile`` then the top-level
    ``parse_profile``. Both are data; no stage literal is referenced.
    """

    stage = stage_tag(config, space_id)
    profiles = config.get(space_id, "stage_profiles", {})
    if stage and isinstance(profiles, dict):
        entry = profiles.get(stage)
        if isinstance(entry, dict) and isinstance(entry.get("parse_profile"), str):
            return entry["parse_profile"]
    value = config.get(space_id, "parse_profile", {})
    return value if isinstance(value, str) and value else None


def backoff_for_attempt(attempt: int, policy: dict[str, Any]) -> float:
    """Exponential-ish backoff from the configured list, capped at the last value."""

    sequence = policy.get("backoff_seconds") or DEFAULT_POLLING["backoff_seconds"]
    index = max(0, min(attempt - 1, len(sequence) - 1))
    try:
        return max(0.0, float(sequence[index]))
    except (TypeError, ValueError):
        return float(DEFAULT_POLLING["backoff_seconds"][-1])


def now_utc() -> datetime:
    return datetime.now(UTC)


def as_utc(value: datetime | None) -> datetime | None:
    """Normalize SQLite's naive datetimes to aware UTC values."""

    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def month_start(moment: datetime) -> datetime:
    normalized = as_utc(moment) or now_utc()
    return normalized.replace(day=1, hour=0, minute=0, second=0, microsecond=0)