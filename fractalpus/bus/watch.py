"""Deprecated event-only facade for `watch` (prefer push-first `send_message`)."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus

_DEPRECATION_MSG = (
    "[deprecated] `fractalpus bus watch` polling is deprecated in Gen-3; "
    "use push-first built-in `send_message` reactive wakeup."
)


def _emit_bus_decision_effect(
    *, action: str, consumer_id: str, activation_mechanism: str, before: Any, after: Any,
    receipt_id: str, effective: bool = True, ops_dir: pathlib.Path | str | None = None, detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.watch"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    try:
        return record_organ_activation(
            organ_id, phase=f"bus:{action}", invoked=True, effective=bool(effective), provenance="live_execution",
            decision_contract={"schema_version": "DecisionContractV1", "producer_id": organ_id, "identified_consumer": consumer_id, "activation_mechanism": activation_mechanism, "default_on": True},
            decision_effect={"schema_version": "DecisionEffectV1", "producer_id": organ_id, "claimed_state": "EFFECTIVE" if effective else "INVOKED", "provenance": "live_execution", "crash_count": 0 if effective else 1, "behavioral_delta": {"changed": bool(effective), "before": str(before), "after": str(after), "receipt_id": str(receipt_id)}},
            detail={"action": action, **(detail or {})}, ops_dir=eff_ops,
        )
    except Exception:
        return None


def _iter_shift_cards(sdir: pathlib.Path | None) -> list[dict[str, Any]]:
    if sdir is None or not sdir.is_dir():
        return []
    paths = [*(sorted((sdir / "active").glob("*.json")) if (sdir / "active").is_dir() else ()), *sorted(sdir.glob("*.json")), *sorted(sdir.glob("*/pcp_card.json"))]
    out: list[dict[str, Any]] = []
    for p in paths:
        try:
            if isinstance(data := json.loads(p.read_text(encoding="utf-8-sig")), dict):
                out.append(data)
        except Exception:
            continue
    return out


def _watch_parent_cid(args: argparse.Namespace) -> int:
    """Single-pass non-blocking event check for active children of --parent-cid (no polling loop)."""
    ob = resolve_org_bus()
    parent_cid, repo_root = str(getattr(args, "parent_cid", "") or "").strip(), str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = ob.pcp_engine.resolve_shifts_dir(ws_root=pathlib.Path(repo_root) if repo_root else None, explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None)
    seen: set[str] = set()
    children = [c for c in _iter_shift_cards(shifts_dir) if (cid := str(c.get("conversation_id") or "").strip()) and cid not in seen and c.get("retired") is not True and c.get("active") is not False and str(c.get("parent_conversation_id") or "").strip() == parent_cid and not seen.add(cid)]
    if not children:
        print(json.dumps({"event": "NO_ACTIVE_CHILDREN", "parent_cid": parent_cid, "deprecated": True, "replacement": "send_message"}), flush=True)
        return 0
    pending: list[str] = []
    for card in children:
        cid, slot = str(card.get("conversation_id") or "").strip(), str(card.get("slot") or "").strip()
        done_str = str(card.get("done_sentinel") or "").strip()
        done_path = pathlib.Path(done_str) if done_str else None
        if done_path is not None and ob._check_matching_done_sentinel(done_path, expected_cid=cid, expected_slot=slot or cid)[0]:
            continue
        pending.append(cid)
        try:
            state = str(ob.get_conv_state(cid) or "")
        except Exception:
            state = ""
        if "IDLE" in state.upper() and ob._detect_delivery_failure(cid, done_path) == "recipient_not_found":
            print(json.dumps({"event": "STALL_DELIVERY_FAILURE", "parent_cid": parent_cid, "child_cid": cid, "slot": slot or cid, "state": state, "reason": "recipient_not_found"}), flush=True)
            return 1
    evt = {"event": "PENDING", "pending": pending} if pending else {"event": "ALL_DONE"}
    print(json.dumps({**evt, "parent_cid": parent_cid, "count": len(children), "deprecated": True, "replacement": "send_message"}), flush=True)
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    print(_DEPRECATION_MSG, file=sys.stderr, flush=True)
    ob = resolve_org_bus()
    repo_root_arg, ops_dir_arg = str(getattr(args, "repo_root", "") or "").strip(), str(getattr(args, "ops_dir", "") or "").strip()
    ops_hint = pathlib.Path(ops_dir_arg) if ops_dir_arg else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else None)

    def _emit(eff: bool, before: str, after: str, rid: str, detail: dict[str, Any]) -> None:
        _emit_bus_decision_effect(action="cmd_watch", effective=eff, consumer_id="org_bus.watch_cli_consumer", activation_mechanism="fractalpus.bus.watch:cmd_watch", before=before, after=after, receipt_id=rid, ops_dir=ops_hint, detail=detail)

    if bool(getattr(args, "restore", False)):
        restore_fn = getattr(ob.org_bus_supervisor, "restore_persisted_watches", None)
        if restore_fn is None:
            print(json.dumps({"error": "org_bus_supervisor.restore_persisted_watches is not available"}), file=sys.stderr, flush=True)
            _emit(False, "watch_restore_requested", "restore_unavailable", "watch:restore:unavailable", {"mode": "restore", "rc": 2})
            return 2
        result = restore_fn(ops_dir=ops_dir_arg or None, repo_root=repo_root_arg or None)
        print(json.dumps(result if isinstance(result, dict) else {"restored": result}, indent=2), flush=True)
        _emit(True, "watch_restore_requested", "watches_restored", "watch:restore:ok", {"mode": "restore", "rc": 0})
        return 0

    parent_cid, manifest_arg = str(getattr(args, "parent_cid", "") or "").strip(), str(getattr(args, "manifest", "") or "").strip()
    if parent_cid and not manifest_arg:
        rc = _watch_parent_cid(args)
        _emit(rc == 0, "watch_parent_requested", f"watch_parent_rc:{rc}", f"watch:parent:{parent_cid}:{rc}", {"mode": "parent_cid", "rc": rc})
        return rc

    slots_arg = str(getattr(args, "slots", "") or "").strip()
    requested_slots = {s.strip() for s in slots_arg.split(",") if s.strip()} if slots_arg else set()
    if requested_slots:
        explicit_sdir = str(getattr(args, "shifts_dir", "") or "").strip()
        sdir = pathlib.Path(explicit_sdir).resolve() if explicit_sdir else (ops_hint / "shifts" if ops_hint else None)
        if not any(str(c.get("slot") or "").strip() in requested_slots for c in _iter_shift_cards(sdir)):
            print(json.dumps({"event": "ERROR", "reason": "no_matching_slots_in_shifts_dir", "slots": sorted(requested_slots), "shifts_dir": str(sdir or "")}), flush=True)
            _emit(False, "watch_slots_requested", "no_matching_slots", "watch:slots:none", {"mode": "manifest", "rc": 1, "reason": "no_matching_slots_in_shifts_dir"})
            return 1

    rc = ob.org_bus_supervisor.cmd_watch(
        args, get_conv_state_fn=ob.get_conv_state, has_recent_activity_fn=ob._has_recent_brain_or_swarm_activity,
        active_children_fn=ob._active_child_conversations, check_done_fn=ob._check_matching_done_sentinel,
        scan_inbox_fn=ob.scan_durable_inbox, sleep_fn=ob.time.sleep, monotonic_fn=ob.time.monotonic,
        normalize_glob_fn=ob.normalize_owned_glob, globs_overlap_fn=ob.globs_may_overlap, resolve_shifts_dir_fn=ob.pcp_engine.resolve_shifts_dir,
    )
    _emit(rc == 0, "watch_manifest_requested", f"watch_completed_rc:{rc}", f"watch:manifest:{pathlib.Path(manifest_arg or 'default').name}:{rc}", {"mode": "manifest", "rc": rc})
    return rc


@register_bus_command(("watch",), help="Deprecated event facade for child status (prefer push-first send_message)")
def register_watch_commands(subparsers, org_bus_mod=None):
    org_bus = resolve_org_bus(org_bus_mod)
    p = subparsers.add_parser("watch", allow_abbrev=False)
    org_bus.org_bus_supervisor.add_watch_cli_args(p)
    p.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Check active children of a parent CID (non-blocking)")
    p.add_argument("--timeout", "--timeout-sec", "--timeout-s", dest="max_wait", type=float, default=argparse.SUPPRESS, help="Alias for --max-wait")
    p.add_argument("--restore", action="store_true", help="Restore persisted watches from supervisor state")
    p.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p.set_defaults(func=cmd_watch)
