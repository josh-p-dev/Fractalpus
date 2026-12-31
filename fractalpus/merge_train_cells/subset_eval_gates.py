"""Post-merge gate stages extracted from `_evaluate_subset`.

Pure Python 3.10+ stdlib only, zero external dependencies.
"""
from __future__ import annotations

import hashlib
import json
import math
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

_IMMUTABLE_GATE_CACHE: dict[tuple[str, str, str], dict[str, Any]] = {}


def clear_immutable_gate_cache() -> None:
    """Clear the module-level immutable-SHA gate input memoization cache."""
    _IMMUTABLE_GATE_CACHE.clear()


def _is_finite_number(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def _is_nonneg_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool) and val >= 0


def _validate_severity_counts(counts: Any) -> tuple[bool, dict[str, int]]:
    zero = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    if not isinstance(counts, dict):
        return False, zero
    normalized: dict[str, int] = {}
    for key in ("P0", "P1", "P2", "P3"):
        if key not in counts:
            normalized[key] = 0
            continue
        val = counts[key]
        if not _is_nonneg_int(val):
            return False, zero
        normalized[key] = val
    return True, normalized


def _invoke_astra_cmd(
    *,
    prefix: str,
    cmd: str,
    wt_path: Path,
    timeout: int,
    extra_env: dict[str, str],
    default_model: str,
    default_effort: str,
    run_cmd_with_pg_kill: Any,
) -> tuple[int, str, str, str, float, str | None, str, str, bool]:
    """Run an Astra command in a temp directory and read optional output/meta files."""
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp_dir:
        meta_path = Path(tmp_dir) / "astra_meta.json"
        out_path = Path(tmp_dir) / "astra_out.txt"
        rc, stdout_full, stderr_full = run_cmd_with_pg_kill(
            cmd, cwd=wt_path, timeout=timeout, extra_env=extra_env,
            shell=False, tail_output=False,
        )
        elapsed_s = round(time.monotonic() - t0, 3)
        output_text = ""
        if out_path.is_file():
            try:
                file_text = out_path.read_text(encoding="utf-8", errors="replace")
                if file_text.strip():
                    output_text = file_text
            except OSError:
                pass
        if not output_text:
            output_text = stdout_full or ""

        session_id: str | None = None
        model_used = default_model
        effort_used = default_effort
        meta_stubbed = False
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                if isinstance(meta, dict):
                    if isinstance(meta.get("session_id"), str):
                        session_id = meta["session_id"]
                    if isinstance(meta.get("model"), str):
                        model_used = meta["model"]
                    if isinstance(meta.get("effort"), str):
                        effort_used = meta["effort"]
                    if isinstance(meta.get("stubbed"), bool):
                        meta_stubbed = meta["stubbed"]
            except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                pass
    return rc, stdout_full, stderr_full, output_text, elapsed_s, session_id, model_used, effort_used, meta_stubbed


