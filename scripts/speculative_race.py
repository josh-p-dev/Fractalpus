#!/usr/bin/env python3
"""Speculative parallel branch race helper.

Benchmarks 2+ candidate commands (optionally in separate working directories)
against an objective oracle command in parallel and reports the fastest passing
candidate with structured JSON receipts.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Sequence

TAIL_CHARS = 2000


@dataclass(frozen=True)
class CandidateSpec:
    name: str
    cwd: str
    command: str


@dataclass(frozen=True)
class CandidateResult:
    name: str
    cwd: str
    command: str
    candidate_rc: int | None
    candidate_elapsed_s: float
    candidate_timed_out: bool
    candidate_stdout_tail: str
    candidate_stderr_tail: str
    oracle_command: str | None
    oracle_rc: int | None
    oracle_elapsed_s: float
    oracle_timed_out: bool
    oracle_stdout_tail: str
    oracle_stderr_tail: str
    total_elapsed_s: float
    passed: bool


def _tail(value: str | bytes | None, limit: int = TAIL_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace")
    else:
        text = value
    if len(text) <= limit:
        return text
    return text[-limit:]


def parse_candidate_spec(raw: str) -> CandidateSpec:
    """Parse ``name::cmd`` or ``name::cwd::cmd`` into a :class:`CandidateSpec`."""
    parts = raw.split("::", 2)
    if len(parts) == 2:
        name, command = parts
        cwd = str(Path.cwd())
    elif len(parts) == 3:
        name, cwd, command = parts
    else:
        raise ValueError(
            f"Invalid --candidate spec {raw!r}: expected 'name::cmd' or 'name::cwd::cmd'."
        )

    name = name.strip()
    cwd = cwd.strip()
    command = command.strip()

    if not name:
        raise ValueError(f"Invalid --candidate spec {raw!r}: name must be non-empty.")
    if not command:
        raise ValueError(f"Invalid --candidate spec {raw!r}: command must be non-empty.")
    if not cwd or not Path(cwd).is_dir():
        raise ValueError(f"Invalid --candidate spec {raw!r}: cwd does not exist or is not a directory: {cwd!r}.")

    return CandidateSpec(name=name, cwd=str(Path(cwd).resolve()), command=command)


def _run_shell_command(command: str, cwd: str, timeout: float) -> tuple[int | None, float, bool, str, str]:
    start = time.monotonic()
    try:
        completed = subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        elapsed = round(time.monotonic() - start, 6)
        return (
            completed.returncode,
            elapsed,
            False,
            _tail(completed.stdout),
            _tail(completed.stderr),
        )
    except subprocess.TimeoutExpired as exc:
        elapsed = round(time.monotonic() - start, 6)
        return (
            None,
            elapsed,
            True,
            _tail(exc.stdout),
            _tail(exc.stderr),
        )


def run_candidate(spec: CandidateSpec, oracle_command: str | None, timeout: float) -> CandidateResult:
    cand_rc, cand_elapsed, cand_timed_out, cand_out, cand_err = _run_shell_command(
        spec.command, spec.cwd, timeout
    )

    oracle_rc: int | None = None
    oracle_elapsed = 0.0
    oracle_timed_out = False
    oracle_out = ""
    oracle_err = ""

    if oracle_command is not None and not cand_timed_out and cand_rc == 0:
        oracle_rc, oracle_elapsed, oracle_timed_out, oracle_out, oracle_err = _run_shell_command(
            oracle_command, spec.cwd, timeout
        )

    oracle_passed = (
        True if oracle_command is None else (not oracle_timed_out and oracle_rc == 0)
    )
    passed = (not cand_timed_out) and (cand_rc == 0) and oracle_passed
    total_elapsed = round(cand_elapsed + oracle_elapsed, 6)

    return CandidateResult(
        name=spec.name,
        cwd=spec.cwd,
        command=spec.command,
        candidate_rc=cand_rc,
        candidate_elapsed_s=cand_elapsed,
        candidate_timed_out=cand_timed_out,
        candidate_stdout_tail=cand_out,
        candidate_stderr_tail=cand_err,
        oracle_command=oracle_command,
        oracle_rc=oracle_rc,
        oracle_elapsed_s=oracle_elapsed,
        oracle_timed_out=oracle_timed_out,
        oracle_stdout_tail=oracle_out,
        oracle_stderr_tail=oracle_err,
        total_elapsed_s=total_elapsed,
        passed=passed,
    )


def run_race(
    candidates: Sequence[CandidateSpec],
    oracle_command: str | None,
    timeout: float = 300.0,
    max_workers: int | None = None,
) -> dict[str, object]:
    if len(candidates) < 2:
        raise ValueError("At least 2 candidates are required for a speculative race.")

    seen_names: set[str] = set()
    for spec in candidates:
        if spec.name in seen_names:
            raise ValueError(f"Duplicate candidate name: {spec.name!r}")
        seen_names.add(spec.name)

    workers = len(candidates) if max_workers is None else max_workers
    if workers < 1:
        raise ValueError("--max-workers must be >= 1.")

    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = [
            executor.submit(run_candidate, spec, oracle_command, timeout)
            for spec in candidates
        ]
        results = [future.result() for future in futures]

    passing = [res for res in results if res.passed]
    passing.sort(key=lambda res: (res.total_elapsed_s, res.name))
    winner = passing[0].name if passing else None

    return {
        "winner": winner,
        "all_failed": winner is None,
        "oracle_command": oracle_command,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "candidates": [asdict(res) for res in results],
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Race 2+ candidate commands/worktrees in parallel against an objective "
            "oracle command and report the fastest passing candidate."
        )
    )
    parser.add_argument(
        "--candidate",
        dest="candidates",
        action="append",
        required=True,
        help="Candidate spec formatted as 'name::cmd' or 'name::cwd::cmd'. Repeatable (>= 2 required).",
    )
    parser.add_argument(
        "--oracle",
        default=None,
        help="Objective oracle command run in each candidate's cwd only if the candidate exits 0.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=300.0,
        help="Per-command timeout in seconds (default: 300.0).",
    )
    parser.add_argument(
        "--max-workers",
        type=int,
        default=None,
        help="Maximum parallel workers (default: number of candidates).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Optional path to write the structured JSON receipt.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if len(args.candidates) < 2:
            raise ValueError("At least 2 --candidate arguments are required.")
        if args.timeout <= 0:
            raise ValueError("--timeout must be > 0.")

        specs = [parse_candidate_spec(raw) for raw in args.candidates]
        receipt = run_race(
            candidates=specs,
            oracle_command=args.oracle,
            timeout=args.timeout,
            max_workers=args.max_workers,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    payload = json.dumps(receipt, indent=2)
    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(payload + "\n", encoding="utf-8")

    print(payload)
    return 0 if receipt["winner"] is not None else 1


if __name__ == "__main__":
    raise SystemExit(main())
