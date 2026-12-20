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
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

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
        return {"strikes": {}, "wave_merged_notified": False}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        return {"strikes": {}, "wave_merged_notified": False}
    data.setdefault("strikes", {})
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


def fetch_pr_status(
    pr_number: int,
    repo: str | None = None,
    timeout: int = DEFAULT_GH_TIMEOUT_SECONDS,
    runner: RunnerFn = default_runner,
) -> dict[str, Any]:
    """Fetch PR state and statusCheckRollup via ``gh pr view`` with bounded timeout."""
    cmd = ["gh", "pr", "view", str(pr_number), "--json", "number,state,headRefName,statusCheckRollup,url"]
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
            status = "pending" if pending else "passing"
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

        logs_fetched = 0
        for check in failing:
            check_name = _check_name(check)
            run_id = _extract_run_id(check)
            strike_key = f"pr:{pr_number}:{check_name}"
            strikes[strike_key] = int(strikes.get(strike_key, 0)) + 1
            strike_count = strikes[strike_key]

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
                "strike_count": strike_count,
                "excerpt": excerpt,
            }
            l1_routes.append(route_payload)

            if strike_count >= STRIKE_ESCALATION_THRESHOLD:
                l0_wakes.append(
                    {
                        "reason": "two_strike_escalation",
                        "wave": wave,
                        "pr": pr_number,
                        "branch": branch,
                        "owner_l1": owner_l1,
                        "check": check_name,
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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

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
