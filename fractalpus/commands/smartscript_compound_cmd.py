"""CLI command cell for cross-project SmartScript compounding."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.smartscripts.cross_project_compounding import (
    BundleIntegrityError,
    CompoundingError,
    SanitizationLeakError,
    export_compounding_bundle,
    import_compounding_bundle,
    run_cross_project_compounding,
    verify_bundle_integrity,
)

_COMMAND_HELP = (
    "Export, verify, import, and run sanitized cross-project SmartScript "
    "compounding bundles."
)


def _add_json_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )


def _add_explain_flag(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--explain",
        action="store_true",
        help="Show a human-readable step preview without mutating disk.",
    )


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``smartscript-compound`` CLI command and its subcommands."""
    p = subparsers.add_parser("smartscript-compound", help=_COMMAND_HELP)
    _add_json_flag(p)
    p.set_defaults(func=cmd_smartscript_compound)

    action_subparsers = p.add_subparsers(dest="compound_action")

    export_parser = action_subparsers.add_parser(
        "export",
        help="Export a sanitized compounding bundle from a source repository.",
    )
    export_parser.add_argument(
        "--source-repo",
        default=".",
        help="Source repository root directory (default: .).",
    )
    export_parser.add_argument(
        "--output",
        default=None,
        help="Optional output path for the exported bundle JSON file.",
    )
    export_parser.add_argument(
        "--store-dir",
        default=None,
        help="Optional override path for the source SmartScript store directory.",
    )
    export_parser.add_argument(
        "--source-label",
        default=None,
        help="Optional sanitized label identifying the source repository.",
    )
    export_parser.add_argument(
        "--include-ungraduated",
        action="store_true",
        help="Include ungraduated SmartScripts in the exported bundle.",
    )
    _add_explain_flag(export_parser)
    _add_json_flag(export_parser)
    export_parser.set_defaults(func=cmd_smartscript_compound)

    verify_parser = action_subparsers.add_parser(
        "verify",
        help="Verify integrity and sanitization of a compounding bundle.",
    )
    verify_parser.add_argument(
        "--bundle",
        required=True,
        help="Path to the compounding bundle JSON file.",
    )
    verify_parser.add_argument(
        "--no-sanitization-check",
        action="store_true",
        help="Skip sanitization leak scanning during bundle verification.",
    )
    _add_explain_flag(verify_parser)
    _add_json_flag(verify_parser)
    verify_parser.set_defaults(func=cmd_smartscript_compound)

    import_parser = action_subparsers.add_parser(
        "import",
        help="Import a verified compounding bundle into a target repository.",
    )
    import_parser.add_argument(
        "--bundle",
        required=True,
        help="Path to the compounding bundle JSON file.",
    )
    import_parser.add_argument(
        "--target-repo",
        default=".",
        help="Target repository root directory (default: .).",
    )
    import_parser.add_argument(
        "--store-dir",
        default=None,
        help="Optional override path for the target SmartScript store directory.",
    )
    _add_explain_flag(import_parser)
    _add_json_flag(import_parser)
    import_parser.set_defaults(func=cmd_smartscript_compound)

    run_parser = action_subparsers.add_parser(
        "run",
        help="Run end-to-end export, verification, and import across repositories.",
    )
    run_parser.add_argument(
        "--source-repo",
        default=".",
        help="Source repository root directory (default: .).",
    )
    run_parser.add_argument(
        "--target-repo",
        required=True,
        help="Target repository root directory.",
    )
    run_parser.add_argument(
        "--bundle",
        default=None,
        help="Optional path for the intermediate compounding bundle JSON file.",
    )
    run_parser.add_argument(
        "--report",
        default=None,
        help="Optional output path for the compounding run report JSON file.",
    )
    run_parser.add_argument(
        "--include-ungraduated",
        action="store_true",
        help="Include ungraduated SmartScripts in the compounding run.",
    )
    _add_explain_flag(run_parser)
    _add_json_flag(run_parser)
    run_parser.set_defaults(func=cmd_smartscript_compound)

    return p


def _format_summary(action: str, result: Any) -> str:
    if not isinstance(result, dict):
        return f"smartscript-compound {action}: {result}"
    ok = result.get("ok", True)
    status = "ok" if ok else "failed"
    parts = [f"smartscript-compound {action}: {status}"]
    for key in (
        "bundle_path",
        "report_path",
        "exported",
        "imported",
        "skipped",
        "count",
        "summary",
    ):
        if key in result:
            parts.append(f"{key}={result[key]}")
    return " ".join(parts)


