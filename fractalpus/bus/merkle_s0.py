"""Pure-stdlib Stage-0 Merkle provenance chain, lease store, and fast shatter graph."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import subprocess
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

MERKLE_SCHEMA_VERSION = "MerkleProvenanceV1"
BUS_STATE_SCHEMA_VERSION = "BusStateLeaseV1"
SHATTER_S0_SCHEMA_VERSION = "ShatterGraphS0V1"

VALID_BUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"claimed", "in_progress", "retired", "failed"}),
    "claimed": frozenset({"in_progress", "pending", "failed", "retired"}),
    "in_progress": frozenset({"in_review", "completed", "failed", "retired"}),
    "in_review": frozenset({"completed", "in_progress", "failed", "retired"}),
    "completed": frozenset({"retired"}),
    "failed": frozenset({"pending", "retired"}),
    "retired": frozenset(),
}

_GENESIS_HASH = "0" * 64
_KEYED_LOCKS_GUARD = threading.Lock()
_KEYED_LOCKS: dict[str, threading.RLock] = {}

_PY_FROM_IMPORT_RE = re.compile(r"^\s*from\s+(\.*[\w.]*)\s+import\s+", re.MULTILINE)
_PY_IMPORT_RE = re.compile(r"^\s*import\s+([\w.,\s]+)", re.MULTILINE)
_JS_IMPORT_RE = re.compile(
    r"""(?:import|export)\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]|require\(\s*['"]([^'"]+)['"]\s*\)"""
)


def canonical_json(obj: Any) -> str:
    """Serialize *obj* deterministically as compact UTF-8 JSON."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def sha256_hex(data: str | bytes) -> str:
    """Return the lowercase SHA-256 hex digest of *data*."""
    raw = data.encode("utf-8") if isinstance(data, str) else data
    return hashlib.sha256(raw).hexdigest()


def compute_merkle_root(leaves: Sequence[str]) -> str:
    """Compute a binary SHA-256 Merkle root, duplicating odd leaves."""
    if not leaves:
        return sha256_hex(b"")
    level = [sha256_hex(str(leaf)) for leaf in leaves]
    while len(level) > 1:
        next_level: list[str] = []
        for idx in range(0, len(level), 2):
            left = level[idx]
            right = level[idx + 1] if idx + 1 < len(level) else left
            next_level.append(sha256_hex(f"{left}{right}"))
        level = next_level
    return level[0]


def _get_thread_lock(lock_path: Path) -> threading.RLock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _KEYED_LOCKS_GUARD:
        lock = _KEYED_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _KEYED_LOCKS[key] = lock
        return lock


