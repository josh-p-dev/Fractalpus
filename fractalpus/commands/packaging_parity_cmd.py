"""Cellular CLI command: ``fractalpus packaging-parity``."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import CommandSpec


def cmd_packaging_parity(args: argparse.Namespace) -> int:
    """Execute the zero-drift release packaging parity audit."""
    from fractalpus.release_train.packaging_parity_auditor import (
        audit_packaging_parity,
        format_parity_report,
    )

    repo_root = Path(getattr(args, "repo_root", ".")).resolve()
    wheel_arg = getattr(args, "wheel", None)
    plugin_dir_arg = getattr(args, "plugin_dir", None)
    native_manifest_arg = getattr(args, "native_manifest", None)
    lockfile_arg = getattr(args, "lockfile", None)

    report = audit_packaging_parity(
        repo_root,
        wheel_path=Path(wheel_arg) if wheel_arg else None,
        plugin_dir=Path(plugin_dir_arg) if plugin_dir_arg else None,
        native_manifest=Path(native_manifest_arg) if native_manifest_arg else None,
        lockfile_path=Path(lockfile_arg) if lockfile_arg else None,
    )
    if bool(getattr(args, "json", False)):
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True, default=str))
    else:
        print(format_parity_report(report))
    return 0 if report.ok else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    """Register the ``packaging-parity`` subcommand."""
    p_parity = subparsers.add_parser(
        "packaging-parity",
        help="Audit zero-drift packaging parity across wheel, plugin mirror, native manifest, and lockfile.",
    )
    p_parity.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root (default: '.').",
    )
    p_parity.add_argument(
        "--wheel",
        default=None,
        help="Path to a built .whl archive to audit against live repository sources.",
    )
    p_parity.add_argument(
        "--plugin-dir",
        default=None,
        help="Path to an installed plugin mirror directory to audit.",
    )
    p_parity.add_argument(
        "--native-manifest",
        default=None,
        help="Path to a fractalpus-native binary manifest JSON to audit.",
    )
    p_parity.add_argument(
        "--lockfile",
        default=None,
        help="Path to a fractalpus.lock.json file to audit (auto-detects .ops/fractalpus.lock.json if omitted).",
    )
    p_parity.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output machine-readable JSON.",
    )
    p_parity.set_defaults(func=cmd_packaging_parity)
    return p_parity


COMMAND_SPEC = CommandSpec(
    name="packaging-parity",
    help="Audit zero-drift packaging parity across wheel, plugin mirror, native manifest, and lockfile.",
    register_parser=register_parser,
    handler=cmd_packaging_parity,
    group="ops",
)