def _run_subset_immutable_and_ast_gates(
    *,
    result: Any,
    repo_root: Path,
    wt_path: Path,
    base_sha: str,
    branches: Sequence[str],
    labels: Sequence[str],
    enforce_immutable_rails: bool,
    base: str = "",
    jev_drift_policy: str = "advisory",
    dry_run: bool = False,
    gate_cache: dict[tuple[str, str, str], dict[str, Any]] | None = None,
) -> tuple[bool, list[str], int, list[str], str]:
    """Run risk scoring, fail-closed immutable rails check, and AST drift validator.

    Returns ``(ok, touched_files, risk_score, high_risk_files, diff_text)``.
    """
    from ._common import _check_pr_immutable_rails as _def_check_ir
    from ._common import _facade_attr
    from .ast_drift import validate_ast_drift as _def_ast_drift
    from .astra_and_jev import (
        evaluate_jev_semantic_drift_gate as _def_jev_drift,
    )
    from .git_exec import _get_changed_files_status as _def_changed_status
    from .git_exec import _run_git as _def_run_git
    from .risk_and_tests import _resolve_configured_high_risk_globs as _def_hr_globs
    from .risk_and_tests import assess_risk as _def_assess_risk

    run_git = _facade_attr("_run_git", _def_run_git)
    get_changed_files_status = _facade_attr("_get_changed_files_status", _def_changed_status)
    resolve_configured_high_risk_globs = _facade_attr("_resolve_configured_high_risk_globs", _def_hr_globs)
    assess_risk_fn = _facade_attr("assess_risk", _def_assess_risk)
    validate_ast_drift_fn = _facade_attr("validate_ast_drift", _def_ast_drift)
    eval_jev_drift_fn = _facade_attr("evaluate_jev_semantic_drift_gate", _def_jev_drift)
    check_ir_fn = _facade_attr("_check_pr_immutable_rails", _def_check_ir)

    cache_store = _IMMUTABLE_GATE_CACHE if gate_cache is None else gate_cache
    head_proc = run_git(["rev-parse", "--verify", "HEAD^{commit}"], cwd=wt_path, check=False)
    head_sha = (getattr(head_proc, "stdout", "") or "").strip() if getattr(head_proc, "returncode", 1) == 0 else ""
    cache_key: tuple[str, str, str] | None = (
        (str(repo_root), base_sha, head_sha) if (base_sha and head_sha) else None
    )
    cached_entry = cache_store.get(cache_key) if cache_key is not None else None

    if cached_entry is not None:
        changed = list(cached_entry["changed"])
        touched_files = list(cached_entry["touched_files"])
        risk_score = cached_entry["risk_score"]
        high_risk_files = list(cached_entry["high_risk_files"])
        diff_text = cached_entry["diff_text"]
        ast_findings = list(cached_entry["ast_findings"])
        result.risk_score = risk_score
        result.high_risk_files = high_risk_files
    else:
        # 2. Compute touched files & risk score using trusted operator repo_root policy.
        changed = get_changed_files_status(wt_path, base_sha)
        touched_files = [rel for _, rel in changed]
        configured_globs = resolve_configured_high_risk_globs(repo_root)
        risk_score, high_risk_files = assess_risk_fn(
            touched_files, high_risk_globs=configured_globs, repo_root=wt_path,
        )
        if not _is_finite_number(risk_score):
            result.failure_stage = "risk_score"
            result.error_summary = f"invalid risk_score (type={type(risk_score).__name__}, value={risk_score!r})"
            return False, touched_files, risk_score, high_risk_files, ""
        result.risk_score = risk_score
        result.high_risk_files = high_risk_files

        # 2b. Fail-closed immutable rails check on diff & (for autonomous RSI PRs) touched/deleted paths.
        diff_proc = run_git(["diff", "--no-color", base_sha, "HEAD"], cwd=wt_path, check=False)
        if diff_proc.returncode != 0:
            result.failure_stage = "git_diff"
            stderr_detail = (getattr(diff_proc, "stderr", "") or "").strip()
            result.error_summary = (
                f"git diff failed (rc={diff_proc.returncode})"
                + (f": {stderr_detail[:200]}" if stderr_detail else "")
            )
            return False, touched_files, risk_score, high_risk_files, ""
        diff_text = diff_proc.stdout
        ast_findings = validate_ast_drift_fn(wt_path, base_sha)
        if cache_key is not None and not ast_findings:
            cache_store[cache_key] = {
                "changed": list(changed),
                "touched_files": list(touched_files),
                "risk_score": risk_score,
                "high_risk_files": list(high_risk_files),
                "diff_text": diff_text,
                "ast_findings": [],
            }

    ir_ok, ir_violations = check_ir_fn(
        changed_files=changed, diff_text=diff_text, branches=branches,
        labels=labels, enforce_immutable_rails=enforce_immutable_rails, repo_root=wt_path,
    )
    if not ir_ok:
        result.failure_stage = "immutable_rail"
        result.immutable_rail_violations = ir_violations
        first = ir_violations[0] if ir_violations else {}
        result.error_summary = (
            f"immutable rail violation ({first.get('violation_code', 'NC-RAIL')}): "
            f"{first.get('target', '')} - {first.get('reason', 'blocked')}"
        )
        return False, touched_files, risk_score, high_risk_files, diff_text

    # 3. Semantic AST public-symbol & CLI-parser drift validator.
    result.ast_findings = ast_findings
    if ast_findings:
        result.failure_stage = "ast_drift"
        first = ast_findings[0]
        result.error_summary = (
            f"{len(ast_findings)} AST drift finding(s); first: "
            f"{first['file']}:{first['symbol']} ({first['kind']})"
        )
        return False, touched_files, risk_score, high_risk_files, diff_text

    # 3b. Hosted Jev 1.16.0 semantic drift gate.
    jev_drift_result = eval_jev_drift_fn(
        repo_root=repo_root,
        base=base or base_sha,
        branches=branches,
        touched_files=touched_files,
        ast_findings=ast_findings,
        diff_text=diff_text,
        policy=jev_drift_policy,
        dry_run=dry_run,
    )
    result.jev_drift_result = jev_drift_result
    if not isinstance(jev_drift_result, dict):
        if jev_drift_policy == "gate":
            result.failure_stage = "jev_semantic_drift"
            result.error_summary = (
                f"Jev semantic drift gate returned malformed result "
                f"(type={type(jev_drift_result).__name__})"
            )
            return False, touched_files, risk_score, high_risk_files, diff_text
    elif (
        jev_drift_policy == "gate"
        and "verdict" in jev_drift_result
        and not (isinstance(jev_drift_result["verdict"], str) and jev_drift_result["verdict"].strip())
    ):
        result.failure_stage = "jev_semantic_drift"
        result.error_summary = (
            f"Jev semantic drift gate returned malformed verdict "
            f"(type={type(jev_drift_result['verdict']).__name__})"
        )
        return False, touched_files, risk_score, high_risk_files, diff_text
    elif jev_drift_result.get("blocked"):
        result.failure_stage = "jev_semantic_drift"
        result.error_summary = (
            f"Jev semantic drift gate blocked merge "
            f"(verdict={jev_drift_result.get('verdict', 'fail')}, "
            f"reason={jev_drift_result.get('reason', 'blocked')})"
        )
        return False, touched_files, risk_score, high_risk_files, diff_text

    return True, touched_files, risk_score, high_risk_files, diff_text


