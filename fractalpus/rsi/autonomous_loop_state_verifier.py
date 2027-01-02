"""Deterministic verifier for RSI autonomous loop state transitions and snapshots.

Pure Python 3.10+ stdlib verifier that validates phase transitions against an
explicit allowlist, enforces strict generation monotonicity, computes and
verifies canonical SHA-384 snapshot integrity digests, and validates crash-safe
recovery snapshot structure including ``QUARANTINE`` metadata.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from fractalpus.rsi.autonomous_loop_state import (
    SCHEMA_VERSION as STATE_SCHEMA_VERSION,
)
from fractalpus.rsi.autonomous_loop_state import (
    VALID_PHASES,
    RSILoopPhase,
    RSILoopStateV1,
)

SCHEMA_VERSION = "rsi_loop_state_verifier.v1"
DIGEST_FIELD = "snapshot_sha384"
SHA384_HEX_LEN: int = hashlib.sha384().digest_size * 2
_SHA384_HEX_RE = re.compile(rf"^[0-9a-f]{{{SHA384_HEX_LEN}}}$")
_LOWER_HEX_CHARS_RE = re.compile(r"^[0-9a-f]+$")
_ANY_HEX_CHARS_RE = re.compile(r"^[0-9a-fA-F]+$")

REQUIRED_SNAPSHOT_KEYS: tuple[str, ...] = (
    "schema_version",
    "generation",
    "phase",
    "cycle_id",
    "updated_utc",
    "scar_oscillations",
    "quarantined_scars",
    "last_transition_receipt",
    "history",
    DIGEST_FIELD,
)

REQUIRED_QUARANTINE_ENTRY_KEYS: tuple[str, ...] = (
    "scar_fingerprint",
    "touched_glob",
    "quarantine_count",
    "backoff_seconds",
    "quarantined_at_ts",
    "quarantine_until_ts",
    "oscillation_count_24h",
)

ALLOWED_PHASE_TRANSITIONS: dict[str, frozenset[str]] = {
    RSILoopPhase.OBSERVE: frozenset(
        {
            RSILoopPhase.OBSERVE,
            RSILoopPhase.DIAGNOSE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.DIAGNOSE: frozenset(
        {
            RSILoopPhase.DISPATCH,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.DISPATCH: frozenset(
        {
            RSILoopPhase.CI_VERIFY,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.CI_VERIFY: frozenset(
        {
            RSILoopPhase.AUTO_RELEASE,
            RSILoopPhase.DIAGNOSE,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.AUTO_RELEASE: frozenset(
        {
            RSILoopPhase.CANARY_HOTSWAP,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.CANARY_HOTSWAP: frozenset(
        {
            RSILoopPhase.DELTA_MEASURE,
            RSILoopPhase.AUTO_RELEASE,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.DELTA_MEASURE: frozenset(
        {
            RSILoopPhase.AUTO_RETIRE,
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.AUTO_RETIRE: frozenset(
        {
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
    RSILoopPhase.QUARANTINE: frozenset(
        {
            RSILoopPhase.OBSERVE,
            RSILoopPhase.QUARANTINE,
        }
    ),
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _error(code: str, message: str, **extra: Any) -> dict[str, Any]:
    item: dict[str, Any] = {"code": code, "message": message}
    item.update(extra)
    return item


def _is_non_bool_nonneg_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and value >= 0


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def canonical_json_bytes(payload: Any) -> bytes:
    """Serialize *payload* to canonical UTF-8 JSON bytes.

    Uses sorted keys, compact separators, ``ensure_ascii=False``, and
    ``allow_nan=False`` so non-finite floats fail fast.
    """
    text = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return text.encode("utf-8")


def sha384_canonical_json(payload: Any) -> str:
    """Return the lowercase SHA-384 hex digest of canonical JSON bytes."""
    return hashlib.sha384(canonical_json_bytes(payload)).hexdigest()


def _validate_sha384_hex(raw: Any) -> tuple[str | None, str, str]:
    """Validate a raw SHA-384 digest field as exact lowercase hex.

    Returns ``(digest_or_none, status, message)``.
    """
    if raw is None:
        return None, "missing_digest", f"Missing required digest field {DIGEST_FIELD!r}."
    if not isinstance(raw, str):
        return (
            None,
            "non_string_digest",
            f"Digest field {DIGEST_FIELD!r} must be str, got {type(raw).__name__}.",
        )
    if not raw:
        return None, "missing_digest", f"Digest field {DIGEST_FIELD!r} must not be empty."
    if _SHA384_HEX_RE.match(raw):
        return raw, "ok", ""
    if _ANY_HEX_CHARS_RE.match(raw) and not _LOWER_HEX_CHARS_RE.match(raw):
        return (
            None,
            "uppercase_digest",
            f"Digest field {DIGEST_FIELD!r} must use lowercase hex characters.",
        )
    if len(raw) != SHA384_HEX_LEN:
        return (
            None,
            "invalid_digest_length",
            f"Digest field {DIGEST_FIELD!r} must be {SHA384_HEX_LEN} hex chars, got {len(raw)}.",
        )
    return (
        None,
        "malformed_digest",
        f"Digest field {DIGEST_FIELD!r} contains non-hex characters.",
    )


def is_valid_sha384_hex(raw: Any) -> bool:
    """Return True if *raw* is an exact lowercase SHA-384 hex digest."""
    _, status, _ = _validate_sha384_hex(raw)
    return status == "ok"


def compute_snapshot_sha384(
    snapshot: Mapping[str, Any],
    *,
    digest_field: str = DIGEST_FIELD,
) -> str:
    """Compute canonical SHA-384 hex digest of *snapshot* excluding *digest_field*."""
    body = {k: v for k, v in snapshot.items() if k != digest_field}
    return sha384_canonical_json(body)


def build_recovery_snapshot(
    state: RSILoopStateV1 | Mapping[str, Any],
    *,
    digest_field: str = DIGEST_FIELD,
) -> dict[str, Any]:
    """Build a crash-safe recovery snapshot dict sealed with ``snapshot_sha384``."""
    raw = state.to_dict() if isinstance(state, RSILoopStateV1) else dict(state)
    snapshot: dict[str, Any] = {
        key: raw[key]
        for key in REQUIRED_SNAPSHOT_KEYS
        if key != digest_field and key in raw
    }
    for key, value in raw.items():
        if key != digest_field and key not in snapshot:
            snapshot[key] = value
    snapshot[digest_field] = compute_snapshot_sha384(snapshot, digest_field=digest_field)
    return snapshot


def verify_snapshot_sha384(
    snapshot: Mapping[str, Any],
    *,
    digest_field: str = DIGEST_FIELD,
) -> dict[str, Any]:
    """Verify the canonical SHA-384 digest stored on *snapshot*."""
    if not isinstance(snapshot, Mapping):
        return {
            "ok": False,
            "status": "invalid_snapshot_type",
            "error_code": "invalid_snapshot_type",
            "message": f"Snapshot must be a mapping, got {type(snapshot).__name__}.",
            "digest_field": digest_field,
            "expected_sha384": None,
            "actual_sha384": None,
        }

    try:
        expected = compute_snapshot_sha384(snapshot, digest_field=digest_field)
    except (TypeError, ValueError) as exc:
        return {
            "ok": False,
            "status": "unhashable_payload",
            "error_code": "unhashable_payload",
            "message": f"Cannot canonically serialize snapshot: {exc}",
            "digest_field": digest_field,
            "expected_sha384": None,
            "actual_sha384": snapshot.get(digest_field),
        }

    if digest_field not in snapshot:
        return {
            "ok": False,
            "status": "missing_digest",
            "error_code": "missing_digest",
            "message": f"Missing required digest field {digest_field!r}.",
            "digest_field": digest_field,
            "expected_sha384": expected,
            "actual_sha384": None,
        }

    raw_actual = snapshot.get(digest_field)
    actual, parse_status, parse_msg = _validate_sha384_hex(raw_actual)
    if parse_status != "ok":
        return {
            "ok": False,
            "status": parse_status,
            "error_code": parse_status,
            "message": parse_msg,
            "digest_field": digest_field,
            "expected_sha384": expected,
            "actual_sha384": raw_actual,
        }

    if actual != expected:
        return {
            "ok": False,
            "status": "digest_mismatch",
            "error_code": "digest_mismatch",
            "message": f"Snapshot digest mismatch on {digest_field!r}.",
            "digest_field": digest_field,
            "expected_sha384": expected,
            "actual_sha384": actual,
        }

    return {
        "ok": True,
        "status": "ok",
        "error_code": None,
        "message": "",
        "digest_field": digest_field,
        "expected_sha384": expected,
        "actual_sha384": actual,
    }


def verify_phase_transition(
    from_phase: Any,
    to_phase: Any,
    *,
    prev_generation: Any = None,
    next_generation: Any = None,
) -> dict[str, Any]:
    """Validate a single RSI loop phase edge and optional generation step."""
    errors: list[dict[str, Any]] = []

    from_valid = isinstance(from_phase, str) and from_phase in VALID_PHASES
    to_valid = isinstance(to_phase, str) and to_phase in VALID_PHASES

    if not from_valid:
        errors.append(
            _error(
                "unknown_from_phase",
                f"Invalid from_phase: {from_phase!r}.",
                from_phase=from_phase,
            )
        )
    if not to_valid:
        errors.append(
            _error(
                "unknown_to_phase",
                f"Invalid to_phase: {to_phase!r}.",
                to_phase=to_phase,
            )
        )
    if from_valid and to_valid:
        allowed = ALLOWED_PHASE_TRANSITIONS.get(from_phase, frozenset())
        if to_phase not in allowed:
            errors.append(
                _error(
                    "illegal_phase_transition",
                    f"Illegal phase transition: {from_phase!r} -> {to_phase!r}.",
                    from_phase=from_phase,
                    to_phase=to_phase,
                )
            )

    prev_gen_ok = True
    next_gen_ok = True
    if prev_generation is not None and not _is_non_bool_nonneg_int(prev_generation):
        prev_gen_ok = False
        errors.append(
            _error(
                "invalid_generation",
                f"Invalid prev_generation: {prev_generation!r} (expected non-negative int).",
                field="prev_generation",
                value=prev_generation,
            )
        )
    if next_generation is not None and not _is_non_bool_nonneg_int(next_generation):
        next_gen_ok = False
        errors.append(
            _error(
                "invalid_generation",
                f"Invalid next_generation: {next_generation!r} (expected non-negative int).",
                field="next_generation",
                value=next_generation,
            )
        )
    if (
        prev_generation is not None
        and next_generation is not None
        and prev_gen_ok
        and next_gen_ok
        and next_generation <= prev_generation
    ):
        errors.append(
            _error(
                "generation_regression",
                f"Generation must strictly increase: {prev_generation} -> {next_generation}.",
                prev_generation=prev_generation,
                next_generation=next_generation,
            )
        )

    return {
        "ok": len(errors) == 0,
        "errors": errors,
        "error_codes": [e["code"] for e in errors],
        "from_phase": from_phase,
        "to_phase": to_phase,
        "prev_generation": prev_generation,
        "next_generation": next_generation,
    }


def verify_quarantine_metadata(
    quarantined_scars: Any,
    *,
    phase: str,
) -> list[dict[str, Any]]:
    """Validate ``quarantined_scars`` metadata structure and timestamps."""
    errors: list[dict[str, Any]] = []
    if not isinstance(quarantined_scars, dict):
        return [
            _error(
                "invalid_container_type",
                "quarantined_scars must be a dict.",
                field="quarantined_scars",
            )
        ]

    if phase == RSILoopPhase.QUARANTINE and not quarantined_scars:
        errors.append(
            _error(
                "empty_quarantine_metadata",
                "QUARANTINE phase requires non-empty quarantined_scars metadata.",
                field="quarantined_scars",
            )
        )
        return errors

    for scar_key, entry in quarantined_scars.items():
        if not isinstance(scar_key, str) or not isinstance(entry, dict):
            errors.append(
                _error(
                    "invalid_quarantine_entry",
                    f"quarantined_scars entry {scar_key!r} must map str key to dict value.",
                    scar_key=scar_key,
                )
            )
            continue

        missing = [k for k in REQUIRED_QUARANTINE_ENTRY_KEYS if k not in entry]
        if missing:
            errors.append(
                _error(
                    "missing_quarantine_field",
                    f"quarantined_scars[{scar_key!r}] missing required fields: {missing}.",
                    scar_key=scar_key,
                    missing_fields=missing,
                )
            )
            continue

        for str_field in ("scar_fingerprint", "touched_glob"):
            val = entry.get(str_field)
            if not isinstance(val, str) or not val.strip():
                errors.append(
                    _error(
                        "invalid_quarantine_field",
                        f"quarantined_scars[{scar_key!r}].{str_field} must be a non-empty str.",
                        scar_key=scar_key,
                        field=str_field,
                    )
                )

        for pos_int_field in ("quarantine_count", "oscillation_count_24h"):
            val = entry.get(pos_int_field)
            if not _is_non_bool_nonneg_int(val) or val < 1:
                errors.append(
                    _error(
                        "invalid_quarantine_field",
                        f"quarantined_scars[{scar_key!r}].{pos_int_field} must be int >= 1.",
                        scar_key=scar_key,
                        field=pos_int_field,
                    )
                )

        backoff = entry.get("backoff_seconds")
        if not _is_finite_number(backoff) or float(backoff) < 0.0:
            errors.append(
                _error(
                    "invalid_quarantine_field",
                    f"quarantined_scars[{scar_key!r}].backoff_seconds must be finite number >= 0.",
                    scar_key=scar_key,
                    field="backoff_seconds",
                )
            )

        at_ts = entry.get("quarantined_at_ts")
        until_ts = entry.get("quarantine_until_ts")
        at_ok = _is_finite_number(at_ts)
        until_ok = _is_finite_number(until_ts)
        if not at_ok:
            errors.append(
                _error(
                    "invalid_quarantine_timestamp",
                    f"quarantined_scars[{scar_key!r}].quarantined_at_ts must be a finite number.",
                    scar_key=scar_key,
                    field="quarantined_at_ts",
                )
            )
        if not until_ok:
            errors.append(
                _error(
                    "invalid_quarantine_timestamp",
                    f"quarantined_scars[{scar_key!r}].quarantine_until_ts must be a finite number.",
                    scar_key=scar_key,
                    field="quarantine_until_ts",
                )
            )
        if at_ok and until_ok and float(until_ts) < float(at_ts):
            errors.append(
                _error(
                    "invalid_quarantine_window",
                    f"quarantined_scars[{scar_key!r}].quarantine_until_ts must be >= quarantined_at_ts.",
                    scar_key=scar_key,
                    quarantined_at_ts=at_ts,
                    quarantine_until_ts=until_ts,
                )
            )

    return errors


def verify_transition_history(history: Any) -> list[dict[str, Any]]:
    """Sequentially verify ``from_phase -> to_phase`` edges in *history*."""
    errors: list[dict[str, Any]] = []
    if not isinstance(history, list):
        return [
            _error(
                "invalid_container_type",
                "history must be a list.",
                field="history",
            )
        ]

    for idx, entry in enumerate(history):
        if not isinstance(entry, dict):
            errors.append(
                _error(
                    "invalid_history_entry",
                    f"history[{idx}] must be a dict.",
                    index=idx,
                )
            )
            continue
        check = verify_phase_transition(
            entry.get("from_phase"),
            entry.get("to_phase"),
        )
        if not check["ok"]:
            for err in check["errors"]:
                errors.append({**err, "index": idx})

    return errors


def verify_recovery_snapshot(
    snapshot: Any,
    *,
    previous_generation: int | None = None,
    require_sha384: bool = True,
    digest_field: str = DIGEST_FIELD,
) -> dict[str, Any]:
    """Validate structure, phase/history invariants, quarantine metadata, and SHA-384."""
    errors: list[dict[str, Any]] = []
    if not isinstance(snapshot, Mapping):
        return {
            "schema_version": SCHEMA_VERSION,
            "ok": False,
            "errors": [
                _error(
                    "invalid_snapshot_type",
                    f"Snapshot must be a mapping, got {type(snapshot).__name__}.",
                )
            ],
            "error_codes": ["invalid_snapshot_type"],
            "phase": None,
            "generation": None,
            "snapshot_sha384": None,
            "checked_utc": _utc_now_iso(),
        }

    required_keys = (
        REQUIRED_SNAPSHOT_KEYS
        if require_sha384
        else tuple(k for k in REQUIRED_SNAPSHOT_KEYS if k != digest_field)
    )
    missing_keys = [k for k in required_keys if k not in snapshot]
    if missing_keys:
        errors.append(
            _error(
                "missing_snapshot_keys",
                f"Snapshot missing required keys: {missing_keys}.",
                missing_keys=missing_keys,
            )
        )

    schema_ver = snapshot.get("schema_version")
    if schema_ver != STATE_SCHEMA_VERSION:
        errors.append(
            _error(
                "invalid_schema_version",
                f"Unsupported schema_version: {schema_ver!r} (expected {STATE_SCHEMA_VERSION!r}).",
                schema_version=schema_ver,
            )
        )

    phase = snapshot.get("phase")
    if not isinstance(phase, str) or phase not in VALID_PHASES:
        errors.append(
            _error(
                "unknown_phase",
                f"Invalid loop phase: {phase!r}.",
                phase=phase,
            )
        )

    generation = snapshot.get("generation")
    gen_ok = _is_non_bool_nonneg_int(generation)
    if not gen_ok:
        errors.append(
            _error(
                "invalid_generation",
                f"Invalid generation: {generation!r} (expected non-negative int).",
                generation=generation,
            )
        )
    elif previous_generation is not None:
        if not _is_non_bool_nonneg_int(previous_generation):
            errors.append(
                _error(
                    "invalid_generation",
                    f"Invalid previous_generation: {previous_generation!r} (expected non-negative int).",
                    previous_generation=previous_generation,
                )
            )
        elif generation <= previous_generation:
            errors.append(
                _error(
                    "generation_regression",
                    f"Snapshot generation must strictly increase: {previous_generation} -> {generation}.",
                    previous_generation=previous_generation,
                    generation=generation,
                )
            )

    for str_key in ("cycle_id", "updated_utc"):
        if str_key in snapshot and not isinstance(snapshot.get(str_key), str):
            errors.append(
                _error(
                    "invalid_container_type",
                    f"{str_key} must be a str.",
                    field=str_key,
                )
            )

    scar_oscillations = snapshot.get("scar_oscillations")
    if "scar_oscillations" in snapshot and (
        not isinstance(scar_oscillations, dict)
        or not all(isinstance(k, str) and isinstance(v, dict) for k, v in scar_oscillations.items())
    ):
        errors.append(
            _error(
                "invalid_container_type",
                "scar_oscillations must map str keys to dict values.",
                field="scar_oscillations",
            )
        )

    last_receipt = snapshot.get("last_transition_receipt")
    if "last_transition_receipt" in snapshot and not isinstance(last_receipt, dict):
        errors.append(
            _error(
                "invalid_container_type",
                "last_transition_receipt must be a dict.",
                field="last_transition_receipt",
            )
        )

    if "quarantined_scars" in snapshot:
        effective_phase = phase if isinstance(phase, str) else ""
        errors.extend(
            verify_quarantine_metadata(
                snapshot.get("quarantined_scars"),
                phase=effective_phase,
            )
        )

    if "history" in snapshot:
        errors.extend(verify_transition_history(snapshot.get("history")))

    if require_sha384 and digest_field in snapshot:
        digest_check = verify_snapshot_sha384(snapshot, digest_field=digest_field)
        if not digest_check["ok"]:
            errors.append(
                _error(
                    digest_check["error_code"] or "digest_error",
                    digest_check["message"],
                    expected_sha384=digest_check["expected_sha384"],
                    actual_sha384=digest_check["actual_sha384"],
                )
            )

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(errors) == 0,
        "errors": errors,
        "error_codes": [e["code"] for e in errors],
        "phase": phase,
        "generation": generation,
        "snapshot_sha384": snapshot.get(digest_field),
        "checked_utc": _utc_now_iso(),
    }


def verify_snapshot_sequence(
    snapshots: Sequence[Mapping[str, Any]],
    *,
    require_sha384: bool = True,
    digest_field: str = DIGEST_FIELD,
) -> dict[str, Any]:
    """Verify an ordered sequence of recovery snapshots for integrity and edges."""
    errors: list[dict[str, Any]] = []
    prev_gen: int | None = None
    prev_phase: str | None = None

    for idx, snap in enumerate(snapshots):
        report = verify_recovery_snapshot(
            snap,
            previous_generation=prev_gen,
            require_sha384=require_sha384,
            digest_field=digest_field,
        )
        if not report["ok"]:
            for err in report["errors"]:
                errors.append({**err, "snapshot_index": idx})

        cur_phase = report["phase"]
        cur_gen = report["generation"]
        if prev_phase is not None and isinstance(cur_phase, str):
            edge = verify_phase_transition(prev_phase, cur_phase)
            if not edge["ok"]:
                for err in edge["errors"]:
                    errors.append({**err, "snapshot_index": idx})

        if _is_non_bool_nonneg_int(cur_gen):
            prev_gen = cur_gen
        if isinstance(cur_phase, str) and cur_phase in VALID_PHASES:
            prev_phase = cur_phase

    return {
        "schema_version": SCHEMA_VERSION,
        "ok": len(errors) == 0,
        "total_snapshots": len(snapshots),
        "errors": errors,
        "error_codes": [e["code"] for e in errors],
        "checked_utc": _utc_now_iso(),
    }


__all__ = [
    "ALLOWED_PHASE_TRANSITIONS",
    "DIGEST_FIELD",
    "REQUIRED_QUARANTINE_ENTRY_KEYS",
    "REQUIRED_SNAPSHOT_KEYS",
    "SCHEMA_VERSION",
    "SHA384_HEX_LEN",
    "build_recovery_snapshot",
    "canonical_json_bytes",
    "compute_snapshot_sha384",
    "is_valid_sha384_hex",
    "sha384_canonical_json",
    "verify_phase_transition",
    "verify_quarantine_metadata",
    "verify_recovery_snapshot",
    "verify_snapshot_sequence",
    "verify_snapshot_sha384",
    "verify_transition_history",
]
