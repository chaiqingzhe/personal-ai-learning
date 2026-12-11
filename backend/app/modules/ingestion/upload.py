"""Upload policy for binary sources (P0-11).

Two limits are structural, not documentation promises:

* **Size ceiling** — ``parse_upload.max_bytes`` (default 20 MB). The check runs
  before the object is written, so an oversized upload costs one HTTP body and
  nothing else. Rejection is a typed ``413 content_too_large``.
* **Mime whitelist** — only the binary formats the parse chain actually
  understands (PDF / DOCX / PNG / JPEG) may be uploaded with inline bytes. A
  declared ``mime`` that is neither a text source nor whitelisted is rejected
  with ``422 unsupported_mime`` *before* any storage write. DOCX is parsed by
  the local ``local_document`` channel (``pypdf`` / ``python-docx``), so it
  belongs here; the ``.docm`` macro variant is **not** whitelisted on purpose
  (no macro execution, and no parser writes it).

Text sources stay allowed (the local ``text_passthrough`` channel reads them);
the whitelist only guards binary payloads. ``storage_uri``-only documents are
not size-checked here because the bytes never pass through this process.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from app.adapters.parse import is_text_source
from app.kernel.errors import ValidationFailed
from app.modules.ingestion.options import merged_section
from app.modules.ingestion.state import PayloadTooLarge

#: 20 MB — one scanned exam sheet or a short textbook PDF, not a video.
DEFAULT_MAX_UPLOAD_BYTES = 20 * 1024 * 1024

#: Office Open XML document (no macro variant: ``.docm`` is deliberately absent).
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"

DEFAULT_PARSE_UPLOAD: dict[str, Any] = {
    "max_bytes": DEFAULT_MAX_UPLOAD_BYTES,
    "mime_whitelist": [DOCX_MIME, "application/pdf", "image/png", "image/jpeg"],
}

BINARY_MIME_WHITELIST: tuple[str, ...] = (
    DOCX_MIME,
    "application/pdf",
    "image/png",
    "image/jpeg",
)


def upload_policy(config: Any, space_id: UUID | str | None) -> dict[str, Any]:
    """Effective ``parse_upload`` section with a validated whitelist."""

    section = merged_section(config, space_id, "parse_upload", DEFAULT_PARSE_UPLOAD)
    raw_whitelist = section.get("mime_whitelist")
    if not isinstance(raw_whitelist, (list, tuple)) or not raw_whitelist:
        section["mime_whitelist"] = list(BINARY_MIME_WHITELIST)
    else:
        section["mime_whitelist"] = [
            normalize_mime(item) for item in raw_whitelist if str(item or "").strip()
        ]
    try:
        section["max_bytes"] = max(1, int(section.get("max_bytes")))
    except (TypeError, ValueError):
        section["max_bytes"] = DEFAULT_MAX_UPLOAD_BYTES
    return section


def normalize_mime(mime: str | None) -> str:
    value = str(mime or "").strip().lower()
    return value.split(";", 1)[0].strip() or "application/octet-stream"


def is_binary_upload(mime: str, name: str) -> bool:
    """True when inline bytes must pass the binary whitelist."""

    return not is_text_source(mime, name)


def assert_upload_allowed(
    config: Any,
    space_id: UUID | str | None,
    *,
    mime: str,
    name: str,
    size_bytes: int,
) -> dict[str, Any]:
    """Raise the typed HTTP error for an oversized or unsupported upload."""

    policy = upload_policy(config, space_id)
    limit = int(policy["max_bytes"])
    if int(size_bytes) > limit:
        raise PayloadTooLarge(
            "content_too_large",
            (
                f"上传体积 {int(size_bytes)} 字节超过上限 {limit} 字节"
                f"（{limit / (1024 * 1024):.1f} MB）：请按章拆分后分次上传，"
                "或改用人工录入/文本来源"
            ),
            details={
                "max_bytes": limit,
                "size_bytes": int(size_bytes),
                "hint": "PDF 超限请按章拆分，或人工录入/改用 text 来源",
            },
        )
    if is_binary_upload(mime, name):
        normalized = normalize_mime(mime)
        whitelist = list(policy.get("mime_whitelist") or BINARY_MIME_WHITELIST)
        if normalized not in whitelist:
            raise ValidationFailed(
                "unsupported_mime",
                f"不支持的二进制类型 {normalized!r}：只接受 {', '.join(whitelist)}",
                details={
                    "mime": normalized,
                    "allowed": whitelist,
                    "hint": "文本来源请使用 text/* 或 storage_uri",
                },
            )
    return policy


__all__ = [
    "BINARY_MIME_WHITELIST",
    "DEFAULT_MAX_UPLOAD_BYTES",
    "DEFAULT_PARSE_UPLOAD",
    "assert_upload_allowed",
    "is_binary_upload",
    "normalize_mime",
    "upload_policy",
]