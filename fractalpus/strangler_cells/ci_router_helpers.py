# wiring-exempt: reason=statically_imported_by_scripts_ci_router_loaded_dynamically_by_ci_local expiry=2027-06-30
"""Pure, zero-circular-import helpers extracted from scripts/ci_router.py.

Part of HYP-7C (#9611 / Epic #9607) god-file strangler-fig decomposition.
Uses only Python 3.10+ stdlib at module load time to preserve cold-start latency.
"""

from __future__ import annotations

import logging
import re
import time
from typing import Any
from urllib.parse import urlparse

DEFAULT_EXCERPT_LINES = 25
DEFAULT_EXCERPT_MAX_CHARS = 1800
STRIKE_ESCALATION_THRESHOLD = 2

CI_FAILURE_CATEGORIES = (
    "flake_runner_latency",
    "public_hygiene",
    "borax_p0_stub",
    "python_unit_regression",
    "rust_compile_or_test",
    "dependency_env",
)

_PY_TRACEBACK_RE = re.compile(r'File "([^"]+\.py)", line (\d+)(?:, in ([A-Za-z_][A-Za-z0-9_]*))?')
_PYTEST_FAILED_RE = re.compile(r"FAILED\s+([^\s:]+\.py)::([^\s]+)")
_RUST_LOC_RE = re.compile(r"-->\s+([^\s:]+\.rs):(\d+):\d+")
_RUST_ERR_RE = re.compile(r"error\[(E\d+)\]:")
_RUST_TEST_FAIL_RE = re.compile(r"test\s+([A-Za-z0-9_:]+)\s+\.\.\.\s+FAILED")
_GENERIC_FILE_LINE_RE = re.compile(r"([A-Za-z0-9_./\\-]+\.(?:py|rs|toml|json|md|yml|yaml|ts|js)):(\d+)")

_BENCHMARK_CASES: list[tuple[str, str, str, str]] = [
    # (expected_category, check_name, conclusion, log_text)
    ("flake_runner_latency", "ci/test", "TIMED_OUT", "Error: The operation was canceled. TIMED_OUT waiting for runner."),
    ("flake_runner_latency", "ci/build", "FAILURE", "fatal: unable to access 'https://github.com/': OpenSSL SSL_read: Connection reset by peer"),
    ("flake_runner_latency", "ci/lint", "FAILURE", "HTTP 503 Service Unavailable - API rate limit exceeded on runner"),
    ("public_hygiene", "public-hygiene", "FAILURE", "python scripts/check_public_hygiene.py\nERROR: leaked username in docs/guide.md:14"),
    ("public_hygiene", "ci/hygiene", "FAILURE", "check_public_hygiene.py failed: leaked path /opt/runner/work/secret_dir in src/app.py:8"),
    ("public_hygiene", "ci/parity", "FAILURE", "Version/schema parity mismatch between package.json and fractalpus.config.json"),
    ("borax_p0_stub", "borax-audit", "FAILURE", "python scripts/borax_stub_audit.py\nP0 stub alarm in scripts/new_mod.py:42"),
    ("borax_p0_stub", "ci/unit", "FAILURE", 'File "scripts/engine.py", line 88, in run\n    raise NotImplementedError("TODO stub")'),
    ("borax_p0_stub", "ci/audit", "FAILURE", "borax_stub_audit.py: hollow/unwired module detected in scripts/router_v2.py:10"),
    ("python_unit_regression", "pytest", "FAILURE", "FAILED tests/test_ci_router.py::test_route_basic - AssertionError: assert 1 == 2"),
    ("python_unit_regression", "pytest", "FAILURE", 'Traceback (most recent call last):\n  File "scripts/ci_router.py", line 55, in foo\nImportError: cannot import name bar'),
    ("python_unit_regression", "pytest", "FAILURE", '  File "scripts/parser.py", line 12\n    def broken(:\nSyntaxError: invalid syntax'),
    ("rust_compile_or_test", "cargo-test", "FAILURE", "error[E0425]: cannot find value `x` in this scope\n --> src/main.rs:42:13"),
    ("rust_compile_or_test", "cargo-test", "FAILURE", "test engine::tests::test_parse ... FAILED\ncargo test exited with code 101"),
    ("rust_compile_or_test", "cargo-check", "FAILURE", "Running cargo check\nerror[E0308]: mismatched types\n --> crates/core/src/lib.rs:19:5"),
    ("dependency_env", "pytest", "FAILURE", "ModuleNotFoundError: No module named 'pydantic_core'"),
    ("dependency_env", "setup-env", "FAILURE", "uv pip install -r requirements.txt failed: Could not find a version that satisfies the requirement foo==9.9.9"),
    ("dependency_env", "node-build", "FAILURE", "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve dependency tree"),
]


