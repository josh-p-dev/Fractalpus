"""Public package proxy for `<plugin_root>/scripts/jev_receipts.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
import re
from typing import Any

from ._paths import load_plugin_script
from .jev_receipt_lock import DEFAULT_LOCK_TIMEOUT_S
from .budget.ledger import (
    HOSTED_JEV_PRICING_BASIS,
    TYPESAFE_STD_2027_INPUT_USD_PER_1M,
    TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    estimate_hosted_jev_cost_usd,
)

_mod = load_plugin_script("jev_receipts")


_EXTRA_FORBIDDEN_RAW_KEYS: frozenset[str] = frozenset(
    {
        "cookie",
        "cookies",
        "set-cookie",
        "set_cookie",
        "raw_headers",
        "authorization_header",
        "auth_token",
        "access_token",
        "refresh_token",
        "id_token",
        "jwt",
        "bearer",
        "raw_screenshot",
        "screenshot",
        "screenshot_bytes",
        "screenshot_base64",
        "image_bytes",
        "image_base64",
        "raw_image",
        "raw_bytes",
        "png_bytes",
        "jpeg_bytes",
        "pixel_bytes",
    }
)

_mod.FORBIDDEN_RAW_KEYS = frozenset(_mod.FORBIDDEN_RAW_KEYS | _EXTRA_FORBIDDEN_RAW_KEYS)

_DATA_IMAGE_URI_RE = re.compile(r"(?i)data:image/[a-z0-9.+-]+;base64,")
_RAW_IMAGE_B64_MAGIC_PREFIXES = ("iVBORw0KGgo", "/9j/", "R0lGODlh", "R0lGODdh")
_AUTH_HEADER_RE = re.compile(r"(?i)\bauthorization\s*:\s*bearer\b")
_BEARER_TOKEN_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{8,}")
_COOKIE_HEADER_RE = re.compile(r"(?i)\b(?:set-cookie|cookie)\s*:")
_JWT_TRIPLE_RE = re.compile(
    r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
)
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class ReceiptPrivacyError(ValueError):
    """Raised when a receipt violates strict privacy/egress redaction rules."""


def _validate_privacy_node(value: Any, path: str, forbidden: frozenset[str]) -> None:
    if isinstance(value, (bytes, bytearray)):
        raise ReceiptPrivacyError(
            f"Raw binary value forbidden in receipt at {path}"
        )
    if isinstance(value, str):
        if _DATA_IMAGE_URI_RE.search(value):
            raise ReceiptPrivacyError(
                f"Data URI image base64 forbidden in receipt at {path}"
            )
        stripped = value.strip()
        if len(stripped) >= 24 and stripped.startswith(_RAW_IMAGE_B64_MAGIC_PREFIXES):
            raise ReceiptPrivacyError(
                f"Raw image base64 payload forbidden in receipt at {path}"
            )
        if _AUTH_HEADER_RE.search(value) or _BEARER_TOKEN_RE.search(value):
            raise ReceiptPrivacyError(
                f"Bearer/Authorization token forbidden in receipt at {path}"
            )
        if _COOKIE_HEADER_RE.search(value):
            raise ReceiptPrivacyError(
                f"Cookie/Set-Cookie header forbidden in receipt at {path}"
            )
        if _JWT_TRIPLE_RE.search(value):
            raise ReceiptPrivacyError(
                f"JWT token forbidden in receipt at {path}"
            )
        return
    if isinstance(value, Mapping):
        for k, v in value.items():
            key_str = str(k)
            key_lower = key_str.lower()
            child_path = f"{path}.{key_str}"
            if key_lower in forbidden:
                raise ReceiptPrivacyError(
                    f"Forbidden raw key {key_str!r} in receipt at {child_path}"
                )
            if key_lower == "image_digests" and v is not None:
                if not isinstance(v, Sequence) or isinstance(v, (str, bytes, bytearray)):
                    raise ReceiptPrivacyError(
                        f"image_digests must be a sequence at {child_path}"
                    )
                for idx, item in enumerate(v):
                    item_path = f"{child_path}[{idx}]"
                    if not isinstance(item, Mapping):
                        raise ReceiptPrivacyError(
                            f"image_digests item must be a mapping at {item_path}"
                        )
                    digest_val = item.get("sha256")
                    if digest_val is None:
                        digest_val = item.get("image_sha256")
                    if not isinstance(digest_val, str) or not _SHA256_HEX_RE.match(digest_val):
                        raise ReceiptPrivacyError(
                            f"image_digests item missing valid 64-hex sha256 at {item_path}"
                        )
                    _validate_privacy_node(item, item_path, forbidden)
                continue
            _validate_privacy_node(v, child_path, forbidden)
        return
    if isinstance(value, (list, tuple, set, frozenset)):
        for idx, item in enumerate(value):
            _validate_privacy_node(item, f"{path}[{idx}]", forbidden)


def validate_receipt_privacy(receipt: Mapping[str, Any]) -> None:
    """Validate that *receipt* contains no forbidden raw keys, bytes, or secrets."""
    if not isinstance(receipt, Mapping):
        raise ReceiptPrivacyError(
            f"Receipt must be a mapping, got {type(receipt).__name__}"
        )
    forbidden = frozenset(k.lower() for k in _mod.FORBIDDEN_RAW_KEYS)
    _validate_privacy_node(receipt, "$", forbidden)


_EXTRA_CANONICAL_FIELDS: tuple[str, ...] = (
    "native_tokens",
    "normalized_tokens",
)
_mod.CANONICAL_FIELDS = tuple(
    dict.fromkeys((*_mod.CANONICAL_FIELDS, *_EXTRA_CANONICAL_FIELDS))
)
for _field in _EXTRA_CANONICAL_FIELDS:
    _mod._FIELD_DEFAULTS.setdefault(_field, None)

DEFAULT_RECEIPT_LEDGER_PATH = _mod.DEFAULT_RECEIPT_LEDGER_PATH
SCHEMA_VERSION = _mod.SCHEMA_VERSION
GENESIS_PREV_SHA256 = _mod.GENESIS_PREV_SHA256
DEFAULT_MAX_LEDGER_BYTES = _mod.DEFAULT_MAX_LEDGER_BYTES
CANONICAL_FIELDS = _mod.CANONICAL_FIELDS
FORBIDDEN_RAW_KEYS = _mod.FORBIDDEN_RAW_KEYS
canonical_json = _mod.canonical_json
canonical_sha256 = _mod.canonical_sha256
generate_uuidv7 = _mod.generate_uuidv7
compute_image_digest = _mod.compute_image_digest
redact_error_summary = _mod.redact_error_summary

_raw_append_receipt = getattr(_mod, "_orig_append_receipt", _mod.append_receipt)


def _valid_non_negative_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _enrich_receipt_tokens(receipt: Mapping[str, Any]) -> dict[str, Any]:
    enriched = dict(receipt)
    input_tokens = _valid_non_negative_int(receipt.get("input_tokens"))
    output_tokens = _valid_non_negative_int(receipt.get("output_tokens"))
    cache_hit = bool(receipt.get("cache_hit"))
    raw_cached = _valid_non_negative_int(receipt.get("cached_tokens"))
    if raw_cached is not None:
        cached_tokens = raw_cached
    elif cache_hit and isinstance(input_tokens, int):
        cached_tokens = input_tokens
    else:
        cached_tokens = 0

    if isinstance(input_tokens, int) and input_tokens > 0:
        cached_share = round(min(cached_tokens, input_tokens) / input_tokens, 6)
    else:
        cached_share = 1.0 if cache_hit else 0.0

    native_defaults: dict[str, Any] = {
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_tokens": cached_tokens,
        "cached_share": cached_share,
    }
    existing_native = receipt.get("native_tokens")
    if isinstance(existing_native, Mapping):
        native_merged = dict(native_defaults)
        native_merged.update(existing_native)
        native_merged.setdefault("cached_share", cached_share)
        enriched["native_tokens"] = native_merged
    else:
        enriched["native_tokens"] = native_defaults

    if isinstance(input_tokens, int):
        billable_input_tokens: int | None = max(
            0, input_tokens - min(cached_tokens, input_tokens)
        )
    else:
        billable_input_tokens = None

    total_tokens = (
        billable_input_tokens + (output_tokens or 0)
        if billable_input_tokens is not None
        else output_tokens
    )
    normalized_defaults: dict[str, Any] = {
        "billable_input_tokens": billable_input_tokens,
        "output_tokens": output_tokens,
        "total_tokens": total_tokens,
        "pricing_basis": HOSTED_JEV_PRICING_BASIS,
        "input_usd_per_1m": TYPESAFE_STD_2027_INPUT_USD_PER_1M,
        "output_usd_per_1m": TYPESAFE_STD_2027_OUTPUT_USD_PER_1M,
    }
    existing_normalized = receipt.get("normalized_tokens")
    if isinstance(existing_normalized, Mapping):
        normalized_merged = dict(normalized_defaults)
        normalized_merged.update(existing_normalized)
        enriched["normalized_tokens"] = normalized_merged
    else:
        enriched["normalized_tokens"] = normalized_defaults

    return enriched


def _hardened_append_receipt(
    receipt: Mapping[str, Any],
    path: Path | str | None = None,
    max_bytes: int = DEFAULT_MAX_LEDGER_BYTES,
    *,
    lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
    strict_privacy: bool = True,
) -> dict[str, Any]:
    enriched = _enrich_receipt_tokens(receipt)
    if strict_privacy:
        validate_receipt_privacy(enriched)
    if path is None:
        return _raw_append_receipt(
            enriched,
            max_bytes=max_bytes,
            lock_timeout_s=lock_timeout_s,
        )
    return _raw_append_receipt(
        enriched,
        path=path,
        max_bytes=max_bytes,
        lock_timeout_s=lock_timeout_s,
    )


_mod._orig_append_receipt = _raw_append_receipt
_mod.append_receipt = _hardened_append_receipt
append_receipt = _mod.append_receipt
verify_receipt_chain = _mod.verify_receipt_chain
find_receipt_by_call_id = _mod.find_receipt_by_call_id
find_receipts_by_parent = _mod.find_receipts_by_parent
main = _mod.main

__all__ = [
    "DEFAULT_RECEIPT_LEDGER_PATH",
    "SCHEMA_VERSION",
    "GENESIS_PREV_SHA256",
    "DEFAULT_MAX_LEDGER_BYTES",
    "CANONICAL_FIELDS",
    "FORBIDDEN_RAW_KEYS",
    "canonical_json",
    "canonical_sha256",
    "generate_uuidv7",
    "compute_image_digest",
    "redact_error_summary",
    "append_receipt",
    "verify_receipt_chain",
    "find_receipt_by_call_id",
    "find_receipts_by_parent",
    "main",
]


def __getattr__(name: str):
    try:
        return getattr(_mod, name)
    except AttributeError as exc:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        ) from exc


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(dir(_mod)))


if __name__ == "__main__":
    raise SystemExit(_mod.main())
