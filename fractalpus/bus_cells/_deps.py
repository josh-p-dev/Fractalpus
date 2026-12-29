"""Optional runtime dependency imports for ``fractalpus.bus_cells``.

Centralizes guarded imports so cells share identical fallback behavior when
running standalone or with ``PYTHONPATH=""``. Heavy optional organs are loaded
lazily via PEP 562 module ``__getattr__`` so cold imports (e.g. ``--help`` or
lightweight bus subcommands) never pay the import cost of unused subsystems.
"""
# ruff: noqa: BLE001, F822
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import pathlib
import sys
import threading
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

_THIS_DIR = pathlib.Path(__file__).resolve().parent
_PKG_DIR = _THIS_DIR.parent


def _resolve_plugin_root() -> pathlib.Path:
    """Resolve plugin root cleanly in both repo checkouts and installed wheels."""
    try:
        from fractalpus._paths import get_plugin_root

        root = get_plugin_root()
        if (root / "scripts").is_dir():
            return root
    except Exception:  # noqa: S110
        pass
    bundled = _PKG_DIR / "_plugin_root"
    if (bundled / "scripts").is_dir():
        return bundled
    return _PKG_DIR.parent


_REPO_ROOT = _resolve_plugin_root()
_SCRIPTS_DIR = _REPO_ROOT / "scripts"

_DEGRADED_ORGANS_LOCK = threading.Lock()
_DEGRADED_ORGANS: list[dict[str, Any]] = []
_DEGRADED_ORGAN_COUNTS: dict[tuple[str, str, str], int] = {}
_MAX_IN_MEMORY_DEGRADED_ORGANS = 2000

_LAZY_LOCK = threading.RLock()
_SIBLING_LOADER_FN: Callable[..., Any] | None = None


def record_degraded_organ(
    organ: str,
    exc: BaseException | str,
    *,
    context: str = "",
    ops_dir: pathlib.Path | str | None = None,
    emit_stderr: bool = True,
) -> dict[str, Any]:
    """Record a fail-open organ degradation in memory, JSONL (when ops_dir exists), and stderr."""
    organ_s = str(organ or "unknown").strip() or "unknown"
    ctx_s = str(context or "").strip()
    if isinstance(exc, BaseException):
        err_type = type(exc).__name__
        err_msg = str(exc)
    else:
        err_type = "DegradedOrganWarning"
        err_msg = str(exc or "")
    utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    key = (organ_s, ctx_s, err_type)

    with _DEGRADED_ORGANS_LOCK:
        count = _DEGRADED_ORGAN_COUNTS.get(key, 0) + 1
        _DEGRADED_ORGAN_COUNTS[key] = count
        row: dict[str, Any] = {
            "utc": utc,
            "organ": organ_s,
            "context": ctx_s,
            "error_type": err_type,
            "error": err_msg,
            "count": count,
        }
        _DEGRADED_ORGANS.append(row)
        if len(_DEGRADED_ORGANS) > _MAX_IN_MEMORY_DEGRADED_ORGANS:
            del _DEGRADED_ORGANS[: len(_DEGRADED_ORGANS) - _MAX_IN_MEMORY_DEGRADED_ORGANS]

    # Best-effort JSONL append ONLY when target ops_dir already exists (never create stray .ops/).
    target_ops: pathlib.Path | None = None
    if ops_dir is not None:
        cand = pathlib.Path(ops_dir)
        if cand.is_dir():
            target_ops = cand
    else:
        try:
            cwd_ops = pathlib.Path.cwd() / ".ops"
            if cwd_ops.is_dir():
                target_ops = cwd_ops
        except OSError:
            target_ops = None

    if target_ops is not None:
        try:
            jsonl_path = target_ops / "degraded_organs.jsonl"
            line = json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n"
            with jsonl_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass

    if emit_stderr and os.environ.get("FRACTALPUS_QUIET_DEGRADED_ORGANS", "").strip() != "1":
        ctx_part = f" ({ctx_s})" if ctx_s else ""
        try:
            print(
                f"[degraded-organ] {organ_s}{ctx_part}: {err_type}: {err_msg}",
                file=sys.stderr,
                flush=True,
            )
        except Exception:  # noqa: S110
            pass

    return dict(row)


