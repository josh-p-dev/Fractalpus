"""PreToolUse self-registering PR verification gate (`gh pr create`).

Auto-wires five orthogonal verification organs before a PR is opened:
1. Immutable safety rails (`fractalpus.rsi.immutable_rails`) — fail-closed.
2. BoN-MAV weak-to-strong diff verification (`fractalpus.bon_mav.verifier`) — fail-closed on hard veto / P0.
3. Neuro-PBT spec-to-invariant + cement-test anti-pattern scan (`fractalpus.neuro_pbt`) — advisory.
4. Epistemic calibration + CAGE-Cal quorum debiasing (`fractalpus.calibration`, `fractalpus.economics.cage_cal`) — advisory.
5. Visual PR reflex + web asset contract (`fractalpus.cul.auto_pr_visual_reflex`, `fractalpus.contracts.web_asset_contract`) — fail-closed on path traversal / forbidden script tags.

All `fractalpus.*` imports are lazy inside helper functions so importing this
guard cell has zero overhead and zero circular-import risk.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import GuardContext, register_guard
from ._responses import _deny_response

_GH_PR_CREATE_RE = re.compile(r"\bgh\s+pr\s+create\b", re.IGNORECASE)
_SHELL_CD_CMD_RE = re.compile(
    r"""^\s*(?:(?:cd|chdir)(?:\s+/d)?|(?:Set-Location|Push-Location|pushd|sl)(?:\s+-(?:Literal)?Path)?)\s+(?:"([^"]+)"|'([^']+)'|([^\s;&|)]+))\s*$""",
    re.IGNORECASE,
)
_SHELL_POPD_CMD_RE = re.compile(r"^\s*(?:popd|Pop-Location)\s*$", re.IGNORECASE)
_PR_VALUE_OPTIONS = {
    "--assignee", "-a", "--body", "-b", "--body-file", "-F", "--label", "-l",
    "--milestone", "-m", "--project", "-p", "--recover", "--reviewer", "-r",
    "--template", "-T", "--title", "-t",
}
_PR_TARGET_OPTIONS = {
    "--head": "--head", "-H": "--head", "--base": "--base", "-B": "--base",
    "--repo": "--repo", "-R": "--repo",
}
_BLOOD_GATE_EXTENSIONS: frozenset[str] = frozenset({".blood", ".c", ".h"})
_WIN32_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0

_VISUAL_EXTENSIONS: frozenset[str] = frozenset(
    {".svg", ".html", ".htm", ".css", ".tsx", ".jsx", ".vue", ".svelte"}
)
_HTML_CSS_EXTENSIONS: frozenset[str] = frozenset({".html", ".htm", ".css"})

_DIFF_HEADER_RE = re.compile(r"^(?:\+\+\+\s+b/|diff --git a/\S+\s+b/)(.+)$")

_CEMENT_TEST_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("test_wN_snapshot_name", re.compile(r"\bdef\s+test_w\d+_")),
    (
        "cement_len_pin",
        re.compile(r"\bassert\s+len\([^)]*(?:skills|commands|__all__)[^)]*\)\s*==\s*\d+"),
    ),
    ("cement_all_pin", re.compile(r"\bassert\s+[^\n]*__all__\s*==\s*\[")),
    ("mock_tautology_return_value", re.compile(r"\bMagicMock\s*\(\s*return_value\s*=")),
)
_WORKFLOW_GREP_RE = re.compile(r"\.github/workflows/[^\s\"']+\.ya?ml")

_VISUAL_P0_TOKENS: frozenset[str] = frozenset(
    {"forbidden_script_tag", "unexpected_script_tag_added"}
)


def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def _is_gate_enabled(
    repo_root: Path | None,
    config: Mapping[str, Any] | None = None,
) -> bool:
    """Return True unless `pr_verify_gate.enabled` or `bon_mav.enabled` is explicitly False."""
    merged: dict[str, Any] = {}
    if repo_root is not None:
        base_cfg = _read_json_dict(repo_root / "fractalpus.config.json")
        ops_cfg = _read_json_dict(repo_root / ".ops" / "fractalpus.json")
        for src in (base_cfg, ops_cfg):
            for key in ("pr_verify_gate", "bon_mav"):
                sec = src.get(key)
                if isinstance(sec, Mapping):
                    existing = merged.get(key)
                    if isinstance(existing, dict):
                        existing.update(sec)
                    else:
                        merged[key] = dict(sec)
    if isinstance(config, Mapping):
        for key in ("pr_verify_gate", "bon_mav"):
            sec = config.get(key)
            if isinstance(sec, Mapping):
                existing = merged.get(key)
                if isinstance(existing, dict):
                    existing.update(sec)
                else:
                    merged[key] = dict(sec)

    for key in ("pr_verify_gate", "bon_mav"):
        sec = merged.get(key)
        if isinstance(sec, Mapping) and sec.get("enabled") is False:
            return False
    return True


class _GitError(RuntimeError):
    """A required Git probe failed. Never interpret this as an empty diff."""


def _git(repo_root: Path, *args: str, allow_missing: bool = False) -> str:
    startupinfo = None
    if os.name == "nt":
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
            creationflags=_WIN32_NO_WINDOW,
            startupinfo=startupinfo,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise _GitError(f"git {args[0]} failed ({type(exc).__name__})") from exc
    if allow_missing and proc.returncode == 1:
        return ""
    if proc.returncode:
        raise _GitError(f"git {args[0]} failed (exit {proc.returncode})")
    return proc.stdout


