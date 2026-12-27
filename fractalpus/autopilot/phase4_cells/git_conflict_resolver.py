"""Git conflict resolution orchestration via semistructured AST merge and Phase-4 gate."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from fractalpus.autopilot.phase4_cells._shared import (
    SemistructuredMergeResult,
    _facade_attr,
    _norm_rel,
    _run_cmd,
)
from fractalpus.autopilot.phase4_cells.ast_merge_engine import (
    run_semistructured_ast_merge,
)


def resolve_git_conflicts_semantically(
    repo_root: str | Path,
    *,
    driver: str = "auto",
    stage_resolved: bool = False,
    run_lint_type: bool = False,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = False,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> SemistructuredMergeResult:
    """Resolve real git merge conflicts using semistructured AST merge + fail-closed Phase-4 gate."""
    from fractalpus.autopilot.phase4_cells.gate_runner import (
        normalize_ast_merge_driver,
        run_phase4_semantic_gate,
    )

    _normalize_driver = _facade_attr(
        "normalize_ast_merge_driver", normalize_ast_merge_driver
    )
    _run_cmd_fn = _facade_attr("_run_cmd", _run_cmd)
    _run_ast_merge = _facade_attr(
        "run_semistructured_ast_merge", run_semistructured_ast_merge
    )
    _run_gate = _facade_attr("run_phase4_semantic_gate", run_phase4_semantic_gate)

    driver_requested = _normalize_driver(driver)
    root = Path(repo_root)

    def _git(args: list[str]) -> tuple[int, str, str]:
        return _run_cmd_fn(
            ["git", *args], root, timeout_s=timeout_s, command_runner=command_runner
        )

    def _git_lines(args: list[str]) -> list[str]:
        rc, out, _err = _git(args)
        if rc != 0:
            return []
        return [_norm_rel(ln) for ln in out.splitlines() if _norm_rel(ln)]

    def _git_show(spec: str) -> tuple[bool, str]:
        rc, out, _err = _git(["show", spec])
        if rc != 0:
            return False, ""
        return True, out

    def _git_show_optional(spec: str) -> str:
        ok, text = _git_show(spec)
        return text if ok else ""

    def _fail_discovery(err: str) -> SemistructuredMergeResult:
        return SemistructuredMergeResult(
            ok=False,
            driver_requested=driver_requested,
            driver_used="builtin_ast" if driver_requested == "auto" else driver_requested,
            merged_files=(),
            conflict_files=(),
            phase4_result=None,
            verdict="REJECT_MERGE_CONFLICT",
            repair_packet={
                "verdict": "REJECT_MERGE_CONFLICT",
                "conflict_files": [],
                "error": err,
            },
            error=err,
        )

    if not root.is_dir():
        return _fail_discovery(f"Repository root does not exist or is not a directory: '{root}'")
    rc_wt, out_wt, err_wt = _git(["rev-parse", "--is-inside-work-tree"])
    if rc_wt != 0 or out_wt.strip().lower() != "true":
        detail = (err_wt or out_wt or f"rc={rc_wt}").strip()
        return _fail_discovery(f"Repository root '{root}' is not inside a git work tree: {detail}")
    rc_u, out_u, err_u = _git(["diff", "--name-only", "--diff-filter=U"])
    if rc_u != 0:
        detail = (err_u or out_u or f"rc={rc_u}").strip()
        return _fail_discovery(f"Failed to list unmerged git files (rc={rc_u}): {detail}")
    unmerged_files = sorted({_norm_rel(ln) for ln in out_u.splitlines() if _norm_rel(ln)})

    rc_mh, out_mh, _ = _git(["rev-parse", "-q", "--verify", "MERGE_HEAD"])
    has_merge_head = rc_mh == 0 and bool(out_mh.strip())
    merge_base: str | None = None
    if has_merge_head:
        rc_mb, out_mb, _ = _git(["merge-base", "HEAD", "MERGE_HEAD"])
        if rc_mb == 0 and out_mb.strip():
            merge_base = out_mb.strip()

    other_changed: set[str] = set()
    other_changed.update(_git_lines(["diff", "--name-only", "HEAD"]))
    other_changed.update(_git_lines(["diff", "--cached", "--name-only"]))
    if has_merge_head and merge_base:
        other_changed.update(_git_lines(["diff", "--name-only", f"{merge_base}..HEAD"]))
        other_changed.update(_git_lines(["diff", "--name-only", f"{merge_base}..MERGE_HEAD"]))
    other_changed -= set(unmerged_files)

    extra_base: dict[str, str] = {}
    extra_ours: dict[str, str] = {}
    extra_theirs: dict[str, str] = {}

    if unmerged_files:
        file_triples: dict[str, tuple[str, str, str]] = {}
        extract_errors: list[str] = []
        for rel in unmerged_files:
            ok1, b_txt = _git_show(f":1:{rel}")
            ok2, o_txt = _git_show(f":2:{rel}")
            ok3, t_txt = _git_show(f":3:{rel}")
            if not (ok1 and ok2 and ok3):
                missing_stages = [
                    name
                    for ok_flag, name in ((ok1, ":1 (base)"), (ok2, ":2 (ours)"), (ok3, ":3 (theirs)"))
                    if not ok_flag
                ]
                extract_errors.append(
                    f"Failed to extract git index stage(s) {', '.join(missing_stages)} for '{rel}'"
                )
            else:
                file_triples[rel] = (b_txt, o_txt, t_txt)

        if extract_errors:
            err = "; ".join(extract_errors)
            return SemistructuredMergeResult(
                ok=False,
                driver_requested=driver_requested,
                driver_used="builtin_ast" if driver_requested == "auto" else driver_requested,
                merged_files=(),
                conflict_files=tuple(unmerged_files),
                phase4_result=None,
                verdict="REJECT_MERGE_CONFLICT",
                repair_packet={
                    "verdict": "REJECT_MERGE_CONFLICT",
                    "conflict_files": list(unmerged_files),
                    "error": err,
                },
                error=err,
            )

        if has_merge_head and merge_base:
            for rel in sorted(other_changed):
                extra_base[rel] = _git_show_optional(f"{merge_base}:{rel}")
                extra_ours[rel] = _git_show_optional(f"HEAD:{rel}")
                extra_theirs[rel] = _git_show_optional(f"MERGE_HEAD:{rel}")

        result = _run_ast_merge(
            root,
            file_triples,
            driver=driver_requested,
            changed_files=sorted(other_changed),
            extra_base_snapshots=extra_base or None,
            extra_ours_snapshots=extra_ours or None,
            extra_theirs_snapshots=extra_theirs or None,
            run_lint_type=run_lint_type,
            run_cone_tests=run_cone_tests,
            include_always_on_invariants=include_always_on_invariants,
            command_runner=command_runner,
            pytest_runner=pytest_runner,
            timeout_s=timeout_s,
        )
        if result.ok and stage_resolved and result.merged_files:
            rc_add, out_add, err_add = _git(["add", "--", *result.merged_files])
            if rc_add != 0:
                err = f"git add failed after verified merge (rc={rc_add}): {(err_add or out_add).strip()}"
                return SemistructuredMergeResult(
                    ok=False,
                    driver_requested=result.driver_requested,
                    driver_used=result.driver_used,
                    merged_files=result.merged_files,
                    conflict_files=(),
                    phase4_result=result.phase4_result,
                    verdict="REJECT_ROUTE_TO_REPAIR",
                    repair_packet={
                        "verdict": "REJECT_ROUTE_TO_REPAIR",
                        "error": err,
                    },
                    error=err,
                )
        return result

    # No unmerged files: verify merge delta via Phase-4 gate
    changed_set: set[str] = set()
    if has_merge_head and merge_base:
        changed_set.update(_git_lines(["diff", "--name-only", f"{merge_base}..HEAD"]))
        changed_set.update(_git_lines(["diff", "--name-only", f"{merge_base}..MERGE_HEAD"]))
        changed_set.update(_git_lines(["diff", "--cached", "--name-only"]))
        changed_set.update(_git_lines(["diff", "--name-only"]))
        for rel in sorted(changed_set):
            extra_base[rel] = _git_show_optional(f"{merge_base}:{rel}")
            extra_ours[rel] = _git_show_optional(f"HEAD:{rel}")
            extra_theirs[rel] = _git_show_optional(f"MERGE_HEAD:{rel}")
    else:
        rc_par, out_par, _ = _git(["rev-list", "--parents", "-n", "1", "HEAD"])
        parents = out_par.strip().split() if rc_par == 0 else []
        if len(parents) >= 3:
            changed_set.update(_git_lines(["diff", "--name-only", "HEAD^1..HEAD"]))
            changed_set.update(_git_lines(["diff", "--name-only", "HEAD^2..HEAD"]))
            rc_mb2, out_mb2, _ = _git(["merge-base", "HEAD^1", "HEAD^2"])
            mb2 = out_mb2.strip() if rc_mb2 == 0 and out_mb2.strip() else "HEAD^1"
            for rel in sorted(changed_set):
                extra_base[rel] = _git_show_optional(f"{mb2}:{rel}")
                extra_ours[rel] = _git_show_optional(f"HEAD^1:{rel}")
                extra_theirs[rel] = _git_show_optional(f"HEAD^2:{rel}")
        else:
            changed_set.update(_git_lines(["diff", "--cached", "--name-only"]))
            changed_set.update(_git_lines(["diff", "--name-only"]))

    sorted_changed = tuple(sorted(changed_set))
    phase4 = _run_gate(
        root,
        sorted_changed,
        base_snapshots=extra_base or None,
        ours_snapshots=extra_ours or None,
        theirs_snapshots=extra_theirs or None,
        run_lint_type=run_lint_type,
        run_cone_tests=run_cone_tests,
        include_always_on_invariants=include_always_on_invariants,
        command_runner=command_runner,
        pytest_runner=pytest_runner,
        timeout_s=timeout_s,
    )
    return SemistructuredMergeResult(
        ok=phase4.passed,
        driver_requested=driver_requested,
        driver_used="builtin_ast" if driver_requested == "auto" else driver_requested,
        merged_files=sorted_changed,
        conflict_files=(),
        phase4_result=phase4,
        verdict="MERGED_VERIFIED" if phase4.passed else "REJECT_ROUTE_TO_REPAIR",
        repair_packet=phase4.repair_packet,
        error=None if phase4.passed else "Phase-4 semantic verification gate rejected merge",
    )


__all__ = [
    "resolve_git_conflicts_semantically",
]
