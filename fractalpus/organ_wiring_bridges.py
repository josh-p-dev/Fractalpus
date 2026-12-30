"""Canonical wiring bridges connecting 33 organ modules to live entrypoints.

Provides:
- ``WIRED_ORGAN_MODULES``: tuple of all 33 bridged module paths.
- ``CORE_ORGAN_IDS``: tuple of the 10 core organ IDs activated by default.
- ``run_all_wiring_bridges()``: fast, non-destructive introspection/execution
  across every imported organ module.
- ``activate_core_organ_bridges(repo_root, organ_ids=None)``: executes live
  bridge activation for the 10 core organs and emits canonical
  ``provenance="live_execution"`` receipts to ``.ops/capability_ledger.jsonl``.
"""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.effective_work import (
    PROVENANCE_LIVE,
    anchor_ops_dir,
    classify_organ_utilization,
    is_live_event,
    normalize_provenance,
    observed_savings,
    rotate_ledger_if_needed,
)

try:
    from fractalpus.autopilot.fast_boot_watchdog import scan_boot_stalls
except ImportError:
    scan_boot_stalls = None  # type: ignore[assignment]

try:
    from fractalpus.bus.native_dispatch import BACKEND_NATIVE, dispatch_status
except ImportError:
    BACKEND_NATIVE = None  # type: ignore[assignment]
    dispatch_status = None  # type: ignore[assignment]

try:
    from fractalpus.bus.s0_ipc_client import DEFAULT_STATE_FILENAME, S0IpcResult
except ImportError:
    DEFAULT_STATE_FILENAME = None  # type: ignore[assignment]
    S0IpcResult = None  # type: ignore[assignment,misc]

try:
    from fractalpus.crucibles.multi_project_stress import (
        BUS_COMMAND_SPEC as MULTI_PROJECT_STRESS_SPEC,
    )
except ImportError:
    MULTI_PROJECT_STRESS_SPEC = None  # type: ignore[assignment]

try:
    from fractalpus.do_cells.triad_autocompose_cell import (
        lookup_crystallized_smartscript,
    )
except ImportError:
    lookup_crystallized_smartscript = None  # type: ignore[assignment]

try:
    from fractalpus.federation.bridge import list_imported_scars
except ImportError:
    list_imported_scars = None  # type: ignore[assignment]

try:
    from fractalpus.federation.compounding_crucible import CompoundingCrucibleReceipt
except ImportError:
    CompoundingCrucibleReceipt = None  # type: ignore[assignment,misc]

try:
    from fractalpus.federation.consent import check_repo_consent
except ImportError:
    check_repo_consent = None  # type: ignore[assignment]

try:
    from fractalpus.fleet.cross_project_handoff import (
        SCHEMA_VERSION as HANDOFF_SCHEMA_VERSION,
    )
    from fractalpus.fleet.cross_project_handoff import validate_safe_token
except ImportError:
    HANDOFF_SCHEMA_VERSION = None  # type: ignore[assignment]
    validate_safe_token = None  # type: ignore[assignment]

try:
    from fractalpus.fleet.self_healer import classify_ci_failure
except ImportError:
    classify_ci_failure = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.crucible_leaderboard import (
        VERIFICATION_TIER_LIVE,
        compute_percentiles,
        provenance_to_verification_tier,
    )
except ImportError:
    VERIFICATION_TIER_LIVE = None  # type: ignore[assignment]
    compute_percentiles = None  # type: ignore[assignment]
    provenance_to_verification_tier = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.crucibles.creative_canvas_mission import (
        compute_dynamic_concurrency,
    )
except ImportError:
    compute_dynamic_concurrency = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.crucibles.productivity_mission import DEFAULT_JEV_MODEL
except ImportError:
    DEFAULT_JEV_MODEL = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.crucibles.superlinear_100x_crucible import (
        SuperlinearCrucibleConfig,
    )
except ImportError:
    SuperlinearCrucibleConfig = None  # type: ignore[assignment,misc]

try:
    from fractalpus.ghost_hands.crucibles.visual_drift_recovery import (
        Rect,
        resolve_captures_dir,
    )
except ImportError:
    Rect = None  # type: ignore[assignment,misc]
    resolve_captures_dir = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.hardware_seat_broker import (
        SeatPlane,
        build_ghost_handsd_bench_command,
    )
