"""Bus command cell: rebind, rotate, rotate-shift."""
from __future__ import annotations

import argparse
import inspect
import json
import pathlib
import sys
from typing import Any

from fractalpus.bus import BusCommandSpec, resolve_org_bus


def rebind_children(
    *,
    manifest_path: str | pathlib.Path = "",
    new_parent_cid: str = "",
    from_parent_cid: str = "",
    out_manifest_path: str | pathlib.Path = "",
    dry_run: bool = False,
    no_notify: bool = False,
    only_live: bool = False,
    include_done_active: bool = False,
    exclude_cids: list[str] | set[str] | None = None,
    shifts_dir: str = "",
    repo_root: str = "",
    slot: str = "",
) -> tuple[dict[str, Any], int]:
    ob = resolve_org_bus()
    receipts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for target_cid in (new_parent_cid, from_parent_cid):
        if str(target_cid or "").strip():
            w = ob._warn_non_uuid_cid(target_cid, context="rebind")
            if w:
                warnings.append(w)

    def _check_done_with_active(
        dp: pathlib.Path, *, expected_cid: str, expected_slot: str
    ) -> tuple[bool, str]:
        done_ok, reason = ob._check_matching_done_sentinel(
            dp, expected_cid=expected_cid, expected_slot=expected_slot
        )
        if done_ok and include_done_active:
            state = str(ob.get_conv_state(expected_cid) or "").strip().upper()
            if state == "RUNNING" or (
                state not in {"", "ARCHIVED", "UNKNOWN", "NOT_FOUND"}
                and not state.startswith("ERR(")
            ):
                return False, f"ACTIVE_{state}"
        return done_ok, reason

    def _wrapped_send_msg(cid: str, text: str) -> dict[str, Any]:
        try:
            receipt = ob.send_conversation_message(cid, text)
        except Exception as exc:
            receipts[str(cid or "").strip()] = {
                "transport": "rpc:SendMessage",
                "http_status": ob._parse_http_status(str(exc)),
                "fallback_used": False,
                "queued": False,
                "error": str(exc),
            }
            raise
        if isinstance(receipt, dict):
            receipts[str(cid or "").strip()] = receipt
            if receipt.get("sent") is False:
                raise RuntimeError(str(receipt.get("error") or "send failed"))
        return receipt

    result, rc = ob.org_bus_supervisor.rebind_children(
        manifest_path=manifest_path,
        new_parent_cid=new_parent_cid,
        from_parent_cid=from_parent_cid,
        out_manifest_path=out_manifest_path,
        dry_run=dry_run,
        no_notify=no_notify,
        only_live=only_live,
        exclude_cids=exclude_cids,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        slot=slot,
        resolve_shifts_dir_fn=ob._resolve_shifts_dir_for_manifest,
        is_retired_card_fn=ob._is_retired_card,
        check_done_fn=_check_done_with_active if include_done_active else ob._check_matching_done_sentinel,
        get_conv_state_fn=ob.get_conv_state,
        send_msg_fn=_wrapped_send_msg,
        normalize_bus_level_fn=ob.normalize_bus_level,
        resolve_project_id_fn=ob.resolve_project_id,
        atomic_write_json_fn=ob._atomic_write_json,
    )
    enriched = ob._enrich_rebind_receipts(result, receipts)
    if warnings and isinstance(enriched, dict):
        existing_warnings = list(enriched.get("warnings") or [])
        enriched["warnings"] = existing_warnings + warnings
    return enriched, rc


def cmd_rebind(args: argparse.Namespace) -> int:
    to_parent = (
        str(getattr(args, "to_parent", "") or "").strip()
        or str(getattr(args, "parent_cid", "") or "").strip()
    )
    result, rc = rebind_children(
        manifest_path=str(getattr(args, "manifest", "") or ""),
        new_parent_cid=to_parent,
        from_parent_cid=str(getattr(args, "from_parent", "") or ""),
        out_manifest_path=str(getattr(args, "out_manifest", "") or ""),
        dry_run=bool(args.dry_run),
        no_notify=bool(args.no_notify),
        only_live=bool(getattr(args, "only_live", False)),
        include_done_active=bool(getattr(args, "include_done_active", False)),
        exclude_cids=list(getattr(args, "exclude", None) or []),
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
        slot=str(getattr(args, "slot", "") or ""),
    )
    stream = sys.stderr if rc == 2 else sys.stdout
    print(json.dumps(result, indent=2), file=stream, flush=True)
    return rc


