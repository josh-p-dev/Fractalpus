"""Drop-in CLI cell: ``fractalpus lifecycle-audit``.

Exposes lifecycle consumption auditing and post-wave 5-organ consolidation
autowiring with deterministic JSON/human outputs and strict input validation.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

__all__ = ["COMMAND_SPEC", "cmd_lifecycle_audit", "register_parser"]

POST_WAVE_ORGAN_IDS: tuple[str, ...] = (
    "VerifierBrierEngine",
    "NegativeLedgerAntibodies",
    "ShinkaNoveltyUCB1",
    "NativeWalMotifMiner",
    "PromptRetirementAuditor",
)
_VALID_POST_WAVE_ORGANS: frozenset[str] = frozenset(POST_WAVE_ORGAN_IDS)
_SUBCOMMANDS: tuple[str, ...] = ("scan", "cli-only", "run-post-wave")


def _validate_path_arg(
    raw: str | Path,
    flag_name: str,
    *,
    must_be_dir: bool = False,
) -> Path | None:
    """Validate a CLI path argument, emitting stderr errors on invalid input."""
    text = str(raw) if isinstance(raw, Path) else raw
    if not isinstance(text, str) or not text.strip():
        print(f"lifecycle-audit error: {flag_name} must not be empty.", file=sys.stderr)
        return None
    if "\x00" in text:
        print(
            f"lifecycle-audit error: {flag_name} must not contain NUL bytes.",
            file=sys.stderr,
        )
        return None
    try:
        resolved = Path(text).expanduser().resolve()
    except (OSError, ValueError) as exc:
        print(
            f"lifecycle-audit error: invalid {flag_name} '{text}': {exc}",
            file=sys.stderr,
        )
        return None
    if must_be_dir and (not resolved.exists() or not resolved.is_dir()):
        print(
            f"lifecycle-audit error: {flag_name} does not exist or is not a directory: {resolved}",
            file=sys.stderr,
        )
        return None
    return resolved


def _parse_organs(raw_organs: list[str] | None) -> tuple[list[str] | None, str | None]:
    """Parse comma-separated and/or repeatable ``--organs`` values."""
    if raw_organs is None:
        return None, None
    parsed: list[str] = []
    seen: set[str] = set()
    for chunk in raw_organs:
        if "\x00" in chunk:
            return None, "--organs must not contain NUL bytes."
        for item in chunk.split(","):
            name = item.strip()
            if not name:
                continue
            if name not in seen:
                seen.add(name)
                parsed.append(name)
    if not parsed:
        valid = ", ".join(POST_WAVE_ORGAN_IDS)
        return None, f"--organs specified no valid organ IDs. Valid IDs: {valid}"
    unknown = [name for name in parsed if name not in _VALID_POST_WAVE_ORGANS]
    if unknown:
        valid = ", ".join(POST_WAVE_ORGAN_IDS)
        return (
            None,
            f"Unknown organ ID(s): {', '.join(unknown)}. Valid IDs: {valid}",
        )
    return parsed, None


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register ``fractalpus lifecycle-audit`` and its subcommands."""
    parser = subparsers.add_parser(
        "lifecycle-audit",
        help="Audit organ lifecycle consumption and run post-wave consolidation autowiring.",
    )
    parser.set_defaults(func=cmd_lifecycle_audit)

    action_subparsers = parser.add_subparsers(
        dest="subcommand",
        title="subcommands",
        metavar="<subcommand>",
    )

    p_scan = action_subparsers.add_parser(
        "scan",
        help="Scan repository organs and classify lifecycle consumption.",
    )
    p_scan.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root to scan (default: '.').",
    )
    p_scan.add_argument(
        "--top",
        type=int,
        default=20,
        help="Maximum number of highest-leverage unconsumed entries to include (default: 20).",
    )
    p_scan.add_argument(
        "--no-transitive",
        action="store_true",
        default=False,
        help="Exclude transitive lifecycle callers (count direct imports only).",
    )
    p_scan.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the scan report as JSON.",
    )
    p_scan.add_argument(
        "--json-out",
        default=None,
        help="Write the scan report JSON atomically to this path (BOM-less UTF-8, LF).",
    )
    p_scan.set_defaults(func=cmd_lifecycle_audit)

    p_cli_only = action_subparsers.add_parser(
        "cli-only",
        help="List organs classified as CLI_WRAPPER_ONLY.",
    )
    p_cli_only.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root to scan (default: '.').",
    )
    p_cli_only.add_argument(
        "--no-transitive",
        action="store_true",
        default=False,
        help="Exclude transitive lifecycle callers (count direct imports only).",
    )
    p_cli_only.add_argument(
        "--fail-on-cli-only",
        action="store_true",
        default=False,
        help="Exit with code 1 when one or more CLI_WRAPPER_ONLY organs are found.",
    )
    p_cli_only.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the CLI-wrapper-only report as JSON.",
    )
    p_cli_only.add_argument(
        "--json-out",
        default=None,
        help="Write the CLI-wrapper-only report JSON atomically to this path (BOM-less UTF-8, LF).",
    )
    p_cli_only.set_defaults(func=cmd_lifecycle_audit)

    p_post_wave = action_subparsers.add_parser(
        "run-post-wave",
        help="Run the 5-organ post-wave consolidation pipeline.",
    )
    p_post_wave.add_argument(
        "--ops-dir",
        default=None,
        help="Path to the .ops directory (default: <repo-root>/.ops).",
    )
    p_post_wave.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root (default: '.').",
    )
    p_post_wave.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Run without writing artifacts, receipt logs, or ledger entries.",
    )
    p_post_wave.add_argument(
        "--organs",
        action="append",
        default=None,
        help=(
            "Organ ID(s) to run (comma-separated and/or repeatable). "
            f"Valid IDs: {', '.join(POST_WAVE_ORGAN_IDS)}."
        ),
    )
    p_post_wave.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the post-wave consolidation report as JSON.",
    )
    p_post_wave.set_defaults(func=cmd_lifecycle_audit)

    return parser


