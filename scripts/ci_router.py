#!/usr/bin/env python3
"""Single deterministic CI router for Fractalpus wave pull requests.

Stdlib-only helper for chief_of_staff:
- Maps wave PR numbers/branches to owning L1 slots (CLI args or JSON manifest).
- Fetches failing job logs ONLY when a check fails (never for passing/pending PRs).
- Extracts a compact failure excerpt and routes it to the owning L1 slot.
- Wakes L0 ONLY on:
  (a) wave merged (all wave PRs merged), OR
  (b) 2-strike escalation (same PR/check failing twice).
- Uses bounded subprocess timeouts on every ``gh`` invocation.
"""

from __future__ import annotations

import argparse
import ast
import atexit
import copy
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - Python 3.10 fail-closed fallback
    tomllib = None  # type: ignore[assignment]

DEFAULT_GH_TIMEOUT_SECONDS = 30
DEFAULT_EXCERPT_LINES = 25
DEFAULT_EXCERPT_MAX_CHARS = 1800
STRIKE_ESCALATION_THRESHOLD = 2

RunnerFn = Callable[[list[str], int], subprocess.CompletedProcess[str]]


def default_runner(cmd: list[str], timeout: int) -> subprocess.CompletedProcess[str]:
    """Run a subprocess command with a bounded timeout."""
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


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


CI_FAILURE_CATEGORIES = (
    "flake_runner_latency",
    "public_hygiene",
    "borax_p0_stub",
    "python_unit_regression",
    "rust_compile_or_test",
    "dependency_env",
)

_PY_TRACEBACK_RE = re.compile(r'File "([^"]+\.py)", line (\d+)(?:, in ([A-Za-z_][A-Za-z0-9_]*))?')
_PYTEST_FAILED_RE = re.compile(r'FAILED\s+([^\s:]+\.py)::([^\s]+)')
_RUST_LOC_RE = re.compile(r'-->\s+([^\s:]+\.rs):(\d+):\d+')
_RUST_ERR_RE = re.compile(r'error\[(E\d+)\]:')
_RUST_TEST_FAIL_RE = re.compile(r'test\s+([A-Za-z0-9_:]+)\s+\.\.\.\s+FAILED')
_GENERIC_FILE_LINE_RE = re.compile(r'([A-Za-z0-9_./\\-]+\.(?:py|rs|toml|json|md|yml|yaml|ts|js)):(\d+)')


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
        or re.search(r'\b(todo|fixme)\b.*stub', lower)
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
        or re.search(r'\b50[234]\b', lower)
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
        except Exception:
            pass

    pinpoint = _extract_pinpoint(log_text)
    remediation = _build_remediation(category, pinpoint, is_transient_dep=is_transient_dep)

    return {
        "category": category,
        "confidence": float(confidence),
        "pinpoint": pinpoint,
        "remediation": remediation,
        "excerpt": excerpt,
    }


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
    ("python_unit_regression", "pytest", "FAILURE", 'FAILED tests/test_ci_router.py::test_route_basic - AssertionError: assert 1 == 2'),
    ("python_unit_regression", "pytest", "FAILURE", 'Traceback (most recent call last):\n  File "scripts/ci_router.py", line 55, in foo\nImportError: cannot import name bar'),
    ("python_unit_regression", "pytest", "FAILURE", '  File "scripts/parser.py", line 12\n    def broken(:\nSyntaxError: invalid syntax'),
    ("rust_compile_or_test", "cargo-test", "FAILURE", "error[E0425]: cannot find value `x` in this scope\n --> src/main.rs:42:13"),
    ("rust_compile_or_test", "cargo-test", "FAILURE", "test engine::tests::test_parse ... FAILED\ncargo test exited with code 101"),
    ("rust_compile_or_test", "cargo-check", "FAILURE", "Running cargo check\nerror[E0308]: mismatched types\n --> crates/core/src/lib.rs:19:5"),
    ("dependency_env", "pytest", "FAILURE", "ModuleNotFoundError: No module named 'pydantic_core'"),
    ("dependency_env", "setup-env", "FAILURE", "uv pip install -r requirements.txt failed: Could not find a version that satisfies the requirement foo==9.9.9"),
    ("dependency_env", "node-build", "FAILURE", "npm ERR! code ERESOLVE\nnpm ERR! ERESOLVE unable to resolve dependency tree"),
]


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


