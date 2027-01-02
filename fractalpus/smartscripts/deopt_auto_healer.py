"""SmartScript Degradation Auto-Healer & Post-Commit Deopt Analyzer.

Diagnoses degraded SmartScripts (including ``POST_COMMIT_DEOPT`` caused by
untracked ``DONE.json`` or ephemeral ``.ops`` artifacts in git worktrees, and
stale ``.git/index.lock`` preconditions), synthesizes safe idempotent
precondition repairs, shadow-verifies the repaired preconditions, and only
promotes back to ``active``/``healthy`` ``$0`` status when shadow verification
passes cleanly.

Refuses unsafe/unknown causes and tracked-file mutations fail-closed.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _utc_now_iso
from fractalpus.smartscripts.healer import (
    _health_lock,
    _read_state_file,
    sync_health_record_fields,
)
from fractalpus.smartscripts.recorder import atomic_append_jsonl
from fractalpus.smartscripts.runtime_cells.store import _atomic_write_json
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = [
    "CAUSE_DIRTY_DONE_JSON",
    "CAUSE_MISSING_PRECONDITION",
    "CAUSE_STALE_WORKTREE_LOCK",
    "CAUSE_UNKNOWN_UNSAFE",
    "CAUSE_UNTRACKED_WORKTREE_ARTIFACT",
    "SAFE_REPAIR_CAUSES",
    "AutoHealOutcome",
    "DeoptDiagnosis",
    "HealRolloutOutcome",
    "RepairPlan",
    "apply_repair_plan",
    "auto_heal_degraded_smartscripts",
    "auto_heal_smartscript",
    "detect_degraded_smartscripts",
    "diagnose_deopt",
    "heal_and_evaluate_canary_rollout",
    "promote_smartscript_active",
    "record_shadow_failure_and_maybe_quarantine",
    "shadow_verify_preconditions",
    "synthesize_repair_plan",
]

CAUSE_DIRTY_DONE_JSON = "dirty_done_json"
CAUSE_UNTRACKED_WORKTREE_ARTIFACT = "untracked_worktree_artifact"
CAUSE_STALE_WORKTREE_LOCK = "stale_worktree_lock"
CAUSE_MISSING_PRECONDITION = "missing_precondition"
CAUSE_UNKNOWN_UNSAFE = "unknown_unsafe"

SAFE_REPAIR_CAUSES: frozenset[str] = frozenset(
    {
        CAUSE_DIRTY_DONE_JSON,
        CAUSE_UNTRACKED_WORKTREE_ARTIFACT,
        CAUSE_STALE_WORKTREE_LOCK,
    }
)

_EPHEMERAL_DIR_PREFIXES: tuple[str, ...] = (".ops/",)
_EPHEMERAL_FILENAMES: frozenset[str] = frozenset({"DONE.json"})
_WIN_PATH_RE = re.compile(r"[A-Za-z]:[\\/][^\s\"']+")
_POSIX_HOME_PATH_RE = re.compile(r"/(?:Users|home|root)/[^\s\"']+")

ShadowChecker = Callable[[str, Path], tuple[bool, dict[str, Any]]]


def scrub_machine_paths_from_slug(raw_slug: str) -> str:
    """Scrub Windows drive prefixes and POSIX home paths from a SmartScript slug."""
    cleaned = _WIN_PATH_RE.sub("local-path", str(raw_slug or ""))
    cleaned = _POSIX_HOME_PATH_RE.sub("local-path", cleaned)
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", cleaned).strip("-._")
    return cleaned or "unnamed-skill"


def _is_finite_number(value: Any) -> bool:
    """Return True iff ``value`` is a non-bool int/float and finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def compute_recommended_timeout_s(
    steps: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] | None = None,
    *,
    base_timeout_s: float = 15.0,
) -> float:
    """Compute a bounded ``recommended_timeout_s`` from step definitions using ``enumerate(steps)``."""
    if not _is_finite_number(base_timeout_s) or float(base_timeout_s) <= 0.0:
        raise ValueError(f"base_timeout_s must be a positive finite number, got {base_timeout_s!r}")
    total = float(base_timeout_s)
    if steps:
        for step_idx, step in enumerate(steps):
            _idx = step.get("step_index", step_idx)
            step_t = step.get("timeout_s") if "timeout_s" in step else step.get("timeout_sec")
            if step_t is not None:
                if not _is_finite_number(step_t) or float(step_t) <= 0.0:
                    raise ValueError(
                        f"step[{_idx}] timeout must be a positive finite number, got {step_t!r}"
                    )
                total += float(step_t)
            else:
                total += 5.0
    return round(min(max(total, 5.0), 600.0), 3)