def _write_json_out(out_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write BOM-less UTF-8 JSON with LF newlines."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=out_path.parent,
            mode="w",
            encoding="utf-8",
            newline="\n",
            delete=False,
        ) as tmp:
            json.dump(payload, tmp, indent=2, sort_keys=True)
            tmp.write("\n")
            tmp_path = tmp.name
        os.replace(tmp_path, out_path)
    except OSError:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def _cmd_scan(args: argparse.Namespace) -> int:
    from fractalpus.auditor_cells.lifecycle_consumption_auditor import (
        format_consumption_summary,
        scan_lifecycle_consumption,
    )

    repo_root = _validate_path_arg(
        getattr(args, "repo_root", "."),
        "--repo-root",
        must_be_dir=True,
    )
    if repo_root is None:
        return 2

    raw_json_out = getattr(args, "json_out", None)
    json_out: Path | None = None
    if raw_json_out is not None:
        json_out = _validate_path_arg(raw_json_out, "--json-out", must_be_dir=False)
        if json_out is None:
            return 2

    top = getattr(args, "top", None)
    if top is not None and top < 0:
        print(
            f"lifecycle-audit error: --top must be >= 0 (got {top}).",
            file=sys.stderr,
        )
        return 2

    include_transitive = not bool(getattr(args, "no_transitive", False))
    try:
        report = scan_lifecycle_consumption(
            repo_root,
            include_transitive=include_transitive,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"lifecycle-audit scan error: {exc}", file=sys.stderr)
        return 1

    if top is not None:
        trimmed_backlog = report.highest_leverage_unconsumed[:top]
        report = replace(report, highest_leverage_unconsumed=trimmed_backlog)

    payload = report.to_dict()
    if json_out is not None:
        try:
            _write_json_out(json_out, payload)
        except OSError as exc:
            print(f"lifecycle-audit scan error: failed to write --json-out: {exc}", file=sys.stderr)
            return 1

    if bool(getattr(args, "as_json", False)):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(format_consumption_summary(report))
    return 0


