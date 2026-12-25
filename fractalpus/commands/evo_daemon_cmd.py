"""Cellular CLI command: ``fractalpus evo-daemon``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec
from fractalpus.evolution.gepa_dgm_daemon import (
    DEFAULT_E_VALUE_THRESHOLD,
    EvolutionDaemonConfig,
    run_evolution_daemon,
)


def cmd_evo_daemon(args: argparse.Namespace) -> int:
    """Run the closed-loop GEPA + DGM production evolution daemon."""
    repo_root = Path(args.repo).resolve() if args.repo else Path.cwd().resolve()
    ops_dir = Path(args.ops_dir).resolve() if args.ops_dir else (repo_root / ".ops")
    state_dir = (
        Path(args.state_dir).resolve()
        if args.state_dir
        else (ops_dir / "evolution_daemon")
    )
    ledger_path = (
        Path(args.ledger_path).resolve()
        if args.ledger_path
        else (ops_dir / "evolution_daemon_ledger.jsonl")
    )

    cfg = EvolutionDaemonConfig(
        repo_root=repo_root,
        ops_dir=ops_dir,
        state_dir=state_dir,
        ledger_path=ledger_path,
        generations=int(args.generations),
        e_value_threshold=float(args.e_value_threshold),
        dry_run=bool(args.dry_run),
        open_pr=bool(args.open_pr),
        live_jev=bool(args.live_jev),
        no_jev=bool(args.no_jev),
        artifact_kind=str(args.artifact_kind),
        target_path=str(args.target_path),
        seed=int(args.seed) if args.seed is not None else None,
    )
    report = run_evolution_daemon(cfg)

    if args.json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"[evo-daemon] generations={report.generations_completed}/{report.generations_requested} "
            f"promoted={report.promoted_count} deferred={report.deferred_count} "
            f"rejected={report.rejected_count} auto_reverted={report.auto_reverted_count} "
            f"rails={report.immutable_rails.passed}/{report.immutable_rails.total} "
            f"cost_usd={report.total_cost_usd:.6f}"
        )
        print(f"[evo-daemon] ledger={report.ledger_path}")

    return 0 if report.immutable_rails.ok else 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "evo-daemon",
        help="Run the closed-loop GEPA + DGM production evolution daemon.",
    )
    p.add_argument(
        "--repo",
        default=None,
        help="Repository root directory (defaults to current working directory).",
    )
    p.add_argument(
        "--ops-dir",
        default=None,
        help="Path to .ops directory (defaults to <repo>/.ops).",
    )
    p.add_argument(
        "--state-dir",
        default=None,
        help="State directory for archive, negative ledger, and staged PR packets.",
    )
    p.add_argument(
        "--ledger-path",
        default=None,
        help="JSONL ledger path for evolution receipts (defaults to .ops/evolution_daemon_ledger.jsonl).",
    )
    p.add_argument(
        "--generations",
        type=int,
        default=3,
        help="Number of GEPA + DGM evolution generations to run (default: 3).",
    )
    p.add_argument(
        "--e-value-threshold",
        type=float,
        default=DEFAULT_E_VALUE_THRESHOLD,
        help=f"Sequential anytime-valid e-value threshold for PROMOTE (default: {DEFAULT_E_VALUE_THRESHOLD}).",
    )
    p.add_argument(
        "--target-path",
        default="pcp/roles/builder.md",
        help="Target artifact path for evolution proposals.",
    )
    p.add_argument(
        "--artifact-kind",
        default="prompt_cell",
        choices=("prompt_cell", "pcp_overlay", "smartscript_param"),
        help="Artifact kind to evolve.",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="Stage PR packets without opening live PRs or calling hosted Jev.",
    )
    p.add_argument(
        "--open-pr",
        action="store_true",
        help="Open a verified PR on PROMOTE (ignored when --dry-run is set).",
    )
    p.add_argument(
        "--live-jev",
        action="store_true",
        help="Enable hosted Jev System-1 scoring when JEV_API_KEY is configured.",
    )
    p.add_argument(
        "--no-jev",
        action="store_true",
        help="Force deterministic fallback scoring without calling hosted Jev.",
    )
    p.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic seed for stepping-stone parent sampling.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report.",
    )
    p.set_defaults(func=cmd_evo_daemon)
    return p


COMMAND_SPEC = CommandSpec(
    name="evo-daemon",
    help="Run the closed-loop GEPA + DGM production evolution daemon.",
    register_parser=register_parser,
    handler=cmd_evo_daemon,
    group="evolution",
)