def dedup_pending_pre_invocation_notices(
    notices: list[dict[str, Any]],
    *,
    ttl_seconds: float = 300.0,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Drop expired notices (TTL) and deduplicate repeated notice keys."""
    if not _is_finite_number(ttl_seconds) or float(ttl_seconds) < 0.0:
        raise ValueError(f"ttl_seconds must be a non-negative finite number, got {ttl_seconds!r}")
    if now_ts is not None and not _is_finite_number(now_ts):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")
    now = float(time.time() if now_ts is None else now_ts)
    ttl = float(ttl_seconds)
    seen: set[str] = set()
    kept: list[dict[str, Any]] = []
    for notice in notices:
        if not isinstance(notice, dict):
            continue
        ts = notice.get("ts") if "ts" in notice else notice.get("created_ts")
        if ts is not None:
            if not _is_finite_number(ts):
                continue
            if (now - float(ts)) > ttl:
                continue
        key = str(notice.get("key") or notice.get("notice_id") or notice.get("message") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        kept.append(notice)
    return kept


@dataclass(frozen=True)
class DeoptDiagnosis:
    """Structured root-cause diagnosis for a degraded SmartScript."""

    skill_id: str
    cause_class: str
    deopt_code: str
    reason: str
    artifacts: tuple[str, ...] = ()
    safe_to_repair: bool = False
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "cause_class": self.cause_class,
            "deopt_code": self.deopt_code,
            "reason": self.reason,
            "artifacts": list(self.artifacts),
            "safe_to_repair": self.safe_to_repair,
            "evidence": dict(self.evidence),
        }


@dataclass(frozen=True)
class RepairPlan:
    """Safe, idempotent precondition repair plan (or fail-closed refusal)."""

    skill_id: str
    cause_class: str
    actions: tuple[dict[str, Any], ...] = ()
    target_paths: tuple[str, ...] = ()
    refused: bool = False
    refusal_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "cause_class": self.cause_class,
            "actions": [dict(a) for a in self.actions],
            "target_paths": list(self.target_paths),
            "refused": self.refused,
            "refusal_reason": self.refusal_reason,
        }


@dataclass(frozen=True)
class AutoHealOutcome:
    """End-to-end outcome of diagnosing, repairing, verifying, and promoting a skill."""

    skill_id: str
    healed: bool
    promoted: bool
    status: str
    diagnosis: DeoptDiagnosis
    repair_plan: RepairPlan | None = None
    shadow_verified: bool = False
    shadow_details: dict[str, Any] = field(default_factory=dict)
    receipt_path: str | None = None
    error: str = ""
    health_state: str = "unknown"
    recommended_timeout_s: float = 15.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "healed": self.healed,
            "promoted": self.promoted,
            "status": self.status,
            "health_state": self.health_state if self.health_state != "unknown" else ("healthy" if self.healed else self.status),
            "recommended_timeout_s": self.recommended_timeout_s,
            "diagnosis": self.diagnosis.to_dict(),
            "repair_plan": self.repair_plan.to_dict() if self.repair_plan else None,
            "shadow_verified": self.shadow_verified,
            "shadow_details": dict(self.shadow_details),
            "receipt_path": self.receipt_path,
            "error": self.error,
        }


def _tail_text(value: Any, *, limit: int = 1000) -> str:
    """Return a bounded UTF-8 text tail for subprocess stdout/stderr capture."""
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = str(value)
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[-limit:]


def _compute_heal_content_hash(diagnosis: DeoptDiagnosis) -> str:
    """Compute a deterministic content hash for a deopt diagnosis state."""
    payload = {
        "skill_id": diagnosis.skill_id,
        "cause_class": diagnosis.cause_class,
        "deopt_code": diagnosis.deopt_code,
        "artifacts": sorted(diagnosis.artifacts),
        "reason": diagnosis.reason,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _check_heal_cooldown(
    health: Mapping[str, Any],
    content_hash: str,
    *,
    now_ts: float,
) -> tuple[bool, float]:
    """Return ``(active, cooldown_until_ts)`` if ``content_hash`` is in cooldown."""
    last_hash = str(health.get("last_heal_content_hash") or "")
    raw_until = health.get("heal_cooldown_until_ts")
    if last_hash != content_hash or not _is_finite_number(raw_until):
        return False, 0.0
    until_ts = float(raw_until)
    if now_ts < until_ts:
        return True, until_ts
    return False, until_ts


def _record_heal_failure_cooldown(
    store_dir: Path,
    skill_id: str,
    *,
    content_hash: str,
    error: str,
    cooldown_s: float,
    now_ts: float,
    stdout_tail: str = "",
    stderr_tail: str = "",
) -> None:
    """Persist content-hash cooldown metadata on heal failure to break retry loops."""
    if cooldown_s <= 0.0:
        return
    skill_dir = store_dir / skill_id
    if not skill_dir.is_dir():
        return
    with _health_lock(skill_dir):
        health = _read_state_file(skill_dir / "health.json")
        same_hash = str(health.get("last_heal_content_hash") or "") == content_hash
        prev_attempts = health.get("heal_attempt_count")
        attempt_count = (
            int(prev_attempts) + 1
            if same_hash and isinstance(prev_attempts, int) and not isinstance(prev_attempts, bool) and prev_attempts >= 0
            else 1
        )
        sync_health_record_fields(health, "degraded", skill_id=skill_id)
        health.update(
            {
                "last_heal_content_hash": content_hash,
                "last_heal_attempt_ts": now_ts,
                "heal_cooldown_until_ts": now_ts + cooldown_s,
                "heal_attempt_count": attempt_count,
                "last_error": _tail_text(error, limit=500),
                "last_stdout_tail": _tail_text(stdout_tail),
                "last_stderr_tail": _tail_text(stderr_tail),
            }
        )
        _atomic_write_json(skill_dir / "health.json", health)


def _run_git(worktree: Path, args: list[str]) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            check=False,
            cwd=str(worktree),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            shell=False,
            **windows_silent_subprocess_kwargs(),
        )
        return proc.returncode, proc.stdout, proc.stderr
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)


def _git_status_porcelain(worktree: Path) -> tuple[bool, list[str], str]:
    rc, stdout, stderr = _run_git(worktree, ["status", "--porcelain=v1", "-uall"])
    if rc != 0:
        return False, [], stderr.strip() or f"git status failed (rc={rc})"
    lines = [line for line in stdout.splitlines() if line.strip()]
    return True, lines, ""


def _is_tracked_file(worktree: Path, rel_path: str) -> bool:
    rc, _stdout, _stderr = _run_git(worktree, ["ls-files", "--error-unmatch", "--", rel_path])
    return rc == 0


def _classify_ephemeral_artifact(rel_path: str) -> str | None:
    norm = rel_path.replace("\\", "/").lstrip("./")
    basename = norm.rsplit("/", 1)[-1]
    if basename in _EPHEMERAL_FILENAMES:
        return CAUSE_DIRTY_DONE_JSON
    if any(norm.startswith(prefix) for prefix in _EPHEMERAL_DIR_PREFIXES):
        return CAUSE_UNTRACKED_WORKTREE_ARTIFACT
    return None


def _is_skill_degraded(health: Mapping[str, Any], active: Mapping[str, Any]) -> bool:
    for record in (health, active):
        state = str(
            record.get("health_state")
            or record.get("skill_status")
            or record.get("status")
            or record.get("state")
            or ""
        ).strip().lower()
        if state in ("degraded", "post_commit_deopt"):
            return True
        if record.get("degraded") is True:
            return True
        if str(record.get("deopt_code") or record.get("last_deopt_code") or "").strip().upper() == "POST_COMMIT_DEOPT":
            return True
    return False


def _is_skill_vetoed(health: Mapping[str, Any], active: Mapping[str, Any]) -> bool:
    for record in (health, active):
        state = str(
            record.get("health_state")
            or record.get("skill_status")
            or record.get("status")
            or record.get("state")
            or ""
        ).strip().lower()
        if state in ("retired", "quarantined"):
            return True
        if record.get("retired") or record.get("quarantined"):
            return True
    return False


def _read_recent_deopt_events(
    skill_dir: Path,
    skill_id: str,
    repo_root: Path | None = None,
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    candidates: list[Path] = [skill_dir / "exec_receipts.jsonl"]
    if repo_root is not None:
        candidates.append(repo_root / ".ops" / "rsi" / "events.jsonl")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for raw in lines[-50:]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(obj, dict):
                continue
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else obj
            if payload.get("skill_id") == skill_id or obj.get("skill_id") == skill_id:
                events.append(obj)
    return events


def detect_degraded_smartscripts(store_dir: Path) -> list[str]:
    """Return sorted skill IDs in ``store_dir`` currently marked degraded or deopted."""
    if not store_dir.is_dir():
        return []
    degraded: list[str] = []
    for entry in sorted(store_dir.iterdir(), key=lambda p: p.name):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        try:
            health = _read_state_file(entry / "health.json")
            active = _read_state_file(entry / "active.json")
        except (OSError, ValueError):
            continue
        if _is_skill_vetoed(health, active):
            continue
        if _is_skill_degraded(health, active):
            degraded.append(entry.name)
    return degraded


def _find_stale_index_lock(worktree: Path) -> Path | None:
    dot_git = worktree / ".git"
    if dot_git.is_dir():
        lock = dot_git / "index.lock"
        return lock if lock.is_file() else None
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
                lock = gitdir / "index.lock"
                return lock if lock.is_file() else None
    return None


def diagnose_deopt(
    skill_id: str,
    *,
    store_dir: Path,
    worktree: Path | None = None,
    repo_root: Path | None = None,
) -> DeoptDiagnosis:
    """Inspect store state, deopt telemetry, and git worktree to classify root cause."""
    skill_dir = store_dir / skill_id
    try:
        health = _read_state_file(skill_dir / "health.json")
        active = _read_state_file(skill_dir / "active.json")
    except (OSError, ValueError) as exc:
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_UNKNOWN_UNSAFE,
            deopt_code="UNREADABLE_STATE",
            reason=f"Could not read state files: {exc}",
            safe_to_repair=False,
        )

    if _is_skill_vetoed(health, active):
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_UNKNOWN_UNSAFE,
            deopt_code="VETOED_SKILL",
            reason="Skill is retired or quarantined; refusing automatic repair fail-closed.",
            safe_to_repair=False,
            evidence={
                "health_state": health.get("health_state") or active.get("health_state") or "",
                "retired": bool(health.get("retired") or active.get("retired")),
                "quarantined": bool(health.get("quarantined") or active.get("quarantined")),
            },
        )

    deopt_code = str(
        health.get("deopt_code")
        or health.get("last_deopt_code")
        or active.get("deopt_code")
        or active.get("last_deopt_code")
        or ""
    ).strip()
    events = _read_recent_deopt_events(skill_dir, skill_id, repo_root=repo_root)
    if not deopt_code:
        for ev in reversed(events):
            payload = ev.get("payload") if isinstance(ev.get("payload"), dict) else ev
            code = str(payload.get("deopt_code") or "").strip()
            if code:
                deopt_code = code
                break

    evidence: dict[str, Any] = {
        "health_state": health.get("health_state") or active.get("health_state") or "",
        "last_error": str(health.get("last_error") or health.get("error_message") or "")[:300],
        "event_count": len(events),
    }

    if worktree is None or not worktree.is_dir():
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_MISSING_PRECONDITION,
            deopt_code=deopt_code or "MISSING_WORKTREE",
            reason="No valid worktree directory provided for diagnosis.",
            safe_to_repair=False,
            evidence=evidence,
        )

    stale_lock = _find_stale_index_lock(worktree)
    ok, status_lines, git_err = _git_status_porcelain(worktree)
    if not ok:
        evidence["git_error"] = git_err
        if stale_lock is not None:
            return DeoptDiagnosis(
                skill_id=skill_id,
                cause_class=CAUSE_STALE_WORKTREE_LOCK,
                deopt_code=deopt_code or "STALE_INDEX_LOCK",
                reason=f"Stale git index lock detected: {stale_lock}",
                artifacts=(str(stale_lock),),
                safe_to_repair=True,
                evidence=evidence,
            )
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_UNKNOWN_UNSAFE,
            deopt_code=deopt_code or "GIT_STATUS_FAILED",
            reason=f"Unable to inspect git worktree status: {git_err}",
            safe_to_repair=False,
            evidence=evidence,
        )

    ephemeral_done: list[str] = []
    ephemeral_other: list[str] = []
    unsafe_dirty: list[str] = []

    for line in status_lines:
        code = line[:2]
        rel_path = line[3:].strip()
        if code == "??":
            kind = _classify_ephemeral_artifact(rel_path)
            if kind == CAUSE_DIRTY_DONE_JSON:
                ephemeral_done.append(rel_path)
            elif kind == CAUSE_UNTRACKED_WORKTREE_ARTIFACT:
                ephemeral_other.append(rel_path)
            else:
                unsafe_dirty.append(line)
        else:
            unsafe_dirty.append(line)

    evidence["porcelain_lines"] = status_lines
    evidence["unsafe_dirty"] = unsafe_dirty

    if unsafe_dirty:
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_UNKNOWN_UNSAFE,
            deopt_code=deopt_code or "DIRTY_TRACKED_OR_UNKNOWN",
            reason="Worktree contains tracked modifications or non-ephemeral untracked files; refusing automatic repair.",
            artifacts=tuple(unsafe_dirty),
            safe_to_repair=False,
            evidence=evidence,
        )

    if ephemeral_done:
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_DIRTY_DONE_JSON,
            deopt_code=deopt_code or "POST_COMMIT_DEOPT",
            reason="Untracked DONE.json artifact caused dirty-worktree deopt.",
            artifacts=tuple(ephemeral_done + ephemeral_other),
            safe_to_repair=True,
            evidence=evidence,
        )

    if ephemeral_other:
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_UNTRACKED_WORKTREE_ARTIFACT,
            deopt_code=deopt_code or "POST_COMMIT_DEOPT",
            reason="Untracked ephemeral .ops artifact caused dirty-worktree deopt.",
            artifacts=tuple(ephemeral_other),
            safe_to_repair=True,
            evidence=evidence,
        )

    if stale_lock is not None:
        return DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_STALE_WORKTREE_LOCK,
            deopt_code=deopt_code or "STALE_INDEX_LOCK",
            reason=f"Stale git index lock detected: {stale_lock}",
            artifacts=(str(stale_lock),),
            safe_to_repair=True,
            evidence=evidence,
        )

    return DeoptDiagnosis(
        skill_id=skill_id,
        cause_class=CAUSE_UNKNOWN_UNSAFE,
        deopt_code=deopt_code or "UNKNOWN_DEOPT",
        reason="No known safe precondition defect detected in worktree.",
        safe_to_repair=False,
        evidence=evidence,
    )


def synthesize_repair_plan(
    diagnosis: DeoptDiagnosis,
    *,
    worktree: Path | None = None,
) -> RepairPlan:
    """Synthesize a safe, idempotent repair plan or refuse fail-closed."""
    if not diagnosis.safe_to_repair or diagnosis.cause_class not in SAFE_REPAIR_CAUSES:
        return RepairPlan(
            skill_id=diagnosis.skill_id,
            cause_class=diagnosis.cause_class,
            refused=True,
            refusal_reason=f"Cause '{diagnosis.cause_class}' is not eligible for automatic repair: {diagnosis.reason}",
        )

    actions: list[dict[str, Any]] = []
    targets: list[str] = []

    if diagnosis.cause_class == CAUSE_STALE_WORKTREE_LOCK:
        for artifact in diagnosis.artifacts:
            actions.append({"action": "remove_stale_lock", "target": artifact})
            targets.append(artifact)
    else:
        for rel_path in diagnosis.artifacts:
            if worktree is not None and _is_tracked_file(worktree, rel_path):
                return RepairPlan(
                    skill_id=diagnosis.skill_id,
                    cause_class=diagnosis.cause_class,
                    refused=True,
                    refusal_reason=f"Refusing to remove git-tracked file: {rel_path}",
                )
            actions.append({"action": "remove_untracked_ephemeral", "target": rel_path})
            targets.append(rel_path)

    return RepairPlan(
        skill_id=diagnosis.skill_id,
        cause_class=diagnosis.cause_class,
        actions=tuple(actions),
        target_paths=tuple(targets),
        refused=False,
    )


def apply_repair_plan(plan: RepairPlan, *, worktree: Path) -> tuple[bool, list[str], str]:
    """Execute a safe ``RepairPlan`` against ``worktree``. Never touches tracked files."""
    if plan.refused:
        return False, [], plan.refusal_reason or "Repair plan was refused."

    applied: list[str] = []
    for act in plan.actions:
        kind = str(act.get("action") or "")
        target = str(act.get("target") or "")
        if not target:
            continue
        if kind == "remove_stale_lock":
            lock_path = Path(target)
            if not lock_path.is_absolute():
                lock_path = worktree / lock_path
            if lock_path.name != "index.lock":
                return False, applied, f"Aborting: remove_stale_lock target must be index.lock: {target}"
            if lock_path.exists():
                try:
                    lock_path.unlink()
                    applied.append(str(lock_path))
                except OSError as exc:
                    return False, applied, f"Failed to remove stale lock {lock_path}: {exc}"
        elif kind == "remove_untracked_ephemeral":
            if _is_tracked_file(worktree, target):
                return False, applied, f"Aborting: target became git-tracked: {target}"
            path = (worktree / target).resolve()
            try:
                path.relative_to(worktree.resolve())
            except ValueError:
                return False, applied, f"Aborting: target escapes worktree: {target}"
            if path.is_file() or path.is_symlink():
                try:
                    path.unlink()
                    applied.append(target)
                except OSError as exc:
                    return False, applied, f"Failed to remove ephemeral file {target}: {exc}"
        else:
            return False, applied, f"Unsupported repair action: {kind}"
    return True, applied, ""


def shadow_verify_preconditions(
    skill_id: str,
    *,
    worktree: Path,
    shadow_checker: ShadowChecker | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Verify repaired preconditions in shadow mode before promoting to active."""
    if shadow_checker is not None:
        try:
            ok, details = shadow_checker(skill_id, worktree)
            return bool(ok), dict(details or {})
        except (OSError, RuntimeError, ValueError, TypeError, subprocess.SubprocessError) as exc:
            return False, {"error": f"shadow_checker raised: {exc}"}

    if _find_stale_index_lock(worktree) is not None:
        return False, {"error": "stale index.lock still present after repair"}

    ok, status_lines, git_err = _git_status_porcelain(worktree)
    if not ok:
        return False, {"error": f"git status failed during shadow verify: {git_err}"}

    remaining_ephemeral = [
        line for line in status_lines
        if line[:2] == "??" and _classify_ephemeral_artifact(line[3:].strip()) is not None
    ]
    if remaining_ephemeral:
        return False, {
            "error": "ephemeral artifacts remain after repair",
            "remaining": remaining_ephemeral,
        }
    return True, {"clean_worktree": len(status_lines) == 0, "remaining_lines": status_lines}


def record_shadow_failure_and_maybe_quarantine(
    store_dir: Path,
    skill_id: str,
    *,
    shadow_details: Mapping[str, Any],
    failure_threshold: int = 2,
) -> dict[str, Any]:
    """Record a shadow verification failure and quarantine fail-closed on repeated failure."""
    if (
        isinstance(failure_threshold, bool)
        or not isinstance(failure_threshold, int)
        or failure_threshold < 1
    ):
        raise ValueError("failure_threshold must be a positive int")
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    threshold = failure_threshold
    now = _utc_now_iso()
    receipt_path = skill_dir / "exec_receipts.jsonl"

    with _health_lock(skill_dir):
        health = _read_state_file(skill_dir / "health.json")
        raw_prev = health.get("shadow_failure_count")
        if raw_prev is None:
            prev_count = 0
        elif isinstance(raw_prev, bool) or not isinstance(raw_prev, int) or raw_prev < 0:
            raise ValueError(f"corrupt shadow_failure_count in health.json: {raw_prev!r}")
        else:
            prev_count = raw_prev
        new_count = prev_count + 1
        should_quarantine = new_count >= threshold
        health.update(
            {
                "skill_id": skill_id,
                "shadow_failure_count": new_count,
                "last_shadow_failure_utc": now,
                "last_error": str(shadow_details.get("error") or "shadow_verification_failed"),
            }
        )
        if should_quarantine:
            reason = f"shadow_verification_failure_threshold_reached({new_count})"
            sync_health_record_fields(health, "quarantined", skill_id=skill_id)
            health.update(
                {
                    "quarantine_reason": reason,
                    "quarantined_utc": now,
                }
            )
            active_path = skill_dir / "active.json"
            active = _read_state_file(active_path)
            sync_health_record_fields(active, "quarantined", skill_id=skill_id)
            active.update(
                {
                    "quarantine_reason": reason,
                    "quarantined_utc": now,
                }
            )
            _atomic_write_json(active_path, active)
        _atomic_write_json(skill_dir / "health.json", health)

        atomic_append_jsonl(
            receipt_path,
            {
                "schema_version": "1.0",
                "event": (
                    "smartscript.quarantined_fail_closed"
                    if should_quarantine
                    else "smartscript.shadow_verification_failed"
                ),
                "skill_id": skill_id,
                "ts_utc": now,
                "shadow_failure_count": new_count,
                "failure_threshold": threshold,
                "quarantined": should_quarantine,
                "shadow_details": dict(shadow_details),
            },
        )
    return {
        "quarantined": should_quarantine,
        "shadow_failure_count": new_count,
        "receipt_path": str(receipt_path),
    }


def promote_smartscript_active(
    store_dir: Path,
    skill_id: str,
    *,
    diagnosis: DeoptDiagnosis,
    shadow_details: dict[str, Any],
) -> Path:
    """Restore ``health.json`` and ``active.json`` to active/healthy ``$0`` status."""
    skill_dir = store_dir / skill_id
    now = _utc_now_iso()
    with _health_lock(skill_dir):
        health = _read_state_file(skill_dir / "health.json")
        active = _read_state_file(skill_dir / "active.json")
        if _is_skill_vetoed(health, active):
            raise ValueError(f"Refusing to promote vetoed skill {skill_id!r} (retired or quarantined)")

        sync_health_record_fields(health, "healthy", skill_id=skill_id)
        health.update(
            {
                "consecutive_failures": 0,
                "deopt_code": "",
                "last_deopt_code": "",
                "last_healed_utc": now,
                "healed_by": "deopt_auto_healer",
                "heal_cause_class": diagnosis.cause_class,
                "last_heal_content_hash": "",
                "heal_cooldown_until_ts": 0.0,
                "heal_attempt_count": 0,
                "cost_tokens": 0,
            }
        )
        _atomic_write_json(skill_dir / "health.json", health)

        sync_health_record_fields(active, "healthy", skill_id=skill_id)
        active.update(
            {
                "deopt_code": "",
                "last_healed_utc": now,
                "cost_tokens": 0,
            }
        )
        _atomic_write_json(skill_dir / "active.json", active)

        receipt_path = skill_dir / "exec_receipts.jsonl"
        atomic_append_jsonl(
            receipt_path,
            {
                "schema_version": "1.0",
                "event": "smartscript.auto_healed",
                "skill_id": skill_id,
                "ts_utc": now,
                "exit_code": 0,
                "status": "healed",
                "health_state": "healthy",
                "cause_class": diagnosis.cause_class,
                "deopt_code": diagnosis.deopt_code,
                "artifacts_repaired": list(diagnosis.artifacts),
                "shadow_details": dict(shadow_details),
                "cost_tokens": 0,
            },
        )
    return receipt_path


def auto_heal_smartscript(
    skill_id: str,
    *,
    store_dir: Path,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    dry_run: bool = False,
    shadow_checker: ShadowChecker | None = None,
    cooldown_s: float = 300.0,
    now_ts: float | None = None,
) -> AutoHealOutcome:
    """Run diagnose -> plan -> repair -> shadow-verify -> fail-closed promote."""
    if not _is_finite_number(cooldown_s) or float(cooldown_s) < 0.0:
        raise ValueError(f"cooldown_s must be a non-negative finite number, got {cooldown_s!r}")
    if now_ts is not None and not _is_finite_number(now_ts):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")
    cooldown = float(cooldown_s)
    now = float(time.time() if now_ts is None else now_ts)

    skill_dir = store_dir / skill_id
    if not skill_dir.is_dir():
        diag = DeoptDiagnosis(
            skill_id=skill_id,
            cause_class=CAUSE_MISSING_PRECONDITION,
            deopt_code="NOT_FOUND",
            reason=f"Skill directory not found: {skill_dir}",
            safe_to_repair=False,
        )
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="not_found",
            health_state="degraded",
            diagnosis=diag,
            error=diag.reason,
        )

    diagnosis = diagnose_deopt(
        skill_id,
        store_dir=store_dir,
        worktree=worktree,
        repo_root=repo_root,
    )
    content_hash = _compute_heal_content_hash(diagnosis)
    if not dry_run and cooldown > 0.0:
        try:
            current_health = _read_state_file(skill_dir / "health.json")
        except (OSError, ValueError):
            current_health = {}
        in_cooldown, until_ts = _check_heal_cooldown(current_health, content_hash, now_ts=now)
        if in_cooldown:
            return AutoHealOutcome(
                skill_id=skill_id,
                healed=False,
                promoted=False,
                status="cooldown_skipped",
                health_state="degraded",
                diagnosis=diagnosis,
                shadow_details={
                    "cooldown_active": True,
                    "content_hash": content_hash,
                    "cooldown_until_ts": until_ts,
                    "stdout_tail": _tail_text(current_health.get("last_stdout_tail")),
                    "stderr_tail": _tail_text(current_health.get("last_stderr_tail")),
                },
                error=(
                    f"cooldown_active: skipping heal retry for content_hash={content_hash[:12]} "
                    f"until {until_ts:.1f}"
                ),
            )

    plan = synthesize_repair_plan(diagnosis, worktree=worktree)
    if plan.refused:
        if not dry_run:
            _record_heal_failure_cooldown(
                store_dir,
                skill_id,
                content_hash=content_hash,
                error=plan.refusal_reason,
                cooldown_s=cooldown,
                now_ts=now,
                stderr_tail=_tail_text(diagnosis.evidence.get("git_error")),
            )
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="rejected_unsafe",
            health_state="degraded",
            diagnosis=diagnosis,
            repair_plan=plan,
            error=plan.refusal_reason,
        )

    if dry_run:
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="dry_run",
            health_state="degraded",
            diagnosis=diagnosis,
            repair_plan=plan,
        )

    assert worktree is not None
    ok_apply, _applied, apply_err = apply_repair_plan(plan, worktree=worktree)
    if not ok_apply:
        _record_heal_failure_cooldown(
            store_dir,
            skill_id,
            content_hash=content_hash,
            error=apply_err,
            cooldown_s=cooldown,
            now_ts=now,
            stderr_tail=_tail_text(apply_err),
        )
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="rejected_unsafe",
            health_state="degraded",
            diagnosis=diagnosis,
            repair_plan=plan,
            error=apply_err,
        )

    shadow_ok, shadow_details = shadow_verify_preconditions(
        skill_id,
        worktree=worktree,
        shadow_checker=shadow_checker,
    )
    if not shadow_ok:
        stdout_tail = _tail_text(shadow_details.get("stdout_tail") or shadow_details.get("stdout"))
        stderr_tail = _tail_text(
            shadow_details.get("stderr_tail") or shadow_details.get("stderr") or shadow_details.get("error")
        )
        enriched_details = dict(shadow_details)
        if stdout_tail:
            enriched_details["stdout_tail"] = stdout_tail
        if stderr_tail:
            enriched_details["stderr_tail"] = stderr_tail
        err_msg = str(shadow_details.get("error") or "Shadow verification failed.")
        _record_heal_failure_cooldown(
            store_dir,
            skill_id,
            content_hash=content_hash,
            error=err_msg,
            cooldown_s=cooldown,
            now_ts=now,
            stdout_tail=stdout_tail,
            stderr_tail=stderr_tail,
        )
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="rejected_shadow_failed",
            health_state="degraded",
            diagnosis=diagnosis,
            repair_plan=plan,
            shadow_verified=False,
            shadow_details=enriched_details,
            error=err_msg,
        )

    try:
        receipt_path = promote_smartscript_active(
            store_dir,
            skill_id,
            diagnosis=diagnosis,
            shadow_details=shadow_details,
        )
    except ValueError as exc:
        return AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status="rejected_vetoed",
            health_state="degraded",
            diagnosis=diagnosis,
            repair_plan=plan,
            shadow_verified=True,
            shadow_details=shadow_details,
            error=str(exc),
        )
    return AutoHealOutcome(
        skill_id=skill_id,
        healed=True,
        promoted=True,
        status="healed",
        health_state="healthy",
        diagnosis=diagnosis,
        repair_plan=plan,
        shadow_verified=True,
        shadow_details=shadow_details,
        receipt_path=str(receipt_path),
    )