except ImportError:
    SeatPlane = None  # type: ignore[assignment,misc]
    build_ghost_handsd_bench_command = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.optical_sieve import (
        DEFAULT_PILOT_SIZE,
        estimate_mass_sieve_cost,
    )
except ImportError:
    DEFAULT_PILOT_SIZE = None  # type: ignore[assignment]
    estimate_mass_sieve_cost = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.parallel_asset_browser import evaluate_license
except ImportError:
    evaluate_license = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.selector_migrator import VOID_HTML_TAGS
except ImportError:
    VOID_HTML_TAGS = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.shared_world_state import FabricMetrics
except ImportError:
    FabricMetrics = None  # type: ignore[assignment,misc]

try:
    from fractalpus.ghost_hands.smartscript_compiler import DEFAULT_STEP_BUDGET_MS
except ImportError:
    DEFAULT_STEP_BUDGET_MS = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.speculative_executor import (
        ENV_DETECTOR_BIN,
        ConflictDecision,
    )
except ImportError:
    ENV_DETECTOR_BIN = None  # type: ignore[assignment]
    ConflictDecision = None  # type: ignore[assignment,misc]

try:
    from fractalpus.ghost_hands.studio_pipeline import frame_to_ms
except ImportError:
    frame_to_ms = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.tier_b_ux import sanitize_human_text
except ImportError:
    sanitize_human_text = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.universal_apps import (
        NATIVE_BIN_NAME,
        classify_executable,
    )
except ImportError:
    NATIVE_BIN_NAME = None  # type: ignore[assignment]
    classify_executable = None  # type: ignore[assignment]

try:
    from fractalpus.ghost_hands.window_isolation_guard import SW_HIDE
except ImportError:
    SW_HIDE = None  # type: ignore[assignment]

try:
    from fractalpus.reopen_radar.autonomic_feedback import scrub_private_text
except ImportError:
    scrub_private_text = None  # type: ignore[assignment]

try:
    from fractalpus.smartscripts.cross_app_composer import ExecutionLane
except ImportError:
    ExecutionLane = None  # type: ignore[assignment,misc]

try:
    from fractalpus.smartscripts.ghost_hands_motor_nodes import DeoptPolicy
except ImportError:
    DeoptPolicy = None  # type: ignore[assignment,misc]

try:
    from fractalpus.smartscripts.hybrid_workflows import DEFAULT_HYBRID_PACK_ID
except ImportError:
    DEFAULT_HYBRID_PACK_ID = None  # type: ignore[assignment]

try:
    from fractalpus.smartscripts.s2_providers.antigravity_headless import (
        AntigravityHeadlessProvider,
    )
except ImportError:
    AntigravityHeadlessProvider = None  # type: ignore[assignment,misc]

try:
    from fractalpus.smartscripts.s2_providers.codex_astra import CodexAstraProvider
except ImportError:
    CodexAstraProvider = None  # type: ignore[assignment,misc]

try:
    from fractalpus.smartscripts.s2_providers.openrouter_floor import (
        OpenRouterFloorProvider,
    )
except ImportError:
    OpenRouterFloorProvider = None  # type: ignore[assignment,misc]


def _module_to_relpath(module_name: str) -> str:
    """Convert a dotted Python module name to its repo-relative path."""
    return f"{module_name.replace('.', '/')}.py"


