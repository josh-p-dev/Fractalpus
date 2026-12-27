"""Cellular registration for the watch subcommand."""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
from typing import Any

from fractalpus.bus import register_bus_command, resolve_org_bus


def _emit_bus_decision_effect(
    *,
    action: str,
    consumer_id: str,
    activation_mechanism: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    ops_dir: pathlib.Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.bus.watch"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 0 if effective else 1,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=f"bus:{action}",
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _watch_parent_cid(args: argparse.Namespace) -> int:
    """Watch all active child conversations of --parent-cid without requiring a manifest."""
    ob = resolve_org_bus()
    parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    _repo_root = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = ob.pcp_engine.resolve_shifts_dir(
        ws_root=pathlib.Path(_repo_root) if _repo_root else None,
        explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
    )
    poll_interval = float(getattr(args, "poll_interval", 15.0) or 15.0)
    max_wait = float(getattr(args, "max_wait", 300.0) or 300.0)
    only_done = bool(getattr(args, "only_done", False))
    stall_seconds = float(
        getattr(args, "stall_seconds", 120.0)
        if getattr(args, "stall_seconds", None) is not None
        else 120.0
    )
    swarm_idle_grace = float(
        getattr(args, "swarm_idle_grace", 60.0)
        if getattr(args, "swarm_idle_grace", None) is not None
        else 60.0
    )
    idle_grace = max(0.0, stall_seconds, swarm_idle_grace)
    deadline = ob.time.monotonic() + max(0.0, max_wait)

    def _load_children() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if shifts_dir is None or not shifts_dir.is_dir():
            return out
        seen_cids: set[str] = set()
        candidates = list(sorted(shifts_dir.glob("*.json"))) + list(
            sorted(shifts_dir.glob("*/pcp_card.json"))
        )
        for p in candidates:
            data = ob._read_json_dict_quiet(p)
            if not data:
                continue
            cid_val = str(data.get("conversation_id") or "").strip()
            if not cid_val or cid_val in seen_cids:
                continue
            if data.get("retired") is True or data.get("active") is False:
                continue
            if str(data.get("parent_conversation_id") or "").strip() == parent_cid:
                seen_cids.add(cid_val)
                out.append(data)
        return out

    children = _load_children()
    if not children:
        print(json.dumps({"event": "NO_ACTIVE_CHILDREN", "parent_cid": parent_cid}), flush=True)
        return 0

    idle_since: dict[str, float] = {}
    while True:
        children = _load_children()
        all_done = True
        for card in children:
            cid = str(card.get("conversation_id") or "").strip()
            slot = str(card.get("slot") or cid).strip()
            done_str = str(card.get("done_sentinel") or "").strip()
            done_path = pathlib.Path(done_str) if done_str else None
            if done_path is not None:
                is_done, _ = ob._check_matching_done_sentinel(
                    done_path,
                    expected_cid=cid,
                    expected_slot=slot,
                )
                if is_done:
                    idle_since.pop(cid, None)
                    continue
            all_done = False
            if ob._has_active_background_task is not None:
                try:
                    bg_active, _bg_info = ob._has_active_background_task(cid)
                    if bg_active:
                        idle_since.pop(cid, None)
                        continue
                except Exception:
                    pass
            try:
                state = str(ob.get_conv_state(cid) or "")
            except Exception:
                state = ""
            if "IDLE" in state.upper():
                failure = ob._detect_delivery_failure(cid, done_path)
                if failure == "recipient_not_found":
                    print(
                        json.dumps(
                            {
                                "event": "STALL_DELIVERY_FAILURE",
                                "parent_cid": parent_cid,
                                "child_cid": cid,
                                "slot": slot,
                                "state": state,
                                "reason": "recipient_not_found",
                            }
                        ),
                        flush=True,
                    )
                    return 1
                elif failure == "missing_done_json":
                    if only_done:
                        continue
                    elif ob._has_recent_child_activity(cid, idle_grace):
                        idle_since.pop(cid, None)
                        continue
                    else:
                        now_mono = ob.time.monotonic()
                        idle_since.setdefault(cid, now_mono)
                        if (now_mono - idle_since[cid]) >= idle_grace:
                            print(
                                json.dumps(
                                    {
                                        "event": "STALL_DELIVERY_FAILURE",
                                        "parent_cid": parent_cid,
                                        "child_cid": cid,
                                        "slot": slot,
                                        "state": state,
                                        "reason": "missing_done_json",
                                    }
                                ),
                                flush=True,
                            )
                            return 1
            else:
                idle_since.pop(cid, None)
        if all_done:
            print(json.dumps({"event": "ALL_DONE", "parent_cid": parent_cid, "count": len(children)}), flush=True)
            return 0
        if ob.time.monotonic() >= deadline:
            print(json.dumps({"event": "TIMEOUT", "parent_cid": parent_cid, "count": len(children)}), flush=True)
            return 0
        ob.time.sleep(min(poll_interval, max(0.05, deadline - ob.time.monotonic())))


def cmd_watch(args: argparse.Namespace) -> int:
    ob = resolve_org_bus()
    repo_root_arg = str(getattr(args, "repo_root", "") or "").strip()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip()
    ops_hint = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else None)
    )
    if bool(getattr(args, "restore", False)):
        restore_fn = getattr(ob.org_bus_supervisor, "restore_persisted_watches", None)
        if restore_fn is None:
            print(
                json.dumps({"error": "org_bus_supervisor.restore_persisted_watches is not available"}),
                file=sys.stderr,
                flush=True,
            )
            _emit_bus_decision_effect(
                action="cmd_watch",
                effective=False,
                consumer_id="org_bus.watch_cli_consumer",
                activation_mechanism="fractalpus.bus.watch:cmd_watch",
                before="watch_restore_requested",
                after="restore_unavailable",
                receipt_id="watch:restore:unavailable",
                ops_dir=ops_hint,
                detail={"mode": "restore", "rc": 2},
            )
            return 2
        result = restore_fn(
            ops_dir=ops_dir_arg or None,
            repo_root=repo_root_arg or None,
        )
        print(
            json.dumps(result, indent=2) if isinstance(result, dict) else json.dumps({"restored": result}, indent=2),
            flush=True,
        )
        _emit_bus_decision_effect(
            action="cmd_watch",
            effective=True,
            consumer_id="org_bus.watch_cli_consumer",
            activation_mechanism="fractalpus.bus.watch:cmd_watch",
            before="watch_restore_requested",
            after="watches_restored",
            receipt_id="watch:restore:ok",
            ops_dir=ops_hint,
            detail={"mode": "restore", "rc": 0},
        )
        return 0
    if ops_dir_arg or repo_root_arg:
        watch_ops_dir = (
            pathlib.Path(ops_dir_arg)
            if ops_dir_arg
            else (pathlib.Path(repo_root_arg) / ".ops")
        )
        bridge = ob._make_stigmergic_bridge(
            watch_ops_dir,
            use_jev=not bool(getattr(args, "no_jev", False)),
        )
        if bridge is not None:
            try:
                manifest_arg = str(getattr(args, "manifest", "") or "").strip()
                manifest_key = pathlib.Path(manifest_arg).name if manifest_arg else ""
                watch_keys = [
                    k
                    for k in (
                        manifest_key,
                        str(getattr(args, "parent_cid", "") or "").strip(),
                    )
                    if k
                ]
                bridge.on_watch_tick(watch_keys)
            except BaseException as exc:
                if ob._is_budget_or_leakage_error(exc):
                    raise
                print(f"[stigmergic-bridge] warn: on_watch_tick failed ({exc})", file=sys.stderr, flush=True)
    if str(getattr(args, "parent_cid", "") or "").strip() and not str(getattr(args, "manifest", "") or "").strip():
        rc = _watch_parent_cid(args)
        _emit_bus_decision_effect(
            action="cmd_watch",
            effective=(rc == 0),
            consumer_id="org_bus.watch_cli_consumer",
            activation_mechanism="fractalpus.bus.watch:cmd_watch",
            before="watch_parent_requested",
            after=f"watch_parent_rc:{rc}",
            receipt_id=f"watch:parent:{getattr(args, 'parent_cid', '') or 'unknown'}:{rc}",
            ops_dir=ops_hint,
            detail={"mode": "parent_cid", "rc": rc},
        )
        return rc

    # Resolve paths.shifts_dir from .ops/fractalpus.json when --shifts-dir isn't explicitly passed
    # (or when explicit --slots has 0 matching cards in the current shifts_dir).
    explicit_sdir = str(getattr(args, "shifts_dir", "") or "").strip()
    slots_arg = str(getattr(args, "slots", "") or "").strip()
    requested_slots = {s.strip() for s in slots_arg.split(",") if s.strip()} if slots_arg else set()

    def _resolve_cfg_shifts_dir() -> pathlib.Path | None:
        base_root = pathlib.Path(repo_root_arg).resolve() if repo_root_arg else pathlib.Path.cwd().resolve()
        cfg_path = (
            (pathlib.Path(ops_dir_arg).resolve() / "fractalpus.json")
            if ops_dir_arg
            else (base_root / ".ops" / "fractalpus.json")
        )
        if not cfg_path.is_file():
            return None
        try:
            cfg_data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except Exception:
            return None
        raw_cfg_sdir = str((cfg_data.get("paths") or {}).get("shifts_dir") or "").strip()
        if not raw_cfg_sdir:
            return None
        p = pathlib.Path(raw_cfg_sdir)
        if not p.is_absolute():
            p = (cfg_path.parent.parent / p).resolve()
        return p.resolve()

    def _count_matching_slots(sdir: pathlib.Path | None, slots: set[str]) -> int:
        if sdir is None or not sdir.is_dir() or not slots:
            return 0
        count = 0
        for cp in list(sdir.glob("*.json")) + list(sdir.glob("*/pcp_card.json")):
            try:
                card = json.loads(cp.read_text(encoding="utf-8-sig"))
            except Exception:
                continue
            if isinstance(card, dict) and str(card.get("slot") or "").strip() in slots:
                count += 1
        return count

    cfg_sdir = _resolve_cfg_shifts_dir()
    if not explicit_sdir and cfg_sdir is not None:
        args.shifts_dir = str(cfg_sdir)
        explicit_sdir = str(cfg_sdir)
    elif explicit_sdir and requested_slots:
        cur_sdir = pathlib.Path(explicit_sdir).resolve()
        if _count_matching_slots(cur_sdir, requested_slots) == 0 and cfg_sdir is not None:
            if _count_matching_slots(cfg_sdir, requested_slots) > 0:
                args.shifts_dir = str(cfg_sdir)
                explicit_sdir = str(cfg_sdir)

    if requested_slots:
        check_sdir = pathlib.Path(explicit_sdir).resolve() if explicit_sdir else cfg_sdir
        if _count_matching_slots(check_sdir, requested_slots) == 0:
            print(
                json.dumps(
                    {
                        "event": "ERROR",
                        "reason": "no_matching_slots_in_shifts_dir",
                        "slots": sorted(requested_slots),
                        "shifts_dir": str(check_sdir) if check_sdir is not None else "",
                    }
                ),
                flush=True,
            )
            _emit_bus_decision_effect(
                action="cmd_watch",
                effective=False,
                consumer_id="org_bus.watch_cli_consumer",
                activation_mechanism="fractalpus.bus.watch:cmd_watch",
                before="watch_slots_requested",
                after="no_matching_slots",
                receipt_id="watch:slots:none",
                ops_dir=ops_hint,
                detail={"mode": "manifest", "rc": 1, "reason": "no_matching_slots_in_shifts_dir"},
            )
            return 1

    rc = ob.org_bus_supervisor.cmd_watch(
        args,
        get_conv_state_fn=ob.get_conv_state,
        has_recent_activity_fn=ob._has_recent_brain_or_swarm_activity,
        active_children_fn=ob._active_child_conversations,
        check_done_fn=ob._check_matching_done_sentinel,
        scan_inbox_fn=ob.scan_durable_inbox,
        sleep_fn=ob.time.sleep,
        monotonic_fn=ob.time.monotonic,
        normalize_glob_fn=ob.normalize_owned_glob,
        globs_overlap_fn=ob.globs_may_overlap,
        resolve_shifts_dir_fn=ob.pcp_engine.resolve_shifts_dir,
    )
    _emit_bus_decision_effect(
        action="cmd_watch",
        effective=(rc == 0),
        consumer_id="org_bus.watch_cli_consumer",
        activation_mechanism="fractalpus.bus.watch:cmd_watch",
        before="watch_manifest_requested",
        after=f"watch_completed_rc:{rc}",
        receipt_id=f"watch:manifest:{pathlib.Path(str(getattr(args, 'manifest', '') or 'default')).name}:{rc}",
        ops_dir=ops_hint,
        detail={"mode": "manifest", "rc": rc},
    )
    return rc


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
    p_watch.set_defaults(func=cmd_watch)
