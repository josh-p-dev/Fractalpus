"""Autonomous bus and release-train stall forensics engine (AT-1 #8074).

Produces deterministic, auditable, strictly non-destructive forensic diagnoses
and prioritized recovery actions from observed runtime facts:
  - Stalled bus lanes (idle past threshold, subtree zero-progress, stale heartbeat, orphaned worktree lock)
  - Hung subprocesses / stale PID locks (dead PID holding lock, stale lock age, protected worktree guard)
  - Dead workers (dead PID, missing transcript activity, exhausted restart budget)
  - Head-of-line PR blockers (failing/pending CI, merge conflict/dirty state, stale review, queued dependents)

All timestamps, numbers, and input dicts are validated defensively so malformed,
empty, or non-finite inputs never crash the supervisor.
"""
from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_json
from fractalpus.supervisor.common import (
    DEFAULT_STALL_SECONDS,
    DEFAULT_SUBTREE_STALL_SECONDS,
    _is_finite_num,
    _utc_now_iso,
    stable_hash,
)

SEVERITY_CRITICAL = "critical"
SEVERITY_HIGH = "high"
SEVERITY_MEDIUM = "medium"
SEVERITY_LOW = "low"

_SEVERITY_RANK: dict[str, int] = {
    SEVERITY_CRITICAL: 0,
    SEVERITY_HIGH: 1,
    SEVERITY_MEDIUM: 2,
    SEVERITY_LOW: 3,
}

CATEGORY_BUS_LANE = "bus_lane"
CATEGORY_SUBPROCESS_LOCK = "subprocess_lock"
CATEGORY_DEAD_WORKER = "dead_worker"
CATEGORY_PR_BLOCKER = "pr_blocker"

DEFAULT_HEARTBEAT_STALE_SECONDS = 120.0
DEFAULT_STALE_LOCK_SECONDS = 300.0
DEFAULT_TRANSCRIPT_STALE_SECONDS = 300.0
DEFAULT_STALE_REVIEW_SECONDS = 86400.0

_FORBIDDEN_COMMAND_TOKENS: tuple[str, ...] = (
    "rm -rf",
    "force-push",
    "--force",
    "drop table",
    "delete from",
    "truncate table",
)


def _safe_float(val: Any) -> float | None:
    if isinstance(val, bool) or not _is_finite_num(val):
        return None
    num = float(val)
    if num < 0.0:
        return None
    return num


def _safe_int(val: Any, default: int = 0) -> int:
    if isinstance(val, bool) or not _is_finite_num(val):
        return default
    return int(val)


def _safe_str(val: Any, default: str = "") -> str:
    if val is None:
        return default
    return str(val).strip()


def _safe_now(now_ts: float | None) -> float:
    parsed = _safe_float(now_ts)
    if parsed is not None:
        return parsed
    return time.time()


def _safe_age_seconds(now_ts: float, observed_ts: Any) -> float | None:
    ts = _safe_float(observed_ts)
    if ts is None:
        return None
    return round(max(0.0, now_ts - ts), 3)


def _is_non_destructive_hint(hint: str) -> bool:
    low = hint.lower()
    return not any(tok in low for tok in _FORBIDDEN_COMMAND_TOKENS)


def _normalize_target_path(raw: Any) -> str:
    text = _safe_str(raw)
    if not text:
        return ""
    return text.replace("\\", "/").rstrip("/").lower()


@dataclass(frozen=True)
class ForensicFinding:
    """A single observed stall/blocker finding with explicit facts."""

    finding_id: str
    category: str
    kind: str
    severity: str
    target: str
    summary: str
    observed_facts: dict[str, Any] = field(default_factory=dict)
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RecoveryAction:
    """A deterministic, auditable, non-destructive recovery recommendation."""

    priority: int
    action_kind: str
    target: str
    reason: str
    non_destructive: bool
    safe_to_automate: bool
    command_hint: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ForensicReport:
    """Complete stall forensics diagnosis and recovery plan."""

    report_id: str
    generated_utc: str
    summary: str
    findings: list[ForensicFinding] = field(default_factory=list)
    recovery_actions: list[RecoveryAction] = field(default_factory=list)
    observed_counts: dict[str, int] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_id": self.report_id,
            "generated_utc": self.generated_utc,
            "summary": self.summary,
            "findings": [f.to_dict() for f in self.findings],
            "recovery_actions": [a.to_dict() for a in self.recovery_actions],
            "observed_counts": dict(self.observed_counts),
            "metadata": dict(self.metadata),
        }