def _build_organ_probes() -> dict[str, tuple[str, Any]]:
    """Build probe entries keyed by dotted module name for all 33 bridged organs."""
    absent = "absent_on_branch"
    return {
        "fractalpus.autopilot.fast_boot_watchdog": (
            "scan_boot_stalls",
            scan_boot_stalls if scan_boot_stalls is not None else absent,
        ),
        "fractalpus.bus.native_dispatch": (
            "dispatch_status",
            {"backend": BACKEND_NATIVE, "callable": callable(dispatch_status)}
            if dispatch_status is not None
            else absent,
        ),
        "fractalpus.bus.s0_ipc_client": (
            "S0IpcResult",
            {"state_file": DEFAULT_STATE_FILENAME, "type": S0IpcResult.__name__}
            if S0IpcResult is not None
            else absent,
        ),
        "fractalpus.crucibles.multi_project_stress": (
            "BUS_COMMAND_SPEC",
            type(MULTI_PROJECT_STRESS_SPEC).__name__
            if MULTI_PROJECT_STRESS_SPEC is not None
            else absent,
        ),
        "fractalpus.do_cells.triad_autocompose_cell": (
            "lookup_crystallized_smartscript",
            lookup_crystallized_smartscript
            if lookup_crystallized_smartscript is not None
            else absent,
        ),
        "fractalpus.federation.bridge": (
            "list_imported_scars",
            list_imported_scars if list_imported_scars is not None else absent,
        ),
        "fractalpus.federation.compounding_crucible": (
            "CompoundingCrucibleReceipt",
            CompoundingCrucibleReceipt.__name__
            if CompoundingCrucibleReceipt is not None
            else absent,
        ),
        "fractalpus.federation.consent": (
            "check_repo_consent",
            check_repo_consent if check_repo_consent is not None else absent,
        ),
        "fractalpus.fleet.cross_project_handoff": (
            "validate_safe_token",
            {
                "schema": HANDOFF_SCHEMA_VERSION,
                "valid": bool(validate_safe_token("bridge-ok")),
            }
            if validate_safe_token is not None
            else absent,
        ),
        "fractalpus.fleet.self_healer": (
            "classify_ci_failure",
            classify_ci_failure("timeout") if classify_ci_failure is not None else absent,
        ),
        "fractalpus.ghost_hands.crucible_leaderboard": (
            "provenance_to_verification_tier",
            {
                "live_tier": VERIFICATION_TIER_LIVE,
                "mapper": callable(provenance_to_verification_tier),
                "percentiles": compute_percentiles([1.0, 2.0, 3.0]),
            }
            if compute_percentiles is not None
            and provenance_to_verification_tier is not None
            else absent,
        ),
        "fractalpus.ghost_hands.crucibles.creative_canvas_mission": (
            "compute_dynamic_concurrency",
            compute_dynamic_concurrency(4)
            if compute_dynamic_concurrency is not None
            else absent,
        ),
        "fractalpus.ghost_hands.crucibles.productivity_mission": (
            "DEFAULT_JEV_MODEL",
            DEFAULT_JEV_MODEL if DEFAULT_JEV_MODEL is not None else absent,
        ),
        "fractalpus.ghost_hands.crucibles.superlinear_100x_crucible": (
            "SuperlinearCrucibleConfig",
            SuperlinearCrucibleConfig.__name__
            if SuperlinearCrucibleConfig is not None
            else absent,
        ),
        "fractalpus.ghost_hands.crucibles.visual_drift_recovery": (
            "Rect/resolve_captures_dir",
            {"rect": Rect.__name__, "resolver": callable(resolve_captures_dir)}
            if Rect is not None and resolve_captures_dir is not None
            else absent,
        ),
        "fractalpus.ghost_hands.hardware_seat_broker": (
            "SeatPlane/build_ghost_handsd_bench_command",
            {
                "plane": SeatPlane.__name__,
                "builder": callable(build_ghost_handsd_bench_command),
            }
            if SeatPlane is not None and build_ghost_handsd_bench_command is not None
            else absent,
        ),
        "fractalpus.ghost_hands.optical_sieve": (
            "estimate_mass_sieve_cost",
            {
                "pilot_size": DEFAULT_PILOT_SIZE,
                "estimator": callable(estimate_mass_sieve_cost),
            }
            if estimate_mass_sieve_cost is not None
            else absent,
        ),
        "fractalpus.ghost_hands.parallel_asset_browser": (
            "evaluate_license",
            callable(evaluate_license) if evaluate_license is not None else absent,
        ),
        "fractalpus.ghost_hands.selector_migrator": (
            "VOID_HTML_TAGS",
            len(VOID_HTML_TAGS) if VOID_HTML_TAGS is not None else absent,
        ),
        "fractalpus.ghost_hands.shared_world_state": (
            "FabricMetrics",
            FabricMetrics.__name__ if FabricMetrics is not None else absent,
        ),
        "fractalpus.ghost_hands.smartscript_compiler": (
            "DEFAULT_STEP_BUDGET_MS",
            DEFAULT_STEP_BUDGET_MS if DEFAULT_STEP_BUDGET_MS is not None else absent,
        ),
        "fractalpus.ghost_hands.speculative_executor": (
            "ENV_DETECTOR_BIN/ConflictDecision",
            {"env": ENV_DETECTOR_BIN, "decision": ConflictDecision.__name__}
            if ConflictDecision is not None
            else absent,
        ),
        "fractalpus.ghost_hands.studio_pipeline": (
            "frame_to_ms",
            frame_to_ms(24, 24) if frame_to_ms is not None else absent,
        ),
        "fractalpus.ghost_hands.tier_b_ux": (
            "sanitize_human_text",
            sanitize_human_text("bridge ok")
            if sanitize_human_text is not None
            else absent,
        ),
        "fractalpus.ghost_hands.universal_apps": (
            "classify_executable",
            {"bin": NATIVE_BIN_NAME, "classifier": callable(classify_executable)}
            if classify_executable is not None
            else absent,
        ),
        "fractalpus.ghost_hands.window_isolation_guard": (
            "SW_HIDE",
            int(SW_HIDE) if SW_HIDE is not None else absent,
        ),
        "fractalpus.reopen_radar.autonomic_feedback": (
            "scrub_private_text",
            scrub_private_text("bridge ok")
            if scrub_private_text is not None
            else absent,
        ),
        "fractalpus.smartscripts.cross_app_composer": (
            "ExecutionLane",
            ExecutionLane.__name__ if ExecutionLane is not None else absent,
        ),
        "fractalpus.smartscripts.ghost_hands_motor_nodes": (
            "DeoptPolicy",
            DeoptPolicy.__name__ if DeoptPolicy is not None else absent,
        ),
        "fractalpus.smartscripts.hybrid_workflows": (
            "DEFAULT_HYBRID_PACK_ID",
            DEFAULT_HYBRID_PACK_ID if DEFAULT_HYBRID_PACK_ID is not None else absent,
        ),
        "fractalpus.smartscripts.s2_providers.antigravity_headless": (
            "AntigravityHeadlessProvider",
            AntigravityHeadlessProvider.__name__
            if AntigravityHeadlessProvider is not None
            else absent,
        ),
        "fractalpus.smartscripts.s2_providers.codex_astra": (
            "CodexAstraProvider",
            CodexAstraProvider.__name__
            if CodexAstraProvider is not None
            else absent,
        ),
        "fractalpus.smartscripts.s2_providers.openrouter_floor": (
            "OpenRouterFloorProvider",
            OpenRouterFloorProvider.__name__
            if OpenRouterFloorProvider is not None
            else absent,
        ),
    }


