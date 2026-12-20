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
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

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


def save_state(path: Path | None, state: dict[str, Any]) -> None:
    """Persist failure-strike state atomically."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(path)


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
    "scripts/config_loader.py",
    "scripts/live_activation_verify.py",
    "scripts/fractalpus_cli.py",
}
_HIGH_RISK_PREFIXES = (
    "hooks/",
    "scripts/org_bus",
    ".github/workflows/",
    "fractalpus/",
)
_PACKAGING_METADATA_FILES = {
    "pyproject.toml",
    "plugin.json",
    "CHANGELOG.md",
}
_PACKAGING_METADATA_TESTS = (
    "tests/test_packaging_and_hygiene.py",
    "tests/test_wave4_onboarding_hygiene.py",
)
_DOCS_ASSET_PREFIXES = ("docs/", "assets/", "skills/", "pcp/", "rules/")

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


def _is_high_risk_path(posix_path: str, configured_globs: list[str] | None = None) -> bool:
    if posix_path in _HIGH_RISK_EXACT:
        return True
    if any(posix_path.startswith(prefix) for prefix in _HIGH_RISK_PREFIXES):
        return True
    if configured_globs:
        return any(_glob_match_path(posix_path, pat) for pat in configured_globs)
    return False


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


def _scan_tests_for_module(tests_dir: Path, module_name: str) -> list[str]:
    """Return sorted repo-relative test files referencing ``module_name``."""
    matched: list[str] = []
    if not tests_dir.is_dir():
        return matched

    py_file_ref = f"{module_name}.py"
    dotted_ref = f"scripts.{module_name}"

    for test_path in sorted(tests_dir.glob("test_*.py")):
        try:
            source = test_path.read_text(encoding="utf-8")
        except OSError:
            continue

        if module_name not in source:
            continue

        found = py_file_ref in source
        if not found:
            try:
                tree = ast.parse(source, filename=str(test_path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name == module_name or alias.name == dotted_ref:
                                found = True
                                break
                    elif isinstance(node, ast.ImportFrom):
                        mod = node.module or ""
                        if mod == module_name or mod == dotted_ref:
                            found = True
                            break
                        if mod == "scripts" and any(alias.name == module_name for alias in node.names):
                            found = True
                            break
                    if found:
                        break
            except SyntaxError:
                pass

        if found:
            matched.append(f"tests/{test_path.name}")

    return matched


def select_impacted_tests(repo_root: Path | str, changed_files: list[str]) -> dict[str, Any]:
    """Select minimal impacted pytest targets for a set of changed repo-relative paths."""
    root = Path(repo_root)
    normalized: list[str] = []
    seen_files: set[str] = set()
    for raw in changed_files:
        norm = _normalize_repo_path(raw)
        if norm and norm not in seen_files:
            seen_files.add(norm)
            normalized.append(norm)

    if not normalized:
        return {
            "full_matrix_required": True,
            "reason": "No changed files detected; defaulting to full test matrix.",
            "changed_files": [],
            "pytest_targets": ["tests"],
            "high_risk_matches": [],
            "impacted_packages": [],
            "polyglot_commands": [],
            "ecosystem_checks": {},
        }

    repo_config = _load_repo_config(root)
    configured_globs = _load_high_risk_globs(repo_config)
    (
        polyglot_ecosystems,
        impacted_packages,
        polyglot_commands,
        ecosystem_checks,
        has_python_changes,
    ) = _route_polyglot_changes(normalized, repo_config)

    high_risk_matches = [p for p in normalized if _is_high_risk_path(p, configured_globs)]
    if high_risk_matches:
        hr_pytest_targets = (
            ["tests"]
            if (has_python_changes or not polyglot_ecosystems or (root / "tests").is_dir())
            else []
        )
        return {
            "full_matrix_required": True,
            "reason": f"High-risk core files changed: {', '.join(high_risk_matches)}",
            "changed_files": normalized,
            "pytest_targets": hr_pytest_targets,
            "high_risk_matches": high_risk_matches,
            "impacted_packages": impacted_packages,
            "polyglot_commands": polyglot_commands,
            "ecosystem_checks": ecosystem_checks,
        }

    targets: set[str] = set()
    tests_dir = root / "tests"
    showcase_test = tests_dir / "test_svg_readme_showcase.py"

    for path_str in normalized:
        if path_str.startswith("tests/test_") and path_str.endswith(".py"):
            if (root / path_str).is_file():
                targets.add(path_str)
            continue

        if path_str.startswith("scripts/") and path_str.endswith(".py"):
            rel_in_scripts = path_str[len("scripts/") :]
            if "/" not in rel_in_scripts:
                module_name = rel_in_scripts[: -len(".py")]
                targets.update(_scan_tests_for_module(tests_dir, module_name))
            continue

        if path_str in _PACKAGING_METADATA_FILES:
            for pkg_test in _PACKAGING_METADATA_TESTS:
                if (root / pkg_test).is_file():
                    targets.add(pkg_test)
            continue

        if (
            path_str == "README.md"
            or path_str.endswith(".svg")
            or any(path_str.startswith(prefix) for prefix in _DOCS_ASSET_PREFIXES)
        ):
            if showcase_test.is_file():
                targets.add("tests/test_svg_readme_showcase.py")

    if polyglot_ecosystems:
        pg_pytest_targets = sorted(targets) if targets else (["tests"] if has_python_changes else [])
        return {
            "full_matrix_required": True,
            "reason": (
                f"Non-Python ecosystem changes detected ({', '.join(polyglot_ecosystems)}); "
                "routing polyglot checks."
            ),
            "changed_files": normalized,
            "pytest_targets": pg_pytest_targets,
            "high_risk_matches": [],
            "impacted_packages": impacted_packages,
            "polyglot_commands": polyglot_commands,
            "ecosystem_checks": ecosystem_checks,
        }

    if not targets:
        return {
            "full_matrix_required": False,
            "reason": "No specific test files matched; falling back to tests directory.",
            "changed_files": normalized,
            "pytest_targets": ["tests"],
            "high_risk_matches": [],
            "impacted_packages": impacted_packages,
            "polyglot_commands": polyglot_commands,
            "ecosystem_checks": ecosystem_checks,
        }

    return {
        "full_matrix_required": False,
        "reason": f"Scoped change matched {len(targets)} test file(s).",
        "changed_files": normalized,
        "pytest_targets": sorted(targets),
        "high_risk_matches": [],
        "impacted_packages": impacted_packages,
        "polyglot_commands": polyglot_commands,
        "ecosystem_checks": ecosystem_checks,
    }


def _git_changed_files(
    repo_root: Path,
    base: str,
    head: str,
    runner: RunnerFn = default_runner,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
) -> list[str]:
    cmd = ["git", "-C", str(repo_root), "diff", "--name-only", f"{base}...{head}"]
    proc = runner(cmd, timeout)
    if proc.returncode != 0:
        fallback_cmd = ["git", "-C", str(repo_root), "diff", "--name-only", base, head]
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
        help="Optional GitHub Actions output file to append full_matrix_required and pytest_targets.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.select_tests:
        if args.changed_files is not None:
            changed = list(args.changed_files)
        else:
            if not args.base:
                parser.error("--select-tests requires --base <ref> when --changed-files is not provided.")
            changed = _git_changed_files(args.repo_root, args.base, args.head, timeout=args.timeout)

        result = select_impacted_tests(args.repo_root, changed)
        print(json.dumps(result, indent=2))

        if args.github_output is not None:
            args.github_output.parent.mkdir(parents=True, exist_ok=True)
            with args.github_output.open("a", encoding="utf-8") as fh:
                fh.write(f"full_matrix_required={'true' if result['full_matrix_required'] else 'false'}\n")
                fh.write(f"pytest_targets={' '.join(result['pytest_targets'])}\n")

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

    payload = json.dumps(report, indent=2)
    print(payload)

    if args.notify_cmd and (report["l1_routes"] or report["l0_wakes"]):
        subprocess.run(
            args.notify_cmd,
            shell=True,
            input=payload,
            text=True,
            timeout=args.timeout,
            check=False,
        )

    return 0


if __name__ == "__main__":
    sys.exit(main())
