"""One-pass deterministic GitHub PR merge queue drain.

Pure Python 3.10+ standard library, zero external dependencies, cross-OS,
zero polling loops, zero sleep.

CLI usage:
    python -B scripts/merge_queue_drain.py --prs 101 102 [--repo owner/name]
        [--auto-merge] [--dry-run] [--json]

Exit codes:
    0  No PRs are FAILED or BLOCKED (or --dry-run).
    1  One or more PRs are FAILED or BLOCKED.
"""
from __future__ import annotations

import argparse
import json
import subprocess
from typing import Any, Callable, Sequence

_FAILING_STATES: frozenset[str] = frozenset({
    "FAILURE",
    "ERROR",
    "TIMED_OUT",
    "CANCELLED",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "STALE",
})
_PENDING_STATES: frozenset[str] = frozenset({
    "PENDING",
    "IN_PROGRESS",
    "QUEUED",
    "WAITING",
    "REQUESTED",
})
_PASSING_STATES: frozenset[str] = frozenset({
    "SUCCESS",
    "NEUTRAL",
    "SKIPPED",
})


def _default_runner(
    cmd: list[str],
    *,
    capture_output: bool = True,
    text: bool = True,
    check: bool = False,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        capture_output=capture_output,
        text=text,
        encoding="utf-8",
        errors="replace",
        check=check,
    )


def parse_pr_list(raw: list[str]) -> list[int]:
    """Parse space- and/or comma-separated PR numbers, deduplicating in order."""
    seen: set[int] = set()
    result: list[int] = []
    for token in raw:
        for part in str(token).split(","):
            s = part.strip()
            if not s:
                continue
            pr = int(s)
            if pr not in seen:
                seen.add(pr)
                result.append(pr)
    return result


