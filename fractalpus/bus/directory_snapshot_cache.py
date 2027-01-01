"""Low-contention atomic snapshot cache for bus directory listings, shift cards, and aliases.

Read fast path performs lock-free dict lookups keyed on resolved path, filesystem
stat signature ``(exists, mtime_ns, size)``, and monotonic generation counters.
A minimal-scope swap lock is acquired only to commit new snapshots or bump
generations — never held across disk I/O or subprocess calls — so high-concurrency
readers do not form a lock convoy.
"""
from __future__ import annotations

import copy
import json
import os
import pathlib
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


@dataclass(frozen=True, slots=True)
class StatSignature:
    """Immutable filesystem stat signature used as a snapshot validity key."""

    exists: bool
    mtime_ns: int
    size: int


@dataclass(frozen=True, slots=True)
class DirectorySnapshot:
    """Immutable cached snapshot for a bus directory listing."""

    path: str
    cache_key: str
    stat_sig: StatSignature
    generation: int
    payload: dict[str, Any]


@dataclass(frozen=True, slots=True)
class ShiftCardSnapshot:
    """Immutable cached snapshot for a parsed shift-card JSON file."""

    path: str
    stat_sig: StatSignature
    generation: int
    exists: bool
    data: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class AliasSnapshot:
    """Immutable cached snapshot for a forwarding-alias mapping."""

    path: str
    stat_sig: StatSignature
    generation: int
    aliases: dict[str, str]


_SWAP_LOCK = threading.Lock()
_DIR_SNAPSHOTS: dict[str, DirectorySnapshot] = {}
_CARD_SNAPSHOTS: dict[str, ShiftCardSnapshot] = {}
_ALIAS_SNAPSHOTS: dict[str, AliasSnapshot] = {}
_DIR_GENERATIONS: dict[str, int] = {}
_PATH_GENERATIONS: dict[str, int] = {}
_GLOBAL_GENERATION: int = 0

_HITS: int = 0
_MISSES: int = 0
_INVALIDATIONS: int = 0

_IPC_ADDR_ENV = "FRACTALPUS_DIRECTORY_IPC_ADDR"
_IPC_PORT_ENV = "FRACTALPUS_DIRECTORY_IPC_PORT"
_IPC_DEFAULT_TIMEOUT_S = 0.05


def _resolve_ipc_endpoint() -> tuple[str, int] | None:
    """Return ``(host, port)`` for the resident Pure-Blood directory IPC server if configured."""
    raw_addr = os.environ.get(_IPC_ADDR_ENV, "").strip()
    if raw_addr:
        if ":" in raw_addr:
            host, _, port_str = raw_addr.rpartition(":")
            try:
                port = int(port_str)
            except ValueError:
                return None
            if host and port > 0:
                return (host, port)
        return None
    raw_port = os.environ.get(_IPC_PORT_ENV, "").strip()
    if raw_port:
        try:
            port = int(raw_port)
        except ValueError:
            return None
        if port > 0:
            return ("127.0.0.1", port)
    return None


