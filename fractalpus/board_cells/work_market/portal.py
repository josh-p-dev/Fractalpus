"""Native ``fractalpus-native board-ship`` portal, deterministic replay, and telemetry.

Includes an isolated-wheel-safe ``try/except ImportError`` fallback for
``windows_silent_subprocess_kwargs`` and fail-open telemetry emission.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable

from fractalpus.board_cells.glob_overlap import globs_may_overlap, normalize_owned_glob
from fractalpus.board_cells.work_market.ledger import (
    EVENT_BID_SUBMITTED,
    EVENT_HEAD_SHA_VERIFIED,
    EVENT_LEASE_EXPIRED_REQUEUED,
    EVENT_LEASE_GRANTED,
    EVENT_LEASE_HEARTBEAT,
    EVENT_MERGED,
    EVENT_TASK_POSTED,
    GENESIS_PREV_HASH,
    ORGAN_ID,
    REQUIRED_EVENT_FIELDS,
    SCHEMA_VERSION,
    WorkMarketError,
    read_events,
)

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:

    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            return {"creationflags": flags}
        return {}


_UNSUPPORTED_MARKERS: tuple[str, ...] = (
    "unknown subcommand",
    "unrecognized",
    "not implemented",
    "unsupported",
)


# ---------------------------------------------------------------------------
# Deterministic State Replay (Pure Function — Zero Wall-Clock Calls)
# ---------------------------------------------------------------------------


def replay_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Deterministically reconstruct full work-market state purely from ``events``."""
    tasks: dict[str, dict[str, Any]] = {}
    bids: dict[str, list[dict[str, Any]]] = {}
    active_leases: dict[str, dict[str, Any]] = {}
    expired_leases: list[dict[str, Any]] = []
    verified_head_shas: dict[str, dict[str, Any]] = {}
    merged_tasks: dict[str, dict[str, Any]] = {}
    fencing_counter = 0
    head_seq = 0
    head_hash = GENESIS_PREV_HASH

    for idx, event in enumerate(events):
        if not isinstance(event, dict):
            raise WorkMarketError(
                f"Event at index {idx} must be a dict, got {type(event).__name__}.",
                reason_code="INVALID_EVENT",
                detail={"index": idx},
            )
        missing = [field for field in REQUIRED_EVENT_FIELDS if field not in event]
        if missing:
            raise WorkMarketError(
                f"Event at index {idx} is missing required fields: {missing}.",
                reason_code="INVALID_EVENT",
                detail={"index": idx, "missing": missing},
            )
        payload = event["payload"]
        if not isinstance(payload, dict):
            raise WorkMarketError(
                f"Event at index {idx} payload must be a dict.",
                reason_code="INVALID_EVENT",
                detail={"index": idx},
            )
        seq = int(event["seq"])
        event_type = str(event["event_type"])
        ts = str(event["timestamp_utc"])
        ehash = str(event["event_hash"])
        head_seq = seq
        head_hash = ehash

        if event_type == EVENT_TASK_POSTED:
            task_id = str(payload["task_id"])
            tasks[task_id] = {
                "task_id": task_id,
                "title": str(payload["title"]),
                "owned_globs": list(payload["owned_globs"]),
                "description": str(payload.get("description", "")),
                "priority": payload.get("priority", 0),
                "metadata": dict(payload.get("metadata") or {}),
                "status": "OPEN",
                "posted_at": ts,
                "posted_seq": seq,
                "current_fencing_token": None,
                "active_worker_id": None,
                "merged_at": None,
                "merged_head_sha": None,
            }
            bids.setdefault(task_id, [])

        elif event_type == EVENT_BID_SUBMITTED:
            task_id = str(payload["task_id"])
            bids.setdefault(task_id, []).append(
                {
                    "task_id": task_id,
                    "worker_id": str(payload["worker_id"]),
                    "bid_score": payload["bid_score"],
                    "metadata": dict(payload.get("metadata") or {}),
                    "submitted_at": ts,
                    "seq": seq,
                }
            )

        elif event_type == EVENT_LEASE_GRANTED:
            task_id = str(payload["task_id"])
            token = int(payload["fencing_token"])
            if token > fencing_counter:
                fencing_counter = token
            lease = {
                "task_id": task_id,
                "worker_id": str(payload["worker_id"]),
                "fencing_token": token,
                "owned_globs": list(payload["owned_globs"]),
                "ttl_seconds": float(payload["ttl_seconds"]),
                "granted_at": ts,
                "last_heartbeat_at": ts,
                "expires_at": str(payload["expires_at"]),
                "granted_seq": seq,
            }
            active_leases[task_id] = lease
            verified_head_shas.pop(task_id, None)
            if task_id in tasks:
                tasks[task_id]["status"] = "LEASED"
                tasks[task_id]["current_fencing_token"] = token
                tasks[task_id]["active_worker_id"] = lease["worker_id"]

        elif event_type == EVENT_LEASE_HEARTBEAT:
            task_id = str(payload["task_id"])
            token = int(payload["fencing_token"])
            lease = active_leases.get(task_id)
            if lease is not None and int(lease["fencing_token"]) == token:
                lease["last_heartbeat_at"] = ts
                lease["ttl_seconds"] = float(payload["ttl_seconds"])
                lease["expires_at"] = str(payload["expires_at"])

        elif event_type == EVENT_HEAD_SHA_VERIFIED:
            task_id = str(payload["task_id"])
            verified_head_shas[task_id] = {
                "task_id": task_id,
                "approved_head_sha": str(payload["approved_head_sha"]),
                "current_head_sha": str(payload["current_head_sha"]),
                "fencing_token": int(payload["fencing_token"]),
                "verifier_id": str(payload.get("verifier_id", "verifier")),
                "verified_at": ts,
                "seq": seq,
            }

        elif event_type == EVENT_MERGED:
            task_id = str(payload["task_id"])
            merged_sha = str(payload["current_head_sha"])
            token = int(payload["fencing_token"])
            merged_tasks[task_id] = {
                "task_id": task_id,
                "fencing_token": token,
                "worker_id": str(payload.get("worker_id", "")),
                "current_head_sha": merged_sha,
                "approved_head_sha": str(payload.get("approved_head_sha", merged_sha)),
                "verifier_id": str(payload.get("verifier_id", "verifier")),
                "owned_globs": list(payload.get("owned_globs") or []),
                "merged_at": ts,
                "seq": seq,
            }
            active_leases.pop(task_id, None)
            if task_id in tasks:
                tasks[task_id]["status"] = "MERGED"
                tasks[task_id]["active_worker_id"] = None
                tasks[task_id]["merged_at"] = ts
                tasks[task_id]["merged_head_sha"] = merged_sha

        elif event_type == EVENT_LEASE_EXPIRED_REQUEUED:
            task_id = str(payload["task_id"])
            prev_lease = active_leases.pop(task_id, None)
            expired_leases.append(
                {
                    "task_id": task_id,
                    "worker_id": str(
                        payload.get(
                            "worker_id", prev_lease["worker_id"] if prev_lease else ""
                        )
                    ),
                    "fencing_token": int(
                        payload.get(
                            "fencing_token",
                            prev_lease["fencing_token"] if prev_lease else 0,
                        )
                    ),
                    "expired_at": str(payload.get("expired_at", ts)),
                    "requeued_at": ts,
                    "seq": seq,
                }
            )
            verified_head_shas.pop(task_id, None)
            if task_id in tasks and tasks[task_id]["status"] != "MERGED":
                tasks[task_id]["status"] = "OPEN"
                tasks[task_id]["active_worker_id"] = None
                tasks[task_id]["current_fencing_token"] = None

    return {
        "schema_version": SCHEMA_VERSION,
        "event_count": len(events),
        "head_seq": head_seq,
        "head_hash": head_hash,
        "fencing_counter": fencing_counter,
        "tasks": tasks,
        "bids": bids,
        "active_leases": active_leases,
        "expired_leases": expired_leases,
        "verified_head_shas": verified_head_shas,
        "merged_tasks": merged_tasks,
    }