@contextmanager
def _sidecar_file_lock(lock_path: Path, *, timeout_seconds: float = 30.0) -> Iterator[None]:
    """Acquire both an in-process keyed RLock and a cross-process OS file lock."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _get_thread_lock(lock_path)
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    with tlock:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
        try:
            if os.name == "nt":
                import msvcrt

                while True:
                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.005)
            else:
                import fcntl

                while True:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise TimeoutError(f"Timed out acquiring lock: {lock_path}")
                        time.sleep(0.005)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    try:
                        os.lseek(fd, 0, os.SEEK_SET)
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    except OSError:
                        pass
                else:
                    import fcntl

                    try:
                        fcntl.flock(fd, fcntl.LOCK_UN)
                    except OSError:
                        pass
        finally:
            os.close(fd)


def _atomic_write_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _norm_rel_path(raw: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return ""
    norm = posixpath.normpath(text)
    if norm == ".":
        return ""
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def probe_native_blood_s0(binary_path: str | Path | None = None) -> dict[str, Any]:
    """Honestly probe whether a compiled ``bus_s0`` native binary exists and responds to ``health``."""
    candidates: list[Path] = []
    if binary_path is not None:
        candidates.append(Path(binary_path))
    else:
        env_bin = str(os.environ.get("FRACTALPUS_NATIVE_BUS_S0_BIN", "") or "").strip()
        if env_bin:
            candidates.append(Path(env_bin))
        repo_root = Path(__file__).resolve().parents[2]
        exe = "bus_s0.exe" if os.name == "nt" else "bus_s0"
        candidates.extend(
            [
                repo_root / "fractalpus-native" / "target" / "release" / exe,
                repo_root / "fractalpus-native" / "target" / "debug" / exe,
            ]
        )

    for cand in candidates:
        if not cand.is_file():
            continue
        try:
            proc = subprocess.run(
                [str(cand), "health"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                payload: Any = None
                try:
                    payload = json.loads(proc.stdout.strip()) if proc.stdout.strip() else {}
                except ValueError:
                    payload = {"raw": proc.stdout.strip()}
                return {
                    "ok": True,
                    "available": True,
                    "engine": "native_rust_s0",
                    "binary_path": str(cand),
                    "health": payload,
                    "error": "",
                }
            return {
                "ok": False,
                "available": False,
                "engine": "python_s0",
                "binary_path": str(cand),
                "health": None,
                "error": f"health check exited with {proc.returncode}: {proc.stderr.strip()}",
            }
        except (OSError, subprocess.SubprocessError) as exc:
            return {
                "ok": False,
                "available": False,
                "engine": "python_s0",
                "binary_path": str(cand),
                "health": None,
                "error": str(exc),
            }

    return {
        "ok": True,
        "available": False,
        "engine": "python_s0",
        "binary_path": None,
        "health": None,
        "error": "native bus_s0 binary not found",
    }


def verify_lanes_disjoint_s0(lanes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Verify that lanes have disjoint file/glob ownership."""
    overlaps: list[dict[str, Any]] = []
    file_owners: dict[str, list[str]] = {}
    seen_slots: set[str] = set()

    for idx, lane in enumerate(lanes, start=1):
        slot = str(lane.get("slot") or lane.get("id") or f"lane-{idx}").strip()
        folded_slot = slot.casefold()
        if folded_slot in seen_slots:
            overlaps.append({"type": "duplicate_slot", "slot": slot})
        else:
            seen_slots.add(folded_slot)

        raw_items = list(lane.get("files") or ())
        if not raw_items:
            raw_items = list(lane.get("owned_globs") or ())
        seen_in_lane: set[str] = set()
        for item in raw_items:
            norm = _norm_rel_path(str(item))
            if not norm:
                continue
            key = norm.casefold()
            if key in seen_in_lane:
                continue
            seen_in_lane.add(key)
            file_owners.setdefault(key, []).append(slot)

    for path_key in sorted(file_owners):
        owners = sorted(set(file_owners[path_key]))
        if len(owners) > 1:
            overlaps.append({"type": "file_overlap", "path": path_key, "lanes": owners})

    disjoint = len(overlaps) == 0
    return {
        "ok": disjoint,
        "disjoint_verified": disjoint,
        "overlap_count": len(overlaps),
        "overlaps": overlaps,
    }


