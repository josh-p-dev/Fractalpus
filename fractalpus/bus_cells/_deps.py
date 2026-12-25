"""Optional runtime dependency imports for ``fractalpus.bus_cells``.

Centralizes guarded imports so cells share identical fallback behavior when
running standalone or with ``PYTHONPATH=""``.
"""
from __future__ import annotations

import importlib
import importlib.util
import pathlib
import sys
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_REPO_ROOT = _THIS_DIR.parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"

try:
    from scripts._sibling_loader import load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module
    except ImportError:
        _loader_mod = sys.modules.get("_sibling_loader")
        if _loader_mod is None:
            _loader_path = _SCRIPTS_DIR / "_sibling_loader.py"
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
    """Import a sibling module under ``scripts/`` and unify bare/qualified keys."""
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
        mod = load_sibling_module(bare, base_dir=_SCRIPTS_DIR)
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
            _dg_path = _REPO_ROOT / "fractalpus" / "disk_guard.py"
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
        normalize_task_family,
        select_specialist,
    )
except Exception:
    SPECIALIZATION_DEFAULT_STORE_DIR = pathlib.Path(".ops") / "specialization"  # type: ignore[assignment]
    RoleOutcomeEventV1 = None  # type: ignore[assignment]
    SelectionReceiptV1 = None  # type: ignore[assignment]
    SpecializationStore = None  # type: ignore[assignment]
    select_specialist = None  # type: ignore[assignment]

    def normalize_task_family(value: Any, *, default: str = "general") -> str:  # type: ignore[misc]
        fallback = str(default or "general").strip() or "general"
        cleaned = str(value or "").strip().lstrip("#").strip()
        if not cleaned or cleaned.isdigit():
            return fallback
        return cleaned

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

config_loader = _load_sibling_module("config_loader")
pcp_engine = _load_sibling_module("pcp_engine")
gh_board = _load_sibling_module("gh_board")
graveyard_graph = _load_sibling_module("graveyard_graph")
org_bus_supervisor = _load_sibling_module("org_bus_supervisor")
