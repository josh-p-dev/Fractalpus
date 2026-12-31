"""Pure-stdlib Python bridge for the Pure-Blood S0 ``pheromone_decay_s0`` kernel.

Discovers the compiled native binary (without hardcoded machine paths), invokes
it with ``CREATE_NO_WINDOW`` on Windows, and falls back to exact pure-Python
half-life decay math whenever the native binary is absent or disabled.
"""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_DECAY_BIN_ENV: str = "FRACTALPUS_PHEROMONE_DECAY_S0_BIN"
_NATIVE_OPT_OUT_TRUTHY: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_REL_CANDIDATES: tuple[str, ...] = (
    "fractalpus-native/pheromone_decay_s0/target/release",
    "fractalpus-native/pheromone_decay_s0/target/debug",
)
_PLUGIN_ROOT: Path = Path(__file__).resolve().parents[2]
_WIN32_NO_WINDOW: int = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _binary_filenames() -> tuple[str, ...]:
    if os.name == "nt":
        return ("pheromone_decay_s0.exe", "pheromone_decay_s0")
    return ("pheromone_decay_s0", "pheromone_decay_s0.exe")


def resolve_pheromone_decay_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the compiled ``pheromone_decay_s0`` binary, or return ``None``."""
    if (
        os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        in _NATIVE_OPT_OUT_TRUTHY
    ):
        return None

    env_override = os.environ.get(_DECAY_BIN_ENV)
    if env_override is not None:
        stripped = env_override.strip()
        if not stripped:
            return None
        candidate = Path(stripped).expanduser()
        if candidate.is_file():
            try:
                return candidate.resolve()
            except OSError:
                return candidate
        return None

    roots: list[Path] = []
    if repo_root is not None:
        roots.append(Path(repo_root))
    if _PLUGIN_ROOT not in roots:
        roots.append(_PLUGIN_ROOT)

    for root in roots:
        for rel_dir in _REL_CANDIDATES:
            for filename in _binary_filenames():
                candidate = root / rel_dir / filename
                if candidate.is_file():
                    try:
                        return candidate.resolve()
                    except OSError:
                        return candidate

    return None


def _require_finite_float(raw: Any, field_name: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise TypeError(f"{field_name} must be a finite number, got {raw!r}")
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"{field_name} must be finite, got {raw!r}")
    return value


def _normalize_entry(entry: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise TypeError(f"entry must be a dict, got {type(entry).__name__}")
    entry_id = str(entry.get("id", "")).strip()
    if not entry_id:
        raise ValueError("entry id must be non-empty")
    kind = str(entry.get("kind", "")).strip()
    if not kind:
        raise ValueError("entry kind must be non-empty")
    weight = _require_finite_float(entry.get("weight"), "weight")
    age_s = _require_finite_float(entry.get("age_s"), "age_s")
    half_life_s = _require_finite_float(entry.get("half_life_s"), "half_life_s")
    if half_life_s <= 0.0:
        raise ValueError(f"half_life_s must be positive, got {half_life_s!r}")
    floor_threshold = _require_finite_float(entry.get("floor_threshold", 0.0), "floor_threshold")
    return {
        "id": entry_id,
        "kind": kind,
        "weight": weight,
        "age_s": age_s,
        "half_life_s": half_life_s,
        "floor_threshold": floor_threshold,
    }


def _decay_weight(weight: float, age_s: float, half_life_s: float) -> float:
    if age_s <= 0.0:
        return weight
    return weight * math.exp(-(math.log(2.0) * age_s) / half_life_s)


def evaluate_decay_batch_python(entries: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Exact pure-stdlib Python half-life evaporation batch evaluator."""
    evaluated = 0
    pruned = 0
    active: list[dict[str, Any]] = []

    for raw in entries:
        norm = _normalize_entry(raw)
        evaluated += 1
        decayed = _decay_weight(norm["weight"], norm["age_s"], norm["half_life_s"])
        if decayed < norm["floor_threshold"]:
            pruned += 1
            continue
        active.append(
            {
                "id": norm["id"],
                "kind": norm["kind"],
                "weight": norm["weight"],
                "decayed_weight": decayed,
                "age_s": norm["age_s"],
                "half_life_s": norm["half_life_s"],
                "floor_threshold": norm["floor_threshold"],
            }
        )

    active.sort(key=lambda item: (-item["decayed_weight"], item["id"]))
    return {
        "ok": True,
        "engine": "python_fallback",
        "evaluated": evaluated,
        "pruned": pruned,
        "active": active,
        "error": "",
    }


def evaluate_decay_batch(
    entries: Sequence[dict[str, Any]],
    *,
    repo_root: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate pheromone half-life decay via Blood S0 binary or Python fallback."""
    normalized = [_normalize_entry(item) for item in entries]

    bin_path = resolve_pheromone_decay_s0_binary(repo_root=repo_root)
    if bin_path is not None:
        payload = json.dumps({"entries": normalized})
        try:
            proc = subprocess.run(
                [str(bin_path), "eval"],
                input=payload,
                capture_output=True,
                text=True,
                shell=False,
                check=False,
                timeout=timeout_s,
                creationflags=_WIN32_NO_WINDOW,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.strip())
                if isinstance(data, dict) and data.get("ok") is True and "active" in data:
                    return data
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    return evaluate_decay_batch_python(normalized)


__all__ = [
    "evaluate_decay_batch",
    "evaluate_decay_batch_python",
    "resolve_pheromone_decay_s0_binary",
]
