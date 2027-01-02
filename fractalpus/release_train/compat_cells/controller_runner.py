"""FSM execution, WAL checkpointing, receipts, and dry-run plan cells for ``ReleaseTrainController``."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any


def write_release_receipt(
    ctrl: Any,
    *,
    atomic_write_text_fn: Callable[[Path, str], None],
    utc_now_iso_fn: Callable[[], str],
) -> str:
    """Write ``release_receipt.json`` atomically and return its path string."""
    target_dir = ctrl.dist_dir if ctrl.dist_dir.exists() else ctrl.repo_root
    target_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = target_dir / "release_receipt.json"
    payload = {
        "timestamp": utc_now_iso_fn(),
        "state": ctrl.state.value,
        "version": ctrl.config.version,
        "tag": ctrl.tag,
        "release_branch": ctrl.release_branch,
        "commit_sha": ctrl.commit_sha,
        "dry_run": ctrl.config.dry_run,
        "artifacts": ctrl.artifacts,
        "sha256sums_path": ctrl.sha256sums_path,
        "provenance_path": ctrl.provenance_path,
        "proof_capsule_path": ctrl.proof_capsule_path,
        "canary_receipt": ctrl.canary_receipt,
        "timings_ms": ctrl.timings_ms,
        "events": ctrl.events,
    }
    atomic_write_text_fn(receipt_path, json.dumps(payload, indent=2) + "\n")
    return str(receipt_path)


def write_rollback_receipt(
    ctrl: Any,
    error: str,
    *,
    atomic_write_text_fn: Callable[[Path, str], None],
    utc_now_iso_fn: Callable[[], str],
) -> str:
    """Write ``release_rollback_receipt.json`` atomically and return its path string."""
    target_dir = ctrl.dist_dir if ctrl.dist_dir.exists() else ctrl.repo_root
    target_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = target_dir / "release_rollback_receipt.json"
    payload = {
        "timestamp": utc_now_iso_fn(),
        "failed_state": ctrl.state.value,
        "version": ctrl.config.version,
        "tag": ctrl.tag,
        "release_branch": ctrl.release_branch,
        "commit_sha": ctrl.commit_sha,
        "error": error,
        "events": ctrl.events,
    }
    atomic_write_text_fn(receipt_path, json.dumps(payload, indent=2) + "\n")
    return str(receipt_path)


def record_wal_checkpoint(
    ctrl: Any,
    train_state_mod: Any | None,
    run_dir: Path | None,
    *,
    phase: str,
    status: str,
    seq: int,
    error: str | None = None,
    utc_now_iso_fn: Callable[[], str],
) -> None:
    """Append a WAL entry and update the checkpoint file if ``train_state`` is active."""
    if train_state_mod is None or run_dir is None:
        return
    entry: dict[str, Any] = {
        "seq": seq,
        "timestamp": utc_now_iso_fn(),
        "phase": phase,
        "state": ctrl.state.value,
        "status": status,
        "version": ctrl.config.version,
        "tag": ctrl.tag,
        "commit_sha": ctrl.commit_sha,
    }
    if error is not None:
        entry["error"] = error
    train_state_mod.append_wal_entry(run_dir, entry)
    train_state_mod.write_checkpoint(
        run_dir,
        {
            "seq": seq,
            "state": ctrl.state.value,
            "phase": phase,
            "status": status,
            "version": ctrl.config.version,
            "tag": ctrl.tag,
            "release_branch": ctrl.release_branch,
            "commit_sha": ctrl.commit_sha,
            "error": error,
            "updated_utc": utc_now_iso_fn(),
        },
    )


def run_controller_fsm(
    ctrl: Any,
    *,
    load_train_state_fn: Callable[[], Any | None],
    result_cls: type[Any],
    done_state: Any,
    rolled_back_state: Any,
) -> Any:
    """Execute the full release train FSM with fail-closed rollback and lock/WAL."""
    phases = [
        ("cut_branch", ctrl.cut_branch),
        ("sync_versions", ctrl.sync_versions),
        ("build_and_attest", ctrl.build_and_attest),
        ("run_cold_canary", ctrl.run_cold_canary),
        ("publish_tag", ctrl.publish_tag),
    ]
    train_state_mod = load_train_state_fn() if not ctrl.config.dry_run else None
    lock_handle: Any = None
    run_id = f"release-{ctrl.config.version}-{int(time.time())}"
    run_dir: Path | None = (
        ctrl.ops_dir / "train_runs" / run_id if train_state_mod is not None else None
    )
    seq = 0
    if train_state_mod is not None:
        try:
            lock_handle = train_state_mod.acquire_train_lock(
                ctrl.ops_dir,
                scope=f"release:{ctrl.config.version}",
                run_id=run_id,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed lock acquisition boundary
            lock_code = getattr(
                exc,
                "exit_code",
                getattr(train_state_mod, "LOCK_HELD_EXIT_CODE", 75),
            )
            ctrl._last_exit_code = int(lock_code)
            ctrl._record_event("lock_held", f"Release train lock unavailable: {exc}")
            ctrl.rollback_receipt_path = ctrl._write_rollback_receipt(str(exc))
            return result_cls(
                ok=False,
                state=ctrl.state.value,
                version=ctrl.config.version,
                tag=ctrl.tag,
                release_branch=ctrl.release_branch,
                commit_sha=ctrl.commit_sha,
                artifacts=ctrl.artifacts,
                sha256sums_path=ctrl.sha256sums_path,
                provenance_path=ctrl.provenance_path,
                release_receipt_path=None,
                rollback_receipt_path=ctrl.rollback_receipt_path,
                canary_receipt=ctrl.canary_receipt,
                timings_ms=ctrl.timings_ms,
                events=ctrl.events,
                error=str(exc),
                exit_code=ctrl._last_exit_code,
                proof_capsule_path=ctrl.proof_capsule_path,
            )
    try:
        for name, fn in phases:
            t0 = time.perf_counter()
            fn()
            ctrl.timings_ms[name] = round((time.perf_counter() - t0) * 1000.0, 2)
            seq += 1
            ctrl._record_wal_checkpoint(
                train_state_mod,
                run_dir,
                phase=name,
                status="completed",
                seq=seq,
            )
        ctrl.state = done_state
        ctrl._record_event("run", "Release train completed successfully")
        seq += 1
        ctrl._record_wal_checkpoint(
            train_state_mod,
            run_dir,
            phase="run",
            status="done",
            seq=seq,
        )
        ctrl.release_receipt_path = ctrl._write_release_receipt()
        ctrl._last_exit_code = 0
        return result_cls(
            ok=True,
            state=ctrl.state.value,
            version=ctrl.config.version,
            tag=ctrl.tag,
            release_branch=ctrl.release_branch,
            commit_sha=ctrl.commit_sha,
            artifacts=ctrl.artifacts,
            sha256sums_path=ctrl.sha256sums_path,
            provenance_path=ctrl.provenance_path,
            release_receipt_path=ctrl.release_receipt_path,
            rollback_receipt_path=None,
            canary_receipt=ctrl.canary_receipt,
            timings_ms=ctrl.timings_ms,
            events=ctrl.events,
            error=None,
            exit_code=0,
            proof_capsule_path=ctrl.proof_capsule_path,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed release execution boundary
        err_msg = str(exc)
        ctrl._cleanup_worktree()
        ctrl._rollback_refs()
        ctrl._record_event("rollback", f"Rolling back due to error: {err_msg}")
        seq += 1
        ctrl._record_wal_checkpoint(
            train_state_mod,
            run_dir,
            phase="rollback",
            status="rolled_back",
            seq=seq,
            error=err_msg,
        )
        ctrl.rollback_receipt_path = ctrl._write_rollback_receipt(err_msg)
        ctrl.state = rolled_back_state
        ctrl._last_exit_code = 1
        return result_cls(
            ok=False,
            state=ctrl.state.value,
            version=ctrl.config.version,
            tag=ctrl.tag,
            release_branch=ctrl.release_branch,
            commit_sha=ctrl.commit_sha,
            artifacts=ctrl.artifacts,
            sha256sums_path=ctrl.sha256sums_path,
            provenance_path=ctrl.provenance_path,
            release_receipt_path=None,
            rollback_receipt_path=ctrl.rollback_receipt_path,
            canary_receipt=ctrl.canary_receipt,
            timings_ms=ctrl.timings_ms,
            events=ctrl.events,
            error=err_msg,
            exit_code=1,
            proof_capsule_path=ctrl.proof_capsule_path,
        )
    finally:
        ctrl._cleanup_worktree()
        if lock_handle is not None and train_state_mod is not None:
            lock_path = (
                lock_handle["lock_path"]
                if isinstance(lock_handle, dict)
                else getattr(lock_handle, "lock_path", None)
            )
            owner_token = (
                lock_handle["owner_token"]
                if isinstance(lock_handle, dict)
                else getattr(lock_handle, "owner_token", None)
            )
            if lock_path is not None and owner_token is not None:
                train_state_mod.release_train_lock(lock_path, owner_token)


def build_controller_dry_run_plan(
    ctrl: Any,
    *,
    validate_semver_fn: Callable[[str], str],
    release_state_cls: Any,
) -> dict[str, Any]:
    """Return a deterministic, non-mutating release train merge-order and gate plan."""
    validate_semver_fn(ctrl.config.version)
    return {
        "schema_version": "1.0",
        "version": ctrl.config.version,
        "tag": ctrl.tag,
        "release_branch": ctrl.release_branch,
        "base_ref": ctrl.config.base_ref,
        "dry_run": True,
        "mutates_state": False,
        "order": [
            "cut_branch",
            "sync_versions",
            "build_and_attest",
            "run_cold_canary",
            "publish_tag",
        ],
        "gates": [
            {
                "phase": "cut_branch",
                "state": release_state_cls.BRANCH_CUT.value,
                "enabled": True,
                "mutates_git": not ctrl.config.dry_run,
            },
            {
                "phase": "sync_versions",
                "state": release_state_cls.VERSION_BUMP.value,
                "enabled": True,
                "draft_notes": ctrl.config.draft_notes,
                "mutates_git": not ctrl.config.dry_run,
            },
            {
                "phase": "build_and_attest",
                "state": release_state_cls.BUILD_AND_ATTEST.value,
                "enabled": True,
                "mutates_git": False,
            },
            {
                "phase": "run_cold_canary",
                "state": release_state_cls.COLD_CANARY.value,
                "enabled": not ctrl.config.skip_canary,
                "mutates_git": False,
            },
            {
                "phase": "publish_tag",
                "state": release_state_cls.TAG_AND_PUBLISH.value,
                "enabled": not ctrl.config.dry_run,
                "mutates_git": not ctrl.config.dry_run,
            },
        ],
    }
