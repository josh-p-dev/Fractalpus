"""Octopus Mesh wire protocol, fleet bridge, and GitHub Actions dispatch layer.

Pure stdlib wrapper over existing Fractalpus organs:
- ``fractalpus.wire_protocol`` (Gen-3 ``!FWP3`` encode/validate/decode roundtrip)
- ``fractalpus.wire_fleet_bridge`` (Gen-3/4 shadow observation & standing rules)
- ``fractalpus.bridges.gh_actions_bridge`` (workflow generation, validation, writing)
- ``fractalpus.capability_discovery`` (1-to-1 organ lifecycle ledger receipts)

All public functions are typed, JSON-safe, fail-closed, and free of global or cwd
mutation. Passing ``repo_root=None`` guarantees zero ``.ops/`` filesystem writes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from fractalpus.bridges.gh_actions_bridge import (
    WorkflowGenConfig,
    generate_gh_actions_workflow,
    validate_workflow_yaml,
    write_gh_actions_workflow,
)
from fractalpus.capability_discovery import record_capability_event
from fractalpus.octopus_mesh.ledger import emit_organ_receipt, work_allowed
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.octopus_mesh.neural_routing import REV48_BANNED_TOKENS
except ImportError:
    REV48_BANNED_TOKENS = (
        "neon-xhigh",
        "carbon",
        "hydrogen",
        "flash_lite",
        "flash-lite",
        "claude",
        "anthropic",
        "opus",
        "sonnet",
        "haiku",
    )
from fractalpus.wire_fleet_bridge import (
    ShadowTraceRecord,
    default_federation_standing_rules,
    default_fleet_bridge,
)
from fractalpus.wire_protocol import (
    DecodedFrame,
    EvidenceGraph,
    ValidationResult,
    WireProtocolError,
    decode_delta_ref,
    encode_delta_ref,
    validate_wire_message,
)

__all__ = [
    "WIRE_MODALITY_TIERS",
    "bridge_ci_event",
    "dispatch_wire_frame",
    "escalate_wire_modality",
    "get_wire_mesh_native_circuit_state",
    "invoke_wire_mesh_native",
    "reset_wire_mesh_native_circuit",
    "roundtrip_wire_frame",
    "validate_peer_wire_routes",
]

WIRE_MODALITY_TIERS: tuple[str, ...] = (
    "wire_delta_fwp3",
    "cli_api",
    "headless_dom",
    "system2_escalation",
)

_MODEL_FIELD_KEYS: tuple[str, ...] = (
    "model",
    "l0_model",
    "l1_model",
    "l2_model",
    "l3_model",
    "l4_model",
    "worker_model",
    "models",
)

_NESTED_MODEL_CONTAINER_KEYS: tuple[str, ...] = (
    "state_delta",
    "delta",
    "routing",
    "models",
    "extra_delta",
)

_WORKFLOW_CONFIG_FIELDS = (
    "python_version",
    "stacks",
    "enable_self_heal",
    "fail_on_warn",
    "install_spec",
    "workflow_name",
    "verify_proof_capsules",
)

# ---------------------------------------------------------------------------
# Bounded-timeout native wire-mesh dispatch & in-process circuit breaker
# ---------------------------------------------------------------------------

_DEFAULT_NATIVE_TIMEOUT_S: float = 10.0
_DEFAULT_NATIVE_COOLDOWN_S: float = 60.0
_DEFAULT_NATIVE_FAILURE_THRESHOLD: int = 2
_NATIVE_TRUTHY_TOKENS: frozenset[str] = frozenset({"1", "true", "yes", "on"})

_WIRE_MESH_BREAKER_LOCK = threading.Lock()
_WIRE_MESH_BREAKER: dict[str, Any] = {
    "state": "closed",
    "consecutive_timeouts": 0,
    "consecutive_failures": 0,
    "opened_at_monotonic": None,
    "probe_in_flight": False,
    "last_fallback_reason": None,
    "last_latency_ms": 0.0,
    "total_native_calls": 0,
    "total_short_circuits": 0,
    "last_error": None,
}


def _env_truthy(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _NATIVE_TRUTHY_TOKENS


def _resolve_positive_float_env(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = float(raw)
    except ValueError:
        return default
    if not math.isfinite(val):
        return default
    if allow_zero:
        return val if val >= 0.0 else default
    return val if val > 0.0 else default


def _resolve_int_env(name: str, default: int, *, minimum: int = 1) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError:
        return default
    return val if val >= minimum else default


def _effective_native_timeout_s(timeout_s: float | None = None) -> float:
    if timeout_s is not None:
        val = float(timeout_s)
        if math.isfinite(val) and val > 0.0:
            return val
    return _resolve_positive_float_env(
        "FRACTALPUS_WIRE_MESH_NATIVE_TIMEOUT_S",
        _DEFAULT_NATIVE_TIMEOUT_S,
    )


def _effective_native_cooldown_s(cooldown_s: float | None = None) -> float:
    if cooldown_s is not None:
        val = float(cooldown_s)
        if math.isfinite(val) and val >= 0.0:
            return val
    return _resolve_positive_float_env(
        "FRACTALPUS_WIRE_MESH_NATIVE_COOLDOWN_S",
        _DEFAULT_NATIVE_COOLDOWN_S,
        allow_zero=True,
    )


def _effective_native_failure_threshold(failure_threshold: int | None = None) -> int:
    if failure_threshold is not None and not isinstance(failure_threshold, bool):
        val = int(failure_threshold)
        if val >= 1:
            return val
    return _resolve_int_env(
        "FRACTALPUS_WIRE_MESH_NATIVE_FAILURE_THRESHOLD",
        _DEFAULT_NATIVE_FAILURE_THRESHOLD,
        minimum=1,
    )


def _reject_json_constant(token: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant rejected: {token!r}")


def _resolve_wire_mesh_native_binary(binary_path: str | Path | None = None) -> Path | None:
    """Locate the ``fractalpus-native`` binary without spawning subprocesses."""
    if binary_path is not None:
        cand = Path(binary_path)
        try:
            return cand if cand.is_file() else None
        except OSError:
            return None

    for env_key in ("FRACTALPUS_WIRE_MESH_NATIVE_BIN", "FRACTALPUS_NATIVE_BIN"):
        env_raw = os.environ.get(env_key, "").strip()
        if env_raw:
            cand = Path(env_raw).expanduser()
            try:
                return cand if cand.is_file() else None
            except OSError:
                return None

    names = (
        ("fractalpus-native.exe", "fractalpus-native")
        if os.name == "nt"
        else ("fractalpus-native", "fractalpus-native.exe")
    )
    for name in names:
        hit = shutil.which(name)
        if hit:
            return Path(hit)
    return None


def _compute_breaker_snapshot_unlocked(
    *,
    now: float,
    cooldown_s: float,
    timeout_s: float,
    failure_threshold: int,
) -> dict[str, Any]:
    stored_state = str(_WIRE_MESH_BREAKER["state"])
    opened_at = _WIRE_MESH_BREAKER["opened_at_monotonic"]
    remaining = 0.0
    effective_state = stored_state

    if stored_state == "open":
        if opened_at is None:
            remaining = 0.0
            effective_state = "half_open"
        else:
            remaining = max(0.0, (float(opened_at) + cooldown_s) - now)
            if remaining <= 0.0:
                effective_state = "half_open"

    return {
        "circuit_state": effective_state,
        "consecutive_timeouts": int(_WIRE_MESH_BREAKER["consecutive_timeouts"]),
        "consecutive_failures": int(_WIRE_MESH_BREAKER["consecutive_failures"]),
        "cooldown_remaining_s": round(remaining, 6),
        "cooldown_s": cooldown_s,
        "timeout_s": timeout_s,
        "failure_threshold": failure_threshold,
        "probe_in_flight": bool(_WIRE_MESH_BREAKER["probe_in_flight"]),
        "last_fallback_reason": _WIRE_MESH_BREAKER["last_fallback_reason"],
        "last_latency_ms": round(float(_WIRE_MESH_BREAKER["last_latency_ms"]), 4),
        "total_native_calls": int(_WIRE_MESH_BREAKER["total_native_calls"]),
        "total_short_circuits": int(_WIRE_MESH_BREAKER["total_short_circuits"]),
        "last_error": _WIRE_MESH_BREAKER["last_error"],
    }


def get_wire_mesh_native_circuit_state(
    *,
    cooldown_s: float | None = None,
    timeout_s: float | None = None,
    failure_threshold: int | None = None,
) -> dict[str, Any]:
    """Return a thread-safe, JSON-safe snapshot of the wire-mesh native circuit breaker."""
    eff_cooldown = _effective_native_cooldown_s(cooldown_s)
    eff_timeout = _effective_native_timeout_s(timeout_s)
    eff_threshold = _effective_native_failure_threshold(failure_threshold)
    now = time.monotonic()
    with _WIRE_MESH_BREAKER_LOCK:
        return _compute_breaker_snapshot_unlocked(
            now=now,
            cooldown_s=eff_cooldown,
            timeout_s=eff_timeout,
            failure_threshold=eff_threshold,
        )


def reset_wire_mesh_native_circuit() -> dict[str, Any]:
    """Reset the wire-mesh native circuit breaker to a clean ``closed`` state."""
    eff_cooldown = _effective_native_cooldown_s()
    eff_timeout = _effective_native_timeout_s()
    eff_threshold = _effective_native_failure_threshold()
    now = time.monotonic()
    with _WIRE_MESH_BREAKER_LOCK:
        _WIRE_MESH_BREAKER["state"] = "closed"
        _WIRE_MESH_BREAKER["consecutive_timeouts"] = 0
        _WIRE_MESH_BREAKER["consecutive_failures"] = 0
        _WIRE_MESH_BREAKER["opened_at_monotonic"] = None
        _WIRE_MESH_BREAKER["probe_in_flight"] = False
        _WIRE_MESH_BREAKER["last_fallback_reason"] = None
        _WIRE_MESH_BREAKER["last_latency_ms"] = 0.0
        _WIRE_MESH_BREAKER["total_native_calls"] = 0
        _WIRE_MESH_BREAKER["total_short_circuits"] = 0
        _WIRE_MESH_BREAKER["last_error"] = None
        return _compute_breaker_snapshot_unlocked(
            now=now,
            cooldown_s=eff_cooldown,
            timeout_s=eff_timeout,
            failure_threshold=eff_threshold,
        )


def _record_native_success_unlocked(latency_ms: float) -> None:
    _WIRE_MESH_BREAKER["state"] = "closed"
    _WIRE_MESH_BREAKER["consecutive_timeouts"] = 0
    _WIRE_MESH_BREAKER["consecutive_failures"] = 0
    _WIRE_MESH_BREAKER["opened_at_monotonic"] = None
    _WIRE_MESH_BREAKER["probe_in_flight"] = False
    _WIRE_MESH_BREAKER["last_fallback_reason"] = None
    _WIRE_MESH_BREAKER["last_latency_ms"] = latency_ms
    _WIRE_MESH_BREAKER["last_error"] = None


def _record_native_failure_unlocked(
    *,
    reason: str,
    is_timeout: bool,
    error: str | None,
    latency_ms: float,
    now: float,
    failure_threshold: int,
    was_probe: bool,
) -> None:
    _WIRE_MESH_BREAKER["consecutive_failures"] = int(_WIRE_MESH_BREAKER["consecutive_failures"]) + 1
    if is_timeout:
        _WIRE_MESH_BREAKER["consecutive_timeouts"] = (
            int(_WIRE_MESH_BREAKER["consecutive_timeouts"]) + 1
        )
    _WIRE_MESH_BREAKER["last_fallback_reason"] = reason
    _WIRE_MESH_BREAKER["last_latency_ms"] = latency_ms
    _WIRE_MESH_BREAKER["last_error"] = error
    _WIRE_MESH_BREAKER["probe_in_flight"] = False

    if was_probe or int(_WIRE_MESH_BREAKER["consecutive_failures"]) >= failure_threshold:
        _WIRE_MESH_BREAKER["state"] = "open"
        _WIRE_MESH_BREAKER["opened_at_monotonic"] = now


def _build_native_telemetry(
    *,
    used_native: bool,
    latency_ms: float,
    fallback_reason: str | None,
    snapshot: Mapping[str, Any],
    short_circuited: bool = False,
) -> dict[str, Any]:
    return {
        "used_native": bool(used_native),
        "latency_ms": round(max(0.0, float(latency_ms)), 4),
        "fallback_reason": None if used_native else fallback_reason,
        "circuit_state": str(snapshot.get("circuit_state", "closed")),
        "consecutive_timeouts": int(snapshot.get("consecutive_timeouts", 0)),
        "cooldown_remaining_s": float(snapshot.get("cooldown_remaining_s", 0.0)),
        "short_circuited": bool(short_circuited),
    }


def _passive_native_telemetry() -> dict[str, Any]:
    """Return honest telemetry when native invocation was not requested."""
    snap = get_wire_mesh_native_circuit_state()
    if _env_truthy("FRACTALPUS_WIRE_MESH_DISABLE_NATIVE") or _env_truthy(
        "FRACTALPUS_DISABLE_NATIVE_BLOOD"
    ):
        reason = "env_opt_out"
    elif snap["circuit_state"] == "open":
        reason = "circuit_open"
    else:
        reason = "python_default"
    return _build_native_telemetry(
        used_native=False,
        latency_ms=0.0,
        fallback_reason=reason,
        snapshot=snap,
        short_circuited=False,
    )


def invoke_wire_mesh_native(
    subcommand_argv: Sequence[str],
    *,
    timeout_s: float | None = None,
    cooldown_s: float | None = None,
    failure_threshold: int | None = None,
    stdin_bytes: bytes | None = None,
    binary_path: str | Path | None = None,
    expect_json: bool = True,
) -> dict[str, Any]:
    """Invoke ``fractalpus-native wire-mesh`` with timeout and circuit-breaker protection.

    Never raises on timeout, missing binary, OS error, non-zero exit, or malformed/NaN
    JSON. Returns honest ``native_telemetry`` on every path and writes zero files to disk.
    """
    t0 = time.perf_counter()
    eff_timeout = _effective_native_timeout_s(timeout_s)
    eff_cooldown = _effective_native_cooldown_s(cooldown_s)
    eff_threshold = _effective_native_failure_threshold(failure_threshold)

    if _env_truthy("FRACTALPUS_WIRE_MESH_DISABLE_NATIVE") or _env_truthy(
        "FRACTALPUS_DISABLE_NATIVE_BLOOD"
    ):
        snap = get_wire_mesh_native_circuit_state(
            cooldown_s=eff_cooldown,
            timeout_s=eff_timeout,
            failure_threshold=eff_threshold,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return {
            "ok": False,
            "used_native": False,
            "value": None,
            "native_telemetry": _build_native_telemetry(
                used_native=False,
                latency_ms=elapsed_ms,
                fallback_reason="env_opt_out",
                snapshot=snap,
                short_circuited=False,
            ),
        }

    was_probe = False
    now_mono = time.monotonic()
    with _WIRE_MESH_BREAKER_LOCK:
        stored_state = str(_WIRE_MESH_BREAKER["state"])
        if stored_state == "open":
            opened_at = _WIRE_MESH_BREAKER["opened_at_monotonic"]
            remaining = (
                0.0 if opened_at is None else max(0.0, (float(opened_at) + eff_cooldown) - now_mono)
            )
            if remaining > 0.0:
                _WIRE_MESH_BREAKER["total_short_circuits"] = (
                    int(_WIRE_MESH_BREAKER["total_short_circuits"]) + 1
                )
                _WIRE_MESH_BREAKER["last_fallback_reason"] = "circuit_open"
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                _WIRE_MESH_BREAKER["last_latency_ms"] = elapsed_ms
                snap = _compute_breaker_snapshot_unlocked(
                    now=now_mono,
                    cooldown_s=eff_cooldown,
                    timeout_s=eff_timeout,
                    failure_threshold=eff_threshold,
                )
                return {
                    "ok": False,
                    "used_native": False,
                    "value": None,
                    "native_telemetry": _build_native_telemetry(
                        used_native=False,
                        latency_ms=elapsed_ms,
                        fallback_reason="circuit_open",
                        snapshot=snap,
                        short_circuited=True,
                    ),
                }
            _WIRE_MESH_BREAKER["state"] = "half_open"
            _WIRE_MESH_BREAKER["probe_in_flight"] = True
            was_probe = True
        elif stored_state == "half_open":
            if _WIRE_MESH_BREAKER["probe_in_flight"]:
                _WIRE_MESH_BREAKER["total_short_circuits"] = (
                    int(_WIRE_MESH_BREAKER["total_short_circuits"]) + 1
                )
                _WIRE_MESH_BREAKER["last_fallback_reason"] = "circuit_open"
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                _WIRE_MESH_BREAKER["last_latency_ms"] = elapsed_ms
                snap = _compute_breaker_snapshot_unlocked(
                    now=now_mono,
                    cooldown_s=eff_cooldown,
                    timeout_s=eff_timeout,
                    failure_threshold=eff_threshold,
                )
                return {
                    "ok": False,
                    "used_native": False,
                    "value": None,
                    "native_telemetry": _build_native_telemetry(
                        used_native=False,
                        latency_ms=elapsed_ms,
                        fallback_reason="circuit_open",
                        snapshot=snap,
                        short_circuited=True,
                    ),
                }
            _WIRE_MESH_BREAKER["probe_in_flight"] = True
            was_probe = True

    exe = _resolve_wire_mesh_native_binary(binary_path)
    if exe is None:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        with _WIRE_MESH_BREAKER_LOCK:
            if was_probe:
                _record_native_failure_unlocked(
                    reason="binary_missing",
                    is_timeout=False,
                    error="native binary not found",
                    latency_ms=elapsed_ms,
                    now=time.monotonic(),
                    failure_threshold=eff_threshold,
                    was_probe=True,
                )
            else:
                _WIRE_MESH_BREAKER["last_fallback_reason"] = "binary_missing"
                _WIRE_MESH_BREAKER["last_latency_ms"] = elapsed_ms
            snap = _compute_breaker_snapshot_unlocked(
                now=time.monotonic(),
                cooldown_s=eff_cooldown,
                timeout_s=eff_timeout,
                failure_threshold=eff_threshold,
            )
        return {
            "ok": False,
            "used_native": False,
            "value": None,
            "native_telemetry": _build_native_telemetry(
                used_native=False,
                latency_ms=elapsed_ms,
                fallback_reason="binary_missing",
                snapshot=snap,
                short_circuited=False,
            ),
        }

    cmd = [str(exe), "wire-mesh", *(str(arg) for arg in subcommand_argv)]
    fallback_reason: str | None = None
    is_timeout = False
    error_detail: str | None = None
    parsed_value: Any = None
    succeeded = False

    with _WIRE_MESH_BREAKER_LOCK:
        _WIRE_MESH_BREAKER["total_native_calls"] = (
            int(_WIRE_MESH_BREAKER["total_native_calls"]) + 1
        )

    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            timeout=eff_timeout,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            fallback_reason = "nonzero_exit"
            error_detail = f"exit={proc.returncode}"
        else:
            raw_stdout = proc.stdout if isinstance(proc.stdout, (bytes, bytearray)) else str(proc.stdout or "").encode("utf-8")
            stdout_text = raw_stdout.decode("utf-8")
            if expect_json:
                if not stdout_text.strip():
                    fallback_reason = "malformed_output"
                    error_detail = "empty_stdout"
                else:
                    candidate = json.loads(stdout_text, parse_constant=_reject_json_constant)
                    if not isinstance(candidate, dict):
                        fallback_reason = "malformed_output"
                        error_detail = f"expected_json_object_got_{type(candidate).__name__}"
                    else:
                        parsed_value = candidate
                        succeeded = True
            else:
                parsed_value = stdout_text
                succeeded = True
    except subprocess.TimeoutExpired as exc:
        fallback_reason = "timeout"
        is_timeout = True
        error_detail = f"{type(exc).__name__}: timeout={eff_timeout}s"
    except UnicodeDecodeError as exc:
        fallback_reason = "invalid_utf8"
        error_detail = f"{type(exc).__name__}: {exc}"
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        fallback_reason = "malformed_output"
        error_detail = f"{type(exc).__name__}: {exc}"
    except OSError as exc:
        fallback_reason = "os_error"
        error_detail = f"{type(exc).__name__}: {exc}"
    except Exception as exc:  # noqa: BLE001
        fallback_reason = "unexpected_error"
        error_detail = f"{type(exc).__name__}: {exc}"

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    now_end = time.monotonic()
    with _WIRE_MESH_BREAKER_LOCK:
        if succeeded:
            _record_native_success_unlocked(elapsed_ms)
        else:
            _record_native_failure_unlocked(
                reason=fallback_reason or "unknown_error",
                is_timeout=is_timeout,
                error=error_detail,
                latency_ms=elapsed_ms,
                now=now_end,
                failure_threshold=eff_threshold,
                was_probe=was_probe,
            )
        snap = _compute_breaker_snapshot_unlocked(
            now=now_end,
            cooldown_s=eff_cooldown,
            timeout_s=eff_timeout,
            failure_threshold=eff_threshold,
        )

    return {
        "ok": succeeded,
        "used_native": succeeded,
        "value": parsed_value,
        "native_telemetry": _build_native_telemetry(
            used_native=succeeded,
            latency_ms=elapsed_ms,
            fallback_reason=fallback_reason,
            snapshot=snap,
            short_circuited=False,
        ),
    }


def validate_peer_wire_routes(routes: Mapping[str, Any]) -> dict[str, Any]:
    """Validate peer-to-peer wire routing topology fail-closed.

    Accepts:
    - ``{peer_id: {target_peer: weight, ...}}``
    - ``{peer_id: [target_peer, ...]}``
    - ``{"peers": [...], "routes": {...}}``

    Raises ``ValueError`` on non-Mapping/empty inputs, invalid peer IDs,
    orphan target references, invalid weights (empty, non-numeric, boolean,
    negative, NaN, Inf), self-loops, or any directed routing cycle.
    """
    if not isinstance(routes, Mapping):
        raise ValueError(f"routes must be a Mapping, got {type(routes).__name__}")  # noqa: TRY004
    if not routes:
        raise ValueError("routes must not be empty")

    if "peers" in routes or "routes" in routes:
        if "peers" not in routes or "routes" not in routes:
            raise ValueError("envelope routing table must contain both 'peers' and 'routes'")
        raw_peers = routes["peers"]
        raw_adj = routes["routes"]
        if not isinstance(raw_peers, (list, tuple, set, frozenset)):
            raise ValueError(
                f"routes['peers'] must be a sequence or set, got {type(raw_peers).__name__}"
            )
        if not isinstance(raw_adj, Mapping):
            raise ValueError(
                f"routes['routes'] must be a Mapping, got {type(raw_adj).__name__}"
            )
        peers_set: set[str] = set()
        for peer in raw_peers:
            if not isinstance(peer, str) or not peer.strip():
                raise ValueError(f"invalid peer ID: {peer!r}")
            peers_set.add(peer)
        if not peers_set:
            raise ValueError("peer set must not be empty")
        adj_source: Mapping[str, Any] = raw_adj
    else:
        peers_set = set()
        for peer in routes:
            if not isinstance(peer, str) or not peer.strip():
                raise ValueError(f"invalid peer ID: {peer!r}")
            peers_set.add(peer)
        if not peers_set:
            raise ValueError("peer set must not be empty")
        adj_source = routes

    normalized: dict[str, dict[str, float]] = {peer: {} for peer in sorted(peers_set)}
    edge_count = 0

    for src, targets in adj_source.items():
        if not isinstance(src, str) or not src.strip():
            raise ValueError(f"invalid source peer ID: {src!r}")
        if src not in peers_set:
            raise ValueError(f"source peer {src!r} not in declared peer set")

        if isinstance(targets, Mapping):
            for dst, weight in targets.items():
                if not isinstance(dst, str) or not dst.strip():
                    raise ValueError(f"invalid target peer ID: {dst!r}")
                if dst not in peers_set:
                    raise ValueError(f"orphan target peer reference: {src!r} -> {dst!r}")
                if src == dst:
                    raise ValueError(f"self-loop rejected for peer {src!r}")
                if (
                    weight is None
                    or isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                ):
                    raise ValueError(
                        f"invalid weight for edge {src!r} -> {dst!r}: {weight!r}"
                    )
                w_float = float(weight)
                if math.isnan(w_float) or math.isinf(w_float):
                    raise ValueError(
                        f"non-finite weight for edge {src!r} -> {dst!r}: {weight!r}"
                    )
                if w_float < 0.0:
                    raise ValueError(
                        f"negative weight for edge {src!r} -> {dst!r}: {weight!r}"
                    )
                normalized[src][dst] = w_float
                edge_count += 1
        elif isinstance(targets, (list, tuple)):
            for dst in targets:
                if not isinstance(dst, str) or not dst.strip():
                    raise ValueError(f"invalid target peer ID: {dst!r}")
                if dst not in peers_set:
                    raise ValueError(f"orphan target peer reference: {src!r} -> {dst!r}")
                if src == dst:
                    raise ValueError(f"self-loop rejected for peer {src!r}")
                if dst not in normalized[src]:
                    normalized[src][dst] = 1.0
                    edge_count += 1
        else:
            raise ValueError(  # noqa: TRY004
                f"targets for peer {src!r} must be a Mapping or list/tuple, "
                f"got {type(targets).__name__}"
            )

    # 3-color DFS cycle detection: 0=white, 1=gray, 2=black
    color: dict[str, int] = dict.fromkeys(normalized, 0)

    def _dfs(node: str) -> None:
        color[node] = 1
        for nxt in normalized[node]:
            nxt_color = color[nxt]
            if nxt_color == 1:
                raise ValueError(f"directed routing cycle detected: {node!r} -> {nxt!r}")
            if nxt_color == 0:
                _dfs(nxt)
        color[node] = 2

    for node in normalized:
        if color[node] == 0:
            _dfs(node)

    return {
        "valid": True,
        "peer_count": len(peers_set),
        "edge_count": edge_count,
        "normalized_routes": normalized,
    }


def _to_json_safe(value: Any) -> Any:
    """Recursively convert values into strictly JSON-serializable primitives."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): _to_json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_to_json_safe(item) for item in value]
    if hasattr(value, "to_dict") and callable(value.to_dict):
        return _to_json_safe(value.to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return _to_json_safe(asdict(value))
    return str(value)


def _extract_state_delta(mapping: Mapping[str, Any]) -> dict[str, Any]:
    """Extract a state delta dict from common keys with an empty dict fallback."""
    for key in ("state_delta", "delta", "state", "payload"):
        candidate = mapping.get(key)
        if isinstance(candidate, dict):
            return dict(candidate)
    return {}


def _extract_msg_type(mapping: Mapping[str, Any], default: str = "WIRE_EVENT") -> str:
    raw = mapping.get("msg_type", default)
    if isinstance(raw, str) and raw.strip():
        return raw.strip().upper()
    return default


def _extract_entity_id(mapping: Mapping[str, Any], default: str = "mesh:event") -> str:
    raw = mapping.get("entity_id") or mapping.get("target") or default
    text = str(raw).strip()
    return text if text else default


def _validation_to_dict(result: ValidationResult) -> dict[str, Any]:
    return {
        "valid": bool(result.valid),
        "register": result.register,
        "errors": list(result.errors),
        "warnings": list(result.warnings),
        "unregistered_tokens": list(result.unregistered_tokens),
    }


def _has_critical_spooky_alerts(trace: ShadowTraceRecord) -> bool:
    """Return True if any spooky alert on a ShadowTraceRecord has CRITICAL severity."""
    for alert in trace.spooky_alerts:
        if not isinstance(alert, Mapping):
            continue
        data = alert.get("data")
        severity = data.get("severity") if isinstance(data, Mapping) else alert.get("severity")
        if str(severity or "").upper() == "CRITICAL":
            return True
    return False


def _emit_mesh_decision_effect(
    organ_id: str,
    *,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    phase: str = "bus_pre_dispatch",
    effective: bool = True,
    crashed: bool = False,
    provenance: str = "live_execution",
    latency_ms: float = 0.0,
    tokens_saved_est: int = 0,
    cost_usd_saved: float = 0.0,
    ops_dir: str | Path | None = None,
    repo_root: str | Path | None = None,
    execution_id: str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry."""
    if consumer_id == organ_id:
        return None
    try:
        from fractalpus.octopus_ledger import emitter as _ledger_emitter
    except Exception:  # noqa: BLE001
        return None
    try:
        raw_prov = provenance.strip() if isinstance(provenance, str) else ""
        canonical_prov = (
            raw_prov
            if raw_prov in ("live_execution", "dry_run", "synthetic_test")
            else "synthetic_test"
        )
        eff_flag = bool(effective and not crashed)
        eff_state = "EFFECTIVE" if eff_flag else "INVOKED"
        eff_detail = dict(detail) if isinstance(detail, Mapping) else {}
        eff_detail.setdefault("effectiveness_state", eff_state)
        emit_fn = getattr(_ledger_emitter, "emit_decision_effect", None)
        if callable(emit_fn):
            return emit_fn(
                organ_id,
                consumer_id=consumer_id,
                activation_mechanism=activation_mechanism,
                before=before,
                after=after,
                receipt_id=receipt_id,
                phase=phase,
                effective=eff_flag,
                crashed=bool(crashed),
                provenance=canonical_prov,
                latency_ms=latency_ms,
                tokens_saved_est=tokens_saved_est,
                cost_usd_saved=cost_usd_saved,
                ops_dir=ops_dir,
                repo_root=repo_root,
                execution_id=execution_id,
                detail=eff_detail,
            )
        record_fn = getattr(_ledger_emitter, "record_organ_activation", None)
        if not callable(record_fn):
            return None
        eff_ops = (
            Path(ops_dir)
            if ops_dir is not None
            else (Path(repo_root) / ".ops" if repo_root is not None else None)
        )
        decision_contract = {
            "schema_version": "DecisionContractV1",
            "producer_id": organ_id,
            "identified_consumer": consumer_id,
            "activation_mechanism": activation_mechanism,
            "default_on": True,
        }
        decision_effect = {
            "schema_version": "DecisionEffectV1",
            "producer_id": organ_id,
            "claimed_state": eff_state,
            "provenance": canonical_prov,
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": eff_flag,
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        return record_fn(
            organ_id,
            phase=phase,
            invoked=True,
            effective=eff_flag,
            latency_ms=latency_ms,
            tokens_saved_est=tokens_saved_est,
            cost_usd_saved=cost_usd_saved,
            detail=eff_detail,
            ops_dir=eff_ops,
            execution_id=execution_id,
            provenance=canonical_prov,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
        )
    except Exception:  # noqa: BLE001
        return None


def _emit_organ_lifecycle(
    repo_root: str | Path | None,
    *,
    capability_id: str,
    execution_id: str,
    succeeded: bool,
    provenance: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Emit chained ``invoked -> executed -> effective`` ledger events for an organ.

    When ``repo_root is None``, returns ``[]`` immediately with zero disk writes.
    When ``succeeded`` is False, emits only ``invoked`` and never emits
    ``executed`` or ``effective``.
    """
    if repo_root is None:
        return []

    safe_prov = _to_json_safe(provenance) if isinstance(provenance, Mapping) else {}
    if not isinstance(safe_prov, dict):
        safe_prov = {}

    if succeeded:
        return emit_organ_receipt(
            repo_root,
            capability_id=capability_id,
            execution_id=execution_id,
            effective=True,
            evidence=safe_prov,
        )["events"]

    invoked = record_capability_event(
        repo_root,
        stage="invoked",
        capability_id=capability_id,
        execution_id=execution_id,
        provenance="live_execution",
        detail=safe_prov,
    )
    return [_to_json_safe(invoked)]


def _find_banned_models(payload: Mapping[str, Any]) -> list[str]:
    """Inspect top-level and nested model fields for banned model tokens."""
    found: list[str] = []

    def _check_value(val: Any) -> None:
        if isinstance(val, str):
            low = val.lower()
            for token in REV48_BANNED_TOKENS:
                if token in low and val not in found:
                    found.append(val)
                    break
        elif isinstance(val, (list, tuple, set, frozenset)):
            for item in val:
                _check_value(item)
        elif isinstance(val, Mapping):
            for nested_val in val.values():
                _check_value(nested_val)

    def _scan_mapping(mapping: Mapping[str, Any], depth: int = 0) -> None:
        if depth > 4:
            return
        for key in _MODEL_FIELD_KEYS:
            if key in mapping:
                _check_value(mapping[key])
        for container_key in _NESTED_MODEL_CONTAINER_KEYS:
            nested = mapping.get(container_key)
            if isinstance(nested, Mapping):
                _scan_mapping(nested, depth + 1)

    _scan_mapping(payload)
    return found


def _build_receipt_sha256(receipt_body: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest over canonical JSON."""
    encoded = json.dumps(receipt_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def escalate_wire_modality(
    event_spec: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministic-first wire-mesh modality escalation with verifiable receipt."""
    execution_id = f"wmesh_esc_{uuid.uuid4().hex[:12]}"
    receipt_id = f"rcpt_esc_{uuid.uuid4().hex[:12]}"

    if not isinstance(event_spec, dict):
        err = f"event_spec must be a dict, got {type(event_spec).__name__}"
        chain = [
            {
                "tier": "wire_delta_fwp3",
                "status": "blocked",
                "reason": err,
            }
        ]
        receipt_body = {
            "receipt_id": receipt_id,
            "initial_tier": "wire_delta_fwp3",
            "selected_tier": None,
            "escalated": False,
            "escalation_chain": chain,
            "rationale": [err],
            "banned_models_enforced": True,
        }
        receipt = {
            **receipt_body,
            "receipt_sha256": _build_receipt_sha256(receipt_body),
        }
        return _to_json_safe(
            {
                "ok": False,
                "status": "blocked",
                "execution_id": execution_id,
                "roundtrip_verified": False,
                "banned_models_enforced": True,
                "escalation_receipt": receipt,
                "routing_receipt": receipt,
                "errors": [err],
            }
        )

    banned = _find_banned_models(event_spec)
    if banned:
        err = f"Banned model rejected: {', '.join(banned)}"
        chain = [
            {
                "tier": "wire_delta_fwp3",
                "status": "blocked",
                "reason": err,
            }
        ]
        receipt_body = {
            "receipt_id": receipt_id,
            "initial_tier": "wire_delta_fwp3",
            "selected_tier": None,
            "escalated": False,
            "escalation_chain": chain,
            "rationale": [err],
            "banned_models_enforced": True,
        }
        receipt = {
            **receipt_body,
            "receipt_sha256": _build_receipt_sha256(receipt_body),
        }
        return _to_json_safe(
            {
                "ok": False,
                "status": "blocked",
                "execution_id": execution_id,
                "roundtrip_verified": False,
                "banned_models_enforced": True,
                "escalation_receipt": receipt,
                "routing_receipt": receipt,
                "errors": [err],
            }
        )

    requested_raw = event_spec.get("target_modality") or event_spec.get("modality")
    requested = str(requested_raw).strip().lower() if requested_raw is not None else ""
    requires_cli = bool(event_spec.get("requires_cli", False))
    requires_browser = bool(event_spec.get("requires_browser", False))
    requires_system2 = bool(event_spec.get("requires_system2", False))
    wire_roundtrip_ok = event_spec.get("wire_roundtrip_ok", True) is not False
    allow_system2_fallback = event_spec.get("allow_system2_fallback", True)

    target_tier = "wire_delta_fwp3"
    rationale: list[str] = []

    if requested in WIRE_MODALITY_TIERS:
        target_tier = requested
        rationale.append(f"requested modality={requested}")
    if requires_system2 and WIRE_MODALITY_TIERS.index("system2_escalation") > WIRE_MODALITY_TIERS.index(target_tier):
        target_tier = "system2_escalation"
        rationale.append("requires_system2=True")
    elif requires_browser and WIRE_MODALITY_TIERS.index("headless_dom") > WIRE_MODALITY_TIERS.index(target_tier):
        target_tier = "headless_dom"
        rationale.append("requires_browser=True")
    elif requires_cli and WIRE_MODALITY_TIERS.index("cli_api") > WIRE_MODALITY_TIERS.index(target_tier):
        target_tier = "cli_api"
        rationale.append("requires_cli=True")
    elif not wire_roundtrip_ok and target_tier == "wire_delta_fwp3":
        target_tier = "cli_api"
        rationale.append("wire_roundtrip_ok=False; escalating from wire_delta_fwp3 to cli_api")

    if not rationale:
        rationale.append("deterministic wire_delta_fwp3 sufficient")

    escalation_chain: list[dict[str, str]] = []
    selected_tier: str | None = None
    status = "selected"
    ok = True
    errors: list[str] = []

    target_idx = WIRE_MODALITY_TIERS.index(target_tier)
    for idx, tier in enumerate(WIRE_MODALITY_TIERS):
        if idx < target_idx:
            if tier == "wire_delta_fwp3" and not wire_roundtrip_ok:
                reason = "wire_roundtrip_ok=False"
            else:
                reason = f"escalating toward {target_tier}"
            escalation_chain.append({"tier": tier, "status": "declined", "reason": reason})
            continue
        if tier == "system2_escalation" and allow_system2_fallback is False:
            reason = "system2_escalation blocked because allow_system2_fallback is explicitly False"
            escalation_chain.append({"tier": tier, "status": "blocked", "reason": reason})
            status = "blocked"
            ok = False
            errors.append(reason)
            rationale.append(reason)
            break
        reason = "; ".join(rationale)
        escalation_chain.append({"tier": tier, "status": "selected", "reason": reason})
        selected_tier = tier
        break

    receipt_body = {
        "receipt_id": receipt_id,
        "initial_tier": "wire_delta_fwp3",
        "selected_tier": selected_tier,
        "escalated": bool(selected_tier is not None and selected_tier != "wire_delta_fwp3"),
        "escalation_chain": escalation_chain,
        "rationale": rationale,
        "banned_models_enforced": True,
    }
    receipt = {
        **receipt_body,
        "receipt_sha256": _build_receipt_sha256(receipt_body),
    }

    return _to_json_safe(
        {
            "ok": ok,
            "status": status,
            "execution_id": execution_id,
            "roundtrip_verified": bool(wire_roundtrip_ok and ok),
            "banned_models_enforced": True,
            "escalation_receipt": receipt,
            "routing_receipt": receipt,
            "errors": errors,
        }
    )


def roundtrip_wire_frame(
    payload: dict[str, Any],
    repo_root: str | Path | None = None,
    *,
    use_native: bool | None = None,
    native_timeout_s: float | None = None,
    native_cooldown_s: float | None = None,
) -> dict[str, Any]:
    """Encode (or validate caller-supplied) ``!FWP3`` wire frame and verify roundtrip."""
    t0 = time.perf_counter()
    execution_id = f"wmesh_rt_{uuid.uuid4().hex[:12]}"
    errors: list[str] = []
    wants_native = (
        _env_truthy("FRACTALPUS_WIRE_MESH_USE_NATIVE")
        if use_native is None
        else bool(use_native)
    )

    if not isinstance(payload, dict):
        err = f"payload must be a dict, got {type(payload).__name__}"
        errors.append(err)
        ledger_events = _emit_organ_lifecycle(
            repo_root,
            capability_id="wire_protocol",
            execution_id=f"{execution_id}_wire_protocol",
            succeeded=False,
            provenance={
                "source": "octopus_mesh.wire_mesh.roundtrip_wire_frame",
                "dispatch_execution_id": execution_id,
                "error": err,
            },
        )
        if repo_root is not None:
            _emit_mesh_decision_effect(
                "fractalpus.octopus_mesh.wire_mesh",
                consumer_id="bus_pre_dispatch.wire_mesh_consumer",
                activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
                before="frame:invalid_payload",
                after="roundtrip_verified=False:ok=False:invalid_payload",
                receipt_id=execution_id,
                phase="bus_pre_dispatch",
                effective=False,
                provenance="live_execution",
                latency_ms=round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4),
                repo_root=repo_root,
                execution_id=f"{execution_id}:wire_roundtrip_decision",
                detail={"operation": "roundtrip_wire_frame", "error": err},
            )
        return {
            "ok": False,
            "execution_id": execution_id,
            "wire_frame": None,
            "decoded": None,
            "roundtrip_verified": False,
            "validation": {
                "valid": False,
                "register": "UNKNOWN",
                "errors": list(errors),
                "warnings": [],
                "unregistered_tokens": [],
            },
            "errors": errors,
            "organs_invoked": ["wire_protocol"],
            "ledger_events": ledger_events,
            "native_telemetry": _passive_native_telemetry(),
        }

    banned = _find_banned_models(payload)
    if banned:
        err = f"Banned model rejected: {', '.join(banned)}"
        errors.append(err)
        return _to_json_safe(
            {
                "ok": False,
                "execution_id": execution_id,
                "wire_frame": None,
                "decoded": None,
                "roundtrip_verified": False,
                "banned_models_enforced": True,
                "validation": {
                    "valid": False,
                    "register": "UNKNOWN",
                    "errors": list(errors),
                    "warnings": [],
                    "unregistered_tokens": [],
                },
                "errors": errors,
                "organs_invoked": [],
                "ledger_events": [],
                "native_telemetry": _passive_native_telemetry(),
            }
        )

    msg_type = _extract_msg_type(payload)
    entity_id = _extract_entity_id(payload)
    state_delta = _extract_state_delta(payload)
    raw_extra = payload.get("extra_delta")
    extra_delta: dict[str, Any] | None = dict(raw_extra) if isinstance(raw_extra, dict) else None
    explicit_wire_frame = "wire_frame" in payload and payload["wire_frame"] is not None
    if repo_root is not None and not work_allowed(Path(repo_root), payload):
        repo_root = None

    wire_frame: str | None = None
    decoded_frame: DecodedFrame | None = None
    validation_dict: dict[str, Any] = {
        "valid": False,
        "register": "UNKNOWN",
        "errors": [],
        "warnings": [],
        "unregistered_tokens": [],
    }
    roundtrip_verified = False

    graph = EvidenceGraph()
    try:
        graph.upsert(entity_id, state_delta)
    except (ValueError, TypeError) as exc:
        errors.append(f"{type(exc).__name__}: {exc}")

    if not errors:
        if explicit_wire_frame:
            candidate_frame = payload["wire_frame"]
            if not isinstance(candidate_frame, str):
                errors.append(f"wire_frame must be a str, got {type(candidate_frame).__name__}")
                validation_dict = {
                    "valid": False,
                    "register": "UNKNOWN",
                    "errors": list(errors),
                    "warnings": [],
                    "unregistered_tokens": [],
                }
            else:
                wire_frame = candidate_frame
                try:
                    val_res = validate_wire_message(wire_frame, evidence_graph=graph)
                    validation_dict = _validation_to_dict(val_res)
                    if not val_res.valid:
                        errors.extend(val_res.errors)
                    decoded_frame = decode_delta_ref(wire_frame, graph)
                except (WireProtocolError, ValueError, TypeError) as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"
                    if err_msg not in errors:
                        errors.append(err_msg)
        else:
            try:
                wire_frame = encode_delta_ref(msg_type, entity_id, graph, extra_delta=extra_delta)
                val_res = validate_wire_message(wire_frame, evidence_graph=graph)
                validation_dict = _validation_to_dict(val_res)
                if not val_res.valid:
                    errors.extend(val_res.errors)
                decoded_frame = decode_delta_ref(wire_frame, graph)
            except (WireProtocolError, ValueError, TypeError) as exc:
                errors.append(f"{type(exc).__name__}: {exc}")

    if decoded_frame is not None and bool(validation_dict.get("valid", False)):
        decoded_state = decoded_frame.payload.get("state")
        if isinstance(decoded_state, dict):
            expected_state = dict(state_delta)
            if extra_delta:
                expected_state.update(extra_delta)
            state_ok = all(
                k in decoded_state and decoded_state[k] == v for k, v in expected_state.items()
            )
            extra_ok = True
            if extra_delta:
                inline = decoded_frame.payload.get("inline_delta")
                extra_ok = isinstance(inline, dict) and all(
                    k in inline and inline[k] == v for k, v in extra_delta.items()
                )
            if not state_ok:
                errors.append("Decoded !FWP3 state does not match input state_delta")
            if not extra_ok:
                errors.append("Decoded !FWP3 inline_delta does not match input extra_delta")
            roundtrip_verified = state_ok and extra_ok and len(errors) == 0
        else:
            errors.append("Decoded !FWP3 payload missing state mapping")

    native_telemetry: dict[str, Any]
    if wants_native and isinstance(wire_frame, str) and wire_frame:
        native_res = invoke_wire_mesh_native(
            ["fwp3-validate", wire_frame],
            timeout_s=native_timeout_s,
            cooldown_s=native_cooldown_s,
            expect_json=True,
        )
        native_telemetry = native_res["native_telemetry"]
    else:
        native_telemetry = _passive_native_telemetry()

    ok = bool(roundtrip_verified and len(errors) == 0)
    ledger_events = _emit_organ_lifecycle(
        repo_root,
        capability_id="wire_protocol",
        execution_id=f"{execution_id}_wire_protocol",
        succeeded=ok and bool(state_delta or extra_delta or explicit_wire_frame),
        provenance={
            "source": "octopus_mesh.wire_mesh.roundtrip_wire_frame",
            "dispatch_execution_id": execution_id,
            "msg_type": msg_type,
            "entity_id": entity_id,
            "explicit_wire_frame": explicit_wire_frame,
            "roundtrip_verified": roundtrip_verified,
        },
    )
    if repo_root is not None:
        _emit_mesh_decision_effect(
            "fractalpus.octopus_mesh.wire_mesh",
            consumer_id="bus_pre_dispatch.wire_mesh_consumer",
            activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
            before=f"frame:{msg_type}:{entity_id}:raw",
            after=f"roundtrip_verified={roundtrip_verified}:ok={ok}:errors={len(errors)}",
            receipt_id=execution_id,
            phase="bus_pre_dispatch",
            effective=bool(ok and (state_delta or extra_delta or explicit_wire_frame)),
            provenance="live_execution",
            latency_ms=round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4),
            repo_root=repo_root,
            execution_id=f"{execution_id}:wire_roundtrip_decision",
            detail={
                "operation": "roundtrip_wire_frame",
                "msg_type": msg_type,
                "entity_id": entity_id,
                "roundtrip_verified": roundtrip_verified,
            },
        )

    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "wire_frame": wire_frame,
            "decoded": decoded_frame.to_dict() if decoded_frame is not None else None,
            "roundtrip_verified": roundtrip_verified,
            "validation": validation_dict,
            "errors": errors,
            "organs_invoked": ["wire_protocol"],
            "ledger_events": ledger_events,
            "native_telemetry": native_telemetry,
        }
    )


