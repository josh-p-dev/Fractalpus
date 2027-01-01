"""Atomic, cross-platform locked L2/L3 delegation state persistence."""

from __future__ import annotations

import hashlib
import json
import os
import random
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from ._context import _SAFE_CID_RE, _T, _extract_caller_id, _hook_envelope
from ._paths import _strip_extended_length_prefix


def _default_l2_state() -> dict[str, Any]:
    return {
        "edited_files": [],
        "concern_buckets": [],
        "l3_delegations": 0,
        "verifier_spawned": False,
        "pending_nudge": False,
        "unbranched_cmd_steps": 0,
        "child_launches": 0,
        "launch_one_calls": 0,
        "subagent_spawns": 0,
    }


def _l2_temp_state_path(payload: dict[str, Any]) -> Path:
    raw_cid = _extract_caller_id(payload)
    if raw_cid:
        safe_id = _hook_envelope.safe_cid(raw_cid)[:64] or "default"
        return Path(tempfile.gettempdir()) / f"fractalpus_topology_l2_{safe_id}.json"
    ws_key = ""
    cwd_val = payload.get("cwd")
    if isinstance(cwd_val, str) and cwd_val.strip():
        ws_key = cwd_val.strip()
    else:
        ws_paths = payload.get("workspacePaths")
        if isinstance(ws_paths, list):
            for item in ws_paths:
                if isinstance(item, str) and item.strip():
                    ws_key = item.strip()
                    break
    if ws_key:
        norm_ws = _strip_extended_length_prefix(ws_key).rstrip("/").lower()
        ws_hash = hashlib.sha256(norm_ws.encode("utf-8")).hexdigest()[:12]
        return Path(tempfile.gettempdir()) / f"fractalpus_topology_l2_default_{ws_hash}.json"
    return Path(tempfile.gettempdir()) / "fractalpus_topology_l2_default.json"


def _l2_state_path(payload: dict[str, Any]) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir.strip():
        return Path(art_dir.strip()) / "scratch" / ".topology_l2_state.json"
    return _l2_temp_state_path(payload)