def auto_heal_degraded_smartscripts(
    *,
    store_dir: Path,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    skill_id: str | None = None,
    dry_run: bool = False,
    shadow_checker: ShadowChecker | None = None,
) -> list[AutoHealOutcome]:
    """Heal a specific SmartScript or scan and heal all degraded SmartScripts."""
    targets = [skill_id] if skill_id else detect_degraded_smartscripts(store_dir)
    return [
        auto_heal_smartscript(
            sid,
            store_dir=store_dir,
            worktree=worktree,
            repo_root=repo_root,
            dry_run=dry_run,
            shadow_checker=shadow_checker,
        )
        for sid in targets
    ]


@dataclass(frozen=True)
class HealRolloutOutcome:
    """Closed-loop outcome linking deopt auto-healing with staged pack canary rollout."""

    skill_id: str
    pack_id: str
    status: str
    heal_outcome: AutoHealOutcome
    rollout_record: dict[str, Any] | None = None
    rollout_receipt: dict[str, Any] | None = None
    receipt_path: str | None = None
    diagnosis_hash: str = ""
    consecutive_rollbacks: int = 0
    cooldown_until_ts: float = 0.0
    quarantined: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "pack_id": self.pack_id,
            "status": self.status,
            "heal_outcome": self.heal_outcome.to_dict(),
            "rollout_record": dict(self.rollout_record) if self.rollout_record is not None else None,
            "rollout_receipt": dict(self.rollout_receipt) if self.rollout_receipt is not None else None,
            "receipt_path": self.receipt_path,
            "diagnosis_hash": self.diagnosis_hash,
            "consecutive_rollbacks": self.consecutive_rollbacks,
            "cooldown_until_ts": self.cooldown_until_ts,
            "quarantined": self.quarantined,
            "error": self.error,
        }