def _make_finding(
    *,
    category: str,
    kind: str,
    severity: str,
    target: str,
    summary: str,
    observed_facts: dict[str, Any],
    timestamp_utc: str,
) -> ForensicFinding:
    digest_input = f"{category}|{kind}|{severity}|{target}|{summary}"
    return ForensicFinding(
        finding_id=f"ff-{stable_hash(digest_input)[:12]}",
        category=category,
        kind=kind,
        severity=severity,
        target=target,
        summary=summary,
        observed_facts=observed_facts,
        timestamp_utc=timestamp_utc,
    )


def diagnose_stalled_lanes(
    lanes: Sequence[Mapping[str, Any]] | None,
    *,
    now_ts: float | None = None,
    idle_threshold_s: float = DEFAULT_STALL_SECONDS,
    subtree_threshold_s: float = DEFAULT_SUBTREE_STALL_SECONDS,
    heartbeat_stale_s: float = DEFAULT_HEARTBEAT_STALE_SECONDS,
) -> list[ForensicFinding]:
    """Diagnose stalled bus lanes from observed lane state dicts."""
    if not lanes:
        return []
    now = _safe_now(now_ts)
    ts_utc = _utc_now_iso()
    idle_limit = _safe_float(idle_threshold_s)
    idle_limit = float(DEFAULT_STALL_SECONDS) if idle_limit is None else idle_limit
    subtree_limit = _safe_float(subtree_threshold_s)
    subtree_limit = float(DEFAULT_SUBTREE_STALL_SECONDS) if subtree_limit is None else subtree_limit
    hb_limit = _safe_float(heartbeat_stale_s)
    hb_limit = DEFAULT_HEARTBEAT_STALE_SECONDS if hb_limit is None else hb_limit

    findings: list[ForensicFinding] = []
    for raw in lanes:
        if not isinstance(raw, Mapping):
            continue
        slot = _safe_str(raw.get("slot"))
        cid = _safe_str(raw.get("conversation_id") or raw.get("cid"))
        target = slot or cid or "unknown-lane"
        conv_state = _safe_str(raw.get("conv_state") or raw.get("state"), "UNKNOWN").upper()
        busy = bool(raw.get("busy", False))
        children_busy = bool(raw.get("children_busy", False))
        swarm_busy = bool(raw.get("swarm_busy", False))
        orphaned_lock = bool(raw.get("orphaned_worktree_lock", False))
        worktree_path = _safe_str(raw.get("worktree_path"))

        idle_age = _safe_age_seconds(now, raw.get("last_progress_ts"))
        subtree_age = _safe_age_seconds(now, raw.get("last_subtree_progress_ts"))
        hb_age = _safe_age_seconds(now, raw.get("last_heartbeat_ts"))

        if orphaned_lock:
            findings.append(
                _make_finding(
                    category=CATEGORY_BUS_LANE,
                    kind="orphaned_worktree_lock",
                    severity=SEVERITY_HIGH,
                    target=target,
                    summary=f"Lane {target} holds an orphaned worktree lock.",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "orphaned_worktree_lock": True,
                        "worktree_path": worktree_path,
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if conv_state == "IDLE" and not busy and idle_age is not None and idle_age >= idle_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_BUS_LANE,
                    kind="lane_idle_stall",
                    severity=SEVERITY_HIGH,
                    target=target,
                    summary=f"Lane {target} has been IDLE for {idle_age:.1f}s (threshold {idle_limit:.1f}s).",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "conv_state": conv_state,
                        "busy": busy,
                        "age_seconds": idle_age,
                        "threshold_seconds": idle_limit,
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if (children_busy or swarm_busy) and subtree_age is not None and subtree_age >= subtree_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_BUS_LANE,
                    kind="subtree_zero_progress",
                    severity=SEVERITY_HIGH,
                    target=target,
                    summary=(
                        f"Lane {target} subtree made zero progress for {subtree_age:.1f}s "
                        f"(threshold {subtree_limit:.1f}s)."
                    ),
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "children_busy": children_busy,
                        "swarm_busy": swarm_busy,
                        "age_seconds": subtree_age,
                        "threshold_seconds": subtree_limit,
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if hb_age is not None and hb_age >= hb_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_BUS_LANE,
                    kind="stale_heartbeat",
                    severity=SEVERITY_MEDIUM,
                    target=target,
                    summary=f"Lane {target} heartbeat is stale ({hb_age:.1f}s >= {hb_limit:.1f}s).",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "heartbeat_age_seconds": hb_age,
                        "threshold_seconds": hb_limit,
                    },
                    timestamp_utc=ts_utc,
                )
            )
        elif raw.get("heartbeat_missing"):
            findings.append(
                _make_finding(
                    category=CATEGORY_BUS_LANE,
                    kind="missing_heartbeat",
                    severity=SEVERITY_MEDIUM,
                    target=target,
                    summary=f"Lane {target} is missing a heartbeat record.",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "heartbeat_missing": True,
                    },
                    timestamp_utc=ts_utc,
                )
            )

    return findings