def _normalize_l2_state(raw: dict[str, Any] | None) -> dict[str, Any]:
    state = _default_l2_state()
    if not isinstance(raw, dict):
        return state
    if isinstance(raw.get("edited_files"), list):
        state["edited_files"] = [str(x) for x in raw["edited_files"] if isinstance(x, str) and x]
    if isinstance(raw.get("concern_buckets"), list):
        state["concern_buckets"] = [str(x) for x in raw["concern_buckets"] if isinstance(x, str) and x]
    for int_key in (
        "l3_delegations",
        "unbranched_cmd_steps",
        "child_launches",
        "launch_one_calls",
        "subagent_spawns",
    ):
        val = raw.get(int_key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            state[int_key] = val
    if isinstance(raw.get("verifier_spawned"), bool):
        state["verifier_spawned"] = raw["verifier_spawned"]
    if isinstance(raw.get("pending_nudge"), bool):
        state["pending_nudge"] = raw["pending_nudge"]
    return state


def _l2_state_freshness_key(state: dict[str, Any], mtime_ns: int) -> tuple[int, int, int, int, int, int]:
    """Rank sidecar candidates so a fresher fallback beats a stale primary."""
    return (
        len(state.get("edited_files") or []),
        int(state.get("l3_delegations") or 0) + int(state.get("child_launches") or 0) + int(state.get("subagent_spawns") or 0),
        int(state.get("unbranched_cmd_steps") or 0) + int(state.get("launch_one_calls") or 0),
        1 if state.get("verifier_spawned") else 0,
        int(mtime_ns),
        1 if state.get("pending_nudge") else 0,
    )


def _load_l2_state(payload: dict[str, Any]) -> dict[str, Any]:
    from .portfolio_pulse import _read_json_dict_quiet
    primary = _l2_state_path(payload)
    candidates: list[Path] = [primary]
    temp_path = _l2_temp_state_path(payload)
    if temp_path != primary and _extract_caller_id(payload):
        candidates.append(temp_path)

    best_state: dict[str, Any] | None = None
    best_key: tuple[int, int, int, int, int, int] | None = None
    for cand in candidates:
        try:
            if not cand.is_file():
                continue
            raw = _read_json_dict_quiet(cand)
            if raw is None:
                continue
            mtime_ns = cand.stat().st_mtime_ns
        except OSError:
            continue
        norm = _normalize_l2_state(raw)
        key = _l2_state_freshness_key(norm, mtime_ns)
        if best_key is None or key > best_key:
            best_key = key
            best_state = norm

    return best_state if best_state is not None else _default_l2_state()


def _ensure_lock_path(path: Path) -> Path:
    """Return ``path`` unchanged if it already ends with ``.lock`` (case-insensitive)."""
    if path.name.lower().endswith(".lock"):
        return path
    return path.parent / f"{path.name}.lock"


def _l2_state_lock_path(payload: dict[str, Any]) -> Path:
    primary = _l2_state_path(payload)
    return _ensure_lock_path(primary)


@contextmanager
def _l2_state_lock(lock_path: Path, timeout_s: float = 2.0) -> Iterator[None]:
    """Cross-process bounded file lock (msvcrt on Windows, fcntl on POSIX); fails closed on timeout."""
    fh = None
    locked = False
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + max(0.05, float(timeout_s))
        delay = 0.005
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    if fh is None:
                        fh = open(lock_path, "a+b")
                    fh.seek(0, os.SEEK_END)
                    if fh.tell() == 0:
                        fh.write(b"\0")
                        fh.flush()
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except (PermissionError, OSError):
                    if fh is not None:
                        try:
                            fh.close()
                        except (PermissionError, OSError):
                            pass
                        fh = None
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(delay * random.uniform(0.5, 1.5))
                    delay = min(0.05, delay * 1.5)
        else:
            import fcntl

            while True:
                try:
                    if fh is None:
                        fh = open(lock_path, "a+b")
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (PermissionError, OSError):
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(delay * random.uniform(0.5, 1.5))
                    delay = min(0.05, delay * 1.5)
        if not locked:
            raise TimeoutError(f"Timed out acquiring topology state lock: {lock_path}")
        yield
    finally:
        if fh is not None:
            if locked:
                try:
                    if os.name == "nt":
                        import msvcrt

                        fh.seek(0)
                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except (PermissionError, OSError):
                    pass
            try:
                fh.close()
            except (PermissionError, OSError):
                pass


def _atomic_write_json(path: Path, data: dict[str, Any], *, max_attempts: int = 8) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".topo_l2_", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        last_err: OSError | None = None
        for attempt in range(max(1, int(max_attempts))):
            try:
                os.replace(tmp_path, path)
                return
            except (PermissionError, OSError) as exc:
                last_err = exc
                if attempt + 1 >= max_attempts:
                    raise
                time.sleep(min(0.05, 0.005 * (attempt + 1)))
        if last_err is not None:
            raise last_err
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _save_l2_state(payload: dict[str, Any], state: dict[str, Any]) -> None:
    primary = _l2_state_path(payload)
    try:
        _atomic_write_json(primary, state)
        return
    except OSError:
        temp_path = _l2_temp_state_path(payload)
        if temp_path != primary:
            try:
                _atomic_write_json(temp_path, state)
            except OSError:
                pass


def _modify_l2_state(
    payload: dict[str, Any],
    mutator: Callable[[dict[str, Any]], tuple[bool, _T]],
) -> tuple[dict[str, Any], _T]:
    """Perform a cross-process locked read-modify-write cycle on L2 sidecar state."""
    primary_lock = _l2_state_lock_path(payload)
    try:
        primary_lock.parent.mkdir(parents=True, exist_ok=True)
        lock_path = primary_lock
    except OSError:
        temp_path = _l2_temp_state_path(payload)
        lock_path = _ensure_lock_path(temp_path)
    with _l2_state_lock(lock_path):
        state = _load_l2_state(payload)
        should_save, result = mutator(state)
        if should_save:
            _save_l2_state(payload, state)
        return state, result
