"""Multi-repo fleet coordinator: wave planning, live execution, rollback, and verification."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fleet.cross_project_handoff import (
    BucketAAirlockError,
    CrossProjectHandoffRelay,
    TaskHandoffEnvelope,
)
from fractalpus.fleet.fleet_manifest import (
    FleetAirgapViolationError,
    FleetManifest,
    FleetManifestError,
    FleetRepo,
    check_airgap,
    plan_waves,
    transitive_dependents,
    validate_dag,
    validate_manifest_hygiene,
)
from fractalpus.fleet.production_endurance_crucible import (
    AdaptiveBackpressureController,
    EnduranceConfig,
    EnduranceReceipt,
    ProductionEnduranceCrucible,
    RoundSample,
)
from fractalpus.fleet.self_healer import FleetSelfHealer
from fractalpus.resource_lease import (
    LeaseContentionError,
    LeaseError,
    LeaseOwnershipError,
    ResourceLeaseManager,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

LaneRunner = Callable[[FleetRepo, dict[str, int]], bool | dict[str, Any]]
RollbackRunner = Callable[[FleetRepo, dict[str, int], str], bool | dict[str, Any]]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _load_state(state_path: str | Path | None) -> dict[str, Any] | None:
    if state_path is None:
        return None
    path = Path(state_path)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise FleetManifestError(f"Malformed fleet state file '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise FleetManifestError(f"Malformed fleet state file '{path}': expected JSON object")
    return data


def _write_state_atomic(state_path: str | Path | None, payload: dict[str, Any]) -> str | None:
    if state_path is None:
        return None
    path = Path(state_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, indent=2, sort_keys=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return str(path)


def _compute_repo_state(repo: FleetRepo, by_name: dict[str, FleetRepo]) -> str:
    if repo.status == "merged":
        return "merged"
    if repo.status == "blocked":
        return "blocked"
    if repo.status in {"open", "ci_green", "running"}:
        return "in_progress"
    if repo.status in {"failed", "halted", "rolled_back", "skipped"}:
        return repo.status
    # pending
    if all(by_name[dep].status == "merged" for dep in repo.depends_on):
        return "ready"
    return "waiting_on_upstream"


def plan(manifest: FleetManifest, *, strict: bool = True, check_paths: bool = False) -> dict[str, Any]:
    """Validate DAG, check airgap invariants, and produce a deterministic wave plan.

    When ``strict=True`` (the default), raises :class:`FleetAirgapViolationError`
    if any airgap violation is found. When ``strict=False``, returns violations
    in the result dictionary with ``ok=False``.
    """
    validate_dag(manifest)
    violations = check_airgap(manifest)
    if violations and strict:
        raise FleetAirgapViolationError(
            f"Fleet airgap check failed with {len(violations)} violation(s)",
            violations=violations,
        )

    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    wave_details: list[dict[str, Any]] = []
    for idx, wave_repos in enumerate(waves):
        wave_details.append(
            {
                "wave": idx,
                "repos": [
                    {
                        "name": r.name,
                        "depends_on": list(r.depends_on),
                        "required_leases": list(r.required_leases),
                        "lease_ttl_seconds": r.lease_ttl_seconds,
                        "ci_command": list(r.ci_command),
                        "rollback_command": list(r.rollback_command),
                    }
                    for r in (by_name[name] for name in wave_repos)
                ],
            }
        )
    shared_leases = sorted({res for repo in manifest.repos for res in repo.required_leases})

    result: dict[str, Any] = {
        "ok": len(violations) == 0,
        "name": manifest.name,
        "repo_count": len(manifest.repos),
        "wave_count": len(waves),
        "waves": waves,
        "wave_details": wave_details,
        "shared_leases": shared_leases,
        "airgap_violations": [v.to_dict() for v in violations],
    }
    if check_paths:
        result["hygiene"] = validate_manifest_hygiene(manifest, check_paths=True)
    return result


def status(manifest: FleetManifest, *, state_path: str | Path | None = None) -> dict[str, Any]:
    """Compute unified rollout status per wave and per repository."""
    validate_dag(manifest)
    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    violations = check_airgap(manifest)
    run_state = _load_state(state_path)
    run_repos: dict[str, Any] = (
        run_state.get("repos", {}) if isinstance(run_state, dict) and isinstance(run_state.get("repos"), dict) else {}
    )

    repo_entries: dict[str, dict[str, Any]] = {}
    state_counts: dict[str, int] = {
        "merged": 0,
        "blocked": 0,
        "in_progress": 0,
        "ready": 0,
        "waiting_on_upstream": 0,
        "failed": 0,
        "halted": 0,
        "rolled_back": 0,
        "skipped": 0,
    }
    wave_entries: list[dict[str, Any]] = []

    for wave_idx, wave_repos in enumerate(waves):
        wave_items: list[dict[str, Any]] = []
        for repo_name in wave_repos:
            repo = by_name[repo_name]
            state = _compute_repo_state(repo, by_name)
            state_counts[state] = state_counts.get(state, 0) + 1
            unmerged_deps = sorted(dep for dep in repo.depends_on if by_name[dep].status != "merged")
            item: dict[str, Any] = {
                "name": repo.name,
                "visibility": repo.visibility,
                "status": repo.status,
                "state": state,
                "wave": wave_idx,
                "depends_on": list(repo.depends_on),
                "waiting_on": unmerged_deps if state == "waiting_on_upstream" else [],
                "branch": repo.branch,
                "pr_url": repo.pr_url,
                "pr_number": repo.pr_number,
                "required_leases": list(repo.required_leases),
            }
            overlay = run_repos.get(repo.name)
            if isinstance(overlay, dict):
                if "outcome" in overlay:
                    item["last_outcome"] = overlay["outcome"]
                if "fencing_tokens" in overlay:
                    item["fencing_tokens"] = dict(overlay["fencing_tokens"])
                if "halted_by" in overlay:
                    item["halted_by"] = list(overlay["halted_by"])
                if overlay.get("error"):
                    item["error"] = overlay["error"]
            repo_entries[repo.name] = item
            wave_items.append(item)
        wave_entries.append({"wave": wave_idx, "repos": wave_items})

    result: dict[str, Any] = {
        "ok": len(violations) == 0,
        "name": manifest.name,
        "repo_count": len(manifest.repos),
        "wave_count": len(waves),
        "summary": state_counts,
        "waves": wave_entries,
        "repos": repo_entries,
        "airgap_violations": [v.to_dict() for v in violations],
    }
    if run_state is not None:
        result["run_state"] = run_state
    return result


def verify(manifest: FleetManifest, *, check_paths: bool = False) -> dict[str, Any]:
    """Verify DAG acyclicity, airgap invariants, and upstream-before-downstream ordering."""
    errors: list[str] = []
    ordering_violations: list[dict[str, Any]] = []
    waves: list[list[str]] = []

    by_name = manifest.by_name()
    dag_ok = True
    try:
        validate_dag(manifest)
        waves = plan_waves(manifest)
    except FleetManifestError as exc:
        dag_ok = False
        errors.append(str(exc))

    airgap_violations = check_airgap(manifest)
    for violation in airgap_violations:
        errors.append(violation.detail)

    if dag_ok:
        for repo_name in sorted(by_name):
            repo = by_name[repo_name]
            if repo.status != "merged":
                continue
            for dep in sorted(repo.depends_on):
                dep_repo = by_name[dep]
                if dep_repo.status != "merged":
                    detail = (
                        f"Downstream repo '{repo.name}' is merged while upstream "
                        f"dependency '{dep}' has status '{dep_repo.status}'"
                    )
                    ordering_violations.append(
                        {
                            "repo": repo.name,
                            "dependency": dep,
                            "repo_status": repo.status,
                            "dependency_status": dep_repo.status,
                            "detail": detail,
                        }
                    )
                    errors.append(detail)

    ok = len(errors) == 0 and len(airgap_violations) == 0 and len(ordering_violations) == 0
    result: dict[str, Any] = {
        "ok": ok,
        "errors": errors,
        "airgap_violations": [v.to_dict() for v in airgap_violations],
        "ordering_violations": ordering_violations,
        "waves": waves,
    }
    if check_paths:
        result["hygiene"] = validate_manifest_hygiene(manifest, check_paths=True)
    return result


def _normalize_runner_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        result = dict(raw)
        result["ok"] = bool(result.get("ok", False))
        return result
    return {"ok": bool(raw)}


def _terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate ``proc`` and its entire child process tree on Windows and POSIX."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
                timeout=10.0,
                **windows_silent_subprocess_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass
        return

    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 0.5
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            try:
                proc.kill()
            except OSError:
                pass


def _run_supervised_subprocess(
    cmd: list[str],
    *,
    cwd: str | None,
    fencing_lost_event: threading.Event | None = None,
) -> tuple[int, str, str, bool]:
    """Run ``cmd`` under fencing supervision; kill process tree immediately if fencing is lost."""
    popen_kwargs: dict[str, Any] = {
        "cwd": cwd,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
    }
    base_creationflags = 0
    if os.name == "nt":
        base_creationflags = int(getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    else:
        popen_kwargs["start_new_session"] = True

    proc = subprocess.Popen(
        cmd,
        **popen_kwargs,
        **windows_silent_subprocess_kwargs(creationflags=base_creationflags),
    )
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream: Any, bucket: list[str]) -> None:
        if stream is None:
            return
        try:
            bucket.append(stream.read())
        except (OSError, ValueError):
            pass
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    terminated_for_fencing = False
    while proc.poll() is None:
        if fencing_lost_event is not None and fencing_lost_event.is_set():
            terminated_for_fencing = True
            _terminate_process_tree(proc)
            break
        time.sleep(0.02)

    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        _terminate_process_tree(proc)
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    returncode = proc.returncode if proc.returncode is not None else -1
    return returncode, "".join(stdout_chunks), "".join(stderr_chunks), terminated_for_fencing


def _execute_rollback(
    repo: FleetRepo,
    *,
    fencing_tokens: dict[str, int],
    rollback_runner: RollbackRunner | None,
    reason: str,
    fencing_lost_event: threading.Event | None = None,
) -> dict[str, Any] | None:
    if rollback_runner is not None:
        try:
            raw = rollback_runner(repo, dict(fencing_tokens), reason)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc), "reason": reason}
        receipt = _normalize_runner_result(raw)
        receipt.setdefault("reason", reason)
        return receipt

    if repo.rollback_command:
        try:
            rc, out, err, terminated_for_fencing = _run_supervised_subprocess(
                list(repo.rollback_command),
                cwd=repo.path or None,
                fencing_lost_event=fencing_lost_event,
            )
        except OSError as exc:
            return {"ok": False, "error": str(exc), "reason": reason}
        if terminated_for_fencing:
            return {
                "ok": False,
                "outcome": "fencing_lost",
                "returncode": rc,
                "stdout": out,
                "stderr": err,
                "reason": reason,
                "error": "rollback terminated due to lease fencing loss",
            }
        receipt = {
            "ok": rc == 0,
            "returncode": rc,
            "stdout": out,
            "stderr": err,
            "reason": reason,
        }
        if rc != 0:
            receipt["error"] = (err or out or f"rollback exited {rc}").strip()
        return receipt

    return None


def _verify_rollback_fencing(
    receipt: dict[str, Any],
    *,
    mgr: ResourceLeaseManager,
    fencing_tokens: dict[str, int],
    owner_cid: str,
    fencing_lost_event: threading.Event,
    heartbeat_errors: list[str],
) -> None:
    """Mark ``receipt`` failed with ``fencing_lost`` if fencing was lost during rollback."""
    if not fencing_tokens:
        return
    if fencing_lost_event.is_set():
        receipt["ok"] = False
        receipt["outcome"] = "fencing_lost"
        receipt["error"] = "; ".join(heartbeat_errors) or "lease fencing lost during rollback"
        return
    for res, tok in fencing_tokens.items():
        try:
            check = mgr.verify(res, tok, owner_cid=owner_cid)
        except (LeaseOwnershipError, LeaseContentionError, LeaseError, OSError, ValueError) as exc:
            receipt["ok"] = False
            receipt["outcome"] = "fencing_lost"
            receipt["error"] = f"rollback fencing verify raised for '{res}' (token={tok}): {exc}"
            return
        if not isinstance(check, dict) or not check.get("ok", False):
            check_reason = check.get("reason", "unknown") if isinstance(check, dict) else "invalid_response"
            receipt["ok"] = False
            receipt["outcome"] = "fencing_lost"
            receipt["error"] = f"rollback fencing verification failed for '{res}' (token={tok}): {check_reason}"
            return


def _run_lane(
    repo: FleetRepo,
    *,
    wave_idx: int,
    mgr: ResourceLeaseManager,
    owner_cid: str,
    default_ttl_seconds: float,
    runner: LaneRunner | None,
    rollback_runner: RollbackRunner | None,
    heartbeat_interval_seconds: float | None,
) -> dict[str, Any]:
    lane_cid = f"{owner_cid}:{repo.name}"
    effective_ttl = float(repo.lease_ttl_seconds if repo.lease_ttl_seconds is not None else default_ttl_seconds)
    fencing_tokens: dict[str, int] = {}
    released_leases: dict[str, bool] = {}
    lane_result: dict[str, Any] = {
        "name": repo.name,
        "wave": wave_idx,
        "status": "running",
        "outcome": "",
        "ok": False,
        "executed": False,
        "rolled_back": False,
        "rollback_completed": False,
        "fencing_tokens": {},
        "released_leases": {},
        "error": "",
    }

    if repo.status == "blocked":
        lane_result["status"] = "blocked"
        lane_result["outcome"] = "blocked"
        lane_result["error"] = f"Repository '{repo.name}' is marked blocked in manifest"
        return lane_result

    if repo.required_leases:
        try:
            leases = mgr.acquire_many(
                list(repo.required_leases),
                ttl_seconds=effective_ttl,
                owner_cid=lane_cid,
                owner_repo=repo.name,
                metadata={"wave": wave_idx, "repo": repo.name},
            )
        except (LeaseContentionError, LeaseError) as exc:
            lane_result["status"] = "failed"
            lane_result["outcome"] = "lease_contention"
            lane_result["error"] = str(exc)
            return lane_result
        fencing_tokens = {lease.resource: int(lease.fencing_token) for lease in leases}
        lane_result["fencing_tokens"] = dict(fencing_tokens)

    stop_event = threading.Event()
    fencing_lost_event = threading.Event()
    heartbeat_errors: list[str] = []
    hb_thread: threading.Thread | None = None

    if fencing_tokens:
        if heartbeat_interval_seconds is not None:
            hb_interval = max(float(heartbeat_interval_seconds), 0.01)
        else:
            hb_interval = min(max(effective_ttl / 3.0, 0.05), 30.0)

        def _heartbeat() -> None:
            while not stop_event.wait(hb_interval):
                for res, tok in list(fencing_tokens.items()):
                    try:
                        mgr.renew(
                            res,
                            fencing_token=tok,
                            ttl_seconds=effective_ttl,
                            owner_cid=lane_cid,
                        )
                    except (LeaseOwnershipError, LeaseContentionError, LeaseError, OSError, ValueError) as exc:
                        heartbeat_errors.append(f"renew failed for '{res}' (token={tok}): {exc}")
                        fencing_lost_event.set()
                        return

        hb_thread = threading.Thread(target=_heartbeat, name=f"fleet-hb-{repo.name}", daemon=True)
        hb_thread.start()

    try:
        exec_ok = True
        exec_outcome = "passed"
        exec_error = ""
        lane_result["executed"] = True

        try:
            if runner is not None:
                raw = runner(repo, dict(fencing_tokens))
                details = _normalize_runner_result(raw)
                exec_ok = bool(details.get("ok", False))
                for key, val in details.items():
                    if key not in {"ok", "status", "fencing_tokens", "released_leases", "executed", "rolled_back", "rollback_completed"}:
                        lane_result[key] = val
                if not exec_ok:
                    exec_outcome = str(details.get("outcome") or "runner_failed")
                    exec_error = str(details.get("error") or f"runner returned ok=False for '{repo.name}'")
            elif repo.ci_command:
                rc, out, err, terminated_for_fencing = _run_supervised_subprocess(
                    list(repo.ci_command),
                    cwd=repo.path or None,
                    fencing_lost_event=fencing_lost_event if fencing_tokens else None,
                )
                lane_result["returncode"] = rc
                lane_result["stdout"] = out
                lane_result["stderr"] = err
                if terminated_for_fencing:
                    exec_ok = False
                    exec_outcome = "fencing_lost"
                    exec_error = "; ".join(heartbeat_errors) or "subprocess terminated after lease fencing loss"
                elif rc != 0:
                    exec_ok = False
                    exec_outcome = "command_failed"
                    exec_error = (err or out or f"command exited {rc}").strip()
            else:
                exec_outcome = "no_command"
        except Exception as exc:  # noqa: BLE001
            exec_ok = False
            exec_outcome = "exception"
            exec_error = str(exc)

        if fencing_tokens:
            if fencing_lost_event.is_set():
                exec_ok = False
                exec_outcome = "fencing_lost"
                exec_error = "; ".join(heartbeat_errors) or "lease fencing lost during heartbeat"
            else:
                for res, tok in fencing_tokens.items():
                    try:
                        check = mgr.verify(res, tok, owner_cid=lane_cid)
                    except (LeaseOwnershipError, LeaseContentionError, LeaseError, OSError, ValueError) as exc:
                        exec_ok = False
                        exec_outcome = "fencing_lost"
                        exec_error = f"fencing verify raised for '{res}' (token={tok}): {exc}"
                        break
                    if not isinstance(check, dict) or not check.get("ok", False):
                        reason = check.get("reason", "unknown") if isinstance(check, dict) else "invalid_response"
                        exec_ok = False
                        exec_outcome = "fencing_lost"
                        exec_error = f"fencing verification failed for '{res}' (token={tok}): {reason}"
                        break

        if exec_ok:
            lane_result["ok"] = True
            lane_result["status"] = "ci_green"
            lane_result["outcome"] = exec_outcome
        else:
            lane_result["ok"] = False
            lane_result["status"] = "failed"
            lane_result["outcome"] = exec_outcome
            lane_result["error"] = exec_error
            if exec_outcome == "fencing_lost":
                # Prohibit rollback with obsolete/lost fencing tokens.
                lane_result["rollback_skipped_reason"] = "fencing_lost"
            else:
                rollback_receipt = _execute_rollback(
                    repo,
                    fencing_tokens=fencing_tokens,
                    rollback_runner=rollback_runner,
                    reason=exec_outcome,
                    fencing_lost_event=fencing_lost_event if fencing_tokens else None,
                )
                if rollback_receipt is not None:
                    if fencing_tokens:
                        _verify_rollback_fencing(
                            rollback_receipt,
                            mgr=mgr,
                            fencing_tokens=fencing_tokens,
                            owner_cid=lane_cid,
                            fencing_lost_event=fencing_lost_event,
                            heartbeat_errors=heartbeat_errors,
                        )
                    lane_result["rollback"] = rollback_receipt
                    if rollback_receipt.get("ok"):
                        lane_result["status"] = "rolled_back"
                        lane_result["rolled_back"] = True
                        lane_result["rollback_completed"] = True
                    elif rollback_receipt.get("outcome") == "fencing_lost":
                        lane_result["outcome"] = "fencing_lost"
                        lane_result["error"] = str(rollback_receipt.get("error") or exec_error)
                        lane_result["rolled_back"] = False
                        lane_result["rollback_completed"] = False
    finally:
        stop_event.set()
        if hb_thread is not None:
            hb_thread.join(timeout=2.0)
        if fencing_tokens:
            try:
                released_leases = mgr.release_many(
                    list(fencing_tokens),
                    fencing_tokens=fencing_tokens,
                    owner_cid=lane_cid,
                )
            except (LeaseOwnershipError, LeaseError, OSError, ValueError):
                released_leases = {res: False for res in fencing_tokens}
            lane_result["released_leases"] = released_leases

    return lane_result


def _build_wave_receipt(
    *,
    run_id: str,
    name: str,
    started_at: str,
    finished_at: str,
    dry_run: bool,
    fail_fast: bool,
    waves: list[list[str]],
    repo_results: dict[str, dict[str, Any]],
    failed_set: set[str],
    halted_set: set[str],
    rolled_back_set: set[str],
    skipped_set: set[str],
    merged_set: set[str],
    blocked_set: set[str] | None = None,
    state_path: str | Path | None,
) -> dict[str, Any]:
    failed_repos = sorted(failed_set)
    halted_repos = sorted(halted_set)
    rolled_back_repos = sorted(rolled_back_set)
    skipped_repos = sorted(skipped_set)
    merged_repos = sorted(merged_set)
    blocked_repos = sorted(blocked_set or ())
    ok = True if dry_run else not (failed_repos or halted_repos or rolled_back_repos or skipped_repos or blocked_repos)
    return {
        "ok": ok,
        "run_id": run_id,
        "name": name,
        "started_at": started_at,
        "finished_at": finished_at,
        "dry_run": dry_run,
        "fail_fast": fail_fast,
        "waves": waves,
        "repos": repo_results,
        "failed_repos": failed_repos,
        "blocked_repos": blocked_repos,
        "halted_repos": halted_repos,
        "rolled_back_repos": rolled_back_repos,
        "skipped_repos": skipped_repos,
        "merged_repos": merged_repos,
        "state_path": str(state_path) if state_path is not None else None,
    }


def run_wave(
    manifest: FleetManifest,
    *,
    lease_dir: str | Path | None = None,
    state_path: str | Path | None = None,
    owner_cid: str = "fleet-coordinator",
    lease_ttl_seconds: float = 300.0,
    runner: LaneRunner | None = None,
    rollback_runner: RollbackRunner | None = None,
    fail_fast: bool = True,
    heartbeat_interval_seconds: float | None = None,
    dry_run: bool = False,
    skip_stale_paths: bool = False,
    self_heal: bool = False,
    self_healer: FleetSelfHealer | None = None,
    emit_handoffs: bool = False,
    handoff_relay: CrossProjectHandoffRelay | None = None,
) -> dict[str, Any]:
    """Execute a multi-repo fleet DAG wave-by-wave with fenced resource leases.

    Validates the DAG and enforces public-to-private airgap checks before
    acquiring any lease or running any lane.
    """
    validate_dag(manifest)
    violations = check_airgap(manifest)
    if violations:
        raise FleetAirgapViolationError(
            f"Fleet airgap check failed with {len(violations)} violation(s)",
            violations=violations,
        )

    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    mgr = ResourceLeaseManager(lease_dir)
    run_id = f"wave-{uuid.uuid4().hex[:12]}"
    started_at = _utc_now_iso()
    heal_receipt_data: dict[str, Any] | None = None
    handoff_receipts: list[dict[str, Any]] = []

    if self_heal or self_healer is not None:
        healer = self_healer or FleetSelfHealer()
        heal_receipt_data = healer.heal_fleet(manifest, dry_run=dry_run).to_dict()

    relay = handoff_relay or (CrossProjectHandoffRelay() if emit_handoffs else None)

    repo_results: dict[str, dict[str, Any]] = {}
    failed_set: set[str] = set()
    blocked_set: set[str] = set()
    halted_set: set[str] = set()
    rolled_back_set: set[str] = set()
    skipped_set: set[str] = set()
    merged_set: set[str] = set()

    def _snapshot(finished_at: str = "") -> dict[str, Any]:
        payload = _build_wave_receipt(
            run_id=run_id,
            name=manifest.name,
            started_at=started_at,
            finished_at=finished_at,
            dry_run=dry_run,
            fail_fast=fail_fast,
            waves=waves,
            repo_results=repo_results,
            failed_set=failed_set,
            halted_set=halted_set,
            rolled_back_set=rolled_back_set,
            skipped_set=skipped_set,
            merged_set=merged_set,
            blocked_set=blocked_set,
            state_path=state_path,
        )
        _write_state_atomic(state_path, payload)
        return payload

    _snapshot()

    for wave_idx, wave_repos in enumerate(waves):
        bad_upstream = failed_set | halted_set | rolled_back_set | skipped_set | blocked_set
        runnable: list[FleetRepo] = []
        wave_failed = False

        for repo_name in wave_repos:
            repo = by_name[repo_name]
            blocking = sorted(dep for dep in repo.depends_on if dep in bad_upstream)
            if blocking:
                halted_set.add(repo.name)
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "halted",
                    "outcome": "halted_by_upstream",
                    "ok": False,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "halted_by": blocking,
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": f"Halted due to upstream failure: {', '.join(blocking)}",
                }
            elif repo.status == "merged":
                merged_set.add(repo.name)
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "merged",
                    "outcome": "already_merged",
                    "ok": True,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": "",
                }
            elif repo.status == "blocked":
                blocked_set.add(repo.name)
                wave_failed = True
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "blocked",
                    "outcome": "blocked",
                    "ok": False,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": f"Repository '{repo.name}' is marked blocked in manifest",
                }
            elif skip_stale_paths and repo.path.strip() and not Path(repo.path.strip()).is_dir():
                raw_path = repo.path.strip()
                repo_path = Path(raw_path)
                if not repo_path.exists():
                    warn_kind = "stale_path"
                    warn_reason = "path_does_not_exist"
                    warn_detail = f"Repository '{repo.name}' path does not exist: {raw_path}"
                else:
                    warn_kind = "invalid_path"
                    warn_reason = "path_is_not_directory"
                    warn_detail = f"Repository '{repo.name}' path is not a directory: {raw_path}"
                skipped_set.add(repo.name)
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "skipped",
                    "outcome": "stale_path",
                    "ok": False,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": warn_detail,
                    "warnings": [
                        {
                            "repo": repo.name,
                            "kind": warn_kind,
                            "reason": warn_reason,
                            "path": raw_path,
                            "detail": warn_detail,
                        }
                    ],
                }
            elif dry_run:
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "planned",
                    "outcome": "dry_run",
                    "ok": True,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "required_leases": list(repo.required_leases),
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": "",
                }
            else:
                runnable.append(repo)

        if runnable:
            lane_kwargs: dict[str, Any] = {
                "wave_idx": wave_idx,
                "mgr": mgr,
                "owner_cid": owner_cid,
                "default_ttl_seconds": lease_ttl_seconds,
                "runner": runner,
                "rollback_runner": rollback_runner,
                "heartbeat_interval_seconds": heartbeat_interval_seconds,
            }
            if len(runnable) == 1:
                outcomes = [_run_lane(runnable[0], **lane_kwargs)]
            else:
                with ThreadPoolExecutor(max_workers=len(runnable)) as executor:
                    futures = [executor.submit(_run_lane, repo, **lane_kwargs) for repo in runnable]
                    outcomes = [fut.result() for fut in futures]

            for outcome in outcomes:
                rname = outcome["name"]
                repo_results[rname] = outcome
                if outcome["status"] == "failed":
                    failed_set.add(rname)
                    wave_failed = True
                elif outcome["status"] == "rolled_back":
                    rolled_back_set.add(rname)
                    wave_failed = True
                elif outcome["status"] == "blocked":
                    blocked_set.add(rname)
                    wave_failed = True
                elif relay is not None and outcome.get("ok") and not dry_run:
                    src_repo = by_name[rname]
                    for ds_name in transitive_dependents(manifest, [rname]):
                        ds_repo = by_name[ds_name]
                        if not ds_repo.path:
                            continue
                        try:
                            env = relay.dispatch_handoff(
                                source_repo=src_repo.name,
                                target_repo_path=ds_repo.path,
                                target_repo=ds_repo.name,
                                source_visibility=src_repo.visibility,
                                target_visibility=ds_repo.visibility,
                                task_title=f"upstream-ready:{src_repo.name}",
                                task_instructions=(
                                    f"Upstream repository '{src_repo.name}' completed wave "
                                    f"{wave_idx} ({run_id}); proceed with '{ds_repo.name}'."
                                ),
                                context_payload={"run_id": run_id, "wave": wave_idx},
                            )
                            handoff_receipts.append(env.to_dict())
                        except BucketAAirlockError as exc:
                            handoff_receipts.append(
                                {
                                    "ok": False,
                                    "source_repo": src_repo.name,
                                    "target_repo": ds_repo.name,
                                    "error": str(exc),
                                }
                            )

        # Mark transitive downstream dependents of failed/rolled_back/blocked repos as halted.
        roots = failed_set | rolled_back_set | blocked_set
        if roots:
            downstreams = transitive_dependents(manifest, roots)
            for ds_name in downstreams:
                if ds_name in failed_set or ds_name in rolled_back_set or ds_name in halted_set or ds_name in blocked_set:
                    continue
                if ds_name in merged_set:
                    continue
                blocking_roots = sorted(dep for dep in by_name[ds_name].depends_on if dep in roots | halted_set)
                halted_set.add(ds_name)
                repo_results[ds_name] = {
                    "name": ds_name,
                    "wave": next((i for i, w in enumerate(waves) if ds_name in w), wave_idx),
                    "status": "halted",
                    "outcome": "halted_by_upstream",
                    "ok": False,
                    "executed": False,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "halted_by": blocking_roots or sorted(roots),
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": f"Halted due to upstream failure: {', '.join(blocking_roots or sorted(roots))}",
                }

        _snapshot()

        if fail_fast and wave_failed:
            for later_idx in range(wave_idx + 1, len(waves)):
                for later_name in waves[later_idx]:
                    if later_name not in repo_results:
                        skipped_set.add(later_name)
                        repo_results[later_name] = {
                            "name": later_name,
                            "wave": later_idx,
                            "status": "skipped",
                            "outcome": "fail_fast_skipped",
                            "ok": False,
                            "executed": False,
                            "rolled_back": False,
                            "rollback_completed": False,
                            "fencing_tokens": {},
                            "released_leases": {},
                            "error": "Skipped due to fail_fast after earlier wave failure",
                        }
            break

    final_payload = _snapshot(finished_at=_utc_now_iso())
    if heal_receipt_data is not None:
        final_payload["self_heal"] = heal_receipt_data
    if handoff_receipts:
        final_payload["handoffs"] = handoff_receipts
    if heal_receipt_data is not None or handoff_receipts:
        _write_state_atomic(state_path, final_payload)
    return final_payload


def _is_entry_already_rolled_back(entry: dict[str, Any]) -> bool:
    if entry.get("rollback_completed") is True or entry.get("rolled_back") is True:
        return True
    if entry.get("status") == "rolled_back":
        rb = entry.get("rollback")
        if isinstance(rb, dict) and rb.get("ok") is True:
            return True
    return False


def _is_entry_never_executed(entry: dict[str, Any]) -> bool:
    executed = entry.get("executed")
    if executed is False:
        return True
    return bool(executed is None and entry.get("status") in {"halted", "skipped", "blocked", "planned", "merged"})


def rollback_wave(
    manifest: FleetManifest,
    *,
    state_path: str | Path | None = None,
    failed_repos: list[str] | tuple[str, ...] | set[str] | None = None,
    lease_dir: str | Path | None = None,
    owner_cid: str = "fleet-rollback",
    rollback_runner: RollbackRunner | None = None,
    lease_ttl_seconds: float = 300.0,
    heartbeat_interval_seconds: float | None = None,
) -> dict[str, Any]:
    """Roll back failed fleet repos and halt/roll back executed downstream dependents in reverse order.

    Acquires fresh fenced leases for every repo's required resources before
    executing rollback, maintains heartbeat renewal throughout rollback, and
    releases them in ``finally``. Excludes already-compensated and never-executed
    lanes during state-driven recovery.
    """
    validate_dag(manifest)
    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    state = _load_state(state_path)
    mgr = ResourceLeaseManager(lease_dir)

    if failed_repos is not None:
        roots: list[str] = []
        for name in failed_repos:
            if name not in by_name:
                raise FleetManifestError(f"Unknown repository in failed_repos: '{name}'")
            roots.append(name)
        roots = sorted(set(roots))
    elif isinstance(state, dict):
        roots = sorted(
            {
                name
                for name in list(state.get("failed_repos", ())) + list(state.get("rolled_back_repos", ()))
                if name in by_name
            }
        )
    else:
        roots = sorted(r.name for r in manifest.repos if r.status == "failed")

    affected = transitive_dependents(manifest, roots)
    root_set = set(roots)
    affected_set = set(affected)
    target_set = root_set | affected_set

    reverse_order: list[str] = []
    for wave in reversed(waves):
        for name in reversed(wave):
            if name in target_set:
                reverse_order.append(name)

    run_repos: dict[str, dict[str, Any]] = {}
    if isinstance(state, dict) and isinstance(state.get("repos"), dict):
        run_repos = {k: dict(v) for k, v in state["repos"].items() if isinstance(v, dict)}

    rollback_results: dict[str, dict[str, Any]] = {}
    rolled_back_repos: list[str] = []
    already_rolled_back_repos: list[str] = []
    skipped_never_executed_repos: list[str] = []
    halted_repos: list[str] = []
    all_rollbacks_ok = True
    has_state = isinstance(state, dict)

    for repo_name in reverse_order:
        repo = by_name[repo_name]
        existing_entry = dict(run_repos.get(repo_name, {"name": repo_name}))

        if has_state and repo_name in run_repos:
            if _is_entry_already_rolled_back(existing_entry):
                already_rolled_back_repos.append(repo_name)
                run_repos[repo_name] = existing_entry
                continue
            if _is_entry_never_executed(existing_entry):
                skipped_never_executed_repos.append(repo_name)
                if repo_name in affected_set:
                    if existing_entry.get("status") != "halted":
                        existing_entry["status"] = "halted"
                        existing_entry["outcome"] = "halted_by_rollback"
                        existing_entry["halted_by"] = list(roots)
                    halted_repos.append(repo_name)
                run_repos[repo_name] = existing_entry
                continue

        reason = f"rollback:{owner_cid}" if repo_name in root_set else f"upstream_failed:{','.join(roots)}"
        needs_execution = rollback_runner is not None or bool(repo.rollback_command)

        if not needs_execution:
            if repo_name in affected_set:
                existing_entry["status"] = "halted"
                existing_entry["outcome"] = "halted_by_rollback"
                existing_entry["halted_by"] = list(roots)
                halted_repos.append(repo_name)
            run_repos[repo_name] = existing_entry
            continue

        rb_cid = f"{owner_cid}:{repo.name}"
        effective_ttl = float(repo.lease_ttl_seconds if repo.lease_ttl_seconds is not None else lease_ttl_seconds)
        fresh_tokens: dict[str, int] = {}

        if repo.required_leases:
            try:
                leases = mgr.acquire_many(
                    list(repo.required_leases),
                    ttl_seconds=effective_ttl,
                    owner_cid=rb_cid,
                    owner_repo=repo.name,
                    metadata={"action": "rollback", "repo": repo.name},
                )
            except (LeaseContentionError, LeaseError) as exc:
                receipt = {
                    "ok": False,
                    "outcome": "lease_contention",
                    "error": str(exc),
                    "reason": reason,
                }
                rollback_results[repo_name] = receipt
                all_rollbacks_ok = False
                existing_entry["status"] = "failed"
                existing_entry["outcome"] = "rollback_lease_contention"
                existing_entry["rollback"] = receipt
                existing_entry["rollback_completed"] = False
                existing_entry["error"] = str(exc)
                if repo_name in affected_set:
                    halted_repos.append(repo_name)
                run_repos[repo_name] = existing_entry
                continue
            fresh_tokens = {lease.resource: int(lease.fencing_token) for lease in leases}

        stop_event = threading.Event()
        fencing_lost_event = threading.Event()
        heartbeat_errors: list[str] = []
        hb_thread: threading.Thread | None = None

        if fresh_tokens:
            if heartbeat_interval_seconds is not None:
                hb_interval = max(float(heartbeat_interval_seconds), 0.01)
            else:
                hb_interval = min(max(effective_ttl / 3.0, 0.05), 30.0)

            def _rb_heartbeat(
                _tokens: dict[str, int] = fresh_tokens,
                _stop: threading.Event = stop_event,
                _lost: threading.Event = fencing_lost_event,
                _errs: list[str] = heartbeat_errors,
                _cid: str = rb_cid,
                _ttl: float = effective_ttl,
                _interval: float = hb_interval,
            ) -> None:
                while not _stop.wait(_interval):
                    for res, tok in list(_tokens.items()):
                        try:
                            mgr.renew(
                                res,
                                fencing_token=tok,
                                ttl_seconds=_ttl,
                                owner_cid=_cid,
                            )
                        except (LeaseOwnershipError, LeaseContentionError, LeaseError, OSError, ValueError) as exc:
                            _errs.append(f"rollback renew failed for '{res}' (token={tok}): {exc}")
                            _lost.set()
                            return

            hb_thread = threading.Thread(target=_rb_heartbeat, name=f"fleet-rb-hb-{repo.name}", daemon=True)
            hb_thread.start()

        try:
            receipt = _execute_rollback(
                repo,
                fencing_tokens=fresh_tokens,
                rollback_runner=rollback_runner,
                reason=reason,
                fencing_lost_event=fencing_lost_event if fresh_tokens else None,
            )
            if receipt is not None and fresh_tokens:
                _verify_rollback_fencing(
                    receipt,
                    mgr=mgr,
                    fencing_tokens=fresh_tokens,
                    owner_cid=rb_cid,
                    fencing_lost_event=fencing_lost_event,
                    heartbeat_errors=heartbeat_errors,
                )
        finally:
            stop_event.set()
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            if fresh_tokens:
                try:
                    mgr.release_many(
                        list(fresh_tokens),
                        fencing_tokens=fresh_tokens,
                        owner_cid=rb_cid,
                    )
                except (LeaseOwnershipError, LeaseError, OSError, ValueError):
                    pass

        if receipt is not None:
            rollback_results[repo_name] = receipt
            if fresh_tokens:
                existing_entry["rollback_fencing_tokens"] = dict(fresh_tokens)
            if receipt.get("ok"):
                rolled_back_repos.append(repo_name)
                existing_entry["status"] = "rolled_back"
                existing_entry["outcome"] = "rolled_back"
                existing_entry["rolled_back"] = True
                existing_entry["rollback_completed"] = True
                existing_entry["rollback"] = receipt
            else:
                all_rollbacks_ok = False
                existing_entry["status"] = "failed"
                existing_entry["outcome"] = str(receipt.get("outcome") or "rollback_failed")
                existing_entry["rollback_completed"] = False
                existing_entry["rollback"] = receipt
                if receipt.get("error"):
                    existing_entry["error"] = receipt["error"]
        elif repo_name in affected_set:
            existing_entry["status"] = "halted"
            existing_entry["outcome"] = "halted_by_rollback"
            existing_entry["halted_by"] = list(roots)

        if repo_name in affected_set and existing_entry.get("status") != "rolled_back":
            halted_repos.append(repo_name)

        run_repos[repo_name] = existing_entry

    rolled_back_repos = sorted(set(rolled_back_repos))
    already_rolled_back_repos = sorted(set(already_rolled_back_repos))
    skipped_never_executed_repos = sorted(set(skipped_never_executed_repos))
    halted_repos = sorted(set(halted_repos))

    reclaimed_leases = mgr.reclaim()

    result: dict[str, Any] = {
        "ok": all_rollbacks_ok,
        "failed_repos": roots,
        "halted_repos": halted_repos,
        "rolled_back_repos": rolled_back_repos,
        "already_rolled_back_repos": already_rolled_back_repos,
        "skipped_never_executed_repos": skipped_never_executed_repos,
        "reclaimed_leases": reclaimed_leases,
        "rollback_results": rollback_results,
        "state_path": str(state_path) if state_path is not None else None,
    }

    if state_path is not None:
        updated_state = dict(state) if isinstance(state, dict) else {"name": manifest.name, "waves": waves}
        prev_failed = (
            {r for r in state.get("failed_repos", ()) if isinstance(r, str)}
            if isinstance(state, dict)
            else set()
        )
        prev_rolled_back = (
            {r for r in state.get("rolled_back_repos", ()) if isinstance(r, str)}
            if isinstance(state, dict)
            else set()
        )
        compensated = set(rolled_back_repos) | set(already_rolled_back_repos)
        merged_failed = (prev_failed | set(roots)) - compensated
        updated_state["repos"] = run_repos
        updated_state["failed_repos"] = sorted(merged_failed)
        updated_state["halted_repos"] = halted_repos
        updated_state["rolled_back_repos"] = sorted(prev_rolled_back | compensated)
        updated_state["reclaimed_leases"] = reclaimed_leases
        updated_state["last_rollback_at"] = _utc_now_iso()
        _write_state_atomic(state_path, updated_state)

    return result


def propagate_micro_release(
    manifest: FleetManifest,
    *,
    release_tag: str,
    expected_version: str,
    source_repo: str = "fractalpus",
    source_visibility: str = "private",
    context_payload: dict[str, Any] | None = None,
    handoff_relay: CrossProjectHandoffRelay | None = None,
    lane_runner: LaneRunner | None = None,
    probe_fn: Callable[[Any], dict[str, Any] | str] | None = None,
    rollback_fn: Callable[[Any, str], bool | dict[str, Any]] | None = None,
    state_path: str | Path | None = None,
) -> dict[str, Any]:
    """Propagate a micro-release across enrolled fleet repos with airlock and convergence checks.

    1. Validates DAG acyclicity and airgap invariants via ``plan(manifest, strict=True)``.
    2. For each repo in wave order, enforces strict public/private airlock validation
       on a ``TaskHandoffEnvelope`` via ``CrossProjectHandoffRelay`` (fail-closed:
       raises ``BucketAAirlockError`` before any propagation occurs).
    3. Propagates each repo in wave order via ``lane_runner`` (if provided) or marks propagated.
    4. Runs post-release live parity & version convergence verification via
       ``ReleasePostVerifier.verify_fleet_convergence(...)``.
    5. On version/parity mismatch, ensures rollback is triggered (via ``rollback_fn``
       and/or ``rollback_wave``), marks ``ok=False``, ``converged=False``,
       ``rollback_triggered=True``, and attaches ``convergence_receipt``.
    6. Persists state atomically when ``state_path`` is provided.
    """
    wave_plan = plan(manifest, strict=True)
    by_name = manifest.by_name()
    waves: list[list[str]] = wave_plan["waves"]
    relay = handoff_relay or CrossProjectHandoffRelay()
    run_id = f"microrel-{uuid.uuid4().hex[:12]}"
    started_at = _utc_now_iso()
    base_context = dict(context_payload or {})

    # Phase 1: Fail-closed Bucket-A airlock check for every repo in wave order.
    handoff_receipts: list[dict[str, Any]] = []
    for wave_idx, wave_repos in enumerate(waves):
        for repo_name in wave_repos:
            repo = by_name[repo_name]
            envelope = TaskHandoffEnvelope(
                handoff_id=f"{run_id}-{uuid.uuid4().hex[:8]}",
                correlation_id=f"corr-{uuid.uuid4().hex[:12]}",
                source_repo=source_repo,
                source_visibility=source_visibility,
                target_repo=repo.name,
                target_visibility=repo.visibility,
                task_title=f"micro-release:{release_tag}",
                task_instructions=(
                    f"Propagate micro-release '{release_tag}' "
                    f"(expected version '{expected_version}') to '{repo.name}'."
                ),
                context_payload={
                    **base_context,
                    "release_tag": release_tag,
                    "expected_version": expected_version,
                    "wave": wave_idx,
                },
            ).with_computed_digest()
            relay.scanner.assert_clean(envelope)
            handoff_receipts.append(envelope.to_dict())

    # Phase 2: Execute propagation per repo in wave order.
    repo_results: dict[str, dict[str, Any]] = {}
    propagated_repos: list[str] = []
    failed_repos: list[str] = []
    for wave_idx, wave_repos in enumerate(waves):
        for repo_name in wave_repos:
            repo = by_name[repo_name]
            if lane_runner is not None:
                try:
                    raw = lane_runner(repo, {})
                    details = _normalize_runner_result(raw)
                except Exception as exc:  # noqa: BLE001
                    details = {"ok": False, "outcome": "exception", "error": str(exc)}
                lane_ok = bool(details.get("ok", False))
                entry: dict[str, Any] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "propagated" if lane_ok else "failed",
                    "outcome": str(details.get("outcome") or ("propagated" if lane_ok else "runner_failed")),
                    "ok": lane_ok,
                    "executed": True,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "error": "" if lane_ok else str(details.get("error") or f"runner returned ok=False for '{repo.name}'"),
                }
                for key, val in details.items():
                    if key not in entry:
                        entry[key] = val
                repo_results[repo.name] = entry
                if lane_ok:
                    propagated_repos.append(repo.name)
                else:
                    failed_repos.append(repo.name)
            else:
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "propagated",
                    "outcome": "propagated",
                    "ok": True,
                    "executed": True,
                    "rolled_back": False,
                    "rollback_completed": False,
                    "error": "",
                }
                propagated_repos.append(repo.name)

    # Phase 3: Post-release live parity & version convergence verification.
    from fractalpus.fleet.release_post_verifier import ReleasePostVerifier

    enrolled_repos = [by_name[name] for wave in waves for name in wave]
    verifier = ReleasePostVerifier()
    convergence_receipt = verifier.verify_fleet_convergence(
        enrolled_repos,
        expected_version=expected_version,
        release_tag=release_tag,
        probe_fn=probe_fn,
        rollback_fn=rollback_fn,
    )
    convergence_dict = convergence_receipt.to_dict()
    converged = bool(convergence_receipt.converged)
    mismatched_repos = list(convergence_receipt.mismatched_repos)
    rollback_triggered = bool(convergence_receipt.rollback_triggered)
    rollback_wave_receipt: dict[str, Any] | None = None

    if not converged:
        rollback_triggered = True
        if rollback_fn is None and mismatched_repos and any(by_name[r].rollback_command for r in mismatched_repos if r in by_name):
            rollback_wave_receipt = rollback_wave(
                manifest,
                state_path=state_path,
                failed_repos=[r for r in mismatched_repos if r in by_name],
                owner_cid=run_id,
            )

    overall_ok = converged and not failed_repos
    result: dict[str, Any] = {
        "ok": overall_ok,
        "run_id": run_id,
        "name": manifest.name,
        "release_tag": release_tag,
        "expected_version": expected_version,
        "source_repo": source_repo,
        "source_visibility": source_visibility,
        "started_at": started_at,
        "finished_at": _utc_now_iso(),
        "waves": waves,
        "repos": repo_results,
        "propagated_repos": sorted(propagated_repos),
        "failed_repos": sorted(failed_repos),
        "mismatched_repos": mismatched_repos,
        "converged": converged,
        "rollback_triggered": rollback_triggered,
        "convergence_receipt": convergence_dict,
        "handoffs": handoff_receipts,
        "state_path": str(state_path) if state_path is not None else None,
    }
    if rollback_wave_receipt is not None:
        result["rollback_wave"] = rollback_wave_receipt

    _write_state_atomic(state_path, result)
    return result


def run_endurance_crucible(
    config: EnduranceConfig | None = None,
    *,
    probe_fn: Callable[[int, int], RoundSample] | None = None,
    controller: AdaptiveBackpressureController | None = None,
    receipt_path: str | Path | None = None,
) -> EnduranceReceipt:
    """Run a multi-seat production endurance crucible and optionally persist its JSON receipt."""
    crucible = ProductionEnduranceCrucible(
        config=config,
        probe_fn=probe_fn,
        controller=controller,
    )
    receipt = crucible.run()
    if receipt_path is not None:
        receipt.write_receipt(Path(receipt_path))
    return receipt


__all__ = [
    "plan",
    "propagate_micro_release",
    "rollback_wave",
    "run_endurance_crucible",
    "run_wave",
    "status",
    "verify",
]