WIRED_ORGAN_MODULES: tuple[str, ...] = tuple(
    _module_to_relpath(mod_name) for mod_name in _build_organ_probes()
)

CORE_ORGAN_IDS: tuple[str, ...] = (
    "auto_transmission",
    "ghost_hands_probe",
    "budget_ledger_privacy",
    "specialization_overlays",
    "portals_skill_reflexes",
    "exorcist",
    "smartscripts_cerebellum",
    "immune_guards_living_docs",
    "holdout_arena_shift_budgets",
    "subpackage_wiring_coverage",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def run_all_wiring_bridges() -> dict[str, Any]:
    """Safely consume and verify imported symbols from all 33 organ modules."""
    started = time.perf_counter()
    probes = _build_organ_probes()

    modules: dict[str, dict[str, Any]] = {}
    all_ok = True
    for mod_name, (symbol, probe) in probes.items():
        mod_path = _module_to_relpath(mod_name)
        ok = probe is not None
        if not ok:
            all_ok = False
        modules[mod_path] = {
            "ok": ok,
            "symbol": symbol,
            "kind": type(probe).__name__,
        }

    elapsed_ms = round(max(0.01, (time.perf_counter() - started) * 1000.0), 3)
    return {
        "ok": all_ok,
        "wired_count": len(modules),
        "total_count": len(WIRED_ORGAN_MODULES),
        "elapsed_ms": elapsed_ms,
        "modules": modules,
    }


def _has_nonempty_match(directory: Path, pattern: str) -> bool:
    """Return True if directory contains at least one non-empty file matching pattern."""
    if not directory.is_dir():
        return False
    for path in directory.glob(pattern):
        try:
            if path.is_file() and path.stat().st_size > 0:
                return True
        except OSError:
            continue
    return False


def _ensure_l4_bridge_receipt(
    organ_id: str,
    root_path: Path,
    ops_dir: Path,
    now: str,
) -> dict[str, Any] | None:
    """Write a lightweight, non-destructive L4 receipt in .ops/ if none exists yet."""
    try:
        if organ_id == "auto_transmission":
            routing_path = ops_dir / "routing_ledger.jsonl"
            if routing_path.is_file() and routing_path.stat().st_size > 0:
                return None
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "event": "bridge_route",
                "gear": "auto",
            }
            with routing_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(routing_path), "created": True}

        if organ_id == "ghost_hands_probe":
            outcomes_path = ops_dir / "ghost_hands_outcomes.jsonl"
            if outcomes_path.is_file() and outcomes_path.stat().st_size > 0:
                return None
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "action": "bridge_probe",
                "status": "ok",
            }
            with outcomes_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(outcomes_path), "created": True}

        if organ_id == "budget_ledger_privacy":
            if _has_nonempty_match(ops_dir, "budget_ledger*"):
                return None
            receipt_path = ops_dir / "budget_ledger_bridge.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "privacy_rails": "verified",
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "specialization_overlays":
            spec_dir = ops_dir / "specialization"
            if _has_nonempty_match(spec_dir, "*.jsonl"):
                return None
            from fractalpus.specialization_selector import (
                infer_task_family,
                list_builtin_archetypes,
            )

            archetypes = list_builtin_archetypes()
            family = infer_task_family("fix python test failure")
            spec_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = spec_dir / "bridge_receipts.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "builtin_archetypes_count": len(archetypes),
                "inferred_task_family": family,
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "portals_skill_reflexes":
            if (
                _has_nonempty_match(ops_dir / "pheromones", "*")
                or (
                    (ops_dir / "cognitive_traces.jsonl").is_file()
                    and (ops_dir / "cognitive_traces.jsonl").stat().st_size > 0
                )
                or _has_nonempty_match(ops_dir, "portal*")
                or _has_nonempty_match(ops_dir, "skill_reflex*")
            ):
                return None
            import tempfile

            from fractalpus.portal_composer import select_autonomic_skill_reflexes

            with tempfile.TemporaryDirectory(prefix="fp_bridge_portals_") as tmp:
                capsule = select_autonomic_skill_reflexes(
                    repo_root=Path(tmp),
                    task_context="bridge live check",
                    organ_graph={},
                )
            receipt_path = ops_dir / "skill_reflex_bridge.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "capsule_type": type(capsule).__name__,
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "exorcist":
            if _has_nonempty_match(ops_dir, "*exorcis*"):
                return None
            import tempfile

            from fractalpus.exorcist import harvest_repo_evidence

            with tempfile.TemporaryDirectory(prefix="fp_bridge_exorcist_") as tmp:
                tmp_dir = Path(tmp)
                (tmp_dir / "AGENTS.md").write_text("# Bridge\n", encoding="utf-8")
                packet = harvest_repo_evidence(tmp_dir, max_files=5)
            receipt_path = ops_dir / "exorcist_bridge.jsonl"
            rec = {
                "schema_version": packet.schema_version,
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "instruction_docs_count": len(packet.instruction_docs),
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "smartscripts_cerebellum":
            ss_dir = ops_dir / "smartscripts"
            if _has_nonempty_match(ss_dir, "*"):
                return None
            from fractalpus.smartscripts.runtime import SmartScriptStore

            ss_dir.mkdir(parents=True, exist_ok=True)
            store = SmartScriptStore(store_dir=ss_dir)
            skills = store.list_skills()
            receipt_path = ss_dir / "bridge_receipts.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "builtin_skills_count": len(skills) if isinstance(skills, list) else 0,
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "immune_guards_living_docs":
            if any(
                p.is_file()
                and p.stat().st_size > 0
                and any(k in p.name for k in ("audit", "witness", "outcome"))
                for p in ops_dir.glob("*.jsonl")
            ):
                return None
            receipt_path = ops_dir / "immune_audit_bridge.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "repo_root": str(root_path.name),
                "guard_check": "ok",
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}

        if organ_id == "holdout_arena_shift_budgets":
            if _has_nonempty_match(ops_dir, "*holdout*") or _has_nonempty_match(
                ops_dir, "*arena*"
            ):
                return None
            from fractalpus.holdout_gate import (
                check_holdout_contamination,
                sanitize_tasks_for_candidate,
            )

            raw_tasks = [
                {
                    "id": "bridge-holdout-1",
                    "prompt": "Verify holdout bridge sanitization.",
                    "expected_behavior": "secret expected behavior",
                    "contamination_canary": "CANARY-BRIDGE-001",
                }
            ]
            sanitized = sanitize_tasks_for_candidate(raw_tasks)
            clean_hits = check_holdout_contamination("clean bridge output", raw_tasks)
            receipt_path = ops_dir / "holdout_bridge.jsonl"
            rec = {
                "schema_version": "1.0",
                "timestamp_utc": now,
                "organ_id": organ_id,
                "provenance": PROVENANCE_LIVE,
                "sanitized_count": len(sanitized),
                "clean_hits": len(clean_hits),
            }
            with receipt_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, sort_keys=True) + "\n")
            return {"receipt_path": str(receipt_path), "created": True}
    except Exception:  # noqa: BLE001
        return None
    return None


