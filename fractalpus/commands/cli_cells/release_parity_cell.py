"""Drop-in CLI cell for ``fractalpus release-parity`` and ``fractalpus parity-check``."""

from __future__ import annotations

import argparse
import json
import tempfile
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.crucibles.release_to_upgrade_crucible import (
    format_crucible_report,
    run_release_to_upgrade_crucible,
)
from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.release_parity_mirror import (
    format_human_report,
    format_local_parity_human_report,
    run_post_release_local_parity_gate,
    run_pre_release_parity_mirror,
)

PRIORITY = 100


def _build_subparser_args(parser: argparse.ArgumentParser, *, allow_action: bool = False) -> None:
    if allow_action:
        parser.add_argument(
            "action",
            nargs="?",
            choices=("parity-check",),
            default=None,
            help="Optional alias action (runs the full pre-release parity mirror).",
        )
    parser.add_argument(
        "--repo-root",
        dest="repo_root",
        type=Path,
        default=None,
        help="Repository root directory (default: checkout root or current working directory).",
    )
    parser.add_argument(
        "--expected-version",
        dest="expected_version",
        default=None,
        help="Expected SemVer X.Y.Z override (leading 'v' is stripped).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON receipt.")
    parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Fail on additive living-doc count drift instead of reporting advisories.",
    )
    parser.add_argument(
        "--check-docs",
        action="store_true",
        default=False,
        help="Also run the offline S0 living-docs sync check via fractalpus.docs_sync.pipeline.",
    )
    parser.add_argument(
        "--run-crucible",
        action="store_true",
        default=False,
        help="Run the offline EY-2 release-to-upgrade certification crucible.",
    )
    parser.add_argument(
        "--crucible-sandbox",
        dest="crucible_sandbox",
        type=Path,
        default=None,
        help="Optional sandbox directory for --run-crucible (defaults to a temporary directory).",
    )
    parser.add_argument(
        "--local-parity",
        dest="local_parity",
        action="store_true",
        default=False,
        help="Run the fail-closed 3-surface Post-Release Local-Parity Gate.",
    )
    parser.add_argument(
        "--tag",
        dest="tag",
        default=None,
        help="Released tag (e.g. v0.1.0) verified by --local-parity.",
    )
    parser.add_argument(
        "--plugin-json",
        dest="plugin_json",
        type=Path,
        default=None,
        help="Optional override path to installed plugin.json for --local-parity.",
    )
    parser.add_argument(
        "--native-binary",
        dest="native_binary",
        type=Path,
        default=None,
        help="Optional override path to fractalpus-native binary for --local-parity.",
    )
    parser.add_argument(
        "--sha256sums",
        dest="sha256sums",
        type=Path,
        default=None,
        help="Optional override path to release SHA256SUMS.txt for --local-parity.",
    )
    parser.add_argument(
        "--force-local-parity",
        dest="force_local_parity",
        action="store_true",
        default=False,
        help="Fail closed on missing host plugin.json even when running on CI/headless Linux.",
    )


