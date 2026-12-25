"""Portable multi-level full-conversation bus for Fractalpus (L0 -> L1 -> L2 & Shift Rotations).

Zero hardcoded project IDs or repository paths!
Spawns REAL top-level interactive Antigravity conversations via `ConversationService/CreateConversation`
(capable of running their own `/swarm` boards and subagents, pinned strictly to configured models
with banned-model enforcement), watches them reactively at zero LLM token cost, validates
shift-handoff / DONE sentinels, and retires completed conversations cleanly.

Project ID resolution order (fail-closed if none found):
  1. Explicit `--project-id` CLI argument
  2. `ANTIGRAVITY_PROJECT_ID` environment variable
  3. `config_loader` (`.ops/fractalpus.json` or legacy `.ops/ORG_CONFIG.json`) -> `antigravity_project_id`
  4. Manifest `project_id` (for `launch` / `watch`)
"""
from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import copy
import difflib
import importlib
import importlib.util
import json
import math
import os
import pathlib
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Iterator, Mapping

_THIS_DIR = pathlib.Path(__file__).resolve().parent


try:
    from scripts._sibling_loader import load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module
    except ImportError:
        _loader_mod = sys.modules.get("_sibling_loader")
        if _loader_mod is None:
            _loader_path = _THIS_DIR / "_sibling_loader.py"
            _loader_spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
            if _loader_spec is None or _loader_spec.loader is None:
                raise ImportError(f"Cannot load _sibling_loader from {_loader_path}")
            _loader_mod = importlib.util.module_from_spec(_loader_spec)
            sys.modules["_sibling_loader"] = _loader_mod
            try:
                _loader_spec.loader.exec_module(_loader_mod)
            except BaseException:
                sys.modules.pop("_sibling_loader", None)
                raise
        load_sibling_module = _loader_mod.load_sibling_module


def _load_sibling_module(name: str) -> Any:
    qualified = name if name.startswith("scripts.") else f"scripts.{name}"
    bare = name.split(".", 1)[1] if name.startswith("scripts.") else name
    for key in (bare, qualified):
        existing = sys.modules.get(key)
        if existing is not None:
            sys.modules.setdefault(bare, existing)
            sys.modules.setdefault(qualified, existing)
            return existing
    mod: Any | None = None
    for candidate in (bare, qualified):
        try:
            mod = importlib.import_module(candidate)
            break
        except ImportError:
            pass
    if mod is None:
        mod = load_sibling_module(bare, base_dir=_THIS_DIR)
    sys.modules.setdefault(bare, mod)
    sys.modules.setdefault(qualified, mod)
    return mod

try:
    from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError
except Exception:
    BudgetLedger = None  # type: ignore[assignment]
    InsufficientBudgetError = None  # type: ignore[assignment]

try:
    from fractalpus.stigmergic_bus_bridge import (
        BridgeLaunchResult,
        StigmergicBusBridge,
    )
except Exception:
    BridgeLaunchResult = None  # type: ignore[assignment]
    StigmergicBusBridge = None  # type: ignore[assignment]

try:
    from fractalpus.stigmergic_bus_bridge import LeakageError as _BridgeLeakageError
except Exception:
    _BridgeLeakageError = None  # type: ignore[assignment]

try:
    from fractalpus.auto_transmission import select_transmission_gear_and_model
except Exception:
    select_transmission_gear_and_model = None  # type: ignore[assignment]

try:
    from fractalpus import disk_guard as _disk_guard
except Exception:
    try:
        _dg_existing = sys.modules.get("fractalpus.disk_guard")
        if _dg_existing is not None:
            _disk_guard = _dg_existing
        else:
            _dg_path = _THIS_DIR.parent / "fractalpus" / "disk_guard.py"
            _dg_spec = (
                importlib.util.spec_from_file_location("fractalpus.disk_guard", _dg_path)
                if _dg_path.is_file()
                else None
            )
            if _dg_spec is not None and _dg_spec.loader is not None:
                _dg_mod = importlib.util.module_from_spec(_dg_spec)
                sys.modules["fractalpus.disk_guard"] = _dg_mod
                try:
                    _dg_spec.loader.exec_module(_dg_mod)
                except BaseException:
                    sys.modules.pop("fractalpus.disk_guard", None)
                    raise
                _disk_guard = _dg_mod
            else:
                _disk_guard = None  # type: ignore[assignment]
    except Exception:
        _disk_guard = None  # type: ignore[assignment]


def _is_budget_or_leakage_error(exc: BaseException) -> bool:
    if InsufficientBudgetError is not None and isinstance(exc, InsufficientBudgetError):
        return True
    if _BridgeLeakageError is not None and isinstance(exc, _BridgeLeakageError):
        return True
    return type(exc).__name__ in ("InsufficientBudgetError", "LeakageError")


def _make_stigmergic_bridge(
    ops_dir: pathlib.Path | str | None,
    *,
    repo_id: str = "fractalpus",
    use_jev: bool = True,
) -> Any | None:
    if StigmergicBusBridge is None:
        return None
    target_ops = pathlib.Path(ops_dir) if ops_dir is not None else (pathlib.Path.cwd() / ".ops")
    try:
        return StigmergicBusBridge(
            target_ops,
            repo_id=repo_id or "fractalpus",
            enabled=True,
            use_jev=bool(use_jev),
            telemetry_path=None,
        )
    except Exception as exc:
        print(f"[stigmergic-bridge] warn: init failed ({exc})", file=sys.stderr, flush=True)
        return None


try:
    from fractalpus.routing_economy import (
        RoutingDecisionReceiptV1,
        RoutingEconomy,
        TierOutcomeLedgerEntryV1,
        emit_routing_decision_receipt,
        emit_tier_outcome_entry,
    )
except Exception:
    RoutingDecisionReceiptV1 = None  # type: ignore[assignment]
    RoutingEconomy = None  # type: ignore[assignment]
    TierOutcomeLedgerEntryV1 = None  # type: ignore[assignment]
    emit_routing_decision_receipt = None  # type: ignore[assignment]
    emit_tier_outcome_entry = None  # type: ignore[assignment]

try:
    from scripts.gear_shifting import (
        AdaptiveGearController,
        CoDelQueueDetector,
        aimd_concurrency_step,
        resolve_gear,
        usl_n_peak,
    )
except Exception:
    try:
        from gear_shifting import (  # type: ignore[import-not-found]
            AdaptiveGearController,
            CoDelQueueDetector,
            aimd_concurrency_step,
            resolve_gear,
            usl_n_peak,
        )
    except Exception:
        AdaptiveGearController = None  # type: ignore[assignment]
        CoDelQueueDetector = None  # type: ignore[assignment]
        aimd_concurrency_step = None  # type: ignore[assignment]
        resolve_gear = None  # type: ignore[assignment]
        usl_n_peak = None  # type: ignore[assignment]

try:
    from fractalpus.specialization_selector import (
        DEFAULT_STORE_DIR as SPECIALIZATION_DEFAULT_STORE_DIR,
        RoleOutcomeEventV1,
        SelectionReceiptV1,
        SpecializationStore,
        select_specialist,
    )
except Exception:
    SPECIALIZATION_DEFAULT_STORE_DIR = pathlib.Path(".ops") / "specialization"  # type: ignore[assignment]
    RoleOutcomeEventV1 = None  # type: ignore[assignment]
    SelectionReceiptV1 = None  # type: ignore[assignment]
    SpecializationStore = None  # type: ignore[assignment]
    select_specialist = None  # type: ignore[assignment]

try:
    from fractalpus.shift_capsule import (
        MAX_CAPSULE_CHARS,
        ShiftCapsuleV1,
        build_shift_capsule,
        load_shift_capsule,
        render_capsule_injection,
        save_shift_capsule,
        verify_shift_capsule,
    )
except Exception:
    MAX_CAPSULE_CHARS = 2400  # type: ignore[assignment]
    ShiftCapsuleV1 = None  # type: ignore[assignment]
    build_shift_capsule = None  # type: ignore[assignment]
    load_shift_capsule = None  # type: ignore[assignment]
    render_capsule_injection = None  # type: ignore[assignment]
    save_shift_capsule = None  # type: ignore[assignment]
    verify_shift_capsule = None  # type: ignore[assignment]

try:
    from fractalpus.infra.resilience import (
        CircuitConfig,
        CircuitOpenError,
        CircuitRegistry,
        ErrorClass,
        classify_error,
    )
except Exception:
    CircuitConfig = None  # type: ignore[assignment]
    CircuitOpenError = None  # type: ignore[assignment]
    CircuitRegistry = None  # type: ignore[assignment]
    ErrorClass = None  # type: ignore[assignment]
    classify_error = None  # type: ignore[assignment]

try:
    from scripts.memory_rollup import (
        append_episode as _mr_append_episode,
        compact_incremental as _mr_compact_incremental,
        recall_budgeted as _mr_recall_budgeted,
    )
except Exception:
    try:
        from memory_rollup import (  # type: ignore[import-not-found]
            append_episode as _mr_append_episode,
            compact_incremental as _mr_compact_incremental,
            recall_budgeted as _mr_recall_budgeted,
        )
    except Exception:
        _mr_append_episode = None  # type: ignore[assignment]
        _mr_compact_incremental = None  # type: ignore[assignment]
        _mr_recall_budgeted = None  # type: ignore[assignment]

try:
    from scripts.blind_excerpt import create_blind_excerpt as _be_create_blind_excerpt
except Exception:
    try:
        from blind_excerpt import create_blind_excerpt as _be_create_blind_excerpt  # type: ignore[import-not-found]
    except Exception:
        _be_create_blind_excerpt = None  # type: ignore[assignment]

try:
    from fractalpus.bus_io import (
        BusUserError,
        atomic_write_json as _bus_atomic_write_json,
        file_lock as _bus_file_lock,
        has_active_background_task as _has_active_background_task,
    )
except Exception:
    class BusUserError(ValueError):  # type: ignore[no-redef]
        def __init__(self, message: str, *, exit_code: int = 2, hint: str = "") -> None:
            super().__init__(message)
            self.exit_code = exit_code
            self.hint = hint

    _bus_atomic_write_json = None  # type: ignore[assignment]
    _bus_file_lock = None  # type: ignore[assignment]
    _has_active_background_task = None  # type: ignore[assignment]

try:
    from fractalpus.bus_parallel import (
        RpcResult,
        parallel_fetch_status,
        parallel_map_rpc,
        parallel_retire_tree,
    )
except Exception:
    RpcResult = None  # type: ignore[assignment]
    parallel_fetch_status = None  # type: ignore[assignment]
    parallel_map_rpc = None  # type: ignore[assignment]
    parallel_retire_tree = None  # type: ignore[assignment]

try:
    from fractalpus import worktree_ops
except Exception:
    worktree_ops = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.consult import enrich_launch_brief as _rsi_enrich_launch_brief
except Exception:
    _rsi_enrich_launch_brief = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.adapter import on_retire_closeout as _rsi_on_retire_closeout
except Exception:
    _rsi_on_retire_closeout = None  # type: ignore[assignment]


def _enrich_brief_with_rsi(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None,
    slot: str,
    level: str,
    role: str,
    owned_globs: list[str] | tuple[str, ...],
    tags: list[str] | tuple[str, ...],
    brief_text: str,
    wave_id: str | None = None,
) -> str:
    """Fail-open Trigger A enrichment via fractalpus.rsi.consult.enrich_launch_brief (<= 900c)."""
    if _rsi_enrich_launch_brief is None:
        return brief_text
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    if not target_ops.exists():
        return brief_text
    try:
        return _rsi_enrich_launch_brief(
            repo_root=repo_root,
            ops_dir=target_ops,
            slot=slot,
            level=level,
            role=role,
            owned_globs=owned_globs,
            tags=tags,
            brief_text=brief_text,
            wave_id=wave_id,
        )
    except Exception:
        return brief_text


def _emit_launch_routing_receipt(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    slot: str = "",
    level: str = "",
    role: str = "",
    model: str = "",
    active_gear: str = "cruise",
    tags: list[str] | tuple[str, ...] = (),
    policy_mode: str = "shadow",
    policy_version: str = "v3.0.0",
    reason_codes: list[str] | None = None,
    jev_signals: dict[str, Any] | None = None,
    candidates: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Fail-open emit RoutingDecisionReceiptV1 to <ops_dir>/routing_ledger.jsonl."""
    if RoutingDecisionReceiptV1 is None or emit_routing_decision_receipt is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        receipt = RoutingDecisionReceiptV1(
            schema_version="1.0",
            receipt_id=f"rdr-{uuid.uuid4().hex[:16]}",
            policy_version=policy_version,
            policy_mode=policy_mode,
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            input_features={
                "slot": str(slot or ""),
                "level": str(level or ""),
                "role": str(role or ""),
                "tags": [str(t) for t in tags if str(t).strip()],
            },
            active_gear=str(active_gear or "cruise"),
            jev_signals=dict(jev_signals or {}),
            candidates=list(candidates or []),
            selected={
                "model": str(model or ""),
                "level": str(level or ""),
                "role": str(role or ""),
                "external_peer_sniper": False,
            },
            reason_codes=list(reason_codes or ["route_model_for_role"]),
            peer_sniper_enabled=False,
        )
        ledger_path = ops_dir / "routing_ledger.jsonl"
        return emit_routing_decision_receipt(ledger_path, receipt)
    except Exception:
        return None


def _emit_retire_tier_outcome(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    budget_reservation_id: str = "",
    receipt_id: str = "",
    model: str = "",
    level: str = "",
    role: str = "",
    active_gear: str = "cruise",
    passed: bool = True,
    actual_usd: float = 0.0,
    wall_seconds: float = 0.0,
    context_vector: tuple[float, ...] = (),
) -> dict[str, Any] | None:
    """Fail-open emit TierOutcomeLedgerEntryV1 to <ops_dir>/tier_outcomes.jsonl."""
    if TierOutcomeLedgerEntryV1 is None or emit_tier_outcome_entry is None:
        return None
    if ops_dir is None or not ops_dir.exists():
        return None
    try:
        usd_val = float(actual_usd) if actual_usd is not None else 0.0
        entry = TierOutcomeLedgerEntryV1(
            schema_version="1.0",
            entry_id=f"toe-{uuid.uuid4().hex[:16]}",
            receipt_id=str(receipt_id or ""),
            conversation_id=str(conversation_id or ""),
            budget_reservation_id=str(budget_reservation_id or ""),
            active_gear=str(active_gear or "cruise"),
            model=str(model or ""),
            level=str(level or ""),
            role=str(role or ""),
            first_pass_ci=bool(passed),
            merged=bool(passed),
            rolled_back=not bool(passed),
            wall_seconds=float(wall_seconds or 0.0),
            actual_usd=usd_val,
            cost_per_merged_pr_usd=usd_val if passed else 0.0,
            context_vector=tuple(float(v) for v in context_vector),
            reward_scalar=1.0 if passed else 0.0,
        )
        outcomes_path = ops_dir / "tier_outcomes.jsonl"
        return emit_tier_outcome_entry(outcomes_path, entry)
    except Exception:
        return None


def _record_launch_specialization(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    task_text: str,
    task_family: str,
    level: str,
    role: str,
    tags: list[str] | tuple[str, ...] = (),
    delivered_prompt_sha256: str = "",
    use_jev: bool = True,
) -> dict[str, str]:
    """Fail-open specialization selection + receipt recording on launch."""
    if select_specialist is None or SpecializationStore is None:
        return {}
    if ops_dir is None or not ops_dir.exists():
        return {}
    try:
        store = SpecializationStore(ops_dir / "specialization")
        try:
            scorecards = store.load_scorecards()
        except Exception:
            scorecards = None
        candidates = [
            {
                "role": normalize_composable_role(role),
                "task_families": [task_family] if task_family else [],
                "tags": [str(t) for t in tags if str(t).strip()],
                "prompt_sha256": delivered_prompt_sha256,
            }
        ]
        if normalize_composable_role(role) != "coordinator":
            candidates.append(
                {
                    "role": "coordinator",
                    "task_families": [],
                    "tags": ["generalist", "coordinator"],
                    "prompt_sha256": "",
                }
            )
        receipt = select_specialist(
            task_text=str(task_text or "")[:1200],
            task_family=str(task_family or "general"),
            candidates=candidates,
            scorecards=scorecards,
            task_tags=tuple(str(t) for t in tags if str(t).strip()),
            conversation_id=str(conversation_id or ""),
            level=str(level or "L3"),
            generalist_role=normalize_composable_role(role) or "coordinator",
            use_jev=bool(use_jev),
            delivered_prompt_sha256=delivered_prompt_sha256,
        )
        if SelectionReceiptV1 is not None and not isinstance(receipt, SelectionReceiptV1):
            return {}
        store.record_selection_receipt(receipt)
        return {
            "selection_receipt_id": str(receipt.receipt_id),
            "outcome_link_id": str(receipt.outcome_link_id),
            "selection_chosen_role": str(receipt.chosen_role),
        }
    except Exception:
        return {}


def _record_role_outcome_event(
    *,
    ops_dir: pathlib.Path | None,
    conversation_id: str,
    role_id: str,
    task_family: str = "general",
    outcome_link_id: str = "",
    receipt_id: str = "",
    prompt_sha256: str = "",
    verified_pass: bool = False,
    first_pass_merge: bool = False,
    ci_passed: bool = False,
    independent_verifier_passed: bool = False,
    token_cost_usd: float = 0.0,
    latency_sec: float = 0.0,
) -> bool:
    """Fail-open RoleOutcomeEventV1 ingestion into SpecializationStore."""
    if RoleOutcomeEventV1 is None or SpecializationStore is None:
        return False
    if ops_dir is None or not ops_dir.exists():
        return False
    try:
        store = SpecializationStore(ops_dir / "specialization")
        event = RoleOutcomeEventV1(
            schema_version="1.0",
            event_id=f"roe-{uuid.uuid4().hex[:16]}",
            outcome_link_id=str(outcome_link_id or ""),
            receipt_id=str(receipt_id or ""),
            conversation_id=str(conversation_id or ""),
            role_id=normalize_composable_role(role_id or "coordinator"),
            prompt_sha256=str(prompt_sha256 or ""),
            task_family=str(task_family or "general"),
            verified_pass=bool(verified_pass),
            first_pass_merge=bool(first_pass_merge),
            ci_passed=bool(ci_passed),
            independent_verifier_passed=bool(independent_verifier_passed),
            token_cost_usd=float(token_cost_usd or 0.0),
            latency_sec=float(latency_sec or 0.0),
            recorded_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        store.ingest_outcome_event(event)
        return True
    except Exception:
        return False


def _is_overlay_record_expired(rec: Mapping[str, Any], now_utc: datetime) -> bool:
    raw_exp = rec.get("expiry_utc")
    if not isinstance(raw_exp, str) or not raw_exp.strip():
        return False
    exp_text = raw_exp.strip()
    if exp_text.endswith("Z"):
        exp_text = exp_text[:-1] + "+00:00"
    try:
        exp_dt = datetime.fromisoformat(exp_text)
        if exp_dt.tzinfo is None:
            exp_dt = exp_dt.replace(tzinfo=timezone.utc)
        return exp_dt <= now_utc
    except ValueError:
        return True


def _overlay_record_to_pcp_dict(
    rec: Mapping[str, Any],
    fallback_role: str,
) -> tuple[dict[str, Any], str] | None:
    instructions = rec.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return None
    raw_affinity = str(rec.get("base_role_affinity") or rec.get("role") or fallback_role or "").strip()
    core_role = _map_role_for_pcp_engine(raw_affinity or fallback_role)
    raw_tags = rec.get("tags") or rec.get("applicability_task_families") or ()
    if isinstance(raw_tags, str):
        tag_list = [raw_tags.strip()] if raw_tags.strip() else []
    elif isinstance(raw_tags, (list, tuple, set, frozenset)):
        tag_list = [str(t).strip() for t in raw_tags if str(t).strip()]
    else:
        tag_list = []
    overlay_dict: dict[str, Any] = {
        "role": core_role,
        "instructions": str(instructions),
        "version": str(rec.get("version") or "1.0"),
        "tags": tag_list,
    }
    mc = rec.get("max_chars")
    if isinstance(mc, int) and not isinstance(mc, bool) and mc > 0:
        overlay_dict["max_chars"] = mc
    oid = str(rec.get("overlay_id") or "").strip()
    return overlay_dict, oid


def _resolve_auto_specialist_overlay(
    *,
    ops_dir: pathlib.Path | None,
    role: str,
    task_family: str = "",
    tags: list[str] | tuple[str, ...] = (),
    explicit_overlay: Any = None,
    spec_info: Mapping[str, Any] | None = None,
    disabled: bool = False,
) -> tuple[Any, str]:
    """Fail-open resolution of promoted ACTIVE specialist overlay for PCP injection."""
    if explicit_overlay is not None:
        oid = str(explicit_overlay.get("overlay_id", "")) if isinstance(explicit_overlay, dict) else ""
        return explicit_overlay, oid
    if disabled or os.environ.get("FRACTALPUS_DISABLE_AUTO_OVERLAY", "").strip() == "1":
        return None, ""
    try:
        if isinstance(spec_info, Mapping):
            direct_ov = spec_info.get("overlay")
            if isinstance(direct_ov, Mapping):
                converted = _overlay_record_to_pcp_dict(direct_ov, role)
                if converted is not None:
                    return converted

        latest_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
        if ops_dir is not None:
            overlays_path = pathlib.Path(ops_dir) / "specialization" / "overlays.jsonl"
            if overlays_path.is_file():
                with overlays_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for idx, raw_line in enumerate(fh):
                        line = raw_line.strip()
                        if not line:
                            continue
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if not isinstance(rec, dict):
                            continue
                        rec_oid = str(rec.get("overlay_id") or "").strip()
                        key = rec_oid if rec_oid else f"__anon_{idx}"
                        latest_by_id[key] = (idx, rec)

        if not latest_by_id:
            return None, ""

        now_utc = datetime.now(timezone.utc)
        active_by_id: dict[str, tuple[int, dict[str, Any]]] = {}
        for key, (idx, rec) in latest_by_id.items():
            if str(rec.get("state", "")).strip().upper() != "ACTIVE":
                continue
            if _is_overlay_record_expired(rec, now_utc):
                continue
            instructions = rec.get("instructions")
            if not isinstance(instructions, str) or not instructions.strip():
                continue
            active_by_id[key] = (idx, rec)

        if not active_by_id:
            return None, ""

        if isinstance(spec_info, Mapping):
            chosen_candidates: list[str] = []
            single_chosen = str(spec_info.get("chosen_overlay_id") or "").strip()
            if single_chosen:
                chosen_candidates.append(single_chosen)
            raw_chosen_ids = spec_info.get("chosen_overlay_ids")
            if isinstance(raw_chosen_ids, (list, tuple)):
                for item in raw_chosen_ids:
                    cid_s = str(item or "").strip()
                    if cid_s and cid_s not in chosen_candidates:
                        chosen_candidates.append(cid_s)
            for chosen_id in chosen_candidates:
                matched = active_by_id.get(chosen_id)
                if matched is not None:
                    converted = _overlay_record_to_pcp_dict(matched[1], role)
                    if converted is not None:
                        return converted

        norm_role = normalize_composable_role(role)
        core_target_role = _map_role_for_pcp_engine(role)
        tf_norm = str(task_family or "").strip().lower()
        tag_set = {str(t).strip().lower() for t in (tags or ()) if str(t).strip()}

        best_score: tuple[int, int, int] | None = None
        best_rec: dict[str, Any] | None = None
        for idx, rec in active_by_id.values():
            rec_role_raw = str(rec.get("base_role_affinity") or rec.get("role") or "").strip()
            if not rec_role_raw:
                continue
            rec_norm = normalize_composable_role(rec_role_raw)
            rec_core = _map_role_for_pcp_engine(rec_role_raw)
            if rec_norm != norm_role and rec_core != core_target_role:
                continue
            raw_fams = rec.get("applicability_task_families") or ()
            if isinstance(raw_fams, str):
                raw_fams = (raw_fams,)
            fam_set = (
                {str(f).strip().lower() for f in raw_fams if str(f).strip()}
                if isinstance(raw_fams, (list, tuple, set, frozenset))
                else set()
            )
            family_match = bool(tf_norm and tf_norm in fam_set)
            tag_match = bool(tag_set and (fam_set & tag_set))
            match_tier = 2 if family_match else (1 if tag_match else 0)
            exact_role_bonus = 1 if rec_norm == norm_role else 0
            score = (match_tier, exact_role_bonus, idx)
            if best_score is None or score > best_score:
                best_score = score
                best_rec = rec

        if best_rec is None:
            return None, ""
        converted = _overlay_record_to_pcp_dict(best_rec, role)
        return converted if converted is not None else (None, "")
    except Exception:
        return None, ""


def _render_launch_pcp_hashes(
    *,
    card: dict[str, Any],
    workspace_root: pathlib.Path | None = None,
    overlay: Any = None,
) -> dict[str, str]:
    """Fail-open compute delivered prompt_sha256 & optional overlay_receipt_sha256 via pcp_engine.render_pcp."""
    render_fn = getattr(pcp_engine, "render_pcp", None)
    if not callable(render_fn):
        return {}
    rendered: Any = None
    try:
        rendered = render_fn(
            card=card,
            card_source="launch",
            workspace_root=workspace_root,
            overlay=overlay,
        )
    except Exception:
        if overlay is not None:
            try:
                rendered = render_fn(
                    card=card,
                    card_source="launch",
                    workspace_root=workspace_root,
                    overlay=None,
                )
            except Exception:
                return {}
        else:
            return {}
    if not isinstance(rendered, dict):
        return {}
    out: dict[str, str] = {}
    psha = str(rendered.get("prompt_sha256") or "").strip()
    if psha:
        out["prompt_sha256"] = psha
    osha = str(rendered.get("overlay_receipt_sha256") or "").strip()
    if osha:
        out["overlay_receipt_sha256"] = osha
    return out


def _build_and_save_shift_capsule(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None,
    scope_id: str,
    wave_id: str = "",
    covered_files: list[str] | tuple[str, ...] = (),
    invariants: list[dict[str, Any]] | None = None,
    verified_receipts: list[dict[str, Any]] | None = None,
    blackboard_pointers: list[str] | None = None,
    memory_query: str = "",
) -> dict[str, Any]:
    """Fail-open build, verify, persist, and render a bounded ShiftCapsuleV1 (<= MAX_CAPSULE_CHARS)."""
    if build_shift_capsule is None or save_shift_capsule is None or verify_shift_capsule is None:
        return {}
    if ops_dir is None:
        return {}
    try:
        base_dir = repo_root if repo_root is not None else pathlib.Path.cwd()
        existing_covered: list[str] = []
        for raw in covered_files or ():
            p = pathlib.Path(str(raw))
            cand = p if p.is_absolute() else (base_dir / p)
            if cand.is_file():
                existing_covered.append(str(raw))
        inv_list = list(invariants or [])
        if memory_query:
            recalled = recall_shift_memory(scope_id, memory_query, max_chars=700, limit=5, base_dir=ops_dir / "memory_rollups")
            for item in recalled:
                summary = str(item.get("summary") or item.get("text") or "").strip()
                if summary:
                    inv_list.append({"text": summary[:220], "depends_on": []})
        cap = build_shift_capsule(
            scope_id=str(scope_id or "shift"),
            wave_id=str(wave_id or "wave"),
            git_head_sha="HEAD",
            covered_files=existing_covered,
            base_dir=base_dir,
            verified_receipts=list(verified_receipts or ()),
            invariants=inv_list,
            blackboard_pointers=list(blackboard_pointers or ()),
            max_chars=int(MAX_CAPSULE_CHARS),
        )
        verified = verify_shift_capsule(cap, base_dir=base_dir)
        cap_dir = ops_dir / "capsules"
        cap_dir.mkdir(parents=True, exist_ok=True)
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        cap_path = cap_dir / f"{safe_scope}.json"
        save_shift_capsule(cap_path, verified)
        injection = ""
        if render_capsule_injection is not None:
            injection = render_capsule_injection(verified, max_chars=int(MAX_CAPSULE_CHARS))
        return {
            "capsule_path": str(cap_path),
            "capsule_id": verified.capsule_id,
            "freshness_status": verified.freshness_status,
            "injection": injection,
        }
    except Exception:
        return {}


def _load_verified_capsule_injection(
    *,
    ops_dir: pathlib.Path | None,
    repo_root: pathlib.Path | None,
    scope_id: str,
) -> str:
    """Fail-open load, verify, and render a persisted ShiftCapsuleV1 injection string."""
    if load_shift_capsule is None or verify_shift_capsule is None or render_capsule_injection is None:
        return ""
    if ops_dir is None or not ops_dir.exists() or not scope_id:
        return ""
    try:
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        cap_path = ops_dir / "capsules" / f"{safe_scope}.json"
        if not cap_path.is_file():
            return ""
        loaded = load_shift_capsule(cap_path)
        verified = verify_shift_capsule(loaded, base_dir=repo_root or pathlib.Path.cwd())
        if verified.freshness_status == "tampered":
            return ""
        return render_capsule_injection(verified, max_chars=int(MAX_CAPSULE_CHARS))
    except Exception:
        return ""


def _resolve_retire_card_metadata(
    cid: str,
    *,
    shifts_dir: pathlib.Path | None = None,
    repo_root: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Best-effort shift card lookup for retire settlement/telemetry hooks."""
    if not cid:
        return {}
    try:
        cards = _load_shift_cards_map(shifts_dir, repo_root=repo_root)
        return _safe_dict(cards.get(cid))
    except Exception:
        return {}


def _run_post_retire_hooks(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    wave_id: str | None = None,
    retired_cids: list[str] | None = None,
    slot: str = "",
    dry_run: bool = False,
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Shared Trigger B post-retire hook called across ALL cmd_retire execution paths.

    Fail-open: never breaks retirement if .ops/ is absent or a hook fails.
    Owns BudgetLedger settlement (Fix D3), TierOutcomeLedgerEntryV1 emission,
    and RoleOutcomeEventV1 recording across single, --manifest, and --all-completed modes.
    """
    if dry_run:
        return {"ok": True, "skipped": "dry_run"}
    target_ops = ops_dir if ops_dir is not None else (repo_root / ".ops")
    ctx = dict(context or {})
    cids = [str(c).strip() for c in (retired_cids or ()) if str(c).strip()]
    rollback_flag = bool(ctx.get("rollback_budget", False))
    actual_usd_arg = ctx.get("actual_usd", None)
    passed_flag = not rollback_flag
    explicit_res_id = str(ctx.get("reservation_id") or "").strip()
    shifts_dir_hint: pathlib.Path | None = None
    raw_sdir = str(ctx.get("shifts_dir") or "").strip()
    if raw_sdir:
        shifts_dir_hint = pathlib.Path(raw_sdir)

    result: dict[str, Any] = {
        "ok": True,
        "ops_dir": str(target_ops),
        "wave_id": wave_id,
        "retired_count": len(cids),
        "slot": slot,
        "budget_settled": [],
        "tier_outcomes_emitted": 0,
        "role_outcomes_emitted": 0,
    }

    if target_ops.exists() and _rsi_on_retire_closeout is not None:
        try:
            result["rsi"] = _rsi_on_retire_closeout(
                repo_root=repo_root,
                ops_dir=target_ops,
                wave_id=wave_id,
            )
        except Exception as exc:
            result["ok"] = False
            result["rsi_error"] = f"{type(exc).__name__}: {exc}"

    budget_ledger = None
    if target_ops.exists():
        try:
            budget_ledger = get_budget_ledger(target_ops)
        except Exception:
            budget_ledger = None
    settled_ids: list[str] = []
    seen_res_ids: set[str] = set()
    try:
        for cid in cids:
            card = _resolve_retire_card_metadata(cid, shifts_dir=shifts_dir_hint, repo_root=repo_root)
            res_id = str(card.get("budget_reservation_id") or "").strip()
            if not res_id and len(cids) == 1 and explicit_res_id:
                res_id = explicit_res_id
            if budget_ledger is not None and res_id and res_id not in seen_res_ids:
                seen_res_ids.add(res_id)
                try:
                    budget_finalize_launch(
                        budget_ledger,
                        res_id,
                        ok=passed_flag,
                        actual_usd=actual_usd_arg,
                        reason="retired" if rollback_flag else "",
                    )
                    settled_ids.append(res_id)
                except Exception:
                    pass
            role_val = str(card.get("composable_role") or card.get("role") or ctx.get("role") or "coordinator").strip()
            level_val = str(card.get("level") or ctx.get("level") or "L2").strip()
            model_val = str(card.get("model") or card.get("effective_model_arg") or ctx.get("model") or "").strip()
            gear_val = str(card.get("active_gear") or ctx.get("active_gear") or "cruise").strip()
            usd_val = float(actual_usd_arg) if (actual_usd_arg is not None and len(cids) == 1) else 0.0
            toe = _emit_retire_tier_outcome(
                ops_dir=target_ops,
                conversation_id=cid,
                budget_reservation_id=res_id,
                receipt_id=str(card.get("routing_receipt_id") or ""),
                model=model_val,
                level=level_val,
                role=role_val,
                active_gear=gear_val,
                passed=passed_flag,
                actual_usd=usd_val,
            )
            if toe is not None:
                result["tier_outcomes_emitted"] += 1
            if _record_role_outcome_event(
                ops_dir=target_ops,
                conversation_id=cid,
                role_id=role_val,
                task_family=str(card.get("task_family") or wave_id or "general"),
                outcome_link_id=str(card.get("outcome_link_id") or ""),
                receipt_id=str(card.get("selection_receipt_id") or ""),
                prompt_sha256=str(card.get("prompt_sha256") or ""),
                verified_pass=passed_flag,
                first_pass_merge=passed_flag,
                ci_passed=passed_flag,
                independent_verifier_passed=passed_flag,
                token_cost_usd=usd_val,
            ):
                result["role_outcomes_emitted"] += 1
        if budget_ledger is not None:
            if explicit_res_id and explicit_res_id not in seen_res_ids and not cids:
                try:
                    budget_finalize_launch(
                        budget_ledger,
                        explicit_res_id,
                        ok=passed_flag,
                        actual_usd=actual_usd_arg,
                        reason="retired" if rollback_flag else "",
                    )
                    settled_ids.append(explicit_res_id)
                except Exception:
                    pass
            try:
                budget_ledger.reap_expired()
            except Exception:
                pass
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass
    result["budget_settled"] = settled_ids
    return result


config_loader = _load_sibling_module("config_loader")  # noqa: E402
pcp_engine = _load_sibling_module("pcp_engine")  # noqa: E402
gh_board = _load_sibling_module("gh_board")  # noqa: E402
graveyard_graph = _load_sibling_module("graveyard_graph")  # noqa: E402
from graveyard_graph import (  # noqa: E402
    BLACKBOARD_TYPED_SCHEMAS,
    LEGACY_BLACKBOARD_KINDS,
    TYPED_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_KINDS,
    VALID_BLACKBOARD_STATUSES,
    VALID_GRAVEYARD_TRUST_TIERS,
    _BLACKBOARD_SEQ_LOCK,
    _assert_within_dir,
    _atomic_write_text,
    _blackboard_sort_key,
    _canonical_path,
    _find_blackboard_entry_file,
    _has_graveyard_receipt,
    _next_blackboard_stamp,
    _parse_iso_utc,
    _sanitize_scope_segment,
    _strip_win_extended_prefix,
    _utc_now_iso,
    _validate_blackboard_payload,
    _validate_blackboard_primitive,
    blackboard_clear,
    blackboard_read,
    blackboard_supersede,
    cmd_board_clear,
    cmd_board_post,
    cmd_board_read,
    format_scars_for_launch,
    query_active_scars,
    record_graveyard_scar,
    resolve_blackboard_dir,
    resolve_graveyard_path,
    supersede_graveyard_scar,
)
org_bus_supervisor = _load_sibling_module("org_bus_supervisor")  # noqa: E402
from org_bus_supervisor import (  # noqa: E402
    _DEAD_CONV_STATES,
    _STEPS_REASON_RE,
    _TELEMETRY_BOOL_KEYS,
    _TELEMETRY_INT_KEYS,
    _add_telemetry_cli_args,
    _aggregate_child_telemetry,
    _build_manifest_entry_from_card,
    _collect_deduped_card_paths,
    _extract_telemetry_overrides,
    _extract_valid_telemetry,
    _format_rebind_notice,
    _has_recent_brain_or_swarm_activity,
    _is_finite_num,
    _is_live_conv_state,
    _merge_telemetry,
    _norm_dedup_path_key,
    _parse_optional_bool,
    _read_json_dict_quiet,
    _safe_cid,
    load_pcp_telemetry,
    render_shift_handoff_md,
    update_current_md,
)

# Zero-edit compat mirrors for tests monkeypatching org_bus._BLACKBOARD_* / blackboard_supersede
_BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
_BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ
_BB_COMPAT_LOCK = threading.Lock()


def blackboard_post(*args: Any, **kwargs: Any) -> dict[str, Any]:
    global _BLACKBOARD_LAST_NS, _BLACKBOARD_SEQ
    with _BB_COMPAT_LOCK:
        graveyard_graph._BLACKBOARD_LAST_NS = _BLACKBOARD_LAST_NS
        graveyard_graph._BLACKBOARD_SEQ = _BLACKBOARD_SEQ
        orig_sup = graveyard_graph.blackboard_supersede
        patched = blackboard_supersede is not orig_sup
        if patched:
            graveyard_graph.blackboard_supersede = blackboard_supersede
        try:
            return graveyard_graph.blackboard_post(*args, **kwargs)
        finally:
            if patched:
                graveyard_graph.blackboard_supersede = orig_sup
            _BLACKBOARD_LAST_NS = graveyard_graph._BLACKBOARD_LAST_NS
            _BLACKBOARD_SEQ = graveyard_graph._BLACKBOARD_SEQ

_DEFAULT_L3_MODEL = "gemini-helium-medium"
_DEFAULT_L3_SUBAGENT_MODEL = "gemini-helium-medium"
_DEPTH_EXCEEDED_RE = re.compile(r"^(?:l|level[-_\s]?)?([4-9]|\d{2,})$", re.IGNORECASE)
_MANIFEST_THREAD_LOCKS_GUARD = threading.Lock()
_MANIFEST_THREAD_LOCKS: dict[str, threading.Lock] = {}


def _safe_dict(val: Any) -> dict[str, Any]:
    """Return `val` if it is a dict, otherwise an empty dict."""
    return val if isinstance(val, dict) else {}


def _safe_list(val: Any) -> list[Any]:
    """Return `val` if it is a list, otherwise an empty list."""
    return val if isinstance(val, list) else []


def _norm_branch_ref(raw: Any) -> str:
    """Strip whitespace and normalize leading `refs/heads/` from a git branch ref."""
    branch = str(raw or "").strip()
    if branch.startswith("refs/heads/"):
        branch = branch[len("refs/heads/"):]
    return branch


def _is_shift_ended_title(title: Any) -> bool:
    """Return True if a conversation or card title carries the `[SHIFT-ENDED]` marker."""
    return "[SHIFT-ENDED]" in str(title or "").upper()


def _get_manifest_thread_lock(lock_path: pathlib.Path) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(str(lock_path)))
    with _MANIFEST_THREAD_LOCKS_GUARD:
        lk = _MANIFEST_THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _MANIFEST_THREAD_LOCKS[key] = lk
        return lk


@contextlib.contextmanager
def _manifest_file_lock(
    manifest_path: pathlib.Path,
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.02,
):
    """Cross-process + intra-process exclusive advisory lock for manifest RMW writes."""
    resolved = pathlib.Path(manifest_path).resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = resolved.parent / f".{resolved.name}.lock"
    tlock = _get_manifest_thread_lock(lock_path)
    deadline = time.monotonic() + max(0.05, float(timeout))
    with tlock:
        fh = open(lock_path, "a+b")
        locked = False
        try:
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\0")
                fh.flush()
            while True:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except (OSError, BlockingIOError):
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out acquiring manifest lock for {resolved} after {timeout:.1f}s"
                        )
                    time.sleep(poll_interval)
            yield
        finally:
            if locked:
                try:
                    fh.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                fh.close()
            except OSError:
                pass


def _update_manifest_record_locked(
    reg_path: pathlib.Path,
    *,
    proj_id: str,
    slot: str,
    rec: dict[str, Any],
    conversation_id: str = "",
    require_match: bool = False,
) -> None:
    """Atomically upsert `rec` in `reg_path` under cross-process lock.

    When `conversation_id` is provided, matches ONLY that exact `conversation_id`
    (never falling back to `slot`), so a late finalizer cannot overwrite a newer
    conversation on the same slot. When `require_match=True`, raises `RuntimeError`
    if no matching record exists instead of appending.
    """
    cid_val = str(conversation_id or "").strip()
    clean_rec = _strip_reservation_metadata(rec)
    with _manifest_file_lock(reg_path):
        if reg_path.is_file():
            loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
            reg = loaded if isinstance(loaded, dict) else {"project_id": proj_id, "conversations": []}
        else:
            if require_match:
                raise RuntimeError(
                    f"Lost manifest record ownership for slot {slot!r}"
                    + (f" (conversation_id={cid_val!r})" if cid_val else "")
                    + f"; manifest file not found: {reg_path}"
                )
            reg = {"project_id": proj_id, "conversations": []}
        if not reg.get("project_id") and proj_id:
            reg["project_id"] = proj_id
        convs = _safe_list(reg.get("conversations"))
        updated_convs: list[dict[str, Any]] = []
        replaced = False
        for c in convs:
            if not isinstance(c, dict):
                continue
            if cid_val:
                is_match = str(c.get("conversation_id") or "").strip() == cid_val
            else:
                is_match = c.get("slot") == slot
            if is_match:
                if not replaced:
                    updated_convs.append(clean_rec)
                    replaced = True
                continue
            updated_convs.append(c)
        if not replaced:
            if require_match:
                raise RuntimeError(
                    f"Lost manifest record ownership for slot {slot!r}"
                    + (f" (conversation_id={cid_val!r})" if cid_val else "")
                    + "; refusing to overwrite or append stale record."
                )
            updated_convs.append(clean_rec)
        reg["conversations"] = updated_convs
        _atomic_write_json(reg_path, reg)
VALID_BUS_LEVELS: tuple[str, ...] = ("l0", "l1", "l2", "l3", "worker")
VALID_DELEGATION_MODES: frozenset[str] = frozenset({"direct_sniper", "mode_a", "mode_b", "hybrid", "none"})


def normalize_bus_level(raw: str | None, default: str = "l0") -> str:
    """Normalize level (l0|l1|l2|l3|worker) and hard-reject L4+ (depth > 3) with ValueError."""
    val = str(raw or "").strip().lower()
    if not val:
        return default
    m = _DEPTH_EXCEEDED_RE.match(val)
    if m:
        depth = m.group(1)
        raise ValueError(
            f"Unsupported hierarchy depth {raw!r} (L{depth}): Fractalpus strictly caps depth at L3 "
            "(L0 -> L1 -> L2 -> L3). L4+ is forbidden."
        )
    if val in ("0", "l0", "level0", "level-0", "level_0"):
        return "l0"
    if val in ("1", "l1", "level1", "level-1", "level_1"):
        return "l1"
    if val in ("2", "l2", "level2", "level-2", "level_2"):
        return "l2"
    if val in ("3", "l3", "level3", "level-3", "level_3"):
        return "l3"
    if val in ("worker", "swarm", "swarm_worker", "specialist"):
        return "worker"
    return pcp_engine.normalize_level(raw, default=default)


def _format_level_display(norm_lvl: str) -> str:
    return "worker" if norm_lvl == "worker" else norm_lvl.upper()


def _infer_level_and_role(slot: str = "", tags: list[str] | None = None, title: str = "") -> tuple[str, str]:
    inferred_lvl, inferred_role = pcp_engine.infer_level_and_role(slot=slot, tags=tags, title=title)
    slot_l = str(slot or "").lower()
    tags_l = " ".join(str(t) for t in (tags or [])).lower()
    title_l = str(title or "").lower()
    l3_re = re.compile(r"(?:^|[^a-z0-9])(?:l3|level3|level-3|level_3)(?:$|[^a-z0-9])")
    l012_re = re.compile(r"(?:^|[^a-z0-9])(?:l0|l1|l2|level0|level1|level2|level-0|level-1|level-2|level_0|level_1|level_2)(?:$|[^a-z0-9])")
    for txt in (slot_l, tags_l, title_l):
        if l3_re.search(txt):
            return "l3", inferred_role
        if l012_re.search(txt):
            break
    return inferred_lvl, inferred_role


def _resolve_tier_model_safe(
    tier: str,
    *,
    cfg: dict[str, Any] | None = None,
    cwd: pathlib.Path | None = None,
) -> str:
    """Resolve model tier safely with Wave-6A-compatible defaults for l3 / l3_subagent."""
    loaded = cfg if cfg is not None else config_loader.load_config(cwd)
    key = str(tier or "").strip().lower()
    models = loaded.get("models") if isinstance(loaded.get("models"), dict) else {}
    if key == "l3":
        raw = str(models.get("l3") or _DEFAULT_L3_MODEL).strip()
        return config_loader.resolve_model_alias(raw, loaded)
    if key == "l3_subagent":
        raw = str(models.get("l3_subagent") or _DEFAULT_L3_SUBAGENT_MODEL).strip()
        return config_loader.resolve_model_alias(raw, loaded)
    return config_loader.resolve_model(key, cfg=loaded)


def _resolve_default_model_for_import(tier: str, cfg: dict[str, Any]) -> str:
    """Resolve a tier model for module-level defaults without aborting non-launch commands (e.g., retire)."""
    try:
        return _resolve_tier_model_safe(tier, cfg=cfg)
    except ValueError:
        models = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
        key = str(tier or "").strip().lower()
        raw = str(models.get(key) or "").strip()
        return config_loader.resolve_model_alias(raw, cfg) if raw else ""


# Single-source defaults loaded from fractalpus.config.json (overridable per-user, per-repo, or via env).
_DEFAULT_CFG = config_loader.load_config()
DEFAULT_MODELS_BY_LEVEL: dict[str, str] = {
    "l0": _resolve_default_model_for_import("l0", _DEFAULT_CFG),
    "l1": _resolve_default_model_for_import("l1", _DEFAULT_CFG),
    "l2": _resolve_default_model_for_import("l2", _DEFAULT_CFG),
    "l3": _resolve_default_model_for_import("l3", _DEFAULT_CFG),
    "worker": _resolve_default_model_for_import("worker", _DEFAULT_CFG),
}
ALLOWED_CHILD_MODELS = config_loader.resolve_allowed_models(allow_l0=False, cfg=_DEFAULT_CFG)
ALLOWED_L0_MODELS = config_loader.resolve_allowed_models(allow_l0=True, cfg=_DEFAULT_CFG)
BANNED_MODEL_SUBSTRINGS = config_loader.resolve_banned_substrings(allow_l0=False, cfg=_DEFAULT_CFG)
UNIVERSAL_BANNED_SUBSTRINGS = config_loader.resolve_banned_substrings(allow_l0=True, cfg=_DEFAULT_CFG)
CANONICAL_TERMINAL_STATUSES = frozenset({
    "completed",
    "partial",
    "completed_partial",
    "blocked",
    "blocked_partial",
    "failed",
    "cancelled",
})
VALID_DONE_STATUSES = CANONICAL_TERMINAL_STATUSES | frozenset({"done", "handoff_requested"})
VALID_TRIGGER_LEVELS = frozenset({"yellow", "red", "phase_boundary", "emergency_recovery"})
VALID_VERIFICATION_TIERS = frozenset({"unit_verified", "live_verified"})

REQUIRED_DONE_KEYS = ("slot", "status", "conversation_id", "deliverable_path", "completed_utc")
STRICT_REQUIRED_DONE_KEYS = (
    "slot",
    "role",
    "level",
    "model",
    "status",
    "conversation_id",
    "deliverable_path",
    "completed_utc",
    "gh_issue_updated",
)
REQUIRED_HANDOFF_KEYS = (
    "schema_version",
    "shift_id",
    "role_level",
    "conversation_id",
    "parent_conversation_id",
    "handoff_utc",
    "trigger_level",
    "trigger_reasons",
    "original_intent_verbatim",
    "verified_receipts",
    "active_state",
    "rejected_paths",
    "unresolved_tensions",
    "first_three_moves",
)


def _find_org_config(start: pathlib.Path | None = None) -> dict[str, Any]:
    return config_loader.load_config(start)


_MINIMAL_MANIFEST_EXAMPLE: dict[str, Any] = {
    "conversations": [
        {
            "slot": "lane_1",
            "brief_file": "briefs/lane_1.md",
            "owned_globs": ["scripts/..."],
            "epic_issue": 123,
            "ticket_issue": 456,
        }
    ]
}
_MINIMAL_MANIFEST_HINT = (
    'Minimal manifest: {"conversations": [{"slot": "lane_1", "brief_file": "briefs/lane_1.md", '
    '"owned_globs": ["scripts/..."], "epic_issue": 123, "ticket_issue": 456}]}'
)


def _enforce_gh_issue_binding(
    *,
    slot: str,
    level: str,
    epic_issue: str,
    ticket_issue: str,
    parent_issue: str = "",
    no_gh_issue: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    """When config declares github.repo (and enforce_issue_binding is true), L1/L2 bind --epic/--issue and L3 binds --issue or --parent-issue."""
    if no_gh_issue:
        return
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2", "l3"):
        return
    gh_cfg = config_loader.resolve_github(cwd=cwd)
    if not gh_cfg.get("enforce_issue_binding", True):
        return
    gh_repo = str(gh_cfg.get("repo") or "").strip()
    if not gh_repo:
        return
    has_epic = bool(str(epic_issue or "").strip())
    has_issue = bool(str(ticket_issue or "").strip())
    has_parent = bool(str(parent_issue or "").strip())
    if norm_lvl == "l3":
        if has_issue or has_parent:
            return
        raise ValueError(
            f"Refusing to launch L3 slot {slot!r} without GitHub Issue binding "
            f"(missing --issue or --parent-issue; `github.repo={gh_repo!r}`). "
            "L3 leaves inherit their parent L2/Epic issue via `--parent-issue <N>` or bind `--issue <M>`, "
            "or pass `--no-gh-issue` strictly for repo-meta chores."
            f" {_MINIMAL_MANIFEST_HINT}"
        )
    if not (has_epic and has_issue):
        missing = [name for flag, name in ((has_epic, "--epic"), (has_issue, "--issue")) if not flag]
        raise ValueError(
            f"Refusing to launch {norm_lvl.upper()} slot {slot!r} without GitHub Issue binding "
            f"(missing {' and '.join(missing)}; `github.repo={gh_repo!r}`). "
            "Plan on GitHub Epics & Sub-Issues via `fractalpus board` first and pass `--epic <N> --issue <M>` "
            "(`epic_issue`/`ticket_issue` in manifest; for an L1 Epic owner you may pass `--epic <N> --issue <N>`), "
            "or pass `--no-gh-issue` strictly for repo-meta chores."
            f" {_MINIMAL_MANIFEST_HINT}"
        )


def check_peer_swarm_fairness_from_issues(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    peer_swarms: list[dict[str, Any]],
    open_issues: list[dict[str, Any]],
    allow_peer_takeover: bool = False,
) -> None:
    """Mechanically prevent poaching peer-swarm tickets OR starving peer swarms of first-class feature work."""
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2") or not peer_swarms:
        return
    issue_by_num = {str(it.get("number")): it for it in open_issues if isinstance(it, dict)}
    t_num = str(ticket_issue or "").strip()
    if t_num and t_num in issue_by_num and not allow_peer_takeover:
        t_lbs = {lb["name"] for lb in issue_by_num[t_num].get("labels", []) if isinstance(lb, dict) and "name" in lb}
        for peer in peer_swarms:
            owner_lb = str((peer or {}).get("owner_label") or "").strip()
            if owner_lb and owner_lb in t_lbs:
                pname = str(peer.get("name") or owner_lb)
                raise ValueError(
                    f"Refusing to poach peer-swarm ticket #{t_num} (labeled {owner_lb!r} for {pname}) on slot {slot!r}! "
                    "Leave peer feature lanes for the peer swarm, or pass `--allow-peer-takeover` ONLY after explicit operator reassignment."
                )
    for rep in gh_board.evaluate_peer_swarm_lanes(open_issues, peer_swarms):
        if not rep["healthy"]:
            relay_note = f" and post menu on Relay Issue #{rep['relay_issue']}" if rep.get("relay_issue") else ""
            raise ValueError(
                f"Anti-hogging gate blocked launching {norm_lvl.upper()} slot {slot!r}: peer swarm {rep['name']!r} "
                f"(`{rep['owner_label']}`) has only {rep['feature_count']}/{rep['min_ready_feature_tickets']} open first-class "
                f"feature tickets (hygiene/docs grunt work excluded!). Curate & label `>={rep['min_ready_feature_tickets']}` "
                f"high-agency `{rep['owner_label']}` feature tickets via `fractalpus board`{relay_note} BEFORE spawning more local shifts."
            )


def _enforce_peer_swarm_fairness(
    *,
    slot: str,
    level: str,
    ticket_issue: str,
    no_gh_issue: bool = False,
    allow_peer_takeover: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    if no_gh_issue:
        return
    norm_lvl = normalize_bus_level(level)
    if norm_lvl not in ("l1", "l2"):
        return
    cfg = _find_org_config(cwd)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    peers = config_loader.resolve_peer_swarms(cfg=cfg)
    if not gh_repo or not peers:
        return
    issues = json.loads(
        gh_board.run_gh([
            "issue", "list", "-R", gh_repo, "--state", "open", "--limit", "100",
            "--json", "number,title,labels",
        ])
    )
    check_peer_swarm_fairness_from_issues(
        slot=slot,
        level=level,
        ticket_issue=ticket_issue,
        peer_swarms=peers,
        open_issues=issues,
        allow_peer_takeover=allow_peer_takeover,
    )


def resolve_project_id(explicit: str = "", manifest: dict[str, Any] | None = None, cwd: pathlib.Path | None = None) -> str:
    for cand in (
        explicit.strip(),
        os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip(),
        str(_find_org_config(cwd).get("antigravity_project_id") or "").strip(),
        str((manifest or {}).get("project_id") or "").strip(),
    ):
        if cand:
            return cand
    raise RuntimeError(
        "Could not resolve Antigravity project_id. Pass `--project-id`, ensure `ANTIGRAVITY_PROJECT_ID` is set, "
        "or record `antigravity_project_id` in `<repo>/.ops/fractalpus.json` (or legacy `.ops/ORG_CONFIG.json`)."
    )


_CS_CIRCUIT_NAME = "conversation_service"
_CS_CIRCUIT_REGISTRY: Any | None = None
if CircuitRegistry is not None and CircuitConfig is not None:
    _CS_CIRCUIT_REGISTRY = CircuitRegistry()
    _CS_CIRCUIT_REGISTRY.register(
        _CS_CIRCUIT_NAME,
        CircuitConfig.for_operation(
            failure_threshold=5,
            timeout_s=30.0,
            half_open_max_calls=2,
            permanent_threshold=10,
            rate_limit_base_backoff_s=1.0,
            rate_limit_max_backoff_s=60.0,
        ),
    )


def resolve_budget_ledger_path(ops_runtime_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    """Resolve the SQLite-WAL BudgetLedger database path."""
    env_path = os.environ.get("FRACTALPUS_BUDGET_LEDGER_DB", "").strip()
    if env_path:
        return pathlib.Path(env_path)
    if ops_runtime_dir is not None and str(ops_runtime_dir).strip():
        return pathlib.Path(ops_runtime_dir) / "budget_ledger.db"
    return pathlib.Path(".ops") / "budget_ledger.db"


def get_budget_ledger(
    ops_runtime_dir: pathlib.Path | str | None = None,
    *,
    default_cap_usd: float = 100.0,
) -> Any | None:
    """Open or create the SQLite-WAL BudgetLedger (fail-open returning None on error)."""
    if BudgetLedger is None:
        return None
    try:
        db_path = resolve_budget_ledger_path(ops_runtime_dir)
        return BudgetLedger(db_path, default_cap_usd=default_cap_usd)
    except Exception:
        return None


def budget_reserve_launch(
    agent_id: str,
    *,
    scope_key: str = "org_bus",
    estimated_usd: float = 0.05,
    lease_ttl_s: float = 300.0,
    ops_runtime_dir: pathlib.Path | str | None = None,
    ledger: Any | None = None,
) -> tuple[Any | None, Any | None]:
    """Reserve a budget lease before launching a conversation.

    Fail-open on infrastructure errors (returning ``(ledger_or_None, None)``),
    but re-raises :class:`InsufficientBudgetError` when an explicit cap is exceeded.
    """
    active_ledger = ledger if ledger is not None else get_budget_ledger(ops_runtime_dir)
    if active_ledger is None:
        return None, None
    try:
        handle = active_ledger.reserve(
            str(agent_id or "org_bus"),
            str(scope_key or "org_bus"),
            float(estimated_usd),
            float(lease_ttl_s),
        )
        return active_ledger, handle
    except Exception as exc:
        if (
            (InsufficientBudgetError is not None and isinstance(exc, InsufficientBudgetError))
            or type(exc).__name__ == "InsufficientBudgetError"
        ):
            raise
        return active_ledger, None


def budget_finalize_launch(
    ledger: Any | None,
    handle: Any | None,
    *,
    ok: bool,
    actual_usd: float | None = None,
    reason: str = "",
) -> dict[str, Any] | None:
    """Commit or roll back a budget reservation lease.

    Accepts a ``ReservationHandle``, a raw ``reservation_id`` string, or ``None``.
    Returns a JSON-safe receipt dict or ``None`` (fail-open on unexpected errors).
    """
    if ledger is None or handle is None:
        return None
    if isinstance(handle, str):
        res_id = handle.strip()
        default_est = 0.0
    else:
        res_id = str(getattr(handle, "reservation_id", "") or "").strip()
        default_est = float(getattr(handle, "estimated_usd", 0.0) or 0.0)
    if not res_id:
        return None
    try:
        if ok:
            eff_actual = float(actual_usd) if actual_usd is not None else default_est
            receipt = ledger.commit(res_id, eff_actual)
            return {
                "action": "commit",
                "reservation_id": str(getattr(receipt, "reservation_id", res_id)),
                "scope_key": str(getattr(receipt, "scope_key", "")),
                "estimated_usd": float(getattr(receipt, "estimated_usd", default_est)),
                "actual_usd": float(getattr(receipt, "actual_usd", eff_actual)),
                "overage_usd": float(getattr(receipt, "overage_usd", 0.0)),
                "refund_usd": float(getattr(receipt, "refund_usd", 0.0)),
                "spent_usd_after": float(getattr(receipt, "spent_usd_after", 0.0)),
                "window_id": str(getattr(receipt, "window_id", "")),
            }
        rolled_back = bool(ledger.rollback(res_id, reason=str(reason or "")))
        return {
            "action": "rollback",
            "reservation_id": res_id,
            "rolled_back": rolled_back,
            "reason": str(reason or ""),
        }
    except Exception:
        return None


def get_budget_ledger_summary(
    ops_runtime_dir: pathlib.Path | str | None = None,
    *,
    scope_key: str = "org_bus",
    ledger: Any | None = None,
) -> dict[str, Any]:
    """Return a JSON-safe snapshot dict of the BudgetLedger state."""
    db_path = resolve_budget_ledger_path(ops_runtime_dir)
    owns_ledger = False
    active_ledger = ledger
    if active_ledger is None:
        active_ledger = get_budget_ledger(ops_runtime_dir)
        owns_ledger = active_ledger is not None
    if active_ledger is None:
        return {
            "available": False,
            "db_path": str(db_path),
            "scope_key": scope_key,
            "error": "BudgetLedger unavailable",
        }
    try:
        snap = active_ledger.snapshot(scope_key)
        return {
            "available": True,
            "db_path": str(db_path),
            "scope_key": str(getattr(snap, "scope_key", scope_key)),
            "window_id": str(getattr(snap, "window_id", "")),
            "cap_usd": float(getattr(snap, "cap_usd", 0.0)),
            "spent_usd": float(getattr(snap, "spent_usd", 0.0)),
            "active_reserved_usd": float(getattr(snap, "active_reserved_usd", 0.0)),
            "available_usd": float(getattr(snap, "available_usd", 0.0)),
        }
    except Exception as exc:
        return {
            "available": False,
            "db_path": str(db_path),
            "scope_key": scope_key,
            "error": str(exc),
        }
    finally:
        if owns_ledger and active_ledger is not None:
            try:
                active_ledger.close()
            except Exception:
                pass


def get_cs_circuit_registry() -> Any | None:
    """Return the module-level ConversationService CircuitRegistry."""
    return _CS_CIRCUIT_REGISTRY


def reset_cs_circuit_registry() -> None:
    """Reset the ConversationService circuit breaker state back to CLOSED."""
    if _CS_CIRCUIT_REGISTRY is not None:
        _CS_CIRCUIT_REGISTRY.reset(_CS_CIRCUIT_NAME)


def get_cs_circuit_summary() -> dict[str, Any]:
    """Return a JSON-safe snapshot of the ConversationService circuit breaker."""
    if _CS_CIRCUIT_REGISTRY is None:
        return {
            "available": False,
            "name": _CS_CIRCUIT_NAME,
            "state": "unavailable",
            "consecutive_failures": 0,
            "half_open_in_flight": 0,
            "permanently_failed": False,
            "cooldown_remaining_s": 0.0,
            "key_states": {},
        }
    try:
        snap = _CS_CIRCUIT_REGISTRY.snapshot(_CS_CIRCUIT_NAME)
        state_val = getattr(snap, "state", "unknown")
        state_str = state_val.value if hasattr(state_val, "value") else str(state_val)
        return {
            "available": True,
            "name": str(getattr(snap, "name", _CS_CIRCUIT_NAME)),
            "state": state_str,
            "consecutive_failures": int(getattr(snap, "consecutive_failures", 0)),
            "half_open_in_flight": int(getattr(snap, "half_open_in_flight", 0)),
            "permanently_failed": bool(getattr(snap, "permanently_failed", False)),
            "cooldown_remaining_s": float(getattr(snap, "cooldown_remaining_s", 0.0)),
            "key_states": dict(getattr(snap, "key_states", {}) or {}),
        }
    except Exception as exc:
        return {
            "available": False,
            "name": _CS_CIRCUIT_NAME,
            "error": str(exc),
        }


def _parse_retry_after_header(exc: urllib.error.HTTPError) -> float | None:
    """Extract a numeric Retry-After header (in seconds) from an HTTPError if present."""
    headers = getattr(exc, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("Retry-After")
    except Exception:
        return None
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        val = float(text)
    except ValueError:
        return None
    if not math.isfinite(val) or val < 0.0:
        return None
    return val


def _sanitize_rollup_scope_id(scope_id: str) -> str:
    raw = str(scope_id or "").strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._-")
    if not cleaned or cleaned == ".":
        return "shift"
    cleaned = cleaned.replace("..", "_")
    return cleaned or "shift"


def emit_shift_memory_rollup(
    scope_id: str,
    episode: dict[str, Any],
    *,
    base_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Append an episode and incrementally compact it into the O(1) memory rollup."""
    if _mr_append_episode is None or _mr_compact_incremental is None:
        return {"available": False, "error": "memory_rollup unavailable"}
    try:
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        eff_base = pathlib.Path(base_dir) if (base_dir is not None and str(base_dir).strip()) else (pathlib.Path(".ops") / "memory_rollups")
        _mr_append_episode(safe_scope, episode, base_dir=eff_base)
        comp = _mr_compact_incremental(safe_scope, base_dir=eff_base)
        return {
            "available": True,
            "scope_id": str(comp.get("scope_id", safe_scope)),
            "bytes_read": int(comp.get("bytes_read", 0)),
            "new_records": int(comp.get("new_records", 0)),
            "byte_offset": int(comp.get("byte_offset", 0)),
            "daily_count": int(comp.get("daily_count", 0)),
            "weekly_count": int(comp.get("weekly_count", 0)),
            "rollup_bytes": int(comp.get("rollup_bytes", 0)),
        }
    except Exception as exc:
        return {"available": False, "error": str(exc)}


def recall_shift_memory(
    scope_id: str,
    query: str,
    *,
    max_chars: int = 700,
    limit: int = 5,
    base_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Recall budgeted memory rollup entries for a shift scope (fail-open returning [])."""
    if _mr_recall_budgeted is None:
        return []
    try:
        safe_scope = _sanitize_rollup_scope_id(scope_id)
        eff_base = pathlib.Path(base_dir) if (base_dir is not None and str(base_dir).strip()) else (pathlib.Path(".ops") / "memory_rollups")
        return list(
            _mr_recall_budgeted(
                safe_scope,
                query,
                max_chars=max_chars,
                limit=limit,
                base_dir=eff_base,
            )
        )
    except Exception:
        return []


def export_blind_excerpt_packet(
    excerpt_text: str,
    *,
    queue_path: pathlib.Path | str,
    review_id: str | None = None,
    ttl_seconds: int = 3600,
    max_chars: int = 2000,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Redact and enqueue a blind excerpt packet for review."""
    if _be_create_blind_excerpt is None:
        return {"available": False, "error": "blind_excerpt unavailable"}
    return _be_create_blind_excerpt(
        excerpt_text,
        queue_path=queue_path,
        review_id=review_id,
        ttl_seconds=ttl_seconds,
        max_chars=max_chars,
        metadata=metadata,
    )


class ConversationServiceError(RuntimeError):
    """HTTP error from ConversationService preserving status_code and retry_after_s."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        retry_after_s: float | None = None,
        method: str = "",
        body: str = "",
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after_s = retry_after_s
        self.method = method
        self.body = body


def _cs_backpressure_path(ops_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    base = pathlib.Path(ops_dir) if ops_dir is not None else pathlib.Path(".ops")
    return base / "cs_backpressure.json"


def record_cs_backpressure(
    *,
    status_code: int,
    retry_after_s: float | None = None,
    ops_dir: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """Persist shared cooldown/backpressure state in `.ops/cs_backpressure.json`."""
    bp_path = _cs_backpressure_path(ops_dir)
    bp_path.parent.mkdir(parents=True, exist_ok=True)
    cooldown = max(1.0, float(retry_after_s)) if retry_after_s is not None else (60.0 if status_code == 402 else 15.0)
    now = time.time()
    state = {
        "status_code": int(status_code),
        "retry_after_s": cooldown,
        "cooldown_until_epoch": now + cooldown,
        "updated_utc": datetime.now(timezone.utc).isoformat(),
    }
    with _manifest_file_lock(bp_path.with_suffix(".lock")):
        _atomic_write_json(bp_path, state)
    return state


def check_cs_backpressure(*, ops_dir: pathlib.Path | str | None = None) -> float:
    """Return remaining cooldown seconds if `.ops/cs_backpressure.json` is active, else 0.0."""
    bp_path = _cs_backpressure_path(ops_dir)
    if not bp_path.is_file():
        return 0.0
    try:
        with _manifest_file_lock(bp_path.with_suffix(".lock")):
            data = json.loads(bp_path.read_text(encoding="utf-8-sig"))
        until = float(data.get("cooldown_until_epoch") or 0.0)
        return max(0.0, until - time.time())
    except Exception:
        return 0.0


def call_cs(method: str, payload: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    addr = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if not addr or not csrf:
        raise RuntimeError("ANTIGRAVITY_LS_ADDRESS / ANTIGRAVITY_CSRF_TOKEN missing in environment.")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": csrf,
        },
        method="POST",
    )
    eff_timeout = max(0.1, float(timeout))
    registry = get_cs_circuit_registry()
    permit = registry.acquire(_CS_CIRCUIT_NAME, key=method) if registry is not None else None
    outcome_recorded = False
    try:
        with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
            parsed = json.loads(resp.read().decode("utf-8"))
        if registry is not None:
            registry.record_success(_CS_CIRCUIT_NAME, key=method, permit=permit)
            outcome_recorded = True
        return parsed
    except urllib.error.HTTPError as exc:
        if registry is not None and classify_error is not None:
            if exc.code == 404:
                # Expected entity-level 404 (e.g., SendMessage target gone) must not trip
                # the shared ConversationService circuit breaker.
                if permit is not None:
                    registry.release_without_outcome(permit)
                    outcome_recorded = True
            else:
                retry_after_s = _parse_retry_after_header(exc)
                if exc.code in (429, 402):
                    record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
                err_class = classify_error(exc, status_code=exc.code)
                registry.record_failure(
                    _CS_CIRCUIT_NAME,
                    err_class,
                    key=method,
                    retry_after_s=retry_after_s,
                    permit=permit,
                )
                outcome_recorded = True
        else:
            retry_after_s = _parse_retry_after_header(exc)
            if exc.code in (429, 402):
                record_cs_backpressure(status_code=exc.code, retry_after_s=retry_after_s)
        body = exc.read().decode("utf-8", errors="replace")
        raise ConversationServiceError(
            f"ConversationService/{method} HTTP {exc.code}: {body}",
            status_code=exc.code,
            retry_after_s=_parse_retry_after_header(exc),
            method=method,
            body=body,
        ) from exc
    except (TimeoutError, urllib.error.URLError, OSError):
        if registry is not None and ErrorClass is not None:
            registry.record_failure(
                _CS_CIRCUIT_NAME,
                ErrorClass.TRANSIENT,
                key=method,
                permit=permit,
            )
            outcome_recorded = True
        raise
    finally:
        if registry is not None and permit is not None and not outcome_recorded:
            registry.release_without_outcome(permit)


_HTTP_STATUS_RE = re.compile(r"\bHTTP(?:\s+Error)?\s+(\d{3})\b")


def _resolve_bus_inbox_dir(inbox_dir: pathlib.Path | str | None = None) -> pathlib.Path:
    if inbox_dir is not None and str(inbox_dir).strip():
        return pathlib.Path(inbox_dir)
    env_dir = os.environ.get("FRACTALPUS_BUS_INBOX_DIR", "").strip()
    if env_dir:
        return pathlib.Path(env_dir)
    return pathlib.Path(".ops") / "bus_inbox"


def _parse_http_status(error_text: str) -> int | None:
    m = _HTTP_STATUS_RE.search(str(error_text or ""))
    if not m:
        return None
    try:
        return int(m.group(1))
    except ValueError:
        return None


DURABLE_MESSAGE_STATES = ("queued", "notified", "delivered", "acknowledged")
_DURABLE_PENDING_STATES = frozenset({"queued", "unread", "notified", "delivered"})
_DURABLE_SCAN_STATES = frozenset({"queued", "unread", "notified"})


def _durable_inbox_telemetry(target_dir: pathlib.Path, clean_cid: str) -> dict[str, int]:
    """Count durable inbox messages by lifecycle state for `clean_cid`."""
    counts = {
        "queued": 0,
        "notified": 0,
        "delivered": 0,
        "acknowledged": 0,
        "superseded": 0,
    }
    if not target_dir.is_dir():
        return counts
    for p in target_dir.glob("*.json"):
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("conversation_id") or "").strip() != clean_cid:
            continue
        st = str(data.get("status") or "").strip().lower()
        if st == "unread":
            st = "queued"
        if st in counts:
            counts[st] += 1
    return counts


def write_durable_inbox_sentinel(
    cid: str,
    text: str,
    *,
    error: str,
    http_status: int | None = 404,
    inbox_dir: pathlib.Path | str | None = None,
    message_id: str | None = None,
    idempotency_key: str | None = None,
    supersedes_id: str | None = None,
) -> pathlib.Path:
    """Persist an undelivered bus message to the durable file inbox atomically."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    target_dir = _resolve_bus_inbox_dir(inbox_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    ts_ns = time.time_ns()
    rand_hex = os.urandom(4).hex()
    msg_id = str(message_id or "").strip() or f"msg_{ts_ns}_{rand_hex}"
    idem_key = str(idempotency_key or "").strip()
    sup_id = str(supersedes_id or "").strip()

    with _manifest_file_lock(target_dir / f".{safe_cid}.inbox.lock"):
        if idem_key or message_id:
            for existing in sorted(target_dir.glob("*.json")):
                if not existing.is_file():
                    continue
                try:
                    edata = json.loads(existing.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, TypeError):
                    continue
                if not isinstance(edata, dict):
                    continue
                if str(edata.get("conversation_id") or "").strip() != clean_cid:
                    continue
                if idem_key and str(edata.get("idempotency_key") or "").strip() == idem_key:
                    return existing
                if message_id and str(edata.get("message_id") or "").strip() == msg_id:
                    return existing

        if sup_id:
            sup_utc = _utc_now_iso()
            for existing in sorted(target_dir.glob("*.json")):
                if not existing.is_file():
                    continue
                try:
                    edata = json.loads(existing.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, TypeError):
                    continue
                if not isinstance(edata, dict):
                    continue
                if str(edata.get("conversation_id") or "").strip() != clean_cid:
                    continue
                if str(edata.get("message_id") or "").strip() == sup_id:
                    est = str(edata.get("status") or "").strip().lower()
                    if est not in {"acknowledged", "superseded"}:
                        updated = dict(edata)
                        updated["status"] = "superseded"
                        updated["superseded_by"] = msg_id
                        updated["superseded_utc"] = sup_utc
                        _atomic_write_json(existing, updated)

        sentinel_path = target_dir / f"{safe_cid}_{ts_ns}_{rand_hex}.json"
        payload: dict[str, Any] = {
            "message_id": msg_id,
            "conversation_id": clean_cid,
            "message": str(text),
            "ts_utc": _utc_now_iso(),
            "transport": "durable_inbox",
            "http_status": http_status,
            "error": str(error),
            "status": "queued",
        }
        if idem_key:
            payload["idempotency_key"] = idem_key
        if sup_id:
            payload["supersedes_id"] = sup_id
        _atomic_write_json(sentinel_path, payload)
        return sentinel_path


def read_durable_inbox(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
    mark_seen: bool = False,
    full: bool = False,
    ack: bool = False,
    mark_notified: bool = False,
) -> list[dict[str, Any]]:
    """Read durable inbox sentinels for `cid` (sorted by filename) with lock-protected lifecycle transitions."""
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        return []
    target_dir = _resolve_bus_inbox_dir(inbox_dir)
    if not target_dir.is_dir():
        return []
    safe_cid = re.sub(r"[^A-Za-z0-9._-]+", "_", clean_cid)[:64] or "default"
    messages: list[dict[str, Any]] = []
    with _manifest_file_lock(target_dir / f".{safe_cid}.inbox.lock"):
        for p in sorted(target_dir.glob("*.json")):
            if not p.is_file():
                continue
            try:
                data = json.loads(p.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError, TypeError):
                continue
            if not isinstance(data, dict):
                continue
            if str(data.get("conversation_id") or "").strip() != clean_cid:
                continue
            raw_st = str(data.get("status") or "").strip().lower()
            allowed_states = _DURABLE_PENDING_STATES if (ack and full) else _DURABLE_SCAN_STATES
            if raw_st not in allowed_states:
                continue
            entry = dict(data)
            entry["inbox_path"] = str(p)
            now_utc = datetime.now(timezone.utc).isoformat()
            new_status: str | None = None
            updated = dict(data)
            if ack:
                new_status = "acknowledged"
                if not updated.get("delivered_utc"):
                    updated["delivered_utc"] = now_utc
                updated["acknowledged_utc"] = now_utc
            elif full or mark_seen:
                new_status = "delivered"
                updated["delivered_utc"] = now_utc
            elif mark_notified and raw_st in {"queued", "unread"}:
                new_status = "notified"
                updated["notified_utc"] = now_utc

            if new_status is not None:
                entry["status"] = new_status
                updated["status"] = new_status
                for ts_key in ("notified_utc", "delivered_utc", "acknowledged_utc"):
                    if ts_key in updated:
                        entry[ts_key] = updated[ts_key]
                try:
                    _atomic_write_json(p, updated)
                except OSError:
                    pass
            messages.append(entry)
    return messages


def check_durable_inbox_wake(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Peek queued durable inbox wake sentinels for `cid` without mutating them."""
    return read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=False)


def scan_durable_inbox(
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Scan durable inbox directory once and group queued entries by conversation_id."""
    target_dir = _resolve_bus_inbox_dir(inbox_dir)
    if not target_dir.is_dir():
        return {}
    grouped: dict[str, list[dict[str, Any]]] = {}
    try:
        entries = sorted(target_dir.glob("*.json"))
    except OSError:
        return {}
    for p in entries:
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError, TypeError):
            continue
        if not isinstance(data, dict):
            continue
        if str(data.get("status") or "").strip().lower() not in _DURABLE_SCAN_STATES:
            continue
        cid = str(data.get("conversation_id") or "").strip()
        if not cid:
            continue
        entry = dict(data)
        entry["inbox_path"] = str(p)
        grouped.setdefault(cid, []).append(entry)
    return grouped


def consume_durable_inbox(
    cid: str,
    *,
    inbox_dir: pathlib.Path | str | None = None,
) -> list[dict[str, Any]]:
    """Read and acknowledge queued durable inbox sentinels for `cid` as delivered."""
    return read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=True)


def consume_unread_inbox(
    cid: str,
    ops_dir: pathlib.Path | str | None = None,
    *,
    ack: bool = True,
) -> list[dict[str, Any]]:
    """Read and optionally acknowledge unread `.ops/bus_inbox/<cid>_*.json` records."""
    inbox_dir = (pathlib.Path(ops_dir) / "bus_inbox") if ops_dir is not None else None
    return read_durable_inbox(cid, inbox_dir=inbox_dir, mark_seen=ack)


_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def _warn_non_uuid_cid(cid: str, *, context: str = "") -> str | None:
    clean = str(cid or "").strip()
    if not clean or _UUID_RE.match(clean):
        return None
    ctx = f" ({context})" if context else ""
    return (
        f"WARNING: non-UUID conversation_id target {clean!r}{ctx}; "
        "slot names are not valid ConversationService UUIDs."
    )


def send_conversation_message(
    cid: str,
    text: str,
    *,
    timeout: float = 5.0,
    inbox_dir: pathlib.Path | str | None = None,
    allow_file_inbox: bool = True,
) -> dict[str, Any]:
    """Send a single message to an active conversation via ConversationService.

    On HTTP 404 (host RPC endpoint missing):
    - When ``allow_file_inbox=True`` (default), persists the message to the durable
      file inbox and returns a structured receipt with ``sent=False``,
      ``transport='durable_inbox'``, ``http_status=404``, ``fallback_used=True``,
      and ``queued=True``.
    - When ``allow_file_inbox=False``, returns a crisp JSON diagnostic with
      ``sent=False``, ``http_status=404``, ``diagnostic``, and ``hint`` without
      writing to the file inbox.
    Any other exception is re-raised.
    """
    clean_cid = str(cid or "").strip()
    if not clean_cid:
        raise ValueError("conversation_id must be a non-empty string.")
    if not _is_nonempty_str(text):
        raise ValueError("message text must be a non-empty string.")
    warn_msg = _warn_non_uuid_cid(clean_cid, context="send_conversation_message")
    try:
        resp = call_cs(
            "SendMessage",
            {
                "conversationId": clean_cid,
                "message": [{"text": str(text)}],
            },
            timeout=timeout,
        )
    except Exception as exc:
        err_text = str(exc)
        if _parse_http_status(err_text) == 404 or getattr(exc, "code", None) == 404:
            if allow_file_inbox:
                sentinel_path = write_durable_inbox_sentinel(
                    clean_cid,
                    text,
                    error=err_text,
                    http_status=404,
                    inbox_dir=inbox_dir,
                )
                return {
                    "conversation_id": clean_cid,
                    "sent": False,
                    "transport": "durable_inbox",
                    "http_status": 404,
                    "fallback_used": True,
                    "queued": True,
                    "error": err_text,
                    "diagnostic": (
                        "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable); "
                        "queued in durable file inbox."
                    ),
                    "hint": (
                        "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                        "or pass --no-file-inbox to fail fast without queuing."
                    ),
                    "inbox_path": str(sentinel_path),
                    "response": {},
                }
            return {
                "conversation_id": clean_cid,
                "sent": False,
                "transport": "rpc:SendMessage",
                "http_status": 404,
                "fallback_used": False,
                "queued": False,
                "error": err_text,
                "diagnostic": (
                    "ConversationService.SendMessage returned HTTP 404 (host RPC endpoint unavailable)."
                ),
                "hint": (
                    "Use the built-in send_message tool for live coordinator-to-worker messaging, "
                    "or pass --file-inbox if durable file-inbox fallback is explicitly desired."
                ),
                "response": {},
            }
        raise
    return {
        "conversation_id": clean_cid,
        "sent": True,
        "transport": "rpc:SendMessage",
        "http_status": 200,
        "fallback_used": False,
        "queued": False,
        "error": None,
        "response": resp,
    }


def resolve_default_model(
    level: str,
    *,
    explicit: str = "",
    cwd: pathlib.Path | None = None,
) -> str:
    norm_lvl = normalize_bus_level(level)
    cfg = config_loader.load_config(cwd)
    if explicit.strip():
        return config_loader.resolve_model_alias(explicit.strip(), cfg)
    return _resolve_tier_model_safe(norm_lvl, cfg=cfg, cwd=cwd)


def validate_child_model(
    model: str,
    *,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
) -> None:
    cfg = config_loader.load_config(cwd)
    banned, hit = config_loader.is_model_banned(model, allow_l0=allow_l0, cfg=cfg)
    allowed = config_loader.resolve_allowed_models(allow_l0=allow_l0, cfg=cfg)
    if banned or model not in allowed:
        reason = f"banned substring {hit!r}" if banned else f"not in allowed list {sorted(allowed)}"
        raise ValueError(
            f"Model {model!r} forbidden ({reason}; allow_l0={allow_l0}; "
            f"L0={config_loader.resolve_model('l0', cfg=cfg)}, "
            f"L1={config_loader.resolve_model('l1', cfg=cfg)}, "
            f"L2={config_loader.resolve_model('l2', cfg=cfg)}, "
            f"L3={_resolve_tier_model_safe('l3', cfg=cfg)}, "
            f"worker={config_loader.resolve_model('worker', cfg=cfg)})."
        )


# --- Region A (Issue #24): owned_globs overlap guards, composable role routing, sniper scope ---

INACTIVE_ENTRY_STATUSES = CANONICAL_TERMINAL_STATUSES | frozenset({"retired", "closed"})
TERMINAL_SHIFT_STATUSES = INACTIVE_ENTRY_STATUSES | frozenset({"done"})
COMPOSABLE_ROLES: tuple[str, ...] = (
    "coordinator",
    "chief_of_staff",
    "researcher",
    "mutation_verifier",
    "architect",
    "builder",
    "verifier",
    "integrator",
    "skeptic",
)
CHEAP_WORKER_ROLES = frozenset({
    "chief_of_staff",
    "researcher",
    "recon",
    "research",
    "hygiene",
    "docs",
    "chore",
    "triage",
    "scout",
    "verifier",
})
_PCP_ENGINE_ROLE_FALLBACKS: dict[str, str] = {
    "chief_of_staff": "coordinator",
    "integrator": "coordinator",
    "architect": "researcher",
    "verifier": "skeptic",
    "mutation_verifier": "skeptic",
}
DEFAULT_SNIPER_MAX_FILES = 10
MAX_SNIPER_FILES = DEFAULT_SNIPER_MAX_FILES
RESERVATION_TTL_SECONDS = 120


def normalize_owned_glob(pattern: str) -> str:
    """Delegate canonical glob normalization to `gh_board.normalize_owned_glob`."""
    return gh_board.normalize_owned_glob(pattern)


def globs_may_overlap(
    pat_a: str,
    pat_b: str,
    *,
    repo_root: str | pathlib.Path | None = None,
) -> bool:
    """Return True if two owned glob patterns may overlap.

    Delegates normalization and the conservative baseline check to `gh_board`.
    When `repo_root` is provided and both patterns match at least one existing
    file on disk, returns the exact case-insensitive intersection check. If
    either matches zero files (e.g. new files not yet created) or `repo_root`
    is omitted, applies an anchor-token heuristic for single-segment wildcard
    patterns in the same literal parent directory (no `**`):
      - Strips a shared literal extension (e.g. `.py`) and shared literal
        prefix (before the first wildcard, e.g. `test_`).
      - Requires both sides to retain at least one non-empty literal anchor
        token after splitting on `*` and `?` (catch-alls like `*.py` or `*`,
        and empty remainders like `test_guard*` vs `test_guard_v2*`, remain
        conservatively overlapping).
      - Treats the patterns as disjoint only when no anchor pair matches
        exactly, contains the other as a substring (`*guard*` vs `*guard_v2*`
        still overlaps), or shares a `[_.-]`-delimited token of length >= 2.
    """
    norm_a = normalize_owned_glob(pat_a).lower()
    norm_b = normalize_owned_glob(pat_b).lower()
    if norm_a == norm_b:
        return True
    if not gh_board.globs_may_overlap(pat_a, pat_b):
        return False

    if repo_root is not None:
        root = pathlib.Path(repo_root)
        try:
            files_a = {
                str(p.relative_to(root)).replace("\\", "/").lower()
                for p in root.glob(norm_a)
                if p.is_file()
            }
            files_b = {
                str(p.relative_to(root)).replace("\\", "/").lower()
                for p in root.glob(norm_b)
                if p.is_file()
            }
        except (OSError, ValueError):
            files_a, files_b = set(), set()
        if files_a and files_b:
            return bool(files_a & files_b)

    if "**" not in norm_a and "**" not in norm_b:
        parent_a, _, name_a = norm_a.rpartition("/")
        parent_b, _, name_b = norm_b.rpartition("/")
        if (
            parent_a == parent_b
            and not any(ch in parent_a for ch in ("*", "?", "["))
            and ("*" in name_a or "?" in name_a)
            and ("*" in name_b or "?" in name_b)
        ):
            _, dot_a, ext_a = name_a.rpartition(".")
            _, dot_b, ext_b = name_b.rpartition(".")
            if (
                dot_a
                and dot_b
                and ext_a == ext_b
                and not any(ch in ext_a for ch in ("*", "?", "["))
            ):
                stem_a = name_a[: -(len(ext_a) + 1)]
                stem_b = name_b[: -(len(ext_b) + 1)]
            else:
                stem_a, stem_b = name_a, name_b

            prefix_len = 0
            for ch_a, ch_b in zip(stem_a, stem_b):
                if ch_a != ch_b or ch_a in ("*", "?", "["):
                    break
                prefix_len += 1
            if prefix_len:
                stem_a = stem_a[prefix_len:]
                stem_b = stem_b[prefix_len:]

            anchors_a = [t for t in re.split(r"[*?]+", stem_a) if t]
            anchors_b = [t for t in re.split(r"[*?]+", stem_b) if t]
            if not anchors_a or not anchors_b:
                return True

            # A strictly prefix-anchored pattern (`foo*`) and a strictly suffix-anchored
            # pattern (`*bar`) can both match `foo_bar` in the same directory.
            wild_start_a, wild_end_a = stem_a[0] in ("*", "?"), stem_a[-1] in ("*", "?")
            wild_start_b, wild_end_b = stem_b[0] in ("*", "?"), stem_b[-1] in ("*", "?")
            if (
                (not wild_start_a and wild_end_a and wild_start_b and not wild_end_b)
                or (wild_start_a and not wild_end_a and not wild_start_b and wild_end_b)
            ):
                return True

            for ta in anchors_a:
                toks_a = {tok for tok in re.split(r"[_.\-]+", ta) if len(tok) >= 2}
                for tb in anchors_b:
                    if ta == tb or ta in tb or tb in ta:
                        return True
                    toks_b = {tok for tok in re.split(r"[_.\-]+", tb) if len(tok) >= 2}
                    if toks_a & toks_b:
                        return True
            return False

    return True


def resolve_polyglot_cache_env(worktree_root: str | pathlib.Path) -> dict[str, str]:
    """Return lock-safe shared cache env vars rooted under `<worktree_root>/.shared-caches`."""
    root = pathlib.Path(worktree_root).resolve()
    caches = root / ".shared-caches"
    return {
        "UV_CACHE_DIR": str(caches / "uv"),
        "PNPM_STORE_DIR": str(caches / "pnpm"),
        "GOMODCACHE": str(caches / "gomodcache"),
        "SCCACHE_DIR": str(caches / "sccache"),
    }


def _parse_reservation_utc(raw: Any) -> datetime | None:
    """Safely parse a UTC ISO timestamp (`%Y-%m-%dT%H:%M:%SZ` or `Z` -> `+00:00`)."""
    if not isinstance(raw, str):
        return None
    val = raw.strip()
    if not val:
        return None
    try:
        dt = datetime.strptime(val, "%Y-%m-%dT%H:%M:%SZ")
        return dt.replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    parsed = _parse_iso_utc(val)
    if parsed is None:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _is_reservation_expired(entry: dict[str, Any], now: datetime | None = None) -> bool:
    """Return True when `entry` is a `reserving` record past its TTL or missing valid timestamps."""
    if not isinstance(entry, dict):
        return False
    if str(entry.get("status") or "").strip().lower() != "reserving":
        return False
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    exp_dt = _parse_reservation_utc(entry.get("reserve_expires_utc"))
    if exp_dt is not None:
        return ref_now >= exp_dt
    res_dt = _parse_reservation_utc(entry.get("reserve_utc"))
    if res_dt is not None:
        return ref_now >= (res_dt + timedelta(seconds=RESERVATION_TTL_SECONDS))
    return True


_RESERVATION_ONLY_KEYS: frozenset[str] = frozenset({
    "reservation_token",
    "reserve_utc",
    "reserve_expires_utc",
    "_reserved_previous_entry",
})


def _strip_reservation_metadata(rec: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy of `rec` without internal reservation lease fields."""
    return {k: v for k, v in rec.items() if k not in _RESERVATION_ONLY_KEYS}


def _expand_entry_ownership_for_conflict(entry: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy with `sniper_files` merged into `owned_globs` for conflict checks."""
    out = dict(entry)
    raw_globs = [str(g) for g in (out.get("owned_globs") or []) if str(g).strip()]
    if out.get("sniper"):
        sfiles = [str(f) for f in (out.get("sniper_files") or []) if str(f).strip()]
        merged: list[str] = []
        seen: set[str] = set()
        for g in raw_globs + sfiles:
            ng = normalize_owned_glob(g)
            key = ng.lower()
            if key not in seen:
                seen.add(key)
                merged.append(ng)
        if merged:
            out["owned_globs"] = merged
    return out


def _prune_expired_reservations(
    entries: list[dict[str, Any]],
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Drop expired `reserving` entries (or restore `_reserved_previous_entry` when present)."""
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    kept: list[dict[str, Any]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        if _is_reservation_expired(e, now=ref_now):
            prev = e.get("_reserved_previous_entry")
            if isinstance(prev, dict):
                kept.append(_strip_reservation_metadata(copy.deepcopy(prev)))
            continue
        kept.append(e)
    return kept


def _make_reservation_record(
    *,
    slot: str,
    owned_globs: list[str],
    ticket_issue: str = "",
    level: str = "",
    parent_conversation_id: str = "",
    parent_issue: str = "",
    output_dir: str = "",
    done_sentinel: str = "",
    now: datetime | None = None,
    base_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a pending `reserving` manifest record with a TTL and unique reservation token.

    When `base_entry` is provided (planned or `--force-relaunch` entry), preserves its
    non-reservation fields (`branch`, `worktree_path`, `brief_path`, etc.) on the active
    reservation record and snapshots it under `_reserved_previous_entry` for restoration
    on RPC failure or lease expiry.
    """
    ref_now = datetime.now(timezone.utc) if now is None else (
        now.replace(tzinfo=timezone.utc) if now.tzinfo is None else now.astimezone(timezone.utc)
    )
    exp_dt = ref_now + timedelta(seconds=RESERVATION_TTL_SECONDS)
    if isinstance(base_entry, dict):
        snapshot = _strip_reservation_metadata(copy.deepcopy(base_entry))
        rec = copy.deepcopy(snapshot)
        rec["_reserved_previous_entry"] = snapshot
    else:
        rec = {}
    rec.update({
        "status": "reserving",
        "slot": slot,
        "owned_globs": list(owned_globs),
        "ticket_issue": str(ticket_issue or "").strip(),
        "reserve_utc": ref_now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reserve_expires_utc": exp_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "reservation_token": uuid.uuid4().hex,
    })
    for k, v in (
        ("level", level),
        ("parent_conversation_id", parent_conversation_id),
        ("parent_issue", parent_issue),
        ("output_dir", output_dir),
        ("done_sentinel", done_sentinel),
    ):
        sv = str(v or "").strip()
        if sv:
            rec[k] = sv
    return rec


def _remove_reservation_by_token_locked(reg_path: pathlib.Path, reservation_token: str) -> None:
    """Release ONLY the pending `reserving` entry matching `reservation_token` under manifest lock.

    If the reservation carries `_reserved_previous_entry`, restore that original entry in-place
    instead of deleting the slot.
    """
    tok = str(reservation_token or "").strip()
    if not tok:
        return
    with _manifest_file_lock(reg_path):
        if not reg_path.is_file():
            return
        loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            return
        convs = _safe_list(loaded.get("conversations"))
        filtered: list[Any] = []
        changed = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() == "reserving"
                and str(c.get("reservation_token") or "").strip() == tok
            ):
                changed = True
                prev = c.get("_reserved_previous_entry")
                if isinstance(prev, dict):
                    filtered.append(_strip_reservation_metadata(copy.deepcopy(prev)))
                continue
            filtered.append(c)
        if changed:
            loaded["conversations"] = filtered
            _atomic_write_json(reg_path, loaded)


def _entry_has_settled_done(entry: dict[str, Any]) -> bool:
    """Return True when an entry's DONE.json exists on disk with a valid terminal status matching its identity."""
    if not isinstance(entry, dict):
        return False
    raw_done = str(entry.get("done_sentinel") or "").strip()
    if raw_done:
        done_path: pathlib.Path | None = pathlib.Path(raw_done)
    else:
        raw_out = str(entry.get("output_dir") or "").strip()
        done_path = (pathlib.Path(raw_out) / "DONE.json") if raw_out else None
    if done_path is None or not done_path.is_file():
        return False
    done_data = _read_json_dict_quiet(done_path)
    if not done_data:
        return False
    status = str(done_data.get("status") or "").strip().lower()
    if status not in VALID_DONE_STATUSES:
        return False
    entry_cid = str(entry.get("conversation_id") or "").strip()
    if entry_cid:
        return str(done_data.get("conversation_id") or "").strip() == entry_cid
    entry_slot = str(entry.get("slot") or "").strip()
    if entry_slot:
        return str(done_data.get("slot") or "").strip() == entry_slot
    return True


def _can_share_l3_parent_ticket(
    existing_entry: dict[str, Any],
    candidate_entry: dict[str, Any],
) -> bool:
    """Return True only when two explicit L3 entries may share a parent ticket in the same registry."""
    if not isinstance(existing_entry, dict) or not isinstance(candidate_entry, dict):
        return False
    ex_lvl = str(existing_entry.get("level") or existing_entry.get("pcp_level") or "").strip().lower()
    ca_lvl = str(candidate_entry.get("level") or candidate_entry.get("pcp_level") or "").strip().lower()
    if ex_lvl != "l3" or ca_lvl != "l3":
        return False
    ex_pcid = str(existing_entry.get("parent_conversation_id") or existing_entry.get("parent_cid") or "").strip()
    ca_pcid = str(candidate_entry.get("parent_conversation_id") or candidate_entry.get("parent_cid") or "").strip()
    if ex_pcid and ca_pcid:
        return ex_pcid == ca_pcid
    ex_pissue = str(existing_entry.get("parent_issue") or "").strip().lstrip("#").strip()
    ca_pissue = str(candidate_entry.get("parent_issue") or "").strip().lstrip("#").strip()
    if ex_pissue and ca_pissue:
        return ex_pissue == ca_pissue
    return True


def _validate_reservation_conflicts(
    existing_entries: list[dict[str, Any]],
    candidate_entries: list[dict[str, Any]],
    *,
    allow_overlap: bool = False,
    reject_same_slot: bool = True,
    now: datetime | None = None,
) -> None:
    """Validate slot, ticket_issue, and owned_globs conflicts against active + non-expired reserving entries."""
    active_existing: list[dict[str, Any]] = []
    for e in _prune_expired_reservations(existing_entries, now=now):
        status = str(e.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        if status != "reserving" and _entry_has_settled_done(e):
            continue
        if status != "reserving" and not e.get("conversation_id") and status not in ("launched", "running", "active"):
            continue
        active_existing.append(_expand_entry_ownership_for_conflict(e))

    seen_slots: dict[str, str] = {}
    seen_tickets: dict[str, list[dict[str, Any]]] = {}
    for e in active_existing:
        slot = str(e.get("slot") or "<unnamed>").strip()
        status = str(e.get("status") or "").strip().lower()
        seen_slots[slot] = status
        tk = str(e.get("ticket_issue") or "").strip().lstrip("#").strip()
        if tk:
            seen_tickets.setdefault(tk, []).append(e)

    cand_slots: set[str] = set()
    for c in candidate_entries:
        slot = str(c.get("slot") or "<unnamed>").strip()
        if slot in cand_slots:
            raise ValueError(f"Duplicate target slot {slot!r} in launch request.")
        cand_slots.add(slot)
        if slot in seen_slots:
            ex_status = seen_slots[slot]
            if ex_status == "reserving":
                raise ValueError(
                    f"Slot {slot!r} already has an active pending reservation."
                )
            if reject_same_slot:
                raise ValueError(
                    f"Slot {slot!r} is already active (status={ex_status or 'launched'!r})."
                )
        tk = str(c.get("ticket_issue") or "").strip().lstrip("#").strip()
        if tk:
            for holder_entry in seen_tickets.get(tk, []):
                h_slot = str(holder_entry.get("slot") or "<unnamed>").strip()
                if h_slot != slot and not _can_share_l3_parent_ticket(holder_entry, c):
                    raise ValueError(
                        f"Ticket issue #{tk} is already bound to active/reserving slot {h_slot!r} "
                        f"(cannot also bind slot {slot!r})."
                    )
            seen_tickets.setdefault(tk, []).append(c)

    assert_no_owned_glob_overlaps(
        active_existing + list(candidate_entries),
        allow_overlap=allow_overlap,
    )


def find_owned_glob_overlaps(
    entries: list[dict[str, Any]],
    *,
    repo_root: str | pathlib.Path | None = None,
) -> list[dict[str, Any]]:
    """Compare all active entries declaring non-empty `owned_globs`. Returns conflicting pairs."""
    active: list[tuple[str, list[str]]] = []
    for e in entries:
        if not isinstance(e, dict):
            continue
        status = str(e.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        e_exp = _expand_entry_ownership_for_conflict(e)
        raw_globs = e_exp.get("owned_globs")
        if not isinstance(raw_globs, list) or not raw_globs:
            continue
        norm_globs = [normalize_owned_glob(str(g)) for g in raw_globs if str(g).strip()]
        if not norm_globs:
            continue
        active.append((str(e.get("slot") or "<unnamed>"), norm_globs))

    overlaps: list[dict[str, Any]] = []
    for i in range(len(active)):
        slot_a, globs_a = active[i]
        for j in range(i + 1, len(active)):
            slot_b, globs_b = active[j]
            if slot_a == slot_b:
                continue
            for ga in globs_a:
                for gb in globs_b:
                    if globs_may_overlap(ga, gb, repo_root=repo_root):
                        overlaps.append({
                            "slot_a": slot_a,
                            "slot_b": slot_b,
                            "glob_a": ga,
                            "glob_b": gb,
                        })
    return overlaps


def assert_no_owned_glob_overlaps(
    entries: list[dict[str, Any]],
    *,
    allow_overlap: bool = False,
    repo_root: str | pathlib.Path | None = None,
) -> None:
    """Raise ValueError naming conflicting slots and globs unless allow_overlap=True."""
    if allow_overlap:
        return
    overlaps = find_owned_glob_overlaps(entries, repo_root=repo_root)
    if overlaps:
        details = "; ".join(
            f"{ov['slot_a']}:{ov['glob_a']} <-> {ov['slot_b']}:{ov['glob_b']}"
            for ov in overlaps
        )
        raise ValueError(
            f"Refusing to launch overlapping owned_globs ({details}). "
            "Partition disjoint files or pass `--allow-glob-overlap` explicitly."
        )


def _is_read_only_entry(entry: dict[str, Any]) -> bool:
    """Return True when a manifest slot or card is explicitly marked read-only."""
    return (
        entry.get("read_only") is True
        or str(entry.get("mode") or "").strip().lower() == "read_only"
    )


def evaluate_manifest_topology(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Detect redundant or unscoped overlapping slots in a launch manifest (Brooks's Law check).

    Checks active entries (excluding TERMINAL_SHIFT_STATUSES) for:
      1. Multiple active slots sharing the same (role, issue) without disjoint owned_globs.
      2. More than one active builder slot with empty owned_globs on the same epic or manifest.
      3. Multiple active slots sharing the same (role, epic) with no issue and non-disjoint owned_globs.
    """
    if not isinstance(manifest, dict):
        return []
    raw_entries = manifest.get("conversations")
    if not isinstance(raw_entries, list):
        return []

    def _pair_disjoint(globs_a: list[str], globs_b: list[str]) -> bool:
        if not globs_a or not globs_b:
            return False
        for ga in globs_a:
            for gb in globs_b:
                if globs_may_overlap(ga, gb):
                    return False
        return True

    active_items: list[dict[str, Any]] = []
    for entry in raw_entries:
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        slot = str(entry.get("slot") or "<unnamed>").strip() or "<unnamed>"
        tags = list(entry.get("tags") or [])
        inferred_lvl, inferred_role = pcp_engine.infer_level_and_role(
            slot=slot,
            tags=tags,
            title=str(entry.get("title") or ""),
        )
        role = normalize_composable_role(str(entry.get("role") or inferred_role))
        epic = str(
            entry.get("epic_issue")
            or manifest.get("epic_issue")
            or entry.get("parent_issue")
            or manifest.get("parent_issue")
            or ""
        ).strip()
        issue = str(entry.get("ticket_issue") or "").strip()
        raw_globs = [str(g) for g in (entry.get("owned_globs") or []) if str(g).strip()]
        if entry.get("sniper") and entry.get("sniper_files"):
            raw_globs.extend(str(g) for g in entry["sniper_files"] if str(g).strip())
        norm_globs: list[str] = []
        for rg in raw_globs:
            try:
                norm_globs.append(normalize_owned_glob(rg))
            except ValueError:
                continue
        active_items.append({
            "slot": slot,
            "level": str(entry.get("level") or inferred_lvl),
            "role": role,
            "epic": epic,
            "issue": issue,
            "owned_globs": list(dict.fromkeys(norm_globs)),
            "read_only": entry.get("read_only") is True,
            "mode": str(entry.get("mode") or "").strip(),
        })

    warnings: list[dict[str, Any]] = []

    by_role_issue: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if item["issue"]:
            by_role_issue.setdefault((item["role"], item["issue"]), []).append(item)
    for (role, issue), grp in by_role_issue.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_issue",
                        "role": role,
                        "issue": issue,
                        "epic": a["epic"] or b["epic"],
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share issue #{issue} without disjoint owned_globs."
                        ),
                    })

    unscoped_builders_by_epic: dict[str, list[dict[str, Any]]] = {}
    for item in active_items:
        if item["role"] == "builder" and not item["owned_globs"]:
            epic_key = item["epic"] or "<manifest>"
            unscoped_builders_by_epic.setdefault(epic_key, []).append(item)
    flagged_unscoped_builder_epics: set[str] = set()
    for epic_key, grp in unscoped_builders_by_epic.items():
        if len(grp) > 1:
            flagged_unscoped_builder_epics.add(epic_key)
            slot_names = [x["slot"] for x in grp]
            scope_desc = f"epic #{epic_key}" if epic_key != "<manifest>" else "this manifest"
            warnings.append({
                "code": "unscoped_parallel_builders",
                "role": "builder",
                "epic": "" if epic_key == "<manifest>" else epic_key,
                "slots": slot_names,
                "message": (
                    f"Brooks's Law warning: {len(grp)} active builder slots "
                    f"({', '.join(slot_names)}) on {scope_desc} have empty owned_globs."
                ),
            })

    by_role_epic: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for item in active_items:
        if _is_read_only_entry(item):
            continue
        if item["epic"] and not item["issue"]:
            by_role_epic.setdefault((item["role"], item["epic"]), []).append(item)
    for (role, epic), grp in by_role_epic.items():
        if len(grp) < 2:
            continue
        for i in range(len(grp)):
            for j in range(i + 1, len(grp)):
                a, b = grp[i], grp[j]
                if a["slot"] == b["slot"]:
                    continue
                if (
                    role == "builder"
                    and epic in flagged_unscoped_builder_epics
                    and not a["owned_globs"]
                    and not b["owned_globs"]
                ):
                    continue
                if not _pair_disjoint(a["owned_globs"], b["owned_globs"]):
                    warnings.append({
                        "code": "duplicate_role_epic",
                        "role": role,
                        "issue": "",
                        "epic": epic,
                        "slots": [a["slot"], b["slot"]],
                        "message": (
                            f"Brooks's Law warning: multiple active {role!r} slots "
                            f"({a['slot']}, {b['slot']}) share epic #{epic} without disjoint owned_globs."
                        ),
                    })

    return warnings


def normalize_composable_role(role: str) -> str:
    """Normalize role slug (lowercase, '-'/' ' -> '_', collapse duplicate '_')."""
    import re

    val = str(role or "").strip().lower().replace("-", "_").replace(" ", "_")
    val = re.sub(r"_+", "_", val).strip("_")
    return val or "coordinator"


def _map_role_for_pcp_engine(role: str) -> str:
    norm = normalize_composable_role(role)
    valid_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if norm in valid_roles:
        return norm
    return _PCP_ENGINE_ROLE_FALLBACKS.get(norm, "coordinator")


_CODEL_DETECTORS: dict[str, Any] = {}
_LAST_DISPATCH_POLICY: dict[str, Any] = {}


def get_last_dispatch_policy() -> dict[str, Any]:
    """Return a deep copy of the last computed CoDel/AIMD/USL dispatch policy."""
    return copy.deepcopy(_LAST_DISPATCH_POLICY)


def reset_dispatch_policy_state() -> None:
    """Clear persistent CoDel detector and last dispatch policy state."""
    _CODEL_DETECTORS.clear()
    _LAST_DISPATCH_POLICY.clear()


def route_model_for_role(
    level: str,
    role: str,
    *,
    explicit: str = "",
    tags: list[str] | None = None,
    cwd: pathlib.Path | None = None,
    slot: str | None = None,
    epic: str | int | None = None,
    path: str | None = None,
    requested_gear: str | None = None,
    routing_state_path: pathlib.Path | str | None = None,
    task_context: dict[str, Any] | None = None,
    sojourn_time_s: float | None = None,
    current_concurrency: int | None = None,
    now_s: float | None = None,
    active_children: int | None = None,
    queue_depth: int | None = None,
    error_ratio: float | None = None,
    usl_alpha: float | None = None,
    usl_beta: float | None = None,
    title: str = "",
    brief_text: str = "",
    owned_globs: list[str] | None = None,
    retry_count: int = 0,
    use_jev: bool = True,
    emit_ledger: bool = True,
) -> str:
    """Select the cheapest policy-compliant model for (level, role, tags).

    Reads `models.role_overrides` defensively from `config_loader.load_config(cwd)`,
    integrates `gear_shifting` (`resolve_gear`, `AdaptiveGearController`,
    `CoDelQueueDetector`, `aimd_concurrency_step`, `usl_n_peak`) and `RoutingEconomy`
    when state/metrics are available (fail-open on missing state), routes
    `chief_of_staff` to cheap worker tier even at L1 when unconfigured, supports
    `level='l3'` safely with fallback defaults, and always enforces banned-model
    and allowlist rules fail-closed via `validate_child_model`.
    """
    global _LAST_DISPATCH_POLICY
    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    allow_l0 = norm_lvl == "l0"
    cfg = config_loader.load_config(cwd)
    models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
    role_overrides = models_cfg.get("role_overrides") if isinstance(models_cfg.get("role_overrides"), dict) else {}
    norm_overrides = {normalize_composable_role(k): str(v or "").strip() for k, v in role_overrides.items() if str(v or "").strip()}

    explicit_stripped = explicit.strip()
    is_explicit_pin = bool(explicit_stripped) and explicit_stripped.lower() != "auto"
    if is_explicit_pin and isinstance(_LAST_DISPATCH_POLICY, dict):
        _LAST_DISPATCH_POLICY.pop("auto_transmission", None)

    # Optional fail-open gear & queue telemetry resolution (does not override explicit model or role_overrides).
    gear_info: dict[str, Any] | None = None
    if resolve_gear is not None and not is_explicit_pin:
        try:
            gear_info = resolve_gear(
                cfg=cfg,
                slot=slot,
                epic=epic,
                path=path,
                requested_gear=requested_gear,
                override=bool(requested_gear),
            )
            if (
                AdaptiveGearController is not None
                and sojourn_time_s is not None
                and CoDelQueueDetector is not None
                and aimd_concurrency_step is not None
                and usl_n_peak is not None
            ):
                detector_key = str(slot or (f"epic:{epic}" if epic is not None else "") or norm_lvl or "org")
                det = _CODEL_DETECTORS.get(detector_key)
                if det is None:
                    det = CoDelQueueDetector()
                    _CODEL_DETECTORS[detector_key] = det
                eff_now_s = float(now_s) if now_s is not None else time.monotonic()
                sojourn_f = float(sojourn_time_s)
                drop = bool(det.update(sojourn_f, now_s=eff_now_s))

                ctx = task_context if isinstance(task_context, dict) else {}
                cur_n = max(1, int(current_concurrency if current_concurrency is not None else (active_children or 1)))
                q_depth = float(queue_depth if queue_depth is not None else ctx.get("queue_depth", 0) or 0)
                act_ch = float(active_children if active_children is not None else ctx.get("active_children", cur_n) or cur_n)
                err_r = float(error_ratio if error_ratio is not None else ctx.get("error_ratio", 0.0) or 0.0)
                if usl_alpha is not None:
                    alpha_f = max(0.0, min(0.95, float(usl_alpha)))
                else:
                    alpha_f = max(0.0, min(0.95, 0.02 + min(0.4, q_depth * 0.02) + min(0.3, max(0.0, sojourn_f) / 600.0) + min(0.23, max(0.0, err_r) * 0.5)))
                if usl_beta is not None:
                    beta_f = max(0.0001, min(1.0, float(usl_beta)))
                else:
                    beta_f = max(0.0001, min(1.0, 0.005 + min(0.25, max(0.0, act_ch - 1.0) * 0.005) + min(0.2, max(0.0, err_r) * 0.1)))

                n_pk = usl_n_peak(alpha_f, beta_f)
                rec_n = aimd_concurrency_step(cur_n, sojourn_f, n_peak=n_pk, codel_drop=drop)
                _LAST_DISPATCH_POLICY = {
                    "gear": str(gear_info.get("gear") or "") if isinstance(gear_info, dict) else "",
                    "gear_models": dict(gear_info.get("models") or {}) if isinstance(gear_info, dict) and isinstance(gear_info.get("models"), dict) else {},
                    "codel_drop": drop,
                    "usl_alpha": alpha_f,
                    "usl_beta": beta_f,
                    "n_peak": n_pk,
                    "recommended_concurrency": rec_n,
                    "current_concurrency": cur_n,
                    "sojourn_time_s": sojourn_f,
                    "detector_key": detector_key,
                    "now_s": eff_now_s,
                }
        except Exception:
            gear_info = None

    # Optional fail-open RoutingEconomy selection when routing state file exists.
    economy_model = ""
    if (
        RoutingEconomy is not None
        and not is_explicit_pin
        and norm_role not in norm_overrides
        and norm_lvl != "l0"
        and routing_state_path is not None
    ):
        state_p = pathlib.Path(routing_state_path)
        if state_p.is_file():
            try:
                econ = RoutingEconomy(state_path=state_p)
                if getattr(econ, "mode", "shadow") == "active":
                    decision = econ.select_arm(task_context or {}, is_child=not allow_l0)
                    cand_model = str(getattr(decision, "model_or_tool", "") or "").strip()
                    if cand_model and cand_model != "local_jev_rule":
                        try:
                            resolved_cand = config_loader.resolve_model_alias(cand_model, cfg)
                            validate_child_model(resolved_cand, allow_l0=allow_l0, cwd=cwd)
                            economy_model = resolved_cand
                        except Exception:
                            economy_model = ""
            except Exception:
                economy_model = ""

    auto_tx_model = ""
    if (
        not is_explicit_pin
        and bool((cfg.get("gear_state") if isinstance(cfg.get("gear_state"), dict) else {}).get("auto_transmission", True))
        and norm_role not in norm_overrides
        and select_transmission_gear_and_model is not None
    ):
        try:
            tx_decision = select_transmission_gear_and_model(
                level=norm_lvl,
                role=norm_role,
                title=title,
                brief_text=brief_text,
                owned_globs=owned_globs,
                retry_count=retry_count,
                cfg=cfg,
                cwd=cwd,
                use_jev=use_jev,
                emit_ledger=emit_ledger,
                explicit_model="",
                requested_gear=requested_gear,
                slot=slot,
                epic=epic,
            )
            tx_dict = (
                tx_decision.to_dict()
                if hasattr(tx_decision, "to_dict")
                else (dict(tx_decision) if isinstance(tx_decision, dict) else {})
            )
            cand_at = str(tx_dict.get("selected_model") or "").strip()
            if cand_at:
                resolved_at = config_loader.resolve_model_alias(cand_at, cfg)
                validate_child_model(resolved_at, allow_l0=allow_l0, cwd=cwd)
                auto_tx_model = resolved_at
                tx_dict["selected_model"] = resolved_at
                if not isinstance(_LAST_DISPATCH_POLICY, dict):
                    _LAST_DISPATCH_POLICY = {}
                _LAST_DISPATCH_POLICY = {**_LAST_DISPATCH_POLICY, "auto_transmission": tx_dict}
        except Exception:
            auto_tx_model = ""

    gear_model = ""
    if (
        not is_explicit_pin
        and norm_role not in norm_overrides
        and not economy_model
        and requested_gear
        and isinstance(gear_info, dict)
        and isinstance(gear_info.get("models"), dict)
    ):
        tier_key = "worker" if norm_lvl == "worker" or norm_role == "chief_of_staff" else norm_lvl
        raw_gm = gear_info["models"].get(tier_key)
        cand_gm = ""
        if isinstance(raw_gm, (list, tuple)) and raw_gm:
            cand_gm = str(raw_gm[0] or "").strip()
        elif isinstance(raw_gm, str):
            cand_gm = raw_gm.strip()
        if cand_gm:
            try:
                resolved_gm = config_loader.resolve_model_alias(cand_gm, cfg)
                validate_child_model(resolved_gm, allow_l0=allow_l0, cwd=cwd)
                gear_model = resolved_gm
            except Exception:
                gear_model = ""

    if is_explicit_pin:
        model = config_loader.resolve_model_alias(explicit_stripped, cfg)
    elif norm_role in norm_overrides:
        raw_ov = norm_overrides[norm_role]
        if raw_ov.lower() in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent"):
            model = _resolve_tier_model_safe(raw_ov.lower(), cfg=cfg, cwd=cwd)
        else:
            model = config_loader.resolve_model_alias(raw_ov, cfg)
    elif economy_model:
        model = economy_model
    elif auto_tx_model:
        model = auto_tx_model
    elif gear_model:
        model = gear_model
    elif norm_lvl == "l0":
        model = config_loader.resolve_model("l0", cfg=cfg)
    elif norm_lvl == "l3":
        model = _resolve_tier_model_safe("l3", cfg=cfg, cwd=cwd)
    elif norm_role == "chief_of_staff":
        model = config_loader.resolve_model("worker", cfg=cfg)
    elif norm_lvl == "l1":
        model = config_loader.resolve_model("l1", cfg=cfg)
    elif norm_lvl in ("l2", "worker"):
        norm_tags = {normalize_composable_role(t) for t in (tags or []) if str(t).strip()}
        if norm_role in CHEAP_WORKER_ROLES or bool(norm_tags & CHEAP_WORKER_ROLES):
            model = config_loader.resolve_model("worker", cfg=cfg)
        else:
            model = resolve_default_model(norm_lvl, cwd=cwd)
    else:
        model = resolve_default_model(norm_lvl, cwd=cwd)

    validate_child_model(model, allow_l0=allow_l0, cwd=cwd)
    return model


def build_dry_role_prompt(
    brief_text: str,
    *,
    level: str,
    role: str,
    plugin_root: pathlib.Path | None = None,
) -> str:
    """Zero-boilerplate DRY spawning helper (strictly read-only on `pcp/**`).

    Dynamically loads `<plugin_root>/pcp/levels/<norm_level>.md` and
    `<plugin_root>/pcp/roles/<norm_role>.md` if present on disk; falls back to a concise
    built-in header when a role/level file is missing. Preserves `/swarm` on line 1.
    """
    norm_lvl = normalize_bus_level(level)
    norm_role = normalize_composable_role(role)
    root = pathlib.Path(plugin_root) if plugin_root else pcp_engine.resolve_plugin_root()
    parts: list[str] = []

    level_path = root / "pcp" / "levels" / f"{norm_lvl}.md"
    if level_path.is_file():
        lvl_txt = level_path.read_text(encoding="utf-8-sig").strip()
        if lvl_txt:
            parts.append(lvl_txt)
    else:
        parts.append(
            f"## Level Contract: {norm_lvl.upper()}\n"
            f"Operate strictly within {norm_lvl.upper()} scope, routing, and reporting rules."
        )

    role_path = root / "pcp" / "roles" / f"{norm_role}.md"
    if role_path.is_file():
        role_txt = role_path.read_text(encoding="utf-8-sig").strip()
        if role_txt:
            parts.append(role_txt)
    else:
        parts.append(
            f"## Role Contract: {norm_role}\n"
            f"Execute this shift in the `{norm_role}` role with evidence-first precision."
        )

    header = "\n\n".join(parts).strip()
    if not header:
        return brief_text
    body = brief_text.strip()
    if body.startswith("/swarm"):
        first_nl = body.find("\n")
        if first_nl == -1:
            return f"{body}\n\n{header}\n"
        rest = body[first_nl + 1 :].lstrip()
        return f"{body[:first_nl]}\n\n{header}\n\n{rest}\n" if rest else f"{body[:first_nl]}\n\n{header}\n"
    return f"{header}\n\n{brief_text}"


def _parse_positive_int(raw: Any) -> int | None:
    """Parse a positive integer (>= 1), rejecting booleans and malformed values."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw >= 1 else None
    if isinstance(raw, str):
        try:
            val = int(raw.strip())
        except ValueError:
            return None
        return val if val >= 1 else None
    return None


def resolve_sniper_max_files(
    cwd: str | pathlib.Path | None = None,
    *,
    cfg: dict[str, Any] | None = None,
) -> int:
    """Resolve the configured sniper file cap with strict precedence.

    Precedence:
    1. `topology.sniper_max_files` (per-repo override)
    2. `adaptive_topology.sniper_max_files` (canonical plugin config default)
    3. `DEFAULT_SNIPER_MAX_FILES` (fallback)

    Invalid or non-positive values fall through to the next source.
    Does not read `operational_caps.max_sniper_files`.
    """
    if cfg is None:
        try:
            loaded_cfg = config_loader.load_config(str(cwd) if cwd else None)
        except Exception:
            return DEFAULT_SNIPER_MAX_FILES
    else:
        loaded_cfg = cfg
    if not isinstance(loaded_cfg, dict):
        return DEFAULT_SNIPER_MAX_FILES
    for section_name in ("topology", "adaptive_topology"):
        section = loaded_cfg.get(section_name)
        if not isinstance(section, dict):
            continue
        parsed = _parse_positive_int(section.get("sniper_max_files"))
        if parsed is not None:
            return parsed
    return DEFAULT_SNIPER_MAX_FILES


def validate_sniper_scope(
    files: list[str],
    *,
    max_files: int | None = None,
    cwd: str | pathlib.Path | None = None,
) -> list[str]:
    """Normalize and deduplicate sniper target files. Reject empty or > eff_max files."""
    if max_files is not None:
        eff_max = int(max_files)
    elif cwd is not None:
        eff_max = resolve_sniper_max_files(cwd=cwd)
    else:
        eff_max = MAX_SNIPER_FILES
    normalized: list[str] = []
    seen: set[str] = set()
    for raw in files or []:
        norm = normalize_owned_glob(str(raw))
        key = norm.lower()
        if key not in seen:
            seen.add(key)
            normalized.append(norm)
    if not normalized:
        raise ValueError("Sniper mode requires at least 1 target file via `--sniper-file`.")
    if len(normalized) > eff_max:
        raise ValueError(
            f"Sniper mode is restricted to <={eff_max} files (got {len(normalized)}: {normalized}). "
            "Use a standard 4-tier L2 shift for broader changes."
        )
    return normalized


def _patch_written_shift_cards(written_cards: list[pathlib.Path], extra: dict[str, Any]) -> None:
    updates = {k: v for k, v in extra.items() if v is not None and v != ""}
    if not updates:
        return
    for cp in written_cards:
        try:
            if not cp.is_file():
                continue
            data = json.loads(cp.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            data.update(updates)
            _atomic_write_json(cp, data)
        except Exception:
            pass


class PostCreateVerificationError(RuntimeError):
    """Raised when CreateConversation returned a conversation that failed post-create checks."""

    def __init__(self, message: str, *, conversation_id: str = "", returned_model: str = "") -> None:
        super().__init__(message)
        self.conversation_id = str(conversation_id or "").strip()
        self.returned_model = str(returned_model or "").strip()


def _verify_returned_model(
    conv: dict[str, Any],
    requested: str,
    *,
    allow_l0: bool = False,
    level: str = "",
    allowed_models: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    cwd: pathlib.Path | None = None,
) -> None:
    conv_d = _safe_dict(conv)
    returned = str(
        conv_d.get("model")
        or _safe_dict(conv_d.get("metadata")).get("model")
        or _safe_dict(conv_d.get("state")).get("model")
        or ""
    ).strip().lower()
    if not returned:
        return
    eff_allow_l0 = bool(allow_l0) or (
        bool(str(level or "").strip()) and normalize_bus_level(level) == "l0"
    )
    cfg = config_loader.load_config(cwd)
    banned, _ = config_loader.is_model_banned(returned, allow_l0=eff_allow_l0, cwd=cwd, cfg=cfg)
    if banned:
        cid = str(conv_d.get("id") or "").strip()
        raise PostCreateVerificationError(
            f"ConversationService returned banned model {returned!r} (requested {requested!r})"
            + (f" (conversation_id={cid!r})" if cid else "")
            + ".",
            conversation_id=cid,
            returned_model=returned,
        )
    if allowed_models is not None:
        allowset = {str(m).strip().lower() for m in allowed_models if str(m).strip()}
    else:
        base_set = ALLOWED_L0_MODELS if eff_allow_l0 else ALLOWED_CHILD_MODELS
        allowset = {str(m).strip().lower() for m in base_set if str(m).strip()}
        allowset.update(
            str(m).strip().lower()
            for m in config_loader.resolve_allowed_models(allow_l0=eff_allow_l0, cfg=cfg)
            if str(m).strip()
        )
        models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
        extra_key = "allowed_l0_models" if eff_allow_l0 else "allowed_child_models"
        raw_extra = models_cfg.get(extra_key)
        if isinstance(raw_extra, (list, tuple, set, frozenset)):
            allowset.update(str(m).strip().lower() for m in raw_extra if str(m).strip())
    if allowset and returned not in allowset:
        cid = str(conv_d.get("id") or "").strip()
        raise PostCreateVerificationError(
            f"ConversationService returned non-allowlisted model {returned!r} "
            f"(requested {requested!r}, allow_l0={eff_allow_l0}, allowed={sorted(allowset)})"
            + (f" (conversation_id={cid!r})" if cid else "")
            + ".",
            conversation_id=cid,
            returned_model=returned,
        )


def _is_not_found_error(exc: BaseException) -> bool:
    """Return True if an exception indicates a missing/404 conversation."""
    msg = str(exc or "").lower()
    return "http 404" in msg or "not_found" in msg or "not found" in msg


def _should_auto_pin_level(
    level: str,
    *,
    is_sniper: bool = False,
    ephemeral: bool = False,
) -> bool:
    """Auto-pin only active L0/L1 non-sniper, non-ephemeral conversations."""
    if is_sniper or ephemeral:
        return False
    return normalize_bus_level(level) in ("l0", "l1")


def _apply_conversation_pin(
    cid: str,
    *,
    pinned: bool,
    archived: bool = False,
    title: str = "",
    tags: list[str] | None = None,
    call_cs_fn: Any = None,
) -> dict[str, Any]:
    """Apply pinned/archived annotations to a conversation via ConversationService."""
    return org_bus_supervisor._apply_conversation_pin(
        cid,
        pinned=pinned,
        archived=archived,
        title=title,
        tags=tags,
        call_cs_fn=call_cs_fn or call_cs,
    )


def create_full_conversation(
    *,
    project_id: str,
    title: str,
    model: str,
    tags: list[str],
    prompt_text: str,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
    level: str = "",
    is_sniper: bool = False,
    ephemeral: bool = False,
    auto_pin: bool | None = None,
) -> tuple[dict[str, Any], str]:
    validate_child_model(model, allow_l0=allow_l0, cwd=cwd)
    payload = {
        "projectId": project_id,
        "title": title,
        "model": model,
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    # Never silently downgrade or retry on HTTP 5xx (risks duplicate children or unverified alias routing!)
    resp = call_cs("CreateConversation", payload)
    conv = _safe_dict(resp.get("conversation")) if isinstance(resp, dict) and "conversation" in resp else _safe_dict(resp)
    _verify_returned_model(conv, model, allow_l0=allow_l0, level=level, cwd=cwd)
    if auto_pin is not None or bool(str(level or "").strip()) or bool(ephemeral):
        pin = bool(auto_pin) if auto_pin is not None else _should_auto_pin_level(
            level, is_sniper=is_sniper, ephemeral=ephemeral
        )
        cid = str(conv.get("id") or "").strip()
        if cid:
            try:
                _apply_conversation_pin(
                    cid,
                    pinned=pin,
                    archived=False,
                    title=title,
                    tags=tags,
                    call_cs_fn=call_cs,
                )
            except BaseException as pin_exc:
                if not getattr(pin_exc, "conversation_id", ""):
                    try:
                        setattr(pin_exc, "conversation_id", cid)
                    except Exception:
                        pass
                raise
    return conv, model


@contextlib.contextmanager
def ephemeral_conversation(
    *,
    project_id: str,
    title: str,
    model: str,
    tags: list[str] | None = None,
    prompt_text: str,
    level: str = "L3",
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
    prefix: str = "[EPHEMERAL-DONE]",
) -> Iterator[tuple[dict[str, Any], str]]:
    """Create an unpinned ephemeral conversation and guarantee archive+unpin on exit."""
    conv, used_model = create_full_conversation(
        project_id=project_id,
        title=title,
        model=model,
        tags=list(tags or []),
        prompt_text=prompt_text,
        allow_l0=allow_l0,
        cwd=cwd,
        level=level,
        ephemeral=True,
    )
    try:
        yield conv, used_model
    finally:
        cid = str(conv.get("id") or "").strip()
        if cid:
            try:
                ann: dict[str, Any] = {"pinned": False, "archived": True}
                try:
                    d = _safe_dict(call_cs("GetConversation", {"conversationId": cid}))
                    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
                    old_ann = _safe_dict(c.get("annotations"))
                    old_title = str(old_ann.get("title") or title or cid)
                    ann["title"] = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
                    old_tags = list(_safe_list(old_ann.get("tags")) or list(tags or []))
                    if "ephemeral-done" not in old_tags:
                        old_tags.append("ephemeral-done")
                    ann["tags"] = old_tags
                except Exception as exc:
                    if _is_not_found_error(exc):
                        ann = {}
                if ann:
                    call_cs("UpdateConversation", {"conversationId": cid, "annotations": ann})
            except Exception:
                # Teardown must never mask the caller's exception (including 404).
                pass


def _atomic_write_json(path: pathlib.Path, obj: Any) -> None:
    org_bus_supervisor._atomic_write_json(path, obj)


def _resolve_primary_repo_root(ws_root: pathlib.Path | None) -> pathlib.Path | None:
    """If `ws_root` is a linked git worktree, return the primary repository root via `--git-common-dir`."""
    if ws_root is None:
        return None
    try:
        resolved_ws = ws_root.resolve()
    except OSError:
        return None
    rc, out, _ = _run_cmd_capture(["git", "-C", str(resolved_ws), "rev-parse", "--git-common-dir"])
    if rc != 0 or not out.strip():
        return None
    common_dir = pathlib.Path(out.strip())
    if not common_dir.is_absolute():
        common_dir = (resolved_ws / common_dir)
    try:
        common_dir = common_dir.resolve()
    except OSError:
        return None
    primary_root = common_dir.parent if common_dir.name == ".git" else common_dir
    if not primary_root.exists():
        return None
    if _norm_dedup_path_key(primary_root) == _norm_dedup_path_key(resolved_ws):
        return None
    return primary_root


def _index_shift_card_to_central_dir(
    card: dict[str, Any],
    written_cards: list[pathlib.Path],
    *,
    ws_root: pathlib.Path | None,
    explicit_shifts_dir: str = "",
    no_central_index: bool = False,
) -> list[pathlib.Path]:
    """When launching against a git worktree, ALSO index `<cid>.json` into the primary repo's central shifts dir unless `--no-central-index` is set."""
    cid = str(card.get("conversation_id") or "").strip()
    if not cid or no_central_index:
        return written_cards
    primary_root = _resolve_primary_repo_root(ws_root if ws_root is not None else pathlib.Path.cwd())
    if primary_root is None:
        return written_cards
    try:
        primary_cfg = config_loader.load_config(primary_root)
        primary_paths = config_loader.resolve_paths(primary_root, cfg=primary_cfg)
        raw_sdir = str(primary_paths.get("shifts_dir") or "").strip()
        raw_ops = str(primary_paths.get("ops_runtime_dir") or "").strip()
        if raw_sdir:
            central_sdir = pathlib.Path(raw_sdir).resolve()
        elif raw_ops:
            central_sdir = (pathlib.Path(raw_ops) / "shifts").resolve()
        else:
            central_sdir = pcp_engine.resolve_shifts_dir(primary_root, org_cfg=primary_cfg).resolve()
    except Exception:
        central_sdir = pcp_engine.resolve_shifts_dir(primary_root).resolve()

    central_card = central_sdir / f"{cid}.json"
    existing_keys = {_norm_dedup_path_key(p) for p in written_cards}
    if _norm_dedup_path_key(central_card) in existing_keys:
        return written_cards
    _atomic_write_json(central_card, card)
    return list(written_cards) + [central_card]


def _commit_reservation_record_locked(
    reg_path: pathlib.Path,
    *,
    proj_id: str,
    slot: str,
    reservation_token: str,
    rec: dict[str, Any],
) -> None:
    """Replace ONLY the live `reserving` entry matching `reservation_token` in-place under lock.

    Raises `RuntimeError` (without modifying the file) if the matching reservation token
    is no longer present in `conversations` — never appends or overwrites a newer owner.
    """
    tok = str(reservation_token or "").strip()
    cid_val = str(rec.get("conversation_id") or "").strip()
    clean_rec = _strip_reservation_metadata(rec)
    if not tok:
        raise RuntimeError(
            f"Lost reservation ownership for slot {slot!r} (empty reservation_token)"
            + (f" (conversation_id={cid_val!r})" if cid_val else "")
            + "; refusing to commit stale launch record."
        )
    with _manifest_file_lock(reg_path):
        if not reg_path.is_file():
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + f"; manifest file not found: {reg_path}"
            )
        loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + "; manifest root is not a JSON object."
            )
        reg = loaded
        if not reg.get("project_id") and proj_id:
            reg["project_id"] = proj_id
        convs = _safe_list(reg.get("conversations"))
        updated_convs: list[Any] = []
        replaced = False
        for c in convs:
            if (
                isinstance(c, dict)
                and str(c.get("status") or "").strip().lower() == "reserving"
                and str(c.get("reservation_token") or "").strip() == tok
            ):
                if not replaced:
                    updated_convs.append(clean_rec)
                    replaced = True
                continue
            updated_convs.append(c)
        if not replaced:
            raise RuntimeError(
                f"Lost reservation ownership for slot {slot!r} (reservation_token={tok!r})"
                + (f" (conversation_id={cid_val!r})" if cid_val else "")
                + "; refusing to append or overwrite newer manifest record."
            )
        reg["conversations"] = updated_convs
        _atomic_write_json(reg_path, reg)


def _scan_manifest_entries(
    pruned_convs: list[dict[str, Any]],
    *,
    target_slot: str,
    force_relaunch: bool,
) -> tuple[list[tuple[str, str]], list[dict[str, Any]], list[int]]:
    """Partition pruned manifest entries into skipped slots, active conflicts, and target indices."""
    skipped_slots: list[tuple[str, str]] = []
    active_existing: list[dict[str, Any]] = []
    target_indices: list[int] = []
    for idx, entry in enumerate(pruned_convs):
        if not isinstance(entry, dict):
            continue
        slot_name = str(entry.get("slot") or "").strip()
        status_l = str(entry.get("status") or "").strip().lower()
        is_target = (not target_slot) or (slot_name == target_slot)
        if is_target:
            if status_l == "reserving":
                raise ValueError(
                    f"Slot {slot_name!r} already has an active pending reservation."
                )
            if status_l == "failed_post_create" and not force_relaunch:
                raise ValueError(
                    f"Slot {slot_name!r} has an unreconciled post-create failure "
                    f"(conversation_id={entry.get('conversation_id')!r}); reconcile/retire it "
                    "or pass --force-relaunch before retrying."
                )
            if entry.get("conversation_id") and not force_relaunch:
                skipped_slots.append((slot_name, str(entry["conversation_id"])))
                if status_l not in TERMINAL_SHIFT_STATUSES:
                    active_existing.append(_expand_entry_ownership_for_conflict(entry))
                continue
            target_indices.append(idx)
        else:
            if status_l == "reserving":
                active_existing.append(_expand_entry_ownership_for_conflict(entry))
            elif bool(entry.get("conversation_id")) and status_l not in TERMINAL_SHIFT_STATUSES:
                active_existing.append(_expand_entry_ownership_for_conflict(entry))
    return skipped_slots, active_existing, target_indices


def _resolve_env_parent_cid() -> str:
    """Resolve parent conversation ID from standard Antigravity/Fractalpus env vars."""
    return str(
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        or os.environ.get("FRACTALPUS_CONVERSATION_ID")
        or ""
    ).strip()


def _collect_live_parent_cids(shifts_dir: pathlib.Path | None) -> set[str]:
    """Collect active (non-retired) conversation IDs from shifts_dir/*.json."""
    cids: set[str] = set()
    if shifts_dir is None or not shifts_dir.is_dir():
        return cids
    for p in shifts_dir.glob("*.json"):
        data = _read_json_dict_quiet(p)
        if not data:
            continue
        if data.get("retired") is True or data.get("active") is False:
            continue
        cid = str(data.get("conversation_id") or "").strip()
        if cid:
            cids.add(cid)
    return cids


def _validate_explicit_parent_cid(
    explicit_parent: str,
    *,
    shifts_dir: pathlib.Path | None,
    allow_unverified: bool = False,
) -> tuple[bool, str]:
    """Validate an explicitly supplied --parent-cid against live shifts/ and ConversationService.

    Returns (ok, error_message). Fails closed when not found unless allow_unverified=True.
    """
    parent = str(explicit_parent or "").strip()
    if not parent or parent.lower() == "human" or allow_unverified:
        return True, ""
    live_cids = _collect_live_parent_cids(shifts_dir)
    if parent in live_cids:
        return True, ""
    if not live_cids or not re.fullmatch(
        r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        parent,
    ):
        return True, ""
    try:
        st = get_conv_state(parent, timeout=5.0)
        if _is_live_conv_state(st):
            return True, ""
    except Exception:
        pass
    sorted_cids = sorted(live_cids)
    closest = ""
    for cand in sorted_cids:
        if cand.startswith(parent[:8]) and len(parent) >= 4:
            closest = cand
            break
    if not closest and sorted_cids:
        matches = difflib.get_close_matches(parent, sorted_cids, n=1, cutoff=0.4)
        if matches:
            closest = matches[0]
    if closest:
        return False, f"Invalid --parent-cid {parent}; did you mean {closest}?"
    return False, f"Invalid --parent-cid {parent}; no matching live conversation found in shifts/ or ConversationService."


def _is_parent_brain_scratch_path(path: pathlib.Path | str) -> bool:
    """Return True if *path* points inside a conversation's brain/<cid>/scratch directory."""
    norm = str(path).replace("\\", "/").lower()
    return bool(re.search(r"(?:^|/)brain/[^/]+/scratch(?:/|$)", norm))


def _resolve_default_output_dir(
    slot: str,
    *,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
) -> pathlib.Path:
    """Resolve a child-writable default output_dir under .ops/shifts/<slot>/ or configured ops_runtime_dir/runs/<slot>/."""
    base = repo_root or pathlib.Path.cwd()
    try:
        import config_loader  # type: ignore

        paths_cfg = config_loader.resolve_paths(base)
        ops_rt = str(paths_cfg.get("ops_runtime_dir") or "").strip() if isinstance(paths_cfg, dict) else ""
        if ops_rt:
            rt_path = pathlib.Path(ops_rt)
            if not rt_path.is_absolute():
                rt_path = (base / rt_path).resolve()
            return (rt_path / "runs" / slot).resolve()
    except Exception:
        pass
    if shifts_dir:
        return (pathlib.Path(shifts_dir).resolve() / slot).resolve()
    return (base / ".ops" / "shifts" / slot).resolve()


def _validate_and_resolve_output_dir(
    raw_output_dir: str,
    *,
    slot: str,
    repo_root: pathlib.Path | None = None,
    shifts_dir: str = "",
    raw_done_sentinel: str = "",
) -> tuple[pathlib.Path, str]:
    """Validate that output_dir/done_sentinel are not inside parent-sandboxed brain/<cid>/scratch/."""
    raw_out = str(raw_output_dir or "").strip()
    if raw_out:
        if _is_parent_brain_scratch_path(raw_out):
            raise ValueError(
                f"output_dir {raw_out!r} points inside parent-sandboxed brain/<cid>/scratch/; "
                f"use a repo-local path such as .ops/shifts/{slot}/ instead."
            )
        out_dir = pathlib.Path(raw_out).resolve()
    else:
        out_dir = _resolve_default_output_dir(slot, repo_root=repo_root, shifts_dir=shifts_dir)

    raw_ds = str(raw_done_sentinel or "").strip()
    if raw_ds:
        if _is_parent_brain_scratch_path(raw_ds):
            raise ValueError(
                f"done_sentinel {raw_ds!r} points inside parent-sandboxed brain/<cid>/scratch/; "
                "use a repo-local path instead."
            )
        done_sentinel = str(pathlib.Path(raw_ds).resolve())
    else:
        done_sentinel = str(out_dir / "DONE.json")
    return out_dir, done_sentinel


_LAUNCH_MANIFEST_ALLOWED_KEYS = frozenset({
    "conversations",
    "project_id",
    "parent_conversation_id",
    "parent_cid",
    "repo_root",
    "cwd",
    "shifts_dir",
    "epic_issue",
    "parent_issue",
    "run_id",
    "schema_version",
    "rebind_utc",
    "previous_parent_conversation_id",
    "metadata",
    "notes",
    "no_gh_issue",
    "default_model",
    "tags",
    "auto_role_layer",
})


def _validate_launch_manifest_schema(manifest: Any) -> dict[str, Any] | None:
    """Return a structured error dict if `manifest` fails top-level schema validation, else None."""
    if not isinstance(manifest, dict):
        return {
            "error": "Invalid manifest schema: top-level JSON value must be an object.",
            "example": _MINIMAL_MANIFEST_EXAMPLE,
            "hint": _MINIMAL_MANIFEST_HINT,
        }
    unknown_keys = sorted(set(manifest.keys()) - _LAUNCH_MANIFEST_ALLOWED_KEYS)
    if unknown_keys:
        err: dict[str, Any] = {
            "error": "Invalid manifest schema: unknown top-level key(s).",
            "unknown_keys": unknown_keys,
            "allowed_keys": sorted(_LAUNCH_MANIFEST_ALLOWED_KEYS),
            "example": _MINIMAL_MANIFEST_EXAMPLE,
        }
        if "slots" in unknown_keys:
            err["hint"] = f"Did you mean 'conversations' instead of 'slots'? {_MINIMAL_MANIFEST_HINT}"
        else:
            err["hint"] = _MINIMAL_MANIFEST_HINT
        return err
    convs = manifest.get("conversations")
    if not isinstance(convs, list) or len(convs) == 0:
        return {
            "error": "Invalid manifest schema: 'conversations' must be a non-empty list.",
            "example": _MINIMAL_MANIFEST_EXAMPLE,
            "hint": _MINIMAL_MANIFEST_HINT,
        }
    return None


def _format_capability_hints_header(
    repo_root: pathlib.Path | None,
    *,
    task_context: str = "",
) -> str:
    """Return a compact situational capability-hints header block, or '' on failure/empty."""
    try:
        from fractalpus.capability_discovery import build_action_time_capability_index
    except Exception:
        return ""
    root = repo_root or pathlib.Path.cwd()
    try:
        try:
            idx = build_action_time_capability_index(root, task_context=task_context)
        except TypeError:
            idx = build_action_time_capability_index(root)
    except Exception:
        return ""
    if not isinstance(idx, dict):
        return ""
    hints = [str(h).strip() for h in (idx.get("decision_hints") or []) if str(h).strip()]
    if not hints:
        return ""
    lines = ["## Situational Capability Hints"]
    for h in hints[:6]:
        lines.append(f"- {h}")
    return "\n".join(lines)


def _disk_root_dedup_key(path: pathlib.Path) -> str:
    try:
        resolved = path.resolve()
    except OSError:
        resolved = pathlib.Path(os.path.abspath(os.fspath(path)))
    if os.name == "nt":
        drive = os.path.splitdrive(os.fspath(resolved))[0].upper()
        if drive:
            return drive
        return os.path.normcase(os.fspath(resolved))
    probe = resolved
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        return f"dev:{os.stat(probe).st_dev}"
    except OSError:
        return os.path.normcase(os.fspath(resolved))


def _enforce_prelaunch_disk_guard(
    paths: list[str | pathlib.Path | None],
    *,
    warn_gb: float | None = None,
    block_gb: float | None = None,
    ignore_disk_guard: bool = False,
) -> tuple[bool, dict[str, Any] | None]:
    if _disk_guard is None:
        return (True, None)
    candidates: list[pathlib.Path] = []
    for raw in paths:
        if raw is None:
            continue
        if isinstance(raw, pathlib.Path):
            s = os.fspath(raw).strip()
            if s:
                candidates.append(raw)
        else:
            s = str(raw).strip()
            if s:
                candidates.append(pathlib.Path(s))
    if not candidates:
        candidates = [pathlib.Path.cwd()]

    seen_roots: set[str] = set()
    unique_paths: list[pathlib.Path] = []
    for cand in candidates:
        key = _disk_root_dedup_key(cand)
        if key in seen_roots:
            continue
        seen_roots.add(key)
        unique_paths.append(cand)

    last_report: dict[str, Any] | None = None
    for p in unique_paths:
        report = _disk_guard.check_disk_space(p, warn_gb=warn_gb, block_gb=block_gb)
        last_report = report
        status = str(report.get("status") or "").strip().lower()
        if status == "block" and not ignore_disk_guard:
            print(
                json.dumps(
                    {
                        "error": "disk_space_below_block_threshold",
                        "disk_guard": report,
                        "recommended_cargo_target_dir": report.get("recommended_cargo_target_dir"),
                    }
                ),
                file=sys.stderr,
                flush=True,
            )
            return (False, report)
        if status == "warn" or (status == "block" and ignore_disk_guard):
            rec = report.get("recommended_cargo_target_dir")
            rec_path = rec.get("path", "") if isinstance(rec, dict) else (rec or "")
            checked = report.get("checked_path") or report.get("path") or str(p)
            free_gb = report.get("free_gb")
            w_gb = report.get("warn_gb")
            b_gb = report.get("block_gb")
            suffix = (
                " (ignored via --ignore-disk-guard)"
                if (status == "block" and ignore_disk_guard)
                else ""
            )
            print(
                f"[disk-guard] WARNING: {checked} has {free_gb} GB free "
                f"(warn={w_gb} GB, block={b_gb} GB){suffix}; "
                f"recommended CARGO_TARGET_DIR={rec_path}",
                file=sys.stderr,
                flush=True,
            )
    return (True, last_report)


def cmd_launch(args: argparse.Namespace) -> int:
    spec_path = pathlib.Path(args.manifest).resolve()
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    _dg_ok, _ = _enforce_prelaunch_disk_guard(
        [resolved_cwd, spec_path.parent, pathlib.Path.cwd()],
        warn_gb=getattr(args, "disk_warn_gb", None),
        block_gb=getattr(args, "disk_block_gb", None),
        ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
    )
    if not _dg_ok:
        return 2
    sniper_cap = resolve_sniper_max_files(cwd=resolved_cwd)
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        _repo_root = str(getattr(args, "repo_root", "") or "").strip()
        _val_shifts_dir = pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(_repo_root) if _repo_root else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        _ok_p, _err_p = _validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=_val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not _ok_p:
            print(_err_p, file=sys.stderr, flush=True)
            return 2
    allow_overlap = bool(getattr(args, "allow_glob_overlap", False))
    force_relaunch = bool(getattr(args, "force_relaunch", False))
    strict_topology = bool(getattr(args, "strict_topology", False))

    skipped_slots: list[tuple[str, str]] = []
    prepared_lanes: list[dict[str, Any]] = []
    proj_id = ""
    # Cache external GH preflight results across bounded retries so we never call `gh` under lock.
    verified_preflight: dict[str, dict[str, Any]] = {}

    for _attempt in range(3):
        # Phase 1: read manifest snapshot without holding lock across external subprocesses.
        snap_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        if _attempt == 0:
            schema_err = _validate_launch_manifest_schema(snap_manifest)
            if schema_err is not None:
                print(json.dumps(schema_err), file=sys.stderr, flush=True)
                return 2
        snap_proj_id = resolve_project_id(args.project_id, manifest=snap_manifest, cwd=resolved_cwd)
        snap_now = datetime.now(timezone.utc)
        snap_pruned = _prune_expired_reservations(_safe_list(snap_manifest.get("conversations")), now=snap_now)
        _, snap_active_existing, snap_target_indices = _scan_manifest_entries(
            snap_pruned,
            target_slot=str(args.slot or ""),
            force_relaunch=force_relaunch,
        )

        # Pre-check conflicts and strict topology before creating output dirs, reading briefs, or calling gh.
        if _attempt == 0:
            snap_candidates: list[dict[str, Any]] = []
            for idx in snap_target_indices:
                cand_entry = copy.deepcopy(snap_pruned[idx])
                if cand_entry.get("sniper"):
                    sfiles = validate_sniper_scope(list(cand_entry.get("sniper_files") or []), max_files=sniper_cap)
                    cand_entry["sniper_files"] = sfiles
                    cand_entry["owned_globs"] = list(dict.fromkeys(list(cand_entry.get("owned_globs") or []) + sfiles))
                elif cand_entry.get("owned_globs"):
                    try:
                        cand_entry["owned_globs"] = [
                            normalize_owned_glob(str(g)) for g in cand_entry["owned_globs"] if str(g).strip()
                        ]
                    except ValueError as exc:
                        raise BusUserError(
                            str(exc),
                            hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                        ) from exc
                cand_entry["status"] = "reserving"
                if not str(cand_entry.get("level") or "").strip():
                    _inf_lvl, _ = _infer_level_and_role(
                        slot=str(cand_entry.get("slot") or ""),
                        tags=list(cand_entry.get("tags") or []),
                        title=str(cand_entry.get("title") or ""),
                    )
                    cand_entry["level"] = _format_level_display(normalize_bus_level(_inf_lvl))
                if not str(cand_entry.get("parent_conversation_id") or cand_entry.get("parent_cid") or "").strip():
                    _snap_pcid = str(
                        cli_parent_cid
                        or snap_manifest.get("parent_conversation_id")
                        or snap_manifest.get("parent_cid")
                        or ""
                    ).strip()
                    if _snap_pcid:
                        cand_entry["parent_conversation_id"] = _snap_pcid
                if not str(cand_entry.get("parent_issue") or "").strip():
                    _snap_pi = str(snap_manifest.get("parent_issue") or "").strip()
                    if _snap_pi:
                        cand_entry["parent_issue"] = _snap_pi
                snap_candidates.append(cand_entry)
            _validate_reservation_conflicts(
                snap_active_existing,
                snap_candidates,
                allow_overlap=allow_overlap,
                reject_same_slot=False,
                now=snap_now,
            )
            snap_topology_warnings = evaluate_manifest_topology({
                "epic_issue": snap_manifest.get("epic_issue", ""),
                "parent_issue": snap_manifest.get("parent_issue", ""),
                "conversations": snap_active_existing + snap_candidates,
            })
            if snap_topology_warnings and strict_topology:
                print(json.dumps({"topology_warnings": snap_topology_warnings}), file=sys.stderr, flush=True)
                return 2

        # Phase 2: prepare candidate metadata and run GitHub binding/fairness checks OUTSIDE manifest lock.
        snap_parent_cid = str(
            snap_manifest.get("parent_conversation_id") or snap_manifest.get("parent_cid") or ""
        )
        for idx in snap_target_indices:
            entry = copy.deepcopy(snap_pruned[idx])
            slot_name = str(entry["slot"])
            out_dir, done_sentinel_str = _validate_and_resolve_output_dir(
                str(entry.get("output_dir") or ""),
                slot=slot_name,
                repo_root=resolved_cwd,
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                raw_done_sentinel=str(entry.get("done_sentinel") or ""),
            )
            out_dir.mkdir(parents=True, exist_ok=True)
            entry["output_dir"] = str(out_dir)
            entry["done_sentinel"] = done_sentinel_str
            entry["deliverable_path"] = str(entry.get("deliverable_path") or (out_dir / "deliverable.md"))
            brief_path_str = str(entry.get("brief_path") or entry.get("brief_file") or "").strip()
            if not brief_path_str:
                raise ValueError(f"Manifest entry {slot_name!r} is missing required brief_path/brief_file")
            brief_text = pathlib.Path(brief_path_str).read_text(encoding="utf-8")

            tags = list(entry.get("tags") or [])
            inferred_lvl, inferred_role = _infer_level_and_role(
                slot=slot_name, tags=tags, title=entry.get("title", ""),
            )
            raw_pcp_level = str(entry.get("level") or inferred_lvl)
            norm_bus_lvl = normalize_bus_level(raw_pcp_level)
            pcp_level = _format_level_display(norm_bus_lvl)
            pcp_role = normalize_composable_role(str(entry.get("role") or inferred_role))
            if entry.get("sniper"):
                sfiles = validate_sniper_scope(list(entry.get("sniper_files") or []), max_files=sniper_cap)
                entry["sniper_files"] = sfiles
                entry["owned_globs"] = list(dict.fromkeys(list(entry.get("owned_globs") or []) + sfiles))
                if not entry.get("level"):
                    norm_bus_lvl = "l2"
                    pcp_level = "L2"
                if not entry.get("role"):
                    pcp_role = "builder"
            elif entry.get("owned_globs"):
                try:
                    entry["owned_globs"] = [normalize_owned_glob(str(g)) for g in entry["owned_globs"] if str(g).strip()]
                except ValueError as exc:
                    raise BusUserError(
                        str(exc),
                        hint="Use repo-relative POSIX globs (no absolute paths or '..').",
                    ) from exc

            pcp_engine_role = _map_role_for_pcp_engine(pcp_role)
            valid_pcp_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
            if pcp_role not in valid_pcp_roles and pcp_role not in {normalize_composable_role(t) for t in tags}:
                tags.append(pcp_role)
                entry["tags"] = tags

            parent_issue_val = str(entry.get("parent_issue") or snap_manifest.get("parent_issue") or "").strip()
            raw_epic = str(entry.get("epic_issue") or snap_manifest.get("epic_issue") or "").strip()
            ticket_val = str(entry.get("ticket_issue") or "").strip()
            epic_val = raw_epic or parent_issue_val
            is_l3 = norm_bus_lvl == "l3"
            explicit_no_gh = bool(args.no_gh_issue or entry.get("no_gh_issue") or snap_manifest.get("no_gh_issue"))
            no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
            allow_peer_takeover = bool(args.allow_peer_takeover or entry.get("allow_peer_takeover"))

            gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover)
            prev_pf = verified_preflight.get(slot_name)
            if prev_pf is None or prev_pf["gh_key"] != gh_key:
                _enforce_gh_issue_binding(
                    slot=slot_name,
                    level=pcp_level,
                    epic_issue=epic_val,
                    ticket_issue=ticket_val,
                    parent_issue=parent_issue_val,
                    no_gh_issue=no_gh,
                    cwd=resolved_cwd,
                )
                _enforce_peer_swarm_fairness(
                    slot=slot_name,
                    level=pcp_level,
                    ticket_issue=ticket_val,
                    no_gh_issue=no_gh,
                    allow_peer_takeover=allow_peer_takeover,
                    cwd=resolved_cwd,
                )

            if bool(entry.get("auto_role_layer") or snap_manifest.get("auto_role_layer")):
                brief_text = build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
            cap_header = _format_capability_hints_header(resolved_cwd, task_context=brief_text[:500])
            if cap_header:
                brief_text = f"{cap_header}\n\n{brief_text}"
            _rsi_root = resolved_cwd or pathlib.Path.cwd()
            brief_text = _enrich_brief_with_rsi(
                repo_root=_rsi_root,
                ops_dir=_rsi_root / ".ops",
                slot=slot_name,
                level=pcp_level,
                role=pcp_role,
                owned_globs=list(entry.get("owned_globs") or []),
                tags=tags,
                brief_text=brief_text,
                wave_id=str(snap_manifest.get("wave_id") or "") or None,
            )

            resolved_model = route_model_for_role(
                pcp_level,
                pcp_role,
                explicit=str(entry.get("model") or ""),
                tags=tags,
                cwd=resolved_cwd,
                title=str(entry.get("title") or ""),
                brief_text=brief_text,
                owned_globs=list(entry.get("owned_globs") or []),
                slot=slot_name,
                epic=epic_val,
            )
            entry["model"] = resolved_model
            dispatch_policy = get_last_dispatch_policy()
            if dispatch_policy:
                entry["dispatch_policy"] = dispatch_policy
                at_info = dispatch_policy.get("auto_transmission")
                if isinstance(at_info, dict):
                    print(
                        f"[auto-transmission] gear={at_info.get('gear')} model={at_info.get('selected_model')} via {at_info.get('source')}",
                        file=sys.stderr,
                    )
                rec_c = dispatch_policy.get("recommended_concurrency")
                if dispatch_policy.get("codel_drop") or (isinstance(rec_c, int) and rec_c >= 1):
                    entry["effective_concurrency_cap"] = int(rec_c) if isinstance(rec_c, int) and rec_c >= 1 else 1

            verified_preflight[slot_name] = {
                "gh_key": gh_key,
                "entry": entry,
                "out_dir": out_dir,
                "brief_path": brief_path_str,
                "brief_text": brief_text,
                "tags": tags,
                "norm_bus_lvl": norm_bus_lvl,
                "pcp_level": pcp_level,
                "pcp_role": pcp_role,
                "pcp_engine_role": pcp_engine_role,
                "parent_issue_val": parent_issue_val,
                "epic_val": epic_val,
                "ticket_val": ticket_val,
                "no_gh": no_gh,
                "resolved_model": resolved_model,
                "manifest_parent_cid": snap_parent_cid,
            }

        # Phase 3: short critical section — reload latest manifest, fresh now_dt, prune, re-validate, reserve.
        needs_retry = False
        with _manifest_file_lock(spec_path):
            manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
            proj_id = resolve_project_id(args.project_id, manifest=manifest, cwd=resolved_cwd) if not snap_proj_id else (
                str(manifest.get("project_id") or "").strip() or snap_proj_id
            )
            if args.project_id:
                proj_id = snap_proj_id
            manifest["project_id"] = proj_id
            now_dt = datetime.now(timezone.utc)
            pruned_convs = _prune_expired_reservations(_safe_list(manifest.get("conversations")), now=now_dt)

            skipped_slots, active_existing, target_indices = _scan_manifest_entries(
                pruned_convs,
                target_slot=str(args.slot or ""),
                force_relaunch=force_relaunch,
            )

            candidate_entries: list[dict[str, Any]] = []
            prepared_lanes = []
            for idx in target_indices:
                live_entry = pruned_convs[idx]
                slot_name = str(live_entry["slot"])
                tags = list(live_entry.get("tags") or [])
                inferred_lvl, inferred_role = _infer_level_and_role(
                    slot=slot_name, tags=tags, title=live_entry.get("title", ""),
                )
                raw_pcp_level = str(live_entry.get("level") or inferred_lvl)
                norm_bus_lvl = normalize_bus_level(raw_pcp_level)
                pcp_level = _format_level_display(norm_bus_lvl)
                if live_entry.get("sniper") and not live_entry.get("level"):
                    norm_bus_lvl = "l2"
                    pcp_level = "L2"
                parent_issue_val = str(live_entry.get("parent_issue") or manifest.get("parent_issue") or "").strip()
                raw_epic = str(live_entry.get("epic_issue") or manifest.get("epic_issue") or "").strip()
                ticket_val = str(live_entry.get("ticket_issue") or "").strip()
                epic_val = raw_epic or parent_issue_val
                is_l3 = norm_bus_lvl == "l3"
                explicit_no_gh = bool(args.no_gh_issue or live_entry.get("no_gh_issue") or manifest.get("no_gh_issue"))
                no_gh = bool(explicit_no_gh or ((not is_l3) and parent_issue_val and not ticket_val))
                allow_peer_takeover = bool(args.allow_peer_takeover or live_entry.get("allow_peer_takeover"))
                live_gh_key = (pcp_level, epic_val, ticket_val, parent_issue_val, no_gh, allow_peer_takeover)

                pf = verified_preflight.get(slot_name)
                live_brief_path = str(live_entry.get("brief_path") or live_entry.get("brief_file") or "").strip()
                if pf is None or pf["gh_key"] != live_gh_key or pf["brief_path"] != live_brief_path:
                    needs_retry = True
                    break

                # Build fresh entry from latest live_entry merged with validated preflight fields.
                entry = copy.deepcopy(live_entry)
                pf_entry = pf["entry"]
                for k in ("done_sentinel", "deliverable_path", "tags", "sniper_files", "owned_globs", "model"):
                    if k in pf_entry:
                        entry[k] = copy.deepcopy(pf_entry[k])

                cand_entry = dict(entry)
                cand_entry["status"] = "reserving"
                cand_entry["level"] = pf["pcp_level"]
                if pf["ticket_val"]:
                    cand_entry["ticket_issue"] = pf["ticket_val"]
                if pf["parent_issue_val"]:
                    cand_entry["parent_issue"] = pf["parent_issue_val"]
                _cand_pcid = str(
                    cand_entry.get("parent_conversation_id")
                    or cand_entry.get("parent_cid")
                    or cli_parent_cid
                    or manifest.get("parent_conversation_id")
                    or manifest.get("parent_cid")
                    or ""
                ).strip()
                if _cand_pcid:
                    cand_entry["parent_conversation_id"] = _cand_pcid
                if pf["out_dir"]:
                    cand_entry["output_dir"] = str(pf["out_dir"])
                candidate_entries.append(cand_entry)

                prepared_lanes.append({
                    "idx": idx,
                    "original_entry": copy.deepcopy(live_entry),
                    "entry": entry,
                    "out_dir": pf["out_dir"],
                    "brief_text": pf["brief_text"],
                    "tags": list(pf["tags"]),
                    "norm_bus_lvl": pf["norm_bus_lvl"],
                    "pcp_level": pf["pcp_level"],
                    "pcp_role": pf["pcp_role"],
                    "pcp_engine_role": pf["pcp_engine_role"],
                    "parent_issue_val": pf["parent_issue_val"],
                    "epic_val": pf["epic_val"],
                    "ticket_val": pf["ticket_val"],
                    "no_gh": pf["no_gh"],
                    "resolved_model": pf["resolved_model"],
                    "manifest_parent_cid": str(
                        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
                    ),
                })

            if needs_retry:
                continue

            _validate_reservation_conflicts(
                active_existing,
                candidate_entries,
                allow_overlap=allow_overlap,
                reject_same_slot=False,
                now=now_dt,
            )

            topology_warnings = evaluate_manifest_topology({
                "epic_issue": manifest.get("epic_issue", ""),
                "parent_issue": manifest.get("parent_issue", ""),
                "conversations": active_existing + candidate_entries,
            })
            if topology_warnings:
                print(json.dumps({"topology_warnings": topology_warnings}), file=sys.stderr, flush=True)
                if strict_topology:
                    return 2

            if not prepared_lanes:
                if not skipped_slots:
                    err_payload = {
                        "ok": False,
                        "manifest": str(spec_path),
                        "error": "No lanes launched (0 launched, 0 skipped).",
                        "slot": str(args.slot or ""),
                        "launched_count": 0,
                        "skipped_count": 0,
                    }
                    print(json.dumps(err_payload), file=sys.stderr, flush=True)
                    return 2
                skipped_records = [
                    {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
                    for slot_name, cid_val in skipped_slots
                ]
                for slot_name, cid_val in skipped_slots:
                    print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)
                print(f"[done] launched=0 manifest={spec_path}", flush=True)
                summary_payload = {
                    "ok": True,
                    "manifest": str(spec_path),
                    "launched_count": 0,
                    "skipped_count": len(skipped_records),
                    "failed_count": 0,
                    "launched": [],
                    "skipped": skipped_records,
                    "failed": [],
                }
                print(json.dumps(summary_payload), flush=True)
                return 0

            # Persist pending reservations atomically in original manifest order before releasing lock.
            reserved_convs = list(pruned_convs)
            for lane in prepared_lanes:
                _res_pcid = str(
                    lane["entry"].get("parent_conversation_id")
                    or lane["entry"].get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or ""
                ).strip()
                res_rec = _make_reservation_record(
                    slot=lane["entry"]["slot"],
                    owned_globs=list(lane["entry"].get("owned_globs") or []),
                    ticket_issue=lane["ticket_val"],
                    level=lane["pcp_level"],
                    parent_conversation_id=_res_pcid,
                    parent_issue=lane["parent_issue_val"],
                    output_dir=str(lane["out_dir"]),
                    done_sentinel=str(lane["entry"].get("done_sentinel") or (lane["out_dir"] / "DONE.json")),
                    now=now_dt,
                    base_entry=lane["original_entry"],
                )
                lane["reservation_token"] = res_rec["reservation_token"]
                reserved_convs[lane["idx"]] = res_rec
            manifest["conversations"] = reserved_convs
            _atomic_write_json(spec_path, manifest)
            break
    else:
        raise RuntimeError(f"Manifest {spec_path} changed concurrently during launch preflight; aborting.")

    for slot_name, cid_val in skipped_slots:
        print(f"[skip] {slot_name} already active -> {cid_val}", flush=True)

    def _run_lane_rpc(lane: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str, BaseException | None]:
        entry = lane["entry"]
        try:
            bridge = _make_stigmergic_bridge(
                budget_ops_dir,
                repo_id=proj_id or "fractalpus",
                use_jev=not bool(getattr(args, "no_jev", False)),
            )
            if bridge is not None:
                try:
                    bridge.pre_launch_route_and_claim(
                        {
                            "slot": entry["slot"],
                            "level": lane["pcp_level"],
                            "role": lane.get("pcp_role", ""),
                            "model": lane["resolved_model"],
                            "owned_globs": list(entry.get("owned_globs") or []),
                            "tags": list(lane.get("tags") or []),
                        },
                        task_key=str(entry["slot"]),
                    )
                except BaseException as exc:
                    if _is_budget_or_leakage_error(exc):
                        raise
                    print(
                        f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed for {entry['slot']} ({exc})",
                        file=sys.stderr,
                        flush=True,
                    )
            active_ledger, b_handle = budget_reserve_launch(
                entry["slot"],
                ops_runtime_dir=budget_ops_dir,
                ledger=budget_ledger,
            )
            lane["budget_ledger"] = active_ledger
            lane["budget_handle"] = b_handle
            conv, used_model = create_full_conversation(
                project_id=proj_id,
                title=entry["title"],
                model=lane["resolved_model"],
                tags=lane["tags"],
                prompt_text=lane["brief_text"],
                allow_l0=(lane["norm_bus_lvl"] == "l0"),
                cwd=resolved_cwd,
                level=lane["pcp_level"],
                is_sniper=bool(entry.get("sniper")),
            )
            cid = conv.get("id")
            if not cid:
                return (
                    lane,
                    None,
                    used_model,
                    RuntimeError(f"CreateConversation returned no id for {entry['slot']}: {conv}"),
                )
            return lane, conv, used_model, None
        except BaseException as exc:
            return lane, None, "", exc

    succeeded: list[tuple[dict[str, Any], dict[str, Any], str]] = []
    failures: list[tuple[str, str, BaseException]] = []

    budget_ops_dir = (resolved_cwd / ".ops") if resolved_cwd is not None else None
    budget_ledger = get_budget_ledger(budget_ops_dir)
    try:
        # Reserve each lane's budget lease inside _run_lane_rpc immediately before dispatch
        # so queued lanes never expire before RPC execution (P1 #3).
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(_run_lane_rpc, lane) for lane in prepared_lanes]
            for fut in concurrent.futures.as_completed(futures):
                lane, conv, used_model, exc = fut.result()
                tok = lane["reservation_token"]
                entry = lane["entry"]
                lane_ledger = lane.get("budget_ledger") or budget_ledger
                b_handle = lane.get("budget_handle")
                b_res_id = str(getattr(b_handle, "reservation_id", "") or "").strip() if b_handle is not None else ""
                if exc is not None or conv is None:
                    failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
                    if failed_cid:
                        # Live conversation exists — keep its budget lease reserved for retire settlement.
                        quarantine_entry = _strip_reservation_metadata(entry)
                        quarantine_entry["conversation_id"] = failed_cid
                        quarantine_entry["status"] = "failed_post_create"
                        quarantine_entry["error"] = str(exc)
                        quarantine_entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                        if b_res_id:
                            quarantine_entry["budget_reservation_id"] = b_res_id
                        returned_model = str(getattr(exc, "returned_model", "") or "").strip()
                        if returned_model:
                            quarantine_entry["returned_model"] = returned_model
                        try:
                            _commit_reservation_record_locked(
                                spec_path,
                                proj_id=proj_id,
                                slot=entry["slot"],
                                reservation_token=tok,
                                rec=quarantine_entry,
                            )
                        except BaseException as commit_exc:
                            failures.append((entry["slot"], failed_cid, commit_exc))
                        else:
                            failures.append((entry["slot"], failed_cid, exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    else:
                        budget_finalize_launch(lane_ledger, b_handle, ok=False, reason=str(exc or "launch_failed"))
                        _remove_reservation_by_token_locked(spec_path, tok)
                        failures.append((entry["slot"], "", exc or RuntimeError(f"Launch failed for {entry['slot']}")))
                    if lane_ledger is not None and lane_ledger is not budget_ledger:
                        try:
                            lane_ledger.close()
                        except Exception:
                            pass
                    continue

                if lane_ledger is not None and lane_ledger is not budget_ledger:
                    try:
                        lane_ledger.close()
                    except Exception:
                        pass
                # Leave reservation lease OPEN at launch so cmd_retire can settle (--actual-usd / --rollback-budget).
                cid = str(conv["id"])
                pcp_parent = str(
                    entry.get("parent_conversation_id")
                    or entry.get("parent_cid")
                    or cli_parent_cid
                    or lane["manifest_parent_cid"]
                    or _resolve_env_parent_cid()
                )
                entry = _strip_reservation_metadata(entry)
                for stale_key in ("pcp_card_path", "pcp_card_indices", "pcp_card_error"):
                    entry.pop(stale_key, None)
                entry["conversation_id"] = cid
                entry["effective_model_arg"] = used_model
                entry["launch_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                entry["status"] = "launched"
                if b_res_id:
                    entry["budget_reservation_id"] = b_res_id
                if lane["ticket_val"]:
                    entry["ticket_issue"] = lane["ticket_val"]
                if pcp_parent:
                    entry["parent_conversation_id"] = pcp_parent
                if lane["parent_issue_val"]:
                    entry["parent_issue"] = lane["parent_issue_val"]
                if lane["no_gh"]:
                    entry["no_gh_issue"] = True
                lane["entry"] = entry
                lane["pcp_parent"] = pcp_parent

                try:
                    _commit_reservation_record_locked(
                        spec_path,
                        proj_id=proj_id,
                        slot=entry["slot"],
                        reservation_token=tok,
                        rec=entry,
                    )
                except BaseException as commit_exc:
                    failures.append((entry["slot"], cid, commit_exc))
                    continue

                succeeded.append((lane, conv, used_model))
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    succeeded.sort(key=lambda item: item[0]["idx"])
    skipped_records = [
        {"slot": slot_name, "conversation_id": cid_val, "status": "skipped"}
        for slot_name, cid_val in skipped_slots
    ]
    launched_records: list[dict[str, Any]] = []
    launched = 0
    for lane, conv, used_model in succeeded:
        entry = lane["entry"]
        cid = entry["conversation_id"]
        out_dir = lane["out_dir"]
        pcp_level = lane["pcp_level"]
        pcp_role = lane["pcp_role"]
        pcp_engine_role = lane["pcp_engine_role"]
        norm_bus_lvl = lane["norm_bus_lvl"]
        resolved_model = lane["resolved_model"]
        pcp_parent = lane["pcp_parent"]
        parent_issue_val = lane["parent_issue_val"]
        no_gh = lane["no_gh"]

        entry["pcp_level"] = pcp_level
        entry["pcp_role"] = pcp_role
        if pcp_role != pcp_engine_role:
            entry["composable_role"] = pcp_role

        try:
            card_out = out_dir / "pcp_card.json"
            card_obj, written_cards = pcp_engine.mint_shift_card(
                conversation_id=cid,
                level=pcp_level,
                role=pcp_engine_role,
                slot=entry["slot"],
                title=entry["title"],
                parent_conversation_id=pcp_parent,
                workspace_root=args.repo_root or None,
                brief_file=str(pathlib.Path(str(entry.get("brief_path") or entry.get("brief_file") or "")).resolve()),
                child_manifest=str(entry.get("child_manifest") or ""),
                deliverable_path=entry["deliverable_path"],
                done_sentinel=entry["done_sentinel"],
                handoff_file=str(entry.get("handoff_file") or ""),
                epic_issue=lane["epic_val"],
                ticket_issue=lane["ticket_val"],
                custom_layers=list(entry.get("custom_layers") or []),
                custom_pins=list(entry.get("pcp_pins") or []),
                output_card=card_out,
                shifts_dir=args.shifts_dir or None,
                strict_index=True,
            )
            written_cards = _index_shift_card_to_central_dir(
                card_obj,
                written_cards,
                ws_root=resolved_cwd,
                explicit_shifts_dir=str(args.shifts_dir or ""),
                no_central_index=bool(getattr(args, "no_central_index", False)),
            )
            card_extra: dict[str, Any] = {
                "model": used_model or resolved_model,
                "requested_model": resolved_model,
                "effective_model_arg": used_model,
                "launch_utc": entry["launch_utc"],
            }
            if pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
                card_extra["level"] = pcp_level
            if pcp_role != pcp_engine_role:
                card_extra["composable_role"] = pcp_role
            if parent_issue_val:
                card_extra["parent_issue"] = parent_issue_val
            if no_gh:
                card_extra["no_gh_issue"] = True
            if entry.get("budget_reservation_id"):
                card_extra["budget_reservation_id"] = str(entry["budget_reservation_id"])
            task_family_val = str(entry.get("task_family") or lane["epic_val"] or "general")
            effective_overlay, auto_overlay_id = _resolve_auto_specialist_overlay(
                ops_dir=budget_ops_dir,
                role=pcp_role,
                task_family=task_family_val,
                tags=lane["tags"],
                explicit_overlay=entry.get("overlay"),
                disabled=bool(getattr(args, "no_auto_overlay", False)),
            )
            pcp_hashes = _render_launch_pcp_hashes(
                card=card_obj,
                workspace_root=resolved_cwd,
                overlay=effective_overlay,
            )
            card_extra.update(pcp_hashes)
            if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
                card_extra["auto_overlay_id"] = auto_overlay_id
            spec_info = _record_launch_specialization(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                task_text=lane["brief_text"],
                task_family=task_family_val,
                level=pcp_level,
                role=pcp_role,
                tags=lane["tags"],
                delivered_prompt_sha256=pcp_hashes.get("prompt_sha256", ""),
                use_jev=not bool(getattr(args, "no_jev", False)),
            )
            card_extra.update(spec_info)
            rdr = _emit_launch_routing_receipt(
                ops_dir=budget_ops_dir,
                conversation_id=cid,
                budget_reservation_id=str(entry.get("budget_reservation_id") or ""),
                slot=entry["slot"],
                level=pcp_level,
                role=pcp_role,
                model=used_model or resolved_model,
                tags=lane["tags"],
            )
            if isinstance(rdr, dict) and rdr.get("receipt_id"):
                card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
            if entry.get("sniper"):
                card_extra["sniper"] = True
                if entry.get("sniper_files"):
                    card_extra["sniper_files"] = list(entry["sniper_files"])
            _patch_written_shift_cards(written_cards, card_extra)

            entry.pop("pcp_card_error", None)
            entry["pcp_card_path"] = str(card_out)
            entry["pcp_card_indices"] = [str(p) for p in written_cards]

            _update_manifest_record_locked(
                spec_path,
                proj_id=proj_id,
                slot=entry["slot"],
                rec=entry,
                conversation_id=cid,
                require_match=True,
            )
            launched += 1
            run_state = _safe_dict(conv.get("state")).get("runState", "UNKNOWN")
            launched_records.append({
                "slot": entry["slot"],
                "conversation_id": cid,
                "model": used_model,
                "level": pcp_level,
                "role": pcp_role,
                "run_state": run_state,
                "status": "launched",
            })
            print(
                f"[launched] {entry['slot']} | id={cid} | model={used_model} | pcp={pcp_level}/{pcp_role} | runState={run_state}",
                flush=True,
            )
        except Exception as card_exc:
            entry["pcp_card_error"] = str(card_exc)
            try:
                _update_manifest_record_locked(
                    spec_path,
                    proj_id=proj_id,
                    slot=entry["slot"],
                    rec=entry,
                    conversation_id=cid,
                    require_match=True,
                )
            except Exception:
                pass
            failures.append((
                entry["slot"],
                cid,
                RuntimeError(f"Shift card failed for {entry['slot']} (id={cid}): {card_exc}"),
            ))

    failed_records = [
        {"slot": s, "conversation_id": fcid, "status": "failed", "error": str(e)}
        for s, fcid, e in failures
    ]
    summary_payload = {
        "ok": not failures,
        "manifest": str(spec_path),
        "launched_count": launched,
        "skipped_count": len(skipped_records),
        "failed_count": len(failed_records),
        "launched": launched_records,
        "skipped": skipped_records,
        "failed": failed_records,
    }
    registry_out = str(getattr(args, "registry_out", "") or "").strip()
    if registry_out:
        reg_out_path = pathlib.Path(registry_out).resolve()
        reg_out_path.parent.mkdir(parents=True, exist_ok=True)
        latest_manifest = json.loads(spec_path.read_text(encoding="utf-8-sig"))
        reg_payload = {
            "project_id": proj_id,
            "manifest": str(spec_path),
            "conversations": _safe_list(latest_manifest.get("conversations")),
        }
        reg_out_path.write_text(json.dumps(reg_payload, indent=2) + "\n", encoding="utf-8")

    print(f"[done] launched={launched} manifest={spec_path}", flush=True)
    print(json.dumps(summary_payload), flush=True)

    if failures:
        if len(failures) == 1:
            raise failures[0][2]
        summary = "; ".join(f"{s}: {e}" for s, _fcid, e in failures)
        raise RuntimeError(f"Batch launch failed for {len(failures)} lane(s): {summary}")

    return 0


def cmd_launch_one(args: argparse.Namespace) -> int:
    resolved_cwd = pathlib.Path(args.repo_root) if args.repo_root else None
    _dg_ok, _ = _enforce_prelaunch_disk_guard(
        [resolved_cwd, getattr(args, "output_dir", "") or None, pathlib.Path.cwd()],
        warn_gb=getattr(args, "disk_warn_gb", None),
        block_gb=getattr(args, "disk_block_gb", None),
        ignore_disk_guard=bool(getattr(args, "ignore_disk_guard", False)),
    )
    if not _dg_ok:
        return 2
    cli_parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    allow_unverified_parent = bool(getattr(args, "allow_unverified_parent", False))
    if cli_parent_cid and cli_parent_cid.lower() != "human":
        _repo_root = str(getattr(args, "repo_root", "") or "").strip()
        _val_shifts_dir = pcp_engine.resolve_shifts_dir(
            ws_root=pathlib.Path(_repo_root) if _repo_root else None,
            explicit_shifts_dir=str(getattr(args, "shifts_dir", "") or "") or None,
        )
        _ok_p, _err_p = _validate_explicit_parent_cid(
            cli_parent_cid,
            shifts_dir=_val_shifts_dir,
            allow_unverified=allow_unverified_parent,
        )
        if not _ok_p:
            print(_err_p, file=sys.stderr, flush=True)
            return 2
    proj_id = resolve_project_id(args.project_id, cwd=resolved_cwd)
    out_dir, _done_sentinel_str = _validate_and_resolve_output_dir(
        str(getattr(args, "output_dir", "") or ""),
        slot=args.slot,
        repo_root=resolved_cwd,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    brief_text = pathlib.Path(args.brief_file).read_text(encoding="utf-8")
    tags = [t.strip() for t in args.tags.split(",") if t.strip()]

    inferred_lvl, inferred_role = _infer_level_and_role(slot=args.slot, tags=tags, title=args.title)
    is_sniper = bool(getattr(args, "sniper", False))
    sniper_files: list[str] = []
    raw_owned_globs = [str(g) for g in (getattr(args, "owned_glob", None) or []) if str(g).strip()]
    try:
        owned_globs = [normalize_owned_glob(g) for g in raw_owned_globs]
    except ValueError as exc:
        raise BusUserError(
            str(exc),
            hint="Use repo-relative POSIX globs (no absolute paths or '..').",
        ) from exc

    sniper_cap = resolve_sniper_max_files(cwd=resolved_cwd)
    if is_sniper:
        sniper_files = validate_sniper_scope(list(getattr(args, "sniper_file", None) or []), max_files=sniper_cap)
        for sf in sniper_files:
            if sf.lower() not in {g.lower() for g in owned_globs}:
                owned_globs.append(sf)

    raw_pcp_level = args.level or ("L2" if is_sniper else inferred_lvl)
    norm_bus_lvl = normalize_bus_level(raw_pcp_level)
    pcp_level = _format_level_display(norm_bus_lvl)
    pcp_role = normalize_composable_role(args.role or ("builder" if is_sniper else inferred_role))
    pcp_engine_role = _map_role_for_pcp_engine(pcp_role)
    valid_pcp_roles = set(getattr(pcp_engine, "VALID_ROLES", ("coordinator", "researcher", "builder", "skeptic")))
    if pcp_role not in valid_pcp_roles and pcp_role not in {normalize_composable_role(t) for t in tags}:
        tags.append(pcp_role)

    retire_old_cid = str(getattr(args, "retire_old_cid", "") or "").strip()
    if retire_old_cid and norm_bus_lvl != "l0":
        print(
            json.dumps({"error": "--retire-old-cid is strictly restricted to L0 shift rotations (--level L0)."}),
            file=sys.stderr,
            flush=True,
        )
        return 2

    if args.allow_l0_model and norm_bus_lvl != "l0":
        raise ValueError("--allow-l0-model is strictly restricted to L0 shift rotations (--level L0).")

    if bool(getattr(args, "auto_role_layer", False)):
        brief_text = build_dry_role_prompt(brief_text, level=pcp_level, role=pcp_role)
    cap_header = _format_capability_hints_header(resolved_cwd, task_context=brief_text[:500])
    if cap_header:
        brief_text = f"{cap_header}\n\n{brief_text}"
    scar_block = format_scars_for_launch(
        resolved_cwd or pathlib.Path.cwd(),
        owned_globs=owned_globs,
        tags=tags,
    )
    if scar_block:
        brief_text = f"{brief_text}\n\n{scar_block}\n"
    if is_sniper:
        brief_text = (
            f"{brief_text}\n\n"
            "IMPORTANT (sniper closeout): Record your exact `conversation_id` in `DONE.json`.\n"
        )
    _rsi_root = resolved_cwd or pathlib.Path.cwd()
    _capsule_inj = _load_verified_capsule_injection(
        ops_dir=_rsi_root / ".ops",
        repo_root=_rsi_root,
        scope_id=str(getattr(args, "slot", "") or ""),
    )
    if _capsule_inj:
        brief_text = f"{_capsule_inj}\n\n{brief_text}"
    brief_text = _enrich_brief_with_rsi(
        repo_root=_rsi_root,
        ops_dir=_rsi_root / ".ops",
        slot=args.slot,
        level=pcp_level,
        role=pcp_role,
        owned_globs=owned_globs,
        tags=tags,
        brief_text=brief_text,
        wave_id=str(getattr(args, "wave_id", "") or "") or None,
    )

    parent_issue_val = str(getattr(args, "parent_issue", "") or "").strip()
    standalone_issue = str(getattr(args, "standalone_issue", "") or "").strip()
    raw_epic = str(args.epic or "").strip()
    raw_issue = str(args.issue or "").strip()
    if standalone_issue and not raw_issue:
        raw_issue = standalone_issue
    epic_val = raw_epic or parent_issue_val or standalone_issue
    is_l3 = norm_bus_lvl == "l3"
    is_no_gh = bool(args.no_gh_issue or ((not is_l3) and parent_issue_val and not raw_issue))

    resolved_model = route_model_for_role(
        pcp_level,
        pcp_role,
        explicit=args.model,
        tags=tags,
        cwd=resolved_cwd,
        title=str(getattr(args, "title", "") or ""),
        brief_text=brief_text,
        owned_globs=list(getattr(args, "owned_glob", None) or []),
        slot=args.slot,
        epic=epic_val,
    )
    at_info = (get_last_dispatch_policy() or {}).get("auto_transmission")
    if isinstance(at_info, dict):
        print(
            f"[auto-transmission] gear={at_info.get('gear')} model={at_info.get('selected_model')} via {at_info.get('source')}",
            file=sys.stderr,
        )
    _enforce_gh_issue_binding(
        slot=args.slot,
        level=pcp_level,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        parent_issue=parent_issue_val,
        no_gh_issue=is_no_gh,
        cwd=resolved_cwd,
    )
    _enforce_peer_swarm_fairness(
        slot=args.slot,
        level=pcp_level,
        ticket_issue=raw_issue,
        no_gh_issue=is_no_gh,
        allow_peer_takeover=bool(args.allow_peer_takeover),
        cwd=resolved_cwd,
    )

    pcp_parent = str(args.parent_cid or _resolve_env_parent_cid()).strip()
    reg_path: pathlib.Path | None = pathlib.Path(args.registry_json).resolve() if args.registry_json else None
    reservation_token = ""
    if reg_path is not None:
        now_dt = datetime.now(timezone.utc)
        with _manifest_file_lock(reg_path):
            if reg_path.is_file():
                loaded = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                reg = loaded if isinstance(loaded, dict) else {"project_id": proj_id, "conversations": []}
            else:
                reg = {"project_id": proj_id, "conversations": []}
            if not reg.get("project_id") and proj_id:
                reg["project_id"] = proj_id
            convs = _prune_expired_reservations(_safe_list(reg.get("conversations")), now=now_dt)
            candidate_entry: dict[str, Any] = {
                "slot": args.slot,
                "level": pcp_level,
                "owned_globs": list(owned_globs),
                "ticket_issue": raw_issue,
                "output_dir": str(out_dir),
                "done_sentinel": str(out_dir / "DONE.json"),
                "status": "reserving",
            }
            if pcp_parent:
                candidate_entry["parent_conversation_id"] = pcp_parent
            if parent_issue_val:
                candidate_entry["parent_issue"] = parent_issue_val
            _validate_reservation_conflicts(
                convs,
                [candidate_entry],
                allow_overlap=bool(getattr(args, "allow_glob_overlap", False)),
                reject_same_slot=True,
                now=now_dt,
            )
            res_rec = _make_reservation_record(
                slot=args.slot,
                owned_globs=owned_globs,
                ticket_issue=raw_issue,
                level=pcp_level,
                parent_conversation_id=pcp_parent,
                parent_issue=parent_issue_val,
                output_dir=str(out_dir),
                done_sentinel=str(out_dir / "DONE.json"),
                now=now_dt,
            )
            reservation_token = res_rec["reservation_token"]
            convs.append(res_rec)
            reg["conversations"] = convs
            _atomic_write_json(reg_path, reg)

    budget_ops_dir = (resolved_cwd / ".ops") if resolved_cwd is not None else None
    budget_ledger = get_budget_ledger(budget_ops_dir)
    budget_handle: Any | None = None
    budget_receipt: dict[str, Any] | None = None
    try:
        try:
            bridge = _make_stigmergic_bridge(
                budget_ops_dir,
                repo_id=proj_id or "fractalpus",
                use_jev=not bool(getattr(args, "no_jev", False)),
            )
            if bridge is not None:
                try:
                    bridge.pre_launch_route_and_claim(
                        {
                            "slot": args.slot,
                            "level": pcp_level,
                            "role": pcp_role,
                            "model": resolved_model,
                            "owned_globs": owned_globs,
                            "tags": tags,
                        },
                        task_key=str(args.slot),
                    )
                except BaseException as exc:
                    if _is_budget_or_leakage_error(exc):
                        raise
                    print(
                        f"[stigmergic-bridge] warn: pre_launch_route_and_claim failed ({exc})",
                        file=sys.stderr,
                        flush=True,
                    )
            active_ledger, budget_handle = budget_reserve_launch(
                args.slot,
                ops_runtime_dir=budget_ops_dir,
                ledger=budget_ledger,
            )
            if active_ledger is not None and active_ledger is not budget_ledger:
                budget_ledger = active_ledger
            conv, used_model = create_full_conversation(
                project_id=proj_id,
                title=args.title,
                model=resolved_model,
                tags=tags,
                prompt_text=brief_text,
                allow_l0=(bool(args.allow_l0_model) or norm_bus_lvl == "l0"),
                cwd=resolved_cwd,
                level=pcp_level,
                is_sniper=is_sniper,
            )
            cid = conv.get("id")
            if not cid:
                raise RuntimeError(f"CreateConversation returned no id: {conv}")
        except BaseException as exc:
            failed_cid = str(getattr(exc, "conversation_id", "") or "").strip()
            b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
            if failed_cid:
                if reg_path is not None and reservation_token:
                    quarantine_rec: dict[str, Any] = {
                        "status": "failed_post_create",
                        "slot": args.slot,
                        "title": args.title,
                        "conversation_id": failed_cid,
                        "error": str(exc),
                        "launch_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    }
                    if b_res_id:
                        quarantine_rec["budget_reservation_id"] = b_res_id
                    try:
                        _commit_reservation_record_locked(
                            reg_path,
                            proj_id=proj_id,
                            slot=args.slot,
                            reservation_token=reservation_token,
                            rec=quarantine_rec,
                        )
                    except Exception:
                        pass
            else:
                budget_finalize_launch(budget_ledger, budget_handle, ok=False, reason=str(exc))
                if reg_path is not None and reservation_token:
                    _remove_reservation_by_token_locked(reg_path, reservation_token)
            raise
        b_res_id = str(getattr(budget_handle, "reservation_id", "") or "").strip() if budget_handle is not None else ""
        # Leave reservation lease OPEN at launch so cmd_retire can settle (--actual-usd / --rollback-budget).
        budget_receipt = {"reservation_id": b_res_id} if b_res_id else None
    finally:
        if budget_ledger is not None:
            try:
                budget_ledger.close()
            except Exception:
                pass

    # Persist conversation_id into registry_json IMMEDIATELY before shift-card minting (Astra P1 #11!)
    launch_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    rec: dict[str, Any] = {
        "status": "launched",
        "slot": args.slot,
        "level": pcp_level,
        "title": args.title,
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "tags": tags,
        "conversation_id": cid,
        "output_dir": str(out_dir),
        "done_sentinel": str(out_dir / "DONE.json"),
        "deliverable_path": str(out_dir / "deliverable.md"),
        "launch_utc": launch_utc,
    }
    if budget_receipt and budget_receipt.get("reservation_id"):
        rec["budget_reservation_id"] = budget_receipt["reservation_id"]
    if pcp_parent:
        rec["parent_conversation_id"] = pcp_parent
    if owned_globs:
        rec["owned_globs"] = owned_globs
    if raw_issue:
        rec["ticket_issue"] = raw_issue
    if is_sniper:
        rec["sniper"] = True
        rec["sniper_files"] = sniper_files
    if parent_issue_val:
        rec["parent_issue"] = parent_issue_val
    if is_no_gh:
        rec["no_gh_issue"] = True
    if reg_path is not None:
        _commit_reservation_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            reservation_token=reservation_token,
            rec=rec,
        )

    card_out = out_dir / "pcp_card.json"
    card_obj, written_cards = pcp_engine.mint_shift_card(
        conversation_id=cid,
        level=pcp_level,
        role=pcp_engine_role,
        slot=args.slot,
        title=args.title,
        parent_conversation_id=pcp_parent,
        workspace_root=args.repo_root or None,
        brief_file=str(pathlib.Path(args.brief_file).resolve()),
        child_manifest=args.child_manifest,
        deliverable_path=str(out_dir / "deliverable.md"),
        done_sentinel=str(out_dir / "DONE.json"),
        handoff_file=args.handoff_file,
        epic_issue=epic_val,
        ticket_issue=raw_issue,
        custom_layers=list(args.custom_layer or []),
        custom_pins=list(args.pcp_pin or []),
        output_card=card_out,
        shifts_dir=args.shifts_dir or None,
        strict_index=True,
    )
    written_cards = _index_shift_card_to_central_dir(
        card_obj,
        written_cards,
        ws_root=resolved_cwd,
        explicit_shifts_dir=str(args.shifts_dir or ""),
        no_central_index=bool(getattr(args, "no_central_index", False)),
    )
    card_extra: dict[str, Any] = {
        "model": used_model or resolved_model,
        "requested_model": resolved_model,
        "effective_model_arg": used_model,
        "launch_utc": launch_utc,
    }
    if pcp_parent:
        card_extra["parent_conversation_id"] = pcp_parent
    if pcp_engine.normalize_level(pcp_level) != norm_bus_lvl:
        card_extra["level"] = pcp_level
    if pcp_role != pcp_engine_role:
        card_extra["composable_role"] = pcp_role
    if parent_issue_val:
        card_extra["parent_issue"] = parent_issue_val
    if is_no_gh:
        card_extra["no_gh_issue"] = True
    if rec.get("budget_reservation_id"):
        card_extra["budget_reservation_id"] = str(rec["budget_reservation_id"])
    task_family_val = str(epic_val or "general")
    effective_overlay, auto_overlay_id = _resolve_auto_specialist_overlay(
        ops_dir=budget_ops_dir,
        role=pcp_role,
        task_family=task_family_val,
        tags=tags,
        explicit_overlay=getattr(args, "overlay", None),
        disabled=bool(getattr(args, "no_auto_overlay", False)),
    )
    pcp_hashes = _render_launch_pcp_hashes(
        card=card_obj,
        workspace_root=resolved_cwd,
        overlay=effective_overlay,
    )
    card_extra.update(pcp_hashes)
    if pcp_hashes.get("overlay_receipt_sha256") and auto_overlay_id:
        card_extra["auto_overlay_id"] = auto_overlay_id
    spec_info = _record_launch_specialization(
        ops_dir=budget_ops_dir,
        conversation_id=cid,
        task_text=brief_text,
        task_family=task_family_val,
        level=pcp_level,
        role=pcp_role,
        tags=tags,
        delivered_prompt_sha256=pcp_hashes.get("prompt_sha256", ""),
        use_jev=not bool(getattr(args, "no_jev", False)),
    )
    card_extra.update(spec_info)
    rdr = _emit_launch_routing_receipt(
        ops_dir=budget_ops_dir,
        conversation_id=cid,
        budget_reservation_id=str(rec.get("budget_reservation_id") or ""),
        slot=args.slot,
        level=pcp_level,
        role=pcp_role,
        model=used_model or resolved_model,
        tags=tags,
    )
    if isinstance(rdr, dict) and rdr.get("receipt_id"):
        card_extra["routing_receipt_id"] = str(rdr["receipt_id"])
    if is_sniper:
        card_extra["sniper"] = True
        if sniper_files:
            card_extra["sniper_files"] = list(sniper_files)
    _patch_written_shift_cards(written_cards, card_extra)

    rec["pcp_level"] = pcp_level
    rec["pcp_role"] = pcp_role
    if pcp_role != pcp_engine_role:
        rec["composable_role"] = pcp_role
    rec["pcp_card_path"] = str(card_out)
    rec["pcp_card_indices"] = [str(p) for p in written_cards]
    if reg_path is not None:
        _update_manifest_record_locked(
            reg_path,
            proj_id=proj_id,
            slot=args.slot,
            rec=rec,
            conversation_id=cid,
            require_match=True,
        )

    if retire_old_cid:
        try:
            retire_res = retire_conversation_tree(
                retire_old_cid,
                archive=True,
                recursive=False,
                shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
                repo_root=str(resolved_cwd or ""),
            )
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": True,
                "result": retire_res,
            }
        except Exception as exc:
            rec["retired_previous_l0"] = {
                "conversation_id": retire_old_cid,
                "ok": False,
                "error": str(exc),
            }

    if norm_bus_lvl == "l2" and 1 <= len(raw_owned_globs) <= sniper_cap and all("*" not in g for g in raw_owned_globs):
        rec["warning"] = "SNIPER_FAST_PATH_RECOMMENDED"

    print(json.dumps(rec), flush=True)
    return 0


def _status_cs_timeout_s() -> float:
    raw = os.environ.get("FRACTALPUS_CS_STATUS_TIMEOUT_S", "2.0").strip()
    try:
        return max(0.1, float(raw))
    except ValueError:
        return 2.0


def get_conv_state(cid: str, *, timeout: float | None = None) -> str:
    eff_timeout = _status_cs_timeout_s() if timeout is None else max(0.1, float(timeout))
    try:
        d = call_cs("GetConversation", {"conversationId": cid}, timeout=eff_timeout)
        c = d.get("conversation", d)
        if isinstance(c, dict) and (c.get("annotations") or {}).get("archived"):
            return "ARCHIVED"
        return str(c.get("state", {}).get("runState", "UNKNOWN")).replace("RUN_STATE_", "")
    except TypeError:
        # Backward compatibility for test monkeypatches that define call_cs(method, payload) without timeout kwarg.
        try:
            d = call_cs("GetConversation", {"conversationId": cid})
            c = d.get("conversation", d)
            if isinstance(c, dict) and (c.get("annotations") or {}).get("archived"):
                return "ARCHIVED"
            return str(c.get("state", {}).get("runState", "UNKNOWN")).replace("RUN_STATE_", "")
        except Exception as exc:
            return f"ERR({type(exc).__name__})"
    except Exception as exc:
        return f"ERR({type(exc).__name__})"


def _check_matching_done_sentinel(dp: pathlib.Path, *, expected_cid: str, expected_slot: str) -> tuple[bool, str]:
    """Verify DONE.json belongs to THIS exact conversation_id & slot and passes strict schema (Astra P0 #2!)."""
    if not dp.is_file():
        return False, "missing"
    errs = validate_json_packet(
        dp,
        "done",
        expected_cid=expected_cid,
        expected_slot=expected_slot,
        tolerate_non_strict_sentinel=True,
    )
    if not errs:
        return True, "DONE"
    if any(e.startswith("conversation_id_mismatch:") for e in errs):
        return False, "STALE_DONE"
    return False, f"INVALID_DONE({', '.join(errs[:3])})"


def _is_retired_card(card: dict[str, Any]) -> bool:
    """Return True if a shift card or manifest entry represents a retired/archived conversation."""
    if not isinstance(card, dict):
        return False
    status = str(card.get("status") or "").strip().lower()
    return (
        status == "retired"
        or bool(card.get("retired"))
        or bool(card.get("retired_utc"))
        or bool(card.get("archived"))
        or _is_shift_ended_title(card.get("title"))
    )


def _is_stale_age_card(
    card: dict[str, Any],
    *,
    max_age_hours: float | None,
    now_dt: datetime | None = None,
) -> bool:
    """Return True if a card has a parseable timestamp strictly older than `max_age_hours`."""
    if max_age_hours is None or max_age_hours <= 0 or not isinstance(card, dict):
        return False
    ref_dt = now_dt or datetime.now(timezone.utc)
    for key in ("updated_utc", "launch_utc", "created_utc"):
        raw = card.get(key)
        if not _is_nonempty_str(raw):
            continue
        parsed = _parse_iso_utc(str(raw))
        if parsed is not None:
            return (ref_dt - parsed).total_seconds() > (float(max_age_hours) * 3600.0)
    return False


def _extract_issue_label(entry: dict[str, Any], card: dict[str, Any]) -> str:
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        for key in ("ticket_issue", "gh_issue", "issue", "epic_issue", "gh_epic"):
            val = str(src.get(key) or "").strip().lstrip("#")
            if val:
                return val
    return ""


def _load_shift_cards_map(
    shifts_dir: pathlib.Path | None,
    *,
    repo_root: pathlib.Path | str | None = None,
) -> dict[str, dict[str, Any]]:
    """Read all valid JSON shift cards across `shifts_dir` and `<repo_root>/.ops/shifts/`."""
    cards_by_cid: dict[str, dict[str, Any]] = {}
    search_dirs: list[pathlib.Path] = []
    seen_dirs: set[pathlib.Path] = set()
    candidates: list[pathlib.Path | None] = [shifts_dir]
    if repo_root is not None and str(repo_root).strip():
        candidates.append(pathlib.Path(repo_root) / ".ops" / "shifts")
    for cand in candidates:
        if cand is None:
            continue
        try:
            resolved_dir = cand.resolve()
        except OSError:
            resolved_dir = cand
        if resolved_dir not in seen_dirs and cand.is_dir():
            seen_dirs.add(resolved_dir)
            search_dirs.append(cand)

    seen_files: set[pathlib.Path] = set()
    for sdir in search_dirs:
        card_paths: list[pathlib.Path] = []
        try:
            card_paths.extend(sorted(sdir.glob("*.json")))
        except OSError:
            pass
        try:
            card_paths.extend(sorted(sdir.glob("*/pcp_card.json")))
        except OSError:
            pass
        for cp in card_paths:
            try:
                resolved_cp = cp.resolve()
            except OSError:
                resolved_cp = cp
            if resolved_cp in seen_files:
                continue
            seen_files.add(resolved_cp)
            card = _read_json_dict_quiet(cp)
            if card is None:
                continue
            raw_cid = str(card.get("conversation_id") or "").strip()
            raw_slot = str(card.get("slot") or "").strip()
            if not raw_cid and not raw_slot:
                continue
            if not raw_cid and cp.name != "pcp_card.json":
                raw_cid = cp.stem.strip()
            if raw_cid:
                cards_by_cid[raw_cid] = card
    return cards_by_cid


def _resolve_entry_model(entry: dict[str, Any], card: dict[str, Any]) -> str:
    """Resolve the best available model identifier from a manifest entry or shift card."""
    for src in (entry, card):
        if not isinstance(src, dict):
            continue
        for key in ("effective_model_arg", "requested_model", "model"):
            val = str(src.get(key) or "").strip()
            if val:
                return val
    return ""


def _compute_watchdog_zone(steps: int | None, cfg: dict[str, Any] | None = None) -> str:
    """Classify a step count against configured shift budgets (`GREEN`/`YELLOW`/`RED`/`UNKNOWN`)."""
    if steps is None:
        return "UNKNOWN"
    try:
        budgets = config_loader.resolve_shift_budgets(cfg=cfg)
        yellow = float(budgets.get("yellow_steps", 160))
        red = float(budgets.get("red_steps", 280))
    except Exception:
        yellow = 160.0
        red = 280.0
    if steps >= red:
        return "RED"
    if steps >= yellow:
        return "YELLOW"
    return "GREEN"


def _resolve_live_steps(
    cid: str,
    *,
    card: dict[str, Any] | None = None,
    entry: dict[str, Any] | None = None,
) -> int | None:
    """Return observed step count from entry/card or PCP telemetry, or None if unavailable."""
    for src in (entry, card):
        if isinstance(src, dict) and _is_finite_num(src.get("steps")):
            return int(src["steps"])
    if not cid:
        return None
    try:
        telem = load_pcp_telemetry(cid, search_dirs=None)
        if isinstance(telem, dict) and _is_finite_num(telem.get("steps")):
            return int(telem["steps"])
    except Exception:
        return None
    return None


def _build_status_tree(
    manifest: dict[str, Any],
    *,
    shifts_dir: pathlib.Path | None = None,
    include_retired: bool = False,
    max_age_hours: float | None = None,
) -> dict[str, Any]:
    """Build a hierarchical parent-child depth tree (L0 -> L1 -> L2 -> L3) iteratively from manifest + shift cards."""
    cards_by_cid = _load_shift_cards_map(shifts_dir)
    manifest_d = _safe_dict(manifest)
    now_dt = datetime.now(timezone.utc)

    manifest_parent = str(
        manifest_d.get("parent_conversation_id") or manifest_d.get("parent_cid") or ""
    ).strip()

    nodes: dict[str, dict[str, Any]] = {}
    extra_nodes: list[dict[str, Any]] = []

    def _fetch_node_rpc(item: tuple[str, dict[str, Any] | None, dict[str, Any] | None, bool]) -> tuple[str | None, int | None]:
        req_cid, req_card, req_entry, need_state = item
        fetched_state: str | None = None
        if need_state and req_cid:
            fetched_state = get_conv_state(req_cid)
        fetched_steps = _resolve_live_steps(req_cid, card=req_card, entry=req_entry)
        return fetched_state, fetched_steps

    # Pre-collect unique node CIDs requiring live RPC state / step resolution and fetch concurrently.
    rpc_requests: dict[str, tuple[str, dict[str, Any] | None, dict[str, Any] | None, bool]] = {}
    manifest_entries = [e for e in _safe_list(manifest_d.get("conversations")) if isinstance(e, dict)]
    for e in manifest_entries:
        e_cid = str(e.get("conversation_id") or "").strip()
        if not e_cid or e_cid in rpc_requests:
            continue
        card = _safe_dict(cards_by_cid.get(e_cid))
        is_retired = _is_retired_card(e) or _is_retired_card(card)
        if is_retired and not include_retired:
            continue
        if not include_retired and max_age_hours is not None and max_age_hours > 0:
            has_entry_ts = any(_is_nonempty_str(e.get(k)) for k in ("updated_utc", "launch_utc", "created_utc"))
            age_src = e if has_entry_ts else card
            if _is_stale_age_card(age_src, max_age_hours=max_age_hours, now_dt=now_dt):
                continue
        need_state = not bool(e.get("status")) and not bool(card.get("status"))
        rpc_requests[e_cid] = (e_cid, card, e, need_state)

    for card_cid, card in cards_by_cid.items():
        if not card_cid or card_cid in rpc_requests or not isinstance(card, dict):
            continue
        is_retired = _is_retired_card(card)
        if is_retired and not include_retired:
            continue
        if not include_retired and _is_stale_age_card(card, max_age_hours=max_age_hours, now_dt=now_dt):
            continue
        need_state = not bool(card.get("status"))
        rpc_requests[card_cid] = (card_cid, card, None, need_state)

    prefetched_rpc: dict[str, tuple[str | None, int | None]] = {}
    if rpc_requests:
        req_items = list(rpc_requests.values())
        if parallel_fetch_status is not None and len(req_items) > 1:
            rpc_results = parallel_fetch_status(
                req_items,
                _fetch_node_rpc,
                max_workers=16,
                timeout_s=10.0,
            )
            for res in rpc_results:
                r_cid = res.item[0]
                if res.ok and isinstance(res.value, tuple):
                    prefetched_rpc[r_cid] = res.value
                else:
                    err_label = "ERR(TimeoutError)" if res.timed_out else "ERR(RpcError)"
                    prefetched_rpc[r_cid] = (err_label, None)
        else:
            for req in req_items:
                r_cid = req[0]
                try:
                    prefetched_rpc[r_cid] = _fetch_node_rpc(req)
                except Exception as exc:
                    prefetched_rpc[r_cid] = (f"ERR({type(exc).__name__})", None)

    def _node_from_entry(e: dict[str, Any]) -> dict[str, Any] | None:
        cid = str(e.get("conversation_id") or "").strip()
        card = _safe_dict(cards_by_cid.get(cid)) if cid else {}
        is_retired = _is_retired_card(e) or _is_retired_card(card)
        if is_retired and not include_retired:
            return None
        if not include_retired and max_age_hours is not None and max_age_hours > 0:
            # Prefer entry timestamp when present, otherwise fall back to card timestamp.
            has_entry_ts = any(_is_nonempty_str(e.get(k)) for k in ("updated_utc", "launch_utc", "created_utc"))
            age_src = e if has_entry_ts else card
            if _is_stale_age_card(age_src, max_age_hours=max_age_hours, now_dt=now_dt):
                return None
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        tags = list(_safe_list(e.get("tags")))
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = _infer_level_and_role(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, _ = (
            _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        pf_state, pf_steps = prefetched_rpc.get(cid, (None, None)) if cid else (None, None)
        if done_ok:
            status = "DONE"
        elif e.get("status"):
            status = str(e["status"])
        elif card.get("status"):
            status = str(card["status"])
        elif cid:
            status = pf_state if pf_state is not None else get_conv_state(cid)
        else:
            status = "UNLAUNCHED"
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = pf_steps if cid in prefetched_rpc else _resolve_live_steps(cid, card=card, entry=e)
        watchdog_zone = _compute_watchdog_zone(steps)
        model = _resolve_entry_model(e, card)
        issue = _extract_issue_label(e, card)
        return {
            "conversation_id": cid,
            "slot": slot,
            "level": lvl_disp,
            "role": role,
            "model": model,
            "issue": issue,
            "status": status,
            "parent_conversation_id": parent_cid,
            "parent_cid": parent_cid,
            "steps": steps,
            "watchdog_zone": watchdog_zone,
            "retired": is_retired,
            "depth": 0,
            "children": [],
        }

    for e in manifest_entries:
        node = _node_from_entry(e)
        if node is None:
            continue
        cid = node["conversation_id"]
        if cid and cid not in nodes:
            nodes[cid] = node
        else:
            # Keep duplicate CIDs and anonymous entries instead of silently dropping them.
            extra_nodes.append(node)

    # Pull in descendant shift cards from shifts_dir (supports discovering L2/L3 cards under manifest L1/L2s).
    added = True
    while added:
        added = False
        for card_cid, card in cards_by_cid.items():
            if card_cid in nodes or not isinstance(card, dict):
                continue
            is_retired = _is_retired_card(card)
            if is_retired and not include_retired:
                continue
            if not include_retired and _is_stale_age_card(card, max_age_hours=max_age_hours, now_dt=now_dt):
                continue
            parent_cid = str(card.get("parent_conversation_id") or "").strip()
            if parent_cid and parent_cid in nodes:
                slot = str(card.get("slot") or "").strip()
                title = str(card.get("title") or "")
                inf_lvl, inf_role = _infer_level_and_role(slot=slot, title=title)
                raw_lvl = str(card.get("level") or inf_lvl).strip()
                try:
                    lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
                except ValueError:
                    lvl_disp = raw_lvl
                role = str(card.get("composable_role") or card.get("role") or inf_role).strip()
                dp = pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
                done_ok, _ = (
                    _check_matching_done_sentinel(dp, expected_cid=card_cid, expected_slot=slot)
                    if dp
                    else (False, "missing")
                )
                pf_state, pf_steps = prefetched_rpc.get(card_cid, (None, None))
                fallback_state = str(card.get("status") or (pf_state if pf_state is not None else get_conv_state(card_cid)))
                status = "DONE" if done_ok else fallback_state
                eff_parent = parent_cid if parent_cid != card_cid else ""
                steps = pf_steps if card_cid in prefetched_rpc else _resolve_live_steps(card_cid, card=card, entry=None)
                watchdog_zone = _compute_watchdog_zone(steps)
                model = _resolve_entry_model({}, card)
                nodes[card_cid] = {
                    "conversation_id": card_cid,
                    "slot": slot,
                    "level": lvl_disp,
                    "role": role,
                    "model": model,
                    "issue": _extract_issue_label({}, card),
                    "status": status,
                    "parent_conversation_id": eff_parent,
                    "parent_cid": eff_parent,
                    "steps": steps,
                    "watchdog_zone": watchdog_zone,
                    "retired": is_retired,
                    "depth": 0,
                    "children": [],
                }
                added = True

    all_nodes = list(nodes.values()) + extra_nodes
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []
    for node in all_nodes:
        parent_cid = node["parent_conversation_id"]
        if parent_cid and parent_cid in nodes and parent_cid != node["conversation_id"]:
            children_map.setdefault(parent_cid, []).append(node)
        else:
            roots.append(node)

    def _sort_key(n: dict[str, Any]) -> tuple[str, str]:
        return (n["slot"], n["conversation_id"])

    roots.sort(key=_sort_key)
    max_depth = 0
    total_nodes = 0
    visited_obj_ids: set[int] = set()
    expanded_parent_cids: set[str] = set()

    def _assign_iterative(start_node: dict[str, Any], start_depth: int) -> None:
        nonlocal max_depth, total_nodes
        stack: list[tuple[dict[str, Any], int]] = [(start_node, start_depth)]
        queued_obj_ids: set[int] = {id(start_node)}
        while stack:
            node, depth = stack.pop()
            nid = id(node)
            if nid in visited_obj_ids:
                continue
            visited_obj_ids.add(nid)
            node["depth"] = depth
            if depth > max_depth:
                max_depth = depth
            total_nodes += 1
            cid = node["conversation_id"]
            if cid and cid not in expanded_parent_cids:
                expanded_parent_cids.add(cid)
                kids = [
                    k for k in sorted(children_map.get(cid, []), key=_sort_key)
                    if id(k) not in visited_obj_ids and id(k) not in queued_obj_ids
                ]
            else:
                kids = []
            node["children"] = kids
            for kid in reversed(kids):
                queued_obj_ids.add(id(kid))
                stack.append((kid, depth + 1))

    for root in roots:
        _assign_iterative(root, 0)

    # Guard against pure parent cycles with no root: break any unvisited nodes into roots.
    for node in sorted(all_nodes, key=_sort_key):
        if id(node) not in visited_obj_ids:
            roots.append(node)
            _assign_iterative(node, 0)

    return {
        "roots": roots,
        "max_depth": max_depth,
        "total_nodes": total_nodes,
    }


def _render_status_tree_ascii(tree: dict[str, Any]) -> str:
    """Render a compact 1-line-per-node ASCII status tree iteratively."""
    roots = _safe_list(_safe_dict(tree).get("roots"))
    if not roots:
        return "(no active shifts)"
    lines: list[str] = []
    # Stack items: (node, prefix, is_last, is_root)
    stack: list[tuple[dict[str, Any], str, bool, bool]] = []
    for i in range(len(roots) - 1, -1, -1):
        if isinstance(roots[i], dict):
            stack.append((roots[i], "", i == len(roots) - 1, True))
    seen: set[int] = set()
    while stack:
        node, prefix, is_last, is_root = stack.pop()
        if id(node) in seen:
            continue
        seen.add(id(node))
        slot = str(node.get("slot") or node.get("conversation_id") or "<unnamed>")
        lvl = str(node.get("level") or "?")
        role = str(node.get("role") or "?")
        zone = str(node.get("watchdog_zone") or "UNKNOWN")
        steps = node.get("steps")
        steps_str = str(int(steps)) if _is_finite_num(steps) else "-"
        issue_raw = str(node.get("issue") or "").strip().lstrip("#")
        issue_str = f"#{issue_raw}" if issue_raw else "#-"
        connector = "" if is_root else ("`-- " if is_last else "|-- ")
        lines.append(f"{prefix}{connector}{slot} | {lvl}/{role} | {zone} {steps_str} | {issue_str}")
        child_prefix = "" if is_root else (prefix + ("    " if is_last else "|   "))
        kids = [k for k in _safe_list(node.get("children")) if isinstance(k, dict)]
        for i in range(len(kids) - 1, -1, -1):
            stack.append((kids[i], child_prefix, i == len(kids) - 1, False))
    return "\n".join(lines)


def _render_status_table(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "(no active shifts)"
    cols = ("slot", "level", "role", "model", "steps", "zone", "state")
    table_rows = [
        (
            str(r.get("slot") or "-"),
            str(r.get("level") or "-"),
            str(r.get("role") or "-"),
            str(r.get("model") or "-"),
            str(int(r["steps"])) if _is_finite_num(r.get("steps")) else "-",
            str(r.get("watchdog_zone") or "-"),
            str(r.get("status") or r.get("run_state") or "-"),
        )
        for r in rows
    ]
    widths = [
        max(len(col), *(len(row[i]) for row in table_rows))
        for i, col in enumerate(cols)
    ]
    header = "  ".join(col.ljust(widths[i]) for i, col in enumerate(cols))
    sep = "  ".join("-" * w for w in widths)
    lines = [header, sep]
    for row in table_rows:
        lines.append("  ".join(row[i].ljust(widths[i]) for i in range(len(cols))))
    return "\n".join(lines)


def _normalize_manifest_paths(raw_manifest: Any) -> list[str]:
    """Normalize a CLI manifest value (None, str, list, or tuple) into non-empty path strings."""
    if not raw_manifest:
        return []
    if isinstance(raw_manifest, (list, tuple)):
        return [str(p).strip() for p in raw_manifest if str(p or "").strip()]
    text = str(raw_manifest).strip()
    return [text] if text else []


def _load_and_merge_manifests(manifest_paths: list[str]) -> dict[str, Any]:
    """Load one or more manifest JSON files and merge conversations cleanly."""
    merged_convs: list[dict[str, Any]] = []
    seen_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    parents_seen: list[str] = []
    merged_meta: dict[str, Any] = {}

    for raw_path in manifest_paths:
        loaded = json.loads(pathlib.Path(raw_path).resolve().read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, dict):
            continue
        for key in ("shifts_dir", "repo_root"):
            val = str(loaded.get(key) or "").strip()
            if val and key not in merged_meta:
                merged_meta[key] = val
        m_parent = str(
            loaded.get("parent_conversation_id") or loaded.get("parent_cid") or ""
        ).strip()
        parents_seen.append(m_parent)
        for item in _safe_list(loaded.get("conversations")):
            if not isinstance(item, dict):
                continue
            entry = copy.deepcopy(item)
            cid = str(entry.get("conversation_id") or "").strip()
            if m_parent and cid != m_parent and not str(
                entry.get("parent_conversation_id") or entry.get("parent_cid") or ""
            ).strip():
                entry["parent_conversation_id"] = m_parent
                entry["parent_cid"] = m_parent
            slot = str(entry.get("slot") or "").strip()
            dedup_key = ("cid", cid) if cid else ("slot", slot)
            existing = seen_by_key.get(dedup_key)
            if existing is not None:
                for field, value in entry.items():
                    if value in (None, "", [], {}):
                        continue
                    cur = existing.get(field)
                    if cur in (None, "", [], {}):
                        existing[field] = value
                continue
            seen_by_key[dedup_key] = entry
            merged_convs.append(entry)

    unique_parents = list(dict.fromkeys(parents_seen))
    merged: dict[str, Any] = dict(merged_meta)
    if len(unique_parents) == 1 and unique_parents[0]:
        merged["parent_conversation_id"] = unique_parents[0]
    merged["conversations"] = merged_convs
    return merged


def cmd_status(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    manifest_paths = _normalize_manifest_paths(getattr(args, "manifest", None))
    only_active = bool(getattr(args, "only_active", False))
    include_retired = False if only_active else bool(getattr(args, "include_retired", False) or getattr(args, "all", False))
    max_age_arg = getattr(args, "max_age_hours", 24.0)
    max_age_hours: float | None = None if include_retired else (float(max_age_arg) if max_age_arg is not None else 24.0)
    if manifest_paths:
        manifest = _load_and_merge_manifests(manifest_paths)
    else:
        manifest = {"conversations": []}
    shifts_dir = _resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
        repo_root=str(getattr(args, "repo_root", "") or ""),
    )
    cards_by_cid = _load_shift_cards_map(shifts_dir)
    if not manifest_paths:
        now_dt = datetime.now(timezone.utc)
        is_tree = bool(getattr(args, "tree", False))
        entries = [
            card for card in sorted(
                cards_by_cid.values(),
                key=lambda c: (str(c.get("slot") or ""), str(c.get("conversation_id") or "")),
            )
            if include_retired or (
                not _is_retired_card(card)
                and not _is_stale_age_card(card, max_age_hours=max_age_hours, now_dt=now_dt)
            )
        ]
        manifest["conversations"] = entries
    if bool(getattr(args, "tree", False)):
        tree = _build_status_tree(
            manifest,
            shifts_dir=shifts_dir,
            include_retired=include_retired,
            max_age_hours=max_age_hours,
        )
        if bool(getattr(args, "json", False)) and not bool(getattr(args, "ascii", False)):
            tree_payload = dict(tree)
            tree_payload["control_plane"] = {
                "budget_ledger": get_budget_ledger_summary(),
                "circuit_breakers": get_cs_circuit_summary(),
            }
            print(json.dumps(tree_payload, indent=2), flush=True)
        else:
            print(_render_status_tree_ascii(tree), flush=True)
        return 0
    manifest_parent = str(
        manifest.get("parent_conversation_id") or manifest.get("parent_cid") or ""
    ).strip()
    try:
        status_budget_s = max(0.2, float(os.environ.get("FRACTALPUS_STATUS_TIMEOUT_S", "1.5")))
    except (TypeError, ValueError):
        status_budget_s = 1.5
    status_deadline = time.monotonic() + status_budget_s
    rpc_dead = False
    rows = []
    for e in _safe_list(manifest.get("conversations")):
        if not isinstance(e, dict):
            continue
        cid = str(e.get("conversation_id") or "").strip()
        card = _safe_dict(cards_by_cid.get(cid)) if cid else {}
        is_retired = _is_retired_card(e) or _is_retired_card(card)
        if is_retired and not include_retired:
            continue
        slot = str(e.get("slot") or card.get("slot") or "").strip()
        if not cid and not slot:
            continue
        tags = list(_safe_list(e.get("tags")))
        title = str(e.get("title") or card.get("title") or "")
        inf_lvl, inf_role = _infer_level_and_role(slot=slot, tags=tags, title=title)
        raw_lvl = str(e.get("pcp_level") or e.get("level") or card.get("level") or inf_lvl).strip()
        try:
            lvl_disp = _format_level_display(normalize_bus_level(raw_lvl))
        except ValueError:
            lvl_disp = raw_lvl
        role = str(
            e.get("composable_role")
            or e.get("pcp_role")
            or e.get("role")
            or card.get("composable_role")
            or card.get("role")
            or inf_role
        ).strip()
        dp = pathlib.Path(e["done_sentinel"]) if e.get("done_sentinel") else (
            pathlib.Path(card["done_sentinel"]) if card.get("done_sentinel") else None
        )
        done_ok, done_state = (
            _check_matching_done_sentinel(dp, expected_cid=cid, expected_slot=slot)
            if (dp and cid)
            else (False, "missing")
        )
        if done_ok:
            status = "DONE"
            run_state = "DONE"
        elif e.get("status"):
            status = str(e["status"])
            run_state = status
        elif card.get("status"):
            status = str(card["status"])
            run_state = status
        elif cid:
            remaining_s = status_deadline - time.monotonic()
            if rpc_dead or remaining_s <= 0.05:
                run_state = "UNKNOWN"
            else:
                try:
                    run_state = get_conv_state(cid, timeout=min(_status_cs_timeout_s(), remaining_s))
                except TypeError:
                    run_state = get_conv_state(cid)
                if run_state.startswith("ERR("):
                    rpc_dead = True
            status = run_state
        else:
            run_state = "UNLAUNCHED"
            status = "UNLAUNCHED"
        parent_cid = str(
            e.get("parent_conversation_id")
            or e.get("parent_cid")
            or card.get("parent_conversation_id")
            or manifest_parent
            or ""
        ).strip()
        if parent_cid == cid:
            parent_cid = ""
        steps = _resolve_live_steps(cid, card=card, entry=e)
        rows.append({
            "slot": slot,
            "conversation_id": cid,
            "run_state": run_state,
            "has_done": done_ok,
            "done_state": done_state,
            "model": _resolve_entry_model(e, card),
            "parent_cid": parent_cid,
            "level": lvl_disp,
            "role": role,
            "steps": steps,
            "watchdog_zone": _compute_watchdog_zone(steps),
            "status": status,
            "retired": is_retired,
        })
    if bool(getattr(args, "summary", False)):
        active_n = done_n = failed_n = retired_n = unresolved_n = 0
        by_level: dict[str, int] = {}
        for r in rows:
            lvl = str(r.get("level") or "unknown")
            by_level[lvl] = by_level.get(lvl, 0) + 1
            if r.get("retired"):
                retired_n += 1
                continue
            st_u = str(r.get("status") or r.get("run_state") or "").strip().upper()
            if r.get("has_done") or st_u in ("DONE", "COMPLETED"):
                done_n += 1
            elif st_u.startswith("ERR") or st_u in ("FAILED", "ERROR", "CRASHED", "BLOCKED", "TIMED_OUT"):
                failed_n += 1
            elif st_u in ("UNKNOWN", "UNLAUNCHED", "MISSING", ""):
                unresolved_n += 1
            else:
                active_n += 1
        summary = {
            "total": len(rows),
            "active": active_n,
            "done": done_n,
            "failed": failed_n,
            "retired": retired_n,
            "unresolved": unresolved_n,
            "by_level": by_level,
            "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
            "control_plane": {
                "budget_ledger": get_budget_ledger_summary(),
                "circuit_breakers": get_cs_circuit_summary(),
            },
        }
        print(json.dumps(summary, separators=(",", ":")), flush=True)
        return 0
    if str(getattr(args, "format", "json") or "json") == "table":
        print(_render_status_table(rows), flush=True)
        return 0
    print(json.dumps(rows, indent=2), flush=True)
    return 0


def _active_child_conversations(parent_cid: str, shifts_dir: pathlib.Path | None) -> list[str]:
    return org_bus_supervisor._active_child_conversations(
        parent_cid,
        shifts_dir,
        check_done_fn=_check_matching_done_sentinel,
    )


def _check_matching_done_sentinel_with_inbox(
    dp: pathlib.Path,
    *,
    expected_cid: str,
    expected_slot: str,
) -> tuple[bool, str]:
    done, reason = _check_matching_done_sentinel(
        dp,
        expected_cid=expected_cid,
        expected_slot=expected_slot,
    )
    if not done:
        try:
            queued = check_durable_inbox_wake(expected_cid)
            if queued:
                print(
                    f"[watch] durable_inbox wake queued for {expected_slot or expected_cid} "
                    f"({expected_cid}): {len(queued)} message(s)",
                    flush=True,
                )
        except Exception:
            pass
    return done, reason


_RECIPIENT_NOT_FOUND_RE = re.compile(r'recipient\s+"[^"]+"\s+not\s+found', re.IGNORECASE)


def _detect_delivery_failure(cid: str, done_path: pathlib.Path | None = None) -> str | None:
    """Detect transcript delivery failure (`recipient "..." not found`) or missing DONE.json."""
    if cid:
        brain_root = pathlib.Path.home() / ".gemini" / "antigravity" / "brain" / cid
        transcript = brain_root / ".system_generated" / "logs" / "transcript.jsonl"
        if transcript.is_file():
            try:
                size = transcript.stat().st_size
                with open(transcript, "rb") as fh:
                    if size > 65536:
                        fh.seek(size - 65536)
                    tail = fh.read().decode("utf-8", errors="ignore")
                if _RECIPIENT_NOT_FOUND_RE.search(tail):
                    return "recipient_not_found"
            except OSError:
                pass
    if done_path is not None and not done_path.is_file():
        return "missing_done_json"
    return None


def _has_recent_child_activity(cid: str, grace_seconds: float) -> bool:
    """Return True if the child's brain task artifacts or transcript were updated within grace_seconds."""
    if not cid or grace_seconds < 0:
        return False
    now = time.time()
    brain_sys = pathlib.Path.home() / ".gemini" / "antigravity" / "brain" / cid / ".system_generated"
    try:
        tasks_dir = brain_sys / "tasks"
        if tasks_dir.is_dir():
            for entry in tasks_dir.iterdir():
                if entry.is_file() and (now - entry.stat().st_mtime) <= grace_seconds:
                    return True
        transcript = brain_sys / "logs" / "transcript.jsonl"
        if transcript.is_file() and (now - transcript.stat().st_mtime) <= grace_seconds:
            return True
    except OSError:
        return False
    return False


def _watch_parent_cid(args: argparse.Namespace) -> int:
    """Watch all active child conversations of --parent-cid without requiring a manifest."""
    parent_cid = str(getattr(args, "parent_cid", "") or "").strip()
    _repo_root = str(getattr(args, "repo_root", "") or "").strip()
    shifts_dir = pcp_engine.resolve_shifts_dir(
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
    deadline = time.monotonic() + max(0.0, max_wait)

    def _load_children() -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        if shifts_dir is None or not shifts_dir.is_dir():
            return out
        seen_cids: set[str] = set()
        candidates = list(sorted(shifts_dir.glob("*.json"))) + list(
            sorted(shifts_dir.glob("*/pcp_card.json"))
        )
        for p in candidates:
            data = _read_json_dict_quiet(p)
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
                is_done, _ = _check_matching_done_sentinel(
                    done_path,
                    expected_cid=cid,
                    expected_slot=slot,
                )
                if is_done:
                    idle_since.pop(cid, None)
                    continue
            all_done = False
            if _has_active_background_task is not None:
                try:
                    bg_active, _bg_info = _has_active_background_task(cid)
                    if bg_active:
                        idle_since.pop(cid, None)
                        continue
                except Exception:
                    pass
            try:
                state = str(get_conv_state(cid) or "")
            except Exception:
                state = ""
            if "IDLE" in state.upper():
                failure = _detect_delivery_failure(cid, done_path)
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
                    elif _has_recent_child_activity(cid, idle_grace):
                        idle_since.pop(cid, None)
                        continue
                    else:
                        now_mono = time.monotonic()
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
        if time.monotonic() >= deadline:
            print(json.dumps({"event": "TIMEOUT", "parent_cid": parent_cid, "count": len(children)}), flush=True)
            return 0
        time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))


def cmd_watch(args: argparse.Namespace) -> int:
    repo_root_arg = str(getattr(args, "repo_root", "") or "").strip()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip()
    if bool(getattr(args, "restore", False)):
        restore_fn = getattr(org_bus_supervisor, "restore_persisted_watches", None)
        if restore_fn is None:
            print(
                json.dumps({"error": "org_bus_supervisor.restore_persisted_watches is not available"}),
                file=sys.stderr,
                flush=True,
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
        return 0
    if ops_dir_arg or repo_root_arg:
        watch_ops_dir = (
            pathlib.Path(ops_dir_arg)
            if ops_dir_arg
            else (pathlib.Path(repo_root_arg) / ".ops")
        )
        bridge = _make_stigmergic_bridge(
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
                if _is_budget_or_leakage_error(exc):
                    raise
                print(f"[stigmergic-bridge] warn: on_watch_tick failed ({exc})", file=sys.stderr, flush=True)
    if str(getattr(args, "parent_cid", "") or "").strip() and not str(getattr(args, "manifest", "") or "").strip():
        return _watch_parent_cid(args)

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
            return 1

    return org_bus_supervisor.cmd_watch(
        args,
        get_conv_state_fn=get_conv_state,
        has_recent_activity_fn=_has_recent_brain_or_swarm_activity,
        active_children_fn=_active_child_conversations,
        check_done_fn=_check_matching_done_sentinel,
        scan_inbox_fn=scan_durable_inbox,
        sleep_fn=time.sleep,
        monotonic_fn=time.monotonic,
        normalize_glob_fn=normalize_owned_glob,
        globs_overlap_fn=globs_may_overlap,
        resolve_shifts_dir_fn=pcp_engine.resolve_shifts_dir,
    )


def _stamp_retired_shift_cards(
    cid: str,
    *,
    archived: bool,
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    now_utc: str = "",
) -> list[str]:
    _writer = _bus_atomic_write_json if _bus_atomic_write_json is not None else _atomic_write_json
    return org_bus_supervisor._stamp_retired_shift_cards(
        cid,
        archived=archived,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        now_utc=now_utc,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        atomic_write_json_fn=_writer,
    )


def prune_shift_cards(
    *,
    shifts_dir: str = "",
    repo_root: str = "",
    dry_run: bool = False,
    now_utc: str = "",
) -> dict[str, Any]:
    return org_bus_supervisor.prune_shift_cards(
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        dry_run=dry_run,
        now_utc=now_utc,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        is_retired_card_fn=_is_retired_card,
        atomic_write_json_fn=_atomic_write_json,
    )


def cmd_prune_cards(args: argparse.Namespace) -> int:
    return org_bus_supervisor.cmd_prune_cards(
        args,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        is_retired_card_fn=_is_retired_card,
        atomic_write_json_fn=_atomic_write_json,
    )


def retire_conversation_tree(
    root_cid: str,
    *,
    archive: bool = True,
    recursive: bool = True,
    prefix: str = "[SHIFT-ENDED]",
    shifts_dir: str = "",
    repo_root: str = "",
    manifest_path: str = "",
    manifest: dict[str, Any] | None = None,
    now_utc: str = "",
) -> dict[str, Any]:
    return org_bus_supervisor.retire_conversation_tree(
        root_cid,
        archive=archive,
        recursive=recursive,
        prefix=prefix,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        manifest_path=manifest_path,
        manifest=manifest,
        now_utc=now_utc,
        call_cs_fn=call_cs,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        atomic_write_json_fn=_atomic_write_json,
    )


def _is_card_completed(card: dict[str, Any], *, expected_cid: str = "") -> bool:
    """Return True if a shift card's DONE sentinel is valid DONE/completed or title starts with [SHIFT-ENDED]."""
    title = str(card.get("title") or "").strip()
    if title.startswith("[SHIFT-ENDED]"):
        return True
    sentinel_raw = str(card.get("done_sentinel") or "").strip()
    if not sentinel_raw:
        return False
    sentinel_path = pathlib.Path(sentinel_raw)
    card_cid = expected_cid or str(card.get("conversation_id") or card.get("cid") or "").strip()
    card_slot = str(card.get("slot") or "").strip()
    ok, _status = _check_matching_done_sentinel(
        sentinel_path,
        expected_cid=card_cid,
        expected_slot=card_slot,
    )
    return ok


def cmd_rotate(args: argparse.Namespace) -> int:
    try:
        result = org_bus_supervisor.rotate_conversation(
            args.from_cid,
            args.handoff_dir,
            args.trigger,
            new_cid=str(getattr(args, "new_cid", "") or "").strip(),
            exclude_cids=list(getattr(args, "exclude_cid", None) or []),
            archive=bool(getattr(args, "archive", True)),
            recursive=bool(getattr(args, "recursive", True)),
            prefix=str(getattr(args, "prefix", "[SHIFT-ENDED]") or "[SHIFT-ENDED]"),
            shifts_dir=str(getattr(args, "shifts_dir", "") or ""),
            repo_root=str(getattr(args, "repo_root", "") or ""),
            manifest_path=str(getattr(args, "manifest", "") or ""),
            registry_json=str(getattr(args, "registry_json", "") or ""),
            dry_run=bool(getattr(args, "dry_run", False)),
            call_cs_fn=call_cs,
            resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
            atomic_write_json_fn=_atomic_write_json,
        )
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr, flush=True)
        return 2
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result.get("ok", False) else 1


def cmd_retire(args: argparse.Namespace) -> int:
    cid_arg = str(getattr(args, "conversation_id", "") or "").strip()
    manifest_arg = str(getattr(args, "manifest", "") or "").strip()
    slot_arg = str(getattr(args, "slot", "") or "").strip()
    all_completed_flag = bool(getattr(args, "all_completed", False))
    if cid_arg:
        _warn_non_uuid_cid(cid_arg, context="cmd_retire")
    active_selectors = [
        name
        for name, present in (
            ("--conversation-id/--cid", bool(cid_arg)),
            ("--slot", bool(slot_arg)),
            ("--all-completed", all_completed_flag),
        )
        if present
    ]
    if len(active_selectors) > 1:
        print(
            json.dumps({
                "error": f"Conflicting target selectors: {', '.join(active_selectors)} cannot be combined.",
                "conflicting_flags": active_selectors,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if not cid_arg and not manifest_arg and not slot_arg and not all_completed_flag:
        print(
            json.dumps({"error": "Provide --conversation-id/--cid, --slot, --manifest, or --all-completed."}),
            file=sys.stderr,
            flush=True,
        )
        return 2

    shifts_dir_arg = str(getattr(args, "shifts_dir", "") or "")
    repo_root_arg = str(getattr(args, "repo_root", "") or "")
    archive_flag = bool(getattr(args, "archive", True))
    raw_recursive = getattr(args, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)
    prefix_arg = args.prefix or "[SHIFT-ENDED]"
    dry_run_flag = bool(getattr(args, "dry_run", False))

    resolved_repo = pathlib.Path(repo_root_arg) if repo_root_arg else pathlib.Path.cwd()
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else (resolved_repo / ".ops")
    )
    wave_id_arg = str(getattr(args, "wave_id", "") or "").strip() or None
    resolved_shifts_dir = pcp_engine.resolve_shifts_dir(
        ws_root=resolved_repo,
        explicit_shifts_dir=shifts_dir_arg or None,
    )

    def _retire_one_cid(target_cid: str) -> dict[str, Any]:
        return retire_conversation_tree(
            target_cid,
            archive=archive_flag,
            recursive=recursive_flag,
            prefix=prefix_arg,
            shifts_dir=shifts_dir_arg,
            repo_root=repo_root_arg,
            manifest_path=manifest_arg,
        )

    if all_completed_flag and not cid_arg:
        cards_map = _load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo)
        manifest_cids: set[str] | None = None
        if manifest_arg:
            m_path = pathlib.Path(manifest_arg).resolve()
            try:
                raw_m = json.loads(m_path.read_text(encoding="utf-8-sig"))
                m_entries, _ = org_bus_supervisor._normalize_registry_payload(raw_m)
            except Exception as exc:
                print(
                    json.dumps({"manifest": str(m_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            # Strictly scope --all-completed ONLY to CIDs present in --manifest!
            manifest_cids = {
                str(e.get("conversation_id") or e.get("cid") or e.get("id") or "").strip().lower()
                for e in m_entries
                if isinstance(e, dict)
            }
            manifest_cids.discard("")
        selected: list[tuple[str, str]] = []
        seen_sel: set[str] = set()
        for card_cid, card in sorted(cards_map.items()):
            norm_card_cid = str(card_cid or "").strip().lower()
            if manifest_cids is not None and (not manifest_cids or norm_card_cid not in manifest_cids):
                continue
            if card.get("retired") or card.get("active") is False:
                continue
            if _is_card_completed(card, expected_cid=card_cid):
                seen_sel.add(card_cid)
                selected.append((str(card.get("slot") or "").strip(), card_cid))
        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot_name, lane_cid in selected:
                lanes.append(
                    {
                        "slot": slot_name,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif selected:
            sel_cids = [lane_cid for _, lane_cid in selected]
            slot_by_cid = {lane_cid: slot_name for slot_name, lane_cid in selected}
            if parallel_retire_tree is not None and len(sel_cids) > 1:
                rpc_results = parallel_retire_tree(
                    sel_cids,
                    _retire_one_cid,
                    max_workers=8,
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot_name, lane_cid in selected:
                    try:
                        res = _retire_one_cid(lane_cid)
                        lanes.append({"slot": slot_name, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot_name, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot_name, "conversation_id": lane_cid, "error": str(exc)})
        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "all_completed",
                "manifest": manifest_arg or None,
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
            },
        )
        payload = {
            "all_completed": True,
            "manifest": str(pathlib.Path(manifest_arg).resolve()) if manifest_arg else None,
            "dry_run": dry_run_flag,
            "selected_count": len(selected),
            "retired_count": retired_count,
            "lanes": lanes,
            "errors": errors,
            "post_retire": post_retire,
        }
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if slot_arg and not cid_arg:
        cards_map = _load_shift_cards_map(resolved_shifts_dir, repo_root=resolved_repo)
        matching_cids: list[str] = []
        seen_cids: set[str] = set()
        for card_cid, card in cards_map.items():
            if str(card.get("slot") or "").strip() != slot_arg:
                continue
            if _is_retired_card(card):
                continue
            if card_cid not in seen_cids:
                seen_cids.add(card_cid)
                matching_cids.append(card_cid)
        if manifest_arg:
            manifest_path = pathlib.Path(manifest_arg).resolve()
            try:
                raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
                entries, _ = org_bus_supervisor._normalize_registry_payload(raw_manifest)
            except Exception as exc:
                print(
                    json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                    file=sys.stderr,
                    flush=True,
                )
                return 2
            for entry in entries:
                if str(entry.get("slot") or "").strip() == slot_arg:
                    if _is_retired_card(entry):
                        continue
                    e_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
                    if e_cid and e_cid not in seen_cids:
                        seen_cids.add(e_cid)
                        matching_cids.append(e_cid)
        if not matching_cids:
            print(
                json.dumps({"error": f"No unretired shift card found for --slot '{slot_arg}'."}),
                file=sys.stderr,
                flush=True,
            )
            return 2
        if len(matching_cids) > 1:
            print(
                json.dumps({
                    "error": f"Multiple unretired conversation IDs found for --slot '{slot_arg}'. Use --cid to disambiguate.",
                    "matching_cids": sorted(matching_cids),
                }),
                file=sys.stderr,
                flush=True,
            )
            return 2
        cid_arg = matching_cids[0]

    if manifest_arg and not cid_arg:
        manifest_path = pathlib.Path(manifest_arg).resolve()
        try:
            raw_manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
            entries, _ = org_bus_supervisor._normalize_registry_payload(raw_manifest)
        except Exception as exc:
            print(
                json.dumps({"manifest": str(manifest_path), "error": f"Failed to load manifest: {exc}"}),
                file=sys.stderr,
                flush=True,
            )
            return 2

        manifest_targets: list[tuple[str, str]] = []
        for entry in entries:
            lane_cid = str(entry.get("conversation_id") or entry.get("cid") or entry.get("id") or "").strip()
            slot = str(entry.get("slot") or "").strip()
            if not lane_cid:
                continue
            manifest_targets.append((slot, lane_cid))

        lanes: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        retired_cids: list[str] = []
        if dry_run_flag:
            for slot, lane_cid in manifest_targets:
                lanes.append(
                    {
                        "slot": slot,
                        "conversation_id": lane_cid,
                        "dry_run": True,
                        "planned_archive": archive_flag,
                        "planned_recursive": recursive_flag,
                    }
                )
        elif manifest_targets:
            m_cids = [lc for _, lc in manifest_targets]
            m_slot_by_cid = {lc: sl for sl, lc in manifest_targets}

            def _retire_manifest_cid(target_cid: str) -> dict[str, Any]:
                return retire_conversation_tree(
                    target_cid,
                    archive=archive_flag,
                    recursive=recursive_flag,
                    prefix=prefix_arg,
                    shifts_dir=shifts_dir_arg,
                    repo_root=repo_root_arg,
                    manifest_path=str(manifest_path),
                )

            if parallel_retire_tree is not None and len(m_cids) > 1:
                rpc_results = parallel_retire_tree(
                    m_cids,
                    _retire_manifest_cid,
                    max_workers=8,
                    timeout_s=30.0,
                    retries=1,
                    retry_backoff_s=0.5,
                )
                for r in rpc_results:
                    l_cid = r.item
                    l_slot = m_slot_by_cid.get(l_cid, "")
                    if r.ok and isinstance(r.value, dict):
                        lanes.append({"slot": l_slot, "conversation_id": l_cid, "result": r.value})
                        retired_cids.append(l_cid)
                        if r.value.get("descendant_errors"):
                            errors.append({"slot": l_slot, "conversation_id": l_cid, "descendant_errors": r.value["descendant_errors"]})
                    else:
                        errors.append({"slot": l_slot, "conversation_id": l_cid, "error": str(r.error or "retire_failed")})
            else:
                for slot, lane_cid in manifest_targets:
                    try:
                        res = _retire_manifest_cid(lane_cid)
                        lanes.append({"slot": slot, "conversation_id": lane_cid, "result": res})
                        retired_cids.append(lane_cid)
                        if res.get("descendant_errors"):
                            errors.append({"slot": slot, "conversation_id": lane_cid, "descendant_errors": res["descendant_errors"]})
                    except Exception as exc:
                        errors.append({"slot": slot, "conversation_id": lane_cid, "error": str(exc)})

        retired_count = len(retired_cids)
        post_retire = _run_post_retire_hooks(
            repo_root=resolved_repo,
            ops_dir=retire_ops_dir,
            wave_id=wave_id_arg,
            retired_cids=retired_cids,
            dry_run=dry_run_flag,
            context={
                "mode": "manifest",
                "manifest": str(manifest_path),
                "shifts_dir": shifts_dir_arg,
                "rollback_budget": bool(getattr(args, "rollback_budget", False)),
                "actual_usd": getattr(args, "actual_usd", None),
            },
        )
        payload = {
            "manifest": str(manifest_path),
            "dry_run": dry_run_flag,
            "lanes": lanes,
            "retired_count": retired_count,
            "errors": errors,
            "post_retire": post_retire,
        }
        print(json.dumps(payload), flush=True)
        return 1 if errors else 0

    if dry_run_flag:
        print(
            json.dumps(
                {
                    "conversation_id": cid_arg,
                    "dry_run": True,
                    "planned_archive": archive_flag,
                    "planned_recursive": recursive_flag,
                }
            ),
            flush=True,
        )
        return 0

    result = retire_conversation_tree(
        cid_arg,
        archive=archive_flag,
        recursive=recursive_flag,
        prefix=prefix_arg,
        shifts_dir=shifts_dir_arg,
        repo_root=repo_root_arg,
        manifest_path=manifest_arg,
    )
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    res_id = str(getattr(args, "budget_reservation_id", "") or "").strip()
    retired_card: dict[str, Any] = {}
    try:
        s_dir = _resolve_shifts_dir_for_manifest({}, shifts_dir=shifts_dir_arg, repo_root=repo_root_arg)
        if s_dir is not None:
            cards = _load_shift_cards_map(s_dir)
            retired_card = _safe_dict(cards.get(cid_arg))
            if not res_id:
                res_id = str(retired_card.get("budget_reservation_id") or "").strip()
    except Exception:
        retired_card = {}
    retire_ops_dir = (
        pathlib.Path(ops_dir_arg)
        if ops_dir_arg
        else ((pathlib.Path(repo_root_arg) / ".ops") if repo_root_arg else (pathlib.Path.cwd() / ".ops"))
    )
    rollback_flag = bool(getattr(args, "rollback_budget", False))
    actual_usd_arg = getattr(args, "actual_usd", None)
    delegation_mode = str(
        retired_card.get("delegation_mode")
        or retired_card.get("chosen_arm")
        or retired_card.get("selection_chosen_role")
        or retired_card.get("composable_role")
        or retired_card.get("role")
        or "unknown"
    ).strip() or "unknown"
    bridge = _make_stigmergic_bridge(
        retire_ops_dir,
        use_jev=not bool(getattr(args, "no_jev", False)),
    )
    if bridge is not None:
        try:
            bridge.post_retire_settle(
                {"conversation_id": cid_arg, "reservation_id": res_id},
                delegation_mode,
                passed=not rollback_flag,
                task_key=cid_arg or None,
            )
        except BaseException as exc:
            if _is_budget_or_leakage_error(exc):
                raise
            print(f"[stigmergic-bridge] warn: post_retire_settle failed ({exc})", file=sys.stderr, flush=True)
    _run_post_retire_hooks(
        repo_root=resolved_repo,
        ops_dir=retire_ops_dir,
        wave_id=wave_id_arg,
        retired_cids=[cid_arg],
        slot=slot_arg,
        dry_run=dry_run_flag,
        context={
            "mode": "single_cid",
            "reservation_id": res_id,
            "actual_usd": actual_usd_arg,
            "rollback_budget": rollback_flag,
            "shifts_dir": shifts_dir_arg,
            "role": delegation_mode,
        },
    )
    print(json.dumps(result), flush=True)
    return 1 if result.get("descendant_errors") else 0


def cmd_metrics(args: argparse.Namespace) -> int:
    scope_key = str(getattr(args, "scope_key", "org_bus") or "org_bus").strip() or "org_bus"
    ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
    payload = {
        "budget_ledger": get_budget_ledger_summary(ops_dir_arg, scope_key=scope_key),
        "circuit_breakers": get_cs_circuit_summary(),
    }
    print(json.dumps(payload, indent=2), flush=True)
    return 0


def cmd_blind_excerpt(args: argparse.Namespace) -> int:
    text = str(getattr(args, "text", "") or "")
    file_arg = str(getattr(args, "file", "") or "").strip()
    if file_arg:
        text = pathlib.Path(file_arg).read_text(encoding="utf-8", errors="replace")
    entry = export_blind_excerpt_packet(
        text,
        queue_path=args.queue_path,
        review_id=getattr(args, "review_id", None) or None,
        ttl_seconds=int(getattr(args, "ttl_seconds", 3600)),
        max_chars=int(getattr(args, "max_chars", 2000)),
    )
    print(json.dumps(entry, indent=2), flush=True)
    return 0 if entry.get("available", True) is not False else 1


def _resolve_shifts_dir_for_manifest(
    manifest: dict[str, Any],
    *,
    shifts_dir: str = "",
    repo_root: str = "",
) -> pathlib.Path | None:
    return org_bus_supervisor._resolve_shifts_dir_for_manifest(
        manifest,
        shifts_dir=shifts_dir,
        repo_root=repo_root,
        resolve_primary_repo_root_fn=_resolve_primary_repo_root,
        resolve_shifts_dir_fn=pcp_engine.resolve_shifts_dir,
    )


def _notify_child_rebind(
    cid: str,
    old_parent_cid: str,
    new_parent_cid: str,
    slot: str,
    manifest_path: pathlib.Path | None,
) -> dict[str, Any]:
    return org_bus_supervisor._notify_child_rebind(
        cid,
        old_parent_cid,
        new_parent_cid,
        slot,
        manifest_path,
        send_msg_fn=send_conversation_message,
    )


def _is_l0_record(entry: dict[str, Any], card: dict[str, Any] | None = None) -> bool:
    return org_bus_supervisor._is_l0_record(
        entry,
        card,
        normalize_bus_level_fn=normalize_bus_level,
    )


def _enrich_rebind_receipts(
    result: dict[str, Any],
    receipts: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    if not isinstance(result, dict) or not receipts:
        return result
    for key in ("rebound", "notify_errors"):
        items = result.get(key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("conversation_id") or "").strip()
            receipt = receipts.get(cid)
            if not isinstance(receipt, dict):
                continue
            for field in ("transport", "http_status", "fallback_used"):
                if field in receipt:
                    item[field] = receipt[field]
            for opt_field in ("queued", "inbox_path"):
                if opt_field in receipt:
                    item[opt_field] = receipt[opt_field]
    return result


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
    receipts: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    for target_cid in (new_parent_cid, from_parent_cid):
        if str(target_cid or "").strip():
            w = _warn_non_uuid_cid(target_cid, context="rebind")
            if w:
                warnings.append(w)

    def _check_done_with_active(
        dp: pathlib.Path, *, expected_cid: str, expected_slot: str
    ) -> tuple[bool, str]:
        done_ok, reason = _check_matching_done_sentinel(
            dp, expected_cid=expected_cid, expected_slot=expected_slot
        )
        if done_ok and include_done_active:
            state = str(get_conv_state(expected_cid) or "").strip().upper()
            if state == "RUNNING" or (
                state not in {"", "ARCHIVED", "UNKNOWN", "NOT_FOUND"}
                and not state.startswith("ERR(")
            ):
                return False, f"ACTIVE_{state}"
        return done_ok, reason

    def _wrapped_send_msg(cid: str, text: str) -> dict[str, Any]:
        try:
            receipt = send_conversation_message(cid, text)
        except Exception as exc:
            receipts[str(cid or "").strip()] = {
                "transport": "rpc:SendMessage",
                "http_status": _parse_http_status(str(exc)),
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

    result, rc = org_bus_supervisor.rebind_children(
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
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        is_retired_card_fn=_is_retired_card,
        check_done_fn=_check_done_with_active if include_done_active else _check_matching_done_sentinel,
        get_conv_state_fn=get_conv_state,
        send_msg_fn=_wrapped_send_msg,
        normalize_bus_level_fn=normalize_bus_level,
        resolve_project_id_fn=resolve_project_id,
        atomic_write_json_fn=_atomic_write_json,
    )
    enriched = _enrich_rebind_receipts(result, receipts)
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
    warn_msg = _warn_non_uuid_cid(cid, context="cmd_inbox")
    messages = read_durable_inbox(
        cid,
        inbox_dir=inbox_dir,
        mark_seen=(full or ack),
        full=full,
        ack=ack,
        mark_notified=(not full and not ack),
    )
    telemetry = _durable_inbox_telemetry(_resolve_bus_inbox_dir(inbox_dir), cid)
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
    if not _is_nonempty_str(text):
        print(
            json.dumps({"error": "Provide a non-empty message via --msg or --message."}),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if bool(getattr(args, "dry_run", False)):
        warn_msg = _warn_non_uuid_cid(cid, context="cmd_send")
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
        import inspect

        sig = inspect.signature(send_conversation_message)
        accepts_allow_file_inbox = (
            "allow_file_inbox" in sig.parameters
            or any(
                p.kind == inspect.Parameter.VAR_KEYWORD
                for p in sig.parameters.values()
            )
        )
        if accepts_allow_file_inbox:
            receipt = send_conversation_message(
                cid,
                text,
                allow_file_inbox=allow_file_inbox,
            )
        else:
            receipt = send_conversation_message(cid, text)
    except Exception as exc:
        err_text = str(exc)
        http_status = _parse_http_status(err_text)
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


def _is_nonempty_str(val: Any) -> bool:
    return isinstance(val, str) and bool(val.strip())


def _validate_l3_telemetry_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional L3 delegation telemetry fields in DONE.json."""
    errs: list[str] = []
    for key in ("l3_children_count", "l3_subagents_count"):
        if key in data and data[key] is not None:
            val = data[key]
            if isinstance(val, bool) or not isinstance(val, int) or val < 0:
                errs.append(f"invalid_{key}:{val!r}")
    if "independent_verifier_used" in data and data["independent_verifier_used"] is not None:
        if not isinstance(data["independent_verifier_used"], bool):
            errs.append(f"invalid_independent_verifier_used:{data['independent_verifier_used']!r}")
    if "delegation_mode" in data and data["delegation_mode"] is not None:
        dm = data["delegation_mode"]
        if not isinstance(dm, str) or not dm.strip() or dm.strip() not in VALID_DELEGATION_MODES:
            allowed_dm = ", ".join(sorted(VALID_DELEGATION_MODES))
            errs.append(f"invalid_delegation_mode:{dm!r} (allowed: {allowed_dm})")
    return errs


def _validate_honesty_fields(data: dict[str, Any]) -> list[str]:
    """Validate optional v1.2.0 DONE.json honesty ladder and capability-accounting fields."""
    errs: list[str] = []
    if "verification_tier" in data and data["verification_tier"] is not None:
        vt = data["verification_tier"]
        if not isinstance(vt, str) or vt.strip().lower() not in VALID_VERIFICATION_TIERS:
            allowed_vt = ", ".join(sorted(VALID_VERIFICATION_TIERS))
            errs.append(f"invalid_verification_tier:{vt!r} (allowed: {allowed_vt})")
    if "activated_live" in data and data["activated_live"] is not None:
        if not isinstance(data["activated_live"], bool):
            errs.append(f"invalid_activated_live:{data['activated_live']!r}")
    if "capability_accounting" in data and data["capability_accounting"] is not None:
        ca = data["capability_accounting"]
        if not isinstance(ca, list):
            errs.append("invalid_capability_accounting:must_be_list")
        else:
            for idx, item in enumerate(ca):
                if not isinstance(item, dict):
                    errs.append(f"invalid_capability_accounting[{idx}]:must_be_object")
                    continue
                if not _is_nonempty_str(item.get("removed_capability")):
                    errs.append(f"invalid_capability_accounting[{idx}]:missing_removed_capability")
                has_new_home = _is_nonempty_str(item.get("new_home"))
                has_retired = _is_nonempty_str(item.get("retired_reason"))
                if not (has_new_home or has_retired):
                    errs.append(
                        f"invalid_capability_accounting[{idx}]:requires_new_home_or_retired_reason"
                    )
    return errs


_SIGNAL_RECEIPT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("git_sha", re.compile(r"(?<![A-Za-z0-9])(?=[0-9a-f]*[0-9])[0-9a-f]{7,40}(?![A-Za-z0-9])")),
    ("diff_stat", re.compile(r"\b\d+\s+files?\s+changed\b|\binsertions?\(\+\)|\bdeletions?\(-\)", re.IGNORECASE)),
    ("test_output", re.compile(r"\b\d+\s+passed\b|\bpytest\b|\bPASS:|command exited|\bRan\s+\d+\s+tests?\b", re.IGNORECASE)),
    ("exit_code", re.compile(r"\bexit(?:ed)?(?:\s+(?:with\s+)?code)?\s*[=:]?\s*\d+\b|\brc\s*=\s*\d+\b", re.IGNORECASE)),
    (
        "artifact_path",
        re.compile(
            r"(?:\.json|\.py|\.md|\.toml|\.yml|\.yaml|\.sh|\.ps1)\b(?::\d+|#L\d+)?|file://|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.[A-Za-z0-9]+",
            re.IGNORECASE,
        ),
    ),
)
_THEATER_PROSE_RE = re.compile(
    r"\b(?:successfully completed|seamlessly|excited to|thrilled to|flawless(?:ly)?|"
    r"100%\s+done|everything looks great|comprehensive solution|robust and scalable|"
    r"mission accomplished|rock[- ]solid|effortlessly)\b",
    re.IGNORECASE,
)
_RUNTIME_PATH_HINT_RE = re.compile(
    r"(?:^|[/\\])(?:scripts|hooks|src|bin)[/\\]|(?:\.py|\.sh|\.ps1|\.js|\.ts)\b|\bcli\b",
    re.IGNORECASE,
)


def _inspect_deliverable_signal_first(deliv_path: pathlib.Path | None) -> dict[str, Any]:
    """Check leading 25 non-empty lines of deliverable.md for primary tool receipts."""
    if deliv_path is None or not deliv_path.is_file():
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    try:
        text = deliv_path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    leading = [ln.strip() for ln in text.splitlines() if ln.strip()][:25]
    if not leading:
        return {
            "signal_first": None,
            "receipt_categories": [],
            "theater_hits": [],
        }
    sample = "\n".join(leading)
    categories = [name for name, pat in _SIGNAL_RECEIPT_PATTERNS if pat.search(sample)]
    theater_hits = sorted({m.group(0).lower() for m in _THEATER_PROSE_RE.finditer(sample)})
    return {
        "signal_first": len(categories) > 0,
        "receipt_categories": categories,
        "theater_hits": theater_hits,
    }


def _collect_runtime_path_hints(data: dict[str, Any], sibling_card: pathlib.Path) -> list[str]:
    hints: list[str] = []
    for key in ("files_changed", "changed_files", "owned_globs", "sniper_files"):
        vals = data.get(key)
        if isinstance(vals, list):
            for v in vals:
                if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                    hints.append(str(v))
    if sibling_card.is_file():
        card = _read_json_dict_quiet(sibling_card)
        if card is not None:
            for key in ("owned_globs", "sniper_files"):
                vals = card.get(key)
                if isinstance(vals, list):
                    for v in vals:
                        if _is_nonempty_str(v) and _RUNTIME_PATH_HINT_RE.search(str(v)):
                            hints.append(str(v))
    return list(dict.fromkeys(hints))


def assess_done_honesty(path: pathlib.Path, data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-fatal honesty ladder warnings and signal_first score for DONE.json."""
    warnings: list[str] = []
    raw_tier = data.get("verification_tier")
    norm_tier = raw_tier.strip().lower() if isinstance(raw_tier, str) else ""
    activated_live = data.get("activated_live") if isinstance(data.get("activated_live"), bool) else None
    cap_acct = data.get("capability_accounting") if isinstance(data.get("capability_accounting"), list) else []

    runtime_hints = _collect_runtime_path_hints(data, path.parent / "pcp_card.json")
    if norm_tier == "unit_verified":
        if activated_live is False:
            warnings.append(
                "verification_tier is 'unit_verified' and activated_live is false: live runtime path has not been exercised."
            )
        elif runtime_hints:
            sample = ", ".join(runtime_hints[:3])
            warnings.append(
                f"verification_tier is 'unit_verified' alongside runtime/CLI/hook paths ({sample}): verify live execution before closeout."
            )
        else:
            warnings.append(
                "verification_tier is 'unit_verified': unit checks passed, live end-to-end verification not declared."
            )

    if activated_live is False:
        warnings.append(
            "activated_live is false ('Is it on?'): confirm this change is wired and exercised in a real runtime path."
        )

    deliv_raw = data.get("deliverable_path")
    deliv_path = pathlib.Path(str(deliv_raw)) if _is_nonempty_str(deliv_raw) else None
    sig_info = _inspect_deliverable_signal_first(deliv_path)
    signal_first = sig_info["signal_first"]
    if signal_first is False:
        if sig_info["theater_hits"]:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain celebratory prose "
                f"({', '.join(sig_info['theater_hits'][:3])}) without primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )
        else:
            warnings.append(
                "signal_first is false: leading 25 lines of deliverable contain no primary tool receipts "
                "(git SHA, diff stat, test output, exit code, or artifact path)."
            )

    honesty_score = {
        "verification_tier": norm_tier or None,
        "activated_live": activated_live,
        "capability_accounting_count": len(cap_acct),
        "signal_first": signal_first,
        "leading_receipt_categories": sig_info["receipt_categories"],
        "leading_receipt_count": len(sig_info["receipt_categories"]),
        "theater_phrase_hits": sig_info["theater_hits"],
        "warning_count": len(warnings),
    }
    return {
        "warnings": warnings,
        "signal_first": signal_first,
        "honesty_score": honesty_score,
    }


def _is_strict_done_schema_version(val: Any) -> bool:
    if isinstance(val, bool) or val is None:
        return False
    if isinstance(val, (int, float)):
        return val >= 2
    s = str(val).strip()
    if not s:
        return False
    try:
        return float(s.split(".", 1)[0]) >= 2
    except ValueError:
        return False


_ASTRA_DOCS_EXTS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif")


def _is_docs_only_file(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    if norm.startswith("docs/"):
        return True
    return norm.endswith(_ASTRA_DOCS_EXTS)


def assess_done_astra_pass1(data: dict[str, Any]) -> dict[str, Any]:
    """Compute non-blocking Astra Pass-1 receipt status for DONE.json (cap: max_astra_audits_per_pr=1)."""
    has_receipt = any(
        _is_nonempty_str(data.get(k))
        for k in ("astra_pass1_receipt", "astra_pass1_verdict")
    )
    if not has_receipt:
        ap1 = data.get("astra_pass1")
        if isinstance(ap1, dict):
            has_receipt = any(
                _is_nonempty_str(ap1.get(k))
                for k in ("verdict", "meta_path", "receipt", "status")
            )
    raw_files = data.get("files_changed")
    files = [str(f).strip() for f in raw_files if isinstance(f, str) and f.strip()] if isinstance(raw_files, list) else []
    non_docs = [f for f in files if not _is_docs_only_file(f)]
    if has_receipt:
        return {
            "status": "present",
            "max_astra_audits_per_pr": 1,
            "has_receipt": True,
            "warning": None,
        }
    if non_docs:
        return {
            "status": "missing_non_blocking",
            "max_astra_audits_per_pr": 1,
            "has_receipt": False,
            "warning": (
                f"astra_pass1 receipt missing for {len(non_docs)} non-docs file(s) "
                "(non-blocking; cap: max_astra_audits_per_pr=1, no Round-2+ loops)."
            ),
        }
    return {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }


def validate_done_sentinel(
    path: pathlib.Path,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
    strict: bool = False,
) -> dict[str, Any]:
    """Full DONE.json validation returning errors, non-fatal honesty warnings, and signal_first score."""
    errs = validate_json_packet(
        path,
        "done",
        expected_cid=expected_cid,
        expected_slot=expected_slot,
        strict=strict,
    )
    data = _read_json_dict_quiet(path) if path.is_file() else None
    honesty = assess_done_honesty(path, data) if data is not None else {
        "warnings": [],
        "signal_first": None,
        "honesty_score": None,
    }
    astra_info = assess_done_astra_pass1(data) if data is not None else {
        "status": "not_required",
        "max_astra_audits_per_pr": 1,
        "has_receipt": False,
        "warning": None,
    }
    warnings = list(honesty["warnings"])
    if astra_info.get("warning"):
        warnings.append(str(astra_info["warning"]))
    return {
        "valid": len(errs) == 0,
        "file": str(path),
        "kind": "done",
        "errors": errs,
        "warnings": warnings,
        "signal_first": honesty["signal_first"],
        "honesty_score": honesty["honesty_score"],
        "astra_pass1": astra_info,
    }
def _is_valid_iso_utc(val: Any) -> bool:
    if not _is_nonempty_str(val):
        return False
    try:
        datetime.fromisoformat(str(val).replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _is_l3_inherited_parent_ticket(
    card_data: dict[str, Any],
    data: dict[str, Any],
    bound_ticket: str,
    *,
    done_path: pathlib.Path | None = None,
) -> bool:
    """Return True when an L3 shift inherits its parent's GitHub ticket rather than owning its own."""
    if card_data.get("no_gh_issue") is True:
        return False
    lvl = str(card_data.get("level") or data.get("level") or "").strip().lower()
    if lvl != "l3":
        return False
    norm_ticket = str(bound_ticket or "").strip().lstrip("#").strip()
    if not norm_ticket:
        return False
    if card_data.get("inherited_parent_issue") is True or data.get("inherited_parent_issue") is True:
        return True
    for src in (card_data, data):
        pi = str(src.get("parent_issue") or "").strip().lstrip("#").strip()
        if pi and pi == norm_ticket:
            return True
    parent_cid = str(
        card_data.get("parent_conversation_id")
        or card_data.get("parent_cid")
        or data.get("parent_conversation_id")
        or ""
    ).strip()
    safe_parent_cid = (
        parent_cid
        if parent_cid and pathlib.Path(parent_cid).name == parent_cid and parent_cid not in (".", "..")
        else ""
    )
    self_card = (done_path.parent / "pcp_card.json") if done_path is not None else None
    seen_paths: set[str] = set()

    def _matches_parent_card(cand_path: pathlib.Path) -> bool:
        try:
            key = os.path.normcase(str(cand_path.resolve()))
        except OSError:
            key = os.path.normcase(str(cand_path))
        if key in seen_paths:
            return False
        seen_paths.add(key)
        if self_card is not None:
            try:
                if cand_path.resolve() == self_card.resolve():
                    return False
            except OSError:
                pass
        if not cand_path.is_file():
            return False
        pcard = _read_json_dict_quiet(cand_path)
        if not pcard:
            return False
        if parent_cid:
            if str(pcard.get("conversation_id") or "").strip() != parent_cid:
                return False
        else:
            plvl = str(pcard.get("level") or "").strip().lower()
            if plvl not in ("l0", "l1", "l2"):
                return False
        p_ticket = str(pcard.get("ticket_issue") or "").strip().lstrip("#").strip()
        return bool(p_ticket and p_ticket == norm_ticket)

    if done_path is not None and _matches_parent_card(done_path.parent.parent / "pcp_card.json"):
        return True

    if safe_parent_cid:
        shift_candidates: list[pathlib.Path] = []
        ws_root_str = str(card_data.get("workspace_root") or "").strip()
        ws_root_path: pathlib.Path | None = pathlib.Path(ws_root_str) if ws_root_str else None
        if done_path is not None:
            try:
                for anc in done_path.resolve().parents:
                    shift_candidates.append(anc / ".ops" / "shifts" / f"{safe_parent_cid}.json")
            except OSError:
                pass
        if ws_root_path is not None:
            shift_candidates.append(ws_root_path / ".ops" / "shifts" / f"{safe_parent_cid}.json")
        for cand in shift_candidates:
            if _matches_parent_card(cand):
                return True
        extra_candidates: list[pathlib.Path] = []
        if ws_root_path is not None:
            try:
                sdir = _resolve_shifts_dir_for_manifest({}, repo_root=ws_root_str)
                if sdir is not None:
                    extra_candidates.append(sdir / f"{safe_parent_cid}.json")
            except Exception:
                pass
            try:
                primary_root = _resolve_primary_repo_root(ws_root_path)
                if primary_root is not None:
                    extra_candidates.append(primary_root / ".ops" / "shifts" / f"{safe_parent_cid}.json")
            except Exception:
                pass
        try:
            central_sdir = pcp_engine.resolve_shifts_dir(ws_root=ws_root_path)
            if central_sdir is not None:
                extra_candidates.append(central_sdir / f"{safe_parent_cid}.json")
        except Exception:
            pass
        for cand in extra_candidates:
            if _matches_parent_card(cand):
                return True
    return False


def validate_json_packet(
    path: pathlib.Path,
    kind: str,
    *,
    expected_cid: str = "",
    expected_slot: str = "",
    strict: bool = False,
    tolerate_non_strict_sentinel: bool = False,
) -> list[str]:
    errs: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return [f"invalid_json: {exc}"]
    if not isinstance(data, dict):
        return ["root must be a JSON object"]
    enforce_strict = kind != "handoff" and (
        strict or _is_strict_done_schema_version(data.get("schema_version"))
    )
    tolerate_sentinel = kind != "handoff" and not enforce_strict and tolerate_non_strict_sentinel
    sibling_deliv = path.parent / "deliverable.md"
    has_sibling_deliv = tolerate_sentinel and sibling_deliv.is_file() and sibling_deliv.stat().st_size > 0
    sibling_card = path.parent / "pcp_card.json"
    card_data: dict[str, Any] = {}
    bound_ticket = ""
    inherited_l3_parent_ticket = False
    if kind != "handoff" and sibling_card.is_file():
        try:
            loaded_card = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
            card_data = loaded_card if isinstance(loaded_card, dict) else {}
        except Exception:
            card_data = {}
        if card_data.get("no_gh_issue") is True:
            bound_ticket = ""
        else:
            bound_ticket = str(card_data.get("ticket_issue") or card_data.get("epic_issue") or "").strip()
        inherited_l3_parent_ticket = _is_l3_inherited_parent_ticket(
            card_data,
            data,
            bound_ticket,
            done_path=path,
        )
    if kind == "handoff":
        req = REQUIRED_HANDOFF_KEYS
    else:
        req = STRICT_REQUIRED_DONE_KEYS if enforce_strict else REQUIRED_DONE_KEYS
    for k in req:
        if k not in data:
            if tolerate_sentinel and k == "completed_utc":
                continue
            if tolerate_sentinel and k == "deliverable_path" and has_sibling_deliv:
                continue
            if kind != "handoff" and k == "gh_issue_updated" and inherited_l3_parent_ticket:
                continue
            errs.append(f"missing_required_key:{k}")
    if kind == "handoff":
        for k in ("schema_version", "shift_id", "role_level", "conversation_id", "original_intent_verbatim"):
            if not _is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if not _is_valid_iso_utc(data.get("handoff_utc")):
            errs.append("invalid_handoff_utc")
        if str(data.get("trigger_level") or "") not in VALID_TRIGGER_LEVELS:
            errs.append(f"invalid_trigger_level:{data.get('trigger_level')!r}")
        if not isinstance(data.get("trigger_reasons"), list) or not all(_is_nonempty_str(x) for x in data.get("trigger_reasons", [])) or len(data.get("trigger_reasons", [])) < 1:
            errs.append("trigger_reasons must be a non-empty list of strings")
        if not isinstance(data.get("unresolved_tensions"), list):
            errs.append("unresolved_tensions must be a list")
        moves = data.get("first_three_moves")
        if not isinstance(moves, list) or len(moves) < 3 or not all(_is_nonempty_str(m) for m in moves):
            errs.append("first_three_moves must be a list of at least 3 non-empty moves")
    else:
        str_keys = (
            ("slot", "role", "level", "model", "conversation_id", "deliverable_path")
            if enforce_strict
            else ("slot", "conversation_id", "deliverable_path")
        )
        for k in str_keys:
            if k == "deliverable_path" and has_sibling_deliv and k not in data:
                continue
            if not _is_nonempty_str(data.get(k)):
                errs.append(f"invalid_or_empty_string:{k}")
        if enforce_strict:
            if inherited_l3_parent_ticket:
                if "gh_issue_updated" in data and not isinstance(data.get("gh_issue_updated"), bool):
                    errs.append("invalid_or_non_bool:gh_issue_updated")
            elif not isinstance(data.get("gh_issue_updated"), bool):
                errs.append("invalid_or_non_bool:gh_issue_updated")
        elif inherited_l3_parent_ticket and "gh_issue_updated" in data and not isinstance(data.get("gh_issue_updated"), bool):
            errs.append("invalid_or_non_bool:gh_issue_updated")
        if str(data.get("status") or "").strip().lower() not in VALID_DONE_STATUSES:
            errs.append(f"invalid_done_status:{data.get('status')!r}")
        if not (tolerate_sentinel and "completed_utc" not in data):
            if not _is_valid_iso_utc(data.get("completed_utc")):
                errs.append("invalid_completed_utc")
        if expected_cid and str(data.get("conversation_id") or "") != expected_cid:
            errs.append(f"conversation_id_mismatch:got={data.get('conversation_id')!r},expected={expected_cid!r}")
        if expected_slot and str(data.get("slot") or "") != expected_slot:
            errs.append(f"slot_mismatch:got={data.get('slot')!r},expected={expected_slot!r}")
        deliv = data.get("deliverable_path")
        if _is_nonempty_str(deliv):
            dp = pathlib.Path(str(deliv))
            if not dp.is_file() or dp.stat().st_size == 0:
                errs.append(f"deliverable_missing_or_empty:{deliv}")
        errs.extend(_validate_honesty_fields(data))
        errs.extend(_validate_l3_telemetry_fields(data))
        # Mechanical GitHub Board closeout gate & card identity guard when sibling pcp_card.json exists
        if sibling_card.is_file():
            card_cid = str(card_data.get("conversation_id") or "").strip()
            if card_cid and not expected_cid and str(data.get("conversation_id") or "") != card_cid:
                errs.append(
                    f"conversation_id_mismatch:got={data.get('conversation_id')!r},expected={card_cid!r},source=pcp_card"
                )
            card_slot = str(card_data.get("slot") or "").strip()
            if card_slot and not expected_slot and str(data.get("slot") or "") != card_slot:
                errs.append(
                    f"slot_mismatch:got={data.get('slot')!r},expected={card_slot!r},source=pcp_card"
                )
            if bound_ticket and not inherited_l3_parent_ticket and data.get("gh_issue_updated") is not True:
                errs.append(
                    f"missing_gh_issue_sync:run `fractalpus board transition --issue {bound_ticket} ...` "
                    "and set `\"gh_issue_updated\": true` in DONE.json"
                )
            pr_opened = any(
                _is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("pr_url", "pr_number", "pr")
            )
            has_sha_citation = any(
                _is_nonempty_str(str(data.get(k) or "")) if data.get(k) is not None else False
                for k in ("commit_sha", "head_sha", "merge_sha", "sha", "pr_sha", "gh_comment_url")
            )
            if bound_ticket and pr_opened and not has_sha_citation:
                errs.append(
                    f"missing_pr_sha_citation:include `commit_sha`/`head_sha`/`merge_sha`/`sha` "
                    f"(or `gh_comment_url`) when a PR is opened for bound issue #{bound_ticket}"
                )
        # F-16: Deliverable-aware validation
        exp_delivs: list[str] = []
        raw_exp_done = data.get("expected_deliverables")
        if isinstance(raw_exp_done, list):
            exp_delivs.extend(str(x).strip() for x in raw_exp_done if str(x).strip())
        if sibling_card.is_file():
            try:
                _sc = json.loads(sibling_card.read_text(encoding="utf-8-sig"))
                if isinstance(_sc, dict) and isinstance(_sc.get("expected_deliverables"), list):
                    for x in _sc["expected_deliverables"]:
                        sx = str(x).strip()
                        if sx and sx not in exp_delivs:
                            exp_delivs.append(sx)
            except Exception:
                pass
        if exp_delivs:
            if data.get("no_change_justified") is True:
                if not _is_nonempty_str(data.get("no_change_rationale")):
                    errs.append("missing_no_change_rationale:no_change_justified=true requires non-empty no_change_rationale")
            else:
                for exp_p in exp_delivs:
                    p_obj = pathlib.Path(exp_p)
                    if not p_obj.exists() and not (path.parent / p_obj).exists():
                        errs.append(f"missing_expected_deliverable:{exp_p}")
    return errs


def _best_effort_gh_lifecycle_transition(
    ws_root: pathlib.Path | None,
    ticket_issue: str,
    target_label: str,
    *,
    no_gh_issue: bool = False,
    pr_url: str = "",
    commit_sha: str = "",
) -> str | None:
    """Best-effort idempotent GitHub issue label transition (fail-soft with warning)."""
    issue = str(ticket_issue or "").strip().lstrip("#")
    if no_gh_issue or not issue:
        return None
    try:
        import subprocess
        root = ws_root if ws_root is not None else pathlib.Path.cwd()
        cfg = config_loader.load_config(root)
        gh_repo = str((cfg.get("github") or {}).get("repo") or "").strip()
        if not gh_repo:
            return None
        cmd = [
            "gh", "issue", "edit", issue,
            "--repo", gh_repo,
            "--add-label", target_label,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            err_msg = (res.stderr or res.stdout or f"exit {res.returncode}").strip()
            return f"WARNING: gh lifecycle transition ({target_label}) failed for #{issue}: {err_msg}"
    except Exception as exc:
        return f"WARNING: gh lifecycle transition ({target_label}) failed for #{issue}: {exc}"
    return None


def cmd_done(args: argparse.Namespace) -> int:
    """Atomically write, validate, and close out DONE.json + sibling shift card."""
    import hashlib
    slot = str(getattr(args, "slot", "") or "").strip()
    cid = str(getattr(args, "cid", "") or "").strip()
    raw_out = str(getattr(args, "out", "") or getattr(args, "file", "") or "").strip()
    if raw_out:
        out_path = pathlib.Path(raw_out)
    elif slot:
        out_path = pathlib.Path(".ops") / "shifts" / slot / "DONE.json"
    else:
        out_path = pathlib.Path("DONE.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)

    card_data: dict[str, Any] = {}
    sibling_card = out_path.parent / "pcp_card.json"
    if sibling_card.is_file():
        card_data = _read_json_dict_quiet(sibling_card) or {}
    if not cid:
        cid = str(card_data.get("conversation_id") or "").strip()
    if not slot:
        slot = str(card_data.get("slot") or "").strip()

    shifts_dir = _resolve_shifts_dir_for_manifest({}, repo_root=str(getattr(args, "repo_root", "") or ""))
    shift_card_path = (shifts_dir / f"{cid}.json") if cid else None
    if shift_card_path is not None and shift_card_path.is_file() and not card_data:
        card_data = _read_json_dict_quiet(shift_card_path) or {}

    deliv_raw = str(getattr(args, "deliverable", "") or "").strip()
    if not deliv_raw:
        sib_deliv = out_path.parent / "deliverable.md"
        if sib_deliv.is_file():
            deliv_raw = str(sib_deliv)
        else:
            deliv_raw = str(card_data.get("deliverable_path") or "")
    deliv_sha = ""
    if deliv_raw:
        dp = pathlib.Path(deliv_raw)
        if dp.is_file():
            deliv_sha = hashlib.sha256(dp.read_bytes()).hexdigest()

    raw_status = str(getattr(args, "status", "") or "completed").strip().lower()
    normalized_from: str | None = None
    if raw_status == "done":
        canonical_status = "completed"
        normalized_from = "done"
    else:
        canonical_status = raw_status

    completed_utc = datetime.now(timezone.utc).isoformat()
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": cid,
        "parent_conversation_id": str(card_data.get("parent_conversation_id") or ""),
        "slot": slot,
        "level": str(card_data.get("level") or "L3"),
        "role": str(card_data.get("role") or "builder"),
        "model": str(card_data.get("model") or card_data.get("dispatched_model") or "unknown"),
        "status": canonical_status,
        "deliverable_path": deliv_raw,
        "deliverable_sha256": deliv_sha,
        "completed_utc": completed_utc,
        "verification": {
            "command": str(getattr(args, "verify_cmd", "") or ""),
            "exit_code": int(getattr(args, "verify_exit_code", 0) or 0),
            "tests_passed": int(getattr(args, "tests_passed", 0) or 0),
            "tests_failed": int(getattr(args, "tests_failed", 0) or 0),
        },
    }
    if normalized_from is not None:
        payload["status_normalized_from"] = normalized_from
    exp_delivs = [str(x).strip() for x in (getattr(args, "expected_deliverable", None) or []) if str(x).strip()]
    if exp_delivs:
        payload["expected_deliverables"] = exp_delivs
    if getattr(args, "no_change_justified", False):
        payload["no_change_justified"] = True
        payload["no_change_rationale"] = str(getattr(args, "no_change_rationale", "") or "")
    payload["gh_issue_updated"] = bool(getattr(args, "gh_issue_updated", False))
    pr_url = str(getattr(args, "pr_url", "") or "").strip()
    if pr_url:
        payload["pr_url"] = pr_url
    commit_sha = str(getattr(args, "commit_sha", "") or "").strip()
    if commit_sha:
        payload["commit_sha"] = commit_sha

    with _manifest_file_lock(out_path.with_suffix(".lock")):
        _atomic_write_json(out_path, payload)
        if shift_card_path is not None and shift_card_path.is_file():
            sc = _read_json_dict_quiet(shift_card_path) or {}
            sc["status"] = canonical_status
            if normalized_from is not None:
                sc["status_normalized_from"] = normalized_from
            sc["done_sentinel"] = str(out_path)
            sc["completed_utc"] = completed_utc
            _atomic_write_json(shift_card_path, sc)

    report = validate_done_sentinel(out_path, expected_cid=cid, expected_slot=slot, strict=True)
    if normalized_from is not None:
        report.setdefault("warnings", []).append(
            f"status {normalized_from!r} normalized to {canonical_status!r}"
        )
    ticket_issue = str(card_data.get("ticket_issue") or card_data.get("epic_issue") or "").strip()
    gh_warn = _best_effort_gh_lifecycle_transition(
        pathlib.Path.cwd(),
        ticket_issue,
        "status:in-review",
        no_gh_issue=bool(card_data.get("no_gh_issue")),
        pr_url=pr_url,
        commit_sha=commit_sha,
    )
    if gh_warn:
        report.setdefault("warnings", []).append(gh_warn)
    _done_ops_dir = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops"
    _ver = _safe_dict(payload.get("verification"))
    _ver_ok = int(_ver.get("exit_code", 0) or 0) == 0 and int(_ver.get("tests_failed", 0) or 0) == 0
    _record_role_outcome_event(
        ops_dir=_done_ops_dir,
        conversation_id=cid,
        role_id=str(card_data.get("composable_role") or payload.get("role") or "builder"),
        task_family=str(card_data.get("task_family") or card_data.get("epic_issue") or "general"),
        outcome_link_id=str(card_data.get("outcome_link_id") or ""),
        receipt_id=str(card_data.get("selection_receipt_id") or ""),
        prompt_sha256=str(card_data.get("prompt_sha256") or ""),
        verified_pass=bool(report.get("valid")) and _ver_ok,
        first_pass_merge=bool(report.get("valid")) and _ver_ok,
        ci_passed=_ver_ok,
    )
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report.get("valid") else 1


def cmd_validate(args: argparse.Namespace) -> int:
    path = pathlib.Path(args.file)
    if args.kind == "done":
        report = validate_done_sentinel(path, strict=bool(getattr(args, "strict", False)))
        if not report["valid"]:
            print(json.dumps(report, indent=2), flush=True)
            return 1
        out: dict[str, Any] = {
            "valid": True,
            "file": args.file,
            "kind": args.kind,
        }
        data = _read_json_dict_quiet(path)
        if data is not None:
            has_honesty_fields = any(
                k in data and data[k] is not None
                for k in ("verification_tier", "activated_live", "capability_accounting")
            )
            honesty_score = report.get("honesty_score") or {}
            has_theater = bool(honesty_score.get("theater_phrase_hits"))
            if has_honesty_fields or report["signal_first"] is True or has_theater:
                out["warnings"] = report["warnings"]
                out["signal_first"] = report["signal_first"]
                out["honesty_score"] = report["honesty_score"]
            astra_info = report.get("astra_pass1") or {}
            if astra_info.get("status") != "not_required":
                out["astra_pass1"] = astra_info
                if astra_info.get("warning") and "warnings" not in out:
                    out["warnings"] = list(report.get("warnings") or [])
            cid = str(data.get("conversation_id") or "").strip()
            artifact_dir = str(getattr(args, "artifact_dir", "") or "").strip()
            pcp_tel = load_pcp_telemetry(cid, search_dirs=[path.parent], artifact_dir=artifact_dir)
            overrides = _extract_telemetry_overrides(args)
            changed = _merge_telemetry(data, pcp_tel, overrides)
            if changed:
                _atomic_write_json(path, data)
                out["telemetry_recorded"] = changed
        _jev_audit = _maybe_run_jev_done_audit(path, data)
        if _jev_audit is not None:
            out["jev_done_audit"] = _jev_audit
        if data is not None:
            _val_ops_dir = pathlib.Path.cwd() / ".ops"
            _ver_d = _safe_dict(data.get("verification"))
            _ver_pass = int(_ver_d.get("exit_code", 0) or 0) == 0 and int(_ver_d.get("tests_failed", 0) or 0) == 0
            _record_role_outcome_event(
                ops_dir=_val_ops_dir,
                conversation_id=str(data.get("conversation_id") or ""),
                role_id=str(data.get("composable_role") or data.get("role") or "builder"),
                task_family=str(data.get("task_family") or data.get("epic_issue") or "general"),
                outcome_link_id=str(data.get("outcome_link_id") or ""),
                receipt_id=str(data.get("selection_receipt_id") or ""),
                prompt_sha256=str(data.get("prompt_sha256") or ""),
                verified_pass=_ver_pass,
                ci_passed=_ver_pass,
                independent_verifier_passed=bool(report.get("valid")) and _ver_pass,
            )
        print(json.dumps(out), flush=True)
        return 0
    errs = validate_json_packet(path, args.kind)
    if errs:
        print(json.dumps({"valid": False, "errors": errs}, indent=2), flush=True)
        return 1
    print(json.dumps({"valid": True, "file": args.file, "kind": args.kind}), flush=True)
    return 0


def parse_git_worktree_porcelain(text: str) -> list[dict[str, Any]]:
    """Parse `git worktree list --porcelain` output into structured dicts."""
    worktrees: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None

    def _flush() -> None:
        nonlocal cur
        if cur is not None and cur.get("path"):
            worktrees.append(cur)
        cur = None

    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur = {
                "path": line[len("worktree "):].strip(),
                "head": "",
                "branch": "",
                "detached": False,
                "bare": False,
                "prunable": False,
            }
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[len("HEAD "):].strip()
        elif line.startswith("branch "):
            b = line[len("branch "):].strip()
            if b.startswith("refs/heads/"):
                b = b[len("refs/heads/"):]
            cur["branch"] = b
        elif line == "detached":
            cur["detached"] = True
        elif line == "bare":
            cur["bare"] = True
        elif line == "prunable" or line.startswith("prunable "):
            cur["prunable"] = True
    _flush()
    return worktrees


def _norm_resolved_path(path: str | pathlib.Path) -> str:
    return os.path.normcase(str(_canonical_path(path)))


def classify_worktrees(
    worktrees: list[dict[str, Any]],
    *,
    main_repo_root: pathlib.Path,
    active_branches: set[str] | None = None,
    active_paths: set[str] | None = None,
    has_manifest: bool | None = None,
) -> dict[str, Any]:
    """Classify worktrees into `protected`, `active`, `stale`, and `untracked` using Path.resolve() normalization."""
    main_norm = _norm_resolved_path(main_repo_root)
    eff_has_manifest = (
        bool(has_manifest)
        if has_manifest is not None
        else (active_branches is not None or active_paths is not None)
    )
    branches_set = {_norm_branch_ref(b) for b in (active_branches or set()) if _norm_branch_ref(b)}
    paths_norm = {_norm_resolved_path(p) for p in (active_paths or set()) if str(p).strip()}
    protected: list[dict[str, Any]] = []
    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    untracked: list[dict[str, Any]] = []

    for wt in worktrees:
        item = dict(wt)
        raw_path = str(wt.get("path") or "").strip()
        if not raw_path:
            continue
        wt_path = pathlib.Path(raw_path)
        wt_norm = _norm_resolved_path(wt_path)
        exists = wt_path.exists()
        item["resolved_path"] = str(wt_path.resolve())
        item["exists"] = exists
        branch = _norm_branch_ref(wt.get("branch"))

        if wt_norm == main_norm:
            item["reason"] = "main_repo_root"
            protected.append(item)
        elif wt.get("bare"):
            item["reason"] = "bare"
            protected.append(item)
        elif wt.get("prunable"):
            item["reason"] = "prunable"
            stale.append(item)
        elif not exists:
            item["reason"] = "missing_path"
            stale.append(item)
        elif branch and branch in branches_set:
            item["reason"] = "active_branch"
            active.append(item)
        elif wt_norm in paths_norm:
            item["reason"] = "active_path"
            active.append(item)
        elif not eff_has_manifest:
            item["reason"] = "no_manifest"
            untracked.append(item)
        else:
            item["reason"] = "untracked_branch_and_path"
            stale.append(item)

    return {
        "main_repo_root": str(pathlib.Path(main_repo_root).resolve()),
        "protected": protected,
        "active": active,
        "stale": stale,
        "untracked": untracked,
    }


def _run_cmd_capture(cmd: list[str], *, cwd: pathlib.Path | None = None) -> tuple[int, str, str]:
    import subprocess

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except OSError as exc:
        return 127, "", str(exc)


def _extract_active_from_manifest(
    manifest_path: str,
    *,
    strict: bool = False,
) -> tuple[set[str], set[str]]:
    active_branches: set[str] = set()
    active_paths: set[str] = set()
    raw = str(manifest_path or "").strip()
    if not raw:
        return active_branches, active_paths
    mp = pathlib.Path(raw)
    if not mp.is_file():
        raise ValueError(f"Explicit --manifest not found: {mp}")
    try:
        data = json.loads(mp.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        if strict:
            raise ValueError(f"Explicit --manifest contains invalid JSON ({mp}): {exc}") from exc
        raise ValueError(f"Manifest contains invalid JSON ({mp}): {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Manifest root must be a JSON object: {mp}")
    convs = data.get("conversations")
    if convs is not None and not isinstance(convs, list):
        raise ValueError(f"Manifest 'conversations' must be a list: {mp}")
    for entry in _safe_list(convs):
        if not isinstance(entry, dict):
            continue
        status = str(entry.get("status") or "").strip().lower()
        if status in TERMINAL_SHIFT_STATUSES:
            continue
        for bk in ("branch", "git_branch"):
            bv = _norm_branch_ref(entry.get(bk))
            if bv:
                active_branches.add(bv)
        for pk in ("worktree_path", "worktree"):
            pv = str(entry.get(pk) or "").strip()
            if pv:
                active_paths.add(pv)
    return active_branches, active_paths


def audit_worktrees(
    *,
    repo_root: pathlib.Path,
    apply: bool = False,
    prune: bool = False,
    manifest: str = "",
    run_cmd: Any = None,
) -> tuple[dict[str, Any], int]:
    runner = run_cmd or _run_cmd_capture
    resolved_root = pathlib.Path(repo_root).resolve()
    has_manifest = bool(str(manifest or "").strip())
    if has_manifest:
        try:
            active_branches, active_paths = _extract_active_from_manifest(manifest, strict=bool(apply))
        except ValueError as exc:
            return {"error": str(exc), "manifest": str(manifest), "mode": "apply" if apply else ("prune" if prune else "audit")}, 2
    else:
        active_branches, active_paths = set(), set()
    rc, out, err = runner(["git", "-C", str(resolved_root), "worktree", "list", "--porcelain"])
    if rc != 0:
        return {"error": f"git worktree list failed (rc={rc}): {err.strip()}"}, 1
    worktrees = parse_git_worktree_porcelain(out)
    report = classify_worktrees(
        worktrees,
        main_repo_root=resolved_root,
        active_branches=active_branches,
        active_paths=active_paths,
        has_manifest=has_manifest,
    )
    report["mode"] = "apply" if apply else ("prune" if prune else "audit")
    report["removed"] = []
    report["errors"] = []
    report["pruned"] = False
    exit_code = 0

    if apply:
        main_norm = _norm_resolved_path(resolved_root)
        for wt in report["stale"]:
            if not wt.get("exists") or wt.get("prunable"):
                continue
            wt_path = pathlib.Path(str(wt["path"]))
            if _norm_resolved_path(wt_path) == main_norm:
                continue
            # Strictly `git worktree remove` without `--force` (never rm -rf / shutil.rmtree).
            if run_cmd is None and worktree_ops is not None:
                wt_res = worktree_ops.remove_worktree_safe(
                    wt_path,
                    repo_root=resolved_root,
                    dry_run=not apply,
                    prune=prune,
                )
                if wt_res.get("ok") and wt_res.get("removed"):
                    report["removed"].append(str(wt.get("resolved_path") or wt_path))
                elif not wt_res.get("ok"):
                    report["errors"].append({
                        "path": str(wt.get("resolved_path") or wt_path),
                        "returncode": 1,
                        "stderr": str(wt_res.get("error") or wt_res.get("reason_code") or "remove_worktree_safe failed"),
                    })
                    exit_code = 1
            else:
                r_rc, r_out, r_err = runner(["git", "-C", str(resolved_root), "worktree", "remove", str(wt_path)])
                if r_rc == 0:
                    report["removed"].append(str(wt.get("resolved_path") or wt_path))
                else:
                    report["errors"].append({
                        "path": str(wt.get("resolved_path") or wt_path),
                        "returncode": r_rc,
                        "stderr": (r_err or r_out).strip(),
                    })
                    exit_code = 1

    if prune:
        p_rc, p_out, p_err = runner(["git", "-C", str(resolved_root), "worktree", "prune"])
        report["pruned"] = p_rc == 0
        if p_rc != 0:
            report["errors"].append({
                "action": "prune",
                "returncode": p_rc,
                "stderr": (p_err or p_out).strip(),
            })
            exit_code = 1

    return report, exit_code


def cmd_audit_worktrees(args: argparse.Namespace) -> int:
    repo_root = pathlib.Path(args.repo_root).resolve() if args.repo_root else pathlib.Path.cwd().resolve()
    report, rc = audit_worktrees(
        repo_root=repo_root,
        apply=bool(args.apply),
        prune=bool(args.prune),
        manifest=args.manifest,
    )
    print(json.dumps(report, indent=2), flush=True)
    return rc


def collect_live_shift_snapshot(
    *,
    repo_root: pathlib.Path,
    ops_dir: pathlib.Path | None = None,
    gh_repo: str = "",
    manifest_path: pathlib.Path | None = None,
    run_cmd: Any = None,
) -> dict[str, Any]:
    return org_bus_supervisor.collect_live_shift_snapshot(
        repo_root=repo_root,
        ops_dir=ops_dir,
        gh_repo=gh_repo,
        manifest_path=manifest_path,
        run_cmd=run_cmd or _run_cmd_capture,
        check_done_fn=_check_matching_done_sentinel,
        parse_worktree_fn=parse_git_worktree_porcelain,
    )


def _retire_conversation_quiet(cid: str, *, archive: bool = True, prefix: str = "[SHIFT-ENDED]") -> dict[str, Any]:
    return org_bus_supervisor._retire_conversation_quiet(
        cid,
        archive=archive,
        prefix=prefix,
        call_cs_fn=call_cs,
    )


def _run_lifecycle_action(**kwargs: Any) -> int:
    return org_bus_supervisor._run_lifecycle_action(
        snapshot_fn=collect_live_shift_snapshot,
        validate_packet_fn=validate_json_packet,
        call_cs_fn=call_cs,
        load_config_fn=config_loader.load_config,
        resolve_paths_fn=config_loader.resolve_paths,
        resolve_shift_budgets_fn=config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
        **kwargs,
    )


def cmd_close_wave(args: argparse.Namespace) -> int:
    return org_bus_supervisor.cmd_close_wave(
        args,
        snapshot_fn=collect_live_shift_snapshot,
        validate_packet_fn=validate_json_packet,
        call_cs_fn=call_cs,
        load_config_fn=config_loader.load_config,
        resolve_paths_fn=config_loader.resolve_paths,
        resolve_shift_budgets_fn=config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
    )


def cmd_rotate_shift(args: argparse.Namespace) -> int:
    auto_archive = bool(getattr(args, "auto_archive", False))
    no_retire = bool(getattr(args, "no_retire", False))
    archive_arg = getattr(args, "archive", None)
    recursive_arg = getattr(args, "recursive", None)
    if auto_archive and (no_retire or archive_arg is False):
        conflicts = ["--auto-archive"]
        if no_retire:
            conflicts.append("--no-retire")
        if archive_arg is False:
            conflicts.append("--no-archive")
        print(
            json.dumps({
                "error": f"Conflicting flags: {', '.join(conflicts)} cannot be combined.",
                "conflicting_flags": conflicts,
            }),
            file=sys.stderr,
            flush=True,
        )
        return 2
    if archive_arg is None:
        args.archive = True
    if recursive_arg is None:
        args.recursive = False if auto_archive else True
    rc = org_bus_supervisor.cmd_rotate_shift(
        args,
        normalize_bus_level_fn=normalize_bus_level,
        format_level_display_fn=_format_level_display,
        snapshot_fn=collect_live_shift_snapshot,
        validate_packet_fn=validate_json_packet,
        call_cs_fn=call_cs,
        load_config_fn=config_loader.load_config,
        resolve_paths_fn=config_loader.resolve_paths,
        resolve_shift_budgets_fn=config_loader.resolve_shift_budgets,
        resolve_shifts_dir_fn=_resolve_shifts_dir_for_manifest,
    )
    if rc == 0 and not bool(getattr(args, "dry_run", False)):
        ops_dir_raw = str(getattr(args, "ops_dir", "") or "").strip()
        rollup_dir_raw = str(getattr(args, "rollup_dir", "") or "").strip()
        rollup_base: pathlib.Path | str | None = (
            rollup_dir_raw
            if rollup_dir_raw
            else (pathlib.Path(ops_dir_raw) / "memory_rollups" if ops_dir_raw else None)
        )
        shift_id = str(getattr(args, "shift_id", "") or "shift").strip() or "shift"
        intent = str(getattr(args, "intent", "") or "").strip()
        reasons = [str(r) for r in _safe_list(getattr(args, "trigger_reason", [])) if str(r).strip()]
        next_moves = [str(m) for m in _safe_list(getattr(args, "next_move", [])) if str(m).strip()]
        summary_parts = [f"Rotated shift {shift_id}"]
        if intent:
            summary_parts.append(f"intent={intent}")
        if reasons:
            summary_parts.append(f"reasons={', '.join(reasons)}")
        if next_moves:
            summary_parts.append(f"next={'; '.join(next_moves[:3])}")
        episode_summary = " | ".join(summary_parts)
        try:
            emit_shift_memory_rollup(
                shift_id,
                {
                    "summary": episode_summary,
                    "tags": [
                        "rotate_shift",
                        str(getattr(args, "role_level", "L0") or "L0"),
                        str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    ],
                },
                base_dir=rollup_base,
            )
        except Exception:
            pass
        _cap_ops_dir = (
            pathlib.Path(ops_dir_raw)
            if ops_dir_raw
            else (pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd())) / ".ops")
        )
        _cap_repo_root = pathlib.Path(str(getattr(args, "repo_root", "") or pathlib.Path.cwd()))
        _build_and_save_shift_capsule(
            ops_dir=_cap_ops_dir,
            repo_root=_cap_repo_root,
            scope_id=shift_id,
            wave_id=str(getattr(args, "wave_id", "") or shift_id),
            covered_files=[],
            invariants=[{"text": episode_summary[:240], "depends_on": []}],
            memory_query=intent or shift_id,
        )
        blind_queue = str(getattr(args, "blind_excerpt_queue", "") or "").strip()
        if blind_queue:
            try:
                export_blind_excerpt_packet(
                    episode_summary,
                    queue_path=blind_queue,
                    metadata={
                        "shift_id": shift_id,
                        "role_level": str(getattr(args, "role_level", "L0") or "L0"),
                        "trigger_level": str(getattr(args, "trigger_level", "yellow") or "yellow"),
                    },
                )
            except Exception:
                pass
    return rc


def _maybe_run_jev_done_audit(
    path: pathlib.Path,
    data: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Fail-open advisory Jev done-audit hook (Contract E.3).

    Returns None when disabled or unavailable in default config so clean repos
    perform zero network calls and preserve 100% existing output shape.
    """
    resolve_fn = getattr(config_loader, "resolve_jev_config", None)
    if not callable(resolve_fn):
        return None
    try:
        jev_cfg = resolve_fn(cwd=path.parent)
    except Exception:
        try:
            jev_cfg = resolve_fn()
        except Exception:
            return None
    if not isinstance(jev_cfg, dict):
        return None
    live_hooks = jev_cfg.get("live_hooks") or {}
    if not isinstance(live_hooks, dict) or not bool(live_hooks.get("done_audit")):
        return None
    budget = jev_cfg.get("budget") if isinstance(jev_cfg.get("budget"), dict) else {}
    timeout_s = budget.get("timeout_s") or budget.get("request_timeout_s")
    try:
        import jev_adapter  # type: ignore[import-not-found]
    except Exception as exc:
        return {"status": "degraded", "unavailable_reason": f"jev_adapter_import:{exc}"}
    if not callable(getattr(jev_adapter, "compute_judgment_cache_key", None)):
        return None
    try:
        import jev_gates  # type: ignore[import-not-found]
    except Exception as exc:
        return {"status": "degraded", "unavailable_reason": f"jev_gates_import:{exc}"}
    audit_fn = getattr(jev_gates, "audit_done_receipt", None)
    if not callable(audit_fn):
        return {"status": "degraded", "unavailable_reason": "audit_done_receipt_missing"}
    kwargs: dict[str, Any] = {"live": True}
    if timeout_s is not None:
        try:
            kwargs["timeout_s"] = float(timeout_s)
        except (TypeError, ValueError):
            pass
    try:
        result = audit_fn(data if isinstance(data, dict) else {"file": str(path)}, **kwargs)
    except TypeError:
        try:
            result = audit_fn(data if isinstance(data, dict) else {"file": str(path)}, live=True)
        except Exception as exc:
            return {"status": "degraded", "on_error": str(exc)}
    except Exception as exc:
        return {"status": "degraded", "on_error": str(exc)}
    try:
        ledger_path = pathlib.Path(".ops") / "routing_ledger.jsonl"
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "event": "jev_done_audit",
            "file": str(path),
            "result": result,
            "ts_utc": datetime.now(timezone.utc).isoformat(),
        }
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass
    return result if isinstance(result, dict) else {"status": "ok", "result": result}


def _run_self_test() -> int:
    _iso_keys = (
        "FRACTALPUS_USER_CONFIG",
        "HOME",
        "USERPROFILE",
        "FRACTALPUS_CONFIG",
        "FRACTALPUS_BANNED_MODELS",
        "FRACTALPUS_BANNED_MODELS_MODE",
        "FRACTALPUS_UNBAN_MODELS",
    )
    _saved_env = {k: os.environ.get(k) for k in _iso_keys}
    _iso_td = tempfile.TemporaryDirectory()
    try:
        _iso_root = pathlib.Path(_iso_td.name)
        _iso_user_cfg = _iso_root / "user_config.json"
        _iso_user_cfg.write_text("{}", encoding="utf-8")
        os.environ["FRACTALPUS_USER_CONFIG"] = str(_iso_user_cfg)
        os.environ["HOME"] = str(_iso_root)
        os.environ["USERPROFILE"] = str(_iso_root)
        for _k in (
            "FRACTALPUS_CONFIG",
            "FRACTALPUS_BANNED_MODELS",
            "FRACTALPUS_BANNED_MODELS_MODE",
            "FRACTALPUS_UNBAN_MODELS",
        ):
            os.environ.pop(_k, None)
        return _run_self_test_body()
    finally:
        for _k, _v in _saved_env.items():
            if _v is None:
                os.environ.pop(_k, None)
            else:
                os.environ[_k] = _v
        _iso_td.cleanup()


def _run_self_test_body() -> int:
    # 1. Model policy enforcement & level defaults (isolated from ambient .ops/fractalpus.json)
    with tempfile.TemporaryDirectory() as _model_td:
        _canonical_cwd = pathlib.Path(_model_td) / "canonical"
        _canonical_cwd.mkdir(parents=True)
        validate_child_model("gemini-4-carbon-high", allow_l0=True, cwd=_canonical_cwd)
        validate_child_model("gemini-4-neon-xhigh", allow_l0=True, cwd=_canonical_cwd)
        validate_child_model("gemini-4-neon-high", allow_l0=True, cwd=_canonical_cwd)
        validate_child_model("gemini-4-neon-high", cwd=_canonical_cwd)
        validate_child_model("gemini-4-neon-medium", cwd=_canonical_cwd)
        validate_child_model("gemini-helium-high", cwd=_canonical_cwd)
        validate_child_model("gemini-helium-medium", cwd=_canonical_cwd)
        for bad in ("gemini-4-carbon-high", "gemini-4-neon-xhigh", "flash_lite", "claude-opus-4"):
            try:
                validate_child_model(bad, cwd=_canonical_cwd)
                raise AssertionError(f"Expected child rejection for {bad}")
            except ValueError:
                pass
        for bad_l0 in ("flash_lite", "claude-opus-4"):
            try:
                validate_child_model(bad_l0, allow_l0=True, cwd=_canonical_cwd)
                raise AssertionError(f"Expected L0 rejection for {bad_l0}")
            except ValueError:
                pass
    # 2. Project ID & default model resolution from legacy .ops/ORG_CONFIG.json + peer-swarm anti-hogging gate
    with tempfile.TemporaryDirectory() as td:
        empty_dir = pathlib.Path(td) / "empty"
        empty_dir.mkdir(parents=True)
        assert resolve_default_model("L0", cwd=empty_dir) == "gemini-4-neon-high"
        assert resolve_default_model("L1", cwd=empty_dir) == "gemini-helium-high"
        assert resolve_default_model("L2", cwd=empty_dir) == "gemini-helium-medium"
        assert resolve_default_model("L3", cwd=empty_dir) == "gemini-helium-medium"
        assert resolve_default_model("worker", cwd=empty_dir) == "gemini-helium-low"
        peers = [{"name": "Partner Swarm", "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2, "relay_issue": 1}]
        starved = [{"number": 11, "title": "API Pagination", "labels": [{"name": "owner:partner-swarm"}, {"name": "feature"}]}]
        try:
            check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=starved)
            raise AssertionError("Expected anti-hogging rejection when peer has <2 first-class feature tickets")
        except ValueError as exc:
            assert "Anti-hogging gate blocked" in str(exc)
        healthy = starved + [
            {"number": 42, "title": "Webhook Retries", "labels": [{"name": "owner:partner-swarm"}, {"name": "type:feature"}]},
            {"number": 40, "title": "Auth Refresh", "labels": [{"name": "owner:core-swarm"}, {"name": "feature"}]},
        ]
        check_peer_swarm_fairness_from_issues(slot="l2_our", level="L2", ticket_issue="40", peer_swarms=peers, open_issues=healthy)
        try:
            check_peer_swarm_fairness_from_issues(slot="l2_poach", level="L2", ticket_issue="11", peer_swarms=peers, open_issues=healthy)
            raise AssertionError("Expected anti-poaching rejection on owner:partner-swarm ticket")
        except ValueError as exc:
            assert "Refusing to poach peer-swarm ticket #11" in str(exc)
        root = pathlib.Path(td) / "proj"
        (root / ".ops").mkdir(parents=True)
        (root / ".ops" / "ORG_CONFIG.json").write_text(
            json.dumps({"antigravity_project_id": "proj-uuid-test-123"}), encoding="utf-8"
        )
        old_env = os.environ.pop("ANTIGRAVITY_PROJECT_ID", None)
        try:
            assert resolve_project_id("", cwd=root) == "proj-uuid-test-123"
            # 3. Handoff validator: accepts 3-move handoff, rejects 1-move handoff (Astra P2 #19!)
            hf = root / "SHIFT_HANDOFF.json"
            good_hf = {
                "schema_version": "1.0", "shift_id": "l1-core-shift-1", "role_level": "L1",
                "conversation_id": "cid-1", "parent_conversation_id": "cid-0",
                "handoff_utc": "2026-12-17T22:00:00Z", "trigger_level": "yellow",
                "trigger_reasons": ["phase_boundary"], "original_intent_verbatim": "Ship v1",
                "verified_receipts": [], "active_state": {}, "rejected_paths": [],
                "unresolved_tensions": ["Verify cache TTL"],
                "first_three_moves": ["Verify git status", "Run checkride", "Run Astra red-team"],
            }
            hf.write_text(json.dumps(good_hf), encoding="utf-8")
            assert validate_json_packet(hf, "handoff") == [], validate_json_packet(hf, "handoff")
            hf.write_text(json.dumps(dict(good_hf, first_three_moves=["Only one move"])), encoding="utf-8")
            assert len(validate_json_packet(hf, "handoff")) >= 1

            # 4. DONE validator & stale-DONE guard (Astra P0 #2!)
            deliv = root / "out" / "deliverable.md"
            deliv.parent.mkdir(parents=True, exist_ok=True)
            deliv.write_text("# Deliverable\nVerified.\n", encoding="utf-8")
            dn = root / "out" / "DONE.json"
            # All-null DONE MUST fail!
            dn.write_text(json.dumps({"slot": None, "status": None, "conversation_id": None, "deliverable_path": None, "completed_utc": None}), encoding="utf-8")
            assert len(validate_json_packet(dn, "done")) >= 4
            # Valid DONE for old cid-old MUST report STALE_DONE for replacement cid-new!
            dn.write_text(json.dumps({
                "slot": "l2_a", "status": "completed", "conversation_id": "cid-old",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            ok_old, st_old = _check_matching_done_sentinel(dn, expected_cid="cid-old", expected_slot="l2_a")
            ok_new, st_new = _check_matching_done_sentinel(dn, expected_cid="cid-new", expected_slot="l2_a")
            assert ok_old is True and st_old == "DONE"
            assert ok_new is False and st_new == "STALE_DONE"

            # 5. Auto-PCP shift card mint + lookup by conversation_id
            card, written = pcp_engine.mint_shift_card(
                conversation_id="cid-auto-pcp",
                level="L1",
                role="coordinator",
                slot="l1_demo",
                parent_conversation_id="cid-l0",
                workspace_root=root,
                brief_file=str(root / "brief.md"),
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                custom_pins=["Verify auto-minted shift card"],
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            assert len(written) == 2 and (root / ".ops" / "shifts" / "cid-auto-pcp.json").is_file(), written
            resolved, src, _ = pcp_engine.resolve_shift_card(conversation_id="cid-auto-pcp", cwd=root)
            assert src == "repo_ops_shift_index" and resolved["level"] == "L1" and resolved["custom_pins"] == ["Verify auto-minted shift card"]

            # 6. Mechanical GitHub Issue binding & DONE.json gh_issue_updated + PR/SHA gate
            (root / ".ops" / "ORG_CONFIG.json").write_text(
                json.dumps({"antigravity_project_id": "proj-uuid-test-123", "github_repo": "owner/repo"}),
                encoding="utf-8",
            )
            try:
                _enforce_gh_issue_binding(slot="l1_untracked", level="L1", epic_issue="", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L1 without GitHub issue on github.repo project")
            except ValueError:
                pass
            try:
                _enforce_gh_issue_binding(slot="l2_no_sub", level="L2", epic_issue="17", ticket_issue="", cwd=root)
                raise AssertionError("Expected rejection when launching L2 with --epic only and missing --issue")
            except ValueError:
                pass
            _enforce_gh_issue_binding(slot="l1_tracked", level="L1", epic_issue="17", ticket_issue="40", cwd=root)
            _enforce_gh_issue_binding(slot="l0_shift4", level="L0", epic_issue="", ticket_issue="", cwd=root)

            pcp_engine.mint_shift_card(
                conversation_id="cid-gh-bound",
                level="L2",
                role="builder",
                slot="l2_gh",
                workspace_root=root,
                epic_issue="17",
                ticket_issue="40",
                deliverable_path=str(deliv),
                done_sentinel=str(dn),
                output_card=root / "out" / "pcp_card.json",
                strict_index=True,
            )
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
            }), encoding="utf-8")
            gh_errs = validate_json_packet(dn, "done")
            assert any(e.startswith("missing_gh_issue_sync:") for e in gh_errs), gh_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
            }), encoding="utf-8")
            sha_errs = validate_json_packet(dn, "done")
            assert any(e.startswith("missing_pr_sha_citation:") for e in sha_errs), sha_errs
            dn.write_text(json.dumps({
                "slot": "l2_gh", "status": "completed", "conversation_id": "cid-gh-bound",
                "deliverable_path": str(deliv), "completed_utc": "2026-12-17T22:00:00Z",
                "gh_issue_updated": True,
                "pr_url": "https://github.com/owner/repo/pull/55",
                "head_sha": "abc1234",
            }), encoding="utf-8")
            assert validate_json_packet(dn, "done") == [], validate_json_packet(dn, "done")
        finally:
            if old_env is not None:
                os.environ["ANTIGRAVITY_PROJECT_ID"] = old_env
    # 7. Disk-guard wiring & synthetic warn/block threshold assertions
    assert _disk_guard is not None, "fractalpus.disk_guard must be importable"
    _rec_target = _disk_guard.resolve_shared_cargo_target_dir()
    assert isinstance(_rec_target, dict) and _rec_target.get("path"), _rec_target
    assert _rec_target.get("env_var") == "CARGO_TARGET_DIR", _rec_target
    _dg_tmp = tempfile.gettempdir()
    _dg_ok = _disk_guard.check_disk_space(_dg_tmp, warn_gb=0.0, block_gb=0.0, env={})
    assert _dg_ok["status"] == "ok", _dg_ok
    _dg_warn = _disk_guard.check_disk_space(_dg_tmp, warn_gb=1e9, block_gb=0.0, env={})
    assert _dg_warn["status"] == "warn", _dg_warn
    _dg_block = _disk_guard.check_disk_space(_dg_tmp, warn_gb=1e9, block_gb=1e9, env={})
    assert _dg_block["status"] == "block", _dg_block
    _dg_bypass = _disk_guard.check_disk_space(
        _dg_tmp,
        warn_gb=1e9,
        block_gb=1e9,
        env={"FRACTALPUS_DISABLE_DISK_GUARD": "1"},
    )
    assert _dg_bypass["status"] == "warn" and _dg_bypass.get("bypassed") is True, _dg_bypass
    print("PASS: portable org_bus self-test verified (model policy, project_id lookup, strict handoff/DONE & stale-DONE guard, auto-PCP shift card).")
    return 0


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


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Portable Fractalpus Multi-Level Full-Conversation Bus",
        allow_abbrev=False,
    )
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_launch = sub.add_parser(
        "launch",
        allow_abbrev=False,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Minimal manifest JSON schema:\n"
            "  {\n"
            "    \"conversations\": [\n"
            "      {\n"
            "        \"slot\": \"lane_1\",\n"
            "        \"title\": \"My Task\",\n"
            "        \"brief_file\": \".ops/briefs/lane_1.md\",\n"
            "        \"owned_globs\": [\"src/module.py\"]\n"
            "      }\n"
            "    ]\n"
            "  }"
        ),
    )
    p_launch.add_argument("--manifest", "--registry-json", dest="manifest", required=True)
    p_launch.add_argument("--registry-out", default="", help="Optional path to write/update a clean registry JSON of launched conversations")
    p_launch.add_argument("--slot", default="")
    p_launch.add_argument("--project-id", default="")
    p_launch.add_argument("--repo-root", default="")
    p_launch.add_argument("--shifts-dir", default="")
    p_launch.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_launch.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Default parent conversation ID for manifest entries omitting parent_conversation_id")
    p_launch.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_launch.add_argument("--force-relaunch", action="store_true")
    p_launch.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_launch.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_launch.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_launch.add_argument("--strict-topology", action="store_true", help="Fail closed (exit 2) when Brooks's Law topology warnings are detected")
    p_launch.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_launch.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_launch.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_launch.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_launch.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_launch.set_defaults(func=cmd_launch)

    p_one = sub.add_parser("launch-one", allow_abbrev=False)
    p_one.add_argument("--slot", required=True)
    p_one.add_argument("--title", required=True)
    p_one.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_one.add_argument("--tags", default="")
    p_one.add_argument("--brief-file", required=True)
    p_one.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_one.add_argument("--registry-json", default="")
    p_one.add_argument("--project-id", default="")
    p_one.add_argument("--level", default="", help="PCP level (L0|L1|L2|L3|worker); inferred from slot/tags if omitted")
    p_one.add_argument("--role", default="", help=f"PCP role ({'|'.join(COMPOSABLE_ROLES)}); inferred if omitted")
    p_one.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Parent conversation ID for shift card")
    p_one.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid (for unit tests/offline bootstrapping)")
    p_one.add_argument("--child-manifest", default="", help="Child manifest path recorded in PCP shift card")
    p_one.add_argument("--handoff-file", default="", help="Incoming shift handoff path recorded in PCP shift card")
    p_one.add_argument("--epic", "--epic-issue", dest="epic", default="", help="GitHub Epic number recorded in PCP shift card")
    p_one.add_argument("--issue", "--ticket-issue", dest="issue", default="", help="GitHub Ticket number recorded in PCP shift card")
    p_one.add_argument("--standalone-issue", default="", help="Single GitHub issue number for standalone org/meta tasks without a parent Epic")
    p_one.add_argument("--parent-issue", default="", help="Parent GitHub Epic number for read-only recon / chief_of_staff fast-path launches without a dedicated --issue")
    p_one.add_argument("--pcp-pin", action="append", default=[], help="Initial PCP pin breadcrumb (repeatable)")
    p_one.add_argument("--custom-layer", action="append", default=[], help="Extra PCP layer path or inline note (repeatable)")
    p_one.add_argument("--repo-root", default="", help="Workspace root for shift card index lookup")
    p_one.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_one.add_argument("--no-central-index", action="store_true", help="Skip mirroring shift card to primary repo central .ops/shifts/ index")
    p_one.add_argument("--owned-glob", action="append", default=[], help="Repo-relative glob owned by this slot (repeatable; checked against registry for overlaps)")
    p_one.add_argument("--allow-glob-overlap", action="store_true", help="Bypass pre-flight owned_globs overlap rejection")
    p_one.add_argument("--auto-role-layer", action="store_true", help="Auto-prepend DRY pcp/levels/<level>.md + pcp/roles/<role>.md layers ahead of brief")
    p_one.add_argument("--sniper", action="store_true", help=f"Direct sniper mode for <={DEFAULT_SNIPER_MAX_FILES}-file hotfixes (configurable via topology.sniper_max_files; defaults to L2/builder)")
    p_one.add_argument("--sniper-file", action="append", default=[], help=f"Target file for sniper mode (1..{DEFAULT_SNIPER_MAX_FILES} files by default, configurable via topology.sniper_max_files; repeatable)")
    p_one.add_argument("--allow-l0-model", action="store_true", help="Allow L0 model (gemini-4-neon-xhigh) strictly for L0 shift rotation (--level L0 required)")
    p_one.add_argument("--retire-old-cid", default="", help="For L0 shift rotation (--level L0): non-recursively retire & archive the previous L0 CID after launch succeeds")
    p_one.add_argument("--no-gh-issue", action="store_true", help="Bypass GitHub Epic/Issue binding requirement strictly for repo-meta chores")
    p_one.add_argument("--allow-peer-takeover", action="store_true", help="Explicitly allow binding a peer-swarm-labeled ticket ONLY after operator reassignment")
    p_one.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_one.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_one.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_one.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_one.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_one.set_defaults(func=cmd_launch_one)

    p_sniper = sub.add_parser("launch-sniper", allow_abbrev=False, help=f"Launch a direct <={DEFAULT_SNIPER_MAX_FILES}-file L2 sniper hotfix conversation (configurable via topology.sniper_max_files; delegates to launch-one)")
    p_sniper.add_argument("--slot", required=True)
    p_sniper.add_argument("--title", required=True)
    p_sniper.add_argument("--model", default="", help="Model slug; defaults from fractalpus.config.json / .ops/fractalpus.json tier routing")
    p_sniper.add_argument("--tags", default="l2,sniper")
    p_sniper.add_argument("--brief-file", required=True)
    p_sniper.add_argument("--output-dir", default="", help="Child-writable output directory (defaults to .ops/shifts/<slot>/ or ops_runtime_dir/runs/<slot>/)")
    p_sniper.add_argument("--registry-json", default="")
    p_sniper.add_argument("--project-id", default="")
    p_sniper.add_argument("--level", default="L2")
    p_sniper.add_argument("--role", default="builder")
    p_sniper.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="")
    p_sniper.add_argument("--allow-unverified-parent", action="store_true", help="Skip fail-closed validation of explicit --parent-cid")
    p_sniper.add_argument("--child-manifest", default="")
    p_sniper.add_argument("--handoff-file", default="")
    p_sniper.add_argument("--epic", "--epic-issue", dest="epic", default="")
    p_sniper.add_argument("--issue", "--ticket-issue", dest="issue", default="")
    p_sniper.add_argument("--standalone-issue", default="", help="Single GitHub issue number for standalone sniper tasks without a parent Epic")
    p_sniper.add_argument("--parent-issue", default="")
    p_sniper.add_argument("--pcp-pin", action="append", default=[])
    p_sniper.add_argument("--custom-layer", action="append", default=[])
    p_sniper.add_argument("--repo-root", default="")
    p_sniper.add_argument("--shifts-dir", default="")
    p_sniper.add_argument("--owned-glob", action="append", default=[])
    p_sniper.add_argument("--allow-glob-overlap", action="store_true")
    p_sniper.add_argument("--auto-role-layer", action="store_true")
    p_sniper.add_argument("--sniper-file", action="append", default=[], required=True, help=f"Target file for sniper hotfix (1..{DEFAULT_SNIPER_MAX_FILES} files by default, configurable via topology.sniper_max_files; repeatable)")
    p_sniper.add_argument("--no-gh-issue", action="store_true")
    p_sniper.add_argument("--allow-peer-takeover", action="store_true")
    p_sniper.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge and specialization selector")
    p_sniper.add_argument("--no-auto-overlay", action="store_true", help="Disable fail-open automatic specialist overlay injection")
    p_sniper.add_argument("--disk-warn-gb", type=float, default=None, help="Override disk guard warning threshold in GB")
    p_sniper.add_argument("--disk-block-gb", type=float, default=None, help="Override disk guard block threshold in GB")
    p_sniper.add_argument("--ignore-disk-guard", action="store_true", default=False, help="Downgrade disk guard block to a warning and proceed")
    p_sniper.set_defaults(func=cmd_launch_one, sniper=True, allow_l0_model=False)

    p_status = sub.add_parser("status", allow_abbrev=False)
    p_status.add_argument("--manifest", "--registry-json", dest="manifest", action=_ManifestCompatAction, default="", help="Optional manifest/registry JSON path (repeatable; omit to scan shifts_dir)")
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
    p_status.set_defaults(func=cmd_status)

    p_prune = sub.add_parser("prune-cards", allow_abbrev=False, help="Backfill retired=true and active=false on archived or [SHIFT-ENDED] shift cards")
    p_prune.add_argument("--shifts-dir", default="", help="Override shifts index directory")
    p_prune.add_argument("--repo-root", default="", help="Workspace root hint for shift card lookup")
    p_prune.add_argument("--dry-run", action="store_true", help="Report cards that would be updated without modifying them")
    p_prune.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_prune.set_defaults(func=cmd_prune_cards)

    p_watch = sub.add_parser("watch", allow_abbrev=False)
    org_bus_supervisor.add_watch_cli_args(p_watch)
    p_watch.add_argument("--parent-cid", "--parent-id", dest="parent_cid", default="", help="Watch all active children of a parent conversation ID without a manifest")
    p_watch.add_argument("--timeout", "--timeout-sec", "--timeout-s", dest="max_wait", type=float, default=argparse.SUPPRESS, help="Alias for --max-wait")
    p_watch.add_argument("--restore", action="store_true", help="Restore persisted watches from supervisor state")
    p_watch.add_argument("--no-jev", action="store_true", help="Disable Jev System-1 scoring in stigmergic bridge")
    p_watch.set_defaults(func=cmd_watch)

    p_retire = sub.add_parser("retire", allow_abbrev=False)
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
    p_retire.set_defaults(func=cmd_retire, archive=True, recursive=None)

    p_rotate = sub.add_parser(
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
    p_rotate.set_defaults(func=cmd_rotate, archive=True, recursive=True)

    p_rebind = sub.add_parser("rebind", allow_abbrev=False, help="Atomically rebind active child conversations and shift cards to a new parent CID")
    p_rebind.add_argument("--manifest", "--registry-json", dest="manifest", action=_ManifestCompatAction, default="")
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
    p_rebind.set_defaults(func=cmd_rebind)

    p_send = sub.add_parser("send", allow_abbrev=False, help="Send a direct message to an active conversation")
    p_send.add_argument("cid_pos", nargs="?", default="", help="Target conversation ID")
    p_send.add_argument("--conversation-id", "--cid", dest="conversation_id", default="", help="Target conversation ID")
    p_send.add_argument("--msg", default="", help="Message text to send")
    p_send.add_argument("--message", default="", help="Alias for --msg")
    p_send.add_argument("--dry-run", action="store_true", help="Validate arguments and print payload without sending")
    p_send.add_argument("--file-inbox", dest="file_inbox", action="store_true", default=None, help="Allow durable file-inbox fallback on HTTP 404 (exit 0 when queued)")
    p_send.add_argument("--no-file-inbox", dest="file_inbox", action="store_false", help="Disable durable file-inbox fallback on HTTP 404")
    p_send.set_defaults(func=cmd_send)

    p_inbox = sub.add_parser("inbox", allow_abbrev=False, help="Read or acknowledge queued durable inbox messages")
    p_inbox.add_argument("--cid", "--conversation-id", dest="conversation_id", required=True, help="Target conversation ID")
    p_inbox.add_argument("--full", action="store_true", help="Return full message bodies and mark as delivered")
    p_inbox.add_argument("--ack", action="store_true", help="Mark queued/delivered entries as acknowledged")
    p_inbox.add_argument("--json", action="store_true", help="Output JSON summary")
    p_inbox.add_argument("--inbox-dir", default="", help="Override durable inbox directory")
    p_inbox.set_defaults(func=cmd_inbox)

    p_val = sub.add_parser("validate", allow_abbrev=False)
    p_val.add_argument("--kind", choices=["done", "handoff"], required=True)
    p_val.add_argument("--file", required=True)
    p_val.add_argument("--strict", action="store_true", help="Enforce strict 9-key DONE.json schema (role, level, model, gh_issue_updated)")
    p_val.add_argument("--record-telemetry", action="store_true", help="Record observed PCP telemetry into valid DONE.json (auto-enabled when telemetry exists)")
    _add_telemetry_cli_args(p_val)
    p_val.set_defaults(func=cmd_validate)

    p_done = sub.add_parser("done", allow_abbrev=False, help="Atomically write, validate, and close out DONE.json")
    p_done.add_argument("--slot", default="")
    p_done.add_argument("--file", default="")
    p_done.add_argument("--cid", default="")
    p_done.add_argument("--deliverable", default="")
    p_done.add_argument("--status", default="done")
    p_done.add_argument("--verify-cmd", default="")
    p_done.add_argument("--verify-exit-code", type=int, default=0)
    p_done.add_argument("--tests-passed", type=int, default=0)
    p_done.add_argument("--tests-failed", type=int, default=0)
    p_done.add_argument("--expected-deliverable", action="append", default=[])
    p_done.add_argument("--no-change-justified", action="store_true")
    p_done.add_argument("--no-change-rationale", default="")
    p_done.add_argument("--gh-issue-updated", action="store_true")
    p_done.add_argument("--pr-url", default="")
    p_done.add_argument("--commit-sha", default="")
    p_done.add_argument("--out", default="")
    p_done.set_defaults(func=cmd_done)

    # Region B (Issue #25): Blackboard, Safe Worktree Audit & Lifecycle CLIs
    p_bpost = sub.add_parser("board-post", allow_abbrev=False)
    p_bpost.add_argument("--scope", required=True)
    p_bpost.add_argument("--kind", choices=sorted(VALID_BLACKBOARD_KINDS), required=True)
    p_bpost.add_argument("--message", required=True)
    p_bpost.add_argument("--author", default="")
    p_bpost.add_argument("--key", default="")
    p_bpost.add_argument("--tags", default="")
    p_bpost.add_argument("--status", default="", help=f"Optional entry status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bpost.add_argument("--payload-json", default="", help="Optional JSON object dict of typed schema payload fields")
    p_bpost.add_argument("--strict-schema", action="store_true", help="Require typed payload keys for typed blackboard kinds")
    p_bpost.add_argument("--trust-tier", choices=sorted(VALID_GRAVEYARD_TRUST_TIERS), default="", help="Graveyard trust tier (receipt_verified|unverified_note)")
    p_bpost.add_argument("--receipt-verified", type=_parse_optional_bool, default=None, metavar="{true,false}", help="Optional graveyard receipt_verified flag")
    p_bpost.add_argument("--valid-from", default="", help="Optional UTC ISO valid_from timestamp (auto-populated if omitted)")
    p_bpost.add_argument("--invalid-at", default="", help="Optional UTC ISO invalid_at timestamp")
    p_bpost.add_argument("--superseded-by", default="", help="Optional entry ID superseding this entry")
    p_bpost.add_argument("--supersedes", default="", help="Close an existing entry ID in-place (sets invalid_at, superseded_by, status=superseded)")
    p_bpost.add_argument("--ops-dir", default="")
    p_bpost.add_argument("--blackboard-dir", default="")
    p_bpost.set_defaults(func=cmd_board_post)

    p_bread = sub.add_parser("board-read", allow_abbrev=False)
    p_bread.add_argument("--scope", default="")
    p_bread.add_argument("--kind", default="")
    p_bread.add_argument("--type", dest="entry_type", default="", help="Alias for --kind")
    p_bread.add_argument("--status", default="", help=f"Filter by status ({'|'.join(sorted(VALID_BLACKBOARD_STATUSES))})")
    p_bread.add_argument("--key", default="")
    p_bread.add_argument("--since-utc", default="")
    p_bread.add_argument("--limit", type=int, default=0, help="Max most-recent entries to return (sorted oldest-first)")
    p_bread.add_argument("--for-injection", action="store_true", help="Strictly exclude unverified or superseded graveyard entries for auto-injection")
    p_bread.add_argument("--include-superseded", action="store_true", help="Include bi-temporally closed/superseded entries")
    p_bread.add_argument("--ops-dir", default="")
    p_bread.add_argument("--blackboard-dir", default="")
    p_bread.add_argument("--json", action="store_true", help="No-op compat flag; stdout is always JSON")
    p_bread.set_defaults(func=cmd_board_read)

    p_bclear = sub.add_parser("board-clear", allow_abbrev=False)
    p_bclear.add_argument("--scope", required=True)
    p_bclear.add_argument("--key", default="")
    p_bclear.add_argument("--dry-run", action="store_true")
    p_bclear.add_argument("--ops-dir", default="")
    p_bclear.add_argument("--blackboard-dir", default="")
    p_bclear.set_defaults(func=cmd_board_clear)

    p_awt = sub.add_parser("audit-worktrees", allow_abbrev=False)
    p_awt.add_argument("--repo-root", default="")
    p_awt.add_argument("--apply", action="store_true", help="Remove stale existing worktrees via `git worktree remove` (never --force or rm -rf)")
    p_awt.add_argument("--prune", action="store_true", help="Run `git worktree prune` after audit/apply")
    p_awt.add_argument("--manifest", default="")
    p_awt.add_argument("--json", action="store_true")
    p_awt.set_defaults(func=cmd_audit_worktrees)

    p_cw = sub.add_parser("close-wave", allow_abbrev=False)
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
    _add_telemetry_cli_args(p_cw)
    p_cw.set_defaults(func=cmd_close_wave, archive=True, recursive=True)

    p_rs = sub.add_parser("rotate-shift", allow_abbrev=False)
    p_rs.add_argument("--shift-id", required=True)
    p_rs.add_argument("--role-level", choices=["L0", "L1", "L2", "L3"], default="L0")
    p_rs.add_argument("--conversation-id", default="")
    p_rs.add_argument("--new-conversation-id", default="")
    p_rs.add_argument("--parent-cid", default="")
    p_rs.add_argument("--trigger-level", choices=sorted(VALID_TRIGGER_LEVELS), default="yellow")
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
    _add_telemetry_cli_args(p_rs)
    p_rs.set_defaults(func=cmd_rotate_shift, archive=None, recursive=None)

    p_metrics = sub.add_parser("metrics", allow_abbrev=False, help="Emit JSON control-plane metrics for BudgetLedger and CircuitRegistry")
    p_metrics.add_argument("--scope-key", default="org_bus", help="BudgetLedger scope_key to snapshot")
    p_metrics.add_argument("--ops-dir", default="", help="Optional .ops runtime directory for BudgetLedger resolution")
    p_metrics.set_defaults(func=cmd_metrics)

    p_be = sub.add_parser("blind-excerpt", allow_abbrev=False, help="Redact and enqueue a blind excerpt review packet")
    p_be.add_argument("--text", default="", help="Raw excerpt text to redact and enqueue")
    p_be.add_argument("--file", default="", help="Optional file path whose text will be redacted and enqueued")
    p_be.add_argument("--queue-path", required=True, help="JSON queue file path for the blind excerpt entry")
    p_be.add_argument("--review-id", default=None, help="Optional explicit review_id")
    p_be.add_argument("--ttl-seconds", type=int, default=3600, help="TTL in seconds before excerpt payload expiry")
    p_be.add_argument("--max-chars", type=int, default=2000, help="Maximum characters retained after redaction")
    p_be.set_defaults(func=cmd_blind_excerpt)

    args = ap.parse_args()
    if getattr(args, "func", None) is cmd_watch:
        has_m = bool(getattr(args, "manifest", None))
        has_r = bool(getattr(args, "registry_json", None))
        if has_m and has_r:
            ap.error("argument --registry-json: not allowed with argument --manifest")
        for _attr in ("manifest", "registry_json"):
            _val = getattr(args, _attr, None)
            if isinstance(_val, list):
                if len(_val) == 0:
                    setattr(args, _attr, None)
                elif len(_val) == 1:
                    setattr(args, _attr, _val[0])
    if args.self_test:
        return _run_self_test()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    try:
        return args.func(args)
    except BusUserError as exc:
        print(
            json.dumps({
                "ok": False,
                "error": str(exc),
                "error_type": type(exc).__name__,
                "hint": getattr(exc, "hint", ""),
            }),
            file=sys.stderr,
            flush=True,
        )
        return int(getattr(exc, "exit_code", 2) or 2)


if __name__ == "__main__":
    raise SystemExit(main())
