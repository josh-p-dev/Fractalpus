"""Drop-in CLI cell: ``fractalpus witness-audit`` (#3111)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.eval.blind_witness_grader import (
    IsolationViolationError,
    audit_contested_failure,
)
from fractalpus.eval.grader_quarantine import (
    is_builder_edit_blocked,
    verify_quarantine_ledger,
)


def _load_json_arg(raw_json: str | None, file_path: str | None, label: str) -> Any:
    if raw_json is not None:
        return json.loads(raw_json)
    if file_path is not None:
        return json.loads(Path(file_path).read_text(encoding="utf-8"))
    raise ValueError(f"Either --{label}-json or --{label}-file is required.")


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "witness-audit",
        help="Run Blind-Witness fault attribution and defective-grader quarantine checks (#3111).",
    )
    parser.add_argument(
        "--repo",
        default=".",
        help="Repository root containing .ops/eval/grader_quarantine.jsonl (default: .).",
    )
    parser.add_argument(
        "--ledger",
        default=None,
        help="Optional explicit path to the quarantine JSONL ledger.",
    )
    parser.add_argument(
        "--spec-file",
        default=None,
        help="Path to JSON file containing the original specification.",
    )
    parser.add_argument(
        "--spec-json",
        default=None,
        help="Inline JSON string containing the original specification.",
    )
    parser.add_argument(
        "--evidence-file",
        default=None,
        help="Path to JSON file containing raw observed CI/test evidence.",
    )
    parser.add_argument(
        "--evidence-json",
        default=None,
        help="Inline JSON string containing raw observed CI/test evidence.",
    )
    parser.add_argument(
        "--builder-cid",
        default="unknown_builder",
        help="Failing builder conversation ID to quarantine if defective_grader is confirmed.",
    )
    parser.add_argument(
        "--test-target",
        dest="test_targets",
        action="append",
        default=[],
        help="Quarantined test/assertion file path (repeatable).",
    )
    parser.add_argument(
        "--strict-isolation",
        action="store_true",
        default=False,
        help="Reject input containing builder prose or candidate diffs instead of stripping.",
    )
    parser.add_argument(
        "--force-s2",
        action="store_true",
        default=False,
        help="Force escalation to OpenRouter :floor S2 client.",
    )
    live_group = parser.add_mutually_exclusive_group()
    live_group.add_argument(
        "--live",
        dest="live_mode",
        action="store_const",
        const=True,
        default="auto",
        help="Force live S1 (jev-1.16.0) / S2 (OpenRouter :floor) API calls.",
    )
    live_group.add_argument(
        "--no-live",
        dest="live_mode",
        action="store_const",
        const=False,
        help="Disable live API calls (fail closed if no client is injected).",
    )
    parser.add_argument(
        "--no-quarantine",
        action="store_true",
        default=False,
        help="Do not append a quarantine receipt to the ledger (dry-run audit).",
    )
    parser.add_argument(
        "--verify-ledger",
        action="store_true",
        default=False,
        help="Verify hash-chain integrity of the quarantine JSONL ledger.",
    )
    parser.add_argument(
        "--check-edit",
        nargs=2,
        metavar=("BUILDER_CID", "TARGET_PATH"),
        default=None,
        help="Check whether BUILDER_CID is blocked from editing TARGET_PATH (exit 2 if blocked).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit structured JSON output.",
    )
    parser.set_defaults(func=cmd_witness_audit)
    return parser


def cmd_witness_audit(args: argparse.Namespace) -> int:
    if args.verify_ledger:
        report = verify_quarantine_ledger(repo_root=args.repo, ledger_path=args.ledger)
        if args.as_json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(
                f"witness-audit verify-ledger ok={report['ok']} "
                f"count={report['count']} errors={len(report['errors'])}"
            )
        return 0 if report["ok"] else 1

    if args.check_edit is not None:
        builder_cid, target_path = args.check_edit
        blocked, receipt = is_builder_edit_blocked(
            builder_cid,
            target_path,
            repo_root=args.repo,
            ledger_path=args.ledger,
        )
        payload = {
            "builder_cid": builder_cid,
            "target_path": target_path,
            "blocked": blocked,
            "receipt": receipt,
        }
        if args.as_json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(
                f"witness-audit check-edit builder={builder_cid} "
                f"target={target_path} blocked={blocked}"
            )
        return 2 if blocked else 0

    try:
        original_spec = _load_json_arg(args.spec_json, args.spec_file, "spec")
        raw_evidence = _load_json_arg(args.evidence_json, args.evidence_file, "evidence")
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"witness-audit input error: {exc}", file=sys.stderr)
        return 1

    try:
        result = audit_contested_failure(
            original_spec=original_spec,
            raw_observed_evidence=raw_evidence,
            failing_builder_cid=args.builder_cid,
            test_targets=args.test_targets,
            repo_root=args.repo,
            ledger_path=args.ledger,
            force_s2=bool(args.force_s2),
            strict_isolation=bool(args.strict_isolation),
            allow_live_clients=args.live_mode,
            emit_quarantine=not bool(args.no_quarantine),
        )
    except IsolationViolationError as exc:
        print(f"witness-audit isolation violation: {exc}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001
        print(f"witness-audit error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(result.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"witness-audit classification={result.classification} "
            f"decision={result.decision} "
            f"confidence={result.confidence:.2f} "
            f"quarantined={result.quarantined} "
            f"triage_path={result.triage_path}"
        )
    return 0


COMMAND_SPEC = CommandSpec(
    name="witness-audit",
    help="Run Blind-Witness fault attribution and defective-grader quarantine checks (#3111).",
    register_parser=register_parser,
    handler=cmd_witness_audit,
    group="eval",
)
