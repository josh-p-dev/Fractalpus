"""Argparse subcommand registration for ``retire`` and ``prune-cards``."""

from __future__ import annotations

from typing import Any


def register_retire_commands(
    subparsers: Any,
    org_bus_mod: Any = None,
    *,
    cmd_retire_fn: Any = None,
    cmd_prune_cards_fn: Any = None,
) -> None:
    """Register ``retire`` and ``prune-cards`` subcommands on the bus CLI."""
    del org_bus_mod
    if cmd_retire_fn is None or cmd_prune_cards_fn is None:
        from fractalpus.bus.retire_cells.commands import _cmd_prune_cards, _cmd_retire

        if cmd_retire_fn is None:
            cmd_retire_fn = _cmd_retire
        if cmd_prune_cards_fn is None:
            cmd_prune_cards_fn = _cmd_prune_cards

    p_prune = subparsers.add_parser(
        "prune-cards",
        allow_abbrev=False,
        help="Backfill retired=true and active=false on archived or [SHIFT-ENDED] shift cards",
    )
    p_prune.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_prune.add_argument("--repo-root", default="", help="Workspace root hint for shift card lookup")
    p_prune.add_argument(
        "--dry-run",
        action="store_true",
        help="Report cards that would be updated without modifying them",
    )
    p_prune.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_prune.set_defaults(func=cmd_prune_cards_fn)

    p_retire = subparsers.add_parser("retire", allow_abbrev=False)
    p_retire.add_argument("--conversation-id", "--cid", dest="conversation_id", default="")
    p_retire.add_argument(
        "--cids",
        dest="cids",
        nargs="+",
        action="extend",
        default=None,
        help="Batch conversation IDs to retire (space- or comma-separated)",
    )
    p_retire.add_argument(
        "positional_cids",
        nargs="*",
        metavar="conversation_id",
        help="Optional positional conversation ID(s) to retire (space- or comma-separated)",
    )
    p_retire.add_argument(
        "--slot",
        default="",
        help="Resolve conversation_id from shift cards or manifest by slot name",
    )
    p_retire.add_argument(
        "--all-completed",
        action="store_true",
        help="Retire/archive all non-retired cards with valid DONE sentinel or [SHIFT-ENDED] title",
    )
    p_retire.add_argument("--archive", dest="archive", action="store_true")
    p_retire.add_argument("--no-archive", dest="archive", action="store_false")
    p_retire.add_argument("--recursive", dest="recursive", action="store_true")
    p_retire.add_argument("--no-recursive", "--no-cascade", dest="recursive", action="store_false")
    p_retire.add_argument(
        "--cascade-active",
        dest="cascade_active",
        action="store_true",
        default=False,
        help="Explicitly opt in to cascading retirement into live RUNNING children",
    )
    p_retire.add_argument(
        "--exclude-cid",
        dest="exclude_cid",
        action="append",
        default=[],
        help="Repeatable conversation ID to exclude from cascading retirement",
    )
    p_retire.add_argument(
        "--no-reap-orphans",
        dest="reap_orphans",
        action="store_false",
        default=True,
        help="Skip automatic lightweight orphan reaping after retire",
    )
    p_retire.add_argument(
        "--no-worktree-cleanup",
        dest="no_worktree_cleanup",
        action="store_true",
        default=False,
        help="Skip automatic worktree pool cleanup after retire",
    )
    p_retire.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_retire.add_argument("--repo-root", default="", help="Optional repository root hint for locating shift cards")
    p_retire.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_retire.add_argument(
        "--manifest",
        default="",
        help="Optional manifest JSON path for locating linked shift cards or batch-retiring lanes",
    )
    p_retire.add_argument("--dry-run", action="store_true", help="Report planned retirements without mutating/archiving")
    p_retire.add_argument("--budget-reservation-id", default="", help="Optional BudgetLedger reservation ID to settle on retire")
    p_retire.add_argument("--actual-usd", type=float, default=None, help="Optional actual USD spend to commit on retire")
    p_retire.add_argument("--rollback-budget", action="store_true", help="Roll back the budget reservation instead of committing")
    p_retire.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_retire.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_retire.add_argument(
        "--verbose",
        action="store_true",
        default=False,
        help="Emit full post_retire telemetry blob instead of compact summary",
    )
    p_retire.set_defaults(func=cmd_retire_fn, archive=True, recursive=None)
