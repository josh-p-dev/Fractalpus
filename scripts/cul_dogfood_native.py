"""CLI entrypoint for the native GUI Ghost Hands v3.4.1 dogfood gauntlet."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Ensure worktree root is importable when invoked as a standalone script
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.cul.dogfood_native_gui import (  # noqa: E402
    DEFAULT_ARTIFACT_ROOT,
    DEFAULT_CODEC,
    DEFAULT_JEV_MAX_COST_USD,
    DEFAULT_MAX_BUNDLE_MB,
    DEFAULT_TTL_HOURS,
    run_native_gui_gauntlet,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run the Ghost Hands v3.4.1 native GUI dogfood gauntlet."
    )
    parser.add_argument("--hdesk-count", type=int, default=4)
    parser.add_argument("--codec", type=str, default=DEFAULT_CODEC)
    parser.add_argument("--max-bundle-mb", type=int, default=DEFAULT_MAX_BUNDLE_MB)
    parser.add_argument("--ttl-hours", type=int, default=DEFAULT_TTL_HOURS)
    parser.add_argument("--crash-probe", action="store_true")
    parser.add_argument("--copilot-stress", action="store_true")
    parser.add_argument("--jev-max-cost-usd", type=float, default=DEFAULT_JEV_MAX_COST_USD)
    parser.add_argument("--artifact-root", type=str, default=str(DEFAULT_ARTIFACT_ROOT))
    parser.add_argument("--json", action="store_true", dest="emit_json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    summary = run_native_gui_gauntlet(
        hdesk_count=args.hdesk_count,
        codec=args.codec,
        max_bundle_mb=args.max_bundle_mb,
        ttl_hours=args.ttl_hours,
        crash_probe=args.crash_probe,
        copilot_stress=args.copilot_stress,
        jev_max_cost_usd=args.jev_max_cost_usd,
        artifact_root=args.artifact_root,
    )
    if args.emit_json:
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
    else:
        print(
            f"[cul-dogfood-native] status={summary['status']} "
            f"exit_code={summary['exit_code']} "
            f"hdesks={summary['hdesk_count']} "
            f"defects={summary['defects_count']}"
        )
    return int(summary["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
