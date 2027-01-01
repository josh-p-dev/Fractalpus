"""Unified Live Multi-Seat Session Orchestrator Spine (XW-1, Issue #7502).

Composes three Gen-2 organs into one Canon-Law-1-strict multi-seat runtime:
1. ``ChromeProfilePool`` — isolated Chrome profiles, tab groups, and crash-safe Tier-B pauses.
2. ``SharedGroundingCache`` — cross-agent WGC/UIA/Jev grounding cache & dirty-tile invalidation.
3. ``HardwareChoreographer`` — OS hardware-input perception -> action -> delta verification.

Invariants:
- Zero invented concurrency caps (parallelism follows caller specs and live headroom broker).
- Canon Law 1 enforced fail-closed: banned shortcut drivers are rejected before dispatch.
- Stage B (#5610) remains paused: enabling or auto-launching Stage B raises/records cleanly.
- Tier-B pause isolation: pausing one seat never leaks into or unblocks sibling seats.
- Guaranteed ``try/finally`` lease release and ``reap_stale_leases()`` on abort/error.
"""

from __future__ import annotations

import concurrent.futures
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.chrome_profile_pool import (
    HARDWARE_INPUT_POLICY,
    ChromeProfileLease,
    ChromeProfilePool,
    TabGroupLease,
    TierBPauseState,
    clean_chrome_lockfiles,
    validate_input_driver_policy,
)
from fractalpus.ghost_hands.hardware_choreographer import (
    STAGE_B_ISSUE,
    STAGE_B_PAUSED,
    ChoreographyReport,
    ChoreographyStatus,
    ChoreographyStep,
    DispatchFn,
    HardwareChoreographer,
    HardwareInputKind,
    ObserveFn,
    PerceptualDelta,
    StageBPausedError,
    assert_stage_b_not_activated,
    check_hardware_input_purity,
)
from fractalpus.ghost_hands.multi_seat_isolation_verifier import (
    MultiSeatIsolationReceipt,
    SeatLeaseRecord,
    verify_multi_seat_isolation,
)
from fractalpus.ghost_hands.spine_latency_collector import (
    SpineLatencyCollector,
)
from fractalpus.world_fabric.dirty_tile_index import FrameDiffResult
from fractalpus.world_fabric.shared_grounding_cache import (
    GroundingLookupResult,
    SharedGroundingCache,
    SharedGroundingSnapshot,
)

__all__ = [
    "MultiSeatSpine",
    "MultiSeatSpineReport",
    "SeatExecutionReceipt",
    "SeatSessionHandle",
    "SpineTaskSpec",
    "clean_chrome_lockfiles",
]


@dataclass(frozen=True)
class SeatSessionHandle:
    """Active seat session binding a Chrome profile lease and optional tab group."""

    seat_id: str
    agent_id: str
    surface_id: str
    lease: ChromeProfileLease
    tab_group: TabGroupLease | None = None
    acquired_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "surface_id": self.surface_id,
            "lease_id": self.lease.lease_id,
            "profile_dir": self.lease.profile_dir,
            "tab_group": self.tab_group.to_dict() if self.tab_group is not None else None,
            "acquired_at": self.acquired_at,
        }


@dataclass(frozen=True)
class SpineTaskSpec:
    """Declarative specification for one seat execution on the multi-seat spine."""

    seat_id: str
    agent_id: str
    surface_id: str
    steps: tuple[ChoreographyStep, ...] = ()
    input_driver: str = HARDWARE_INPUT_POLICY
    stage: str = "stage_a"
    auto_launch_stage_b: bool = False
    requested_profile_dir: Path | str | None = None
    provider: str | None = None
    lease_ttl_seconds: float | None = None
    cleanup_temp_dir: bool = True
    tab_group_label: str | None = None
    tab_group_color: str = "blue"
    tab_ids: tuple[str, ...] = ()
    grounding_box_id: str | None = None
    grounding_bbox: tuple[int, int, int, int] | None = None
    grounding_source: str = "uia"
    grounding_label: str = ""
    grounding_confidence: float = 1.0
    display_id: str | None = None
    window_handle: str | None = None
    input_device_id: str | None = None
    canon_law_1_hardware_only: bool = True