def replay_log(
    log_path: str | Path, *, verify_chain_integrity: bool = True
) -> dict[str, Any]:
    """Read and deterministically replay a JSONL event log file."""
    events = read_events(log_path, verify=verify_chain_integrity)
    return replay_events(events)


# ---------------------------------------------------------------------------
# Native `fractalpus-native board-ship` Dispatch Portal + Python Fallback
# ---------------------------------------------------------------------------


def discover_native_binary() -> str | None:
    """Locate ``fractalpus-native`` binary via ``FRACTALPUS_NATIVE_BIN`` or ``PATH``."""
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return str(candidate)
        resolved = shutil.which(env_bin)
        if resolved:
            return resolved
        return None
    return shutil.which("fractalpus-native")


def _looks_unsupported_subcommand(stderr: str, stdout: str) -> bool:
    combined = f"{stderr}\n{stdout}".lower()
    return any(marker in combined for marker in _UNSUPPORTED_MARKERS)


def _fallback_result(
    reason: str,
    subcommand: str,
    *,
    binary: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": False,
        "backend": "python_parity_fallback",
        "fallback_required": True,
        "reason": reason,
        "subcommand": subcommand,
    }
    if binary is not None:
        res["binary"] = binary
    res.update(extra)
    return res


def dispatch_native_board_ship(
    subcommand: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Invoke ``fractalpus-native board-ship <subcommand> <args...>`` expecting JSON output.

    Returns a structured dict with ``backend="native"`` on valid JSON exit 0, or
    ``ok=False, fallback_required=True`` with a reason code when absent, failing,
    timing out, returning invalid JSON, or reporting an unsupported subcommand.
    """
    binary = discover_native_binary()
    if not binary:
        return _fallback_result("NATIVE_BINARY_ABSENT", subcommand)

    cmd = [binary, "board-ship", subcommand, *[str(a) for a in args]]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return _fallback_result("NATIVE_TIMEOUT", subcommand, binary=binary)
    except OSError as exc:
        return _fallback_result(
            "NATIVE_OS_ERROR", subcommand, binary=binary, error=str(exc)
        )

    if proc.returncode != 0:
        reason = (
            "NATIVE_UNSUPPORTED_SUBCOMMAND"
            if _looks_unsupported_subcommand(proc.stderr or "", proc.stdout or "")
            else "NATIVE_NONZERO_EXIT"
        )
        return _fallback_result(
            reason,
            subcommand,
            binary=binary,
            returncode=proc.returncode,
            stderr=(proc.stderr or "").strip(),
        )

    raw_out = (proc.stdout or "").strip()
    if not raw_out:
        return _fallback_result("NATIVE_EMPTY_OUTPUT", subcommand, binary=binary)

    try:
        payload = json.loads(raw_out)
    except json.JSONDecodeError as exc:
        return _fallback_result(
            "NATIVE_INVALID_JSON", subcommand, binary=binary, error=str(exc)
        )

    if not isinstance(payload, dict):
        return _fallback_result("NATIVE_NON_OBJECT_JSON", subcommand, binary=binary)

    return {
        "ok": True,
        "backend": "native",
        "fallback_required": False,
        "binary": binary,
        "subcommand": subcommand,
        "payload": payload,
    }


def run_board_ship_portal(
    subcommand: str,
    args: list[str] | tuple[str, ...] = (),
    *,
    fallback_fn: Callable[[], dict[str, Any]] | None = None,
    timeout_seconds: float = 10.0,
) -> dict[str, Any]:
    """Dispatch to native ``board-ship`` portal and fall back cleanly to Python parity."""
    native_res = dispatch_native_board_ship(
        subcommand, args, timeout_seconds=timeout_seconds
    )
    if native_res["ok"]:
        return {
            "ok": True,
            "backend": "native",
            "subcommand": subcommand,
            "binary": native_res["binary"],
            "payload": native_res["payload"],
        }

    fallback_payload = fallback_fn() if fallback_fn is not None else {}
    return {
        "ok": True,
        "backend": "python_parity_fallback",
        "subcommand": subcommand,
        "fallback_reason": native_res.get("reason", "NATIVE_UNAVAILABLE"),
        "payload": fallback_payload,
    }


def check_glob_overlap_portal(
    glob_a: str,
    glob_b: str,
    *,
    timeout_seconds: float = 5.0,
) -> dict[str, Any]:
    """Check glob overlap via native ``board-ship glob-overlap`` portal with Python parity fallback."""
    try:
        norm_a = normalize_owned_glob(glob_a)
        norm_b = normalize_owned_glob(glob_b)
    except ValueError as exc:
        raise WorkMarketError(
            str(exc),
            reason_code="INVALID_OWNED_GLOB",
            detail={"glob_a": glob_a, "glob_b": glob_b},
        ) from exc

    native_res = dispatch_native_board_ship(
        "glob-overlap",
        ["--", norm_a, norm_b],
        timeout_seconds=timeout_seconds,
    )
    if native_res["ok"] and isinstance(native_res["payload"].get("overlaps"), bool):
        return {
            "ok": True,
            "backend": "native",
            "glob_a": norm_a,
            "glob_b": norm_b,
            "overlaps": bool(native_res["payload"]["overlaps"]),
            "binary": native_res["binary"],
        }

    overlaps = globs_may_overlap(norm_a, norm_b)
    return {
        "ok": True,
        "backend": "python_parity_fallback",
        "fallback_reason": (
            native_res.get("reason", "NATIVE_UNAVAILABLE")
            if not native_res["ok"]
            else "NATIVE_MISSING_OVERLAPS_FIELD"
        ),
        "glob_a": norm_a,
        "glob_b": norm_b,
        "overlaps": overlaps,
    }


# ---------------------------------------------------------------------------
# DecisionContractV1 / DecisionEffectV1 Telemetry (Fail-Open)
# ---------------------------------------------------------------------------


def emit_work_market_telemetry(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
    organ_id: str = ORGAN_ID,
) -> dict[str, Any]:
    """Build DecisionContractV1/DecisionEffectV1 and emit fail-open via octopus_ledger."""
    contract: dict[str, Any] = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect: dict[str, Any] = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    receipt: dict[str, Any] | None = None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        receipt = record_organ_activation(
            organ_id,
            phase=f"work_market:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        receipt = None
    return {
        "decision_contract": contract,
        "decision_effect": effect,
        "receipt": receipt,
    }