def _norm_state(value: str | None) -> str:
    return (value or "").strip().upper()


def is_pr_merged(pr_data: dict[str, Any]) -> bool:
    """Return True if the PR payload represents a merged PR."""
    return _norm_state(pr_data.get("state")) == "MERGED"


def classify_checks(status_rollup: list[dict[str, Any]] | None) -> dict[str, list[dict[str, Any]]]:
    """Partition PR statusCheckRollup entries into passing, failing, and pending."""
    passing: list[dict[str, Any]] = []
    failing: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []

    for check in status_rollup or []:
        conclusion = _norm_state(check.get("conclusion"))
        state = _norm_state(check.get("state"))
        status = _norm_state(check.get("status"))

        if conclusion in {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED", "CANCELLED", "STARTUP_FAILURE"} or state in {
            "FAILURE",
            "ERROR",
        }:
            failing.append(check)
        elif conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"} or state == "SUCCESS":
            passing.append(check)
        elif status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"} or state == "PENDING" or not conclusion:
            pending.append(check)
        else:
            pending.append(check)

    return {"passing": passing, "failing": failing, "pending": pending}


def extract_failure_excerpt(
    log_text: str,
    max_lines: int = DEFAULT_EXCERPT_LINES,
    max_chars: int = DEFAULT_EXCERPT_MAX_CHARS,
) -> str:
    """Extract a compact, high-signal excerpt from failing job logs."""
    if not log_text:
        return "(no log output captured)"

    lines = [line.rstrip() for line in log_text.splitlines() if line.strip()]
    if not lines:
        return "(no log output captured)"

    error_markers = ("error", "fail", "exception", "traceback", "assertionerror", "fatal", "exit code")
    tail = lines[-max_lines:]
    highlighted = [line for line in lines if any(marker in line.lower() for marker in error_markers)]

    selected: list[str] = []
    seen: set[str] = set()
    for line in highlighted[-max_lines:] + tail:
        if line not in seen:
            selected.append(line)
            seen.add(line)

    excerpt = "\n".join(selected[-max_lines:])
    if len(excerpt) > max_chars:
        excerpt = excerpt[-max_chars:]
    return excerpt


def _extract_pinpoint(log_text: str) -> dict[str, Any]:
    """Extract file, line, symbol, and test_id from raw CI logs."""
    file_path: str | None = None
    line_num: int | None = None
    symbol: str | None = None
    test_id: str | None = None

    pytest_m = _PYTEST_FAILED_RE.search(log_text)
    if pytest_m:
        file_path = pytest_m.group(1)
        test_id = f"{pytest_m.group(1)}::{pytest_m.group(2)}"
        symbol = pytest_m.group(2).split("[")[0]

    tb_matches = _PY_TRACEBACK_RE.findall(log_text)
    if tb_matches:
        last_file, last_line, last_sym = tb_matches[-1]
        if not file_path:
            file_path = last_file
        line_num = int(last_line)
        if not symbol and last_sym:
            symbol = last_sym

    rust_loc = _RUST_LOC_RE.search(log_text)
    if rust_loc and not file_path:
        file_path = rust_loc.group(1)
        line_num = int(rust_loc.group(2))

    rust_test = _RUST_TEST_FAIL_RE.search(log_text)
    if rust_test and not test_id:
        test_id = rust_test.group(1)
        if not symbol:
            symbol = rust_test.group(1).split("::")[-1]

    if not file_path:
        gen_m = _GENERIC_FILE_LINE_RE.search(log_text)
        if gen_m:
            file_path = gen_m.group(1)
            line_num = int(gen_m.group(2))

    return {
        "file": file_path,
        "line": line_num,
        "symbol": symbol,
        "test_id": test_id,
    }


