"""Ephemeral worktree subset evaluation cell for merge_train.

Pure Python 3.10+ stdlib only, zero external dependencies.
"""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, Sequence

try:
    from fractalpus.autopilot.phase4_cells.git_conflict_resolver import (
        resolve_git_conflicts_semantically,
    )
except ImportError:
    resolve_git_conflicts_semantically = None  # type: ignore[assignment]

if TYPE_CHECKING:
    from ._common import EvalResult


def _evaluate_subset(
    *,
    repo_root: Path,
    worktree_root: Path,
    run_id: str,
    step_idx: int,
    base: str,
    base_sha: str,
    branches: Sequence[str],
    test_cmd: str,
    dry_run: bool,
    risk_gate: bool,
    astra_cmd: str,
    risk_threshold: int,
    timeout: int,
    created_refs: set[str],
    created_wts: set[Path],
    crosscheck: bool = False,
    crosscheck_policy: str = "advisory",
    crosscheck_cmd: str | None = None,
    astra_cfg: dict[str, Any] | None = None,
    branch_shas: dict[str, str] | None = None,
    astra_dedup_cache: dict[Any, dict[str, Any]] | None = None,
    auto_select_tests: bool = False,
    enforce_immutable_rails: bool = False,
    labels: Sequence[str] = (),
    semantic_conflict_resolution: bool = True,
    ast_merge_driver: str = "auto",
    jev_drift_policy: str = "advisory",
) -> EvalResult:
    from ._common import (
        EvalResult as _default_eval_result,
        _GIT_IDENTITY_ARGS as _default_git_identity_args,
        _facade_attr,
    )
    from .astra_and_jev import (
        _default_astra_audit_result as _default_astra_audit_result_fn,
    )
    from .git_exec import (
        _cleanup_worktree_and_ref as _default_cleanup_worktree_and_ref,
        _extract_conflict_files as _default_extract_conflict_files,
        _run_git as _default_run_git,
    )
    from .subset_eval_gates import (
        _run_subset_crosscheck_and_tests,
        _run_subset_immutable_and_ast_gates,
        _run_subset_risk_and_astra_gates,
    )

    eval_result_cls = _facade_attr("EvalResult", _default_eval_result)
    git_identity_args = _facade_attr("_GIT_IDENTITY_ARGS", _default_git_identity_args)
    run_git = _facade_attr("_run_git", _default_run_git)
    extract_conflict_files = _facade_attr(
        "_extract_conflict_files", _default_extract_conflict_files
    )
    cleanup_worktree_and_ref = _facade_attr(
        "_cleanup_worktree_and_ref", _default_cleanup_worktree_and_ref
    )
    default_astra_audit_result = _facade_attr(
        "_default_astra_audit_result", _default_astra_audit_result_fn
    )

    suffix = "batch" if step_idx == 0 else f"b{step_idx}"
    ref_name = f"_train/{run_id}_{suffix}"
    wt_path = worktree_root / f"_train_{run_id}_{suffix}"
    worktree_root.mkdir(parents=True, exist_ok=True)
    created_refs.add(ref_name)
    created_wts.add(wt_path)

    effective_astra = astra_cfg or {
        "enabled": False,
        "auto_on_gear": None,
        "policy": "off",
        "reason": "disabled",
    }

    result = eval_result_cls(
        passed=False,
        ref_name=ref_name,
        worktree_path=str(wt_path),
        risk_gate_result={
            "triggered": False,
            "reason": "dry_run" if dry_run else ("disabled" if not risk_gate else "below_threshold"),
            "command": None,
            "returncode": None,
            "stdout_tail": "",
            "stderr_tail": "",
        },
        crosscheck_result={
            "enabled": False,
            "verdict": "skipped",
            "policy": crosscheck_policy,
        },
        astra_audit_result=default_astra_audit_result(
            enabled=bool(effective_astra.get("enabled", False)),
            auto_on_gear=effective_astra.get("auto_on_gear"),
            policy=str(effective_astra.get("policy", "off")),
            verdict="skipped",
            reason="dry_run" if dry_run else str(effective_astra.get("reason", "disabled")),
        ),
        jev_pr_risk_result=None,
    )

    try:
        run_git(["worktree", "add", "-B", ref_name, str(wt_path), base_sha], cwd=repo_root, check=True)

        # 1. Optimistic sequential merge of branches onto ephemeral ref.
        for br in branches:
            merge_proc = run_git(
                [*git_identity_args, "merge", "--no-ff", "--no-edit", br],
                cwd=wt_path,
                check=False,
            )
            if merge_proc.returncode != 0:
                conflicts = extract_conflict_files(wt_path)
                if conflicts and semantic_conflict_resolution:
                    resolver = _facade_attr(
                        "resolve_git_conflicts_semantically",
                        resolve_git_conflicts_semantically,
                    )
                    if resolver is not None:
                        sem_res = resolver(
                            wt_path,
                            driver=ast_merge_driver,
                            stage_resolved=True,
                            run_cone_tests=False,
                        )
                        if getattr(sem_res, "ok", False):
                            run_git([*git_identity_args, "commit", "--no-edit"], cwd=wt_path, check=True)
                            result.semantic_resolutions.append({
                                "branch": br,
                                "driver_used": getattr(sem_res, "driver_used", ast_merge_driver),
                                "merged_files": list(getattr(sem_res, "merged_files", ())),
                                "verdict": getattr(sem_res, "verdict", "MERGED_VERIFIED"),
                            })
                            continue
                        result.failure_stage = "merge_conflict"
                        result.conflict_files = conflicts
                        result.semantic_merge_repair_packet = getattr(sem_res, "repair_packet", None)
                        sem_err = getattr(sem_res, "error", None) or getattr(sem_res, "verdict", "rejected")
                        result.error_summary = (
                            f"merge conflict while merging '{br}' "
                            f"(semantic resolution failed: {sem_err}): {', '.join(conflicts)}"
                        )
                        run_git(["merge", "--abort"], cwd=wt_path, check=False)
                        return result
                    result.failure_stage = "merge_conflict"
                    result.conflict_files = conflicts
                    result.error_summary = (
                        f"merge conflict while merging '{br}' "
                        f"(semantic resolver unavailable): {', '.join(conflicts)}"
                    )
                    run_git(["merge", "--abort"], cwd=wt_path, check=False)
                    return result
                result.failure_stage = "merge_conflict"
                result.conflict_files = conflicts
                detail = ", ".join(conflicts) if conflicts else (merge_proc.stderr or merge_proc.stdout).strip()
                result.error_summary = f"merge conflict while merging '{br}': {detail}"
                run_git(["merge", "--abort"], cwd=wt_path, check=False)
                return result

        # 2, 2b, 3. Risk scoring, immutable rails, and AST drift validator.
        gates_ok, touched_files, risk_score, high_risk_files, diff_text = (
            _run_subset_immutable_and_ast_gates(
                result=result,
                repo_root=repo_root,
                wt_path=wt_path,
                base=base,
                base_sha=base_sha,
                branches=branches,
                labels=labels,
                enforce_immutable_rails=enforce_immutable_rails,
                jev_drift_policy=jev_drift_policy,
                dry_run=dry_run,
            )
        )
        if not gates_ok:
            return result

        if dry_run:
            result.passed = True
            return result

        # 4, 5, 6. Tests, optional Jev advisory, and behavioral crosscheck.
        tests_ok, jev_advisory, jev_advisory_attempted = _run_subset_crosscheck_and_tests(
            result=result,
            repo_root=repo_root,
            worktree_root=worktree_root,
            wt_path=wt_path,
            base=base,
            branches=branches,
            test_cmd=test_cmd,
            auto_select_tests=auto_select_tests,
            touched_files=touched_files,
            high_risk_files=high_risk_files,
            risk_score=risk_score,
            diff_text=diff_text,
            timeout=timeout,
            crosscheck=crosscheck,
            crosscheck_policy=crosscheck_policy,
            crosscheck_cmd=crosscheck_cmd,
        )
        if not tests_ok:
            return result

        # 7, 8. Adversarial risk gate and System-1 Jev -> System-2 Astra audit.
        audit_ok = _run_subset_risk_and_astra_gates(
            result=result,
            repo_root=repo_root,
            wt_path=wt_path,
            base=base,
            branches=branches,
            touched_files=touched_files,
            high_risk_files=high_risk_files,
            risk_score=risk_score,
            diff_text=diff_text,
            risk_gate=risk_gate,
            risk_threshold=risk_threshold,
            astra_cmd=astra_cmd,
            effective_astra=effective_astra,
            branch_shas=branch_shas,
            astra_dedup_cache=astra_dedup_cache,
            jev_advisory=jev_advisory,
            jev_advisory_attempted=jev_advisory_attempted,
            timeout=timeout,
        )
        if not audit_ok:
            return result

        result.passed = True
        return result
    finally:
        cleanup_worktree_and_ref(repo_root, wt_path, ref_name)