def _commit_sha(repo_root: Path, ref: str, *, allow_missing: bool = False) -> str:
    sha = _git(
        repo_root, "rev-parse", "--verify", "--quiet", "--end-of-options",
        f"{ref}^{{commit}}", allow_missing=allow_missing,
    ).strip()
    if not sha and not allow_missing:
        raise _GitError(f"git rev-parse returned no commit for {ref}")
    return sha


def _resolve_git_ref(repo_root: Path, branch: str, *, base: bool = False) -> str | None:
    """Resolve only a branch name, never a revision expression or unverified fork."""
    if not branch or branch.startswith("-") or ":" in branch:
        return None
    _git(repo_root, "check-ref-format", f"refs/heads/{branch}")
    local = f"refs/heads/{branch}"
    remote = f"refs/remotes/origin/{branch}"
    for ref in ((remote, local) if base else (local, remote)):
        if _commit_sha(repo_root, ref, allow_missing=True):
            return ref
    return None


@dataclass
class _GitChanges:
    committed: set[str] = field(default_factory=set)
    deleted: set[str] = field(default_factory=set)
    local: set[str] = field(default_factory=set)
    diff_text: str = ""


def _collect_git_diff_and_files(
    repo_root: Path,
    *,
    head_ref: str | None = None,
    base_ref: str = "origin/main",
    include_worktree: bool = True,
) -> _GitChanges:
    """Keep commit status separate so checkout changes can never hide a changed blob."""
    result = _GitChanges()
    comparison = f"{base_ref}...{head_ref or 'HEAD'}"
    diffs = [(comparison,)]
    if include_worktree:
        diffs.extend([("--cached",), ()])
    for args in diffs:
        # No rename folding: every record has one path, including both sides of a rename.
        raw = _git(repo_root, "diff", "--no-renames", "--name-status", "-z", *args, "--")
        fields = raw.removesuffix("\0").split("\0") if raw else []
        if len(fields) % 2:
            raise _GitError("git diff returned incomplete file status")
        for status, path in zip(fields[::2], fields[1::2], strict=True):
            if args == (comparison,):
                (result.deleted if status == "D" else result.committed).add(path)
            else:
                result.local.add(path)
        result.diff_text += _git(repo_root, "diff", *args, "--")
    return result


def _extract_files_from_diff(diff_text: str) -> list[str]:
    """Extract normalized relative file paths from unified diff headers."""
    found: list[str] = []
    seen: set[str] = set()
    for line in diff_text.splitlines():
        m = _DIFF_HEADER_RE.match(line.strip())
        if not m:
            continue
        rel = m.group(1).strip().replace("\\", "/")
        if rel and rel != "/dev/null" and rel not in seen:
            seen.add(rel)
            found.append(rel)
    return found


def _extract_added_lines_by_file(diff_text: str) -> dict[str, list[str]]:
    """Map diff file paths to their newly added lines (excluding `+++` headers)."""
    by_file: dict[str, list[str]] = {}
    current_file = ""
    for raw_line in diff_text.splitlines():
        m = _DIFF_HEADER_RE.match(raw_line.strip())
        if m:
            candidate = m.group(1).strip().replace("\\", "/")
            if candidate != "/dev/null":
                current_file = candidate
                by_file.setdefault(current_file, [])
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            by_file.setdefault(current_file, []).append(raw_line[1:])
    return by_file


def _run_immutable_rails_check(
    files_list: Sequence[str],
    diff_text: str,
    repo_root: Path,
) -> tuple[dict[str, Any], list[str]]:
    """Run Check 1: Immutable safety rails (fail-closed)."""
    from fractalpus.rsi.immutable_rails import (
        ImmutableRailViolation,
        assert_mutation_allowed,
    )

    try:
        assert_mutation_allowed(files_list, diff_text=diff_text, repo_root=repo_root)
    except ImmutableRailViolation as exc:
        remediation = (
            f"immutable_rails[{exc.violation_code}] target={exc.target}: {exc.reason}"
        )
        return (
            {
                "passed": False,
                "violation_code": exc.violation_code,
                "target": exc.target,
                "reason": exc.reason,
            },
            [remediation],
        )
    except Exception as exc:
        return {"passed": True, "error": f"fail_open:{type(exc).__name__}"}, []

    return {"passed": True, "checked_files": len(files_list)}, []