def _quarantine_skill_after_rollbacks(
    store_dir: Path,
    skill_id: str,
    *,
    pack_id: str,
    consecutive_rollbacks: int,
    diagnosis_hash: str,
    receipt_path: str | None,
) -> None:
    """Persist fail-closed quarantine state after repeated canary rollbacks."""
    skill_dir = store_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    now = _utc_now_iso()
    reason = f"canary_rollback_quarantine(pack={pack_id},count={consecutive_rollbacks})"
    with _health_lock(skill_dir):
        health = _read_state_file(skill_dir / "health.json")
        sync_health_record_fields(health, "quarantined", skill_id=skill_id)
        health.update(
            {
                "quarantine_reason": reason,
                "quarantined_utc": now,
                "last_diagnosis_hash": diagnosis_hash,
                "consecutive_rollbacks": consecutive_rollbacks,
            }
        )
        _atomic_write_json(skill_dir / "health.json", health)

        active_path = skill_dir / "active.json"
        active = _read_state_file(active_path)
        sync_health_record_fields(active, "quarantined", skill_id=skill_id)
        active.update(
            {
                "quarantine_reason": reason,
                "quarantined_utc": now,
            }
        )
        _atomic_write_json(active_path, active)

        atomic_append_jsonl(
            skill_dir / "exec_receipts.jsonl",
            {
                "schema_version": "1.0",
                "event": "smartscript.quarantined_fail_closed",
                "skill_id": skill_id,
                "pack_id": pack_id,
                "ts_utc": now,
                "consecutive_rollbacks": consecutive_rollbacks,
                "diagnosis_hash": diagnosis_hash,
                "rollout_receipt_path": receipt_path,
                "quarantined": True,
                "reason": reason,
            },
        )


