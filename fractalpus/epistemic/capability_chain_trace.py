"""Live 6-tuple epistemic capability chain runtime & trace-v1 NDJSON enforcement.

Provides immutable dataclasses for the 6 canonical epistemic stages, SHA-256
parent-link chaining (prev_hash -> entry_hash) via canonical sorted-key JSON,
an atomic NDJSON writer, a strict chain validator, and a minimal CLI.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

TRACE_SCHEMA_VERSION = "trace-v1"
GENESIS_PREV_HASH = "0" * 64

REQUIRED_STAGES: tuple[str, ...] = (
    "EvidenceSnapshot",
    "Hypothesis",
    "ActionPlan",
    "ExecutionReceipt",
    "DiffVerdict",
    "IndependentWitness",
)


@dataclass(frozen=True)
class EvidenceSnapshot:
    """Immutable snapshot of observed evidence entering the capability chain."""

    snapshot_id: str
    source: str
    summary: str
    captured_utc: str
    digest: str = ""
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class Hypothesis:
    """Falsifiable hypothesis derived from an EvidenceSnapshot."""

    hypothesis_id: str
    snapshot_id: str
    statement: str
    confidence: float
    falsification_test: str = ""


@dataclass(frozen=True)
class ActionPlan:
    """Scoped plan of action derived from a Hypothesis."""

    plan_id: str
    hypothesis_id: str
    action: str
    target: str
    rationale: str = ""


@dataclass(frozen=True)
class ExecutionReceipt:
    """Verifiable receipt emitted after executing an ActionPlan."""

    receipt_id: str
    plan_id: str
    exit_code: int
    stdout_digest: str
    executed_utc: str
    artifacts: tuple[str, ...] = ()


@dataclass(frozen=True)
class DiffVerdict:
    """Post-execution diff/invariant verdict against the ExecutionReceipt."""

    verdict_id: str
    receipt_id: str
    passed: bool
    summary: str
    diff_digest: str = ""


@dataclass(frozen=True)
class IndependentWitness:
    """Read-only independent witness attesting the outcome."""

    witness_id: str
    verdict_id: str
    witness_role: str
    attested: bool
    notes: str = ""


StageRecord = (
    EvidenceSnapshot
    | Hypothesis
    | ActionPlan
    | ExecutionReceipt
    | DiffVerdict
    | IndependentWitness
)

_STAGE_CLASSES: dict[str, type[Any]] = {
    "EvidenceSnapshot": EvidenceSnapshot,
    "Hypothesis": Hypothesis,
    "ActionPlan": ActionPlan,
    "ExecutionReceipt": ExecutionReceipt,
    "DiffVerdict": DiffVerdict,
    "IndependentWitness": IndependentWitness,
}


@dataclass(frozen=True)
class TraceValidationResult:
    """Structured diagnostic result returned by validate_trace_chain."""

    ok: bool
    records_validated: int
    missing_stage: str | None = None
    hash_chain_broken: bool = False
    corrupt_line: int | None = None
    error: str | None = None


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _compute_entry_hash(envelope_without_hash: dict[str, Any]) -> str:
    payload = _canonical_json(envelope_without_hash).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _stage_payload(stage_obj: Any) -> dict[str, Any]:
    raw = asdict(stage_obj)
    return {k: list(v) if isinstance(v, tuple) else v for k, v in raw.items()}


def _last_entry_hash(path: Path) -> str:
    if not path.exists() or path.stat().st_size == 0:
        return GENESIS_PREV_HASH
    lines = path.read_bytes().splitlines()
    for raw_line in reversed(lines):
        if raw_line.strip():
            obj = json.loads(raw_line.decode("utf-8"))
            prev = obj.get("entry_hash")
            if isinstance(prev, str) and len(prev) == 64:
                return prev
            break
    return GENESIS_PREV_HASH


def append_trace_tuple(
    path: str | Path,
    evidence: EvidenceSnapshot,
    hypothesis: Hypothesis,
    plan: ActionPlan,
    receipt: ExecutionReceipt,
    verdict: DiffVerdict,
    witness: IndependentWitness,
) -> list[dict[str, Any]]:
    """Atomically append a complete 6-tuple of trace-v1 NDJSON records.

    Creates parent directories if needed, encodes each record as UTF-8 JSON
    without a BOM, links prev_hash -> entry_hash via SHA-256 over canonical
    sorted-key JSON, and fsyncs the file descriptor after writing.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    ordered: tuple[tuple[str, StageRecord], ...] = (
        ("EvidenceSnapshot", evidence),
        ("Hypothesis", hypothesis),
        ("ActionPlan", plan),
        ("ExecutionReceipt", receipt),
        ("DiffVerdict", verdict),
        ("IndependentWitness", witness),
    )

    for stage_name, obj in ordered:
        expected_cls = _STAGE_CLASSES[stage_name]
        if not isinstance(obj, expected_cls):
            raise TypeError(
                f"Expected {expected_cls.__name__} for stage {stage_name}, "
                f"got {type(obj).__name__}"
            )

    prev_hash = _last_entry_hash(target)
    records: list[dict[str, Any]] = []
    encoded_lines: list[bytes] = []

    for stage_name, obj in ordered:
        body: dict[str, Any] = {
            "schema_version": TRACE_SCHEMA_VERSION,
            "stage": stage_name,
            "payload": _stage_payload(obj),
            "prev_hash": prev_hash,
        }
        entry_hash = _compute_entry_hash(body)
        record = {**body, "entry_hash": entry_hash}
        records.append(record)
        encoded_lines.append((_canonical_json(record) + "\n").encode("utf-8"))
        prev_hash = entry_hash

    blob = b"".join(encoded_lines)
    fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, blob)
        os.fsync(fd)
    finally:
        os.close(fd)

    return records