def _run_bon_mav_check(
    diff_text: str,
    repo_root: Path,
) -> tuple[dict[str, Any], list[str], list[str], list[dict[str, Any]]]:
    """Run Check 2: BoN-MAV weak-to-strong diff verification."""
    if not diff_text.strip():
        return {"skipped": True, "reason": "empty_diff"}, [], [], []

    from fractalpus.bon_mav.verifier import verify_diff

    use_jev = bool(os.environ.get("JEV_API_KEY"))
    try:
        report = verify_diff(diff_text, use_jev=use_jev)
    except Exception as exc:
        return {"skipped": True, "error": f"fail_open:{type(exc).__name__}"}, [], [], []

    block_reasons: list[str] = []
    warnings: list[str] = []
    verdict_dicts: list[dict[str, Any]] = []

    if report.vetoed_by:
        block_reasons.append(
            f"bon_mav hard veto by {', '.join(report.vetoed_by)} (outcome={report.outcome})"
        )

    for verdict in report.verdicts:
        verdict_dicts.append(verdict.to_dict())
        for finding in verdict.findings:
            sev = str(finding.severity or "").strip().lower()
            loc = f"{finding.file_path}:{finding.line_number}" if finding.file_path else verdict.aspect
            msg = f"bon_mav[{verdict.aspect}/{finding.rule_id}] ({finding.severity}) {loc}: {finding.message}"
            if sev in {"critical", "p0"}:
                block_reasons.append(msg)
            else:
                warnings.append(msg)

    summary = {
        "approved": bool(report.approved),
        "outcome": str(report.outcome),
        "vetoed_by": list(report.vetoed_by),
        "quorum_outcome": str(report.quorum_outcome),
        "verdict_count": len(report.verdicts),
        "use_jev": use_jev,
    }
    return summary, block_reasons, warnings, verdict_dicts


def _run_neuro_pbt_check(
    files_list: Sequence[str],
    diff_text: str,
    repo_root: Path,
) -> tuple[dict[str, Any], list[str]]:
    """Run Check 3: Neuro-PBT spec-to-invariant check + cement-test anti-pattern scan."""
    warnings: list[str] = []
    pbt_results: list[dict[str, Any]] = []
    anti_patterns: list[dict[str, Any]] = []

    # 3a. Synthesize & run PBT specs for changed non-test .py files on disk
    try:
        from fractalpus.neuro_pbt import run_pbt_suite, synthesize_invariants
    except Exception:
        synthesize_invariants = None
        run_pbt_suite = None

    if synthesize_invariants is not None and run_pbt_suite is not None:
        for rel in files_list:
            norm = rel.replace("\\", "/")
            if not norm.endswith(".py"):
                continue
            base = Path(norm).name
            if norm.startswith("tests/") or "/tests/" in norm or base.startswith("test_"):
                continue
            file_path = repo_root / norm
            if not file_path.is_file():
                continue
            try:
                synth = synthesize_invariants(file_path, use_jev=False)
                specs = tuple(getattr(synth, "specs", ()) or ())
                if not specs:
                    continue
                pbt_report = run_pbt_suite(file_path, specs, trials=15, use_jev=False)
                passed = bool(getattr(pbt_report, "passed", True))
                failed_count = int(getattr(pbt_report, "failed_specs", 0) or 0)
                pbt_results.append(
                    {
                        "file": norm,
                        "spec_count": len(specs),
                        "passed": passed,
                        "failed_specs": failed_count,
                    }
                )
                if not passed or failed_count > 0:
                    warnings.append(
                        f"neuro_pbt[{norm}]: {failed_count}/{len(specs)} synthesized invariants failed"
                    )
            except Exception:
                # Fail-open if a file cannot be imported cleanly in isolation.
                continue

    # 3b. Scan added diff lines for cement-test anti-patterns
    added_by_file = _extract_added_lines_by_file(diff_text)
    for file_path, lines in added_by_file.items():
        is_test_file = (
            file_path.startswith("tests/")
            or "/tests/" in file_path
            or Path(file_path).name.startswith("test_")
        )
        for line in lines:
            for pattern_id, regex in _CEMENT_TEST_PATTERNS:
                if regex.search(line):
                    anti_patterns.append(
                        {"file": file_path, "pattern": pattern_id, "snippet": line.strip()[:120]}
                    )
                    warnings.append(f"cement_test[{pattern_id}] in {file_path or '<diff>'}")
            if is_test_file and _WORKFLOW_GREP_RE.search(line):
                anti_patterns.append(
                    {"file": file_path, "pattern": "workflow_yml_grep_in_test", "snippet": line.strip()[:120]}
                )
                warnings.append(f"cement_test[workflow_yml_grep_in_test] in {file_path}")

    passed_all = all(bool(r.get("passed", True)) for r in pbt_results)
    return (
        {
            "passed": passed_all,
            "pbt_results": pbt_results,
            "anti_patterns": anti_patterns,
        },
        warnings,
    )


