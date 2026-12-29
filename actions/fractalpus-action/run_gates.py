#!/usr/bin/env python3
"""Stdlib-only runner for the reusable Fractalpus Composite GitHub Action."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

MARKER = "<!-- fractalpus-gates-comment -->"
DEFAULT_GATES = "oss-shield,tdd-slop-guard,smartscripts-ci"


@dataclass
class GateResult:
    name: str
    status: str  # pass | review | block | skipped
    findings: int
    duration_s: float
    details: str


def _git_ref_exists(ref: str) -> bool:
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", ref],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return proc.returncode == 0


def resolve_diff_base(base_ref: str, head_sha: str) -> str:
    if base_ref:
        origin_ref = f"origin/{base_ref}"
        if _git_ref_exists(origin_ref):
            return origin_ref
    if _git_ref_exists("HEAD~1"):
        return "HEAD~1"
    return head_sha or "HEAD"


def _parse_json_output(raw: str) -> dict | None:
    text = raw.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        # Fallback if a tool emitted leading log lines before a JSON object.
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(text[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except json.JSONDecodeError:
                return None
        return None


def _with_pythonpath(action_root: Path) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    root_str = str(action_root)
    env["PYTHONPATH"] = f"{root_str}{os.pathsep}{existing}" if existing else root_str
    return env


def run_oss_shield(action_root: Path, base_ref: str, head_sha: str, fail_on: str) -> GateResult:
    script = action_root / "scripts" / "oss_shield_check.py"
    cmd = [
        sys.executable,
        "-I",
        str(script),
        "--repo",
        ".",
        "--base",
        base_ref,
        "--head",
        head_sha,
        "--json",
    ]
    if fail_on == "review":
        cmd.append("--fail-on-review")

    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    duration = time.monotonic() - t0

    data = _parse_json_output(proc.stdout)
    if data is None:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip().splitlines()[0]
        return GateResult("oss-shield", "block", 1, duration, f"Unexpected error: {detail[:120]}")

    verdict = str(data.get("verdict", "")).upper()
    findings = data.get("findings", [])
    sensitive_paths = data.get("sensitive_paths", [])
    findings_count = len(findings) if isinstance(findings, list) else 0
    sensitive_count = len(sensitive_paths) if isinstance(sensitive_paths, list) else 0

    if verdict == "BLOCK" or (verdict not in {"ALLOW", "REVIEW_REQUIRED"} and proc.returncode != 0):
        status = "block"
    elif verdict == "REVIEW_REQUIRED":
        status = "review"
    else:
        status = "pass"

    details = f"verdict={verdict or 'UNKNOWN'}"
    if sensitive_count:
        details += f", sensitive_paths={sensitive_count}"
    return GateResult("oss-shield", status, findings_count, duration, details)


def run_tdd_slop_guard(action_root: Path, base_ref: str, _head_sha: str, _fail_on: str) -> GateResult:
    cmd = [
        sys.executable,
        "-B",
        "-m",
        "fractalpus.anti_sandbag_auditor",
        "--repo",
        ".",
        "--tdd-slop-guard",
        "--strict",
        "--json",
        "--diff-base",
        base_ref,
    ]
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_with_pythonpath(action_root), check=False)
    duration = time.monotonic() - t0

    data = _parse_json_output(proc.stdout)
    if data is None:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip().splitlines()[0]
        return GateResult("tdd-slop-guard", "block", 1, duration, f"Unexpected error: {detail[:120]}")

    passed = bool(data.get("passed", False))
    summary = data.get("summary", {}) if isinstance(data.get("summary"), dict) else {}
    total_findings = int(summary.get("total_findings", 0) or 0)
    parse_errors = data.get("parse_errors", [])
    parse_error_count = len(parse_errors) if isinstance(parse_errors, list) else 0
    findings_count = total_findings + parse_error_count

    status = "pass" if passed and findings_count == 0 else "block"
    details = f"passed={str(passed).lower()}, total_findings={total_findings}, parse_errors={parse_error_count}"
    return GateResult("tdd-slop-guard", status, findings_count, duration, details)


def run_smartscripts_ci(action_root: Path, _base_ref: str, _head_sha: str, _fail_on: str) -> GateResult:
    store_dir = Path(".ops/smartscripts")
    if not store_dir.exists():
        return GateResult("smartscripts-ci", "skipped", 0, 0.0, "No .ops/smartscripts store found")

    cmd = [
        sys.executable,
        "-B",
        "-m",
        "fractalpus.smartscripts",
        "doctor",
        "--store-dir",
        ".ops/smartscripts",
        "--json",
    ]
    t0 = time.monotonic()
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_with_pythonpath(action_root), check=False)
    duration = time.monotonic() - t0

    data = _parse_json_output(proc.stdout)
    if data is None:
        detail = (proc.stderr or proc.stdout or f"exit code {proc.returncode}").strip().splitlines()[0]
        return GateResult("smartscripts-ci", "block", 1, duration, f"Unexpected error: {detail[:120]}")

    errors = data.get("errors", [])
    warnings = data.get("warnings", [])
    error_count = len(errors) if isinstance(errors, list) else 0
    warning_count = len(warnings) if isinstance(warnings, list) else 0
    findings_count = error_count + warning_count

    if error_count > 0:
        status = "block"
    elif warning_count > 0:
        status = "review"
    else:
        status = "pass"

    details = f"errors={error_count}, warnings={warning_count}"
    return GateResult("smartscripts-ci", status, findings_count, duration, details)


GATE_RUNNERS: dict[str, Callable[[Path, str, str, str], GateResult]] = {
    "oss-shield": run_oss_shield,
    "tdd-slop-guard": run_tdd_slop_guard,
    "smartscripts-ci": run_smartscripts_ci,
}


def compute_overall_status(results: list[GateResult]) -> str:
    statuses = {r.status for r in results}
    if "block" in statuses:
        return "block"
    if "review" in statuses:
        return "review"
    return "pass"


def _sanitize_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ").strip()


def build_markdown_summary(
    results: list[GateResult],
    overall_status: str,
    total_findings: int,
    event_name: str,
    base_ref: str,
    head_sha: str,
) -> str:
    lines = [
        MARKER,
        f"## Fractalpus Quality Gates: `{overall_status.upper()}`",
        "",
        f"- **Event:** `{event_name or 'unknown'}`",
        f"- **Diff:** `{base_ref}` -> `{head_sha[:12] if head_sha else 'HEAD'}`",
        f"- **Total findings:** `{total_findings}`",
        "",
        "| Gate | Status | Findings | Duration | Details |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for r in results:
        lines.append(
            f"| `{r.name}` | `{r.status}` | {r.findings} | {r.duration_s:.2f}s | {_sanitize_cell(r.details)} |"
        )
    lines.append("")
    return "\n".join(lines)


def _write_github_output(path_str: str, summary: str, status: str, findings_count: int) -> None:
    if not path_str:
        return
    clean_summary = summary.replace("\r", " ").replace("\n", " ")
    clean_status = status.replace("\r", "").replace("\n", "")
    with open(path_str, "a", encoding="utf-8") as fh:
        fh.write(f"summary={clean_summary}\n")
        fh.write(f"status={clean_status}\n")
        fh.write(f"findings-count={findings_count}\n")


def main() -> int:
    raw_gates = os.environ.get("INPUT_GATES", DEFAULT_GATES)
    fail_on = (os.environ.get("INPUT_FAIL_ON", "block") or "block").strip().lower()
    if fail_on not in {"block", "review"}:
        print(f"Error: invalid INPUT_FAIL_ON '{fail_on}' (expected 'block' or 'review').", file=sys.stderr)
        return 1

    action_path_env = os.environ.get("ACTION_PATH")
    action_path = Path(action_path_env).resolve() if action_path_env else Path(__file__).resolve().parent
    action_root = action_path.parents[1]

    base_ref_env = (os.environ.get("BASE_REF") or "").strip()
    head_sha = (os.environ.get("HEAD_SHA") or "HEAD").strip()
    event_name = (os.environ.get("EVENT_NAME") or "").strip()
    comment_file = (os.environ.get("COMMENT_FILE") or "").strip()
    step_summary_file = (os.environ.get("GITHUB_STEP_SUMMARY") or "").strip()
    github_output_file = (os.environ.get("GITHUB_OUTPUT") or "").strip()

    requested_gates = [g.strip().lower() for g in raw_gates.split(",") if g.strip()]
    if not requested_gates:
        print("Error: no gates requested via INPUT_GATES.", file=sys.stderr)
        return 1

    unknown = [g for g in requested_gates if g not in GATE_RUNNERS]
    if unknown:
        valid = ", ".join(GATE_RUNNERS.keys())
        print(f"Error: unknown gate(s): {', '.join(unknown)}. Valid gates: {valid}.", file=sys.stderr)
        return 1

    resolved_base = resolve_diff_base(base_ref_env, head_sha)

    results: list[GateResult] = []
    for gate_name in requested_gates:
        runner = GATE_RUNNERS[gate_name]
        results.append(runner(action_root, resolved_base, head_sha, fail_on))

    overall_status = compute_overall_status(results)
    total_findings = sum(r.findings for r in results)
    summary_line = f"status={overall_status}; findings={total_findings}; gates={len(results)}"

    markdown = build_markdown_summary(
        results=results,
        overall_status=overall_status,
        total_findings=total_findings,
        event_name=event_name,
        base_ref=resolved_base,
        head_sha=head_sha,
    )

    if comment_file:
        comment_path = Path(comment_file)
        comment_path.parent.mkdir(parents=True, exist_ok=True)
        comment_path.write_text(markdown, encoding="utf-8")

    if step_summary_file:
        with open(step_summary_file, "a", encoding="utf-8") as fh:
            fh.write(markdown + "\n")

    _write_github_output(github_output_file, summary_line, overall_status, total_findings)

    print(markdown)

    if overall_status == "block":
        return 1
    if fail_on == "review" and overall_status == "review":
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
