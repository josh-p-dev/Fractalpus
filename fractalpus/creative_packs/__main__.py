"""CLI entrypoint for universal declarative creative SmartScript v2 packs."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.creative_packs.universal_pack_harness import (
    discover_universal_packs,
    dry_run_universal_pack,
    run_universal_pack,
    validate_universal_pack,
)


def _emit(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif isinstance(payload, list):
        if not payload:
            print("No universal creative packs found.")
            return
        for item in payload:
            status = "OK" if item.get("ok") else "FAIL"
            print(
                f"[{status}] {item.get('pack_id')} v{item.get('version')} "
                f"({item.get('stage_count')} stages) - {item.get('path')}"
            )
    elif isinstance(payload, dict):
        status = "OK" if payload.get("ok") else "FAIL"
        pack_id = payload.get("pack_id", "")
        print(f"[{status}] {pack_id}")
        for violation in payload.get("violations", []):
            print(
                f"  - {violation.get('rule')} ({violation.get('field')}): "
                f"{violation.get('detail')}"
            )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.creative_packs",
        description="Universal declarative SmartScript v2 creative pack harness.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    list_parser = subparsers.add_parser("list", help="List universal creative packs.")
    list_parser.add_argument(
        "--packs-root",
        default=None,
        help="Optional directory to scan recursively for *.smartscript.json packs.",
    )
    list_parser.add_argument("--json", action="store_true", dest="as_json")

    validate_parser = subparsers.add_parser(
        "validate", help="Validate a universal creative pack manifest."
    )
    validate_parser.add_argument("pack_id_or_path")
    validate_parser.add_argument("--json", action="store_true", dest="as_json")

    dry_run_parser = subparsers.add_parser(
        "dry-run", help="Dry-run a universal creative pack manifest."
    )
    dry_run_parser.add_argument("pack_id_or_path")
    dry_run_parser.add_argument(
        "--inputs",
        default=None,
        help="Optional JSON object string of pack inputs.",
    )
    dry_run_parser.add_argument("--json", action="store_true", dest="as_json")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "list":
        packs = discover_universal_packs(packs_root=args.packs_root)
        _emit(packs, as_json=args.as_json)
        return 0 if all(item.get("ok") for item in packs) else 1

    if args.command == "validate":
        result = validate_universal_pack(args.pack_id_or_path)
        _emit(result, as_json=args.as_json)
        return 0 if result.get("ok") else 1

    if args.command == "dry-run":
        parsed_inputs: dict[str, Any] | None = None
        if args.inputs is not None:
            try:
                loaded = json.loads(args.inputs)
            except ValueError as exc:
                err = {
                    "ok": False,
                    "pack_id": str(args.pack_id_or_path),
                    "violations": [
                        {
                            "rule": "invalid_inputs_json",
                            "field": "--inputs",
                            "detail": f"Invalid JSON for --inputs: {exc}",
                        }
                    ],
                }
                _emit(err, as_json=args.as_json)
                return 1
            if not isinstance(loaded, dict):
                err = {
                    "ok": False,
                    "pack_id": str(args.pack_id_or_path),
                    "violations": [
                        {
                            "rule": "invalid_inputs_json",
                            "field": "--inputs",
                            "detail": "--inputs must be a JSON object",
                        }
                    ],
                }
                _emit(err, as_json=args.as_json)
                return 1
            parsed_inputs = loaded
        receipt = run_universal_pack(
            args.pack_id_or_path,
            inputs=parsed_inputs,
            dry_run=True,
        )
        _emit(receipt, as_json=args.as_json)
        return 0 if receipt.get("ok") else 1

    parser.error(f"Unknown command: {args.command}")
    return 1


__all__ = ["dry_run_universal_pack", "main"]

if __name__ == "__main__":
    sys.exit(main())
