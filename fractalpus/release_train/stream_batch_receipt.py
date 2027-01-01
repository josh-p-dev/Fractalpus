# cli-only-intentional: reason=release_train stream batch receipt aggregator delegated from receipts.py (#7550) expiry=2027-03-31
"""Fail-closed validation and persistence for stream batch receipts (YC-1 #7550)."""

from __future__ import annotations

import datetime
import hashlib
import json
import re
from pathlib import Path
from typing import Any

from fractalpus.release_train.receipts import (
    _atomic_write_json,
    _reject_json_constant,
    validate_receipt_payload,
)

SCHEMA_VERSION = 1
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_GREEN_STATUSES = frozenset({"green", "merged", "verified", "passed", "pass", "ok", "success"})
_ALLOWED_CHECK_STATUSES = frozenset({"passed", "pass", "green", "success", "ok"})
_SKIPPED_STATUSES = frozenset({"skipped", "skip"})


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_valid_sha(value: Any) -> bool:
    return isinstance(value, str) and bool(_SHA_RE.match(value))


def _compute_batch_sha256(payload: Any) -> str:
    try:
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return ""
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_entry_checks(
    entry: dict[str, Any],
    *,
    idx: int,
    status_norm: str,
    head_sha: str | None,
    violations: list[str],
) -> None:
    checks = entry.get("checks")
    if checks is None:
        checks = entry.get("ci")

    if checks is None:
        if status_norm in _GREEN_STATUSES:
            violations.append(
                f"entries[{idx}]: status '{status_norm}' requires checks/ci receipt"
            )
        return

    if not isinstance(checks, dict):
        violations.append(f"entries[{idx}].checks: must be a dict")
        return

    check_status_raw = checks.get("status")
    if not isinstance(check_status_raw, str) or not check_status_raw.strip():
        violations.append(f"entries[{idx}].checks.status: must be a non-empty string")
        return

    check_status = check_status_raw.strip().lower()
    if check_status in _SKIPPED_STATUSES:
        reason = checks.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            violations.append(
                f"entries[{idx}].checks: skipped status requires a non-empty reason"
            )
        if status_norm in _GREEN_STATUSES:
            violations.append(
                f"entries[{idx}]: status '{status_norm}' cannot be claimed when checks are skipped"
            )
    elif status_norm in _GREEN_STATUSES and check_status not in _ALLOWED_CHECK_STATUSES:
        violations.append(
            f"entries[{idx}]: status '{status_norm}' conflicts with checks.status '{check_status}'"
        )

    check_head = checks.get("head_sha")
    if not _is_valid_sha(check_head):
        if status_norm in _GREEN_STATUSES or check_head is not None:
            violations.append(
                f"entries[{idx}].checks.head_sha: must be a valid 7..64 hex commit SHA"
            )
    elif head_sha is not None and check_head.lower() != head_sha.lower():
        violations.append(
            f"entries[{idx}].checks.head_sha: does not match entry head_sha"
        )


