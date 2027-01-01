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


def parse_utc_timestamp(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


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

    def committed_windows(
        self,
    ) -> list[tuple[datetime, datetime, dict[str, Any]]]:
        """Return ``(start_utc, end_utc, meta)`` tuples for committed upgrade cycles.

        Only complete ``STAGING -> ... -> COMMITTED`` cycles are included.
        In-flight (``STAGING``, ``CANARY``) and ``ROLLED_BACK`` cycles are excluded.
        """
        windows: list[tuple[datetime, datetime, dict[str, Any]]] = []
        active_start: datetime | None = None
        active_entry: dict[str, Any] | None = None

        for entry in self.history():
            state = entry.get("state")
            ts = parse_utc_timestamp(entry.get("timestamp"))
            if state == STAGING:
                if ts is not None:
                    active_start = ts
                    active_entry = entry
                else:
                    active_start = None
                    active_entry = None
            elif state == ROLLED_BACK:
                active_start = None
                active_entry = None
            elif state == COMMITTED:
                if active_start is not None and ts is not None and ts >= active_start:
                    meta: dict[str, Any] = {
                        "from_version": entry.get("from_version")
                        if entry.get("from_version") is not None
                        else (active_entry.get("from_version") if active_entry else None),
                        "to_version": entry.get("to_version")
                        if entry.get("to_version") is not None
                        else (active_entry.get("to_version") if active_entry else None),
                        "start_timestamp": active_entry.get("timestamp")
                        if active_entry
                        else active_start.isoformat(),
                        "end_timestamp": entry.get("timestamp") or ts.isoformat(),
                        "reason": entry.get("reason", ""),
                        "elapsed_ms": entry.get("elapsed_ms", 0.0),
                        "pid": entry.get("pid"),
                    }
                    windows.append((active_start, ts, meta))
                active_start = None
                active_entry = None

        return windows

    def heal_degraded_organs(
        self,
        ops_dir: Path | str,
        *,
        grace_seconds: float = 0.0,
        degraded_path: Path | str | None = None,
        healed_path: Path | str | None = None,
    ) -> Any:
        """Verify and archive mid-upgrade ``ModuleNotFoundError`` rows."""
        from fractalpus.upgrade_cells.mid_upgrade_degraded_heal_verifier import (
            heal_mid_upgrade_degraded_organs,
        )

        return heal_mid_upgrade_degraded_organs(
            ops_dir=ops_dir,
            journal=self,
            degraded_path=degraded_path,
            healed_path=healed_path,
            grace_seconds=grace_seconds,
        )

    def record_transition(
        self,
        from_version: str | None,
        to_version: str | None,
        state: str,
        reason: str = "",
        elapsed_ms: float = 0.0,
        *,
        ops_dir: Path | str | None = None,
        grace_seconds: float = 0.0,
    ) -> dict[str, Any]:
        """Validate and atomically append a state transition entry.

        When ``state == COMMITTED`` and ``ops_dir`` is provided, triggers
        mid-upgrade ``degraded_organs.jsonl`` verification against committed
        windows recorded in this journal.
        """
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
        if state == COMMITTED and ops_dir is not None:
            self.heal_degraded_organs(ops_dir, grace_seconds=grace_seconds)
        return entry
