"""Atomic rollback journal for upgrade cells (stdlib-only, cross-OS)."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STAGING = "STAGING"
CANARY = "CANARY"
COMMITTED = "COMMITTED"
ROLLED_BACK = "ROLLED_BACK"

VALID_STATES: frozenset[str] = frozenset(
    {STAGING, CANARY, COMMITTED, ROLLED_BACK}
)

# Explicit state machine transitions within an upgrade cycle.
# Starting a new cycle via STAGING is allowed when there is no active
# in-flight entry (previous state is None, COMMITTED, or ROLLED_BACK).
ALLOWED_TRANSITIONS: dict[str | None, frozenset[str]] = {
    None: frozenset({STAGING}),
    STAGING: frozenset({CANARY, ROLLED_BACK}),
    CANARY: frozenset({COMMITTED, ROLLED_BACK}),
    COMMITTED: frozenset({ROLLED_BACK, STAGING}),
    ROLLED_BACK: frozenset({STAGING}),
}


def _utc_now_iso() -> str:
    """Return current timezone.utc timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: Any) -> None:
    """Atomically write JSON payload to ``path`` using temp + fsync + replace."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class RollbackJournal:
    """Persistent atomic JSON journal enforcing upgrade state transitions."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)

    def history(self) -> list[dict[str, Any]]:
        """Return all recorded journal entries in chronological order."""
        if not self.path.exists():
            return []
        raw = self.path.read_text(encoding="utf-8")
        if not raw.strip():
            return []
        data = json.loads(raw)
        if not isinstance(data, list):
            raise TypeError(
                f"Corrupt rollback journal at {self.path}: expected a JSON list"
            )
        return data

    def read_latest(self) -> dict[str, Any] | None:
        """Return the most recent journal entry, or None if empty."""
        entries = self.history()
        return entries[-1] if entries else None

    def record_transition(
        self,
        from_version: str | None,
        to_version: str | None,
        state: str,
        reason: str = "",
        elapsed_ms: float = 0.0,
    ) -> dict[str, Any]:
        """Validate and atomically append a state transition entry."""
        if state not in VALID_STATES:
            raise ValueError(
                f"Invalid state {state!r}; expected one of {sorted(VALID_STATES)}"
            )

        entries = self.history()
        prev_state: str | None = entries[-1].get("state") if entries else None
        allowed = ALLOWED_TRANSITIONS.get(prev_state, frozenset())
        if state not in allowed:
            raise ValueError(
                f"Invalid transition {prev_state!r} -> {state!r}; "
                f"allowed: {sorted(allowed)}"
            )

        entry: dict[str, Any] = {
            "timestamp": _utc_now_iso(),
            "from_version": from_version,
            "to_version": to_version,
            "state": state,
            "reason": reason,
            "elapsed_ms": float(elapsed_ms),
            "pid": os.getpid(),
        }
        entries.append(entry)
        _atomic_write_json(self.path, entries)
        return entry
