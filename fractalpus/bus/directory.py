"""Native Blood S0 bus directory listing with graceful Python fallback."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import threading
import time
from typing import Any

from fractalpus.bus.directory_snapshot_cache import (
    get_directory_snapshot,
    get_forwarding_aliases_snapshot,
    get_shift_card_snapshot,
    invalidate_directory,
    invalidate_path,
    ipc_notify_invalidate,
    ipc_request,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

FORWARDING_ALIASES_FILENAME = ".forwarding_aliases.json"

_ALIAS_LOCKS_GUARD = threading.Lock()
_ALIAS_LOCKS: dict[str, threading.Lock] = {}


def _get_alias_lock(alias_path: pathlib.Path) -> threading.Lock:
    key = str(alias_path.resolve())
    with _ALIAS_LOCKS_GUARD:
        lock = _ALIAS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _ALIAS_LOCKS[key] = lock
        return lock


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {token}")


def find_bus_status_fast_binary(
    repo_root: pathlib.Path | str | None = None,
) -> pathlib.Path | None:
    """Locate the native ``bus_status_fast`` Blood S0 binary if built."""
    root = (
        pathlib.Path(repo_root).resolve()
        if repo_root is not None
        else pathlib.Path(__file__).resolve().parents[2]
    )
    target_dir = root / "fractalpus-native" / "bus_status_fast" / "target"
    for name in ("bus_status_fast.exe", "bus_status_fast"):
        candidate = target_dir / name
        if candidate.is_file():
            return candidate
    return None


def list_bus_directory(
    shifts_dir: pathlib.Path | str,
    *,
    binary_path: pathlib.Path | str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """List shift-card ``.json`` files in ``shifts_dir``.

    Uses the native ``bus_status_fast`` Blood S0 binary when available and
    gracefully falls back to pure Python ``iterdir()`` otherwise.
    When ``use_cache=True`` (default), serves results through the low-contention
    atomic snapshot cache keyed on directory stat signature and generation.
    """
    shifts_path = pathlib.Path(shifts_dir)
    bin_path: pathlib.Path | None = (
        pathlib.Path(binary_path)
        if binary_path is not None
        else find_bus_status_fast_binary()
    )

    def _load() -> dict[str, Any]:
        ipc_resp = ipc_request({"op": "directory", "shifts_dir": str(shifts_path)})
        if isinstance(ipc_resp, dict) and ipc_resp.get("ok") is True:
            result = dict(ipc_resp)
            raw_entries = result.get("entries")
            if isinstance(raw_entries, list):
                filtered = [
                    name
                    for name in raw_entries
                    if isinstance(name, str)
                    and not name.lower().endswith((".staleness", ".staleness.json"))
                ]
                result["entries"] = filtered
                result["count"] = len(filtered)
                result["used_native"] = True
                result["engine"] = str(result.get("engine") or "blood_s0_ipc")
                return result

        if bin_path is not None and bin_path.is_file():
            try:
                proc = subprocess.run(
                    [str(bin_path), "directory", str(shifts_path)],
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout.lstrip("\ufeff"))
                    if isinstance(data, dict) and data.get("ok") is True:
                        result = dict(data)
                        raw_entries = result.get("entries")
                        if isinstance(raw_entries, list):
                            filtered = [
                                name
                                for name in raw_entries
                                if isinstance(name, str)
                                and not name.lower().endswith((".staleness", ".staleness.json"))
                            ]
                            result["entries"] = filtered
                            result["count"] = len(filtered)
                            result["used_native"] = True
                            result["engine"] = "blood_s0"
                            result["binary_path"] = str(bin_path)
                            return result
            except (OSError, subprocess.SubprocessError, ValueError):
                pass

        try:
            with os.scandir(shifts_path) as it:
                entries = sorted(
                    entry.name
                    for entry in it
                    if entry.is_file()
                    and entry.name.endswith(".json")
                    and entry.name != "DONE.json"
                    and not entry.name.startswith(".")
                    and not entry.name.lower().endswith((".staleness", ".staleness.json"))
                )
            exists = True
        except FileNotFoundError:
            exists = False
            entries = []
        except NotADirectoryError:
            exists = False
            entries = []
        except OSError as exc:
            return {
                "ok": False,
                "engine": "python_fallback",
                "used_native": False,
                "exists": True,
                "entries": [],
                "count": 0,
                "error": str(exc),
            }
        return {
            "ok": True,
            "engine": "python_fallback",
            "used_native": False,
            "exists": exists,
            "entries": entries,
            "count": len(entries),
        }

    if not use_cache:
        return _load()
    cache_key = str(bin_path.resolve()) if bin_path is not None else "python_fallback"
    return get_directory_snapshot(shifts_path, _load, cache_key=cache_key)


def read_shift_card_cached(
    card_path: pathlib.Path | str,
    *,
    force_refresh: bool = False,
) -> dict[str, Any] | None:
    """Read a shift-card JSON file through the low-contention snapshot cache."""
    return get_shift_card_snapshot(card_path, force_refresh=force_refresh)


def _atomic_write_json(path: pathlib.Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(tmp_name, path)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.005 * (attempt + 1))
    except BaseException:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def load_forwarding_aliases(
    shifts_dir: pathlib.Path | str,
    *,
    strict: bool = False,
) -> dict[str, str]:
    """Load the ``old_cid -> new_cid`` forwarding alias map from ``shifts_dir``.

    When ``strict=True``, raise ``ValueError`` if the alias file exists but is
    corrupt JSON or not a JSON object (fail-closed for read-modify-write paths).
    """
    alias_path = pathlib.Path(shifts_dir) / FORWARDING_ALIASES_FILENAME

    def _load_aliases() -> dict[str, str]:
        if not alias_path.is_file():
            return {}
        try:
            raw = json.loads(
                alias_path.read_text(encoding="utf-8-sig"),
                parse_constant=_reject_json_constant,
            )
        except (OSError, ValueError) as exc:
            if strict:
                raise ValueError(f"Corrupt forwarding aliases file {alias_path}: {exc}") from exc
            return {}
        if not isinstance(raw, dict):
            if strict:
                raise ValueError(f"Forwarding aliases file {alias_path} must contain a JSON object")
            return {}
        return {
            str(k): str(v)
            for k, v in raw.items()
            if isinstance(k, str) and isinstance(v, str) and k and v
        }

    return get_forwarding_aliases_snapshot(alias_path, _load_aliases, strict=strict)


def register_forwarding_alias(
    shifts_dir: pathlib.Path | str,
    old_cid: str,
    new_cid: str,
) -> dict[str, Any]:
    """Atomically register a ``old_cid -> new_cid`` forwarding alias."""
    if not isinstance(old_cid, str) or not isinstance(new_cid, str) or not old_cid.strip() or not new_cid.strip():
        raise ValueError("old_cid and new_cid must be non-empty strings")
    if old_cid.strip() == new_cid.strip():
        raise ValueError("old_cid and new_cid must differ")
    shifts_path = pathlib.Path(shifts_dir)
    alias_path = shifts_path / FORWARDING_ALIASES_FILENAME
    lock = _get_alias_lock(alias_path)
    with lock:
        aliases = load_forwarding_aliases(shifts_path, strict=True)
        aliases[old_cid] = new_cid
        _atomic_write_json(alias_path, aliases)
        invalidate_path(alias_path)
        ipc_notify_invalidate(kind="alias", shifts_dir=shifts_path, cid=old_cid)
    return {
        "ok": True,
        "old_cid": old_cid,
        "new_cid": new_cid,
        "alias_file": str(alias_path),
    }


def resolve_forwarding_alias(
    shifts_dir: pathlib.Path | str,
    cid: str,
) -> str:
    """Resolve ``cid`` through forwarding aliases with cycle-safe traversal."""
    aliases = load_forwarding_aliases(shifts_dir)
    current = cid
    visited: set[str] = {current}
    while current in aliases:
        nxt = aliases[current]
        if nxt in visited:
            break
        visited.add(nxt)
        current = nxt
    return current


def __getattr__(name: str) -> Any:
    if name == "rotate_shift":
        from fractalpus.bus.rotate_shift import rotate_shift as _rotate_shift

        globals()["rotate_shift"] = _rotate_shift
        return _rotate_shift
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def rotate_shift_and_list(
    shifts_dir: pathlib.Path | str,
    old_cid: str,
    new_cid: str,
    *,
    handoff_capsule: dict[str, Any] | None = None,
    handoff_dir: pathlib.Path | str | None = None,
    new_card_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Rotate ``old_cid`` to ``new_cid`` and return the updated directory snapshot."""
    _rotate_shift = globals().get("rotate_shift")
    if _rotate_shift is None:
        from fractalpus.bus.rotate_shift import rotate_shift as _rotate_shift

        globals()["rotate_shift"] = _rotate_shift
    rotation = _rotate_shift(
        shifts_dir,
        old_cid,
        new_cid,
        handoff_capsule=handoff_capsule,
        handoff_dir=handoff_dir,
        new_card_overrides=new_card_overrides,
    )
    invalidate_directory(shifts_dir)
    ipc_notify_invalidate(kind="directory", shifts_dir=shifts_dir, cid=new_cid)
    directory = list_bus_directory(shifts_dir)
    return {
        "ok": bool(rotation.get("ok")) and bool(directory.get("ok")),
        "rotation": rotation,
        "directory": directory,
    }


__all__ = [
    "FORWARDING_ALIASES_FILENAME",
    "find_bus_status_fast_binary",
    "list_bus_directory",
    "load_forwarding_aliases",
    "read_shift_card_cached",
    "register_forwarding_alias",
    "resolve_forwarding_alias",
    "rotate_shift",  # noqa: F822 — lazily re-exported via __getattr__
    "rotate_shift_and_list",
]
