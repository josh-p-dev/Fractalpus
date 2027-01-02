"""Unified Ghost Hands multi-agent orchestrator.

Wires all 7 sibling core modules into one app-agnostic runtime:
- ``seat_runtime``: isolated OS display seats & live system headroom probing
- ``perception``: pure-stdlib PNG codec, read-only AX, SoM & pixel deltas
- ``world_state``: shared Gear-0 UI discovery fabric (SQLite WAL + memory)
- ``closed_loop_agent``: 3-Gear adaptive vision loop with hard-wall gating
- ``browser_farm``: isolated browser profiles with hardware-only actuation
- ``mosaic_recorder``: multi-seat mosaic video/frame recording with privacy rail
- ``safety_walls``: 5 Immutable Hard Walls, Tier A/B policy, purity & privacy

Multi-agent parallelism is governed strictly by live OS CPU/RAM/GPU headroom
with zero static/invented seat, tab, or worker caps.
"""

from __future__ import annotations

import concurrent.futures
import importlib
import math
import os
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fractalpus.ghost_hands import (
        browser_farm,
        closed_loop_agent,
        mosaic_recorder,
        multi_seat_spine,
        orchestrator_determinism_verifier,
        safety_walls,
        seat_runtime,
    )

__all__ = [
    "GhostHandsOrchestrator",
    "OrchestratorConfig",
    "OrchestratorRunReport",
    "compute_headroom_budget",
    "dispatch_orchestrator",
    "run_multi_agent_task",
    "status",
]

_LAZY_SIBLING_MODULES: frozenset[str] = frozenset(
    {
        "browser_farm",
        "closed_loop_agent",
        "mosaic_recorder",
        "multi_seat_spine",
        "orchestrator_determinism_verifier",
        "perception",
        "safety_walls",
        "seat_runtime",
        "world_state",
    }
)
_LAZY_VERIFIER_CONSTANTS: dict[str, str] = {
    "_FORBIDDEN_HOLLOWING_ACTIONS": "FORBIDDEN_HOLLOWING_ACTIONS",
    "_FORBIDDEN_HOLLOWING_FLAGS": "FORBIDDEN_HOLLOWING_FLAGS",
    "_HOLLOWING_MODE_KEYS": "HOLLOWING_MODE_KEYS",
}


def _gh_mod(name: str) -> Any:
    """Resolve a sibling ghost_hands module lazily, honoring monkeypatches on this module."""
    existing = globals().get(name)
    if existing is not None:
        return existing
    mod = importlib.import_module(f"fractalpus.ghost_hands.{name}")
    globals()[name] = mod
    return mod


def __getattr__(name: str) -> Any:
    if name in _LAZY_SIBLING_MODULES:
        return _gh_mod(name)
    if name in _LAZY_VERIFIER_CONSTANTS:
        val = getattr(_gh_mod("orchestrator_determinism_verifier"), _LAZY_VERIFIER_CONSTANTS[name])
        globals()[name] = val
        return val
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(
        set(globals()) | set(__all__) | _LAZY_SIBLING_MODULES | set(_LAZY_VERIFIER_CONSTANTS)
    )


def _check_canon_law1_hardware_action(
    action_type: str,
    metadata: Mapping[str, Any],
    *,
    step_index: int = 0,
    intent: str = "",
    target: str = "",
    surface: str = "desktop",
) -> str | None:
    """Return a refusal reason if a task requests a forbidden hollowing shortcut."""
    verifier = _gh_mod("orchestrator_determinism_verifier")
    step = verifier.OrchestratorStepRecord(
        step_index=step_index,
        seat_id="",
        agent_id="",
        action_type=action_type,
        intent=intent,
        target=target,
        surface=surface,
        metadata=metadata,
    )
    violations = verifier.detect_step_bypass_violations(step)
    if violations:
        return violations[0].message
    return None