def get_degraded_organs(*, ops_dir: pathlib.Path | str | None = None) -> list[dict[str, Any]]:
    """Return recorded degraded-organ events from ops_dir/degraded_organs.jsonl (if present) or memory."""
    if ops_dir is not None:
        jsonl_path = pathlib.Path(ops_dir) / "degraded_organs.jsonl"
        if jsonl_path.is_file():
            rows: list[dict[str, Any]] = []
            try:
                for raw in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        parsed = json.loads(line)
                        if isinstance(parsed, dict):
                            rows.append(parsed)
                    except json.JSONDecodeError:
                        continue
                return rows
            except OSError:
                pass
    with _DEGRADED_ORGANS_LOCK:
        return [dict(r) for r in _DEGRADED_ORGANS]


def reset_degraded_organs() -> None:
    """Clear in-memory degraded-organ telemetry (intended for test isolation)."""
    with _DEGRADED_ORGANS_LOCK:
        _DEGRADED_ORGANS.clear()
        _DEGRADED_ORGAN_COUNTS.clear()


def _get_sibling_loader() -> Callable[..., Any]:
    """Lazily resolve ``load_sibling_module`` from ``scripts/_sibling_loader.py``."""
    global _SIBLING_LOADER_FN
    if _SIBLING_LOADER_FN is not None:
        return _SIBLING_LOADER_FN
    with _LAZY_LOCK:
        if _SIBLING_LOADER_FN is not None:
            return _SIBLING_LOADER_FN
        try:
            from scripts._sibling_loader import load_sibling_module as fn
        except ImportError:
            try:
                from _sibling_loader import load_sibling_module as fn  # type: ignore[import-not-found]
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
                fn = _loader_mod.load_sibling_module
        _SIBLING_LOADER_FN = fn
        return fn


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
        mod = _get_sibling_loader()(bare, base_dir=_SCRIPTS_DIR)
    sys.modules.setdefault(bare, mod)
    sys.modules.setdefault(qualified, mod)
    return mod


def _is_budget_or_leakage_error(exc: BaseException) -> bool:
    ins_err = globals().get("InsufficientBudgetError")
    if ins_err is not None and isinstance(exc, ins_err):
        return True
    leak_err = globals().get("_BridgeLeakageError")
    if leak_err is not None and isinstance(exc, leak_err):
        return True
    if type(exc).__name__ in ("InsufficientBudgetError", "LeakageError"):
        return True
    if "fractalpus.budget.ledger" in sys.modules:
        ins_err = __getattr__("InsufficientBudgetError")
        if ins_err is not None and isinstance(exc, ins_err):
            return True
    if "fractalpus.stigmergic_bus_bridge" in sys.modules:
        leak_err = __getattr__("_BridgeLeakageError")
        if leak_err is not None and isinstance(exc, leak_err):
            return True
    return False


def _make_stigmergic_bridge(
    ops_dir: pathlib.Path | str | None,
    *,
    repo_id: str = "fractalpus",
    use_jev: bool = True,
) -> Any | None:
    bridge_cls = sys.modules[__name__].StigmergicBusBridge
    if bridge_cls is None:
        return None
    target_ops = pathlib.Path(ops_dir) if ops_dir is not None else (pathlib.Path.cwd() / ".ops")
    try:
        return bridge_cls(
            target_ops,
            repo_id=repo_id or "fractalpus",
            enabled=True,
            use_jev=bool(use_jev),
            telemetry_path=None,
        )
    except Exception as exc:
        record_degraded_organ("stigmergic_bridge", exc, context="init", ops_dir=target_ops, emit_stderr=True)
        print(f"[stigmergic-bridge] warn: init failed ({exc})", file=sys.stderr, flush=True)
        return None