def _build_workflow_config(ci_event: Mapping[str, Any]) -> WorkflowGenConfig:
    """Construct a WorkflowGenConfig using only known fields."""
    merged: dict[str, Any] = {}
    nested = ci_event.get("config")
    if isinstance(nested, Mapping):
        for key in _WORKFLOW_CONFIG_FIELDS:
            if key in nested:
                merged[key] = nested[key]
    for key in _WORKFLOW_CONFIG_FIELDS:
        if key in ci_event:
            merged[key] = ci_event[key]

    if "stacks" in merged:
        raw_stacks = merged["stacks"]
        if isinstance(raw_stacks, (list, tuple)):
            merged["stacks"] = tuple(str(s) for s in raw_stacks)
        else:
            raise TypeError(f"stacks must be a list or tuple, got {type(raw_stacks).__name__}")

    return WorkflowGenConfig(**merged)


def bridge_ci_event(
    ci_event: dict[str, Any],
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Generate, validate, and optionally write a GitHub Actions guard workflow."""
    t0 = time.perf_counter()
    execution_id = f"wmesh_ci_{uuid.uuid4().hex[:12]}"
    errors: list[str] = []
    action = "validate_workflow"
    workflow_yaml: str | None = None
    validation: dict[str, Any] = {"valid": False, "errors": []}
    written_result: dict[str, Any] | None = None
    ok = False

    if not isinstance(ci_event, dict):
        errors.append(f"ci_event must be a dict, got {type(ci_event).__name__}")
        validation = {"valid": False, "errors": list(errors)}
        ledger_events = _emit_organ_lifecycle(
            repo_root,
            capability_id="bridges.gh_actions_bridge",
            execution_id=f"{execution_id}_gh_actions_bridge",
            succeeded=False,
            provenance={
                "source": "octopus_mesh.wire_mesh.bridge_ci_event",
                "dispatch_execution_id": execution_id,
                "action": action,
                "error": errors[0],
            },
        )
        if repo_root is not None:
            _emit_mesh_decision_effect(
                "fractalpus.octopus_mesh.wire_mesh",
                consumer_id="bus_pre_dispatch.wire_mesh_consumer",
                activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
                before=f"ci_event:{action}:invalid_input",
                after="action=validate_workflow:valid=False:ok=False",
                receipt_id=execution_id,
                phase="bus_pre_dispatch",
                effective=False,
                provenance="live_execution",
                latency_ms=round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4),
                repo_root=repo_root,
                execution_id=f"{execution_id}:bridge_ci_decision",
                detail={"operation": "bridge_ci_event", "action": action, "error": errors[0]},
            )
        return {
            "ok": False,
            "execution_id": execution_id,
            "action": action,
            "workflow_yaml": None,
            "validation": validation,
            "written_result": None,
            "errors": errors,
            "organs_invoked": ["bridges.gh_actions_bridge"],
            "ledger_events": ledger_events,
        }

    if repo_root is not None and not work_allowed(Path(repo_root), ci_event):
        repo_root = None
    wants_write = bool(ci_event.get("write")) and repo_root is not None
    has_raw_yaml = "workflow_yaml" in ci_event and ci_event["workflow_yaml"] is not None

    if has_raw_yaml:
        action = "validate_workflow"
        raw_yaml = ci_event["workflow_yaml"]
        if not isinstance(raw_yaml, str):
            errors.append(f"workflow_yaml must be a str, got {type(raw_yaml).__name__}")
            validation = {"valid": False, "errors": list(errors)}
        else:
            workflow_yaml = raw_yaml
            validation = _to_json_safe(validate_workflow_yaml(workflow_yaml))
            if not validation.get("valid", False):
                errors.extend(str(e) for e in validation.get("errors", []))
            if wants_write:
                errors.append(
                    "Refusing to write caller-supplied raw workflow_yaml; "
                    "omit workflow_yaml and supply WorkflowGenConfig fields instead."
                )
            ok = bool(validation.get("valid", False)) and len(errors) == 0
    else:
        action = "write_workflow" if wants_write else "generate_workflow"
        cfg: WorkflowGenConfig | None = None
        try:
            cfg = _build_workflow_config(ci_event)
            workflow_yaml = generate_gh_actions_workflow(cfg)
            validation = _to_json_safe(validate_workflow_yaml(workflow_yaml))
            if not validation.get("valid", False):
                errors.extend(str(e) for e in validation.get("errors", []))
            ok = bool(validation.get("valid", False)) and len(errors) == 0
        except (ValueError, TypeError) as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            validation = {"valid": False, "errors": list(errors)}
            ok = False

        if ok and wants_write and cfg is not None and repo_root is not None:
            try:
                written_result = _to_json_safe(
                    write_gh_actions_workflow(
                        repo_root,
                        out_path=ci_event.get("out_path"),
                        config=cfg,
                    )
                )
            except (ValueError, TypeError, OSError) as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                written_result = None
                ok = False

    ledger_events = _emit_organ_lifecycle(
        repo_root,
        capability_id="bridges.gh_actions_bridge",
        execution_id=f"{execution_id}_gh_actions_bridge",
        succeeded=ok and (not wants_write or bool(written_result and written_result.get("written"))),
        provenance={
            "source": "octopus_mesh.wire_mesh.bridge_ci_event",
            "dispatch_execution_id": execution_id,
            "action": action,
            "written": bool(written_result and written_result.get("written")),
            "valid": bool(validation.get("valid", False)),
        },
    )
    if repo_root is not None:
        _emit_mesh_decision_effect(
            "fractalpus.octopus_mesh.wire_mesh",
            consumer_id="bus_pre_dispatch.wire_mesh_consumer",
            activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
            before=f"ci_event:{action}:pending",
            after=f"action={action}:valid={bool(validation.get('valid', False))}:ok={ok}",
            receipt_id=execution_id,
            phase="bus_pre_dispatch",
            effective=bool(ok),
            provenance="live_execution",
            latency_ms=round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4),
            repo_root=repo_root,
            execution_id=f"{execution_id}:bridge_ci_decision",
            detail={
                "operation": "bridge_ci_event",
                "action": action,
                "written": bool(written_result and written_result.get("written")),
                "valid": bool(validation.get("valid", False)),
            },
        )

    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "action": action,
            "workflow_yaml": workflow_yaml,
            "validation": validation,
            "written_result": written_result,
            "errors": errors,
            "organs_invoked": ["bridges.gh_actions_bridge"],
            "ledger_events": ledger_events,
        }
    )


def dispatch_wire_frame(
    event_spec: dict[str, Any],
    repo_root: str | Path | None = None,
    *,
    use_native: bool | None = None,
    native_timeout_s: float | None = None,
    native_cooldown_s: float | None = None,
) -> dict[str, Any]:
    """Dispatch a wire event across ``wire_protocol``, ``wire_fleet_bridge``, and optional GH bridge."""
    t0 = time.perf_counter()
    execution_id = f"wmesh_{uuid.uuid4().hex[:12]}"

    if not isinstance(event_spec, dict):
        return {
            "ok": False,
            "execution_id": execution_id,
            "wire_frame": None,
            "decoded": None,
            "roundtrip_verified": False,
            "fleet_bridge_result": None,
            "gh_bridge_result": None,
            "organs_invoked": [],
            "ledger_events": [],
            "errors": [f"event_spec must be a dict, got {type(event_spec).__name__}"],
            "native_telemetry": _passive_native_telemetry(),
        }

    banned = _find_banned_models(event_spec)
    if banned:
        err = f"Banned model rejected: {', '.join(banned)}"
        esc_res = escalate_wire_modality(event_spec, repo_root=None)
        return _to_json_safe(
            {
                "ok": False,
                "execution_id": execution_id,
                "wire_frame": None,
                "decoded": None,
                "roundtrip_verified": False,
                "banned_models_enforced": True,
                "fleet_bridge_result": None,
                "gh_bridge_result": None,
                "escalation_receipt": esc_res.get("escalation_receipt"),
                "routing_receipt": esc_res.get("routing_receipt"),
                "organs_invoked": [],
                "ledger_events": [],
                "errors": [err],
            }
        )

    if repo_root is not None and not work_allowed(Path(repo_root), event_spec):
        repo_root = None

    for route_key in ("peer_routes", "routing_table"):
        if route_key in event_spec and event_spec[route_key] is not None:
            try:
                validate_peer_wire_routes(event_spec[route_key])
            except ValueError as exc:
                return {
                    "ok": False,
                    "execution_id": execution_id,
                    "wire_frame": None,
                    "decoded": None,
                    "roundtrip_verified": False,
                    "fleet_bridge_result": None,
                    "gh_bridge_result": None,
                    "organs_invoked": [],
                    "ledger_events": [],
                    "errors": [str(exc)],
                }

    msg_type = _extract_msg_type(event_spec)
    entity_id = _extract_entity_id(event_spec)
    state_delta = _extract_state_delta(event_spec)
    raw_extra = event_spec.get("extra_delta")
    extra_delta: dict[str, Any] | None = dict(raw_extra) if isinstance(raw_extra, dict) else None
    prose_text = str(event_spec.get("prose_text", "") or "")
    raw_expected_action = event_spec.get("expected_action")
    expected_action = str(raw_expected_action) if raw_expected_action is not None else None
    event_eliminable = bool(event_spec.get("event_eliminable", True))

    organs_invoked: list[str] = []
    ledger_events: list[dict[str, Any]] = []
    errors: list[str] = []

    # 1. wire_protocol roundtrip
    rt_payload: dict[str, Any] = {
        "msg_type": msg_type,
        "entity_id": entity_id,
        "state_delta": state_delta,
    }
    if extra_delta is not None:
        rt_payload["extra_delta"] = extra_delta
    if "wire_frame" in event_spec and event_spec["wire_frame"] is not None:
        rt_payload["wire_frame"] = event_spec["wire_frame"]

    eff_use_native = (
        event_spec.get("use_native")
        if use_native is None and isinstance(event_spec.get("use_native"), bool)
        else use_native
    )
    rt_res = roundtrip_wire_frame(
        rt_payload,
        repo_root=repo_root,
        use_native=eff_use_native,
        native_timeout_s=native_timeout_s,
        native_cooldown_s=native_cooldown_s,
    )
    native_telemetry = rt_res.get("native_telemetry") or _passive_native_telemetry()
    rt_ok = bool(rt_res.get("ok", False))
    organs_invoked.extend(rt_res.get("organs_invoked", []))
    ledger_events.extend(rt_res.get("ledger_events", []))
    errors.extend(rt_res.get("errors", []))

    # 2. wire_fleet_bridge shadow observation
    telemetry_path = (
        Path(repo_root) / ".ops" / "wire_shadow_telemetry.jsonl"
        if repo_root is not None
        else None
    )
    bridge = default_fleet_bridge(telemetry_path=telemetry_path)
    if entity_id.startswith("repo:"):
        for rule in default_federation_standing_rules():
            bridge.subscribe_rule(rule)

    trace = bridge.shadow_observe(
        msg_type,
        entity_id,
        state_delta,
        prose_text=prose_text,
        expected_action=expected_action,
        event_eliminable=event_eliminable,
        write_telemetry=(repo_root is not None),
    )
    critical_alert = _has_critical_spooky_alerts(trace)
    fleet_ok = (trace.error is None) and bool(trace.roundtrip_ok) and not critical_alert
    if not fleet_ok:
        if trace.error is not None:
            errors.append(f"wire_fleet_bridge error: {trace.error}")
        elif critical_alert:
            errors.append("wire_fleet_bridge emitted CRITICAL spooky alert")
        elif not trace.roundtrip_ok:
            errors.append("wire_fleet_bridge roundtrip_ok is False")

    organs_invoked.append("wire_fleet_bridge")
    fleet_events = _emit_organ_lifecycle(
        repo_root,
        capability_id="wire_fleet_bridge",
        execution_id=f"{execution_id}_wire_fleet_bridge",
        succeeded=rt_ok and fleet_ok and bool(state_delta or prose_text),
        provenance={
            "source": "octopus_mesh.wire_mesh.dispatch_wire_frame",
            "dispatch_execution_id": execution_id,
            "trace_id": trace.trace_id,
            "msg_type": msg_type,
            "entity_id": entity_id,
            "register_used": trace.register_used,
            "roundtrip_ok": bool(trace.roundtrip_ok),
            "critical_spooky_alert": critical_alert,
        },
    )
    ledger_events.extend(fleet_events)

    # 3. Optional bridges.gh_actions_bridge dispatch
    ci_payload: dict[str, Any] | None = None
    for key in ("ci_event", "gh_actions", "github_actions"):
        candidate = event_spec.get(key)
        if isinstance(candidate, dict):
            ci_payload = candidate
            break
    if ci_payload is None and event_spec.get("bridge") == "gh_actions":
        ci_payload = {}

    gh_called = ci_payload is not None
    gh_ok = True
    gh_bridge_result: dict[str, Any] | None = None
    if ci_payload is not None:
        gh_bridge_result = bridge_ci_event(ci_payload, repo_root=repo_root)
        gh_ok = bool(gh_bridge_result.get("ok", False))
        organs_invoked.extend(gh_bridge_result.get("organs_invoked", []))
        ledger_events.extend(gh_bridge_result.get("ledger_events", []))
        errors.extend(gh_bridge_result.get("errors", []))

    esc_input = dict(event_spec)
    esc_input["wire_roundtrip_ok"] = bool(rt_res.get("roundtrip_verified", False))
    esc_res = escalate_wire_modality(esc_input, repo_root=None)
    if not esc_res.get("ok", False):
        errors.extend(esc_res.get("errors", []))
    ok = bool(rt_ok and fleet_ok and esc_res.get("ok", False) and (gh_ok if gh_called else True))
    if repo_root is not None:
        _emit_mesh_decision_effect(
            "fractalpus.octopus_mesh.wire_mesh",
            consumer_id="bus_pre_dispatch.wire_mesh_consumer",
            activation_mechanism="bus_pre_dispatch:octopus_mesh.wire_frame.dispatched",
            before=f"wire_event:{msg_type}:{entity_id}:pending",
            after=f"roundtrip={bool(rt_res.get('roundtrip_verified', False))}:fleet_ok={fleet_ok}:gh_called={gh_called}:ok={ok}",
            receipt_id=execution_id,
            phase="bus_pre_dispatch",
            effective=bool(ok and rt_ok and fleet_ok and (state_delta or extra_delta or prose_text)),
            provenance="live_execution",
            latency_ms=round(max(0.0, (time.perf_counter() - t0) * 1000.0), 4),
            repo_root=repo_root,
            execution_id=f"{execution_id}:wire_dispatch_decision",
            detail={
                "operation": "dispatch_wire_frame",
                "msg_type": msg_type,
                "entity_id": entity_id,
                "roundtrip_verified": bool(rt_res.get("roundtrip_verified", False)),
                "fleet_ok": bool(fleet_ok),
                "gh_called": bool(gh_called),
            },
        )
    return _to_json_safe(
        {
            "ok": ok,
            "execution_id": execution_id,
            "wire_frame": rt_res.get("wire_frame"),
            "decoded": rt_res.get("decoded"),
            "roundtrip_verified": bool(rt_res.get("roundtrip_verified", False)),
            "banned_models_enforced": True,
            "fleet_bridge_result": trace.to_dict(),
            "gh_bridge_result": gh_bridge_result,
            "escalation_receipt": esc_res.get("escalation_receipt"),
            "routing_receipt": esc_res.get("routing_receipt"),
            "organs_invoked": organs_invoked,
            "ledger_events": ledger_events,
            "errors": errors,
            "native_telemetry": native_telemetry,
        }
    )
