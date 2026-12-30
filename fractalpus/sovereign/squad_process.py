"""Autonomic Squad Process runner over concurrent ephemeral micro-minds (pure stdlib).

Executes durable Smart Software Processes where deterministic S0 stages fan out
to concurrent specialized EphemeralMind workers using OS-CPU/RAM-adaptive
concurrency and HTTP 429 backpressure (zero invented hard-cap constants),
performs multi-stage structured handoffs, and logs AutonomicEvolutionTelemetry
to `.ops/sovereign/process_telemetry.jsonl`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
import copy
import ctypes
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
import time
from typing import Any
import uuid

from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_ENDPOINT,
)
from fractalpus.sovereign.harness_telemetry import (
    HarnessTelemetryEvent,
    HarnessTelemetryLogger,
    utc_now_iso,
)
from fractalpus.sovereign.hyper_squad_runner import AIMDBackpressureController
from fractalpus.sovereign.substrate_runtime import (
    CircuitBreakerPolicy,
    CircuitBreakerState,
)
from fractalpus.sovereign.ephemeral_mind import (
    EphemeralMindReceipt,
    EphemeralMindSpec,
    IndividualCartridge,
    run_ephemeral_mind,
)

DEFAULT_TELEMETRY_REL_PATH = Path(".ops") / "sovereign" / "process_telemetry.jsonl"
_TELEMETRY_LOCK = threading.Lock()


def _detect_available_ram_mb() -> int:
    """Detect available system RAM in MiB using pure stdlib OS interfaces."""
    if os.name == "nt":
        try:
            class _MemoryStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            status = _MemoryStatusEx()
            status.dwLength = ctypes.sizeof(_MemoryStatusEx)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
                return max(256, int(status.ullAvailPhys // (1024 * 1024)))
        except Exception:
            pass
    else:
        meminfo = Path("/proc/meminfo")
        if meminfo.is_file():
            try:
                for line in meminfo.read_text(encoding="utf-8").splitlines():
                    if line.startswith("MemAvailable:"):
                        kb = int(line.split()[1])
                        return max(256, kb // 1024)
            except Exception:
                pass
    return 4096


def compute_adaptive_concurrency(
    task_count: int,
    *,
    os_cpu_count: int | None = None,
    available_ram_mb: int | None = None,
    pressure_factor: float = 1.0,
    ram_mb_per_worker: int = 16,
) -> int:
    """Compute RAM- and backpressure-adaptive concurrency via ``AIMDBackpressureController``.

    Delegates concurrency governance directly to ``AIMDBackpressureController`` so
    network/I/O-bound ephemeral micro-minds scale strictly from available RAM
    headroom and live HTTP 429 pressure without static CPU-multiplier ceilings.
    """
    if task_count <= 1:
        return max(1, task_count)
    eff_ram_per_worker = max(1, int(ram_mb_per_worker))
    controller = AIMDBackpressureController(
        requested_tasks=max(0, int(task_count)),
        os_cpu_count=os_cpu_count,
        available_ram_mb=available_ram_mb,
        ram_mb_per_mind=eff_ram_per_worker,
    )
    clamped_pressure = max(0.1, min(1.0, float(pressure_factor)))
    if clamped_pressure < 1.0:
        return max(1, min(task_count, int(controller.target_ceiling * clamped_pressure)))
    return max(1, min(task_count, controller.target_ceiling))


@dataclass(frozen=True, slots=True)
class SquadMemberSlot:
    """One specialized ephemeral mind slot within a multi-stage SquadTopology."""

    slot_id: str
    role: str
    cartridge: IndividualCartridge
    stage: int = 0
    max_turns: int = 5
    output_schema: Mapping[str, Any] | None = None
    context_builder: Callable[[Any, Mapping[int, Mapping[str, Any]]], Any] | None = None

    def __post_init__(self) -> None:
        if not self.slot_id.strip():
            raise ValueError("slot_id must be non-empty")
        if not self.role.strip():
            raise ValueError("role must be non-empty")
        if self.stage < 0:
            raise ValueError("stage must be >= 0")


@dataclass(frozen=True, slots=True)
class SquadTopology:
    """Multi-stage topology composing specialized ephemeral micro-mind slots."""

    topology_id: str
    name: str
    slots: tuple[SquadMemberSlot, ...]
    description: str = ""
    expensive_success_token_threshold: int = 12000
    expensive_success_latency_ms: float = 15000.0
    expensive_success_retry_threshold: int = 2

    def __post_init__(self) -> None:
        if not self.topology_id.strip():
            raise ValueError("topology_id must be non-empty")
        if not self.slots:
            raise ValueError("SquadTopology requires at least one SquadMemberSlot")
        seen: set[str] = set()
        for slot in self.slots:
            if slot.slot_id in seen:
                raise ValueError(f"Duplicate slot_id in SquadTopology: {slot.slot_id}")
            seen.add(slot.slot_id)

    def stages(self) -> list[tuple[int, list[SquadMemberSlot]]]:
        grouped: dict[int, list[SquadMemberSlot]] = {}
        for slot in self.slots:
            grouped.setdefault(slot.stage, []).append(slot)
        return [(stage_id, grouped[stage_id]) for stage_id in sorted(grouped)]


@dataclass(frozen=True, slots=True)
class AutonomicEvolutionTelemetry:
    """Process-level autonomic telemetry for Expensive Success compression & evolution."""

    run_id: str
    topology_id: str
    timestamp_utc: str
    total_minds_spawned: int
    all_dissolved: bool
    total_tokens_in: int
    total_tokens_out: int
    total_estimated_cost_usd: float
    total_latency_ms: float
    total_retries: int
    max_concurrency_used: int
    expensive_success: bool
    expensive_success_reasons: tuple[str, ...] = field(default_factory=tuple)
    lessons_extracted: tuple[str, ...] = field(default_factory=tuple)
    stage_summaries: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "topology_id": self.topology_id,
            "timestamp_utc": self.timestamp_utc,
            "total_minds_spawned": self.total_minds_spawned,
            "all_dissolved": self.all_dissolved,
            "total_tokens_in": self.total_tokens_in,
            "total_tokens_out": self.total_tokens_out,
            "total_estimated_cost_usd": self.total_estimated_cost_usd,
            "total_latency_ms": round(self.total_latency_ms, 3),
            "total_retries": self.total_retries,
            "max_concurrency_used": self.max_concurrency_used,
            "expensive_success": self.expensive_success,
            "expensive_success_reasons": list(self.expensive_success_reasons),
            "lessons_extracted": list(self.lessons_extracted),
            "stage_summaries": list(self.stage_summaries),
        }


@dataclass(frozen=True, slots=True)
class SquadProcessResult:
    """Structured result of running a multi-stage SquadTopology process."""

    ok: bool
    run_id: str
    topology_id: str
    receipts: tuple[EphemeralMindReceipt, ...]
    stage_outputs: dict[int, dict[str, Any]]
    final_output: Any
    telemetry: AutonomicEvolutionTelemetry
    telemetry_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "run_id": self.run_id,
            "topology_id": self.topology_id,
            "receipts": [r.to_dict() for r in self.receipts],
            "stage_outputs": {str(k): v for k, v in self.stage_outputs.items()},
            "final_output": self.final_output,
            "telemetry": self.telemetry.to_dict(),
            "telemetry_path": self.telemetry_path,
        }


class AutonomicProcessRunner:
    """Runs multi-stage Smart Software Processes over concurrent ephemeral micro-minds."""

    def __init__(
        self,
        *,
        endpoint: str = OPENROUTER_ENDPOINT,
        model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL,
        api_key: str | None = None,
        telemetry_path: Path | str | None = DEFAULT_TELEMETRY_REL_PATH,
        timeout_seconds: float = 30.0,
        max_retries: int = 3,
        redact_egress: bool = True,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.endpoint = endpoint
        self.model = model
        self.api_key = api_key
        self.telemetry_path = Path(telemetry_path) if telemetry_path is not None else None
        self.timeout_seconds = float(timeout_seconds)
        self.max_retries = int(max_retries)
        self.redact_egress = bool(redact_egress)
        self.sleep_fn = sleep_fn
        self.last_harness_event: HarnessTelemetryEvent | None = None

    def _append_telemetry(self, telemetry: AutonomicEvolutionTelemetry) -> str | None:
        if self.telemetry_path is None:
            return None
        self.telemetry_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(telemetry.to_dict(), sort_keys=True, ensure_ascii=False) + "\n"
        with _TELEMETRY_LOCK:
            with self.telemetry_path.open("a", encoding="utf-8") as fh:
                fh.write(line)
        return str(self.telemetry_path)

    def run(
        self,
        topology: SquadTopology,
        task_input: Any,
        *,
        tool_registry: Mapping[str, Callable[..., Any]] | None = None,
        client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> SquadProcessResult:
        """Execute all stages in ``topology``, handing off structured stage outputs cleanly."""
        t0 = time.perf_counter()
        run_id = f"squad-{uuid.uuid4().hex[:12]}"
        all_receipts: list[EphemeralMindReceipt] = []
        stage_outputs: dict[int, dict[str, Any]] = {}
        stage_summaries: list[dict[str, Any]] = []
        stages = topology.stages()
        max_stage_tasks = max(len(slots) for _, slots in stages)
        controller = AIMDBackpressureController(
            requested_tasks=max_stage_tasks,
            ram_mb_per_mind=16.0,
        )
        max_concurrency_used = 1
        overall_ok = True
        stage_breaker = CircuitBreakerState(
            substrate_id=topology.topology_id,
            policy=CircuitBreakerPolicy(failure_threshold=1, cooldown_seconds=0.0),
        )

        for stage_id, slots in stages:
            if not stage_breaker.is_available(time.monotonic()):
                overall_ok = False
                break
            workers = max(1, min(len(slots), controller.current_window))
            max_concurrency_used = max(max_concurrency_used, workers)
            shared_tool_budget = threading.Semaphore(workers)

            def _run_slot(
                slot: SquadMemberSlot,
                *,
                _stage_id: int = stage_id,
                _tool_sem: threading.Semaphore = shared_tool_budget,
            ) -> tuple[SquadMemberSlot, EphemeralMindReceipt]:
                isolated_prior = copy.deepcopy(stage_outputs)
                isolated_input = copy.deepcopy(task_input)
                if slot.context_builder is not None:
                    ctx = slot.context_builder(isolated_input, isolated_prior)
                else:
                    ctx = {
                        "stage": _stage_id,
                        "slot_id": slot.slot_id,
                        "role": slot.role,
                        "prior_stage_outputs": isolated_prior,
                    }
                spec = EphemeralMindSpec(
                    cartridge=slot.cartridge,
                    context_slice=ctx,
                    max_turns=slot.max_turns,
                    output_schema=slot.output_schema,
                    model=self.model,
                    endpoint=self.endpoint,
                    timeout_seconds=self.timeout_seconds,
                    max_retries=self.max_retries,
                    redact_egress=self.redact_egress,
                    api_key=self.api_key,
                    mind_id=f"{run_id}-s{_stage_id}-{slot.slot_id}",
                )
                receipt = run_ephemeral_mind(
                    spec,
                    isolated_input,
                    tool_registry=tool_registry,
                    client_fn=client_fn,
                    sleep_fn=self.sleep_fn,
                    tool_semaphore=_tool_sem,
                )
                return slot, receipt

            if workers == 1 or len(slots) == 1:
                stage_results = [_run_slot(slot) for slot in slots]
            else:
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    futures = [pool.submit(_run_slot, slot) for slot in slots]
                    stage_results = [f.result() for f in futures]

            stage_bucket: dict[str, Any] = {}
            stage_retries = 0
            stage_ok = True
            for slot, receipt in stage_results:
                all_receipts.append(receipt)
                stage_bucket[slot.slot_id] = copy.deepcopy(receipt.output)
                stage_retries += receipt.retries_used
                if not receipt.ok:
                    stage_ok = False
                    overall_ok = False

            stage_outputs[stage_id] = stage_bucket
            stage_summaries.append(
                {
                    "stage": stage_id,
                    "slots": [s.slot_id for s in slots],
                    "concurrency": workers,
                    "ok": stage_ok,
                    "retries": stage_retries,
                }
            )

            # Adaptive 429 backpressure delegated to AIMDBackpressureController.
            if stage_retries > 0:
                controller.on_rate_limit()
            else:
                controller.on_success()

            # Fail-closed stage handoff: never feed schema-rejected or failed outputs
            # into dependent downstream stages.
            if not stage_ok:
                stage_breaker.record_failure(time.monotonic(), f"stage_{stage_id}_failed")
                break
            stage_breaker.record_success()

        total_latency_ms = (time.perf_counter() - t0) * 1000.0
        total_in = sum(r.tokens_in for r in all_receipts)
        total_out = sum(r.tokens_out for r in all_receipts)
        total_cost = round(sum(r.estimated_cost_usd for r in all_receipts), 10)
        total_retries = sum(r.retries_used for r in all_receipts)
        all_dissolved = all(r.dissolved for r in all_receipts)

        expensive_reasons: list[str] = []
        if overall_ok:
            if (total_in + total_out) >= topology.expensive_success_token_threshold:
                expensive_reasons.append(f"tokens_exceeded:{total_in + total_out}")
            if total_latency_ms >= topology.expensive_success_latency_ms:
                expensive_reasons.append(f"latency_ms_exceeded:{round(total_latency_ms, 1)}")
            if total_retries >= topology.expensive_success_retry_threshold:
                expensive_reasons.append(f"retries_exceeded:{total_retries}")
            if any(r.expensive_success for r in all_receipts):
                expensive_reasons.append("member_expensive_success")

        lessons: list[str] = []
        for receipt in all_receipts:
            lessons.extend(receipt.lessons_extracted)
        if expensive_reasons:
            lessons.append("process_expensive_success:evaluate_s0_compression")

        ts_utc = utc_now_iso().replace("+00:00", "Z")
        harness_event = HarnessTelemetryEvent(
            event_type="dispatch_success" if overall_ok else "dispatch_failure",
            substrate_id="autonomic_process",
            timestamp_utc=ts_utc,
            latency_ms=total_latency_ms,
            ok=overall_ok and all_dissolved,
            reason="ok" if overall_ok else "stage_failed",
            metadata={
                "run_id": run_id,
                "topology_id": topology.topology_id,
                "total_minds_spawned": len(all_receipts),
                "total_retries": total_retries,
                "expensive_success": bool(expensive_reasons),
            },
        )
        if self.telemetry_path is not None:
            harness_logger = HarnessTelemetryLogger(
                path=self.telemetry_path.parent / "harness_telemetry.jsonl"
            )
            recorded_event = harness_logger.record(harness_event)
        else:
            recorded_event = harness_event
        self.last_harness_event = recorded_event

        telemetry = AutonomicEvolutionTelemetry(
            run_id=run_id,
            topology_id=topology.topology_id,
            timestamp_utc=recorded_event.timestamp_utc,
            total_minds_spawned=len(all_receipts),
            all_dissolved=all_dissolved,
            total_tokens_in=total_in,
            total_tokens_out=total_out,
            total_estimated_cost_usd=total_cost,
            total_latency_ms=total_latency_ms,
            total_retries=total_retries,
            max_concurrency_used=max_concurrency_used,
            expensive_success=bool(expensive_reasons),
            expensive_success_reasons=tuple(expensive_reasons),
            lessons_extracted=tuple(dict.fromkeys(lessons)),
            stage_summaries=tuple(stage_summaries),
        )
        written_path = self._append_telemetry(telemetry)

        if not overall_ok:
            final_output: Any = None
        else:
            last_stage_id = max(stage_outputs) if stage_outputs else 0
            last_bucket = stage_outputs.get(last_stage_id, {})
            final_output = (
                next(iter(last_bucket.values())) if len(last_bucket) == 1 else last_bucket
            )

        return SquadProcessResult(
            ok=overall_ok,
            run_id=run_id,
            topology_id=topology.topology_id,
            receipts=tuple(all_receipts),
            stage_outputs=stage_outputs,
            final_output=final_output,
            telemetry=telemetry,
            telemetry_path=written_path,
        )