# ---------------------------------------------------------------------------
# PEP 562 lazy loaders for optional organs & sibling modules
# ---------------------------------------------------------------------------

def _load_budget_ledger() -> dict[str, Any]:
    try:
        from fractalpus.budget.ledger import BudgetLedger, InsufficientBudgetError

        return {
            "BudgetLedger": BudgetLedger,
            "InsufficientBudgetError": InsufficientBudgetError,
        }
    except Exception as exc:
        record_degraded_organ("budget_ledger", exc, context="import", emit_stderr=False)
        return {
            "BudgetLedger": None,
            "InsufficientBudgetError": None,
        }


def _load_stigmergic_bus_bridge() -> dict[str, Any]:
    try:
        from fractalpus.stigmergic_bus_bridge import (
            BridgeLaunchResult,
            StigmergicBusBridge,
        )

        return {
            "BridgeLaunchResult": BridgeLaunchResult,
            "StigmergicBusBridge": StigmergicBusBridge,
        }
    except Exception as exc:
        record_degraded_organ("stigmergic_bus_bridge", exc, context="import", emit_stderr=False)
        return {
            "BridgeLaunchResult": None,
            "StigmergicBusBridge": None,
        }


def _load_bridge_leakage_error() -> dict[str, Any]:
    try:
        from fractalpus.stigmergic_bus_bridge import LeakageError as _BridgeLeakageError

        return {"_BridgeLeakageError": _BridgeLeakageError}
    except Exception as exc:
        record_degraded_organ("stigmergic_bus_bridge.LeakageError", exc, context="import", emit_stderr=False)
        return {"_BridgeLeakageError": None}


def _load_auto_transmission() -> dict[str, Any]:
    try:
        from fractalpus.auto_transmission import select_transmission_gear_and_model

        return {"select_transmission_gear_and_model": select_transmission_gear_and_model}
    except Exception as exc:
        record_degraded_organ("auto_transmission", exc, context="import", emit_stderr=False)
        return {"select_transmission_gear_and_model": None}


def _load_disk_guard() -> dict[str, Any]:
    try:
        from fractalpus import disk_guard as _disk_guard

        return {"_disk_guard": _disk_guard}
    except Exception:
        try:
            _dg_existing = sys.modules.get("fractalpus.disk_guard")
            if _dg_existing is not None:
                return {"_disk_guard": _dg_existing}
            _dg_path = _PKG_DIR / "disk_guard.py"
            if not _dg_path.is_file():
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
                return {"_disk_guard": _dg_mod}
            return {"_disk_guard": None}
        except Exception as exc:
            record_degraded_organ("disk_guard", exc, context="import", emit_stderr=False)
            return {"_disk_guard": None}


def _load_routing_economy() -> dict[str, Any]:
    try:
        from fractalpus.routing_economy import (
            RoutingDecisionReceiptV1,
            RoutingEconomy,
            TierOutcomeLedgerEntryV1,
            emit_routing_decision_receipt,
            emit_tier_outcome_entry,
        )

        return {
            "RoutingDecisionReceiptV1": RoutingDecisionReceiptV1,
            "RoutingEconomy": RoutingEconomy,
            "TierOutcomeLedgerEntryV1": TierOutcomeLedgerEntryV1,
            "emit_routing_decision_receipt": emit_routing_decision_receipt,
            "emit_tier_outcome_entry": emit_tier_outcome_entry,
        }
    except Exception as exc:
        record_degraded_organ("routing_economy", exc, context="import", emit_stderr=False)
        return {
            "RoutingDecisionReceiptV1": None,
            "RoutingEconomy": None,
            "TierOutcomeLedgerEntryV1": None,
            "emit_routing_decision_receipt": None,
            "emit_tier_outcome_entry": None,
        }