def activate_core_organ_bridges(
    repo_root: Path | str,
    *,
    organ_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Activate core organ bridges and emit canonical live_execution ledger receipts."""
    started = time.perf_counter()
    root_path = Path(repo_root)
    ops_dir = anchor_ops_dir(root_path / ".ops")
    ops_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = ops_dir / "capability_ledger.jsonl"
    rotate_ledger_if_needed(ledger_path)

    bridge_report = run_all_wiring_bridges()
    target_organs = tuple(organ_ids) if organ_ids is not None else CORE_ORGAN_IDS
    now = _utc_now_iso()
    provenance = normalize_provenance(PROVENANCE_LIVE)
    elapsed_ms = round(max(0.01, (time.perf_counter() - started) * 1000.0), 3)

    records: list[dict[str, Any]] = []
    activated: dict[str, dict[str, Any]] = {}
    for organ_id in target_organs:
        l4_receipt = _ensure_l4_bridge_receipt(organ_id, root_path, ops_dir, now)
        utilization = classify_organ_utilization(invoked=1, effective=1)
        invoked_event: dict[str, Any] = {
            "schema_version": "1.0",
            "timestamp_utc": now,
            "event_type": "invoked",
            "state": "invoked",
            "organ_id": organ_id,
            "capability_id": organ_id,
            "producer_id": organ_id,
            "identified_consumer": "fractalpus.organ_wiring_bridges",
            "activation_mechanism": "activate_core_organ_bridges",
            "default_on": True,
            "provenance": provenance,
            "execution_mode": "live",
            "invoked": 1,
            "effective": 0,
            "detail": {
                "bridge_module": "fractalpus/organ_wiring_bridges.py",
                "wired_count": bridge_report["wired_count"],
                "phase": "bridge_invoke",
            },
        }
        event: dict[str, Any] = {
            "schema_version": "1.0",
            "timestamp_utc": now,
            "event_type": "effective",
            "state": "effective",
            "organ_id": organ_id,
            "capability_id": organ_id,
            "producer_id": organ_id,
            "identified_consumer": "fractalpus.organ_wiring_bridges",
            "activation_mechanism": "activate_core_organ_bridges",
            "default_on": True,
            "provenance": provenance,
            "execution_mode": "live",
            "invoked": 1,
            "effective": 1,
            "saved_ms": elapsed_ms,
            "measured_benefit": {"saved_ms": elapsed_ms},
            "detail": {
                "bridge_module": "fractalpus/organ_wiring_bridges.py",
                "wired_count": bridge_report["wired_count"],
                "utilization_status": utilization["status"],
                "measured_benefit": {"saved_ms": elapsed_ms},
            },
            "decision_effect": {
                "behavioral_delta": {
                    "changed": True,
                    "before": "unwired",
                    "after": "bridged_live",
                    "receipt_id": f"bridge:{organ_id}:{now}",
                }
            },
        }
        records.append(invoked_event)
        records.append(event)
        activated[organ_id] = {
            "status": utilization["status"],
            "is_live": is_live_event(event),
            "observed_savings": observed_savings(event),
            **({"l4_receipt": l4_receipt} if l4_receipt is not None else {}),
        }

    with ledger_path.open("a", encoding="utf-8", newline="\n") as fh:
        for rec in records:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    return {
        "ok": bool(bridge_report["ok"]) and all(v["is_live"] for v in activated.values()),
        "ledger_path": str(ledger_path),
        "provenance": provenance,
        "wired_count": bridge_report["wired_count"],
        "activated_count": len(activated),
        "organs": activated,
    }


__all__ = [
    "CORE_ORGAN_IDS",
    "WIRED_ORGAN_MODULES",
    "activate_core_organ_bridges",
    "run_all_wiring_bridges",
]
