"""Cellular CLI command: ``fractalpus rubric-antibodies`` (Jev rubric self-optimizer & negative-ledger antibodies)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec


def _load_json_mapping(path: Path) -> dict[str, Any]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise TypeError(f"Expected JSON object in {path}")
    return raw


def _run_rubric_optimize(args: argparse.Namespace) -> int:
    from fractalpus.jev_cells.rubric_self_optimizer import (
        RubricSpec,
        load_observations_jsonl,
        optimize_rubric,
    )

    rubric_path = Path(args.rubric)
    obs_path = Path(args.observations)
    rubric_data = _load_json_mapping(rubric_path)
    incumbent = RubricSpec(
        rubric_id=str(rubric_data.get("rubric_id", "rubric")),
        version=str(rubric_data.get("version", "1.0")),
        wire_type=str(rubric_data.get("wire_type", "noul")),
        instructions=str(rubric_data.get("instructions", "")),
        criteria=rubric_data.get("criteria"),
        options=tuple(rubric_data.get("options") or ()),
    )
    observations, skipped = load_observations_jsonl(obs_path)
    result = optimize_rubric(incumbent, observations)
    payload = {
        "promoted": bool(result.get("promoted", False)),
        "skipped_observations": skipped,
        "variant_count": len(result.get("variants", [])),
        "selected_candidate": result.get("selected_candidate"),
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"rubric-optimize promoted={payload['promoted']} "
            f"variants={payload['variant_count']} skipped={skipped}"
        )
    return 0


def _run_antibodies_compile(args: argparse.Namespace) -> int:
    from fractalpus.immune.negative_ledger_antibodies import (
        compile_antibodies,
        mine_negative_ledger,
        save_antibodies,
    )

    graveyard = Path(args.graveyard) if getattr(args, "graveyard", None) else None
    neg_ledger = Path(args.negative_ledger) if getattr(args, "negative_ledger", None) else None
    entries, skipped = mine_negative_ledger(
        graveyard_path=graveyard,
        negative_ledger_path=neg_ledger,
    )
    antibodies = compile_antibodies(entries)
    if getattr(args, "output", None):
        save_antibodies(antibodies, Path(args.output))

    payload = {
        "mined_entries": len(entries),
        "skipped_records": skipped,
        "compiled_antibodies": len(antibodies),
        "antibody_ids": [a.antibody_id for a in antibodies],
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"antibodies-compile entries={len(entries)} "
            f"antibodies={len(antibodies)} skipped={skipped}"
        )
    return 0


def _run_antibodies_check(args: argparse.Namespace) -> int:
    from fractalpus.immune.negative_ledger_antibodies import (
        evaluate_pre_dispatch,
        evaluate_pre_pr,
        load_antibodies,
    )

    antibodies, skipped = load_antibodies(Path(args.antibodies))
    context = _load_json_mapping(Path(args.context))
    stage = getattr(args, "stage", "pre_dispatch") or "pre_dispatch"
    if stage == "pre_pr":
        result = evaluate_pre_pr(context, antibodies)
    else:
        result = evaluate_pre_dispatch(context, antibodies)

    payload = {
        "stage": result.stage,
        "action": result.action,
        "prevented_dead_end": result.prevented_dead_end,
        "matched_antibody_ids": list(result.matched_antibody_ids),
        "warnings": list(result.warnings),
        "skipped_antibodies": skipped,
    }
    if getattr(args, "json_out", False):
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"antibodies-check stage={result.stage} action={result.action} "
            f"matched={len(result.matched_antibody_ids)}"
        )
    return 1 if result.action == "BLOCK" else 0


def cmd_rubric_antibodies(args: argparse.Namespace) -> int:
    sub = getattr(args, "rubric_antibodies_subcommand", None)
    try:
        if sub == "rubric-optimize":
            return _run_rubric_optimize(args)
        if sub == "antibodies-compile":
            return _run_antibodies_compile(args)
        if sub == "antibodies-check":
            return _run_antibodies_check(args)
    except Exception as exc:  # noqa: BLE001
        print(f"rubric-antibodies error: {exc}", file=sys.stderr)
        return 2
    print("Specify a subcommand: rubric-optimize | antibodies-compile | antibodies-check", file=sys.stderr)
    return 2


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "rubric-antibodies",
        help="Jev rubric self-optimizer and negative-ledger antibody gate.",
    )
    sub = p.add_subparsers(dest="rubric_antibodies_subcommand")

    p_opt = sub.add_parser("rubric-optimize", help="Diagnose and optimize a Jev rubric against observations.")
    p_opt.add_argument("--rubric", required=True, help="Path to rubric JSON specification.")
    p_opt.add_argument("--observations", required=True, help="Path to observations JSONL.")
    p_opt.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_opt.set_defaults(func=cmd_rubric_antibodies)

    p_comp = sub.add_parser("antibodies-compile", help="Mine and compile negative-ledger antibodies.")
    p_comp.add_argument("--graveyard", default=None, help="Optional graveyard JSONL path.")
    p_comp.add_argument("--negative-ledger", default=None, help="Optional negative-ledger JSONL path.")
    p_comp.add_argument("--output", default=None, help="Optional output path for compiled antibodies.")
    p_comp.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_comp.set_defaults(func=cmd_rubric_antibodies)

    p_chk = sub.add_parser("antibodies-check", help="Evaluate a dispatch or pre-PR context against antibodies.")
    p_chk.add_argument("--antibodies", required=True, help="Path to compiled antibodies JSON/JSONL.")
    p_chk.add_argument("--context", required=True, help="Path to context JSON object.")
    p_chk.add_argument(
        "--stage",
        choices=("pre_dispatch", "pre_pr"),
        default="pre_dispatch",
        help="Evaluation stage.",
    )
    p_chk.add_argument("--json", dest="json_out", action="store_true", help="Emit JSON output.")
    p_chk.set_defaults(func=cmd_rubric_antibodies)

    p.set_defaults(func=cmd_rubric_antibodies)
    return p


COMMAND_SPEC = CommandSpec(
    name="rubric-antibodies",
    help="Jev rubric self-optimizer and negative-ledger antibody gate.",
    register_parser=register_parser,
    handler=cmd_rubric_antibodies,
    group="verification",
)