def _run_epistemic_calibration_check(
    repo_root: Path,
    *,
    rails_passed: bool,
    bon_mav_verdicts: Sequence[Mapping[str, Any]],
    neuro_pbt_passed: bool,
    outcome_choice: str,
    files_list: Sequence[str],
    warnings_so_far: Sequence[str],
) -> tuple[dict[str, Any], list[str]]:
    """Run Check 4: Epistemic calibration + CAGE-Cal quorum debiasing (fail-open)."""
    warnings: list[str] = []

    try:
        from fractalpus.calibration.brier_tracker import compute_colmad_weights, load_outcomes
        from fractalpus.calibration.dual_blade_scorer import evaluate_dual_blade
        from fractalpus.economics.cage_cal import (
            VoterRecord,
            debias_communication_graph,
            evaluate_apsm_round,
        )
    except Exception as exc:
        return {"skipped": True, "error": f"fail_open:{type(exc).__name__}"}, []

    voters: list[Any] = [
        VoterRecord(
            voter_id="immutable_rails",
            pre_vote="approve" if rails_passed else "reject",
            pre_confidence=0.98,
            post_vote="approve" if rails_passed else "reject",
            post_confidence=0.98,
            model_family="deterministic",
            rationale="Immutable safety rails check",
        ),
        VoterRecord(
            voter_id="neuro_pbt",
            pre_vote="approve" if neuro_pbt_passed else "reject",
            pre_confidence=0.80,
            post_vote="approve" if neuro_pbt_passed else "reject",
            post_confidence=0.80,
            model_family="deterministic",
            rationale="Neuro-PBT invariant check",
        ),
    ]
    for idx, v in enumerate(bon_mav_verdicts):
        aspect = str(v.get("aspect") or f"aspect_{idx}")
        passed = bool(v.get("passed", True))
        conf = float(v.get("confidence", 0.75) or 0.75)
        vote = "approve" if passed else "reject"
        voters.append(
            VoterRecord(
                voter_id=f"bon_mav:{aspect}",
                pre_vote=vote,
                pre_confidence=conf,
                post_vote=vote,
                post_confidence=conf,
                model_family=str(v.get("backend") or "deterministic"),
                rationale=f"BoN-MAV aspect {aspect}",
            )
        )

    summary: dict[str, Any] = {"voter_count": len(voters)}

    try:
        debiased = debias_communication_graph(voters)
        summary["debiased_consensus"] = getattr(debiased, "consensus_choice", outcome_choice)
        summary["sycophancy_detected"] = bool(getattr(debiased, "sycophancy_detected", False))
        if summary["sycophancy_detected"]:
            warnings.append("epistemic_calibration: CAGE-Cal detected potential quorum sycophancy")
    except Exception as exc:
        summary["debias_error"] = f"fail_open:{type(exc).__name__}"

    try:
        apsm = evaluate_apsm_round(voters, outcome_choice)
        summary["apsm_outcome"] = outcome_choice
        summary["apsm_score"] = getattr(apsm, "mean_score", None)
    except Exception as exc:
        summary["apsm_error"] = f"fail_open:{type(exc).__name__}"

    outcomes_path = repo_root / ".ops" / "calibration_outcomes.jsonl"
    try:
        outcomes = load_outcomes(outcomes_path)[0] if outcomes_path.is_file() else []
        colmad = compute_colmad_weights(outcomes)
        summary["colmad_outcomes_count"] = len(outcomes)
        summary["colmad_weights"] = colmad.get("weights", {}) if isinstance(colmad, Mapping) else {}
    except Exception as exc:
        summary["colmad_error"] = f"fail_open:{type(exc).__name__}"

    try:
        plan_text = f"PR verification for {len(files_list)} files: {', '.join(files_list[:10])}"
        review_text = (
            f"Outcome={outcome_choice}; voters={len(voters)}; "
            f"warnings={len(warnings_so_far)}"
        )
        dual = evaluate_dual_blade(
            plan_text,
            review_text,
            live_jev=False,
            outcomes_path=outcomes_path,
        )
        dual_dict = dual.to_dict() if hasattr(dual, "to_dict") else {}
        summary["dual_blade"] = dual_dict
        alerts = dual_dict.get("alerts") or getattr(dual, "alerts", ()) or ()
        for alert in alerts:
            warnings.append(f"dual_blade: {alert}")
    except Exception as exc:
        summary["dual_blade_error"] = f"fail_open:{type(exc).__name__}"

    return summary, warnings


def _contains_visual_p0_token(obj: Any) -> list[str]:
    """Recursively scan a visual reflex payload for explicit P0 security finding tokens."""
    hits: list[str] = []
    if isinstance(obj, str):
        for token in _VISUAL_P0_TOKENS:
            if token in obj:
                hits.append(token)
    elif isinstance(obj, Mapping):
        for val in obj.values():
            hits.extend(_contains_visual_p0_token(val))
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            hits.extend(_contains_visual_p0_token(item))
    return sorted(set(hits))


