"""Merge train runner, binary culprit bisection, and PR list helpers."""
from __future__ import annotations

import inspect
import json
import os
import secrets
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ._common import EvalResult, _facade_attr
from .multi_train_telemetry import record_train_run_telemetry
from .native_queue_rank_bridge import rank_pr_queue
from .speculative_merge_tree import run_speculative_cumulative_gate

__all__ = [
    "_bisect_ghprits",
    "_extract_pr_numbers",
    "_load_prs_json",
    "_record_merge_train_closed_loop_outcomes",
    "rank_merge_train_queue",
    "run_merge_train",
    "run_speculative_cumulative_gate",
]


def rank_merge_train_queue(
    prs: Sequence[dict[str, Any]],
    *,
    prefer_native: bool = True,
    timeout_sec: float = 5.0,
) -> dict[str, Any]:
    """Rank merge-train PR candidates via `pr_queue_rank_s0` (with stdlib parity fallback)."""
    return rank_pr_queue(prs, prefer_native=prefer_native, timeout_sec=timeout_sec)


def _record_merge_train_closed_loop_outcomes(
    receipt: dict[str, Any],
    *,
    ops_dir: Path,
    repo_root: Path,
) -> dict[str, Any]:
    """Fail-safe recording of merge-train outcomes to routing ledger, economy, and squads."""
    passed = receipt.get("status") == "pass"
    branches = tuple(str(b) for b in (receipt.get("branches") or ()) if str(b).strip())
    title = f"merge-train:{','.join(branches)}" if branches else "merge-train"
    summary: dict[str, Any] = {}

    try:
        from fractalpus.routing.decision_ledger import record_routing_ledger_outcome

        summary["routing_ledger"] = record_routing_ledger_outcome(
            source="merge_train",
            passed=passed,
            branches=branches,
            ops_dir=ops_dir,
        )
    except Exception as exc:  # noqa: BLE001
        summary["routing_ledger"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from fractalpus.routing_economy import record_routing_economy_outcome

        summary["routing_economy"] = record_routing_economy_outcome(
            ops_dir=ops_dir,
            quality=1.0 if passed else 0.0,
            actual_usd=0.0,
            context={"source": "merge_train", "branches": list(branches)},
        )
    except Exception as exc:  # noqa: BLE001
        summary["routing_economy"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    try:
        from fractalpus.specialization.squads import record_squad_outcome

        summary["squad_outcome"] = record_squad_outcome(
            ops_dir=ops_dir,
            task_title=title,
            brief_text=f"Merge train outcome for {', '.join(branches) or 'batch'}",
            passed=passed,
            source="merge_train",
            repo_root=repo_root,
        )
    except Exception as exc:  # noqa: BLE001
        summary["squad_outcome"] = {"recorded": False, "error": f"{type(exc).__name__}: {exc}"}

    return summary


def _resolve_branch_shas_parallel(
    branch_list: Sequence[str],
    *,
    cwd: Path,
    run_git_fn: Callable[..., Any],
) -> tuple[dict[str, str], list[str]]:
    """Resolve branch commit SHAs in parallel while preserving input order."""
    if not branch_list:
        return {}, []

    def _resolve_one(br: str) -> tuple[str, str | None]:
        proc = run_git_fn(["rev-parse", "--verify", f"{br}^{{commit}}"], cwd=cwd, check=False)
        if proc.returncode != 0:
            return br, None
        return br, proc.stdout.strip()

    if len(branch_list) == 1:
        br, sha = _resolve_one(branch_list[0])
        if sha is None:
            return {}, [br]
        return {br: sha}, []

    with ThreadPoolExecutor(max_workers=len(branch_list)) as pool:
        results = list(pool.map(_resolve_one, branch_list))

    branch_shas: dict[str, str] = {}
    missing_branches: list[str] = []
    for br, sha in results:
        if sha is None:
            missing_branches.append(br)
        else:
            branch_shas[br] = sha
    return branch_shas, missing_branches


def _bisect_ghprits(
    branches: list[str],
    eval_fn: Callable[[list[str]], EvalResult],
) -> tuple[list[str], list[str], list[dict[str, Any]]]:
    """Isolate culprit branches via binary bisect, including 2-branch interaction failures."""
    cache: dict[tuple[str, ...], EvalResult] = {}
    trace: list[dict[str, Any]] = []
    state_lock = threading.Lock()

    def check(subset: list[str]) -> bool:
        key = tuple(subset)
        with state_lock:
            cached = cache.get(key)
        if cached is not None:
            return cached.passed
        res = eval_fn(subset)
        with state_lock:
            cache[key] = res
            trace.append({
                "branches": list(subset),
                "status": "pass" if res.passed else "fail",
                "failure_stage": res.failure_stage,
            })
        return res.passed

    def check_pair(left: list[str], right: list[str]) -> tuple[bool, bool]:
        """Evaluate left and right bisect halves concurrently."""
        if len(left) == 0 or len(right) == 0:
            return check(left), check(right)
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_left = pool.submit(check, left)
            f_right = pool.submit(check, right)
            return f_left.result(), f_right.result()

    def narrow_side(target: list[str], fixed: list[str]) -> list[str]:
        """Return minimal subset of `target` that still fails when merged with `fixed`."""
        if len(target) <= 1:
            return list(target)
        mid = len(target) // 2
        left, right = target[:mid], target[mid:]
        left_ok, right_ok = check_pair(left + fixed, right + fixed)
        if not left_ok:
            return narrow_side(left, fixed)
        if not right_ok:
            return narrow_side(right, fixed)
        # Need elements from both halves of target to trigger failure with fixed.
        min_l = narrow_side(left, right + fixed)
        min_r = narrow_side(right, min_l + fixed)
        return min_l + min_r

    def isolate(subset: list[str], known_failed: bool) -> list[str]:
        if not subset:
            return []
        if not known_failed and check(subset):
            return []
        if len(subset) == 1:
            return list(subset)
        mid = len(subset) // 2
        left, right = subset[:mid], subset[mid:]
        left_ok, right_ok = check_pair(left, right)
        culprits: list[str] = []
        if not left_ok:
            culprits.extend(isolate(left, True))
        if not right_ok:
            culprits.extend(isolate(right, True))
        if left_ok and right_ok:
            # Cross-branch interaction (e.g. merge conflict or cross-glob AST break).
            min_l = narrow_side(left, right)
            min_r = narrow_side(right, min_l)
            culprits.extend(min_l + min_r)
        return culprits

    culprit_set = set(isolate(branches, True))
    # Re-verify remaining clean branches to catch co-occurring solo + cross-half interactions.
    while True:
        remaining = [b for b in branches if b not in culprit_set]
        if not remaining or check(remaining):
            break
        newly_isolated = isolate(remaining, True)
        if not newly_isolated:
            break
        prev_size = len(culprit_set)
        culprit_set.update(newly_isolated)
        if len(culprit_set) == prev_size:
            break
    culprits = [b for b in branches if b in culprit_set]
    clean = [b for b in branches if b not in culprit_set]
    return culprits, clean, trace


def run_merge_train(
    *,
    branches: Sequence[str],
    base: str = "main",
    test_cmd: str | None = None,
    dry_run: bool = False,
    risk_gate: bool = False,
    astra_cmd: str = "",
    risk_threshold: int = 1,
    worktree_root: Path | None = None,
    repo_root: Path | None = None,
    ops_dir: Path | None = None,
    timeout: int = 300,
    crosscheck: bool | None = None,
    crosscheck_policy: str | None = None,
    crosscheck_cmd: str | None = None,
    astra_audit: bool = False,
    astra_policy: str | None = None,
    enforce_immutable_rails: bool = False,
    labels: Sequence[str] = (),
    semantic_conflict_resolution: bool = True,
    ast_merge_driver: str = "auto",
    jev_drift_policy: str = "advisory",
    speculative_cumulative_gate: bool = False,
    train_id: str | None = None,
) -> dict[str, Any]:
    """Execute the optimistic merge train and return a graveyard-ready receipt dict."""
    from ._common import _utc_now_iso as _common_utc_now_iso
    from .astra_and_jev import (
        _default_astra_audit_result as _aj_default_astra_audit_result,
    )
    from .crosscheck import _count_leaks as _cc_count_leaks
    from .git_exec import _cleanup_worktree_and_ref as _ge_cleanup_worktree_and_ref
    from .git_exec import _default_worktree_root as _ge_default_worktree_root
    from .git_exec import _run_git as _ge_run_git
    from .policy_config import _resolve_astra_policy as _pc_resolve_astra_policy
    from .risk_and_tests import (
        _resolve_repo_default_test_cmd as _rt_resolve_repo_default_test_cmd,
    )
    from .subset_eval import _evaluate_subset as _se_evaluate_subset

    utc_now_iso_fn = _facade_attr("_utc_now_iso", _common_utc_now_iso)
    run_git_fn = _facade_attr("_run_git", _ge_run_git)
    default_wt_root_fn = _facade_attr("_default_worktree_root", _ge_default_worktree_root)
    resolve_default_test_cmd_fn = _facade_attr(
        "_resolve_repo_default_test_cmd", _rt_resolve_repo_default_test_cmd
    )
    resolve_astra_policy_fn = _facade_attr("_resolve_astra_policy", _pc_resolve_astra_policy)
    default_astra_audit_result_fn = _facade_attr(
        "_default_astra_audit_result", _aj_default_astra_audit_result
    )
    evaluate_subset_fn = _facade_attr("_evaluate_subset", _se_evaluate_subset)
    bisect_ghprits_fn = _facade_attr("_bisect_ghprits", _bisect_ghprits)
    cleanup_wt_and_ref_fn = _facade_attr("_cleanup_worktree_and_ref", _ge_cleanup_worktree_and_ref)
    count_leaks_fn = _facade_attr("_count_leaks", _cc_count_leaks)
    run_speculative_cumulative_gate_fn = _facade_attr(
        "run_speculative_cumulative_gate", run_speculative_cumulative_gate
    )

    ts_utc = utc_now_iso_fn()
    started_mono = time.monotonic()
    effective_train_id = (
        train_id.strip()
        if isinstance(train_id, str) and train_id.strip()
        else (os.environ.get("FRACTALPUS_MERGE_TRAIN_ID", "").strip() or "default")
    )
    branch_list = [b.strip() for b in branches if b.strip()]
    base_ref = base.strip() or "main"

    if not branch_list:
        raise ValueError("At least one branch must be supplied via --branches.")

    effective_crosscheck = (len(branch_list) >= 2) if crosscheck is None else bool(crosscheck)
    effective_crosscheck_policy = (
        ("gate_p0" if len(branch_list) >= 2 else "advisory")
        if crosscheck_policy is None
        else crosscheck_policy
    )

    raw_root = (repo_root or Path.cwd()).resolve()
    top_proc = run_git_fn(["rev-parse", "--show-toplevel"], cwd=raw_root, check=False)
    resolved_repo = Path(top_proc.stdout.strip()).resolve() if top_proc.returncode == 0 else raw_root
    wt_root = (worktree_root.resolve() if worktree_root is not None else default_wt_root_fn(resolved_repo))
    effective_test_cmd = resolve_default_test_cmd_fn(resolved_repo) if test_cmd is None else test_cmd

    astra_cfg = resolve_astra_policy_fn(resolved_repo, astra_audit, astra_policy)
    astra_dedup_cache: dict[Any, dict[str, Any]] = {}

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{os.getpid()}_{secrets.token_hex(3)}"
    created_refs: set[str] = set()
    created_wts: set[Path] = set()
    wt_prefix = f"_train_{run_id}"
    ref_prefix = f"_train/{run_id}"
    step_counter = [0]
    eval_lock = threading.Lock()

    receipt: dict[str, Any] = {
        "status": "fail",
        "base": base_ref,
        "branches": branch_list,
        "culprit_branches": [],
        "clean_branches": [],
        "failure_stage": None,
        "ast_findings": [],
        "conflict_files": [],
        "risk_score": 0,
        "high_risk_files": [],
        "immutable_rail_violations": [],
        "risk_gate_result": {
            "triggered": False,
            "reason": "not_run",
            "command": None,
            "returncode": None,
            "stdout_tail": "",
            "stderr_tail": "",
        },
        "crosscheck_result": {
            "enabled": False,
            "verdict": "skipped",
            "policy": effective_crosscheck_policy,
        },
        "astra_audit_result": default_astra_audit_result_fn(
            enabled=bool(astra_cfg.get("enabled", False)),
            auto_on_gear=astra_cfg.get("auto_on_gear"),
            policy=str(astra_cfg.get("policy", "off")),
            verdict="skipped",
            reason="dry_run" if dry_run else str(astra_cfg.get("reason", "disabled")),
        ),
        "jev_pr_risk_result": None,
        "semantic_resolutions": [],
        "semantic_merge_repair_packet": None,
        "jev_drift_result": None,
        "speculative_cumulative_gate": {
            "enabled": False,
            "status": "skipped",
            "reason": "dry_run" if dry_run else "disabled",
        },
        "test_returncode": None,
        "test_stdout_tail": "",
        "test_stderr_tail": "",
        "error_summary": "",
        "leaked_worktrees": 0,
        "leaked_refs": 0,
        "bisect_steps": 0,
        "bisect_trace": [],
        "timestamp_utc": ts_utc,
    }

    try:
        # Resolve base and all branch refs upfront before creating any worktree.
        base_proc = run_git_fn(["rev-parse", "--verify", f"{base_ref}^{{commit}}"], cwd=resolved_repo, check=False)
        if base_proc.returncode != 0:
            receipt["failure_stage"] = "resolve_refs"
            receipt["error_summary"] = f"base ref '{base_ref}' does not resolve to a commit"
            return receipt
        base_sha = base_proc.stdout.strip()

        branch_shas, missing_branches = _resolve_branch_shas_parallel(
            branch_list,
            cwd=resolved_repo,
            run_git_fn=run_git_fn,
        )
        if missing_branches:
            receipt["failure_stage"] = "resolve_refs"
            receipt["culprit_branches"] = missing_branches
            receipt["clean_branches"] = [b for b in branch_list if b not in missing_branches]
            receipt["error_summary"] = f"branch ref(s) failed to resolve: {', '.join(missing_branches)}"
            return receipt

        if speculative_cumulative_gate and not dry_run:
            spec_res = run_speculative_cumulative_gate_fn(
                repo_root=resolved_repo,
                base_ref=base_ref,
                pr_refs=branch_list,
                verify_cmd=effective_test_cmd,
                timeout=timeout,
            )
            receipt["speculative_cumulative_gate"] = spec_res.to_dict()
            if not spec_res.ok:
                receipt["status"] = "fail"
                receipt["failure_stage"] = spec_res.failure_stage or "speculative_cumulative_gate"
                receipt["culprit_branches"] = list(spec_res.quarantined_prs)
                receipt["clean_branches"] = list(spec_res.clean_prs)
                receipt["conflict_files"] = list(spec_res.conflict_files)
                receipt["bisect_steps"] = spec_res.bisect_steps
                receipt["bisect_trace"] = list(spec_res.bisect_trace)
                receipt["error_summary"] = spec_res.diagnostic
                return receipt

        subset_results: dict[tuple[str, ...], EvalResult] = {}

        def eval_subset(subset: Sequence[str]) -> EvalResult:
            with eval_lock:
                idx = step_counter[0]
                step_counter[0] += 1
            eval_kwargs: dict[str, Any] = {
                "repo_root": resolved_repo,
                "worktree_root": wt_root,
                "run_id": run_id,
                "step_idx": idx,
                "base": base_ref,
                "base_sha": base_sha,
                "branches": subset,
                "test_cmd": effective_test_cmd,
                "dry_run": dry_run,
                "risk_gate": risk_gate,
                "astra_cmd": astra_cmd,
                "risk_threshold": risk_threshold,
                "timeout": timeout,
                "created_refs": created_refs,
                "created_wts": created_wts,
                "crosscheck": effective_crosscheck,
                "crosscheck_policy": effective_crosscheck_policy,
                "crosscheck_cmd": crosscheck_cmd,
                "astra_cfg": astra_cfg,
                "branch_shas": branch_shas,
                "astra_dedup_cache": astra_dedup_cache,
                "auto_select_tests": (test_cmd is None),
                "enforce_immutable_rails": enforce_immutable_rails,
                "labels": labels,
                "semantic_conflict_resolution": semantic_conflict_resolution,
                "ast_merge_driver": ast_merge_driver,
                "jev_drift_policy": jev_drift_policy,
            }
            optional_keys = (
                "semantic_conflict_resolution",
                "ast_merge_driver",
                "jev_drift_policy",
            )
            sig = inspect.signature(evaluate_subset_fn)
            params = sig.parameters
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if not has_var_kw:
                for key in optional_keys:
                    if key not in params or params[key].kind == inspect.Parameter.POSITIONAL_ONLY:
                        eval_kwargs.pop(key, None)
            res = evaluate_subset_fn(**eval_kwargs)
            with eval_lock:
                subset_results[tuple(subset)] = res
            return res

        batch_res = eval_subset(branch_list)
        receipt["ast_findings"] = batch_res.ast_findings
        receipt["conflict_files"] = batch_res.conflict_files
        receipt["risk_score"] = batch_res.risk_score
        receipt["high_risk_files"] = batch_res.high_risk_files
        receipt["immutable_rail_violations"] = batch_res.immutable_rail_violations
        receipt["risk_gate_result"] = batch_res.risk_gate_result
        receipt["crosscheck_result"] = batch_res.crosscheck_result
        receipt["astra_audit_result"] = batch_res.astra_audit_result
        receipt["jev_pr_risk_result"] = batch_res.jev_pr_risk_result
        receipt["semantic_resolutions"] = list(getattr(batch_res, "semantic_resolutions", None) or [])
        receipt["semantic_merge_repair_packet"] = getattr(batch_res, "semantic_merge_repair_packet", None)
        receipt["jev_drift_result"] = getattr(batch_res, "jev_drift_result", None)
        receipt["test_returncode"] = batch_res.test_returncode
        receipt["test_stdout_tail"] = batch_res.test_stdout_tail
        receipt["test_stderr_tail"] = batch_res.test_stderr_tail

        if batch_res.passed:
            receipt["status"] = "dry_run" if dry_run else "pass"
            receipt["clean_branches"] = list(branch_list)
            receipt["culprit_branches"] = []
            receipt["failure_stage"] = None
            receipt["error_summary"] = ""
            return receipt

        # Full batch failed.
        receipt["status"] = "dry_run" if dry_run else "fail"
        receipt["failure_stage"] = batch_res.failure_stage
        receipt["error_summary"] = batch_res.error_summary

        if len(branch_list) > 1:
            if batch_res.failure_stage == "astra_audit":
                receipt["culprit_branches"] = []
                receipt["clean_branches"] = []
                receipt["bisect_trace"] = []
                receipt["bisect_steps"] = 0
                receipt["error_summary"] = f"{batch_res.error_summary}; unresolved batch attribution"
            else:
                culprits, clean, trace = bisect_ghprits_fn(branch_list, eval_subset)
                receipt["culprit_branches"] = culprits
                receipt["clean_branches"] = clean
                receipt["bisect_trace"] = trace
                receipt["bisect_steps"] = len(trace)
                if clean:
                    clean_res = subset_results.get(tuple(clean))
                    if clean_res is not None and clean_res.passed:
                        receipt["semantic_resolutions"] = list(
                            getattr(clean_res, "semantic_resolutions", None) or []
                        )
                        if (
                            batch_res.failure_stage != "jev_semantic_drift"
                            and getattr(clean_res, "jev_drift_result", None) is not None
                        ):
                            receipt["jev_drift_result"] = getattr(
                                clean_res, "jev_drift_result", None
                            )
                if culprits:
                    receipt["error_summary"] = (
                        f"{batch_res.error_summary}; isolated culprits={culprits}"
                    )
        else:
            receipt["culprit_branches"] = list(branch_list)
            receipt["clean_branches"] = []

        return receipt
    except Exception as exc:  # noqa: BLE001
        receipt["status"] = "fail"
        receipt["failure_stage"] = "internal_error"
        receipt["error_summary"] = f"{type(exc).__name__}: {exc}"
        return receipt
    finally:
        # Defense-in-depth cleanup for any worktree or ref touched during this run.
        for wt_path in sorted(created_wts):
            if wt_path.exists():
                cleanup_wt_and_ref_fn(resolved_repo, wt_path, None)
        for ref_name in sorted(created_refs):
            cleanup_wt_and_ref_fn(resolved_repo, None, ref_name)
        run_git_fn(["worktree", "prune"], cwd=resolved_repo, check=False)
        # Remove the container directory only if empty (never rm -rf).
        try:
            if wt_root.is_dir() and not any(wt_root.iterdir()):
                wt_root.rmdir()
        except OSError:
            pass
        leaked_wt, leaked_refs = count_leaks_fn(resolved_repo, wt_prefix, ref_prefix)
        receipt["leaked_worktrees"] = leaked_wt
        receipt["leaked_refs"] = leaked_refs
        if not dry_run and receipt.get("status") in ("pass", "fail"):
            target_ops = ops_dir or (
                Path(os.environ["FRACTALPUS_OPS_DIR"])
                if os.environ.get("FRACTALPUS_OPS_DIR", "").strip()
                else resolved_repo / ".ops"
            )
            receipt["closed_loop_outcomes"] = _record_merge_train_closed_loop_outcomes(
                receipt,
                ops_dir=target_ops,
                repo_root=resolved_repo,
            )
            queue_drain_latency_ms = max(0.0, (time.monotonic() - started_mono) * 1000.0)
            receipt["multi_train_telemetry"] = record_train_run_telemetry(
                receipt,
                ops_dir=target_ops,
                train_id=effective_train_id,
                run_id=run_id,
                queue_drain_latency_ms=queue_drain_latency_ms,
            )


def _extract_pr_numbers(items: Any) -> list[int | str]:
    """Extract PR numbers from a sequence of friction-signal dicts or raw identifiers."""
    if not isinstance(items, Sequence) or isinstance(items, (str, bytes)):
        return []
    nums: list[int | str] = []
    for item in items:
        if isinstance(item, dict):
            num = item.get("pr_number", item.get("pr", item.get("number")))
            if num is not None:
                nums.append(num)
        elif item is not None:
            nums.append(item)
    return nums


def _load_prs_json(path_str: str) -> list[dict[str, Any]]:
    """Load PR records from a JSON file containing a list or {\"prs\": [...]} dict."""
    raw = json.loads(Path(path_str).read_text(encoding="utf-8"))
    if isinstance(raw, list):
        return raw
    if isinstance(raw, dict) and isinstance(raw.get("prs"), list):
        return raw["prs"]
    raise ValueError(f"--prs-json must contain a JSON list or {{\"prs\": [...]}} dict: {path_str}")