def _run_subset_crosscheck_and_tests(
    *,
    result: Any,
    repo_root: Path,
    worktree_root: Path,
    wt_path: Path,
    base: str,
    branches: Sequence[str],
    test_cmd: str,
    auto_select_tests: bool,
    touched_files: Sequence[str],
    high_risk_files: Sequence[str],
    risk_score: int,
    diff_text: str,
    timeout: int,
    crosscheck: bool,
    crosscheck_policy: str,
    crosscheck_cmd: str | None,
) -> tuple[bool, dict[str, Any] | None, list[bool]]:
    """Run verification tests (F-16), optional Jev advisory, and behavioral crosscheck.

    Returns ``(ok, jev_advisory, jev_advisory_attempted)``.
    """
    from ._common import _facade_attr
    from .astra_and_jev import _maybe_run_jev_pr_gate_advisory as _def_jev_adv
    from .crosscheck import _run_behavioral_crosscheck as _def_run_cc
    from .crosscheck import evaluate_crosscheck_gate as _def_eval_cc
    from .git_exec import _run_shell_cmd as _def_run_shell
    from .risk_and_tests import _resolve_impacted_test_cmd as _def_impacted_cmd
    from .risk_and_tests import _resolve_repo_default_test_cmd_raw as _def_default_raw

    resolve_default_raw = _facade_attr("_resolve_repo_default_test_cmd_raw", _def_default_raw)
    resolve_impacted = _facade_attr("_resolve_impacted_test_cmd", _def_impacted_cmd)
    run_shell_cmd = _facade_attr("_run_shell_cmd", _def_run_shell)
    maybe_run_jev_advisory = _facade_attr("_maybe_run_jev_pr_gate_advisory", _def_jev_adv)
    run_behavioral_crosscheck = _facade_attr("_run_behavioral_crosscheck", _def_run_cc)
    evaluate_crosscheck_gate_fn = _facade_attr("evaluate_crosscheck_gate", _def_eval_cc)

    # 4. Execute verification command inside the ephemeral worktree (F-16: tests run before risk_gate/audits).
    effective_cmd = test_cmd
    if auto_select_tests:
        default_raw = resolve_default_raw(repo_root)
        effective_cmd = resolve_impacted(wt_path, repo_root, touched_files, default_raw)
    if effective_cmd:
        rc, out_t, err_t = run_shell_cmd(effective_cmd, cwd=wt_path, timeout=timeout, stream_output=True)
        result.test_returncode = rc
        result.test_stdout_tail = out_t
        result.test_stderr_tail = err_t
        if rc != 0:
            result.failure_stage = "test"
            result.error_summary = f"test command exited with code {rc}"
            return False, None, []

    # 5. Run optional Jev advisory ONCE after tests pass (F-16), reusing computed diff_text.
    jev_advisory_attempted: list[bool] = []
    jev_advisory = maybe_run_jev_advisory(
        repo_root=repo_root, base=base, branches=branches,
        high_risk_files=high_risk_files, risk_score=risk_score,
        touched_files=touched_files, diff_text=diff_text,
        _attempted=jev_advisory_attempted,
    )
    if jev_advisory is not None:
        result.risk_gate_result["jev_advisory"] = jev_advisory

    # 6. Optional behavioral crosscheck between merged branches.
    if crosscheck:
        cc_result = run_behavioral_crosscheck(
            base=base, branches=branches, test_cmd=test_cmd,
            crosscheck_cmd=crosscheck_cmd, crosscheck_policy=crosscheck_policy,
            repo_root=repo_root, worktree_root=worktree_root, timeout=timeout,
        )
        result.crosscheck_result = cc_result
        cc_passed, cc_reason = evaluate_crosscheck_gate_fn(cc_result, policy=crosscheck_policy)
        if not cc_passed:
            result.failure_stage = "behavioral_crosscheck"
            result.error_summary = cc_reason or "behavioral crosscheck failed"
            return False, jev_advisory, jev_advisory_attempted

    return True, jev_advisory, jev_advisory_attempted