@dataclass(frozen=True)
class SeatExecutionReceipt:
    """Immutable receipt emitted after one seat finishes, pauses, or is rejected."""

    seat_id: str
    agent_id: str
    surface_id: str
    ok: bool
    status: str
    lease_id: str | None = None
    tab_group_id: str | None = None
    tier_b_paused: bool = False
    tier_b_pause_state: TierBPauseState | None = None
    grounding_hit: bool = False
    grounding_cross_agent_reuse: bool = False
    choreography_report: ChoreographyReport | None = None
    perceptual_deltas: tuple[PerceptualDelta, ...] = ()
    lease_released: bool = False
    matched_rules: tuple[str, ...] = ()
    error: str = ""
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "seat_id": self.seat_id,
            "agent_id": self.agent_id,
            "surface_id": self.surface_id,
            "ok": self.ok,
            "status": self.status,
            "lease_id": self.lease_id,
            "tab_group_id": self.tab_group_id,
            "tier_b_paused": self.tier_b_paused,
            "tier_b_pause_state": (
                self.tier_b_pause_state.to_dict() if self.tier_b_pause_state is not None else None
            ),
            "grounding_hit": self.grounding_hit,
            "grounding_cross_agent_reuse": self.grounding_cross_agent_reuse,
            "choreography_report": (
                self.choreography_report.to_dict() if self.choreography_report is not None else None
            ),
            "perceptual_deltas": [delta.to_dict() for delta in self.perceptual_deltas],
            "lease_released": self.lease_released,
            "matched_rules": list(self.matched_rules),
            "error": self.error,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass(frozen=True)
class MultiSeatSpineReport:
    """Aggregate report emitted by ``MultiSeatSpine.run_batch``."""

    ok: bool
    run_id: str
    seat_count: int
    succeeded_count: int
    paused_count: int
    failed_count: int
    rejected_count: int
    seat_receipts: tuple[SeatExecutionReceipt, ...]
    grounding_snapshot: SharedGroundingSnapshot
    pool_snapshot: dict[str, Any]
    reaped_stale_count: int = 0
    stage_b_paused: bool = STAGE_B_PAUSED
    elapsed_ms: float = 0.0
    isolation_receipt: MultiSeatIsolationReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": self.ok,
            "run_id": self.run_id,
            "seat_count": self.seat_count,
            "succeeded_count": self.succeeded_count,
            "paused_count": self.paused_count,
            "failed_count": self.failed_count,
            "rejected_count": self.rejected_count,
            "seat_receipts": [receipt.to_dict() for receipt in self.seat_receipts],
            "grounding_snapshot": self.grounding_snapshot.to_dict(),
            "pool_snapshot": dict(self.pool_snapshot),
            "reaped_stale_count": self.reaped_stale_count,
            "stage_b_paused": self.stage_b_paused,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }
        if self.isolation_receipt is not None:
            payload["isolation_receipt"] = self.isolation_receipt.to_dict()
        return payload


ObserveFactory = Callable[[SpineTaskSpec], ObserveFn]
DispatchFactory = Callable[[SpineTaskSpec], DispatchFn]


