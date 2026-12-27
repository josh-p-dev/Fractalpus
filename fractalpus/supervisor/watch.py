"""Supervisor cell: watch."""
from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any
from typing import Callable
import argparse
import hashlib
import json
import os
import pathlib
import sys
import threading
import time
import uuid
import weakref

from fractalpus.bus_parallel import parallel_map_rpc
from fractalpus.supervisor.common import (
    CalibrationRecord,
    CalibrationStore,
    DEFAULT_LOOP_THRESHOLD,
    DEFAULT_RING_BUFFER_SIZE,
    DEFAULT_STALL_SECONDS,
    DEFAULT_SUBTREE_STALL_SECONDS,
    DEFAULT_SWARM_IDLE_GRACE,
    EVENT_BLAST_QUARANTINE,
    EVENT_LOOP_SIGNATURE,
    EVENT_RESTART_EXHAUSTED,
    EVENT_RESTART_TRIGGERED,
    EVENT_STALL_IDLE,
    EVENT_STALL_SUBTREE,
    OrgPhysicsContract,
    OrgRuntimeBounds,
    OutcomeLabel,
    PivotController,
    PivotDecision,
    PivotEvent,
    PivotEventKind,
    PivotPlan,
    PivotSeverity,
    PivotState,
    TERMINAL_SHIFT_STATUSES,
    _append_jsonl_line,
    _atomic_write_json,
    _card_file_lock,
    _emit_supervisor_decision_effect,
    _import_config_loader,
    _is_pid_alive,
    _load_shift_cards_map,
    _parse_iso_utc_ts,
    _read_json_dict_quiet,
    _resolve_path_against,
    _safe_cid,
    _utc_now_iso,
    build_supervisor_event,
    classify_terminal_status,
    is_retired_entry,
)
from fractalpus.supervisor.liveness import (
    _default_check_done_minimal,
    check_child_liveness,
    detect_active_background_tasks,
    find_child_transcript_paths,
)
from fractalpus.supervisor.stall import (
    RestartBudget,
    attempt_one_for_one_restart,
    evaluate_blast_quarantine,
    evaluate_stall_idle,
    evaluate_stall_subtree,
    extract_transcript_signatures,
    snapshot_subtree_progress,
)