def _load_gear_shifting() -> dict[str, Any]:
    try:
        from scripts.gear_shifting import (
            AdaptiveGearController,
            CoDelQueueDetector,
            aimd_concurrency_step,
            resolve_gear,
            usl_n_peak,
        )

        return {
            "AdaptiveGearController": AdaptiveGearController,
            "CoDelQueueDetector": CoDelQueueDetector,
            "aimd_concurrency_step": aimd_concurrency_step,
            "resolve_gear": resolve_gear,
            "usl_n_peak": usl_n_peak,
        }
    except Exception:
        try:
            from gear_shifting import (  # type: ignore[import-not-found]
                AdaptiveGearController,
                CoDelQueueDetector,
                aimd_concurrency_step,
                resolve_gear,
                usl_n_peak,
            )

            return {
                "AdaptiveGearController": AdaptiveGearController,
                "CoDelQueueDetector": CoDelQueueDetector,
                "aimd_concurrency_step": aimd_concurrency_step,
                "resolve_gear": resolve_gear,
                "usl_n_peak": usl_n_peak,
            }
        except Exception as exc:
            record_degraded_organ("gear_shifting", exc, context="import", emit_stderr=False)
            return {
                "AdaptiveGearController": None,
                "CoDelQueueDetector": None,
                "aimd_concurrency_step": None,
                "resolve_gear": None,
                "usl_n_peak": None,
            }


def _fallback_normalize_task_family(value: Any, *, default: str = "general") -> str:
    fallback = str(default or "general").strip() or "general"
    cleaned = str(value or "").strip().lstrip("#").strip()
    if not cleaned or cleaned.isdigit():
        return fallback
    return cleaned


def _load_specialization_selector() -> dict[str, Any]:
    try:
        from fractalpus.specialization_selector import (
            DEFAULT_STORE_DIR as SPECIALIZATION_DEFAULT_STORE_DIR,
        )
        from fractalpus.specialization_selector import (
            RoleOutcomeEventV1,
            SelectionReceiptV1,
            SpecializationStore,
            normalize_task_family,
            select_specialist,
        )

        return {
            "SPECIALIZATION_DEFAULT_STORE_DIR": SPECIALIZATION_DEFAULT_STORE_DIR,
            "RoleOutcomeEventV1": RoleOutcomeEventV1,
            "SelectionReceiptV1": SelectionReceiptV1,
            "SpecializationStore": SpecializationStore,
            "normalize_task_family": normalize_task_family,
            "select_specialist": select_specialist,
        }
    except Exception as exc:
        record_degraded_organ("specialization_selector", exc, context="import", emit_stderr=False)
        return {
            "SPECIALIZATION_DEFAULT_STORE_DIR": pathlib.Path(".ops") / "specialization",
            "RoleOutcomeEventV1": None,
            "SelectionReceiptV1": None,
            "SpecializationStore": None,
            "normalize_task_family": _fallback_normalize_task_family,
            "select_specialist": None,
        }


def _load_shift_capsule() -> dict[str, Any]:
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

        return {
            "MAX_CAPSULE_CHARS": MAX_CAPSULE_CHARS,
            "ShiftCapsuleV1": ShiftCapsuleV1,
            "build_shift_capsule": build_shift_capsule,
            "load_shift_capsule": load_shift_capsule,
            "render_capsule_injection": render_capsule_injection,
            "save_shift_capsule": save_shift_capsule,
            "verify_shift_capsule": verify_shift_capsule,
        }
    except Exception as exc:
        record_degraded_organ("shift_capsule", exc, context="import", emit_stderr=False)
        return {
            "MAX_CAPSULE_CHARS": 2400,
            "ShiftCapsuleV1": None,
            "build_shift_capsule": None,
            "load_shift_capsule": None,
            "render_capsule_injection": None,
            "save_shift_capsule": None,
            "verify_shift_capsule": None,
        }