def heal_and_evaluate_canary_rollout(
    skill_id: str,
    *,
    store_dir: Path,
    lockfile_path: Path | str,
    pack_id: str,
    candidate_sha256: str,
    canary_outcomes: Sequence[bool],
    state_dir: Path | str | None = None,
    worktree: Path | None = None,
    repo_root: Path | None = None,
    shadow_checker: ShadowChecker | None = None,
    min_samples: int = 5,
    failure_rate_threshold: float = 0.5,
    cooldown_s: float = 300.0,
    base_rollback_cooldown_s: float = 60.0,
    quarantine_after_rollbacks: int = 3,
    now_ts: float | None = None,
) -> HealRolloutOutcome:
    """Closed-loop handoff: diagnose/repair/shadow-verify -> stage canary -> promote or roll back.

    On clean canary verification, promotes the repaired pack and emits a
    ``RolloutReceipt`` linked to the root-cause ``DeoptDiagnosis``. On repeated
    canary failures, atomically restores ``depot.lock.json``, records
    deterministic exponential backoff cooldown, and quarantines fail-closed
    once ``quarantine_after_rollbacks`` is reached.
    """
    from fractalpus.smartscripts.pack_rollout_controller import (
        STATE_PROMOTED,
        STATE_ROLLED_BACK,
        PackRolloutController,
        PackRolloutError,
        evaluate_pack_canary_rollout,
    )

    if not _is_finite_number(cooldown_s) or float(cooldown_s) < 0.0:
        raise ValueError(f"cooldown_s must be a non-negative finite number, got {cooldown_s!r}")
    if not _is_finite_number(base_rollback_cooldown_s) or float(base_rollback_cooldown_s) < 0.0:
        raise ValueError(
            "base_rollback_cooldown_s must be a non-negative finite number, "
            f"got {base_rollback_cooldown_s!r}"
        )
    if (
        isinstance(quarantine_after_rollbacks, bool)
        or not isinstance(quarantine_after_rollbacks, int)
        or quarantine_after_rollbacks < 1
    ):
        raise ValueError("quarantine_after_rollbacks must be a positive int")
    if now_ts is not None and not _is_finite_number(now_ts):
        raise ValueError(f"now_ts must be a finite number, got {now_ts!r}")

    now = float(time.time() if now_ts is None else now_ts)
    controller = PackRolloutController(lockfile_path=lockfile_path, state_dir=state_dir)

    existing_record = None
    try:
        existing_record = controller.load_rollout(pack_id)
    except PackRolloutError:
        existing_record = None

    if existing_record is not None and (
        existing_record.quarantined or now < existing_record.cooldown_until_ts
    ):
        diag = diagnose_deopt(
            skill_id,
            store_dir=store_dir,
            worktree=worktree,
            repo_root=repo_root,
        )
        diag_hash = existing_record.diagnosis_hash or _compute_heal_content_hash(diag)
        blocked_status = "quarantined" if existing_record.quarantined else "cooldown_skipped"
        reason = (
            f"pack_quarantined: refusing heal-rollout loop after "
            f"{existing_record.consecutive_rollbacks} consecutive rollbacks"
            if existing_record.quarantined
            else f"rollback_cooldown_active: skipping heal-rollout until {existing_record.cooldown_until_ts:.1f}"
        )
        heal_outcome = AutoHealOutcome(
            skill_id=skill_id,
            healed=False,
            promoted=False,
            status=blocked_status,
            health_state="quarantined" if existing_record.quarantined else "degraded",
            diagnosis=diag,
            error=reason,
        )
        return HealRolloutOutcome(
            skill_id=skill_id,
            pack_id=pack_id,
            status=blocked_status,
            heal_outcome=heal_outcome,
            rollout_record=existing_record.to_dict(),
            receipt_path=existing_record.receipt_path,
            diagnosis_hash=diag_hash,
            consecutive_rollbacks=existing_record.consecutive_rollbacks,
            cooldown_until_ts=existing_record.cooldown_until_ts,
            quarantined=existing_record.quarantined,
            error=reason,
        )

    heal_outcome = auto_heal_smartscript(
        skill_id,
        store_dir=store_dir,
        worktree=worktree,
        repo_root=repo_root,
        shadow_checker=shadow_checker,
        cooldown_s=cooldown_s,
        now_ts=now,
    )
    diag_dict = heal_outcome.diagnosis.to_dict()
    diag_hash = _compute_heal_content_hash(heal_outcome.diagnosis)

    if not heal_outcome.healed:
        return HealRolloutOutcome(
            skill_id=skill_id,
            pack_id=pack_id,
            status=heal_outcome.status,
            heal_outcome=heal_outcome,
            diagnosis_hash=diag_hash,
            error=heal_outcome.error,
        )

    controller.stage_rollout(
        pack_id,
        candidate_sha256=candidate_sha256,
        min_samples=min_samples,
        failure_rate_threshold=failure_rate_threshold,
        diagnosis=diag_dict,
    )
    record = evaluate_pack_canary_rollout(
        lockfile_path,
        pack_id,
        canary_outcomes,
        state_dir=state_dir,
        diagnosis=diag_dict,
        base_cooldown_s=base_rollback_cooldown_s,
        quarantine_after_rollbacks=quarantine_after_rollbacks,
        now_ts=now,
    )

    receipt_dict: dict[str, Any] | None = None
    if record.receipt_path:
        rpath = Path(record.receipt_path)
        if rpath.is_file():
            try:
                loaded = json.loads(rpath.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    receipt_dict = loaded
            except (OSError, ValueError):
                receipt_dict = None

    if record.state == STATE_ROLLED_BACK:
        backoff_s = max(0.0, record.cooldown_until_ts - now)
        _record_heal_failure_cooldown(
            store_dir,
            skill_id,
            content_hash=diag_hash,
            error=f"canary_rolled_back(pack={pack_id},count={record.consecutive_rollbacks})",
            cooldown_s=backoff_s,
            now_ts=now,
        )
        if record.quarantined:
            _quarantine_skill_after_rollbacks(
                store_dir,
                skill_id,
                pack_id=pack_id,
                consecutive_rollbacks=record.consecutive_rollbacks,
                diagnosis_hash=record.diagnosis_hash or diag_hash,
                receipt_path=record.receipt_path,
            )
        return HealRolloutOutcome(
            skill_id=skill_id,
            pack_id=pack_id,
            status="rolled_back",
            heal_outcome=heal_outcome,
            rollout_record=record.to_dict(),
            rollout_receipt=receipt_dict,
            receipt_path=record.receipt_path,
            diagnosis_hash=record.diagnosis_hash or diag_hash,
            consecutive_rollbacks=record.consecutive_rollbacks,
            cooldown_until_ts=record.cooldown_until_ts,
            quarantined=record.quarantined,
            error=f"canary_rolled_back(count={record.consecutive_rollbacks})",
        )

    if record.state == STATE_PROMOTED:
        return HealRolloutOutcome(
            skill_id=skill_id,
            pack_id=pack_id,
            status="promoted",
            heal_outcome=heal_outcome,
            rollout_record=record.to_dict(),
            rollout_receipt=receipt_dict,
            receipt_path=record.receipt_path,
            diagnosis_hash=record.diagnosis_hash or diag_hash,
            consecutive_rollbacks=0,
            cooldown_until_ts=0.0,
            quarantined=False,
        )

    return HealRolloutOutcome(
        skill_id=skill_id,
        pack_id=pack_id,
        status="canary",
        heal_outcome=heal_outcome,
        rollout_record=record.to_dict(),
        rollout_receipt=receipt_dict,
        receipt_path=record.receipt_path,
        diagnosis_hash=record.diagnosis_hash or diag_hash,
        consecutive_rollbacks=record.consecutive_rollbacks,
        cooldown_until_ts=record.cooldown_until_ts,
        quarantined=record.quarantined,
    )
