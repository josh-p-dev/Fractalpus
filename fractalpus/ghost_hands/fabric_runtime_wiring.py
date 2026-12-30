# cli-only-intentional: reason=Multi-seat Ghost Hands fabric runtime entrypoint invoked by fleet launcher and CLI facade expiry=2027-06-30
"""Ghost Hands Multi-Seat Perception Fabric Runtime Wiring.

Composes the three core Ghost Hands perception & leasing primitives into a
single thread-safe runtime with dynamic OS-headroom concurrency derivation,
per-bridge backend provenance, and optional crash-safe JSONL receipts:

- ``fractalpus.ghost_hands.seat_lease_bridge`` (disjoint seat/hwnd/profile leasing)
- ``fractalpus.ghost_hands.world_merkle_bridge`` (canonical FNV-1a Merkle root & proofs)
- ``fractalpus.ghost_hands.blood_ring_shm_bridge`` (optional native dirty-tile ring)
  with deterministic in-process ``DirtyTileRingFallback`` when unavailable.

Canon Law 1: strictly read-only perception & disjoint leasing fabric; zero GUI
shortcut hollowing. Zero invented concurrency caps.
"""

from __future__ import annotations

import collections
import ctypes
import importlib
import json
import math
import os
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, Self

from fractalpus.ghost_hands.seat_lease_bridge import (
    BACKEND_BLOOD_S0,
    BACKEND_PYTHON_FALLBACK,
    DEFAULT_TTL_MS,
    SeatLeaseBrokerClient,
    discover_seat_lease_broker_binary,
)
from fractalpus.ghost_hands.world_merkle_bridge import (
    compute_merkle_root,
    fnv1a_64_hex,
    query_seat_state,
    upsert_seat_delta,
    verify_merkle_proof,
)
from fractalpus.ghost_hands.world_merkle_bridge import (
    discover_native_binary as discover_merkle_binary,
)

__all__ = [
    "DirtyTileRingAdapter",
    "DirtyTileRingFallback",
    "GhostHandsFabricRuntime",
    "benchmark_fabric_wiring",
    "derive_dynamic_seat_concurrency",
    "fabric_status",
    "run_fabric_cycle",
    "verify_fabric_wiring",
]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _elapsed_ms(start_ns: int) -> float:
    return round((time.perf_counter_ns() - start_ns) / 1_000_000.0, 4)


