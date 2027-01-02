"""Autonomous RSI loop state machine with CAS persistence and anti-pendulum quarantine.

Pure Python 3.10+ stdlib. Persists `.ops/rsi/loop_state.json` using atomic
compare-and-swap (CAS) generation checks and quarantines corrupt state files
without losing forensic evidence.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import tempfile
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = os.environ.get("FRACTALPUS_JEV_MODEL_SLUG", "")


class RSILoopPhase:
    """Canonical phases of the autonomous RSI state machine."""

    OBSERVE: str = "OBSERVE"
    DIAGNOSE: str = "DIAGNOSE"
    DISPATCH: str = "DISPATCH"
    CI_VERIFY: str = "CI_VERIFY"
    AUTO_RELEASE: str = "AUTO_RELEASE"
    CANARY_HOTSWAP: str = "CANARY_HOTSWAP"
    DELTA_MEASURE: str = "DELTA_MEASURE"
    AUTO_RETIRE: str = "AUTO_RETIRE"
    QUARANTINE: str = "QUARANTINE"


VALID_PHASES: frozenset[str] = frozenset(
    {
        RSILoopPhase.OBSERVE,
        RSILoopPhase.DIAGNOSE,
        RSILoopPhase.DISPATCH,
        RSILoopPhase.CI_VERIFY,
        RSILoopPhase.AUTO_RELEASE,
        RSILoopPhase.CANARY_HOTSWAP,
        RSILoopPhase.DELTA_MEASURE,
        RSILoopPhase.AUTO_RETIRE,
        RSILoopPhase.QUARANTINE,
    }
)

SCHEMA_VERSION: str = "rsi_loop_state.v1"
DEFAULT_LOOP_STATE_REL_PATH: Path = Path(".ops") / "rsi" / "loop_state.json"
BACKOFF_SCHEDULE_SECONDS: tuple[int, ...] = (900, 3600, 14400)
OSCILLATION_WINDOW_SECONDS: float = 86400.0
OSCILLATION_QUARANTINE_THRESHOLD: int = 2
JEV_TRIAGE_MODEL_SLUG: str = MODEL_SLUG_JEV_1_16_0


class StateGenerationConflictError(RuntimeError):
    """Raised when a CAS write detects a generation mismatch on disk."""


def _utc_iso(ts: float | None = None) -> str:
    dt = (
        datetime.fromtimestamp(ts, tz=timezone.utc)
        if ts is not None
        else datetime.now(timezone.utc)
    )
    return dt.isoformat().replace("+00:00", "Z")


def _scar_key(scar_fingerprint: str, touched_glob: str) -> str:
    return f"{scar_fingerprint}::{touched_glob}"


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> None:
    if not isinstance(payload, Mapping):
        raise TypeError("loop state payload must be a JSON object")
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}_",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _require_finite_number(value: Any, *, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Invalid {name}: {value!r} (expected finite number)")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"Invalid {name}: {value!r} (must be finite)")
    return out


def _require_non_bool_nonneg_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Invalid {name}: {value!r} (expected non-negative int)")
    return value


@dataclass
class RSILoopStateV1:
    """Versioned autonomous RSI loop state persisted to `.ops/rsi/loop_state.json`."""

    schema_version: str = SCHEMA_VERSION
    generation: int = 0
    phase: str = RSILoopPhase.OBSERVE
    cycle_id: str = ""
    updated_utc: str = ""
    scar_oscillations: dict[str, dict[str, Any]] = field(default_factory=dict)
    quarantined_scars: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_transition_receipt: dict[str, Any] = field(default_factory=dict)
    history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "generation": int(self.generation),
            "phase": self.phase,
            "cycle_id": self.cycle_id,
            "updated_utc": self.updated_utc,
            "scar_oscillations": dict(self.scar_oscillations),
            "quarantined_scars": dict(self.quarantined_scars),
            "last_transition_receipt": dict(self.last_transition_receipt),
            "history": list(self.history),
        }

    def to_recovery_snapshot(self) -> dict[str, Any]:
        """Return a crash-safe recovery snapshot sealed with canonical SHA-384."""
        from fractalpus.rsi.autonomous_loop_state_verifier import (
            build_recovery_snapshot,
        )

        return build_recovery_snapshot(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RSILoopStateV1:
        if not isinstance(data, Mapping):
            raise TypeError("loop state payload must be a JSON object")

        schema_version = data.get("schema_version")
        if schema_version != SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported schema_version: {schema_version!r} (expected {SCHEMA_VERSION!r})"
            )

        phase = data.get("phase")
        if not isinstance(phase, str) or phase not in VALID_PHASES:
            raise ValueError(f"Invalid loop phase: {phase!r}")

        generation = _require_non_bool_nonneg_int(data.get("generation"), name="generation")

        scar_oscillations = data.get("scar_oscillations", {})
        quarantined_scars = data.get("quarantined_scars", {})
        last_transition_receipt = data.get("last_transition_receipt", {})
        history = data.get("history", [])

        if not isinstance(scar_oscillations, dict):
            raise TypeError("scar_oscillations must be a dict")
        if not all(isinstance(k, str) and isinstance(v, dict) for k, v in scar_oscillations.items()):
            raise TypeError("scar_oscillations entries must map str keys to dict values")
        if not isinstance(quarantined_scars, dict):
            raise TypeError("quarantined_scars must be a dict")
        if not all(isinstance(k, str) and isinstance(v, dict) for k, v in quarantined_scars.items()):
            raise TypeError("quarantined_scars entries must map str keys to dict values")
        if not isinstance(last_transition_receipt, dict):
            raise TypeError("last_transition_receipt must be a dict")
        if not isinstance(history, list):
            raise TypeError("history must be a list")
        if not all(isinstance(item, dict) for item in history):
            raise TypeError("history entries must be dicts")

        cycle_id = data.get("cycle_id", "")
        if cycle_id is None or not isinstance(cycle_id, str):
            raise TypeError(f"cycle_id must be a str, got {type(cycle_id).__name__}")
        updated_utc = data.get("updated_utc", "")
        if updated_utc is None or not isinstance(updated_utc, str):
            raise TypeError(f"updated_utc must be a str, got {type(updated_utc).__name__}")

        return cls(
            schema_version=schema_version,
            generation=generation,
            phase=phase,
            cycle_id=cycle_id,
            updated_utc=updated_utc,
            scar_oscillations=dict(scar_oscillations),
            quarantined_scars=dict(quarantined_scars),
            last_transition_receipt=dict(last_transition_receipt),
            history=list(history),
        )


def quarantine_corrupt_state(
    path: Path | str,
    *,
    reason: str,
    quarantine_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Move or copy a corrupt state file to a timestamped quarantine path."""
    src = Path(path)
    ts_str = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    quarantined_utc = _utc_iso()

    if quarantine_dir is not None:
        dest_dir = Path(quarantine_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f"{src.name}.corrupt.{ts_str}.quarantine"
    else:
        dest = src.parent / f"{src.name}.corrupt.{ts_str}.quarantine"

    moved = False
    if src.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(src, dest)
            moved = True
        except OSError:
            shutil.copy2(src, dest)
            try:
                src.unlink(missing_ok=True)
            except OSError:
                pass
            moved = True

    return {
        "status": "quarantined" if moved else "missing",
        "original_path": str(src),
        "quarantine_path": str(dest),
        "reason": str(reason),
        "quarantined_utc": quarantined_utc,
    }


def load_loop_state(
    path: Path | str,
    *,
    quarantine_dir: Path | str | None = None,
) -> tuple[RSILoopStateV1, dict[str, Any] | None]:
    """Load loop state from disk, quarantining corrupt files and returning fresh state."""
    target = Path(path)
    if not target.exists():
        return RSILoopStateV1(), None

    try:
        raw_text = target.read_text(encoding="utf-8")
        raw_data = json.loads(raw_text)
        state = RSILoopStateV1.from_dict(raw_data)
        return state, None
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        receipt = quarantine_corrupt_state(
            target,
            reason=f"{type(exc).__name__}: {exc}",
            quarantine_dir=quarantine_dir,
        )
        return RSILoopStateV1(), receipt


def save_loop_state_cas(
    state: RSILoopStateV1,
    path: Path | str,
    *,
    expected_generation: int | None = None,
) -> RSILoopStateV1:
    """Persist ``state`` atomically with compare-and-swap generation validation."""
    if not isinstance(state, RSILoopStateV1):
        raise TypeError("state must be an RSILoopStateV1 instance")
    target = Path(path)
    if expected_generation is None:
        expected = state.generation
    else:
        if isinstance(expected_generation, bool) or not isinstance(expected_generation, int):
            raise ValueError(f"Invalid expected_generation: {expected_generation!r}")
        expected = expected_generation
    if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
        raise ValueError(f"Invalid expected_generation: {expected!r}")
    if state.phase not in VALID_PHASES:
        raise ValueError(f"Invalid loop phase: {state.phase!r}")
    effective_schema = state.schema_version or SCHEMA_VERSION
    if effective_schema != SCHEMA_VERSION:
        raise ValueError(
            f"Unsupported schema_version: {effective_schema!r} (expected {SCHEMA_VERSION!r})"
        )

    if target.exists():
        try:
            on_disk_raw = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            raise StateGenerationConflictError(
                f"Cannot verify on-disk generation for {target}: {type(exc).__name__}: {exc}"
            ) from exc
        if not isinstance(on_disk_raw, Mapping):
            raise StateGenerationConflictError(
                f"Cannot verify on-disk generation for {target}: payload is not a JSON object"
            )
        on_disk_gen = on_disk_raw.get("generation")
        if isinstance(on_disk_gen, bool) or not isinstance(on_disk_gen, int) or on_disk_gen < 0:
            raise StateGenerationConflictError(
                f"Cannot verify on-disk generation for {target}: invalid generation {on_disk_gen!r}"
            )
        if on_disk_gen != expected:
            raise StateGenerationConflictError(
                f"Generation conflict for {target}: expected {expected}, found {on_disk_gen!r}"
            )
    elif expected != 0:
        raise StateGenerationConflictError(
            f"Generation conflict for {target}: expected {expected}, but state file does not exist"
        )

    next_state = RSILoopStateV1(
        schema_version=effective_schema,
        generation=expected + 1,
        phase=state.phase,
        cycle_id=state.cycle_id,
        updated_utc=_utc_iso(),
        scar_oscillations=dict(state.scar_oscillations),
        quarantined_scars=dict(state.quarantined_scars),
        last_transition_receipt=dict(state.last_transition_receipt),
        history=list(state.history),
    )
    _atomic_write_json(target, next_state.to_dict())
    return next_state


def advance_loop_state(
    path: Path | str,
    *,
    next_phase: str,
    cycle_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> RSILoopStateV1:
    """Load, validate, advance to ``next_phase``, and CAS-persist the loop state."""
    if next_phase not in VALID_PHASES:
        raise ValueError(f"Invalid next_phase: {next_phase!r}")

    target = Path(path)
    state, quarantine_receipt = load_loop_state(target)
    prev_phase = state.phase
    now_iso = _utc_iso()

    if cycle_id is not None:
        state.cycle_id = str(cycle_id)

    transition_receipt: dict[str, Any] = {
        "from_phase": prev_phase,
        "to_phase": next_phase,
        "cycle_id": state.cycle_id,
        "timestamp_utc": now_iso,
        "jev_model_slug": JEV_TRIAGE_MODEL_SLUG,
    }
    if detail is not None:
        if not isinstance(detail, Mapping):
            raise TypeError("detail must be a mapping when provided")
        transition_receipt["detail"] = dict(detail)
    if quarantine_receipt is not None:
        transition_receipt["quarantine_receipt"] = quarantine_receipt

    state.phase = next_phase
    state.last_transition_receipt = transition_receipt
    state.history.append(transition_receipt)
    return save_loop_state_cas(state, target, expected_generation=state.generation)


def record_scar_oscillation(
    state: RSILoopStateV1,
    *,
    scar_fingerprint: str,
    touched_glob: str,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Record a scar oscillation event and quarantine if >= 2 oscillations occur in 24h."""
    if not isinstance(scar_fingerprint, str) or not scar_fingerprint.strip():
        raise ValueError("scar_fingerprint must be a non-empty string")
    if not isinstance(touched_glob, str) or not touched_glob.strip():
        raise ValueError("touched_glob must be a non-empty string")
    ts = (
        float(time.time())
        if now_ts is None
        else _require_finite_number(now_ts, name="now_ts")
    )
    key = _scar_key(scar_fingerprint, touched_glob)
    window_start = ts - OSCILLATION_WINDOW_SECONDS

    existing = state.scar_oscillations.get(key)
    raw_timestamps = (
        existing.get("timestamps", [])
        if isinstance(existing, Mapping) and isinstance(existing.get("timestamps", []), list)
        else []
    )
    recent_timestamps: list[float] = []
    for raw_t in raw_timestamps:
        if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)):
            continue
        t_val = float(raw_t)
        if math.isfinite(t_val) and t_val >= window_start:
            recent_timestamps.append(t_val)
    recent_timestamps.append(ts)

    oscillation_count_24h = len(recent_timestamps)
    record: dict[str, Any] = {
        "scar_fingerprint": scar_fingerprint,
        "touched_glob": touched_glob,
        "timestamps": recent_timestamps,
        "oscillation_count_24h": oscillation_count_24h,
        "last_seen_ts": ts,
        "last_seen_utc": _utc_iso(ts),
    }
    state.scar_oscillations[key] = record

    quarantined = False
    backoff_seconds = 0
    quarantine_until_ts: float | None = None
    if oscillation_count_24h >= OSCILLATION_QUARANTINE_THRESHOLD:
        prev_q = state.quarantined_scars.get(key)
        raw_prev_count = prev_q.get("quarantine_count", 0) if isinstance(prev_q, Mapping) else 0
        prev_count = (
            raw_prev_count
            if not isinstance(raw_prev_count, bool)
            and isinstance(raw_prev_count, int)
            and raw_prev_count >= 0
            else 0
        )
        backoff_idx = min(prev_count, len(BACKOFF_SCHEDULE_SECONDS) - 1)
        backoff_seconds = int(BACKOFF_SCHEDULE_SECONDS[backoff_idx])
        quarantine_until_ts = ts + backoff_seconds
        state.quarantined_scars[key] = {
            "scar_fingerprint": scar_fingerprint,
            "touched_glob": touched_glob,
            "quarantine_count": prev_count + 1,
            "backoff_seconds": backoff_seconds,
            "quarantined_at_ts": ts,
            "quarantined_at_utc": _utc_iso(ts),
            "quarantine_until_ts": quarantine_until_ts,
            "quarantine_until_utc": _utc_iso(quarantine_until_ts),
            "oscillation_count_24h": oscillation_count_24h,
        }
        state.phase = RSILoopPhase.QUARANTINE
        quarantined = True

    return {
        "key": key,
        "oscillation_count_24h": oscillation_count_24h,
        "quarantined": quarantined,
        "backoff_seconds": backoff_seconds,
        "quarantine_until_ts": quarantine_until_ts,
    }


def is_scar_quarantined(
    state: RSILoopStateV1,
    *,
    scar_fingerprint: str,
    touched_glob: str,
    now_ts: float | None = None,
) -> bool:
    """Return ``True`` if ``(scar_fingerprint, touched_glob)`` is currently quarantined."""
    ts = (
        float(time.time())
        if now_ts is None
        else _require_finite_number(now_ts, name="now_ts")
    )
    key = _scar_key(scar_fingerprint, touched_glob)
    entry = state.quarantined_scars.get(key)
    if not isinstance(entry, Mapping):
        return False
    until_ts = entry.get("quarantine_until_ts")
    if (
        until_ts is None
        or isinstance(until_ts, bool)
        or not isinstance(until_ts, (int, float))
    ):
        return False
    until_val = float(until_ts)
    if not math.isfinite(until_val):
        return False
    return ts < until_val


__all__ = [
    "BACKOFF_SCHEDULE_SECONDS",
    "DEFAULT_LOOP_STATE_REL_PATH",
    "JEV_TRIAGE_MODEL_SLUG",
    "MODEL_SLUG_JEV_1_16_0",
    "OSCILLATION_QUARANTINE_THRESHOLD",
    "OSCILLATION_WINDOW_SECONDS",
    "SCHEMA_VERSION",
    "VALID_PHASES",
    "RSILoopPhase",
    "RSILoopStateV1",
    "StateGenerationConflictError",
    "advance_loop_state",
    "is_scar_quarantined",
    "load_loop_state",
    "quarantine_corrupt_state",
    "record_scar_oscillation",
    "save_loop_state_cas",
]
