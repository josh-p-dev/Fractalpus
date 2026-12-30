"""Interactive Time-Travel Debugger & Non-Mutating Re-Branching for Replay Vault."""

from __future__ import annotations

import copy
import html
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from fractalpus.ghost_hands.replay_vault.errors import VaultNotFoundError
from fractalpus.ghost_hands.replay_vault.vault import (
    FrameRecord,
    FrameSummary,
    ReplayVault,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_ms(ts: str) -> float | None:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.timestamp() * 1000.0
    except (ValueError, TypeError):
        return None


def _diff_dicts(
    a: dict[str, Any],
    b: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, dict[str, Any]]]:
    added = {k: b[k] for k in b if k not in a}
    removed = {k: a[k] for k in a if k not in b}
    changed = {
        k: {"before": a[k], "after": b[k]}
        for k in a
        if k in b and a[k] != b[k]
    }
    return added, removed, changed


@dataclass(frozen=True)
class FrameDiff:
    """Structured state, receipt, action, and timing diff between two frames."""

    session_id: str
    idx_a: int
    idx_b: int
    state_added: dict[str, Any]
    state_removed: dict[str, Any]
    state_changed: dict[str, dict[str, Any]]
    receipt_added: dict[str, Any]
    receipt_removed: dict[str, Any]
    receipt_changed: dict[str, dict[str, Any]]
    action_a: dict[str, Any]
    action_b: dict[str, Any]
    action_changed: bool
    timing_delta_ms: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "idx_a": self.idx_a,
            "idx_b": self.idx_b,
            "state_added": self.state_added,
            "state_removed": self.state_removed,
            "state_changed": self.state_changed,
            "receipt_added": self.receipt_added,
            "receipt_removed": self.receipt_removed,
            "receipt_changed": self.receipt_changed,
            "action_a": self.action_a,
            "action_b": self.action_b,
            "action_changed": self.action_changed,
            "timing_delta_ms": self.timing_delta_ms,
        }


@dataclass(frozen=True)
class RebranchReceipt:
    """Auditable receipt recording a non-mutating re-branch from frame N."""

    branch_id: str
    source_session_id: str
    source_frame_index: int
    source_frame_digest: str
    branch_label: str
    created_at: str
    override_action: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "source_session_id": self.source_session_id,
            "source_frame_index": self.source_frame_index,
            "source_frame_digest": self.source_frame_digest,
            "branch_label": self.branch_label,
            "created_at": self.created_at,
            "override_action": self.override_action,
        }


@dataclass(frozen=True)
class RebranchPlan:
    """Fresh execution plan seeded from decrypted historical frame N."""

    receipt: RebranchReceipt
    seed_state: dict[str, Any]
    seed_metadata: dict[str, Any]
    override_action: dict[str, Any] | None
    cursor_index: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt": self.receipt.to_dict(),
            "seed_state": self.seed_state,
            "seed_metadata": self.seed_metadata,
            "override_action": self.override_action,
            "cursor_index": self.cursor_index,
        }


class ReplayCursor:
    """Interactive time-travel scrubbing cursor over a recorded session."""

    def __init__(self, debugger: TimeTravelDebugger, session_id: str, start_idx: int = 0) -> None:
        self._debugger = debugger
        self.session_id = session_id
        frames = debugger.list_frames(session_id)
        if not frames:
            raise VaultNotFoundError(f"Session {session_id!r} has no recorded frames")
        self.frame_count = len(frames)
        self._index = 0
        self.seek(start_idx)

    @property
    def index(self) -> int:
        return self._index

    def seek(self, idx: int) -> FrameRecord:
        if idx < 0 or idx >= self.frame_count:
            raise VaultNotFoundError(
                f"Frame index {idx} out of range [0, {self.frame_count - 1}] for session {self.session_id!r}"
            )
        self._index = idx
        return self.inspect()

    def next(self) -> FrameRecord:
        return self.seek(self._index + 1)

    def prev(self) -> FrameRecord:
        return self.seek(self._index - 1)

    def inspect(self) -> FrameRecord:
        return self._debugger.inspect_frame(self.session_id, self._index)

    def diff(self, other_idx: int) -> FrameDiff:
        return self._debugger.diff_frames(self.session_id, self._index, other_idx)

    def rebranch(
        self,
        *,
        override_action: dict[str, Any] | None = None,
        branch_label: str | None = None,
    ) -> RebranchPlan:
        return self._debugger.rebranch_from(
            self.session_id,
            self._index,
            override_action=override_action,
            branch_label=branch_label,
        )


