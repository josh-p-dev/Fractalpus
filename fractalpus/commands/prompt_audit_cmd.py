"""Drop-in CLI cell: ``fractalpus prompt-audit`` (#2512 / G2-4)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_COMMAND_HELP = (
    "Run Pillar-4-safe prompt-retirement and session-start token budget audits."
)
_TOP_DUPLICATES_LIMIT = 10


def _validate_repo_dir(repo: str) -> Path:
    repo_path = Path(repo).expanduser().resolve()
    if not repo_path.exists():
        raise FileNotFoundError(f"Repository path does not exist: {repo_path}")
    if not repo_path.is_dir():
        raise NotADirectoryError(f"Repository path is not a directory: {repo_path}")
    return repo_path


def _add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--repo",
        default=".",
        help="Path to the repository root to scan (default: current directory).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit deterministic JSON output.",
    )


def _cmd_scan(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        audit_prompt_retirement,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_prompt_retirement(repo_root=repo_path, emit_telemetry=False)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit scan: files_scanned={report.files_scanned} "
            f"findings={len(report.findings)} "
            f"duplicate={report.duplicate_count} "
            f"stale={report.stale_version_count} "
            f"gate={report.gate_backed_prose_count} "
            f"est_tokens_saved={report.total_estimated_tokens_saved} "
            f"receipt={report.receipt_sha256[:12]}"
        )
    return 0


def _cmd_duplicates(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        SCHEMA_VERSION,
        scan_duplicate_prose_rules,
        sha256_canonical,
    )

    repo_path = _validate_repo_dir(args.repo)
    findings = scan_duplicate_prose_rules(repo_root=repo_path)
    serialized_findings = [finding.to_dict() for finding in findings]
    total_tokens_saved = sum(int(finding.estimated_tokens_saved) for finding in findings)
    body: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "repo_root": str(repo_path),
        "duplicate_count": len(serialized_findings),
        "total_estimated_tokens_saved": total_tokens_saved,
        "findings": serialized_findings,
    }
    payload = {
        **body,
        "receipt_sha256": sha256_canonical(body),
    }
    if args.as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit duplicates: count={payload['duplicate_count']} "
            f"est_tokens_saved={payload['total_estimated_tokens_saved']} "
            f"receipt={payload['receipt_sha256'][:12]}"
        )
        for finding in findings[:_TOP_DUPLICATES_LIMIT]:
            related = ",".join(finding.related_paths)
            print(
                f"  - {finding.path}:{finding.line_start}-{finding.line_end} "
                f"est_tokens_saved={finding.estimated_tokens_saved} "
                f"related={related} "
                f"summary={finding.summary}"
            )
    return 0


def _cmd_session_start_budget(args: argparse.Namespace) -> int:
    from fractalpus.autophagy.prompt_retirement_auditor import (
        audit_session_start_budget,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_session_start_budget(repo_root=repo_path, emit_telemetry=False)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(
            f"prompt-audit session-start-budget: surfaces={len(report.surfaces)} "
            f"total_tokens={report.total_estimated_tokens} "
            f"total_lines={report.total_lines} "
            f"total_chars={report.total_chars} "
            f"est_dedup_tokens_saved={report.estimated_dedup_tokens_saved} "
            f"receipt={report.receipt_sha256[:12]}"
        )
    return 0


def _cmd_handoffs(args: argparse.Namespace) -> int:
    from fractalpus.skills_mesh.handoff_auditor import (
        audit_handoffs,
        format_handoff_audit_report,
    )

    repo_path = _validate_repo_dir(args.repo)
    report = audit_handoffs(repo_root=repo_path)
    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_handoff_audit_report(report))
    return 0 if report.ok else 1


def _print_help_to_stderr(args: argparse.Namespace) -> None:
    parser = getattr(args, "_prompt_audit_parser", None)
    if isinstance(parser, argparse.ArgumentParser):
        parser.print_help(file=sys.stderr)
        return
    print(
        "usage: fractalpus prompt-audit {scan,duplicates,session-start-budget} "
        "[--repo <path>] [--json]",
        file=sys.stderr,
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "prompt-audit",
        help=_COMMAND_HELP,
    )
    parser.add_argument(
        "--handoffs",
        action="store_true",
        default=False,
        help="Run the Cross-Harness Dual-Surface & *maxx Handoff Auditor.",
    )
    _add_common_args(parser)
    parser.set_defaults(func=cmd_prompt_audit, _prompt_audit_parser=parser)
    sub = parser.add_subparsers(dest="prompt_audit_subcommand", metavar="<subcommand>")

    p_scan = sub.add_parser(
        "scan",
        help="Run a read-only Pillar-4-safe prompt-retirement audit.",
    )
    _add_common_args(p_scan)
    p_scan.set_defaults(prompt_audit_handler=_cmd_scan)

    p_dups = sub.add_parser(
        "duplicates",
        help="Report cross-file duplicate prose rules across prompt surfaces.",
    )
    _add_common_args(p_dups)
    p_dups.set_defaults(prompt_audit_handler=_cmd_duplicates)

    p_budget = sub.add_parser(
        "session-start-budget",
        help="Measure session-start surface size and deduplication opportunities.",
    )
    _add_common_args(p_budget)
    p_budget.set_defaults(prompt_audit_handler=_cmd_session_start_budget)

    return parser


def cmd_prompt_audit(args: argparse.Namespace) -> int:
    handler = getattr(args, "prompt_audit_handler", None)
    if getattr(args, "handoffs", False):
        handler = _cmd_handoffs
    if handler is None:
        _print_help_to_stderr(args)
        return 2
    try:
        return int(handler(args))
    except (FileNotFoundError, NotADirectoryError, ValueError, OSError) as exc:
        print(f"prompt-audit error: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"prompt-audit error: {exc}", file=sys.stderr)
        return 1


COMMAND_SPEC = CommandSpec(
    name="prompt-audit",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_prompt_audit,
    group="consolidation",
)