def _emit_error(as_json: bool, exc: BaseException, action: str | None = None) -> int:
    error_type = type(exc).__name__
    if as_json:
        payload = {
            "ok": False,
            "error": str(exc),
            "error_type": error_type,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        prefix = f"smartscript-compound {action}" if action else "smartscript-compound"
        print(f"{prefix}: error ({error_type}): {exc}", file=sys.stderr)
    return 1


def _format_explain(action: str, args: argparse.Namespace) -> str:
    if action == "export":
        steps = [
            f"Resolve source repo {args.source_repo!r} (store_dir={args.store_dir or 'default'})",
            f"Select SmartScripts (include_ungraduated={bool(args.include_ungraduated)})",
            "Sanitize secrets and host-specific paths from exported entries",
            f"Write compounding bundle JSON to {args.output or 'default output path'}",
        ]
    elif action == "verify":
        steps = [
            f"Load compounding bundle JSON from {args.bundle!r}",
            "Verify bundle SHA-256 integrity seal",
            f"Sanitization leak scan: {'skipped' if args.no_sanitization_check else 'enabled'}",
        ]
    elif action == "import":
        steps = [
            f"Load and verify compounding bundle JSON from {args.bundle!r}",
            f"Resolve target repo {args.target_repo!r} (store_dir={args.store_dir or 'default'})",
            "Import verified SmartScripts into target store without overwriting existing seals",
        ]
    else:
        steps = [
            f"Export sanitized compounding bundle from {args.source_repo!r} (include_ungraduated={bool(args.include_ungraduated)})",
            f"Verify bundle integrity and sanitization ({args.bundle or 'temporary bundle path'})",
            f"Import verified SmartScripts into target repo {args.target_repo!r}",
            f"Write compounding run report to {args.report or 'default report path'}",
        ]
    lines = [f"Explain: smartscript-compound {action} (preview only, no disk mutation)"]
    for idx, step in enumerate(steps, start=1):
        lines.append(f"  {idx}. {step}")
    return "\n".join(lines)


def cmd_smartscript_compound(args: argparse.Namespace) -> int:
    """Dispatch ``smartscript-compound`` subcommands."""
    action = getattr(args, "compound_action", None)
    as_json = bool(getattr(args, "as_json", False))

    if not action:
        if as_json:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "No subcommand specified. Expected one of: export, verify, import, run.",
                        "error_type": "UsageError",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            print(
                "smartscript-compound: specify a subcommand (export, verify, import, run)",
                file=sys.stderr,
            )
        return 1

    if bool(getattr(args, "explain", False)) and not as_json and action in {"export", "verify", "import", "run"}:
        print(_format_explain(action, args))
        return 0

    try:
        if action == "export":
            result = export_compounding_bundle(
                source_repo=args.source_repo,
                output_path=args.output,
                store_dir=args.store_dir,
                source_label=args.source_label,
                include_ungraduated=bool(args.include_ungraduated),
            )
        elif action == "verify":
            result = verify_bundle_integrity(
                bundle=args.bundle,
                check_sanitization=not bool(args.no_sanitization_check),
            )
        elif action == "import":
            result = import_compounding_bundle(
                bundle=args.bundle,
                target_repo=args.target_repo,
                store_dir=args.store_dir,
            )
        elif action == "run":
            result = run_cross_project_compounding(
                source_repo=args.source_repo,
                target_repo=args.target_repo,
                bundle_path=args.bundle,
                report_path=args.report,
                include_ungraduated=bool(args.include_ungraduated),
            )
        else:
            return _emit_error(
                as_json,
                ValueError(f"Unknown subcommand: {action}"),
                action=action,
            )
    except (BundleIntegrityError, SanitizationLeakError, CompoundingError) as exc:
        return _emit_error(as_json, exc, action=action)

    if as_json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(_format_summary(action, result))

    if (
        action in {"verify", "run"}
        and isinstance(result, dict)
        and not result.get("ok", True)
    ):
        return 1
    return 0


COMMAND_SPEC = CommandSpec(
    name="smartscript-compound",
    help=_COMMAND_HELP,
    register_parser=register_parser,
    handler=cmd_smartscript_compound,
    group="smartscripts",
)