def _cmd_cli_only(args: argparse.Namespace) -> int:
    from fractalpus.auditor_cells.lifecycle_consumption_auditor import (
        find_cli_wrapper_only_organs,
    )

    repo_root = _validate_path_arg(
        getattr(args, "repo_root", "."),
        "--repo-root",
        must_be_dir=True,
    )
    if repo_root is None:
        return 2

    raw_json_out = getattr(args, "json_out", None)
    json_out: Path | None = None
    if raw_json_out is not None:
        json_out = _validate_path_arg(raw_json_out, "--json-out", must_be_dir=False)
        if json_out is None:
            return 2

    include_transitive = not bool(getattr(args, "no_transitive", False))
    fail_on_cli_only = bool(getattr(args, "fail_on_cli_only", False))
    try:
        records = find_cli_wrapper_only_organs(
            repo_root,
            include_transitive=include_transitive,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"lifecycle-audit cli-only error: {exc}", file=sys.stderr)
        return 1

    payload = {
        "repo_root": str(repo_root),
        "include_transitive": include_transitive,
        "count": len(records),
        "organs": [r.to_dict() for r in records],
        "fail_on_cli_only": fail_on_cli_only,
    }
    if json_out is not None:
        try:
            _write_json_out(json_out, payload)
        except OSError as exc:
            print(f"lifecycle-audit cli-only error: failed to write --json-out: {exc}", file=sys.stderr)
            return 1

    if bool(getattr(args, "as_json", False)):
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        if not records:
            print(
                f"CLI_WRAPPER_ONLY organs: 0 found "
                f"(repo_root={repo_root}, include_transitive={include_transitive})"
            )
        else:
            print(
                f"CLI_WRAPPER_ONLY organs: {len(records)} found "
                f"(repo_root={repo_root}, include_transitive={include_transitive})"
            )
            for rec in records:
                wrappers = (
                    ", ".join(rec.cli_wrapper_callers)
                    if rec.cli_wrapper_callers
                    else "none"
                )
                target = rec.suggested_target_surface or "unspecified"
                print(
                    f"  - {rec.organ_id} ({rec.rel_path}) "
                    f"wrappers=[{wrappers}] -> {target}"
                )

    if fail_on_cli_only and len(records) > 0:
        return 1
    return 0


def _cmd_run_post_wave(args: argparse.Namespace) -> int:
    from fractalpus.consolidation.post_wave_organ_autowirer import (
        format_post_wave_summary,
        run_post_wave_consolidation_pipeline,
    )

    repo_root = _validate_path_arg(
        getattr(args, "repo_root", "."),
        "--repo-root",
        must_be_dir=False,
    )
    if repo_root is None:
        return 2

    raw_ops_dir = getattr(args, "ops_dir", None)
    if raw_ops_dir is None:
        ops_dir = repo_root / ".ops"
    else:
        ops_dir = _validate_path_arg(raw_ops_dir, "--ops-dir", must_be_dir=False)
        if ops_dir is None:
            return 2

    parsed_organs, organ_err = _parse_organs(getattr(args, "organs", None))
    if organ_err is not None:
        print(f"lifecycle-audit error: {organ_err}", file=sys.stderr)
        return 2

    dry_run = bool(getattr(args, "dry_run", False))
    try:
        report = run_post_wave_consolidation_pipeline(
            ops_dir,
            dry_run=dry_run,
            repo_root=repo_root,
            organs=parsed_organs,
        )
    except Exception as exc:  # noqa: BLE001
        print(f"lifecycle-audit run-post-wave error: {exc}", file=sys.stderr)
        return 1

    if bool(getattr(args, "as_json", False)):
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_post_wave_summary(report))
    return 0 if report.crash_count == 0 else 1


def cmd_lifecycle_audit(args: argparse.Namespace) -> int:
    """Dispatch ``fractalpus lifecycle-audit <subcommand>``."""
    subcommand = getattr(args, "subcommand", None)
    if subcommand == "scan":
        return _cmd_scan(args)
    if subcommand == "cli-only":
        return _cmd_cli_only(args)
    if subcommand == "run-post-wave":
        return _cmd_run_post_wave(args)
    print(
        f"lifecycle-audit error: expected a subcommand ({', '.join(_SUBCOMMANDS)}).",
        file=sys.stderr,
    )
    return 2


COMMAND_SPEC = CommandSpec(
    name="lifecycle-audit",
    help="Audit organ lifecycle consumption and run post-wave consolidation autowiring.",
    register_parser=register_parser,
    handler=cmd_lifecycle_audit,
    group="governance",
)