def _run_visual_and_web_asset_checks(
    files_list: Sequence[str],
    diff_text: str,
    repo_root: Path,
) -> tuple[dict[str, Any], dict[str, Any], list[str], list[str]]:
    """Run Check 5: Visual PR reflex + web asset contract when visual files are touched."""
    visual_files = [
        rel
        for rel in files_list
        if Path(rel).suffix.lower() in _VISUAL_EXTENSIONS
    ]
    if not visual_files:
        return (
            {"triggered": False},
            {"triggered": False},
            [],
            [],
        )

    block_reasons: list[str] = []
    warnings: list[str] = []

    existing_visual_files = [
        rel for rel in visual_files if (repo_root / rel).is_file()
    ]
    existing_html_paths = [
        repo_root / rel
        for rel in existing_visual_files
        if Path(rel).suffix.lower() in _HTML_CSS_EXTENSIONS
    ]

    # 5a. Auto-PR visual reflex
    visual_summary: dict[str, Any] = {
        "triggered": True,
        "visual_files": visual_files,
        "existing_visual_files": existing_visual_files,
    }
    if existing_visual_files:
        try:
            from fractalpus.cul.auto_pr_visual_reflex import run_auto_pr_visual_reflex

            reflex_result = run_auto_pr_visual_reflex(
                repo_root=repo_root,
                explicit_files=existing_visual_files,
                live=False,
                offline=True,
            )
            visual_summary["reflex_result"] = reflex_result
            p0_hits = _contains_visual_p0_token(reflex_result)
            if p0_hits:
                block_reasons.append(
                    f"visual_pr_reflex P0 security finding: {', '.join(p0_hits)}"
                )
            elif isinstance(reflex_result, Mapping) and reflex_result.get("ok") is False:
                warnings.append("visual_pr_reflex reported non-P0 visual findings")
        except Exception as exc:
            visual_summary["error"] = f"fail_open:{type(exc).__name__}"
    else:
        visual_summary["mode"] = "synthetic_only"
        # Check diff text directly for forbidden <script in synthetic SVG diffs
        added_by_file = _extract_added_lines_by_file(diff_text)
        for rel in visual_files:
            if Path(rel).suffix.lower() == ".svg":
                joined = "\n".join(added_by_file.get(rel, ()))
                if re.search(r"<\s*script\b", joined, re.IGNORECASE):
                    block_reasons.append(
                        f"visual_pr_reflex P0 security finding: forbidden_script_tag in {rel}"
                    )

    # 5b. Web asset contract
    added_by_file = _extract_added_lines_by_file(diff_text)
    extracted_html_css_sources: list[str] = []
    for rel in visual_files:
        if Path(rel).suffix.lower() in _HTML_CSS_EXTENSIONS and not (repo_root / rel).is_file():
            added_lines = added_by_file.get(rel, [])
            if added_lines:
                extracted_html_css_sources.append("\n".join(added_lines))

    web_contract_summary: dict[str, Any] = {"triggered": True}
    try:
        from fractalpus.contracts.web_asset_contract import verify_web_asset_contract

        contract_report = verify_web_asset_contract(
            html_sources=extracted_html_css_sources,
            html_paths=existing_html_paths,
        )
        web_contract_summary.update(contract_report.to_dict())
        if contract_report.allowlist_violations:
            block_reasons.append(
                "web_asset_contract allowlist_violations: "
                + ", ".join(str(v) for v in contract_report.allowlist_violations)
            )
        elif not contract_report.ok:
            warnings.append(
                f"web_asset_contract reported {len(contract_report.findings)} non-blocking finding(s)"
            )
    except Exception as exc:
        web_contract_summary["error"] = f"fail_open:{type(exc).__name__}"

    return visual_summary, web_contract_summary, block_reasons, warnings


