"""Pure-stdlib zero-leakage eval ledger primitives for dispatch topology routing.

Integrates with ``fractalpus.storage_io`` when importable and falls back to local
stdlib locking and canonical hashing otherwise.
"""

from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
import hashlib
import json
import os
from pathlib import Path
import threading
from typing import Any

from fractalpus.outcome_labels import (
    OUTCOME_PRECEDENCE,
    VALID_COST_PROVENANCES,
    VALID_OUTCOME_LABELS,
    OutcomeLabel,
    reduce_outcome_labels,
    verify_label_for_selection,
)

try:
    from fractalpus.storage_io import (
        file_lock as _file_lock,
        locked_append_jsonl as _locked_append_jsonl,
        locked_read_jsonl as _locked_read_jsonl,
        sha256_canonical as _sha256_canonical,
    )

    _HAS_STORAGE_IO = True
except ImportError:
    _HAS_STORAGE_IO = False
    _FALLBACK_LOCK = threading.Lock()

    def _file_lock(path: Path, *, timeout_s: float = 10.0) -> Any:  # noqa: ARG001
        return _FALLBACK_LOCK

    def _locked_append_jsonl(
        path: Path,
        record: dict[str, Any],
        *,
        timeout_s: float = 10.0,  # noqa: ARG001
    ) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n"
        with _FALLBACK_LOCK:
            with open(target, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())

    def _locked_read_jsonl(
        path: Path,
        *,
        timeout_s: float = 10.0,  # noqa: ARG001
    ) -> list[dict[str, Any]]:
        target = Path(path)
        if not target.exists():
            return []
        records: list[dict[str, Any]] = []
        with _FALLBACK_LOCK:
            with open(target, "r", encoding="utf-8") as fh:
                for raw_line in fh:
                    line = raw_line.strip()
                    if not line:
                        continue
                    parsed = json.loads(line)
                    if isinstance(parsed, dict):
                        records.append(parsed)
        return records

    def _sha256_canonical(obj: Any) -> str:
        canonical = json.dumps(
            obj,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()


__all__ = [
    "TOPOLOGIES",
    "ALLOWED_FEATURE_FIELDS",
    "FORBIDDEN_LEAKAGE_FIELDS",
    "VALID_RISKS",
    "MIN_CALIBRATED_SAMPLES",
    "LeakageError",
    "validate_dispatch_features",
    "canonical_json_sha256",
    "append_ledger_record",
    "read_ledger_records",
    "record_right_sizing_decision",
    "read_right_sizing_decisions",
    "verify_split_isolation",
    "validate_ledger_file",
    "OUTCOME_PRECEDENCE",
    "VALID_COST_PROVENANCES",
    "VALID_OUTCOME_LABELS",
    "OutcomeLabel",
    "reduce_outcome_labels",
    "verify_label_for_selection",
]

TOPOLOGIES: tuple[str, ...] = ("flat_dag_successor", "fractalpus_4tier", "heterarchy")

ALLOWED_FEATURE_FIELDS: frozenset[str] = frozenset(
    {
        "files",
        "shared_contracts",
        "prior_art_hit",
        "estimated_steps",
        "risk",
    }
)

FORBIDDEN_LEAKAGE_FIELDS: frozenset[str] = frozenset(
    {
        "elapsed_seconds",
        "winner",
        "rank",
        "outcomes",
        "pass_rate",
        "regret_seconds",
        "actual_topology",
        "duration_seconds",
        "latency_seconds",
        "oracle_winner",
        "oracle_elapsed_seconds",
        "score",
        "scores",
        "metrics",
        "results",
        "race_outcomes",
        "merged",
        "first_pass_ci",
        "rework_rounds",
        "reward_scalar",
    }
)

VALID_RISKS: frozenset[str] = frozenset({"low", "medium", "high"})

MIN_CALIBRATED_SAMPLES: int = 10

_DEFAULT_FEATURE_VALUES: dict[str, Any] = {
    "files": 1,
    "shared_contracts": 0,
    "prior_art_hit": False,
    "estimated_steps": 10,
    "risk": "low",
}

_INT_FEATURE_FIELDS: frozenset[str] = frozenset(
    {"files", "shared_contracts", "estimated_steps"}
)


class LeakageError(ValueError):
    """Raised when forbidden post-hoc outcome fields leak into dispatch features."""


def _scan_forbidden_keys(obj: Any, prefix: str = "") -> list[str]:
    """Recursively collect dotted paths of any forbidden keys inside ``obj``."""
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            key_str = str(key)
            dotted = f"{prefix}.{key_str}" if prefix else key_str
            if key_str in FORBIDDEN_LEAKAGE_FIELDS:
                found.append(dotted)
            found.extend(_scan_forbidden_keys(value, dotted))
    elif isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            dotted = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
            found.extend(_scan_forbidden_keys(item, dotted))
    return found


def _coerce_non_negative_int(value: Any, field: str, context: str) -> int:
    if isinstance(value, bool):
        raise ValueError(
            f"{context}: field '{field}' must be a non-negative int, got bool ({value!r})"
        )
    if isinstance(value, int):
        if value < 0:
            raise ValueError(
                f"{context}: field '{field}' must be >= 0, got {value}"
            )
        return value
    if isinstance(value, float) and value.is_integer():
        coerced = int(value)
        if coerced < 0:
            raise ValueError(
                f"{context}: field '{field}' must be >= 0, got {value}"
            )
        return coerced
    if isinstance(value, str):
        try:
            coerced = int(value.strip())
        except ValueError as exc:
            raise ValueError(
                f"{context}: field '{field}' must be a non-negative int, got {value!r}"
            ) from exc
        if coerced < 0:
            raise ValueError(
                f"{context}: field '{field}' must be >= 0, got {coerced}"
            )
        return coerced
    raise ValueError(
        f"{context}: field '{field}' must be a non-negative int, got {type(value).__name__}"
    )


def _coerce_bool(value: Any, field: str, context: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
    raise ValueError(
        f"{context}: field '{field}' must be a bool, got {value!r}"
    )


def _coerce_risk(value: Any, context: str) -> str:
    if not isinstance(value, str):
        raise ValueError(
            f"{context}: field 'risk' must be a string in {sorted(VALID_RISKS)}, got {type(value).__name__}"
        )
    lowered = value.strip().lower()
    if lowered not in VALID_RISKS:
        raise ValueError(
            f"{context}: field 'risk' must be one of {sorted(VALID_RISKS)}, got {value!r}"
        )
    return lowered


def validate_dispatch_features(
    features: Any,
    *,
    context: str = "predict",
    allowed_fields: frozenset[str] | set[str] | None = ALLOWED_FEATURE_FIELDS,
    allow_extra: bool = False,
) -> dict[str, Any]:
    """Validate and optionally normalize dispatch-time features with zero leakage."""
    if not isinstance(features, dict):
        raise LeakageError(
            f"{context}: features must be a dict, got {type(features).__name__}"
        )

    leaked = _scan_forbidden_keys(features)
    if leaked:
        raise LeakageError(
            f"{context}: forbidden leakage field(s) detected: {', '.join(leaked)}"
        )

    if not allow_extra and allowed_fields is not None:
        unknown = sorted(str(k) for k in features.keys() if k not in allowed_fields)
        if unknown:
            raise LeakageError(
                f"{context}: unknown feature field(s) not in allowed set: {', '.join(unknown)}"
            )

    normalized: dict[str, Any] = dict(features)
    if allowed_fields == ALLOWED_FEATURE_FIELDS:
        for field, default_val in _DEFAULT_FEATURE_VALUES.items():
            if field not in normalized:
                normalized[field] = default_val

    for field in _INT_FEATURE_FIELDS:
        if field in normalized:
            normalized[field] = _coerce_non_negative_int(
                normalized[field], field, context
            )
    if "prior_art_hit" in normalized:
        normalized["prior_art_hit"] = _coerce_bool(
            normalized["prior_art_hit"], "prior_art_hit", context
        )
    if "risk" in normalized:
        normalized["risk"] = _coerce_risk(normalized["risk"], context)

    return normalized


def canonical_json_sha256(obj: Any) -> str:
    """Return the hex SHA-256 digest of the canonical JSON serialization of ``obj``."""
    return _sha256_canonical(obj)


def append_ledger_record(
    path: Path | str,
    record: dict[str, Any],
    *,
    feature_key: str = "features",
    context: str = "ledger",
    allowed_fields: frozenset[str] | set[str] | None = ALLOWED_FEATURE_FIELDS,
    allow_extra: bool = False,
) -> dict[str, Any]:
    """Validate ``record[feature_key]`` (if present) and append as JSONL."""
    if not isinstance(record, dict):
        raise ValueError(
            f"{context}: record must be a dict, got {type(record).__name__}"
        )

    to_write = dict(record)
    if feature_key in to_write:
        to_write[feature_key] = validate_dispatch_features(
            to_write[feature_key],
            context=f"{context}.{feature_key}",
            allowed_fields=allowed_fields,
            allow_extra=allow_extra,
        )

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _locked_append_jsonl(target, to_write)
    return to_write


def read_ledger_records(path: Path | str) -> list[dict[str, Any]]:
    """Read and strictly validate all JSON object records from a JSONL ledger."""
    target = Path(path)
    if not target.exists():
        return []

    lock_ctx = _file_lock(target) if _HAS_STORAGE_IO else _FALLBACK_LOCK
    records: list[dict[str, Any]] = []
    with lock_ctx if lock_ctx is not None else nullcontext():
        if not target.exists():
            return []
        with open(target, "r", encoding="utf-8") as fh:
            for line_no, raw_line in enumerate(fh, start=1):
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    parsed = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"{target}:{line_no}: invalid JSON: {exc.msg}"
                    ) from exc
                if not isinstance(parsed, dict):
                    raise ValueError(
                        f"{target}:{line_no}: expected JSON object (dict), got {type(parsed).__name__}"
                    )
                records.append(parsed)
    return records


def record_right_sizing_decision(
    path: Path | str,
    decision: dict[str, Any],
    *,
    task_id: str = "",
    notes: str = "",
    context: str = "right_sizing",
) -> dict[str, Any]:
    """Validate zero-leakage and append a topology right-sizing decision record."""
    if not isinstance(decision, dict):
        raise ValueError(
            f"{context}: decision must be a dict, got {type(decision).__name__}"
        )

    leaked = _scan_forbidden_keys(decision)
    if leaked:
        raise LeakageError(
            f"{context}: forbidden leakage field(s) detected: {', '.join(leaked)}"
        )

    entry: dict[str, Any] = {
        "record_type": "topology_right_sizing",
        "original_topology": str(decision.get("original_topology", "")),
        "right_sized_topology": str(decision.get("right_sized_topology", "")),
        "hollow_wrapper_eliminated": bool(decision.get("hollow_wrapper_eliminated", False)),
        "reason": str(decision.get("reason", "")),
        "width": int(decision.get("width", 1)),
        "signals": dict(decision.get("signals") or {}),
    }
    if task_id:
        entry["task_id"] = str(task_id)
    if notes:
        entry["notes"] = str(notes)

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _locked_append_jsonl(target, entry)
    return entry


def read_right_sizing_decisions(path: Path | str) -> list[dict[str, Any]]:
    """Read topology right-sizing decision records from a JSONL ledger."""
    return [
        rec
        for rec in read_ledger_records(path)
        if rec.get("record_type") == "topology_right_sizing"
    ]


def verify_split_isolation(
    train_records: Sequence[dict[str, Any]],
    holdout_records: Sequence[dict[str, Any]],
    *,
    id_keys: tuple[str, ...] = ("task_id", "ticket_id", "signature"),
) -> tuple[bool, list[str]]:
    """Verify zero identifier overlap between train and holdout record splits."""
    violations: list[str] = []
    for key in id_keys:
        train_ids = {
            rec[key]
            for rec in train_records
            if isinstance(rec, dict)
            and key in rec
            and rec[key] is not None
            and isinstance(rec[key], (str, int))
            and not isinstance(rec[key], bool)
            and (not isinstance(rec[key], str) or rec[key] != "")
        }
        holdout_ids = {
            rec[key]
            for rec in holdout_records
            if isinstance(rec, dict)
            and key in rec
            and rec[key] is not None
            and isinstance(rec[key], (str, int))
            and not isinstance(rec[key], bool)
            and (not isinstance(rec[key], str) or rec[key] != "")
        }
        for overlap in sorted(train_ids & holdout_ids, key=lambda v: str(v)):
            violations.append(f"overlap on '{key}': {overlap!r}")
    return (len(violations) == 0, violations)


def validate_ledger_file(path: Path | str) -> dict[str, Any]:
    """Validate a JSONL ledger file for structural integrity and zero leakage."""
    target = Path(path)
    if not target.exists():
        return {"ok": True, "count": 0, "errors": []}

    errors: list[str] = []
    try:
        records = read_ledger_records(target)
    except ValueError as exc:
        return {"ok": False, "count": 0, "errors": [str(exc)]}

    for idx, rec in enumerate(records, start=1):
        if "features" in rec:
            try:
                validate_dispatch_features(
                    rec["features"],
                    context=f"{target}:record[{idx}].features",
                    allow_extra=True,
                )
            except (LeakageError, ValueError) as exc:
                errors.append(str(exc))

    return {"ok": len(errors) == 0, "count": len(records), "errors": errors}