def _normalize_registry_payload(raw_data: Any) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Normalize `--manifest` or `--registry-json` payloads into `(entries, metadata)`."""
    if isinstance(raw_data, list):
        entries = [dict(e) for e in raw_data if isinstance(e, dict)]
        return entries, {}
    if not isinstance(raw_data, dict):
        raise ValueError("Expected JSON object or list for manifest/registry.")
    meta = dict(raw_data)
    if isinstance(raw_data.get("conversations"), list):
        entries = [dict(e) for e in raw_data["conversations"] if isinstance(e, dict)]
        return entries, meta
    if isinstance(raw_data.get("entries"), list):
        entries = [dict(e) for e in raw_data["entries"] if isinstance(e, dict)]
        return entries, meta
    if isinstance(raw_data.get("slots"), dict):
        entries = []
        for slot_name, val in raw_data["slots"].items():
            if isinstance(val, dict):
                item = dict(val)
                item.setdefault("slot", str(slot_name))
                entries.append(item)
        return entries, meta
    raise ValueError("Manifest/registry JSON must contain 'conversations', 'entries', 'slots', or be a list.")


def _coerce_path_list(val: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if not val:
        return []
    if isinstance(val, str):
        s = val.strip()
        return [s] if s else []
    out: list[str] = []
    for item in val:
        s = str(item or "").strip()
        if s:
            out.append(s)
    return out


def load_watch_entries(
    *,
    manifest_path: str | list[str] = "",
    registry_json_path: str | list[str] = "",
    slots: str = "",
    shifts_dir: pathlib.Path | None = None,
    include_retired: bool = False,
    all_active: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    """Load watch entries with repeatable `--manifest` / `--registry-json` parity, `--all-active`, and retired-card filtering.

    Returns `(active_entries, source_meta, skipped_retired_entries)`.
    """
    src_paths = _coerce_path_list(manifest_path) + _coerce_path_list(registry_json_path)
    if not src_paths and not all_active:
        raise ValueError("Either --manifest, --registry-json, or --all-active is required.")

    raw_entries: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}
    for sp in src_paths:
        resolved_sp = pathlib.Path(sp).resolve()
        raw_data = json.loads(resolved_sp.read_text(encoding="utf-8-sig"))
        part_entries, part_meta = _normalize_registry_payload(raw_data)
        raw_entries.extend(part_entries)
        if not meta:
            meta = part_meta

    wanted = {s.strip() for s in str(slots or "").split(",") if s.strip()} if slots else set()
    cards_by_cid = _load_shift_cards_map(shifts_dir)

    active: list[dict[str, Any]] = []
    skipped_retired: list[dict[str, Any]] = []
    seen_cids: set[str] = set()
    for entry in raw_entries:
        cid = str(entry.get("conversation_id") or "").strip()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)
        slot = str(entry.get("slot") or cid).strip()
        entry["slot"] = slot
        entry["conversation_id"] = cid
        if wanted and slot not in wanted:
            continue
        card = cards_by_cid.get(cid)
        if not include_retired and is_retired_entry(entry, card):
            skipped_retired.append(entry)
            continue
        # Merge helpful defaults from shift card if missing in registry/manifest.
        if isinstance(card, dict):
            if not entry.get("done_sentinel") and card.get("done_sentinel"):
                entry["done_sentinel"] = card["done_sentinel"]
            if not entry.get("owned_globs") and card.get("owned_globs"):
                entry["owned_globs"] = card["owned_globs"]
            for meta_key in ("status", "standing_by", "role", "pcp_role", "composable_role"):
                if meta_key not in entry and card.get(meta_key) is not None:
                    entry[meta_key] = card[meta_key]
        active.append(entry)

    if all_active:
        for cid, card in cards_by_cid.items():
            if not cid or cid in seen_cids or not isinstance(card, dict):
                continue
            if not include_retired and is_retired_entry(card, card):
                continue
            c_status = str(card.get("status") or "").strip().lower()
            if c_status in TERMINAL_SHIFT_STATUSES:
                continue
            slot = str(card.get("slot") or cid).strip()
            if wanted and slot not in wanted:
                continue
            seen_cids.add(cid)
            active.append({
                "slot": slot,
                "conversation_id": cid,
                "done_sentinel": str(card.get("done_sentinel") or ""),
                "owned_globs": list(card.get("owned_globs") or []),
                "sniper": bool(card.get("sniper", False)),
            })
    return active, meta, skipped_retired


_PIVOT_EVENT_DISPATCH: dict[str, tuple[PivotEventKind, PivotSeverity]] = {
    EVENT_BLAST_QUARANTINE: (PivotEventKind.SAFETY_VIOLATION, PivotSeverity.CRITICAL),
    EVENT_LOOP_SIGNATURE: (PivotEventKind.ASSUMPTION_FALSIFIED, PivotSeverity.HIGH),
    EVENT_STALL_IDLE: (PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
    "IDLE_NO_DONE": (PivotEventKind.DEPENDENCY_BLOCKED, PivotSeverity.MEDIUM),
    "CONTRACT_BREACH": (PivotEventKind.CONTRACT_BREACH, PivotSeverity.HIGH),
    "EXTERNAL_DIRECTIVE": (PivotEventKind.EXTERNAL_DIRECTIVE, PivotSeverity.MEDIUM),
}


def validate_supervisor_contract(
    entries: list[dict[str, Any]],
    *,
    contract: OrgPhysicsContract | None = None,
    bounds: OrgRuntimeBounds | None = None,
    repo_root: Path | str | None = None,
    strict_layout: bool = False,
    adaptive_inflight: bool = False,
) -> dict[str, Any]:
    """Validate watch entries and runtime bounds against ``OrgPhysicsContract``."""
    eff_contract = contract if contract is not None else OrgPhysicsContract()
    eff_bounds = bounds if bounds is not None else OrgRuntimeBounds()
    try:
        eff_bounds.validate()

        if not adaptive_inflight and len(entries) > eff_bounds.max_inflight_tasks:
            raise ValueError(
                f"Inflight entry count {len(entries)} exceeds max_inflight_tasks={eff_bounds.max_inflight_tasks}."
            )

        for idx, entry in enumerate(entries):
            if not isinstance(entry, dict):
                continue
            raw_tier = str(entry.get("pcp_level") or entry.get("level") or "").strip()
            if raw_tier and raw_tier.lower() != "worker":
                norm_tier = raw_tier.upper()
                if not eff_contract.validate_tier(norm_tier):
                    slot_hint = str(entry.get("slot") or entry.get("conversation_id") or idx)
                    raise ValueError(
                        f"Entry {slot_hint!r} has invalid tier {raw_tier!r}; "
                        f"allowed tiers are {eff_contract.allowed_tiers}."
                    )
            if "depth" in entry and entry["depth"] is not None:
                eff_contract.validate_depth(entry["depth"])

        if strict_layout:
            if repo_root is None or not str(repo_root).strip():
                raise ValueError("strict_layout=True requires repo_root to validate repository layout.")
            missing = eff_contract.validate_layout(repo_root)
            if missing:
                raise ValueError(
                    f"Repository layout under {str(repo_root)!r} is missing required directories: {missing}."
                )
    except ValueError as exc:
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="validate_supervisor_contract",
            consumer_id="supervisor.contract_consumer",
            activation_mechanism="fractalpus.supervisor.watch:validate_supervisor_contract",
            effective=False,
            before={"entry_count": len(entries), "strict_layout": strict_layout},
            after={"valid": False, "error": str(exc)},
        )
        raise

    bounds_dict = eff_bounds.to_dict()
    result = {
        "valid": True,
        "schema_version": eff_contract.schema_version,
        "max_depth": eff_contract.max_depth,
        "entry_count": len(entries),
        "watched_entry_count": len(entries),
        "adaptive_inflight": bool(adaptive_inflight),
        "bounds": bounds_dict,
    }
    _emit_supervisor_decision_effect(
        module_name="watch",
        action="validate_supervisor_contract",
        consumer_id="supervisor.contract_consumer",
        activation_mechanism="fractalpus.supervisor.watch:validate_supervisor_contract",
        effective=True,
        before={"entry_count": len(entries), "strict_layout": strict_layout, "adaptive_inflight": adaptive_inflight},
        after={
            "valid": True,
            "max_depth": eff_contract.max_depth,
            "entry_count": len(entries),
            "adaptive_inflight": adaptive_inflight,
        },
        receipt_id=f"contract:{eff_contract.schema_version}:{len(entries)}",
    )
    return result


def build_typed_pivot_event(
    event_type: str,
    *,
    source_id: str,
    evidence: Mapping[str, Any] | str | None = None,
    reason: str = "",
) -> PivotEvent:
    """Construct a typed ``PivotEvent`` via exact constant dispatch (zero substring hacks)."""
    spec = _PIVOT_EVENT_DISPATCH.get(event_type)
    if spec is None:
        raise ValueError(
            f"Unknown pivot event_type {event_type!r}; expected one of {sorted(_PIVOT_EVENT_DISPATCH)}."
        )
    kind, severity = spec
    if isinstance(evidence, Mapping):
        ev_payload = json.dumps(dict(evidence), sort_keys=True, default=str)
    elif evidence is not None:
        ev_payload = str(evidence)
    else:
        ev_payload = event_type
    evidence_hash = hashlib.sha256(ev_payload.encode("utf-8", errors="replace")).hexdigest()
    return PivotEvent(
        kind=kind,
        severity=severity,
        source_id=source_id,
        evidence_hash=evidence_hash,
        reason=reason,
    )


_PIVOT_DISPATCH_LOCK_GUARD = threading.Lock()


_PIVOT_CONTROLLER_LOCKS: weakref.WeakKeyDictionary[PivotController, threading.RLock] = (
    weakref.WeakKeyDictionary()
)


def _get_pivot_controller_lock(controller: PivotController) -> threading.RLock:
    with _PIVOT_DISPATCH_LOCK_GUARD:
        lock = _PIVOT_CONTROLLER_LOCKS.get(controller)
        if lock is None:
            lock = threading.RLock()
            _PIVOT_CONTROLLER_LOCKS[controller] = lock
        return lock


def route_supervisor_pivot(
    controller: PivotController,
    event: PivotEvent,
    *,
    restart_fn: Callable[[], tuple[bool, str, tuple[str, ...]]] | None = None,
) -> PivotDecision:
    """Route a typed ``PivotEvent`` through the monotonic ``PivotController`` FSM.

    Immutability guard: once ``controller.state`` is ``COMMITTED`` or ``ESCALATED``,
    no transition methods are invoked and the existing decision is returned intact.
    Serialized per controller to prevent concurrent callers from duplicating restart side effects.
    """
    ctrl_lock = _get_pivot_controller_lock(controller)
    with ctrl_lock:
        before_state = controller.state.value
        if controller.state in (PivotState.COMMITTED, PivotState.ESCALATED):
            decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
            _emit_supervisor_decision_effect(
                module_name="watch",
                action="route_supervisor_pivot",
                consumer_id="supervisor.pivot_consumer",
                activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
                effective=False,
                before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
                after={"state": controller.state.value, "reason": "already_terminal"},
                receipt_id=f"pivot:{event.source_id}:{controller.state.value}",
            )
            return decision

        if controller.state == PivotState.RUNNING:
            controller.request_pivot(event)
            next_state = controller.begin_replan()
        elif controller.state in (PivotState.PIVOT_REQUESTED, PivotState.REPLANNING):
            next_state = controller.begin_replan()
        else:
            decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
            _emit_supervisor_decision_effect(
                module_name="watch",
                action="route_supervisor_pivot",
                consumer_id="supervisor.pivot_consumer",
                activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
                effective=False,
                before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
                after={"state": controller.state.value, "reason": "noop_state"},
                receipt_id=f"pivot:{event.source_id}:{controller.state.value}",
            )
            return decision

        if next_state == PivotState.ESCALATED:
            decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
            _emit_supervisor_decision_effect(
                module_name="watch",
                action="route_supervisor_pivot",
                consumer_id="supervisor.pivot_consumer",
                activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
                effective=True,
                before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
                after={"state": controller.state.value, "reason": "escalated"},
                receipt_id=f"pivot:{event.source_id}:{controller.state.value}",
            )
            return decision

        if next_state == PivotState.REPLANNING:
            if restart_fn is not None:
                ok, plan_id, steps = restart_fn()
                if ok:
                    plan = PivotPlan(
                        plan_id=plan_id,
                        steps=tuple(steps),
                        trigger_event=event,
                        metadata={"source_id": event.source_id},
                    )
                    controller.commit_replan(plan)
                    decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
                    _emit_supervisor_decision_effect(
                        module_name="watch",
                        action="route_supervisor_pivot",
                        consumer_id="supervisor.pivot_consumer",
                        activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
                        effective=True,
                        before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
                        after={"state": controller.state.value, "plan_id": plan_id},
                        receipt_id=f"pivot:{event.source_id}:{plan_id}",
                    )
                    return decision
                controller.escalate(reason=f"restart_failed:{event.kind.value}:{plan_id}")
                decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
                _emit_supervisor_decision_effect(
                    module_name="watch",
                    action="route_supervisor_pivot",
                    consumer_id="supervisor.pivot_consumer",
                    activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
                    effective=False,
                    before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
                    after={"state": controller.state.value, "reason": "restart_failed", "plan_id": plan_id},
                    receipt_id=f"pivot:{event.source_id}:{controller.state.value}",
                )
                return decision
            controller.escalate(reason=f"no_restart_fn:{event.kind.value}")

        decision = controller.execute_or_pivot(baseline_synthesis=lambda: None)
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="route_supervisor_pivot",
            consumer_id="supervisor.pivot_consumer",
            activation_mechanism="fractalpus.supervisor.watch:route_supervisor_pivot",
            effective=False,
            before={"state": before_state, "event_kind": event.kind.value, "source_id": event.source_id},
            after={"state": controller.state.value, "reason": "no_restart_fn"},
            receipt_id=f"pivot:{event.source_id}:{controller.state.value}",
        )
        return decision


def record_supervisor_outcome(
    store: CalibrationStore | None,
    *,
    evaluator_id: str,
    raw_output: str,
    confidence: float,
    outcome: OutcomeLabel,
    metadata: dict[str, Any] | None = None,
) -> CalibrationRecord | None:
    """Fail-open calibration outcome recorder (no-op when ``store`` is ``None``)."""
    outcome_val = outcome.value if hasattr(outcome, "value") else str(outcome)
    if store is None:
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="record_supervisor_outcome",
            consumer_id="supervisor.outcome_consumer",
            activation_mechanism="fractalpus.supervisor.watch:record_supervisor_outcome",
            effective=False,
            before={"evaluator_id": evaluator_id, "store_configured": False},
            after={"recorded": False, "reason": "store_none"},
        )
        return None
    try:
        rec = store.record(
            evaluator_id=evaluator_id,
            raw_output=raw_output,
            confidence=confidence,
            outcome=outcome,
            metadata=metadata,
        )
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="record_supervisor_outcome",
            consumer_id="supervisor.outcome_consumer",
            activation_mechanism="fractalpus.supervisor.watch:record_supervisor_outcome",
            effective=True,
            before={"evaluator_id": evaluator_id, "store_configured": True},
            after={"recorded": True, "outcome": outcome_val, "raw_output": raw_output},
            receipt_id=f"cal:{evaluator_id}:{raw_output}",
        )
        return rec
    except Exception as exc:
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="record_supervisor_outcome",
            consumer_id="supervisor.outcome_consumer",
            activation_mechanism="fractalpus.supervisor.watch:record_supervisor_outcome",
            effective=False,
            before={"evaluator_id": evaluator_id, "store_configured": True},
            after={"recorded": False, "reason": "error", "error": str(exc)},
            crash_count=1,
        )
        return None


class _ManifestCompatAction(argparse.Action):
    """Store a single string on first occurrence, promoting to list[str] on 2nd+."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        current = getattr(namespace, self.dest, None)
        if not current:
            setattr(namespace, self.dest, values)
        elif isinstance(current, list):
            current.append(values)
        else:
            setattr(namespace, self.dest, [current, values])


