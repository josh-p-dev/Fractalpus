"""Pure, zero-circular-import helpers extracted from proof_verifier and ci_local.

Part of FO-3 #8988 non-rail strangler-fig decomposition.
Uses only Python stdlib at module load time to preserve cold-start latency.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_FORBIDDEN_AST_NAMES: frozenset[str] = frozenset(
    {
        "subprocess",
        "socket",
        "open",
        "eval",
        "exec",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "compile",
        "globals",
        "locals",
        "vars",
        "dir",
    }
)

_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")

_DEFAULT_PYTEST_CMDS: frozenset[str] = frozenset(
    {
        "pytest",
        "pytest -q",
        "python -m pytest",
        "python -m pytest -q",
        "python -b -m pytest",
        "python -b -m pytest -q",
        "python3 -m pytest",
        "python3 -m pytest -q",
        "python3 -b -m pytest",
        "python3 -b -m pytest -q",
    }
)

_RECEIPT_SCHEMA_VERSION_DEFAULT = "2.0"


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus.proof_verifier
# ---------------------------------------------------------------------------


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    """Return canonical SHA-256 hex digest of a mapping serialized with sorted keys."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _count_ast_steps(node: Any) -> int:
    """Count worst-case evaluation steps for an ASTNode."""
    if node.op in ("CONST", "VAR"):
        return 1
    if node.op == "IF":
        return (
            1
            + _count_ast_steps(node.args[0])
            + max(_count_ast_steps(node.args[1]), _count_ast_steps(node.args[2]))
        )
    return 1 + sum(_count_ast_steps(arg) for arg in node.args)


def _sample_point(interval: Any) -> float:
    """Pick a representative finite point from an Interval."""
    if interval.is_bottom():
        return 0.0
    if interval.contains(0.0):
        return 0.0
    if math.isfinite(interval.lo):
        return interval.lo
    if math.isfinite(interval.hi):
        return interval.hi
    return 0.0


def _golden_values_match(observed: Any, expected: Any) -> bool:
    """Compare observed and expected golden-vector values with float tolerance."""
    if isinstance(observed, (int, float)) and isinstance(expected, (int, float)):
        if isinstance(observed, bool) or isinstance(expected, bool):
            return observed == expected
        return math.isclose(float(observed), float(expected), rel_tol=1e-9, abs_tol=1e-9)
    return observed == expected


def _compute_primitive_sha256(
    *,
    primitive_id: str,
    arity: int,
    body_dict: Mapping[str, Any],
) -> str:
    """Compute canonical SHA-256 digest for a compressed primitive body."""
    return _canonical_sha256(
        {
            "primitive_id": primitive_id,
            "arity": arity,
            "body": body_dict,
        }
    )


def _compute_primitive_proof_sha256(
    *,
    primitive_id: str,
    primitive_sha256: str,
    ast_safety_ok: bool,
    forbidden_constructs: Sequence[str],
    obligations: Sequence[Any],
    golden_vectors: Sequence[Mapping[str, Any]],
    spec_sha256: str,
    schema_version: str,
) -> str:
    """Compute canonical SHA-256 digest for a PrimitiveProofCertificate."""
    return _canonical_sha256(
        {
            "primitive_id": primitive_id,
            "primitive_sha256": primitive_sha256,
            "ast_safety_ok": ast_safety_ok,
            "forbidden_constructs": list(forbidden_constructs),
            "obligations": [o.to_dict() for o in obligations],
            "golden_vectors": [
                {"inputs": list(gv["inputs"]), "expected": gv["expected"]}
                for gv in golden_vectors
            ],
            "spec_sha256": spec_sha256,
            "schema_version": schema_version,
        }
    )


def _compute_proof_sha256(
    *,
    subject_kind: str,
    subject_id: str,
    subject_sha256: str,
    spec_sha256: str,
    obligations: Sequence[Any],
    regime_precondition: Mapping[str, Any] | None,
    schema_version: str,
) -> str:
    """Compute canonical SHA-256 digest for a ProofCertificate."""
    return _canonical_sha256(
        {
            "subject_kind": subject_kind,
            "subject_id": subject_id,
            "subject_sha256": subject_sha256,
            "spec_sha256": spec_sha256,
            "obligations": [o.to_dict() for o in obligations],
            "regime_precondition": (
                dict(regime_precondition) if regime_precondition is not None else None
            ),
            "schema_version": schema_version,
        }
    )


