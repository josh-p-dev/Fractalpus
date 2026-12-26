"""CLI entrypoint for ``python -m fractalpus.federation_consent``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .consent_store import (
    ConsentRecord,
    load_consent_record,
    record_consent_decision,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.federation_consent",
        description="Inspect or update local cross-project federation consent.",
    )
    action = parser.add_mutually_exclusive_group()
    action.add_argument(
        "--status",
        action="store_true",
        help="Show the current federation consent record (default).",
    )
    action.add_argument(
        "--grant-all",
        action="store_true",
        help="Grant federation consent for all local Fractalpus repos.",
    )
    action.add_argument(
        "--grant-peers",
        nargs="+",
        metavar="PEER",
        help="Grant federation consent only for the specified peer repos.",
    )
    action.add_argument(
        "--decline",
        action="store_true",
        help="Decline federation consent and keep federation disabled.",
    )
    parser.add_argument(
        "--repo",
        default=".",
        metavar="DIR",
        help="Repository root directory (default: .).",
    )
    parser.add_argument(
        "--global-consent",
        default=None,
        metavar="PATH",
        help="Optional override path for the global consent JSON file.",
    )
    parser.add_argument(
        "--no-global",
        action="store_true",
        help="Do not persist consent decisions to the global consent file.",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Emit output as JSON.",
    )
    return parser


def _format_record(record: ConsentRecord, *, as_json: bool) -> str:
    if as_json:
        return json.dumps(record.to_dict(), indent=2, sort_keys=True)
    lines = [
        f"consent_state: {record.consent_state}",
        f"enabled: {record.enabled}",
        f"scope: {record.scope}",
        f"source: {record.source}",
        f"prompted_once: {record.prompted_once}",
    ]
    if record.allowed_peer_repos:
        lines.append(f"allowed_peer_repos: {', '.join(record.allowed_peer_repos)}")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    """Run the federation consent CLI and return an exit code."""
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 1

    persist_global = not args.no_global

    try:
        if args.grant_all:
            record = record_consent_decision(
                args.repo,
                consent_state="granted",
                scope="all_local_repos",
                global_consent_path=args.global_consent,
                persist_global=persist_global,
            )
        elif args.grant_peers is not None:
            record = record_consent_decision(
                args.repo,
                consent_state="granted",
                scope="selected_peer_repos",
                allowed_peer_repos=args.grant_peers,
                global_consent_path=args.global_consent,
                persist_global=persist_global,
            )
        elif args.decline:
            record = record_consent_decision(
                args.repo,
                consent_state="declined",
                scope="none",
                global_consent_path=args.global_consent,
                persist_global=persist_global,
            )
        else:
            record = load_consent_record(
                args.repo,
                global_consent_path=args.global_consent,
            )
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(_format_record(record, as_json=args.as_json))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
