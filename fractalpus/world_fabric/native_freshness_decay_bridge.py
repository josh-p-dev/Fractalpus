"""Pure-stdlib Python bridge for the Pure-Blood S0 ``freshness_decay_s0`` scorer.

Delegates adaptive freshness decay scoring for cached visual grounding entries
to the native ``freshness_decay_s0`` binary when present, and falls back
gracefully to an exact-parity stdlib implementation otherwise.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_BIN_NAME = "freshness_decay_s0.exe" if sys.platform == "win32" else "freshness_decay_s0"

_DECISION_HIT_FRESH = "hit_fresh"
_DECISION_VERIFY_GEAR1 = "verify_gear1"
_DECISION_EVICT_STALE = "evict_stale"

_DEFAULT_SOURCE_WEIGHTS: dict[str, float] = {
    "jev": 1.0,
    "uia": 0.92,
    "som": 0.88,
}


def _find_native_binary() -> str | None:
    """Locate a prebuilt ``freshness_decay_s0`` executable without filesystem crawling."""
    env_override = os.environ.get("FRACTALPUS_FRESHNESS_DECAY_S0_BIN")
    if env_override and Path(env_override).is_file():
        return env_override

    on_path = shutil.which("freshness_decay_s0")
    if on_path:
        return on_path

    repo_root = Path(__file__).resolve().parents[2]
    candidate = repo_root / "fractalpus-native" / "freshness_decay_s0" / "build" / _BIN_NAME
    if candidate.is_file():
        return str(candidate)
    return None


def _fail(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "backend": "python_stdlib_fallback",
        "decision": _DECISION_EVICT_STALE,
        "effective_confidence": 0.0,
        "base_confidence": 0.0,
        "source_weight": 0.0,
        "age_factor": 0.0,
        "pixel_penalty": 0.0,
        "focus_penalty": 0.0,
        "input_penalty": 0.0,
        "elapsed_seconds": 0.0,
        "reason": "",
        "error": error,
    }


def _parse_finite_float(name: str, value: Any) -> float:
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite float, got {value!r}")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return numeric


def _clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def _parse_non_negative_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be a non-negative int, got {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def score_freshness_decay_stdlib(payload: dict[str, Any]) -> dict[str, Any]:
    """Exact-parity pure-stdlib fallback for ``freshness_decay_s0 score``."""
    try:
        base_confidence = _clamp01(
            _parse_finite_float("base_confidence", payload.get("base_confidence", 0.0))
        )
        source_raw = str(payload.get("source", "jev") or "jev").strip().lower()
        default_source_weight = _clamp01(
            _parse_finite_float(
                "default_source_weight", payload.get("default_source_weight", 0.80)
            )
        )
        source_weights_raw = payload.get("source_weights")
        if isinstance(source_weights_raw, Mapping):
            source_weights = {
                str(k).strip().lower(): _clamp01(
                    _parse_finite_float(f"source_weights.{k}", v)
                )
                for k, v in source_weights_raw.items()
            }
        else:
            source_weights = dict(_DEFAULT_SOURCE_WEIGHTS)

        source_weight_override = payload.get("source_weight")
        if source_weight_override is not None:
            source_weight = _clamp01(
                _parse_finite_float("source_weight", source_weight_override)
            )
        else:
            source_weight = source_weights.get(source_raw, default_source_weight)

        half_life_seconds = _parse_finite_float(
            "half_life_seconds", payload.get("half_life_seconds", 30.0)
        )
        if half_life_seconds <= 0.0:
            return _fail(
                f"half_life_seconds must be > 0.0, got {half_life_seconds!r}"
            )

        pixel_decay_rate = _parse_finite_float(
            "pixel_decay_rate", payload.get("pixel_decay_rate", 2.0)
        )
        if pixel_decay_rate < 0.0:
            return _fail(f"pixel_decay_rate must be >= 0.0, got {pixel_decay_rate!r}")

        focus_decay_rate = _parse_finite_float(
            "focus_decay_rate", payload.get("focus_decay_rate", 0.35)
        )
        if focus_decay_rate < 0.0:
            return _fail(f"focus_decay_rate must be >= 0.0, got {focus_decay_rate!r}")

        input_decay_rate = _parse_finite_float(
            "input_decay_rate", payload.get("input_decay_rate", 0.55)
        )
        if input_decay_rate < 0.0:
            return _fail(f"input_decay_rate must be >= 0.0, got {input_decay_rate!r}")

        fresh_threshold = _clamp01(
            _parse_finite_float("fresh_threshold", payload.get("fresh_threshold", 0.78))
        )
        verify_threshold = _clamp01(
            _parse_finite_float("verify_threshold", payload.get("verify_threshold", 0.42))
        )
        if fresh_threshold < verify_threshold:
            return _fail(
                f"fresh_threshold ({fresh_threshold}) must be >= verify_threshold ({verify_threshold})"
            )

        pixel_evict_threshold = _clamp01(
            _parse_finite_float(
                "pixel_evict_threshold", payload.get("pixel_evict_threshold", 0.45)
            )
        )
        pixel_verify_threshold = _clamp01(
            _parse_finite_float(
                "pixel_verify_threshold", payload.get("pixel_verify_threshold", 0.02)
            )
        )
        if pixel_evict_threshold < pixel_verify_threshold:
            return _fail(
                f"pixel_evict_threshold ({pixel_evict_threshold}) must be >= "
                f"pixel_verify_threshold ({pixel_verify_threshold})"
            )

        focus_evict_threshold = _parse_non_negative_int(
            "focus_evict_threshold", payload.get("focus_evict_threshold", 3)
        )
        input_evict_threshold = _parse_non_negative_int(
            "input_evict_threshold", payload.get("input_evict_threshold", 2)
        )

        pixel_delta_magnitude = _clamp01(
            _parse_finite_float(
                "pixel_delta_magnitude", payload.get("pixel_delta_magnitude", 0.0)
            )
        )
        focus_transitions = _parse_non_negative_int(
            "focus_transitions", payload.get("focus_transitions", 0)
        )
        input_mutations = _parse_non_negative_int(
            "input_mutations", payload.get("input_mutations", 0)
        )

        elapsed_raw = payload.get("elapsed_seconds")
        now_ts_raw = payload.get("now_ts")
        cached_at_raw = payload.get("cached_at", 0.0)
        if elapsed_raw is not None:
            elapsed_seconds = _parse_finite_float("elapsed_seconds", elapsed_raw)
            if elapsed_seconds < 0.0:
                return _fail(
                    f"elapsed_seconds must be >= 0.0, got {elapsed_seconds!r}"
                )
        elif now_ts_raw is not None:
            now_ts = _parse_finite_float("now_ts", now_ts_raw)
            cached_at = _parse_finite_float("cached_at", cached_at_raw)
            if now_ts < 0.0 or cached_at < 0.0:
                return _fail("now_ts and cached_at must be >= 0.0")
            if now_ts < cached_at:
                return _fail(
                    f"now_ts ({now_ts}) must be >= cached_at ({cached_at})"
                )
            elapsed_seconds = now_ts - cached_at
        else:
            elapsed_seconds = 0.0

        entry_epoch_raw = payload.get("entry_epoch")
        current_epoch_raw = payload.get("current_epoch")
        entry_epoch = (
            _parse_non_negative_int("entry_epoch", entry_epoch_raw)
            if entry_epoch_raw is not None
            else None
        )
        current_epoch = (
            _parse_non_negative_int("current_epoch", current_epoch_raw)
            if current_epoch_raw is not None
            else None
        )
        if entry_epoch is not None and current_epoch is not None:
            if entry_epoch > current_epoch:
                return _fail(
                    f"entry_epoch ({entry_epoch}) must be <= current_epoch ({current_epoch})"
                )
            if entry_epoch < current_epoch:
                return {
                    "ok": True,
                    "backend": "python_stdlib_fallback",
                    "decision": _DECISION_EVICT_STALE,
                    "effective_confidence": 0.0,
                    "base_confidence": base_confidence,
                    "source_weight": source_weight,
                    "age_factor": 0.0,
                    "pixel_penalty": 0.0,
                    "focus_penalty": 0.0,
                    "input_penalty": 0.0,
                    "elapsed_seconds": 0.0,
                    "reason": "stale_epoch",
                    "error": "",
                }
    except (TypeError, ValueError) as exc:
        return _fail(str(exc))

    age_factor = 0.5 ** (elapsed_seconds / half_life_seconds)

    pixel_factor = math.exp(-pixel_decay_rate * pixel_delta_magnitude)
    pixel_penalty = _clamp01(1.0 - pixel_factor)

    focus_factor = math.exp(-focus_decay_rate * focus_transitions)
    focus_penalty = _clamp01(1.0 - focus_factor)

    input_factor = math.exp(-input_decay_rate * input_mutations)
    input_penalty = _clamp01(1.0 - input_factor)

    effective_confidence = _clamp01(
        base_confidence
        * source_weight
        * age_factor
        * (1.0 - pixel_penalty)
        * (1.0 - focus_penalty)
        * (1.0 - input_penalty)
    )

    reasons: list[str] = []
    if pixel_delta_magnitude >= pixel_evict_threshold:
        reasons.append("pixel_delta_evict_threshold")
    if focus_transitions >= focus_evict_threshold:
        reasons.append("focus_evict_threshold")
    if input_mutations >= input_evict_threshold:
        reasons.append("input_evict_threshold")
    if effective_confidence < verify_threshold:
        reasons.append("below_verify_threshold")

    if reasons:
        decision = _DECISION_EVICT_STALE
        reason = ",".join(reasons)
    elif (
        effective_confidence >= fresh_threshold
        and pixel_delta_magnitude < pixel_verify_threshold
        and focus_transitions == 0
        and input_mutations == 0
    ):
        decision = _DECISION_HIT_FRESH
        reason = "fresh_and_stable"
    else:
        decision = _DECISION_VERIFY_GEAR1
        reason_parts: list[str] = []
        if pixel_delta_magnitude >= pixel_verify_threshold:
            reason_parts.append("pixel_perturbation")
        if focus_transitions > 0:
            reason_parts.append("focus_transition")
        if input_mutations > 0:
            reason_parts.append("input_mutation")
        if effective_confidence < fresh_threshold:
            reason_parts.append("below_fresh_threshold")
        reason = ",".join(reason_parts) if reason_parts else "verify_recommended"

    return {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "decision": decision,
        "effective_confidence": effective_confidence,
        "base_confidence": base_confidence,
        "source_weight": source_weight,
        "age_factor": age_factor,
        "pixel_penalty": pixel_penalty,
        "focus_penalty": focus_penalty,
        "input_penalty": input_penalty,
        "elapsed_seconds": elapsed_seconds,
        "reason": reason,
        "error": "",
    }


def score_freshness_decay(
    payload: dict[str, Any],
    *,
    prefer_native: bool = True,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Score adaptive freshness decay for a single cached grounding entry.

    Uses the native Pure-Blood S0 ``freshness_decay_s0`` binary when available
    and ``prefer_native`` is True; falls back seamlessly to pure stdlib.
    """
    if prefer_native:
        binary = _find_native_binary()
        if binary is not None:
            try:
                proc = subprocess.run(
                    [binary, "score"],
                    input=json.dumps(payload, separators=(",", ":")),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and parsed.get("ok") is True:
                        return parsed
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                pass
    return score_freshness_decay_stdlib(payload)


def evaluate_entry_freshness(
    entry: Any,
    signals: Any | None = None,
    *,
    policy: Any | None = None,
    now_ts: float | None = None,
    current_epoch: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Convert ``CachedGroundingEntry`` / signals / policy into a payload and score it."""
    if policy is None:
        from fractalpus.world_fabric.freshness_decay import FreshnessPolicy

        active_policy = FreshnessPolicy()
    else:
        active_policy = policy

    payload: dict[str, Any] = {
        "entry_id": entry.entry_id,
        "label": entry.label,
        "base_confidence": entry.base_confidence,
        "source": entry.source,
        "cached_at": entry.cached_at,
        "source_weight": active_policy.resolve_source_weight(entry.source),
        "half_life_seconds": active_policy.half_life_seconds,
        "pixel_decay_rate": active_policy.pixel_decay_rate,
        "focus_decay_rate": active_policy.focus_decay_rate,
        "input_decay_rate": active_policy.input_decay_rate,
        "fresh_threshold": active_policy.fresh_threshold,
        "verify_threshold": active_policy.verify_threshold,
        "pixel_evict_threshold": active_policy.pixel_evict_threshold,
        "pixel_verify_threshold": active_policy.pixel_verify_threshold,
        "focus_evict_threshold": active_policy.focus_evict_threshold,
        "input_evict_threshold": active_policy.input_evict_threshold,
        "default_source_weight": active_policy.default_source_weight,
        "source_weights": dict(active_policy.source_weights),
    }

    if signals is not None:
        payload["pixel_delta_magnitude"] = signals.pixel_delta_magnitude
        payload["focus_transitions"] = signals.focus_transitions
        payload["input_mutations"] = signals.input_mutations
        if signals.elapsed_seconds is not None:
            payload["elapsed_seconds"] = signals.elapsed_seconds
    else:
        payload["pixel_delta_magnitude"] = 0.0
        payload["focus_transitions"] = 0
        payload["input_mutations"] = 0

    if now_ts is not None:
        payload["now_ts"] = now_ts

    entry_epoch = getattr(entry, "epoch", None)
    if entry_epoch is not None:
        payload["entry_epoch"] = entry_epoch
    if current_epoch is not None:
        payload["current_epoch"] = current_epoch

    return score_freshness_decay(payload, prefer_native=prefer_native)


def _fail_half_life(error: str) -> dict[str, Any]:
    return {
        "ok": False,
        "backend": "python_stdlib_fallback",
        "decision": "",
        "effective_confidence": 0.0,
        "base_confidence": 0.0,
        "source_weight": 0.0,
        "age_factor": 0.0,
        "half_lives_elapsed": 0.0,
        "elapsed_seconds": 0.0,
        "half_life_seconds": 0.0,
        "reason": "",
        "error": error,
    }


def evaluate_half_life_decay_stdlib(payload: dict[str, Any]) -> dict[str, Any]:
    """Exact-parity pure-stdlib fallback for ``freshness_decay_s0 half-life``."""
    try:
        base_confidence = _parse_finite_float(
            "base_confidence", payload.get("base_confidence", 0.0)
        )
        source_weight = _parse_finite_float(
            "source_weight", payload.get("source_weight", 1.0)
        )
        elapsed_seconds = _parse_finite_float(
            "elapsed_seconds", payload.get("elapsed_seconds", 0.0)
        )
        half_life_seconds = _parse_finite_float(
            "half_life_seconds", payload.get("half_life_seconds", 30.0)
        )
        fresh_threshold = _parse_finite_float(
            "fresh_threshold", payload.get("fresh_threshold", 0.78)
        )
        verify_threshold = _parse_finite_float(
            "verify_threshold", payload.get("verify_threshold", 0.42)
        )
    except (TypeError, ValueError):
        return _fail_half_life("non_finite_numeric_field")

    if half_life_seconds <= 0.0:
        return _fail_half_life("invalid_half_life")
    if elapsed_seconds < 0.0:
        return _fail_half_life("negative_elapsed_seconds")

    base_confidence = _clamp01(base_confidence)
    source_weight = _clamp01(source_weight)
    fresh_threshold = _clamp01(fresh_threshold)
    verify_threshold = _clamp01(verify_threshold)

    if fresh_threshold < verify_threshold:
        return _fail_half_life("fresh_below_verify_threshold")

    half_lives_elapsed = elapsed_seconds / half_life_seconds
    age_factor = (
        1.0
        if elapsed_seconds <= 0.0
        else math.exp(-(math.log(2.0) * elapsed_seconds) / half_life_seconds)
    )
    effective_confidence = _clamp01(base_confidence * source_weight * age_factor)

    if effective_confidence < verify_threshold:
        decision = _DECISION_EVICT_STALE
        reason = "below_verify_threshold"
    elif effective_confidence >= fresh_threshold:
        decision = _DECISION_HIT_FRESH
        reason = "fresh_and_stable"
    else:
        decision = _DECISION_VERIFY_GEAR1
        reason = "below_fresh_threshold"

    return {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "decision": decision,
        "effective_confidence": effective_confidence,
        "base_confidence": base_confidence,
        "source_weight": source_weight,
        "age_factor": age_factor,
        "half_lives_elapsed": half_lives_elapsed,
        "elapsed_seconds": elapsed_seconds,
        "half_life_seconds": half_life_seconds,
        "reason": reason,
        "error": "",
    }


def evaluate_half_life_decay(
    payload: dict[str, Any],
    *,
    prefer_native: bool = True,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Evaluate pure freshness-decay half-life via Pure-Blood S0 with stdlib parity fallback."""
    if prefer_native:
        binary = _find_native_binary()
        if binary is not None:
            try:
                proc = subprocess.run(
                    [binary, "half-life"],
                    input=json.dumps(payload, separators=(",", ":")),
                    capture_output=True,
                    text=True,
                    timeout=timeout_s,
                    check=False,
                    creationflags=_CREATE_NO_WINDOW,
                )
                if proc.stdout.strip():
                    parsed = json.loads(proc.stdout)
                    if isinstance(parsed, dict) and "ok" in parsed:
                        return parsed
            except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
                pass
    return evaluate_half_life_decay_stdlib(payload)