def _build_remediation(
    category: str,
    pinpoint: dict[str, Any],
    *,
    is_transient_dep: bool = False,
) -> dict[str, Any]:
    """Build structured remediation payload for a classified CI failure."""
    target_files: list[str] = []
    if pinpoint.get("file"):
        target_files.append(str(pinpoint["file"]))

    if category == "flake_runner_latency" or (category == "dependency_env" and is_transient_dep):
        action = "rerun_job"
        suggested_cmd = "gh run rerun <run_id> --failed"
        reason = (
            "Transient runner/network/rate-limit failure detected; rerun failed job."
            if category == "flake_runner_latency"
            else "Transient dependency fetch/registry hiccup detected; rerun failed job."
        )
    else:
        action = "launch_sniper"
        files_arg = " ".join(target_files) if target_files else "<target_files>"
        suggested_cmd = f"fractalpus bus launch-sniper --files {files_arg}"
        reason = f"Deterministic {category} failure requires targeted code/config fix."

    return {
        "action": action,
        "target_files": target_files,
        "suggested_cmd": suggested_cmd,
        "reason": reason,
    }


def _deterministic_classify(
    log_text: str,
    check_name: str = "",
    conclusion: str = "",
) -> tuple[str, float, bool]:
    """Classify CI failure deterministically into one of CI_FAILURE_CATEGORIES.

    Returns (category, confidence, is_transient_dep).
    """
    text = log_text or ""
    lower = text.lower()
    check_lower = (check_name or "").lower()
    conc_upper = _norm_state(conclusion)

    # 1. public_hygiene
    if (
        "check_public_hygiene.py" in lower
        or "public hygiene" in check_lower
        or "leaked path" in lower
        or "leaked username" in lower
        or "leaked secret" in lower
        or "version/schema parity" in lower
        or "schema parity mismatch" in lower
        or "hygiene violation" in lower
    ):
        return "public_hygiene", 0.96, False

    # 2. borax_p0_stub
    if (
        "borax_stub_audit.py" in lower
        or "borax" in check_lower
        or "notimplementederror" in lower
        or "hollow/unwired" in lower
        or "p0 stub" in lower
        or "p1 stub" in lower
        or re.search(r"\b(todo|fixme)\b.*stub", lower)
    ):
        return "borax_p0_stub", 0.95, False

    # 3. rust_compile_or_test
    if (
        _RUST_ERR_RE.search(text)
        or _RUST_TEST_FAIL_RE.search(text)
        or "cargo test" in lower
        or "cargo check" in lower
        or "rustc" in lower
        or (".rs:" in lower and "error" in lower)
    ):
        return "rust_compile_or_test", 0.95, False

    # 4. dependency_env
    if (
        "modulenotfounderror" in lower
        or "no module named" in lower
        or "could not find a version that satisfies" in lower
        or "uv pip" in lower and ("failed" in lower or "error" in lower)
        or "npm err!" in lower
        or "cargo" in lower and "failed to select a version" in lower
        or "command not found" in lower
        or "is not recognized as an internal or external command" in lower
    ):
        is_transient = any(
            tok in lower for tok in ("connection reset", "timed out", "502", "503", "504", "temporary failure")
        )
        return "dependency_env", 0.92, is_transient

    # 5. python_unit_regression
    if (
        _PYTEST_FAILED_RE.search(text)
        or "assertionerror" in lower
        or "importerror" in lower
        or "syntaxerror" in lower
        or ("traceback (most recent call last)" in lower and ".py" in lower)
        or ("pytest" in lower and "failed" in lower)
    ):
        return "python_unit_regression", 0.94, False

    # 6. flake_runner_latency
    if (
        conc_upper == "TIMED_OUT"
        or "timed out" in lower
        or "runner" in lower and "lost communication" in lower
        or "connection reset by peer" in lower
        or "api rate limit exceeded" in lower
        or "rate limit" in lower
        or re.search(r"\b50[234]\b", lower)
        or "the hosted runner encountered an error" in lower
    ):
        return "flake_runner_latency", 0.90, False

    # Fallback when ambiguous
    return "flake_runner_latency", 0.45, False