def _run_subset_risk_and_astra_gates(
    *,
    result: Any,
    repo_root: Path,
    wt_path: Path,
    base: str,
    branches: Sequence[str],
    touched_files: Sequence[str],
    high_risk_files: Sequence[str],
    risk_score: int,
    diff_text: str,
    risk_gate: bool,
    risk_threshold: int,
    astra_cmd: str,
    effective_astra: dict[str, Any],
    branch_shas: dict[str, str] | None,
    astra_dedup_cache: dict[Any, dict[str, Any]] | None,
    jev_advisory: dict[str, Any] | None,
    jev_advisory_attempted: Sequence[bool],
    timeout: int,
) -> bool:
    """Run adversarial risk gate (step 7) and System-1 Jev -> System-2 Astra audit (step 8)."""
    from ._common import (
        _DEFAULT_ASTRA_EFFORT,
        _DEFAULT_ASTRA_MODEL,
        _facade_attr,
    )
    from ._common import _tail as _def_tail
    from .astra_and_jev import _default_astra_audit_result as _def_audit_res
    from .astra_and_jev import _parse_astra_output as _def_parse_astra
    from .astra_and_jev import _run_jev_pr_risk_prescreen as _def_jev_prescreen
    from .git_exec import _run_cmd_with_pg_kill as _def_pg_kill

    default_astra_model = _facade_attr("_DEFAULT_ASTRA_MODEL", _DEFAULT_ASTRA_MODEL)
    default_astra_effort = _facade_attr("_DEFAULT_ASTRA_EFFORT", _DEFAULT_ASTRA_EFFORT)
    tail_fn = _facade_attr("_tail", _def_tail)
    run_cmd_with_pg_kill = _facade_attr("_run_cmd_with_pg_kill", _def_pg_kill)
    parse_astra_output = _facade_attr("_parse_astra_output", _def_parse_astra)
    default_astra_audit_result = _facade_attr("_default_astra_audit_result", _def_audit_res)
    run_jev_pr_risk_prescreen = _facade_attr("_run_jev_pr_risk_prescreen", _def_jev_prescreen)

    base_extra_env = {
        "MERGE_TRAIN_HIGH_RISK_FILES": ",".join(high_risk_files),
        "MERGE_TRAIN_RISK_SCORE": str(risk_score),
        "MERGE_TRAIN_BASE": base,
    }

    if not _is_finite_number(risk_score) or not _is_finite_number(risk_threshold):
        result.failure_stage = "risk_gate"
        result.error_summary = (
            f"risk gate failed (invalid numeric inputs: "
            f"risk_score={risk_score!r}, risk_threshold={risk_threshold!r})"
        )
        return False

    # 7. Uncorrelated dual-family adversarial risk gate (strictly after test_cmd & crosscheck pass).
    rg_reusable: dict[str, Any] | None = None
    if risk_gate and risk_score >= risk_threshold:
        if not astra_cmd:
            result.risk_gate_result = {
                "triggered": False, "verdict": "skipped", "would_block": False,
                "reason": "external_llm_unavailable", "command": None,
                "returncode": None, "stdout_tail": "", "stderr_tail": "",
            }
            if jev_advisory is not None:
                result.risk_gate_result["jev_advisory"] = jev_advisory
        else:
            print(
                f"[merge_train] risk_gate triggered (score={risk_score}): "
                f"high_risk_files={high_risk_files}",
                file=sys.stderr, flush=True,
            )
            rc, stdout_full, stderr_full, rg_output_text, rg_elapsed_s, rg_session_id, rg_model_used, rg_effort_used, rg_meta_stubbed = (
                _invoke_astra_cmd(
                    prefix="astra_risk_gate_", cmd=astra_cmd, wt_path=wt_path,
                    timeout=timeout, extra_env=base_extra_env,
                    default_model=default_astra_model, default_effort=default_astra_effort,
                    run_cmd_with_pg_kill=run_cmd_with_pg_kill,
                )
            )
            rg_parsed = parse_astra_output(rg_output_text, rc)
            if not isinstance(rg_parsed, dict) or not isinstance(rg_parsed.get("ok"), bool):
                rg_parsed = {
                    "ok": False,
                    "reason": "malformed_parse_result",
                    "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
                }
            rg_counts_ok, rg_counts = _validate_severity_counts(rg_parsed.get("severity_counts"))
            if not rg_counts_ok and rg_parsed["ok"]:
                rg_parsed = {
                    **rg_parsed,
                    "ok": False,
                    "reason": "malformed_severity_counts",
                    "severity_counts": rg_counts,
                }
            if rg_session_id is None and isinstance(rg_parsed.get("session_id"), str):
                rg_session_id = rg_parsed["session_id"]
            rg_stubbed = bool(astra_cmd) or bool(rg_meta_stubbed) or bool(rg_parsed.get("stubbed"))
            result.risk_gate_result = {
                "triggered": True, "reason": "risk_threshold_exceeded", "command": astra_cmd,
                "returncode": rc, "stdout_tail": tail_fn(stdout_full),
                "stderr_tail": tail_fn(stderr_full), "severity_counts": rg_counts,
                "session_id": rg_session_id, "model": rg_model_used,
                "effort": rg_effort_used, "stubbed": rg_stubbed,
            }
            if jev_advisory is not None:
                result.risk_gate_result["jev_advisory"] = jev_advisory
            hr_joined = ", ".join(high_risk_files)
            if rc != 0:
                result.failure_stage = "risk_gate"
                result.error_summary = f"risk gate failed (rc={rc}) for high-risk files: {hr_joined}"
                return False
            if not rg_output_text.strip():
                result.failure_stage = "risk_gate"
                result.risk_gate_result["reason"] = "empty_output"
                result.error_summary = f"risk gate failed (empty stdout) for high-risk files: {hr_joined}"
                return False
            if not rg_parsed["ok"]:
                result.failure_stage = "risk_gate"
                result.risk_gate_result["reason"] = str(rg_parsed["reason"])
                result.error_summary = f"risk gate failed ({rg_parsed['reason']}) for high-risk files: {hr_joined}"
                return False
            if rg_counts["P0"] > 0 or rg_counts["P1"] > 0:
                reason_str = f"blocking_findings:P0={rg_counts['P0']},P1={rg_counts['P1']}"
                result.failure_stage = "risk_gate"
                result.risk_gate_result["reason"] = reason_str
                result.error_summary = f"risk gate failed ({reason_str}) for high-risk files: {hr_joined}"
                return False
            rg_reusable = {
                "rc": rc, "output_text": rg_output_text, "elapsed_s": rg_elapsed_s,
                "session_id": rg_session_id, "model_used": rg_model_used,
                "effort_used": rg_effort_used, "stubbed": rg_stubbed, "parsed": rg_parsed,
            }

    # 8. System-1 Jev pr_risk -> System-2 Astra audit (F-16: runs AFTER test_cmd & crosscheck pass).
    if not effective_astra.get("enabled"):
        return True

    eff_policy = str(effective_astra.get("policy", "warn"))
    auto_on_gear = effective_astra.get("auto_on_gear")
    sha_map = branch_shas or {}
    subset_keys = [(br, sha_map.get(br, "")) for br in branches]
    subset_cache_key = tuple(sorted(subset_keys))
    dedup_key = ",".join(f"{br}@{sha[:12] if sha else 'unknown'}" for br, sha in subset_keys)

    if astra_dedup_cache is not None and subset_cache_key and subset_cache_key in astra_dedup_cache:
        cached = dict(astra_dedup_cache[subset_cache_key])
        cached_jev = cached.pop("_jev_pr_risk_result", None)
        if cached_jev is not None:
            result.jev_pr_risk_result = cached_jev
        elif jev_advisory is not None:
            result.jev_pr_risk_result = jev_advisory
        cached.update({"passes_used": 0, "reason": "dedup_hit", "dedup_key": dedup_key, "policy": eff_policy})
        result.astra_audit_result = cached
        if eff_policy == "gate" and cached.get("verdict") in ("blocked", "error"):
            result.failure_stage = "astra_audit"
            result.error_summary = f"astra audit {cached.get('verdict')} (dedup_hit)"
            return False
        return True

    result.jev_pr_risk_result = run_jev_pr_risk_prescreen(
        repo_root=repo_root, touched_files=touched_files, diff_text=diff_text,
        issue_contract=f"merge_train base={base} branches={','.join(branches)} risk_score={risk_score}",
        existing_advisory=jev_advisory, skip_live_if_attempted=bool(jev_advisory_attempted),
    )

    if not astra_cmd and rg_reusable is None:
        audit_rec = default_astra_audit_result(
            enabled=True, auto_on_gear=auto_on_gear, policy=eff_policy,
            passes_used=0, pass_cap=1, dedup_key=dedup_key,
            verdict="skipped", would_block=False, reason="external_llm_unavailable",
        )
        result.astra_audit_result = audit_rec
        if astra_dedup_cache is not None and subset_cache_key:
            cached_store = dict(audit_rec)
            if result.jev_pr_risk_result is not None:
                cached_store["_jev_pr_risk_result"] = result.jev_pr_risk_result
            astra_dedup_cache[subset_cache_key] = cached_store
        return True

    if rg_reusable is not None:
        raw_rc = rg_reusable["rc"]
        raw_elapsed = rg_reusable["elapsed_s"]
        rc = raw_rc if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) else 1
        output_text = str(rg_reusable["output_text"])
        elapsed_s = float(raw_elapsed) if _is_finite_number(raw_elapsed) else 0.0
        session_id = rg_reusable["session_id"]
        model_used = str(rg_reusable["model_used"])
        effort_used = str(rg_reusable["effort_used"])
        stubbed = bool(rg_reusable["stubbed"])
        parsed = rg_reusable["parsed"]
    else:
        extra_env = dict(base_extra_env)
        if isinstance(result.jev_pr_risk_result, dict):
            jev_ctx_status = str(
                result.jev_pr_risk_result.get("jev_status")
                or result.jev_pr_risk_result.get("status")
                or result.jev_pr_risk_result.get("verdict")
                or "present"
            )
            if jev_ctx_status:
                extra_env["MERGE_TRAIN_JEV_PR_RISK_STATUS"] = jev_ctx_status
            try:
                jev_ctx_json = json.dumps(result.jev_pr_risk_result, sort_keys=True)[:2000]
            except (TypeError, ValueError):
                jev_ctx_json = ""
            if jev_ctx_json:
                extra_env["MERGE_TRAIN_JEV_PR_RISK_JSON"] = jev_ctx_json
        rc, _out, _err, output_text, elapsed_s, session_id, model_used, effort_used, meta_stubbed = (
            _invoke_astra_cmd(
                prefix="astra_audit_", cmd=astra_cmd, wt_path=wt_path,
                timeout=timeout, extra_env=extra_env,
                default_model=default_astra_model, default_effort=default_astra_effort,
                run_cmd_with_pg_kill=run_cmd_with_pg_kill,
            )
        )
        parsed = parse_astra_output(output_text, rc)
        if isinstance(parsed, dict):
            if session_id is None and isinstance(parsed.get("session_id"), str):
                session_id = parsed["session_id"]
            stubbed = bool(astra_cmd) or bool(meta_stubbed) or bool(parsed.get("stubbed"))
        else:
            stubbed = bool(astra_cmd) or bool(meta_stubbed)

    if not isinstance(parsed, dict) or not isinstance(parsed.get("ok"), bool):
        parsed = {
            "ok": False,
            "reason": "malformed_parse_result",
            "severity_counts": {"P0": 0, "P1": 0, "P2": 0, "P3": 0},
        }
    output_sha256 = (
        hashlib.sha256(output_text.encode("utf-8", errors="replace")).hexdigest()
        if output_text else None
    )
    counts_ok, counts = _validate_severity_counts(parsed.get("severity_counts"))
    if not counts_ok and parsed["ok"]:
        parsed = {
            **parsed,
            "ok": False,
            "reason": "malformed_severity_counts",
            "severity_counts": counts,
        }
    has_blocking = counts["P0"] > 0 or counts["P1"] > 0
    if not parsed["ok"]:
        raw_reason = str(parsed["reason"])
        verdict = "error" if eff_policy == "gate" else "warn"
        would_block = True
    elif has_blocking:
        raw_reason = f"blocking_findings:P0={counts['P0']},P1={counts['P1']}"
        verdict = "blocked" if eff_policy == "gate" else "warn"
        would_block = True
    else:
        raw_reason = "clean"
        verdict = "pass"
        would_block = False

    audit_rec = default_astra_audit_result(
        enabled=True, auto_on_gear=auto_on_gear, policy=eff_policy,
        model=model_used, effort=effort_used, passes_used=1, pass_cap=1,
        dedup_key=dedup_key, exit_code=rc, elapsed_s=elapsed_s,
        severity_counts=counts, verdict=verdict, would_block=would_block,
        reason=raw_reason, output_sha256=output_sha256, session_id=session_id,
        stubbed=stubbed,
    )
    result.astra_audit_result = audit_rec
    if astra_dedup_cache is not None and subset_cache_key:
        cached_store = dict(audit_rec)
        if result.jev_pr_risk_result is not None:
            cached_store["_jev_pr_risk_result"] = result.jev_pr_risk_result
        astra_dedup_cache[subset_cache_key] = cached_store

    if eff_policy == "gate" and verdict in ("blocked", "error"):
        result.failure_stage = "astra_audit"
        result.error_summary = f"astra audit {verdict} ({raw_reason})"
        return False

    return True
