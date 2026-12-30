"""Multi-repo fleet coordinator: wave planning, live execution, rollback, and verification."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fleet.fleet_manifest import (
    FleetAirgapViolationError,
    FleetManifest,
    FleetManifestError,
    FleetRepo,
    check_airgap,
    plan_waves,
    transitive_dependents,
    validate_dag,
)
from fractalpus.resource_lease import (
    LeaseContentionError,
    LeaseOwnershipError,
    ResourceLeaseManager,
)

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
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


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


def plan(manifest: FleetManifest, *, strict: bool = True) -> dict[str, Any]:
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

    return {
        "ok": len(violations) == 0,
        "name": manifest.name,
        "repo_count": len(manifest.repos),
        "wave_count": len(waves),
        "waves": waves,
        "wave_details": wave_details,
        "shared_leases": shared_leases,
        "airgap_violations": [v.to_dict() for v in violations],
    }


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


def verify(manifest: FleetManifest) -> dict[str, Any]:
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
    return {
        "ok": ok,
        "errors": errors,
        "airgap_violations": [v.to_dict() for v in airgap_violations],
        "ordering_violations": ordering_violations,
        "waves": waves,
    }


def _normalize_runner_result(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        result = dict(raw)
        result["ok"] = bool(result.get("ok", False))
        return result
    return {"ok": bool(raw)}


def _execute_rollback(
    repo: FleetRepo,
    *,
    fencing_tokens: dict[str, int],
    rollback_runner: RollbackRunner | None,
    reason: str,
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
            proc = subprocess.run(
                list(repo.rollback_command),
                cwd=repo.path or None,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return {"ok": False, "error": str(exc), "reason": reason}
        receipt = {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "reason": reason,
        }
        if proc.returncode != 0:
            receipt["error"] = (proc.stderr or proc.stdout or f"rollback exited {proc.returncode}").strip()
        return receipt

    return None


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
        "fencing_tokens": {},
        "released_leases": {},
        "error": "",
    }

    if repo.required_leases:
        try:
            leases = mgr.acquire_many(
                list(repo.required_leases),
                ttl_seconds=effective_ttl,
                owner_cid=lane_cid,
                owner_repo=repo.name,
                metadata={"wave": wave_idx, "repo": repo.name},
            )
        except LeaseContentionError as exc:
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
                    except (LeaseOwnershipError, LeaseContentionError, OSError, ValueError) as exc:
                        heartbeat_errors.append(f"renew failed for '{res}' (token={tok}): {exc}")
                        fencing_lost_event.set()
                        return

        hb_thread = threading.Thread(target=_heartbeat, name=f"fleet-hb-{repo.name}", daemon=True)
        hb_thread.start()

    try:
        exec_ok = True
        exec_outcome = "passed"
        exec_error = ""

        try:
            if runner is not None:
                raw = runner(repo, dict(fencing_tokens))
                details = _normalize_runner_result(raw)
                exec_ok = bool(details.get("ok", False))
                for key, val in details.items():
                    if key not in {"ok", "status", "fencing_tokens", "released_leases"}:
                        lane_result[key] = val
                if not exec_ok:
                    exec_outcome = str(details.get("outcome") or "runner_failed")
                    exec_error = str(details.get("error") or f"runner returned ok=False for '{repo.name}'")
            elif repo.ci_command:
                proc = subprocess.run(
                    list(repo.ci_command),
                    cwd=repo.path or None,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                lane_result["returncode"] = proc.returncode
                lane_result["stdout"] = proc.stdout
                lane_result["stderr"] = proc.stderr
                if proc.returncode != 0:
                    exec_ok = False
                    exec_outcome = "command_failed"
                    exec_error = (proc.stderr or proc.stdout or f"command exited {proc.returncode}").strip()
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
                    except (LeaseOwnershipError, LeaseContentionError, OSError, ValueError) as exc:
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
            rollback_receipt = _execute_rollback(
                repo,
                fencing_tokens=fencing_tokens,
                rollback_runner=rollback_runner,
                reason=exec_outcome,
            )
            if rollback_receipt is not None:
                lane_result["rollback"] = rollback_receipt
                if rollback_receipt.get("ok"):
                    lane_result["status"] = "rolled_back"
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
            except (LeaseOwnershipError, OSError, ValueError):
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
    state_path: str | Path | None,
) -> dict[str, Any]:
    failed_repos = sorted(failed_set)
    halted_repos = sorted(halted_set)
    rolled_back_repos = sorted(rolled_back_set)
    skipped_repos = sorted(skipped_set)
    merged_repos = sorted(merged_set)
    ok = True if dry_run else not (failed_repos or halted_repos or rolled_back_repos or skipped_repos)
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

    repo_results: dict[str, dict[str, Any]] = {}
    failed_set: set[str] = set()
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
            state_path=state_path,
        )
        _write_state_atomic(state_path, payload)
        return payload

    _snapshot()

    for wave_idx, wave_repos in enumerate(waves):
        bad_upstream = failed_set | halted_set | rolled_back_set | skipped_set
        runnable: list[FleetRepo] = []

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
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": "",
                }
            elif dry_run:
                repo_results[repo.name] = {
                    "name": repo.name,
                    "wave": wave_idx,
                    "status": "planned",
                    "outcome": "dry_run",
                    "ok": True,
                    "required_leases": list(repo.required_leases),
                    "fencing_tokens": {},
                    "released_leases": {},
                    "error": "",
                }
            else:
                runnable.append(repo)

        wave_failed = False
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

        # Mark transitive downstream dependents of failed/rolled_back repos as halted.
        roots = failed_set | rolled_back_set
        if roots:
            downstreams = transitive_dependents(manifest, roots)
            for ds_name in downstreams:
                if ds_name in failed_set or ds_name in rolled_back_set or ds_name in halted_set:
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
                            "fencing_tokens": {},
                            "released_leases": {},
                            "error": "Skipped due to fail_fast after earlier wave failure",
                        }
            break

    return _snapshot(finished_at=_utc_now_iso())


def rollback_wave(
    manifest: FleetManifest,
    *,
    state_path: str | Path | None = None,
    failed_repos: list[str] | tuple[str, ...] | set[str] | None = None,
    lease_dir: str | Path | None = None,
    owner_cid: str = "fleet-rollback",
    rollback_runner: RollbackRunner | None = None,
) -> dict[str, Any]:
    """Roll back failed fleet repos and halt/roll back downstream dependents in reverse order."""
    validate_dag(manifest)
    by_name = manifest.by_name()
    waves = plan_waves(manifest)
    state = _load_state(state_path)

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
    halted_repos: list[str] = []
    all_rollbacks_ok = True

    for repo_name in reverse_order:
        repo = by_name[repo_name]
        existing_entry = dict(run_repos.get(repo_name, {"name": repo_name}))
        raw_tokens = existing_entry.get("fencing_tokens", {})
        fencing_tokens = dict(raw_tokens) if isinstance(raw_tokens, dict) else {}
        reason = f"rollback:{owner_cid}" if repo_name in root_set else f"upstream_failed:{','.join(roots)}"

        receipt = _execute_rollback(
            repo,
            fencing_tokens=fencing_tokens,
            rollback_runner=rollback_runner,
            reason=reason,
        )
        if receipt is not None:
            rollback_results[repo_name] = receipt
            if receipt.get("ok"):
                rolled_back_repos.append(repo_name)
                existing_entry["status"] = "rolled_back"
                existing_entry["outcome"] = "rolled_back"
                existing_entry["rollback"] = receipt
            else:
                all_rollbacks_ok = False
                existing_entry["status"] = "failed"
                existing_entry["outcome"] = "rollback_failed"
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
    halted_repos = sorted(set(halted_repos))

    mgr = ResourceLeaseManager(lease_dir)
    reclaimed_leases = mgr.reclaim()

    result: dict[str, Any] = {
        "ok": all_rollbacks_ok,
        "failed_repos": roots,
        "halted_repos": halted_repos,
        "rolled_back_repos": rolled_back_repos,
        "reclaimed_leases": reclaimed_leases,
        "rollback_results": rollback_results,
        "state_path": str(state_path) if state_path is not None else None,
    }

    if state_path is not None:
        updated_state = dict(state) if isinstance(state, dict) else {"name": manifest.name, "waves": waves}
        updated_state["repos"] = run_repos
        updated_state["failed_repos"] = roots
        updated_state["halted_repos"] = halted_repos
        updated_state["rolled_back_repos"] = rolled_back_repos
        updated_state["reclaimed_leases"] = reclaimed_leases
        updated_state["last_rollback_at"] = _utc_now_iso()
        _write_state_atomic(state_path, updated_state)

    return result


__all__ = [
    "plan",
    "rollback_wave",
    "run_wave",
    "status",
    "verify",
]
