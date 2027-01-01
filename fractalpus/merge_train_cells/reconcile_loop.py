"""Crash-resumable, exact-once merge-train reconcile state machine."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any


def atomic_write_json(path: Path | str, payload: Any, **kwargs: Any) -> None:
    """Delegate atomic JSON persistence to ``fractalpus.fs_atomic`` lazily."""
    from fractalpus.fs_atomic import atomic_write_json as _fs_atomic_write_json

    _fs_atomic_write_json(path, payload, **kwargs)

__all__ = [
    "ALLOWED_TRANSITIONS",
    "ReconcileCheckpoint",
    "ReconcileCheckpointStore",
    "ReconcileResult",
    "ReconcileState",
    "ReconcileStepHooks",
    "reconcile_pr",
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class ReconcileState(str, Enum):
    """Durable states for a single PR inside the merge-train reconcile loop."""

    QUEUED = "QUEUED"
    REBASING = "REBASING"
    CI_WAIT = "CI_WAIT"
    MERGING = "MERGING"
    MERGED = "MERGED"
    FAILED = "FAILED"


ALLOWED_TRANSITIONS: dict[ReconcileState, frozenset[ReconcileState]] = {
    ReconcileState.QUEUED: frozenset(
        {
            ReconcileState.REBASING,
            ReconcileState.CI_WAIT,
            ReconcileState.MERGING,
            ReconcileState.FAILED,
        }
    ),
    ReconcileState.REBASING: frozenset(
        {
            ReconcileState.CI_WAIT,
            ReconcileState.MERGING,
            ReconcileState.FAILED,
            ReconcileState.QUEUED,
        }
    ),
    ReconcileState.CI_WAIT: frozenset(
        {
            ReconcileState.MERGING,
            ReconcileState.FAILED,
            ReconcileState.REBASING,
        }
    ),
    ReconcileState.MERGING: frozenset(
        {
            ReconcileState.MERGED,
            ReconcileState.FAILED,
            ReconcileState.CI_WAIT,
        }
    ),
    ReconcileState.MERGED: frozenset(),
    ReconcileState.FAILED: frozenset(
        {
            ReconcileState.QUEUED,
            ReconcileState.REBASING,
        }
    ),
}


@dataclass
class ReconcileCheckpoint:
    """Persisted checkpoint for a single PR in the reconcile state machine."""

    pr_number: int
    head_ref: str
    head_sha: str
    state: str = ReconcileState.QUEUED.value
    attempts: int = 0
    merge_sha: str = ""
    worktrees: list[str] = field(default_factory=list)
    worktrees_cleaned: bool = False
    issues_closed: list[int] = field(default_factory=list)
    last_error: str = ""
    updated_utc: str = ""
    history: list[dict[str, str]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pr_number": self.pr_number,
            "head_ref": self.head_ref,
            "head_sha": self.head_sha,
            "state": self.state,
            "attempts": self.attempts,
            "merge_sha": self.merge_sha,
            "worktrees": list(self.worktrees),
            "worktrees_cleaned": self.worktrees_cleaned,
            "issues_closed": list(self.issues_closed),
            "last_error": self.last_error,
            "updated_utc": self.updated_utc,
            "history": [dict(entry) for entry in self.history],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ReconcileCheckpoint:
        raw_state = str(data.get("state", ReconcileState.QUEUED.value))
        if raw_state not in ReconcileState._value2member_map_:
            raise ValueError(f"Unknown ReconcileState: {raw_state!r}")
        raw_worktrees = data.get("worktrees") or []
        raw_issues = data.get("issues_closed") or []
        raw_history = data.get("history") or []
        return cls(
            pr_number=int(data["pr_number"]),
            head_ref=str(data.get("head_ref", "")),
            head_sha=str(data.get("head_sha", "")),
            state=raw_state,
            attempts=int(data.get("attempts", 0)),
            merge_sha=str(data.get("merge_sha", "")),
            worktrees=[str(item) for item in raw_worktrees],
            worktrees_cleaned=bool(data.get("worktrees_cleaned", False)),
            issues_closed=[int(item) for item in raw_issues],
            last_error=str(data.get("last_error", "")),
            updated_utc=str(data.get("updated_utc", "")),
            history=[
                {str(k): str(v) for k, v in dict(entry).items()}
                for entry in raw_history
                if isinstance(entry, Mapping)
            ],
        )


def _coerce_state(value: ReconcileState | str) -> ReconcileState:
    if isinstance(value, ReconcileState):
        return value
    try:
        return ReconcileState(str(value))
    except ValueError as exc:
        raise ValueError(f"Invalid ReconcileState: {value!r}") from exc


class ReconcileCheckpointStore:
    """Atomic JSON store for per-PR merge-train reconcile checkpoints."""

    def __init__(self, state_path: Path | str) -> None:
        self.state_path = Path(state_path)

    def _save(self, records: Mapping[int, ReconcileCheckpoint]) -> None:
        payload = {
            "schema_version": 1,
            "updated_utc": _utc_now_iso(),
            "checkpoints": {
                str(pr_num): cp.to_dict()
                for pr_num, cp in sorted(records.items())
            },
        }
        atomic_write_json(self.state_path, payload)

    def load(self) -> dict[int, ReconcileCheckpoint]:
        if not self.state_path.exists():
            return {}
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        raw_checkpoints = raw.get("checkpoints")
        if not isinstance(raw_checkpoints, Mapping):
            return {}
        out: dict[int, ReconcileCheckpoint] = {}
        for key, value in raw_checkpoints.items():
            if not isinstance(value, Mapping):
                continue
            try:
                cp = ReconcileCheckpoint.from_dict(value)
                pr_num = int(key)
            except (KeyError, TypeError, ValueError):
                continue
            out[pr_num] = cp
        return out

    def get(self, pr_number: int) -> ReconcileCheckpoint | None:
        return self.load().get(int(pr_number))

    def ensure(
        self,
        pr_number: int,
        head_ref: str,
        head_sha: str,
        *,
        worktrees: Sequence[str] | None = None,
    ) -> ReconcileCheckpoint:
        pr_num = int(pr_number)
        records = self.load()
        existing = records.get(pr_num)
        if existing is not None:
            changed = False
            if head_ref and existing.head_ref != head_ref:
                existing.head_ref = head_ref
                changed = True
            if head_sha and existing.head_sha != head_sha:
                existing.head_sha = head_sha
                changed = True
            if worktrees is not None:
                merged_wts = list(dict.fromkeys([*existing.worktrees, *worktrees]))
                if merged_wts != existing.worktrees:
                    existing.worktrees = merged_wts
                    changed = True
            if changed:
                existing.updated_utc = _utc_now_iso()
                self._save(records)
            return existing

        now = _utc_now_iso()
        cp = ReconcileCheckpoint(
            pr_number=pr_num,
            head_ref=head_ref,
            head_sha=head_sha,
            state=ReconcileState.QUEUED.value,
            worktrees=[str(w) for w in worktrees] if worktrees is not None else [],
            updated_utc=now,
            history=[{"from": "", "to": ReconcileState.QUEUED.value, "utc": now}],
        )
        records[pr_num] = cp
        self._save(records)
        return cp

    def transition(
        self,
        pr_number: int,
        target_state: ReconcileState | str,
        *,
        merge_sha: str | None = None,
        error: str | None = None,
        worktrees: Sequence[str] | None = None,
        worktrees_cleaned: bool | None = None,
        issues_closed: Sequence[int] | None = None,
        increment_attempts: bool = False,
    ) -> ReconcileCheckpoint:
        pr_num = int(pr_number)
        target = _coerce_state(target_state)
        records = self.load()
        if pr_num not in records:
            raise ValueError(f"Checkpoint not found for PR #{pr_num}")
        cp = records[pr_num]
        current = _coerce_state(cp.state)
        allowed = ALLOWED_TRANSITIONS[current]
        if target not in allowed:
            raise ValueError(
                f"Invalid reconcile transition for PR #{pr_num}: "
                f"{current.value} -> {target.value}"
            )
        now = _utc_now_iso()
        cp.state = target.value
        if increment_attempts:
            cp.attempts += 1
        if merge_sha is not None:
            cp.merge_sha = merge_sha
        if error is not None:
            cp.last_error = error
        if worktrees is not None:
            cp.worktrees = [str(w) for w in worktrees]
        if worktrees_cleaned is not None:
            cp.worktrees_cleaned = bool(worktrees_cleaned)
        if issues_closed is not None:
            cp.issues_closed = [int(i) for i in issues_closed]
        cp.updated_utc = now
        cp.history.append({"from": current.value, "to": target.value, "utc": now})
        self._save(records)
        return cp

    def list_pending(self) -> list[ReconcileCheckpoint]:
        return [
            cp
            for cp in self.load().values()
            if cp.state != ReconcileState.MERGED.value
        ]

    def list_merged(self) -> list[ReconcileCheckpoint]:
        return [
            cp
            for cp in self.load().values()
            if cp.state == ReconcileState.MERGED.value
        ]


@dataclass
class ReconcileStepHooks:
    """Injectable side-effect hooks for each step of ``reconcile_pr``."""

    is_already_merged: Callable[[int, str], str | None] | None = None
    rebase_fn: Callable[[ReconcileCheckpoint], tuple[bool, str]] | None = None
    ci_check_fn: Callable[[ReconcileCheckpoint], tuple[bool, str]] | None = None
    merge_fn: Callable[[ReconcileCheckpoint], tuple[bool, str, str]] | None = None
    cleanup_worktrees_fn: Callable[[ReconcileCheckpoint], list[str]] | None = None


@dataclass
class ReconcileResult:
    """Outcome of a single crash-resumable ``reconcile_pr`` execution."""

    pr_number: int
    final_state: str
    merged: bool = False
    duplicate_skipped: bool = False
    merge_sha: str = ""
    worktrees_removed: list[str] = field(default_factory=list)
    error: str = ""
    resumed_from: str = ""


def _cleanup_worktrees_if_needed(
    store: ReconcileCheckpointStore,
    cp: ReconcileCheckpoint,
    hooks: ReconcileStepHooks,
) -> list[str]:
    if cp.worktrees_cleaned or hooks.cleanup_worktrees_fn is None:
        return []
    removed = list(hooks.cleanup_worktrees_fn(cp))
    records = store.load()
    stored = records.get(cp.pr_number)
    if stored is not None:
        stored.worktrees_cleaned = True
        if removed:
            stored.worktrees = list(dict.fromkeys([*stored.worktrees, *removed]))
        stored.updated_utc = _utc_now_iso()
        store._save(records)
    return removed


def reconcile_pr(
    store: ReconcileCheckpointStore,
    pr_number: int,
    head_ref: str,
    head_sha: str,
    hooks: ReconcileStepHooks,
    *,
    worktrees: Sequence[str] | None = None,
) -> ReconcileResult:
    """Advance a PR through the reconcile state machine with exact-once merge semantics."""
    cp = store.ensure(pr_number, head_ref, head_sha, worktrees=worktrees)
    resumed_from = cp.state

    if cp.state == ReconcileState.MERGED.value:
        removed = _cleanup_worktrees_if_needed(store, cp, hooks)
        return ReconcileResult(
            pr_number=cp.pr_number,
            final_state=ReconcileState.MERGED.value,
            merged=False,
            duplicate_skipped=True,
            merge_sha=cp.merge_sha,
            worktrees_removed=removed,
            resumed_from=resumed_from,
        )

    if cp.state == ReconcileState.FAILED.value:
        cp = store.transition(
            cp.pr_number,
            ReconcileState.QUEUED,
            error="",
            increment_attempts=True,
        )

    if cp.state == ReconcileState.QUEUED.value:
        cp = store.transition(cp.pr_number, ReconcileState.REBASING)
        if hooks.rebase_fn is not None:
            ok, detail = hooks.rebase_fn(cp)
            if not ok:
                cp = store.transition(
                    cp.pr_number, ReconcileState.FAILED, error=detail
                )
                return ReconcileResult(
                    pr_number=cp.pr_number,
                    final_state=cp.state,
                    error=detail,
                    resumed_from=resumed_from,
                )

    if cp.state == ReconcileState.REBASING.value:
        cp = store.transition(cp.pr_number, ReconcileState.CI_WAIT)
        if hooks.ci_check_fn is not None:
            ok, detail = hooks.ci_check_fn(cp)
            if not ok:
                cp = store.transition(
                    cp.pr_number, ReconcileState.FAILED, error=detail
                )
                return ReconcileResult(
                    pr_number=cp.pr_number,
                    final_state=cp.state,
                    error=detail,
                    resumed_from=resumed_from,
                )

    if cp.state == ReconcileState.CI_WAIT.value:
        cp = store.transition(cp.pr_number, ReconcileState.MERGING)

    if cp.state == ReconcileState.MERGING.value:
        if hooks.is_already_merged is not None:
            remote_sha = hooks.is_already_merged(cp.pr_number, cp.head_sha)
            if remote_sha:
                cp = store.transition(
                    cp.pr_number,
                    ReconcileState.MERGED,
                    merge_sha=remote_sha,
                    error="",
                )
                removed = _cleanup_worktrees_if_needed(store, cp, hooks)
                return ReconcileResult(
                    pr_number=cp.pr_number,
                    final_state=cp.state,
                    merged=False,
                    duplicate_skipped=True,
                    merge_sha=remote_sha,
                    worktrees_removed=removed,
                    resumed_from=resumed_from,
                )

        if hooks.merge_fn is None:
            err = "merge_fn hook not configured"
            cp = store.transition(cp.pr_number, ReconcileState.FAILED, error=err)
            return ReconcileResult(
                pr_number=cp.pr_number,
                final_state=cp.state,
                error=err,
                resumed_from=resumed_from,
            )

        ok, merge_sha, detail = hooks.merge_fn(cp)
        if not ok:
            cp = store.transition(cp.pr_number, ReconcileState.FAILED, error=detail)
            return ReconcileResult(
                pr_number=cp.pr_number,
                final_state=cp.state,
                error=detail,
                resumed_from=resumed_from,
            )

        cp = store.transition(
            cp.pr_number,
            ReconcileState.MERGED,
            merge_sha=merge_sha,
            error="",
        )
        removed = _cleanup_worktrees_if_needed(store, cp, hooks)
        return ReconcileResult(
            pr_number=cp.pr_number,
            final_state=cp.state,
            merged=True,
            duplicate_skipped=False,
            merge_sha=merge_sha,
            worktrees_removed=removed,
            resumed_from=resumed_from,
        )

    return ReconcileResult(
        pr_number=cp.pr_number,
        final_state=cp.state,
        resumed_from=resumed_from,
    )
