"""Cellular CLI command: ``fractalpus merkle`` (SLSA-for-Agents provenance ledger)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.merkle_provenance import (
    VALID_ACTION_TYPES,
    MerkleProvenanceLedger,
    verify_ledger_file,
)


def _cmd_record(args: argparse.Namespace) -> int:
    try:
        payload = json.loads(args.payload_json)
    except json.JSONDecodeError as exc:
        print(f"error: invalid --payload-json: {exc}", file=sys.stderr)
        return 2
    if not isinstance(payload, dict):
        print("error: --payload-json must decode to a JSON object", file=sys.stderr)
        return 2

    ledger = MerkleProvenanceLedger(args.ledger)
    try:
        entry = ledger.record_action(args.action, args.actor, payload)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(entry.to_dict(), indent=2))
    else:
        print(
            f"recorded seq={entry.seq} action={entry.action_type} "
            f"leaf={entry.leaf_hash[:12]} root={entry.merkle_root[:12]}"
        )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    result = verify_ledger_file(args.ledger)
    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        status = "VALID" if result.valid else "INVALID"
        print(
            f"{status}: entries={result.entry_count} "
            f"root={result.merkle_root[:16]} reason={result.reason}"
        )
    return 0 if result.valid else 1


def _cmd_prove(args: argparse.Namespace) -> int:
    ledger = MerkleProvenanceLedger(args.ledger)
    try:
        proof = ledger.generate_inclusion_proof(args.seq)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(proof.to_dict(), indent=2))
    else:
        print(
            f"proof seq={proof.seq}/{proof.tree_size} "
            f"siblings={len(proof.siblings)} root={proof.merkle_root[:16]}"
        )
    return 0


def _cmd_export_slsa(args: argparse.Namespace) -> int:
    ledger = MerkleProvenanceLedger(args.ledger)
    try:
        bundle = ledger.export_slsa_bundle(seq=args.seq)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    serialized = json.dumps(bundle, indent=2)
    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(serialized + "\n", encoding="utf-8")
        print(f"exported SLSA bundle to {out_path} (tree_size={bundle['tree_size']})")
    else:
        print(serialized)
    return 0


def cmd_merkle(args: argparse.Namespace) -> int:
    fn = getattr(args, "merkle_handler", None)
    if fn is None:
        print("usage: fractalpus merkle {record,verify,prove,export-slsa} ...", file=sys.stderr)
        return 2
    return int(fn(args))


def register_parser(subparsers: Any) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "merkle",
        help="Zero-trust cryptographic action-provenance Merkle ledger (SLSA-for-Agents)",
    )
    parser.set_defaults(func=cmd_merkle)
    sub = parser.add_subparsers(dest="merkle_subcommand", metavar="<subcommand>")

    p_rec = sub.add_parser("record", help="Append an action provenance entry")
    p_rec.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_rec.add_argument(
        "--action",
        required=True,
        choices=sorted(VALID_ACTION_TYPES),
        help="Action type",
    )
    p_rec.add_argument("--actor", required=True, help="Actor identifier (CID/tier/role)")
    p_rec.add_argument(
        "--payload-json",
        required=True,
        help="JSON object payload for the action",
    )
    p_rec.add_argument("--json", action="store_true", help="Emit JSON output")
    p_rec.set_defaults(merkle_handler=_cmd_record)

    p_ver = sub.add_parser("verify", help="Verify ledger integrity offline")
    p_ver.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_ver.add_argument("--json", action="store_true", help="Emit JSON output")
    p_ver.set_defaults(merkle_handler=_cmd_verify)

    p_prv = sub.add_parser("prove", help="Generate an O(log N) Merkle inclusion proof")
    p_prv.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_prv.add_argument("--seq", required=True, type=int, help="Entry sequence number")
    p_prv.add_argument("--json", action="store_true", help="Emit JSON output")
    p_prv.set_defaults(merkle_handler=_cmd_prove)

    p_exp = sub.add_parser(
        "export-slsa", help="Export a self-contained SLSA-for-Agents provenance bundle"
    )
    p_exp.add_argument("--ledger", required=True, help="Path to JSONL ledger file")
    p_exp.add_argument("--seq", type=int, default=None, help="Optional single entry seq")
    p_exp.add_argument("--out", default=None, help="Optional output file path")
    p_exp.set_defaults(merkle_handler=_cmd_export_slsa)

    return parser


COMMAND_SPEC = CommandSpec(
    name="merkle",
    help="Zero-trust cryptographic action-provenance Merkle ledger (SLSA-for-Agents)",
    register_parser=register_parser,
    handler=cmd_merkle,
    group="security",
)