def classify_ci_failure(
    log_text: str,
    *,
    check_name: str = "",
    conclusion: str = "",
    live: bool = False,
) -> dict[str, Any]:
    """Classify a CI failure log into canonical categories with pinpoint & remediation."""
    category, confidence, is_transient_dep = _deterministic_classify(
        log_text, check_name=check_name, conclusion=conclusion
    )
    excerpt = extract_failure_excerpt(log_text)

    if live and confidence < 0.75:
        try:
            import jev_adapter  # type: ignore[import-not-found]

            prompt = (
                f"Classify CI failure into one of {CI_FAILURE_CATEGORIES}.\n"
                f"Check: {check_name}\nConclusion: {conclusion}\nExcerpt:\n{excerpt}"
            )
            resp = jev_adapter.ask_pack(prompt)
            if isinstance(resp, dict):
                cand = str(resp.get("category") or "").strip()
                if cand in CI_FAILURE_CATEGORIES:
                    category = cand
                    confidence = max(confidence, float(resp.get("confidence", 0.8)))
        except (ImportError, AttributeError, OSError, ValueError, TypeError, RuntimeError) as exc:
            logging.getLogger(__name__).debug("jev_adapter live classify skipped: %s", exc)

    pinpoint = _extract_pinpoint(log_text)
    remediation = _build_remediation(category, pinpoint, is_transient_dep=is_transient_dep)

    return {
        "category": category,
        "confidence": float(confidence),
        "pinpoint": pinpoint,
        "remediation": remediation,
        "excerpt": excerpt,
    }


def run_benchmark_triage() -> dict[str, Any]:
    """Run deterministic multi-category triage benchmark and return summary."""
    start = time.perf_counter()
    correct = 0
    results: list[dict[str, Any]] = []
    for expected, check_name, conclusion, log_text in _BENCHMARK_CASES:
        triage = classify_ci_failure(log_text, check_name=check_name, conclusion=conclusion, live=False)
        ok = triage["category"] == expected
        if ok:
            correct += 1
        results.append({"expected": expected, "actual": triage["category"], "ok": ok})
    elapsed = time.perf_counter() - start
    total = len(_BENCHMARK_CASES)
    accuracy = correct / total if total else 0.0
    return {
        "total": total,
        "correct": correct,
        "accuracy": round(accuracy, 4),
        "elapsed_seconds": round(elapsed, 6),
        "passed": elapsed < 5.0 and accuracy >= 0.90,
    }


def _check_name(check: dict[str, Any]) -> str:
    return str(check.get("name") or check.get("context") or check.get("workflowName") or "unknown-check")


def _extract_run_id(check: dict[str, Any]) -> str | None:
    details_url = str(check.get("detailsUrl") or check.get("targetUrl") or "")
    parts = [p for p in details_url.split("/") if p]
    if "runs" in parts:
        idx = parts.index("runs")
        if idx + 1 < len(parts) and parts[idx + 1].isdigit():
            return parts[idx + 1]
    run_id = check.get("runId") or check.get("databaseId")
    if run_id is not None and str(run_id).isdigit():
        return str(run_id)
    return None