def _load_infra_resilience() -> dict[str, Any]:
    try:
        from fractalpus.infra.resilience import (
            CircuitConfig,
            CircuitOpenError,
            CircuitRegistry,
            ErrorClass,
            classify_error,
        )

        return {
            "CircuitConfig": CircuitConfig,
            "CircuitOpenError": CircuitOpenError,
            "CircuitRegistry": CircuitRegistry,
            "ErrorClass": ErrorClass,
            "classify_error": classify_error,
        }
    except Exception as exc:
        record_degraded_organ("infra.resilience", exc, context="import", emit_stderr=False)
        return {
            "CircuitConfig": None,
            "CircuitOpenError": None,
            "CircuitRegistry": None,
            "ErrorClass": None,
            "classify_error": None,
        }


def _load_memory_rollup() -> dict[str, Any]:
    try:
        from scripts.memory_rollup import append_episode as _mr_append_episode
        from scripts.memory_rollup import compact_incremental as _mr_compact_incremental
        from scripts.memory_rollup import recall_budgeted as _mr_recall_budgeted

        return {
            "_mr_append_episode": _mr_append_episode,
            "_mr_compact_incremental": _mr_compact_incremental,
            "_mr_recall_budgeted": _mr_recall_budgeted,
        }
    except Exception:
        try:
            from memory_rollup import append_episode as _mr_append_episode  # type: ignore[import-not-found]
            from memory_rollup import compact_incremental as _mr_compact_incremental
            from memory_rollup import recall_budgeted as _mr_recall_budgeted

            return {
                "_mr_append_episode": _mr_append_episode,
                "_mr_compact_incremental": _mr_compact_incremental,
                "_mr_recall_budgeted": _mr_recall_budgeted,
            }
        except Exception as exc:
            record_degraded_organ("memory_rollup", exc, context="import", emit_stderr=False)
            return {
                "_mr_append_episode": None,
                "_mr_compact_incremental": None,
                "_mr_recall_budgeted": None,
            }


def _load_blind_excerpt() -> dict[str, Any]:
    try:
        from scripts.blind_excerpt import (
            create_blind_excerpt as _be_create_blind_excerpt,
        )

        return {"_be_create_blind_excerpt": _be_create_blind_excerpt}
    except Exception:
        try:
            from blind_excerpt import create_blind_excerpt as _be_create_blind_excerpt  # type: ignore[import-not-found]

            return {"_be_create_blind_excerpt": _be_create_blind_excerpt}
        except Exception as exc:
            record_degraded_organ("blind_excerpt", exc, context="import", emit_stderr=False)
            return {"_be_create_blind_excerpt": None}


class _FallbackBusUserError(ValueError):
    def __init__(self, message: str, *, exit_code: int = 2, hint: str = "") -> None:
        super().__init__(message)
        self.exit_code = exit_code
        self.hint = hint


def _load_bus_io() -> dict[str, Any]:
    try:
        from fractalpus.bus_io import BusUserError
        from fractalpus.bus_io import atomic_write_json as _bus_atomic_write_json
        from fractalpus.bus_io import file_lock as _bus_file_lock
        from fractalpus.bus_io import (
            has_active_background_task as _has_active_background_task,
        )

        return {
            "BusUserError": BusUserError,
            "_bus_atomic_write_json": _bus_atomic_write_json,
            "_bus_file_lock": _bus_file_lock,
            "_has_active_background_task": _has_active_background_task,
        }
    except Exception as exc:
        record_degraded_organ("bus_io", exc, context="import", emit_stderr=False)
        return {
            "BusUserError": _FallbackBusUserError,
            "_bus_atomic_write_json": None,
            "_bus_file_lock": None,
            "_has_active_background_task": None,
        }


def _load_bus_parallel() -> dict[str, Any]:
    try:
        from fractalpus.bus_parallel import (
            RpcResult,
            parallel_fetch_status,
            parallel_map_rpc,
            parallel_retire_tree,
        )

        return {
            "RpcResult": RpcResult,
            "parallel_fetch_status": parallel_fetch_status,
            "parallel_map_rpc": parallel_map_rpc,
            "parallel_retire_tree": parallel_retire_tree,
        }
    except Exception as exc:
        record_degraded_organ("bus_parallel", exc, context="import", emit_stderr=False)
        return {
            "RpcResult": None,
            "parallel_fetch_status": None,
            "parallel_map_rpc": None,
            "parallel_retire_tree": None,
        }