def diagnose_hung_locks(
    locks: Sequence[Mapping[str, Any]] | None,
    *,
    now_ts: float | None = None,
    stale_lock_s: float = DEFAULT_STALE_LOCK_SECONDS,
    protected_worktrees: Sequence[Path | str] = (),
) -> list[ForensicFinding]:
    """Diagnose hung subprocesses and stale/dead PID locks."""
    if not locks:
        return []
    now = _safe_now(now_ts)
    ts_utc = _utc_now_iso()
    stale_limit = _safe_float(stale_lock_s)
    stale_limit = DEFAULT_STALE_LOCK_SECONDS if stale_limit is None else stale_limit
    protected = {_normalize_target_path(p) for p in protected_worktrees if _safe_str(p)}

    findings: list[ForensicFinding] = []
    for raw in locks:
        if not isinstance(raw, Mapping):
            continue
        lock_path = _safe_str(raw.get("lock_path") or raw.get("path"))
        name = _safe_str(raw.get("name") or raw.get("daemon_name"))
        target = lock_path or name or "unknown-lock"
        raw_pid = raw.get("pid")
        pid = None if isinstance(raw_pid, bool) or not _is_finite_num(raw_pid) else int(raw_pid)
        pid_alive = raw.get("pid_alive")
        if pid_alive is not None:
            pid_alive = bool(pid_alive)
        lock_age = _safe_age_seconds(now, raw.get("acquired_ts") if "acquired_ts" in raw else raw.get("mtime_ts"))
        worktree = _safe_str(raw.get("worktree_path"))
        is_protected = bool(worktree and _normalize_target_path(worktree) in protected)

        if pid_alive is False:
            findings.append(
                _make_finding(
                    category=CATEGORY_SUBPROCESS_LOCK,
                    kind="dead_pid_lock",
                    severity=SEVERITY_CRITICAL,
                    target=target,
                    summary=f"Lock {target} is held by dead PID {pid}.",
                    observed_facts={
                        "pid": pid,
                        "pid_alive": False,
                        "lock_path": lock_path,
                        "age_seconds": lock_age,
                        "protected_worktree": is_protected,
                        "worktree_path": worktree,
                    },
                    timestamp_utc=ts_utc,
                )
            )
        elif lock_age is not None and lock_age >= stale_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_SUBPROCESS_LOCK,
                    kind="stale_pid_lock",
                    severity=SEVERITY_HIGH if not is_protected else SEVERITY_MEDIUM,
                    target=target,
                    summary=f"Lock {target} has been held for {lock_age:.1f}s (threshold {stale_limit:.1f}s).",
                    observed_facts={
                        "pid": pid,
                        "pid_alive": pid_alive,
                        "lock_path": lock_path,
                        "age_seconds": lock_age,
                        "threshold_seconds": stale_limit,
                        "protected_worktree": is_protected,
                        "worktree_path": worktree,
                    },
                    timestamp_utc=ts_utc,
                )
            )

    return findings


