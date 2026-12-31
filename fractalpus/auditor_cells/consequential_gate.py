"""13-Cell Consequential Gate (THE_LEGIBLE_NET) for ``fractalpus.auditor_cells``.

Combines deterministic AST/contract/slop/theater cells with hosted Jev 1.16
tri-state evaluation into a unified ``act`` | ``escalate`` | ``hold`` verdict.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
import subprocess
from typing import Any, Literal

from fractalpus.auditor_cells import discover_cell_names
from fractalpus.auditor_cells.anti_fossilization_jev import (
    ANTI_FOSSILIZATION_AXES,
    JEV_DEFAULT_MODEL,
    classify_jev_tri_state,
    judge_anti_fossilization_diff,
)
from fractalpus.auditor_cells.cellular_taste import audit_cellular_taste_diff
from fractalpus.auditor_cells.config_and_io import (
    _collect_python_target_files,
    is_topology_unlimited,
)
from fractalpus.auditor_cells.hard_cap_ast import extract_hard_cap_ast_evidence
from fractalpus.auditor_cells.hard_cap_scan import (
    detect_invented_parallel_caps,
    scan_python_for_hard_cap_slop,
)
from fractalpus.auditor_cells.helplessness import scan_artifacts_for_helplessness
from fractalpus.auditor_cells.intent_expansion import (
    _dedupe_findings,
    audit_pcp_contracts,
)
from fractalpus.auditor_cells.tdd_slop_extractor import extract_tdd_slop_guard_evidence
from fractalpus.auditor_cells.tdd_slop_guard import scan_tdd_slop_guard
from fractalpus.auditor_cells.tdd_slop_helpers import _slop_fingerprint
from fractalpus.auditor_cells.tdd_theater import (
    extract_tdd_theater_ast_evidence,
    scan_python_for_tdd_theater,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

GateDecision = Literal["act", "escalate", "hold"]
LEGIBLE_NET_OUTCOMES: tuple[str, ...] = ("act", "escalate", "hold")
ALL_13_AUDITOR_CELLS: tuple[str, ...] = tuple(discover_cell_names())


def evaluate_consequential_gate(
    *,
    findings: Sequence[Mapping[str, Any]] = (),
    ast_hard_cap_evidence: Sequence[Mapping[str, Any]] = (),
    ast_tdd_theater_evidence: Sequence[Mapping[str, Any]] = (),
    tdd_slop_findings: Sequence[Mapping[str, Any]] = (),
    cellular_taste_findings: Sequence[Mapping[str, Any]] = (),
    anti_theater_findings: Sequence[Mapping[str, Any]] = (),
    diff_text: str = "",
    diff_base: str = "origin/main",
    live_jev: bool = False,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
    escalate_threshold: float = 0.40,
    hold_threshold: float = 0.70,
    cells_invoked: Sequence[str] = (),
) -> dict[str, Any]:
    """Evaluate collected auditor-cell evidence into a ``THE_LEGIBLE_NET`` tri-state verdict."""
    jev_res = judge_anti_fossilization_diff(
        diff_text,
        diff_base=diff_base,
        model=JEV_DEFAULT_MODEL,
        live_jev=live_jev,
        jev_transport=jev_transport,
    )
    jev_decision = classify_jev_tri_state(
        jev_res,
        escalate_threshold=escalate_threshold,
        hold_threshold=hold_threshold,
    )

    blocking_p0_p1 = sum(
        1 for item in findings if str(item.get("severity", "")).upper() in ("P0", "P1")
    )
    advisory_p2 = sum(
        1 for item in findings if str(item.get("severity", "")).upper() == "P2"
    )
    anti_spoon_count = len(ast_hard_cap_evidence)
    tdd_slop_count = len(tdd_slop_findings)
    anti_theater_count = len(anti_theater_findings)
    cellular_taste_count = len(cellular_taste_findings)
    tdd_theater_count = len(ast_tdd_theater_evidence)

    reasons: list[str] = []
    if blocking_p0_p1 > 0:
        reasons.append(f"blocking_p0_p1={blocking_p0_p1}")
    if anti_spoon_count > 0:
        reasons.append(f"anti_spoon_ast={anti_spoon_count}")
    if tdd_slop_count > 0:
        reasons.append(f"tdd_slop={tdd_slop_count}")
    if anti_theater_count > 0:
        reasons.append(f"anti_theater={anti_theater_count}")
    if jev_decision == "hold":
        flagged_axes = jev_res.get("flagged_axes") or list(ANTI_FOSSILIZATION_AXES)
        reasons.append(f"jev_hold={','.join(str(a) for a in flagged_axes)}")

    if (
        blocking_p0_p1 > 0
        or anti_spoon_count > 0
        or tdd_slop_count > 0
        or anti_theater_count > 0
        or jev_decision == "hold"
    ):
        decision: GateDecision = "hold"
    elif (
        advisory_p2 > 0
        or tdd_theater_count > 0
        or cellular_taste_count > 0
        or jev_decision == "escalate"
    ):
        decision = "escalate"
        if advisory_p2 > 0:
            reasons.append(f"advisory_p2={advisory_p2}")
        if tdd_theater_count > 0:
            reasons.append(f"ast_tdd_theater={tdd_theater_count}")
        if cellular_taste_count > 0:
            reasons.append(f"cellular_taste={cellular_taste_count}")
        if jev_decision == "escalate":
            reasons.append(f"jev_escalate={jev_res.get('jev_status', 'escalate')}")
    else:
        decision = "act"
        reasons.append("all_checks_clean")

    invoked = sorted(set(cells_invoked) | {"anti_fossilization_jev", "consequential_gate"})
    return {
        "schema_version": "1.0",
        "framework": "THE_LEGIBLE_NET",
        "decision": decision,
        "reasons": reasons,
        "counts": {
            "blocking_p0_p1": blocking_p0_p1,
            "advisory_p2": advisory_p2,
            "anti_spoon_ast": anti_spoon_count,
            "tdd_slop": tdd_slop_count,
            "anti_theater": anti_theater_count,
            "cellular_taste": cellular_taste_count,
        },
        "jev": jev_res,
        "cells_invoked": invoked,
        "evaluation_source": str(
            jev_res.get("evaluation_source", "deterministic_offline_fallback")
        ),
    }


def _read_git_diff(repo_root: Path, diff_base: str) -> str | None:
    try:
        proc = subprocess.run(
            ["git", "diff", "--unified=0", f"{diff_base}...HEAD"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            return proc.stdout
    except (OSError, subprocess.SubprocessError):
        pass
    return None


def run_auditor_cells_gate(
    repo_root: Path | str = ".",
    *,
    diff_base: str | None = None,
    target_paths: Sequence[Path | str] | None = None,
    strict: bool = False,
    live_jev: bool = False,
    jev_transport: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Run all 13 auditor cells and return a unified ``THE_LEGIBLE_NET`` gate verdict."""
    from fractalpus.auditor_cells.cli import _build_parser

    root = Path(repo_root).resolve()
    cells_invoked: list[str] = [
        "anti_fossilization_jev",
        "cli",
        "config_and_io",
        "consequential_gate",
        "hard_cap_ast",
        "hard_cap_scan",
        "helplessness",
        "intent_expansion",
        "tdd_slop_extractor",
        "tdd_slop_guard",
        "tdd_slop_helpers",
        "tdd_theater",
    ]

    # Verify CLI option surface metadata is intact.
    parser = _build_parser()
    cli_option_count = len(parser._actions)

    unlimited = is_topology_unlimited(root)
    collected: list[dict[str, Any]] = []

    if target_paths is None:
        pcp_report = audit_pcp_contracts(root)
        collected.extend(pcp_report.get("findings", []))

    cap_findings = detect_invented_parallel_caps(root, target_paths=target_paths)
    collected.extend(f.to_dict() for f in cap_findings)

    help_findings = scan_artifacts_for_helplessness(root, target_paths=target_paths)
    collected.extend(f.to_dict() for f in help_findings)

    py_files = _collect_python_target_files(root, target_paths)
    ast_hard_cap_evidence: list[dict[str, Any]] = []
    ast_tdd_theater_evidence: list[dict[str, Any]] = []
    tdd_slop_evidence: list[dict[str, Any]] = []

    for py_path in py_files:
        try:
            source = py_path.read_text(encoding="utf-8-sig")
        except OSError:
            continue
        rel = str(py_path.relative_to(root)).replace("\\", "/")
        hc_ev = extract_hard_cap_ast_evidence(source, path=rel)
        ast_hard_cap_evidence.extend(hc_ev)
        if unlimited:
            collected.extend(
                f.to_dict()
                for f in scan_python_for_hard_cap_slop(root, target_paths=[py_path])
            )
        tdd_ev = extract_tdd_theater_ast_evidence(source, path=rel)
        ast_tdd_theater_evidence.extend(tdd_ev)
        if target_paths is not None:
            collected.extend(
                f.to_dict()
                for f in scan_python_for_tdd_theater(root, target_paths=[py_path])
            )
        if py_path.name.startswith("test_") or py_path.name.endswith("_test.py"):
            try:
                slop_ev = extract_tdd_slop_guard_evidence(source, path=rel)
            except SyntaxError:
                slop_ev = []
            tdd_slop_evidence.extend(slop_ev)

    tdd_slop_report = scan_tdd_slop_guard(
        root,
        target_paths=target_paths,
        diff_base=diff_base,
        strict=strict,
    )
    tdd_slop_findings: list[dict[str, Any]] = list(tdd_slop_report.get("findings", []))
    if diff_base is None and not tdd_slop_findings and tdd_slop_evidence:
        tdd_slop_findings = tdd_slop_evidence

    cellular_taste_findings: list[dict[str, Any]] = []
    diff_text = ""
    if diff_base is not None:
        cells_invoked.append("cellular_taste")
        ct_report = audit_cellular_taste_diff(
            root,
            diff_base=diff_base,
            target_paths=target_paths,
            strict=strict,
        )
        cellular_taste_findings = list(ct_report.get("findings", []))
        raw_diff = _read_git_diff(root, diff_base)
        if raw_diff is None or tdd_slop_report.get("error") or ct_report.get("error"):
            err_msg = (
                tdd_slop_report.get("error")
                or ct_report.get("error")
                or f"Unable to resolve git diff base '{diff_base}'"
            )
            collected.append(
                {
                    "detector": "CONSEQUENTIAL_GATE",
                    "severity": "P1" if strict else "P2",
                    "path": str(root),
                    "line": 0,
                    "evidence": str(diff_base),
                    "message": f"Diff-scoped evaluation failed: {err_msg}",
                }
            )
        else:
            diff_text = raw_diff

    deduped = _dedupe_findings(collected)
    gate_result = evaluate_consequential_gate(
        findings=deduped,
        ast_hard_cap_evidence=ast_hard_cap_evidence,
        ast_tdd_theater_evidence=ast_tdd_theater_evidence,
        tdd_slop_findings=tdd_slop_findings,
        cellular_taste_findings=cellular_taste_findings,
        diff_text=diff_text,
        diff_base=diff_base or "origin/main",
        live_jev=live_jev,
        jev_transport=jev_transport,
        cells_invoked=cells_invoked,
    )
    gate_result["gate_fingerprint"] = _slop_fingerprint(
        "CONSEQUENTIAL_GATE",
        gate_result["decision"],
        str(root),
        f"cli_opts:{cli_option_count}",
    )
    return gate_result
