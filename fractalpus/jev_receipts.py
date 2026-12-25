"""Public package proxy for `<plugin_root>/scripts/jev_receipts.py`."""

from __future__ import annotations

from ._paths import load_plugin_script

_mod = load_plugin_script("jev_receipts")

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

for _name in __all__:
    globals()[_name] = getattr(_mod, _name)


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