class MultiSeatSpine:
    """Coordinates isolated Chrome profile leases, shared grounding, and hardware choreography."""

    def __init__(
        self,
        *,
        profile_pool: ChromeProfilePool | None = None,
        grounding_cache: SharedGroundingCache | None = None,
        latency_collector: SpineLatencyCollector | None = None,
        stage: str = "stage_a",
        auto_launch_stage_b: bool = False,
        clock: Callable[[], float] = time.time,
    ) -> None:
        assert_stage_b_not_activated(stage=stage, auto_launch_stage_b=auto_launch_stage_b)
        self.profile_pool = profile_pool if profile_pool is not None else ChromeProfilePool(clock=clock)
        self.grounding_cache = grounding_cache if grounding_cache is not None else SharedGroundingCache()
        self.latency_collector = (
            latency_collector if latency_collector is not None else SpineLatencyCollector(clock=clock)
        )
        self._clock = clock

    def pause_seat_tier_b(
        self,
        lease_id: str,
        *,
        reason: str,
        category: str = "manual",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Atomically persist a Tier-B pause flag for one lease without affecting siblings."""
        return self.profile_pool.pause_for_tier_b(
            lease_id,
            reason=reason,
            category=category,
            details=details,
        )

    def resume_seat_tier_b(self, lease_id: str) -> dict[str, Any]:
        """Clear a Tier-B pause flag for one lease without affecting siblings."""
        return self.profile_pool.resume_from_tier_b(lease_id)

    def get_tier_b_pause_state(self, profile_dir_or_lease_id: str | Path) -> TierBPauseState | None:
        """Read persisted Tier-B pause state for a lease ID or profile path."""
        return self.profile_pool.load_tier_b_pause_state(profile_dir_or_lease_id)

    def lookup_grounding(
        self,
        surface_id: str,
        box_id: str,
        *,
        agent_id: str,
    ) -> GroundingLookupResult:
        """Look up a shared grounding box across seats."""
        return self.grounding_cache.get(surface_id, box_id, agent_id=agent_id)

    def put_grounding(
        self,
        surface_id: str,
        box_id: str,
        bbox: tuple[int, int, int, int],
        *,
        agent_id: str,
        source: str = "uia",
        label: str = "",
        confidence: float = 1.0,
    ) -> Any:
        """Store a verified grounding box so sibling seats reuse it."""
        return self.grounding_cache.put(
            surface_id,
            box_id,
            bbox,
            agent_id=agent_id,
            source=source,
            label=label,
            confidence=confidence,
        )

    def update_surface_frame(
        self,
        surface_id: str,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        channels: int = 4,
    ) -> FrameDiffResult:
        """Ingest a new surface frame and invalidate only dirty-tile boxes."""
        return self.grounding_cache.update_frame(
            surface_id,
            frame_bytes,
            width,
            height,
            channels=channels,
        )

    def snapshot(self, *, verification_level: str = "unit_verified") -> dict[str, Any]:
        """Return an honest combined snapshot of grounding cache, profile pool, and telemetry state."""
        return {
            "stage_b_issue": STAGE_B_ISSUE,
            "stage_b_paused": STAGE_B_PAUSED,
            "grounding": self.grounding_cache.snapshot(verification_level=verification_level).to_dict(),
            "pool": self.profile_pool.snapshot(),
            "latency_telemetry": self.latency_collector.snapshot(
                verification_level=verification_level
            ).to_dict(),
        }

    def run_seat(
        self,
        spec: SpineTaskSpec,
        *,
        observe: ObserveFn,
        dispatch: DispatchFn,
    ) -> SeatExecutionReceipt:
        """Execute one seat through Stage B, Canon Law 1, lease acquisition, grounding, and choreography."""
        started = time.perf_counter()

        try:
            assert_stage_b_not_activated(
                stage=spec.stage,
                auto_launch_stage_b=spec.auto_launch_stage_b,
            )
        except StageBPausedError as exc:
            return SeatExecutionReceipt(
                seat_id=spec.seat_id,
                agent_id=spec.agent_id,
                surface_id=spec.surface_id,
                ok=False,
                status=ChoreographyStatus.STAGE_B_PAUSED.value,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

        driver_ok, driver_reason = validate_input_driver_policy(spec.input_driver)
        if not driver_ok:
            return SeatExecutionReceipt(
                seat_id=spec.seat_id,
                agent_id=spec.agent_id,
                surface_id=spec.surface_id,
                ok=False,
                status=ChoreographyStatus.REJECTED_BYPASS.value,
                matched_rules=(driver_reason,),
                error=f"Canon Law 1 rejected input driver: {driver_reason}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

        for step in spec.steps:
            kind_str = step.kind.value if isinstance(step.kind, HardwareInputKind) else str(step.kind)
            violations = check_hardware_input_purity(
                kind=kind_str,
                command=step.command,
                backend=step.backend,
                metadata=step.metadata,
            )
            if violations:
                return SeatExecutionReceipt(
                    seat_id=spec.seat_id,
                    agent_id=spec.agent_id,
                    surface_id=spec.surface_id,
                    ok=False,
                    status=ChoreographyStatus.REJECTED_BYPASS.value,
                    matched_rules=violations,
                    error=f"Canon Law 1 rejected step '{step.step_id}': {', '.join(violations)}",
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                )

        acquire_res = self.profile_pool.acquire_profile(
            spec.agent_id,
            input_driver=spec.input_driver,
            requested_profile_dir=spec.requested_profile_dir,
            provider=spec.provider,
            lease_ttl_seconds=spec.lease_ttl_seconds,
            cleanup_temp_dir=spec.cleanup_temp_dir,
        )
        if not acquire_res.ok or not acquire_res.admitted or acquire_res.lease is None:
            return SeatExecutionReceipt(
                seat_id=spec.seat_id,
                agent_id=spec.agent_id,
                surface_id=spec.surface_id,
                ok=False,
                status="lease_denied",
                error=f"Profile lease denied ({acquire_res.action}): {acquire_res.reason}",
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )

        lease = acquire_res.lease
        lease_id = lease.lease_id
        tab_group_id: str | None = None
        lease_released = False
        needs_reap = False

        try:
            if spec.tab_group_label is not None:
                tg_res = self.profile_pool.acquire_tab_group(
                    lease_id,
                    label=spec.tab_group_label,
                    color=spec.tab_group_color,
                    tab_ids=spec.tab_ids,
                )
                if tg_res.get("ok") and isinstance(tg_res.get("tab_group"), dict):
                    tab_group_id = str(tg_res["tab_group"]["group_id"])

            pause_state = lease.tier_b_pause or self.profile_pool.load_tier_b_pause_state(lease_id)
            if pause_state is not None:
                return SeatExecutionReceipt(
                    seat_id=spec.seat_id,
                    agent_id=spec.agent_id,
                    surface_id=spec.surface_id,
                    ok=False,
                    status="paused_tier_b",
                    lease_id=lease_id,
                    tab_group_id=tab_group_id,
                    tier_b_paused=True,
                    tier_b_pause_state=pause_state,
                    lease_released=True,
                    error=f"Seat '{spec.seat_id}' paused for Tier B ({pause_state.category}): {pause_state.reason}",
                    elapsed_ms=(time.perf_counter() - started) * 1000.0,
                )

            grounding_hit = False
            grounding_cross_agent_reuse = False
            if spec.grounding_box_id is not None:
                lookup = self.grounding_cache.get(
                    spec.surface_id,
                    spec.grounding_box_id,
                    agent_id=spec.agent_id,
                )
                grounding_hit = lookup.hit
                grounding_cross_agent_reuse = lookup.cross_agent_reuse
                if not lookup.hit and spec.grounding_bbox is not None:
                    self.grounding_cache.put(
                        spec.surface_id,
                        spec.grounding_box_id,
                        spec.grounding_bbox,
                        agent_id=spec.agent_id,
                        source=spec.grounding_source,
                        label=spec.grounding_label,
                        confidence=spec.grounding_confidence,
                    )

            choreographer = HardwareChoreographer(
                observe,
                dispatch,
                stage=spec.stage,
                auto_launch_stage_b=spec.auto_launch_stage_b,
            )
            report = choreographer.run(spec.steps)
            deltas = tuple(
                r.delta for r in report.receipts if r.delta is not None
            )
            if not report.ok:
                needs_reap = True

            elapsed_ms = (time.perf_counter() - started) * 1000.0
            self.latency_collector.record_heartbeat(
                spec.seat_id,
                status="healthy" if report.ok else "degraded",
                details={"agent_id": spec.agent_id, "surface_id": spec.surface_id},
            )
            self.latency_collector.record_latency(
                spec.seat_id,
                action_kind="run_seat",
                latency_ms=elapsed_ms,
                ok=report.ok,
                status=report.status.value,
            )

            return SeatExecutionReceipt(
                seat_id=spec.seat_id,
                agent_id=spec.agent_id,
                surface_id=spec.surface_id,
                ok=report.ok,
                status=report.status.value,
                lease_id=lease_id,
                tab_group_id=tab_group_id,
                tier_b_paused=False,
                grounding_hit=grounding_hit,
                grounding_cross_agent_reuse=grounding_cross_agent_reuse,
                choreography_report=report,
                perceptual_deltas=deltas,
                lease_released=True,
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:  # noqa: BLE001 — surface structured receipt and still release lease
            needs_reap = True
            return SeatExecutionReceipt(
                seat_id=spec.seat_id,
                agent_id=spec.agent_id,
                surface_id=spec.surface_id,
                ok=False,
                status=ChoreographyStatus.ERROR.value,
                lease_id=lease_id,
                tab_group_id=tab_group_id,
                lease_released=True,
                error=str(exc),
                elapsed_ms=(time.perf_counter() - started) * 1000.0,
            )
        finally:
            if tab_group_id is not None:
                self.profile_pool.release_tab_group(lease_id, tab_group_id)
            rel = self.profile_pool.release_profile(lease_id)
            lease_released = bool(rel.get("ok"))
            if needs_reap or not lease_released:
                self.profile_pool.reap_stale_leases()

    def verify_batch_isolation(
        self,
        specs: Sequence[SpineTaskSpec],
    ) -> MultiSeatIsolationReceipt:
        """Verify multi-seat hardware isolation for a batch of task specs fail-closed."""
        leases = [
            SeatLeaseRecord(
                seat_id=spec.seat_id,
                display_id=spec.display_id or "",
                window_handle=spec.window_handle or "",
                input_device_id=spec.input_device_id or "",
                hardware_mode=spec.input_driver,
                canon_law_1_hardware_only=spec.canon_law_1_hardware_only,
            )
            for spec in specs
        ]
        return verify_multi_seat_isolation(leases)

    def run_batch(
        self,
        specs: Sequence[SpineTaskSpec],
        *,
        observe_factory: ObserveFactory,
        dispatch_factory: DispatchFactory,
    ) -> MultiSeatSpineReport:
        """Execute a batch of seat specs concurrently across isolated leases."""
        started = time.perf_counter()
        run_id = f"spine-{uuid.uuid4().hex[:12]}"
        isolation_receipt: MultiSeatIsolationReceipt | None = None

        has_isolation_metadata = any(
            spec.display_id is not None
            or spec.window_handle is not None
            or spec.input_device_id is not None
            or not spec.canon_law_1_hardware_only
            for spec in specs
        )
        if has_isolation_metadata:
            isolation_receipt = self.verify_batch_isolation(specs)
            if not isolation_receipt.isolated:
                reasons = (
                    [c.reason for c in isolation_receipt.collisions]
                    + list(isolation_receipt.canon_law_violations)
                    + list(isolation_receipt.missing_field_violations)
                )
                error_msg = "Multi-seat isolation rejected batch: " + "; ".join(reasons)
                rejected_receipts = tuple(
                    SeatExecutionReceipt(
                        seat_id=spec.seat_id,
                        agent_id=spec.agent_id,
                        surface_id=spec.surface_id,
                        ok=False,
                        status=ChoreographyStatus.REJECTED_BYPASS.value,
                        matched_rules=("multi_seat_isolation_failed",),
                        error=error_msg,
                        elapsed_ms=0.0,
                    )
                    for spec in specs
                )
                return MultiSeatSpineReport(
                    ok=False,
                    run_id=run_id,
                    seat_count=len(specs),
                    succeeded_count=0,
                    paused_count=0,
                    failed_count=0,
                    rejected_count=len(specs),
                    seat_receipts=rejected_receipts,
                    grounding_snapshot=self.grounding_cache.snapshot(),
                    pool_snapshot=self.profile_pool.snapshot(),
                    reaped_stale_count=0,
                    stage_b_paused=STAGE_B_PAUSED,
                    elapsed_ms=round((time.perf_counter() - started) * 1000.0, 3),
                    isolation_receipt=isolation_receipt,
                )

        receipts: list[SeatExecutionReceipt] = []

        if len(specs) <= 1:
            for spec in specs:
                receipts.append(
                    self.run_seat(
                        spec,
                        observe=observe_factory(spec),
                        dispatch=dispatch_factory(spec),
                    )
                )
        else:
            with concurrent.futures.ThreadPoolExecutor(
                max_workers=len(specs),
                thread_name_prefix="gh-spine",
            ) as executor:
                futures = [
                    executor.submit(
                        self.run_seat,
                        spec,
                        observe=observe_factory(spec),
                        dispatch=dispatch_factory(spec),
                    )
                    for spec in specs
                ]
                for fut in concurrent.futures.as_completed(futures):
                    receipts.append(fut.result())

        # Preserve deterministic ordering matching input specs.
        order = {spec.seat_id: idx for idx, spec in enumerate(specs)}
        receipts.sort(key=lambda r: order.get(r.seat_id, len(specs)))

        succeeded = sum(1 for r in receipts if r.ok)
        paused = sum(1 for r in receipts if r.tier_b_paused or r.status == ChoreographyStatus.STAGE_B_PAUSED.value)
        rejected = sum(1 for r in receipts if r.status == ChoreographyStatus.REJECTED_BYPASS.value)
        failed = len(receipts) - succeeded - paused - rejected

        reap_res = self.profile_pool.reap_stale_leases()
        reaped_stale_count = int(reap_res.get("reaped_count", 0))

        return MultiSeatSpineReport(
            ok=failed == 0 and rejected == 0,
            run_id=run_id,
            seat_count=len(specs),
            succeeded_count=succeeded,
            paused_count=paused,
            failed_count=failed,
            rejected_count=rejected,
            seat_receipts=tuple(receipts),
            grounding_snapshot=self.grounding_cache.snapshot(),
            pool_snapshot=self.profile_pool.snapshot(),
            reaped_stale_count=reaped_stale_count,
            stage_b_paused=STAGE_B_PAUSED,
            elapsed_ms=round((time.perf_counter() - started) * 1000.0, 3),
            isolation_receipt=isolation_receipt,
        )
