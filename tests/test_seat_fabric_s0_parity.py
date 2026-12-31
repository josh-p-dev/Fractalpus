"""Behavioral contention, fairness, and native-vs-Python parity tests for seat_fabric_s0."""

from __future__ import annotations

import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_NATIVE_CANDIDATES = (
    _REPO_ROOT / "fractalpus-native" / "seat_fabric_s0" / "build" / "debug" / "seat_fabric_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "seat_fabric_s0" / "build" / "release" / "seat_fabric_s0.exe",
    _REPO_ROOT / "fractalpus-native" / "seat_fabric_s0" / "build" / "debug" / "seat_fabric_s0",
    _REPO_ROOT / "fractalpus-native" / "seat_fabric_s0" / "build" / "release" / "seat_fabric_s0",
)

_RESOURCE_FIELDS: tuple[tuple[str, str], ...] = (
    ("seat_id", "seat"),
    ("hwnd", "hwnd"),
    ("profile_dir", "profile"),
    ("desktop_id", "desktop"),
    ("input_channel", "input_channel"),
    ("clipboard_slot", "clipboard_slot"),
)


def _find_native_binary() -> Path | None:
    for candidate in _NATIVE_CANDIDATES:
        if candidate.is_file():
            return candidate
    return None


def _run_native_op(binary: Path, payload: dict[str, Any] | str) -> dict[str, Any]:
    raw = payload if isinstance(payload, str) else json.dumps(payload, separators=(",", ":"))
    proc = subprocess.run(
        [str(binary)],
        input=raw,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r} stdout={proc.stdout!r}"
    return json.loads(proc.stdout)


@dataclass
class _PyArbiter:
    """Pure-Python reference mirror of fractalpus-native/seat_fabric_s0/src/arbiter.blood."""

    leases: list[dict[str, Any]] = field(default_factory=list)
    next_generation: int = 1
    total_granted: int = 0
    total_conflicts: int = 0
    total_renewed: int = 0
    total_released: int = 0
    total_expired: int = 0

    def _purge_expired(self, now_ms: int) -> list[str]:
        kept: list[dict[str, Any]] = []
        expired: list[str] = []
        for lease in self.leases:
            if lease["expires_at_ms"] <= now_ms:
                expired.append(lease["lease_token"])
                self.total_expired += 1
            else:
                kept.append(lease)
        self.leases = kept
        return expired

    def _find_conflict(self, req: dict[str, Any]) -> dict[str, Any] | None:
        for lease in self.leases:
            for field_name, kind in _RESOURCE_FIELDS:
                val = req.get(field_name) or ""
                if val and lease.get(field_name, "") == val:
                    return {
                        "kind": kind,
                        "resource_id": val,
                        "holder_agent_id": lease["agent_id"],
                        "expires_at_ms": lease["expires_at_ms"],
                        "generation": lease["generation"],
                    }
        return None

    def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
        op = req.get("op")
        if op == "ping":
            return {"ok": True, "status": "PONG", "backend": "blood_s0"}

        if op == "acquire_lease":
            resources = {field_name: (req.get(field_name) or "") for field_name, _ in _RESOURCE_FIELDS}
            if not any(resources.values()):
                return {
                    "ok": False,
                    "status": "ERROR",
                    "backend": "blood_s0",
                    "error": "at least one resource identifier must be non-empty",
                    "error_code": "EMPTY_RESOURCES",
                }
            now_ms = int(req["now_ms"])
            self._purge_expired(now_ms)
            conflict = self._find_conflict(resources)
            if conflict is not None:
                self.total_conflicts += 1
                return {
                    "ok": False,
                    "status": "LEASE_CONFLICT",
                    "conflict_resource_kind": conflict["kind"],
                    "conflict_resource_id": conflict["resource_id"],
                    "holder_agent_id": conflict["holder_agent_id"],
                    "expires_at_ms": conflict["expires_at_ms"],
                    "generation": conflict["generation"],
                }
            gen = self.next_generation
            self.next_generation += 1
            ttl = max(0, int(req["ttl_ms"]))
            lease = {
                "lease_token": f"sf-{gen}-{now_ms}",
                "generation": gen,
                **resources,
                "agent_id": req["agent_id"],
                "acquired_at_ms": now_ms,
                "expires_at_ms": now_ms + ttl,
            }
            self.leases.append(lease)
            self.total_granted += 1
            return {"ok": True, "status": "GRANTED", "lease": lease}

        if op == "order_events":
            cutoff = req.get("cutoff_us")
            kept: list[dict[str, Any]] = []
            pruned = 0
            for ev in req["events"]:
                if cutoff is not None and ev["timestamp_us"] < cutoff:
                    pruned += 1
                else:
                    kept.append(ev)
            kept.sort(key=lambda e: (e["timestamp_us"], e["seq"], e["seat_id"], e["event_id"]))
            return {
                "ok": True,
                "status": "OK",
                "backend": "blood_s0",
                "ordered_events": kept,
                "pruned_count": pruned,
            }

        return {
            "ok": False,
            "status": "ERROR",
            "backend": "blood_s0",
            "error": f"unknown op: {op}",
            "error_code": "UNKNOWN_OP",
        }


