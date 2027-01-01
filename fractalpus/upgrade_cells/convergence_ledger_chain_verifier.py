"""Append-only SHA-384 hash-chain & replay-tamper verifier for convergence receipt ledgers.

Pure Python 3.10+ stdlib plus ``fractalpus.upgrade_cells.convergence_receipt_ledger``
(zero ``scripts.*`` imports, zero invented caps).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    GENESIS_PREV_DIGEST_SHA384,
    compute_receipt_entry_digest_sha384,
    load_convergence_ledger,
)

CHAIN_VERIFIER_SCHEMA_VERSION = "convergence_ledger_chain_verifier.v1"
_SHA384_HEX_RE = re.compile(r"^[0-9a-f]{96}$")


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_sha384_hex(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA384_HEX_RE.match(value))


def _compute_root_digest_sha384(digests: Sequence[str], entry_count: int) -> str:
    payload = {"entry_count": entry_count, "digests": list(digests)}
    serialized = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha384(serialized).hexdigest()


def verify_convergence_chain(
    entries: Sequence[Any],
    expected_entry_count: int | None = None,
) -> dict[str, Any]:
    """Verify full append-only SHA-384 chain integrity across *entries*.

    Walks every row from genesis through head and fails closed on:
    - non-sequence or malformed non-dict rows
    - missing or invalid ``chain_epoch`` (strict ``int``, not ``bool``)
    - epoch replay, duplicates, gaps, or out-of-order epochs (must be ``1, 2, 3, ...``)
    - missing or invalid ``prev_digest_sha384`` / ``entry_digest_sha384`` hex strings
    - broken ``prev_digest_sha384`` linkage or missing genesis sentinel on row 0
    - historical receipt tampering (digest mismatch on any row)
    - ``expected_entry_count`` mismatch
    """
    checked_at = datetime.now(timezone.utc).isoformat()
    violations: list[str] = []

    if isinstance(entries, (str, bytes)) or not isinstance(entries, Sequence):
        violations.append("entries must be a sequence of receipt objects")
        return {
            "ok": False,
            "schema_version": CHAIN_VERIFIER_SCHEMA_VERSION,
            "entry_count": 0,
            "genesis_digest_sha384": None,
            "head_digest_sha384": None,
            "root_digest_sha384": _compute_root_digest_sha384([], 0),
            "last_epoch": 0,
            "violations": violations,
            "reasons": list(violations),
            "checked_at": checked_at,
        }

    entry_count = len(entries)
    if expected_entry_count is not None:
        if not _is_strict_int(expected_entry_count) or expected_entry_count < 0:
            violations.append(
                f"invalid expected_entry_count: {expected_entry_count!r}"
            )
        elif entry_count != expected_entry_count:
            violations.append(
                f"entry count mismatch: expected {expected_entry_count}, got {entry_count}"
            )

    expected_prev_digest = GENESIS_PREV_DIGEST_SHA384
    verified_digests: list[str] = []
    last_epoch = 0
    genesis_digest: str | None = None
    head_digest: str | None = None

    for idx, entry in enumerate(entries):
        expected_epoch = idx + 1
        if not isinstance(entry, dict):
            violations.append(f"row {idx}: expected dict entry, got {type(entry).__name__}")
            expected_prev_digest = ""
            continue

        epoch = entry.get("chain_epoch")
        if not _is_strict_int(epoch):
            violations.append(
                f"row {idx}: invalid or missing chain_epoch ({epoch!r}); expected strict int"
            )
        elif epoch != expected_epoch:
            violations.append(
                f"row {idx}: chain_epoch out of order or replayed (expected {expected_epoch}, got {epoch})"
            )
        else:
            last_epoch = epoch

        prev_digest = entry.get("prev_digest_sha384")
        if not _is_valid_sha384_hex(prev_digest):
            violations.append(
                f"row {idx}: invalid or missing prev_digest_sha384"
            )
        elif prev_digest != expected_prev_digest:
            if idx == 0:
                violations.append(
                    f"row 0: missing genesis prev_digest_sha384 sentinel (got {prev_digest})"
                )
            else:
                violations.append(
                    f"row {idx}: broken prev_digest_sha384 linkage "
                    f"(expected {expected_prev_digest}, got {prev_digest})"
                )

        recorded_digest = entry.get("entry_digest_sha384")
        if not _is_valid_sha384_hex(recorded_digest):
            violations.append(
                f"row {idx}: invalid or missing entry_digest_sha384"
            )
            expected_prev_digest = ""
            continue

        computed_digest = compute_receipt_entry_digest_sha384(entry)
        if recorded_digest != computed_digest:
            violations.append(
                f"row {idx}: entry_digest_sha384 mismatch (tampered receipt: "
                f"recorded {recorded_digest}, computed {computed_digest})"
            )

        if idx == 0:
            genesis_digest = recorded_digest
        head_digest = recorded_digest
        verified_digests.append(recorded_digest)
        expected_prev_digest = recorded_digest

    root_digest = _compute_root_digest_sha384(verified_digests, entry_count)
    return {
        "ok": len(violations) == 0,
        "schema_version": CHAIN_VERIFIER_SCHEMA_VERSION,
        "entry_count": entry_count,
        "genesis_digest_sha384": genesis_digest,
        "head_digest_sha384": head_digest,
        "root_digest_sha384": root_digest,
        "last_epoch": last_epoch,
        "violations": violations,
        "reasons": list(violations),
        "checked_at": checked_at,
    }


def verify_convergence_ledger_chain(
    ledger_path: str | Path,
    expected_entry_count: int | None = None,
) -> dict[str, Any]:
    """Load a convergence receipt ledger from *ledger_path* and verify its full SHA-384 chain."""
    loaded = load_convergence_ledger(ledger_path)
    if not loaded["ok"]:
        checked_at = datetime.now(timezone.utc).isoformat()
        err = str(loaded.get("error") or f"invalid convergence ledger: {ledger_path}")
        return {
            "ok": False,
            "schema_version": CHAIN_VERIFIER_SCHEMA_VERSION,
            "entry_count": 0,
            "genesis_digest_sha384": None,
            "head_digest_sha384": None,
            "root_digest_sha384": _compute_root_digest_sha384([], 0),
            "last_epoch": 0,
            "violations": [err],
            "reasons": [err],
            "checked_at": checked_at,
        }

    history = loaded["history"]
    latest = loaded.get("latest")
    result = verify_convergence_chain(history, expected_entry_count=expected_entry_count)

    if history and latest != history[-1]:
        msg = "latest receipt does not match history[-1]"
        result["violations"].append(msg)
        result["reasons"].append(msg)
        result["ok"] = False
    elif not history and latest is not None:
        msg = "latest receipt is present while history is empty"
        result["violations"].append(msg)
        result["reasons"].append(msg)
        result["ok"] = False

    return result


__all__ = [
    "CHAIN_VERIFIER_SCHEMA_VERSION",
    "verify_convergence_chain",
    "verify_convergence_ledger_chain",
]