def _require_finite_number(value: Any, name: str, *, positive: bool = False) -> float:
    """Validate that ``value`` is a finite int/float (never bool, NaN, or Inf)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a finite number, got {type(value).__name__}")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if positive and num <= 0.0:
        raise ValueError(f"{name} must be > 0, got {num!r}")
    if not positive and num < 0.0:
        raise ValueError(f"{name} must be >= 0, got {num!r}")
    return num


@dataclass(frozen=True)
class OrchestratorConfig:
    """Configuration for :class:`GhostHandsOrchestrator`."""

    repo_root: str = "."
    surface_kind: str = "native_windows_virtual_desktop"
    world_state_storage_dir: str | None = None
    world_state_db_path: str | None = None
    consent_state_path: str | None = None
    allowlisted_origins: tuple[str, ...] = ()
    extra_local_hosts: tuple[str, ...] = ()
    capture_output_dir: str | None = None
    enable_mosaic_recording: bool = False
    ram_per_agent_mb: float = 256.0
    free_ram_reserve_mb: float = 512.0

    def __post_init__(self) -> None:
        _require_finite_number(self.ram_per_agent_mb, "ram_per_agent_mb", positive=True)
        _require_finite_number(self.free_ram_reserve_mb, "free_ram_reserve_mb", positive=False)


@dataclass(frozen=True)
class OrchestratorRunReport:
    """Verifiable summary emitted by a multi-agent orchestrator execution."""

    ok: bool
    run_id: str
    task_count: int
    succeeded_count: int
    paused_count: int
    failed_count: int
    recommended_concurrency: int
    headroom: dict[str, Any]
    results: list[dict[str, Any]] = field(default_factory=list)
    mosaic_receipt: dict[str, Any] | None = None
    safety_summary: dict[str, Any] = field(default_factory=dict)
    determinism_receipt: dict[str, Any] | None = None
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        """Serialize the run report to a JSON-compatible dict."""
        return asdict(self)


def compute_headroom_budget(
    *,
    ram_per_agent_mb: float = 256.0,
    free_ram_reserve_mb: float = 512.0,
    seat_headroom: seat_runtime.SystemHeadroom | None = None,
    browser_headroom: browser_farm.HeadroomSnapshot | None = None,
) -> dict[str, Any]:
    """Compute dynamic multi-agent concurrency directly from live OS CPU/RAM/GPU headroom.

    Returns a budget dictionary with zero hardcoded ceiling constants.
    """
    sh = seat_headroom if seat_headroom is not None else _gh_mod("seat_runtime").probe_system_headroom()
    bh = browser_headroom if browser_headroom is not None else _gh_mod("browser_farm").probe_browser_headroom()

    safe_per_agent = _require_finite_number(ram_per_agent_mb, "ram_per_agent_mb", positive=True)
    safe_reserve = _require_finite_number(free_ram_reserve_mb, "free_ram_reserve_mb", positive=False)
    ram_available_mb = _require_finite_number(sh.ram_available_mb, "ram_available_mb", positive=False)
    vram_free_mb = _require_finite_number(sh.vram_free_mb, "vram_free_mb", positive=False)
    usable_ram_mb = max(0.0, ram_available_mb - safe_reserve)
    ram_based = int(usable_ram_mb // safe_per_agent) if ram_available_mb > 0 else 1
    cpu_based = max(1, int(sh.cpu_count or os.cpu_count() or 1))
    gpu_bonus = 1 if sh.gpu_available and vram_free_mb >= 512.0 else 0
    recommended_concurrency = max(1, min(cpu_based, ram_based))

    return {
        "cpu_count": cpu_based,
        "ram_total_mb": sh.ram_total_mb,
        "ram_available_mb": sh.ram_available_mb,
        "usable_ram_mb": round(usable_ram_mb, 2),
        "gpu_available": sh.gpu_available,
        "gpu_names": list(sh.gpu_names),
        "vram_total_mb": sh.vram_total_mb,
        "vram_free_mb": sh.vram_free_mb,
        "gpu_accelerated_bonus": gpu_bonus,
        "browser_recommended_concurrency": int(bh.recommended_concurrency),
        "seat_recommended_seats": int(sh.recommended_seats),
        "recommended_concurrency": recommended_concurrency,
        "scaling_policy": "live_os_headroom_only",
        "platform": sh.platform,
    }


class GhostHandsOrchestrator:
    """Coordinates isolated seats, browser profiles, perception, world state, and safety walls."""

    def __init__(
        self,
        config: OrchestratorConfig | None = None,
        *,
        spine: multi_seat_spine.MultiSeatSpine | None = None,
    ) -> None:
        self.config = config or OrchestratorConfig()
        self.repo_root = Path(self.config.repo_root)
        self.safety_gate = _gh_mod("safety_walls").SafetyWallGate(
            repo_root=self.repo_root,
            consent_state_path=self.config.consent_state_path,
            allowlisted_origins=self.config.allowlisted_origins,
            extra_local_hosts=self.config.extra_local_hosts,
        )
        self.seat_manager = _gh_mod("seat_runtime").SeatRuntimeManager()
        self.world_state = _gh_mod("world_state").WorldStateFabric(
            storage_dir=self.config.world_state_storage_dir or self.config.world_state_db_path,
            repo_root=self.repo_root,
        )
        self.browser_farm = _gh_mod("browser_farm").BrowserFarm(
            repo_root=self.repo_root,
        )
        self.mosaic_config = _gh_mod("mosaic_recorder").MosaicConfig()
        self.spine = spine if spine is not None else _gh_mod("multi_seat_spine").MultiSeatSpine()

    def status(self) -> dict[str, Any]:
        """Return live orchestrator health, module wiring, and headroom budget."""
        budget = compute_headroom_budget(
            ram_per_agent_mb=self.config.ram_per_agent_mb,
            free_ram_reserve_mb=self.config.free_ram_reserve_mb,
        )
        return {
            "ok": True,
            "module": "fractalpus.ghost_hands.orchestrator",
            "surface_kind": self.config.surface_kind,
            "wired_modules": [
                "seat_runtime",
                "perception",
                "world_state",
                "closed_loop_agent",
                "browser_farm",
                "mosaic_recorder",
                "safety_walls",
                "multi_seat_spine",
                "orchestrator_determinism_verifier",
            ],
            "active_seats": self.seat_manager.list_seats(),
            "headroom_budget": budget,
            "safety": self.safety_gate.summary(),
            "perception_status": _gh_mod("perception").dispatch_perception("status"),
            "mosaic_status": _gh_mod("mosaic_recorder").dispatch_mosaic_recorder("status"),
        }

    def get_seat_pause_state(self, seat_id: str) -> safety_walls.SeatPauseState | None:
        """Return the isolated Tier B / lifecycle state for ``seat_id``."""
        return self.safety_gate.get_seat_state(seat_id)

    def resume_seat(
        self,
        seat_id: str,
        *,
        human_decision: str = "",
        action_fingerprint: str = "",
        consent_token: str = "",
        receipt_id: str = "",
    ) -> safety_walls.SeatPauseState:
        """Resume a single paused seat without affecting sibling seats."""
        return self.safety_gate.resume_seat(
            seat_id,
            human_decision=human_decision,
            action_fingerprint=action_fingerprint,
            consent_token=consent_token,
            receipt_id=receipt_id,
        )

    def abort_seat(self, seat_id: str, *, reason: str = "aborted") -> safety_walls.SeatPauseState:
        """Abort a single seat without affecting sibling seats."""
        return self.safety_gate.abort_seat(seat_id, reason=reason)

    def run_multi_seat_spine(
        self,
        specs: Sequence[multi_seat_spine.SpineTaskSpec],
        *,
        observe_factory: multi_seat_spine.ObserveFactory,
        dispatch_factory: multi_seat_spine.DispatchFactory,
    ) -> multi_seat_spine.MultiSeatSpineReport:
        """Run a batch of seats through the unified Gen-2 ``MultiSeatSpine``."""
        return self.spine.run_batch(
            specs,
            observe_factory=observe_factory,
            dispatch_factory=dispatch_factory,
        )

    def _run_seat_tasks(
        self,
        seat_id: str,
        indexed_tasks: Sequence[tuple[int, Mapping[str, Any]]],
        *,
        observer_factory: Callable[[str], Callable[[], closed_loop_agent.ObservationFrame]] | None = None,
        actuator_factory: Callable[[str], Callable[[closed_loop_agent.InputActionSpec, dict[str, Any]], dict[str, Any]]] | None = None,
    ) -> tuple[list[tuple[int, dict[str, Any]]], list[mosaic_recorder.SeatFrameInput], int, int, int]:
        """Execute one seat's tasks in order with strict per-seat Tier B pause isolation."""
        seat_results: list[tuple[int, dict[str, Any]]] = []
        seat_frames: list[mosaic_recorder.SeatFrameInput] = []
        succeeded = 0
        paused = 0
        failed = 0
        seat_halted = False
        halt_reason = ""
        halt_rule_id = ""
        halt_wall_id = ""
        halt_tier = ""

        for idx, raw_task in indexed_tasks:
            agent_id = str(raw_task.get("agent_id") or f"agent-{idx}")
            intent = str(raw_task.get("intent") or "").strip()
            action_type = str(raw_task.get("action_type") or "click").strip().lower()
            target = str(raw_task.get("target") or "")
            surface = str(raw_task.get("surface") or "desktop").strip().lower()
            context = raw_task.get("context")

            if seat_halted:
                paused += 1
                seat_results.append(
                    (
                        idx,
                        {
                            "seat_id": seat_id,
                            "agent_id": agent_id,
                            "intent": intent,
                            "success": False,
                            "paused": True,
                            "hard_wall_id": halt_wall_id,
                            "tier": halt_tier,
                            "rule_id": halt_rule_id or "SEAT_PAUSED",
                            "reason": halt_reason or f"Seat '{seat_id}' paused on earlier action.",
                        },
                    )
                )
                continue

            raw_metadata = raw_task.get("metadata")
            metadata = dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {}
            hollowing_reason = _check_canon_law1_hardware_action(
                action_type,
                metadata,
                step_index=idx,
                intent=intent,
                target=target,
                surface=surface,
            )
            if hollowing_reason is not None:
                failed += 1
                seat_results.append(
                    (
                        idx,
                        {
                            "seat_id": seat_id,
                            "agent_id": agent_id,
                            "intent": intent or action_type,
                            "success": False,
                            "paused": False,
                            "hard_wall_id": "CANON_LAW_1",
                            "tier": "",
                            "rule_id": "CANON_LAW_1_HOLLOWING_REFUSED",
                            "reason": hollowing_reason,
                        },
                    )
                )
                continue

            decision = self.safety_gate.evaluate(
                intent or action_type,
                target,
                surface=surface,
                context=context,
                seat_id=seat_id,
            )
            if not decision.allowed or decision.kill_switch_engaged:
                paused += 1
                seat_halted = True
                halt_wall_id = decision.hard_wall_id
                halt_tier = decision.tier
                halt_rule_id = decision.rule_id
                halt_reason = decision.reason
                seat_results.append(
                    (
                        idx,
                        {
                            "seat_id": seat_id,
                            "agent_id": agent_id,
                            "intent": intent,
                            "success": False,
                            "paused": True,
                            "hard_wall_id": decision.hard_wall_id,
                            "tier": decision.tier,
                            "rule_id": decision.rule_id,
                            "reason": decision.reason,
                        },
                    )
                )
                continue

            _cla = _gh_mod("closed_loop_agent")
            _perc = _gh_mod("perception")
            _mosaic = _gh_mod("mosaic_recorder")
            _sw = _gh_mod("safety_walls")
            spec = _cla.InputActionSpec(
                intent=intent or action_type,
                action_type=action_type,
                text=str(raw_task["text"]) if raw_task.get("text") is not None else None,
                expected_artifact_path=(
                    str(raw_task["expected_artifact_path"])
                    if raw_task.get("expected_artifact_path") is not None
                    else None
                ),
                sensitive_regions=tuple(raw_task.get("sensitive_regions") or ()),
                wall_signals=tuple(raw_task.get("wall_signals") or ()),
                metadata=metadata,
            )
            obs = raw_task.get("observation")
            post_obs = raw_task.get("post_observation")
            obs_frame = obs if isinstance(obs, _cla.ObservationFrame) else None
            post_frame = post_obs if isinstance(post_obs, _cla.ObservationFrame) else None
            try:
                agent = _cla.ClosedLoopAgent(
                    world_state=self.world_state,
                    agent_id=agent_id,
                    seat_runtime=self.seat_manager,
                    perception=_perc,
                    observer=observer_factory(agent_id) if observer_factory is not None else None,
                    actuator=actuator_factory(agent_id) if actuator_factory is not None else None,
                )
                step_res = agent.step(
                    spec,
                    observation=obs_frame,
                    post_observation=post_frame,
                )
            except Exception as exc:  # noqa: BLE001 — isolate per-task runtime errors honestly
                failed += 1
                seat_results.append(
                    (
                        idx,
                        {
                            "seat_id": seat_id,
                            "agent_id": agent_id,
                            "intent": spec.intent,
                            "success": False,
                            "paused": False,
                            "rule_id": "EXECUTION_ERROR",
                            "error_type": type(exc).__name__,
                            "error": str(exc),
                        },
                    )
                )
                continue
            frame_png = (
                post_frame.frame_png
                if post_frame is not None and post_frame.frame_png
                else (obs_frame.frame_png if obs_frame is not None else None)
            )
            if frame_png:
                seat_frames.append(
                    _mosaic.SeatFrameInput(
                        seat_id=seat_id,
                        label=spec.intent[:24],
                        png_bytes=frame_png,
                        gear=f"G{step_res.gear}" if step_res.gear is not None else "G?",
                    )
                )
            entry = step_res.to_dict()
            entry["seat_id"] = seat_id
            entry["agent_id"] = agent_id
            entry["intent"] = spec.intent
            seat_results.append((idx, entry))
            if step_res.paused:
                paused += 1
                seat_halted = True
                halt_tier = _sw.ActionTier.TIER_B_HUMAN_CONFIRM.value
                halt_rule_id = "SEAT_PAUSED"
                halt_reason = str(entry.get("reason") or f"Seat '{seat_id}' paused.")
                self.safety_gate.pause_seat(
                    seat_id,
                    reason=halt_reason,
                    hard_wall_id=step_res.wall_triggered or "",
                    tier=halt_tier,
                    rule_id=halt_rule_id,
                    action_fingerprint=_sw.compute_action_fingerprint(
                        seat_id,
                        spec.intent,
                        target,
                        surface,
                        halt_rule_id,
                        step_res.wall_triggered or "",
                    ),
                )
            elif step_res.success:
                succeeded += 1
            else:
                failed += 1

        return seat_results, seat_frames, succeeded, paused, failed

    def run_multi_agent_task(
        self,
        tasks: Sequence[Mapping[str, Any]],
        *,
        observer_factory: Callable[[str], Callable[[], closed_loop_agent.ObservationFrame]] | None = None,
        actuator_factory: Callable[[str], Callable[[closed_loop_agent.InputActionSpec, dict[str, Any]], dict[str, Any]]] | None = None,
        output_path: str | Path | None = None,
        baseline_sha384: str | None = None,
    ) -> OrchestratorRunReport:
        """Execute a batch of agent actions concurrently across isolated seats.

        Tasks sharing a ``seat_id`` execute sequentially so a Tier B safety-wall pause
        halts only that seat while sibling seats continue unobstructed in parallel.
        """
        t0 = time.perf_counter()
        run_id = f"gh-run-{uuid.uuid4().hex[:12]}"
        budget = compute_headroom_budget(
            ram_per_agent_mb=self.config.ram_per_agent_mb,
            free_ram_reserve_mb=self.config.free_ram_reserve_mb,
        )
        _verifier = _gh_mod("orchestrator_determinism_verifier")
        _sw = _gh_mod("safety_walls")
        _mosaic = _gh_mod("mosaic_recorder")
        seat_groups: dict[str, list[tuple[int, Mapping[str, Any]]]] = {}
        step_records: list[orchestrator_determinism_verifier.OrchestratorStepRecord] = []
        for idx, raw_task in enumerate(tasks):
            if not isinstance(raw_task, Mapping):
                raise TypeError(f"tasks[{idx}] must be a mapping, got {type(raw_task).__name__}")
            agent_id = str(raw_task.get("agent_id") or f"agent-{idx}")
            seat_id = str(raw_task.get("seat_id") or agent_id)
            raw_metadata = raw_task.get("metadata")
            step_records.append(
                _verifier.OrchestratorStepRecord(
                    step_index=idx,
                    seat_id=seat_id,
                    agent_id=agent_id,
                    action_type=str(raw_task.get("action_type") or "click"),
                    intent=str(raw_task.get("intent") or ""),
                    target=str(raw_task.get("target") or ""),
                    surface=str(raw_task.get("surface") or "desktop"),
                    command=str(raw_task.get("command") or ""),
                    args=tuple(str(a) for a in (raw_task.get("args") or ())),
                    metadata=dict(raw_metadata) if isinstance(raw_metadata, Mapping) else {},
                    hardware_verified=bool(raw_task.get("hardware_verified", True)),
                )
            )
            seat_groups.setdefault(seat_id, []).append((idx, raw_task))

        determinism_receipt: orchestrator_determinism_verifier.OrchestratorDeterminismReceipt | None = None
        if step_records:
            determinism_receipt = _verifier.verify_orchestrator_determinism(
                step_records,
                baseline_sha384=baseline_sha384,
            )

        results_by_idx: dict[int, dict[str, Any]] = {}
        seat_frames: list[mosaic_recorder.SeatFrameInput] = []
        succeeded = 0
        paused = 0
        failed = 0
        mosaic_receipt_dict: dict[str, Any] | None = None

        if len(seat_groups) <= 1:
            for seat_id, group in seat_groups.items():
                s_res, s_frames, s_ok, s_pause, s_fail = self._run_seat_tasks(
                    seat_id,
                    group,
                    observer_factory=observer_factory,
                    actuator_factory=actuator_factory,
                )
                for idx, entry in s_res:
                    results_by_idx[idx] = entry
                seat_frames.extend(s_frames)
                succeeded += s_ok
                paused += s_pause
                failed += s_fail
        else:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(seat_groups),
                thread_name_prefix="gh-seat",
            ) as executor:
                futures = [
                    executor.submit(
                        self._run_seat_tasks,
                        seat_id,
                        group,
                        observer_factory=observer_factory,
                        actuator_factory=actuator_factory,
                    )
                    for seat_id, group in seat_groups.items()
                ]
                for fut in concurrent.futures.as_completed(futures):
                    s_res, s_frames, s_ok, s_pause, s_fail = fut.result()
                    for idx, entry in s_res:
                        results_by_idx[idx] = entry
                    seat_frames.extend(s_frames)
                    succeeded += s_ok
                    paused += s_pause
                    failed += s_fail

        results = [results_by_idx[idx] for idx in range(len(tasks))]

        if self.config.enable_mosaic_recording and output_path is not None:
            safe_out = _sw.validate_private_capture_path(
                output_path,
                repo_root=self.repo_root,
            )
            rec = _mosaic.MosaicRecorder(
                config=self.mosaic_config,
                repo_root=self.repo_root,
            )
            if seat_frames:
                rec.record_frame(seat_frames)
            receipt = rec.finalize_mp4(safe_out)
            mosaic_receipt_dict = receipt.to_dict()

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        return OrchestratorRunReport(
            ok=failed == 0 and (determinism_receipt is None or determinism_receipt.ok),
            run_id=run_id,
            task_count=len(tasks),
            succeeded_count=succeeded,
            paused_count=paused,
            failed_count=failed,
            recommended_concurrency=budget["recommended_concurrency"],
            headroom=budget,
            results=results,
            mosaic_receipt=mosaic_receipt_dict,
            safety_summary=self.safety_gate.summary(),
            determinism_receipt=(
                determinism_receipt.to_dict() if determinism_receipt is not None else None
            ),
            elapsed_ms=elapsed_ms,
        )


