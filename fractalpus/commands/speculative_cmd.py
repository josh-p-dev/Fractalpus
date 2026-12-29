"""Self-registering cellular CLI command: ``fractalpus speculative``."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs

_VALID_CANDIDATES: frozenset[int] = frozenset({1, 2, 3})


def _resolve_paths(args: argparse.Namespace) -> tuple[Path, Path, Path, Path]:
    repo_root_raw = getattr(args, "repo_root", None)
    repo_root = Path(repo_root_raw).resolve() if repo_root_raw else Path(".").resolve()
    state_dir_raw = getattr(args, "state_dir", None)
    state_dir = (
        Path(state_dir_raw).resolve()
        if state_dir_raw
        else (repo_root / ".ops" / "speculative")
    )
    lessons_path = state_dir / "lessons.jsonl"
    receipts_dir = state_dir / "receipts"
    return repo_root, state_dir, lessons_path, receipts_dir


def _is_git_repo(repo_root: Path) -> bool:
    if (repo_root / ".git").exists():
        return True
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
    except OSError:
        return False


def _count_valid_lessons(lessons_path: Path) -> int:
    if not lessons_path.is_file():
        return 0
    count = 0
    with lessons_path.open("r", encoding="utf-8") as handle:
        for line in handle:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                count += 1
    return count


def _emit_error(message: str, *, as_json: bool, exit_code: int = 2) -> int:
    if as_json:
        print(json.dumps({"error": message, "ok": False}, indent=2))
    print(f"error: {message}", file=sys.stderr)
    return exit_code


def _add_common_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--state-dir",
        default=None,
        help="State directory for lessons and receipts (defaults to <repo-root>/.ops/speculative).",
    )
    parser.add_argument(
        "--repo-root",
        default=None,
        help="Target repository root (defaults to current working directory).",
    )
    parser.add_argument(
        "--lessons-limit",
        type=int,
        default=10,
        help="Maximum number of recent lessons to load (default: 10).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "speculative",
        help="Speculative worktree execution gate, status, and tournament racer.",
    )
    sub = parser.add_subparsers(dest="speculative_action", required=True)

    p_status = sub.add_parser(
        "status",
        help="Report readiness of the speculative execution engine.",
    )
    _add_common_flags(p_status)

    p_race = sub.add_parser(
        "race",
        help="Plan or execute a speculative worktree tournament race.",
    )
    p_race.add_argument(
        "--task",
        required=True,
        help="Task description evaluated by the epistemic uncertainty gate.",
    )
    p_race.add_argument(
        "--candidates",
        type=int,
        default=None,
        help="Explicitly override candidate arm count (1, 2, or 3).",
    )
    p_race.add_argument(
        "--failure-streak",
        type=int,
        default=0,
        help="Consecutive prior failure count fed to the uncertainty gate.",
    )
    p_race.add_argument(
        "--previous-error",
        action="append",
        default=[],
        help="Prior error message to inform uncertainty scoring (repeatable).",
    )
    p_race.add_argument(
        "--base-ref",
        default="HEAD",
        help="Git ref used as the worktree base commit (default: HEAD).",
    )
    p_race.add_argument(
        "--worktree-base",
        default=None,
        help="Directory under which ephemeral speculative worktrees are created.",
    )
    p_race.add_argument(
        "--test-target",
        action="append",
        default=[],
        help="Pytest target passed to the S0 verification gate (repeatable).",
    )
    p_race.add_argument(
        "--arm-command",
        default=None,
        help="Shell command executed inside each arm's isolated git worktree.",
    )
    p_race.add_argument(
        "--no-pytest",
        action="store_true",
        help="Skip pytest S0 verification gate.",
    )
    p_race.add_argument(
        "--no-ruff",
        action="store_true",
        help="Skip ruff S0 verification gate.",
    )
    p_race.add_argument(
        "--no-airlock",
        action="store_true",
        help="Skip secret/local-path airlock S0 check.",
    )
    p_race.add_argument(
        "--no-adversarial-judge",
        action="store_true",
        help="Skip cross-family adversarial judge pass.",
    )
    p_race.add_argument(
        "--dry-run",
        action="store_true",
        help="Emit speculation plan and recent lessons without creating worktrees.",
    )
    _add_common_flags(p_race)

    parser.set_defaults(func=cmd_speculative)
    return parser


def _handle_status(args: argparse.Namespace) -> int:
    from fractalpus.speculative.lesson_harvester import load_recent_lessons
    from fractalpus.speculative.tournament_judge import verify_receipt_hmac
    from fractalpus.speculative.worktree_race import (
        read_system_pressure,
        verify_zero_leaked_worktrees,
    )

    repo_root, state_dir, lessons_path, receipts_dir = _resolve_paths(args)
    lessons_limit = max(0, int(args.lessons_limit))

    jev_error: str | None = None
    try:
        from fractalpus import jev_adapter

        jev_configured = bool(jev_adapter.is_configured())
    except Exception as exc:
        jev_configured = False
        jev_error = f"{type(exc).__name__}: {exc}"

    system_pressure = read_system_pressure()

    if _is_git_repo(repo_root):
        worktrees = verify_zero_leaked_worktrees(repo_root)
    else:
        worktrees = {
            "clean": True,
            "skipped": True,
            "reason": "not_a_git_repo",
            "leaked_worktrees": [],
            "leaked_branches": [],
        }

    total_lessons = _count_valid_lessons(lessons_path)
    recent_lessons = load_recent_lessons(lessons_path, limit=lessons_limit)

    receipt_files: list[Path] = []
    if receipts_dir.is_dir():
        receipt_files = sorted(
            (p for p in receipts_dir.iterdir() if p.is_file() and p.suffix == ".json"),
            key=lambda p: (p.stat().st_mtime, p.name),
            reverse=True,
        )

    recent_receipts: list[dict[str, Any]] = []
    for path in receipt_files[:5]:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            recent_receipts.append(
                {
                    "path": str(path),
                    "tournament_id": path.stem,
                    "winner_arm_id": None,
                    "timestamp_utc": None,
                    "hmac_valid": False,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
            continue
        if not isinstance(data, dict):
            recent_receipts.append(
                {
                    "path": str(path),
                    "tournament_id": path.stem,
                    "winner_arm_id": None,
                    "timestamp_utc": None,
                    "hmac_valid": False,
                    "error": "invalid_receipt_payload",
                }
            )
            continue
        recent_receipts.append(
            {
                "path": str(path),
                "tournament_id": data.get("tournament_id") or path.stem,
                "winner_arm_id": data.get("winner_arm_id"),
                "timestamp_utc": data.get("timestamp_utc"),
                "hmac_valid": bool(verify_receipt_hmac(data)),
            }
        )

    payload: dict[str, Any] = {
        "repo_root": str(repo_root),
        "state_dir": str(state_dir),
        "jev_configured": jev_configured,
        "system_pressure": system_pressure,
        "worktrees": worktrees,
        "lessons": {
            "path": str(lessons_path),
            "count": total_lessons,
            "recent": recent_lessons,
        },
        "receipts": {
            "dir": str(receipts_dir),
            "count": len(receipt_files),
            "recent": recent_receipts,
        },
    }
    if jev_error is not None:
        payload["jev_error"] = jev_error

    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        wt_state = "skipped" if worktrees.get("skipped") else ("clean" if worktrees.get("clean") else "leaked")
        print(
            f"speculative status: jev_configured={jev_configured} "
            f"worktrees={wt_state} "
            f"lessons={total_lessons} "
            f"receipts={len(receipt_files)} "
            f"ram_mb={system_pressure.get('free_ram_mb')} "
            f"cpu_pct={system_pressure.get('cpu_pct')}"
        )
        if jev_error is not None:
            print(f"  jev_error={jev_error}")
    return 0


def _handle_race(args: argparse.Namespace) -> int:
    from fractalpus.speculative.lesson_harvester import (
        harvest_loser_lessons,
        load_recent_lessons,
    )
    from fractalpus.speculative.tournament_judge import (
        judge_candidates,
        verify_receipt_hmac,
    )
    from fractalpus.speculative.uncertainty_gate import (
        _build_diverse_arms,
        evaluate_speculation_k,
    )
    from fractalpus.speculative.worktree_race import (
        SpeculativeWorktreeRace,
        verify_zero_leaked_worktrees,
    )

    as_json = bool(args.as_json)
    task = str(args.task or "").strip()
    if not task:
        return _emit_error("--task must be a non-empty string.", as_json=as_json, exit_code=2)

    candidates_override: int | None = args.candidates
    if candidates_override is not None and candidates_override not in _VALID_CANDIDATES:
        return _emit_error(
            f"--candidates must be one of {sorted(_VALID_CANDIDATES)}, got {candidates_override!r}.",
            as_json=as_json,
            exit_code=2,
        )

    repo_root, state_dir, lessons_path, receipts_dir = _resolve_paths(args)
    lessons_limit = max(0, int(args.lessons_limit))
    worktree_base = Path(args.worktree_base).resolve() if args.worktree_base else None

    plan = evaluate_speculation_k(
        task,
        failure_streak=int(args.failure_streak or 0),
        previous_errors=list(args.previous_error or ()),
    )

    if candidates_override is not None:
        if candidates_override < len(plan.diverse_arms):
            plan.diverse_arms = list(plan.diverse_arms[:candidates_override])
        elif candidates_override > len(plan.diverse_arms):
            plan.diverse_arms = _build_diverse_arms(candidates_override)
        plan.k = candidates_override
        plan.rationale = (
            f"{plan.rationale} [explicit override: --candidates {candidates_override}]"
        )

    recent_lessons = load_recent_lessons(lessons_path, limit=lessons_limit)

    if args.dry_run:
        payload: dict[str, Any] = {
            "mode": "dry_run",
            "plan": plan.to_dict(),
            "recent_lessons": recent_lessons,
            "worktree_config": {
                "repo_root": str(repo_root),
                "state_dir": str(state_dir),
                "base_ref": args.base_ref,
                "worktree_base": str(worktree_base) if worktree_base is not None else None,
                "candidates": plan.k,
            },
        }
        if as_json:
            print(json.dumps(payload, indent=2))
        else:
            print(
                f"speculative race [dry-run]: k={plan.k} "
                f"jev_status={plan.jev_status} "
                f"arms={[arm.arm_id for arm in plan.diverse_arms]} "
                f"recent_lessons={len(recent_lessons)}"
            )
            print(f"  rationale: {plan.rationale}")
        return 0

    if not _is_git_repo(repo_root):
        return _emit_error(
            f"repo_root is not a git repository: {repo_root}",
            as_json=as_json,
            exit_code=2,
        )

    arm_command = args.arm_command

    def _executor_fn(arm: Any, worktree_path: Path) -> dict[str, Any]:
        if not arm_command:
            return {
                "mode": "inspect_only",
                "arm_id": arm.arm_id,
                "strategy": arm.prompt_strategy,
            }
        env = dict(os.environ)
        env.update(
            {
                "FRACTALPUS_SPEC_ARM_ID": str(arm.arm_id),
                "FRACTALPUS_SPEC_MODEL_FAMILY": str(arm.model_family),
                "FRACTALPUS_SPEC_MODEL_SLUG": str(arm.model_slug),
                "FRACTALPUS_SPEC_STRATEGY": str(arm.prompt_strategy),
                "FRACTALPUS_SPEC_ROLE_BIAS": str(arm.role_bias),
                "FRACTALPUS_SPEC_TASK": task,
            }
        )
        proc = subprocess.run(
            arm_command,
            shell=True,
            cwd=str(worktree_path),
            env=env,
            capture_output=True,
            text=True,
            check=False,
            **headless_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            snippet = f": {detail[:500]}" if detail else ""
            raise RuntimeError(f"arm command exited {proc.returncode}{snippet}")
        return {
            "mode": "arm_command",
            "arm_id": arm.arm_id,
            "returncode": proc.returncode,
            "stdout_snippet": (proc.stdout or "")[:500],
        }

    try:
        with SpeculativeWorktreeRace(
            repo_root,
            plan,
            worktree_base=worktree_base,
            base_ref=args.base_ref,
        ) as race:
            outcomes = race.run(_executor_fn)
            receipt = judge_candidates(
                outcomes,
                test_targets=list(args.test_target or ()),
                run_pytest=not args.no_pytest,
                run_ruff=not args.no_ruff,
                run_airlock=not args.no_airlock,
                enable_adversarial_judge=not args.no_adversarial_judge,
                jev_call_id=plan.jev_call_id,
            )
            receipts_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = receipts_dir / f"{receipt.tournament_id}.json"
            receipt_path.write_text(
                json.dumps(receipt.to_dict(), indent=2),
                encoding="utf-8",
            )

            winner = next(
                (o for o in outcomes if o.arm_id == receipt.winner_arm_id),
                None,
            )
            losers = [
                o for o in outcomes if o.arm_id != receipt.winner_arm_id
            ]
            harvested = harvest_loser_lessons(
                winner,
                losers,
                s0_receipts=receipt.s0_receipts,
                adversarial_critique=receipt.adversarial_critique,
                output_path=lessons_path,
                tournament_id=receipt.tournament_id,
            )
    except Exception as exc:
        return _emit_error(
            f"speculative race failed: {type(exc).__name__}: {exc}",
            as_json=as_json,
            exit_code=1,
        )

    leak_check = verify_zero_leaked_worktrees(repo_root)
    hmac_valid = bool(verify_receipt_hmac(receipt))

    outcomes_summary = [
        {
            "arm_id": o.arm_id,
            "model_family": o.model_family,
            "status": o.status,
            "files_changed": list(o.files_changed),
            "insertions": o.insertions,
            "deletions": o.deletions,
            "net_loc_delta": o.net_loc_delta,
            "latency_ms": o.latency_ms,
            "error": o.error,
        }
        for o in outcomes
    ]

    result_payload: dict[str, Any] = {
        "mode": "live",
        "plan": plan.to_dict(),
        "receipt": receipt.to_dict(),
        "hmac_valid": hmac_valid,
        "receipt_path": str(receipt_path),
        "harvested_lessons": harvested,
        "lessons_path": str(lessons_path),
        "worktree_leak_check": leak_check,
        "outcomes_summary": outcomes_summary,
    }

    if as_json:
        print(json.dumps(result_payload, indent=2))
    else:
        print(
            f"speculative race [live]: tournament_id={receipt.tournament_id} "
            f"winner={receipt.winner_arm_id} "
            f"hmac_valid={hmac_valid} "
            f"clean_worktrees={leak_check['clean']} "
            f"lessons_harvested={len(harvested)} "
            f"receipt={receipt_path}"
        )

    ok = (
        receipt.winner_arm_id is not None
        and hmac_valid
        and bool(leak_check.get("clean"))
    )
    return 0 if ok else 1


def cmd_speculative(args: argparse.Namespace) -> int:
    action = getattr(args, "speculative_action", None)
    if action == "status":
        return _handle_status(args)
    if action == "race":
        return _handle_race(args)
    print(f"error: unknown speculative action {action!r}", file=sys.stderr)
    return 2


COMMAND_SPEC = CommandSpec(
    name="speculative",
    help="Speculative worktree execution gate, status, and tournament racer.",
    register_parser=register_parser,
    handler=cmd_speculative,
    group="speculative",
)
