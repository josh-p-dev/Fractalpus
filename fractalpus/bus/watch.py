"""Cellular registration for the watch subcommand."""
from __future__ import annotations

import argparse

from fractalpus.bus import register_bus_command, resolve_org_bus


def _cmd_watch(args):
    return resolve_org_bus().cmd_watch(args)


@register_bus_command(
    ("watch",),
    help="Watch active child conversations reactively",
)
def register_watch_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_watch = subparsers.add_parser("watch", allow_abbrev=False)
    org_bus.org_bus_supervisor.add_watch_cli_args(p_watch)
    p_watch.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Watch all active children of a parent conversation ID without a manifest")
    p_watch.add_argument("--timeout", "--timeout-sec", "--timeout-s", dest="max_wait", type=float, default=argparse.SUPPRESS, help="Alias for --max-wait")
    p_watch.add_argument("--restore", action="store_true", help="Restore persisted watches from supervisor state")
    p_watch.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_watch.set_defaults(func=_cmd_watch)
