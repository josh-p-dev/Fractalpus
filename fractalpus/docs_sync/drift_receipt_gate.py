"""Fail-closed docs-vs-code drift receipt gate.

Verifies that a living-docs pipeline receipt is complete, internally consistent,
free of secret or machine-local host-path leaks, aligned with an expected origin
commit SHA (when supplied), and aligned with the live CLI/API surface (when
supplied).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from typing import Any

SCHEMA_VERSION = "drift_receipt_gate.v1"

REQUIRED_FIELDS: tuple[str, ...] = (
    "status",
    "exit_code",
    "mismatches",
    "mismatched_keys",
    "facts_sha256",
    "docs_checked",
    "smartscript_sha256",
)

_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")

_LEAK_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("secret_sk_token", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}")),
    ("secret_ghp_token", re.compile(r"\bghp_[A-Za-z0-9]{20,}")),
    ("secret_aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("secret_bearer_token", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{16,}")),
    (
        "local_windows_user_path",
        re.compile(r"(?i)[A-Za-z]:(?:\\\\|/)Users(?:\\\\|/)[A-Za-z0-9._-]+"),
    ),
    (
        "local_posix_home_path",
        re.compile(r"/(?:Users|home)/[A-Za-z0-9._-]+/"),
    ),
)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _receipt_sha256(receipt: Any) -> str:
    return hashlib.sha256(_canonical_json(receipt).encode("utf-8")).hexdigest()


def _is_non_bool_int_zero(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value == 0


def _detect_leaks(serialized_receipt: str) -> list[str]:
    hits: list[str] = []
    for label, pattern in _LEAK_PATTERNS:
        if pattern.search(serialized_receipt):
            hits.append(f"receipt_hygiene_leak:{label}")
    return hits


def _normalize_surface(items: Iterable[str]) -> set[str]:
    return {str(item).strip() for item in items if str(item).strip()}


def evaluate_drift_receipt_gate(
    receipt: Any,
    *,
    expected_origin_sha: str | None = None,
    documented_surface: Iterable[str] | None = None,
    live_surface: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Evaluate a docs-sync pipeline receipt and return a fail-closed verdict."""
    violations: list[str] = []
    missing_from_docs: list[str] = []
    stale_in_docs: list[str] = []

    serialized = _canonical_json(receipt)
    receipt_digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

    if not isinstance(receipt, dict):
        violations.append("invalid_receipt_type:expected_dict")
    else:
        for field in REQUIRED_FIELDS:
            if field not in receipt:
                violations.append(f"missing_required_field:{field}")

        status = receipt.get("status")
        if status != "ok":
            violations.append(f"status_not_ok:{status!r}")

        exit_code_val = receipt.get("exit_code")
        if not _is_non_bool_int_zero(exit_code_val):
            violations.append(f"exit_code_not_zero:{exit_code_val!r}")

        mismatches = receipt.get("mismatches")
        if not isinstance(mismatches, list):
            violations.append("invalid_field_type:mismatches")
        elif len(mismatches) > 0:
            violations.append(f"non_empty_mismatches:{len(mismatches)}")

        mismatched_keys = receipt.get("mismatched_keys")
        if not isinstance(mismatched_keys, list):
            violations.append("invalid_field_type:mismatched_keys")
        elif len(mismatched_keys) > 0:
            violations.append(f"non_empty_mismatched_keys:{len(mismatched_keys)}")

        facts_sha256 = receipt.get("facts_sha256")
        if not isinstance(facts_sha256, str) or not _HEX64_RE.fullmatch(facts_sha256):
            violations.append("invalid_facts_sha256")

        docs_checked = receipt.get("docs_checked")
        if not isinstance(docs_checked, list) or len(docs_checked) == 0:
            violations.append("empty_docs_checked")

        if expected_origin_sha is not None:
            expected_clean = expected_origin_sha.strip()
            recorded_origin = receipt.get("origin_sha")
            recorded_base = receipt.get("base_sha")
            recorded = (
                str(recorded_origin).strip()
                if isinstance(recorded_origin, str) and recorded_origin.strip()
                else str(recorded_base).strip()
                if isinstance(recorded_base, str) and recorded_base.strip()
                else ""
            )
            if not recorded:
                violations.append("origin_sha_missing")
            elif recorded != expected_clean:
                violations.append(f"origin_sha_mismatch:{recorded}!={expected_clean}")

        violations.extend(_detect_leaks(serialized))

    if documented_surface is not None and live_surface is not None:
        docs_set = _normalize_surface(documented_surface)
        live_set = _normalize_surface(live_surface)
        missing_from_docs = sorted(live_set - docs_set)
        stale_in_docs = sorted(docs_set - live_set)
        if missing_from_docs:
            violations.append(f"surface_missing_from_docs:{len(missing_from_docs)}")
        if stale_in_docs:
            violations.append(f"surface_stale_in_docs:{len(stale_in_docs)}")

    sorted_violations = sorted(set(violations))
    ok = len(sorted_violations) == 0
    return {
        "schema_version": SCHEMA_VERSION,
        "ok": ok,
        "exit_code": 0 if ok else 1,
        "violations": sorted_violations,
        "receipt_sha256": receipt_digest,
        "missing_from_docs": missing_from_docs,
        "stale_in_docs": stale_in_docs,
    }


__all__ = ["SCHEMA_VERSION", "evaluate_drift_receipt_gate"]