def cmd_inbox(args: argparse.Namespace) -> int:
    """Read or acknowledge queued durable inbox messages for a conversation."""
    ob = resolve_org_bus()
    cid = str(getattr(args, "conversation_id", "") or "").strip()
    if not cid:
        print(
            json.dumps({"error": "Provide a non-empty --conversation-id."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    ack = bool(getattr(args, "ack", False))
    full = bool(getattr(args, "full", False))
    inbox_dir = str(getattr(args, "inbox_dir", "") or "").strip() or None
    warn_msg = ob._warn_non_uuid_cid(cid, context="cmd_inbox")
    messages = ob.read_durable_inbox(
        cid,
        inbox_dir=inbox_dir,
        mark_seen=(full or ack),
        full=full,
        ack=ack,
        mark_notified=(not full and not ack),
    )
    telemetry = ob._durable_inbox_telemetry(ob._resolve_bus_inbox_dir(inbox_dir), cid)
    payload: dict[str, Any] = {
        "conversation_id": cid,
        "count": len(messages),
        "full": full,
        "acked": ack,
        "telemetry": telemetry,
        "messages": messages,
    }
    if warn_msg:
        payload["warnings"] = [warn_msg]
    print(
        json.dumps(payload),
        flush=True,
    )
    return 0


def cmd_send(args: argparse.Namespace) -> int:
    """Direct CLI companion to send a message to an active conversation."""
    ob = resolve_org_bus()
    pos_cid = str(getattr(args, "cid_pos", "") or "").strip()
    opt_cid = str(getattr(args, "conversation_id", "") or "").strip()
    if pos_cid and opt_cid and pos_cid != opt_cid:
        print(
            json.dumps({"error": f"Conflicting conversation IDs: {pos_cid!r} vs {opt_cid!r}"}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    cid = opt_cid or pos_cid
    if not cid:
        print(
            json.dumps({"error": "Provide a conversation ID via positional <cid> or --conversation-id."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    msg = str(getattr(args, "msg", "") or "")
    alt_msg = str(getattr(args, "message", "") or "")
    if msg and alt_msg and msg != alt_msg:
        print(
            json.dumps({"error": "Conflicting message arguments: pass either --msg or --message."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    text = msg or alt_msg
    if not ob._is_nonempty_str(text):
        print(
            json.dumps({"error": "Provide a non-empty message via --msg or --message."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if bool(getattr(args, "dry_run", False)):
        warn_msg = ob._warn_non_uuid_cid(cid, context="cmd_send")
        dry_payload: dict[str, Any] = {
            "conversation_id": cid,
            "message": text,
            "dry_run": True,
            "sent": False,
            "transport": "dry_run",
            "http_status": None,
            "fallback_used": False,
            "error": None,
        }
        if warn_msg:
            dry_payload["warnings"] = [warn_msg]
        print(
            json.dumps(dry_payload),
            flush=True,
        )
        return 0
    explicit_file_inbox = getattr(args, "file_inbox", None)
    allow_file_inbox = True if explicit_file_inbox is None else bool(explicit_file_inbox)
    try:
        sig = inspect.signature(ob.send_conversation_message)
        accepts_allow_file_inbox = (
            "allow_file_inbox" in sig.parameters
            or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
        )
        if accepts_allow_file_inbox:
            receipt = ob.send_conversation_message(
                cid,
                text,
                allow_file_inbox=allow_file_inbox,
            )
        else:
            receipt = ob.send_conversation_message(cid, text)
    except Exception as exc:
        err_text = str(exc)
        http_status = ob._parse_http_status(err_text)
        if http_status is None:
            exc_code = getattr(exc, "code", None)
            if isinstance(exc_code, int):
                http_status = exc_code
        print(
            json.dumps(
                {
                    "conversation_id": cid,
                    "sent": False,
                    "transport": "rpc:SendMessage",
                    "http_status": http_status,
                    "fallback_used": False,
                    "queued": False,
                    "error": err_text,
                }
            ),
            file=sys.stderr,
            flush=True,
        )
        return 1
    if isinstance(receipt, dict) and receipt.get("sent") is True:
        print(json.dumps(receipt), flush=True)
        return 0
    if isinstance(receipt, dict) and receipt.get("sent") is False:
        if explicit_file_inbox is True and receipt.get("fallback_used") and receipt.get("queued"):
            print(json.dumps(receipt), flush=True)
            return 0
        print(json.dumps(receipt), file=sys.stderr, flush=True)
        return 1
    print(json.dumps({"conversation_id": cid, "sent": True, "response": receipt}), flush=True)
    return 0


def _cmd_rebind(args):
    return cmd_rebind(args)


def _cmd_rotate(args):
    from fractalpus.bus.retire import cmd_rotate

    return cmd_rotate(args)


def _cmd_rotate_shift(args):
    from fractalpus.bus.retire import cmd_rotate_shift

    return cmd_rotate_shift(args)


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
