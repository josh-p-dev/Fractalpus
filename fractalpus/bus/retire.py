"""Cellular registration for retire and prune-cards subcommands."""
from __future__ import annotations

from fractalpus.bus import register_bus_command, resolve_org_bus


def _cmd_retire(args):
    return resolve_org_bus().cmd_retire(args)


def _cmd_prune_cards(args):
    return resolve_org_bus().cmd_prune_cards(args)


@register_bus_command(
    ("retire", "prune-cards"),
    help="Retire completed conversations and prune shift cards",
)
def register_retire_commands(subparsers, org_bus_mod=None):
    p_prune = subparsers.add_parser("prune-cards", allow_abbrev=False, help="Backfill retired=true and active=false on archived or [SHIFT-ENDED] shift cards")
    p_prune.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_prune.add_argument("--repo-root", default="", help="Workspace root hint for shift card lookup")
    p_prune.add_argument("--dry-run", action="store_true", help="Report cards that would be updated without modifying them")
    p_prune.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_prune.set_defaults(func=_cmd_prune_cards)

    p_retire = subparsers.add_parser("retire", allow_abbrev=False)
    p_retire.add_argument("--conversation-id", "--cid", dest="conversation_id", default="")
    p_retire.add_argument("--slot", default="", help="Resolve conversation_id from shift cards or manifest by slot name")
    p_retire.add_argument("--all-completed", action="store_true", help="Retire/archive all non-retired cards with valid DONE sentinel or [SHIFT-ENDED] title")
    p_retire.add_argument("--archive", dest="archive", action="store_true")
    p_retire.add_argument("--no-archive", dest="archive", action="store_false")
    p_retire.add_argument("--recursive", dest="recursive", action="store_true")
    p_retire.add_argument("--no-recursive", dest="recursive", action="store_false")
    p_retire.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_retire.add_argument("--repo-root", default="", help="Optional repository root hint for locating shift cards")
    p_retire.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_retire.add_argument("--manifest", default="", help="Optional manifest JSON path for locating linked shift cards or batch-retiring lanes")
    p_retire.add_argument("--dry-run", action="store_true", help="Report planned retirements without mutating/archiving")
    p_retire.add_argument("--budget-reservation-id", default="", help="Optional BudgetLedger reservation ID to settle on retire")
    p_retire.add_argument("--actual-usd", type=float, default=None, help="Optional actual USD spend to commit on retire")
    p_retire.add_argument("--rollback-budget", action="store_true", help="Roll back the budget reservation instead of committing")
    p_retire.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_retire.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_retire.set_defaults(func=_cmd_retire, archive=True, recursive=None)