class TimeTravelDebugger:
    """Deterministic time-travel inspector and non-mutating re-brancher."""

    def __init__(self, vault: ReplayVault) -> None:
        self.vault = vault

    def list_frames(self, session_id: str) -> list[FrameSummary]:
        return self.vault.list_frames(session_id)

    def inspect_frame(self, session_id: str, idx: int) -> FrameRecord:
        return self.vault.inspect_frame(session_id, idx)

    def diff_frames(self, session_id: str, idx_a: int, idx_b: int) -> FrameDiff:
        frame_a = self.vault.inspect_frame(session_id, idx_a)
        frame_b = self.vault.inspect_frame(session_id, idx_b)

        s_add, s_rem, s_chg = _diff_dicts(frame_a.state, frame_b.state)
        r_add, r_rem, r_chg = _diff_dicts(frame_a.receipt, frame_b.receipt)

        ts_a = _parse_iso_ms(frame_a.timestamp)
        ts_b = _parse_iso_ms(frame_b.timestamp)
        delta_ms = round(ts_b - ts_a, 3) if (ts_a is not None and ts_b is not None) else None

        return FrameDiff(
            session_id=session_id,
            idx_a=idx_a,
            idx_b=idx_b,
            state_added=s_add,
            state_removed=s_rem,
            state_changed=s_chg,
            receipt_added=r_add,
            receipt_removed=r_rem,
            receipt_changed=r_chg,
            action_a=copy.deepcopy(frame_a.action),
            action_b=copy.deepcopy(frame_b.action),
            action_changed=frame_a.action != frame_b.action,
            timing_delta_ms=delta_ms,
        )

    def open_cursor(self, session_id: str, start_idx: int = 0) -> ReplayCursor:
        return ReplayCursor(self, session_id, start_idx=start_idx)

    def rebranch_from(
        self,
        session_id: str,
        frame_idx: int,
        *,
        override_action: dict[str, Any] | None = None,
        branch_label: str | None = None,
    ) -> RebranchPlan:
        """Create a fresh RebranchPlan + auditable receipt from frame N without mutating the source session."""
        source_frame = self.vault.inspect_frame(session_id, frame_idx)
        branch_id = f"branch-{uuid.uuid4().hex[:12]}"
        label = branch_label or f"rebranch-{session_id}-f{frame_idx}"
        receipt = RebranchReceipt(
            branch_id=branch_id,
            source_session_id=source_frame.session_id,
            source_frame_index=source_frame.index,
            source_frame_digest=source_frame.frame_hash,
            branch_label=label,
            created_at=_utc_now_iso(),
            override_action=copy.deepcopy(override_action) if override_action is not None else None,
        )
        plan = RebranchPlan(
            receipt=receipt,
            seed_state=copy.deepcopy(source_frame.state),
            seed_metadata=copy.deepcopy(source_frame.metadata),
            override_action=copy.deepcopy(override_action) if override_action is not None else None,
            cursor_index=source_frame.index,
        )
        self.vault.write_branch_receipt(branch_id, plan.to_dict())
        return plan

    def render_snapshot_json(self, session_id: str, idx: int) -> str:
        frame = self.inspect_frame(session_id, idx)
        return json.dumps(frame.to_dict(), indent=2, sort_keys=True, ensure_ascii=False)

    def render_snapshot_html(self, session_id: str, idx: int) -> str:
        frame = self.inspect_frame(session_id, idx)
        esc = html.escape
        return (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Replay Frame {frame.index} — {esc(frame.session_id)}</title></head><body>"
            f"<h1>Session {esc(frame.session_id)} — Frame {frame.index}</h1>"
            f"<p><strong>Timestamp:</strong> {esc(frame.timestamp)}</p>"
            f"<p><strong>Digest:</strong> <code>{esc(frame.frame_hash)}</code></p>"
            f"<h2>Action</h2><pre>{esc(json.dumps(frame.action, indent=2, sort_keys=True))}</pre>"
            f"<h2>Receipt</h2><pre>{esc(json.dumps(frame.receipt, indent=2, sort_keys=True))}</pre>"
            f"<h2>State</h2><pre>{esc(json.dumps(frame.state, indent=2, sort_keys=True))}</pre>"
            "</body></html>"
        )


__all__ = [
    "FrameDiff",
    "RebranchPlan",
    "RebranchReceipt",
    "ReplayCursor",
    "TimeTravelDebugger",
]