def extract_fast_import_edges(
    repo_root: str | Path,
    rel_files: Sequence[str],
) -> list[tuple[str, str]]:
    """Build a fast regex-based Python and JS/TS import edge list without subprocesses."""
    root = Path(repo_root).resolve()
    norm_files = sorted({_norm_rel_path(f) for f in rel_files if _norm_rel_path(f)})
    file_set = set(norm_files)

    py_module_map: dict[str, str] = {}
    for rel in norm_files:
        if rel.endswith(".py"):
            if rel.endswith("/__init__.py"):
                mod = rel[: -len("/__init__.py")].replace("/", ".")
            else:
                mod = rel[:-3].replace("/", ".")
            py_module_map[mod] = rel

    edges: set[tuple[str, str]] = set()
    for rel in norm_files:
        full_path = root / rel
        if not full_path.is_file():
            continue
        try:
            text = full_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        if rel.endswith(".py"):
            pkg_parts = rel.split("/")[:-1]
            for match in _PY_FROM_IMPORT_RE.finditer(text):
                spec = match.group(1)
                if spec.startswith("."):
                    dots = len(spec) - len(spec.lstrip("."))
                    remainder = spec.lstrip(".")
                    up = dots - 1
                    base = pkg_parts[: len(pkg_parts) - up] if up <= len(pkg_parts) else []
                    target_mod = ".".join(base + ([remainder] if remainder else []))
                else:
                    target_mod = spec
                dst = py_module_map.get(target_mod)
                if dst and dst != rel:
                    edges.add((rel, dst))
            for match in _PY_IMPORT_RE.finditer(text):
                for part in match.group(1).split(","):
                    mod = part.strip().split(" as ")[0].strip()
                    dst = py_module_map.get(mod)
                    if dst and dst != rel:
                        edges.add((rel, dst))
        elif rel.endswith((".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")):
            parent = posixpath.dirname(rel)
            for match in _JS_IMPORT_RE.finditer(text):
                spec = match.group(1) or match.group(2) or ""
                if not spec.startswith("."):
                    continue
                base = posixpath.normpath(posixpath.join(parent, spec))
                candidates = [
                    base,
                    *(f"{base}{ext}" for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")),
                    *(f"{base}/index{ext}" for ext in (".ts", ".tsx", ".js", ".jsx")),
                ]
                for cand in candidates:
                    cand_norm = _norm_rel_path(cand)
                    if cand_norm in file_set and cand_norm != rel:
                        edges.add((rel, cand_norm))
                        break

    return sorted(edges)


def _compute_wave_levels(
    nodes: Sequence[str],
    edges: Sequence[tuple[str, str]],
) -> dict[str, int]:
    node_set = set(nodes)
    indeg: dict[str, int] = {n: 0 for n in nodes}
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for src, dst in edges:
        if src in node_set and dst in node_set and src != dst:
            # dst must precede src
            adj[dst].append(src)
            indeg[src] += 1

    queue: deque[str] = deque(sorted(n for n, d in indeg.items() if d == 0))
    levels: dict[str, int] = {n: 0 for n in queue}
    while queue:
        cur = queue.popleft()
        for nxt in adj[cur]:
            indeg[nxt] -= 1
            cand_level = levels[cur] + 1
            if cand_level > levels.get(nxt, 0):
                levels[nxt] = cand_level
            if indeg[nxt] == 0:
                queue.append(nxt)

    for n in nodes:
        levels.setdefault(n, 0)
    return levels


def shatter_graph_s0(
    files: Sequence[str],
    *,
    edges: Sequence[tuple[str, str]] | None = None,
    repo_root: str | Path | None = None,
    prefer_native: bool = False,
) -> dict[str, Any]:
    """Partition *files* into disjoint lanes using Union-Find connected components."""
    t0 = time.perf_counter()
    used_native = False
    engine = "python_s0"

    if prefer_native:
        probe = probe_native_blood_s0()
        # Keep honest transparent fallback unless a native shatter call is implemented.
        if probe.get("available"):
            engine = "python_s0"

    norm_files = sorted({_norm_rel_path(f) for f in files if _norm_rel_path(f)})
    file_set = set(norm_files)

    if edges is not None:
        norm_edges = sorted(
            {
                (_norm_rel_path(s), _norm_rel_path(d))
                for s, d in edges
                if _norm_rel_path(s) in file_set
                and _norm_rel_path(d) in file_set
                and _norm_rel_path(s) != _norm_rel_path(d)
            }
        )
    elif repo_root is not None:
        norm_edges = extract_fast_import_edges(repo_root, norm_files)
    else:
        norm_edges = []

    parent: dict[str, str] = {f: f for f in norm_files}

    def _find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def _union(a: str, b: str) -> None:
        ra, rb = _find(a), _find(b)
        if ra != rb:
            if ra < rb:
                parent[rb] = ra
            else:
                parent[ra] = rb

    for src, dst in norm_edges:
        _union(src, dst)

    comps: dict[str, list[str]] = {}
    for f in norm_files:
        comps.setdefault(_find(f), []).append(f)

    lanes: list[dict[str, Any]] = []
    for idx, root_key in enumerate(sorted(comps), start=1):
        comp_files = sorted(comps[root_key])
        lanes.append(
            {
                "slot": f"lane-{idx}",
                "files": comp_files,
                "owned_globs": list(comp_files),
            }
        )

    disjoint_info = verify_lanes_disjoint_s0(lanes)
    levels_map = _compute_wave_levels(norm_files, norm_edges)
    wave_levels: list[list[str]] = []
    if levels_map:
        max_level = max(levels_map.values())
        wave_levels = [
            sorted(f for f, lvl in levels_map.items() if lvl == target_lvl)
            for target_lvl in range(max_level + 1)
        ]

    leaves = [
        canonical_json({"slot": ln["slot"], "files": ln["files"]})
        for ln in lanes
    ]
    merkle_root = compute_merkle_root(leaves)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

    return {
        "schema_version": SHATTER_S0_SCHEMA_VERSION,
        "ok": bool(disjoint_info["disjoint_verified"]),
        "engine": engine,
        "used_native": used_native,
        "elapsed_ms": elapsed_ms,
        "file_count": len(norm_files),
        "lane_count": len(lanes),
        "disjoint_verified": bool(disjoint_info["disjoint_verified"]),
        "overlap_count": int(disjoint_info["overlap_count"]),
        "overlaps": list(disjoint_info["overlaps"]),
        "lanes": lanes,
        "edges": [list(e) for e in norm_edges],
        "wave_levels": wave_levels,
        "merkle_root": merkle_root,
    }


def _idempotent_lock_path(path: str | Path) -> Path:
    """Return a sidecar `.lock` path without ever double-appending `.lock`."""
    target = Path(path)
    if target.name.lower().endswith(".lock"):
        return target
    return Path(f"{target}.lock")


class MerkleProvenanceChain:
    """Append-only, hash-chained JSONL provenance log with a Merkle root."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.lock_path = _idempotent_lock_path(self.path)

    def _read_entries_unlocked(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        result: list[dict[str, Any]] = []
        raw = self.path.read_text(encoding="utf-8")
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            result.append(json.loads(stripped))
        return result

    def _append_unlocked(
        self,
        event_type: str,
        payload: Any,
        *,
        actor: str = "",
        timestamp_ns: int | None = None,
    ) -> dict[str, Any]:
        existing = self._read_entries_unlocked()
        seq = len(existing)
        prev_hash = existing[-1]["entry_hash"] if existing else _GENESIS_HASH
        ts_ns = time.time_ns() if timestamp_ns is None else int(timestamp_ns)
        payload_hash = sha256_hex(canonical_json(payload))
        body = {
            "schema_version": MERKLE_SCHEMA_VERSION,
            "seq": seq,
            "prev_hash": prev_hash,
            "event_type": str(event_type),
            "actor": str(actor),
            "timestamp_ns": ts_ns,
            "payload_hash": payload_hash,
            "payload": payload,
        }
        entry_hash = sha256_hex(canonical_json(body))
        record = {**body, "entry_hash": entry_hash}
        all_hashes = [e["entry_hash"] for e in existing] + [entry_hash]
        mroot = compute_merkle_root(all_hashes)

        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(canonical_json(record) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

        return {
            "schema_version": MERKLE_SCHEMA_VERSION,
            "seq": seq,
            "prev_hash": prev_hash,
            "event_type": str(event_type),
            "actor": str(actor),
            "timestamp_ns": ts_ns,
            "payload_hash": payload_hash,
            "entry_hash": entry_hash,
            "merkle_root": mroot,
        }

    def append(
        self,
        event_type: str,
        payload: Any,
        *,
        actor: str = "",
        timestamp_ns: int | None = None,
    ) -> dict[str, Any]:
        with _sidecar_file_lock(self.lock_path):
            return self._append_unlocked(
                event_type,
                payload,
                actor=actor,
                timestamp_ns=timestamp_ns,
            )

    def entries(self) -> list[dict[str, Any]]:
        with _sidecar_file_lock(self.lock_path):
            return self._read_entries_unlocked()

    def merkle_root(self) -> str:
        with _sidecar_file_lock(self.lock_path):
            items = self._read_entries_unlocked()
            return compute_merkle_root([str(e.get("entry_hash", "")) for e in items])

    def verify(self) -> dict[str, Any]:
        with _sidecar_file_lock(self.lock_path):
            errors: list[str] = []
            try:
                items = self._read_entries_unlocked()
            except (OSError, ValueError, TypeError) as exc:
                return {
                    "ok": False,
                    "valid": False,
                    "length": 0,
                    "merkle_root": compute_merkle_root([]),
                    "head_hash": _GENESIS_HASH,
                    "errors": [f"read_error: {exc}"],
                    "engine": "python_s0",
                }

            prev_expected = _GENESIS_HASH
            entry_hashes: list[str] = []
            for idx, item in enumerate(items):
                if not isinstance(item, dict):
                    errors.append(f"seq {idx}: entry is not a JSON object")
                    continue
                if item.get("seq") != idx:
                    errors.append(f"seq {idx}: expected seq={idx}, got {item.get('seq')!r}")
                if item.get("prev_hash") != prev_expected:
                    errors.append(f"seq {idx}: prev_hash mismatch")
                body = {k: v for k, v in item.items() if k != "entry_hash"}
                expected_hash = sha256_hex(canonical_json(body))
                actual_hash = str(item.get("entry_hash") or "")
                if actual_hash != expected_hash:
                    errors.append(f"seq {idx}: entry_hash mismatch")
                prev_expected = actual_hash
                entry_hashes.append(actual_hash)

            valid = len(errors) == 0
            return {
                "ok": valid,
                "valid": valid,
                "length": len(items),
                "merkle_root": compute_merkle_root(entry_hashes),
                "head_hash": entry_hashes[-1] if entry_hashes else _GENESIS_HASH,
                "errors": errors,
                "engine": "python_s0",
            }


class BusStateStore:
    """Thread-safe and cross-process-safe bus state machine and fencing-token lease store."""

    def __init__(
        self,
        path: str | Path,
        *,
        merkle_path: str | Path | None = None,
    ) -> None:
        self.path = Path(path)
        self.merkle_path = Path(merkle_path) if merkle_path is not None else Path(f"{self.path}.merkle.jsonl")
        self.lock_path = _idempotent_lock_path(self.path)
        self.chain = MerkleProvenanceChain(self.merkle_path)

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "slots": {},
                "leases": {},
            }
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "slots": {},
                "leases": {},
            }
        data.setdefault("schema_version", BUS_STATE_SCHEMA_VERSION)
        data.setdefault("slots", {})
        data.setdefault("leases", {})
        return data

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        _atomic_write_text(self.path, json.dumps(data, indent=2, sort_keys=True) + "\n")

    def transition(
        self,
        slot: str,
        next_state: str,
        *,
        holder: str = "",
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        slot_key = str(slot)
        target = str(next_state)
        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            slots = data["slots"]
            current = slots.get(slot_key)
            prev_state: str | None = str(current["state"]) if isinstance(current, dict) else None
            prev_version = int(current.get("version", 0)) if isinstance(current, dict) else 0

            if target not in VALID_BUS_TRANSITIONS:
                return {
                    "ok": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "slot": slot_key,
                    "prev_state": prev_state,
                    "state": prev_state or "",
                    "holder": str(holder),
                    "version": prev_version,
                    "merkle_root": self.chain.merkle_root(),
                    "entry_hash": "",
                    "error": f"invalid target state: {target}",
                }

            if prev_state is not None and target not in VALID_BUS_TRANSITIONS.get(prev_state, frozenset()):
                return {
                    "ok": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "slot": slot_key,
                    "prev_state": prev_state,
                    "state": prev_state,
                    "holder": str(current.get("holder", "")),
                    "version": prev_version,
                    "merkle_root": self.chain.merkle_root(),
                    "entry_hash": "",
                    "error": f"invalid transition: {prev_state} -> {target}",
                }

            new_version = prev_version + 1
            record = {
                "slot": slot_key,
                "state": target,
                "holder": str(holder),
                "version": new_version,
                "metadata": dict(metadata or {}),
                "updated_ns": time.time_ns(),
            }
            receipt = self.chain._append_unlocked(
                "bus.state.transition",
                {
                    "slot": slot_key,
                    "prev_state": prev_state,
                    "state": target,
                    "holder": str(holder),
                    "version": new_version,
                    "metadata": dict(metadata or {}),
                },
                actor=str(holder),
            )
            slots[slot_key] = record
            self._save_unlocked(data)
            return {
                "ok": True,
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "slot": slot_key,
                "prev_state": prev_state,
                "state": target,
                "holder": str(holder),
                "version": new_version,
                "merkle_root": receipt["merkle_root"],
                "entry_hash": receipt["entry_hash"],
                "error": "",
            }

    def acquire_lease(
        self,
        resource: str,
        holder: str,
        *,
        ttl_seconds: float = 300.0,
        now_ns: int | None = None,
    ) -> dict[str, Any]:
        res_key = str(resource)
        holder_str = str(holder)
        cur_ns = time.time_ns() if now_ns is None else int(now_ns)
        ttl_ns = int(max(0.0, float(ttl_seconds)) * 1_000_000_000)

        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            leases = data["leases"]
            existing = leases.get(res_key)
            prev_fence = int(existing.get("fence", 0)) if isinstance(existing, dict) else 0
            active = (
                isinstance(existing, dict)
                and bool(existing.get("held", False))
                and int(existing.get("expires_ns", 0)) > cur_ns
            )
            if active and str(existing.get("holder", "")) != holder_str:
                return {
                    "ok": False,
                    "acquired": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "resource": res_key,
                    "holder": str(existing.get("holder", "")),
                    "fence": prev_fence,
                    "expires_ns": int(existing.get("expires_ns", 0)),
                    "merkle_root": self.chain.merkle_root(),
                    "error": f"lease held by {existing.get('holder', '')}",
                }

            new_fence = prev_fence + 1
            expires_ns = cur_ns + ttl_ns
            leases[res_key] = {
                "resource": res_key,
                "holder": holder_str,
                "fence": new_fence,
                "expires_ns": expires_ns,
                "held": True,
                "updated_ns": cur_ns,
            }
            receipt = self.chain._append_unlocked(
                "bus.lease.acquire",
                {
                    "resource": res_key,
                    "holder": holder_str,
                    "fence": new_fence,
                    "expires_ns": expires_ns,
                },
                actor=holder_str,
                timestamp_ns=cur_ns,
            )
            self._save_unlocked(data)
            return {
                "ok": True,
                "acquired": True,
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "resource": res_key,
                "holder": holder_str,
                "fence": new_fence,
                "expires_ns": expires_ns,
                "merkle_root": receipt["merkle_root"],
                "error": "",
            }

    def release_lease(
        self,
        resource: str,
        holder: str,
        *,
        fence: int,
    ) -> dict[str, Any]:
        res_key = str(resource)
        holder_str = str(holder)
        req_fence = int(fence)
        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            leases = data["leases"]
            existing = leases.get(res_key)
            if not isinstance(existing, dict):
                return {
                    "ok": False,
                    "released": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "resource": res_key,
                    "holder": holder_str,
                    "fence": req_fence,
                    "merkle_root": self.chain.merkle_root(),
                    "error": "lease not found",
                }
            cur_fence = int(existing.get("fence", 0))
            cur_holder = str(existing.get("holder", ""))
            if req_fence != cur_fence:
                return {
                    "ok": False,
                    "released": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "resource": res_key,
                    "holder": cur_holder,
                    "fence": cur_fence,
                    "merkle_root": self.chain.merkle_root(),
                    "error": f"stale fence {req_fence} (current {cur_fence})",
                }
            if cur_holder != holder_str:
                return {
                    "ok": False,
                    "released": False,
                    "schema_version": BUS_STATE_SCHEMA_VERSION,
                    "resource": res_key,
                    "holder": cur_holder,
                    "fence": cur_fence,
                    "merkle_root": self.chain.merkle_root(),
                    "error": f"wrong holder {holder_str!r} (held by {cur_holder!r})",
                }

            existing["held"] = False
            existing["expires_ns"] = 0
            existing["updated_ns"] = time.time_ns()
            receipt = self.chain._append_unlocked(
                "bus.lease.release",
                {
                    "resource": res_key,
                    "holder": holder_str,
                    "fence": cur_fence,
                },
                actor=holder_str,
            )
            self._save_unlocked(data)
            return {
                "ok": True,
                "released": True,
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "resource": res_key,
                "holder": holder_str,
                "fence": cur_fence,
                "merkle_root": receipt["merkle_root"],
                "error": "",
            }

    def get_state(self, slot: str) -> dict[str, Any] | None:
        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            rec = data["slots"].get(str(slot))
            return dict(rec) if isinstance(rec, dict) else None

    def get_lease(self, resource: str) -> dict[str, Any] | None:
        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            rec = data["leases"].get(str(resource))
            return dict(rec) if isinstance(rec, dict) else None

    def snapshot(self) -> dict[str, Any]:
        with _sidecar_file_lock(self.lock_path):
            data = self._load_unlocked()
            return {
                "schema_version": BUS_STATE_SCHEMA_VERSION,
                "slots": {k: dict(v) for k, v in data["slots"].items()},
                "leases": {k: dict(v) for k, v in data["leases"].items()},
                "merkle_root": self.chain.merkle_root(),
            }

    def verify_provenance(self) -> dict[str, Any]:
        return self.chain.verify()


__all__ = [
    "BUS_STATE_SCHEMA_VERSION",
    "MERKLE_SCHEMA_VERSION",
    "SHATTER_S0_SCHEMA_VERSION",
    "VALID_BUS_TRANSITIONS",
    "BusStateStore",
    "MerkleProvenanceChain",
    "canonical_json",
    "compute_merkle_root",
    "extract_fast_import_edges",
    "probe_native_blood_s0",
    "sha256_hex",
    "shatter_graph_s0",
    "verify_lanes_disjoint_s0",
]