def ipc_request(
    payload: dict[str, Any],
    *,
    timeout_s: float = _IPC_DEFAULT_TIMEOUT_S,
) -> dict[str, Any] | None:
    """Send a single JSON-lines request to the resident directory IPC endpoint.

    Returns ``None`` when IPC is disabled, unreachable, or returns invalid data
    so callers seamlessly fall back to lockless atomic disk reads.
    """
    endpoint = _resolve_ipc_endpoint()
    if endpoint is None:
        return None
    host, port = endpoint
    try:
        wire = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with socket.create_connection((host, port), timeout=timeout_s) as sock:
            sock.settimeout(timeout_s)
            sock.sendall(wire)
            chunks: list[bytes] = []
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    break
                nl = chunk.find(b"\n")
                if nl != -1:
                    chunks.append(chunk[:nl])
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).decode("utf-8").strip()
        if not raw:
            return None
        resp = json.loads(raw)
        return resp if isinstance(resp, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def ipc_notify_invalidate(
    *,
    kind: str,
    shifts_dir: pathlib.Path | str | None = None,
    issue_number: int | None = None,
    cid: str | None = None,
) -> bool:
    """Best-effort atomic invalidation notification to the directory IPC server."""
    msg: dict[str, Any] = {"op": "invalidate", "kind": kind}
    if shifts_dir is not None:
        msg["shifts_dir"] = str(shifts_dir)
    if issue_number is not None:
        msg["issue_number"] = int(issue_number)
    if cid is not None:
        msg["cid"] = str(cid)
    resp = ipc_request(msg)
    return bool(resp and resp.get("ok") is True)


def _resolve_key(path: pathlib.Path | str) -> str:
    return os.path.normcase(str(pathlib.Path(path).resolve()))


def _stat_signature(path: pathlib.Path) -> StatSignature:
    try:
        st = path.stat()
    except OSError:
        return StatSignature(exists=False, mtime_ns=0, size=0)
    return StatSignature(exists=True, mtime_ns=int(st.st_mtime_ns), size=int(st.st_size))


def _record_hit() -> None:
    global _HITS
    with _SWAP_LOCK:
        _HITS += 1


def _record_miss() -> None:
    global _MISSES
    with _SWAP_LOCK:
        _MISSES += 1


def get_directory_snapshot(
    shifts_dir: pathlib.Path | str,
    loader: Callable[[], dict[str, Any]],
    *,
    cache_key: str | None = None,
    force_refresh: bool = False,
) -> dict[str, Any]:
    """Return a cached or freshly loaded directory listing payload (defensive copy).

    ``loader`` is invoked outside ``_SWAP_LOCK`` so slow disk or subprocess
    calls never block concurrent readers.
    """
    resolved = _resolve_key(shifts_dir)
    entry_key = f"{resolved}|{cache_key}" if cache_key is not None else resolved
    shifts_path = pathlib.Path(shifts_dir)
    stat_sig = _stat_signature(shifts_path)
    dir_gen = _DIR_GENERATIONS.get(resolved, 0)

    if not force_refresh:
        snap = _DIR_SNAPSHOTS.get(entry_key)
        if snap is not None and snap.stat_sig == stat_sig and snap.generation == dir_gen:
            _record_hit()
            return copy.deepcopy(snap.payload)

    _record_miss()
    payload = loader()
    frozen_payload = copy.deepcopy(payload)
    if isinstance(payload, dict) and payload.get("ok", True) is not False:
        new_snap = DirectorySnapshot(
            path=resolved,
            cache_key=entry_key,
            stat_sig=stat_sig,
            generation=dir_gen,
            payload=frozen_payload,
        )
        with _SWAP_LOCK:
            current_gen = _DIR_GENERATIONS.get(resolved, 0)
            if current_gen == dir_gen:
                _DIR_SNAPSHOTS[entry_key] = new_snap
    return copy.deepcopy(frozen_payload)


def get_shift_card_snapshot(
    card_path: pathlib.Path | str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Read and cache a parsed shift-card JSON object keyed on ``(mtime_ns, size)``.

    Returns a fresh defensive copy of the parsed dict, or ``None`` if the file
    does not exist. Rejects non-standard JSON constants (``NaN``, ``Infinity``)
    and non-object JSON payloads.
    """
    resolved = _resolve_key(card_path)
    path = pathlib.Path(card_path)
    stat_sig = _stat_signature(path)
    path_gen = _PATH_GENERATIONS.get(resolved, 0)

    if not force_refresh:
        snap = _CARD_SNAPSHOTS.get(resolved)
        if snap is not None and snap.stat_sig == stat_sig and snap.generation == path_gen:
            _record_hit()
            return copy.deepcopy(snap.data) if snap.exists and snap.data is not None else None

    _record_miss()
    if not stat_sig.exists:
        empty_snap = ShiftCardSnapshot(
            path=resolved,
            stat_sig=stat_sig,
            generation=path_gen,
            exists=False,
            data=None,
        )
        with _SWAP_LOCK:
            if _PATH_GENERATIONS.get(resolved, 0) == path_gen:
                _CARD_SNAPSHOTS[resolved] = empty_snap
        return None

    raw_text = ""
    for attempt in range(8):
        try:
            raw_text = path.read_text(encoding="utf-8")
            break
        except PermissionError:
            if attempt == 7:
                raise
            time.sleep(0.005 * (attempt + 1))
    parsed = json.loads(raw_text, parse_constant=_reject_json_constant)
    if not isinstance(parsed, dict):
        raise TypeError(f"Shift card {path} must contain a JSON object")

    frozen_data = copy.deepcopy(parsed)
    new_snap = ShiftCardSnapshot(
        path=resolved,
        stat_sig=stat_sig,
        generation=path_gen,
        exists=True,
        data=frozen_data,
    )
    with _SWAP_LOCK:
        if _PATH_GENERATIONS.get(resolved, 0) == path_gen:
            _CARD_SNAPSHOTS[resolved] = new_snap
    return copy.deepcopy(frozen_data)


def get_forwarding_aliases_snapshot(
    alias_path: pathlib.Path | str,
    loader: Callable[[], dict[str, str]],
    *,
    strict: bool = False,
    force_refresh: bool = False,
) -> dict[str, str]:
    """Return a cached or freshly loaded forwarding alias map (defensive copy).

    When ``strict=True``, the cache is bypassed and ``loader`` is invoked directly
    so corrupt JSON fails closed without returning stale cached state.
    """
    if strict:
        return dict(loader())

    resolved = _resolve_key(alias_path)
    path = pathlib.Path(alias_path)
    stat_sig = _stat_signature(path)
    path_gen = _PATH_GENERATIONS.get(resolved, 0)

    if not force_refresh:
        snap = _ALIAS_SNAPSHOTS.get(resolved)
        if snap is not None and snap.stat_sig == stat_sig and snap.generation == path_gen:
            _record_hit()
            return dict(snap.aliases)

    _record_miss()
    loaded = loader()
    frozen_aliases = dict(loaded) if isinstance(loaded, dict) else {}
    new_snap = AliasSnapshot(
        path=resolved,
        stat_sig=stat_sig,
        generation=path_gen,
        aliases=frozen_aliases,
    )
    with _SWAP_LOCK:
        if _PATH_GENERATIONS.get(resolved, 0) == path_gen:
            _ALIAS_SNAPSHOTS[resolved] = new_snap
    return dict(frozen_aliases)


def bump_generation(shifts_dir: pathlib.Path | str) -> int:
    """Increment the monotonic generation counter for ``shifts_dir`` and globally."""
    global _GLOBAL_GENERATION, _INVALIDATIONS
    resolved = _resolve_key(shifts_dir)
    with _SWAP_LOCK:
        _GLOBAL_GENERATION += 1
        new_gen = _DIR_GENERATIONS.get(resolved, 0) + 1
        _DIR_GENERATIONS[resolved] = new_gen
        _INVALIDATIONS += 1
        return new_gen


def invalidate_directory(shifts_dir: pathlib.Path | str) -> int:
    """Invalidate cached directory snapshots for ``shifts_dir`` and bump its generation."""
    global _GLOBAL_GENERATION, _INVALIDATIONS
    resolved = _resolve_key(shifts_dir)
    prefix = f"{resolved}|"
    with _SWAP_LOCK:
        _GLOBAL_GENERATION += 1
        new_gen = _DIR_GENERATIONS.get(resolved, 0) + 1
        _DIR_GENERATIONS[resolved] = new_gen
        _INVALIDATIONS += 1
        for key in list(_DIR_SNAPSHOTS):
            if key == resolved or key.startswith(prefix):
                _DIR_SNAPSHOTS.pop(key, None)
        return new_gen


def invalidate_path(path: pathlib.Path | str) -> int:
    """Invalidate cached shift-card and alias snapshots for ``path``."""
    global _GLOBAL_GENERATION, _INVALIDATIONS
    resolved = _resolve_key(path)
    with _SWAP_LOCK:
        _GLOBAL_GENERATION += 1
        new_gen = _PATH_GENERATIONS.get(resolved, 0) + 1
        _PATH_GENERATIONS[resolved] = new_gen
        _INVALIDATIONS += 1
        _CARD_SNAPSHOTS.pop(resolved, None)
        _ALIAS_SNAPSHOTS.pop(resolved, None)
        return new_gen


def clear_all() -> None:
    """Clear all cached snapshots and reset cache hit/miss/invalidation counters."""
    global _GLOBAL_GENERATION, _HITS, _MISSES, _INVALIDATIONS
    with _SWAP_LOCK:
        _GLOBAL_GENERATION += 1
        _DIR_SNAPSHOTS.clear()
        _CARD_SNAPSHOTS.clear()
        _ALIAS_SNAPSHOTS.clear()
        _DIR_GENERATIONS.clear()
        _PATH_GENERATIONS.clear()
        _HITS = 0
        _MISSES = 0
        _INVALIDATIONS = 0


def snapshot_stats() -> dict[str, int]:
    """Return a point-in-time copy of cache telemetry counters."""
    with _SWAP_LOCK:
        return {
            "hits": _HITS,
            "misses": _MISSES,
            "invalidations": _INVALIDATIONS,
            "generation": _GLOBAL_GENERATION,
        }


__all__ = [
    "AliasSnapshot",
    "DirectorySnapshot",
    "ShiftCardSnapshot",
    "StatSignature",
    "bump_generation",
    "clear_all",
    "get_directory_snapshot",
    "get_forwarding_aliases_snapshot",
    "get_shift_card_snapshot",
    "invalidate_directory",
    "invalidate_path",
    "ipc_notify_invalidate",
    "ipc_request",
    "snapshot_stats",
]
