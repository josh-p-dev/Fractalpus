"""3-Gear CI failure triage orchestrator and public classification facades."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .constants import (
    _FAILING_CHECK_STATES,
    _FAMILY_TO_LEGACY_CLASS,
    _TEST_ANCHOR_RE,
    FAILURE_CLASSES,
    FAILURE_FAMILY_CATALOG,
    SCHEMA_VERSION,
)
from .graveyard_store import _coerce_pr_number, _copy_cure_template
from .s0_parser import (
    _extract_file_globs,
    _extract_s0_facts,
    _normalize_symptom_text,
    compute_fingerprint,
)
from .s1_jev import _default_s1_jev_client
from .s2_explorer import _default_s2_openrouter_client


def _build_verification_command(failure_class: str, anchors: list[str]) -> str:
    if failure_class == "lint_hygiene":
        for anchor in anchors:
            file_path = anchor.rsplit(":", 1)[0]
            if file_path.endswith(".py"):
                return f"ruff check {file_path}"
        return "ruff check ."

    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if _TEST_ANCHOR_RE.search(file_path):
            return f"pytest {file_path}"

    return "pytest"


def _build_sniper_brief(
    failure_class: str,
    reason: str,
    anchors: list[str],
    verification_command: str,
) -> dict[str, Any]:
    title = f"CI triage: {failure_class}"
    slot = f"sniper_{failure_class}"
    brief_file = f".ops/shifts/{slot}/brief.md"
    sniper_files: list[str] = []
    for anchor in anchors:
        file_path = anchor.rsplit(":", 1)[0]
        if file_path and file_path not in sniper_files:
            sniper_files.append(file_path)
        if len(sniper_files) >= 3:
            break
    if not sniper_files:
        sniper_files = ["<target-file>"]
    sniper_file_flags = " ".join(f'--sniper-file "{p}"' for p in sniper_files)
    launch_command = (
        f'fractalpus bus launch-sniper --slot "{slot}" --title "{title}" '
        f'--brief-file "{brief_file}" {sniper_file_flags}'
    )
    instructions = (
        f"{reason} Focus on the extracted anchors, apply the smallest root-cause fix, "
        f"and run `{verification_command}` before pushing."
    )
    return {
        "title": title,
        "slot": slot,
        "brief_file": brief_file,
        "sniper_files": sniper_files,
        "failure_class": failure_class,
        "anchors": anchors,
        "verification_command": verification_command,
        "launch_command": launch_command,
        "instructions": instructions,
    }


def _run_3gear_triage(
    raw_text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Execute the 3-Gear CI failure triage DAG (S0 -> S1 -> S2 -> S0 report)."""
    effective_mode = "offline" if offline else str(mode or "auto").strip().lower()
    if effective_mode not in ("auto", "live", "offline"):
        raise ValueError(f"Unsupported mode {mode!r}; expected 'auto', 'live', or 'offline'.")

    s0_facts = _extract_s0_facts(
        raw_text,
        check_name=check_name,
        graveyard_graph_loader=graveyard_graph_loader,
    )
    resolved_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    s1_verdict: dict[str, Any] = {
        "family_id": "unknown",
        "failure_class": "unknown",
        "confidence": 0.0,
        "reason": "Offline S0-only mode: semantic classification skipped (no regex fallback).",
        "jev_call_id": None,
        "jev_model": None,
    }
    s2_synthesis: dict[str, Any] = {
        "root_cause_summary": "",
        "fix_prescription": "",
        "target_files": [],
        "verification_command": "",
        "confidence": 0.0,
        "openrouter_model": None,
        "s2_cache_hit": False,
        "s2_context_chars": 0,
        "s2_context_files": [],
        "s2_tool_calls": [],
        "s2_exploration_turns": 0,
    }

    s1_ok = False
    s2_ok = False
    errors: list[str] = []

    if effective_mode != "offline" or s1_classifier is not None:
        fn_s1 = s1_classifier or _default_s1_jev_client
        try:
            raw_s1 = fn_s1(s0_facts)
            if isinstance(raw_s1, Mapping):
                fam = str(raw_s1.get("family_id") or "unknown").strip()
                if fam not in FAILURE_FAMILY_CATALOG:
                    fam = "unknown"
                fcls = str(raw_s1.get("failure_class") or "").strip()
                if fcls not in FAILURE_CLASSES:
                    fcls = _FAMILY_TO_LEGACY_CLASS.get(fam, "unknown")
                s1_verdict = {
                    "family_id": fam,
                    "failure_class": fcls,
                    "confidence": float(raw_s1.get("confidence", 0.80) or 0.80),
                    "reason": str(
                        raw_s1.get("reason")
                        or f"Classified as family `{fam}` / class `{fcls}` by S1."
                    ),
                    "jev_call_id": raw_s1.get("jev_call_id"),
                    "jev_model": raw_s1.get("jev_model"),
                }
                s1_ok = True
        except Exception as exc:
            if effective_mode == "live" and s1_classifier is None:
                raise
            errors.append(f"s1:{exc}")

    if effective_mode != "offline" or s2_synthesizer is not None:
        fn_s2 = s2_synthesizer or _default_s2_openrouter_client
        try:
            try:
                raw_s2 = fn_s2(
                    s0_facts,
                    s1_verdict,
                    repo_root=resolved_root,
                    max_exploration_turns=max_exploration_turns,
                )
            except TypeError:
                raw_s2 = fn_s2(s0_facts, s1_verdict)
            if isinstance(raw_s2, Mapping):
                s2_synthesis = {
                    "root_cause_summary": str(raw_s2.get("root_cause_summary") or ""),
                    "fix_prescription": str(raw_s2.get("fix_prescription") or ""),
                    "target_files": list(raw_s2.get("target_files") or []),
                    "verification_command": str(raw_s2.get("verification_command") or ""),
                    "confidence": float(raw_s2.get("confidence", 0.0) or 0.0),
                    "openrouter_model": raw_s2.get("openrouter_model"),
                    "s2_cache_hit": bool(raw_s2.get("s2_cache_hit", False)),
                    "s2_context_chars": int(raw_s2.get("s2_context_chars", 0) or 0),
                    "s2_context_files": list(raw_s2.get("s2_context_files") or []),
                    "s2_tool_calls": list(raw_s2.get("s2_tool_calls") or []),
                    "s2_exploration_turns": int(raw_s2.get("s2_exploration_turns", 0) or 0),
                }
                s2_ok = True
        except Exception as exc:
            if effective_mode == "live" and s2_synthesizer is None:
                raise
            errors.append(f"s2:{exc}")

    if s1_ok and s2_ok:
        engine = "3gear_s0_s1_s2"
    elif s1_ok:
        engine = "2gear_s0_s1"
    elif s2_ok:
        engine = "2gear_s0_s2"
    elif effective_mode == "offline":
        engine = "s0_offline"
    else:
        engine = "s0_offline_no_keys"

    return {
        "engine": engine,
        "mode": effective_mode,
        "s0_facts": s0_facts,
        "s1_verdict": s1_verdict,
        "s2_synthesis": s2_synthesis,
        "errors": errors,
    }


