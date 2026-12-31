"""Pure-stdlib Python bridge for the Pure-Blood S0 ``dirty_hash_s0`` binary.

Discovers and invokes the native ``dirty_hash_s0`` executable when present
(with ``CREATE_NO_WINDOW`` on Windows) and falls back cleanly to an identical
pure-Python implementation when the binary is absent or fails.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

ENGINE_NAME = "dirty_hash_s0"
BACKEND_NATIVE = "blood_s0"
BACKEND_PYTHON = "python_fallback"


def _win_no_window_kwargs() -> dict[str, Any]:
    if sys.platform == "win32":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def find_dirty_hash_binary() -> Path | None:
    """Locate the native ``dirty_hash_s0`` binary if installed or built locally."""
    env_override = os.environ.get("FRACTALPUS_DIRTY_HASH_S0_BIN", "").strip()
    if env_override:
        candidate = Path(env_override)
        if candidate.is_file():
            return candidate

    on_path = shutil.which(ENGINE_NAME)
    if on_path:
        return Path(on_path)

    repo_root = Path(__file__).resolve().parents[2]
    suffix = ".exe" if sys.platform == "win32" else ""
    local_candidates = (
        repo_root / "fractalpus-native" / ENGINE_NAME / "target" / "release" / f"{ENGINE_NAME}{suffix}",
        repo_root / "fractalpus-native" / ENGINE_NAME / "target" / "debug" / f"{ENGINE_NAME}{suffix}",
        repo_root / "fractalpus-native" / "target" / "release" / f"{ENGINE_NAME}{suffix}",
        repo_root / "fractalpus-native" / "target" / "debug" / f"{ENGINE_NAME}{suffix}",
    )
    for path in local_candidates:
        if path.is_file():
            return path
    return None


def _python_compute_delta(
    previous: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    prev_by_id = {str(t["tile_id"]): t for t in previous}
    curr_by_id = {str(t["tile_id"]): t for t in current}

    dirty: list[dict[str, Any]] = []
    unchanged_count = 0

    for tid, curr in curr_by_id.items():
        curr_digest = str(curr["digest"])
        prev = prev_by_id.get(tid)
        if prev is None:
            dirty.append(
                {
                    "tile_id": tid,
                    "x": int(curr.get("x", 0)),
                    "y": int(curr.get("y", 0)),
                    "prev_digest": "",
                    "curr_digest": curr_digest,
                    "change": "added",
                }
            )
        elif str(prev["digest"]) != curr_digest:
            dirty.append(
                {
                    "tile_id": tid,
                    "x": int(curr.get("x", 0)),
                    "y": int(curr.get("y", 0)),
                    "prev_digest": str(prev["digest"]),
                    "curr_digest": curr_digest,
                    "change": "modified",
                }
            )
        else:
            unchanged_count += 1

    for tid, prev in prev_by_id.items():
        if tid not in curr_by_id:
            dirty.append(
                {
                    "tile_id": tid,
                    "x": int(prev.get("x", 0)),
                    "y": int(prev.get("y", 0)),
                    "prev_digest": str(prev["digest"]),
                    "curr_digest": "",
                    "change": "removed",
                }
            )

    dirty.sort(key=lambda item: (item["y"], item["x"], item["tile_id"], item["change"]))

    total_prev = len(prev_by_id)
    total_curr = len(curr_by_id)
    changed_count = len(dirty)
    union_count = len(set(prev_by_id) | set(curr_by_id))
    dirty_ratio = 0.0 if union_count == 0 else min(1.0, changed_count / union_count)

    return {
        "ok": True,
        "backend": BACKEND_PYTHON,
        "engine": ENGINE_NAME,
        "read_only": True,
        "fallback_reason": None,
        "total_prev": total_prev,
        "total_curr": total_curr,
        "changed_count": changed_count,
        "unchanged_count": unchanged_count,
        "dirty_ratio": dirty_ratio,
        "dirty": dirty,
    }


def compute_dirty_hash_delta(
    previous: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
    *,
    prev_epoch: int | None = None,
    curr_epoch: int | None = None,
    binary_path: str | Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Compute perceptual dirty-tile digest delta using native S0 when available."""
    if prev_epoch is not None and curr_epoch is not None:
        if prev_epoch < 0 or curr_epoch < 0:
            return {
                "ok": False,
                "backend": BACKEND_PYTHON,
                "engine": ENGINE_NAME,
                "read_only": True,
                "error": "INVALID_EPOCH",
                "dirty": [],
            }
        if curr_epoch < prev_epoch:
            return {
                "ok": False,
                "backend": BACKEND_PYTHON,
                "engine": ENGINE_NAME,
                "read_only": True,
                "error": "STALE_EPOCH",
                "dirty": [],
            }

    resolved = Path(binary_path) if binary_path is not None else find_dirty_hash_binary()
    fallback_reason = "binary_not_found"
    if resolved is not None and resolved.is_file():
        payload = json.dumps({"previous": list(previous), "current": list(current)})
        try:
            proc = subprocess.run(
                [str(resolved), "diff"],
                input=payload,
                text=True,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                **_win_no_window_kwargs(),
            )
            if proc.returncode != 0:
                fallback_reason = "nonzero_exit"
            elif not proc.stdout.strip():
                fallback_reason = "empty_stdout"
            else:
                parsed = json.loads(proc.stdout)
                if isinstance(parsed, dict) and parsed.get("ok") is True:
                    parsed.setdefault("read_only", True)
                    parsed.setdefault("fallback_reason", None)
                    return parsed
                fallback_reason = "invalid_schema"
        except json.JSONDecodeError:
            fallback_reason = "invalid_json"
        except (OSError, subprocess.SubprocessError):
            fallback_reason = "subprocess_error"

    result = _python_compute_delta(previous, current)
    result["fallback_reason"] = fallback_reason
    return result
