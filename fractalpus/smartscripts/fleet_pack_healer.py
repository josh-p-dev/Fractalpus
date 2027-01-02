"""Fleet-Pack SmartScript Auto-Healer & Merge-Closeout Worktree Sanitizer.

Composes with :mod:`fractalpus.smartscripts.deopt_auto_healer` to provide:

- Fail-closed worktree sanitization for ``merge-closeout`` (relocating
  untracked ephemeral ``DONE.json`` / ``.ops/...`` artifacts to a quarantine
  directory outside the git working tree, and removing stale ``index.lock``
  files without ever touching tracked or non-ephemeral files).
- Post-commit worktree verification for ``merge-closeout``.
- Fleet-wide SmartScript healing with a zero-subprocess fast path when no
  SmartScripts are degraded, structured JSONL receipts with explicit
  provenance, and a fail-open autopilot tick entrypoint.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.ci.autonomous_ci_healer import discover_crystallized_ci_smartscripts
from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.deopt_auto_healer import (
    CAUSE_DIRTY_DONE_JSON,
    CAUSE_STALE_WORKTREE_LOCK,
    CAUSE_UNTRACKED_WORKTREE_ARTIFACT,
    AutoHealOutcome,
    DeoptDiagnosis,
    RepairPlan,
    ShadowChecker,
    _classify_ephemeral_artifact,
    _find_stale_index_lock,
    _git_status_porcelain,
    _is_tracked_file,
    apply_repair_plan,
    detect_degraded_smartscripts,
    diagnose_deopt,
    promote_smartscript_active,
    shadow_verify_preconditions,
    synthesize_repair_plan,
)
from fractalpus.smartscripts.drift_recompiler import (
    auto_recompile_drifted_packs,
    scan_drifted_packs,
)
from fractalpus.smartscripts.recorder import atomic_append_jsonl

_FLEET_RECOMPILE_COOLDOWN_SEC = 300.0
_FLEET_RECOMPILE_STATE_FILENAME = "fleet_recompile_guard.json"
_MAX_NON_CONVERGING_RETRIES = 2
_LOGGER = logging.getLogger(__name__)


def _is_virtual_fleet_target(skill_id: str) -> bool:
    """Return True for virtual ``fleet.*`` packs that should not churn-recompile."""
    sid = str(skill_id or "").strip().lower()
    return sid.startswith("fleet.")


def _report_content_hash(report: Any) -> str:
    """Compute a deterministic content hash for a drift report."""
    payload = report.to_dict() if hasattr(report, "to_dict") else {"skill_id": str(getattr(report, "skill_id", report))}
    raw = json.dumps(payload, sort_keys=True, default=str).encode("utf-8", errors="replace")
    return hashlib.sha256(raw).hexdigest()


def _load_guard_state(store_dir: Path) -> dict[str, dict[str, Any]]:
    guard_path = store_dir / _FLEET_RECOMPILE_STATE_FILENAME
    if not guard_path.is_file():
        return {}
    try:
        loaded = json.loads(guard_path.read_text(encoding="utf-8", errors="replace"))
        return loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_guard_state(store_dir: Path, state: dict[str, dict[str, Any]]) -> None:
    try:
        store_dir.mkdir(parents=True, exist_ok=True)
        (store_dir / _FLEET_RECOMPILE_STATE_FILENAME).write_text(
            json.dumps(state, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
    except OSError as exc:
        _LOGGER.warning("Failed to persist fleet recompile guard state: %s", exc)


def _is_pack_circuit_open(store_dir: Path, skill_id: str) -> bool:
    cd_path = store_dir / skill_id / ".drift_cooldown.json"
    if not cd_path.is_file():
        return False
    try:
        loaded = json.loads(cd_path.read_text(encoding="utf-8", errors="replace"))
        return isinstance(loaded, dict) and bool(loaded.get("circuit_open"))
    except (OSError, ValueError):
        return False


def _filter_drifted_packs_with_guard(
    drifted_packs: Sequence[Any],
    store_dir: Path,
    *,
    cooldown_sec: float = _FLEET_RECOMPILE_COOLDOWN_SEC,
    now_ts: float | None = None,
) -> tuple[list[Any], list[str]]:
    """Skip virtual ``fleet.*`` targets, quarantined packs, or unchanged packs within cooldown."""
    raw_now = time.time() if now_ts is None else now_ts
    if isinstance(raw_now, bool) or not isinstance(raw_now, (int, float)) or not math.isfinite(float(raw_now)):
        now = time.time()
    else:
        now = float(raw_now)
    if (
        isinstance(cooldown_sec, bool)
        or not isinstance(cooldown_sec, (int, float))
        or not math.isfinite(float(cooldown_sec))
        or float(cooldown_sec) < 0.0
    ):
        effective_cooldown = _FLEET_RECOMPILE_COOLDOWN_SEC
    else:
        effective_cooldown = float(cooldown_sec)
    state = _load_guard_state(store_dir)

    allowed: list[Any] = []
    skipped: list[str] = []
    for report in drifted_packs:
        sid = str(getattr(report, "skill_id", ""))
        if _is_virtual_fleet_target(sid):
            skipped.append(sid)
            continue
        if _is_pack_circuit_open(store_dir, sid):
            skipped.append(sid)
            continue
        chash = _report_content_hash(report)
        prev = state.get(sid) if isinstance(state.get(sid), dict) else None
        if prev is not None and prev.get("content_hash") == chash:
            if bool(prev.get("quarantined")):
                skipped.append(sid)
                continue
            last_ts = prev.get("last_ts")
            if (
                not isinstance(last_ts, bool)
                and isinstance(last_ts, (int, float))
                and math.isfinite(float(last_ts))
                and 0.0 <= (now - float(last_ts)) < effective_cooldown
            ):
                skipped.append(sid)
                continue
        prev_attempts = 0
        if prev is not None and prev.get("content_hash") == chash:
            raw_att = prev.get("non_converging_attempts")
            if isinstance(raw_att, int) and not isinstance(raw_att, bool) and raw_att >= 0:
                prev_attempts = raw_att
        state[sid] = {
            "content_hash": chash,
            "last_ts": now,
            "non_converging_attempts": prev_attempts,
            "quarantined": False,
        }
        allowed.append(report)

    if allowed:
        _save_guard_state(store_dir, state)
    return allowed, skipped


def _record_recompile_convergence(
    store_dir: Path,
    outcomes: Sequence[Any],
    *,
    drifted_after_ids: set[str],
    max_retries: int = _MAX_NON_CONVERGING_RETRIES,
) -> list[str]:
    """Update guard state after recompile outcomes and return newly quarantined skill_ids."""
    state = _load_guard_state(store_dir)
    newly_quarantined: list[str] = []
    changed = False
    for rc_outcome in outcomes:
        sid = str(getattr(rc_outcome, "skill_id", "") or "")
        if not sid:
            continue
        entry = dict(state.get(sid)) if isinstance(state.get(sid), dict) else {}
        promoted = bool(getattr(rc_outcome, "promoted", False))
        quarantined_by_recompiler = bool(getattr(rc_outcome, "skipped_quarantined", False))
        still_drifted = sid in drifted_after_ids
        if promoted and not still_drifted:
            if sid in state:
                state.pop(sid, None)
                changed = True
            continue
        raw_att = entry.get("non_converging_attempts")
        attempts = (
            raw_att + 1
            if isinstance(raw_att, int) and not isinstance(raw_att, bool) and raw_att >= 0
            else 1
        )
        entry["non_converging_attempts"] = attempts
        entry["last_error"] = str(getattr(rc_outcome, "error", "") or "")[:300]
        if quarantined_by_recompiler or attempts >= max_retries:
            entry["quarantined"] = True
            newly_quarantined.append(sid)
        state[sid] = entry
        changed = True
    if changed:
        _save_guard_state(store_dir, state)
    return newly_quarantined

__all__ = [
    "FLEET_HEAL_RECEIPTS_FILENAME",
    "PROVENANCE_DRY_RUN",
    "PROVENANCE_LIVE",
    "PROVENANCE_SYNTHETIC",
    "FleetHealReport",
    "PostCommitVerifyResult",
    "WorktreeSanitizeResult",
    "heal_fleet_smartscripts",
    "run_autopilot_smartscript_heal_tick",
    "sanitize_worktree_for_merge_closeout",
    "verify_merge_closeout_post_commit",
]

FLEET_HEAL_RECEIPTS_FILENAME = "fleet_heal_receipts.jsonl"
PROVENANCE_LIVE = "live_execution"
PROVENANCE_DRY_RUN = "dry_run"
PROVENANCE_SYNTHETIC = "synthetic_test"

_MERGE_CLOSEOUT_SKILL_ID = "merge-closeout"
_EPHEMERAL_CAUSES = frozenset(
    {
        CAUSE_DIRTY_DONE_JSON,
        CAUSE_UNTRACKED_WORKTREE_ARTIFACT,
        CAUSE_STALE_WORKTREE_LOCK,
    }
)


@dataclass(frozen=True)
class WorktreeSanitizeResult:
    """Structured result of fail-closed merge-closeout worktree sanitization."""

    worktree_path: str
    clean: bool
    relocated_artifacts: tuple[str, ...] = ()
    quarantine_dir: str = ""
    refused: bool = False
    refusal_reason: str = ""
    tracked_dirty: tuple[str, ...] = ()
    untracked_non_ephemeral: tuple[str, ...] = ()
    stale_locks_removed: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_path": self.worktree_path,
            "clean": self.clean,
            "relocated_artifacts": list(self.relocated_artifacts),
            "quarantine_dir": self.quarantine_dir,
            "refused": self.refused,
            "refusal_reason": self.refusal_reason,
            "tracked_dirty": list(self.tracked_dirty),
            "untracked_non_ephemeral": list(self.untracked_non_ephemeral),
            "stale_locks_removed": list(self.stale_locks_removed),
        }


@dataclass(frozen=True)
class PostCommitVerifyResult:
    """Structured result of post-commit worktree verification."""

    worktree_path: str
    ok: bool
    clean_worktree: bool
    tracked_dirty: tuple[str, ...] = ()
    ephemeral_artifacts: tuple[str, ...] = ()
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "worktree_path": self.worktree_path,
            "ok": self.ok,
            "clean_worktree": self.clean_worktree,
            "tracked_dirty": list(self.tracked_dirty),
            "ephemeral_artifacts": list(self.ephemeral_artifacts),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class FleetHealReport:
    """End-to-end report for a fleet SmartScript healing pass."""

    repo_root: str
    store_dir: str
    scanned: int
    degraded_before: list[str]
    healed: list[str]
    refused: list[str]
    degraded_after: list[str]
    outcomes: list[dict[str, Any]]
    receipt_path: str | None = None
    dry_run: bool = False
    provenance: str = PROVENANCE_LIVE
    duration_ms: float = 0.0
    skipped_fast_path: bool = False
    crystallized_ci_skills: list[str] = field(default_factory=list)
    drifted_before: list[str] = field(default_factory=list)
    recompiled: list[str] = field(default_factory=list)
    recompile_failed: list[str] = field(default_factory=list)
    recompile_outcomes: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "store_dir": self.store_dir,
            "scanned": self.scanned,
            "degraded_before": list(self.degraded_before),
            "healed": list(self.healed),
            "refused": list(self.refused),
            "degraded_after": list(self.degraded_after),
            "outcomes": [dict(item) for item in self.outcomes],
            "receipt_path": self.receipt_path,
            "dry_run": self.dry_run,
            "provenance": self.provenance,
            "duration_ms": self.duration_ms,
            "skipped_fast_path": self.skipped_fast_path,
            "crystallized_ci_skills": list(self.crystallized_ci_skills),
            "drifted_before": list(self.drifted_before),
            "recompiled": list(self.recompiled),
            "recompile_failed": list(self.recompile_failed),
            "recompile_outcomes": [dict(item) for item in self.recompile_outcomes],
        }


def _resolve_git_dir(worktree: Path) -> Path | None:
    """Resolve the git metadata directory for ``worktree``."""
    dot_git = worktree / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            content = dot_git.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        for line in content.splitlines():
            if line.strip().lower().startswith("gitdir:"):
                raw = line.split(":", 1)[1].strip()
                gitdir = Path(raw)
                if not gitdir.is_absolute():
                    gitdir = (worktree / gitdir).resolve()
                return gitdir
    return None


def _quarantine_dir_for_worktree(
    worktree: Path,
    quarantine_root: str | Path | None,
) -> Path:
    """Return a timestamped quarantine directory outside the git working tree."""
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    if quarantine_root is not None:
        return Path(quarantine_root) / ts_slug
    gitdir = _resolve_git_dir(worktree)
    if gitdir is not None:
        return gitdir / "fractalpus-quarantine" / ts_slug
    return worktree.parent / ".fractalpus-quarantine" / ts_slug


def sanitize_worktree_for_merge_closeout(
    worktree_path: str | Path,
    *,
    quarantine_root: str | Path | None = None,
    dry_run: bool = False,
    stale_lock_age_seconds: float = 300.0,
) -> WorktreeSanitizeResult:
    """Safely sanitize a worktree for ``merge-closeout`` (fail-closed).

    - Never deletes or reverts tracked files or non-ephemeral untracked files.
    - Relocates untracked ephemeral artifacts (``DONE.json``, ``.ops/...``) to
      a quarantine directory outside the git working tree.
    - Removes ``index.lock`` only when its age is at least
      ``stale_lock_age_seconds``.
    """
    wt = Path(worktree_path)
    if (
        isinstance(stale_lock_age_seconds, bool)
        or not isinstance(stale_lock_age_seconds, (int, float))
        or not math.isfinite(float(stale_lock_age_seconds))
        or float(stale_lock_age_seconds) < 0.0
    ):
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            refused=True,
            refusal_reason=f"Invalid stale_lock_age_seconds: {stale_lock_age_seconds!r}",
        )
    if not wt.is_dir():
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            refused=True,
            refusal_reason=f"Worktree directory does not exist: {wt}",
        )

    stale_locks_removed: list[str] = []
    lock_path = _find_stale_index_lock(wt)
    if lock_path is not None:
        try:
            lock_age = time.time() - lock_path.stat().st_mtime
        except OSError as exc:
            return WorktreeSanitizeResult(
                worktree_path=str(wt),
                clean=False,
                refused=True,
                refusal_reason=f"Unable to stat index.lock {lock_path}: {exc}",
            )
        if lock_age >= stale_lock_age_seconds:
            if not dry_run:
                try:
                    lock_path.unlink()
                except OSError as exc:
                    return WorktreeSanitizeResult(
                        worktree_path=str(wt),
                        clean=False,
                        refused=True,
                        refusal_reason=f"Failed to remove stale index.lock {lock_path}: {exc}",
                    )
            stale_locks_removed.append(str(lock_path))

    ok, status_lines, git_err = _git_status_porcelain(wt)
    if not ok:
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            refused=True,
            refusal_reason=f"git status failed: {git_err}",
            stale_locks_removed=tuple(stale_locks_removed),
        )

    tracked_dirty: list[str] = []
    untracked_non_ephemeral: list[str] = []
    ephemeral_paths: list[str] = []

    for line in status_lines:
        code = line[:2]
        rel_path = line[3:].strip()
        if code != "??":
            tracked_dirty.append(rel_path)
        elif _classify_ephemeral_artifact(rel_path) is not None:
            ephemeral_paths.append(rel_path)
        else:
            untracked_non_ephemeral.append(rel_path)

    if tracked_dirty or untracked_non_ephemeral:
        reasons: list[str] = []
        if tracked_dirty:
            reasons.append(f"tracked dirty files: {', '.join(tracked_dirty)}")
        if untracked_non_ephemeral:
            reasons.append(
                f"untracked non-ephemeral files: {', '.join(untracked_non_ephemeral)}"
            )
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            refused=True,
            refusal_reason=f"Refusing to sanitize worktree ({'; '.join(reasons)})",
            tracked_dirty=tuple(tracked_dirty),
            untracked_non_ephemeral=tuple(untracked_non_ephemeral),
            stale_locks_removed=tuple(stale_locks_removed),
        )

    active_lock = _find_stale_index_lock(wt)
    if active_lock is not None and not dry_run:
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            refused=True,
            refusal_reason=f"Active (non-stale) index.lock present: {active_lock}",
            stale_locks_removed=tuple(stale_locks_removed),
        )

    if not ephemeral_paths:
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=active_lock is None or dry_run,
            stale_locks_removed=tuple(stale_locks_removed),
        )

    wt_resolved = wt.resolve()
    for rel_path in ephemeral_paths:
        if _is_tracked_file(wt, rel_path):
            return WorktreeSanitizeResult(
                worktree_path=str(wt),
                clean=False,
                refused=True,
                refusal_reason=f"Refusing to relocate git-tracked file: {rel_path}",
                tracked_dirty=(rel_path,),
                stale_locks_removed=tuple(stale_locks_removed),
            )
        if Path(rel_path).is_absolute():
            return WorktreeSanitizeResult(
                worktree_path=str(wt),
                clean=False,
                refused=True,
                refusal_reason=f"Refusing to relocate absolute path: {rel_path}",
                stale_locks_removed=tuple(stale_locks_removed),
            )
        candidate = (wt / rel_path).resolve()
        try:
            candidate.relative_to(wt_resolved)
        except ValueError:
            return WorktreeSanitizeResult(
                worktree_path=str(wt),
                clean=False,
                refused=True,
                refusal_reason=f"Refusing to relocate path escaping worktree: {rel_path}",
                stale_locks_removed=tuple(stale_locks_removed),
            )

    q_dir = _quarantine_dir_for_worktree(wt, quarantine_root)
    if dry_run:
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            relocated_artifacts=tuple(ephemeral_paths),
            quarantine_dir=str(q_dir),
            stale_locks_removed=tuple(stale_locks_removed),
        )

    relocated: list[str] = []
    try:
        q_dir.mkdir(parents=True, exist_ok=True)
        for rel_path in ephemeral_paths:
            src = wt / rel_path
            dst = q_dir / rel_path
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.exists() or src.is_symlink():
                shutil.move(str(src), str(dst))
                relocated.append(rel_path)
    except OSError as exc:
        return WorktreeSanitizeResult(
            worktree_path=str(wt),
            clean=False,
            relocated_artifacts=tuple(relocated),
            quarantine_dir=str(q_dir),
            refused=True,
            refusal_reason=f"Failed to relocate ephemeral artifacts to quarantine: {exc}",
            stale_locks_removed=tuple(stale_locks_removed),
        )

    return WorktreeSanitizeResult(
        worktree_path=str(wt),
        clean=True,
        relocated_artifacts=tuple(relocated),
        quarantine_dir=str(q_dir),
        stale_locks_removed=tuple(stale_locks_removed),
    )


def verify_merge_closeout_post_commit(
    worktree_path: str | Path,
) -> PostCommitVerifyResult:
    """Verify a worktree is completely clean after ``merge-closeout``."""
    wt = Path(worktree_path)
    if not wt.is_dir():
        return PostCommitVerifyResult(
            worktree_path=str(wt),
            ok=False,
            clean_worktree=False,
            reason=f"Worktree directory does not exist: {wt}",
        )

    stale_lock = _find_stale_index_lock(wt)
    if stale_lock is not None:
        return PostCommitVerifyResult(
            worktree_path=str(wt),
            ok=False,
            clean_worktree=False,
            reason=f"Stale index.lock present: {stale_lock}",
        )

    ok, status_lines, git_err = _git_status_porcelain(wt)
    if not ok:
        return PostCommitVerifyResult(
            worktree_path=str(wt),
            ok=False,
            clean_worktree=False,
            reason=f"git status failed: {git_err}",
        )

    tracked_dirty: list[str] = []
    ephemeral_artifacts: list[str] = []
    untracked_other: list[str] = []

    for line in status_lines:
        code = line[:2]
        rel_path = line[3:].strip()
        if code != "??":
            tracked_dirty.append(rel_path)
        elif _classify_ephemeral_artifact(rel_path) is not None:
            ephemeral_artifacts.append(rel_path)
        else:
            untracked_other.append(rel_path)

    if not tracked_dirty and not ephemeral_artifacts and not untracked_other:
        return PostCommitVerifyResult(
            worktree_path=str(wt),
            ok=True,
            clean_worktree=True,
            reason="clean",
        )

    parts: list[str] = []
    if tracked_dirty:
        parts.append(f"tracked_dirty={len(tracked_dirty)}")
    if ephemeral_artifacts:
        parts.append(f"ephemeral_artifacts={len(ephemeral_artifacts)}")
    if untracked_other:
        parts.append(f"untracked_non_ephemeral={len(untracked_other)}")
    return PostCommitVerifyResult(
        worktree_path=str(wt),
        ok=False,
        clean_worktree=False,
        tracked_dirty=tuple(tracked_dirty),
        ephemeral_artifacts=tuple(ephemeral_artifacts),
        reason=f"Worktree not clean: {', '.join(parts)}",
    )


def _select_diagnosis_and_worktree(
    skill_id: str,
    *,
    store_dir: Path,
    candidate_worktrees: Sequence[Path],
    repo_root: Path,
) -> tuple[Path, DeoptDiagnosis, RepairPlan]:
    """Diagnose ``skill_id`` across candidate worktrees, preferring safe-to-repair matches."""
    first_result: tuple[Path, DeoptDiagnosis, RepairPlan] | None = None
    for wt in candidate_worktrees:
        diag = diagnose_deopt(
            skill_id,
            store_dir=store_dir,
            worktree=wt,
            repo_root=repo_root,
        )
        plan = synthesize_repair_plan(diag, worktree=wt)
        if not plan.refused:
            return wt, diag, plan
        if first_result is None:
            first_result = (wt, diag, plan)

    assert first_result is not None
    return first_result


def heal_fleet_smartscripts(
    repo_root: str | Path,
    *,
    worktrees: Sequence[str | Path] | None = None,
    store_dir: str | Path | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
    shadow_checker: ShadowChecker | None = None,
) -> FleetHealReport:
    """Scan and heal degraded fleet SmartScripts with a zero-subprocess fast path."""
    t0 = time.perf_counter()
    resolved_repo = Path(repo_root)
    resolved_store = (
        Path(store_dir)
        if store_dir is not None
        else resolved_repo / ".ops" / "smartscripts"
    )
    resolved_provenance = (
        provenance
        if provenance is not None
        else (PROVENANCE_DRY_RUN if dry_run else PROVENANCE_LIVE)
    )

    crystallized_ci_skills = list(discover_crystallized_ci_smartscripts(resolved_store))
    degraded_before = detect_degraded_smartscripts(resolved_store)
    drifted_packs = scan_drifted_packs(resolved_store, repo_root=resolved_repo)
    drifted_before = [report.skill_id for report in drifted_packs]
    if not degraded_before and not drifted_packs:
        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return FleetHealReport(
            repo_root=str(resolved_repo),
            store_dir=str(resolved_store),
            scanned=0,
            degraded_before=[],
            healed=[],
            refused=[],
            degraded_after=[],
            outcomes=[],
            receipt_path=None,
            dry_run=dry_run,
            provenance=resolved_provenance,
            duration_ms=duration_ms,
            skipped_fast_path=True,
            crystallized_ci_skills=crystallized_ci_skills,
            drifted_before=[],
            recompiled=[],
            recompile_failed=[],
            recompile_outcomes=[],
        )

    candidate_worktrees = (
        [Path(w) for w in worktrees] if worktrees else [resolved_repo]
    )

    healed: list[str] = []
    refused: list[str] = []
    outcomes: list[dict[str, Any]] = []

    for skill_id in degraded_before:
        wt, diagnosis, plan = _select_diagnosis_and_worktree(
            skill_id,
            store_dir=resolved_store,
            candidate_worktrees=candidate_worktrees,
            repo_root=resolved_repo,
        )

        if plan.refused:
            outcome = AutoHealOutcome(
                skill_id=skill_id,
                healed=False,
                promoted=False,
                status="rejected_unsafe",
                diagnosis=diagnosis,
                repair_plan=plan,
                error=plan.refusal_reason,
            )
            refused.append(skill_id)
            outcomes.append(outcome.to_dict())
            continue

        if dry_run:
            outcome = AutoHealOutcome(
                skill_id=skill_id,
                healed=False,
                promoted=False,
                status="dry_run",
                diagnosis=diagnosis,
                repair_plan=plan,
            )
            outcomes.append(outcome.to_dict())
            continue

        sanitize_details: dict[str, Any] | None = None
        if (
            skill_id == _MERGE_CLOSEOUT_SKILL_ID
            and diagnosis.cause_class in _EPHEMERAL_CAUSES
        ):
            san = sanitize_worktree_for_merge_closeout(wt, dry_run=False)
            sanitize_details = san.to_dict()
            if san.refused or not san.clean:
                outcome = AutoHealOutcome(
                    skill_id=skill_id,
                    healed=False,
                    promoted=False,
                    status="rejected_unsafe",
                    diagnosis=diagnosis,
                    repair_plan=plan,
                    shadow_details={"sanitize": sanitize_details},
                    error=san.refusal_reason
                    or "Worktree sanitization did not leave worktree clean.",
                )
                refused.append(skill_id)
                outcomes.append(outcome.to_dict())
                continue
        else:
            ok_apply, _applied, apply_err = apply_repair_plan(plan, worktree=wt)
            if not ok_apply:
                outcome = AutoHealOutcome(
                    skill_id=skill_id,
                    healed=False,
                    promoted=False,
                    status="rejected_unsafe",
                    diagnosis=diagnosis,
                    repair_plan=plan,
                    error=apply_err,
                )
                refused.append(skill_id)
                outcomes.append(outcome.to_dict())
                continue

        shadow_ok, shadow_details = shadow_verify_preconditions(
            skill_id,
            worktree=wt,
            shadow_checker=shadow_checker,
        )
        if sanitize_details is not None:
            shadow_details["sanitize"] = sanitize_details

        if skill_id == _MERGE_CLOSEOUT_SKILL_ID:
            post_verify = verify_merge_closeout_post_commit(wt)
            shadow_details["post_commit_verify"] = post_verify.to_dict()
            if not post_verify.ok:
                shadow_ok = False
                shadow_details.setdefault(
                    "error",
                    post_verify.reason or "Post-commit verification failed.",
                )

        if not shadow_ok:
            outcome = AutoHealOutcome(
                skill_id=skill_id,
                healed=False,
                promoted=False,
                status="rejected_shadow_failed",
                diagnosis=diagnosis,
                repair_plan=plan,
                shadow_verified=False,
                shadow_details=shadow_details,
                error=str(
                    shadow_details.get("error") or "Shadow verification failed."
                ),
            )
            refused.append(skill_id)
            outcomes.append(outcome.to_dict())
            continue

        skill_receipt = promote_smartscript_active(
            resolved_store,
            skill_id,
            diagnosis=diagnosis,
            shadow_details=shadow_details,
        )
        outcome = AutoHealOutcome(
            skill_id=skill_id,
            healed=True,
            promoted=True,
            status="healed",
            diagnosis=diagnosis,
            repair_plan=plan,
            shadow_verified=True,
            shadow_details=shadow_details,
            receipt_path=str(skill_receipt),
        )
        healed.append(skill_id)
        outcomes.append(outcome.to_dict())

    recompiled: list[str] = []
    recompile_failed: list[str] = []
    recompile_outcomes: list[dict[str, Any]] = []
    if drifted_packs:
        guarded_packs, _skipped_guard = _filter_drifted_packs_with_guard(
            drifted_packs, resolved_store
        )
        raw_recompile_outcomes = (
            auto_recompile_drifted_packs(
                resolved_store,
                repo_root=resolved_repo,
                dry_run=dry_run,
                provenance=resolved_provenance,
                drifted_reports=guarded_packs,
            )
            if guarded_packs
            else []
        )
        for rc_outcome in raw_recompile_outcomes:
            recompile_outcomes.append(rc_outcome.to_dict())
            if rc_outcome.promoted:
                recompiled.append(rc_outcome.skill_id)
            elif not dry_run:
                recompile_failed.append(rc_outcome.skill_id)
        if not dry_run and raw_recompile_outcomes:
            post_drifted_ids = {
                r.skill_id for r in scan_drifted_packs(resolved_store, repo_root=resolved_repo)
            }
            _record_recompile_convergence(
                resolved_store,
                raw_recompile_outcomes,
                drifted_after_ids=post_drifted_ids,
            )

    degraded_after = detect_degraded_smartscripts(resolved_store)
    duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    scanned_count = len(set(degraded_before) | set(drifted_before))

    receipt_path: str | None = None
    if not dry_run:
        receipt_file = resolved_store / FLEET_HEAL_RECEIPTS_FILENAME
        atomic_append_jsonl(
            receipt_file,
            {
                "schema_version": "1.0",
                "event": "smartscript.fleet_heal",
                "ts_utc": _utc_now_iso(),
                "provenance": resolved_provenance,
                "repo_root": str(resolved_repo),
                "store_dir": str(resolved_store),
                "scanned": scanned_count,
                "degraded_before": list(degraded_before),
                "healed": list(healed),
                "refused": list(refused),
                "degraded_after": list(degraded_after),
                "dry_run": dry_run,
                "duration_ms": duration_ms,
                "crystallized_ci_skills": list(crystallized_ci_skills),
                "drifted_before": list(drifted_before),
                "recompiled": list(recompiled),
                "recompile_failed": list(recompile_failed),
                "recompile_outcomes": [dict(item) for item in recompile_outcomes],
            },
        )
        receipt_path = str(receipt_file)

    return FleetHealReport(
        repo_root=str(resolved_repo),
        store_dir=str(resolved_store),
        scanned=scanned_count,
        degraded_before=degraded_before,
        healed=healed,
        refused=refused,
        degraded_after=degraded_after,
        outcomes=outcomes,
        receipt_path=receipt_path,
        dry_run=dry_run,
        provenance=resolved_provenance,
        duration_ms=duration_ms,
        skipped_fast_path=False,
        crystallized_ci_skills=crystallized_ci_skills,
        drifted_before=drifted_before,
        recompiled=recompiled,
        recompile_failed=recompile_failed,
        recompile_outcomes=recompile_outcomes,
    )


def run_autopilot_smartscript_heal_tick(
    repo_root: str | Path,
    *,
    worktrees: Sequence[str | Path] | None = None,
    store_dir: str | Path | None = None,
    dry_run: bool = False,
    provenance: str | None = None,
) -> dict[str, Any]:
    """Idempotent, fast, fail-open autopilot tick wrapping ``heal_fleet_smartscripts``."""
    resolved_repo = Path(repo_root)
    resolved_store = (
        Path(store_dir)
        if store_dir is not None
        else resolved_repo / ".ops" / "smartscripts"
    )
    resolved_provenance = (
        provenance
        if provenance is not None
        else (PROVENANCE_DRY_RUN if dry_run else PROVENANCE_LIVE)
    )
    try:
        report = heal_fleet_smartscripts(
            resolved_repo,
            worktrees=worktrees,
            store_dir=resolved_store,
            dry_run=dry_run,
            provenance=resolved_provenance,
        )
        payload = report.to_dict()
        payload["ok"] = True
        return payload
    except Exception as exc:  # noqa: BLE001 — fail-open autopilot tick
        fallback = FleetHealReport(
            repo_root=str(resolved_repo),
            store_dir=str(resolved_store),
            scanned=0,
            degraded_before=[],
            healed=[],
            refused=[],
            degraded_after=[],
            outcomes=[],
            receipt_path=None,
            dry_run=dry_run,
            provenance=resolved_provenance,
            duration_ms=0.0,
            skipped_fast_path=False,
        ).to_dict()
        fallback["ok"] = False
        fallback["error"] = str(exc)
        return fallback
