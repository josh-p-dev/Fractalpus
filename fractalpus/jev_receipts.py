"""Public package proxy for `<plugin_root>/scripts/jev_receipts.py`."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal
from pathlib import Path
import re
from typing import Any

from ._paths import load_plugin_script

_mod = load_plugin_script("jev_receipts")

TYPESAFE_STD_2027_INPUT_USD_PER_1M: float = 0.042
TYPESAFE_STD_2027_OUTPUT_USD_PER_1M: float = 0.0
HOSTED_JEV_PRICING_BASIS: str = "typesafe_std_2027_0.042_per_1M_in_0_out"


def estimate_hosted_jev_cost_usd(
    input_tokens: int | None,
    output_tokens: int | None = 0,
    *,
    cache_hit: bool = False,
) -> float | None:
    """Estimate hosted Jev API cost under TypeSafe Std 2027 pricing."""
    if cache_hit:
        return 0.0
    if input_tokens is None and output_tokens is None:
        return None
    in_tok = 0 if input_tokens is None else input_tokens
    out_tok = 0 if output_tokens is None else output_tokens
    if isinstance(in_tok, bool) or isinstance(out_tok, bool):
        raise ValueError("Token counts must be integers, not bool")
    if in_tok < 0 or out_tok < 0:
        raise ValueError("Token counts must be non-negative")
    cost = (
        Decimal(in_tok) * Decimal("0.042") / Decimal("1000000")
        + Decimal(out_tok) * Decimal("0") / Decimal("1000000")
    )
    return round(float(cost), 10)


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


def _hardened_append_receipt(
    receipt: Mapping[str, Any],
    path: Path | str | None = None,
    max_bytes: int = DEFAULT_MAX_LEDGER_BYTES,
    *,
    lock_timeout_s: float = 2.0,
    strict_privacy: bool = True,
) -> dict[str, Any]:
    if strict_privacy:
        validate_receipt_privacy(receipt)
    if path is None:
        return _raw_append_receipt(
            receipt,
            max_bytes=max_bytes,
            lock_timeout_s=lock_timeout_s,
        )
    return _raw_append_receipt(
        receipt,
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
