"""Drop-in CLI command cell: ``fractalpus organism-hud``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json

from fractalpus.commands import CommandSpec
from fractalpus.crucibles.mission_control_hud_e2e_proof import (
    format_mission_control_hud_proof_receipt,
    run_mission_control_hud_e2e_proof,
)
from fractalpus.hud.control_room_stream import (
    emit_control_room_jsonl,
    render_control_room_view,
)
from fractalpus.rsi.organism_hud import collect_organism_hud, render_organism_hud


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "organism-hud",
        help="Display the 1-screen Living Organism Executive HUD and JSON proof receipt.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit machine-readable JSON proof receipt.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory to inspect (default: current directory).",
    )
    parser.add_argument(
        "--control-room",
        dest="control_room",
        action="store_true",
        help="Render the plain-English live multi-agent Control Room view.",
    )
    parser.add_argument(
        "--stream-jsonl",
        dest="stream_jsonl",
        action="store_true",
        help="Emit Control Room real-time JSONL event stream (schema_version 1.0).",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable progressive detail (full conversation IDs, branches, raw diagnostics) for Control Room output.",
    )
    parser.add_argument(
        "--prove-control-room",
        dest="prove_control_room",
        action="store_true",
        help="Run the end-to-end Mission Control HUD proof and emit a pass/fail receipt.",
    )
    parser.add_argument(
        "--proof-frames",
        dest="proof_frames",
        type=int,
        default=10,
        help="Number of frames to stream for --prove-control-room (default: 10).",
    )
    parser.set_defaults(func=cmd_organism_hud)
    return parser


def cmd_organism_hud(args: argparse.Namespace) -> int:
    if getattr(args, "prove_control_room", False):
        receipt = run_mission_control_hud_e2e_proof(
            args.repo_root,
            frame_count=getattr(args, "proof_frames", 10),
            verbose=bool(getattr(args, "verbose", False)),
        )
        print(format_mission_control_hud_proof_receipt(receipt, as_json=bool(args.as_json)))
        return 0 if receipt.get("passed") else 1
    if getattr(args, "stream_jsonl", False):
        output = emit_control_room_jsonl(args.repo_root)
        if output:
            print(output)
        return 0
    if getattr(args, "control_room", False):
        print(
            render_control_room_view(
                args.repo_root,
                verbose=bool(getattr(args, "verbose", False)),
            )
        )
        return 0
    snapshot = collect_organism_hud(args.repo_root)
    if args.as_json:
        print(json.dumps(snapshot.to_dict(), indent=2))
    else:
        print(render_organism_hud(snapshot))
    return 0


COMMAND_SPEC = CommandSpec(
    name="organism-hud",
    help="Display the 1-screen Living Organism Executive HUD and JSON proof receipt.",
    register_parser=register_parser,
    handler=cmd_organism_hud,
    group="rsi",
)