def _attempt_fingerprint(check: dict[str, Any]) -> str:
    """Derive a stable attempt identity for a check run/execution."""
    raw_url = str(check.get("detailsUrl") or check.get("targetUrl") or "").strip()
    if raw_url:
        run_match = re.search(r"/runs/(\d+)", raw_url)
        job_match = re.search(r"/(?:jobs|job)/(\d+)", raw_url)
        if run_match and job_match:
            return f"run:{run_match.group(1)}:job:{job_match.group(1)}"
        if run_match:
            return f"run:{run_match.group(1)}"
        parsed = urlparse(raw_url)
        normalized = f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
        if parsed.query:
            normalized = f"{normalized}?{parsed.query}"
        if normalized:
            return normalized

    for key in ("runId", "databaseId", "id"):
        val = check.get(key)
        if val is not None and str(val).strip():
            return f"{key}:{str(val).strip()}"

    for key in ("startedAt", "completedAt"):
        val = check.get(key)
        if val is not None and str(val).strip():
            return f"{key}:{str(val).strip()}"

    return "unknown-attempt"


def format_wave_summary(report: dict[str, Any]) -> str:
    """Format a compact plain-text CI routing summary for a wave report."""
    wave = str(report.get("wave") or "unknown-wave")
    pr_results = report.get("pr_results") or []
    l1_routes = report.get("l1_routes") or []
    l0_wakes = report.get("l0_wakes") or []
    all_merged = bool(report.get("all_merged"))

    counts = {"merged": 0, "passing": 0, "pending": 0, "failing": 0}
    for item in pr_results:
        st = str(item.get("status") or "pending").lower()
        if st in counts:
            counts[st] += 1

    header = (
        f"wave={wave} total={len(pr_results)} "
        f"merged={counts['merged']} passing={counts['passing']} "
        f"pending={counts['pending']} failing={counts['failing']} "
        f"l1_routes={len(l1_routes)} l0_wakes={len(l0_wakes)} "
        f"all_merged={'true' if all_merged else 'false'}"
    )
    lines = [header]
    for item in pr_results:
        pr = item.get("pr")
        status = str(item.get("status") or "unknown")
        owner = str(item.get("owner_l1") or "")
        branch = str(item.get("branch") or "")
        parts = [f"  PR #{pr} [{status}]"]
        if owner:
            parts.append(f"owner={owner}")
        if branch:
            parts.append(f"branch={branch}")
        if status == "failing" and item.get("failing_count") is not None:
            parts.append(f"failing={item['failing_count']}")
        lines.append(" ".join(parts))
    for wake in l0_wakes:
        reason = str(wake.get("reason") or "unknown")
        if reason == "two_strike_escalation":
            lines.append(
                f"  WAKE [{reason}] PR #{wake.get('pr')} check={wake.get('check')} strikes={wake.get('strike_count')}"
            )
        else:
            lines.append(f"  WAKE [{reason}] wave={wake.get('wave', wave)}")
    return "\n".join(lines)


