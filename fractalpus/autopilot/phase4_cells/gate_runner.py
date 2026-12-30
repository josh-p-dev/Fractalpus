"""Phase-4 semantic verification gate runner and driver normalization."""

from __future__ import annotations

import os
from pathlib import Path
import posixpath
import shutil
import sys
import time
from typing import Any, Callable, Mapping, Sequence

from fractalpus.autopilot.phase4_cells._shared import (
    AST_MERGE_DRIVERS,
    Phase4GateResult,
    SemistructuredMergeResult,
    SemanticViolation,
    _detect_lang,
    _facade_attr,
    _norm_rel,
    _run_cmd,
)
from fractalpus.autopilot.phase4_cells.clobber_checks import (
    _build_repair_packet,
    _check_removed_symbols,
    _check_semantic_clobber,
)
from fractalpus.autopilot.phase4_cells.cone_discovery import (
    _build_py_module_index,
    _walk_repo_source_files,
    discover_cone_1,
)
from fractalpus.autopilot.phase4_cells.git_conflict_resolver import (
    resolve_git_conflicts_semantically,
)
from fractalpus.autopilot.phase4_cells.syntax_scanners import _check_conflict_markers
from fractalpus.autopilot.phase4_cells.verify_blood import verify_blood_cone
from fractalpus.autopilot.phase4_cells.verify_go import _verify_go_cone
from fractalpus.autopilot.phase4_cells.verify_python import _verify_python_cone
from fractalpus.autopilot.phase4_cells.verify_rust import _verify_rust_cone
from fractalpus.autopilot.phase4_cells.verify_ts import _verify_ts_cone


def normalize_ast_merge_driver(driver: str) -> str:
    """Validate and normalize an AST merge driver name."""
    allowed = (*AST_MERGE_DRIVERS, "builtin_ast")
    if not isinstance(driver, str):
        raise ValueError(f"Unknown ast_merge_driver {driver!r}; expected one of {allowed}")
    norm = driver.strip().lower()
    if norm not in allowed:
        raise ValueError(f"Unknown ast_merge_driver {driver!r}; expected one of {allowed}")
    return norm


