"""Cellular CLI command: ``fractalpus leaderboard``."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from fractalpus.arena_v2.signed_leaderboard import (
    DEFAULT_LEDGER_FILENAME,
    ReleaseMetrics,
    SignedParetoLeaderboard,
    ingest_arena_receipt,
)
from fractalpus.commands import CommandSpec


def _default_ledger_path() -> Path:
    return Path(".ops") / DEFAULT_LEDGER_FILENAME


def cmd_leaderboard(args: argparse.Namespace) -> int:
    """Execute ``fractalpus leaderboard <show|verify|record>``."""
    action = getattr(args, "leaderboard_action", None) or "show"
    ledger_path = Path(getattr(args, "ledger", None) or _default_ledger_path())
    leaderboard = SignedParetoLeaderboard(ledger_path)
    signing_key = getattr(args, "signing_key", None)
    require_hmac = bool(getattr(args, "require_hmac", False))

    if action == "verify":
        report = leaderboard.verify_chain(
            signing_key=signing_key,
            require_hmac=require_hmac,
        )
        if getattr(args, "json", False):
            print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
        else:
            status = "VERIFIED" if report.valid else "FAILED"
            print(
                f"Leaderboard chain {status}: {report.entry_count} entries, "
                f"head={report.head_hash[:12]} ({report.reason})"
            )
        return 0 if report.valid else 1

    if action == "record":
        from_receipt = getattr(args, "from_receipt", None)
        allow_backfill = bool(getattr(args, "allow_backfill", False))
        evidence_class = str(getattr(args, "evidence_class", "sandbox_verified"))
        try:
            if from_receipt:
                entry = ingest_arena_receipt(
                    Path(from_receipt),
                    ledger=leaderboard,
                    cost_per_task_usd=getattr(args, "cost_usd", None),
                    effective_parallelism=getattr(args, "parallelism", None),
                    evidence_class=evidence_class,
                    allow_backfill=allow_backfill,
                    signing_key=signing_key,
                )
            else:
                missing = [
                    flag
                    for flag, attr in (
                        ("--tag", "tag"),
                        ("--commit", "commit"),
                        ("--quality", "quality"),
                        ("--latency-ms", "latency_ms"),
                        ("--cost-usd", "cost_usd"),
                        ("--parallelism", "parallelism"),
                    )
                    if getattr(args, attr, None) is None
                ]
                if missing:
                    print(
                        f"Missing required arguments for record: {', '.join(missing)} "
                        "(or pass --from-receipt <json>)",
                        file=sys.stderr,
                    )
                    return 2

                metrics = ReleaseMetrics(
                    quality_score=float(args.quality),
                    median_latency_ms=float(args.latency_ms),
                    cost_per_task_usd=float(args.cost_usd),
                    effective_parallelism=float(args.parallelism),
                )
                evidence_sha = str(
                    getattr(args, "evidence_sha256", None) or "manual-cli-record"
                )
                entry = leaderboard.append_entry(
                    release_tag=str(args.tag),
                    commit_sha=str(args.commit),
                    metrics=metrics,
                    evidence_sha256=evidence_sha,
                    evidence_class=evidence_class,
                    allow_backfill=allow_backfill,
                    signing_key=signing_key,
                )
        except Exception as exc:
            print(f"Error recording leaderboard entry: {exc}", file=sys.stderr)
            return 1

        if getattr(args, "json", False):
            print(json.dumps(entry.to_dict(), indent=2, sort_keys=True))
        else:
            print(
                f"Recorded #{entry.entry_index} {entry.release_tag} "
                f"(hash={entry.entry_hash[:12]}) -> {ledger_path}"
            )
        return 0

    # Default action: "show"
    if getattr(args, "json", False):
        payload = leaderboard.to_dict(
            signing_key=signing_key,
            require_hmac=require_hmac,
        )
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0 if payload["verification"]["valid"] else 1

    md = leaderboard.render_markdown(
        signing_key=signing_key,
        require_hmac=require_hmac,
    )
    print(md, end="")
    verification = leaderboard.verify_chain(
        signing_key=signing_key,
        require_hmac=require_hmac,
    )
    return 0 if verification.valid else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p_lb = subparsers.add_parser(
        "leaderboard",
        help="Record, verify, and render the cryptographically signed Pareto leaderboard.",
    )
    p_lb.set_defaults(func=cmd_leaderboard, leaderboard_action="show")
    lb_sub = p_lb.add_subparsers(dest="leaderboard_action")

    # show
    p_show = lb_sub.add_parser(
        "show",
        help="Render the Pareto leaderboard (Markdown or JSON).",
    )
    p_show.add_argument("--ledger", help="Path to JSONL leaderboard ledger.")
    p_show.add_argument("--json", action="store_true", help="Output JSON.")
    p_show.add_argument("--markdown", action="store_true", help="Output Markdown (default).")
    p_show.add_argument("--signing-key", help="Optional HMAC signing key for verification.")
    p_show.add_argument("--require-hmac", action="store_true", help="Require HMAC signatures.")
    p_show.set_defaults(func=cmd_leaderboard, leaderboard_action="show")

    # verify
    p_verify = lb_sub.add_parser(
        "verify",
        help="Fail-closed cryptographic verification of the leaderboard chain.",
    )
    p_verify.add_argument("--ledger", help="Path to JSONL leaderboard ledger.")
    p_verify.add_argument("--json", action="store_true", help="Output JSON.")
    p_verify.add_argument("--signing-key", help="Optional HMAC signing key for verification.")
    p_verify.add_argument("--require-hmac", action="store_true", help="Require HMAC signatures.")
    p_verify.set_defaults(func=cmd_leaderboard, leaderboard_action="verify")

    # record
    p_record = lb_sub.add_parser(
        "record",
        help="Append a new cryptographically chained release entry.",
    )
    p_record.add_argument("--ledger", help="Path to JSONL leaderboard ledger.")
    p_record.add_argument("--tag", help="SemVer release tag (e.g. v1.2.0).")
    p_record.add_argument("--commit", help="Git commit SHA.")
    p_record.add_argument("--quality", type=float, help="Quality score in [0.0, 1.0].")
    p_record.add_argument("--latency-ms", type=float, help="Median latency in milliseconds (> 0).")
    p_record.add_argument("--cost-usd", type=float, help="Cost per task in USD (>= 0).")
    p_record.add_argument("--parallelism", type=float, help="Effective parallelism (> 0).")
    p_record.add_argument("--evidence-sha256", help="SHA-256 digest of supporting evidence.")
    p_record.add_argument(
        "--evidence-class",
        default="sandbox_verified",
        help="Honesty Ladder evidence class (default: sandbox_verified).",
    )
    p_record.add_argument(
        "--from-receipt",
        help="Ingest metrics directly from a singularity_arena ReleaseRunReceipt JSON file.",
    )
    p_record.add_argument(
        "--allow-backfill",
        action="store_true",
        help="Allow non-monotonic SemVer tags (e.g. historical backfill).",
    )
    p_record.add_argument("--signing-key", help="Optional HMAC signing key.")
    p_record.add_argument("--json", action="store_true", help="Output recorded entry as JSON.")
    p_record.set_defaults(func=cmd_leaderboard, leaderboard_action="record")

    return p_lb


COMMAND_SPEC = CommandSpec(
    name="leaderboard",
    help="Record, verify, and render the cryptographically signed Pareto leaderboard.",
    register_parser=register_parser,
    handler=cmd_leaderboard,
    group="arena",
)
