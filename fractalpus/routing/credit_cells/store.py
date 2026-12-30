"""Atomic JSON/JSONL persistence for SS-31 intervention trust state."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fractalpus.routing.credit_cells.models import (
    WarningTrustState,
    _utc_now_iso,
    resolve_trust_state_path,
)

__all__ = [
    "_IO_LOCK",
    "_atomic_append_jsonl",
    "_atomic_write_json",
    "load_trust_store",
    "save_trust_store",
]

_IO_LOCK = threading.Lock()


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_append_jsonl(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(payload, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
    flags = os.O_APPEND | os.O_CREAT | os.O_WRONLY
    with _IO_LOCK:
        fd = os.open(str(path), flags, 0o644)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)


def load_trust_store(
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> dict[str, WarningTrustState]:
    """Load persisted warning/scar trust state from disk."""
    path = resolve_trust_state_path(ops_dir=ops_dir, state_path=state_path)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return {}
    warnings_raw = raw.get("warnings") if isinstance(raw, Mapping) else None
    if not isinstance(warnings_raw, Mapping):
        return {}
    store: dict[str, WarningTrustState] = {}
    for wid, entry in warnings_raw.items():
        if isinstance(entry, Mapping):
            item = dict(entry)
            item.setdefault("warning_id", str(wid))
            store[str(wid)] = WarningTrustState.from_mapping(item)
    return store


def save_trust_store(
    store: Mapping[str, WarningTrustState],
    *,
    ops_dir: str | Path | None = None,
    state_path: str | Path | None = None,
) -> Path:
    """Atomically persist warning/scar trust state to disk."""
    path = resolve_trust_state_path(ops_dir=ops_dir, state_path=state_path)
    payload = {
        "schema_version": "InterventionTrustStateV1",
        "updated_utc": _utc_now_iso(),
        "warnings": {wid: st.to_dict() for wid, st in sorted(store.items())},
    }
    with _IO_LOCK:
        _atomic_write_json(path, payload)
    return path
