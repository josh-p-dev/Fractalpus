"""Consumer Live Convergence & Dry-Run Diff Gate (AA-2).

Pure ``fractalpus.*`` and stdlib module (wheel/site-packages safe; zero
``scripts.*`` imports and zero invented concurrency caps).
"""

# cli-only-intentional: reason=AA-2 strictly scoped to auto_upgrade_cmd.py CLI entrypoint; autopilot/daemon seam wiring deferred to follow-up Epic AA slice expiry=2027-06-30

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells.convergence_receipt_ledger import (
    atomic_write_json,
    normalize_version,
)

SCHEMA_VERSION = "consumer_live_convergence_gate.v1"
ROLLBACK_RECEIPT_SCHEMA_VERSION = "consumer_atomic_rollback_receipt.v1"
DEFAULT_WARN_THRESHOLD = 0.75
DEFAULT_CRITICAL_THRESHOLD = 0.85

ApplyStepFn = Callable[[Path, str], Mapping[str, Any] | bool]
RollbackStepFn = Callable[[Path, str], Mapping[str, Any] | bool]

_DEFAULT_LOCKFILE_CANDIDATES = (
    Path(".ops") / "upgrade.lock.json",
    Path("uv.lock"),
    Path("requirements.lock"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_lockfile_path(repo_path: Path, explicit: str | Path | None = None) -> Path | None:
    if explicit is not None:
        return Path(explicit)
    for rel in _DEFAULT_LOCKFILE_CANDIDATES:
        candidate = repo_path / rel
        if candidate.is_file():
            return candidate
    return None


def _coerce_step_result(raw: Mapping[str, Any] | bool | None) -> tuple[bool, str | None]:
    if isinstance(raw, bool):
        return raw, None if raw else "step returned False"
    if isinstance(raw, Mapping):
        ok = bool(raw.get("ok", True))
        err = raw.get("error")
        return ok, str(err) if err is not None and str(err).strip() else (None if ok else "step returned ok=False")
    return True, None


def evaluate_context_thresholds(
    used_ratio: float | None,
    *,
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    critical_threshold: float = DEFAULT_CRITICAL_THRESHOLD,
) -> dict[str, Any]:
    """Evaluate context utilization ratio against warn (75%) and critical (85%) thresholds."""
    ratio = 0.0 if used_ratio is None else float(used_ratio)
    warn_hit = ratio >= warn_threshold
    critical_hit = ratio >= critical_threshold
    if critical_hit:
        status = "critical"
    elif warn_hit:
        status = "warn"
    else:
        status = "ok"
    return {
        "used_ratio": ratio,
        "warn_threshold": float(warn_threshold),
        "critical_threshold": float(critical_threshold),
        "warn_75": warn_hit,
        "critical_85": critical_hit,
        "status": status,
        "blocked": critical_hit,
    }


def check_lockfile_parity(
    lockfile_path: str | Path | None,
    expected_sha256: str | None = None,
) -> dict[str, Any]:
    """Verify lockfile SHA-256 parity (fail-closed when expected hash is provided)."""
    expected_norm = expected_sha256.strip().lower() if isinstance(expected_sha256, str) and expected_sha256.strip() else None
    if lockfile_path is None:
        if expected_norm is not None:
            return {
                "ok": False,
                "lockfile_path": None,
                "actual_sha256": None,
                "expected_sha256": expected_norm,
                "reason": "expected lockfile missing",
            }
        return {
            "ok": True,
            "lockfile_path": None,
            "actual_sha256": None,
            "expected_sha256": None,
            "reason": "no_lockfile_required",
        }

    path = Path(lockfile_path)
    if not path.is_file():
        return {
            "ok": expected_norm is None,
            "lockfile_path": str(path),
            "actual_sha256": None,
            "expected_sha256": expected_norm,
            "reason": "lockfile_missing" if expected_norm is not None else "no_lockfile_present",
        }

    actual = _sha256_file(path)
    if expected_norm is not None and actual.lower() != expected_norm:
        return {
            "ok": False,
            "lockfile_path": str(path),
            "actual_sha256": actual,
            "expected_sha256": expected_norm,
            "reason": f"lockfile_sha256_mismatch: expected {expected_norm}, got {actual}",
        }
    return {
        "ok": True,
        "lockfile_path": str(path),
        "actual_sha256": actual,
        "expected_sha256": expected_norm,
        "reason": "parity_ok",
    }


def compute_repo_dry_run_diff(
    repo_path: str | Path,
    *,
    target_version: str,
    expected_lockfile_sha256: str | None = None,
    lockfile_path: str | Path | None = None,
    context_used_ratio: float | None = None,
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    critical_threshold: float = DEFAULT_CRITICAL_THRESHOLD,
) -> dict[str, Any]:
    """Compute a non-mutating dry-run convergence diff for a single consumer repo."""
    norm_target = normalize_version(str(target_version))
    path = Path(repo_path)
    exists = path.is_dir()
    reasons: list[str] = []
    if not exists:
        reasons.append(f"missing_repo:{path}")

    resolved_lockfile = _resolve_lockfile_path(path, lockfile_path) if exists else (Path(lockfile_path) if lockfile_path else None)
    lockfile_parity = check_lockfile_parity(resolved_lockfile, expected_lockfile_sha256)
    if not lockfile_parity["ok"]:
        reasons.append(str(lockfile_parity["reason"]))

    thresholds = evaluate_context_thresholds(
        context_used_ratio,
        warn_threshold=warn_threshold,
        critical_threshold=critical_threshold,
    )
    if thresholds["critical_85"]:
        reasons.append(
            f"critical_context_threshold_breached:{thresholds['used_ratio']:.4f}>={thresholds['critical_threshold']:.4f}"
        )

    blocked = len(reasons) > 0
    return {
        "repo": str(path),
        "target_version": norm_target,
        "exists": exists,
        "lockfile_parity": lockfile_parity,
        "context_thresholds": thresholds,
        "warn_75": bool(thresholds["warn_75"]),
        "critical_85": bool(thresholds["critical_85"]),
        "blocked": blocked,
        "reasons": reasons,
        "status": "dry_run_blocked" if blocked else "dry_run_ok",
    }


def compute_fleet_dry_run_diff(
    repo_paths: Sequence[str | Path],
    *,
    target_version: str,
    expected_lockfile_sha256: str | None = None,
    lockfile_paths: Mapping[str, str | Path] | None = None,
    context_used_ratios: Mapping[str, float] | None = None,
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    critical_threshold: float = DEFAULT_CRITICAL_THRESHOLD,
) -> dict[str, Any]:
    """Compute a non-mutating fleet dry-run diff across all consumer repos."""
    norm_target = normalize_version(str(target_version))
    diffs: list[dict[str, Any]] = []
    blocked_repos: list[str] = []
    warn_repos: list[str] = []
    all_reasons: list[str] = []

    for raw_repo in repo_paths:
        repo_str = str(raw_repo)
        lf_path = lockfile_paths.get(repo_str) if lockfile_paths else None
        ctx_ratio = context_used_ratios.get(repo_str) if context_used_ratios else None
        diff = compute_repo_dry_run_diff(
            raw_repo,
            target_version=norm_target,
            expected_lockfile_sha256=expected_lockfile_sha256,
            lockfile_path=lf_path,
            context_used_ratio=ctx_ratio,
            warn_threshold=warn_threshold,
            critical_threshold=critical_threshold,
        )
        diffs.append(diff)
        if diff["blocked"]:
            blocked_repos.append(repo_str)
            all_reasons.extend(diff["reasons"])
        if diff["warn_75"]:
            warn_repos.append(repo_str)

    ok = len(blocked_repos) == 0
    return {
        "schema_version": SCHEMA_VERSION,
        "target_version": norm_target,
        "checked_at": _utc_now_iso(),
        "fleet_size": len(diffs),
        "ok": ok,
        "status": "dry_run_ok" if ok else "dry_run_blocked",
        "blocked_repos": blocked_repos,
        "warn_repos": warn_repos,
        "reasons": all_reasons,
        "diffs": diffs,
    }


def build_atomic_rollback_receipt(
    target_version: str,
    *,
    failed_repo: str,
    failure_reason: str,
    rolled_back_repos: Sequence[str],
    failed_rollbacks: Sequence[dict[str, str]],
    dry_run_diff: dict[str, Any] | None = None,
    receipt_id: str | None = None,
) -> dict[str, Any]:
    """Build an explicit atomic rollback receipt for a failed live convergence run."""
    norm_target = normalize_version(str(target_version))
    failed_list = list(failed_rollbacks)
    atomic = len(failed_list) == 0
    return {
        "schema_version": ROLLBACK_RECEIPT_SCHEMA_VERSION,
        "receipt_id": receipt_id or uuid.uuid4().hex,
        "target_version": norm_target,
        "created_at": _utc_now_iso(),
        "rollback_triggered": True,
        "atomic": atomic,
        "status": "rolled_back" if atomic else "rollback_incomplete",
        "failed_repo": failed_repo,
        "failure_reason": failure_reason,
        "rolled_back_repos": list(rolled_back_repos),
        "failed_rollbacks": failed_list,
        "dry_run_diff_status": dry_run_diff.get("status") if isinstance(dry_run_diff, dict) else None,
    }


def run_consumer_live_convergence_gate(
    target_version: str,
    repo_paths: Sequence[str | Path],
    *,
    dry_run: bool = False,
    expected_lockfile_sha256: str | None = None,
    lockfile_paths: Mapping[str, str | Path] | None = None,
    context_used_ratios: Mapping[str, float] | None = None,
    warn_threshold: float = DEFAULT_WARN_THRESHOLD,
    critical_threshold: float = DEFAULT_CRITICAL_THRESHOLD,
    apply_step: ApplyStepFn | None = None,
    rollback_step: RollbackStepFn | None = None,
    rollback_receipt_path: str | Path | None = None,
) -> dict[str, Any]:
    """Execute dry-run diff gate and live convergence with LIFO atomic rollback safety."""
    norm_target = normalize_version(str(target_version))
    dry_run_diff = compute_fleet_dry_run_diff(
        repo_paths,
        target_version=norm_target,
        expected_lockfile_sha256=expected_lockfile_sha256,
        lockfile_paths=lockfile_paths,
        context_used_ratios=context_used_ratios,
        warn_threshold=warn_threshold,
        critical_threshold=critical_threshold,
    )

    if dry_run:
        return {
            "schema_version": SCHEMA_VERSION,
            "target_version": norm_target,
            "dry_run": True,
            "ok": bool(dry_run_diff["ok"]),
            "status": str(dry_run_diff["status"]),
            "applied_repos": [],
            "rollback_triggered": False,
            "atomic": True,
            "rollback_receipt": None,
            "dry_run_diff": dry_run_diff,
            "reasons": list(dry_run_diff["reasons"]),
        }

    if not dry_run_diff["ok"]:
        return {
            "schema_version": SCHEMA_VERSION,
            "target_version": norm_target,
            "dry_run": False,
            "ok": False,
            "status": "blocked_precondition",
            "applied_repos": [],
            "rollback_triggered": False,
            "atomic": True,
            "rollback_receipt": None,
            "dry_run_diff": dry_run_diff,
            "reasons": list(dry_run_diff["reasons"]),
        }

    applied_repos: list[Path] = []
    for raw_repo in repo_paths:
        repo = Path(raw_repo)
        if apply_step is None:
            applied_repos.append(repo)
            continue
        try:
            raw_res = apply_step(repo, norm_target)
            step_ok, step_err = _coerce_step_result(raw_res)
        except Exception as exc:  # noqa: BLE001 - convert apply crash into fail-closed LIFO rollback
            step_ok, step_err = False, f"{type(exc).__name__}: {exc}"

        if not step_ok:
            failure_reason = step_err or "apply_step_failed"
            rolled_back_repos: list[str] = []
            failed_rollbacks: list[dict[str, str]] = []
            for prev_repo in reversed(applied_repos):
                if rollback_step is None:
                    rolled_back_repos.append(str(prev_repo))
                    continue
                try:
                    rb_raw = rollback_step(prev_repo, norm_target)
                    rb_ok, rb_err = _coerce_step_result(rb_raw)
                except Exception as exc:  # noqa: BLE001 - record rollback error in receipt
                    rb_ok, rb_err = False, f"{type(exc).__name__}: {exc}"
                if rb_ok:
                    rolled_back_repos.append(str(prev_repo))
                else:
                    failed_rollbacks.append(
                        {"repo": str(prev_repo), "error": rb_err or "rollback_step_failed"}
                    )

            receipt = build_atomic_rollback_receipt(
                norm_target,
                failed_repo=str(repo),
                failure_reason=failure_reason,
                rolled_back_repos=rolled_back_repos,
                failed_rollbacks=failed_rollbacks,
                dry_run_diff=dry_run_diff,
            )
            if rollback_receipt_path is not None:
                atomic_write_json(rollback_receipt_path, receipt)

            return {
                "schema_version": SCHEMA_VERSION,
                "target_version": norm_target,
                "dry_run": False,
                "ok": False,
                "status": str(receipt["status"]),
                "applied_repos": [str(p) for p in applied_repos],
                "rollback_triggered": True,
                "atomic": bool(receipt["atomic"]),
                "rollback_receipt": receipt,
                "dry_run_diff": dry_run_diff,
                "reasons": [failure_reason],
            }

        applied_repos.append(repo)

    return {
        "schema_version": SCHEMA_VERSION,
        "target_version": norm_target,
        "dry_run": False,
        "ok": True,
        "status": "converged",
        "applied_repos": [str(p) for p in applied_repos],
        "rollback_triggered": False,
        "atomic": True,
        "rollback_receipt": None,
        "dry_run_diff": dry_run_diff,
        "reasons": [],
    }


__all__ = [
    "DEFAULT_CRITICAL_THRESHOLD",
    "DEFAULT_WARN_THRESHOLD",
    "ROLLBACK_RECEIPT_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "build_atomic_rollback_receipt",
    "check_lockfile_parity",
    "compute_fleet_dry_run_diff",
    "compute_repo_dry_run_diff",
    "evaluate_context_thresholds",
    "run_consumer_live_convergence_gate",
]
