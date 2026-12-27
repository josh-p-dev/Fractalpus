"""Astra audit command/parser and Jev PR risk pre-screen helpers for merge train."""
from __future__ import annotations

import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Sequence

from ._common import (
    _DEFAULT_ASTRA_EFFORT,
    _DEFAULT_ASTRA_MODEL,
    _facade_attr,
    _load_sibling_module as _default_load_sibling_module,
    _resolve_scripts_dir,
)
from .git_exec import _cmd_from_argv as _default_cmd_from_argv


def _get_resolve_jev_hook_flags() -> Any:
    from .policy_config import _resolve_jev_hook_flags as _default_fn

    return _facade_attr("_resolve_jev_hook_flags", _default_fn)


def _inner_astra_timeout(outer_timeout: int) -> int:
    if outer_timeout > 10:
        return outer_timeout - 5
    if outer_timeout > 1:
        return outer_timeout - 1
    return 1


def _build_default_astra_cmd(
    *,
    wt_path: Path,
    repo_root: Path,
    high_risk_files: Sequence[str],
    base: str,
    effort: str | None = None,
    meta_path: Path | None = None,
    out_path: Path | None = None,
    timeout: int = 300,
    prompt_override: str | None = None,
) -> str:
    if effort is None:
        effort = _facade_attr("_DEFAULT_ASTRA_EFFORT", _DEFAULT_ASTRA_EFFORT)
    # P0 F-01: ALWAYS invoke the trusted host script, never the untrusted wt_path copy.
    script = _resolve_scripts_dir() / "invoke_astra_portable.py"
    files_str = ", ".join(high_risk_files) if high_risk_files else "(all changed files)"
    prompt = prompt_override or (
        f"Audit high-risk merge train changes against {base} in files: {files_str}. "
        "Report any P0/P1 security, safety-rail, or orchestration regressions."
    )
    argv: list[str] = [
        sys.executable, "-B", str(script),
        "--mode", "audit",
        "--cwd", str(wt_path),
        "--policy-root", str(repo_root),
        "--effort", effort,
    ]
    if meta_path is not None:
        argv.extend(["--meta-json", str(meta_path)])
    if out_path is not None:
        argv.extend(["-o", str(out_path)])
    argv.extend([
        "--timeout", str(timeout),
        "--prompt", prompt,
    ])
    cmd_from_argv = _facade_attr("_cmd_from_argv", _default_cmd_from_argv)
    return cmd_from_argv(argv)


