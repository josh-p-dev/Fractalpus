#!/usr/bin/env python3
"""Real (non-simulated) 3-way live engineering race harness.

Contestants:
  - fractalpus_4tier
  - flat_dag_successor
  - heterarchy

Each contestant runs independently in an isolated git worktree off the exact
same base commit, with a separate state directory, rotated run order, and
anonymized patch IDs for the blind independent read-only acceptance evaluator.

Guarantees:
  - Zero simulation fallback: ``evidence_mode`` is ``"live"`` only when real
    patches and real independent acceptance commands ran, and ``"failed"`` or
    ``"incomplete"`` (never ``"simulated"``) on failure/timeout/no-patch.
  - Lexicographic scoring:
      1. verified acceptance checks passed (desc)
      2. elapsed wall-clock seconds (asc)
      3. total recorded cost (asc: worker_calls + retries + coordination +
         idle_waits + cleanup)
    Failures and timeouts always stay on the scoreboard.
  - If heterarchy finishes third, ``heterarchy_finished_third: true`` is
    emitted on the first line of the summary output.
  - Blind acceptance runner runs with ``PYTHONPATH=""`` and captures stdout,
    stderr, exit code, ``git diff --stat``, changed files, and per-test
    pass/fail lines.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

CONTESTANTS: tuple[str, ...] = (
    "fractalpus_4tier",
    "flat_dag_successor",
    "heterarchy",
)

VALID_EVIDENCE_MODES: frozenset[str] = frozenset({"live", "failed", "incomplete"})

_PYTEST_LINE_RE = re.compile(
    r"^(?P<node>[^\s]+::[^\s]+)\s+(?P<status>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b",
    re.MULTILINE,
)


@dataclass
class CostBreakdown:
    """Recorded execution cost components for a single contestant."""

    worker_calls: float = 0.0
    retries: float = 0.0
    coordination: float = 0.0
    idle_waits: float = 0.0
    cleanup: float = 0.0

    @property
    def total(self) -> float:
        return (
            float(self.worker_calls)
            + float(self.retries)
            + float(self.coordination)
            + float(self.idle_waits)
            + float(self.cleanup)
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "CostBreakdown":
        if not data:
            return cls()
        return cls(
            worker_calls=float(data.get("worker_calls", 0.0)),
            retries=float(data.get("retries", 0.0)),
            coordination=float(data.get("coordination", 0.0)),
            idle_waits=float(data.get("idle_waits", 0.0)),
            cleanup=float(data.get("cleanup", 0.0)),
        )

    def to_dict(self) -> dict[str, float]:
        return {
            "worker_calls": float(self.worker_calls),
            "retries": float(self.retries),
            "coordination": float(self.coordination),
            "idle_waits": float(self.idle_waits),
            "cleanup": float(self.cleanup),
            "total": round(self.total, 6),
        }


@dataclass
class AcceptanceResult:
    """Blind independent read-only acceptance evaluation result."""

    patch_id: str
    command: list[str]
    exit_code: int
    passed_checks: int
    total_checks: int
    tests: dict[str, str] = field(default_factory=dict)
    stdout: str = ""
    stderr: str = ""
    diff_stat: str = ""
    changed_files: list[str] = field(default_factory=list)
    elapsed_seconds: float = 0.0
    timed_out: bool = False

    @property
    def passed(self) -> bool:
        return (
            not self.timed_out
            and self.exit_code == 0
            and self.total_checks > 0
            and self.passed_checks == self.total_checks
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "patch_id": self.patch_id,
            "command": list(self.command),
            "exit_code": self.exit_code,
            "passed": self.passed,
            "passed_checks": self.passed_checks,
            "total_checks": self.total_checks,
            "tests": dict(self.tests),
            "stdout": self.stdout,
            "stderr": self.stderr,
            "diff_stat": self.diff_stat,
            "changed_files": list(self.changed_files),
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "timed_out": self.timed_out,
        }


@dataclass
class ContestantResult:
    """Full recorded outcome for one contestant in a live topology race."""

    contestant: str
    patch_id: str
    run_order_index: int
    worktree_path: str
    state_dir: str
    status: str  # "completed" | "failed" | "timeout" | "no_patch"
    evidence_mode: str  # "live" | "failed" | "incomplete" (never "simulated")
    patch_produced: bool
    elapsed_seconds: float
    cost: CostBreakdown
    acceptance: AcceptanceResult | None = None
    error: str = ""
    rank: int = 0

    def sort_key(self) -> tuple[int, int, float, float, str]:
        passed_checks = self.acceptance.passed_checks if self.acceptance else 0
        # Live results with acceptance checks outrank non-live failures if tied at 0
        live_flag = 1 if (self.evidence_mode == "live" and self.patch_produced) else 0
        return (
            -passed_checks,
            -live_flag,
            float(self.elapsed_seconds),
            float(self.cost.total),
            self.contestant,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "contestant": self.contestant,
            "patch_id": self.patch_id,
            "run_order_index": self.run_order_index,
            "worktree_path": self.worktree_path,
            "state_dir": self.state_dir,
            "status": self.status,
            "evidence_mode": self.evidence_mode,
            "patch_produced": self.patch_produced,
            "elapsed_seconds": round(self.elapsed_seconds, 6),
            "cost": self.cost.to_dict(),
            "acceptance": self.acceptance.to_dict() if self.acceptance else None,
            "error": self.error,
        }


def rotated_order(contestants: tuple[str, ...] = CONTESTANTS, rotation: int = 0) -> list[str]:
    """Return contestants in a deterministically rotated execution order."""
    n = len(contestants)
    if n == 0:
        return []
    shift = rotation % n
    return list(contestants[shift:]) + list(contestants[:shift])


def make_anonymized_patch_id(race_id: str, contestant: str, base_ref: str) -> str:
    """Create a deterministic anonymized patch ID for blind evaluation."""
    digest = hashlib.sha256(f"{race_id}:{base_ref}:{contestant}".encode("utf-8")).hexdigest()[:12]
    return f"patch-{digest}"


def _run_git(repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        check=check,
    )


def create_isolated_worktree(
    repo_root: Path,
    base_ref: str,
    worktree_path: Path,
    branch_name: str,
) -> Path:
    """Create (or reuse) an isolated git worktree at ``base_ref``."""
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    if worktree_path.exists():
        # Reuse existing worktree if already checked out
        return worktree_path
    _run_git(
        repo_root,
        ["worktree", "add", "-B", branch_name, str(worktree_path), base_ref],
        check=True,
    )
    return worktree_path


def get_diff_summary(worktree_path: Path, base_ref: str) -> tuple[str, list[str], bool]:
    """Return ``(diff_stat, changed_files, patch_produced)`` against ``base_ref``."""
    stat_proc = _run_git(worktree_path, ["diff", "--stat", base_ref], check=False)
    names_proc = _run_git(worktree_path, ["diff", "--name-only", base_ref], check=False)
    status_proc = _run_git(worktree_path, ["status", "--porcelain"], check=False)

    changed_files = [line.strip() for line in names_proc.stdout.splitlines() if line.strip()]
    untracked = [
        line[3:].strip()
        for line in status_proc.stdout.splitlines()
        if line.startswith("?? ") and line[3:].strip()
    ]
    all_files = sorted(set(changed_files + untracked))
    patch_produced = bool(all_files)
    diff_stat = stat_proc.stdout.strip()
    if not diff_stat and untracked:
        diff_stat = f"{len(untracked)} untracked file(s): {', '.join(untracked)}"
    return diff_stat, all_files, patch_produced


def parse_pytest_results(stdout: str, stderr: str) -> dict[str, str]:
    """Parse per-test pass/fail outcomes from pytest ``-v`` output."""
    combined = f"{stdout}\n{stderr}"
    tests: dict[str, str] = {}
    for match in _PYTEST_LINE_RE.finditer(combined):
        tests[match.group("node")] = match.group("status")
    return tests


def run_blind_acceptance(
    worktree_path: Path,
    base_ref: str,
    patch_id: str,
    acceptance_cmd: list[str],
    *,
    timeout_seconds: float = 120.0,
    extra_env: dict[str, str] | None = None,
) -> AcceptanceResult:
    """Run the pinned independent acceptance command with ``PYTHONPATH=""``."""
    diff_stat, changed_files, _ = get_diff_summary(worktree_path, base_ref)

    env = os.environ.copy()
    # Enforce clean import resolution so tests never accidentally import parent tree
    env["PYTHONPATH"] = ""
    if extra_env:
        env.update(extra_env)

    t0 = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            acceptance_cmd,
            cwd=str(worktree_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        exit_code = proc.returncode
        stdout = proc.stdout
        stderr = proc.stderr
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        stdout = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        stderr = ((exc.stderr or "") if isinstance(exc.stderr, str) else "") + "\n[ACCEPTANCE TIMEOUT]"
    elapsed = time.monotonic() - t0

    tests = parse_pytest_results(stdout, stderr)
    if tests:
        passed_checks = sum(1 for status in tests.values() if status in {"PASSED", "XFAIL"})
        total_checks = len(tests)
    else:
        passed_checks = 1 if (not timed_out and exit_code == 0) else 0
        total_checks = 1

    return AcceptanceResult(
        patch_id=patch_id,
        command=list(acceptance_cmd),
        exit_code=exit_code,
        passed_checks=passed_checks,
        total_checks=total_checks,
        tests=tests,
        stdout=stdout,
        stderr=stderr,
        diff_stat=diff_stat,
        changed_files=changed_files,
        elapsed_seconds=elapsed,
        timed_out=timed_out,
    )


def _execute_contestant_command(
    contestant: str,
    worktree_path: Path,
    contestant_state_dir: Path,
    command: list[str] | None,
    timeout_seconds: float,
) -> tuple[str, float, str, CostBreakdown]:
    """Run a contestant's real builder command in its isolated worktree."""
    if not command:
        return "no_patch", 0.0, f"no runner command configured for {contestant}", CostBreakdown()

    contestant_state_dir.mkdir(parents=True, exist_ok=True)
    cost_file = contestant_state_dir / "cost.json"
    env = os.environ.copy()
    env["RACE_CONTESTANT"] = contestant
    env["RACE_WORKTREE"] = str(worktree_path)
    env["RACE_STATE_DIR"] = str(contestant_state_dir)
    env["RACE_COST_FILE"] = str(cost_file)

    t0 = time.monotonic()
    try:
        proc = subprocess.run(
            command,
            cwd=str(worktree_path),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
        elapsed = time.monotonic() - t0
        cost = CostBreakdown()
        if cost_file.exists():
            try:
                cost = CostBreakdown.from_dict(json.loads(cost_file.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError):
                cost = CostBreakdown(worker_calls=1.0)
        else:
            cost = CostBreakdown(worker_calls=1.0)

        if proc.returncode != 0:
            return "failed", elapsed, proc.stderr.strip() or f"exit_code={proc.returncode}", cost
        return "completed", elapsed, "", cost
    except subprocess.TimeoutExpired:
        elapsed = time.monotonic() - t0
        return "timeout", elapsed, f"timed out after {timeout_seconds}s", CostBreakdown(worker_calls=1.0)


def _load_spec(spec_path: Path) -> dict[str, Any]:
    data = json.loads(spec_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Race spec must be a JSON object")
    if "acceptance_cmd" not in data or not isinstance(data["acceptance_cmd"], list):
        raise ValueError("Race spec must include 'acceptance_cmd' as a list of strings")
    return data


def _build_report(
    *,
    race_id: str,
    mode: str,
    repo_root: Path,
    base_ref: str,
    order: list[str],
    results: list[ContestantResult],
    rehearsal: bool,
) -> dict[str, Any]:
    ranked = sorted(results, key=lambda r: r.sort_key())
    for idx, item in enumerate(ranked, start=1):
        item.rank = idx

    heterarchy_rank = next((r.rank for r in ranked if r.contestant == "heterarchy"), None)
    heterarchy_finished_third = heterarchy_rank == 3

    # Overall evidence_mode is "live" only if at least one real patch was evaluated live
    # and never "simulated".
    has_live = any(r.evidence_mode == "live" for r in ranked)
    all_live = all(r.evidence_mode == "live" for r in ranked)
    overall_mode = "live" if all_live else ("incomplete" if has_live else "failed")

    winner = ranked[0].contestant if ranked and ranked[0].acceptance and ranked[0].acceptance.passed else None

    # Compatible feedback block for scripts/octopus_cycle.py and scripts/possibility_frontier.py
    frontier_feedback = {
        "schema": "fractalpus.live_topology_race.v1",
        "race_id": race_id,
        "mode": mode,
        "rehearsal": rehearsal,
        "scored_holdout": not rehearsal,
        "evidence_mode": overall_mode,
        "winner": winner,
        "heterarchy_finished_third": heterarchy_finished_third,
        "scores": {
            r.contestant: {
                "rank": r.rank,
                "passed": bool(r.acceptance and r.acceptance.passed),
                "passed_checks": r.acceptance.passed_checks if r.acceptance else 0,
                "total_checks": r.acceptance.total_checks if r.acceptance else 0,
                "elapsed_seconds": round(r.elapsed_seconds, 6),
                "total_cost": round(r.cost.total, 6),
                "evidence_mode": r.evidence_mode,
                "status": r.status,
            }
            for r in ranked
        },
    }

    return {
        "schema": "fractalpus.live_topology_race.v1",
        "race_id": race_id,
        "mode": mode,
        "rehearsal": rehearsal,
        "repo_root": str(repo_root),
        "base_ref": base_ref,
        "run_order": order,
        "evidence_mode": overall_mode,
        "heterarchy_finished_third": heterarchy_finished_third,
        "winner": winner,
        "results": [r.to_dict() for r in ranked],
        "frontier_feedback": frontier_feedback,
    }


def format_text_summary(report: dict[str, Any]) -> str:
    """Render a concise human-readable scoreboard.

    If heterarchy finished third, ``heterarchy_finished_third: true`` is
    emitted on the very first line.
    """
    lines: list[str] = []
    if report.get("heterarchy_finished_third"):
        lines.append("heterarchy_finished_third: true")
    else:
        lines.append("heterarchy_finished_third: false")

    lines.append(
        f"race_id={report['race_id']} mode={report['mode']} "
        f"rehearsal={report['rehearsal']} evidence_mode={report['evidence_mode']} "
        f"winner={report.get('winner') or 'NONE'}"
    )
    lines.append("rank | contestant | status | evidence_mode | checks | elapsed_s | total_cost | patch_id")
    for r in report["results"]:
        acc = r.get("acceptance")
        checks = f"{acc['passed_checks']}/{acc['total_checks']}" if acc else "0/0"
        lines.append(
            f"{r['rank']} | {r['contestant']} | {r['status']} | {r['evidence_mode']} | "
            f"{checks} | {r['elapsed_seconds']:.3f} | {r['cost']['total']:.3f} | {r['patch_id']}"
        )
    return "\n".join(lines)


def run_race(
    *,
    repo_root: Path,
    base_ref: str,
    spec: dict[str, Any],
    state_dir: Path,
    resume: bool = False,
    blind_eval: bool = False,
    runner_override: Callable[[str, Path, Path], tuple[str, float, str, CostBreakdown]] | None = None,
) -> dict[str, Any]:
    """Execute or resume a real 3-way isolated live engineering race."""
    race_id = str(spec.get("race_id") or f"race-{base_ref[:8]}")
    mode = str(spec.get("mode") or "live_issue")
    rehearsal = bool(spec.get("rehearsal", mode == "rehearsal"))
    rotation = int(spec.get("rotation", 0))
    timeout_seconds = float(spec.get("timeout_seconds", 120.0))
    acceptance_timeout = float(spec.get("acceptance_timeout_seconds", 120.0))
    acceptance_cmd = [str(x) for x in spec["acceptance_cmd"]]
    contestant_commands: dict[str, list[str]] = spec.get("contestant_commands", {})

    state_dir.mkdir(parents=True, exist_ok=True)
    results_dir = state_dir / "contestants"
    worktrees_dir = state_dir / "worktrees"
    blind_manifest_path = state_dir / "blind_manifest.json"
    report_path = state_dir / "race_report.json"

    order = rotated_order(CONTESTANTS, rotation=rotation)
    blind_map: dict[str, str] = {}
    results: list[ContestantResult] = []

    for idx, contestant in enumerate(order):
        patch_id = make_anonymized_patch_id(race_id, contestant, base_ref)
        blind_map[patch_id] = contestant

        c_state_dir = results_dir / contestant
        c_state_dir.mkdir(parents=True, exist_ok=True)
        c_result_file = c_state_dir / "result.json"

        wt_path = worktrees_dir / contestant
        branch_name = f"race/{race_id}/{contestant}"

        if resume and c_result_file.exists() and not blind_eval:
            saved = json.loads(c_result_file.read_text(encoding="utf-8"))
            acc_data = saved.get("acceptance")
            acc = AcceptanceResult(
                patch_id=acc_data["patch_id"],
                command=acc_data["command"],
                exit_code=acc_data["exit_code"],
                passed_checks=acc_data["passed_checks"],
                total_checks=acc_data["total_checks"],
                tests=acc_data.get("tests", {}),
                stdout=acc_data.get("stdout", ""),
                stderr=acc_data.get("stderr", ""),
                diff_stat=acc_data.get("diff_stat", ""),
                changed_files=acc_data.get("changed_files", []),
                elapsed_seconds=acc_data.get("elapsed_seconds", 0.0),
                timed_out=acc_data.get("timed_out", False),
            ) if acc_data else None
            results.append(
                ContestantResult(
                    contestant=saved["contestant"],
                    patch_id=saved["patch_id"],
                    run_order_index=saved["run_order_index"],
                    worktree_path=saved["worktree_path"],
                    state_dir=saved["state_dir"],
                    status=saved["status"],
                    evidence_mode=saved["evidence_mode"],
                    patch_produced=saved["patch_produced"],
                    elapsed_seconds=saved["elapsed_seconds"],
                    cost=CostBreakdown.from_dict(saved.get("cost")),
                    acceptance=acc,
                    error=saved.get("error", ""),
                )
            )
            continue

        create_isolated_worktree(repo_root, base_ref, wt_path, branch_name)

        if blind_eval:
            # Re-evaluate existing worktree patches blindly without re-running builders
            status = "completed"
            elapsed = 0.0
            error = ""
            cost = CostBreakdown()
            if c_result_file.exists():
                prev = json.loads(c_result_file.read_text(encoding="utf-8"))
                status = prev.get("status", status)
                elapsed = float(prev.get("elapsed_seconds", 0.0))
                error = prev.get("error", "")
                cost = CostBreakdown.from_dict(prev.get("cost"))
        elif runner_override is not None:
            status, elapsed, error, cost = runner_override(contestant, wt_path, c_state_dir)
        else:
            cmd = contestant_commands.get(contestant)
            status, elapsed, error, cost = _execute_contestant_command(
                contestant, wt_path, c_state_dir, cmd, timeout_seconds
            )

        _, _, patch_produced = get_diff_summary(wt_path, base_ref)

        acceptance: AcceptanceResult | None = None
        if patch_produced and status not in {"timeout"}:
            acceptance = run_blind_acceptance(
                wt_path,
                base_ref,
                patch_id,
                acceptance_cmd,
                timeout_seconds=acceptance_timeout,
            )
            evidence_mode = "live" if not acceptance.timed_out else "incomplete"
            if status == "completed" and not acceptance.passed:
                status = "failed"
        else:
            evidence_mode = "failed" if status in {"timeout", "failed", "no_patch"} else "incomplete"
            if not patch_produced and status == "completed":
                status = "no_patch"
                error = error or "contestant exited 0 without producing a patch"

        res = ContestantResult(
            contestant=contestant,
            patch_id=patch_id,
            run_order_index=idx,
            worktree_path=str(wt_path),
            state_dir=str(c_state_dir),
            status=status,
            evidence_mode=evidence_mode,
            patch_produced=patch_produced,
            elapsed_seconds=elapsed,
            cost=cost,
            acceptance=acceptance,
            error=error,
        )
        c_result_file.write_text(json.dumps(res.to_dict(), indent=2), encoding="utf-8")
        results.append(res)

    blind_manifest_path.write_text(json.dumps(blind_map, indent=2), encoding="utf-8")

    report = _build_report(
        race_id=race_id,
        mode=mode,
        repo_root=repo_root,
        base_ref=base_ref,
        order=order,
        results=results,
        rehearsal=rehearsal,
    )
    report_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Real (non-simulated) 3-way live engineering race harness."
    )
    parser.add_argument("--repo-root", required=True, help="Path to source git repository.")
    parser.add_argument("--base-ref", required=True, help="Pinned base commit SHA or ref.")
    parser.add_argument("--spec", required=True, help="Path to JSON race spec.")
    parser.add_argument("--state-dir", required=True, help="Directory for worktrees and state.")
    parser.add_argument("--resume", action="store_true", help="Resume completed contestants.")
    parser.add_argument(
        "--blind-eval",
        action="store_true",
        help="Re-run blind independent acceptance checks on existing worktrees.",
    )
    parser.add_argument(
        "--format",
        choices=("json", "text"),
        default="text",
        help="Output format (default: text).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    repo_root = Path(args.repo_root).resolve()
    spec = _load_spec(Path(args.spec).resolve())
    state_dir = Path(args.state_dir).resolve()

    report = run_race(
        repo_root=repo_root,
        base_ref=args.base_ref,
        spec=spec,
        state_dir=state_dir,
        resume=args.resume,
        blind_eval=args.blind_eval,
    )

    if args.format == "json":
        print(json.dumps(report, indent=2))
    else:
        print(format_text_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