def _classify_rollup(
    rollup: list[dict[str, Any]] | None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify statusCheckRollup entries into (failing, pending, passing) names."""
    failing: list[str] = []
    pending: list[str] = []
    passing: list[str] = []
    for item in rollup or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "unknown")
        # StatusContext uses "state"; CheckRun uses "status" + "conclusion".
        if "state" in item and "conclusion" not in item:
            state = str(item.get("state") or "").upper()
            if state in _FAILING_STATES:
                failing.append(name)
            elif state in _PENDING_STATES or not state:
                pending.append(name)
            elif state in _PASSING_STATES:
                passing.append(name)
            else:
                pending.append(name)
        else:
            status = str(item.get("status") or "").upper()
            conclusion = str(item.get("conclusion") or "").upper()
            if status != "COMPLETED":
                pending.append(name)
            elif conclusion in _FAILING_STATES:
                failing.append(name)
            elif conclusion in _PENDING_STATES or not conclusion:
                pending.append(name)
            elif conclusion in _PASSING_STATES:
                passing.append(name)
            else:
                pending.append(name)
    return failing, pending, passing


def _repo_args(repo: str | None) -> list[str]:
    return ["--repo", repo] if repo else []


def _extract_merge_sha(data: dict[str, Any]) -> str | None:
    mc = data.get("mergeCommit")
    if isinstance(mc, dict):
        oid = mc.get("oid")
        return str(oid) if oid else None
    return None


def drain_prs(
    prs: list[int],
    repo: str | None = None,
    auto_merge: bool = False,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """Evaluate and drain a list of GitHub PR numbers in a single deterministic pass."""
    run = runner or _default_runner
    repo_flags = _repo_args(repo)

    buckets: dict[str, list[dict[str, Any]]] = {
        "MERGED": [],
        "IN_PROGRESS": [],
        "FAILED": [],
        "BLOCKED": [],
    }
    pr_records: list[dict[str, Any]] = []

    for pr in prs:
        view_cmd = [
            "gh",
            "pr",
            "view",
            str(pr),
            *repo_flags,
            "--json",
            "number,state,isDraft,mergeable,mergeStateStatus,statusCheckRollup,headRefOid,mergeCommit",
        ]
        proc = run(view_cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            reason = (proc.stderr or proc.stdout or f"gh pr view exited {proc.returncode}").strip()
            rec: dict[str, Any] = {"pr": pr, "category": "BLOCKED", "reason": reason}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        try:
            data = json.loads(proc.stdout or "")
        except json.JSONDecodeError as exc:
            rec = {"pr": pr, "category": "BLOCKED", "reason": f"invalid JSON from gh pr view: {exc}"}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        state = str(data.get("state") or "").upper()
        is_draft = bool(data.get("isDraft"))
        mergeable = str(data.get("mergeable") or "").upper()
        merge_state = str(data.get("mergeStateStatus") or "").upper()
        head_sha = data.get("headRefOid")

        if state == "MERGED":
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "already_merged",
                "merge_sha": _extract_merge_sha(data),
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
            continue

        if state == "CLOSED":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "PR is closed", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if is_draft:
            rec = {"pr": pr, "category": "BLOCKED", "reason": "PR is draft", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if mergeable == "CONFLICTING" or merge_state == "DIRTY":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "merge conflicts", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        failing, pending, _passing = _classify_rollup(data.get("statusCheckRollup"))

        if failing:
            rec = {
                "pr": pr,
                "category": "FAILED",
                "failing_checks": failing,
                "head_sha": head_sha,
            }
            buckets["FAILED"].append(rec)
            pr_records.append(rec)
            continue

        if pending:
            rec = {
                "pr": pr,
                "category": "IN_PROGRESS",
                "pending_checks": pending,
                "head_sha": head_sha,
            }
            if auto_merge:
                if dry_run:
                    rec["action"] = "dry_run_auto_merge"
                else:
                    if not head_sha:
                        rec = {
                            "pr": pr,
                            "category": "BLOCKED",
                            "reason": "missing headRefOid",
                            "head_sha": head_sha,
                        }
                        buckets["BLOCKED"].append(rec)
                        pr_records.append(rec)
                        continue
                    am_cmd = [
                        "gh",
                        "pr",
                        "merge",
                        str(pr),
                        "--auto",
                        "--squash",
                        "--match-head-commit",
                        str(head_sha),
                        *repo_flags,
                    ]
                    am_proc = run(am_cmd, capture_output=True, text=True, check=False)
                    if am_proc.returncode == 0:
                        rec["auto_merge_enabled"] = True
                    else:
                        rec["auto_merge_enabled"] = False
                        rec["auto_merge_error"] = (
                            am_proc.stderr or am_proc.stdout or f"gh pr merge --auto exited {am_proc.returncode}"
                        ).strip()
            buckets["IN_PROGRESS"].append(rec)
            pr_records.append(rec)
            continue

        # No failing or pending checks.
        if merge_state == "BLOCKED":
            rec = {"pr": pr, "category": "BLOCKED", "reason": "mergeStateStatus=BLOCKED", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if mergeable == "UNKNOWN" and merge_state not in ("CLEAN", "HAS_HOOKS", "UNSTABLE"):
            rec = {"pr": pr, "category": "BLOCKED", "reason": "mergeability UNKNOWN", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        if dry_run:
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "dry_run_merge",
                "merge_sha": None,
                "dry_run": True,
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
            continue

        if not head_sha:
            rec = {"pr": pr, "category": "BLOCKED", "reason": "missing headRefOid", "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        merge_cmd = [
            "gh",
            "pr",
            "merge",
            str(pr),
            "--squash",
            "--match-head-commit",
            str(head_sha),
            *repo_flags,
        ]
        merge_proc = run(merge_cmd, capture_output=True, text=True, check=False)
        if merge_proc.returncode != 0:
            reason = (
                merge_proc.stderr or merge_proc.stdout or f"gh pr merge exited {merge_proc.returncode}"
            ).strip()
            rec = {"pr": pr, "category": "BLOCKED", "reason": reason, "head_sha": head_sha}
            buckets["BLOCKED"].append(rec)
            pr_records.append(rec)
            continue

        # Confirm the PR actually merged and fetch mergeCommit OID.
        post_state = "UNKNOWN"
        merge_sha: str | None = None
        sha_proc = run(
            ["gh", "pr", "view", str(pr), *repo_flags, "--json", "state,mergeCommit"],
            capture_output=True,
            text=True,
            check=False,
        )
        if sha_proc.returncode == 0:
            try:
                sha_data = json.loads(sha_proc.stdout or "")
                post_state = str(sha_data.get("state") or "UNKNOWN").upper()
                merge_sha = _extract_merge_sha(sha_data)
            except json.JSONDecodeError:
                post_state = "UNKNOWN"
                merge_sha = None

        if post_state == "MERGED":
            rec = {
                "pr": pr,
                "category": "MERGED",
                "action": "merged",
                "merge_sha": merge_sha,
                "head_sha": head_sha,
            }
            buckets["MERGED"].append(rec)
            pr_records.append(rec)
        else:
            rec = {
                "pr": pr,
                "category": "IN_PROGRESS",
                "reason": f"merge command succeeded but state={post_state}",
                "merge_sha": merge_sha,
                "head_sha": head_sha,
            }
            buckets["IN_PROGRESS"].append(rec)
            pr_records.append(rec)

    counts = {k: len(v) for k, v in buckets.items()}
    return {
        "schema_version": "1.0",
        "repo": repo,
        "dry_run": dry_run,
        "auto_merge": auto_merge,
        "prs": pr_records,
        "MERGED": buckets["MERGED"],
        "IN_PROGRESS": buckets["IN_PROGRESS"],
        "FAILED": buckets["FAILED"],
        "BLOCKED": buckets["BLOCKED"],
        "counts": counts,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="merge_queue_drain.py",
        description="One-pass deterministic GitHub PR merge queue drain.",
    )
    parser.add_argument(
        "--prs",
        nargs="+",
        required=True,
        help="PR numbers (space- or comma-separated).",
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="GitHub repository (owner/name).",
    )
    parser.add_argument(
        "--auto-merge",
        action="store_true",
        help="Enable GitHub auto-merge (--auto --squash) for IN_PROGRESS PRs.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Evaluate PRs without executing gh pr merge.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt to stdout (always emitted for machine readability).",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    prs = parse_pr_list(args.prs)
    receipt = drain_prs(
        prs=prs,
        repo=args.repo,
        auto_merge=args.auto_merge,
        dry_run=args.dry_run,
    )
    print(json.dumps(receipt, indent=2), flush=True)
    if args.dry_run:
        return 0
    counts = receipt["counts"]
    return 0 if (counts["FAILED"] == 0 and counts["BLOCKED"] == 0) else 1


if __name__ == "__main__":
    raise SystemExit(main())
