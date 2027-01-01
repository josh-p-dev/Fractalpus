"""Shared live JSONL receipt validator for organ probes.

Cleanly separates ``live_verified`` evidence from ``unobserved`` state so
probes never equate static config presence with live runtime execution.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any


def validate_live_jsonl_receipt(
    path: Path | str,
    required_fields: Sequence[str] = (),
    predicate: Callable[[dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    """Validate a JSONL receipt file for genuine live execution records.

    Returns a structured dictionary containing:
    - ``status``: ``"pass"`` when at least one record matches, else ``"unobserved"``.
    - ``live_verified``: ``True`` iff at least one record matches.
    - ``path``: string form of the inspected path.
    - ``total_lines``: number of non-empty lines read.
    - ``valid_records``: number of JSON object records parsed.
    - ``matched_records``: number of records satisfying ``required_fields`` and ``predicate``.
    - ``parse_errors``: number of malformed or non-object lines.
    - ``reason``: human-readable explanation.
    - ``sample_evidence``: first matched record summary (or ``None``).
    """
    target = Path(path)
    if not target.is_file():
        return {
            "status": "unobserved",
            "live_verified": False,
            "path": str(target),
            "total_lines": 0,
            "valid_records": 0,
            "matched_records": 0,
            "parse_errors": 0,
            "reason": f"Receipt file not found: {target.name}",
            "sample_evidence": None,
        }

    try:
        raw_text = target.read_text(encoding="utf-8-sig", errors="replace")
    except OSError as exc:
        return {
            "status": "unobserved",
            "live_verified": False,
            "path": str(target),
            "total_lines": 0,
            "valid_records": 0,
            "matched_records": 0,
            "parse_errors": 0,
            "reason": f"Failed to read receipt file {target.name}: {exc}",
            "sample_evidence": None,
        }

    total_lines = 0
    valid_records = 0
    matched_records = 0
    parse_errors = 0
    sample_evidence: dict[str, Any] | None = None

    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        total_lines += 1
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            parse_errors += 1
            continue
        if not isinstance(record, dict):
            parse_errors += 1
            continue
        valid_records += 1

        if required_fields and any(
            field not in record or record[field] is None for field in required_fields
        ):
            continue

        if predicate is not None:
            try:
                if not bool(predicate(record)):
                    continue
            except (TypeError, ValueError, KeyError, AttributeError):
                parse_errors += 1
                continue

        matched_records += 1
        if sample_evidence is None:
            sample_evidence = record

    if matched_records > 0:
        return {
            "status": "pass",
            "live_verified": True,
            "path": str(target),
            "total_lines": total_lines,
            "valid_records": valid_records,
            "matched_records": matched_records,
            "parse_errors": parse_errors,
            "reason": (
                f"Verified {matched_records} live receipt record(s) in {target.name}."
            ),
            "sample_evidence": sample_evidence,
        }

    if total_lines == 0:
        reason = f"Receipt file is empty: {target.name}"
    elif valid_records == 0:
        reason = f"No valid JSON object records in {target.name} (parse_errors={parse_errors})."
    else:
        reason = (
            f"0/{valid_records} record(s) in {target.name} satisfied live receipt criteria."
        )

    return {
        "status": "unobserved",
        "live_verified": False,
        "path": str(target),
        "total_lines": total_lines,
        "valid_records": valid_records,
        "matched_records": 0,
        "parse_errors": parse_errors,
        "reason": reason,
        "sample_evidence": None,
    }