def load_manifest(path: Path) -> dict[str, Any]:
    """Load a wave PR routing manifest from JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Manifest root must be a JSON object")
    return data


def load_state(path: Path | None) -> dict[str, Any]:
    """Load persisted failure-strike state, or return an empty default."""
    if path is None or not path.exists():
        return {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"strikes": {}, "seen_attempts": {}, "wave_merged_notified": False}
    data.setdefault("strikes", {})
    data.setdefault("seen_attempts", {})
    data.setdefault("wave_merged_notified", False)
    return data


@contextmanager
def _state_file_lock(
    path: Path,
    timeout_seconds: float = 5.0,
    stale_seconds: float = 30.0,
    poll_interval: float = 0.02,
) -> Iterator[None]:
    """Acquire a lightweight sibling lock file via O_CREAT | O_EXCL."""
    lock_path = path.with_name(f"{path.name}.lock")
    deadline = time.monotonic() + timeout_seconds
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode("ascii", errors="ignore"))
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_seconds:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for state lock: {lock_path}")
            time.sleep(poll_interval)
    try:
        yield
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def save_state(path: Path | None, state: dict[str, Any]) -> None:
    """Persist failure-strike state atomically with a sibling lock file."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(state, indent=2, sort_keys=True) + "\n"
    with _state_file_lock(path):
        fd, tmp_name = tempfile.mkstemp(
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            last_err: OSError | None = None
            for attempt in range(5):
                try:
                    os.replace(tmp_path, path)
                    last_err = None
                    break
                except (PermissionError, OSError) as exc:
                    last_err = exc
                    time.sleep(0.02 * (attempt + 1))
            if last_err is not None:
                raise last_err
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise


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


def fetch_pr_status(
    pr_number: int,
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Fetch PR state and statusCheckRollup via ``gh pr view`` with bounded timeout."""
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "number,state,headRefName,headRefOid,statusCheckRollup,url"]
    if repo:
        cmd.extend(["--repo", repo])
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gh pr view failed for PR #{pr_number}: {proc.stderr.strip() or proc.stdout.strip()}")
    return json.loads(proc.stdout)


def fetch_failing_log(
    run_id: str,
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> str:
    """Fetch failing job logs for a GitHub Actions run ID with bounded timeout."""
    cmd = ["gh", "run", "view", run_id, "--log-failed"]
    if repo:
        cmd.extend(["--repo", repo])
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        return f"(failed to fetch log for run {run_id}: {proc.stderr.strip() or 'non-zero exit'})"
    return proc.stdout


def route_wave_ci(
    manifest: dict[str, Any],
    state: dict[str, Any],
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Evaluate all wave PRs and produce deterministic L1/L0 routing decisions.

    Args:
        manifest: Mapping with ``wave`` (str) and ``prs`` (list of dicts with
            ``number``, ``owner_l1``, and optional ``branch``).
        state: Mutable strike-tracking state dict.
        repo: Optional ``owner/repo`` slug passed to ``gh``.
        timeout: Bounded subprocess timeout in seconds for each ``gh`` call.
        runner: Subprocess runner callable (injectable for unit tests).

    Returns:
        Structured report containing ``pr_results``, ``l1_routes``, and ``l0_wakes``.
    """
    wave = str(manifest.get("wave") or "unknown-wave")
    pr_entries = manifest.get("prs") or []
    strikes: dict[str, int] = state.setdefault("strikes", {})
    seen_attempts: dict[str, bool] = state.setdefault("seen_attempts", {})

    pr_results: list[dict[str, Any]] = []
    l1_routes: list[dict[str, Any]] = []
    l0_wakes: list[dict[str, Any]] = []

    merged_count = 0

    for entry in pr_entries:
        pr_number = int(entry["number"])
        owner_l1 = str(entry["owner_l1"])
        branch = str(entry.get("branch") or "")

        pr_data = fetch_pr_status(pr_number, repo=repo, timeout=timeout, runner=runner)
        if not branch:
            branch = str(pr_data.get("headRefName") or "")

        if is_pr_merged(pr_data):
            merged_count += 1
            pr_results.append(
                {
                    "pr": pr_number,
                    "branch": branch,
                    "owner_l1": owner_l1,
                    "status": "merged",
                    "logs_fetched": 0,
                }
            )
            continue

        buckets = classify_checks(pr_data.get("statusCheckRollup"))
        failing = buckets["failing"]
        pending = buckets["pending"]
        passing = buckets["passing"]

        if not failing:
            # Never fetch logs on passing or pending PRs.
            if pending:
                status = "pending"
            elif passing:
                status = "passing"
            else:
                status = "pending"
            pr_results.append(
                {
                    "pr": pr_number,
                    "branch": branch,
                    "owner_l1": owner_l1,
                    "status": status,
                    "passing_count": len(passing),
                    "pending_count": len(pending),
                    "logs_fetched": 0,
                }
            )
            continue

        head_sha = str(pr_data.get("headRefOid") or "")
        logs_fetched = 0
        for check in failing:
            check_name = _check_name(check)
            run_id = _extract_run_id(check)
            attempt_fingerprint = _attempt_fingerprint(check)
            attempt_key = f"pr:{pr_number}:sha:{head_sha}:check:{check_name}:attempt:{attempt_fingerprint}"
            strike_key = f"pr:{pr_number}:{check_name}"
            is_new_attempt = attempt_key not in seen_attempts
            if is_new_attempt:
                seen_attempts[attempt_key] = True
                strikes[strike_key] = int(strikes.get(strike_key, 0)) + 1
            strike_count = int(strikes.get(strike_key, 0))

            if run_id:
                raw_log = fetch_failing_log(run_id, repo=repo, timeout=timeout, runner=runner)
                logs_fetched += 1
            else:
                raw_log = str(check.get("output") or check.get("description") or "")

            excerpt = extract_failure_excerpt(raw_log)
            triage = classify_ci_failure(
                raw_log,
                check_name=check_name,
                conclusion=_norm_state(check.get("conclusion")),
            )
            route_payload = {
                "target": owner_l1,
                "wave": wave,
                "pr": pr_number,
                "branch": branch,
                "check": check_name,
                "run_id": run_id,
                "head_sha": head_sha,
                "attempt_fingerprint": attempt_fingerprint,
                "strike_count": strike_count,
                "excerpt": excerpt,
                "triage": triage,
            }
            l1_routes.append(route_payload)

            if is_new_attempt and strike_count >= STRIKE_ESCALATION_THRESHOLD:
                l0_wakes.append(
                    {
                        "reason": "two_strike_escalation",
                        "wave": wave,
                        "pr": pr_number,
                        "branch": branch,
                        "owner_l1": owner_l1,
                        "check": check_name,
                        "head_sha": head_sha,
                        "attempt_fingerprint": attempt_fingerprint,
                        "strike_count": strike_count,
                        "excerpt": excerpt,
                        "triage": triage,
                    }
                )

        pr_results.append(
            {
                "pr": pr_number,
                "branch": branch,
                "owner_l1": owner_l1,
                "status": "failing",
                "failing_count": len(failing),
                "logs_fetched": logs_fetched,
            }
        )

    all_merged = len(pr_entries) > 0 and merged_count == len(pr_entries)
    if all_merged and not state.get("wave_merged_notified"):
        state["wave_merged_notified"] = True
        l0_wakes.append(
            {
                "reason": "wave_merged",
                "wave": wave,
                "merged_count": merged_count,
                "total_prs": len(pr_entries),
            }
        )

    return {
        "wave": wave,
        "all_merged": all_merged,
        "pr_results": pr_results,
        "l1_routes": l1_routes,
        "l0_wakes": l0_wakes,
    }


_HIGH_RISK_EXACT = {
    "scripts/live_activation_verify.py",
    "fractalpus/__init__.py",
    "fractalpus/cli.py",
    "fractalpus/_paths.py",
    "fractalpus/incremental_ci.py",
    "fractalpus/ci_local.py",
}
_HIGH_RISK_PREFIXES = (
    "hooks/",
    "scripts/org_bus",
    ".github/workflows/",
)
_IMMUTABLE_RAIL_EXACT = frozenset(
    {
        "fractalpus/eval_firewall.py",
        "fractalpus/holdout_gate.py",
        "benchmarks/frontier_holdout_pack.json",
        "AGENTS.md",
        ".ops/fractalpus.json",
        "hooks.json",
        "pytest.ini",
        "setup.cfg",
    }
)
_CONFIG_SCHEMA_FILES = frozenset(
    {
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
    }
)
_WAVE_SNAPSHOT_TEST_RE = re.compile(r"^test_(?:w\d+|wave\d+|s\d+)_", re.IGNORECASE)
_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent


def _discover_tests(
    repo_root: Path,
    *,
    keywords: tuple[str, ...] = (),
    exact_names: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Dynamically discover matching test files under ``repo_root / 'tests'``.

    Skips ``tests/fixtures/`` and wave-snapshot test files matching
    ``^test_(w\\d+|wave\\d+|s\\d+)_`` (case-insensitive). Returns sorted
    repo-relative POSIX paths.
    """
    tests_dir = repo_root / "tests"
    if not tests_dir.is_dir():
        return ()
    kw_lower = tuple(k.lower() for k in keywords if k)
    exact_lower = {e.lower() for e in exact_names if e}
    matched: list[str] = []
    for path in tests_dir.rglob("*.py"):
        if not path.is_file():
            continue
        try:
            rel = path.relative_to(repo_root).as_posix()
        except ValueError:
            continue
        if rel.startswith("tests/fixtures/"):
            continue
        name = path.name
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        if _WAVE_SNAPSHOT_TEST_RE.match(name):
            continue
        stem_lower = path.stem.lower()
        if name.lower() in exact_lower or (kw_lower and any(k in stem_lower for k in kw_lower)):
            matched.append(rel)
    return tuple(sorted(set(matched)))


_CORE_SAFETY_KEYWORDS: tuple[str, ...] = (
    "no_sys_path",
    "no_bare_scripts",
    "packaging_and_hygiene",
    "hook_contract_parity",
    "ops_config_override",
    "truth_privacy_hygiene",
    "wheel_smoke",
    "config_and_cli",
    "config_validation",
)
_SECURITY_RAILS_EXTRA_KEYWORDS: tuple[str, ...] = (
    "oss_shield",
    "immutable_rails",
    "rsi_spine_and_rails",
    "eval_firewall",
    "anti_sandbag",
    "guard_parity",
)
_SECURITY_RAILS_KEYWORDS: tuple[str, ...] = (
    *_CORE_SAFETY_KEYWORDS,
    *_SECURITY_RAILS_EXTRA_KEYWORDS,
)
_FAST_PATH_CONFIG_SCHEMA_KEYWORDS: tuple[str, ...] = (
    "config_validation",
    "config_and_cli",
    "ops_config_override",
    "mutable_model_bans",
    "gear_shifting",
    "worktree_config",
    "packaging_and_hygiene",
    "anti_sandbag",
)
_FAST_PATH_TEMPLATES_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_PACKAGING_METADATA_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "onboarding",
)
_FAST_PATH_DOCS_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_VERSION_METADATA_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "release_parity",
    "svg_readme_showcase",
)
_FAST_PATH_SKILLS_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_RULES_KEYWORDS: tuple[str, ...] = (
    "packaging_and_hygiene",
    "svg_readme_showcase",
    "onboarding",
)
_FAST_PATH_PCP_KEYWORDS: tuple[str, ...] = (
    "pcp",
    "research_and_planning",
    "packaging_and_hygiene",
    "svg_readme_showcase",
)

CORE_SAFETY_PACK: tuple[str, ...] = _discover_tests(_DEFAULT_REPO_ROOT, keywords=_CORE_SAFETY_KEYWORDS)
SECURITY_RAILS_PACK: tuple[str, ...] = _discover_tests(_DEFAULT_REPO_ROOT, keywords=_SECURITY_RAILS_KEYWORDS)
ALWAYS_ON_INVARIANT_TESTS: tuple[str, ...] = CORE_SAFETY_PACK
_SECURITY_RAIL_KEYWORDS = ("safety_rails", "banned_models", "oss_shield")
_FAST_PATH_CONFIG_SCHEMA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_CONFIG_SCHEMA_KEYWORDS
)
_FAST_PATH_TEMPLATES_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_TEMPLATES_KEYWORDS
)
_IMMUTABLE_RAIL_PREFIXES = (
    "hooks/",
    "schemas/",
    ".github/workflows/",
    "fractalpus/rsi/",
)
_NATIVE_BRIDGE_TRIGGER_PREFIXES = (
    "fractalpus-native/",
    "fractalpus/native_cutover/",
    "skills/blood/",
)
_NATIVE_BRIDGE_TRIGGER_EXACT = frozenset(
    {
        "fractalpus/native_blood_runner.py",
        "hooks/native_hook_shim.py",
        "scripts/dual_mode_dispatch.py",
        ".github/workflows/blood-ci.yml",
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        "pcp/roles/blood_worker.md",
        "pcp/roles/registry.json",
        "scripts/pcp_engine.py",
        "fractalpus/bus_cells/_shared.py",
        "tests/test_r50_native_blood_runner.py",
        "tests/test_r53_2_unified_native_blood_binary.py",
        "tests/test_bb6_native_security_concurrency_interop.py",
    }
)
_NATIVE_BRIDGE_TEST_TARGETS = (
    "tests/test_r50_native_blood_runner.py",
    "tests/test_r53_2_unified_native_blood_binary.py",
    "tests/test_bb6_native_security_concurrency_interop.py",
)
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
SCOPED_SINGLE_SHARD_MAX_TESTS = 25

_PYPROJECT_SAFE_PROJECT_KEYS = frozenset(
    {"version", "description", "keywords", "classifiers", "readme"}
)
_PLUGIN_JSON_SAFE_TOP_KEYS = frozenset(
    {"version", "description", "homepage", "repository", "keywords", "author", "displayName"}
)

_PACKAGING_METADATA_FILES = {
    "pyproject.toml",
    "plugin.json",
    "CHANGELOG.md",
}
_PACKAGING_METADATA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_PACKAGING_METADATA_KEYWORDS
)
_FAST_PATH_DOCS_FILES = frozenset({"README.md", "llms.txt", "CHANGELOG.md"})
_FAST_PATH_DOCS_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_DOCS_KEYWORDS
)
_FAST_PATH_VERSION_METADATA_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_VERSION_METADATA_KEYWORDS
)
_FAST_PATH_SKILLS_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_SKILLS_KEYWORDS
)
_FAST_PATH_RULES_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_RULES_KEYWORDS
)
_FAST_PATH_PCP_TESTS: tuple[str, ...] = _discover_tests(
    _DEFAULT_REPO_ROOT, keywords=_FAST_PATH_PCP_KEYWORDS
)
_DOCS_ASSET_PREFIXES = ("docs/", "assets/", "skills/", "pcp/", "rules/", "templates/")
_REPO_GRAPH_IGNORED_DIRS = frozenset(
    {".git", ".ops", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache"}
)

_EXT_TO_ECOSYSTEM: dict[str, str] = {
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".rs": "rust",
    ".go": "go",
    ".java": "java",
    ".kt": "java",
    ".kts": "java",
    ".c": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".h": "cpp",
    ".hpp": "cpp",
}
_MANIFEST_TO_ECOSYSTEM: dict[str, str] = {
    "package.json": "javascript",
    "package-lock.json": "javascript",
    "pnpm-lock.yaml": "javascript",
    "pnpm-workspace.yaml": "javascript",
    "yarn.lock": "javascript",
    "bun.lock": "javascript",
    "bun.lockb": "javascript",
    "tsconfig.json": "typescript",
    "Cargo.toml": "rust",
    "Cargo.lock": "rust",
    "go.mod": "go",
    "go.sum": "go",
    "go.work": "go",
    "pom.xml": "java",
    "build.gradle": "java",
    "build.gradle.kts": "java",
    "CMakeLists.txt": "cpp",
}
_ECOSYSTEM_DEFAULT_TEST_CMD: dict[str, str] = {
    "typescript": "npm test",
    "javascript": "npm test",
    "rust": "cargo test",
    "go": "go test ./...",
    "java": "mvn -B test",
    "cpp": "ctest --test-dir build --output-on-failure",
}
_ECOSYSTEM_CMD_TOKENS: dict[str, tuple[str, ...]] = {
    "typescript": ("npm", "pnpm", "yarn", "bun", "vitest", "jest", "tsc"),
    "javascript": ("npm", "pnpm", "yarn", "bun", "vitest", "jest", "node --test"),
    "rust": ("cargo",),
    "go": ("go ", "go\t"),
    "java": ("mvn", "gradle", "./gradlew"),
    "cpp": ("ctest", "cmake"),
}


def _normalize_repo_path(path_str: str) -> str:
    p = path_str.strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p.lstrip("/")


def _glob_match_path(path: str, pattern: str) -> bool:
    """Pure stdlib path glob matcher supporting *, ?, **, **/, and /**."""
    norm_path = _normalize_repo_path(path)
    norm_pat = _normalize_repo_path(pattern)
    if not norm_pat:
        return False
    parts: list[str] = ["^"]
    i = 0
    n = len(norm_pat)
    while i < n:
        if norm_pat.startswith("**/", i):
            parts.append("(?:.*/)?")
            i += 3
        elif norm_pat.startswith("/**", i):
            parts.append("(?:/.*)?")
            i += 3
        elif norm_pat.startswith("**", i):
            parts.append(".*")
            i += 2
        elif norm_pat[i] == "*":
            parts.append("[^/]*")
            i += 1
        elif norm_pat[i] == "?":
            parts.append("[^/]")
            i += 1
        else:
            parts.append(re.escape(norm_pat[i]))
            i += 1
    parts.append("$")
    rx = "".join(parts)
    if "/" not in norm_pat:
        basename = norm_path.rsplit("/", 1)[-1]
        return bool(re.match(rx, norm_path) or re.match(rx, basename))
    return bool(re.match(rx, norm_path))


def _load_repo_config(repo_root: Path) -> dict[str, Any]:
    """Load merged repo config (.ops/fractalpus.json with .ops/fractalpus.local.json override)."""
    merged: dict[str, Any] = {}
    for cfg_path in (
        repo_root / ".ops" / "fractalpus.json",
        repo_root / ".ops" / "fractalpus.local.json",
    ):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            for key, value in data.items():
                if isinstance(value, dict) and isinstance(merged.get(key), dict):
                    merged[key] = {**merged[key], **value}
                else:
                    merged[key] = value
    return merged


def _load_high_risk_globs(repo_config: dict[str, Any]) -> list[str]:
    """Return configured merge_train.high_risk_globs strings, if any."""
    mt = repo_config.get("merge_train")
    if not isinstance(mt, dict):
        return []
    raw_globs = mt.get("high_risk_globs")
    if not isinstance(raw_globs, (list, tuple)):
        return []
    return [g.strip() for g in raw_globs if isinstance(g, str) and g.strip()]


def _is_full_suite_env_enabled() -> tuple[bool, str | None]:
    """Return ``(enabled, raw_value)`` for the ``FRACTALPUS_CI_FULL`` kill switch."""
    raw = os.environ.get("FRACTALPUS_CI_FULL")
    if raw is None:
        return False, None
    val = str(raw).strip()
    if val.lower() in _TRUTHY_ENV_VALUES:
        return True, val
    return False, None


_FULL_CI_BODY_LINE_RE = re.compile(r"^\s*\[full-ci\]\s*$", re.IGNORECASE | re.MULTILINE)


def _is_full_ci_marker_enabled() -> tuple[bool, str | None]:
    """Return ``(enabled, source_env)`` when PR/commit/event env vars require 4-shard ``full_matrix``."""
    for env_name in ("PR_TITLE", "HEAD_COMMIT_MSG"):
        raw = os.environ.get(env_name)
        if raw and "[full-ci]" in raw.lower():
            return True, env_name
    pr_body = os.environ.get("PR_BODY")
    if pr_body and _FULL_CI_BODY_LINE_RE.search(pr_body):
        return True, "PR_BODY"
    pr_labels = os.environ.get("PR_LABELS")
    if pr_labels:
        low_labels = pr_labels.lower()
        if "[full-ci]" in low_labels or '"full-ci"' in low_labels or low_labels.strip() == "full-ci":
            return True, "PR_LABELS"
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    ref = os.environ.get("GITHUB_REF", "").strip()
    if event_name == "schedule":
        return True, "GITHUB_EVENT_NAME=schedule"
    if event_name == "push" and ref == "refs/heads/main":
        return True, "GITHUB_REF=refs/heads/main"
    if ref.startswith("refs/tags/v"):
        return True, f"GITHUB_REF={ref}"
    return False, None


def _is_security_rail_path(posix_path: str) -> bool:
    """Return True if path touches a security rail (`safety_rails`, `banned_models`, `oss_shield`) or immutable rail."""
    low = posix_path.lower()
    if any(kw in low for kw in _SECURITY_RAIL_KEYWORDS):
        return True
    return _is_immutable_rail_path(posix_path)


def _is_safe_config_schema_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``fractalpus.config.json`` does not weaken safety rails or model bans.

    Fails closed (returns False) on git diff/show errors, JSON parse errors, removed/flipped
    ``safety_rails`` entries, weakened ``forbidden_path_patterns`` or ``max_staged_blob_mb``,
    or removed entries from ``banned_models.universal_substrings`` / ``child_only_substrings``.
    """
    if not base_ref or not head_ref:
        return True
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:fractalpus.config.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:fractalpus.config.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_cfg = json.loads(base_proc.stdout)
        head_cfg = json.loads(head_proc.stdout)
        if not isinstance(base_cfg, dict) or not isinstance(head_cfg, dict):
            return False

        base_safety = base_cfg.get("safety_rails")
        if isinstance(base_safety, dict):
            head_safety = head_cfg.get("safety_rails")
            if not isinstance(head_safety, dict):
                return False
            for key, base_val in base_safety.items():
                if key not in head_safety:
                    return False
                head_val = head_safety[key]
                if isinstance(base_val, bool):
                    if base_val is True and head_val is not True:
                        return False
                elif key == "forbidden_path_patterns" and isinstance(base_val, list):
                    if not isinstance(head_val, list):
                        return False
                    base_set = {str(x) for x in base_val}
                    head_set = {str(x) for x in head_val}
                    if not base_set.issubset(head_set):
                        return False
                elif (
                    key == "max_staged_blob_mb"
                    and isinstance(base_val, (int, float))
                    and not isinstance(base_val, bool)
                ):
                    if (
                        not isinstance(head_val, (int, float))
                        or isinstance(head_val, bool)
                        or head_val > base_val
                    ):
                        return False

        base_banned = base_cfg.get("banned_models")
        if isinstance(base_banned, dict):
            head_banned = head_cfg.get("banned_models")
            if not isinstance(head_banned, dict):
                return False
            for subkey in ("universal_substrings", "child_only_substrings"):
                base_list = base_banned.get(subkey)
                if isinstance(base_list, list):
                    head_list = head_banned.get(subkey)
                    if not isinstance(head_list, list):
                        return False
                    base_tokens = {str(x).strip().lower() for x in base_list if str(x).strip()}
                    head_tokens = {str(x).strip().lower() for x in head_list if str(x).strip()}
                    if not base_tokens.issubset(head_tokens):
                        return False

        return True
    except Exception:
        return False


def _is_conftest_path(posix_path: str) -> bool:
    return posix_path.rsplit("/", 1)[-1] == "conftest.py"


def _is_immutable_rail_path(posix_path: str) -> bool:
    """Return True if path touches an immutable rail file, prefix, lockfile, or requirements file."""
    if posix_path in _IMMUTABLE_RAIL_EXACT:
        return True
    if any(posix_path.startswith(prefix) for prefix in _IMMUTABLE_RAIL_PREFIXES):
        return True
    basename = posix_path.rsplit("/", 1)[-1]
    if basename.startswith("requirements") and basename.endswith(".txt"):
        return True
    if basename.endswith(".lock"):
        return True
    return False


_PACKAGING_EXACT_FILES = frozenset(
    {
        "pyproject.toml",
        "MANIFEST.in",
        "plugin.json",
        "hooks.json",
        "scripts/wheel_smoke_gate.py",
        "fractalpus/_build_backend.py",
        "fractalpus/local_self_upgrade.py",
        "fractalpus/release_train.py",
        "fractalpus/__init__.py",
    }
)
_PASSIVE_DOCS_ROOT_EXACT = frozenset(
    {
        "readme.md",
        "changelog.md",
        "contributing.md",
        "security.md",
        "code_of_conduct.md",
        "llms.txt",
    }
)
_WHEEL_SMOKE_TEST_PATH = "tests/test_wheel_smoke_gate.py"
_RELEASE_AND_LIVING_DOCS_TESTS = frozenset(
    {
        "tests/test_release_parity_workflow.py",
        "tests/test_packaging_and_hygiene.py",
        "tests/test_exorcise_presets_and_living_docs_ssot.py",
    }
)
_RELEASE_AND_LIVING_DOCS_EXACT = frozenset(
    {
        "pyproject.toml",
        "plugin.json",
        "scripts/sync_living_docs.py",
        "scripts/check_release_parity.py",
    }
)


def _is_release_or_living_docs_path(posix_path: str) -> bool:
    """Return True if path touches release/living-docs/version files."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if norm in _RELEASE_AND_LIVING_DOCS_EXACT or norm in _FAST_PATH_DOCS_FILES:
        return True
    return norm.startswith("docs/")


def _is_markdown_governance_doc(posix_path: str) -> bool:
    """Return True if path is a markdown governance/skills/PCP doc."""
    norm = _normalize_repo_path(posix_path)
    return norm.endswith(".md") and norm.startswith(("rules/", "skills/", "pcp/"))


def _is_explicit_pr_ci_event() -> bool:
    """Return True only when GITHUB_EVENT_NAME is explicitly a pull_request event."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    return event_name in {"pull_request", "pull_request_target"}


def _is_non_pr_ci_event() -> bool:
    """Return True when GITHUB_EVENT_NAME is explicitly set to a non-PR event."""
    event_name = os.environ.get("GITHUB_EVENT_NAME", "").strip().lower()
    return bool(event_name and event_name not in {"pull_request", "pull_request_target"})


def _is_pure_docs_only_path(posix_path: str) -> bool:
    """Return True iff path is genuinely passive prose eligible for docs_only fast path.

    Strictly allowlists root prose files (README.md, CHANGELOG.md, CONTRIBUTING.md,
    SECURITY.md, CODE_OF_CONDUCT.md, llms.txt, LICENSE*.txt/LICENSE*.md) and
    docs/**/*.md or docs/**/*.txt. Never matches operational Markdown under rules/,
    pcp/, skills/, AGENTS.md, or arbitrary paths.
    """
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    lower = norm.lower()
    basename = lower.rsplit("/", 1)[-1]
    if "/" not in lower:
        is_allowed_root_license = basename.startswith("license") and (
            basename.endswith(".txt") or basename.endswith(".md")
        )
        if lower not in _PASSIVE_DOCS_ROOT_EXACT and not is_allowed_root_license:
            return False
    elif lower.startswith("docs/"):
        if not (basename.endswith(".md") or basename.endswith(".txt")):
            return False
    else:
        return False
    if _is_security_rail_path(norm) or _is_high_risk_path(norm) or _needs_native_bridge_tests([norm]):
        return False
    return True


def _is_direct_pr_docs_only_path(posix_path: str) -> bool:
    """Return True iff path is passive docs for direct-PR fast path."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if _is_pure_docs_only_path(norm):
        return True
    lower = norm.lower()
    return lower.startswith(".github/") and not lower.startswith(".github/workflows/") and lower.endswith(".md")


def select_direct_pr_targets(repo_root: Path, changed_files: list[str] | tuple[str, ...]) -> dict[str, Any]:
    """Select only direct pytest targets for a PR with zero transitive AST fan-out.

    Returns a single-shard routing dict:
    - If ``changed_files`` is non-empty and every normalized path is passive docs,
      returns ``ci_path="docs_only"`` and empty ``pytest_targets`` / ``smoke_imports``.
    - Otherwise collects only directly changed ``tests/*.py`` files (excluding
      ``tests/fixtures/``) and direct stem-matched ``tests/test_<stem>.py`` files
      for changed non-test ``.py`` files that exist on disk. If no direct tests
      match, populates ``smoke_imports`` with the changed non-test ``.py`` files
      that exist on disk.
    """
    norm_files = sorted({p for raw in changed_files if (p := _normalize_repo_path(raw))})
    if norm_files and all(_is_direct_pr_docs_only_path(p) for p in norm_files):
        return {
            "ci_path": "docs_only",
            "full_matrix_required": False,
            "native_interop_required": False,
            "packaging_changed": False,
            "pytest_targets": [],
            "selected_tests": [],
            "selected_test_count": 0,
            "shard_count": 1,
            "shard_matrix": "[1]",
            "smoke_imports": [],
        }

    targets: set[str] = set()
    non_test_py: set[str] = set()
    for p in norm_files:
        if not p.endswith(".py"):
            continue
        full_path = repo_root / p
        if p.startswith("tests/"):
            if not p.startswith("tests/fixtures/") and full_path.is_file():
                targets.add(p)
        else:
            if full_path.is_file():
                non_test_py.add(p)
            stem = Path(p).stem
            if stem and not stem.startswith("__"):
                candidate = f"tests/test_{stem}.py"
                if (repo_root / candidate).is_file():
                    targets.add(candidate)

    sorted_targets = sorted(targets)
    smoke_imports = sorted(non_test_py) if not sorted_targets else []
    return {
        "ci_path": "direct_pr",
        "full_matrix_required": False,
        "native_interop_required": False,
        "packaging_changed": False,
        "pytest_targets": sorted_targets,
        "selected_tests": sorted_targets,
        "selected_test_count": len(sorted_targets),
        "shard_count": 1,
        "shard_matrix": "[1]",
        "smoke_imports": smoke_imports,
    }


def _is_packaging_path(posix_path: str) -> bool:
    """Return True if path affects wheel/package build, install, or release workflows."""
    norm = _normalize_repo_path(posix_path)
    if not norm:
        return False
    if norm in _PACKAGING_EXACT_FILES:
        return True
    if norm.startswith(".github/workflows/"):
        return True
    if "/" not in norm and norm.startswith("install."):
        return True
    if norm.startswith("scripts/") and "packaging" in norm.rsplit("/", 1)[-1]:
        return True
    return False


def _compute_packaging_changed(
    changed_files: list[str],
    *,
    full_matrix_required: bool,
) -> bool:
    """Return True when wheel smoke packaging verification is required."""
    if _is_non_pr_ci_event() or full_matrix_required:
        return True
    return any(_is_packaging_path(p) for p in changed_files)


def _is_high_risk_path(posix_path: str, configured_globs: list[str] | None = None) -> bool:
    if posix_path in _HIGH_RISK_EXACT:
        return True
    if any(posix_path.startswith(prefix) for prefix in _HIGH_RISK_PREFIXES):
        return True
    if _is_immutable_rail_path(posix_path):
        return True
    if configured_globs:
        return any(_glob_match_path(posix_path, pat) for pat in configured_globs)
    return False


def _is_version_only_pyproject_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``pyproject.toml`` changed only safe metadata fields under ``[project]``."""
    if not base_ref or not head_ref or tomllib is None:
        return False
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:pyproject.toml"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:pyproject.toml"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_data = tomllib.loads(base_proc.stdout)
        head_data = tomllib.loads(head_proc.stdout)
        if not isinstance(base_data, dict) or not isinstance(head_data, dict):
            return False
        base_stripped = copy.deepcopy(base_data)
        head_stripped = copy.deepcopy(head_data)
        if isinstance(base_stripped.get("project"), dict):
            for key in _PYPROJECT_SAFE_PROJECT_KEYS:
                base_stripped["project"].pop(key, None)
        if isinstance(head_stripped.get("project"), dict):
            for key in _PYPROJECT_SAFE_PROJECT_KEYS:
                head_stripped["project"].pop(key, None)
        return base_stripped == head_stripped
    except Exception:
        return False


def _is_version_only_plugin_json_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff ``plugin.json`` changed only safe top-level metadata keys."""
    if not base_ref or not head_ref:
        return False
    try:
        base_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{base_ref}:plugin.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        head_proc = runner(
            ["git", "-C", str(repo_root), "show", f"{head_ref}:plugin.json"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        if base_proc.returncode != 0 or head_proc.returncode != 0:
            return False
        base_data = json.loads(base_proc.stdout)
        head_data = json.loads(head_proc.stdout)
        if not isinstance(base_data, dict) or not isinstance(head_data, dict):
            return False
        base_stripped = copy.deepcopy(base_data)
        head_stripped = copy.deepcopy(head_data)
        for key in _PLUGIN_JSON_SAFE_TOP_KEYS:
            base_stripped.pop(key, None)
            head_stripped.pop(key, None)
        return base_stripped == head_stripped
    except Exception:
        return False


def _fast_path_targets_for_file(
    posix_path: str,
    version_only_set: set[str],
    repo_root: Path | None = None,
) -> tuple[str, ...] | None:
    """Return targeted fast-path tests for a docs/asset/rules/pcp/templates/config/version-only file, or None."""
    keywords: tuple[str, ...] | None = None
    fallback: tuple[str, ...] | None = None
    if posix_path in version_only_set:
        keywords = _FAST_PATH_VERSION_METADATA_KEYWORDS
        fallback = _FAST_PATH_VERSION_METADATA_TESTS
    elif posix_path in _CONFIG_SCHEMA_FILES:
        keywords = _FAST_PATH_CONFIG_SCHEMA_KEYWORDS
        fallback = _FAST_PATH_CONFIG_SCHEMA_TESTS
    elif posix_path in _FAST_PATH_DOCS_FILES or posix_path.startswith(("docs/", "assets/")):
        keywords = _FAST_PATH_DOCS_KEYWORDS
        fallback = _FAST_PATH_DOCS_TESTS
    elif posix_path.startswith("skills/"):
        keywords = _FAST_PATH_SKILLS_KEYWORDS
        fallback = _FAST_PATH_SKILLS_TESTS
    elif posix_path.startswith("rules/"):
        keywords = _FAST_PATH_RULES_KEYWORDS
        fallback = _FAST_PATH_RULES_TESTS
    elif posix_path.startswith("pcp/"):
        keywords = _FAST_PATH_PCP_KEYWORDS
        fallback = _FAST_PATH_PCP_TESTS
    elif posix_path.startswith("templates/"):
        keywords = _FAST_PATH_TEMPLATES_KEYWORDS
        fallback = _FAST_PATH_TEMPLATES_TESTS
    if keywords is None:
        return None
    if repo_root is not None:
        return _discover_tests(repo_root, keywords=keywords)
    return fallback


def _shard_policy(ci_path: str, selected_test_count: int) -> tuple[int, str]:
    """Return ``(shard_count, shard_matrix)`` for a given routing path and test count.

    4-shard full_matrix is strictly reserved for explicit ``[full-ci]``, ``push`` to ``main``,
    ``schedule``, and ``v*`` release tags. PR fast paths parallelize across 2-4 shards
    whenever ``selected_test_count > 8`` so scoped selections finish in ~30-45s.
    """
    if ci_path == "full_matrix":
        return 4, "[1,2,3,4]"
    if selected_test_count > 8:
        shards = min(4, max(1, (selected_test_count + 7) // 8))
        matrix = "[" + ",".join(str(i) for i in range(1, shards + 1)) + "]"
        return shards, matrix
    return 1, "[1]"


def _select_direct_pr_tests(
    root: Path,
    changed_files: list[str],
    inc_result: dict[str, Any],
    fast_targets: set[str],
    all_targets: set[str],
) -> set[str]:
    """Tighten PR ``ast_scoped`` selection to direct affected tests (no transitive explosion).

    Keeps:
    - Changed ``tests/*.py`` files that exist on disk.
    - ``fast_targets`` (explicit config/schema/metadata fast-path targets).
    - Direct 1-hop tests from ``incremental_ci`` (non-transitive selection reasons).
    - Direct stem-matched test files for changed non-test modules.
    """
    direct: set[str] = set(fast_targets)
    changed_stems: set[str] = set()
    for rel in changed_files:
        if rel.startswith("tests/") and rel.endswith(".py") and (root / rel).is_file():
            direct.add(rel)
        elif rel.endswith(".py"):
            stem = Path(rel).stem.lower()
            if stem and stem != "__init__":
                changed_stems.add(stem)

    selection_reasons = inc_result.get("selection_reasons")
    if isinstance(selection_reasons, dict):
        for test_path, reasons in selection_reasons.items():
            if test_path not in all_targets:
                continue
            reason_list = [str(r).lower() for r in (reasons or ())]
            if any(
                r.startswith(("direct", "changed", "asset_rule:", "stem", "explicit"))
                for r in reason_list
            ) and not all("transitive" in r for r in reason_list):
                direct.add(test_path)

    if changed_stems:
        for test_path in all_targets:
            t_stem = Path(test_path).stem.lower()
            if any(stem in t_stem for stem in changed_stems):
                direct.add(test_path)

    return {t for t in direct if (root / t).is_file()}


def _detect_file_ecosystem(posix_path: str) -> str | None:
    basename = posix_path.rsplit("/", 1)[-1]
    if basename in _MANIFEST_TO_ECOSYSTEM:
        return _MANIFEST_TO_ECOSYSTEM[basename]
    if basename.startswith("tsconfig.") and basename.endswith(".json"):
        return "typescript"
    suffix = Path(basename).suffix.lower()
    return _EXT_TO_ECOSYSTEM.get(suffix)


def _match_package_for_path(posix_path: str, packages: list[dict[str, Any]]) -> dict[str, Any] | None:
    best: dict[str, Any] | None = None
    best_len = -1
    for pkg in packages:
        raw_pkg_path = pkg.get("path")
        if not isinstance(raw_pkg_path, str):
            continue
        pkg_path = _normalize_repo_path(raw_pkg_path).rstrip("/")
        if not pkg_path:
            continue
        if posix_path == pkg_path or posix_path.startswith(f"{pkg_path}/"):
            if len(pkg_path) > best_len:
                best = pkg
                best_len = len(pkg_path)
    return best


def _route_polyglot_changes(
    normalized_files: list[str],
    repo_config: dict[str, Any],
) -> tuple[list[str], list[str], list[str], dict[str, list[str]], bool]:
    """Analyze changed files for non-Python ecosystems and package-scoped checks.

    Returns ``(ecosystems, impacted_packages, polyglot_commands, ecosystem_checks, has_python_changes)``.
    """
    repo_profile = repo_config.get("repo_profile") if isinstance(repo_config.get("repo_profile"), dict) else {}
    raw_packages = repo_profile.get("packages") if isinstance(repo_profile.get("packages"), list) else []
    packages = [p for p in raw_packages if isinstance(p, dict)]
    cmds_section = repo_profile.get("commands") if isinstance(repo_profile.get("commands"), dict) else {}
    profile_test_cmds = [
        c.strip() for c in (cmds_section.get("test") or []) if isinstance(c, str) and c.strip()
    ]

    non_py_ecosystems: set[str] = set()
    impacted_packages: set[str] = set()
    polyglot_commands: set[str] = set()
    ecosystem_checks: dict[str, set[str]] = {}
    covered_unmatched_ecosystems: set[str] = set()
    has_python_changes = False

    for path_str in normalized_files:
        basename = path_str.rsplit("/", 1)[-1]
        is_py_file = path_str.endswith(".py") or basename == "pyproject.toml"
        if is_py_file:
            has_python_changes = True

        file_eco = _detect_file_ecosystem(path_str)
        pkg = _match_package_for_path(path_str, packages)
        if pkg is not None:
            pkg_path = _normalize_repo_path(str(pkg.get("path") or "")).rstrip("/")
            pkg_lang = str(pkg.get("language") or "").strip().lower()
            pkg_test_cmd = str(pkg.get("test_cmd") or "").strip()
            eco = file_eco or pkg_lang
            if eco and eco != "python":
                # Prefer the package's declared language (e.g. typescript over generic package.json -> javascript)
                if pkg_lang and pkg_lang != "python" and (file_eco in (None, "javascript")):
                    eco = pkg_lang
                non_py_ecosystems.add(eco)
                if pkg_path:
                    impacted_packages.add(pkg_path)
                if pkg_test_cmd:
                    polyglot_commands.add(pkg_test_cmd)
                    ecosystem_checks.setdefault(eco, set()).add(pkg_test_cmd)
                    covered_unmatched_ecosystems.add(eco)
            elif pkg_lang == "python" and is_py_file and pkg_path:
                impacted_packages.add(pkg_path)
                if pkg_test_cmd:
                    ecosystem_checks.setdefault("python", set()).add(pkg_test_cmd)
            continue

        if file_eco is not None:
            non_py_ecosystems.add(file_eco)

    # For non-Python ecosystems without a matched package test_cmd, fall back to
    # repo_profile.commands.test entries matching that ecosystem, else a standard default.
    for eco in sorted(non_py_ecosystems):
        if eco in ecosystem_checks:
            continue
        tokens = _ECOSYSTEM_CMD_TOKENS.get(eco, ())
        matched_cmds = [c for c in profile_test_cmds if any(tok in c.lower() for tok in tokens)]
        if matched_cmds:
            for cmd in matched_cmds:
                polyglot_commands.add(cmd)
                ecosystem_checks.setdefault(eco, set()).add(cmd)
        elif eco in _ECOSYSTEM_DEFAULT_TEST_CMD and eco not in covered_unmatched_ecosystems:
            default_cmd = _ECOSYSTEM_DEFAULT_TEST_CMD[eco]
            polyglot_commands.add(default_cmd)
            ecosystem_checks.setdefault(eco, set()).add(default_cmd)

    # If mixed Python + non-Python changes occurred and Python had package-scoped commands,
    # include them in polyglot_commands so callers receive the complete cross-ecosystem list.
    if non_py_ecosystems and has_python_changes:
        for cmd in ecosystem_checks.get("python", set()):
            polyglot_commands.add(cmd)

    sorted_eco_checks = {eco: sorted(cmds) for eco, cmds in sorted(ecosystem_checks.items())}
    return (
        sorted(non_py_ecosystems),
        sorted(impacted_packages),
        sorted(polyglot_commands),
        sorted_eco_checks,
        has_python_changes,
    )


_INCREMENTAL_CI_FILE_CACHE: dict[Path, tuple[int, int, Any]] = {}
_REPO_GRAPH_FILE_CACHE: dict[Path, tuple[int, int, Any]] = {}
_REPO_GRAPH_TEMP_DIRS: dict[str, Path] = {}
_REPO_GRAPH_INSTANCE_CACHE: dict[str, tuple[Any, tuple[tuple[str, int, int], ...], Any]] = {}
_REPO_GRAPH_QUERY_CACHE: dict[
    tuple[str, tuple[tuple[str, int, int], ...], tuple[str, ...]],
    tuple[list[str], list[str]],
] = {}


def _cleanup_repo_graph_resources() -> None:
    for _rg_mod, _fp, graph in list(_REPO_GRAPH_INSTANCE_CACHE.values()):
        try:
            graph.close()
        except Exception:
            pass
    _REPO_GRAPH_INSTANCE_CACHE.clear()
    for tmp_dir in list(_REPO_GRAPH_TEMP_DIRS.values()):
        shutil.rmtree(tmp_dir, ignore_errors=True)
    _REPO_GRAPH_TEMP_DIRS.clear()


atexit.register(_cleanup_repo_graph_resources)


def _load_repo_graph_from_file(rg_path: Path) -> Any:
    """Load ``repo_graph.py`` directly from disk with stat-validated caching."""
    resolved = rg_path.resolve()
    st = resolved.stat()
    mod_name = f"_fractalpus_repo_graph_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"

    cached = _REPO_GRAPH_FILE_CACHE.get(resolved)
    if cached is not None:
        cached_mtime_ns, cached_size, cached_mod = cached
        cached_file = getattr(cached_mod, "__file__", None)
        if (
            cached_mtime_ns == st.st_mtime_ns
            and cached_size == st.st_size
            and sys.modules.get(mod_name) is cached_mod
            and cached_file is not None
            and Path(cached_file).resolve() == resolved
        ):
            return cached_mod

    spec = importlib.util.spec_from_file_location(mod_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load repo_graph from {resolved}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        _REPO_GRAPH_FILE_CACHE.pop(resolved, None)
        raise
    _REPO_GRAPH_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, mod)
    return mod


def _load_repo_graph(repo_root: Path) -> Any:
    """Load ``scripts/repo_graph.py`` with strict worktree-first precedence."""
    wt_path = Path(repo_root).resolve() / "scripts" / "repo_graph.py"
    if wt_path.is_file():
        return _load_repo_graph_from_file(wt_path)

    sibling_path = Path(__file__).resolve().parent / "repo_graph.py"
    if sibling_path.is_file():
        return _load_repo_graph_from_file(sibling_path)

    import repo_graph as mod  # type: ignore[import-not-found]
    return mod


def _repo_py_fingerprint(repo_root: Path) -> tuple[tuple[str, int, int], ...]:
    """Return sorted ``(rel_path, mtime_ns, size)`` fingerprint for Python files under ``repo_root``."""
    entries: list[tuple[str, int, int]] = []
    if not repo_root.is_dir():
        return ()
    for dirpath, dirnames, filenames in os.walk(repo_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _REPO_GRAPH_IGNORED_DIRS)
        base = Path(dirpath)
        for fname in filenames:
            if not fname.endswith(".py"):
                continue
            full = base / fname
            try:
                st = full.stat()
                rel = full.relative_to(repo_root).as_posix()
            except (OSError, ValueError):
                continue
            entries.append((rel, st.st_mtime_ns, st.st_size))
    entries.sort()
    return tuple(entries)


def _is_repo_graph_test_file(repo_root: Path, rel_path: str) -> bool:
    norm = _normalize_repo_path(rel_path)
    if not norm.startswith("tests/") or not norm.endswith(".py"):
        return False
    if norm.startswith("tests/fixtures/"):
        return False
    basename = norm.rsplit("/", 1)[-1]
    if not (basename.startswith("test_") or basename.endswith("_test.py")):
        return False
    return (repo_root / norm).is_file()


def _extract_impact_tests_result(rg_res: Any) -> tuple[set[str], list[str]]:
    """Normalize ``RepoGraph.impact_tests(...)`` return value into ``(raw_tests, parse_errors)``."""
    raw_tests: set[str] = set()
    parse_errors: list[str] = []
    if isinstance(rg_res, dict):
        raw_errors = rg_res.get("parse_errors")
        if isinstance(raw_errors, dict):
            parse_errors.extend(str(k) for k in sorted(raw_errors.keys()))
        elif isinstance(raw_errors, (list, tuple, set)):
            parse_errors.extend(str(e) for e in raw_errors)
        for key in ("impacted_tests", "tests", "impact_tests", "selected_tests", "files"):
            if key in rg_res:
                for item in rg_res.get(key) or ():
                    raw_tests.add(str(item))
                break
    else:
        for item in rg_res or ():
            raw_tests.add(str(item))
    return raw_tests, parse_errors


# incremental_ci already handles transitive Python imports; RepoGraph at max_depth=1
# adds direct AST call-site & dynamic-loader precision without exploding through hub CLI modules.
_REPO_GRAPH_IMPACT_MAX_DEPTH = 1


def _run_graph_impact_query(graph: Any, changed_py: list[str]) -> tuple[set[str], list[str]]:
    if hasattr(graph, "impact_tests"):
        return _extract_impact_tests_result(
            graph.impact_tests(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH)
        )
    raw_tests = {
        str(item)
        for item in (graph.impact(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH) or ())
    }
    return raw_tests, []


def _query_repo_graph_tests(
    repo_root: Path,
    changed_py: list[str],
) -> tuple[list[str], list[str]]:
    """Query ``RepoGraph`` for impacted test files using an in-process fingerprint cache.

    Returns ``(sorted_test_files, parse_errors)``. Raises on graph/loader errors so callers fail closed.
    """
    resolved_root = repo_root.resolve()
    root_key = str(resolved_root)
    # Always resolve the loader first so tests monkeypatching _load_repo_graph trigger fail-closed.
    rg_mod = _load_repo_graph(resolved_root)
    rg_cls = rg_mod.RepoGraph
    fingerprint = _repo_py_fingerprint(resolved_root)
    query_key = (root_key, fingerprint, tuple(sorted(set(changed_py))))

    cached = _REPO_GRAPH_QUERY_CACHE.get(query_key)
    if cached is not None:
        return list(cached[0]), list(cached[1])

    persist = (resolved_root / ".ops" / "cache").is_dir()

    if hasattr(rg_cls, "fast_impact_tests"):
        raw_tests, parse_errors = _extract_impact_tests_result(
            rg_cls.fast_impact_tests(
                resolved_root,
                changed_py,
                max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH,
            )
        )
    elif hasattr(rg_cls, "open_for_impact"):
        if persist:
            with rg_cls.open_for_impact(resolved_root, persist=True) as graph:
                raw_tests, parse_errors = _run_graph_impact_query(graph, changed_py)
        else:
            cached_entry = _REPO_GRAPH_INSTANCE_CACHE.get(root_key)
            graph: Any = None
            if cached_entry is not None and cached_entry[0] is rg_mod:
                _prev_mod, prev_fp, prev_graph = cached_entry
                graph = prev_graph
                if prev_fp != fingerprint:
                    prev_map = {rel: (mtime, sz) for rel, mtime, sz in prev_fp}
                    cur_map = {rel: (mtime, sz) for rel, mtime, sz in fingerprint}
                    delta = [
                        rel
                        for rel in (set(prev_map) | set(cur_map))
                        if prev_map.get(rel) != cur_map.get(rel)
                    ]
                    if len(delta) > 50:
                        graph.build(resolved_root)
                    elif delta:
                        graph.update_incremental(delta, repo_root=resolved_root)
                    _REPO_GRAPH_INSTANCE_CACHE[root_key] = (rg_mod, fingerprint, graph)
            else:
                if cached_entry is not None:
                    try:
                        cached_entry[2].close()
                    except Exception:
                        pass
                graph = rg_cls.open_for_impact(resolved_root, persist=False)
                _REPO_GRAPH_INSTANCE_CACHE[root_key] = (rg_mod, fingerprint, graph)
            raw_tests, parse_errors = _run_graph_impact_query(graph, changed_py)
    else:
        if persist:
            graph = rg_cls.for_repo(resolved_root)
        else:
            tmp_dir = _REPO_GRAPH_TEMP_DIRS.get(root_key)
            if tmp_dir is None or not tmp_dir.is_dir():
                tmp_dir = Path(tempfile.mkdtemp(prefix="fractalpus_rg_"))
                _REPO_GRAPH_TEMP_DIRS[root_key] = tmp_dir
            graph = rg_cls(db_path=tmp_dir / "code_graph.db", repo_root=resolved_root)
        with graph:
            if not graph.is_build_complete():
                graph.build(resolved_root)
            else:
                disk_mtimes: dict[str, int] = {
                    str(row[0]): int(row[1])
                    for row in graph._conn.execute("SELECT rel_path, mtime_ns FROM files").fetchall()
                }
                cur_mtimes: dict[str, int] = {rel: mtime for rel, mtime, _sz in fingerprint}
                delta = [
                    rel
                    for rel in (set(disk_mtimes) | set(cur_mtimes))
                    if disk_mtimes.get(rel) != cur_mtimes.get(rel)
                ]
                if delta:
                    if len(delta) > 50:
                        graph.build(resolved_root)
                    else:
                        graph.update_incremental(delta, repo_root=resolved_root)
            raw_tests = {
                str(item)
                for item in (graph.impact(changed_py, max_depth=_REPO_GRAPH_IMPACT_MAX_DEPTH) or ())
            }
            parse_errors = []

    filtered_tests = sorted(
        {_normalize_repo_path(t) for t in raw_tests if _is_repo_graph_test_file(resolved_root, t)}
    )
    if not parse_errors:
        _REPO_GRAPH_QUERY_CACHE[query_key] = (list(filtered_tests), [])
    return filtered_tests, parse_errors


def _load_incremental_ci_from_file(inc_path: Path) -> Any:
    """Load ``incremental_ci.py`` directly from disk with stat-validated caching."""
    resolved = inc_path.resolve()
    st = resolved.stat()
    mod_name = f"_fractalpus_inc_ci_{hashlib.sha256(str(resolved).encode('utf-8')).hexdigest()[:12]}"

    cached = _INCREMENTAL_CI_FILE_CACHE.get(resolved)
    if cached is not None:
        cached_mtime_ns, cached_size, cached_mod = cached
        cached_file = getattr(cached_mod, "__file__", None)
        if (
            cached_mtime_ns == st.st_mtime_ns
            and cached_size == st.st_size
            and sys.modules.get(mod_name) is cached_mod
            and cached_file is not None
            and Path(cached_file).resolve() == resolved
        ):
            return cached_mod

    spec = importlib.util.spec_from_file_location(mod_name, resolved)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load incremental_ci from {resolved}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(mod_name, None)
        _INCREMENTAL_CI_FILE_CACHE.pop(resolved, None)
        raise
    _INCREMENTAL_CI_FILE_CACHE[resolved] = (st.st_mtime_ns, st.st_size, mod)
    return mod


def _load_incremental_ci(repo_root: Path) -> Any:
    """Load ``fractalpus.incremental_ci`` with strict worktree-first precedence."""
    wt_path = Path(repo_root).resolve() / "fractalpus" / "incremental_ci.py"
    if wt_path.is_file():
        return _load_incremental_ci_from_file(wt_path)

    sibling_path = Path(__file__).resolve().parent.parent / "fractalpus" / "incremental_ci.py"
    if sibling_path.is_file():
        return _load_incremental_ci_from_file(sibling_path)

    from fractalpus import incremental_ci as mod  # type: ignore[import-not-found]
    return mod


def _receipt_fields_from_inc(inc_result: dict[str, Any] | None) -> dict[str, Any]:
    """Extract Receipt v2.0 fields from an incremental_ci selection result."""
    res = inc_result or {}
    return {
        "schema_version": res.get("schema_version"),
        "selected_tests": list(res.get("selected_tests") or []),
        "total_tests": res.get("total_tests"),
        "selection_ratio": res.get("selection_ratio"),
        "full_suite": bool(res.get("full_suite", res.get("fallback_full_suite", False))),
        "fail_closed_reason": res.get("fail_closed_reason"),
        "kill_switch_active": res.get("kill_switch_active"),
        "selection_reasons": res.get("selection_reasons"),
        "graph_hash": res.get("graph_hash"),
        "cache_key": res.get("cache_key"),
        "cache_hit": res.get("cache_hit"),
        "deleted_tests": list(res.get("deleted_tests") or []),
    }


def _build_selection_result(
    *,
    ci_path: str,
    full_matrix_required: bool,
    reason: str,
    changed_files: list[str],
    pytest_targets: list[str],
    high_risk_matches: list[str],
    impacted_packages: list[str],
    polyglot_commands: list[str],
    ecosystem_checks: dict[str, list[str]],
    receipt: dict[str, Any],
    repo_graph_used: bool,
    repo_graph_tests: list[str],
    version_only_metadata_files: list[str],
) -> dict[str, Any]:
    packaging_changed = _compute_packaging_changed(
        changed_files,
        full_matrix_required=full_matrix_required,
    )
    should_omit_wheel_smoke = (
        not packaging_changed
        and not full_matrix_required
        and not _is_non_pr_ci_event()
        and _WHEEL_SMOKE_TEST_PATH not in changed_files
    )
    if should_omit_wheel_smoke:
        pytest_targets = [t for t in pytest_targets if t != _WHEEL_SMOKE_TEST_PATH]
        if isinstance(receipt.get("selected_tests"), list):
            receipt = {
                **receipt,
                "selected_tests": [
                    t for t in receipt["selected_tests"] if t != _WHEEL_SMOKE_TEST_PATH
                ],
            }
    should_omit_release_living_docs = (
        not packaging_changed
        and not full_matrix_required
        and not _is_non_pr_ci_event()
        and not any(_is_release_or_living_docs_path(p) for p in changed_files)
    )
    if should_omit_release_living_docs:
        changed_set = set(changed_files)
        pytest_targets = [
            t
            for t in pytest_targets
            if t not in _RELEASE_AND_LIVING_DOCS_TESTS or t in changed_set
        ]
        if isinstance(receipt.get("selected_tests"), list):
            receipt = {
                **receipt,
                "selected_tests": [
                    t
                    for t in receipt["selected_tests"]
                    if t not in _RELEASE_AND_LIVING_DOCS_TESTS or t in changed_set
                ],
            }
    shard_count, shard_matrix = _shard_policy(ci_path, len(pytest_targets))
    return {
        "ci_path": ci_path,
        "shard_count": shard_count,
        "shard_matrix": shard_matrix,
        "selected_test_count": len(pytest_targets),
        "packaging_changed": packaging_changed,
        "repo_graph_used": repo_graph_used,
        "repo_graph_tests": list(repo_graph_tests),
        "version_only_metadata_files": list(version_only_metadata_files),
        "full_matrix_required": full_matrix_required,
        "reason": reason,
        "changed_files": changed_files,
        "pytest_targets": pytest_targets,
        "high_risk_matches": high_risk_matches,
        "impacted_packages": impacted_packages,
        "polyglot_commands": polyglot_commands,
        "ecosystem_checks": ecosystem_checks,
        **receipt,
    }


_CLI_ADDITIVE_MAX_LINES = 80
_CLI_ADDITIVE_UNSAFE_TOKENS: tuple[str, ...] = (
    "subprocess",
    "os.system",
    "eval(",
    "exec(",
    "hooks/",
    "org_bus",
    "safety_rails",
    "immutable_rails",
)


def _is_path_in_git_ref(
    repo_root: Path,
    git_ref: str,
    rel_path: str,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True if rel_path exists at git_ref (fails closed to True on error)."""
    try:
        proc = runner(
            ["git", "-C", str(repo_root), "cat-file", "-e", f"{git_ref}:{rel_path}"],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
        return proc.returncode == 0
    except Exception:
        return True


def _is_blast_radius_or_deleted_fallback(fail_closed_reason: str | None) -> bool:
    """Return True for init blast-radius, deleted_module, or config_loader core_entrypoint fail-closed reasons."""
    if not isinstance(fail_closed_reason, str):
        return False
    return (
        fail_closed_reason.startswith("blast_radius_tests:fractalpus/__init__.py:")
        or fail_closed_reason.startswith("deleted_module:")
        or fail_closed_reason == "core_entrypoint:scripts/config_loader.py"
    )


def _collect_scoped_override_targets(
    root: Path,
    normalized: list[str],
    remaining_files: list[str],
    fast_targets: set[str],
    repo_graph_tests: list[str],
) -> list[str]:
    """Collect existing targeted test files for a scoped blast-radius override."""
    candidates: set[str] = set()
    for p in normalized:
        if p.startswith("tests/") and p.endswith(".py") and (root / p).is_file():
            candidates.add(p)
    for p in remaining_files:
        if p.endswith(".py"):
            is_test = p.startswith("tests/") or p.rsplit("/", 1)[-1].startswith("test_")
            if not is_test:
                matching_test = f"tests/test_{Path(p).stem}.py"
                if (root / matching_test).is_file():
                    candidates.add(matching_test)
        else:
            stem = Path(p).stem
            if len(stem) >= 4:
                for t in _discover_tests(root, keywords=(stem,)):
                    candidates.add(t)
    for t in repo_graph_tests:
        if (root / t).is_file():
            candidates.add(t)
    for t in fast_targets:
        if (root / t).is_file():
            candidates.add(t)
    for t in _discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS):
        candidates.add(t)
    return sorted(candidates)


def _can_override_init_blast_radius(
    root: Path,
    normalized: list[str],
    remaining_files: list[str],
    configured_globs: list[str],
    base_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff it is safe to override an __init__.py blast-radius fallback."""
    if "fractalpus/__init__.py" in normalized or "fractalpus/__init__.py" in remaining_files:
        return False
    allowed_doc_suffixes = (".md", ".txt", ".rst", ".svg")
    for p in remaining_files:
        if _is_high_risk_path(p, configured_globs) or _is_conftest_path(p):
            return False
        if not (p.endswith(".py") or p.endswith(allowed_doc_suffixes)):
            return False
        if p.endswith(".py"):
            is_test = p.startswith("tests/") or p.rsplit("/", 1)[-1].startswith("test_")
            if not is_test and not (root / p).is_file():
                if base_ref:
                    if _is_path_in_git_ref(root, base_ref, p, runner=runner):
                        return False
                else:
                    matching_test = f"tests/test_{Path(p).stem}.py"
                    if matching_test not in normalized:
                        return False
    return True


def _is_additive_only_cli_diff(
    repo_root: Path,
    base_ref: str | None,
    head_ref: str | None,
    runner: RunnerFn = default_runner,
) -> bool:
    """Return True iff fractalpus/cli.py diff is strictly additive, small, and token-safe."""
    if not base_ref or not head_ref:
        return False
    try:
        proc = runner(
            [
                "git",
                "-C",
                str(repo_root),
                "diff",
                "-U0",
                f"{base_ref}...{head_ref}",
                "--",
                "fractalpus/cli.py",
            ],
            DEFAULT_GH_TIMEOUT_SECONDS,
        )
    except Exception:
        return False
    if proc.returncode != 0 or not proc.stdout.strip():
        return False
    added_lines = 0
    deleted_lines = 0
    for line in proc.stdout.splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added_lines += 1
            content = line[1:]
            if any(token in content for token in _CLI_ADDITIVE_UNSAFE_TOKENS):
                return False
        elif line.startswith("-"):
            deleted_lines += 1
    if deleted_lines != 0 or not (0 < added_lines <= _CLI_ADDITIVE_MAX_LINES):
        return False
    return True


def _needs_native_bridge_tests(normalized: list[str]) -> bool:
    """Return True if any normalized changed path touches native Blood bridge/security surfaces."""
    for path_str in normalized:
        if path_str in _NATIVE_BRIDGE_TRIGGER_EXACT:
            return True
        if any(path_str.startswith(prefix) for prefix in _NATIVE_BRIDGE_TRIGGER_PREFIXES):
            return True
    return False


def _native_bridge_test_targets(repo_root: Path) -> list[str]:
    """Return mandatory native Blood bridge/security test targets (retained even if missing)."""
    return list(_NATIVE_BRIDGE_TEST_TARGETS)


def _missing_native_bridge_test_targets(repo_root: Path) -> list[str]:
    """Return mandatory native Blood bridge/security test targets missing under ``repo_root``."""
    return [rel for rel in _NATIVE_BRIDGE_TEST_TARGETS if not (repo_root / rel).is_file()]


def _apply_native_bridge_targets(repo_root: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Ensure native Blood bridge/security requirement and targets are always emitted and fail closed."""
    changed_files = list(result.get("changed_files") or [])
    pytest_targets = list(result.get("pytest_targets") or [])
    native_needed = _needs_native_bridge_tests(changed_files)
    full_matrix = bool(result.get("full_matrix_required"))
    native_interop_required = (
        native_needed
        or full_matrix
        or ("tests/test_bb6_native_security_concurrency_interop.py" in pytest_targets)
    )
    missing_targets = _missing_native_bridge_test_targets(repo_root) if native_interop_required else []

    updated: dict[str, Any] = dict(result)
    updated["native_interop_required"] = native_interop_required
    updated["missing_native_bridge_targets"] = missing_targets

    if not native_needed:
        return updated
    if result.get("kill_switch_active"):
        return updated
    if pytest_targets == ["tests"]:
        return updated

    # Retain mandatory targets even when missing on disk so pytest/CI fails loudly.
    bridge_targets = _native_bridge_test_targets(repo_root)
    merged_targets = sorted(set(pytest_targets) | set(bridge_targets))
    updated["pytest_targets"] = merged_targets
    updated["selected_test_count"] = len(merged_targets)
    shard_count, shard_matrix = _shard_policy(str(result.get("ci_path") or ""), len(merged_targets))
    updated["shard_count"] = shard_count
    updated["shard_matrix"] = shard_matrix
    existing_selected = result.get("selected_tests")
    if isinstance(existing_selected, list):
        updated["selected_tests"] = sorted(set(existing_selected) | set(bridge_targets))
    return updated


def select_impacted_tests(
    repo_root: Path | str,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Select minimal impacted pytest targets for a set of changed repo-relative paths."""
    root = Path(repo_root)
    result = _select_impacted_tests_impl(
        root,
        changed_files,
        base_ref=base_ref,
        head_ref=head_ref,
        runner=runner,
    )
    return _apply_native_bridge_targets(root, result)


def _select_impacted_tests_impl(
    root: Path,
    changed_files: list[str],
    *,
    base_ref: str | None = None,
    head_ref: str | None = None,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Core diff-impact test selector implementation."""

    normalized: list[str] = []
    seen_files: set[str] = set()
    for raw in changed_files:
        norm = _normalize_repo_path(raw)
        if norm and norm not in seen_files:
            seen_files.add(norm)
            normalized.append(norm)

    kill_switch, kill_switch_val = _is_full_suite_env_enabled()
    if kill_switch:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "kill_switch_active": True,
            "fail_closed_reason": f"env_override:FRACTALPUS_CI_FULL={kill_switch_val}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"FRACTALPUS_CI_FULL={kill_switch_val} kill switch active; running full matrix.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    full_ci_marker, marker_env = _is_full_ci_marker_enabled()
    if full_ci_marker:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "kill_switch_active": True,
            "fail_closed_reason": f"env_override:{marker_env}=[full-ci]",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"[full-ci] marker found in {marker_env}; running full matrix.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    if not normalized:
        receipt = {**_receipt_fields_from_inc(None), "full_suite": True}
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason="No changed files detected; defaulting to full test matrix.",
            changed_files=[],
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=[],
            polyglot_commands=[],
            ecosystem_checks={},
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    repo_config = _load_repo_config(root)
    configured_globs = _load_high_risk_globs(repo_config)
    (
        polyglot_ecosystems,
        impacted_packages,
        polyglot_commands,
        ecosystem_checks,
        has_python_changes,
    ) = _route_polyglot_changes(normalized, repo_config)

    conftest_matches = [p for p in normalized if _is_conftest_path(p)]
    if conftest_matches:
        hr_pytest_targets = (
            ["tests"]
            if (has_python_changes or not polyglot_ecosystems or (root / "tests").is_dir())
            else []
        )
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "fail_closed_reason": f"conftest:{','.join(conftest_matches)}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=f"conftest.py changed ({', '.join(conftest_matches)}); failing closed to full matrix.",
            changed_files=normalized,
            pytest_targets=hr_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    security_rail_matches = [
        p
        for p in normalized
        if _is_security_rail_path(p) and not _is_markdown_governance_doc(p)
    ]
    if security_rail_matches:
        sec_targets = list(_discover_tests(root, keywords=_SECURITY_RAILS_KEYWORDS)) or list(SECURITY_RAILS_PACK)
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(sec_targets),
            "full_suite": False,
            "fail_closed_reason": f"security_rails:{','.join(security_rail_matches)}",
        }
        return _build_selection_result(
            ci_path="security_rails_fast",
            full_matrix_required=False,
            reason=f"Security/immutable rail files changed ({', '.join(security_rail_matches)}); running 1-shard Security & Rails Pack ({len(sec_targets)} files).",
            changed_files=normalized,
            pytest_targets=sec_targets,
            high_risk_matches=security_rail_matches,
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    high_risk_matches = [p for p in normalized if _is_high_risk_path(p, configured_globs)]
    cli_additive_bypass = False
    if high_risk_matches == ["fractalpus/cli.py"] and _is_additive_only_cli_diff(
        root, base_ref, head_ref, runner=runner
    ):
        cli_additive_bypass = True
        high_risk_matches = []
    if high_risk_matches:
        scoped_targets = _collect_scoped_override_targets(
            root, normalized, normalized, set(), []
        )
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(scoped_targets),
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=f"Core files changed ({', '.join(high_risk_matches)}); running 1-shard scoped + Core Safety Pack ({len(scoped_targets)} files).",
            changed_files=normalized,
            pytest_targets=scoped_targets,
            high_risk_matches=high_risk_matches,
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    if (
        _is_explicit_pr_ci_event()
        and not polyglot_ecosystems
        and all(_is_pure_docs_only_path(p) for p in normalized)
    ):
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": [],
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path="docs_only",
            full_matrix_required=False,
            reason=f"Pure docs/prose PR ({len(normalized)} file(s)); running fast stdlib hygiene/docs/parity checks only.",
            changed_files=normalized,
            pytest_targets=[],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    version_only_metadata_files: list[str] = []
    unverified_metadata_files: list[str] = []
    if "pyproject.toml" in normalized:
        if _is_version_only_pyproject_diff(root, base_ref, head_ref, runner=runner):
            version_only_metadata_files.append("pyproject.toml")
        else:
            unverified_metadata_files.append("pyproject.toml")
    if "plugin.json" in normalized:
        if _is_version_only_plugin_json_diff(root, base_ref, head_ref, runner=runner):
            version_only_metadata_files.append("plugin.json")
        else:
            unverified_metadata_files.append("plugin.json")
    version_only_metadata_files.sort()

    is_explicit_pr = _is_explicit_pr_ci_event()
    if unverified_metadata_files and not is_explicit_pr:
        receipt = {
            **_receipt_fields_from_inc(None),
            "full_suite": True,
            "fail_closed_reason": f"unverified_metadata:{','.join(unverified_metadata_files)}",
        }
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=(
                f"Unverified metadata/manifest files changed ({', '.join(unverified_metadata_files)}); "
                "failing closed to full matrix."
            ),
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    if "fractalpus.config.json" in normalized and not _is_safe_config_schema_diff(
        root, base_ref, head_ref, runner=runner
    ):
        sec_set = set(_discover_tests(root, keywords=_SECURITY_RAILS_KEYWORDS)) or {
            p for p in SECURITY_RAILS_PACK if (root / p).is_file()
        }
        for p in normalized:
            if p.startswith("tests/") and p.endswith(".py") and (root / p).is_file():
                sec_set.add(p)
        if is_explicit_pr and "plugin.json" in unverified_metadata_files:
            for t in _discover_tests(root, keywords=("plugin",)):
                sec_set.add(t)
        sec_targets = sorted(sec_set)
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(sec_targets),
            "full_suite": False,
            "fail_closed_reason": "config_safety_rail_weakened",
        }
        return _build_selection_result(
            ci_path="security_rails_fast",
            full_matrix_required=False,
            reason=(
                "fractalpus.config.json safety_rails or banned_models weakened "
                "(or diff/JSON check failed); running 1-shard Security & Rails Pack."
            ),
            changed_files=normalized,
            pytest_targets=sec_targets,
            high_risk_matches=["fractalpus.config.json"],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=[],
        )

    version_only_set = set(version_only_metadata_files)
    unverified_metadata_set = set(unverified_metadata_files) if is_explicit_pr else set()
    fast_targets: set[str] = set()
    remaining_files: list[str] = []
    has_config_schema_files = False
    for path_str in normalized:
        if path_str in unverified_metadata_set:
            for candidate in _discover_tests(root, keywords=_FAST_PATH_CONFIG_SCHEMA_KEYWORDS):
                fast_targets.add(candidate)
            for candidate in _discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS):
                fast_targets.add(candidate)
            if path_str == "plugin.json":
                for candidate in _discover_tests(root, keywords=("plugin",)):
                    fast_targets.add(candidate)
            if (root / _WHEEL_SMOKE_TEST_PATH).is_file():
                fast_targets.add(_WHEEL_SMOKE_TEST_PATH)
            continue
        if cli_additive_bypass and path_str == "fractalpus/cli.py":
            if (root / "tests/test_fractalpus_config_and_cli.py").is_file():
                fast_targets.add("tests/test_fractalpus_config_and_cli.py")
            continue
        if path_str in _CONFIG_SCHEMA_FILES:
            has_config_schema_files = True
        mapped = _fast_path_targets_for_file(path_str, version_only_set, repo_root=root)
        if mapped is not None:
            for candidate in mapped:
                if (root / candidate).is_file():
                    fast_targets.add(candidate)
        else:
            if path_str == "scripts/config_loader.py":
                for candidate in _discover_tests(root, keywords=_FAST_PATH_CONFIG_SCHEMA_KEYWORDS):
                    fast_targets.add(candidate)
            remaining_files.append(path_str)

    if not remaining_files and not polyglot_ecosystems:
        if cli_additive_bypass:
            for invariant_test in _discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS):
                fast_targets.add(invariant_test)
            selected_fast = sorted(fast_targets)
            receipt = {
                **_receipt_fields_from_inc(None),
                "selected_tests": list(selected_fast),
                "full_suite": False,
            }
            return _build_selection_result(
                ci_path="ast_scoped",
                full_matrix_required=False,
                reason=(
                    "Additive-only fractalpus/cli.py subcommand diff bypassed full matrix; "
                    f"running {len(selected_fast)} targeted test(s)."
                ),
                changed_files=normalized,
                pytest_targets=selected_fast,
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=receipt,
                repo_graph_used=False,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        fast_ci_path = (
            "ast_scoped"
            if unverified_metadata_set
            else ("config_schema_fast" if has_config_schema_files else "docs_release_fast")
        )
        if fast_targets:
            selected_fast = sorted(fast_targets)
            if unverified_metadata_set:
                reason = (
                    f"PR metadata/manifest files changed ({', '.join(unverified_metadata_files)}); "
                    f"running {len(selected_fast)} scoped packaging/config/core-safety test(s) on 1 shard."
                )
            else:
                label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
                reason = f"{label} fast path matched {len(selected_fast)} test file(s)."
        elif is_explicit_pr:
            selected_fast = list(_discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS)) or [
                p for p in CORE_SAFETY_PACK if (root / p).is_file()
            ]
            label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
            reason = (
                f"{label} PR fast path found no targeted tests; "
                f"running {len(selected_fast)} Core Safety Pack test(s) on 1 shard."
            )
        else:
            selected_fast = ["tests"] if (root / "tests").is_dir() else []
            label = "Config/schema" if has_config_schema_files else "Docs/assets/release"
            reason = f"{label} fast path found no targeted tests; falling back to tests directory."
        receipt = {
            **_receipt_fields_from_inc(None),
            "selected_tests": list(selected_fast),
            "full_suite": False,
        }
        return _build_selection_result(
            ci_path=fast_ci_path,
            full_matrix_required=False,
            reason=reason,
            changed_files=normalized,
            pytest_targets=selected_fast,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    # Pre-validate changed Python files with ast.parse so syntax errors fail closed immediately.
    changed_py: list[str] = []
    for path_str in remaining_files:
        if not path_str.endswith(".py"):
            continue
        changed_py.append(path_str)
        full_py = root / path_str
        if full_py.is_file():
            try:
                ast.parse(full_py.read_bytes().decode("utf-8"), filename=path_str)
            except (SyntaxError, UnicodeDecodeError, ValueError, OSError) as exc:
                receipt = {
                    **_receipt_fields_from_inc(None),
                    "full_suite": True,
                    "fail_closed_reason": f"ast_parse_error:{path_str}",
                }
                return _build_selection_result(
                    ci_path="full_matrix",
                    full_matrix_required=True,
                    reason=f"AST parse error in {path_str} ({type(exc).__name__}); failing closed to full matrix.",
                    changed_files=normalized,
                    pytest_targets=["tests"],
                    high_risk_matches=[],
                    impacted_packages=impacted_packages,
                    polyglot_commands=polyglot_commands,
                    ecosystem_checks=ecosystem_checks,
                    receipt=receipt,
                    repo_graph_used=False,
                    repo_graph_tests=[],
                    version_only_metadata_files=version_only_metadata_files,
                )

    inc = _load_incremental_ci(root)
    inc_result = inc.select_affected_tests(root, remaining_files) if remaining_files else {}
    receipt = _receipt_fields_from_inc(inc_result)
    fallback_full = bool(inc_result.get("fallback_full_suite"))
    selected_tests = list(inc_result.get("selected_tests") or [])
    rationale = str(inc_result.get("rationale") or "")

    targets: set[str] = set(selected_tests) | set(fast_targets)
    if changed_py and not is_explicit_pr:
        for invariant_test in _discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS):
            targets.add(invariant_test)
    showcase_test = root / "tests" / "test_svg_readme_showcase.py"
    for path_str in remaining_files:
        if path_str.endswith(".svg") and showcase_test.is_file():
            targets.add("tests/test_svg_readme_showcase.py")

    if polyglot_ecosystems and not is_explicit_pr:
        if fallback_full:
            pg_pytest_targets = ["tests"] if (has_python_changes or (root / "tests").is_dir()) else []
        else:
            pg_pytest_targets = sorted(targets) if targets else (["tests"] if has_python_changes else [])
        return _build_selection_result(
            ci_path="full_matrix",
            full_matrix_required=True,
            reason=(
                f"Non-Python ecosystem changes detected ({', '.join(polyglot_ecosystems)}); "
                "routing polyglot checks."
            ),
            changed_files=normalized,
            pytest_targets=pg_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=False,
            repo_graph_tests=[],
            version_only_metadata_files=version_only_metadata_files,
        )

    repo_graph_used = False
    repo_graph_tests: list[str] = []
    if changed_py:
        try:
            rg_tests, rg_parse_errors = _query_repo_graph_tests(root, changed_py)
        except Exception as exc:
            fail_receipt = {
                **receipt,
                "full_suite": True,
                "fail_closed_reason": f"repo_graph_error:{type(exc).__name__}",
            }
            return _build_selection_result(
                ci_path="full_matrix",
                full_matrix_required=True,
                reason=f"RepoGraph impact query failed ({type(exc).__name__}: {exc}); failing closed to full matrix.",
                changed_files=normalized,
                pytest_targets=["tests"],
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=fail_receipt,
                repo_graph_used=False,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        if rg_parse_errors:
            fail_receipt = {
                **receipt,
                "full_suite": True,
                "fail_closed_reason": f"repo_graph_parse_errors:{','.join(rg_parse_errors)}",
            }
            return _build_selection_result(
                ci_path="full_matrix",
                full_matrix_required=True,
                reason=(
                    f"RepoGraph reported parse errors ({', '.join(rg_parse_errors)}); "
                    "failing closed to full matrix."
                ),
                changed_files=normalized,
                pytest_targets=["tests"],
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt=fail_receipt,
                repo_graph_used=True,
                repo_graph_tests=[],
                version_only_metadata_files=version_only_metadata_files,
            )
        repo_graph_used = True
        repo_graph_tests = rg_tests
        targets.update(rg_tests)

    if polyglot_ecosystems and is_explicit_pr:
        if fallback_full:
            pg_pytest_targets = _collect_scoped_override_targets(
                root, normalized, remaining_files, fast_targets, repo_graph_tests
            )
        else:
            pg_pytest_targets = sorted(targets)
        if not pg_pytest_targets:
            pg_pytest_targets = list(_discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS)) or [
                p for p in CORE_SAFETY_PACK if (root / p).is_file()
            ]
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=(
                f"PR non-Python ecosystem changes detected ({', '.join(polyglot_ecosystems)}); "
                f"routing polyglot checks + {len(pg_pytest_targets)} scoped pytest target(s) on 1 shard."
            ),
            changed_files=normalized,
            pytest_targets=pg_pytest_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt={
                **receipt,
                "full_suite": False,
                "selected_tests": list(pg_pytest_targets),
            },
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if fallback_full:
        override_targets = _collect_scoped_override_targets(
            root, normalized, remaining_files, fast_targets, repo_graph_tests
        )
        if not override_targets:
            override_targets = list(_discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS)) or list(CORE_SAFETY_PACK)
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=(
                "Scoped 1-shard routing avoided fan-out full_matrix fallback "
                f"({receipt.get('fail_closed_reason') or rationale}); "
                f"running {len(override_targets)} targeted + Core Safety Pack test(s)."
            ),
            changed_files=normalized,
            pytest_targets=override_targets,
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt={
                **receipt,
                "full_suite": False,
                "selected_tests": list(override_targets),
            },
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if not targets:
        if is_explicit_pr:
            pr_fallback_targets = list(_discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS)) or [
                p for p in CORE_SAFETY_PACK if (root / p).is_file()
            ]
            return _build_selection_result(
                ci_path="ast_scoped",
                full_matrix_required=False,
                reason=(
                    rationale
                    or f"PR matched no specific tests; running {len(pr_fallback_targets)} Core Safety Pack test(s) on 1 shard."
                ),
                changed_files=normalized,
                pytest_targets=pr_fallback_targets,
                high_risk_matches=[],
                impacted_packages=impacted_packages,
                polyglot_commands=polyglot_commands,
                ecosystem_checks=ecosystem_checks,
                receipt={
                    **receipt,
                    "full_suite": False,
                    "selected_tests": list(pr_fallback_targets),
                },
                repo_graph_used=repo_graph_used,
                repo_graph_tests=repo_graph_tests,
                version_only_metadata_files=version_only_metadata_files,
            )
        return _build_selection_result(
            ci_path="ast_scoped",
            full_matrix_required=False,
            reason=rationale or "No specific test files matched; falling back to tests directory.",
            changed_files=normalized,
            pytest_targets=["tests"],
            high_risk_matches=[],
            impacted_packages=impacted_packages,
            polyglot_commands=polyglot_commands,
            ecosystem_checks=ecosystem_checks,
            receipt=receipt,
            repo_graph_used=repo_graph_used,
            repo_graph_tests=repo_graph_tests,
            version_only_metadata_files=version_only_metadata_files,
        )

    if is_explicit_pr:
        direct_targets = _select_direct_pr_tests(root, normalized, inc_result, fast_targets, targets)
        if direct_targets:
            targets = direct_targets
        else:
            targets = set(_discover_tests(root, keywords=_CORE_SAFETY_KEYWORDS)) or {
                p for p in CORE_SAFETY_PACK if (root / p).is_file()
            }

    return _build_selection_result(
        ci_path="ast_scoped",
        full_matrix_required=False,
        reason=rationale or f"Scoped change matched {len(targets)} test file(s).",
        changed_files=normalized,
        pytest_targets=sorted(targets),
        high_risk_matches=[],
        impacted_packages=impacted_packages,
        polyglot_commands=polyglot_commands,
        ecosystem_checks=ecosystem_checks,
        receipt=receipt,
        repo_graph_used=repo_graph_used,
        repo_graph_tests=repo_graph_tests,
        version_only_metadata_files=version_only_metadata_files,
    )


def _git_changed_files(
    repo_root: Path,
    base: str,
    head: str,
    runner: RunnerFn = default_runner,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
) -> list[str]:
    cmd = ["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", f"{base}...{head}"]
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        fallback_cmd = ["git", "-C", str(repo_root), "diff", "--no-renames", "--name-only", base, head]
        proc = runner(fallback_cmd, timeout)
        if proc.returncode != 0:
            raise RuntimeError(f"git diff failed for {base}..{head}: {proc.stderr.strip() or proc.stdout.strip()}")
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _parse_pr_arg(raw: str) -> dict[str, Any]:
    """Parse ``<pr>:<owner_l1>`` or ``<pr>:<branch>:<owner_l1>`` CLI argument."""
    parts = raw.split(":")
    if len(parts) == 2:
        return {"number": int(parts[0]), "owner_l1": parts[1]}
    if len(parts) == 3:
        return {"number": int(parts[0]), "branch": parts[1], "owner_l1": parts[2]}
    raise argparse.ArgumentTypeError(f"Invalid --pr value {raw!r}; expected pr:owner_l1 or pr:branch:owner_l1")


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Deterministic CI router for wave PRs.")
    parser.add_argument("--manifest", type=Path, help="Path to JSON wave manifest.")
    parser.add_argument("--wave", default="default-wave", help="Wave identifier when not using --manifest.")
    parser.add_argument(
        "--pr",
        action="append",
        type=_parse_pr_arg,
        default=[],
        help="PR mapping as <number>:<owner_l1> or <number>:<branch>:<owner_l1>.",
    )
    parser.add_argument("--repo", help="Optional owner/repo slug passed to gh.")
    parser.add_argument("--state", type=Path, help="Optional JSON file to persist strike counts.")
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_GH_TIMEOUT_SECONDS,
        help=f"Subprocess timeout in seconds for gh calls (default: {DEFAULT_GH_TIMEOUT_SECONDS}).",
    )
    parser.add_argument("--notify-cmd", help="Optional command to invoke with JSON payload on stdin.")
    parser.add_argument("--select-tests", action="store_true", help="Run diff-impact test selector and exit.")
    parser.add_argument(
        "--direct-pr",
        action="store_true",
        help="With --select-tests, select only direct PR test matches with zero transitive AST fan-out and shard_count=1.",
    )
    parser.add_argument("--base", help="Base git ref for --select-tests.")
    parser.add_argument("--head", default="HEAD", help="Head git ref for --select-tests (default: HEAD).")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path("."),
        help="Repository root for --select-tests (default: current directory).",
    )
    parser.add_argument(
        "--changed-files",
        nargs="*",
        help="Explicit list of changed repo-relative paths for --select-tests.",
    )
    parser.add_argument(
        "--github-output",
        type=Path,
        help="Optional GitHub Actions output file to append ci_path, full_matrix_required, native_interop_required, pytest_targets, shard_count, shard_matrix, and selected_test_count.",
    )
    parser.add_argument(
        "--github-summary",
        action="store_true",
        help="Append a Markdown CI routing summary table to GITHUB_STEP_SUMMARY when set.",
    )
    parser.add_argument(
        "--triage-log",
        help="Path to raw CI failure log file (or '-' for stdin) to classify and exit.",
    )
    parser.add_argument(
        "--benchmark-triage",
        action="store_true",
        help="Run deterministic multi-category CI triage benchmark and exit.",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print a compact plain-text routing summary instead of full JSON.",
    )
    parser.add_argument(
        "--failures-only",
        action="store_true",
        help="Filter PR results to only failing and pending checks.",
    )
    return parser


_SHELL_METACHAR_TOKENS = (";", "&&", "||", "|", ">", "<", "`", "$(")


def _parse_notify_cmd(raw_cmd: str) -> list[str]:
    """Parse --notify-cmd safely without a shell, rejecting shell metacharacters."""
    if not raw_cmd or not raw_cmd.strip():
        raise ValueError("--notify-cmd must not be empty.")
    for token in _SHELL_METACHAR_TOKENS:
        if token in raw_cmd:
            raise ValueError(f"--notify-cmd rejects shell metacharacter {token!r}.")
    parts = shlex.split(raw_cmd, posix=(os.name != "nt"))
    if os.name == "nt":
        cleaned: list[str] = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                cleaned.append(part[1:-1])
            else:
                cleaned.append(part)
        parts = cleaned
    if not parts:
        raise ValueError("--notify-cmd must contain an executable.")
    return parts


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.benchmark_triage:
        summary = run_benchmark_triage()
        if args.summary:
            print(format_benchmark_triage_summary(summary))
        else:
            print(json.dumps(summary, indent=2))
        return 0 if summary["passed"] else 1

    if args.triage_log is not None:
        if args.triage_log == "-":
            raw_log = sys.stdin.read()
        else:
            raw_log = Path(args.triage_log).read_text(encoding="utf-8")
        triage = classify_ci_failure(raw_log)
        if args.summary:
            print(format_triage_log_summary(triage))
        else:
            print(json.dumps(triage, indent=2))
        return 0

    if args.select_tests:
        if args.changed_files is not None:
            changed = list(args.changed_files)
        else:
            if not args.base:
                parser.error("--select-tests requires --base <ref> when --changed-files is not provided.")
            changed = _git_changed_files(args.repo_root, args.base, args.head, timeout=args.timeout)

        if args.direct_pr:
            result = select_direct_pr_targets(args.repo_root, changed)
        else:
            result = select_impacted_tests(
                args.repo_root,
                changed,
                base_ref=args.base,
                head_ref=args.head,
            )
        if args.summary:
            print(format_select_tests_summary(result))
        else:
            print(json.dumps(result, indent=2))

        if args.github_output is not None:
            args.github_output.parent.mkdir(parents=True, exist_ok=True)
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"ci_path={result['ci_path']}\n")
                fh.write(f"full_matrix_required={'true' if result['full_matrix_required'] else 'false'}\n")
                fh.write(f"native_interop_required={'true' if result.get('native_interop_required') else 'false'}\n")
                fh.write(f"packaging_changed={'true' if result.get('packaging_changed') else 'false'}\n")
                if result["ci_path"] == "docs_only":
                    fh.write("pytest_targets=docs_only\n")
                else:
                    fh.write(f"pytest_targets={' '.join(result['pytest_targets'])}\n")
                fh.write(f"shard_count={result['shard_count']}\n")
                fh.write(f"shard_matrix={result['shard_matrix']}\n")
                fh.write(f"selected_test_count={result['selected_test_count']}\n")
                if args.direct_pr:
                    fh.write(f"smoke_imports={' '.join(result.get('smoke_imports') or [])}\n")

        if args.github_summary:
            summary_path_raw = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
            if summary_path_raw:
                summary_path = Path(summary_path_raw)
                summary_path.parent.mkdir(parents=True, exist_ok=True)
                with summary_path.open("a", encoding="utf-8") as fh:
                    fh.write(format_select_tests_github_summary(result))

        return 0

    if args.manifest:
        manifest = load_manifest(args.manifest)
    else:
        manifest = {"wave": args.wave, "prs": args.pr}

    if not manifest.get("prs"):
        parser.error("Provide --manifest with PR entries or at least one --pr mapping.")

    state = load_state(args.state)
    report = route_wave_ci(manifest, state, repo=args.repo, timeout=args.timeout)
    save_state(args.state, state)

    if args.failures_only:
        report = filter_failures_only(report)

    payload = json.dumps(report, indent=2)
    if args.summary:
        print(format_wave_summary(report))
    else:
        print(payload)

    if args.notify_cmd and (report["l1_routes"] or report["l0_wakes"]):
        cmd_argv = _parse_notify_cmd(args.notify_cmd)
        subprocess.run(
            cmd_argv,
            shell=False,
            input=payload,
            text=True,
            timeout=args.timeout,
            check=False,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
