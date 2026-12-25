"""Optional runtime dependency imports for ``fractalpus.bus_cells``.

Centralizes guarded imports so cells share identical fallback behavior when
running standalone or with ``PYTHONPATH=""``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import importlib
import importlib.util
import json
import os
import pathlib
import sys
import threading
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
    except Exception:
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
        except Exception:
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
except Exception as _exc:
    record_degraded_organ("budget_ledger", _exc, context="import", emit_stderr=False)
    BudgetLedger = None  # type: ignore[assignment]
    InsufficientBudgetError = None  # type: ignore[assignment]

try:
    from fractalpus.stigmergic_bus_bridge import (
        BridgeLaunchResult,
        StigmergicBusBridge,
    )
except Exception as _exc:
    record_degraded_organ("stigmergic_bus_bridge", _exc, context="import", emit_stderr=False)
    BridgeLaunchResult = None  # type: ignore[assignment]
    StigmergicBusBridge = None  # type: ignore[assignment]

try:
    from fractalpus.stigmergic_bus_bridge import LeakageError as _BridgeLeakageError
except Exception as _exc:
    record_degraded_organ("stigmergic_bus_bridge.LeakageError", _exc, context="import", emit_stderr=False)
    _BridgeLeakageError = None  # type: ignore[assignment]

try:
    from fractalpus.auto_transmission import select_transmission_gear_and_model
except Exception as _exc:
    record_degraded_organ("auto_transmission", _exc, context="import", emit_stderr=False)
    select_transmission_gear_and_model = None  # type: ignore[assignment]

try:
    from fractalpus import disk_guard as _disk_guard
except Exception:
    try:
        _dg_existing = sys.modules.get("fractalpus.disk_guard")
        if _dg_existing is not None:
            _disk_guard = _dg_existing
        else:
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
                _disk_guard = _dg_mod
            else:
                _disk_guard = None  # type: ignore[assignment]
    except Exception as _exc:
        record_degraded_organ("disk_guard", _exc, context="import", emit_stderr=False)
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
        record_degraded_organ("stigmergic_bridge", exc, context="init", ops_dir=target_ops, emit_stderr=True)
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
except Exception as _exc:
    record_degraded_organ("routing_economy", _exc, context="import", emit_stderr=False)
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
    except Exception as _exc:
        record_degraded_organ("gear_shifting", _exc, context="import", emit_stderr=False)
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
except Exception as _exc:
    record_degraded_organ("specialization_selector", _exc, context="import", emit_stderr=False)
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
except Exception as _exc:
    record_degraded_organ("shift_capsule", _exc, context="import", emit_stderr=False)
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
except Exception as _exc:
    record_degraded_organ("infra.resilience", _exc, context="import", emit_stderr=False)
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
    except Exception as _exc:
        record_degraded_organ("memory_rollup", _exc, context="import", emit_stderr=False)
        _mr_append_episode = None  # type: ignore[assignment]
        _mr_compact_incremental = None  # type: ignore[assignment]
        _mr_recall_budgeted = None  # type: ignore[assignment]

try:
    from scripts.blind_excerpt import create_blind_excerpt as _be_create_blind_excerpt
except Exception:
    try:
        from blind_excerpt import create_blind_excerpt as _be_create_blind_excerpt  # type: ignore[import-not-found]
    except Exception as _exc:
        record_degraded_organ("blind_excerpt", _exc, context="import", emit_stderr=False)
        _be_create_blind_excerpt = None  # type: ignore[assignment]

try:
    from fractalpus.bus_io import (
        BusUserError,
        atomic_write_json as _bus_atomic_write_json,
        file_lock as _bus_file_lock,
        has_active_background_task as _has_active_background_task,
    )
except Exception as _exc:
    record_degraded_organ("bus_io", _exc, context="import", emit_stderr=False)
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
except Exception as _exc:
    record_degraded_organ("bus_parallel", _exc, context="import", emit_stderr=False)
    RpcResult = None  # type: ignore[assignment]
    parallel_fetch_status = None  # type: ignore[assignment]
    parallel_map_rpc = None  # type: ignore[assignment]
    parallel_retire_tree = None  # type: ignore[assignment]

try:
    from fractalpus import worktree_ops
except Exception as _exc:
    record_degraded_organ("worktree_ops", _exc, context="import", emit_stderr=False)
    worktree_ops = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.consult import enrich_launch_brief as _rsi_enrich_launch_brief
except Exception as _exc:
    record_degraded_organ("rsi.consult", _exc, context="import", emit_stderr=False)
    _rsi_enrich_launch_brief = None  # type: ignore[assignment]

try:
    from fractalpus.rsi.adapter import on_retire_closeout as _rsi_on_retire_closeout
except Exception as _exc:
    record_degraded_organ("rsi.adapter", _exc, context="import", emit_stderr=False)
    _rsi_on_retire_closeout = None  # type: ignore[assignment]

config_loader = _load_sibling_module("config_loader")
pcp_engine = _load_sibling_module("pcp_engine")
gh_board = _load_sibling_module("gh_board")
graveyard_graph = _load_sibling_module("graveyard_graph")
org_bus_supervisor = _load_sibling_module("org_bus_supervisor")