def _load_worktree_ops() -> dict[str, Any]:
    try:
        from fractalpus import worktree_ops

        return {"worktree_ops": worktree_ops}
    except Exception as exc:
        record_degraded_organ("worktree_ops", exc, context="import", emit_stderr=False)
        return {"worktree_ops": None}


def _load_rsi_consult() -> dict[str, Any]:
    try:
        from fractalpus.rsi.consult import (
            enrich_launch_brief as _rsi_enrich_launch_brief,
        )

        return {"_rsi_enrich_launch_brief": _rsi_enrich_launch_brief}
    except Exception as exc:
        record_degraded_organ("rsi.consult", exc, context="import", emit_stderr=False)
        return {"_rsi_enrich_launch_brief": None}


def _load_rsi_adapter() -> dict[str, Any]:
    try:
        from fractalpus.rsi.adapter import on_retire_closeout as _rsi_on_retire_closeout

        return {"_rsi_on_retire_closeout": _rsi_on_retire_closeout}
    except Exception as exc:
        record_degraded_organ("rsi.adapter", exc, context="import", emit_stderr=False)
        return {"_rsi_on_retire_closeout": None}


def _make_sibling_group_loader(mod_name: str) -> Callable[[], dict[str, Any]]:
    def _loader() -> dict[str, Any]:
        return {mod_name: _load_sibling_module(mod_name)}

    return _loader


_LAZY_GROUPS: dict[str, Callable[[], dict[str, Any]]] = {
    "budget_ledger": _load_budget_ledger,
    "stigmergic_bus_bridge": _load_stigmergic_bus_bridge,
    "stigmergic_bus_bridge_leakage": _load_bridge_leakage_error,
    "auto_transmission": _load_auto_transmission,
    "disk_guard": _load_disk_guard,
    "routing_economy": _load_routing_economy,
    "gear_shifting": _load_gear_shifting,
    "specialization_selector": _load_specialization_selector,
    "shift_capsule": _load_shift_capsule,
    "infra_resilience": _load_infra_resilience,
    "memory_rollup": _load_memory_rollup,
    "blind_excerpt": _load_blind_excerpt,
    "bus_io": _load_bus_io,
    "bus_parallel": _load_bus_parallel,
    "worktree_ops": _load_worktree_ops,
    "rsi_consult": _load_rsi_consult,
    "rsi_adapter": _load_rsi_adapter,
    "config_loader": _make_sibling_group_loader("config_loader"),
    "pcp_engine": _make_sibling_group_loader("pcp_engine"),
    "gh_board": _make_sibling_group_loader("gh_board"),
    "graveyard_graph": _make_sibling_group_loader("graveyard_graph"),
    "org_bus_supervisor": _make_sibling_group_loader("org_bus_supervisor"),
}