def _compute_pc2_certificate_sha256(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 over all certificate fields except certificate_sha256."""
    canonical = {k: v for k, v in payload.items() if k != "certificate_sha256"}
    return _canonical_sha256(canonical)


def _normalize_pc2_obligation(item: Any) -> dict[str, Any]:
    """Normalize a ProofObligationResult or mapping into a canonical obligation dict."""
    if not isinstance(item, Mapping):
        return {
            "obligation": str(item.obligation),
            "proved": bool(item.proved),
            "detail": str(item.detail),
            "witness": item.witness.to_dict() if item.witness is not None else None,
        }
    return {
        "obligation": str(item.get("obligation", "")),
        "proved": bool(item.get("proved", False)),
        "detail": str(item.get("detail", "")),
        "witness": item.get("witness"),
    }


def scan_ast_safety_forbidden(
    source_or_ast: Any,
) -> tuple[bool, tuple[str, ...]]:
    """Fail-closed AST scan forbidding dangerous builtins, attributes, and imports."""
    found: list[str] = []

    if isinstance(source_or_ast, str):
        try:
            tree = ast.parse(source_or_ast)
        except (SyntaxError, ValueError, TypeError):
            return (False, ("syntax_error",))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.append("import")
            elif isinstance(node, ast.ImportFrom):
                found.append("import_from")
            elif isinstance(node, ast.Name):
                if node.id in _FORBIDDEN_AST_NAMES:
                    found.append(node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                dotted = f"{node.value.id}.{node.attr}"
                if dotted == "os.system":
                    found.append(dotted)
        deduped = tuple(dict.fromkeys(found))
        return (len(deduped) == 0, deduped)

    from fractalpus.invention_synthesizer import ASTNode, ast_to_dict

    if isinstance(source_or_ast, ASTNode):
        try:
            ast_to_dict(source_or_ast)
        except (ValueError, TypeError, KeyError, AttributeError):
            return (False, ("invalid_ast_node",))

        def _walk_ast_node(n: ASTNode) -> None:
            if n.op == "VAR" and n.args:
                name = str(n.args[0])
                if name in _FORBIDDEN_AST_NAMES:
                    found.append(name)
            for arg in n.args:
                if isinstance(arg, ASTNode):
                    _walk_ast_node(arg)

        _walk_ast_node(source_or_ast)
        deduped = tuple(dict.fromkeys(found))
        return (len(deduped) == 0, deduped)

    return (False, (f"unsupported_type:{type(source_or_ast).__name__}",))


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus.ci_local
# ---------------------------------------------------------------------------


def _is_valid_sha40(sha: str) -> bool:
    """Return True if sha is a 40-character lowercase hexadecimal string."""
    return len(sha) == 40 and all(c in _HEX_CHARS for c in sha)


def _is_ops_runtime_path(path_str: str) -> bool:
    """Return True if path_str is under `.ops/` runtime state."""
    from fractalpus.incremental_ci import normalize_repo_path

    norm = normalize_repo_path(path_str)
    return norm == ".ops" or norm.startswith(".ops/")


def _is_default_pytest_cmd(cmd: Any) -> bool:
    """Return True if cmd matches Fractalpus's default pytest command string."""
    if isinstance(cmd, (list, tuple)):
        text = " ".join(str(part).strip() for part in cmd if str(part).strip())
    elif isinstance(cmd, str):
        text = cmd
    else:
        return False
    normalized = " ".join(text.strip().lower().split())
    return normalized in _DEFAULT_PYTEST_CMDS


def _is_pcp_level_file(path_str: str) -> bool:
    """Return True if path_str points to a PCP level markdown file."""
    from fractalpus.incremental_ci import normalize_repo_path

    norm = normalize_repo_path(path_str)
    return norm.startswith("pcp/levels/") and norm.endswith(".md")


def _merge_invariant_and_targets(repo_root: Path, pytest_targets: list[str]) -> list[str]:
    """Merge pre-PR fast invariant tests with selected pytest targets."""
    from fractalpus.incremental_ci import PRE_PR_FAST_INVARIANT_TESTS

    cleaned = [t for t in pytest_targets if isinstance(t, str) and t.strip()]
    if "tests" in cleaned:
        return ["tests"]
    merged: list[str] = []
    seen: set[str] = set()
    for inv in PRE_PR_FAST_INVARIANT_TESTS:
        if inv not in seen and (repo_root / inv).is_file():
            seen.add(inv)
            merged.append(inv)
    for target in cleaned:
        if target not in seen and (repo_root / target).exists():
            seen.add(target)
            merged.append(target)
    return merged or ["tests"]


def format_elegance_delta(delta: int) -> str:
    """Format an integer elegance score delta with explicit + sign when positive."""
    if delta > 0:
        return f"+{delta}"
    return str(delta)


def _extract_score_from_json(data: Any) -> int | None:
    """Extract numeric elegance_score from top-level or nested elegance mapping."""
    if not isinstance(data, dict):
        return None
    if isinstance(data.get("elegance_score"), (int, float)) and not isinstance(
        data.get("elegance_score"), bool
    ):
        return int(data["elegance_score"])
    nested = data.get("elegance")
    if (
        isinstance(nested, dict)
        and isinstance(nested.get("elegance_score"), (int, float))
        and not isinstance(nested.get("elegance_score"), bool)
    ):
        return int(nested["elegance_score"])
    return None


def format_run_tests_summary(run_tests: dict[str, Any]) -> str:
    """Format a concise one-line summary for --run-tests results."""
    total = run_tests.get("total", 0)
    if total == 0:
        status = "SKIP"
    elif run_tests.get("ok"):
        status = "PASS"
    else:
        status = "FAIL"
    return (
        f"Changed unit tests: {status} | total={total} | "
        f"passed={run_tests.get('passed', 0)} | failed={run_tests.get('failed', 0)} | "
        f"timed_out={run_tests.get('timed_out', 0)}"
    )


def format_comparison_summary(comparison: dict[str, Any]) -> str:
    """Format a concise human-readable summary of a receipt comparison."""
    if comparison.get("error"):
        return f"Receipt comparison: ERROR | {comparison['error']}"
    status = "REGRESSED" if comparison.get("regressed") else "OK"
    parts = [f"Receipt comparison: {status}"]
    el = comparison.get("elegance")
    if isinstance(el, dict) and el.get("score_delta") is not None:
        parts.append(
            f"elegance_score={format_elegance_delta(el['score_delta'])} "
            f"p1={format_elegance_delta(el['p1_delta'])} "
            f"p2={format_elegance_delta(el['p2_delta'])}"
        )
    rt = comparison.get("run_tests")
    if isinstance(rt, dict) and rt.get("passed_delta") is not None:
        parts.append(
            f"tests_passed={format_elegance_delta(rt['passed_delta'])} "
            f"tests_failed={format_elegance_delta(rt['failed_delta'])} "
            f"tests_timed_out={format_elegance_delta(rt['timed_out_delta'])}"
        )
    lines = [" | ".join(parts)]
    for item in comparison.get("regressions") or []:
        lines.append(f"  - REGRESSION: {item}")
    return "\n".join(lines)


def format_comparison_markdown(comparison: dict[str, Any]) -> str:
    """Format a deterministic Markdown summary table for a receipt comparison."""
    if comparison.get("error"):
        return f"### CI-Local Receipt Comparison\n\n**Status:** ERROR — {comparison['error']}\n"

    base_status = comparison.get("baseline_status")
    curr_status = comparison.get("current_status")
    if comparison.get("regressed"):
        status_label = "REGRESSED"
    elif comparison.get("improvements"):
        status_label = "IMPROVED"
    else:
        status_label = "OK"

    lines = [
        "### CI-Local Receipt Comparison",
        "",
        "| Metric | Baseline | Current | Delta | Status |",
        "| --- | --- | --- | --- | --- |",
        f"| Overall status | {base_status} | {curr_status} | - | {status_label} |",
    ]

    dur = comparison.get("duration_seconds")
    if isinstance(dur, dict):
        b = float(dur["baseline"])
        c = float(dur["current"])
        d = float(dur["delta"])
        dur_status = "slower" if d > 0 else ("faster" if d < 0 else "unchanged")
        lines.append(f"| Total duration (s) | {b:.3f} | {c:.3f} | {d:+.3f} | {dur_status} |")

    el = comparison.get("elegance")
    if isinstance(el, dict) and el.get("score_delta") is not None:
        sd = int(el["score_delta"])
        el_status = "regressed" if el.get("regressed") else ("improved" if sd > 0 else "unchanged")
        lines.append(
            f"| Elegance score | {el.get('baseline_score')} | {el.get('current_score')} | "
            f"{format_elegance_delta(sd)} | {el_status} |"
        )

    rt = comparison.get("run_tests")
    if isinstance(rt, dict) and rt.get("passed_delta") is not None:
        pd = int(rt["passed_delta"])
        fd = int(rt.get("failed_delta", 0))
        pd_status = "improved" if pd > 0 else ("regressed" if pd < 0 else "unchanged")
        fd_status = "regressed" if fd > 0 else ("improved" if fd < 0 else "unchanged")
        lines.append(f"| Tests passed | - | - | {format_elegance_delta(pd)} | {pd_status} |")
        lines.append(f"| Tests failed | - | - | {format_elegance_delta(fd)} | {fd_status} |")

    step_deltas = comparison.get("step_deltas") or []
    if step_deltas:
        lines.extend(
            [
                "",
                "#### Step Deltas",
                "",
                "| Step | Baseline Exit | Current Exit | Duration Delta (s) | Change |",
                "| --- | --- | --- | --- | --- |",
            ]
        )
        for sd_row in step_deltas:
            b_exit = "-" if sd_row.get("baseline_exit") is None else str(sd_row["baseline_exit"])
            c_exit = "-" if sd_row.get("current_exit") is None else str(sd_row["current_exit"])
            dd = sd_row.get("duration_delta")
            dd_str = "-" if dd is None else f"{float(dd):+.3f}"
            lines.append(
                f"| {sd_row.get('name')} | {b_exit} | {c_exit} | {dd_str} | {sd_row.get('change')} |"
            )

    regressions = comparison.get("regressions") or []
    if regressions:
        lines.extend(["", "#### Regressions", ""])
        for item in regressions:
            lines.append(f"- {item}")

    improvements = comparison.get("improvements") or []
    if improvements:
        lines.extend(["", "#### Improvements", ""])
        for item in improvements:
            lines.append(f"- {item}")

    return "\n".join(lines) + "\n"


def _format_human_summary(receipt: dict[str, Any]) -> str:
    """Format a multi-line human-readable summary of a ci_local receipt."""
    lines = [
        f"Fast Gate Local ({'DRY-RUN' if receipt['dry_run'] else ('PASS' if receipt['passed'] else 'FAIL')})",
        f"Base ref: {receipt['base_ref']} | Changed files: {len(receipt['changed_files'])}",
        f"Pytest targets: {' '.join(receipt['pytest_targets'])}",
        f"Reason: {receipt['selection_reason']}",
        "Steps:",
    ]
    for step in receipt["steps"]:
        cmd_str = " ".join(step["command"])
        lines.append(
            f"  - {step['name']}: exit={step['exit_code']} ({step['duration_seconds']:.3f}s) | {cmd_str}"
        )
    if "elegance" in receipt:
        el = receipt["elegance"]
        mode = "strict" if el.get("strict") else "warn"
        status = "OK" if el.get("ok") else "FAIL"
        delta_suffix = ""
        if "delta_str" in el:
            delta_suffix = f" | delta={el['delta_str']} (baseline={el.get('baseline_score')})"
        lines.append(
            f"Elegance ({mode}): {status} | score={el.get('elegance_score')} | "
            f"files={el.get('files_checked')} | p1={el.get('p1_count')} | p2={el.get('p2_count')}"
            f"{delta_suffix}"
        )
    if "run_tests" in receipt and isinstance(receipt["run_tests"], dict):
        lines.append(format_run_tests_summary(receipt["run_tests"]))
    if "comparison" in receipt and isinstance(receipt["comparison"], dict):
        lines.append(format_comparison_summary(receipt["comparison"]))
    lines.append(f"Total duration: {receipt['total_duration_seconds']:.3f}s")
    return "\n".join(lines)


def format_github_step_summary(data: dict[str, Any]) -> str:
    """Format a concise Markdown summary table for GitHub Actions step summaries."""
    base_ref = data.get("base_ref", "unknown")
    changed_files = data.get("changed_files")
    if isinstance(changed_files, list):
        changed_count = len(changed_files)
    else:
        changed_count = data.get("changed_count", 0)

    selected_tests = data.get("selected_tests")
    if selected_tests is None:
        selected_tests = data.get("pytest_targets") or []
    tests_str = ", ".join(f"`{t}`" for t in selected_tests) if selected_tests else "(none)"

    fallback = (
        data["fallback_full_suite"]
        if "fallback_full_suite" in data
        else data.get("full_matrix_required", False)
    )

    lines = [
        "### Fractalpus CI-Local Summary",
        "",
        "| Field | Value |",
        "| --- | --- |",
        f"| Base ref | `{base_ref}` |",
        f"| Changed files | {changed_count} |",
        f"| Selected tests | {tests_str} |",
        f"| Fallback full suite | `{bool(fallback)}` |",
    ]
    if "elegance" in data and isinstance(data["elegance"], dict):
        el = data["elegance"]
        mode = "strict" if el.get("strict") else "warn"
        status = "OK" if el.get("ok") else "FAIL"
        lines.append(
            f"| Elegance ({mode}) | {status} (score={el.get('elegance_score')}, "
            f"files={el.get('files_checked')}, p1={el.get('p1_count')}, p2={el.get('p2_count')}) |"
        )
        if "delta_str" in el:
            base_score = el.get("baseline_score")
            base_label = str(base_score) if base_score is not None else "n/a"
            src = el.get("baseline_source", "")
            lines.extend(
                [
                    "",
                    "| Metric | Current | Baseline | Delta |",
                    "| --- | --- | --- | --- |",
                    f"| Elegance score | {el.get('elegance_score')} | {base_label} | `{el['delta_str']}` |",
                ]
            )
            if src:
                lines.append(f"\n_Baseline source: `{src}`_")
    if "run_tests" in data and isinstance(data["run_tests"], dict):
        rt = data["run_tests"]
        rt_total = rt.get("total", 0)
        rt_status = "SKIP" if rt_total == 0 else ("PASS" if rt.get("ok") else "FAIL")
        lines.append(
            f"| Changed unit tests | {rt_status} (total={rt_total}, "
            f"passed={rt.get('passed', 0)}, failed={rt.get('failed', 0)}, "
            f"timed_out={rt.get('timed_out', 0)}) |"
        )
    if "comparison" in data and isinstance(data["comparison"], dict):
        comp = data["comparison"]
        if comp.get("error"):
            lines.append(f"| Receipt comparison | ERROR ({comp['error']}) |")
        elif comp.get("regressed"):
            lines.append(f"| Receipt comparison | REGRESSED ({len(comp.get('regressions') or [])}) |")
        else:
            lines.append("| Receipt comparison | OK |")
    return "\n".join(lines) + "\n"


def build_json_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Build a compact, deterministic single-line JSON summary dict."""
    passed = bool(data.get("passed", data.get("status") in ("pass", "dry_run")))
    stages: list[dict[str, Any]] = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        exit_code = s["exit_code"] if "exit_code" in s else s.get("returncode")
        step_passed = (
            (exit_code == 0)
            if exit_code is not None
            else bool(s.get("passed", False))
        )
        stages.append(
            {
                "name": str(s.get("name", "")),
                "passed": step_passed,
                "exit_code": exit_code,
                "duration_seconds": round(float(s.get("duration_seconds", 0.0) or 0.0), 3),
            }
        )
    return {
        "schema_version": data.get("schema_version", _RECEIPT_SCHEMA_VERSION_DEFAULT),
        "passed": passed,
        "status": "pass" if passed else "fail",
        "total_duration_seconds": round(float(data.get("total_duration_seconds", 0.0) or 0.0), 3),
        "stages": stages,
    }


def format_compact_summary(receipt: dict[str, Any]) -> str:
    """Format a compact summary with aggregate stats, omitting command lines and passing step details."""
    if receipt.get("dry_run"):
        status = "DRY-RUN"
    elif receipt.get("passed", receipt.get("status") == "pass"):
        status = "PASS"
    else:
        status = "FAIL"

    base_ref = receipt.get("base_ref", "unknown")
    changed_files = receipt.get("changed_files")
    changed_count = (
        len(changed_files)
        if isinstance(changed_files, list)
        else int(receipt.get("changed_count", 0) or 0)
    )
    targets = receipt.get("pytest_targets")
    if targets is None:
        targets = receipt.get("selected_tests") or []
    targets_count = len(targets) if isinstance(targets, list) else 0
    total_dur = float(receipt.get("total_duration_seconds", 0.0) or 0.0)

    lines = [
        f"Fast Gate Local Summary ({status})",
        f"Base: {base_ref} | Changed: {changed_count} | Targets: {targets_count} | Duration: {total_dur:.3f}s",
    ]

    steps = [s for s in (receipt.get("steps") or []) if isinstance(s, dict)]
    dry_run_count = 0
    passed_count = 0
    failed_steps: list[dict[str, Any]] = []
    for step in steps:
        if step.get("dry_run"):
            dry_run_count += 1
        elif step.get("exit_code", 0 if step.get("passed") else 1) == 0:
            passed_count += 1
        else:
            failed_steps.append(step)

    failed_count = len(failed_steps)
    if dry_run_count:
        lines.append(
            f"Steps: {len(steps)} (DRY-RUN={dry_run_count}, PASS={passed_count}, FAIL={failed_count})"
        )
    else:
        lines.append(f"Steps: {len(steps)} (PASS={passed_count}, FAIL={failed_count})")

    if failed_steps:
        lines.append("Failed steps:")
        for step in failed_steps:
            name = step.get("name", "unknown")
            exit_code = step.get("exit_code", 1)
            dur = float(step.get("duration_seconds", 0.0) or 0.0)
            lines.append(f"  - {name}: exit={exit_code} ({dur:.3f}s)")

    return "\n".join(lines)


def format_table_summary(data: dict[str, Any]) -> str:
    """Render a compact aligned-column table summary for per-stage results."""
    rows: list[tuple[str, str, str, str]] = []
    for s in data.get("steps") or []:
        if not isinstance(s, dict):
            continue
        stage = str(s.get("name", ""))
        status = (
            "DRY-RUN"
            if s.get("dry_run")
            else ("PASS" if s.get("exit_code", 0 if s.get("passed") else 1) == 0 else "FAIL")
        )
        duration = f"{float(s.get('duration_seconds', 0.0) or 0.0):.3f}s"
        if "exit_code" in s and s["exit_code"] is not None:
            detail = f"exit={s['exit_code']}"
        elif "returncode" in s and s["returncode"] is not None:
            detail = f"rc={s['returncode']}"
        else:
            detail = "-"
        rows.append((stage, status, duration, detail))

    headers = ("STAGE", "STATUS", "DURATION", "DETAIL")
    overall = (
        "DRY-RUN"
        if data.get("dry_run")
        else ("PASS" if bool(data.get("passed", data.get("status") == "pass")) else "FAIL")
    )
    total_dur = float(data.get("total_duration_seconds", 0.0) or 0.0)

    if not rows:
        return f"(no stages)\nTotal: {overall} | {total_dur:.3f}s"

    widths = [max(len(headers[i]), *(len(r[i]) for r in rows)) for i in range(4)]
    fmt = f"{{:<{widths[0]}}}  {{:<{widths[1]}}}  {{:>{widths[2]}}}  {{:<{widths[3]}}}"
    lines = [
        fmt.format(*headers),
        "  ".join("-" * w for w in widths),
    ]
    for r in rows:
        lines.append(fmt.format(*r))
    lines.append(f"Total: {overall} | {total_dur:.3f}s")
    return "\n".join(lines)
