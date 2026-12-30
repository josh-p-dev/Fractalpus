"""Drop-in CLI command cell: ``fractalpus gh-purity-mon``.

Self-registers via ``COMMAND_SPEC`` without touching ``scripts/fractalpus_cli.py``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.continuous_purity_monitor import (
    INPUT_PURITY_EXIT_CODE,
    monitor_stream_file,
    verify_chain_file,
)


def register_parser(subparsers: argparse._SubParsersAction) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "gh-purity-mon",
        help="Run continuous Canon Law 1 input-purity monitoring or verify a receipt chain (exit 3 on failure).",
    )
    parser.add_argument(
        "--stream",
        "--events",
        dest="stream",
        default=None,
        help="Path to JSON/JSONL event/sample stream file to monitor.",
    )
    parser.add_argument(
        "--verify-chain",
        dest="verify_chain",
        default=None,
        help="Path to JSON/JSONL receipt chain file to verify.",
    )
    parser.add_argument(
        "--quarantine",
        "--show-quarantine",
        dest="quarantine",
        action="store_true",
        help="Display quarantined seats.",
    )
    parser.add_argument(
        "--write-receipts",
        dest="write_receipts",
        default=None,
        help="Optional path to write chained receipts as JSONL.",
    )
    parser.add_argument(
        "--verification-level",
        dest="verification_level",
        choices=["unit_verified", "live_verified"],
        default="unit_verified",
        help="Verification level label for emitted receipts (default: unit_verified).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON output.",
    )
    parser.set_defaults(func=cmd_gh_purity_mon)
    return parser


def _to_payload(obj: Any) -> dict[str, Any]:
    if hasattr(obj, "to_dict"):
        data = obj.to_dict()
        if isinstance(data, dict):
            return data
    if isinstance(obj, dict):
        return dict(obj)
    return {"ok": bool(getattr(obj, "ok", False)), "value": str(obj)}


def _emit_error(message: str, *, as_json: bool) -> int:
    if as_json:
        print(
            json.dumps(
                {
                    "ok": False,
                    "error": message,
                    "exit_code": INPUT_PURITY_EXIT_CODE,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        print(f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) {message}", file=sys.stderr)
    return INPUT_PURITY_EXIT_CODE


def _write_receipts_jsonl(path: Path, receipts: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    for receipt in receipts:
        if hasattr(receipt, "to_dict"):
            item = receipt.to_dict()
        elif isinstance(receipt, dict):
            item = receipt
        else:
            item = {"value": str(receipt)}
        lines.append(json.dumps(item, sort_keys=True))
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def cmd_gh_purity_mon(args: argparse.Namespace) -> int:
    as_json = bool(args.json)

    if args.verify_chain:
        chain_path = Path(args.verify_chain).expanduser()
        if not chain_path.exists():
            return _emit_error(f"Chain file not found: {chain_path}", as_json=as_json)
        try:
            result = verify_chain_file(chain_path)
        except (OSError, ValueError, TypeError) as exc:
            return _emit_error(f"Failed to verify chain file {chain_path}: {exc}", as_json=as_json)

        payload = _to_payload(result)
        if as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        elif result.ok:
            print(f"OK chain_verified=True path={chain_path}")
        else:
            reasons = payload.get("reasons") or payload.get("violations") or []
            detail = "; ".join(str(r) for r in reasons) if isinstance(reasons, list) else str(reasons)
            print(
                f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) chain_verified=False path={chain_path}"
                + (f": {detail}" if detail else ""),
                file=sys.stderr,
            )
        return 0 if result.ok else INPUT_PURITY_EXIT_CODE

    stream_path_raw = args.stream
    if not stream_path_raw:
        return _emit_error(
            "Either --stream/--events or --verify-chain must be provided.",
            as_json=as_json,
        )

    stream_path = Path(stream_path_raw).expanduser()
    if not stream_path.exists():
        return _emit_error(f"Stream file not found: {stream_path}", as_json=as_json)

    try:
        snapshot, receipts = monitor_stream_file(
            stream_path,
            verification_level=args.verification_level,
        )
    except (OSError, ValueError, TypeError) as exc:
        return _emit_error(f"Failed to monitor stream file {stream_path}: {exc}", as_json=as_json)

    payload = _to_payload(snapshot)

    if args.write_receipts:
        out_path = Path(args.write_receipts).expanduser()
        try:
            _write_receipts_jsonl(out_path, receipts or [])
        except (OSError, TypeError, ValueError) as exc:
            return _emit_error(f"Failed to write receipts to {out_path}: {exc}", as_json=as_json)
        payload["receipts_written_to"] = str(out_path)

    quarantined = getattr(snapshot, "quarantined_seats", None)
    if quarantined is None:
        quarantined = payload.get("quarantined_seats", payload.get("quarantined", []))
    if isinstance(quarantined, (set, tuple)):
        quarantined_list = sorted(str(s) for s in quarantined)
    elif isinstance(quarantined, list):
        quarantined_list = [str(s) for s in quarantined]
    else:
        quarantined_list = []

    if args.quarantine:
        payload["quarantined_seats"] = quarantined_list

    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif snapshot.ok:
        msg = f"OK path={stream_path} verification_level={args.verification_level}"
        if args.quarantine:
            msg += f" quarantined={','.join(quarantined_list) if quarantined_list else 'none'}"
        if args.write_receipts:
            msg += f" receipts={args.write_receipts}"
        print(msg)
    else:
        reasons = payload.get("reasons") or payload.get("violations") or []
        detail = "; ".join(str(r) for r in reasons) if isinstance(reasons, list) else str(reasons)
        msg = f"FAIL (exit {INPUT_PURITY_EXIT_CODE}) path={stream_path}"
        if args.quarantine:
            msg += f" quarantined={','.join(quarantined_list) if quarantined_list else 'none'}"
        if detail:
            msg += f": {detail}"
        print(msg, file=sys.stderr)

    return 0 if snapshot.ok else INPUT_PURITY_EXIT_CODE


COMMAND_SPEC = CommandSpec(
    name="gh-purity-mon",
    help="Continuous Canon Law 1 input-purity monitor and receipt-chain verifier.",
    register_parser=register_parser,
    handler=cmd_gh_purity_mon,
    group="ghost-hands",
)
