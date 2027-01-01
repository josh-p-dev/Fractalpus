"""Incremental mtime + SHA-256 edge cache & Pure-Blood IPC bridge (Issue #8341).

Provides:
- ``IncrementalEdgeCache``: per-file import-edge cache keyed by POSIX relative path
  and validated by ``(mtime_ns, size_bytes, sha256_hex)``.
- ``resolve_conflict_cone_s0_binary`` / ``_invoke_conflict_cone_s0``: fail-closed
  JSON IPC transport to the compiled Blood S0 ``conflict_cone_s0`` binary.
- ``shatter_disjoint_waves_python`` / ``shatter_disjoint_waves_ipc``: deterministic
  Union-Find disjoint wave partitioner mirroring ``conflict_cone_ipc.blood``.
- ``find_transitive_overlaps_python`` / ``find_transitive_overlaps_ipc``: BFS
  reverse-dependency cross-lane overlap detector mirroring ``conflict_cone_ipc.blood``
  with automatic parity verification against the Python reference.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections import defaultdict, deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.blood_s0_fastpath import (
    load_ops_cache_json,
    save_ops_cache_json,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

EDGE_CACHE_SCHEMA_VERSION = "1.0"
EDGE_CACHE_FILENAME = "conflict_cone_ipc_edge_cache.json"

_MEM_EDGE_CACHE_LOCK = threading.Lock()
_MEM_EDGE_CACHES: dict[str, dict[str, dict[str, Any]]] = {}


def compute_file_sha256(path: Path, *, max_bytes: int = 2_000_000) -> str:
    """Return lowercase SHA-256 hex digest for ``path`` (empty string on read error)."""
    hasher = hashlib.sha256()
    remaining = max_bytes
    try:
        with open(path, "rb") as fh:
            while remaining > 0:
                chunk = fh.read(min(65_536, remaining))
                if not chunk:
                    break
                hasher.update(chunk)
                remaining -= len(chunk)
    except OSError:
        return ""
    return hasher.hexdigest()


class IncrementalEdgeCache:
    """Thread-safe incremental import-edge cache validated by mtime, size, and SHA-256."""

    def __init__(self, repo_root: Path, *, persist: bool = True) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.persist = persist
        self._key = str(self.repo_root)
        self.hits = 0
        self.misses = 0
        with _MEM_EDGE_CACHE_LOCK:
            existing = _MEM_EDGE_CACHES.get(self._key)
            if existing is not None:
                self._entries: dict[str, dict[str, Any]] = dict(existing)
            else:
                self._entries = {}
        if not self._entries and self.persist:
            disk = load_ops_cache_json(self.repo_root, EDGE_CACHE_FILENAME)
            if isinstance(disk, dict) and isinstance(disk.get("entries"), dict):
                self._entries = {
                    str(k): dict(v)
                    for k, v in disk["entries"].items()
                    if isinstance(v, dict)
                }

    def lookup(
        self,
        rel_path: str,
        mtime_ns: int,
        size_bytes: int,
        sha256_hex: str,
    ) -> list[str] | None:
        """Return cached sorted target imports if mtime, size, and SHA-256 match."""
        entry = self._entries.get(rel_path)
        if (
            isinstance(entry, dict)
            and entry.get("mtime_ns") == mtime_ns
            and entry.get("size_bytes") == size_bytes
            and entry.get("sha256_hex") == sha256_hex
            and isinstance(entry.get("imports"), list)
        ):
            self.hits += 1
            return list(entry["imports"])
        self.misses += 1
        return None

    def upsert(
        self,
        rel_path: str,
        mtime_ns: int,
        size_bytes: int,
        sha256_hex: str,
        imports: Sequence[str],
    ) -> None:
        """Store or replace cached target imports for ``rel_path``."""
        self._entries[rel_path] = {
            "rel_path": rel_path,
            "mtime_ns": int(mtime_ns),
            "size_bytes": int(size_bytes),
            "sha256_hex": str(sha256_hex),
            "imports": sorted({str(t) for t in imports if str(t)}),
        }

    def save(self) -> None:
        """Persist updated entries to memory and ``.ops/.cache/``."""
        with _MEM_EDGE_CACHE_LOCK:
            _MEM_EDGE_CACHES[self._key] = dict(self._entries)
        if self.persist:
            save_ops_cache_json(
                self.repo_root,
                EDGE_CACHE_FILENAME,
                {
                    "schema_version": EDGE_CACHE_SCHEMA_VERSION,
                    "repo_root": self._key,
                    "entries": self._entries,
                },
            )


def build_incremental_edge_cache_key(
    file_records: Sequence[tuple[str, int, int, str]],
) -> str:
    """Compute a deterministic SHA-256 cache digest from ``(rel, mtime_ns, size, sha256)``."""
    hasher = hashlib.sha256()
    for rel, mtime_ns, size_bytes, sha256_hex in sorted(file_records):
        hasher.update(
            f"{rel}\0{mtime_ns}\0{size_bytes}\0{sha256_hex}\n".encode(
                "utf-8", errors="replace"
            )
        )
    return hasher.hexdigest()


# ---------------------------------------------------------------------------
# Blood S0 native binary resolution & JSON IPC
# ---------------------------------------------------------------------------


def resolve_conflict_cone_s0_binary(repo_root: str | Path | None = None) -> Path | None:
    """Resolve the compiled Blood S0 ``conflict_cone_s0`` binary if present."""
    env_bin = str(os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_BIN") or "").strip()
    if env_bin:
        candidate = Path(env_bin)
        if candidate.is_file():
            return candidate

    exe_names = (
        ("conflict_cone_s0.exe", "conflict_cone_s0")
        if os.name == "nt"
        else ("conflict_cone_s0", "conflict_cone_s0.exe")
    )

    search_roots: list[Path] = []
    if repo_root is not None:
        search_roots.append(Path(repo_root).resolve())
    pkg_root = Path(__file__).resolve().parents[2]
    if pkg_root not in search_roots:
        search_roots.append(pkg_root)

    for root in search_roots:
        crate_dir = root / "fractalpus-native" / "conflict_cone_s0"
        for base_dir in (crate_dir / "build", crate_dir):
            for name in exe_names:
                candidate = base_dir / name
                if candidate.is_file():
                    return candidate
    return None


def _invoke_conflict_cone_s0(
    payload: dict[str, Any],
    repo_root: Path | None = None,
    timeout_s: float = 5.0,
) -> dict[str, Any] | None:
    """Invoke the ``conflict_cone_s0`` Blood S0 binary over stdin/stdout JSON."""
    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") == "1":
        return None
    binary = resolve_conflict_cone_s0_binary(repo_root)
    if binary is None:
        return None
    try:
        proc = subprocess.run(
            [str(binary)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    stdout = (proc.stdout or "").strip()
    if not stdout:
        return None
    try:
        parsed = json.loads(stdout)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


# ---------------------------------------------------------------------------
# Deterministic Union-Find Disjoint Wave Shatter (mirrors conflict_cone_ipc.blood)
# ---------------------------------------------------------------------------


def shatter_disjoint_waves_python(
    files: Sequence[str],
    edges: Sequence[tuple[str, str]],
    *,
    cache_hits: int = 0,
    cache_misses: int = 0,
) -> dict[str, Any]:
    """Reference deterministic Union-Find wave partitioner (byte-for-byte parity target)."""
    sorted_files = sorted({str(f) for f in files if str(f)})
    idx_map = {f: i for i, f in enumerate(sorted_files)}
    parent = list(range(len(sorted_files)))

    def _find(x: int) -> int:
        cur = x
        while parent[cur] != cur:
            cur = parent[cur]
        return cur

    def _union(a: int, b: int) -> None:
        ra = _find(a)
        rb = _find(b)
        if ra == rb:
            return
        if ra < rb:
            parent[rb] = ra
        else:
            parent[ra] = rb

    for src, dst in edges:
        si = idx_map.get(str(src))
        di = idx_map.get(str(dst))
        if si is not None and di is not None:
            _union(si, di)

    root_to_group: dict[int, int] = {}
    groups: list[list[str]] = []
    for i, f in enumerate(sorted_files):
        r = _find(i)
        g_idx = root_to_group.get(r)
        if g_idx is None:
            g_idx = len(groups)
            root_to_group[r] = g_idx
            groups.append([f])
        else:
            groups[g_idx].append(f)

    partitions = [
        {"wave_id": f"wave-{gi}", "files": list(g)}
        for gi, g in enumerate(groups)
    ]

    seen: set[str] = set()
    disjoint = True
    for p in partitions:
        for f in p["files"]:
            if f in seen:
                disjoint = False
            else:
                seen.add(f)

    return {
        "schema_version": EDGE_CACHE_SCHEMA_VERSION,
        "cache_hits": int(cache_hits),
        "cache_misses": int(cache_misses),
        "file_count": len(sorted_files),
        "partition_count": len(partitions),
        "disjoint_verified": disjoint,
        "partitions": partitions,
    }


def shatter_disjoint_waves_ipc(
    files: Sequence[str],
    edges: Sequence[tuple[str, str]],
    *,
    repo_root: Path | None = None,
    cache_hits: int = 0,
    cache_misses: int = 0,
    verify_parity: bool = True,
) -> dict[str, Any]:
    """Run disjoint wave shatter via native IPC bridge with automatic parity verification.

    Falls back fail-closed to the Python reference when the native binary is absent,
    disabled, errors, or reports non-identical partitions.
    """
    t0 = time.perf_counter()
    py_ref = shatter_disjoint_waves_python(
        files,
        edges,
        cache_hits=cache_hits,
        cache_misses=cache_misses,
    )
    used_native = False
    parity_verified = True
    fallback_reason = ""
    result = py_ref

    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") == "1":
        fallback_reason = "disabled_by_env"
    else:
        native_resp = _invoke_conflict_cone_s0(
            {
                "op": "shatter_waves",
                "files": sorted({str(f) for f in files if str(f)}),
                "edges": [
                    {"source_file": str(s), "target_file": str(t), "edge_type": "import"}
                    for s, t in edges
                ],
                "cache_hits": int(cache_hits),
                "cache_misses": int(cache_misses),
            },
            repo_root=repo_root,
        )
        if native_resp is None or native_resp.get("ok") is not True:
            fallback_reason = (
                "native_binary_unavailable"
                if resolve_conflict_cone_s0_binary(repo_root) is None
                else "native_ipc_error"
            )
        elif not isinstance(native_resp.get("partitions"), list):
            fallback_reason = "native_invalid_schema"
        else:
            native_partitions = native_resp["partitions"]
            if verify_parity:
                parity_verified = native_partitions == py_ref["partitions"]
            if parity_verified:
                used_native = True
                result = {
                    **py_ref,
                    "partitions": native_partitions,
                    "partition_count": len(native_partitions),
                    "disjoint_verified": bool(
                        native_resp.get("disjoint_verified", py_ref["disjoint_verified"])
                    ),
                }
            else:
                fallback_reason = "parity_mismatch"

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return {
        **result,
        "engine": "blood_ipc" if used_native else "python_fallback",
        "used_native": used_native,
        "verdict_verified_parity": parity_verified,
        "fallback_reason": fallback_reason,
        "elapsed_ms": elapsed_ms,
    }


# ---------------------------------------------------------------------------
# Transitive Conflict-Cone Overlap Detector (mirrors conflict_cone_ipc.blood)
# ---------------------------------------------------------------------------


def find_transitive_overlaps_python(
    lanes: Sequence[Mapping[str, Any]],
    edges: Sequence[tuple[str, str] | Mapping[str, Any]],
    *,
    max_depth: int = 3,
) -> list[dict[str, Any]]:
    """Reference BFS reverse-dependency cross-lane overlap detector."""
    file_to_lanes: dict[str, list[str]] = defaultdict(list)
    norm_lanes: list[tuple[str, list[str]]] = []
    for lane in lanes:
        lid = str(lane.get("lane") or lane.get("lane_id") or lane.get("slot") or "")
        lfiles = sorted({str(f) for f in (lane.get("files") or ()) if str(f)})
        norm_lanes.append((lid, lfiles))
        for f in lfiles:
            file_to_lanes[f].append(lid)

    rev_adj: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for edge in edges:
        if isinstance(edge, Mapping):
            src = str(edge.get("source_file") or "")
            tgt = str(edge.get("target_file") or "")
            etype = str(edge.get("edge_type") or "import")
        else:
            src, tgt = str(edge[0]), str(edge[1])
            etype = "import"
        if src and tgt:
            rev_adj[tgt].append((src, etype))

    overlaps: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str, int]] = set()

    for lid, sorted_owned in norm_lanes:
        owned = set(sorted_owned)
        visited_depth: dict[str, int] = {}
        queue: deque[tuple[str, int, str, str]] = deque()
        for origin in sorted_owned:
            for src, etype in rev_adj.get(origin, ()):
                if src in owned or src in visited_depth:
                    continue
                visited_depth[src] = 1
                queue.append((src, 1, origin, etype))

        while queue:
            curr, depth, origin, etype = queue.popleft()
            for other_lane in file_to_lanes.get(curr, ()):
                if other_lane == lid:
                    continue
                key = (lid, other_lane, curr, origin, depth)
                if key not in seen_keys:
                    seen_keys.add(key)
                    overlaps.append(
                        {
                            "from_lane": lid,
                            "to_lane": other_lane,
                            "source_file": curr,
                            "target_file": origin,
                            "depth": depth,
                            "edge_type": etype if depth == 1 else f"transitive_{etype}",
                        }
                    )
            if depth < max_depth:
                for nxt, _netype in rev_adj.get(curr, ()):
                    if nxt in owned or nxt in visited_depth:
                        continue
                    nd = depth + 1
                    visited_depth[nxt] = nd
                    queue.append((nxt, nd, origin, etype))

    return overlaps


def find_transitive_overlaps_ipc(
    lanes: Sequence[Mapping[str, Any]],
    edges: Sequence[tuple[str, str] | Mapping[str, Any]],
    *,
    max_depth: int = 3,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run transitive overlap detection with optional native IPC + parity check."""
    py_overlaps = find_transitive_overlaps_python(lanes, edges, max_depth=max_depth)
    used_native = False
    parity_verified = True
    fallback_reason = ""

    if os.environ.get("FRACTALPUS_CONFLICT_CONE_S0_DISABLE") == "1":
        fallback_reason = "disabled_by_env"
    else:
        norm_edges: list[dict[str, str]] = []
        for edge in edges:
            if isinstance(edge, Mapping):
                norm_edges.append(
                    {
                        "source_file": str(edge.get("source_file") or ""),
                        "target_file": str(edge.get("target_file") or ""),
                        "edge_type": str(edge.get("edge_type") or "import"),
                    }
                )
            else:
                norm_edges.append(
                    {
                        "source_file": str(edge[0]),
                        "target_file": str(edge[1]),
                        "edge_type": "import",
                    }
                )
        native_resp = _invoke_conflict_cone_s0(
            {
                "op": "transitive_overlaps",
                "lanes": [
                    {
                        "lane_id": str(
                            ln.get("lane") or ln.get("lane_id") or ln.get("slot") or ""
                        ),
                        "files": sorted({str(f) for f in (ln.get("files") or ()) if str(f)}),
                    }
                    for ln in lanes
                ],
                "edges": norm_edges,
                "max_depth": int(max_depth),
            },
            repo_root=repo_root,
        )
        if native_resp is None or native_resp.get("ok") is not True:
            fallback_reason = (
                "native_binary_unavailable"
                if resolve_conflict_cone_s0_binary(repo_root) is None
                else "native_ipc_error"
            )
        elif isinstance(native_resp.get("overlaps"), list):
            parity_verified = native_resp["overlaps"] == py_overlaps
            if parity_verified:
                used_native = True
            else:
                fallback_reason = "parity_mismatch"
        else:
            fallback_reason = "native_invalid_schema"

    return {
        "overlaps": py_overlaps,
        "engine": "blood_ipc" if used_native else "python_fallback",
        "used_native": used_native,
        "verdict_verified_parity": parity_verified,
        "fallback_reason": fallback_reason,
    }


__all__ = [
    "EDGE_CACHE_FILENAME",
    "EDGE_CACHE_SCHEMA_VERSION",
    "IncrementalEdgeCache",
    "_invoke_conflict_cone_s0",
    "build_incremental_edge_cache_key",
    "compute_file_sha256",
    "find_transitive_overlaps_ipc",
    "find_transitive_overlaps_python",
    "resolve_conflict_cone_s0_binary",
    "shatter_disjoint_waves_ipc",
    "shatter_disjoint_waves_python",
]