def filter_failures_only(report: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``report`` keeping only failing and pending PR results."""
    pr_results = report.get("pr_results") or []
    filtered = [
        item
        for item in pr_results
        if str(item.get("status") or "").strip().lower() in {"failing", "pending"}
    ]
    return {
        **report,
        "pr_results": filtered,
    }


def format_benchmark_triage_summary(summary: dict[str, Any]) -> str:
    """Format a compact single-line summary for --benchmark-triage."""
    passed = "true" if bool(summary.get("passed")) else "false"
    correct = summary.get("correct", 0)
    total = summary.get("total", 0)
    accuracy = summary.get("accuracy", 0.0)
    elapsed = summary.get("elapsed_seconds", 0.0)
    return (
        f"[ci_router:benchmark-triage] passed={passed} "
        f"correct={correct} total={total} accuracy={accuracy} "
        f"elapsed_seconds={elapsed}"
    )


def format_triage_log_summary(triage: dict[str, Any]) -> str:
    """Format a compact single-line summary for --triage-log."""
    category = str(triage.get("category") or "unknown")
    confidence = triage.get("confidence", 0.0)
    pinpoint = triage.get("pinpoint")
    parts = [
        f"[ci_router:triage-log] category={category}",
        f"confidence={confidence}",
    ]
    if pinpoint:
        pinpoint_text = " ".join(str(pinpoint).splitlines()).strip()
        if pinpoint_text:
            parts.append(f"pinpoint={pinpoint_text}")
    return " ".join(parts)


def format_select_tests_summary(result: dict[str, Any]) -> str:
    """Format a compact single-line summary for --select-tests."""
    full_matrix = "true" if bool(result.get("full_matrix_required")) else "false"
    native_interop = "true" if bool(result.get("native_interop_required")) else "false"
    packaging_changed = "true" if bool(result.get("packaging_changed")) else "false"
    ci_path = str(result.get("ci_path") or "")
    shards = result.get("shard_count")
    targets = list(result.get("pytest_targets") or [])
    changed = list(result.get("changed_files") or [])
    high_risk = list(result.get("high_risk_matches") or [])
    parts = [
        f"[ci_router:select-tests] full_matrix_required={full_matrix}",
        f"native_interop_required={native_interop}",
        f"packaging_changed={packaging_changed}",
        f"changed={len(changed)}",
        f"targets={len(targets)}",
        f"high_risk={len(high_risk)}",
    ]
    if ci_path:
        parts.append(f"ci_path={ci_path}")
    if shards is not None:
        parts.append(f"shards={shards}")
    if targets:
        parts.append(f"pytest_targets={','.join(str(t) for t in targets)}")
    return " ".join(parts)


def format_select_tests_github_summary(result: dict[str, Any]) -> str:
    """Format a compact Markdown table for ``GITHUB_STEP_SUMMARY``."""
    changed = list(result.get("changed_files") or [])
    reason = str(result.get("reason") or "").replace("|", "\\|").replace("\n", " ")
    return "\n".join(
        [
            "### CI Routing Summary",
            "",
            "| Field | Value |",
            "| --- | --- |",
            f"| `ci_path` | `{result.get('ci_path', '')}` |",
            f"| `full_matrix_required` | `{'true' if result.get('full_matrix_required') else 'false'}` |",
            f"| `native_interop_required` | `{'true' if result.get('native_interop_required') else 'false'}` |",
            f"| `packaging_changed` | `{'true' if result.get('packaging_changed') else 'false'}` |",
            f"| `shard_count` | `{result.get('shard_count', '')}` |",
            f"| `selected_test_count` | `{result.get('selected_test_count', len(result.get('pytest_targets') or []))}` |",
            f"| `changed_files` | `{len(changed)}` |",
            f"| `repo_graph_used` | `{'true' if result.get('repo_graph_used') else 'false'}` |",
            f"| `reason` | {reason} |",
            "",
        ]
    )


__all__ = [
    "CI_FAILURE_CATEGORIES",
    "DEFAULT_EXCERPT_LINES",
    "DEFAULT_EXCERPT_MAX_CHARS",
    "STRIKE_ESCALATION_THRESHOLD",
    "_BENCHMARK_CASES",
    "_GENERIC_FILE_LINE_RE",
    "_PYTEST_FAILED_RE",
    "_PY_TRACEBACK_RE",
    "_RUST_ERR_RE",
    "_RUST_LOC_RE",
    "_RUST_TEST_FAIL_RE",
    "_attempt_fingerprint",
    "_build_remediation",
    "_check_name",
    "_deterministic_classify",
    "_extract_pinpoint",
    "_extract_run_id",
    "_norm_state",
    "classify_checks",
    "classify_ci_failure",
    "extract_failure_excerpt",
    "filter_failures_only",
    "format_benchmark_triage_summary",
    "format_select_tests_github_summary",
    "format_select_tests_summary",
    "format_triage_log_summary",
    "format_wave_summary",
    "is_pr_merged",
    "run_benchmark_triage",
]