def _probe_available_ram_mb() -> float:
    """Best-effort live available system RAM in MiB using pure stdlib."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return float(status.ullAvailPhys) / (1024.0 * 1024.0)
        except (OSError, AttributeError, ValueError):
            pass

    proc_meminfo = Path("/proc/meminfo")
    if proc_meminfo.is_file():
        try:
            for line in proc_meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return float(parts[1]) / 1024.0
        except OSError:
            pass

    if hasattr(os, "sysconf"):
        try:
            pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            if pages > 0 and page_size > 0:
                return float(pages * page_size) / (1024.0 * 1024.0)
        except (ValueError, OSError):
            pass

    try:
        psutil = importlib.import_module("psutil")
        avail = getattr(psutil.virtual_memory(), "available", 0)
        if avail > 0:
            return float(avail) / (1024.0 * 1024.0)
    except (ImportError, OSError, AttributeError):
        pass

    return 1024.0


def derive_dynamic_seat_concurrency(
    *,
    per_seat_ram_mb: float = 256.0,
    target_utilization: float = 0.75,
) -> dict[str, Any]:
    """Derive recommended parallel seat concurrency purely from live OS headroom.

    Never applies an artificial static cap; bounds come only from observed CPU
    core count and currently available system RAM.
    """
    safe_per_seat_ram = max(1.0, float(per_seat_ram_mb))
    safe_util = max(0.05, min(1.0, float(target_utilization)))
    cpu_cores = max(1, int(os.cpu_count() or 1))
    available_ram_mb = max(0.0, _probe_available_ram_mb())

    cpu_budget_seats = max(1, math.floor(cpu_cores * safe_util) or 1)
    ram_budget_seats = max(1, math.floor((available_ram_mb * safe_util) / safe_per_seat_ram) or 1)
    recommended_seats = max(1, min(cpu_budget_seats, ram_budget_seats))

    return {
        "recommended_seats": recommended_seats,
        "cpu_cores": cpu_cores,
        "available_ram_mb": round(available_ram_mb, 2),
        "ram_budget_seats": ram_budget_seats,
        "cpu_budget_seats": cpu_budget_seats,
        "derivation": "os_headroom",
        "invented_cap": False,
    }


def _normalize_tiles_payload(tiles: Any) -> list[dict[str, str]]:
    items: list[dict[str, str]] = []
    if isinstance(tiles, Mapping):
        for tile_id, tile_hash in tiles.items():
            items.append({"tile_id": str(tile_id), "hash": str(tile_hash)})
    elif isinstance(tiles, Sequence) and not isinstance(tiles, (str, bytes)):
        for tile in tiles:
            if isinstance(tile, Mapping):
                items.append(
                    {
                        "tile_id": str(tile.get("tile_id", "")),
                        "hash": str(tile.get("hash", "")),
                    }
                )
    items.sort(key=lambda t: t["tile_id"])
    return items


class DirtyTileRingFallback:
    """Deterministic, thread-safe in-process dirty-tile ring buffer."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._frames: collections.deque[dict[str, Any]] = collections.deque()
        self._seq: int = 0
        self._hits: int = 0
        self._misses: int = 0
        self._total_pushed: int = 0
        self._total_consumed: int = 0

    def push(
        self,
        seat_id: str,
        tiles: Any,
        *,
        uia_hash: str = "",
        vision_hash: str = "",
        timestamp_ms: int | None = None,
    ) -> dict[str, Any]:
        norm_tiles = _normalize_tiles_payload(tiles)
        ts = _now_ms() if timestamp_ms is None else int(timestamp_ms)
        with self._lock:
            self._seq += 1
            seq = self._seq
            digest_payload = json.dumps(
                {
                    "seq": seq,
                    "seat_id": str(seat_id),
                    "tiles": norm_tiles,
                    "uia_hash": str(uia_hash),
                    "vision_hash": str(vision_hash),
                    "timestamp_ms": ts,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            digest = fnv1a_64_hex(digest_payload)
            frame = {
                "seq": seq,
                "seat_id": str(seat_id),
                "tiles": norm_tiles,
                "uia_hash": str(uia_hash),
                "vision_hash": str(vision_hash),
                "timestamp_ms": ts,
                "digest": digest,
            }
            self._frames.append(frame)
            self._total_pushed += 1
            return {
                "ok": True,
                "seq": seq,
                "seat_id": str(seat_id),
                "digest": digest,
                "tile_count": len(norm_tiles),
                "depth": len(self._frames),
                "backend": BACKEND_PYTHON_FALLBACK,
            }

    def consume(
        self,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            matched: list[dict[str, Any]] = []
            remaining: collections.deque[dict[str, Any]] = collections.deque()
            for frame in self._frames:
                if (
                    (seat_id is None or frame["seat_id"] == seat_id)
                    and (limit is None or len(matched) < limit)
                ):
                    matched.append(frame)
                else:
                    remaining.append(frame)
            self._frames = remaining
            if matched:
                self._hits += 1
                self._total_consumed += len(matched)
            else:
                self._misses += 1
            return {
                "ok": True,
                "hit": bool(matched),
                "count": len(matched),
                "frames": matched,
                "depth": len(self._frames),
                "backend": BACKEND_PYTHON_FALLBACK,
            }

    def peek(
        self,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            matched: list[dict[str, Any]] = []
            for frame in self._frames:
                if seat_id is None or frame["seat_id"] == seat_id:
                    matched.append(dict(frame))
                    if limit is not None and len(matched) >= limit:
                        break
            return {
                "ok": True,
                "hit": bool(matched),
                "count": len(matched),
                "frames": matched,
                "depth": len(self._frames),
                "backend": BACKEND_PYTHON_FALLBACK,
            }

    def reset(self) -> None:
        with self._lock:
            self._frames.clear()
            self._seq = 0
            self._hits = 0
            self._misses = 0
            self._total_pushed = 0
            self._total_consumed = 0

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "hits": self._hits,
                "misses": self._misses,
                "depth": len(self._frames),
                "total_pushed": self._total_pushed,
                "total_consumed": self._total_consumed,
                "backend": BACKEND_PYTHON_FALLBACK,
            }


class DirtyTileRingAdapter:
    """Adapter that probes ``fractalpus.ghost_hands.blood_ring_shm_bridge``.

    Uses the native shared-memory ring bridge when importable and
    ``force_fallback=False``; otherwise delegates to ``DirtyTileRingFallback``.
    """

    def __init__(self, *, force_fallback: bool = False) -> None:
        self._force_fallback = bool(force_fallback)
        self._bridge_module: Any | None = None
        self._fallback = DirtyTileRingFallback()
        self.backend = BACKEND_PYTHON_FALLBACK

        if not self._force_fallback:
            try:
                mod = importlib.import_module("fractalpus.ghost_hands.blood_ring_shm_bridge")
                if all(hasattr(mod, attr) for attr in ("push", "consume", "status")):
                    self._bridge_module = mod
                    mod_status = mod.status()
                    if isinstance(mod_status, Mapping) and mod_status.get("backend") == BACKEND_BLOOD_S0:
                        self.backend = BACKEND_BLOOD_S0
                    else:
                        self.backend = BACKEND_PYTHON_FALLBACK
            except ImportError:
                self._bridge_module = None
                self.backend = BACKEND_PYTHON_FALLBACK

    def push(
        self,
        seat_id: str,
        tiles: Any,
        *,
        uia_hash: str = "",
        vision_hash: str = "",
        timestamp_ms: int | None = None,
    ) -> dict[str, Any]:
        if self._bridge_module is not None:
            res = self._bridge_module.push(
                seat_id=seat_id,
                tiles=tiles,
                uia_hash=uia_hash,
                vision_hash=vision_hash,
                timestamp_ms=timestamp_ms,
            )
            if isinstance(res, Mapping):
                out = dict(res)
                out.setdefault("backend", self.backend)
                return out
        return self._fallback.push(
            seat_id,
            tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
            timestamp_ms=timestamp_ms,
        )

    def consume(
        self,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if self._bridge_module is not None:
            res = self._bridge_module.consume(seat_id=seat_id, limit=limit)
            if isinstance(res, Mapping):
                out = dict(res)
                out.setdefault("backend", self.backend)
                return out
        return self._fallback.consume(seat_id=seat_id, limit=limit)

    def peek(
        self,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        if self._bridge_module is not None and hasattr(self._bridge_module, "peek"):
            res = self._bridge_module.peek(seat_id=seat_id, limit=limit)
            if isinstance(res, Mapping):
                out = dict(res)
                out.setdefault("backend", self.backend)
                return out
        return self._fallback.peek(seat_id=seat_id, limit=limit)

    def reset(self) -> None:
        if self._bridge_module is not None and hasattr(self._bridge_module, "reset"):
            self._bridge_module.reset()
        self._fallback.reset()

    def stats(self) -> dict[str, Any]:
        if self._bridge_module is not None:
            res = self._bridge_module.status()
            if isinstance(res, Mapping):
                out = dict(res)
                out.setdefault("backend", self.backend)
                return out
        return self._fallback.stats()


class GhostHandsFabricRuntime:
    """Unified thread-safe runtime composing seat leases, dirty-tile ring, and Merkle index."""

    def __init__(
        self,
        *,
        binary_path: Path | None = None,
        force_fallback: bool = False,
        repo_root: Path | None = None,
        receipt_path: Path | str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._force_fallback = bool(force_fallback)
        self._repo_root = repo_root
        self._receipt_path = Path(receipt_path) if receipt_path is not None else None

        self._lease_client = SeatLeaseBrokerClient(
            binary_path=binary_path,
            force_fallback=self._force_fallback,
            repo_root=repo_root,
        )
        self._ring = DirtyTileRingAdapter(force_fallback=self._force_fallback)

        self._seats: dict[str, dict[str, Any]] = {}
        self._delta_version: int = 0
        self._delta_log: list[dict[str, Any]] = []
        self._delta_subscribers: dict[str, Callable[[dict[str, Any]], None]] = {}
        self._seat_faults: dict[str, dict[str, Any]] = {}
        self._total_faults: int = 0
        self._total_cycles: int = 0
        self._total_hits: int = 0
        self._total_misses: int = 0
        self._merkle_backend: str = (
            BACKEND_PYTHON_FALLBACK
            if self._force_fallback or discover_merkle_binary() is None
            else BACKEND_BLOOD_S0
        )
        self._bridges: dict[str, str] = {
            "seat_lease": (
                BACKEND_PYTHON_FALLBACK
                if self._force_fallback
                else (
                    BACKEND_BLOOD_S0
                    if (binary_path is not None or discover_seat_lease_broker_binary(repo_root) is not None)
                    else BACKEND_PYTHON_FALLBACK
                )
            ),
            "world_merkle": self._merkle_backend,
            "world_ring_shm": self._ring.backend,
        }

    def close(self) -> None:
        with self._lock:
            self._lease_client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _prefer_native_merkle(self) -> bool:
        return not self._force_fallback

    def _write_receipt(self, receipt: Mapping[str, Any]) -> bool:
        if self._receipt_path is None:
            return False
        self._receipt_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(receipt, sort_keys=True, separators=(",", ":")) + "\n"
        with open(self._receipt_path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        return True

    def _current_merkle_root_locked(self) -> str:
        res = compute_merkle_root(
            list(self._seats.values()),
            prefer_native=self._prefer_native_merkle(),
        )
        backend = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
        self._merkle_backend = backend
        self._bridges["world_merkle"] = backend
        return str(res.get("root_hash", ""))

    def acquire_seat(
        self,
        agent_id: str,
        seat_id: str = "",
        hwnd: str = "",
        profile_dir: str = "",
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        res = self._lease_client.acquire_lease(
            agent_id=agent_id,
            seat_id=seat_id,
            hwnd=hwnd,
            profile_dir=profile_dir,
            ttl_ms=ttl_ms,
            now_ms=now_ms,
        )
        with self._lock:
            self._bridges["seat_lease"] = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
        return res

    def renew_seat(
        self,
        lease_token: str,
        agent_id: str,
        ttl_ms: int = DEFAULT_TTL_MS,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        res = self._lease_client.renew_lease(
            lease_token=lease_token,
            agent_id=agent_id,
            ttl_ms=ttl_ms,
            now_ms=now_ms,
        )
        with self._lock:
            self._bridges["seat_lease"] = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
        return res

    def release_seat(self, lease_token: str, agent_id: str) -> dict[str, Any]:
        res = self._lease_client.release_lease(
            lease_token=lease_token,
            agent_id=agent_id,
        )
        with self._lock:
            self._bridges["seat_lease"] = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
        return res

    def push_dirty_tiles(
        self,
        seat_id: str,
        tiles: Any,
        *,
        uia_hash: str = "",
        vision_hash: str = "",
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        _ = lease_token
        res = self._ring.push(
            seat_id,
            tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
        )
        with self._lock:
            self._bridges["world_ring_shm"] = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
        return res

    def consume_dirty_tiles(
        self,
        seat_id: str | None = None,
        *,
        limit: int | None = None,
    ) -> dict[str, Any]:
        res = self._ring.consume(seat_id=seat_id, limit=limit)
        with self._lock:
            self._bridges["world_ring_shm"] = str(res.get("backend", BACKEND_PYTHON_FALLBACK))
            if res.get("hit"):
                self._total_hits += 1
            else:
                self._total_misses += 1
        return res

    def commit_merkle_delta(
        self,
        seat_id: str,
        tiles: Any,
        *,
        uia_hash: str = "",
        vision_hash: str = "",
    ) -> dict[str, Any]:
        start_ns = time.perf_counter_ns()
        norm_tiles = _normalize_tiles_payload(tiles)
        with self._lock:
            current_seats = list(self._seats.values())
            delta = {
                "seat_id": str(seat_id),
                "uia_hash": str(uia_hash),
                "vision_hash": str(vision_hash),
                "tiles": norm_tiles,
            }
            upsert_res = upsert_seat_delta(
                current_seats,
                delta,
                prefer_native=self._prefer_native_merkle(),
            )
            backend = str(upsert_res.get("backend", BACKEND_PYTHON_FALLBACK))
            self._merkle_backend = backend
            self._bridges["world_merkle"] = backend

            updated_seats = upsert_res.get("seats")
            if isinstance(updated_seats, Sequence):
                self._seats = {
                    str(s["seat_id"]): dict(s)
                    for s in updated_seats
                    if isinstance(s, Mapping) and "seat_id" in s
                }
            else:
                self._seats[str(seat_id)] = {
                    "seat_id": str(seat_id),
                    "uia_hash": str(uia_hash),
                    "vision_hash": str(vision_hash),
                    "tiles": norm_tiles,
                }

            all_seats = list(self._seats.values())
            query_res = query_seat_state(
                all_seats,
                str(seat_id),
                prefer_native=self._prefer_native_merkle(),
            )
            seat_hash = str(query_res.get("seat_hash", upsert_res.get("seat_hash", "")))
            root_hash = str(upsert_res.get("root_hash", query_res.get("root_hash", "")))
            proof = query_res.get("proof", [])
            proof_verified = bool(
                query_res.get("found")
                and isinstance(proof, Sequence)
                and verify_merkle_proof(seat_hash, proof, root_hash)
            )
            return {
                "ok": bool(upsert_res.get("ok", False)) and proof_verified,
                "seat_id": str(seat_id),
                "seat_hash": seat_hash,
                "root_hash": root_hash,
                "previous_root_hash": str(upsert_res.get("previous_root_hash", "")),
                "root_changed": bool(upsert_res.get("root_changed", False)),
                "proof_verified": proof_verified,
                "dirty_tiles": int(upsert_res.get("dirty_tiles", len(norm_tiles))),
                "seat_count": len(self._seats),
                "backend": backend,
                "elapsed_ms": _elapsed_ms(start_ns),
            }

    def publish_world_delta(
        self,
        seat_id: str,
        tiles: Any = (),
        *,
        agent_id: str = "",
        uia_hash: str = "",
        vision_hash: str = "",
        semantic_state: Mapping[str, Any] | None = None,
        lease_token: str | None = None,
    ) -> dict[str, Any]:
        norm_tiles = _normalize_tiles_payload(tiles)
        self.push_dirty_tiles(
            seat_id,
            tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
            lease_token=lease_token,
        )
        merkle_res = self.commit_merkle_delta(
            seat_id,
            tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
        )
        with self._lock:
            self._delta_version += 1
            delta: dict[str, Any] = {
                "version": self._delta_version,
                "seat_id": str(seat_id),
                "agent_id": str(agent_id),
                "tiles": norm_tiles,
                "uia_hash": str(uia_hash),
                "vision_hash": str(vision_hash),
                "semantic_state": dict(semantic_state) if semantic_state is not None else {},
                "merkle_root": merkle_res["root_hash"],
                "seat_hash": merkle_res["seat_hash"],
                "proof_verified": merkle_res["proof_verified"],
                "timestamp_ms": _now_ms(),
                "backend": merkle_res["backend"],
            }
            self._delta_log.append(delta)
            subscribers = list(self._delta_subscribers.values())

        for callback in subscribers:
            try:
                callback(dict(delta))
            except Exception:  # noqa: BLE001, S110
                pass

        return {"ok": bool(merkle_res.get("ok")), **delta}

    def subscribe_world_deltas(
        self,
        subscriber_id: str,
        callback: Callable[[dict[str, Any]], None],
    ) -> str:
        sid = str(subscriber_id)
        with self._lock:
            self._delta_subscribers[sid] = callback
        return sid

    def unsubscribe_world_deltas(self, subscriber_id: str) -> bool:
        with self._lock:
            return self._delta_subscribers.pop(str(subscriber_id), None) is not None

    def query_world_deltas(
        self,
        *,
        since_version: int = 0,
        exclude_seat_id: str | None = None,
        seat_id: str | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        exclude_sid = str(exclude_seat_id) if exclude_seat_id is not None else None
        target_sid = str(seat_id) if seat_id is not None else None
        with self._lock:
            matched: list[dict[str, Any]] = []
            for entry in self._delta_log:
                if entry["version"] <= since_version:
                    continue
                if exclude_sid is not None and entry["seat_id"] == exclude_sid:
                    continue
                if target_sid is not None and entry["seat_id"] != target_sid:
                    continue
                matched.append(dict(entry))
            if limit is not None:
                matched = matched[: max(0, int(limit))]
            return {
                "ok": True,
                "current_version": self._delta_version,
                "merkle_root": self._current_merkle_root_locked(),
                "count": len(matched),
                "deltas": matched,
            }

    def world_snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "ok": True,
                "version": self._delta_version,
                "merkle_root": self._current_merkle_root_locked(),
                "seat_count": len(self._seats),
                "seats": {k: dict(v) for k, v in self._seats.items()},
            }

    def reclaim_agent_leases(self, agent_id: str) -> dict[str, Any]:
        aid = str(agent_id)
        leases_res = self._lease_client.list_leases()
        released: list[str] = []
        for lease in leases_res.get("leases", []):
            if not isinstance(lease, Mapping):
                continue
            if str(lease.get("agent_id", "")) != aid:
                continue
            lease_token = str(lease.get("lease_token", ""))
            if not lease_token:
                continue
            rel_res = self.release_seat(lease_token, aid)
            if rel_res.get("ok"):
                released.append(lease_token)
        return {
            "ok": True,
            "agent_id": aid,
            "released_count": len(released),
            "released_tokens": released,
        }

    def record_seat_fault(
        self,
        seat_id: str,
        agent_id: str,
        error: str,
        *,
        reclaim_leases: bool = True,
    ) -> dict[str, Any]:
        sid = str(seat_id)
        aid = str(agent_id)
        reclaimed = self.reclaim_agent_leases(aid) if reclaim_leases else None
        with self._lock:
            self._total_faults += 1
            prev = self._seat_faults.get(sid)
            fault_count = (int(prev["fault_count"]) + 1) if prev is not None else 1
            entry: dict[str, Any] = {
                "fault_count": fault_count,
                "last_agent_id": aid,
                "last_error": str(error),
                "last_fault_ms": _now_ms(),
            }
            self._seat_faults[sid] = entry
        return {
            "ok": True,
            "seat_id": sid,
            "agent_id": aid,
            "fault_count": entry["fault_count"],
            "reclaimed": reclaimed,
        }

    def seat_fault_summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "total_faults": self._total_faults,
                "seats": {k: dict(v) for k, v in self._seat_faults.items()},
            }

    def run_perception_cycle(
        self,
        agent_id: str,
        seat_id: str,
        tiles: Any,
        *,
        hwnd: str = "",
        profile_dir: str = "",
        uia_hash: str = "",
        vision_hash: str = "",
        ttl_ms: int = DEFAULT_TTL_MS,
        renew: bool = True,
        release: bool = True,
        now_ms: int | None = None,
    ) -> dict[str, Any]:
        start_ns = time.perf_counter_ns()
        headroom = derive_dynamic_seat_concurrency()

        lease_res = self.acquire_seat(
            agent_id=agent_id,
            seat_id=seat_id,
            hwnd=hwnd,
            profile_dir=profile_dir,
            ttl_ms=ttl_ms,
            now_ms=now_ms,
        )
        if not lease_res.get("ok") or lease_res.get("status") == "LEASE_CONFLICT":
            with self._lock:
                self._total_cycles += 1
                merkle_root = self._current_merkle_root_locked()
                bridges = dict(self._bridges)
            receipt = {
                "ok": False,
                "status": "LEASE_CONFLICT",
                "lease_status": str(lease_res.get("status", "LEASE_CONFLICT")),
                "lease": lease_res,
                "elapsed_ms": _elapsed_ms(start_ns),
                "bridges": bridges,
                "ring_hit": False,
                "merkle_root": merkle_root,
                "proof_verified": False,
                "headroom": headroom,
                "receipt_written": False,
            }
            receipt["receipt_written"] = self._write_receipt(receipt)
            return receipt

        lease_info = lease_res.get("lease") or {}
        lease_token = str(lease_info.get("lease_token", ""))

        self.push_dirty_tiles(
            seat_id=seat_id,
            tiles=tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
            lease_token=lease_token,
        )
        consumed = self.consume_dirty_tiles(seat_id=seat_id, limit=1)
        ring_hit = bool(consumed.get("hit"))

        merkle_res = self.commit_merkle_delta(
            seat_id=seat_id,
            tiles=tiles,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
        )

        final_lease_status = str(lease_res.get("status", "GRANTED"))
        if renew and lease_token:
            renew_res = self.renew_seat(
                lease_token=lease_token,
                agent_id=agent_id,
                ttl_ms=ttl_ms,
                now_ms=now_ms,
            )
            final_lease_status = str(renew_res.get("status", final_lease_status))
        if release and lease_token:
            rel_res = self.release_seat(lease_token=lease_token, agent_id=agent_id)
            final_lease_status = str(rel_res.get("status", final_lease_status))

        with self._lock:
            self._total_cycles += 1
            bridges = dict(self._bridges)

        ok = bool(ring_hit and merkle_res.get("ok") and merkle_res.get("proof_verified"))
        receipt = {
            "ok": ok,
            "status": "OK" if ok else "ERROR",
            "elapsed_ms": _elapsed_ms(start_ns),
            "bridges": bridges,
            "ring_hit": ring_hit,
            "merkle_root": str(merkle_res.get("root_hash", "")),
            "proof_verified": bool(merkle_res.get("proof_verified", False)),
            "lease_status": final_lease_status,
            "lease": lease_info,
            "headroom": headroom,
            "receipt_written": False,
        }
        receipt["receipt_written"] = self._write_receipt(receipt)
        return receipt

    def status(self) -> dict[str, Any]:
        leases_res = self._lease_client.list_leases()
        with self._lock:
            self._bridges["seat_lease"] = str(leases_res.get("backend", self._bridges["seat_lease"]))
            merkle_root = self._current_merkle_root_locked()
            lease_bin = discover_seat_lease_broker_binary(self._repo_root)
            merkle_bin = discover_merkle_binary()
            return {
                "ok": True,
                "active_leases": leases_res.get("leases", []),
                "active_lease_count": int(leases_res.get("active_count", len(leases_res.get("leases", [])))),
                "merkle_root": merkle_root,
                "seat_count": len(self._seats),
                "ring": self._ring.stats(),
                "bridges": dict(self._bridges),
                "discovered_binaries": {
                    "seat_lease": str(lease_bin) if lease_bin is not None else None,
                    "world_merkle": str(merkle_bin) if merkle_bin is not None else None,
                },
                "headroom": derive_dynamic_seat_concurrency(),
                "total_cycles": self._total_cycles,
                "total_hits": self._total_hits,
                "total_misses": self._total_misses,
                "world_version": self._delta_version,
                "total_faults": self._total_faults,
                "receipt_path": str(self._receipt_path) if self._receipt_path is not None else None,
            }

    def verify_fabric(self) -> dict[str, Any]:
        """Run self-contained end-to-end verification across all three fabric layers."""
        steps: list[dict[str, Any]] = []

        acq = self.acquire_seat(
            agent_id="verify-agent-a",
            seat_id="verify-seat-1",
            hwnd="0xVERIFY1",
            profile_dir="verify-profile-1",
        )
        token_a = str((acq.get("lease") or {}).get("lease_token", ""))
        steps.append({"step": "acquire", "ok": bool(acq.get("ok") and token_a), "status": acq.get("status")})

        dup_seat = self.acquire_seat(
            agent_id="verify-agent-b",
            seat_id="verify-seat-1",
            hwnd="0xVERIFY2",
            profile_dir="verify-profile-2",
        )
        steps.append({
            "step": "conflict_seat",
            "ok": bool(not dup_seat.get("ok") and dup_seat.get("status") == "LEASE_CONFLICT"),
            "status": dup_seat.get("status"),
        })

        dup_hwnd = self.acquire_seat(
            agent_id="verify-agent-b",
            seat_id="verify-seat-2",
            hwnd="0xVERIFY1",
            profile_dir="verify-profile-2",
        )
        steps.append({
            "step": "conflict_hwnd",
            "ok": bool(not dup_hwnd.get("ok") and dup_hwnd.get("status") == "LEASE_CONFLICT"),
            "status": dup_hwnd.get("status"),
        })

        dup_prof = self.acquire_seat(
            agent_id="verify-agent-b",
            seat_id="verify-seat-2",
            hwnd="0xVERIFY2",
            profile_dir="verify-profile-1",
        )
        steps.append({
            "step": "conflict_profile_dir",
            "ok": bool(not dup_prof.get("ok") and dup_prof.get("status") == "LEASE_CONFLICT"),
            "status": dup_prof.get("status"),
        })

        tiles = [{"tile_id": "t0", "hash": "aa11"}, {"tile_id": "t1", "hash": "bb22"}]
        push_res = self.push_dirty_tiles("verify-seat-1", tiles, uia_hash="u1", vision_hash="v1")
        cons_res = self.consume_dirty_tiles("verify-seat-1", limit=1)
        steps.append({
            "step": "ring_push_consume",
            "ok": bool(push_res.get("ok") and cons_res.get("hit")),
            "hit": bool(cons_res.get("hit")),
        })

        merkle_res = self.commit_merkle_delta("verify-seat-1", tiles, uia_hash="u1", vision_hash="v1")
        steps.append({
            "step": "merkle_commit_and_proof",
            "ok": bool(merkle_res.get("ok") and merkle_res.get("proof_verified")),
            "root_hash": merkle_res.get("root_hash"),
        })

        renew_res = self.renew_seat(token_a, "verify-agent-a")
        steps.append({"step": "renew", "ok": bool(renew_res.get("ok")), "status": renew_res.get("status")})

        rel_res = self.release_seat(token_a, "verify-agent-a")
        steps.append({"step": "release", "ok": bool(rel_res.get("ok")), "status": rel_res.get("status")})

        reacq = self.acquire_seat(
            agent_id="verify-agent-b",
            seat_id="verify-seat-1",
            hwnd="0xVERIFY1",
            profile_dir="verify-profile-1",
        )
        token_b = str((reacq.get("lease") or {}).get("lease_token", ""))
        rel_b = self.release_seat(token_b, "verify-agent-b") if token_b else {"ok": False}
        steps.append({
            "step": "reacquire_and_release",
            "ok": bool(reacq.get("ok") and rel_b.get("ok")),
            "status": rel_b.get("status"),
        })

        all_ok = all(step["ok"] for step in steps)
        return {
            "ok": all_ok,
            "steps": steps,
            "bridges": dict(self._bridges),
            "headroom": derive_dynamic_seat_concurrency(),
        }

    def benchmark_cycles(
        self,
        iterations: int = 50,
        tiles_per_cycle: int = 8,
    ) -> dict[str, Any]:
        count = max(1, int(iterations))
        n_tiles = max(1, int(tiles_per_cycle))
        latencies_ms: list[float] = []
        total_start_ns = time.perf_counter_ns()
        for idx in range(count):
            tiles = [
                {"tile_id": f"tile-{t}", "hash": fnv1a_64_hex(f"{idx}:{t}")}
                for t in range(n_tiles)
            ]
            res = self.run_perception_cycle(
                agent_id=f"bench-agent-{idx % 4}",
                seat_id=f"bench-seat-{idx % 4}",
                tiles=tiles,
                uia_hash=fnv1a_64_hex(f"uia-{idx}"),
                vision_hash=fnv1a_64_hex(f"vis-{idx}"),
                renew=True,
                release=True,
            )
            latencies_ms.append(float(res["elapsed_ms"]))
        total_elapsed_ms = _elapsed_ms(total_start_ns)
        latencies_ms.sort()

        def _pct(p: float) -> float:
            pos = min(len(latencies_ms) - 1, max(0, math.ceil(p * len(latencies_ms)) - 1))
            return round(latencies_ms[pos], 4)

        cycles_per_sec = round((count / max(total_elapsed_ms / 1000.0, 1e-9)), 2)
        return {
            "ok": True,
            "iterations": count,
            "tiles_per_cycle": n_tiles,
            "p50_ms": _pct(0.50),
            "p95_ms": _pct(0.95),
            "p99_ms": _pct(0.99),
            "cycles_per_sec": cycles_per_sec,
            "elapsed_ms": total_elapsed_ms,
            "bridges": dict(self._bridges),
        }


def run_fabric_cycle(
    agent_id: str,
    seat_id: str,
    tiles: Any,
    *,
    hwnd: str = "",
    profile_dir: str = "",
    uia_hash: str = "",
    vision_hash: str = "",
    force_fallback: bool = False,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    with GhostHandsFabricRuntime(force_fallback=force_fallback, receipt_path=receipt_path) as runtime:
        return runtime.run_perception_cycle(
            agent_id=agent_id,
            seat_id=seat_id,
            tiles=tiles,
            hwnd=hwnd,
            profile_dir=profile_dir,
            uia_hash=uia_hash,
            vision_hash=vision_hash,
        )


def fabric_status(
    *,
    force_fallback: bool = False,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    with GhostHandsFabricRuntime(force_fallback=force_fallback, receipt_path=receipt_path) as runtime:
        return runtime.status()


def verify_fabric_wiring(
    *,
    force_fallback: bool = False,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    with GhostHandsFabricRuntime(force_fallback=force_fallback, receipt_path=receipt_path) as runtime:
        return runtime.verify_fabric()


def benchmark_fabric_wiring(
    *,
    iterations: int = 50,
    tiles_per_cycle: int = 8,
    force_fallback: bool = False,
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    with GhostHandsFabricRuntime(force_fallback=force_fallback, receipt_path=receipt_path) as runtime:
        return runtime.benchmark_cycles(iterations=iterations, tiles_per_cycle=tiles_per_cycle)