def test_contention_arbitration_and_precedence_python() -> None:
    arb = _PyArbiter()
    g1 = arb.dispatch(
        {
            "op": "acquire_lease",
            "agent_id": "agent-1",
            "seat_id": "s-1",
            "hwnd": "0xA",
            "profile_dir": "/p1",
            "desktop_id": "d-1",
            "input_channel": "ic-1",
            "clipboard_slot": "cb-1",
            "ttl_ms": 1000,
            "now_ms": 100,
        }
    )
    assert g1["ok"] is True
    assert g1["lease"]["generation"] == 1

    # Precedence: seat beats hwnd and clipboard_slot
    c = arb.dispatch(
        {
            "op": "acquire_lease",
            "agent_id": "agent-2",
            "seat_id": "s-1",
            "hwnd": "0xA",
            "clipboard_slot": "cb-1",
            "ttl_ms": 1000,
            "now_ms": 150,
        }
    )
    assert c["ok"] is False
    assert c["status"] == "LEASE_CONFLICT"
    assert c["conflict_resource_kind"] == "seat"
    assert arb.next_generation == 2
    assert arb.total_conflicts == 1


def test_order_events_tie_breaking_python() -> None:
    arb = _PyArbiter()
    events = [
        {"event_id": "b", "timestamp_us": 100, "seq": 1, "seat_id": "s1", "kind": "k", "payload_hash": "h"},
        {"event_id": "a", "timestamp_us": 100, "seq": 1, "seat_id": "s2", "kind": "k", "payload_hash": "h"},
        {"event_id": "a", "timestamp_us": 100, "seq": 1, "seat_id": "s1", "kind": "k", "payload_hash": "h"},
        {"event_id": "old", "timestamp_us": 50, "seq": 0, "seat_id": "s0", "kind": "k", "payload_hash": "h"},
    ]
    resp = arb.dispatch({"op": "order_events", "events": events, "cutoff_us": 100})
    assert resp["ok"] is True
    assert resp["pruned_count"] == 1
    assert [(e["seat_id"], e["event_id"]) for e in resp["ordered_events"]] == [
        ("s1", "a"),
        ("s1", "b"),
        ("s2", "a"),
    ]


def test_native_python_parity_and_latency() -> None:
    binary = _find_native_binary()
    if binary is None:
        pytest.skip("seat_fabric_s0 native binary not built in this environment")

    arb = _PyArbiter()
    events = [
        {"event_id": "e2", "timestamp_us": 200, "seq": 1, "seat_id": "s2", "kind": "k", "payload_hash": "h"},
        {"event_id": "e1", "timestamp_us": 100, "seq": 2, "seat_id": "s1", "kind": "k", "payload_hash": "h"},
        {"event_id": "e0", "timestamp_us": 50, "seq": 1, "seat_id": "s1", "kind": "k", "payload_hash": "h"},
    ]
    order_req = {"op": "order_events", "events": events, "cutoff_us": 100}
    t0 = time.perf_counter()
    native_order = _run_native_op(binary, order_req)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert native_order == arb.dispatch(order_req)
    assert elapsed_ms < 5000.0

    # Fail-closed empty resources
    empty_req = {"op": "acquire_lease", "agent_id": "a1", "ttl_ms": 1000, "now_ms": 100}
    assert _run_native_op(binary, empty_req) == arb.dispatch(empty_req)

    # Fail-closed unknown op
    unk_req = {"op": "no_such_op"}
    assert _run_native_op(binary, unk_req) == arb.dispatch(unk_req)
