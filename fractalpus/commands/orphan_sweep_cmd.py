"""Drop-in CLI cell: ``fractalpus orphan-sweep`` (alias: ``audit-orphans``)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

from fractalpus.commands import CommandSpec


def _load_run_orphan_sweep_audit():
    from fractalpus._paths import load_plugin_script

    try:
        mod = load_plugin_script("orphan_sweep_audit")
        return mod.run_orphan_sweep_audit
    except ImportError:
        script_path = Path(__file__).resolve().parents[2] / "scripts" / "orphan_sweep_audit.py"
        spec = importlib.util.spec_from_file_location("_fractalpus_orphan_sweep_audit", script_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"Unable to load {script_path}")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.run_orphan_sweep_audit


def register_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "orphan-sweep",
        aliases=["audit-orphans"],
        help="Audit production .py/.blood modules for zero-caller orphans.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Path to the repository root to scan (default: .).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=False,
        help="Emit the audit report as JSON.",
    )
    parser.add_argument(
        "--no-ledger",
        dest="no_ledger",
        action="store_true",
        default=True,
        help="Skip emitting capability ledger receipts (default: True).",
    )
    parser.set_defaults(func=cmd_orphan_sweep)
    return parser


def cmd_orphan_sweep(args: argparse.Namespace) -> int:
    try:
        run_orphan_sweep_audit = _load_run_orphan_sweep_audit()
        report = run_orphan_sweep_audit(
            repo_root=args.repo_root,
            emit_ledger=not bool(args.no_ledger),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"orphan-sweep error: {exc}", file=sys.stderr)
        return 1

    if args.as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        status = "OK" if report["passed"] else "FAIL"
        print(
            f"{status}: zero_caller_production_orphans={report['zero_caller_production_orphans']} "
            f"parse_errors={len(report['parse_errors'])}"
        )
        for item in report["orphans"]:
            print(f"  [{item['rule']}] {item['file']} - {item['message']}")
    return 0 if report["passed"] else 1


COMMAND_SPEC = CommandSpec(
    name="orphan-sweep",
    help="Audit production .py/.blood modules for zero-caller orphans.",
    register_parser=register_parser,
    handler=cmd_orphan_sweep,
    aliases=("audit-orphans",),
    group="quality",
)
