"""Cellular CLI command: ``fractalpus gh-browser-farm``."""

from __future__ import annotations

import argparse
import asyncio
import json
from typing import Any

from fractalpus.commands import CommandSpec
from fractalpus.ghost_hands.browser_farm_v2 import (
    DynamicFarmGovernor,
    HyperParallelBrowserFarmV2,
    LoopbackHTTPFarmBackend,
    RealBrowserBridgeBackend,
    TabJob,
    _origin_of,
)
from fractalpus.ghost_hands.dogfood_loopback_server import DogfoodLoopbackServer


def _run_farm_cli(args: argparse.Namespace) -> dict[str, Any]:
    governor = DynamicFarmGovernor(
        min_free_ram_gb=float(args.min_free_ram_gb),
        per_tab_ram_mb=float(args.per_tab_ram_mb),
    )

    if args.mode == "loopback-smoke":
        with DogfoodLoopbackServer() as server:
            tab_count = max(1, int(args.tabs))
            urls = (
                list(args.urls)
                if args.urls
                else [f"{server.base_url}/forms?tab={i}" for i in range(tab_count)]
            )
            jobs = [TabJob(job_id=f"smoke-{i}", url=u) for i, u in enumerate(urls)]
            backend = LoopbackHTTPFarmBackend()
            farm = HyperParallelBrowserFarmV2(backend, governor=governor)
            report = asyncio.run(farm.run_batch(jobs))
            return report.to_dict()

    if not args.urls:
        raise ValueError("--urls is required when --mode is attach-user or persistent-profile")

    mode_map = {
        "attach-user": "attach_user",
        "persistent-profile": "persistent_profile",
    }
    allowed_origins = sorted({_origin_of(u) for u in args.urls if u})
    allow_public_https = any(str(u).strip().lower().startswith("https://") for u in args.urls)
    backend = RealBrowserBridgeBackend(
        mode=mode_map[args.mode],
        allow_live_browser_attach=bool(getattr(args, "allow_live_browser_attach", False)),
        cdp_url=args.cdp_url,
        profile_dir=args.profile_dir,
        allowed_origins=allowed_origins,
        allow_public_https=allow_public_https,
    )
    jobs = [TabJob(job_id=f"tab-{i}", url=u) for i, u in enumerate(args.urls)]
    farm = HyperParallelBrowserFarmV2(backend, governor=governor)

    async def _run_and_teardown() -> Any:
        try:
            return await farm.run_batch(jobs)
        finally:
            await backend.aclose()

    try:
        report = asyncio.run(_run_and_teardown())
    finally:
        backend.close()
    return report.to_dict()


def cmd_gh_browser_farm(args: argparse.Namespace) -> int:
    """Execute the ``fractalpus gh-browser-farm`` command."""
    payload = _run_farm_cli(args)
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"[gh-browser-farm] run={payload['run_id']} "
            f"total={payload['total_jobs']} completed={payload['completed_count']} "
            f"paused={payload['paused_handoff_count']} failed={payload['failed_count']} "
            f"peak_concurrency={payload['peak_concurrency']} "
            f"reconnects={payload['total_reconnects']} "
            f"429_backoffs={payload['total_429_backoffs']} "
            f"elapsed_ms={payload['elapsed_ms']:.1f}"
        )
    return 0 if payload["failed_count"] == 0 else 1


def register_parser(
    subparsers: argparse._SubParsersAction[argparse.ArgumentParser],
) -> argparse.ArgumentParser:
    p = subparsers.add_parser(
        "gh-browser-farm",
        help="Run hyper-parallel 32+ tab Chrome/Edge research & E2E farm with dynamic RAM/429 backpressure.",
    )
    p.add_argument(
        "--mode",
        choices=("loopback-smoke", "attach-user", "persistent-profile"),
        default="loopback-smoke",
        help="Execution backend mode (default: loopback-smoke).",
    )
    p.add_argument(
        "--tabs",
        type=int,
        default=36,
        help="Number of concurrent tabs for loopback-smoke mode (default: 36).",
    )
    p.add_argument(
        "--urls",
        nargs="*",
        default=[],
        help="Target URLs to execute across concurrent tabs.",
    )
    p.add_argument(
        "--min-free-ram-gb",
        type=float,
        default=10.0,
        help="Minimum free host RAM headroom in GB to preserve (default: 10.0).",
    )
    p.add_argument(
        "--per-tab-ram-mb",
        type=float,
        default=180.0,
        help="Estimated memory footprint per tab in MB (default: 180.0).",
    )
    p.add_argument(
        "--cdp-url",
        default=None,
        help="Optional loopback CDP HTTP URL for attach-user mode.",
    )
    p.add_argument(
        "--profile-dir",
        default=None,
        help="Optional persistent Chrome/Edge profile directory.",
    )
    p.add_argument(
        "--allow-live-browser-attach",
        action="store_true",
        default=False,
        help="Explicit opt-in required to attach to a live user browser profile in attach-user mode.",
    )
    p.add_argument("--json", action="store_true", help="Output JSON report.")
    p.set_defaults(func=cmd_gh_browser_farm)
    return p


COMMAND_SPEC = CommandSpec(
    name="gh-browser-farm",
    help="Run hyper-parallel 32+ tab Chrome/Edge research & E2E farm with dynamic RAM/429 backpressure.",
    register_parser=register_parser,
    handler=cmd_gh_browser_farm,
    group="ghost-hands",
)