def _default_astra_audit_result(
    *,
    enabled: bool = False,
    auto_on_gear: str | None = None,
    policy: str = "off",
    model: str | None = None,
    effort: str | None = None,
    passes_used: int = 0,
    pass_cap: int = 1,
    dedup_key: str | None = None,
    exit_code: int | None = None,
    elapsed_s: float = 0.0,
    severity_counts: dict[str, int] | None = None,
    verdict: str = "skipped",
    would_block: bool = False,
    reason: str = "disabled",
    output_sha256: str | None = None,
    session_id: str | None = None,
    stubbed: bool = False,
) -> dict[str, Any]:
    if model is None:
        model = _facade_attr("_DEFAULT_ASTRA_MODEL", _DEFAULT_ASTRA_MODEL)
    if effort is None:
        effort = _facade_attr("_DEFAULT_ASTRA_EFFORT", _DEFAULT_ASTRA_EFFORT)
    counts = dict(severity_counts) if severity_counts is not None else {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    return {
        "enabled": enabled,
        "auto_on_gear": auto_on_gear,
        "policy": policy,
        "model": model,
        "effort": effort,
        "passes_used": passes_used,
        "pass_cap": pass_cap,
        "dedup_key": dedup_key,
        "exit_code": exit_code,
        "elapsed_s": elapsed_s,
        "severity_counts": counts,
        "verdict": verdict,
        "would_block": would_block,
        "reason": reason,
        "output_sha256": output_sha256,
        "session_id": session_id,
        "stubbed": stubbed,
    }


def _maybe_run_jev_pr_gate_advisory(
    *,
    repo_root: Path,
    base: str,
    branches: Sequence[str],
    high_risk_files: Sequence[str],
    risk_score: int,
    touched_files: Sequence[str] | None = None,
    diff_text: str = "",
    issue_contract: str = "",
    _attempted: list[bool] | None = None,
) -> dict[str, Any] | None:
    """Strictly fail-open (except TypeError), config-gated advisory Jev PR gate hook (W105-J)."""
    try:
        resolve_flags = _get_resolve_jev_hook_flags()
        flags = resolve_flags(repo_root, ("pr_risk", "merge_train_pr_gate"))
        if not (flags.get("pr_risk", False) or flags.get("merge_train_pr_gate", False)):
            return None

        load_sibling = _facade_attr("_load_sibling_module", _default_load_sibling_module)
        scripts_dir = _resolve_scripts_dir()
        jev_adapter = load_sibling("jev_adapter", base_dir=scripts_dir)

        if not hasattr(jev_adapter, "compute_judgment_cache_key"):
            return None
        if not jev_adapter.is_configured():
            return None

        jev_gates = load_sibling("jev_gates", base_dir=scripts_dir)

        files_arg = list(touched_files) if touched_files else list(high_risk_files)
        bounded_diff = (diff_text or "")[:8000]
        contract = issue_contract or (
            f"merge_train base={base} branches={','.join(branches)} risk_score={risk_score}"
        )
        if _attempted is not None:
            _attempted.append(True)
        return jev_gates.evaluate_pr_gate(
            files=files_arg,
            diff_text=bounded_diff,
            issue_contract=contract,
            live=True,
        )
    except TypeError:
        raise
    except Exception:
        return None


def _run_jev_pr_risk_prescreen(
    *,
    repo_root: Path,
    touched_files: Sequence[str],
    diff_text: str = "",
    issue_contract: str = "",
    existing_advisory: dict[str, Any] | None = None,
    skip_live_if_attempted: bool = False,
) -> dict[str, Any] | None:
    """System-1 Jev pr_risk pre-screen before System-2 Astra (fail-open to Astra)."""
    resolve_flags = _get_resolve_jev_hook_flags()
    flags = resolve_flags(repo_root, ("pr_risk", "merge_train_pr_gate"))
    if not (flags.get("pr_risk", False) or flags.get("merge_train_pr_gate", False)):
        return None
    if existing_advisory is not None:
        return existing_advisory
    if skip_live_if_attempted:
        return None
    try:
        load_sibling = _facade_attr("_load_sibling_module", _default_load_sibling_module)
        scripts_dir = _resolve_scripts_dir()
        jev_adapter = load_sibling("jev_adapter", base_dir=scripts_dir)
        if hasattr(jev_adapter, "is_configured") and not jev_adapter.is_configured():
            return {"status": "unavailable", "enabled": True, "reason": "unconfigured"}
        jev_gates = load_sibling("jev_gates", base_dir=scripts_dir)
        bounded_diff = (diff_text or "")[:8000]
        res = jev_gates.evaluate_pr_gate(
            files=list(touched_files),
            diff_text=bounded_diff,
            issue_contract=issue_contract,
            live=True,
        )
        return res if isinstance(res, dict) else {"status": "ok", "raw_result": res}
    except Exception as exc:
        return {"status": "unavailable", "enabled": True, "reason": str(exc) or type(exc).__name__}


_SEV_KV_RE = re.compile(r"\b(P[0-3])\s*[:=]\s*(\d+)\b", re.IGNORECASE)
_SEV_TAG_RE = re.compile(r"(?:\[(P[0-3])\]|\*\*(P[0-3])\*\*|Severity:\s*(P[0-3])\b)", re.IGNORECASE)
_FAIL_VERDICTS = frozenset({"fail", "failed", "blocked", "block", "error", "reject", "rejected"})
_CLEAN_VERDICTS = frozenset({"pass", "passed", "ok", "clean", "approve", "approved", "warn", "warning"})
_FAIL_STATUSES = frozenset({"fail", "failed", "error", "timeout", "blocked"})
_FAIL_TEXT_RE = re.compile(
    r"\b(?:verdict\s*[:=]\s*(?:fail|failed|blocked|block|error|reject|rejected)|status\s*[:=]\s*(?:fail|failed|error|timeout|blocked))\b",
    re.IGNORECASE,
)
_CLEAN_TEXT_RE = re.compile(
    r"\b(?:verdict\s*[:=]\s*pass|no\s+(?:P0/?P1\s+)?findings?|no\s+issues?\s+found|clean)\b",
    re.IGNORECASE,
)


def _parse_astra_output(raw_text: str, rc: int) -> dict[str, Any]:
    """Fail-closed parser for System-2 Astra audit output (F-09)."""
    zero_counts = {"P0": 0, "P1": 0, "P2": 0, "P3": 0}
    if rc == 124:
        return {"ok": False, "reason": "timeout", "severity_counts": zero_counts}
    if rc != 0:
        return {"ok": False, "reason": f"exit_{rc}", "severity_counts": zero_counts}

    stripped = (raw_text or "").strip()
    if not stripped:
        return {"ok": False, "reason": "empty_output", "severity_counts": zero_counts}

    counts = dict(zero_counts)
    session_id: str | None = None
    stubbed = False

    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except json.JSONDecodeError:
            return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}
        if isinstance(data, dict):
            if isinstance(data.get("session_id"), str):
                session_id = data["session_id"]
            if isinstance(data.get("stubbed"), bool):
                stubbed = data["stubbed"]

            if "ok" in data:
                if not isinstance(data["ok"], bool):
                    return {"ok": False, "reason": "invalid_ok_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if data["ok"] is False:
                    return {"ok": False, "reason": "explicit_ok:false", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}

            if "passed" in data:
                if not isinstance(data["passed"], bool):
                    return {"ok": False, "reason": "invalid_passed_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if data["passed"] is False:
                    return {"ok": False, "reason": "explicit_passed:false", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}

            has_verdict = False
            if "verdict" in data and data["verdict"] is not None:
                if not isinstance(data["verdict"], str):
                    return {"ok": False, "reason": "invalid_verdict_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                v_norm = data["verdict"].strip().lower()
                if v_norm in _FAIL_VERDICTS:
                    return {"ok": False, "reason": f"explicit_verdict:{v_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                if v_norm not in _CLEAN_VERDICTS:
                    return {"ok": False, "reason": f"unrecognized_verdict:{v_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_verdict = True

            has_status = False
            if "status" in data and data["status"] is not None:
                if not isinstance(data["status"], str):
                    return {"ok": False, "reason": "invalid_status_field", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                s_norm = data["status"].strip().lower()
                if s_norm in _FAIL_STATUSES:
                    return {"ok": False, "reason": f"explicit_status:{s_norm}", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_status = True

            has_raw_counts = "severity_counts" in data or "counts" in data
            if has_raw_counts:
                raw_counts = data["severity_counts"] if "severity_counts" in data else data["counts"]
                if not isinstance(raw_counts, dict):
                    return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                seen_count_keys: set[str] = set()
                for k, val in raw_counts.items():
                    ku = str(k).upper()
                    if ku in counts:
                        if not (isinstance(val, int) and not isinstance(val, bool) and val >= 0):
                            return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                        if ku in seen_count_keys and counts[ku] != val:
                            return {"ok": False, "reason": "invalid_severity_counts", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                        counts[ku] = val
                        seen_count_keys.add(ku)

            has_findings = False
            finding_counts = dict(zero_counts)
            if "findings" in data and data["findings"] is not None:
                if not isinstance(data["findings"], list):
                    return {"ok": False, "reason": "invalid_findings", "severity_counts": zero_counts, "session_id": session_id, "stubbed": stubbed}
                has_findings = True
                for item in data["findings"]:
                    if isinstance(item, dict):
                        sev = str(item.get("severity", "")).upper()
                        if sev in finding_counts:
                            finding_counts[sev] += 1

            if has_raw_counts and has_findings:
                for key in ("P0", "P1", "P2", "P3"):
                    if finding_counts[key] > counts[key]:
                        return {
                            "ok": False,
                            "reason": "contradictory_receipt",
                            "severity_counts": finding_counts,
                            "session_id": session_id,
                            "stubbed": stubbed,
                        }

            if has_raw_counts:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            if has_findings:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": finding_counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            if has_verdict or has_status:
                return {
                    "ok": True,
                    "reason": "parsed_json",
                    "severity_counts": counts,
                    "session_id": session_id,
                    "stubbed": stubbed,
                }
            return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    sev = str(item.get("severity", "")).upper()
                    if sev in counts:
                        counts[sev] += 1
            return {
                "ok": True,
                "reason": "parsed_json",
                "severity_counts": counts,
                "session_id": session_id,
                "stubbed": stubbed,
            }
        return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}

    if _FAIL_TEXT_RE.search(stripped):
        return {"ok": False, "reason": "explicit_text_failure", "severity_counts": zero_counts, "session_id": None, "stubbed": False}

    kv_matches = _SEV_KV_RE.findall(stripped)
    if kv_matches:
        for sev, num in kv_matches:
            counts[sev.upper()] = int(num)
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    tag_matches = _SEV_TAG_RE.findall(stripped)
    if tag_matches:
        for grp in tag_matches:
            sev = next((g for g in grp if g), "")
            if sev and sev.upper() in counts:
                counts[sev.upper()] += 1
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    if _CLEAN_TEXT_RE.search(stripped):
        return {"ok": True, "reason": "parsed_text", "severity_counts": counts, "session_id": None, "stubbed": False}

    return {"ok": False, "reason": "unparseable_output", "severity_counts": zero_counts}


_JEV_DRIFT_BLOCK_WORDS = frozenset(
    {"fail", "failed", "block", "blocked", "reject", "rejected", "error", "timeout"}
)
_JEV_DRIFT_POLICIES = frozenset({"off", "advisory", "gate"})


def _is_finite_score(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def evaluate_jev_semantic_drift_gate(
    *,
    repo_root: Path,
    base: str,
    branches: Sequence[str],
    touched_files: Sequence[str],
    ast_findings: Sequence[dict[str, Any]],
    diff_text: str = "",
    policy: str = "advisory",
    dry_run: bool = False,
) -> dict[str, Any]:
    """Hosted Jev 1.16.0 semantic drift gate (never claims local-only/zero-cost execution)."""
    norm_policy = str(policy or "advisory").strip().lower()
    if norm_policy not in _JEV_DRIFT_POLICIES:
        norm_policy = "gate"
    if dry_run:
        return {"enabled": False, "policy": norm_policy, "verdict": "skipped", "blocked": False, "reason": "dry_run"}
    if norm_policy == "off":
        return {"enabled": False, "policy": "off", "verdict": "skipped", "blocked": False, "reason": "disabled"}
    if norm_policy == "advisory":
        try:
            raw_flags = _get_resolve_jev_hook_flags()(repo_root, ("pr_risk", "merge_train_pr_gate", "semantic_drift"))
            flags = raw_flags if isinstance(raw_flags, dict) else {}
        except Exception:
            flags = {}
        if not any(flags.get(k, False) for k in ("pr_risk", "merge_train_pr_gate", "semantic_drift")):
            return {"enabled": False, "policy": "advisory", "verdict": "skipped", "blocked": False, "reason": "operator_disabled"}

    load_sibling = _facade_attr("_load_sibling_module", _default_load_sibling_module)
    scripts_dir = _resolve_scripts_dir()
    try:
        jev_adapter = load_sibling("jev_adapter", base_dir=scripts_dir)
        configured = bool(callable(getattr(jev_adapter, "is_configured", None)) and jev_adapter.is_configured())
    except Exception:
        configured = False
    if not configured:
        reason = "jev_unconfigured_fail_closed" if norm_policy == "gate" else "jev_unconfigured"
        return {"enabled": True, "policy": norm_policy, "verdict": "unconfigured", "blocked": norm_policy == "gate", "reason": reason}

    try:
        jev_gates = load_sibling("jev_gates", base_dir=scripts_dir)
        contract = f"merge_train_semantic_drift base={base} branches={','.join(str(b) for b in branches)} ast_findings={len(ast_findings)}"
        if ast_findings and isinstance(ast_findings[0], dict):
            contract += f" first_finding={ast_findings[0].get('file', '')}:{ast_findings[0].get('symbol', '')}"
        raw = jev_gates.evaluate_pr_gate(files=list(touched_files), diff_text=(diff_text or "")[:8000], issue_contract=contract, live=True)
    except Exception as exc:
        return {
            "enabled": True, "policy": norm_policy,
            "verdict": "fail" if norm_policy == "gate" else "error",
            "blocked": norm_policy == "gate", "reason": f"jev_error:{type(exc).__name__}",
            "hosted": True, "jev_invoked": False,
        }

    raw_dict = raw if isinstance(raw, dict) else {}
    jev_status = str(raw_dict.get("jev_status") or "").strip().lower()
    raw_verdict = str(raw_dict.get("verdict") or raw_dict.get("decision") or raw_dict.get("status") or "").strip().lower()
    is_error_status = (jev_status != "ok") if jev_status else (raw_verdict not in _CLEAN_VERDICTS)
    verdicts = raw_dict.get("verdicts") if isinstance(raw_dict.get("verdicts"), dict) else {}
    secret_score, contract_score = verdicts.get("has_secret_or_leak"), verdicts.get("matches_issue_contract")
    drift_reason = (
        "jev_secret_or_leak" if raw_dict.get("has_secret_or_leak") is True or (_is_finite_score(secret_score) and secret_score >= 0.70)
        else (f"jev_contract_drift:{contract_score:.2f}" if _is_finite_score(contract_score) and contract_score < 0.35 else "")
    )
    explicit_block = bool(drift_reason) or raw_dict.get("blocked") is True or raw_dict.get("would_block") is True or raw_verdict in _JEV_DRIFT_BLOCK_WORDS
    explicit_decision = str(raw_dict.get("verdict") or raw_dict.get("decision") or "").strip().lower()
    jev_invoked_ok = raw_dict.get("jev_invoked") is True
    has_valid_evidence = jev_invoked_ok and (
        (bool(verdicts) and any(_is_finite_score(v) for v in verdicts.values()))
        or explicit_decision in _CLEAN_VERDICTS
        or explicit_decision in _JEV_DRIFT_BLOCK_WORDS
    )
    if explicit_block:
        verdict = "fail" if norm_policy == "gate" else (raw_verdict or "warn")
        blocked = norm_policy == "gate"
        reason = str(drift_reason or raw_dict.get("reason") or raw_dict.get("fallback_reason") or f"jev_drift:{verdict}")
    elif is_error_status:
        verdict = "fail" if norm_policy == "gate" else (raw_verdict or jev_status or "warn")
        blocked = norm_policy == "gate"
        reason = str(raw_dict.get("reason") or raw_dict.get("fallback_reason") or f"jev_status:{jev_status or 'missing'}")
    elif not has_valid_evidence:
        verdict = "fail" if norm_policy == "gate" else "inconclusive"
        blocked, reason = norm_policy == "gate", "malformed_jev_evidence"
    else:
        verdict, blocked, reason = raw_verdict or "pass", False, str(raw_dict.get("reason") or "clean")

    return {
        "enabled": True, "policy": norm_policy, "verdict": verdict, "blocked": blocked,
        "reason": reason, "hosted": True, "jev_invoked": jev_invoked_ok,
        "jev_status": raw_dict.get("jev_status"), "requested_model": raw_dict.get("requested_model"),
        "answered_model": raw_dict.get("answered_model"), "raw": raw_dict,
    }