def _validate_stage_payload(stage_name: str, payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return f"Stage {stage_name} payload must be a JSON object"
    expected_cls = _STAGE_CLASSES[stage_name]
    required_keys = {
        f.name for f in fields(expected_cls) if f.default is f.default_factory  # type: ignore[comparison-overlap]
    }
    missing = sorted(k for k in required_keys if k not in payload)
    if missing:
        return f"Stage {stage_name} missing payload fields: {missing}"
    return None


def validate_trace_chain(path: str | Path) -> TraceValidationResult:
    """Strictly validate a trace-v1 NDJSON file.

    Checks UTF-8 decoding (rejecting BOMs), valid JSON per line, exact
    6-stage tuple ordering, and SHA-256 prev_hash -> entry_hash continuity.
    """
    target = Path(path)
    if not target.exists():
        return TraceValidationResult(
            ok=False,
            records_validated=0,
            error=f"Trace file not found: {target}",
        )

    raw_bytes = target.read_bytes()
    if raw_bytes.startswith(b"\xef\xbb\xbf"):
        return TraceValidationResult(
            ok=False,
            records_validated=0,
            corrupt_line=1,
            error="UTF-8 BOM is forbidden in trace-v1 NDJSON",
        )

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        line_no = raw_bytes[: exc.start].count(b"\n") + 1
        return TraceValidationResult(
            ok=False,
            records_validated=0,
            corrupt_line=line_no,
            error=f"Invalid UTF-8 at line {line_no}: {exc}",
        )

    expected_prev_hash = GENESIS_PREV_HASH
    records_validated = 0
    tuple_stage_idx = 0

    for line_no, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue

        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                corrupt_line=line_no,
                error=f"Malformed JSON at line {line_no}: {exc}",
            )

        if not isinstance(record, dict):
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                corrupt_line=line_no,
                error=f"Line {line_no} is not a JSON object",
            )

        if record.get("schema_version") != TRACE_SCHEMA_VERSION:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                corrupt_line=line_no,
                error=(
                    f"Line {line_no} schema_version mismatch: "
                    f"expected {TRACE_SCHEMA_VERSION!r}, got {record.get('schema_version')!r}"
                ),
            )

        stage = record.get("stage")
        if stage not in _STAGE_CLASSES:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                corrupt_line=line_no,
                error=f"Unknown stage {stage!r} at line {line_no}",
            )

        expected_stage = REQUIRED_STAGES[tuple_stage_idx]
        if stage != expected_stage:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                missing_stage=expected_stage,
                corrupt_line=line_no,
                error=(
                    f"Line {line_no}: expected stage {expected_stage!r}, "
                    f"got {stage!r}"
                ),
            )

        payload_err = _validate_stage_payload(stage, record.get("payload"))
        if payload_err is not None:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                corrupt_line=line_no,
                error=f"Line {line_no}: {payload_err}",
            )

        prev_hash = record.get("prev_hash")
        entry_hash = record.get("entry_hash")
        if prev_hash != expected_prev_hash:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                hash_chain_broken=True,
                corrupt_line=line_no,
                error=(
                    f"Line {line_no}: prev_hash mismatch "
                    f"(expected {expected_prev_hash}, got {prev_hash})"
                ),
            )

        envelope = {k: v for k, v in record.items() if k != "entry_hash"}
        recomputed = _compute_entry_hash(envelope)
        if entry_hash != recomputed:
            return TraceValidationResult(
                ok=False,
                records_validated=records_validated,
                hash_chain_broken=True,
                corrupt_line=line_no,
                error=(
                    f"Line {line_no}: entry_hash mismatch "
                    f"(expected {recomputed}, got {entry_hash})"
                ),
            )

        expected_prev_hash = entry_hash
        records_validated += 1
        tuple_stage_idx = (tuple_stage_idx + 1) % len(REQUIRED_STAGES)

    if records_validated == 0:
        return TraceValidationResult(
            ok=False,
            records_validated=0,
            missing_stage=REQUIRED_STAGES[0],
            error="Trace file contains no records",
        )

    if tuple_stage_idx != 0:
        missing = REQUIRED_STAGES[tuple_stage_idx]
        return TraceValidationResult(
            ok=False,
            records_validated=records_validated,
            missing_stage=missing,
            error=f"Incomplete 6-tuple trace: missing stage {missing!r}",
        )

    return TraceValidationResult(ok=True, records_validated=records_validated)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point supporting --validate <path>."""
    parser = argparse.ArgumentParser(
        prog="capability_chain_trace",
        description="Validate trace-v1 6-tuple epistemic capability chain NDJSON logs.",
    )
    parser.add_argument(
        "--validate",
        required=True,
        metavar="PATH",
        help="Path to the trace-v1 NDJSON file to validate.",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = validate_trace_chain(args.validate)
    if result.ok:
        sys.stdout.write(_canonical_json(asdict(result)) + "\n")
        return 0
    sys.stderr.write(_canonical_json(asdict(result)) + "\n")
    return 1


__all__ = [
    "GENESIS_PREV_HASH",
    "REQUIRED_STAGES",
    "TRACE_SCHEMA_VERSION",
    "ActionPlan",
    "DiffVerdict",
    "EvidenceSnapshot",
    "ExecutionReceipt",
    "Hypothesis",
    "IndependentWitness",
    "TraceValidationResult",
    "append_trace_tuple",
    "main",
    "validate_trace_chain",
]


if __name__ == "__main__":
    raise SystemExit(main())
