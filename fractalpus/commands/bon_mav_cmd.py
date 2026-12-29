"""Cellular CLI command: ``fractalpus bon-mav`` (Aspect-Decomposed BoN-MAV PR verifier)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

from fractalpus.bon_mav.tot_evalue_coding_race import (
    DEFAULT_ALGORITHMIC_STRATEGIES,
    DEFAULT_PRUNE_THRESHOLD,
    BranchStrategySpec,
    RaceConfig,
    run_tot_evalue_coding_race,
)
from fractalpus.bon_mav.verifier import list_aspects, verify_diff
from fractalpus.budget.ledger import BudgetLedger
from fractalpus.commands import CommandSpec
from fractalpus.infra.subprocess_util import headless_subprocess_kwargs


def _load_diff_text(args: argparse.Namespace) -> str:
    diff_file = getattr(args, "diff_file", None)
    if diff_file:
        path = Path(diff_file)
        if not path.is_file():
            raise FileNotFoundError(f"Diff file not found: {path}")
        return path.read_text(encoding="utf-8", errors="replace")

    base_ref = getattr(args, "base", "origin/main") or "origin/main"
    proc = subprocess.run(
        ["git", "diff", base_ref],
        capture_output=True,
        text=True,
        check=False,
        **headless_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git diff {base_ref} failed: {proc.stderr.strip()}")
    return proc.stdout


def _build_race_specs(
    raw_strategies: str | None,
    *,
    max_steps: int,
) -> list[BranchStrategySpec] | None:
    if not raw_strategies:
        return None
    names = [s.strip() for s in raw_strategies.split(",") if s.strip()]
    if not names:
        return None
    prompts_by_name = {
        item["strategy_name"]: item["system_prompt"]
        for item in DEFAULT_ALGORITHMIC_STRATEGIES
    }
    specs: list[BranchStrategySpec] = []
    for idx, name in enumerate(names):
        prompt = prompts_by_name.get(
            name,
            f"Solve the coding task cleanly using the '{name}' strategy.",
        )
        specs.append(
            BranchStrategySpec(
                branch_id=f"branch-{idx:02d}-{name}",
                strategy_name=name,
                system_prompt=prompt,
                max_steps=max_steps,
            )
        )
    return specs


def _cmd_bon_mav_race(args: argparse.Namespace) -> int:
    task_prompt = str(getattr(args, "task", "") or "").strip()
    if not task_prompt:
        print("bon-mav race error: --task must be a non-empty prompt", file=sys.stderr)
        return 2

    max_steps = int(getattr(args, "max_steps", 6) or 6)
    prune_threshold = float(
        getattr(args, "prune_threshold", DEFAULT_PRUNE_THRESHOLD) or DEFAULT_PRUNE_THRESHOLD
    )
    budget_usd = getattr(args, "budget_usd", None)
    use_jev = not bool(getattr(args, "no_jev", False))

    try:
        config = RaceConfig(
            prune_threshold=prune_threshold,
            max_steps=max_steps,
            use_jev=use_jev,
        )
        branch_specs = _build_race_specs(
            getattr(args, "strategies", None),
            max_steps=max_steps,
        )
        if budget_usd is not None:
            budget_val = float(budget_usd)
            if budget_val <= 0.0:
                raise ValueError(f"budget_usd must be > 0, got {budget_usd!r}")
            with tempfile.TemporaryDirectory(prefix="bon_mav_race_") as tmp_dir:
                ledger = BudgetLedger(Path(tmp_dir) / "race_budget.db", seed_default_caps=False)
                try:
                    ledger.set_cap(config.budget_scope_key, budget_val)
                    result = run_tot_evalue_coding_race(
                        task_prompt,
                        branch_specs=branch_specs,
                        config=config,
                        budget_ledger=ledger,
                    )
                finally:
                    ledger.close()
        else:
            result = run_tot_evalue_coding_race(
                task_prompt,
                branch_specs=branch_specs,
                config=config,
            )
    except Exception as exc:
        print(f"bon-mav race error: {exc}", file=sys.stderr)
        return 2

    if getattr(args, "json_out", False):
        print(json.dumps(result.to_dict(), indent=2))
    else:
        print(
            f"BoN-MAV Race race_id={result.race_id} winner={result.winner_branch_id or 'none'} "
            f"score={result.winning_score:.3f} steps={result.total_steps_executed}/{result.total_steps_budgeted} "
            f"saved={result.steps_saved} pruned={len(result.pruned_branch_ids)} "
            f"cost=${result.total_cost_usd:.4f}"
        )

    return 0 if result.winner_branch_id is not None else 1


def cmd_bon_mav(args: argparse.Namespace) -> int:
    sub = getattr(args, "bon_mav_subcommand", None) or "verify"
    if sub == "race":
        return _cmd_bon_mav_race(args)
    if sub == "aspects":
        aspects = list(list_aspects())
        if getattr(args, "json_out", False):
            print(json.dumps({"aspects": aspects}, indent=2))
        else:
            for name in aspects:
                print(name)
        return 0

    try:
        diff_text = _load_diff_text(args)
    except Exception as exc:
        print(f"bon-mav error: {exc}", file=sys.stderr)
        return 2

    raw_aspects = getattr(args, "aspects", None)
    selected = (
        [a.strip() for a in raw_aspects.split(",") if a.strip()]
        if raw_aspects
        else None
    )
    report = verify_diff(
        diff_text,
        aspects=selected,
        use_jev=not getattr(args, "no_jev", False),
        best_of_n=int(getattr(args, "best_of_n", 1) or 1),
    )

    if getattr(args, "json_out", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(
            f"BoN-MAV outcome={report.outcome} approved={report.approved} "
            f"tokens={report.total_tokens}/{report.monolithic_baseline_tokens} "
            f"({report.token_cost_ratio:.1%})"
        )
        for v in report.verdicts:
            status = "PASS" if v.passed else ("VETO" if v.hard_veto else "FAIL")
            print(f"  [{status}] {v.aspect}: score={v.score:.2f} findings={len(v.findings)} backend={v.backend}")
            for f in v.findings:
                loc = f"{f.file_path}:{f.line_number}" if f.line_number else f.file_path
                print(f"    - {f.rule_id} ({f.severity}) {loc}: {f.message}")

    return 0 if report.approved else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "bon-mav",
        help="Aspect-decomposed BoN-MAV weak-to-strong PR verification engine.",
    )
    sub = p.add_subparsers(dest="bon_mav_subcommand")

    p_verify = sub.add_parser("verify", help="Verify a PR diff across orthogonal aspects.")
    p_verify.add_argument("--diff-file", default=None, help="Path to unified diff file.")
    p_verify.add_argument("--base", default="origin/main", help="Git base ref when --diff-file is omitted.")
    p_verify.add_argument("--aspects", default=None, help="Comma-separated aspect subset.")
    p_verify.add_argument("--best-of-n", type=int, default=1, help="Number of BoN passes per aspect.")
    p_verify.add_argument("--no-jev", action="store_true", help="Disable optional hosted Jev refinement.")
    p_verify.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON report.")
    p_verify.set_defaults(func=cmd_bon_mav)

    p_aspects = sub.add_parser("aspects", help="List registered orthogonal aspect verifiers.")
    p_aspects.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON.")
    p_aspects.set_defaults(func=cmd_bon_mav)

    p_race = sub.add_parser(
        "race",
        help="Run a speculative Tree-of-Thoughts coding race with anytime-valid e-value pruning.",
    )
    p_race.add_argument("--task", required=True, help="Coding task prompt to race across strategies.")
    p_race.add_argument(
        "--strategies",
        default=None,
        help="Comma-separated strategy names (defaults to built-in diverse strategies).",
    )
    p_race.add_argument("--max-steps", type=int, default=6, help="Maximum refinement steps per branch.")
    p_race.add_argument(
        "--prune-threshold",
        type=float,
        default=DEFAULT_PRUNE_THRESHOLD,
        help="Anytime-valid e-value threshold for pruning dominated branches.",
    )
    p_race.add_argument("--budget-usd", type=float, default=None, help="Optional USD budget cap for the race.")
    p_race.add_argument("--no-jev", action="store_true", help="Disable optional hosted Jev scoring.")
    p_race.add_argument("--json", dest="json_out", action="store_true", help="Emit structured JSON result.")
    p_race.set_defaults(func=cmd_bon_mav)

    p.set_defaults(func=cmd_bon_mav)
    return p


COMMAND_SPEC = CommandSpec(
    name="bon-mav",
    help="Aspect-decomposed BoN-MAV weak-to-strong PR verification engine.",
    register_parser=register_parser,
    handler=cmd_bon_mav,
    group="verification",
)
