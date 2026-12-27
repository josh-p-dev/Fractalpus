from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.auditor_cells._constants import (
    ALL_DETECTORS,
    CHECK_KIND,
    DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP,
    EVALUATION_SOURCE,
    SCHEMA_VERSION,
    _facade_attr,
)
from fractalpus.auditor_cells.cellular_taste import (
    _skipped_cellular_taste,
    audit_cellular_taste_diff,
)
from fractalpus.auditor_cells.config_and_io import (
    _collect_python_target_files,
    is_topology_unlimited,
)
from fractalpus.auditor_cells.consequential_gate import (
    evaluate_consequential_gate,
)
from fractalpus.auditor_cells.hard_cap_scan import (
    _collect_python_ast_evidence,
    _evidence_to_finding,
    detect_invented_parallel_caps,
)
from fractalpus.auditor_cells.helplessness import (
    scan_artifacts_for_helplessness,
)
from fractalpus.auditor_cells.intent_expansion import (
    _dedupe_findings,
    audit_pcp_contracts,
)
from fractalpus.auditor_cells.tdd_theater import (
    _collect_python_tdd_theater_evidence,
    _tdd_theater_evidence_to_finding,
)


def audit_repo(
    repo_root: Path | str = ".",
    *,
    pcp_only: bool = False,
    target_paths: Sequence[Path | str] | None = None,
    strict: bool = False,
    scan_python: bool = True,
    diff_base: str | None = None,
) -> dict[str, Any]:
    """Run anti-sandbagging, learned-helplessness, and PCP contract audits on a repo."""
    root = Path(repo_root).resolve()
    unlimited = _facade_attr("is_topology_unlimited", is_topology_unlimited)(root)
    collected: list[dict[str, Any]] = []
    ast_hard_cap_evidence: list[dict[str, Any]] = []
    ast_llm_cap_evidence: list[dict[str, Any]] = []
    ast_tdd_theater_evidence: list[dict[str, Any]] = []
    skipped_checks: list[str] = []

    pcp_contracts: dict[str, Any] | None = None
    pcp_ok = True

    if pcp_only:
        pcp_contracts = _facade_attr("audit_pcp_contracts", audit_pcp_contracts)(root)
        pcp_ok = bool(pcp_contracts["passed"])
        collected.extend(pcp_contracts["findings"])
    else:
        if target_paths is None:
            pcp_contracts = _facade_attr("audit_pcp_contracts", audit_pcp_contracts)(root)
            pcp_ok = bool(pcp_contracts["passed"])
            collected.extend(pcp_contracts["findings"])
        cap_findings = _facade_attr(
            "detect_invented_parallel_caps", detect_invented_parallel_caps
        )(root, target_paths=target_paths)
        collected.extend(f.to_dict() for f in cap_findings)
        help_findings = _facade_attr(
            "scan_artifacts_for_helplessness", scan_artifacts_for_helplessness
        )(root, target_paths=target_paths)
        collected.extend(f.to_dict() for f in help_findings)
        explicit_python_targets = bool(target_paths) and bool(
            _facade_attr("_collect_python_target_files", _collect_python_target_files)(
                root, target_paths
            )
        )
        if scan_python or explicit_python_targets:
            raw_ast_evidence = _facade_attr(
                "_collect_python_ast_evidence", _collect_python_ast_evidence
            )(root, target_paths=target_paths)
            ast_llm_cap_evidence = [
                ev
                for ev in raw_ast_evidence
                if ev.get("detector") == DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP
            ]
            if target_paths is None and diff_base is None:
                ast_hard_cap_evidence = [
                    ev
                    for ev in raw_ast_evidence
                    if ev.get("detector") != DETECTOR_INVENTED_LLM_TOKEN_OR_HISTORY_CAP
                ]
            else:
                ast_hard_cap_evidence = raw_ast_evidence
            if unlimited:
                ev_to_finding = _facade_attr("_evidence_to_finding", _evidence_to_finding)
                collected.extend(ev_to_finding(ev).to_dict() for ev in ast_hard_cap_evidence)
            if explicit_python_targets:
                ast_tdd_theater_evidence = _facade_attr(
                    "_collect_python_tdd_theater_evidence",
                    _collect_python_tdd_theater_evidence,
                )(root, target_paths=target_paths)
                tdd_ev_to_finding = _facade_attr(
                    "_tdd_theater_evidence_to_finding",
                    _tdd_theater_evidence_to_finding,
                )
                collected.extend(
                    tdd_ev_to_finding(ev).to_dict() for ev in ast_tdd_theater_evidence
                )
            else:
                skipped_checks.append("ast_tdd_theater_evidence")
        else:
            skipped_checks.extend(["ast_hard_cap_evidence", "ast_tdd_theater_evidence"])

    findings = _facade_attr("_dedupe_findings", _dedupe_findings)(collected)
    by_severity: dict[str, int] = {"P0": 0, "P1": 0, "P2": 0}
    by_detector: dict[str, int] = {det: 0 for det in ALL_DETECTORS}
    for item in findings:
        sev = str(item.get("severity", "P2"))
        by_severity[sev] = by_severity.get(sev, 0) + 1
        det = str(item.get("detector", ""))
        by_detector[det] = by_detector.get(det, 0) + 1

    has_blocking = (
        bool(findings)
        if strict
        else any(item.get("severity") in ("P0", "P1") for item in findings)
    )
    passed = pcp_ok and (not has_blocking)

    if diff_base is None:
        cellular_taste = _facade_attr(
            "_skipped_cellular_taste", _skipped_cellular_taste
        )(None)
    else:
        cellular_taste = _facade_attr(
            "audit_cellular_taste_diff", audit_cellular_taste_diff
        )(root, diff_base=diff_base, target_paths=target_paths)

    cells_invoked: list[str] = ["config_and_io", "intent_expansion", "repo_audit"]
    if not pcp_only:
        cells_invoked.extend(["hard_cap_scan", "helplessness"])
        if scan_python or (bool(target_paths) and bool(ast_hard_cap_evidence)):
            cells_invoked.append("hard_cap_ast")
        if ast_tdd_theater_evidence:
            cells_invoked.append("tdd_theater")
    if diff_base is not None:
        cells_invoked.append("cellular_taste")

    ct_findings = (
        cellular_taste.get("findings", [])
        if isinstance(cellular_taste, dict)
        else ()
    )
    consequential_gate = evaluate_consequential_gate(
        findings=findings,
        ast_hard_cap_evidence=ast_hard_cap_evidence,
        ast_tdd_theater_evidence=ast_tdd_theater_evidence,
        cellular_taste_findings=ct_findings,
        diff_base=diff_base or "origin/main",
        live_jev=False,
        cells_invoked=cells_invoked,
    )

    return {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(root),
        "passed": passed,
        "strict": strict,
        "pcp_only": pcp_only,
        "topology_unlimited": unlimited,
        "evaluation_source": EVALUATION_SOURCE,
        "check_kind": CHECK_KIND,
        "pcp_contracts": pcp_contracts,
        "cellular_taste": cellular_taste,
        "consequential_gate": consequential_gate,
        "skipped_checks": skipped_checks,
        "ast_hard_cap_evidence": ast_hard_cap_evidence,
        "ast_llm_cap_evidence": ast_llm_cap_evidence,
        "ast_tdd_theater_evidence": ast_tdd_theater_evidence,
        "findings": findings,
        "summary": {
            "total_findings": len(findings),
            "by_severity": by_severity,
            "by_detector": by_detector,
        },
    }
