"""Python bridge, mmap shared-memory ring buffer, and FNV-1a parity layer for Blood World Ring SHM.

Dynamically discovers the compiled ``world_ring_shm`` native Blood binary,
invokes it over stdin/stdout JSON when available, and falls back deterministically
to a pure-Python ``mmap`` shared-memory ring buffer (``backend="python_fallback"``).

Canon Law 1: Shared memory carries read-only perception deltas ONLY.
Zero invented caps: ring capacity is derived dynamically from live OS RAM headroom.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import mmap
import os
import shutil
import struct
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Self

__all__ = [
    "CANON_LAW_1_ERROR",
    "HEADER_FORMAT",
    "HEADER_SIZE",
    "SHM_FLAGS_PERCEPTION_ONLY",
    "SHM_MAGIC",
    "SHM_VERSION",
    "SLOT_FORMAT",
    "SLOT_STRIDE_BYTES",
    "WORLD_RING_SHM_ENV_VAR",
    "DirtyTileRect",
    "SharedMemoryRingCursor",
    "SharedMemoryTileRing",
    "benchmark_ring_throughput",
    "compute_shm_layout",
    "discover_native_binary",
    "fnv1a_64_hex",
    "get_available_ram_bytes",
    "hash_dirty_tile",
    "verify_epoch_order",
]

WORLD_RING_SHM_ENV_VAR: str = "FRACTALPUS_WORLD_RING_SHM_BIN"
CANON_LAW_1_ERROR: str = "canon_law_1_perception_only_violation"

SHM_MAGIC: bytes = b"FPWRSHM1"
SHM_VERSION: int = 1
SHM_FLAGS_PERCEPTION_ONLY: int = 1

HEADER_FORMAT: str = "<8sIIQQQQQQ"
HEADER_SIZE: int = struct.calcsize(HEADER_FORMAT)  # 64 bytes

SLOT_FORMAT: str = "<QQiiIIQQB3xI16s56s"
SLOT_STRIDE_BYTES: int = struct.calcsize(SLOT_FORMAT)  # 128 bytes
_SEQLOCK_OFFSET_IN_SLOT: int = struct.calcsize("<QQiiIIQQB3x")  # 52 bytes
_SEQLOCK_FORMAT: str = "<I"

_FNV1A_OFFSET_BASIS: int = 0xCBF29CE484222325
_FNV1A_PRIME: int = 0x100000001B3
_FNV1A_MASK_64: int = 0xFFFFFFFFFFFFFFFF

_ALLOWED_PERCEPTION_KINDS: frozenset[str] = frozenset(
    {"perception", "perception_delta", "dirty_tile", "tile_delta"}
)


def fnv1a_64_hex(data: str | bytes | bytearray | memoryview) -> str:
    """Compute canonical 64-bit FNV-1a hash as 16-char lowercase hex."""
    raw = data.encode("utf-8") if isinstance(data, str) else bytes(data)
    h = _FNV1A_OFFSET_BASIS
    for byte in raw:
        h ^= byte
        h = (h * _FNV1A_PRIME) & _FNV1A_MASK_64
    return f"{h:016x}"


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sha256_file(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def discover_native_binary() -> Path | None:
    """Dynamically locate the compiled ``world_ring_shm`` binary if available.

    Search order:
    1. ``FRACTALPUS_WORLD_RING_SHM_BIN`` environment variable
    2. ``fractalpus-native/world_ring_shm/{target/release,target/debug,target,build/release,build/debug,build,.}``
    3. ``shutil.which("world_ring_shm")``
    """
    env_override = os.environ.get(WORLD_RING_SHM_ENV_VAR, "").strip()
    if env_override:
        cand = Path(env_override)
        if cand.is_file():
            return cand

    exe_names = (
        ("world_ring_shm.exe", "world_ring_shm")
        if os.name == "nt"
        else ("world_ring_shm",)
    )
    base = _repo_root() / "fractalpus-native" / "world_ring_shm"
    subdirs = (
        Path("target") / "release",
        Path("target") / "debug",
        Path("target"),
        Path("build") / "release",
        Path("build") / "debug",
        Path("build"),
        Path("."),
    )
    for subdir in subdirs:
        for exe in exe_names:
            cand = base / subdir / exe
            if cand.is_file():
                return cand

    which_hit = shutil.which("world_ring_shm")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand
    return None


def _backend_meta(
    *,
    used_native: bool,
    binary: Path | None,
    fallback_reason: str | None,
) -> dict[str, Any]:
    return {
        "backend": "blood_native" if used_native else "python_fallback",
        "used_native": used_native,
        "binary_sha256": _sha256_file(binary) if binary is not None else None,
        "fallback_reason": None if used_native else fallback_reason,
    }


def _invoke_native(
    payload: dict[str, Any],
    *,
    timeout_s: float = 15.0,
) -> tuple[dict[str, Any] | None, Path | None, str | None]:
    binary = discover_native_binary()
    if binary is None:
        return None, None, "native_binary_not_found"
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, binary, f"native_exec_error:{type(exc).__name__}"
    if proc.returncode != 0:
        return None, binary, f"native_nonzero_exit:{proc.returncode}"
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not lines:
        return None, binary, "native_empty_stdout"
    try:
        data = json.loads(lines[-1])
    except json.JSONDecodeError:
        return None, binary, "native_invalid_json"
    if not isinstance(data, dict):
        return None, binary, "native_non_object_json"
    return data, binary, None


def get_available_ram_bytes() -> int:
    """Query live OS available RAM headroom in bytes (no hardcoded ceilings)."""
    if os.name == "nt":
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
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            if status.ullAvailPhys > 0:
                return int(status.ullAvailPhys)
            if status.ullTotalPhys > 0:
                return int(status.ullTotalPhys)

    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
        except (OSError, ValueError):
            pass

    if hasattr(os, "sysconf"):
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            avail_pages = int(os.sysconf("SC_AVPHYS_PAGES"))
            if page_size > 0 and avail_pages > 0:
                return page_size * avail_pages
        except (OSError, ValueError):
            pass

    # Fallback only if OS probe is completely unavailable in a restricted container
    return 256 * 1024 * 1024


def compute_shm_layout(
    *,
    available_ram_bytes: int | None = None,
    ram_budget_fraction_bps: int = 50,
    capacity: int | None = None,
) -> dict[str, Any]:
    """Compute binary shared-memory ring layout from live OS RAM headroom."""
    if ram_budget_fraction_bps <= 0:
        raise ValueError("ram_budget_fraction_bps must be positive")
    avail = int(available_ram_bytes) if available_ram_bytes is not None else get_available_ram_bytes()
    if avail <= 0:
        raise ValueError("available_ram_bytes must be positive")

    budget = (avail * int(ram_budget_fraction_bps)) // 10000
    if capacity is not None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        ring_capacity = int(capacity)
    else:
        ring_capacity = max(16, (budget - HEADER_SIZE) // SLOT_STRIDE_BYTES)

    total_bytes = HEADER_SIZE + ring_capacity * SLOT_STRIDE_BYTES
    return {
        "ok": True,
        "magic": SHM_MAGIC.decode("ascii"),
        "version": SHM_VERSION,
        "flags": SHM_FLAGS_PERCEPTION_ONLY,
        "perception_only": True,
        "available_ram_bytes": avail,
        "ram_budget_fraction_bps": int(ram_budget_fraction_bps),
        "budget_bytes": budget,
        "header_bytes": HEADER_SIZE,
        "slot_stride_bytes": SLOT_STRIDE_BYTES,
        "capacity": ring_capacity,
        "total_bytes": total_bytes,
    }


def _check_canon_law_1(
    *,
    perception_only: bool,
    event_kind: str | None = None,
) -> None:
    if not perception_only:
        raise ValueError(CANON_LAW_1_ERROR)
    if event_kind is not None:
        norm_kind = str(event_kind).strip().lower()
        if norm_kind and norm_kind not in _ALLOWED_PERCEPTION_KINDS:
            raise ValueError(CANON_LAW_1_ERROR)


def hash_dirty_tile(
    seat_id: str,
    tile_x: int,
    tile_y: int,
    tile_w: int,
    tile_h: int,
    delta_digest: str,
    *,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Compute canonical 64-bit FNV-1a dirty-tile hash (Blood-native or Python fallback)."""
    payload_str = f"{seat_id}|{int(tile_x)}|{int(tile_y)}|{int(tile_w)}|{int(tile_h)}|{delta_digest}"
    binary: Path | None = None
    fallback_reason: str | None = "prefer_native_disabled"

    if prefer_native:
        native, binary, fallback_reason = _invoke_native(
            {
                "op": "hash_tile",
                "seat_id": seat_id,
                "tile_x": int(tile_x),
                "tile_y": int(tile_y),
                "tile_w": int(tile_w),
                "tile_h": int(tile_h),
                "delta_digest": delta_digest,
            }
        )
        if native is not None and native.get("ok") is True and isinstance(native.get("dirty_hash"), str):
            out = dict(native)
            out.update(_backend_meta(used_native=True, binary=binary, fallback_reason=None))
            return out

    dirty_hash = fnv1a_64_hex(payload_str)
    result: dict[str, Any] = {
        "ok": True,
        "op": "hash_tile",
        "seat_id": seat_id,
        "tile_x": int(tile_x),
        "tile_y": int(tile_y),
        "tile_w": int(tile_w),
        "tile_h": int(tile_h),
        "delta_digest": delta_digest,
        "dirty_hash": dirty_hash,
    }
    result.update(_backend_meta(used_native=False, binary=binary, fallback_reason=fallback_reason))
    return result


