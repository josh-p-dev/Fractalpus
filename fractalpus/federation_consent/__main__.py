"""CLI entrypoint for ``python -m fractalpus.federation_consent``."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from .consent_store import (
    ConsentRecord,
    StandingConsentCheck,
    StandingConsentGrant,
    check_standing_consent,
    grant_standing_consent,
    list_standing_consents,
    load_consent_record,
    record_consent_decision,
    revoke_standing_consent,
    standing_consent_status,
)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fractalpus.federation_consent",
        description="Inspect or update local cross-project federation and standing consent.",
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
    action.add_argument(
        "--grant-capability",
        metavar="CAPABILITY",
        help="Grant standing consent for a specific capability.",
    )
    action.add_argument(
        "--revoke-capability",
        metavar="CAPABILITY",
        help="Revoke standing consent for a specific capability.",
    )
    action.add_argument(
        "--check-capability",
        metavar="CAPABILITY",
        help="Check standing consent for a capability (exit 0 if allowed, 2 if denied).",
    )
    action.add_argument(
        "--list-consents",
        action="store_true",
        help="List persisted standing consent grants for the repository.",
    )
    action.add_argument(
        "--standing-status",
        action="store_true",
        help="Show structured standing consent status for the repository.",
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
        "--store-path",
        default=None,
        metavar="PATH",
        help="Optional override path for the standing consent store JSON file.",
    )
    parser.add_argument(
        "--scope",
        default="repo",
        metavar="SCOPE",
        help="Standing consent scope for --grant-capability (default: repo).",
    )
    parser.add_argument(
        "--ttl-seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="Optional TTL in seconds for --grant-capability.",
    )
    parser.add_argument(
        "--expires-utc",
        default=None,
        metavar="ISO8601",
        help="Optional explicit UTC expiry timestamp for --grant-capability.",
    )
    parser.add_argument(
        "--include-inactive",
        action="store_true",
        help="Include expired/revoked grants when using --list-consents.",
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


def _format_grant(grant: StandingConsentGrant, *, as_json: bool) -> str:
    if as_json:
        return json.dumps(grant.to_dict(), indent=2, sort_keys=True)
    lines = [
        f"capability: {grant.capability}",
        f"state: {grant.state}",
        f"scope: {grant.scope}",
        f"expires_utc: {grant.expires_utc or 'none'}",
    ]
    return "\n".join(lines)


def _format_check(check: StandingConsentCheck, *, as_json: bool) -> str:
    if as_json:
        return json.dumps(check.to_dict(), indent=2, sort_keys=True)
    return (
        f"capability: {check.capability}\n"
        f"allowed: {check.allowed}\n"
        f"state: {check.state}\n"
        f"reason: {check.reason}"
    )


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
        if args.grant_capability is not None:
            grant = grant_standing_consent(
                args.repo,
                args.grant_capability,
                scope=args.scope,
                ttl_seconds=args.ttl_seconds,
                expires_utc=args.expires_utc,
                store_path=args.store_path,
            )
            print(_format_grant(grant, as_json=args.as_json))
            return 0
        if args.revoke_capability is not None:
            grant = revoke_standing_consent(
                args.repo,
                args.revoke_capability,
                store_path=args.store_path,
            )
            print(_format_grant(grant, as_json=args.as_json))
            return 0
        if args.check_capability is not None:
            check = check_standing_consent(
                args.repo,
                args.check_capability,
                store_path=args.store_path,
                global_store_path=args.global_consent,
            )
            print(_format_check(check, as_json=args.as_json))
            return 0 if check.allowed else 2
        if args.list_consents:
            grants = list_standing_consents(
                args.repo,
                store_path=args.store_path,
                include_inactive=args.include_inactive,
            )
            if args.as_json:
                print(json.dumps([g.to_dict() for g in grants], indent=2, sort_keys=True))
            elif not grants:
                print("no standing consents")
            else:
                for g in grants:
                    print(f"{g.capability}: {g.state} (scope={g.scope}, expires={g.expires_utc or 'none'})")
            return 0
        if args.standing_status:
            summary = standing_consent_status(args.repo, store_path=args.store_path)
            if args.as_json:
                print(json.dumps(summary, indent=2, sort_keys=True))
            else:
                print(
                    f"status: {summary['status']}\n"
                    f"active: {', '.join(summary['active_capabilities']) or 'none'}\n"
                    f"expired: {', '.join(summary['expired_capabilities']) or 'none'}\n"
                    f"revoked: {', '.join(summary['revoked_capabilities']) or 'none'}\n"
                    f"git_excluded: {summary['git_excluded']}"
                )
            return 0 if not summary["corrupt"] else 2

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
