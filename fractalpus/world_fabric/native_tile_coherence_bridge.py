"""Pure-stdlib Python bridge for the `tile_coherence_s0` Blood S0 crate.

Validates WGC/DXGI dirty-tile cache coherence and generation-stamp invalidation.
Invokes the compiled native `tile_coherence_s0` binary when available and falls
back gracefully to an identical pure-stdlib implementation otherwise.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.world_fabric.tile_coherence_validator import TileCoherenceValidator

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
_CRATE_NAME = "tile_coherence_s0"


def _resolve_native_binary() -> str | None:
    env_bin = os.environ.get("TILE_COHERENCE_S0_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    repo_root = Path(__file__).resolve().parents[2]
    exe_name = f"{_CRATE_NAME}.exe" if sys.platform == "win32" else _CRATE_NAME
    candidates = [
        repo_root / "fractalpus-native" / _CRATE_NAME / "build" / "release" / exe_name,
        repo_root / "fractalpus-native" / _CRATE_NAME / "target" / "release" / exe_name,
        repo_root / "fractalpus-native" / "build" / "release" / exe_name,
    ]
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)

    return shutil.which(_CRATE_NAME)


def evaluate_tile_coherence_stdlib(payload: dict[str, Any] | str | bytes) -> dict[str, Any]:
    """Pure-stdlib fallback matching `tile_coherence_s0` verdict semantics."""
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        if not text.strip():
            return {
                "ok": False,
                "backend": "python_stdlib_fallback",
                "read_only": True,
                "fallback_reason": None,
                "tile_id": "",
                "coherent": False,
                "action": "invalidate",
                "reason_codes": ["EMPTY_INPUT"],
                "cache_gen": -1,
                "frame_gen": -1,
                "cache_epoch": -1,
                "frame_epoch": -1,
            }
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "backend": "python_stdlib_fallback",
                "read_only": True,
                "fallback_reason": None,
                "tile_id": "",
                "coherent": False,
                "action": "invalidate",
                "reason_codes": ["MALFORMED_INPUT"],
                "cache_gen": -1,
                "frame_gen": -1,
                "cache_epoch": -1,
                "frame_epoch": -1,
            }
        if not isinstance(decoded, dict):
            return {
                "ok": False,
                "backend": "python_stdlib_fallback",
                "read_only": True,
                "fallback_reason": None,
                "tile_id": "",
                "coherent": False,
                "action": "invalidate",
                "reason_codes": ["MALFORMED_INPUT"],
                "cache_gen": -1,
                "frame_gen": -1,
                "cache_epoch": -1,
                "frame_epoch": -1,
            }
        payload = decoded

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "backend": "python_stdlib_fallback",
            "read_only": True,
            "fallback_reason": None,
            "tile_id": "",
            "coherent": False,
            "action": "invalidate",
            "reason_codes": ["MALFORMED_INPUT"],
            "cache_gen": -1,
            "frame_gen": -1,
            "cache_epoch": -1,
            "frame_epoch": -1,
        }

    try:
        tile_id = str(payload.get("tile_id", ""))
        cache_gen = int(payload.get("cache_gen", -1))
        frame_gen = int(payload.get("frame_gen", -1))
        cache_epoch = int(payload.get("cache_epoch", -1))
        frame_epoch = int(payload.get("frame_epoch", -1))
        cache_hash = str(payload.get("cache_hash", ""))
        frame_hash = str(payload.get("frame_hash", ""))
        ttl_ms = int(payload.get("ttl_ms", 0))
        age_ms = int(payload.get("age_ms", 0))
        force_invalidate = bool(payload.get("force_invalidate", False))
    except (TypeError, ValueError):
        return {
            "ok": False,
            "backend": "python_stdlib_fallback",
            "read_only": True,
            "fallback_reason": None,
            "tile_id": str(payload.get("tile_id", "")),
            "coherent": False,
            "action": "invalidate",
            "reason_codes": ["MALFORMED_INPUT"],
            "cache_gen": -1,
            "frame_gen": -1,
            "cache_epoch": -1,
            "frame_epoch": -1,
        }

    reasons: list[str] = []
    if force_invalidate:
        reasons.append("FORCE_INVALIDATE")
    if cache_epoch < 0 or frame_epoch < 0 or cache_gen < 0 or frame_gen < 0:
        reasons.append("INVALID_STAMP")
    if cache_epoch != frame_epoch:
        reasons.append("OUT_OF_ORDER_EPOCH" if cache_epoch > frame_epoch else "EPOCH_MISMATCH")
    if cache_gen != frame_gen:
        reasons.append("OUT_OF_ORDER_GEN" if cache_gen > frame_gen else "STALE_GENERATION")
    if cache_hash != frame_hash:
        reasons.append("HASH_MISMATCH")
    if age_ms < 0:
        reasons.append("INVALID_AGE")
    elif ttl_ms > 0 and age_ms > ttl_ms:
        reasons.append("TTL_EXPIRED")

    is_coherent = len(reasons) == 0
    action = "hit" if is_coherent else "invalidate"
    if is_coherent:
        reasons.append("COHERENT")

    return {
        "ok": True,
        "backend": "python_stdlib_fallback",
        "read_only": True,
        "fallback_reason": None,
        "tile_id": tile_id,
        "coherent": is_coherent,
        "action": action,
        "reason_codes": reasons,
        "cache_gen": cache_gen,
        "frame_gen": frame_gen,
        "cache_epoch": cache_epoch,
        "frame_epoch": frame_epoch,
    }


def evaluate_tile_coherence(
    payload: dict[str, Any] | str | bytes,
    *,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate dirty-tile cache coherence using native Blood S0 with stdlib fallback."""
    resolved = str(binary_path) if binary_path is not None else _resolve_native_binary()
    fallback_reason = "binary_not_found"
    if resolved and Path(resolved).is_file():
        if isinstance(payload, dict):
            encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        elif isinstance(payload, str):
            encoded = payload.encode("utf-8")
        elif isinstance(payload, bytes):
            encoded = payload
        else:
            result = evaluate_tile_coherence_stdlib(payload)
            result["fallback_reason"] = "invalid_input"
            return result
        try:
            proc = subprocess.run(
                [resolved, "eval"],
                input=encoded,
                capture_output=True,
                timeout=timeout_s,
                check=False,
                creationflags=_NO_WINDOW,
            )
            if proc.returncode != 0:
                fallback_reason = "nonzero_exit"
            elif not proc.stdout:
                fallback_reason = "empty_stdout"
            else:
                decoded = json.loads(proc.stdout.decode("utf-8").strip())
                if isinstance(decoded, dict) and "coherent" in decoded:
                    decoded.setdefault("read_only", True)
                    decoded.setdefault("fallback_reason", None)
                    return decoded
                fallback_reason = "invalid_schema"
        except json.JSONDecodeError:
            fallback_reason = "invalid_json"
        except (OSError, subprocess.SubprocessError, ValueError):
            fallback_reason = "subprocess_error"

    result = evaluate_tile_coherence_stdlib(payload)
    result["fallback_reason"] = fallback_reason
    return result


