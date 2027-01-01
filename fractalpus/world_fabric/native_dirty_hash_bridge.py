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
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.world_fabric.dirty_region_hash_cache import DirtyRegionHashCache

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
    if (prev_epoch is not None and prev_epoch < 0) or (
        curr_epoch is not None and curr_epoch < 0
    ):
        return {
            "ok": False,
            "backend": BACKEND_PYTHON,
            "engine": ENGINE_NAME,
            "read_only": True,
            "error": "INVALID_EPOCH",
            "dirty": [],
        }
    if prev_epoch is not None and curr_epoch is not None and curr_epoch < prev_epoch:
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


def apply_dirty_hash_delta_to_cache(
    cache: DirtyRegionHashCache | Any,
    previous: Sequence[Mapping[str, Any]],
    current: Sequence[Mapping[str, Any]],
    *,
    surface_id: str | None = None,
    prev_epoch: int | None = None,
    curr_epoch: int | None = None,
    binary_path: str | Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Compute dirty-tile delta and selectively invalidate dirty entries in ``cache``."""
    delta = compute_dirty_hash_delta(
        previous,
        current,
        prev_epoch=prev_epoch,
        curr_epoch=curr_epoch,
        binary_path=binary_path,
        timeout_s=timeout_s,
    )
    if not delta.get("ok"):
        return {
            "ok": False,
            "read_only": True,
            "error": delta.get("error", "DELTA_FAILED"),
            "engine": delta.get("engine", ENGINE_NAME),
            "backend": delta.get("backend", BACKEND_PYTHON),
            "surface_id": surface_id,
            "invalidated_tile_ids": [],
            "invalidated_count": 0,
            "added_tile_ids": [],
            "preserved_count": 0,
            "dirty_ratio": 0.0,
            "delta": delta,
        }

    dirty_items = delta.get("dirty", [])
    to_invalidate = sorted(
        {
            str(item["tile_id"])
            for item in dirty_items
            if isinstance(item, Mapping) and item.get("change") in ("modified", "removed")
        }
    )
    added_tile_ids = sorted(
        {
            str(item["tile_id"])
            for item in dirty_items
            if isinstance(item, Mapping) and item.get("change") == "added"
        }
    )

    invalidation = cache.invalidate_tiles(
        to_invalidate,
        surface_id=surface_id,
        reason="dirty_hash_delta",
    )
    invalidated_count = (
        int(invalidation.get("invalidated_count", len(to_invalidate)))
        if isinstance(invalidation, Mapping)
        else len(to_invalidate)
    )
    if isinstance(cache, DirtyRegionHashCache):
        cache_stats = cache.stats()
    else:
        stats_fn = getattr(cache, "stats", None)
        cache_stats = stats_fn() if callable(stats_fn) else None

    return {
        "ok": True,
        "read_only": True,
        "engine": delta.get("engine", ENGINE_NAME),
        "backend": delta.get("backend", BACKEND_PYTHON),
        "surface_id": surface_id,
        "invalidated_tile_ids": to_invalidate,
        "invalidated_count": invalidated_count,
        "added_tile_ids": added_tile_ids,
        "preserved_count": int(delta.get("unchanged_count", 0)),
        "dirty_ratio": float(delta.get("dirty_ratio", 0.0)),
        "delta": delta,
        "cache_stats": cache_stats,
    }


def _python_compute_batch_delta(
    items: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Pure-Python reference implementation for batch dirty-tile hash deltas."""
    results: list[dict[str, Any]] = []
    ok_count = 0
    error_count = 0
    total_changed_count = 0
    total_unchanged_count = 0

    for idx, item in enumerate(items):
        item_id = str(item.get("item_id", f"item_{idx}"))
        prev_epoch = int(item.get("prev_epoch", 0))
        curr_epoch = int(item.get("curr_epoch", 0))
        if prev_epoch < 0 or curr_epoch < 0:
            error_count += 1
            results.append(
                {
                    "item_id": item_id,
                    "ok": False,
                    "error": "INVALID_EPOCH",
                    "prev_epoch": prev_epoch,
                    "curr_epoch": curr_epoch,
                    "delta": {
                        "ok": False,
                        "backend": BACKEND_PYTHON,
                        "engine": ENGINE_NAME,
                        "total_prev": 0,
                        "total_curr": 0,
                        "changed_count": 0,
                        "unchanged_count": 0,
                        "dirty_ratio": 0.0,
                        "dirty": [],
                    },
                }
            )
            continue
        if curr_epoch < prev_epoch:
            error_count += 1
            results.append(
                {
                    "item_id": item_id,
                    "ok": False,
                    "error": "STALE_EPOCH",
                    "prev_epoch": prev_epoch,
                    "curr_epoch": curr_epoch,
                    "delta": {
                        "ok": False,
                        "backend": BACKEND_PYTHON,
                        "engine": ENGINE_NAME,
                        "total_prev": 0,
                        "total_curr": 0,
                        "changed_count": 0,
                        "unchanged_count": 0,
                        "dirty_ratio": 0.0,
                        "dirty": [],
                    },
                }
            )
            continue

        previous = item.get("previous", ())
        current = item.get("current", ())
        delta = _python_compute_delta(previous, current)
        ok_count += 1
        total_changed_count += int(delta["changed_count"])
        total_unchanged_count += int(delta["unchanged_count"])
        results.append(
            {
                "item_id": item_id,
                "ok": True,
                "error": "",
                "prev_epoch": prev_epoch,
                "curr_epoch": curr_epoch,
                "delta": {
                    "ok": bool(delta["ok"]),
                    "backend": delta["backend"],
                    "engine": delta["engine"],
                    "total_prev": int(delta["total_prev"]),
                    "total_curr": int(delta["total_curr"]),
                    "changed_count": int(delta["changed_count"]),
                    "unchanged_count": int(delta["unchanged_count"]),
                    "dirty_ratio": float(delta["dirty_ratio"]),
                    "dirty": list(delta["dirty"]),
                },
            }
        )

    total_tiles = total_changed_count + total_unchanged_count
    dirty_ratio = 0.0 if total_tiles == 0 else total_changed_count / total_tiles
    return {
        "ok": True,
        "backend": BACKEND_PYTHON,
        "engine": ENGINE_NAME,
        "read_only": True,
        "fallback_reason": None,
        "parity_verified": True,
        "total_items": len(items),
        "ok_count": ok_count,
        "error_count": error_count,
        "total_changed_count": total_changed_count,
        "total_unchanged_count": total_unchanged_count,
        "dirty_ratio": dirty_ratio,
        "results": results,
    }


def _canonical_dirty_entries(dirty: Sequence[Mapping[str, Any]]) -> list[tuple[int, int, str, str, str, str]]:
    entries = [
        (
            int(entry.get("y", 0)),
            int(entry.get("x", 0)),
            str(entry.get("tile_id", "")),
            str(entry.get("change", "")),
            str(entry.get("prev_digest", "")),
            str(entry.get("curr_digest", "")),
        )
        for entry in dirty
        if isinstance(entry, Mapping)
    ]
    entries.sort()
    return entries


def _batch_results_match(native: Mapping[str, Any], reference: Mapping[str, Any]) -> bool:
    for key in (
        "total_items",
        "ok_count",
        "error_count",
        "total_changed_count",
        "total_unchanged_count",
    ):
        if int(native.get(key, -1)) != int(reference.get(key, -2)):
            return False
    if abs(float(native.get("dirty_ratio", -1.0)) - float(reference.get("dirty_ratio", -2.0))) > 1e-9:
        return False

    nat_results = native.get("results")
    ref_results = reference.get("results")
    if not isinstance(nat_results, list) or not isinstance(ref_results, list):
        return False
    if len(nat_results) != len(ref_results):
        return False

    for nat_item, ref_item in zip(nat_results, ref_results, strict=True):
        if not isinstance(nat_item, Mapping) or not isinstance(ref_item, Mapping):
            return False
        if (
            str(nat_item.get("item_id", "")) != str(ref_item.get("item_id", ""))
            or bool(nat_item.get("ok")) != bool(ref_item.get("ok"))
            or str(nat_item.get("error", "")) != str(ref_item.get("error", ""))
            or int(nat_item.get("prev_epoch", -999)) != int(ref_item.get("prev_epoch", -998))
            or int(nat_item.get("curr_epoch", -999)) != int(ref_item.get("curr_epoch", -998))
        ):
            return False
        nat_delta = nat_item.get("delta")
        ref_delta = ref_item.get("delta")
        if not isinstance(nat_delta, Mapping) or not isinstance(ref_delta, Mapping):
            return False
        for dkey in ("total_prev", "total_curr", "changed_count", "unchanged_count"):
            if int(nat_delta.get(dkey, -1)) != int(ref_delta.get(dkey, -2)):
                return False
        if (
            abs(float(nat_delta.get("dirty_ratio", -1.0)) - float(ref_delta.get("dirty_ratio", -2.0)))
            > 1e-9
        ):
            return False
        nat_dirty = nat_delta.get("dirty")
        ref_dirty = ref_delta.get("dirty")
        if not isinstance(nat_dirty, list) or not isinstance(ref_dirty, list):
            return False
        if _canonical_dirty_entries(nat_dirty) != _canonical_dirty_entries(ref_dirty):
            return False
    return True


def compute_dirty_hash_batch_delta(
    items: Sequence[Mapping[str, Any]],
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 5.0,
    verify_parity: bool = True,
) -> dict[str, Any]:
    """Compute batch dirty-tile digest deltas using native S0 with fail-closed parity."""
    started = time.perf_counter()
    resolved = Path(binary_path) if binary_path is not None else find_dirty_hash_binary()
    fallback_reason: str | None = "binary_not_found"

    if resolved is not None and resolved.is_file():
        payload = json.dumps({"items": list(items)})
        try:
            proc = subprocess.run(
                [str(resolved), "batch-diff"],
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
                    if verify_parity:
                        reference = _python_compute_batch_delta(items)
                        if not _batch_results_match(parsed, reference):
                            reference["fallback_reason"] = "parity_mismatch"
                            reference["parity_verified"] = False
                            reference["latency_ms"] = (time.perf_counter() - started) * 1000.0
                            return reference
                    parsed.setdefault("read_only", True)
                    parsed.setdefault("fallback_reason", None)
                    parsed["parity_verified"] = bool(verify_parity)
                    parsed["latency_ms"] = (time.perf_counter() - started) * 1000.0
                    return parsed
                fallback_reason = "invalid_schema"
        except json.JSONDecodeError:
            fallback_reason = "invalid_json"
        except (OSError, subprocess.SubprocessError):
            fallback_reason = "subprocess_error"

    result = _python_compute_batch_delta(items)
    result["fallback_reason"] = fallback_reason
    result["parity_verified"] = False
    result["latency_ms"] = (time.perf_counter() - started) * 1000.0
    return result
