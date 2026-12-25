"""Bus command cell: status, metrics."""
from __future__ import annotations

from fractalpus.bus import BusCommandSpec, resolve_org_bus


def _cmd_status(args):
    return resolve_org_bus().cmd_status(args)


def _cmd_metrics(args):
    return resolve_org_bus().cmd_metrics(args)


def register_status_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_status = subparsers.add_parser("status", allow_abbrev=False)
    p_status.add_argument("--manifest", "--registry-json", dest="manifest", action=org_bus._ManifestCompatAction, default="", help="Optional manifest/registry JSON path (repeatable; omit to scan shifts_dir)")
    p_status.add_argument("--all-active", action="store_true", help="Include all active shift cards (including standalone launch-sniper chats)")
    p_status.add_argument("--tree", action="store_true", help="Render hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3); compact ASCII by default, JSON with --json")
    p_status.add_argument("--ascii", action="store_true", help="Force compact 1-line-per-node ASCII tree output when used with --tree")
    p_status.add_argument("--json", action="store_true", help="Emit full JSON tree when used with --tree (default flat status is always JSON)")
    p_status.add_argument("--summary", action="store_true", help="Emit compact JSON summary counts (<2KB) with by_level and elapsed_ms")
    p_status.add_argument("--format", choices=("json", "table"), default="json", help="Output format for flat status (json default, or compact aligned table)")
    p_status.add_argument("--shifts-dir", default="", help="Override shifts index directory for --tree / bare status lookup")
    p_status.add_argument("--repo-root", default="", help="Workspace root hint for --tree / bare status shift card lookup")
    p_status.add_argument("--max-age-hours", type=float, default=24.0, help="Skip cards older than this many hours in active-only --tree mode (0 disables age filtering)")
    p_status.add_argument("--include-retired", action="store_true", help="Include retired/archived shift cards in output")
    p_status.add_argument("--only-active", "--active-only", dest="only_active", action="store_true", help="Hide retired/archived entries in both JSON and table status modes")
    p_status.add_argument("--all", action="store_true", help="Show full history (retired, [SHIFT-ENDED], and stale-age cards)")
    p_status.set_defaults(func=_cmd_status)

    p_metrics = subparsers.add_parser("metrics", allow_abbrev=False, help="Emit JSON control-plane metrics for BudgetLedger and CircuitRegistry")
    p_metrics.add_argument("--scope-key", default="org_bus", help="BudgetLedger scope_key to snapshot")
    p_metrics.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_metrics.set_defaults(func=_cmd_metrics)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("status", "metrics"),
    register=register_status_commands,
    help="Inspect bus status and control-plane metrics",
)
