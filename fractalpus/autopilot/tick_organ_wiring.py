"""Autopilot Tick Organ Wiring.

Wires three core live organs into a single crash-safe Autopilot tick:
1. ``hud_refresh`` — refreshes live HUD receipts via
   ``refresh_live_hud_receipts(...)`` and verifies ``unavailable_count == 0``.
2. ``smartscript_auto_heal`` — detects and auto-heals degraded SmartScripts
   via ``detect_degraded_smartscripts`` / ``auto_heal_degraded_smartscripts``.
3. ``s2_floor_arbitrage`` — probes live OS RAM & CPU headroom, computes
   adaptive concurrency via ``AdaptiveConcurrencyGovernor``, and dispatches
   workloads through ``S2FloorArbitrageActivator``.

Honors:
- Wheel-safe ``fractalpus.*`` and stdlib imports only (zero ``scripts.*``).
- Zero invented concurrency caps (computed dynamically from OS headroom).
- Honesty Ladder provenance (``live`` / ``live_verified`` only when both
  ``live=True`` and an explicit ``executor`` is supplied).
- Atomic receipt persistence via ``atomic_write_json`` + compact JSONL history.
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.autopilot.shift_staleness_watchdog import (
    DEFAULT_DEBOUNCE_SECONDS as DEFAULT_STALENESS_DEBOUNCE_SECONDS,
)
from fractalpus.autopilot.shift_staleness_watchdog import run_shift_staleness_watchdog
from fractalpus.ci.autonomous_ci_healer import run_ci_self_heal_tick
from fractalpus.federation_v2.cross_repo_compounding_hub import CrossRepoCompoundingHub
from fractalpus.release_train.micro_release_cadence import (
    run_micro_release_cadence_tick,
)
from fractalpus.routing.s2_floor_arbitrage import (
    AdaptiveConcurrencyGovernor,
    HeadroomSnapshot,
    S2FloorArbitrageActivator,
)
from fractalpus.rsi.autonomous_loop_state import (
    DEFAULT_LOOP_STATE_REL_PATH,
    RSILoopPhase,
    advance_loop_state,
    load_loop_state,
    save_loop_state_cas,
)
from fractalpus.smartscripts.deopt_auto_healer import (
    ShadowChecker,
    auto_heal_degraded_smartscripts,
    detect_degraded_smartscripts,
)
from fractalpus.smartscripts.fleet_pack_healer import (
    run_autopilot_smartscript_heal_tick,
)
from fractalpus.vitals.live_hud_receipt_generator import (
    atomic_write_json,
    probe_cpu_headroom,
    probe_ram_headroom,
    refresh_live_hud_receipts,
)

SCHEMA_VERSION = "1.0"
DEFAULT_RECEIPT_REL = Path(".ops") / "autopilot_tick_organ_wiring_receipt.json"
DEFAULT_HISTORY_REL = Path(".ops") / "autopilot_tick_organ_wiring_history.jsonl"

RSI_PHASE_SEQUENCE: tuple[str, ...] = (
    RSILoopPhase.OBSERVE,
    RSILoopPhase.DIAGNOSE,
    RSILoopPhase.DISPATCH,
    RSILoopPhase.CI_VERIFY,
    RSILoopPhase.AUTO_RELEASE,
    RSILoopPhase.CANARY_HOTSWAP,
    RSILoopPhase.DELTA_MEASURE,
    RSILoopPhase.AUTO_RETIRE,
)


def _next_rsi_phase(current_phase: str) -> str:
    """Return the next canonical RSI loop phase in the autonomous flywheel cycle."""
    if current_phase == RSILoopPhase.QUARANTINE:
        return RSILoopPhase.QUARANTINE
    try:
        idx = RSI_PHASE_SEQUENCE.index(current_phase)
    except ValueError:
        return RSILoopPhase.OBSERVE
    return RSI_PHASE_SEQUENCE[(idx + 1) % len(RSI_PHASE_SEQUENCE)]


def advance_rsi_flywheel_nonblocking(
    repo_root: Path | str,
    *,
    loop_state_path: Path | str | None = None,
    cycle_id: str | None = None,
    detail: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Advance ``RSILoopStateV1`` by one phase non-blockingly and fail-open."""
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve()
    target = (
        Path(loop_state_path)
        if loop_state_path is not None
        else resolved_root / DEFAULT_LOOP_STATE_REL_PATH
    )
    try:
        state, quarantine_receipt = load_loop_state(target)
        prev_phase = state.phase
        if prev_phase == RSILoopPhase.QUARANTINE:
            if not target.exists():
                state = save_loop_state_cas(state, target, expected_generation=state.generation)
            return {
                "ok": True,
                "state_path": str(target),
                "from_phase": prev_phase,
                "to_phase": state.phase,
                "phase": state.phase,
                "generation": int(state.generation),
                "cycle_id": state.cycle_id,
                "quarantined_corrupt": quarantine_receipt is not None,
                "skipped_quarantined": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

        next_phase = _next_rsi_phase(prev_phase)
        next_state = advance_loop_state(
            target,
            next_phase=next_phase,
            cycle_id=cycle_id,
            detail=detail,
        )
        return {
            "ok": True,
            "state_path": str(target),
            "from_phase": prev_phase,
            "to_phase": next_state.phase,
            "phase": next_state.phase,
            "generation": int(next_state.generation),
            "cycle_id": next_state.cycle_id,
            "quarantined_corrupt": quarantine_receipt is not None,
            "skipped_quarantined": False,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except Exception as exc:  # noqa: BLE001 — fail-open organ phase
        return {
            "ok": False,
            "state_path": str(target),
            "from_phase": None,
            "to_phase": None,
            "phase": None,
            "generation": None,
            "cycle_id": str(cycle_id or ""),
            "error": f"{type(exc).__name__}: {exc}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }


def sync_cross_repo_smartscripts_nonblocking(
    repo_root: Path | str,
    *,
    federation_hub_dir: Path | str | None = None,
    signing_key: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run sanitized cross-repo SmartScripts hub sync non-blockingly and fail-open."""
    t0 = time.perf_counter()
    resolved_root = Path(repo_root).resolve()
    try:
        hub = CrossRepoCompoundingHub(hub_dir=federation_hub_dir)
        enrolled = hub.is_repo_enrolled(resolved_root)
        if not enrolled and not dry_run:
            hub.enroll_repo(resolved_root)
            enrolled = True

        if dry_run or not enrolled or not hub.capsules_dir.is_dir():
            return {
                "ok": True,
                "hub_dir": str(hub.hub_dir),
                "enrolled": enrolled,
                "imported_count": 0,
                "skipped_duplicate_count": 0,
                "rejected_tampered_count": 0,
                "rejected_violations_count": 0,
                "total_scanned": 0,
                "dry_run": bool(dry_run),
                "skipped_fast_path": True,
                "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
            }

        report = hub.import_smartscript_capsules(
            resolved_root,
            signing_key=signing_key,
            require_enrolled=True,
        )
        return {
            "ok": bool(report.ok),
            "hub_dir": str(hub.hub_dir),
            "enrolled": enrolled,
            "imported_count": len(report.imported),
            "skipped_duplicate_count": len(report.skipped_duplicate),
            "rejected_tampered_count": len(report.rejected_tampered),
            "rejected_violations_count": len(report.rejected_violations),
            "total_scanned": int(report.total_scanned),
            "dry_run": False,
            "skipped_fast_path": False,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }
    except Exception as exc:  # noqa: BLE001 — fail-open organ phase
        return {
            "ok": False,
            "hub_dir": str(federation_hub_dir or ""),
            "enrolled": False,
            "imported_count": 0,
            "skipped_duplicate_count": 0,
            "rejected_tampered_count": 0,
            "rejected_violations_count": 0,
            "total_scanned": 0,
            "dry_run": bool(dry_run),
            "error": f"{type(exc).__name__}: {exc}",
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        }


def _utc_now(now_utc: datetime | None = None) -> datetime:
    if now_utc is None:
        return datetime.now(timezone.utc)
    if now_utc.tzinfo is None:
        return now_utc.replace(tzinfo=timezone.utc)
    return now_utc.astimezone(timezone.utc)


def _strict_nonneg_int(value: Any, *, default: int = -1) -> int:
    """Parse a strict non-negative integer, rejecting bools and non-finite floats."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value if value >= 0 else default
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            return default
        parsed = int(value)
        return parsed if parsed >= 0 else default
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return default
        try:
            parsed = int(stripped)
        except ValueError:
            return default
        return parsed if parsed >= 0 else default
    return default


def _compute_cpu_idle_pct(cpu_probe: Mapping[str, Any]) -> float:
    """Derive an approximate CPU idle percentage from live OS load telemetry."""
    raw_cores = cpu_probe.get("logical_cores")
    parsed_cores = _strict_nonneg_int(raw_cores, default=1)
    cores = max(1, parsed_cores)
    load_1m = cpu_probe.get("load_avg_1m")
    if load_1m is None or isinstance(load_1m, bool):
        return 80.0
    try:
        load_val = float(load_1m)
    except (TypeError, ValueError):
        return 80.0
    if not math.isfinite(load_val) or load_val < 0.0:
        return 80.0
    busy_pct = (load_val / float(cores)) * 100.0
    if not math.isfinite(busy_pct):
        return 80.0
    idle = 100.0 - busy_pct
    if idle < 0.0:
        return 0.0
    if idle > 100.0:
        return 100.0
    return round(idle, 2)


def _build_live_headroom_snapshot() -> tuple[HeadroomSnapshot, dict[str, Any]]:
    """Probe live OS RAM/CPU headroom and construct a ``HeadroomSnapshot``."""
    ram_probe = probe_ram_headroom()
    cpu_probe = probe_cpu_headroom()
    avail_raw = ram_probe.get("available_mb")
    if avail_raw is None or isinstance(avail_raw, bool):
        available_ram_mb = 4096.0
    else:
        try:
            parsed_ram = float(avail_raw)
        except (TypeError, ValueError):
            available_ram_mb = 4096.0
        else:
            available_ram_mb = (
                parsed_ram if math.isfinite(parsed_ram) and parsed_ram > 0.0 else 4096.0
            )
    cpu_idle_pct = _compute_cpu_idle_pct(cpu_probe)
    snapshot = HeadroomSnapshot(
        available_ram_mb=available_ram_mb,
        cpu_idle_pct=cpu_idle_pct,
    )
    details: dict[str, Any] = {
        "ram": dict(ram_probe),
        "cpu": dict(cpu_probe),
        "logical_cores": max(1, _strict_nonneg_int(cpu_probe.get("logical_cores"), default=1)),
        "available_ram_mb": snapshot.available_ram_mb,
        "cpu_idle_pct": snapshot.cpu_idle_pct,
        "ram_per_dispatch_mb": snapshot.ram_per_dispatch_mb,
    }
    return snapshot, details


def _normalize_workload(item: TickWorkload | Mapping[str, Any]) -> TickWorkload:
    if isinstance(item, TickWorkload):
        return item
    if isinstance(item, Mapping):
        workload = str(item.get("workload") or "").strip()
        prompt = str(item.get("prompt") or "")
        meta_raw = item.get("metadata")
        metadata = dict(meta_raw) if isinstance(meta_raw, Mapping) else {}
        return TickWorkload(workload=workload, prompt=prompt, metadata=metadata)
    raise TypeError(f"Unsupported workload entry type: {type(item).__name__}")


def _append_history_line(path: Path, summary: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(dict(summary), sort_keys=True, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
    return target


@dataclass(frozen=True)
class TickWorkload:
    """Workload descriptor dispatched during the ``s2_floor_arbitrage`` phase."""

    workload: str
    prompt: str
    metadata: dict[str, Any] = field(default_factory=dict)


class AutopilotTickOrganWiring:
    """Executes one Autopilot tick across HUD refresh, SmartScript heal, and S2 arbitrage."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        worktree: Path | str | None = None,
        smartscript_store_dir: Path | str | None = None,
        receipt_path: Path | str | None = None,
        history_path: Path | str | None = None,
        s2_cache_dir: Path | str | None = None,
        s2_receipts_path: Path | str | None = None,
        s2_model_slug: str | None = None,
        governor: AdaptiveConcurrencyGovernor | None = None,
        rsi_loop_state_path: Path | str | None = None,
        federation_hub_dir: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.worktree = Path(worktree).resolve() if worktree is not None else self.repo_root
        self.smartscript_store_dir = (
            Path(smartscript_store_dir)
            if smartscript_store_dir is not None
            else self.repo_root / ".ops" / "smartscripts"
        )
        self.receipt_path = (
            Path(receipt_path)
            if receipt_path is not None
            else self.repo_root / DEFAULT_RECEIPT_REL
        )
        self.history_path = (
            Path(history_path)
            if history_path is not None
            else self.repo_root / DEFAULT_HISTORY_REL
        )
        self.s2_cache_dir = Path(s2_cache_dir) if s2_cache_dir is not None else None
        self.s2_receipts_path = Path(s2_receipts_path) if s2_receipts_path is not None else None
        self.s2_model_slug = s2_model_slug
        self.governor = governor or AdaptiveConcurrencyGovernor()
        self.rsi_loop_state_path = (
            Path(rsi_loop_state_path)
            if rsi_loop_state_path is not None
            else self.repo_root / DEFAULT_LOOP_STATE_REL_PATH
        )
        self.federation_hub_dir = (
            Path(federation_hub_dir) if federation_hub_dir is not None else None
        )

    def run_tick(
        self,
        *,
        workloads: Sequence[TickWorkload | Mapping[str, Any]] | None = None,
        gpu_preference: str | None = None,
        nvidia_smi_runner: Callable[..., Any] | None = None,
        dry_run: bool = False,
        shadow_checker: ShadowChecker | None = None,
        executor: Callable[..., Any] | None = None,
        live: bool = False,
        now_utc: datetime | None = None,
        ci_pending_failures: Sequence[Mapping[str, Any]] | None = None,
        ci_command_runner: Callable[..., Any] | None = None,
        ci_shadow_verifier: Callable[..., Any] | None = None,
        rsi_cycle_id: str | None = None,
        federation_hub_dir: Path | str | None = None,
        federation_signing_key: str | None = None,
        release_ms: float | None = None,
        staleness_shifts: Sequence[Mapping[str, Any]] | None = None,
        staleness_directory_path: Path | str | None = None,
        staleness_inbox_enqueuer: Callable[[str, dict[str, Any]], Any] | None = None,
        staleness_state_path: Path | str | None = None,
        staleness_debounce_seconds: float = DEFAULT_STALENESS_DEBOUNCE_SECONDS,
        release_cadence_branch: str | None = None,
        release_cadence_ci_provider: Callable[..., Any] | None = None,
        release_cadence_auto_trigger: Callable[..., Any] | None = None,
        release_cadence_alert_emitter: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Run all 3 wired organ phases, persist receipts atomically, and return the receipt."""
        now = _utc_now(now_utc)
        tick_start = time.perf_counter()
        is_live = bool(live and executor is not None)
        execution_mode = "live" if is_live else "unit_local"
        verification_tier = "live_verified" if is_live else "unit_verified"

        # Phase 1: HUD refresh
        p1_start = time.perf_counter()
        hud_result = refresh_live_hud_receipts(
            self.repo_root,
            gpu_preference=gpu_preference,
            nvidia_smi_runner=nvidia_smi_runner,
            ensure_ledgers=True,
            now_utc=now,
        )
        hud_latency_ms = round((time.perf_counter() - p1_start) * 1000.0, 3)
        hud_unavailable_count = _strict_nonneg_int(hud_result.get("unavailable_count"), default=-1)
        hud_phase: dict[str, Any] = {
            **hud_result,
            "ok": hud_unavailable_count == 0,
            "unavailable_count": hud_unavailable_count,
            "latency_ms": hud_latency_ms,
        }

        # Phase 2: SmartScript auto-heal
        p2_start = time.perf_counter()
        store_dir = self.smartscript_store_dir
        if store_dir.is_dir():
            detected_skills = detect_degraded_smartscripts(store_dir)
            outcomes = auto_heal_degraded_smartscripts(
                store_dir=store_dir,
                worktree=self.worktree,
                repo_root=self.repo_root,
                dry_run=dry_run,
                shadow_checker=shadow_checker,
            )
            fleet_heal_summary = run_autopilot_smartscript_heal_tick(
                self.repo_root,
                worktrees=[self.worktree],
                store_dir=store_dir,
                dry_run=dry_run,
            )
        else:
            detected_skills = []
            outcomes = []
            fleet_heal_summary = {
                "ok": True,
                "skipped_fast_path": True,
                "crystallized_ci_skills": [],
            }
        heal_latency_ms = round((time.perf_counter() - p2_start) * 1000.0, 3)
        healed_count = sum(1 for o in outcomes if o.healed)
        promoted_count = sum(1 for o in outcomes if o.promoted)
        rejected_count = sum(1 for o in outcomes if str(o.status).startswith("rejected"))
        heal_phase: dict[str, Any] = {
            "store_dir": str(store_dir),
            "detected_count": len(detected_skills),
            "detected_skills": list(detected_skills),
            "healed_count": healed_count,
            "promoted_count": promoted_count,
            "rejected_count": rejected_count,
            "dry_run": bool(dry_run),
            "outcomes": [o.to_dict() for o in outcomes],
            "fleet_heal": fleet_heal_summary,
            "latency_ms": heal_latency_ms,
        }

        # Phase 3: S2 :floor arbitrage
        p3_start = time.perf_counter()
        activator = S2FloorArbitrageActivator(
            repo_root=self.repo_root,
            cache_dir=self.s2_cache_dir,
            receipts_path=self.s2_receipts_path,
            model_slug=self.s2_model_slug,
            governor=self.governor,
        )
        headroom, headroom_details = _build_live_headroom_snapshot()
        recommended_concurrency = self.governor.recommended_concurrency(headroom)

        if workloads:
            normalized_workloads = [_normalize_workload(w) for w in workloads]
        else:
            summary_prompt = (
                f"hud_ok={hud_phase['ok']} "
                f"hud_unavailable={hud_unavailable_count} "
                f"smartscripts_detected={heal_phase['detected_count']} "
                f"smartscripts_healed={healed_count} "
                f"smartscripts_promoted={promoted_count} "
                f"smartscripts_rejected={rejected_count}"
            )
            normalized_workloads = [
                TickWorkload(
                    workload="log_compression",
                    prompt=summary_prompt,
                    metadata={"source": "autopilot_tick_organ_wiring"},
                )
            ]

        dispatches: list[dict[str, Any]] = []
        for item in normalized_workloads:
            result = activator.dispatch(
                item.workload,
                item.prompt,
                executor=executor,
                metadata=item.metadata,
                headroom=headroom,
                live=is_live,
            )
            dispatches.append(result)
        s2_latency_ms = round((time.perf_counter() - p3_start) * 1000.0, 3)
        s2_phase: dict[str, Any] = {
            "dispatches": dispatches,
            "scorecard": activator.scorecard(),
            "recommended_concurrency": recommended_concurrency,
            "headroom": headroom_details,
            "latency_ms": s2_latency_ms,
        }

        # Phase 4: Autonomous CI self-heal & SmartScript crystallization (fail-open)
        p4_start = time.perf_counter()
        try:
            ci_raw = run_ci_self_heal_tick(
                self.repo_root,
                store_dir=self.smartscript_store_dir,
                pending_failures=ci_pending_failures,
                activator=activator,
                executor=executor,
                command_runner=ci_command_runner,
                shadow_verifier=ci_shadow_verifier,
                live=is_live,
                dry_run=dry_run,
            )
            if hasattr(ci_raw, "to_dict"):
                ci_phase: dict[str, Any] = dict(ci_raw.to_dict())
            elif isinstance(ci_raw, Mapping):
                ci_phase = dict(ci_raw)
            else:
                ci_phase = {"result": ci_raw}
        except Exception as exc:  # noqa: BLE001 — fail-open organ phase
            ci_phase = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "processed_count": 0,
                "crystallized_count": 0,
            }
        ci_phase["latency_ms"] = round((time.perf_counter() - p4_start) * 1000.0, 3)

        # Phase 5: Non-blocking RSI flywheel state advancement (fail-open)
        rsi_phase = advance_rsi_flywheel_nonblocking(
            self.repo_root,
            loop_state_path=self.rsi_loop_state_path,
            cycle_id=rsi_cycle_id,
            detail={
                "source": "autopilot_tick_organ_wiring",
                "hud_ok": bool(hud_phase["ok"]),
                "ci_processed": int(ci_phase.get("processed_count", 0) or 0),
            },
        )

        # Phase 6: Non-blocking sanitized cross-repo SmartScripts hub sync (fail-open)
        resolved_fed_hub = (
            federation_hub_dir if federation_hub_dir is not None else self.federation_hub_dir
        )
        cross_repo_sync_phase = sync_cross_repo_smartscripts_nonblocking(
            self.repo_root,
            federation_hub_dir=resolved_fed_hub,
            signing_key=federation_signing_key,
            dry_run=dry_run,
        )

        # Phase 7: Non-blocking L0/L1 shift-staleness watchdog (fail-open)
        p7_start = time.perf_counter()
        try:
            staleness_phase = run_shift_staleness_watchdog(
                self.repo_root,
                shifts=staleness_shifts,
                directory_path=staleness_directory_path,
                inbox_enqueuer=staleness_inbox_enqueuer,
                state_path=staleness_state_path,
                now_utc=now,
                debounce_seconds=staleness_debounce_seconds,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open organ phase
            staleness_phase = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "scanned_count": 0,
                "eligible_l0_l1_count": 0,
                "stale_count": 0,
                "alerted_count": 0,
                "escalated_count": 0,
                "suppressed_debounce_count": 0,
                "alerts": [],
            }
        staleness_phase["latency_ms"] = round((time.perf_counter() - p7_start) * 1000.0, 3)

        # Phase 8: Non-blocking continuous micro-release cadence check (fail-open)
        p8_start = time.perf_counter()
        try:
            release_cadence_phase = run_micro_release_cadence_tick(
                self.repo_root,
                branch=release_cadence_branch,
                ci_provider=release_cadence_ci_provider,
                auto_trigger=release_cadence_auto_trigger,
                alert_emitter=release_cadence_alert_emitter,
                now_utc=now,
            )
        except Exception as exc:  # noqa: BLE001 — fail-open organ phase
            release_cadence_phase = {
                "ok": False,
                "due": False,
                "reason": "cadence_tick_error",
                "error": f"{type(exc).__name__}: {exc}",
                "alert_emitted": False,
                "triggered": False,
                "deduplicated": False,
            }
        release_cadence_phase["latency_ms"] = round((time.perf_counter() - p8_start) * 1000.0, 3)

        total_latency_ms = round((time.perf_counter() - tick_start) * 1000.0, 3)
        hud_ms = float(hud_latency_ms or 0.0)
        smartscript_ms = float(heal_latency_ms or 0.0)
        ci_ms = float(ci_phase.get("latency_ms") or 0.0)
        if release_ms is None:
            resolved_release_ms = 0.0
        else:
            if isinstance(release_ms, bool):
                raise ValueError("release_ms must be a finite non-negative number, not bool")
            resolved_release_ms = float(release_ms)
            if not math.isfinite(resolved_release_ms) or resolved_release_ms < 0.0:
                raise ValueError(
                    f"release_ms must be a finite non-negative number, got {release_ms!r}"
                )
        proprioception_timings: dict[str, float] = {
            "hud_ms": hud_ms,
            "smartscript_ms": smartscript_ms,
            "ci_ms": ci_ms,
            "release_ms": resolved_release_ms,
            "s2_ms": float(s2_latency_ms or 0.0),
            "rsi_flywheel_ms": float(rsi_phase.get("latency_ms") or 0.0),
            "cross_repo_sync_ms": float(cross_repo_sync_phase.get("latency_ms") or 0.0),
            "shift_staleness_watchdog_ms": float(staleness_phase.get("latency_ms") or 0.0),
            "release_cadence_ms": float(release_cadence_phase.get("latency_ms") or 0.0),
            "total_ms": float(total_latency_ms or 0.0),
        }

        receipt: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "repo_root": str(self.repo_root),
            "execution_mode": execution_mode,
            "verification_tier": verification_tier,
            "ok": bool(hud_phase["ok"]),
            "latency_ms": total_latency_ms,
            "hud_ms": hud_ms,
            "smartscript_ms": smartscript_ms,
            "ci_ms": ci_ms,
            "release_ms": resolved_release_ms,
            "proprioception_timings": proprioception_timings,
            "receipt_path": str(self.receipt_path),
            "history_path": str(self.history_path),
            "hud_refresh": hud_phase,
            "smartscript_auto_heal": heal_phase,
            "s2_floor_arbitrage": s2_phase,
            "ci_self_heal_crystallization": ci_phase,
            "rsi_flywheel": rsi_phase,
            "cross_repo_smartscript_sync": cross_repo_sync_phase,
            "shift_staleness_watchdog": staleness_phase,
            "release_cadence": release_cadence_phase,
            "phases": {
                "hud_refresh": hud_phase,
                "smartscript_auto_heal": heal_phase,
                "s2_floor_arbitrage": s2_phase,
                "ci_self_heal_crystallization": ci_phase,
                "rsi_flywheel": rsi_phase,
                "cross_repo_smartscript_sync": cross_repo_sync_phase,
                "shift_staleness_watchdog": staleness_phase,
                "release_cadence": release_cadence_phase,
            },
        }

        atomic_write_json(self.receipt_path, receipt)
        history_summary: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "generated_utc": now.isoformat(),
            "execution_mode": execution_mode,
            "verification_tier": verification_tier,
            "ok": receipt["ok"],
            "latency_ms": total_latency_ms,
            "hud_ms": hud_ms,
            "smartscript_ms": smartscript_ms,
            "ci_ms": ci_ms,
            "release_ms": resolved_release_ms,
            "hud_unavailable_count": hud_unavailable_count,
            "smartscript_detected_count": heal_phase["detected_count"],
            "smartscript_healed_count": healed_count,
            "s2_dispatch_count": len(dispatches),
            "recommended_concurrency": recommended_concurrency,
            "ci_self_heal_processed_count": int(ci_phase.get("processed_count", 0) or 0),
            "ci_self_heal_crystallized_count": int(ci_phase.get("crystallized_count", 0) or 0),
            "rsi_phase": rsi_phase.get("phase"),
            "rsi_generation": rsi_phase.get("generation"),
            "cross_repo_imported_count": int(cross_repo_sync_phase.get("imported_count", 0) or 0),
            "shift_staleness_stale_count": int(staleness_phase.get("stale_count", 0) or 0),
            "shift_staleness_alerted_count": int(staleness_phase.get("alerted_count", 0) or 0),
            "release_cadence_due": bool(release_cadence_phase.get("due", False)),
            "release_cadence_reason": str(release_cadence_phase.get("reason") or ""),
            "release_cadence_triggered": bool(release_cadence_phase.get("triggered", False)),
        }
        _append_history_line(self.history_path, history_summary)
        return receipt


def run_autopilot_tick_wiring(repo_root: Path | str, **kwargs: Any) -> dict[str, Any]:
    """Convenience wrapper to instantiate ``AutopilotTickOrganWiring`` and run one tick."""
    init_keys = {
        "worktree",
        "smartscript_store_dir",
        "receipt_path",
        "history_path",
        "s2_cache_dir",
        "s2_receipts_path",
        "s2_model_slug",
        "governor",
        "rsi_loop_state_path",
        "federation_hub_dir",
    }
    if "store_dir" in kwargs and "smartscript_store_dir" not in kwargs:
        kwargs = {**kwargs, "smartscript_store_dir": kwargs.pop("store_dir")}
    elif "store_dir" in kwargs:
        kwargs = {k: v for k, v in kwargs.items() if k != "store_dir"}
    init_kwargs = {k: v for k, v in kwargs.items() if k in init_keys}
    run_kwargs = {k: v for k, v in kwargs.items() if k not in init_keys}
    wiring = AutopilotTickOrganWiring(repo_root, **init_kwargs)
    return wiring.run_tick(**run_kwargs)


def read_last_tick_receipt(
    repo_root: Path | str,
    *,
    receipt_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Read and parse the last persisted tick receipt JSON, or return ``None``."""
    target = (
        Path(receipt_path)
        if receipt_path is not None
        else Path(repo_root).resolve() / DEFAULT_RECEIPT_REL
    )
    if not target.is_file():
        return None
    try:
        parsed = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def verify_tick_wiring(repo_root: Path | str, **kwargs: Any) -> dict[str, Any]:
    """Execute one tick and validate HUD health and atomic receipt persistence."""
    receipt = run_autopilot_tick_wiring(repo_root, **kwargs)
    hud_phase = receipt.get("phases", {}).get("hud_refresh", {})
    if not isinstance(hud_phase, Mapping):
        hud_unavailable_count = -1
    else:
        hud_unavailable_count = _strict_nonneg_int(hud_phase.get("unavailable_count"), default=-1)
    hud_ok = hud_unavailable_count == 0

    receipt_path = Path(str(receipt.get("receipt_path") or ""))
    receipt_exists = receipt_path.is_file()
    receipt_valid_json = False
    if receipt_exists:
        try:
            loaded = json.loads(receipt_path.read_text(encoding="utf-8"))
            receipt_valid_json = isinstance(loaded, dict)
        except (OSError, ValueError):
            receipt_valid_json = False

    ok = bool(hud_ok and receipt_exists and receipt_valid_json)
    return {
        "ok": ok,
        "hud_ok": hud_ok,
        "hud_unavailable_count": hud_unavailable_count,
        "receipt_path": str(receipt_path),
        "receipt_exists": receipt_exists,
        "receipt_valid_json": receipt_valid_json,
        "receipt": receipt,
    }


__all__ = [
    "DEFAULT_HISTORY_REL",
    "DEFAULT_RECEIPT_REL",
    "RSI_PHASE_SEQUENCE",
    "SCHEMA_VERSION",
    "AutopilotTickOrganWiring",
    "TickWorkload",
    "advance_rsi_flywheel_nonblocking",
    "read_last_tick_receipt",
    "run_autopilot_tick_wiring",
    "sync_cross_repo_smartscripts_nonblocking",
    "verify_tick_wiring",
]