def status(*, repo_root: str = ".") -> dict[str, Any]:
    """Return a status snapshot from a default :class:`GhostHandsOrchestrator`."""
    return GhostHandsOrchestrator(OrchestratorConfig(repo_root=repo_root)).status()


def run_multi_agent_task(
    tasks: Sequence[Mapping[str, Any]],
    *,
    config: OrchestratorConfig | None = None,
    observer_factory: Callable[[str], Callable[[], closed_loop_agent.ObservationFrame]] | None = None,
    actuator_factory: Callable[[str], Callable[[closed_loop_agent.InputActionSpec, dict[str, Any]], dict[str, Any]]] | None = None,
    output_path: str | Path | None = None,
    baseline_sha384: str | None = None,
) -> OrchestratorRunReport:
    """Convenience wrapper to run a multi-agent task batch through the orchestrator."""
    orch = GhostHandsOrchestrator(config=config)
    return orch.run_multi_agent_task(
        tasks,
        observer_factory=observer_factory,
        actuator_factory=actuator_factory,
        output_path=output_path,
        baseline_sha384=baseline_sha384,
    )


def dispatch_orchestrator(action: str, **kwargs: Any) -> dict[str, Any]:
    """Dispatch high-level orchestrator actions (``status``, ``headroom``, ``run``)."""
    normalized = str(action or "status").strip().lower()
    repo_root = str(kwargs.get("repo_root") or ".")

    if normalized == "status":
        return status(repo_root=repo_root)
    if normalized in {"headroom", "budget", "compute-headroom"}:
        try:
            budget = compute_headroom_budget(
                ram_per_agent_mb=float(kwargs.get("ram_per_agent_mb", 256.0)),
                free_ram_reserve_mb=float(kwargs.get("free_ram_reserve_mb", 512.0)),
            )
        except (TypeError, ValueError) as exc:
            return {"ok": False, "error": str(exc)}
        return {
            "ok": True,
            "action": "headroom",
            "headroom_budget": budget,
        }
    if normalized == "run":
        raw_tasks = kwargs.get("tasks") or ()
        report = run_multi_agent_task(
            raw_tasks,
            config=OrchestratorConfig(repo_root=repo_root),
            output_path=kwargs.get("output_path"),
        )
        return report.to_dict()
    if normalized in {"multi-seat-spine", "multi_seat_spine", "spine"}:
        specs = kwargs.get("specs") or ()
        observe_factory = kwargs.get("observe_factory")
        dispatch_factory = kwargs.get("dispatch_factory")
        if observe_factory is None or dispatch_factory is None:
            return {
                "ok": False,
                "error": "multi-seat-spine requires observe_factory and dispatch_factory callables",
            }
        orch = GhostHandsOrchestrator(
            config=OrchestratorConfig(repo_root=repo_root),
            spine=kwargs.get("spine"),
        )
        spine_report = orch.run_multi_seat_spine(
            specs,
            observe_factory=observe_factory,
            dispatch_factory=dispatch_factory,
        )
        return spine_report.to_dict()
    return {
        "ok": False,
        "error": f"Unknown orchestrator action: {action!r}",
    }