def add_watch_cli_args(parser: argparse.ArgumentParser) -> None:
    manifest_group = parser.add_mutually_exclusive_group()
    manifest_group.add_argument("--manifest", action=_ManifestCompatAction, default="", help="Manifest JSON path with conversations list (repeatable)")
    manifest_group.add_argument("--registry-json", action=_ManifestCompatAction, default="", help="Registry JSON path (repeatable; parity with --manifest)")
    parser.add_argument("--all-active", action="store_true", help="Scan all active shift cards (including standalone launch-sniper chats)")
    parser.add_argument("--heartbeat-sec", type=float, default=30.0, help="Emit a lightweight [HEARTBEAT] line every N seconds when no child settles (default: 30; 0 disables)")
    parser.add_argument("--slots", default="")
    parser.add_argument("--wake-mode", choices=["all", "any"], default="all")
    parser.add_argument("--interval", type=float, default=15.0)
    # `--timeout`, `--timeout-sec`, and `--timeout-s` aliases are registered on `p_watch` in `scripts/org_bus.py`.
    parser.add_argument("--max-wait", type=float, default=1800.0)
    parser.add_argument(
        "--swarm-idle-grace",
        type=float,
        default=DEFAULT_SWARM_IDLE_GRACE,
        help="Grace window (s) while /swarm workers, subagents, or background tasks under brain/<cid> remain active",
    )
    parser.add_argument("--shifts-dir", default="", help="Override shifts index directory used to detect active child conversations & retired cards")
    parser.add_argument("--only-done", action="store_true", help="Suppress IDLE_NO_DONE early exits and wait until valid DONE.json or --max-wait")
    parser.add_argument("--include-retired", action="store_true", help="Include entries marked retired:true in manifest/registry or shift card")
    parser.add_argument("--max-restarts", type=int, default=0, help="Budgeted one_for_one restart cap per slot (default: 0; e.g. --max-restarts 1)")
    parser.add_argument("--stall-seconds", type=float, default=DEFAULT_STALL_SECONDS, help=f"Seconds idle without active progress before emitting STALL_IDLE or STALL_SUBTREE (default: {DEFAULT_STALL_SECONDS})")
    parser.add_argument("--loop-threshold", type=int, default=DEFAULT_LOOP_THRESHOLD, help="Identical (tool,target_hash,error_hash) repeat count for LOOP_SIGNATURE")
    parser.add_argument("--ring-buffer-size", type=int, default=DEFAULT_RING_BUFFER_SIZE, help="Capacity of per-child tool signature ring buffer")
    parser.add_argument("--events-out", default="", help="Optional JSONL path to persist typed supervisor events")
    parser.add_argument("--max-inflight-tasks", type=int, default=None, help="OrgRuntimeBounds max_inflight_tasks ceiling (default: adaptive when omitted)")
    parser.add_argument("--max-replan-passes", type=int, default=3, help="OrgRuntimeBounds max_replan_passes ceiling for PivotController (default: 3)")
    parser.add_argument("--calibration-out", default="", help="Optional JSONL path for CalibrationStore raw supervisor outcome logging")
    parser.add_argument("--strict-contract", action="store_true", help="Validate repository layout directories against OrgPhysicsContract on startup")
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")


def _default_resolve_shifts_dir(ws_hint: pathlib.Path | None) -> pathlib.Path | None:
    try:
        config_loader = _import_config_loader()
        paths_cfg = config_loader.resolve_paths(ws_hint)
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        if sdir_cfg:
            return _resolve_path_against(sdir_cfg, ws_hint)
        raw_ops = str(paths_cfg.get("ops_runtime_dir") or "").strip()
        if raw_ops:
            return (_resolve_path_against(raw_ops, ws_hint) / "shifts").resolve()
    except Exception:
        pass
    try:
        import pcp_engine  # type: ignore

        return pcp_engine.resolve_shifts_dir(ws_hint)
    except Exception:
        return None


def _collect_entry_touched_files(entry: dict[str, Any]) -> list[str]:
    files: list[str] = []
    for key in ("touched_files", "modified_files"):
        raw = entry.get(key)
        if isinstance(raw, list):
            files.extend(str(f) for f in raw if str(f).strip())
    raw_sc = str(entry.get("sidecar_path") or "").strip()
    if raw_sc:
        sc = _read_json_dict_quiet(pathlib.Path(raw_sc))
        if isinstance(sc, dict):
            for key in ("touched_files", "modified_files"):
                raw = sc.get(key)
                if isinstance(raw, list):
                    files.extend(str(f) for f in raw if str(f).strip())
    return files


