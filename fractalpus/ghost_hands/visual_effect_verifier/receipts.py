# cli-only-intentional: reason=Migrated during W1-2 Ghost Hands package consolidation; unified in Wave 2 expiry=2027-06-30
"""Structured receipts and JSONL writer for visual effect verification."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

__all__ = [
    "VisualEffectReceipt",
    "append_visual_effect_receipt",
    "recommend_next_action",
]

_DATA_IMAGE_URI_PREFIX = "data:image/"


def _check_no_raw_image_data(value: Any, *, field_path: str = "receipt") -> None:
    """Recursively reject raw image bytes or base64 image data URIs."""
    if isinstance(value, (bytes, bytearray, memoryview)):
        raise ValueError(  # noqa: TRY004 - callers expect ValueError for invalid receipt payloads
            f"Raw binary data is not allowed in visual effect receipts ({field_path})."
        )
    if isinstance(value, str):
        if _DATA_IMAGE_URI_PREFIX in value.lower():
            raise ValueError(
                f"Raw image data URI is not allowed in visual effect receipts ({field_path})."
            )
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            _check_no_raw_image_data(key, field_path=f"{field_path}.<key>")
            _check_no_raw_image_data(item, field_path=f"{field_path}.{key}")
        return
    if isinstance(value, Sequence) and not isinstance(value, str):
        for index, item in enumerate(value):
            _check_no_raw_image_data(item, field_path=f"{field_path}[{index}]")


@dataclass(frozen=True, kw_only=True)
class VisualEffectReceipt:
    """Compact, privacy-safe receipt describing a single visual effect verification."""

    schema_version: str = "1.0"
    timestamp_utc: str
    before_hash: str
    after_hash: str
    before_phash: str | None
    after_phash: str | None
    changed_ratio: float
    roi_delta: dict[str, Any]
    expected_effect: str
    effect_verified: bool
    action: str
    reason: str
    jev_receipt_id: str | None
    hosted_api_called: bool
    model: str | None
    confidence: float | None
    latency_ms: float
    retry_count: int
    max_retries: int
    error: str | None

    def to_dict(self) -> dict[str, Any]:
        """Return a plain dictionary representation of this receipt."""
        return asdict(self)

    def to_json(self) -> str:
        """Return compact, deterministic JSON for this receipt."""
        return json.dumps(self.to_dict(), sort_keys=True, ensure_ascii=False)


def recommend_next_action(
    *,
    effect_verified: bool,
    retry_count: int,
    max_retries: int,
    hard_failure: bool = False,
) -> str:
    """Recommend the next control-loop action after visual effect verification."""
    if effect_verified:
        return "confirmed"
    if hard_failure or retry_count >= max_retries:
        return "escalate"
    return "retry_reground"


def append_visual_effect_receipt(
    receipt: VisualEffectReceipt,
    path: Path | str,
) -> Path:
    """Append a privacy-checked JSONL receipt line to ``path`` and return ``Path(path)``."""
    payload = receipt.to_dict()
    _check_no_raw_image_data(payload)

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n"
    with target.open("a", encoding="utf-8") as handle:
        handle.write(line)
    return target