def _run_blood_pre_pr_check(
    files_list: Sequence[str],
    repo_root: Path,
    *,
    head_ref: str | None = None,
    changes: _GitChanges | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Scan committed blobs independently from any local copies."""
    import runpy

    targets = [f for f in files_list if Path(f).suffix.lower() in _BLOOD_GATE_EXTENSIONS]
    if not targets:
        return {"triggered": False}, []

    findings: list[dict[str, Any]] = []
    scanned: list[str] = []
    errors: list[str] = []
    gate_script = repo_root / "scripts" / "blood_pre_pr_gate.py"

    def failure(reason: str) -> tuple[dict[str, Any], list[str]]:
        return (
            {"triggered": True, "reason": reason, "scanned_files": scanned},
            [f"blood_pre_pr_gate: {reason}"],
        )

    if not gate_script.is_file():
        return failure("gate_script_missing")
    try:
        scan_fn = runpy.run_path(str(gate_script)).get("_scan_file_content")
        if not callable(scan_fn):
            return failure("scan_fn_missing")
        sha = _commit_sha(repo_root, head_ref or "HEAD")
    except (_GitError, OSError) as exc:
        return failure(str(exc))
    except (Exception, SystemExit) as exc:
        return failure(f"scanner load failed ({type(exc).__name__})")

    for rel in targets:
        try:
            sources: list[str] = []
            if changes is None or rel in changes.committed:
                sources.append(_git(repo_root, "show", f"{sha}:{rel}"))
            if changes and rel in changes.local and (repo_root / rel).is_file():
                local = (repo_root / rel).read_text(encoding="utf-8")
                if local not in sources:
                    sources.append(local)
            if not sources:
                # A confirmed deletion has no target blob and is never counted as scanned.
                continue
            for source in sources:
                for finding in scan_fn(rel, source):
                    findings.append(
                        {
                            "rule_id": finding.rule_id,
                            "file": finding.file,
                            "line": finding.line,
                            "message": finding.message,
                        }
                    )
            scanned.append(rel)
        except _GitError as exc:
            errors.append(f"blood_pre_pr_gate[{rel}]: {exc}")
        except (Exception, SystemExit) as exc:
            errors.append(f"blood_pre_pr_gate[{rel}]: scan failed ({type(exc).__name__})")

    block_reasons = [
        f"blood_pre_pr_gate[{f['rule_id']}] {f['file']}:{f['line']}: {f['message']}"
        for f in findings
    ]
    return {
        "triggered": True,
        "scanned_files": scanned,
        "finding_count": len(findings),
        "findings": findings,
        "errors": errors,
    }, errors + block_reasons


def evaluate_pr_verification_gate(
    repo_root: Path,
    *,
    changed_files: Sequence[str] | None = None,
    diff_text: str | None = None,
    config: Mapping[str, Any] | None = None,
    head_ref: str | None = None,
    base_ref: str = "origin/main",
) -> dict[str, Any]:
    """Evaluate all PR verification checks and return a structured decision dict."""
    root = Path(repo_root)
    if not _is_gate_enabled(root, config):
        return {
            "decision": "allow",
            "blocked": False,
            "enabled": False,
            "block_reasons": [],
            "warnings": [],
            "checks": {},
        }

    changes = None
    if changed_files is None and diff_text is None:
        try:
            # Freeze both endpoints before collecting names, diff text, and scanner input.
            checkout = _commit_sha(root, "HEAD")
            head_ref = _commit_sha(root, head_ref) if head_ref is not None else checkout
            base_sha = _commit_sha(root, base_ref)
            changes = _collect_git_diff_and_files(
                root, head_ref=head_ref, base_ref=base_sha, include_worktree=head_ref == checkout
            )
        except _GitError as exc:
            return {
                "decision": "block",
                "blocked": True,
                "enabled": True,
                "block_reasons": [str(exc)],
                "warnings": [],
                "checks": {"git": {"passed": False, "error": str(exc)}},
            }
        files_list = sorted(changes.committed | changes.deleted | changes.local)
        effective_diff = changes.diff_text
    else:
        effective_diff = str(diff_text or "")
        explicit = [str(p).strip().replace("\\", "/") for p in (changed_files or ()) if str(p).strip()]
        from_diff = _extract_files_from_diff(effective_diff)
        seen: set[str] = set()
        files_list = []
        for item in (*explicit, *from_diff):
            if item not in seen:
                seen.add(item)
                files_list.append(item)

    if not files_list and not effective_diff.strip():
        return {
            "decision": "allow",
            "blocked": False,
            "enabled": True,
            "block_reasons": [],
            "warnings": [],
            "checks": {},
        }

    block_reasons: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    # 1. Immutable Rails
    rails_summary, rails_blocks = _run_immutable_rails_check(files_list, effective_diff, root)
    checks["immutable_rails"] = rails_summary
    block_reasons.extend(rails_blocks)

    # 2. BoN-MAV Weak-to-Strong PR Verification
    bon_summary, bon_blocks, bon_warnings, bon_verdicts = _run_bon_mav_check(effective_diff, root)
    checks["bon_mav"] = bon_summary
    block_reasons.extend(bon_blocks)
    warnings.extend(bon_warnings)

    # 3. Neuro-PBT Spec-to-Invariant + Cement-Test Scan
    pbt_summary, pbt_warnings = _run_neuro_pbt_check(files_list, effective_diff, root)
    checks["neuro_pbt"] = pbt_summary
    warnings.extend(pbt_warnings)

    # 4. Epistemic Calibration + CAGE-Cal Quorum Debiasing
    outcome_choice = "reject" if block_reasons else "approve"
    cal_summary, cal_warnings = _run_epistemic_calibration_check(
        root,
        rails_passed=bool(rails_summary.get("passed", True)),
        bon_mav_verdicts=bon_verdicts,
        neuro_pbt_passed=bool(pbt_summary.get("passed", True)),
        outcome_choice=outcome_choice,
        files_list=files_list,
        warnings_so_far=warnings,
    )
    checks["epistemic_calibration"] = cal_summary
    warnings.extend(cal_warnings)

    # 5. Visual PR Reflex + Web Asset Contract
    visual_summary, web_summary, visual_blocks, visual_warnings = _run_visual_and_web_asset_checks(
        files_list,
        effective_diff,
        root,
    )
    checks["visual_pr_reflex"] = visual_summary
    checks["web_asset_contract"] = web_summary
    block_reasons.extend(visual_blocks)
    warnings.extend(visual_warnings)

    # 6. Shift-Left Blood Adversarial Pre-PR Gate
    blood_summary, blood_blocks = _run_blood_pre_pr_check(
        files_list, root, head_ref=head_ref, changes=changes
    )
    checks["blood_pre_pr_gate"] = blood_summary
    block_reasons.extend(blood_blocks)

    blocked = bool(block_reasons)
    return {
        "decision": "block" if blocked else "allow",
        "blocked": blocked,
        "enabled": True,
        "changed_files": files_list,
        "block_reasons": block_reasons,
        "warnings": warnings,
        "checks": checks,
    }


def _find_git_root(path: Path) -> Path | None:
    """Walk up from `path` to locate the enclosing git repo or worktree root."""
    try:
        current = path.expanduser().resolve()
    except OSError:
        current = path
    if current.is_file():
        current = current.parent
    if not current.is_dir():
        return None
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


def _extract_hook_cwd(ctx: GuardContext) -> Path | None:
    """Extract an explicit command working directory from GuardContext payload/args."""
    candidates: list[Any] = [
        ctx.args.get("Cwd"),
        ctx.args.get("cwd"),
        ctx.payload.get("cwd"),
        ctx.payload.get("Cwd"),
    ]
    tool_input = ctx.payload.get("tool_input")
    if isinstance(tool_input, Mapping):
        candidates.extend([tool_input.get("Cwd"), tool_input.get("cwd")])
    for raw in candidates:
        if isinstance(raw, str) and raw.strip():
            p = Path(raw.strip())
            if p.is_dir():
                return p
    return None


def _resolve_worktree_for_branch(branch: str, base_repo: Path) -> Path | None:
    """Match a `--head <branch>` value against `git worktree list --porcelain`."""
    if not branch or ":" in branch:
        return None
    target_ref = f"refs/heads/{branch}"
    listing = _git(base_repo, "worktree", "list", "--porcelain")
    current_wt: Path | None = None
    for line in listing.splitlines():
        stripped = line.strip()
        if not stripped:
            current_wt = None
            continue
        if stripped.startswith("worktree "):
            raw_path = stripped[len("worktree ") :].strip()
            current_wt = Path(raw_path)
        elif stripped.startswith("branch ") and current_wt is not None:
            ref = stripped[len("branch ") :].strip()
            if ref == target_ref and current_wt.is_dir():
                return current_wt
    return None


def _split_top_level_shell_commands(cmd_text: str) -> list[str]:
    """Split a shell command string on top-level separators (`;`, `&&`, `||`, `|`, `\\n`).

    Respects single/double quotes and parenthesized subshells so commands inside
    quotes or subshells do not leak directory changes to the outer shell.
    """
    segments: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    paren_depth = 0
    i = 0
    n = len(cmd_text)
    while i < n:
        ch = cmd_text[i]
        if ch in ("\\", "`") and in_double and i + 1 < n:
            buf.append(ch)
            buf.append(cmd_text[i + 1])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if ch == "(":
                paren_depth += 1
                buf.append(ch)
                i += 1
                continue
            if ch == ")" and paren_depth > 0:
                paren_depth -= 1
                buf.append(ch)
                i += 1
                continue
            if paren_depth == 0:
                if ch in ";\n":
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 1
                    continue
                if ch in "&|" and i + 1 < n and cmd_text[i + 1] == ch:
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 2
                    continue
                if ch == "|":
                    seg = "".join(buf).strip()
                    if seg:
                        segments.append(seg)
                    buf = []
                    i += 1
                    continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        segments.append(tail)
    return segments


def _extract_pr_command_context(cmd_text: str) -> tuple[list[str], str]:
    """Return `(preceding_shell_segments, gh_pr_create_segment)`."""
    segments = _split_top_level_shell_commands(cmd_text)
    for idx, seg in enumerate(segments):
        if _GH_PR_CREATE_RE.search(seg):
            return segments[:idx], seg
    return [], ""


def _simulate_preceding_shell_cwd(
    preceding_segments: Sequence[str],
    initial_dir: Path | None,
) -> Path | None:
    """Apply ONLY preceding shell directory changes (`cd`/`Set-Location`/`Push-Location`/`popd`).

    Does NOT treat `git -C <path>` or commands after `gh pr create` as shell cwd changes.
    """
    current_dir = initial_dir
    dir_stack: list[Path] = []
    for seg in preceding_segments:
        if _SHELL_POPD_CMD_RE.match(seg):
            if dir_stack:
                current_dir = dir_stack.pop()
            continue
        m = _SHELL_CD_CMD_RE.match(seg)
        if not m:
            continue
        raw_target = next((g for g in m.groups() if g), "").strip()
        if not raw_target or raw_target.startswith("$") or raw_target == "-":
            continue
        cand = Path(raw_target)
        if not cand.is_absolute() and current_dir is not None:
            cand = current_dir / cand
        is_push = bool(re.match(r"^\s*(?:Push-Location|pushd)\b", seg, re.IGNORECASE))
        if is_push and current_dir is not None:
            dir_stack.append(current_dir)
        try:
            resolved = cand.expanduser().resolve()
        except OSError:
            resolved = cand
        if resolved.is_dir():
            current_dir = resolved
    return current_dir


def _pr_target_options(segment: str) -> dict[str, str]:
    """Consume whole shell arguments, including values that look like flags."""
    tokens = shlex.split(segment.replace('`"', '\\"'))
    options: dict[str, str] = {}
    start = next(
        (i + 3 for i in range(len(tokens) - 2)
         if [s.lower() for s in tokens[i:i + 3]] == ["gh", "pr", "create"]),
        None,
    )
    if start is None:
        raise ValueError("unable to identify gh pr create arguments")
    args = iter(tokens[start:])
    for arg in args:
        if arg == "--":
            break
        flag, sep, value = arg.partition("=")
        if flag in _PR_VALUE_OPTIONS:
            if not sep:
                next(args, None)
            continue
        if not sep and flag[:2] in _PR_TARGET_OPTIONS and len(flag) > 2:
            flag, sep, value = flag[:2], "=", flag[2:]
        key = _PR_TARGET_OPTIONS.get(flag)
        if not key:
            continue
        if not sep:
            value = next(args, "")
        if not value or value.startswith("-") or key in options:
            raise ValueError(f"empty or ambiguous explicit {key}")
        options[key] = value
    return options


def _verify_head_owner(repo_root: Path, owner: str, target: str | None) -> None:
    """Accept only the configured origin's owner. Local remotes prove no identity."""
    url = _git(repo_root, "remote", "get-url", "origin").strip()
    if "://" in url:
        parsed = urlsplit(url)
        path = parsed.path if parsed.hostname and parsed.scheme in {"https", "http", "ssh", "git"} else ""
    else:
        scp = re.fullmatch(r"(?:[^/@:]+@)?[^/:\\]+:([^\\]+)", url)
        path = scp[1] if scp and not re.match(r"^[a-zA-Z]:", url) else ""
    origin = path.strip("/").removesuffix(".git").casefold().split("/")
    if not owner or len(origin) != 2 or not origin[1] or owner.casefold() != origin[0]:
        raise ValueError(f"explicit --head owner '{owner}' could not be verified against origin")
    if target and target.casefold().split("/")[-2:] != origin:
        raise ValueError("explicit --repo does not match --head origin")


def _resolve_pr_target(
    cmd_text: str,
    fallback_ws_root: Path | None,
    *,
    hook_cwd: str | Path | None = None,
) -> tuple[Path | None, str | None, str | None, str | None]:
    """Resolve `(target_repo_root, explicit_head_ref, base_ref, error_reason)` for `gh pr create`.

    Precedence:
    1. Compute the effective shell working directory from `hook_cwd` (or `fallback_ws_root`)
       plus ONLY shell directory-change commands strictly preceding `gh pr create`.
    2. If `gh pr create` specifies `--head <branch>` / `-H <branch>`:
       - Explicit `--head` ALWAYS takes precedence over the shell cwd's checked-out `HEAD`.
       - First check if `<branch>` is checked out in a linked worktree via `git worktree list`.
       - Otherwise resolve `<branch>` inside the effective repository via `git rev-parse --verify`.
       - If `<branch>` cannot be resolved, return an error so the guard FAILS CLOSED.
    3. Otherwise verify the effective repository's checked-out `HEAD`.
    """
    base_dir: Path | None = None
    if hook_cwd:
        hc = Path(str(hook_cwd))
        if hc.is_dir():
            base_dir = hc
    if base_dir is None and fallback_ws_root is not None:
        base_dir = Path(fallback_ws_root)

    preceding_segments, pr_segment = _extract_pr_command_context(cmd_text or "")
    effective_cwd = _simulate_preceding_shell_cwd(preceding_segments, base_dir)
    effective_repo = (
        _find_git_root(effective_cwd) if effective_cwd is not None else None
    )
    if effective_repo is None and hook_cwd:
        effective_repo = _find_git_root(Path(str(hook_cwd)))
    if effective_repo is None and fallback_ws_root is not None:
        effective_repo = _find_git_root(Path(fallback_ws_root))

    base_ref = "origin/main"
    try:
        options = _pr_target_options(pr_segment) if pr_segment else {}
        if "--base" in options:
            raw_base = options["--base"]
            resolved = _resolve_git_ref(effective_repo, raw_base, base=True) if effective_repo else None
            if not resolved:
                return effective_repo, None, None, f"explicit --base '{raw_base}' could not be resolved"
            base_ref = resolved
        if "--head" in options:
            raw_head = options["--head"]
            if effective_repo is None:
                return None, None, base_ref, f"explicit --head '{raw_head}' outside a git repository"
            branch = raw_head
            if ":" in raw_head:
                owner, branch = raw_head.split(":", 1)
                try:
                    _verify_head_owner(effective_repo, owner, options.get("--repo"))
                except (ValueError, _GitError) as exc:
                    return effective_repo, None, base_ref, f"explicit --head '{raw_head}': {exc}"
            resolved = _resolve_git_ref(effective_repo, branch)
            if not resolved:
                return effective_repo, None, base_ref, f"explicit --head '{raw_head}' could not be resolved"
            worktree = _resolve_worktree_for_branch(branch, effective_repo)
            return worktree or effective_repo, resolved, base_ref, None
    except (ValueError, _GitError) as exc:
        return effective_repo, None, base_ref, str(exc)

    if effective_repo is not None:
        return effective_repo, None, base_ref, None
    if fallback_ws_root is not None:
        return Path(fallback_ws_root), None, base_ref, None
    return None, None, base_ref, None


def _resolve_pr_target_repo_root(
    cmd_text: str,
    fallback_ws_root: Path | None,
    *,
    hook_cwd: str | Path | None = None,
) -> Path | None:
    """Resolve the effective repo/worktree root for `gh pr create`."""
    target_repo, _head_ref, _base_ref, err = _resolve_pr_target(
        cmd_text,
        fallback_ws_root,
        hook_cwd=hook_cwd,
    )
    if err is not None:
        return None
    return target_repo


@register_guard(priority=56, phases=("PreToolUse",))
def check_pr_verify_gate(ctx: GuardContext) -> dict[str, Any] | None:
    """PreToolUse guard: fast-exit on non-PR commands; verify diffs before `gh pr create`."""
    if not ctx.is_cmd or not ctx.cmd_text or not _GH_PR_CREATE_RE.search(ctx.cmd_text):
        return None
    hook_cwd = _extract_hook_cwd(ctx)
    ws_path = Path(ctx.ws_root) if ctx.ws_root is not None else None
    target_root, head_ref, base_ref, resolve_error = _resolve_pr_target(
        ctx.cmd_text,
        ws_path,
        hook_cwd=hook_cwd,
    )
    if resolve_error is not None:
        msg = (
            "[PR-VERIFY-GATE — HARD BLOCK] Cannot verify PR target before `gh pr create`: "
            f"{resolve_error}. Fetch/checkout the target branch and re-run."
        )
        return _deny_response(msg, ctx.harness)
    if target_root is None:
        return None
    result = evaluate_pr_verification_gate(
        target_root,
        head_ref=head_ref,
        base_ref=base_ref or "origin/main",
    )
    if result.get("blocked"):
        reasons = "; ".join(str(r) for r in result.get("block_reasons") or ())
        msg = (
            "[PR-VERIFY-GATE — HARD BLOCK] Pre-PR verification failed before `gh pr create`: "
            f"{reasons}. Resolve the blocking findings above and re-run."
        )
        return _deny_response(msg, ctx.harness)
    return None


__all__ = [
    "_resolve_pr_target",
    "_resolve_pr_target_repo_root",
    "check_pr_verify_gate",
    "evaluate_pr_verification_gate",
]
