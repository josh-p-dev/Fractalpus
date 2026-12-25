"""Bus command cell: audit-worktrees, close-wave."""
from __future__ import annotations

from fractalpus.bus import BusCommandSpec, resolve_org_bus


def _cmd_audit_worktrees(args):
    return resolve_org_bus().cmd_audit_worktrees(args)


def _cmd_close_wave(args):
    return resolve_org_bus().cmd_close_wave(args)


def register_worktree_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_awt = subparsers.add_parser("audit-worktrees", allow_abbrev=False)
    p_awt.add_argument("--repo-root", default="")
    p_awt.add_argument("--apply", action="store_true", help="Remove stale existing worktrees via `git worktree remove` (never --force or rm -rf)")
    p_awt.add_argument("--prune", action="store_true", help="Run `git worktree prune` after audit/apply")
    p_awt.add_argument("--manifest", default="")
    p_awt.add_argument("--json", action="store_true")
    p_awt.set_defaults(func=_cmd_audit_worktrees)

    p_cw = subparsers.add_parser("close-wave", allow_abbrev=False)
    p_cw.add_argument("--wave", required=True)
    p_cw.add_argument("--manifest", default="")
    p_cw.add_argument("--repo-root", default="")
    p_cw.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_cw.add_argument("--ops-dir", default="")
    p_cw.add_argument("--current-md", default="")
    p_cw.add_argument("--handoff-out", default="")
    p_cw.add_argument("--intent", default="")
    p_cw.add_argument("--next-move", action="append", default=[])
    p_cw.add_argument("--no-retire", action="store_true")
    p_cw.add_argument("--dry-run", action="store_true")
    p_cw.add_argument("--archive", dest="archive", action="store_true")
    p_cw.add_argument("--no-archive", dest="archive", action="store_false")
    p_cw.add_argument("--recursive", dest="recursive", action="store_true")
    p_cw.add_argument("--no-recursive", dest="recursive", action="store_false")
    org_bus._add_telemetry_cli_args(p_cw)
    p_cw.set_defaults(func=_cmd_close_wave, archive=True, recursive=True)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("audit-worktrees", "close-wave"),
    register=register_worktree_commands,
    help="Audit worktrees and close waves",
)