def validate_stream_batch_receipt(
    payload: Any,
    *,
    require_chain_continuity: bool = False,
) -> dict[str, Any]:
    """Validate a stream batch receipt payload fail-closed.

    Never raises on malformed input; always returns a structured verdict dict:
    ``ok``, ``violations``, ``batch_sha256``, ``entries_checked``, ``schema_version``.
    """
    violations: list[str] = []
    schema_version: Any = SCHEMA_VERSION

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "violations": ["payload: must be a dict"],
            "batch_sha256": "",
            "entries_checked": 0,
            "schema_version": schema_version,
        }

    schema_version = payload.get("schema_version", SCHEMA_VERSION)
    if "schema_version" not in payload:
        violations.append("schema_version: missing required field")
    elif not _is_strict_int(schema_version) or schema_version < 1:
        violations.append("schema_version: must be a positive int (not bool)")

    try:
        validate_receipt_payload(
            payload,
            required_fields=("schema_version", "entries"),
            allow_local_paths=False,
        )
    except (TypeError, ValueError) as exc:
        violations.append(f"receipt_validation: {exc}")

    batch_base_sha = payload.get("base_sha")
    if batch_base_sha is not None and not _is_valid_sha(batch_base_sha):
        violations.append("base_sha: must be a valid 7..64 hex commit SHA")
        batch_base_sha = None

    entries = payload.get("entries")
    entries_checked = 0
    if not isinstance(entries, list):
        if "entries" in payload:
            violations.append("entries: must be a list")
    elif len(entries) == 0:
        violations.append("entries: batch must not be empty")
    else:
        seen_prs: set[int] = set()
        prev_head_sha: str | None = None

        for idx, entry in enumerate(entries):
            entries_checked += 1
            if not isinstance(entry, dict):
                violations.append(f"entries[{idx}]: must be a dict")
                prev_head_sha = None
                continue

            pr_number = entry.get("pr_number")
            if not _is_strict_int(pr_number) or pr_number <= 0:
                violations.append(f"entries[{idx}].pr_number: must be a positive int (not bool)")
            elif pr_number in seen_prs:
                violations.append(f"entries[{idx}].pr_number: duplicate PR number {pr_number}")
            else:
                seen_prs.add(pr_number)

            base_sha = entry.get("base_sha")
            head_sha = entry.get("head_sha")
            parent_sha = entry.get("parent_sha")

            base_ok = _is_valid_sha(base_sha)
            head_ok = _is_valid_sha(head_sha)
            if not base_ok:
                violations.append(f"entries[{idx}].base_sha: must be a valid 7..64 hex commit SHA")
            if not head_ok:
                violations.append(f"entries[{idx}].head_sha: must be a valid 7..64 hex commit SHA")
            if parent_sha is not None and not _is_valid_sha(parent_sha):
                violations.append(f"entries[{idx}].parent_sha: must be a valid 7..64 hex commit SHA")

            if require_chain_continuity:
                if idx > 0 and prev_head_sha is not None:
                    link_sha = parent_sha if _is_valid_sha(parent_sha) else (base_sha if base_ok else None)
                    if link_sha is None or link_sha.lower() != prev_head_sha.lower():
                        violations.append(
                            f"entries[{idx}]: SHA chain broken (expected link {prev_head_sha})"
                        )
            elif batch_base_sha is not None and base_ok and base_sha.lower() != batch_base_sha.lower():
                violations.append(
                    f"entries[{idx}].base_sha: does not match batch base_sha {batch_base_sha}"
                )

            status_raw = entry.get("status")
            if not isinstance(status_raw, str) or not status_raw.strip():
                violations.append(f"entries[{idx}].status: must be a non-empty string")
                status_norm = ""
            else:
                status_norm = status_raw.strip().lower()

            _validate_entry_checks(
                entry,
                idx=idx,
                status_norm=status_norm,
                head_sha=head_sha if head_ok else None,
                violations=violations,
            )

            prev_head_sha = head_sha if head_ok else None

    batch_sha256 = _compute_batch_sha256(payload)
    if not batch_sha256 and not any("non-finite" in v.lower() for v in violations):
        violations.append("payload: not strictly JSON-serializable")

    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "batch_sha256": batch_sha256,
        "entries_checked": entries_checked,
        "schema_version": schema_version,
    }


def write_stream_batch_receipt(
    repo_root: Path,
    payload: dict[str, Any],
    *,
    receipt_dir: str = ".ops/release_train",
    prefix: str = "stream_batch",
    require_chain_continuity: bool = False,
) -> Path:
    """Validate fail-closed and atomically write timestamped + `stream_batch_latest.json`."""
    verdict = validate_stream_batch_receipt(
        payload,
        require_chain_continuity=require_chain_continuity,
    )
    if not verdict["ok"]:
        raise ValueError(
            "Invalid stream batch receipt: " + "; ".join(verdict["violations"])
        )

    out_dir = Path(repo_root) / receipt_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    receipt_path = out_dir / f"{prefix}_{ts}.json"
    _atomic_write_json(receipt_path, payload)
    _atomic_write_json(out_dir / "stream_batch_latest.json", payload)
    return receipt_path


def load_latest_stream_batch_receipt(
    repo_root: Path,
    *,
    receipt_dir: str = ".ops/release_train",
) -> dict[str, Any] | None:
    """Load `stream_batch_latest.json` from *receipt_dir*, returning None if missing/invalid."""
    latest = Path(repo_root) / receipt_dir / "stream_batch_latest.json"
    if not latest.is_file():
        return None
    try:
        loaded = json.loads(
            latest.read_text(encoding="utf-8"),
            parse_constant=_reject_json_constant,
        )
        return loaded if isinstance(loaded, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None