def classify_failure(
    text: str,
    *,
    mode: str = "auto",
    offline: bool = False,
    check_name: str = "",
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure log or JSON report into a structured triage dict."""
    run = _run_3gear_triage(
        str(text or ""),
        check_name=check_name,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=graveyard_graph_loader,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    failure_class = str(s1["failure_class"])
    anchors = list(s0["anchors"])
    reason = str(s2["root_cause_summary"] or s1["reason"])
    verification_command = (
        str(s2["verification_command"]).strip()
        or _build_verification_command(failure_class, anchors)
    )
    sniper_brief = _build_sniper_brief(
        failure_class=failure_class,
        reason=reason,
        anchors=anchors,
        verification_command=verification_command,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "smartscript_id": "ci_failure_triage",
        "failure_class": failure_class,
        "family_id": str(s1["family_id"]),
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "matched_rule": f"{run['engine']}:{s1['family_id']}",
        "evidence_snippet": str(s0["evidence_snippet"]),
        "anchors": anchors,
        "nodeids": list(s0["nodeids"]),
        "error_lines": list(s0["error_lines"]),
        "fingerprint": str(s0["fingerprint"]),
        "verification_command": verification_command,
        "fix_prescription": str(s2["fix_prescription"]),
        "sniper_brief": sniper_brief,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }


def classify_failure_family(
    text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure into a canonical friction family with cure template."""
    run = _run_3gear_triage(
        str(text or ""),
        check_name=str(check_name or "").strip(),
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=graveyard_graph_loader,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    family_id = str(s1["family_id"])
    anchors = list(s0["anchors"])
    nodeids = list(s0["nodeids"])
    symptom = (
        str(s0["evidence_snippet"]).strip()
        or (nodeids[0] if nodeids else "")
        or str(check_name or "").strip()
        or family_id
    )
    fingerprint = compute_fingerprint(
        symptom,
        file_globs=_extract_file_globs(anchors, nodeids),
        tools=["ci_check"],
        symbols=[family_id, *nodeids[:5]],
        source="friction_family",
        graveyard_graph_loader=graveyard_graph_loader,
    )
    cure_template = _copy_cure_template(family_id)
    if s2.get("fix_prescription"):
        cure_template["recommended_permanent_fix"] = str(s2["fix_prescription"])
    if s2.get("target_files"):
        cure_template["target_files"] = list(s2["target_files"])

    return {
        "engine": run["engine"],
        "family_id": family_id,
        "confidence": float(s1["confidence"]),
        "check_name": str(check_name or "").strip(),
        "reason": str(s2["root_cause_summary"] or s1["reason"]),
        "anchors": anchors,
        "nodeids": nodeids,
        "fingerprint": fingerprint,
        "cure_template": cure_template,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }


def _extract_failing_checks(pr_data: dict[str, Any]) -> list[dict[str, str]]:
    raw_rollup = pr_data.get("statusCheckRollup")
    if isinstance(raw_rollup, dict):
        raw_checks = raw_rollup.get("nodes") or []
    elif isinstance(raw_rollup, list):
        raw_checks = raw_rollup
    else:
        raw_checks = []

    failing: list[dict[str, str]] = []
    for entry in raw_checks:
        if not isinstance(entry, dict):
            continue
        conclusion_val = str(entry.get("conclusion") or "").strip().upper()
        state_val = str(entry.get("state") or "").strip().upper()
        status_val = str(entry.get("status") or "").strip().upper()
        if not (
            conclusion_val in _FAILING_CHECK_STATES
            or state_val in _FAILING_CHECK_STATES
            or status_val in _FAILING_CHECK_STATES
        ):
            continue
        name = str(entry.get("name") or entry.get("context") or entry.get("workflowName") or "").strip()
        outcome = conclusion_val or state_val or status_val
        url = str(entry.get("detailsUrl") or entry.get("targetUrl") or "").strip()
        title = str(entry.get("title") or "").strip()
        summary = str(entry.get("summary") or "").strip()
        text_field = str(entry.get("text") or "").strip()
        failing.append(
            {
                "name": name,
                "conclusion": outcome,
                "url": url,
                "title": title,
                "summary": summary,
                "text": text_field,
            }
        )
    return failing


def triage_pr_failure(
    pr_data: dict[str, Any],
    *,
    failed_log_text: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
    graveyard_graph_loader: Callable[[], Any | None] | None = None,
) -> dict[str, Any]:
    """Triage a failing PR payload and optional check log into a friction-family report."""
    pr_obj = pr_data if isinstance(pr_data, dict) else {}
    failing_checks = _extract_failing_checks(pr_obj)
    primary_check = failing_checks[0]["name"] if failing_checks else ""

    raw_pr_num = pr_obj.get("number")
    if raw_pr_num is None:
        raw_pr_num = pr_obj.get("pr_number")
    pr_number = _coerce_pr_number(raw_pr_num)

    head_sha = str(pr_obj.get("headRefOid") or pr_obj.get("head_sha") or "").strip()
    if not head_sha:
        commits = pr_obj.get("commits")
        if isinstance(commits, list) and commits:
            last_commit = commits[-1]
            if isinstance(last_commit, dict):
                head_sha = str(last_commit.get("oid") or last_commit.get("sha") or "").strip()

    branch = str(pr_obj.get("headRefName") or pr_obj.get("branch") or "").strip()

    combined_parts: list[str] = []
    if str(failed_log_text or "").strip():
        combined_parts.append(str(failed_log_text).strip())
    for chk in failing_checks:
        for field in ("title", "summary", "text", "name"):
            val = chk.get(field, "").strip()
            if val:
                combined_parts.append(val)
    combined_text = "\n".join(combined_parts)

    run = _run_3gear_triage(
        combined_text,
        check_name=primary_check,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=graveyard_graph_loader,
    )
    s0 = run["s0_facts"]
    s1 = run["s1_verdict"]
    s2 = run["s2_synthesis"]

    family_id = str(s1["family_id"])
    failure_class = str(s1["failure_class"])
    anchors = list(s0["anchors"])
    failed_nodeids = list(s0["nodeids"])

    raw_symptom = (
        str(s0["evidence_snippet"]).strip()
        or (failed_nodeids[0] if failed_nodeids else "")
        or primary_check
        or family_id
    )
    symptom = _normalize_symptom_text(raw_symptom, max_len=300)
    fingerprint = compute_fingerprint(
        symptom,
        file_globs=_extract_file_globs(anchors, failed_nodeids),
        tools=["ci_check"],
        symbols=[family_id, *failed_nodeids[:5]],
        source="friction_family",
        graveyard_graph_loader=graveyard_graph_loader,
    )

    cure_template = _copy_cure_template(family_id)
    if s2.get("fix_prescription"):
        cure_template["recommended_permanent_fix"] = str(s2["fix_prescription"])
    if s2.get("target_files"):
        cure_template["target_files"] = list(s2["target_files"])

    verify_cmd = str(s2.get("verification_command") or "").strip() or _build_verification_command(
        failure_class, anchors
    )
    perm_fix = str(cure_template.get("recommended_permanent_fix") or "").strip()
    remediation = f"{perm_fix} Verify with `{verify_cmd}`." if perm_fix else f"Verify with `{verify_cmd}`."

    reason = str(s2["root_cause_summary"] or s1["reason"])
    family_classification = {
        "engine": run["engine"],
        "family_id": family_id,
        "confidence": float(s1["confidence"]),
        "check_name": primary_check,
        "reason": reason,
        "anchors": anchors,
        "nodeids": failed_nodeids,
        "fingerprint": fingerprint,
        "cure_template": cure_template,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
    }
    legacy_classification = {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "failure_class": failure_class,
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "matched_rule": f"{run['engine']}:{family_id}",
        "evidence_snippet": str(s0["evidence_snippet"]),
        "anchors": anchors,
        "verification_command": verify_cmd,
        "sniper_brief": _build_sniper_brief(
            failure_class=failure_class,
            reason=reason,
            anchors=anchors,
            verification_command=verify_cmd,
        ),
    }

    return {
        "schema_version": SCHEMA_VERSION,
        "engine": run["engine"],
        "pr_number": pr_number,
        "head_sha": head_sha,
        "branch": branch,
        "family_id": family_id,
        "failure_class": failure_class,
        "confidence": float(s1["confidence"]),
        "reason": reason,
        "primary_check": primary_check,
        "failing_checks": failing_checks,
        "anchors": anchors,
        "failed_nodeids": failed_nodeids,
        "fingerprint": fingerprint,
        "root_cause_signature": f"{family_id}:{fingerprint}",
        "symptom": symptom,
        "remediation": remediation,
        "cure_template": cure_template,
        "family_classification": family_classification,
        "legacy_classification": legacy_classification,
        "jev_call_id": s1.get("jev_call_id"),
        "jev_model": s1.get("jev_model"),
        "openrouter_model": s2.get("openrouter_model"),
        "s2_cache_hit": bool(s2.get("s2_cache_hit", False)),
        "s2_exploration_turns": int(s2.get("s2_exploration_turns", 0) or 0),
        "s2_tool_calls": list(s2.get("s2_tool_calls") or []),
        "s2_context_chars": int(s2.get("s2_context_chars", 0) or 0),
        "s2_context_files": list(s2.get("s2_context_files") or []),
        "errors": list(run["errors"]),
    }
