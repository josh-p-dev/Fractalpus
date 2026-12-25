"""Bus command cell: rebind, rotate, rotate-shift."""
from __future__ import annotations

from fractalpus.bus import BusCommandSpec, resolve_org_bus


def _cmd_rebind(args):
    return resolve_org_bus().cmd_rebind(args)


def _cmd_rotate(args):
    return resolve_org_bus().cmd_rotate(args)


def _cmd_rotate_shift(args):
    return resolve_org_bus().cmd_rotate_shift(args)


def register_rebind_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)

    p_rotate = subparsers.add_parser(
        "rotate",
        allow_abbrev=False,
        help="Atomically rotate from an old coordinator CID with handoff artifacts and bottom-up retirement",
    )
    p_rotate.add_argument("--from-cid", required=True)
    p_rotate.add_argument("--handoff-dir", required=True)
    p_rotate.add_argument("--trigger", required=True, choices=["yellow", "red", "phase_boundary"])
    p_rotate.add_argument("--new-cid", "--new-conversation-id", dest="new_cid", default="")
    p_rotate.add_argument("--exclude-cid", action="append", default=[])
    p_rotate.add_argument("--shifts-dir", default="")
    p_rotate.add_argument("--repo-root", default="")
    p_rotate.add_argument("--manifest", default="")
    p_rotate.add_argument("--registry-json", default="")
    p_rotate.add_argument("--project-id", default="")
    p_rotate.add_argument("--level", default="L0")
    p_rotate.add_argument("--role", default="")
    p_rotate.add_argument("--model", default="")
    p_rotate.add_argument("--prefix", default="[SHIFT-ENDED]")
    p_rotate.add_argument("--archive", dest="archive", action="store_true")
    p_rotate.add_argument("--no-archive", dest="archive", action="store_false")
    p_rotate.add_argument("--recursive", dest="recursive", action="store_true")
    p_rotate.add_argument("--no-recursive", dest="recursive", action="store_false")
    p_rotate.add_argument("--dry-run", action="store_true")
    p_rotate.set_defaults(func=_cmd_rotate, archive=True, recursive=True)

    p_rebind = subparsers.add_parser(
        "rebind",
        allow_abbrev=False,
        help="Atomically rebind active child conversations and shift cards to a new parent CID",
    )
    p_rebind.add_argument("--manifest", "--registry-json", dest="manifest", action=org_bus._ManifestCompatAction, default="")
    p_rebind.add_argument("--all-active", action="store_true", help="Include all active shift cards (including standalone launch-sniper chats)")
    p_rebind.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="")
    p_rebind.add_argument("--from-parent", default="", help="Old parent CID whose live active children should be discovered and rebound")
    p_rebind.add_argument("--to-parent", default="", help="New parent CID (takes precedence over --parent-cid)")
    p_rebind.add_argument("--out-manifest", default="", help="Write a clean ready-to-watch manifest JSON containing surviving live children")
    p_rebind.add_argument("--dry-run", action="store_true")
    p_rebind.add_argument("--no-notify", action="store_true")
    p_rebind.add_argument("--only-live", action="store_true", help="Query ConversationService and exclude non-live conversations")
    p_rebind.add_argument("--include-done-active", action="store_true", help="Do not skip cards solely for done_sentinel if ConversationService shows the conversation is still active")
    p_rebind.add_argument("--exclude", action="append", default=[], help="Conversation ID to exclude from rebind (repeatable)")
    p_rebind.add_argument("--shifts-dir", default="")
    p_rebind.add_argument("--repo-root", default="")
    p_rebind.add_argument("--slot", default="")
    p_rebind.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_rebind.set_defaults(func=_cmd_rebind)

    p_rs = subparsers.add_parser("rotate-shift", allow_abbrev=False)
    p_rs.add_argument("--shift-id", required=True)
    p_rs.add_argument("--role-level", choices=["L0", "L1", "L2", "L3"], default="L0")
    p_rs.add_argument("--conversation-id", default="")
    p_rs.add_argument("--new-conversation-id", default="")
    p_rs.add_argument("--parent-cid", default="")
    p_rs.add_argument("--trigger-level", choices=sorted(org_bus.VALID_TRIGGER_LEVELS), default="yellow")
    p_rs.add_argument("--trigger-reason", action="append", default=[])
    p_rs.add_argument("--intent", default="")
    p_rs.add_argument("--next-move", action="append", default=[])
    p_rs.add_argument("--manifest", default="")
    p_rs.add_argument("--repo-root", default="")
    p_rs.add_argument("--shifts-dir", default="", help="Optional override shifts index directory")
    p_rs.add_argument("--ops-dir", default="")
    p_rs.add_argument("--current-md", default="")
    p_rs.add_argument("--handoff-out", default="")
    p_rs.add_argument("--no-retire", action="store_true")
    p_rs.add_argument("--auto-archive", action="store_true", help="Non-recursively retire & archive the previous shift conversation_id after rotation succeeds")
    p_rs.add_argument("--dry-run", action="store_true")
    p_rs.add_argument("--archive", dest="archive", action="store_true")
    p_rs.add_argument("--no-archive", dest="archive", action="store_false")
    p_rs.add_argument("--recursive", dest="recursive", action="store_true")
    p_rs.add_argument("--no-recursive", dest="recursive", action="store_false")
    p_rs.add_argument("--blind-excerpt-queue", default="", help="Optional JSON queue path for emitting a redacted blind excerpt packet on rotation")
    p_rs.add_argument("--rollup-dir", default="", help="Optional override directory for O(1) memory rollup storage")
    org_bus._add_telemetry_cli_args(p_rs)
    p_rs.set_defaults(func=_cmd_rotate_shift, archive=None, recursive=None)


BUS_COMMAND_SPEC = BusCommandSpec(
    names=("rebind", "rotate", "rotate-shift"),
    register=register_rebind_commands,
    help="Rebind children and rotate shifts/coordinators",
)