def cmd_watch(
    args: argparse.Namespace,
    *,
    get_conv_state_fn: Callable[[str], str] | None = None,
    has_recent_activity_fn: Callable[..., bool] | None = None,
    active_children_fn: Callable[[str, pathlib.Path | None], list[str]] | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    monotonic_fn: Callable[[], float] | None = None,
    restart_fn: Callable[[dict[str, Any], str], str] | None = None,
    normalize_glob_fn: Callable[[str], str] | None = None,
    globs_overlap_fn: Callable[[str, str], bool] | None = None,
    resolve_shifts_dir_fn: Callable[[pathlib.Path | None], pathlib.Path | None] | None = None,
    brain_roots: list[pathlib.Path] | None = None,
    scan_inbox_fn: Callable[[], dict[str, list[dict[str, Any]]]] | None = None,
    contract: OrgPhysicsContract | None = None,
    runtime_bounds: OrgRuntimeBounds | None = None,
    pivot_controllers: dict[str, PivotController] | None = None,
    calibration_store: CalibrationStore | None = None,
) -> int:
    for _stream in (sys.stdout, sys.stderr):
        try:
            _stream.reconfigure(line_buffering=True)
        except Exception:
            pass
    manifest_list = _coerce_path_list(getattr(args, "manifest", None))
    registry_list = _coerce_path_list(getattr(args, "registry_json", None))
    all_active = bool(getattr(args, "all_active", False))
    slots_arg = str(getattr(args, "slots", "") or "").strip()
    include_retired = bool(getattr(args, "include_retired", False))

    # Peek metadata first to resolve shifts_dir before filtering retired shift cards.
    if not manifest_list and not registry_list and not all_active:
        print("[watch] Either --manifest, --registry-json, or --all-active is required.", flush=True)
        return 1
    meta: dict[str, Any] = {}
    if manifest_list or registry_list:
        src_path = pathlib.Path((manifest_list or registry_list)[0]).resolve()
        try:
            peek_raw = json.loads(src_path.read_text(encoding="utf-8-sig"))
            _, meta = _normalize_registry_payload(peek_raw)
        except Exception as exc:
            print(f"[watch] Failed to load {src_path}: {exc}", flush=True)
            return 1

    raw_shifts_dir = str(getattr(args, "shifts_dir", "") or meta.get("shifts_dir") or "").strip()
    repo_root_hint = str(meta.get("repo_root") or "").strip()
    ws_hint = pathlib.Path(repo_root_hint) if repo_root_hint else None
    if raw_shifts_dir:
        shifts_dir: pathlib.Path | None = _resolve_path_against(raw_shifts_dir, ws_hint)
    else:
        r_fn = resolve_shifts_dir_fn or _default_resolve_shifts_dir
        shifts_dir = r_fn(ws_hint)

    entries, _, skipped_retired = load_watch_entries(
        manifest_path=manifest_list,
        registry_json_path=registry_list,
        slots=slots_arg,
        shifts_dir=shifts_dir,
        include_retired=include_retired,
        all_active=all_active,
    )
    if skipped_retired:
        skipped_slots = [e.get("slot") for e in skipped_retired]
        print(f"[watch] Skipping {len(skipped_retired)} retired entries: {skipped_slots}", flush=True)
    if not entries:
        if skipped_retired:
            print(f"[watch] All {len(skipped_retired)} matching conversations are retired; nothing active to watch.", flush=True)
            return 0
        print("[watch] No launched conversations found in manifest/registry.", flush=True)
        return 1

    only_done = bool(getattr(args, "only_done", False))
    swarm_grace = float(getattr(args, "swarm_idle_grace", DEFAULT_SWARM_IDLE_GRACE))
    raw_stall_seconds = getattr(args, "stall_seconds", None)
    stall_seconds = float(DEFAULT_STALL_SECONDS if raw_stall_seconds is None else raw_stall_seconds)
    subtree_stall_seconds = float(DEFAULT_SUBTREE_STALL_SECONDS if raw_stall_seconds is None else raw_stall_seconds)
    loop_threshold = int(getattr(args, "loop_threshold", DEFAULT_LOOP_THRESHOLD))
    ring_size = int(getattr(args, "ring_buffer_size", DEFAULT_RING_BUFFER_SIZE))
    max_restarts = int(getattr(args, "max_restarts", 0))
    events_out_raw = str(getattr(args, "events_out", "") or "").strip()
    events_out = pathlib.Path(events_out_raw) if events_out_raw else None

    effective_contract = contract if contract is not None else OrgPhysicsContract()
    strict_contract = bool(getattr(args, "strict_contract", False))
    adaptive_inflight = False
    try:
        if runtime_bounds is not None:
            effective_bounds = runtime_bounds
            effective_bounds.validate()
        else:
            raw_max_inflight = getattr(args, "max_inflight_tasks", None)
            if raw_max_inflight is None and not strict_contract:
                adaptive_inflight = True
                eff_max_inflight = 16
            else:
                eff_max_inflight = int(16 if raw_max_inflight is None else raw_max_inflight)
            effective_bounds = OrgRuntimeBounds(
                max_inflight_tasks=eff_max_inflight,
                max_replan_passes=int(getattr(args, "max_replan_passes", 3)),
            )
        validate_supervisor_contract(
            entries,
            contract=effective_contract,
            bounds=effective_bounds,
            repo_root=ws_hint,
            strict_layout=strict_contract,
            adaptive_inflight=adaptive_inflight,
        )
    except ValueError as exc:
        print(f"[watch] Contract validation failed: {exc}", flush=True)
        return 1

    controllers: dict[str, PivotController] = (
        pivot_controllers if pivot_controllers is not None else {}
    )
    cal_out_raw = str(getattr(args, "calibration_out", "") or "").strip()
    cal_store: CalibrationStore | None = calibration_store
    if cal_store is None and cal_out_raw:
        cal_store = CalibrationStore(cal_out_raw)
    recorded_done_keys: set[tuple[str, str]] = set()
    recorded_idle_keys: set[tuple[str, str]] = set()

    def _get_pivot_controller(slot_name: str, conv_id: str) -> PivotController:
        ctrl_key = f"{slot_name}:{conv_id}" if conv_id else slot_name
        ctrl = controllers.get(ctrl_key)
        if ctrl is not None:
            return ctrl
        if slot_name in controllers:
            return controllers[slot_name]
        ctrl = PivotController(bounds=effective_bounds)
        controllers[ctrl_key] = ctrl
        return ctrl

    def _record_done_outcome(slot_name: str, conv_id: str) -> None:
        dk = (slot_name, conv_id)
        if dk in recorded_done_keys:
            return
        recorded_done_keys.add(dk)
        record_supervisor_outcome(
            cal_store,
            evaluator_id=f"org_bus_supervisor:{slot_name or conv_id}",
            raw_output="DONE",
            confidence=1.0,
            outcome=OutcomeLabel.TP,
            metadata={"slot": slot_name, "conversation_id": conv_id, "event": "DONE"},
        )

    state_fn = get_conv_state_fn or (lambda _cid: "UNKNOWN")
    done_fn = check_done_fn or _default_check_done_minimal
    _sleep = sleep_fn or time.sleep
    _monotonic = monotonic_fn or time.monotonic

    budget = RestartBudget(max_restarts=max_restarts)
    seen_running: dict[tuple[str, str], bool] = {
        (e["slot"], e["conversation_id"]): False for e in entries
    }
    idle_streaks: dict[tuple[str, str], int] = {
        (e["slot"], e["conversation_id"]): 0 for e in entries
    }
    last_progress: dict[tuple[str, str], float] = {}
    last_subtree_progress: dict[tuple[str, str], float] = {}
    prev_subtree_watermarks: dict[tuple[str, str], Any] = {}
    emitted_event_keys: set[tuple[str, str, str, str]] = set()
    stall_notified_keys: set[tuple[str, str]] = set()
    stall_recovery_notified_keys: set[tuple[str, str]] = set()
    restarted_tx_watermarks: dict[tuple[str, str], dict[str, tuple[int, int]]] = {}
    t0 = _monotonic()
    heartbeat_sec = max(0.0, float(getattr(args, "heartbeat_sec", 0.0) or 0.0))
    last_heartbeat_ts = t0
    for e in entries:
        last_progress[(e["slot"], e["conversation_id"])] = t0
    last_line = None

    watch_root = ws_hint or (
        shifts_dir.parent.parent if shifts_dir is not None and shifts_dir.parent.name == ".ops" else None
    )
    watches_path: pathlib.Path | None = (watch_root / ".ops" / "bus_watches.json") if watch_root is not None else None
    watch_id = f"watch-{uuid.uuid4().hex[:12]}"
    watch_spec: dict[str, Any] = {
        "watch_id": watch_id,
        "pid": os.getpid(),
        "parent_cid": str(meta.get("parent_conversation_id") or meta.get("parent_cid") or ""),
        "manifest_path": str(manifest_list[0]) if manifest_list else (str(registry_list[0]) if registry_list else ""),
        "mode": str(getattr(args, "wake_mode", "all") or "all"),
        "created_utc": _utc_now_iso(),
        "status": "active",
    }
    terminal_status_persisted = False

    def _persist_watch_status(new_status: str) -> None:
        nonlocal terminal_status_persisted
        if watches_path is None:
            return
        watch_spec["status"] = new_status
        watch_spec["updated_utc"] = _utc_now_iso()
        try:
            watches_path.parent.mkdir(parents=True, exist_ok=True)
            with _card_file_lock(watches_path):
                existing = _read_json_dict_quiet(watches_path) or {}
                watches_map = existing.get("watches")
                if not isinstance(watches_map, dict):
                    watches_map = {}
                _prune_dead_watches_map(watches_map, keep_watch_id=watch_id)
                watches_map[watch_id] = dict(watch_spec)
                _atomic_write_json(watches_path, {"watches": watches_map})
            if new_status in ("completed", "settled", "stalled"):
                terminal_status_persisted = True
        except Exception:
            pass

    def _deregister_watch() -> None:
        if watches_path is None or not watches_path.is_file():
            return
        try:
            with _card_file_lock(watches_path):
                existing = _read_json_dict_quiet(watches_path) or {}
                watches_map = existing.get("watches")
                if not isinstance(watches_map, dict):
                    return
                removed = watches_map.pop(watch_id, None) is not None
                pruned = _prune_dead_watches_map(watches_map)
                if removed or pruned:
                    _atomic_write_json(watches_path, {"watches": watches_map})
        except Exception:
            pass

    _persist_watch_status("active")

    def _tx_snapshot(paths: list[pathlib.Path]) -> dict[str, tuple[int, int]]:
        snap: dict[str, tuple[int, int]] = {}
        for p in paths:
            try:
                stt = p.stat()
                snap[os.path.normcase(str(p))] = (int(stt.st_size), int(stt.st_mtime_ns))
            except OSError:
                continue
        return snap

    def _emit(evt: dict[str, Any]) -> None:
        key = (evt["event"], evt["slot"], evt["conversation_id"], evt["detail"])
        if key in emitted_event_keys:
            return
        emitted_event_keys.add(key)
        print(f"[SUPERVISOR_EVENT] {json.dumps(evt, sort_keys=True)}", flush=True)
        if events_out is not None:
            _append_jsonl_line(events_out, evt)

    def _resolve_done_sentinel_path(entry: dict[str, Any]) -> pathlib.Path | None:
        raw_dp = str(entry.get("done_sentinel") or "").strip()
        if not raw_dp and entry.get("output_dir"):
            raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
        return pathlib.Path(raw_dp) if raw_dp else None

    def _safe_check_done(dp: pathlib.Path | None, cid: str, slot: str) -> tuple[bool, str]:
        if dp is None:
            return (False, "missing")
        try:
            return done_fn(dp, expected_cid=cid, expected_slot=slot)
        except Exception as exc:
            return (False, f"INVALID_DONE({type(exc).__name__}: {exc})")

    try:
        while True:
            now_t = _monotonic()
            elapsed = now_t - t0
            parts, newly_settled, finished_count, idle_no_done = [], [], 0, []
            stalled_subtrees: list[dict[str, Any]] = []
            settled_keys: set[tuple[str, str]] = set()
            dp_by_key: dict[tuple[str, str], pathlib.Path | None] = {}
            done_by_key: dict[tuple[str, str], tuple[bool, str]] = {}

            # Local-first DONE.json scan before calling state_fn on any entry.
            local_done_entries: list[tuple[str, str, str]] = []
            local_done_keys: set[tuple[str, str]] = set()
            for e in entries:
                slot, cid = e["slot"], e["conversation_id"]
                key = (slot, cid)
                dp = _resolve_done_sentinel_path(e)
                dp_by_key[key] = dp
                d_ok, d_state = _safe_check_done(dp, cid, slot)
                done_by_key[key] = (d_ok, d_state)
                if d_ok and key not in local_done_keys:
                    local_done_keys.add(key)
                    local_done_entries.append((slot, cid, "DONE"))

            def _local_status_line() -> str:
                loc_parts: list[str] = []
                for e_loc in entries:
                    s_loc, c_loc = e_loc["slot"], e_loc["conversation_id"]
                    d_ok_loc, d_state_loc = done_by_key[(s_loc, c_loc)]
                    if d_ok_loc:
                        tag_loc = "DONE"
                    elif d_state_loc == "STALE_DONE" or d_state_loc.startswith("INVALID_DONE"):
                        tag_loc = d_state_loc
                    else:
                        tag_loc = "pending"
                    loc_parts.append(f"{s_loc}:LOCAL/{tag_loc}")
                return " | ".join(loc_parts)

            if args.wake_mode == "any" and local_done_entries:
                for s_done, c_done, _ in local_done_entries:
                    _record_done_outcome(s_done, c_done)
                line = _local_status_line()
                if line != last_line:
                    print(f"[{elapsed:6.1f}s] {line}", flush=True)
                    last_line = line
                print(f"[WAKE_ANY] Settled: {local_done_entries}", flush=True)
                _persist_watch_status("completed")
                return 0
            if args.wake_mode == "all" and all(done_by_key[(e["slot"], e["conversation_id"])][0] for e in entries):
                for s_done, c_done, _ in local_done_entries:
                    _record_done_outcome(s_done, c_done)
                line = _local_status_line()
                if line != last_line:
                    print(f"[{elapsed:6.1f}s] {line}", flush=True)
                    last_line = line
                print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {local_done_entries}", flush=True)
                _persist_watch_status("completed")
                return 0

            inbox_index: dict[str, list[dict[str, Any]]] = {}
            if scan_inbox_fn is not None and any(
                not done_by_key[(e_in["slot"], e_in["conversation_id"])][0] for e_in in entries
            ):
                try:
                    scanned = scan_inbox_fn()
                    if isinstance(scanned, dict):
                        inbox_index = scanned
                except Exception:
                    inbox_index = {}

            pending_cids = list(
                dict.fromkeys(
                    e["conversation_id"]
                    for e in entries
                    if not done_by_key[(e["slot"], e["conversation_id"])][0]
                )
            )
            state_by_cid: dict[str, str] = {}
            if pending_cids and args.wake_mode != "any":
                for res in parallel_map_rpc(pending_cids, state_fn):
                    state_by_cid[res.item] = (
                        res.value if res.ok and res.value is not None else "UNKNOWN"
                    )
                # Mid-RPC local re-check ONCE per RPC batch (O(N), not O(N^2)).
                for e_re in entries:
                    s_re, c_re = e_re["slot"], e_re["conversation_id"]
                    k_re = (s_re, c_re)
                    if done_by_key[k_re][0]:
                        continue
                    done_by_key[k_re] = _safe_check_done(dp_by_key[k_re], c_re, s_re)
                if args.wake_mode == "all" and all(
                    done_by_key[(e_all["slot"], e_all["conversation_id"])][0] for e_all in entries
                ):
                    all_done_entries = [(e_all["slot"], e_all["conversation_id"], "DONE") for e_all in entries]
                    for s_done, c_done, _ in all_done_entries:
                        _record_done_outcome(s_done, c_done)
                    line = _local_status_line()
                    if line != last_line:
                        print(f"[{elapsed:6.1f}s] {line}", flush=True)
                        last_line = line
                    print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {all_done_entries}", flush=True)
                    _persist_watch_status("completed")
                    return 0

            for e in entries:
                slot, cid = e["slot"], e["conversation_id"]
                key = (slot, cid)
                done_ok, done_state = done_by_key[key]
                if not done_ok and cid not in state_by_cid:
                    # In serial `any` mode, refresh this entry before issuing its RPC.
                    done_ok, done_state = _safe_check_done(dp_by_key[key], cid, slot)
                    done_by_key[key] = (done_ok, done_state)
                if done_ok:
                    if args.wake_mode == "any":
                        _record_done_outcome(slot, cid)
                        line = _local_status_line()
                        if line != last_line:
                            print(f"[{elapsed:6.1f}s] {line}", flush=True)
                            last_line = line
                        print(f"[WAKE_ANY] Settled: {[(slot, cid, 'DONE')]}", flush=True)
                        _persist_watch_status("completed")
                        return 0
                    finished_count += 1
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, "DONE"))
                    parts.append(f"{slot}:LOCAL/DONE")
                    continue

                queued = inbox_index.get(cid)
                if queued:
                    print(
                        f"[watch] durable_inbox wake queued for {slot or cid} ({cid}): {len(queued)} message(s) "
                        f"— consume via 'fractalpus bus inbox --conversation-id {cid} --ack'",
                        flush=True,
                    )

                if cid in state_by_cid:
                    st = state_by_cid[cid]
                else:
                    st = state_fn(cid)
                    # Post-RPC local re-check for this entry only (O(1) per child = O(N) total).
                    r_ok, r_state = _safe_check_done(dp_by_key[key], cid, slot)
                    done_by_key[key] = (r_ok, r_state)
                    done_ok, done_state = r_ok, r_state
                    if args.wake_mode == "any" and r_ok:
                        _record_done_outcome(slot, cid)
                        line = _local_status_line()
                        if line != last_line:
                            print(f"[{elapsed:6.1f}s] {line}", flush=True)
                            last_line = line
                        print(f"[WAKE_ANY] Settled: {[(slot, cid, 'DONE')]}", flush=True)
                        _persist_watch_status("completed")
                        return 0

                liveness = {"swarm_busy": False, "children_busy": False, "busy": False, "active_descendants": [], "reason": "idle"}
                if st == "IDLE":
                    liveness = check_child_liveness(
                        cid,
                        shifts_dir,
                        grace_seconds=swarm_grace,
                        max_task_age_s=max(float(args.max_wait), 3600.0),
                        has_recent_activity_fn=has_recent_activity_fn,
                        active_children_fn=active_children_fn,
                        check_done_fn=done_fn,
                        brain_roots=brain_roots,
                        entry=e,
                    )

                swarm_busy = bool(liveness["swarm_busy"])
                children_busy = bool(liveness["children_busy"])
                waiting_parent = bool(liveness.get("waiting_parent"))
                background_task_busy = bool(liveness.get("background_task_busy"))
                subtree_bg_task_busy = background_task_busy
                if st == "IDLE" and not subtree_bg_task_busy and liveness.get("active_descendants"):
                    desc_cards_map = _load_shift_cards_map(shifts_dir)
                    for dcid in liveness["active_descendants"]:
                        if detect_active_background_tasks(
                            dcid,
                            brain_roots=brain_roots,
                            active_window_s=swarm_grace,
                            max_task_age_s=max(float(args.max_wait), 3600.0),
                            entry=desc_cards_map.get(dcid),
                        )[0]:
                            subtree_bg_task_busy = True
                            break

                subtree_snap: dict[str, Any] | None = None
                if st == "IDLE" and (children_busy or swarm_busy):
                    subtree_snap = snapshot_subtree_progress(
                        cid,
                        list(liveness.get("active_descendants") or []),
                        entry=e,
                        shifts_dir=shifts_dir,
                        brain_roots=brain_roots,
                        done_state=done_state,
                    )

                if st == "RUNNING" or subtree_bg_task_busy:
                    last_progress[key] = now_t
                    last_subtree_progress[key] = now_t
                    if st == "RUNNING":
                        seen_running[key] = True
                    idle_streaks[key] = 0
                elif st == "IDLE" and (children_busy or swarm_busy):
                    idle_streaks[key] = 0
                    cur_wm = subtree_snap["watermark"] if subtree_snap is not None else None
                    if key not in prev_subtree_watermarks or prev_subtree_watermarks[key] != cur_wm:
                        prev_subtree_watermarks[key] = cur_wm
                        last_subtree_progress[key] = now_t
                        last_progress[key] = now_t
                elif st == "IDLE" and waiting_parent:
                    idle_streaks[key] = 0
                    last_progress[key] = now_t
                elif st == "IDLE" and (seen_running[key] or elapsed >= 20.0):
                    idle_streaks[key] += 1

                # OTP zero-token checks: LOOP_SIGNATURE, BLAST_QUARANTINE, STALL_IDLE
                restart_reason = ""
                tx_paths: list[pathlib.Path] = []
                if not done_ok:
                    tx_paths = find_child_transcript_paths(cid, entry=e, brain_roots=brain_roots)
                    prev_wm = restarted_tx_watermarks.get(key)
                    cur_wm = _tx_snapshot(tx_paths) if tx_paths else {}
                    # After a LOOP_SIGNATURE restart: skip unchanged `.json` sidecars and read `.jsonl` only past the saved byte offset.
                    scan_paths: list[pathlib.Path] = []
                    start_offsets: dict[str, int] = {}
                    for p in tx_paths:
                        pk = os.path.normcase(str(p))
                        if prev_wm is not None and pk in prev_wm:
                            if p.suffix.lower() == ".json":
                                if cur_wm.get(pk) == prev_wm[pk]:
                                    continue
                            else:
                                start_offsets[pk] = prev_wm[pk][0]
                        scan_paths.append(p)
                    if scan_paths:
                        ring = extract_transcript_signatures(scan_paths, max_size=ring_size, start_offsets=start_offsets)
                        loop_info = ring.detect_loop(threshold=loop_threshold)
                        if loop_info is not None:
                            _emit(build_supervisor_event(
                                EVENT_LOOP_SIGNATURE,
                                slot=slot,
                                conversation_id=cid,
                                detail=f"tool={loop_info['tool']} repeated {loop_info['count']}x (>={loop_threshold})",
                                data=loop_info,
                            ))
                            record_supervisor_outcome(
                                cal_store,
                                evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                raw_output=EVENT_LOOP_SIGNATURE,
                                confidence=0.95,
                                outcome=OutcomeLabel.TP,
                                metadata={"slot": slot, "conversation_id": cid, "event": EVENT_LOOP_SIGNATURE, "loop_info": loop_info},
                            )
                            restart_reason = EVENT_LOOP_SIGNATURE

                    owned_globs = e.get("owned_globs")
                    if owned_globs:
                        touched = _collect_entry_touched_files(e)
                        bq_evt = evaluate_blast_quarantine(
                            slot,
                            cid,
                            owned_globs=owned_globs,
                            touched_files=touched,
                            peer_entries=entries,
                            normalize_glob_fn=normalize_glob_fn,
                            globs_overlap_fn=globs_overlap_fn,
                        )
                        if bq_evt is not None:
                            _emit(bq_evt)
                            record_supervisor_outcome(
                                cal_store,
                                evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                raw_output=EVENT_BLAST_QUARANTINE,
                                confidence=0.95,
                                outcome=OutcomeLabel.TP,
                                metadata={"slot": slot, "conversation_id": cid, "event": EVENT_BLAST_QUARANTINE},
                            )
                            if not restart_reason:
                                restart_reason = EVENT_BLAST_QUARANTINE

                    stall_evt = evaluate_stall_idle(
                        slot,
                        cid,
                        conv_state=st,
                        last_progress_ts=last_progress.get(key, t0),
                        now_ts=now_t,
                        stall_seconds=stall_seconds,
                        liveness=liveness,
                        nonblocking=True,
                    )
                    if stall_evt is not None:
                        if key not in stall_notified_keys:
                            stall_notified_keys.add(key)
                            _emit(stall_evt)
                    else:
                        stall_notified_keys.discard(key)

                    subtree_stall_evt = evaluate_stall_subtree(
                        slot,
                        cid,
                        conv_state=st,
                        last_subtree_progress_ts=last_subtree_progress.get(key, now_t),
                        now_ts=now_t,
                        stall_seconds=subtree_stall_seconds,
                        liveness=liveness,
                        subtree_snapshot=subtree_snap,
                        only_done=only_done,
                        subtree_bg_task_busy=subtree_bg_task_busy,
                        nonblocking=True,
                    )
                    if subtree_stall_evt is not None:
                        stalled_subtrees.append(subtree_stall_evt)

                    unread_wakes = inbox_index.get(cid) or []
                    idle_for_s = now_t - last_progress.get(key, t0)
                    if st == "IDLE" and idle_for_s >= stall_seconds and (children_busy or unread_wakes) and subtree_stall_evt is None:
                        if key not in stall_recovery_notified_keys:
                            stall_recovery_notified_keys.add(key)
                            rec_evt = build_supervisor_event(
                                "STALLED_COORDINATOR_RECOVERY",
                                slot=slot,
                                conversation_id=cid,
                                detail=(
                                    f"Coordinator IDLE for {idle_for_s:.1f}s >= stall_seconds={stall_seconds:.1f}s "
                                    f"with children_busy={children_busy} unread_wakes={len(unread_wakes)}"
                                ),
                                data={
                                    "idle_seconds": idle_for_s,
                                    "stall_seconds": stall_seconds,
                                    "children_busy": children_busy,
                                    "active_descendants": list(liveness.get("active_descendants") or []),
                                    "unread_wakes": len(unread_wakes),
                                    "action": "wake_or_recover_coordinator",
                                },
                            )
                            _emit(rec_evt)
                            print(f"[STALLED_COORDINATOR_RECOVERY] {json.dumps(rec_evt, sort_keys=True)}", flush=True)
                    else:
                        stall_recovery_notified_keys.discard(key)

                if not done_ok:
                    will_restart = restart_fn is not None and (
                        restart_reason in (EVENT_LOOP_SIGNATURE, EVENT_BLAST_QUARANTINE)
                        or ((not only_done) and idle_streaks[key] >= 3)
                    )
                    will_idle_no_done = (not only_done) and idle_streaks[key] >= 3
                    if will_restart or will_idle_no_done:
                        final_ok, final_state = _safe_check_done(dp_by_key[key], cid, slot)
                        if final_ok:
                            done_ok, done_state = final_ok, final_state
                            done_by_key[key] = (done_ok, done_state)

                restarted_this_tick = False
                if (not done_ok) and restart_fn is not None and (
                    restart_reason in (EVENT_LOOP_SIGNATURE, EVENT_BLAST_QUARANTINE)
                    or ((not only_done) and idle_streaks[key] >= 3)
                ):
                    reason = restart_reason or "IDLE_NO_DONE"
                    ctrl = _get_pivot_controller(slot, cid)
                    if ctrl.state not in (PivotState.COMMITTED, PivotState.ESCALATED):
                        pivot_evt = build_typed_pivot_event(
                            reason,
                            source_id=f"{slot}:{cid}",
                            evidence={"slot": slot, "conversation_id": cid, "reason": reason},
                            reason=reason,
                        )
                        r_evt_holder: list[dict[str, Any]] = []

                        def _run_restart_for_pivot() -> tuple[bool, str, tuple[str, ...]]:
                            evt = attempt_one_for_one_restart(e, reason=reason, budget=budget, restart_fn=restart_fn)
                            r_evt_holder.append(evt)
                            if evt["event"] == EVENT_RESTART_TRIGGERED:
                                new_id = str(evt.get("conversation_id") or e.get("conversation_id") or "")
                                return (
                                    True,
                                    f"restart-{slot}-{new_id or cid}",
                                    (f"restart:{reason}", f"track:{new_id or cid}"),
                                )
                            return (False, f"restart-failed-{slot}-{cid}", ())

                        route_supervisor_pivot(ctrl, pivot_evt, restart_fn=_run_restart_for_pivot)
                        if r_evt_holder:
                            r_evt = r_evt_holder[0]
                            _emit(r_evt)
                            if r_evt["event"] == EVENT_RESTART_TRIGGERED:
                                record_supervisor_outcome(
                                    cal_store,
                                    evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                    raw_output=EVENT_RESTART_TRIGGERED,
                                    confidence=0.85,
                                    outcome=OutcomeLabel.TP,
                                    metadata={"slot": slot, "conversation_id": e["conversation_id"], "reason": reason},
                                )
                                restarted_this_tick = True
                                old_key = key
                                old_dp = dp_by_key.pop(old_key, None)
                                done_by_key.pop(old_key, None)
                                seen_running.pop(old_key, None)
                                idle_streaks.pop(old_key, None)
                                last_progress.pop(old_key, None)
                                last_subtree_progress.pop(old_key, None)
                                prev_subtree_watermarks.pop(old_key, None)
                                restarted_tx_watermarks.pop(old_key, None)
                                cid = e["conversation_id"]
                                key = (slot, cid)
                                # Allocate a fresh controller for the replacement CID so subsequent
                                # restarts within max_restarts are not blocked by the prior COMMITTED FSM.
                                controllers[f"{slot}:{cid}"] = PivotController(bounds=effective_bounds)
                                dp_by_key[key] = _resolve_done_sentinel_path(e) if old_dp is None else old_dp
                                done_by_key[key] = (False, "missing")
                                seen_running[key] = False
                                idle_streaks[key] = 0
                                last_progress[key] = now_t
                                if reason == EVENT_LOOP_SIGNATURE and tx_paths:
                                    restarted_tx_watermarks[key] = _tx_snapshot(tx_paths)
                            elif r_evt["event"] == EVENT_RESTART_EXHAUSTED:
                                record_supervisor_outcome(
                                    cal_store,
                                    evaluator_id=f"org_bus_supervisor:{slot or cid}",
                                    raw_output=EVENT_RESTART_EXHAUSTED,
                                    confidence=0.9,
                                    outcome=OutcomeLabel.FP,
                                    metadata={"slot": slot, "conversation_id": cid, "reason": reason},
                                )

                if done_ok:
                    finished_count += 1
                    tag = "DONE"
                    _record_done_outcome(slot, cid)
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, tag))
                elif restarted_this_tick:
                    tag = "restarted"
                elif (not only_done) and idle_streaks[key] >= 3:
                    finished_count += 1
                    tag = "IDLE_NO_DONE"
                    if key not in recorded_idle_keys:
                        recorded_idle_keys.add(key)
                        record_supervisor_outcome(
                            cal_store,
                            evaluator_id=f"org_bus_supervisor:{slot or cid}",
                            raw_output="IDLE_NO_DONE",
                            confidence=0.8,
                            outcome=OutcomeLabel.FN,
                            metadata={"slot": slot, "conversation_id": cid, "done_state": done_state},
                        )
                    if key not in settled_keys:
                        settled_keys.add(key)
                        newly_settled.append((slot, cid, tag))
                    idle_no_done.append((slot, cid, done_state))
                else:
                    if done_state == "STALE_DONE" or done_state.startswith("INVALID_DONE"):
                        tag = done_state
                    elif background_task_busy:
                        tag = "bg_task_active"
                    elif swarm_busy:
                        tag = "swarm_active"
                    elif children_busy:
                        tag = "children_active"
                    elif waiting_parent:
                        tag = "waiting_parent"
                    else:
                        tag = "working"
                parts.append(f"{slot}:{st}/{tag}")

            # Reconcile any entries that flipped to DONE mid-RPC during a later entry's RPC.
            for e_fin in entries:
                k_fin = (e_fin["slot"], e_fin["conversation_id"])
                if done_by_key[k_fin][0] and k_fin not in settled_keys:
                    settled_keys.add(k_fin)
                    newly_settled.append((e_fin["slot"], e_fin["conversation_id"], "DONE"))
            idle_no_done = [item for item in idle_no_done if not done_by_key.get((item[0], item[1]), (False, ""))[0]]
            finished_count = len(settled_keys)

            line = " | ".join(parts)
            if line != last_line:
                print(f"[{elapsed:6.1f}s] {line}", flush=True)
                last_line = line

            def _build_wake_payload(settled_items: list[tuple[str, str, str]]) -> dict[str, Any]:
                outcomes: list[dict[str, Any]] = []
                for s_slot, s_cid, s_tag in settled_items:
                    dp = dp_by_key.get((s_slot, s_cid))
                    ddata = _read_json_dict_quiet(dp) if dp is not None else None
                    if ddata is not None:
                        cls = classify_terminal_status(ddata.get("status"), ddata)
                    else:
                        cls = classify_terminal_status("completed" if s_tag == "DONE" else "failed", None)
                    outcomes.append({
                        "slot": s_slot,
                        "conversation_id": s_cid,
                        "tag": s_tag,
                        "terminal_status": cls["terminal_status"],
                        "outcome_kind": cls["outcome_kind"],
                        "status_normalized_from": cls["status_normalized_from"],
                        "summary": cls["summary"],
                    })
                all_success = bool(outcomes) and all(o["outcome_kind"] == "success" for o in outcomes)
                return {
                    "all_success": all_success,
                    "outcomes": outcomes,
                }

            if args.wake_mode == "all" and finished_count == len(entries):
                _persist_watch_status("settled")
                if idle_no_done:
                    print(f"[WAKE_ALL_INCOMPLETE] Settled with idle_no_done={idle_no_done} all={newly_settled}", flush=True)
                    return 3
                wake_payload = _build_wake_payload(newly_settled)
                if wake_payload["all_success"]:
                    print(f"[WAKE_ALL_COMPLETE] All {len(entries)} conversations verified DONE: {newly_settled}", flush=True)
                else:
                    print(f"[WAKE_ALL_SETTLED] All {len(entries)} conversations settled (non-success outcomes present): {newly_settled}", flush=True)
                print(f"[WAKE_PAYLOAD] {json.dumps(wake_payload, sort_keys=True)}", flush=True)
                return 0
            if args.wake_mode == "any" and newly_settled:
                _persist_watch_status("settled")
                wake_payload = _build_wake_payload(newly_settled)
                print(f"[WAKE_ANY] Settled: {newly_settled}", flush=True)
                print(f"[WAKE_PAYLOAD] {json.dumps(wake_payload, sort_keys=True)}", flush=True)
                return 0
            if elapsed >= args.max_wait:
                record_supervisor_outcome(
                    cal_store,
                    evaluator_id="org_bus_supervisor:watch",
                    raw_output="TIMEOUT",
                    confidence=0.9,
                    outcome=OutcomeLabel.FN,
                    metadata={
                        "max_wait": args.max_wait,
                        "finished_count": finished_count,
                        "entry_count": len(entries),
                    },
                )
                print(f"[TIMEOUT] Reached max_wait={args.max_wait}s ({finished_count}/{len(entries)} settled)", flush=True)
                return 2
            if stalled_subtrees:
                for sevt in stalled_subtrees:
                    _emit(sevt)
                    print(f"[STALL_SUBTREE] {json.dumps(sevt['data'], sort_keys=True)}", flush=True)
                    record_supervisor_outcome(
                        cal_store,
                        evaluator_id=f"org_bus_supervisor:{sevt['slot'] or sevt['conversation_id']}",
                        raw_output=EVENT_STALL_SUBTREE,
                        confidence=0.95,
                        outcome=OutcomeLabel.TP,
                        metadata=dict(sevt["data"]),
                    )
                _persist_watch_status("stalled")
                print(f"[WAKE_STALL_SUBTREE] {json.dumps([s['data'] for s in stalled_subtrees], sort_keys=True)}", flush=True)
                return 4
            if heartbeat_sec > 0.0 and (now_t - last_heartbeat_ts) >= heartbeat_sec:
                hb_elapsed = now_t - t0
                print(f"[HEARTBEAT] elapsed={hb_elapsed:.1f}s watching={len(entries)}", flush=True)
                last_heartbeat_ts = now_t
            _sleep(args.interval)
    finally:
        if not terminal_status_persisted:
            _deregister_watch()