def diagnose_dead_workers(
    workers: Sequence[Mapping[str, Any]] | None,
    *,
    now_ts: float | None = None,
    transcript_stale_s: float = DEFAULT_TRANSCRIPT_STALE_SECONDS,
) -> list[ForensicFinding]:
    """Diagnose dead workers, missing transcript activity, and exhausted restart budgets."""
    if not workers:
        return []
    now = _safe_now(now_ts)
    ts_utc = _utc_now_iso()
    tx_limit = _safe_float(transcript_stale_s)
    tx_limit = DEFAULT_TRANSCRIPT_STALE_SECONDS if tx_limit is None else tx_limit

    findings: list[ForensicFinding] = []
    for raw in workers:
        if not isinstance(raw, Mapping):
            continue
        slot = _safe_str(raw.get("slot"))
        cid = _safe_str(raw.get("conversation_id") or raw.get("cid"))
        target = slot or cid or "unknown-worker"
        raw_pid = raw.get("pid")
        pid = None if isinstance(raw_pid, bool) or not _is_finite_num(raw_pid) else int(raw_pid)
        pid_alive = raw.get("pid_alive")
        if pid_alive is not None:
            pid_alive = bool(pid_alive)
        tx_age = _safe_age_seconds(now, raw.get("last_transcript_ts"))
        restarts_used = _safe_int(raw.get("restarts_used"), 0)
        restart_budget = _safe_int(raw.get("restart_budget"), -1)
        exhausted = bool(raw.get("restart_budget_exhausted")) or (
            restart_budget >= 0 and restarts_used >= restart_budget
        )

        if pid_alive is False:
            findings.append(
                _make_finding(
                    category=CATEGORY_DEAD_WORKER,
                    kind="worker_pid_dead",
                    severity=SEVERITY_CRITICAL,
                    target=target,
                    summary=f"Worker {target} PID {pid} is no longer alive.",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "pid": pid,
                        "pid_alive": False,
                        "restarts_used": restarts_used,
                        "restart_budget": restart_budget if restart_budget >= 0 else None,
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if exhausted:
            findings.append(
                _make_finding(
                    category=CATEGORY_DEAD_WORKER,
                    kind="restart_budget_exhausted",
                    severity=SEVERITY_CRITICAL,
                    target=target,
                    summary=f"Worker {target} exhausted its restart budget ({restarts_used}/{restart_budget}).",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "restarts_used": restarts_used,
                        "restart_budget": restart_budget if restart_budget >= 0 else None,
                        "restart_budget_exhausted": True,
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if tx_age is not None and tx_age >= tx_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_DEAD_WORKER,
                    kind="transcript_inactive",
                    severity=SEVERITY_MEDIUM,
                    target=target,
                    summary=f"Worker {target} transcript has been inactive for {tx_age:.1f}s.",
                    observed_facts={
                        "slot": slot,
                        "conversation_id": cid,
                        "age_seconds": tx_age,
                        "threshold_seconds": tx_limit,
                    },
                    timestamp_utc=ts_utc,
                )
            )

    return findings


def diagnose_pr_blockers(
    pull_requests: Sequence[Mapping[str, Any]] | None,
    *,
    now_ts: float | None = None,
    stale_review_s: float = DEFAULT_STALE_REVIEW_SECONDS,
) -> list[ForensicFinding]:
    """Diagnose head-of-line PR blockers on the release/merge train."""
    if not pull_requests:
        return []
    now = _safe_now(now_ts)
    ts_utc = _utc_now_iso()
    review_limit = _safe_float(stale_review_s)
    review_limit = DEFAULT_STALE_REVIEW_SECONDS if review_limit is None else review_limit

    findings: list[ForensicFinding] = []
    for raw in pull_requests:
        if not isinstance(raw, Mapping):
            continue
        pr_num = raw.get("number") or raw.get("pr_number")
        target = f"PR#{pr_num}" if pr_num is not None else _safe_str(raw.get("branch"), "unknown-pr")
        ci_status = _safe_str(raw.get("ci_status"), "").lower()
        mergeable_state = _safe_str(raw.get("mergeable_state"), "").lower()
        has_conflict = bool(raw.get("has_conflict")) or mergeable_state in ("dirty", "conflicting")
        dependent_prs = [p for p in (raw.get("dependent_prs") or []) if p is not None]
        review_age = _safe_age_seconds(now, raw.get("last_review_ts"))

        if ci_status in ("failure", "failed", "error", "timed_out"):
            findings.append(
                _make_finding(
                    category=CATEGORY_PR_BLOCKER,
                    kind="pr_ci_failing",
                    severity=SEVERITY_CRITICAL if dependent_prs else SEVERITY_HIGH,
                    target=target,
                    summary=f"{target} has failing CI status '{ci_status}' (blocking {len(dependent_prs)} queued PRs).",
                    observed_facts={
                        "pr_number": pr_num,
                        "ci_status": ci_status,
                        "dependent_pr_count": len(dependent_prs),
                        "dependent_prs": list(dependent_prs),
                    },
                    timestamp_utc=ts_utc,
                )
            )
        elif ci_status in ("pending", "in_progress", "queued"):
            findings.append(
                _make_finding(
                    category=CATEGORY_PR_BLOCKER,
                    kind="pr_ci_pending",
                    severity=SEVERITY_LOW,
                    target=target,
                    summary=f"{target} CI is still '{ci_status}' (blocking {len(dependent_prs)} queued PRs).",
                    observed_facts={
                        "pr_number": pr_num,
                        "ci_status": ci_status,
                        "dependent_pr_count": len(dependent_prs),
                        "dependent_prs": list(dependent_prs),
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if has_conflict:
            findings.append(
                _make_finding(
                    category=CATEGORY_PR_BLOCKER,
                    kind="pr_merge_conflict",
                    severity=SEVERITY_HIGH,
                    target=target,
                    summary=f"{target} has merge conflicts (state='{mergeable_state or 'conflict'}').",
                    observed_facts={
                        "pr_number": pr_num,
                        "mergeable_state": mergeable_state or "conflict",
                        "has_conflict": True,
                        "dependent_pr_count": len(dependent_prs),
                    },
                    timestamp_utc=ts_utc,
                )
            )

        if review_age is not None and review_age >= review_limit:
            findings.append(
                _make_finding(
                    category=CATEGORY_PR_BLOCKER,
                    kind="pr_stale_review",
                    severity=SEVERITY_MEDIUM,
                    target=target,
                    summary=f"{target} review has been stale for {review_age:.1f}s.",
                    observed_facts={
                        "pr_number": pr_num,
                        "age_seconds": review_age,
                        "threshold_seconds": review_limit,
                        "dependent_pr_count": len(dependent_prs),
                    },
                    timestamp_utc=ts_utc,
                )
            )

    return findings


def _action_for_finding(finding: ForensicFinding) -> RecoveryAction:
    kind = finding.kind
    target = finding.target
    facts = finding.observed_facts
    is_protected = bool(facts.get("protected_worktree", False))

    if kind == "dead_pid_lock":
        hint = f"fractalpus autopilot status --inspect-lock {target}"
        safe_auto = not is_protected
        reason = "Lock held by a confirmed dead PID; safe to inspect and reclaim lock metadata."
        action_kind = "reclaim_dead_pid_lock"
    elif kind == "stale_pid_lock":
        hint = f"fractalpus autopilot status --inspect-lock {target}"
        safe_auto = False
        reason = "Lock age exceeded threshold while PID may still be alive; verify before releasing."
        action_kind = "inspect_stale_pid_lock"
    elif kind == "worker_pid_dead":
        hint = f"fractalpus bus directory --slot {target}"
        safe_auto = True
        reason = "Worker process is dead; re-evaluate slot and trigger budgeted restart if eligible."
        action_kind = "rescue_dead_worker"
    elif kind == "restart_budget_exhausted":
        hint = f"fractalpus bus directory --slot {target}"
        safe_auto = False
        reason = "Restart budget is exhausted; escalate to parent coordinator for triage."
        action_kind = "escalate_exhausted_worker"
    elif kind == "orphaned_worktree_lock":
        hint = "git worktree list"
        safe_auto = False
        reason = "Orphaned worktree lock detected; inspect active worktrees before unlocking."
        action_kind = "inspect_orphaned_worktree_lock"
    elif kind in ("lane_idle_stall", "subtree_zero_progress"):
        hint = f"fractalpus bus directory --slot {target}"
        safe_auto = True
        reason = f"Observed {kind} on {target}; nudge or hand off stalled lane."
        action_kind = "rescue_stalled_lane"
    elif kind in ("stale_heartbeat", "missing_heartbeat", "transcript_inactive"):
        hint = f"fractalpus bus directory --slot {target}"
        safe_auto = True
        reason = f"Observed {kind} on {target}; check liveness before escalating."
        action_kind = "probe_liveness"
    elif kind == "pr_ci_failing":
        hint = f"gh pr checks {target.removeprefix('PR#')}"
        safe_auto = False
        reason = "Head-of-line PR has failing CI checks; inspect logs and unblock the train."
        action_kind = "triage_failing_pr_ci"
    elif kind == "pr_merge_conflict":
        hint = f"gh pr view {target.removeprefix('PR#')} --json mergeable,mergeStateStatus"
        safe_auto = False
        reason = "Head-of-line PR has merge conflicts; rebase or resolve cleanly."
        action_kind = "resolve_pr_conflict"
    elif kind == "pr_stale_review":
        hint = f"gh pr view {target.removeprefix('PR#')} --json reviewDecision,updatedAt"
        safe_auto = False
        reason = "PR review is stale; ping reviewer or re-route review."
        action_kind = "nudge_pr_review"
    else:
        hint = "fractalpus status"
        safe_auto = False
        reason = f"Observed {kind} on {target}; inspect state before taking action."
        action_kind = "inspect_finding"

    if not _is_non_destructive_hint(hint):
        hint = "fractalpus status"

    return RecoveryAction(
        priority=_SEVERITY_RANK.get(finding.severity, 3),
        action_kind=action_kind,
        target=target,
        reason=reason,
        non_destructive=True,
        safe_to_automate=safe_auto,
        command_hint=hint,
    )


def synthesize_recovery_actions(findings: Sequence[ForensicFinding]) -> list[RecoveryAction]:
    """Return deterministically ordered, non-destructive recovery actions for `findings`."""
    if not findings:
        return []
    actions = [_action_for_finding(f) for f in findings]
    actions.sort(key=lambda a: (a.priority, a.target, a.action_kind))
    return actions


def diagnose_stalls(
    *,
    lanes: Sequence[Mapping[str, Any]] | None = None,
    locks: Sequence[Mapping[str, Any]] | None = None,
    workers: Sequence[Mapping[str, Any]] | None = None,
    pull_requests: Sequence[Mapping[str, Any]] | None = None,
    now_ts: float | None = None,
    idle_threshold_s: float = DEFAULT_STALL_SECONDS,
    subtree_threshold_s: float = DEFAULT_SUBTREE_STALL_SECONDS,
    heartbeat_stale_s: float = DEFAULT_HEARTBEAT_STALE_SECONDS,
    stale_lock_s: float = DEFAULT_STALE_LOCK_SECONDS,
    transcript_stale_s: float = DEFAULT_TRANSCRIPT_STALE_SECONDS,
    stale_review_s: float = DEFAULT_STALE_REVIEW_SECONDS,
    protected_worktrees: Sequence[Path | str] = (),
    metadata: Mapping[str, Any] | None = None,
) -> ForensicReport:
    """Run all stall forensics checks and return a deterministic `ForensicReport`."""
    now = _safe_now(now_ts)
    findings: list[ForensicFinding] = []
    findings.extend(
        diagnose_stalled_lanes(
            lanes,
            now_ts=now,
            idle_threshold_s=idle_threshold_s,
            subtree_threshold_s=subtree_threshold_s,
            heartbeat_stale_s=heartbeat_stale_s,
        )
    )
    findings.extend(
        diagnose_hung_locks(
            locks,
            now_ts=now,
            stale_lock_s=stale_lock_s,
            protected_worktrees=protected_worktrees,
        )
    )
    findings.extend(
        diagnose_dead_workers(
            workers,
            now_ts=now,
            transcript_stale_s=transcript_stale_s,
        )
    )
    findings.extend(
        diagnose_pr_blockers(
            pull_requests,
            now_ts=now,
            stale_review_s=stale_review_s,
        )
    )
    findings.sort(key=lambda f: (_SEVERITY_RANK.get(f.severity, 3), f.category, f.target, f.kind))
    recovery_actions = synthesize_recovery_actions(findings)

    counts: dict[str, int] = {
        CATEGORY_BUS_LANE: 0,
        CATEGORY_SUBPROCESS_LOCK: 0,
        CATEGORY_DEAD_WORKER: 0,
        CATEGORY_PR_BLOCKER: 0,
    }
    for f in findings:
        counts[f.category] = counts.get(f.category, 0) + 1

    id_payload = json.dumps(
        [(f.category, f.kind, f.severity, f.target) for f in findings],
        sort_keys=True,
    )
    report_id = f"forensics-{stable_hash(id_payload)[:16]}"
    if not findings:
        summary = "No stalls, hung locks, dead workers, or PR blockers observed."
    else:
        summary = (
            f"Detected {len(findings)} finding(s) across "
            f"lanes={counts[CATEGORY_BUS_LANE]}, "
            f"locks={counts[CATEGORY_SUBPROCESS_LOCK]}, "
            f"workers={counts[CATEGORY_DEAD_WORKER]}, "
            f"prs={counts[CATEGORY_PR_BLOCKER]}."
        )
    return ForensicReport(
        report_id=report_id,
        generated_utc=_utc_now_iso(),
        summary=summary,
        findings=findings,
        recovery_actions=recovery_actions,
        observed_counts=counts,
        metadata=dict(metadata) if isinstance(metadata, Mapping) else {},
    )


def write_forensic_receipt(report: ForensicReport, receipt_path: Path | str) -> Path:
    """Persist a `ForensicReport` atomically as JSON."""
    target = Path(receipt_path)
    atomic_write_json(target, report.to_dict(), indent=2, sort_keys=True)
    return target


def build_stall_forensics_snapshot(
    *,
    slot: str,
    cid: str,
    daemon_name: str = "",
    conv_state: str = "IDLE",
    last_progress_ts: float | None = None,
    now_ts: float | None = None,
    stall_seconds: float = DEFAULT_STALL_SECONDS,
    liveness: Mapping[str, Any] | None = None,
    target_pid: int | None = None,
    dead_detected: bool = False,
    protected_worktrees: Sequence[Path | str] = (),
    receipt_path: Path | str | None = None,
) -> dict[str, Any]:
    """Build a JSON-serializable forensics snapshot for `supervisor.stall`."""
    live = dict(liveness) if isinstance(liveness, Mapping) else {}
    lanes = [
        {
            "slot": slot,
            "conversation_id": cid,
            "conv_state": conv_state,
            "busy": bool(live.get("busy", False)),
            "children_busy": bool(live.get("children_busy", False)),
            "swarm_busy": bool(live.get("swarm_busy", False)),
            "last_progress_ts": last_progress_ts,
            "last_subtree_progress_ts": last_progress_ts,
        }
    ]
    workers: list[dict[str, Any]] = []
    if dead_detected or target_pid is not None:
        workers.append(
            {
                "slot": slot,
                "conversation_id": cid,
                "pid": target_pid,
                "pid_alive": not dead_detected if target_pid is not None or dead_detected else None,
            }
        )
    report = diagnose_stalls(
        lanes=lanes,
        workers=workers,
        now_ts=now_ts,
        idle_threshold_s=stall_seconds,
        subtree_threshold_s=stall_seconds,
        protected_worktrees=protected_worktrees,
        metadata={"daemon_name": daemon_name, "slot": slot, "conversation_id": cid},
    )
    if receipt_path is not None:
        try:
            write_forensic_receipt(report, receipt_path)
        except OSError:
            pass
    return report.to_dict()
