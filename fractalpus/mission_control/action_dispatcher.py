"""Authenticated, fail-closed cockpit action dispatcher with hash-chained audit trail.

Pure Python 3.10+ standard library implementation reusing ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import (
    atomic_file_lock,
    atomic_write_bytes,
    atomic_write_json,
)

SUPPORTED_ACTIONS: tuple[str, ...] = ("pause", "resume", "approve", "rollback")
DEFAULT_STATE_RELPATH = Path(".ops") / "cockpit_lease_state.json"
DEFAULT_AUDIT_RELPATH = Path(".ops") / "cockpit_action_audit.jsonl"
GENESIS_PREV_HASH = "0" * 64
ACTION_KEYMAP: dict[str, str] = {
    "p": "pause",
    "u": "resume",
    "a": "approve",
    "r": "rollback",
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass(frozen=True)
class ActionResult:
    """Structured result returned by ``CockpitActionDispatcher.dispatch``."""

    ok: bool
    status_code: int
    action: str
    reason: str
    actor: str
    target: str
    audit_hash: str | None = None
    prev_hash: str | None = None
    seq: int | None = None
    state_snapshot: dict[str, Any] | None = None
    audit_path: str | None = None
    state_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def verify_session_credential(
    provided_token: str | None,
    expected_token: str | None,
) -> bool:
    """Verify a session credential in constant time; fail closed on invalid input."""
    if not isinstance(provided_token, str) or not isinstance(expected_token, str):
        return False
    if not provided_token.strip() or not expected_token.strip():
        return False
    return hmac.compare_digest(
        provided_token.encode("utf-8"),
        expected_token.encode("utf-8"),
    )


def compute_audit_entry_hash(entry: dict[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of an audit entry excluding ``entry_hash``."""
    material = {k: v for k, v in entry.items() if k != "entry_hash"}
    canonical = json.dumps(
        material,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def verify_audit_chain(audit_path: Path | str) -> tuple[bool, int, str]:
    """Verify the tamper-evident hash chain of ``audit_path``.

    Returns ``(valid, record_count, reason)``.
    """
    path = Path(audit_path)
    if not path.is_file():
        return True, 0, "empty"
    raw_text = path.read_text(encoding="utf-8")
    lines = [line for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return True, 0, "empty"

    expected_prev = GENESIS_PREV_HASH
    for idx, line in enumerate(lines, start=1):
        try:
            entry = json.loads(line)
        except ValueError:
            return False, idx - 1, f"invalid_json_at_line_{idx}"
        if not isinstance(entry, dict):
            return False, idx - 1, f"non_object_at_line_{idx}"
        prev_hash = entry.get("prev_hash")
        entry_hash = entry.get("entry_hash")
        if not isinstance(prev_hash, str) or not isinstance(entry_hash, str):
            return False, idx - 1, f"missing_hash_fields_at_line_{idx}"
        if not hmac.compare_digest(prev_hash, expected_prev):
            return False, idx - 1, f"prev_hash_mismatch_at_line_{idx}"
        computed = compute_audit_entry_hash(entry)
        if not hmac.compare_digest(entry_hash, computed):
            return False, idx - 1, f"entry_hash_mismatch_at_line_{idx}"
        expected_prev = entry_hash
    return True, len(lines), "ok"


def resolve_action_shortcut(key: str) -> str | None:
    """Resolve a single-character keyboard shortcut to a supported action name."""
    if not isinstance(key, str):
        return None
    normalized = key.strip().lower()
    if len(normalized) != 1:
        return None
    return ACTION_KEYMAP.get(normalized)


def format_action_shortcuts_bar() -> str:
    """Return the canonical single-line action shortcuts bar for the TUI."""
    return (
        "  Actions: [a] Approve (/api/actions/approve)  "
        "[p] Pause Wave (/api/actions/pause)  "
        "[u] Resume Wave  "
        "[r] Rollback Slot (/api/actions/rollback)"
    )


def _default_state(timestamp_utc: str) -> dict[str, Any]:
    return {
        "version": 1,
        "paused": False,
        "status": "running",
        "approvals": [],
        "rollbacks": [],
        "history": [],
        "updated_utc": timestamp_utc,
    }


def _load_state(state_path: Path, timestamp_utc: str) -> dict[str, Any]:
    if not state_path.is_file():
        return _default_state(timestamp_utc)
    raw = state_path.read_text(encoding="utf-8-sig").strip()
    if not raw:
        return _default_state(timestamp_utc)
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return _default_state(timestamp_utc)
    state = _default_state(timestamp_utc)
    state.update(parsed)
    if not isinstance(state.get("approvals"), list):
        state["approvals"] = []
    if not isinstance(state.get("rollbacks"), list):
        state["rollbacks"] = []
    if not isinstance(state.get("history"), list):
        state["history"] = []
    return state


class CockpitActionDispatcher:
    """Fail-closed dispatcher applying authenticated cockpit actions atomically."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        expected_token: str,
        state_path: Path | str | None = None,
        audit_path: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root)
        self.expected_token = expected_token
        self.state_path = (
            Path(state_path)
            if state_path is not None
            else self.repo_root / DEFAULT_STATE_RELPATH
        )
        self.audit_path = (
            Path(audit_path)
            if audit_path is not None
            else self.repo_root / DEFAULT_AUDIT_RELPATH
        )

    def dispatch(
        self,
        action: str,
        *,
        session_token: str | None,
        actor: str = "tui-operator",
        target: str = "default",
        reason: str = "",
        metadata: dict[str, Any] | None = None,
        dry_run: bool = False,
    ) -> ActionResult:
        """Validate credentials, apply action to state, and append audit entry."""
        normalized_action = action.strip().lower() if isinstance(action, str) else ""

        if not verify_session_credential(session_token, self.expected_token):
            return ActionResult(
                ok=False,
                status_code=401,
                action=normalized_action,
                reason="invalid_or_missing_session_credential",
                actor=actor,
                target=target,
            )

        if normalized_action not in SUPPORTED_ACTIONS:
            return ActionResult(
                ok=False,
                status_code=400,
                action=normalized_action,
                reason=f"unsupported_action:{normalized_action}",
                actor=actor,
                target=target,
            )

        if dry_run:
            return ActionResult(
                ok=True,
                status_code=200,
                action=normalized_action,
                reason=reason or f"{normalized_action}_dry_run",
                actor=actor,
                target=target,
            )

        timestamp_utc = _utc_now_iso()
        with atomic_file_lock(self.state_path):
            state = _load_state(self.state_path, timestamp_utc)
            prev_paused = bool(state.get("paused", False))
            prev_status = str(state.get("status") or "running")
            prior_history = list(state["history"])

            state["history"].append(
                {
                    "paused": prev_paused,
                    "status": prev_status,
                    "action": normalized_action,
                    "actor": actor,
                    "target": target,
                    "timestamp_utc": timestamp_utc,
                }
            )

            if normalized_action == "pause":
                state["paused"] = True
                state["status"] = "paused"
            elif normalized_action == "resume":
                state["paused"] = False
                state["status"] = "running"
            elif normalized_action == "approve":
                approval_record = {
                    "target": target,
                    "actor": actor,
                    "reason": reason,
                    "timestamp_utc": timestamp_utc,
                }
                state["approvals"].append(approval_record)
                state["last_approval"] = approval_record
            elif normalized_action == "rollback":
                if prior_history:
                    last_entry = prior_history[-1]
                    state["paused"] = bool(last_entry.get("paused", False))
                    state["status"] = str(last_entry.get("status") or "running")
                rollback_record = {
                    "target": target,
                    "actor": actor,
                    "reason": reason,
                    "timestamp_utc": timestamp_utc,
                }
                state["rollbacks"].append(rollback_record)
                state["last_rollback"] = rollback_record

            state["last_action"] = normalized_action
            state["updated_utc"] = timestamp_utc
            atomic_write_json(self.state_path, state)

            with atomic_file_lock(self.audit_path):
                existing_bytes = (
                    self.audit_path.read_bytes() if self.audit_path.is_file() else b""
                )
                existing_lines = [
                    line
                    for line in existing_bytes.decode("utf-8").splitlines()
                    if line.strip()
                ]
                seq = len(existing_lines) + 1
                if existing_lines:
                    last_record = json.loads(existing_lines[-1])
                    prev_hash = str(last_record.get("entry_hash") or GENESIS_PREV_HASH)
                else:
                    prev_hash = GENESIS_PREV_HASH

                audit_entry: dict[str, Any] = {
                    "seq": seq,
                    "timestamp_utc": timestamp_utc,
                    "action": normalized_action,
                    "actor": actor,
                    "target": target,
                    "reason": reason,
                    "status": state["status"],
                    "paused": state["paused"],
                    "prev_hash": prev_hash,
                }
                if metadata:
                    audit_entry["metadata"] = metadata
                entry_hash = compute_audit_entry_hash(audit_entry)
                audit_entry["entry_hash"] = entry_hash

                serialized = (
                    json.dumps(
                        audit_entry,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
                prefix = existing_bytes
                if prefix and not prefix.endswith(b"\n"):
                    prefix += b"\n"
                atomic_write_bytes(self.audit_path, prefix + serialized)

        return ActionResult(
            ok=True,
            status_code=200,
            action=normalized_action,
            reason=reason or f"{normalized_action}_applied",
            actor=actor,
            target=target,
            audit_hash=entry_hash,
            prev_hash=prev_hash,
            seq=seq,
            state_snapshot=state,
            audit_path=str(self.audit_path),
            state_path=str(self.state_path),
        )