def verify_epoch_order(
    epochs: Sequence[int],
    *,
    capacity: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Verify monotonic non-decreasing epoch ordering and optional ring wrap-overwrite stats."""
    epoch_list = [int(e) for e in epochs]
    binary: Path | None = None
    fallback_reason: str | None = "prefer_native_disabled"

    if prefer_native:
        req: dict[str, Any] = {"op": "verify_epoch", "epochs": epoch_list}
        if capacity is not None:
            req["capacity"] = int(capacity)
        native, binary, fallback_reason = _invoke_native(req)
        if native is not None and isinstance(native.get("monotonic"), bool):
            out = dict(native)
            out.update(_backend_meta(used_native=True, binary=binary, fallback_reason=None))
            return out

    violations: list[dict[str, int]] = []
    for idx in range(1, len(epoch_list)):
        if epoch_list[idx] < epoch_list[idx - 1]:
            violations.append(
                {
                    "index": idx,
                    "previous_epoch": epoch_list[idx - 1],
                    "epoch": epoch_list[idx],
                }
            )

    monotonic = len(violations) == 0
    wrapped = False
    overwritten_count = 0
    retained_count = len(epoch_list)
    if capacity is not None and capacity > 0 and len(epoch_list) > capacity:
        wrapped = True
        overwritten_count = len(epoch_list) - capacity
        retained_count = capacity

    result: dict[str, Any] = {
        "ok": monotonic,
        "op": "verify_epoch",
        "monotonic": monotonic,
        "count": len(epoch_list),
        "first_epoch": epoch_list[0] if epoch_list else None,
        "last_epoch": epoch_list[-1] if epoch_list else None,
        "violations": violations,
        "wrapped": wrapped,
        "overwritten_count": overwritten_count,
        "retained_count": retained_count,
    }
    result.update(_backend_meta(used_native=False, binary=binary, fallback_reason=fallback_reason))
    return result


@dataclass(frozen=True)
class DirtyTileRect:
    """Immutable read-only dirty-tile perception descriptor."""

    x: int
    y: int
    w: int
    h: int
    seat_id: str = "seat-0"
    delta_digest: str = ""
    payload_bytes: int = 0
    timestamp_us: int | None = None
    perception_only: bool = True


class SharedMemoryTileRing:
    """Deterministic binary ``mmap`` shared-memory ring buffer for read-only perception deltas."""

    def __init__(
        self,
        *,
        path: Path | str | None = None,
        capacity: int | None = None,
        ram_budget_fraction_bps: int = 50,
        create: bool = True,
    ) -> None:
        self._path: Path | None = Path(path) if path is not None else None
        self._fh: Any = None
        self._mm: mmap.mmap
        self._write_lock = threading.RLock()

        if self._path is not None:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            exists_and_nonempty = self._path.is_file() and self._path.stat().st_size >= HEADER_SIZE
            if exists_and_nonempty and not create:
                self._fh = self._path.open("r+b", buffering=0)
                hdr_bytes = self._fh.read(HEADER_SIZE)
                hdr = self._unpack_header(hdr_bytes)
                self._capacity = int(hdr["capacity"])
                self._total_bytes = HEADER_SIZE + self._capacity * SLOT_STRIDE_BYTES
                self._fh.seek(0)
                self._mm = mmap.mmap(self._fh.fileno(), self._total_bytes)
            else:
                layout = compute_shm_layout(
                    ram_budget_fraction_bps=ram_budget_fraction_bps,
                    capacity=capacity,
                )
                self._capacity = int(layout["capacity"])
                self._total_bytes = int(layout["total_bytes"])
                mode = "r+b" if self._path.is_file() else "w+b"
                self._fh = self._path.open(mode, buffering=0)
                self._fh.truncate(self._total_bytes)
                self._fh.seek(0)
                self._mm = mmap.mmap(self._fh.fileno(), self._total_bytes)
                if not exists_and_nonempty or create:
                    self._write_header(
                        capacity=self._capacity,
                        head_seq=0,
                        tail_seq=0,
                        epoch=0,
                    )
        else:
            layout = compute_shm_layout(
                ram_budget_fraction_bps=ram_budget_fraction_bps,
                capacity=capacity,
            )
            self._capacity = int(layout["capacity"])
            self._total_bytes = int(layout["total_bytes"])
            self._mm = mmap.mmap(-1, self._total_bytes)
            self._write_header(
                capacity=self._capacity,
                head_seq=0,
                tail_seq=0,
                epoch=0,
            )

    @property
    def capacity(self) -> int:
        return self._capacity

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    @property
    def path(self) -> Path | None:
        return self._path

    def close(self) -> None:
        if getattr(self, "_mm", None) is not None:
            try:
                self._mm.close()
            except ValueError:
                pass
        if getattr(self, "_fh", None) is not None:
            try:
                self._fh.close()
            except ValueError:
                pass

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: object,
    ) -> None:
        self.close()

    @staticmethod
    def _unpack_header(raw: bytes) -> dict[str, Any]:
        magic, version, flags, capacity, slot_stride, head_seq, tail_seq, epoch, reserved = (
            struct.unpack(HEADER_FORMAT, raw)
        )
        if magic != SHM_MAGIC:
            raise ValueError(f"Invalid SHM magic: {magic!r}")
        if version != SHM_VERSION:
            raise ValueError(f"Unsupported SHM version: {version}")
        if slot_stride != SLOT_STRIDE_BYTES:
            raise ValueError(f"Unexpected slot stride: {slot_stride}")
        return {
            "magic": magic.decode("ascii"),
            "version": version,
            "flags": flags,
            "perception_only": bool(flags & SHM_FLAGS_PERCEPTION_ONLY),
            "capacity": capacity,
            "slot_stride_bytes": slot_stride,
            "head_seq": head_seq,
            "tail_seq": tail_seq,
            "epoch": epoch,
            "reserved": reserved,
            "evicted_count": reserved,
        }

    def _write_header(
        self,
        *,
        capacity: int,
        head_seq: int,
        tail_seq: int,
        epoch: int,
        evicted_count: int = 0,
    ) -> None:
        packed = struct.pack(
            HEADER_FORMAT,
            SHM_MAGIC,
            SHM_VERSION,
            SHM_FLAGS_PERCEPTION_ONLY,
            int(capacity),
            SLOT_STRIDE_BYTES,
            int(head_seq),
            int(tail_seq),
            int(epoch),
            int(evicted_count),
        )
        self._mm[0:HEADER_SIZE] = packed

    def header(self) -> dict[str, Any]:
        """Read and decode the 64-byte shared-memory ring header."""
        return self._unpack_header(bytes(self._mm[0:HEADER_SIZE]))

    def _slot_offset(self, slot_index: int) -> int:
        return HEADER_SIZE + (int(slot_index) % self._capacity) * SLOT_STRIDE_BYTES

    def push(
        self,
        *,
        seat_id: str,
        tile_x: int,
        tile_y: int,
        tile_w: int,
        tile_h: int,
        delta_digest: str = "",
        payload_bytes: int = 0,
        epoch: int | None = None,
        timestamp_us: int | None = None,
        perception_only: bool = True,
        event_kind: str | None = None,
        enforce_monotonic: bool = True,
    ) -> dict[str, Any]:
        """Push a read-only perception dirty-tile delta into the shared-memory ring."""
        with self._write_lock:
            _check_canon_law_1(perception_only=perception_only, event_kind=event_kind)

            hdr = self.header()
            head_seq = int(hdr["head_seq"])
            tail_seq = int(hdr["tail_seq"])
            cur_epoch = int(hdr["epoch"])
            evicted_count = int(hdr["evicted_count"])

            next_epoch = cur_epoch + 1 if epoch is None else int(epoch)
            if enforce_monotonic and next_epoch < cur_epoch:
                raise ValueError(
                    f"Non-monotonic epoch: {next_epoch} < current epoch {cur_epoch}"
                )

            ts_us = int(time.time() * 1_000_000) if timestamp_us is None else int(timestamp_us)
            dirty_hash = fnv1a_64_hex(
                f"{seat_id}|{int(tile_x)}|{int(tile_y)}|{int(tile_w)}|{int(tile_h)}|{delta_digest}"
            )

            seat_bytes = seat_id.encode("utf-8")[:56].ljust(56, b"\x00")
            hash_bytes = dirty_hash.encode("ascii")[:16].ljust(16, b"0")

            slot_index = head_seq
            offset = self._slot_offset(slot_index)
            seq_offset = offset + _SEQLOCK_OFFSET_IN_SLOT

            # Mark write-in-progress with an odd seqlock before mutating slot payload.
            wip_seqlock = (slot_index * 2 + 1) & 0xFFFFFFFF
            struct.pack_into(_SEQLOCK_FORMAT, self._mm, seq_offset, wip_seqlock)

            # Publish full 128-byte slot with even seqlock.
            published_seqlock = ((slot_index + 1) * 2) & 0xFFFFFFFF
            packed_slot = struct.pack(
                SLOT_FORMAT,
                slot_index,
                next_epoch,
                int(tile_x),
                int(tile_y),
                int(tile_w),
                int(tile_h),
                int(payload_bytes),
                ts_us,
                1,
                published_seqlock,
                hash_bytes,
                seat_bytes,
            )
            self._mm[offset : offset + SLOT_STRIDE_BYTES] = packed_slot

            new_head = head_seq + 1
            new_tail = max(tail_seq, new_head - self._capacity)
            evicted_delta = max(0, new_tail - tail_seq)
            new_evicted = evicted_count + evicted_delta
            self._write_header(
                capacity=self._capacity,
                head_seq=new_head,
                tail_seq=new_tail,
                epoch=next_epoch,
                evicted_count=new_evicted,
            )

            return {
                "ok": True,
                "slot_index": slot_index,
                "physical_slot": slot_index % self._capacity,
                "epoch": next_epoch,
                "seat_id": seat_bytes.rstrip(b"\x00").decode("utf-8", errors="replace"),
                "tile_x": int(tile_x),
                "tile_y": int(tile_y),
                "tile_w": int(tile_w),
                "tile_h": int(tile_h),
                "payload_bytes": int(payload_bytes),
                "timestamp_us": ts_us,
                "perception_only": True,
                "dirty_hash": dirty_hash,
                "seqlock": published_seqlock,
                "evicted_count": new_evicted,
                "head_seq": new_head,
                "tail_seq": new_tail,
            }

    def _decode_slot(self, raw: bytes, slot_index: int) -> dict[str, Any]:
        (
            stored_index,
            epoch,
            tile_x,
            tile_y,
            tile_w,
            tile_h,
            payload_bytes,
            timestamp_us,
            perception_flag,
            seqlock,
            dirty_hash_bytes,
            seat_id_bytes,
        ) = struct.unpack(SLOT_FORMAT, raw)
        return {
            "slot_index": stored_index,
            "physical_slot": int(slot_index) % self._capacity,
            "epoch": epoch,
            "tile_x": tile_x,
            "tile_y": tile_y,
            "tile_w": tile_w,
            "tile_h": tile_h,
            "payload_bytes": payload_bytes,
            "timestamp_us": timestamp_us,
            "perception_only": bool(perception_flag),
            "seqlock": seqlock,
            "dirty_hash": dirty_hash_bytes.decode("ascii", errors="replace"),
            "seat_id": seat_id_bytes.rstrip(b"\x00").decode("utf-8", errors="replace"),
        }

    def read(self, slot_index: int) -> dict[str, Any]:
        """Read and decode a single slot by logical or physical index."""
        offset = self._slot_offset(slot_index)
        raw = bytes(self._mm[offset : offset + SLOT_STRIDE_BYTES])
        return self._decode_slot(raw, slot_index)

    def read_consistent(
        self,
        slot_index: int,
        *,
        max_retries: int = 8,
    ) -> dict[str, Any]:
        """Lock-free seqlock reader verifying slot consistency without acquiring the write lock."""
        offset = self._slot_offset(slot_index)
        seq_offset = offset + _SEQLOCK_OFFSET_IN_SLOT
        seq_after = 0
        attempts = max(1, int(max_retries))
        for _ in range(attempts):
            seq_before = struct.unpack_from(_SEQLOCK_FORMAT, self._mm, seq_offset)[0]
            seq_after = seq_before
            if seq_before & 1:
                continue
            raw = bytes(self._mm[offset : offset + SLOT_STRIDE_BYTES])
            seq_after = struct.unpack_from(_SEQLOCK_FORMAT, self._mm, seq_offset)[0]
            if seq_before != seq_after or (seq_after & 1):
                continue
            decoded = self._decode_slot(raw, slot_index)
            stored_index = int(decoded["slot_index"])
            if stored_index != int(slot_index):
                return {
                    "ok": False,
                    "torn_read": False,
                    "overwritten": True,
                    "requested_slot_index": int(slot_index),
                    "stored_slot_index": stored_index,
                    "seqlock": seq_after,
                }
            decoded["ok"] = True
            decoded["torn_read"] = False
            decoded["overwritten"] = False
            return decoded

        return {
            "ok": False,
            "torn_read": True,
            "overwritten": False,
            "requested_slot_index": int(slot_index),
            "seqlock": seq_after,
        }

    def backpressure_status(self) -> dict[str, Any]:
        """Return live ring occupancy, wrap/eviction metrics, and OS RAM headroom."""
        hdr = self.header()
        head_seq = int(hdr["head_seq"])
        tail_seq = int(hdr["tail_seq"])
        evicted_count = int(hdr["evicted_count"])
        retained = max(0, head_seq - tail_seq)
        return {
            "capacity": self._capacity,
            "head_seq": head_seq,
            "tail_seq": tail_seq,
            "retained_slots": retained,
            "occupancy_ratio": round(retained / self._capacity, 6),
            "evicted_count": evicted_count,
            "wrapped": evicted_count > 0 or head_seq > self._capacity,
            "available_ram_bytes": get_available_ram_bytes(),
        }

    def create_cursor(
        self,
        reader_id: str = "reader",
        *,
        start_at: str = "tail",
        recovery_policy: str = "oldest_valid",
    ) -> SharedMemoryRingCursor:
        """Create an independent MPMC consumer cursor with stale-reader recovery."""
        return SharedMemoryRingCursor(
            self,
            reader_id=reader_id,
            start_at=start_at,
            recovery_policy=recovery_policy,
        )

    def read_all(self) -> list[dict[str, Any]]:
        """Read all currently retained slots from ``tail_seq`` to ``head_seq`` (oldest first)."""
        hdr = self.header()
        tail_seq = int(hdr["tail_seq"])
        head_seq = int(hdr["head_seq"])
        return [self.read(idx) for idx in range(tail_seq, head_seq)]


class SharedMemoryRingCursor:
    """Lock-free MPMC consumer cursor with stale-reader lap detection and recovery."""

    def __init__(
        self,
        ring: SharedMemoryTileRing,
        reader_id: str = "reader",
        *,
        start_at: str = "tail",
        recovery_policy: str = "oldest_valid",
    ) -> None:
        if recovery_policy not in ("oldest_valid", "latest"):
            raise ValueError(
                f"Invalid recovery_policy {recovery_policy!r}; expected 'oldest_valid' or 'latest'"
            )
        self._ring = ring
        self._reader_id = reader_id
        self._recovery_policy = recovery_policy
        hdr = ring.header()
        self._next_seq = int(hdr["tail_seq"]) if start_at == "tail" else int(hdr["head_seq"])
        self._total_read = 0
        self._total_dropped = 0
        self._recovery_count = 0

    @property
    def reader_id(self) -> str:
        return self._reader_id

    @property
    def recovery_policy(self) -> str:
        return self._recovery_policy

    @property
    def next_seq(self) -> int:
        return self._next_seq

    @property
    def total_read(self) -> int:
        return self._total_read

    @property
    def total_dropped(self) -> int:
        return self._total_dropped

    @property
    def recovery_count(self) -> int:
        return self._recovery_count

    def read_next(self) -> dict[str, Any]:
        """Read the next available slot, recovering automatically if the ring lapped this cursor."""
        hdr = self._ring.header()
        tail_seq = int(hdr["tail_seq"])
        head_seq = int(hdr["head_seq"])

        lapped = False
        dropped = 0
        recovered_to: int | None = None

        if self._next_seq < tail_seq:
            lapped = True
            if self._recovery_policy == "latest" and head_seq > tail_seq:
                target_seq = max(tail_seq, head_seq - 1)
                dropped = max(0, head_seq - 1 - self._next_seq)
            else:
                target_seq = tail_seq
                dropped = tail_seq - self._next_seq
            self._next_seq = target_seq
            recovered_to = target_seq
            self._total_dropped += dropped
            self._recovery_count += 1

        if self._next_seq >= head_seq:
            return {
                "ok": True,
                "has_data": False,
                "slot": None,
                "lapped": lapped,
                "dropped_count": dropped,
                "recovered_to_seq": recovered_to,
                "next_seq": self._next_seq,
                "total_read": self._total_read,
                "total_dropped": self._total_dropped,
                "recovery_count": self._recovery_count,
            }

        result = self._ring.read_consistent(self._next_seq)
        if not result.get("ok") and result.get("overwritten"):
            hdr2 = self._ring.header()
            tail2 = int(hdr2["tail_seq"])
            head2 = int(hdr2["head_seq"])
            if self._next_seq < tail2:
                extra_dropped = tail2 - self._next_seq
                self._next_seq = tail2
                lapped = True
                dropped += extra_dropped
                recovered_to = self._next_seq
                self._total_dropped += extra_dropped
                self._recovery_count += 1
            if self._next_seq >= head2:
                return {
                    "ok": True,
                    "has_data": False,
                    "slot": None,
                    "lapped": lapped,
                    "dropped_count": dropped,
                    "recovered_to_seq": recovered_to,
                    "next_seq": self._next_seq,
                    "total_read": self._total_read,
                    "total_dropped": self._total_dropped,
                    "recovery_count": self._recovery_count,
                }
            result = self._ring.read_consistent(self._next_seq)

        if not result.get("ok"):
            return {
                "ok": False,
                "has_data": False,
                "slot": None,
                "torn_read": bool(result.get("torn_read", False)),
                "overwritten": bool(result.get("overwritten", False)),
                "lapped": lapped,
                "dropped_count": dropped,
                "recovered_to_seq": recovered_to,
                "next_seq": self._next_seq,
                "total_read": self._total_read,
                "total_dropped": self._total_dropped,
                "recovery_count": self._recovery_count,
            }

        self._next_seq += 1
        self._total_read += 1
        return {
            "ok": True,
            "has_data": True,
            "slot": result,
            "lapped": lapped,
            "dropped_count": dropped,
            "recovered_to_seq": recovered_to,
            "next_seq": self._next_seq,
            "total_read": self._total_read,
            "total_dropped": self._total_dropped,
            "recovery_count": self._recovery_count,
        }

    def read_batch(self, max_items: int | None = None) -> dict[str, Any]:
        """Read up to ``max_items`` (or all currently available if ``None``) slots."""
        if max_items is not None and max_items < 0:
            raise ValueError("max_items must be >= 0 or None")

        slots: list[dict[str, Any]] = []
        lapped = False
        dropped_count = 0
        recovered_to_seq: int | None = None

        while max_items is None or len(slots) < max_items:
            step = self.read_next()
            if step.get("lapped"):
                lapped = True
                dropped_count += int(step.get("dropped_count", 0))
                recovered_to_seq = step.get("recovered_to_seq")
            if not step.get("ok") or not step.get("has_data"):
                break
            slot = step.get("slot")
            if slot is not None:
                slots.append(slot)

        return {
            "ok": True,
            "slots": slots,
            "count": len(slots),
            "lapped": lapped,
            "dropped_count": dropped_count,
            "recovered_to_seq": recovered_to_seq,
            "next_seq": self._next_seq,
            "total_read": self._total_read,
            "total_dropped": self._total_dropped,
            "recovery_count": self._recovery_count,
        }


def benchmark_ring_throughput(
    seat_count: int = 200,
    *,
    capacity: int | None = None,
    prefer_native: bool = True,
) -> dict[str, Any]:
    """Benchmark ring push + read throughput across ``seat_count`` seats."""
    if seat_count < 1:
        raise ValueError("seat_count must be >= 1")

    binary: Path | None = None
    fallback_reason: str | None = "prefer_native_disabled"

    if prefer_native:
        req: dict[str, Any] = {"op": "bench", "seat_count": int(seat_count)}
        if capacity is not None:
            req["capacity"] = int(capacity)
        native, binary, fallback_reason = _invoke_native(req)
        if native is not None and native.get("ok") is True and "elapsed_ms" in native:
            out = dict(native)
            out.update(_backend_meta(used_native=True, binary=binary, fallback_reason=None))
            return out

    ring_cap = int(capacity) if capacity is not None else max(16, int(seat_count))
    start_ns = time.perf_counter_ns()
    with SharedMemoryTileRing(capacity=ring_cap) as ring:
        for idx in range(seat_count):
            ring.push(
                seat_id=f"seat-{idx:04d}",
                tile_x=(idx * 16) % 1920,
                tile_y=(idx * 16) % 1080,
                tile_w=64,
                tile_h=64,
                delta_digest=f"d{idx:06x}",
                payload_bytes=4096,
                epoch=idx + 1,
                timestamp_us=1_700_000_000_000_000 + idx,
                perception_only=True,
            )
        slots = ring.read_all()
    elapsed_ns = time.perf_counter_ns() - start_ns
    elapsed_ms = round(elapsed_ns / 1_000_000.0, 4)
    per_slot_us = round((elapsed_ns / 1_000.0) / seat_count, 4)
    slots_per_sec = round(seat_count / max(elapsed_ns / 1_000_000_000.0, 1e-9), 2)

    result: dict[str, Any] = {
        "ok": True,
        "op": "bench",
        "seat_count": int(seat_count),
        "capacity": ring_cap,
        "retained_slots": len(slots),
        "elapsed_ms": elapsed_ms,
        "per_slot_us": per_slot_us,
        "slots_per_sec": slots_per_sec,
    }
    result.update(_backend_meta(used_native=False, binary=binary, fallback_reason=fallback_reason))
    return result
