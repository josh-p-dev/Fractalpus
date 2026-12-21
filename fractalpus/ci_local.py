"""Local Fast Gate runner mirroring .github/workflows/ci.yml.

Pure Python 3.10+ stdlib, ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PCP_REGRESSION_TESTS = (
    "tests/test_research_and_planning.py",
    "tests/test_wave6_l3_config_pcp.py",
)


def parse_ci_workflow(ci_yml_path: Path) -> dict[str, Any]:
    """Parse .github/workflows/ci.yml (read-only) for fast-gate metadata."""
    if not ci_yml_path.is_file():
        return {"exists": False, "jobs": [], "default_pytest_targets": ["tests"]}

    text = ci_yml_path.read_text(encoding="utf-8", errors="replace")
    jobs: list[str] = []
    in_jobs = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped == "jobs:":
            in_jobs = True
            continue
        if in_jobs and line and not line.startswith(" "):
            break
        if in_jobs and line.startswith("  ") and not line.startswith("    ") and stripped.endswith(":"):
            jobs.append(stripped[:-1])

    return {
        "exists": True,
        "jobs": jobs,
        "default_pytest_targets": ["tests"],
    }


def _git_ref_exists(repo_root: Path, ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=False,
    )
    return proc.returncode == 0


def resolve_base_ref(repo_root: Path, requested_base: str) -> str:
    """Resolve base git ref with clean fallback if origin/main is absent."""
    candidates = [requested_base]
    for fallback in ("main", "HEAD~1", "HEAD"):
        if fallback not in candidates:
            candidates.append(fallback)
    for ref in candidates:
        if _git_ref_exists(repo_root, ref):
            return ref
    return requested_base


def collect_changed_files(repo_root: Path, base_ref: str) -> list[str]:
    """Collect changed files from base...HEAD, working-tree modified, and untracked."""
    commands = [
        ["git", "diff", "--name-only", f"{base_ref}...HEAD"],
        ["git", "diff", "--name-only"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ]
    seen: set[str] = set()
    changed: list[str] = []
    for cmd in commands:
        proc = subprocess.run(
            cmd,
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            continue
        for raw_line in proc.stdout.splitlines():
            norm = raw_line.strip().replace("\\", "/")
            if norm and norm not in seen:
                seen.add(norm)
                changed.append(norm)
    return changed


def _load_ci_router(repo_root: Path) -> Any:
    router_path = repo_root / "scripts" / "ci_router.py"
    spec = importlib.util.spec_from_file_location("fractalpus_ci_router", router_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load ci_router from {router_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _is_pcp_level_file(path_str: str) -> bool:
    norm = path_str.replace("\\", "/").lstrip("./")
    return norm.startswith("pcp/levels/") and norm.endswith(".md")


def select_tests_with_pcp_rule(
    repo_root: Path,
    changed_files: list[str],
    force_all: bool = False,
) -> dict[str, Any]:
    """Select impacted pytest targets using ci_router + PCP regression rule."""
    if force_all:
        return {
            "full_matrix_required": True,
            "reason": "--all specified; running full tests suite.",
            "changed_files": changed_files,
            "pytest_targets": ["tests"],
        }

    ci_router = _load_ci_router(repo_root)
    selection = ci_router.select_impacted_tests(repo_root, changed_files)
    targets: list[str] = list(selection.get("pytest_targets") or ["tests"])

    if any(_is_pcp_level_file(f) for f in changed_files) and targets != ["tests"]:
        target_set = set(targets)
        for pcp_test in PCP_REGRESSION_TESTS:
            target_set.add(pcp_test)
        targets = sorted(target_set)
        selection["pytest_targets"] = targets

    return selection


def has_xdist() -> bool:
    """Return True if pytest-xdist (xdist) is installed."""
    return importlib.util.find_spec("xdist") is not None


def build_fast_gate_steps(repo_root: Path, pytest_targets: list[str]) -> list[dict[str, Any]]:
    """Build the 6-step Fast gate command sequence."""
    py = sys.executable
    targets = pytest_targets or ["tests"]
    if len(targets) == 1 and (repo_root / targets[0]).is_file():
        pytest_cmd = [py, "-m", "pytest", "-q", targets[0]]
    elif has_xdist():
        pytest_cmd = [py, "-m", "pytest", "-n", "auto", "--dist", "loadfile", "-q", *targets]
    else:
        pytest_cmd = [py, "-m", "pytest", "-q", *targets]

    return [
        {"name": "public_hygiene", "command": [py, "-I", "scripts/check_public_hygiene.py"]},
        {"name": "org_bus_self_test", "command": [py, "-I", "scripts/org_bus.py", "--self-test"]},
        {"name": "gh_board_self_test", "command": [py, "-I", "scripts/gh_board.py", "--self-test"]},
        {
            "name": "guard_universal_safety_self_test",
            "command": [py, "-I", "hooks/guard_universal_safety.py", "--self-test"],
        },
        {
            "name": "borax_stub_audit",
            "command": [py, "-I", "scripts/borax_stub_audit.py", "--strict", "--fail-on-p0"],
        },
        {"name": "pytest", "command": pytest_cmd},
    ]


def run_fast_gate(
    repo_root: Path,
    base_ref: str = "origin/main",
    dry_run: bool = False,
    force_all: bool = False,
    *,
    elegance: bool = False,
    elegance_strict: bool = False,
) -> dict[str, Any]:
    """Run (or dry-run) the local Fast gate sequence and return a structured receipt."""
    workflow_meta = parse_ci_workflow(repo_root / ".github" / "workflows" / "ci.yml")
    resolved_base = resolve_base_ref(repo_root, base_ref)
    changed_files = collect_changed_files(repo_root, resolved_base)
    selection = select_tests_with_pcp_rule(repo_root, changed_files, force_all=force_all)
    pytest_targets: list[str] = list(selection.get("pytest_targets") or ["tests"])
    steps = build_fast_gate_steps(repo_root, pytest_targets)

    total_start = time.monotonic()
    step_results: list[dict[str, Any]] = []
    all_passed = True

    for step in steps:
        cmd: list[str] = step["command"]
        if dry_run:
            step_results.append(
                {
                    "name": step["name"],
                    "command": cmd,
                    "exit_code": 0,
                    "duration_seconds": 0.0,
                    "dry_run": True,
                }
            )
            continue

        t0 = time.monotonic()
        proc = subprocess.run(cmd, cwd=str(repo_root), check=False)
        elapsed = round(time.monotonic() - t0, 3)
        if proc.returncode != 0:
            all_passed = False
        step_results.append(
            {
                "name": step["name"],
                "command": cmd,
                "exit_code": proc.returncode,
                "duration_seconds": elapsed,
                "dry_run": False,
            }
        )

    elegance_summary: dict[str, Any] | None = None
    if elegance or elegance_strict:
        cmd = [sys.executable, "-m", "fractalpus.elegance_gate"]
        if elegance_strict:
            cmd.append("--strict")
        if dry_run:
            step_results.append(
                {
                    "name": "elegance_gate",
                    "command": cmd,
                    "exit_code": 0,
                    "duration_seconds": 0.0,
                    "dry_run": True,
                }
            )
        else:
            from fractalpus.elegance_gate import audit_changed_elegance

            t0 = time.monotonic()
            audit = audit_changed_elegance(repo_root, strict=elegance_strict)
            elapsed = round(time.monotonic() - t0, 3)
            ok = bool(audit.get("ok", True))
            exit_code = 0 if ok else 1
            if not ok:
                all_passed = False
            elegance_summary = {
                "elegance_score": audit.get("elegance_score", 100),
                "p1_count": audit.get("p1_count", 0),
                "p2_count": audit.get("p2_count", 0),
                "files_checked": len(audit.get("files", [])),
                "strict": elegance_strict,
                "ok": ok,
            }
            step_results.append(
                {
                    "name": "elegance_gate",
                    "command": cmd,
                    "exit_code": exit_code,
                    "duration_seconds": elapsed,
                    "dry_run": False,
                }
            )

    total_duration = round(time.monotonic() - total_start, 3)
    receipt: dict[str, Any] = {
        "repo_root": str(repo_root),
        "base_ref": resolved_base,
        "workflow": workflow_meta,
        "changed_files": changed_files,
        "pytest_targets": pytest_targets,
        "selection_reason": selection.get("reason", ""),
        "xdist_available": has_xdist(),
        "dry_run": dry_run,
        "passed": all_passed,
        "total_duration_seconds": total_duration,
        "steps": step_results,
    }
    if elegance_summary is not None:
        receipt["elegance"] = elegance_summary
    return receipt


def _format_human_summary(receipt: dict[str, Any]) -> str:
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
        lines.append(
            f"Elegance ({mode}): {status} | score={el.get('elegance_score')} | "
            f"files={el.get('files_checked')} | p1={el.get('p1_count')} | p2={el.get('p2_count')}"
        )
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
    return "\n".join(lines) + "\n"


def write_github_step_summary(summary_arg: str, markdown: str) -> bool:
    """Append Markdown summary to summary_arg or $GITHUB_STEP_SUMMARY, failing soft."""
    target = summary_arg or os.environ.get("GITHUB_STEP_SUMMARY", "")
    if not target:
        print(
            "Warning: --github-summary requested but neither PATH nor GITHUB_STEP_SUMMARY is set.",
            file=sys.stderr,
        )
        return False
    try:
        with Path(target).open("a", encoding="utf-8") as fh:
            fh.write(markdown.rstrip() + "\n")
    except OSError as exc:
        print(f"Warning: failed to write GitHub step summary to {target}: {exc}", file=sys.stderr)
        return False
    return True


def run_self_test() -> int:
    """Deterministic offline self-test."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_root = Path(tmp)
        (tmp_root / "tests").mkdir()
        (tmp_root / "scripts").mkdir()
        for t in PCP_REGRESSION_TESTS:
            (tmp_root / t).write_text("", encoding="utf-8")

        repo_root = Path(__file__).resolve().parent.parent
        sel = select_tests_with_pcp_rule(repo_root, ["pcp/levels/L0.md"])
        for pcp_test in PCP_REGRESSION_TESTS:
            assert pcp_test in sel["pytest_targets"], f"Missing PCP test {pcp_test}"

        steps = build_fast_gate_steps(repo_root, ["tests/test_research_and_planning.py"])
        assert len(steps) == 6, f"Expected 6 steps, got {len(steps)}"

        wf = parse_ci_workflow(repo_root / ".github" / "workflows" / "ci.yml")
        assert wf["exists"] is True, "Expected .github/workflows/ci.yml to exist"

    print("ci_local self-test: OK")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Fractalpus Fast gate locally.")
    parser.add_argument("--self-test", action="store_true", help="Run deterministic offline self-test.")
    parser.add_argument("--base", default="origin/main", help="Base git ref (default: origin/main).")
    parser.add_argument("--repo", default=".", help="Repository root path (default: .).")
    parser.add_argument("--dry-run", action="store_true", help="Print selected tests and commands without running.")
    parser.add_argument("--all", action="store_true", help="Force full tests suite.")
    parser.add_argument("--changed", action="store_true", help="Select affected tests via incremental AST import graph.")
    parser.add_argument("--elegance", action="store_true", help="Run AST elegance audit on changed Python files (warning-only).")
    parser.add_argument("--elegance-strict", action="store_true", help="Run AST elegance audit and fail the gate on P1 findings.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    parser.add_argument(
        "--github-summary",
        nargs="?",
        const="",
        default=None,
        metavar="PATH",
        help="Append Markdown summary to PATH (defaults to $GITHUB_STEP_SUMMARY when omitted).",
    )
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    repo_root = Path(args.repo).resolve()
    if args.changed:
        from fractalpus.incremental_ci import discover_changed_files, select_affected_tests

        resolved_base = resolve_base_ref(repo_root, args.base)
        changed = discover_changed_files(repo_root, resolved_base)
        selection = select_affected_tests(repo_root, changed, force_all=args.all)
        payload = {"repo_root": str(repo_root), "base_ref": resolved_base, **selection}
        if args.github_summary is not None:
            write_github_step_summary(args.github_summary, format_github_step_summary(payload))
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            print(f"Incremental CI Selector | Base ref: {resolved_base} | Changed: {len(changed)}")
            print(f"Fallback full suite: {selection['fallback_full_suite']}")
            print(f"Rationale: {selection['rationale']}")
            if selection["selected_tests"]:
                print("Selected tests:")
                for test_path in selection["selected_tests"]:
                    print(f"  - {test_path}")
            else:
                print("Selected tests: (none)")
        return 0

    receipt = run_fast_gate(
        repo_root=repo_root,
        base_ref=args.base,
        dry_run=args.dry_run,
        force_all=args.all,
        elegance=args.elegance,
        elegance_strict=args.elegance_strict,
    )
    if args.github_summary is not None:
        write_github_step_summary(args.github_summary, format_github_step_summary(receipt))
    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(_format_human_summary(receipt))

    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
