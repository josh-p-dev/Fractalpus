"""Pure-stdlib Python bridge for the Pure-Blood S0 ``tile_cohere_s0`` organ.

Discovers the compiled ``tile_cohere_s0`` binary when present and invokes it via
JSON IPC over stdin/stdout; falls back transparently to a contract-identical
stdlib implementation when the binary is unavailable.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

ENGINE_NAME = "tile_cohere_s0"
BACKEND_BLOOD = "blood_s0"
BACKEND_PYTHON = "python_stdlib"
_BINARY_ENV = "FRACTALPUS_TILE_COHERE_S0_BIN"
_SUBPROCESS_TIMEOUT_S = 5.0


def find_tile_cohere_binary() -> str | None:
    """Locate the ``tile_cohere_s0`` executable if installed or built locally."""
    env_override = os.environ.get(_BINARY_ENV)
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return str(candidate)

    on_path = shutil.which(ENGINE_NAME)
    if on_path:
        return on_path

    repo_root = Path(__file__).resolve().parents[2]
    for name in (ENGINE_NAME, f"{ENGINE_NAME}.exe"):
        for rel in (
            Path("fractalpus-native") / ENGINE_NAME / "build" / name,
            Path("fractalpus-native") / "target" / "release" / name,
        ):
            candidate = repo_root / rel
            if candidate.is_file():
                return str(candidate)
    return None


def _classify_tile_reason(
    tile_epoch: int,
    digest: str,
    current_epoch: int,
    tile_bounds: tuple[float, float, float, float] | None = None,
    expected_bounds: tuple[float, float, float, float] | None = None,
) -> str:
    if tile_epoch > current_epoch:
        return "future_epoch"
    if tile_epoch < current_epoch:
        return "stale_epoch"
    if not digest:
        return "missing_digest"
    if (
        expected_bounds is not None
        and tile_bounds is not None
        and tile_bounds != expected_bounds
    ):
        return "geometry_resized"
    return "coherent"


def _normalize_bounds(raw: Any) -> tuple[float, float, float, float] | None:
    if not isinstance(raw, dict):
        return None
    keys = ("x1", "y1", "x2", "y2")
    vals: list[float] = []
    for k in keys:
        v = raw.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            return None
        fv = float(v)
        if fv == 0.0:
            fv = 0.0
        vals.append(fv)
    return (vals[0], vals[1], vals[2], vals[3])


def _check_coherence_python(
    current_epoch: int,
    previous_epoch: int,
    tiles: Sequence[dict[str, Any]],
    *,
    expected_bounds: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    epoch_monotonic = current_epoch >= previous_epoch
    coherent_tiles: list[str] = []
    stale_tiles: list[dict[str, Any]] = []

    for entry in tiles:
        tile_key = str(entry.get("tile_key", ""))
        tile_epoch = int(entry.get("tile_epoch", -1))
        digest = str(entry.get("digest", ""))
        tile_bounds = _normalize_bounds(entry.get("bounds"))
        reason = _classify_tile_reason(
            tile_epoch,
            digest,
            current_epoch,
            tile_bounds=tile_bounds,
            expected_bounds=expected_bounds,
        )
        if reason == "coherent":
            coherent_tiles.append(tile_key)
        else:
            stale_tiles.append(
                {
                    "tile_key": tile_key,
                    "tile_epoch": tile_epoch,
                    "reason": reason,
                }
            )

    coherent_count = len(coherent_tiles)
    invalid_count = len(stale_tiles)
    coherent = epoch_monotonic and invalid_count == 0
    if coherent:
        verdict = "coherent"
    elif not epoch_monotonic:
        verdict = "epoch_regression"
    elif stale_tiles and all(t["reason"] == "geometry_resized" for t in stale_tiles):
        verdict = "geometry_resized"
    else:
        verdict = "stale_tiles"

    return {
        "ok": True,
        "backend": BACKEND_PYTHON,
        "engine": ENGINE_NAME,
        "current_epoch": current_epoch,
        "previous_epoch": previous_epoch,
        "epoch_monotonic": epoch_monotonic,
        "coherent": coherent,
        "verdict": verdict,
        "coherent_count": coherent_count,
        "invalid_count": invalid_count,
        "coherent_tiles": coherent_tiles,
        "stale_tiles": stale_tiles,
    }


def _invoke_binary(binary: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [binary, "check"],
            input=json.dumps(payload),
            text=True,
            capture_output=True,
            timeout=_SUBPROCESS_TIMEOUT_S,
            check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return None
    return parsed


def check_tile_coherence(
    current_epoch: int,
    previous_epoch: int,
    tiles: Sequence[dict[str, Any]] | None,
    *,
    prefer_blood: bool = True,
    expected_bounds: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Check dirty-tile cache coherence and monotonic epoch ordering.

    Returns a normalized response dictionary from either the Pure-Blood S0
    binary (``backend == "blood_s0"``) or the contract-identical stdlib fallback
    (``backend == "python_stdlib"``).
    """
    if isinstance(current_epoch, bool) or not isinstance(current_epoch, int):
        return {
            "ok": False,
            "backend": BACKEND_PYTHON,
            "engine": ENGINE_NAME,
            "error": "INVALID_INPUT: current_epoch must be an integer",
        }
    if isinstance(previous_epoch, bool) or not isinstance(previous_epoch, int):
        return {
            "ok": False,
            "backend": BACKEND_PYTHON,
            "engine": ENGINE_NAME,
            "error": "INVALID_INPUT: previous_epoch must be an integer",
        }
    if tiles is None or not isinstance(tiles, Sequence) or isinstance(tiles, (str, bytes)):
        return {
            "ok": False,
            "backend": BACKEND_PYTHON,
            "engine": ENGINE_NAME,
            "error": "INVALID_INPUT: tiles must be a sequence of tile dicts",
        }

    normalized_tiles: list[dict[str, Any]] = []
    for item in tiles:
        if not isinstance(item, dict):
            return {
                "ok": False,
                "backend": BACKEND_PYTHON,
                "engine": ENGINE_NAME,
                "error": "INVALID_INPUT: each tile entry must be a dict",
            }
        tile_epoch = item.get("tile_epoch")
        if isinstance(tile_epoch, bool) or not isinstance(tile_epoch, int):
            return {
                "ok": False,
                "backend": BACKEND_PYTHON,
                "engine": ENGINE_NAME,
                "error": "INVALID_INPUT: tile_epoch must be an integer",
            }
        normalized_entry: dict[str, Any] = {
            "tile_key": str(item.get("tile_key", "")),
            "tile_epoch": tile_epoch,
            "digest": str(item.get("digest", "")),
        }
        if "bounds" in item and isinstance(item["bounds"], dict):
            normalized_entry["bounds"] = item["bounds"]
        normalized_tiles.append(normalized_entry)

    norm_expected = _normalize_bounds(expected_bounds) if expected_bounds is not None else None
    payload: dict[str, Any] = {
        "current_epoch": current_epoch,
        "previous_epoch": previous_epoch,
        "tiles": normalized_tiles,
    }
    if prefer_blood and norm_expected is None:
        binary = find_tile_cohere_binary()
        if binary is not None:
            result = _invoke_binary(binary, payload)
            if result is not None:
                return result

    return _check_coherence_python(
        current_epoch,
        previous_epoch,
        normalized_tiles,
        expected_bounds=norm_expected,
    )