def validate_tile_coherence_with_state(
    payload: dict[str, Any] | str | bytes,
    *,
    validator: TileCoherenceValidator | None = None,
    surface_id: str = "default",
    seat_id: str = "primary",
    now_ms: float | None = None,
    binary_path: str | Path | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Evaluate tile coherence with Blood S0 plus stateful validator checks."""
    from fractalpus.world_fabric.tile_coherence_validator import (
        TileCoherenceValidator,
        TileFrameStamp,
    )

    _ = TileFrameStamp
    native = evaluate_tile_coherence(payload, binary_path=binary_path, timeout_s=timeout_s)

    decoded: Any = payload
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8", errors="replace") if isinstance(payload, bytes) else payload
        try:
            decoded = json.loads(text)
        except json.JSONDecodeError:
            decoded = None

    if not isinstance(decoded, dict):
        merged_reasons: list[str] = []
        for code in native.get("reason_codes", []):
            if code != "COHERENT" and code not in merged_reasons:
                merged_reasons.append(code)
        if "MALFORMED_INPUT" not in merged_reasons:
            merged_reasons.append("MALFORMED_INPUT")
        merged = dict(native)
        merged.update(
            {
                "ok": False,
                "coherent": False,
                "action": "invalidate",
                "reason_codes": merged_reasons,
                "state_validation": None,
            }
        )
        return merged

    stamp_dict: dict[str, Any] = {
        "surface_id": surface_id,
        "tile_id": decoded.get("tile_id", ""),
        "epoch": decoded.get("frame_epoch", decoded.get("epoch", -1)),
        "gen": decoded.get("frame_gen", decoded.get("gen", -1)),
        "content_hash": decoded.get("frame_hash", decoded.get("content_hash", "")),
        "seat_id": seat_id,
        "updated_ms": decoded.get("updated_ms", 0),
        "ttl_ms": decoded.get("ttl_ms", 0),
        "age_ms": decoded.get("age_ms", None),
        "force_invalidate": decoded.get("force_invalidate", False),
    }

    active_validator = validator if validator is not None else TileCoherenceValidator()
    state_res = active_validator.validate(stamp_dict, now_ms=now_ms)

    ok = bool(native.get("ok", False)) and state_res.ok
    coherent = bool(native.get("coherent", False)) and state_res.coherent
    action = "hit" if coherent else "invalidate"
    if coherent:
        reason_codes = ["COHERENT"]
    else:
        reason_codes = []
        for code in [*native.get("reason_codes", []), *state_res.reason_codes]:
            if code != "COHERENT" and code not in reason_codes:
                reason_codes.append(code)

    merged = dict(native)
    merged.update(
        {
            "ok": ok,
            "coherent": coherent,
            "action": action,
            "reason_codes": reason_codes,
            "surface_id": state_res.surface_id,
            "seat_id": state_res.seat_id,
            "state_validation": state_res.to_dict(),
        }
    )
    return merged
