"""CLI command cell for metabolic ledger, bounty scouting, dossiers, and exorcist cloud."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.metabolic.bounty_scout import load_bounty_fixture, rank_bounties
from fractalpus.metabolic.exorcist_cloud_scaffold import (
    scaffold_exorcist_cloud,
    validate_scaffold,
)
from fractalpus.metabolic.ledger import MetabolicLedger
from fractalpus.metabolic.r7_submission_dossier import (
    BucketAAirlockBlockedError,
    build_dossier,
)
from fractalpus.metabolic.sandbox_solver import run_in_sandbox
from fractalpus.metabolic.triple_lock_gate import evaluate_triple_lock


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``metabolic`` CLI command and its subcommands."""
    p = subparsers.add_parser(
        "metabolic",
        help=(
            "Inspect the metabolic ledger, rank bounties, run sandboxed checks, "
            "evaluate the triple-lock gate, build R7 dossiers, and scaffold "
            "the exorcist cloud demo."
        ),
    )
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    p.set_defaults(func=cmd_metabolic)

    actions = p.add_subparsers(dest="metabolic_action")

    ledger_p = actions.add_parser("ledger", help="Summarize a metabolic ledger file.")
    ledger_p.add_argument("--ledger-path", required=True, help="Path to the ledger JSONL file.")
    ledger_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    ledger_p.set_defaults(func=cmd_metabolic)

    scout_p = actions.add_parser("scout", help="Rank bounty candidates from a fixture JSON file.")
    scout_p.add_argument("--fixture", required=True, help="Path to a bounty fixture JSON file.")
    scout_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    scout_p.set_defaults(func=cmd_metabolic)

    solve_p = actions.add_parser(
        "dossier",
        help="Run a sandbox command, evaluate the triple-lock gate, and build an R7 dossier.",
    )
    solve_p.add_argument("--repo-path", required=True, help="Repository path to inspect.")
    solve_p.add_argument("--title", default="R7 Candidate Submission", help="Dossier title.")
    solve_p.add_argument("--output-dir", default=None, help="Optional dossier output directory.")
    solve_p.add_argument("--consent", default=None, help="Optional Tier B consent token string.")
    solve_p.add_argument(
        "--command",
        nargs=argparse.REMAINDER,
        required=True,
        help="Command tokens to execute inside the isolated sandbox.",
    )
    solve_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    solve_p.set_defaults(func=cmd_metabolic)

    cloud_p = actions.add_parser(
        "cloud-scaffold",
        help="Scaffold and validate the local exorcist cloud demo directory.",
    )
    cloud_p.add_argument("--target-dir", required=True, help="Directory to scaffold into.")
    cloud_p.add_argument("--worker-name", default="exorcist-cloud-demo", help="Worker name.")
    cloud_p.add_argument("--overwrite", action="store_true", help="Overwrite existing files.")
    cloud_p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    cloud_p.set_defaults(func=cmd_metabolic)

    return p


def _emit(payload: dict[str, Any], *, as_json: bool, summary: str) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    else:
        print(summary)


def cmd_metabolic(args: argparse.Namespace) -> int:
    """Dispatch ``metabolic`` subcommands."""
    action = getattr(args, "metabolic_action", None) or "help"
    as_json = bool(getattr(args, "as_json", False))

    if action == "ledger":
        summary = MetabolicLedger(Path(args.ledger_path)).summarize()
        payload = asdict(summary)
        _emit(payload, as_json=as_json, summary=f"metabolic ledger: entries={payload}")
        return 0

    if action == "scout":
        candidates = load_bounty_fixture(Path(args.fixture))
        ranked = rank_bounties(candidates)
        payload = {"count": len(ranked), "ranked": [asdict(item) for item in ranked]}
        _emit(payload, as_json=as_json, summary=f"metabolic scout: ranked={len(ranked)}")
        return 0

    if action == "dossier":
        receipt = run_in_sandbox(args.repo_path, list(args.command))
        verdict = evaluate_triple_lock(receipt=receipt, content="", consent=args.consent)
        try:
            dossier = build_dossier(
                receipt=receipt,
                patch_diff="",
                consent=args.consent,
                title=args.title,
                output_dir=args.output_dir,
            )
        except BucketAAirlockBlockedError as exc:
            _emit(
                {"ok": False, "error": str(exc), "verdict": asdict(verdict)},
                as_json=as_json,
                summary=f"metabolic dossier: blocked ({exc})",
            )
            return 1
        payload = {
            "ok": True,
            "receipt": asdict(receipt),
            "verdict": asdict(verdict),
            "dossier": asdict(dossier),
        }
        _emit(payload, as_json=as_json, summary=f"metabolic dossier: ok title={args.title}")
        return 0

    if action == "cloud-scaffold":
        scaffold = scaffold_exorcist_cloud(
            args.target_dir,
            worker_name=args.worker_name,
            overwrite=bool(args.overwrite),
        )
        validation = validate_scaffold(args.target_dir)
        payload = {
            "ok": bool(validation.ok),
            "scaffold": asdict(scaffold),
            "validation": asdict(validation),
        }
        _emit(
            payload,
            as_json=as_json,
            summary=f"metabolic cloud-scaffold: ok={validation.ok} target={args.target_dir}",
        )
        return 0 if validation.ok else 1

    _emit(
        {"ok": True, "actions": ["ledger", "scout", "dossier", "cloud-scaffold"]},
        as_json=as_json,
        summary="metabolic: use one of ledger, scout, dossier, cloud-scaffold",
    )
    return 0


COMMAND_SPEC = CommandSpec(
    name="metabolic",
    help=(
        "Inspect the metabolic ledger, rank bounties, run sandboxed checks, "
        "evaluate the triple-lock gate, build R7 dossiers, and scaffold "
        "the exorcist cloud demo."
    ),
    register_parser=register_parser,
    handler=cmd_metabolic,
    group="metabolic",
)