def resolve_merge_conflicts_with_phase4_gate(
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
    """Resolve git merge conflicts via semistructured AST merge + Phase-4 gate."""
    fn = _facade_attr("resolve_git_conflicts_semantically", resolve_git_conflicts_semantically)
    return fn(
        repo_root,
        driver=driver,
        stage_resolved=stage_resolved,
        run_lint_type=run_lint_type,
        run_cone_tests=run_cone_tests,
        include_always_on_invariants=include_always_on_invariants,
        command_runner=command_runner,
        pytest_runner=pytest_runner,
        timeout_s=timeout_s,
    )


def _run_scoped_lint_type(
    repo_root: Path,
    cone_files: Sequence[str],
    *,
    command_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
) -> tuple[dict[str, Any], list[SemanticViolation]]:
    run_cmd_fn = _facade_attr("_run_cmd", _run_cmd)
    violations: list[SemanticViolation] = []
    checks_run: list[str] = []

    py_files = [f for f in cone_files if f.endswith(".py") and (repo_root / f).is_file()]
    if py_files:
        ruff_bin = shutil.which("ruff")
        ruff_cmd: list[str] | None = None
        if command_runner is not None:
            ruff_cmd = ["ruff", "check", "--select", "E,F", *py_files]
        elif ruff_bin:
            ruff_cmd = [ruff_bin, "check", "--select", "E,F", *py_files]
        else:
            try:
                import importlib.util

                if importlib.util.find_spec("ruff") is not None:
                    ruff_cmd = [sys.executable, "-m", "ruff", "check", "--select", "E,F", *py_files]
            except Exception:
                ruff_cmd = None
        if ruff_cmd is not None:
            checks_run.append("ruff")
            rc, out, err = run_cmd_fn(ruff_cmd, repo_root, timeout_s=timeout_s, command_runner=command_runner)
            if rc != 0:
                detail = (out or err or f"ruff exited {rc}").strip()
                violations.append(SemanticViolation(
                    stage="scoped_lint_type", severity="ERROR", file_path=py_files[0],
                    symbol=None, message=f"Scoped ruff check failed (rc={rc}): {detail[:500]}",
                ))

    ts_files = [f for f in cone_files if _detect_lang(f) == "typescript" and (repo_root / f).is_file()]
    if ts_files and (repo_root / "tsconfig.json").is_file():
        tsc_bin = shutil.which("tsc")
        if command_runner is not None or tsc_bin:
            checks_run.append("tsc")
            rc, out, err = run_cmd_fn([tsc_bin or "tsc", "--noEmit"], repo_root, timeout_s=timeout_s, command_runner=command_runner)
            if rc != 0:
                detail = (out or err or f"tsc exited {rc}").strip()
                violations.append(SemanticViolation(
                    stage="scoped_lint_type", severity="ERROR", file_path=ts_files[0],
                    symbol=None, message=f"Scoped tsc --noEmit failed (rc={rc}): {detail[:500]}",
                ))

    rs_files = [f for f in cone_files if f.endswith(".rs") and (repo_root / f).is_file()]
    if rs_files and (repo_root / "Cargo.toml").is_file():
        cargo_bin = shutil.which("cargo")
        if command_runner is not None or cargo_bin:
            checks_run.append("cargo")
            rc, out, err = run_cmd_fn([cargo_bin or "cargo", "check"], repo_root, timeout_s=timeout_s, command_runner=command_runner)
            if rc != 0:
                detail = (out or err or f"cargo check exited {rc}").strip()
                violations.append(SemanticViolation(
                    stage="scoped_lint_type", severity="ERROR", file_path=rs_files[0],
                    symbol=None, message=f"Scoped cargo check failed (rc={rc}): {detail[:500]}",
                ))

    go_files = [f for f in cone_files if f.endswith(".go") and (repo_root / f).is_file()]
    if go_files and (repo_root / "go.mod").is_file():
        go_bin = shutil.which("go")
        if command_runner is not None or go_bin:
            checks_run.append("go_vet")
            rc, out, err = run_cmd_fn([go_bin or "go", "vet", "./..."], repo_root, timeout_s=timeout_s, command_runner=command_runner)
            if rc != 0:
                detail = (out or err or f"go vet exited {rc}").strip()
                violations.append(SemanticViolation(
                    stage="scoped_lint_type", severity="ERROR", file_path=go_files[0],
                    symbol=None, message=f"Scoped go vet failed (rc={rc}): {detail[:500]}",
                ))

    return {"ok": len(violations) == 0, "checks_run": checks_run, "violations": len(violations)}, violations


def _select_cone_tests(
    repo_root: Path,
    changed_files: Sequence[str],
    cone_files: Sequence[str],
    *,
    include_always_on_invariants: bool = True,
    ci_verified_head_sha: str | None = None,
    head_sha: str | None = None,
) -> list[str]:
    from fractalpus.incremental_ci import ALWAYS_ON_INVARIANT_TESTS, select_affected_tests

    has_py_changes = any(
        _norm_rel(str(f)).endswith(".py") for f in changed_files
    )
    ci_verified_exact = bool(
        ci_verified_head_sha and head_sha and ci_verified_head_sha.strip() == head_sha.strip()
    )

    # Zero pytest overhead on non-Python PRs (e.g. pure .blood crates) unless a .py test is in cone.
    if not has_py_changes:
        return []

    selected: set[str] = set()
    try:
        receipt = select_affected_tests(
            repo_root,
            list(changed_files),
            use_cache=False,
        )
        for t in receipt.get("selected_tests") or []:
            norm = _norm_rel(str(t))
            if (repo_root / norm).is_file():
                selected.add(norm)
    except Exception:
        pass

    if include_always_on_invariants and not ci_verified_exact:
        for inv in ALWAYS_ON_INVARIANT_TESTS:
            norm = _norm_rel(inv)
            if (repo_root / norm).is_file():
                selected.add(norm)

    # Include any test files discovered directly in Cone_1(delta)
    for f in cone_files:
        base = posixpath.basename(f)
        if f.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py")):
            if (repo_root / f).is_file():
                selected.add(f)

    return sorted(selected)


def run_phase4_semantic_gate(
    repo_root: str | Path,
    changed_files: Sequence[str],
    *,
    base_snapshots: Mapping[str, str] | None = None,
    ours_snapshots: Mapping[str, str] | None = None,
    theirs_snapshots: Mapping[str, str] | None = None,
    run_lint_type: bool = True,
    run_cone_tests: bool = True,
    include_always_on_invariants: bool = True,
    ci_verified_head_sha: str | None = None,
    head_sha: str | None = None,
    auto_resolve_conflicts: bool = False,
    ast_merge_driver: str = "auto",
    stage_resolved: bool = False,
    command_runner: Callable[..., Any] | None = None,
    pytest_runner: Callable[..., Any] | None = None,
    timeout_s: float = 60.0,
    allow_gpu_in_eval_worktrees: bool | None = None,
) -> Phase4GateResult:
    """Execute the 3-stage fail-closed Phase-4 Semantic Verification Gate."""
    t0 = time.perf_counter()
    root = Path(repo_root)
    norm_changed = tuple(sorted({_norm_rel(f) for f in changed_files if _norm_rel(f)}))
    stages: dict[str, dict[str, Any]] = {}
    violations: list[SemanticViolation] = []
    cone_files: tuple[str, ...] = norm_changed
    selected_tests: tuple[str, ...] = ()

    build_repair_packet_fn = _facade_attr("_build_repair_packet", _build_repair_packet)

    try:
        if auto_resolve_conflicts:
            resolver = _facade_attr("resolve_merge_conflicts_with_phase4_gate", resolve_merge_conflicts_with_phase4_gate)
            res = resolver(
                root, driver=ast_merge_driver, stage_resolved=stage_resolved,
                run_lint_type=run_lint_type, run_cone_tests=run_cone_tests,
                include_always_on_invariants=include_always_on_invariants,
                command_runner=command_runner, pytest_runner=pytest_runner, timeout_s=timeout_s,
            )
            if not res.ok:
                if res.phase4_result is not None and not res.phase4_result.passed:
                    return res.phase4_result
                fail_verdict = res.verdict or "REJECT_ROUTE_TO_REPAIR"
                stages["stage0_conflict_resolution"] = {
                    "ok": False, "verdict": res.verdict, "driver_used": res.driver_used,
                    "conflict_files": list(res.conflict_files), "error": res.error,
                }
                fail_viol = SemanticViolation(
                    stage="conflict_resolution", severity="ERROR",
                    file_path=res.conflict_files[0] if res.conflict_files else (norm_changed[0] if norm_changed else "."),
                    symbol=None, message=res.error or f"Semantic conflict resolution failed ({res.verdict})",
                )
                return Phase4GateResult(
                    passed=False, verdict=fail_verdict, changed_files=norm_changed, cone_files=cone_files,
                    stages=stages, violations=(fail_viol,), selected_tests=selected_tests,
                    repair_packet=res.repair_packet or build_repair_packet_fn(
                        verdict=fail_verdict, changed_files=norm_changed, cone_files=cone_files,
                        stages=stages, violations=[fail_viol], selected_tests=selected_tests, error=res.error,
                    ),
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )
            stages["stage0_conflict_resolution"] = {
                "ok": True, "verdict": res.verdict, "driver_used": res.driver_used, "merged_files": list(res.merged_files),
            }
            norm_changed = tuple(sorted(set(norm_changed) | set(res.merged_files)))
            cone_files = norm_changed
            if (
                res.phase4_result is not None and res.phase4_result.passed
                and set(norm_changed) <= set(res.phase4_result.changed_files)
                and base_snapshots is None and ours_snapshots is None and theirs_snapshots is None
            ):
                return Phase4GateResult(
                    passed=True, verdict=res.phase4_result.verdict,
                    changed_files=res.phase4_result.changed_files, cone_files=res.phase4_result.cone_files,
                    stages={**stages, **res.phase4_result.stages}, violations=res.phase4_result.violations,
                    selected_tests=res.phase4_result.selected_tests, repair_packet=None,
                    duration_ms=(time.perf_counter() - t0) * 1000.0,
                )

        # Compute Cone_1(delta)
        cone_list, _forward = _facade_attr("discover_cone_1", discover_cone_1)(root, norm_changed)
        cone_files = tuple(cone_list)
        all_files = _walk_repo_source_files(root)
        all_file_set = set(all_files) | set(cone_files)
        py_index = _build_py_module_index(all_file_set)

        # Stage 1 + Stage 2 import checks per language
        py_cone = [f for f in cone_files if _detect_lang(f) == "python"]
        ts_cone = [f for f in cone_files if _detect_lang(f) == "typescript"]
        rs_cone = [f for f in cone_files if _detect_lang(f) == "rust"]
        go_cone = [f for f in cone_files if _detect_lang(f) == "go"]
        blood_cone = sorted({f for f in (*norm_changed, *cone_files) if f.endswith(".blood")})

        s1_viols: list[SemanticViolation] = []
        s2_import_viols: list[SemanticViolation] = []

        # Conflict marker check for any non-code changed files too
        check_markers_fn = _facade_attr("_check_conflict_markers", _check_conflict_markers)
        for f in cone_files:
            if _detect_lang(f) is None and not f.endswith(".blood") and (root / f).is_file():
                try:
                    src = (root / f).read_text(encoding="utf-8", errors="replace")
                    s1_viols.extend(check_markers_fn(f, src))
                except OSError:
                    pass

        if py_cone:
            v1, v2 = _facade_attr("_verify_python_cone", _verify_python_cone)(
                root, py_cone, all_file_set, py_index
            )
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if ts_cone:
            v1, v2 = _facade_attr("_verify_ts_cone", _verify_ts_cone)(root, ts_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if rs_cone:
            v1, v2 = _facade_attr("_verify_rust_cone", _verify_rust_cone)(root, rs_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        if go_cone:
            v1, v2 = _facade_attr("_verify_go_cone", _verify_go_cone)(root, go_cone, all_file_set)
            s1_viols.extend(v1)
            s2_import_viols.extend(v2)
        blood_info: dict[str, Any] | None = None
        if blood_cone:
            bv1, bv2, blood_info = _facade_attr("verify_blood_cone", verify_blood_cone)(
                root, blood_cone, command_runner=command_runner,
                run_tests=run_cone_tests, timeout_s=min(float(timeout_s), 8.0),
            )
            s1_viols.extend(bv1)
            s2_import_viols.extend(bv2)
            stages["stage_blood_verify"] = blood_info

        clobber_viols = _facade_attr("_check_semantic_clobber", _check_semantic_clobber)(
            root, norm_changed, base_snapshots, ours_snapshots, theirs_snapshots
        )
        s1_viols.extend(clobber_viols)
        removed_viols = _facade_attr("_check_removed_symbols", _check_removed_symbols)(
            root, norm_changed, cone_files, base_snapshots
        )
        s1_viols.extend(removed_viols)
        violations.extend(s1_viols)
        stages["stage1_ast_and_contracts"] = {"ok": not s1_viols, "checked_files": len(cone_files), "violations": len(s1_viols)}

        # Stage 2: Cross-file imports + scoped lint/type
        s2_viols: list[SemanticViolation] = list(s2_import_viols)
        lint_info: dict[str, Any] = {"ok": True, "checks_run": [], "violations": 0}
        if run_lint_type and not s1_viols:
            lint_info, lint_viols = _facade_attr("_run_scoped_lint_type", _run_scoped_lint_type)(
                root, cone_files, command_runner=command_runner, timeout_s=timeout_s
            )
            s2_viols.extend(lint_viols)

        violations.extend(s2_viols)
        stages["stage2_cone_imports_and_lint"] = {
            "ok": not s2_viols, "cone_size": len(cone_files),
            "checks_run": lint_info["checks_run"], "violations": len(s2_viols),
        }

        # Stage 3: incremental_ci cone tests + ALWAYS_ON_INVARIANT_TESTS (skipped if zero .py or CI-verified SHA)
        select_fn = _facade_attr("_select_cone_tests", _select_cone_tests)
        try:
            selected_list = select_fn(
                root, norm_changed, cone_files,
                include_always_on_invariants=include_always_on_invariants,
                ci_verified_head_sha=ci_verified_head_sha, head_sha=head_sha,
            )
        except TypeError:
            selected_list = select_fn(root, norm_changed, cone_files, include_always_on_invariants=include_always_on_invariants)
        selected_tests = tuple(selected_list)
        s3_viols: list[SemanticViolation] = []
        s3_ran = False
        if run_cone_tests and selected_list and not violations:
            s3_ran = True
            if pytest_runner is not None:
                res = pytest_runner(selected_list, root)
                if isinstance(res, bool):
                    rc, detail = (0, "") if res else (1, "pytest_runner returned False")
                elif hasattr(res, "returncode"):
                    rc = int(res.returncode)
                    detail = (
                        str(getattr(res, "stderr", "") or "")
                        or str(getattr(res, "stdout", "") or "")
                    ).strip()
                elif isinstance(res, tuple) and len(res) >= 1:
                    rc = int(res[0])
                    detail = str(res[2] if len(res) > 2 and res[2] else (res[1] if len(res) > 1 else "")).strip()
                else:
                    rc, detail = 1, f"Unsupported pytest_runner result: {type(res).__name__}"
            else:
                pytest_env: dict[str, str] | None = None
                if command_runner is None:
                    from fractalpus.autopilot.merge_train_v2 import build_eval_subprocess_env

                    pytest_env = build_eval_subprocess_env(
                        root,
                        os.environ,
                        allow_gpu=allow_gpu_in_eval_worktrees,
                    )
                    pp_entries: list[str] = [str(root)]
                    src_dir = root / "src"
                    if src_dir.is_dir() and not (src_dir / "__init__.py").is_file():
                        pp_entries.append(str(src_dir))
                    existing_pp = pytest_env.get("PYTHONPATH", "")
                    if existing_pp:
                        pp_entries.append(existing_pp)
                    pytest_env["PYTHONPATH"] = os.pathsep.join(pp_entries)
                rc, out, err = _facade_attr("_run_cmd", _run_cmd)(
                    [sys.executable, "-m", "pytest", "-q", *selected_list],
                    root,
                    timeout_s=timeout_s,
                    command_runner=command_runner,
                    env=pytest_env,
                )
                detail = (out or err or f"pytest exited {rc}").strip()
            if rc != 0:
                s3_viols.append(SemanticViolation(
                    stage="cone_tests", severity="ERROR", file_path=selected_list[0],
                    symbol=None, message=f"Cone pytest failed (rc={rc}): {detail[:500]}",
                ))

        violations.extend(s3_viols)
        stages["stage3_cone_tests"] = {
            "ok": not s3_viols, "ran": s3_ran,
            "selected_count": len(selected_tests), "violations": len(s3_viols),
        }
        passed = not violations
        verdict = "PASS" if passed else "REJECT_ROUTE_TO_REPAIR"
        repair_packet = None if passed else build_repair_packet_fn(
            verdict=verdict, changed_files=norm_changed, cone_files=cone_files,
            stages=stages, violations=violations, selected_tests=selected_tests,
        )
        return Phase4GateResult(
            passed=passed, verdict=verdict, changed_files=norm_changed, cone_files=cone_files,
            stages=stages, violations=tuple(violations), selected_tests=selected_tests,
            repair_packet=repair_packet, duration_ms=(time.perf_counter() - t0) * 1000.0,
        )
    except Exception as exc:
        err_viol = SemanticViolation(
            stage="gate_error", severity="ERROR", file_path=norm_changed[0] if norm_changed else ".",
            symbol=None, message=f"Phase-4 gate fail-closed exception: {type(exc).__name__}: {exc}",
        )
        violations.append(err_viol)
        stages["gate_error"] = {"ok": False, "error": str(exc)}
        repair_packet = build_repair_packet_fn(
            verdict="REJECT_ROUTE_TO_REPAIR", changed_files=norm_changed, cone_files=cone_files,
            stages=stages, violations=violations, selected_tests=selected_tests, error=str(exc),
        )
        return Phase4GateResult(
            passed=False, verdict="REJECT_ROUTE_TO_REPAIR", changed_files=norm_changed, cone_files=cone_files,
            stages=stages, violations=tuple(violations), selected_tests=selected_tests,
            repair_packet=repair_packet, duration_ms=(time.perf_counter() - t0) * 1000.0,
        )


def verify_ast_merge(
    repo_root: str | Path,
    changed_files: Sequence[str],
    **kwargs: Any,
) -> Phase4GateResult:
    """Cross-lane compatibility alias around ``run_phase4_semantic_gate``."""
    return _facade_attr("run_phase4_semantic_gate", run_phase4_semantic_gate)(
        repo_root, changed_files, **kwargs
    )


__all__ = [
    "_run_scoped_lint_type",
    "_select_cone_tests",
    "normalize_ast_merge_driver",
    "resolve_merge_conflicts_with_phase4_gate",
    "run_phase4_semantic_gate",
    "verify_ast_merge",
]