_ACTIVE_WATCH_STATUSES = ("active", "pending", "armed", "")


def _prune_dead_watches_map(
    watches_map: dict[str, Any],
    *,
    keep_watch_id: str = "",
    legacy_ttl_s: float = 1800.0,
    now_ts: float | None = None,
) -> bool:
    """Remove dead-PID or expired legacy active entries from watches_map in place."""
    ref_now = time.time() if now_ts is None else float(now_ts)
    stale_ids: list[str] = []
    for wid, rec in watches_map.items():
        if keep_watch_id and wid == keep_watch_id:
            continue
        if not isinstance(rec, dict):
            continue
        status = str(rec.get("status") or "").strip().lower()
        if status not in _ACTIVE_WATCH_STATUSES:
            continue
        if "pid" in rec:
            if not _is_pid_alive(rec.get("pid")):
                stale_ids.append(wid)
        else:
            ts = _parse_iso_utc_ts(rec.get("updated_utc") or rec.get("created_utc"))
            if ts is not None and (ref_now - ts) > legacy_ttl_s:
                stale_ids.append(wid)
    for wid in stale_ids:
        watches_map.pop(wid, None)
    return bool(stale_ids)


def restore_persisted_watches(
    watches_path: pathlib.Path | str | None = None,
    *,
    repo_root: pathlib.Path | str | None = None,
    owner_pid: int | None = None,
    lease_ttl_seconds: float = 120.0,
    send_fn: Callable[[str, str], Any] | None = None,
    inbox_dir: pathlib.Path | str | None = None,
    check_done_fn: Callable[..., tuple[bool, str]] | None = None,
    now_utc: float | None = None,
) -> dict[str, Any]:
    """Restore active watches from `.ops/bus_watches.json` after restart/interruption.

    Acquires a lock-protected ownership lease (`pid` + `heartbeat_utc`), checks child
    `DONE.json` terminal states, delivers durable wakeups to parked parent coordinators
    (via `send_fn` and/or `.ops/bus_inbox/` wake sentinel), and tracks `notified_children`
    to prevent duplicate notifications.
    """
    resolved_root = pathlib.Path(repo_root or ".").resolve()
    wpath = pathlib.Path(watches_path) if watches_path is not None else (resolved_root / ".ops" / "bus_watches.json")
    receipt: dict[str, Any] = {
        "watches_path": str(wpath),
        "restored": 0,
        "notified": 0,
        "skipped_leased": 0,
        "watches": [],
        "errors": [],
    }
    if not wpath.is_file():
        _emit_supervisor_decision_effect(
            module_name="watch",
            action="restore_persisted_watches",
            consumer_id="supervisor.watch_restore_consumer",
            activation_mechanism="fractalpus.supervisor.watch:restore_persisted_watches",
            effective=False,
            before={"watches_path": str(wpath)},
            after={"restored": 0, "reason": "missing_watches_file"},
            ops_dir=wpath.parent if wpath.parent.name == ".ops" else None,
        )
        return receipt

    pid = int(owner_pid if owner_pid is not None else os.getpid())
    now_ts = float(now_utc if now_utc is not None else time.time())
    done_checker = check_done_fn or _default_check_done_minimal
    resolved_inbox = pathlib.Path(inbox_dir) if inbox_dir is not None else (wpath.parent / "bus_inbox")

    with _card_file_lock(wpath):
        raw_data = _read_json_dict_quiet(wpath) or {}
        watches_map = raw_data.get("watches")
        if not isinstance(watches_map, dict):
            _emit_supervisor_decision_effect(
                module_name="watch",
                action="restore_persisted_watches",
                consumer_id="supervisor.watch_restore_consumer",
                activation_mechanism="fractalpus.supervisor.watch:restore_persisted_watches",
                effective=False,
                before={"watches_path": str(wpath)},
                after={"restored": 0, "reason": "invalid_watches_map"},
                ops_dir=wpath.parent if wpath.parent.name == ".ops" else None,
            )
            return receipt

        dirty = _prune_dead_watches_map(watches_map, now_ts=now_ts)
        for watch_id, watch_rec in watches_map.items():
            if not isinstance(watch_rec, dict):
                continue
            if str(watch_rec.get("status") or "").strip().lower() != "active":
                continue

            lease = watch_rec.get("lease")
            if isinstance(lease, dict):
                lease_pid = lease.get("pid")
                hb_ts = _parse_iso_utc_ts(lease.get("heartbeat_utc"))
                if (
                    lease_pid is not None
                    and int(lease_pid) != pid
                    and hb_ts is not None
                    and (now_ts - hb_ts) < float(lease_ttl_seconds)
                ):
                    receipt["skipped_leased"] += 1
                    continue

            watch_rec["lease"] = {
                "pid": pid,
                "heartbeat_utc": _utc_now_iso(),
            }
            dirty = True
            receipt["restored"] += 1

            entries: list[dict[str, Any]] = []
            manifest_raw = str(watch_rec.get("manifest_path") or "").strip()
            if manifest_raw:
                mpath = pathlib.Path(manifest_raw)
                if mpath.is_file():
                    mdata = _read_json_dict_quiet(mpath) or {}
                    for item in mdata.get("conversations", []):
                        if isinstance(item, dict):
                            entries.append(item)
            if not entries and isinstance(watch_rec.get("entries"), list):
                entries = [e for e in watch_rec["entries"] if isinstance(e, dict)]

            notified_set = set(str(x) for x in (watch_rec.get("notified_children") or []) if x)
            parent_cid = str(watch_rec.get("parent_cid") or "").strip()
            mode = str(watch_rec.get("mode") or "all").strip().lower()
            settled_count = 0
            newly_notified: list[str] = []

            for entry in entries:
                cid = str(entry.get("conversation_id") or "").strip()
                slot = str(entry.get("slot") or "").strip()
                raw_dp = str(entry.get("done_sentinel") or "").strip()
                if not raw_dp and entry.get("output_dir"):
                    raw_dp = str(pathlib.Path(entry["output_dir"]) / "DONE.json")
                if not raw_dp:
                    continue
                dp = pathlib.Path(raw_dp)
                try:
                    done_ok, _ = done_checker(dp, expected_cid=cid, expected_slot=slot)
                except Exception as exc:
                    receipt["errors"].append(f"{watch_id}:{cid}:check_done_failed:{exc}")
                    continue

                if not done_ok:
                    continue
                settled_count += 1
                child_key = cid or slot
                if child_key in notified_set:
                    continue

                ddata = _read_json_dict_quiet(dp) or {}
                cls = classify_terminal_status(ddata.get("status"), ddata)
                wake_payload = {
                    "watch_id": watch_id,
                    "parent_cid": parent_cid,
                    "slot": slot,
                    "conversation_id": cid,
                    "terminal_status": cls["terminal_status"],
                    "outcome_kind": cls["outcome_kind"],
                    "status_normalized_from": cls["status_normalized_from"],
                    "summary": cls["summary"],
                    "done_sentinel": str(dp),
                    "recovered_utc": _utc_now_iso(),
                }
                wake_msg = (
                    f"[WATCH_RECOVERY] watch={watch_id} slot={slot} cid={cid} "
                    f"status={cls['terminal_status']} outcome={cls['outcome_kind']} "
                    f"summary={cls['summary']}"
                )

                if parent_cid and send_fn is not None:
                    try:
                        send_fn(parent_cid, wake_msg)
                    except Exception as exc:
                        receipt["errors"].append(f"{watch_id}:{cid}:send_failed:{exc}")

                if parent_cid:
                    try:
                        parent_inbox = resolved_inbox / _safe_cid(parent_cid)
                        parent_inbox.mkdir(parents=True, exist_ok=True)
                        sentinel_path = parent_inbox / f"{_safe_cid(watch_id)}_{_safe_cid(child_key)}.json"
                        _atomic_write_json(sentinel_path, wake_payload)
                    except Exception as exc:
                        receipt["errors"].append(f"{watch_id}:{cid}:inbox_write_failed:{exc}")

                notified_set.add(child_key)
                newly_notified.append(child_key)
                receipt["notified"] += 1

            if newly_notified:
                watch_rec["notified_children"] = sorted(notified_set)
                dirty = True

            if entries and ((mode == "any" and settled_count > 0) or (settled_count >= len(entries))):
                watch_rec["status"] = "settled"
                watch_rec["updated_utc"] = _utc_now_iso()
                dirty = True

            receipt["watches"].append({
                "watch_id": watch_id,
                "status": watch_rec.get("status"),
                "settled_count": settled_count,
                "total_entries": len(entries),
                "newly_notified": newly_notified,
            })

        if dirty:
            _atomic_write_json(wpath, {"watches": watches_map})

    _emit_supervisor_decision_effect(
        module_name="watch",
        action="restore_persisted_watches",
        consumer_id="supervisor.watch_restore_consumer",
        activation_mechanism="fractalpus.supervisor.watch:restore_persisted_watches",
        effective=bool(receipt["restored"] > 0 or receipt["notified"] > 0),
        before={"watches_path": str(wpath)},
        after={
            "restored": receipt["restored"],
            "notified": receipt["notified"],
            "skipped_leased": receipt["skipped_leased"],
            "errors": len(receipt["errors"]),
        },
        receipt_id=f"watch_restore:{wpath.name}:{receipt['restored']}",
        ops_dir=wpath.parent if wpath.parent.name == ".ops" else None,
        crash_count=1 if receipt["errors"] else 0,
    )
    return receipt