_LAZY_SYMBOL_TO_GROUP: dict[str, str] = {
    "BudgetLedger": "budget_ledger",
    "InsufficientBudgetError": "budget_ledger",
    "BridgeLaunchResult": "stigmergic_bus_bridge",
    "StigmergicBusBridge": "stigmergic_bus_bridge",
    "_BridgeLeakageError": "stigmergic_bus_bridge_leakage",
    "select_transmission_gear_and_model": "auto_transmission",
    "_disk_guard": "disk_guard",
    "RoutingDecisionReceiptV1": "routing_economy",
    "RoutingEconomy": "routing_economy",
    "TierOutcomeLedgerEntryV1": "routing_economy",
    "emit_routing_decision_receipt": "routing_economy",
    "emit_tier_outcome_entry": "routing_economy",
    "AdaptiveGearController": "gear_shifting",
    "CoDelQueueDetector": "gear_shifting",
    "aimd_concurrency_step": "gear_shifting",
    "resolve_gear": "gear_shifting",
    "usl_n_peak": "gear_shifting",
    "SPECIALIZATION_DEFAULT_STORE_DIR": "specialization_selector",
    "RoleOutcomeEventV1": "specialization_selector",
    "SelectionReceiptV1": "specialization_selector",
    "SpecializationStore": "specialization_selector",
    "normalize_task_family": "specialization_selector",
    "select_specialist": "specialization_selector",
    "MAX_CAPSULE_CHARS": "shift_capsule",
    "ShiftCapsuleV1": "shift_capsule",
    "build_shift_capsule": "shift_capsule",
    "load_shift_capsule": "shift_capsule",
    "render_capsule_injection": "shift_capsule",
    "save_shift_capsule": "shift_capsule",
    "verify_shift_capsule": "shift_capsule",
    "CircuitConfig": "infra_resilience",
    "CircuitOpenError": "infra_resilience",
    "CircuitRegistry": "infra_resilience",
    "ErrorClass": "infra_resilience",
    "classify_error": "infra_resilience",
    "_mr_append_episode": "memory_rollup",
    "_mr_compact_incremental": "memory_rollup",
    "_mr_recall_budgeted": "memory_rollup",
    "_be_create_blind_excerpt": "blind_excerpt",
    "BusUserError": "bus_io",
    "_bus_atomic_write_json": "bus_io",
    "_bus_file_lock": "bus_io",
    "_has_active_background_task": "bus_io",
    "RpcResult": "bus_parallel",
    "parallel_fetch_status": "bus_parallel",
    "parallel_map_rpc": "bus_parallel",
    "parallel_retire_tree": "bus_parallel",
    "worktree_ops": "worktree_ops",
    "_rsi_enrich_launch_brief": "rsi_consult",
    "_rsi_on_retire_closeout": "rsi_adapter",
    "config_loader": "config_loader",
    "pcp_engine": "pcp_engine",
    "gh_board": "gh_board",
    "graveyard_graph": "graveyard_graph",
    "org_bus_supervisor": "org_bus_supervisor",
}

__all__ = [
    "MAX_CAPSULE_CHARS",
    "SPECIALIZATION_DEFAULT_STORE_DIR",
    "AdaptiveGearController",
    "BridgeLaunchResult",
    "BudgetLedger",
    "BusUserError",
    "CircuitConfig",
    "CircuitOpenError",
    "CircuitRegistry",
    "CoDelQueueDetector",
    "ErrorClass",
    "InsufficientBudgetError",
    "RoleOutcomeEventV1",
    "RoutingDecisionReceiptV1",
    "RoutingEconomy",
    "RpcResult",
    "SelectionReceiptV1",
    "ShiftCapsuleV1",
    "SpecializationStore",
    "StigmergicBusBridge",
    "TierOutcomeLedgerEntryV1",
    "aimd_concurrency_step",
    "build_shift_capsule",
    "classify_error",
    "config_loader",
    "emit_routing_decision_receipt",
    "emit_tier_outcome_entry",
    "get_degraded_organs",
    "gh_board",
    "graveyard_graph",
    "load_shift_capsule",
    "normalize_task_family",
    "org_bus_supervisor",
    "parallel_fetch_status",
    "parallel_map_rpc",
    "parallel_retire_tree",
    "pcp_engine",
    "record_degraded_organ",
    "render_capsule_injection",
    "reset_degraded_organs",
    "resolve_gear",
    "save_shift_capsule",
    "select_specialist",
    "select_transmission_gear_and_model",
    "usl_n_peak",
    "verify_shift_capsule",
    "worktree_ops",
]


def __getattr__(name: str) -> Any:
    group = _LAZY_SYMBOL_TO_GROUP.get(name)
    if group is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    with _LAZY_LOCK:
        mod_globals = globals()
        if name in mod_globals:
            return mod_globals[name]
        loaded = _LAZY_GROUPS[group]()
        for sym, val in loaded.items():
            mod_globals.setdefault(sym, val)
        return mod_globals[name]


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_LAZY_SYMBOL_TO_GROUP))