def cmd_release_parity(args: argparse.Namespace) -> int:
    """Execute ``fractalpus release-parity`` / ``fractalpus parity-check``."""
    raw_root = getattr(args, "repo_root", None)
    repo_root = Path(raw_root).resolve() if raw_root is not None else None
    if getattr(args, "run_crucible", False):
        expected_ver = getattr(args, "expected_version", None)
        version = str(expected_ver).lstrip("v") if expected_ver else "0.0.0-cert.1"
        raw_sandbox = getattr(args, "crucible_sandbox", None)
        if raw_sandbox is not None:
            receipt = run_release_to_upgrade_crucible(Path(raw_sandbox), version=version)
        else:
            with tempfile.TemporaryDirectory(prefix="ey2_crucible_") as tmp_dir:
                receipt = run_release_to_upgrade_crucible(Path(tmp_dir), version=version)
        if getattr(args, "json", False):
            print(json.dumps(receipt.to_dict(), indent=2))
        else:
            print(format_crucible_report(receipt))
        return int(receipt.exit_code)
    if getattr(args, "check_docs", False):
        docs_result = run_living_docs_pipeline(
            repo_root or Path.cwd(),
            write=False,
            expected_version=getattr(args, "expected_version", None),
            offline=True,
        )
        if getattr(args, "json", False):
            print(json.dumps(docs_result, indent=2))
        else:
            status = docs_result.get("status", "unknown")
            keys = docs_result.get("mismatched_keys") or []
            print(f"living_docs_sync: status={status} mismatched_keys={keys}")
        return int(docs_result.get("exit_code", 1))
    if getattr(args, "local_parity", False):
        lp_report = run_post_release_local_parity_gate(
            tag=getattr(args, "tag", None) or getattr(args, "expected_version", None),
            repo_root=repo_root,
            plugin_json_path=getattr(args, "plugin_json", None),
            native_binary_path=getattr(args, "native_binary", None),
            sha256sums_path=getattr(args, "sha256sums", None),
            force=bool(getattr(args, "force_local_parity", False)),
        )
        if getattr(args, "json", False):
            print(json.dumps(lp_report.to_dict(), indent=2))
        else:
            print(format_local_parity_human_report(lp_report))
        return int(lp_report.exit_code)
    report = run_pre_release_parity_mirror(
        repo_root,
        expected_version=getattr(args, "expected_version", None),
        strict=bool(getattr(args, "strict", False)),
    )
    if getattr(args, "json", False):
        print(json.dumps(report.to_dict(), indent=2))
    else:
        print(format_human_report(report))
    return int(report.exit_code)


def register_parser(
    subparsers: Any,
    skip_cmds: set[str] | frozenset[str] | None = None,
) -> Any:
    """Register ``release-parity`` (with optional ``parity-check`` arg) and ``parity-check``."""
    skip = set(skip_cmds or ())
    primary_parser = None
    if "release-parity" not in skip:
        primary_parser = subparsers.add_parser(
            "release-parity",
            help="Run the fast (<10s) pre-release parity mirror.",
        )
        _build_subparser_args(primary_parser, allow_action=True)
        primary_parser.set_defaults(func=cmd_release_parity)
    if "parity-check" not in skip:
        alias_parser = subparsers.add_parser(
            "parity-check",
            help="Alias for `fractalpus release-parity`.",
        )
        _build_subparser_args(alias_parser, allow_action=False)
        alias_parser.set_defaults(func=cmd_release_parity)
        if primary_parser is None:
            primary_parser = alias_parser
    return primary_parser


def passthrough_dispatch(raw_argv: list[str]) -> int | None:
    """Fast-path dispatch for ``release-parity`` and ``parity-check``."""
    if not raw_argv:
        return None
    lead = raw_argv[0]
    if lead == "release-parity":
        rest = list(raw_argv[1:])
        if rest and rest[0] == "parity-check":
            rest = rest[1:]
        prog = "fractalpus release-parity"
    elif lead == "parity-check":
        rest = list(raw_argv[1:])
        prog = "fractalpus parity-check"
    else:
        return None

    parser = argparse.ArgumentParser(
        prog=prog,
        description="Run the fast (<10s) pre-release parity mirror.",
    )
    _build_subparser_args(parser, allow_action=False)
    try:
        args = parser.parse_args(rest)
    except SystemExit as exc:
        code = exc.code
        return int(code) if isinstance(code, int) else (0 if not code else 2)
    return cmd_release_parity(args)


COMMAND_SPEC = CommandSpec(
    name="release-parity",
    help="Run the fast (<10s) pre-release parity mirror.",
    register_parser=register_parser,
    handler=cmd_release_parity,
    group="release",
    priority=PRIORITY,
)

BACKWARD_COMPAT_EXPORTS: tuple[str, ...] = (
    "cmd_release_parity",
    "register_parser",
    "passthrough_dispatch",
    "COMMAND_SPEC",
)
