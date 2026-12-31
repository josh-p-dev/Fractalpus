"""Unified Ghost Hands runtime coordinator.

Wires Ghost Hands closed-loop actuation, grounding, delta verification,
menu/hotkey discovery, deterministic playbook compilation/replay, SSRF and
platform-matrix guards, spatial UI memory gateway, Tier-B OS notifications,
loopback watch server, zero-focus-theft live proofs, UX crucible falsification,
and Bloodshot portable parity auditing into one cohesive runtime facade.

Pure Python 3.10+ stdlib plus internal ``fractalpus.*`` modules.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.bloodshot_runtime import audit_path as bloodshot_audit_path
from fractalpus.bloodshot_runtime import dispatch_python as bloodshot_dispatch_python
from fractalpus.bloodshot_runtime import query_parity as bloodshot_query_parity
from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    HeadroomSnapshot,
    probe_browser_headroom,
)
from fractalpus.ghost_hands.browser_farm import (
    dispatch_browser_farm as _dispatch_browser_farm,
)
from fractalpus.ghost_hands.cerebellum_playbook_compiler import (
    CerebellumPlaybookV1,
    ReplayOutcome,
    compile_playbook_from_traces,
)
from fractalpus.ghost_hands.cerebellum_playbook_compiler import (
    replay_playbook as replay_compiled_playbook,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    ClosedLoopStepResult,
    InputActionSpec,
    ObservationFrame,
)
from fractalpus.ghost_hands.continuous_purity_monitor import (
    ContinuousPurityMonitor,
    MonitorSnapshot,
)
from fractalpus.ghost_hands.delta_verifier import (
    DeltaVerificationResult,
    DeltaVerifier,
)
from fractalpus.ghost_hands.fabric_four_axis_proof import (
    FourAxisProofResult,
    run_four_axis_proof,
)
from fractalpus.ghost_hands.handoff_queue import HandoffQueue
from fractalpus.ghost_hands.live_fleet_scheduler import (
    HostHeadroom,
    LiveFleetScheduler,
    probe_host_headroom,
)
from fractalpus.ghost_hands.live_headroom_controller import (
    HeadroomDecision,
    HostTelemetry,
    LiveHeadroomController,
    sample_live_telemetry,
)
from fractalpus.ghost_hands.menu_hotkey_discovery import (
    MenuDiscoveryMatch,
    MenuHotkeyDiscovery,
    MenuTreeSnapshot,
    extract_menu_tree,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    MosaicConfig,
    MosaicRecorder,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    dispatch_mosaic_recorder as _dispatch_mosaic_recorder,
)
from fractalpus.ghost_hands.os_notifier import (
    NotificationReceipt,
    notify_tier_b_pause,
)
from fractalpus.ghost_hands.platform_matrix_ssrf_guard import (
    HardWallVerdict,
    PlatformMatrixReport,
    SSRFDecision,
    TabPauseController,
    check_five_hard_walls,
    check_ssrf_url,
    probe_platform_matrix,
)
from fractalpus.ghost_hands.prove_live import (
    get_cursor_pos,
    get_foreground_hwnd,
    run_prove_live,
)
from fractalpus.ghost_hands.spatial_ui_memory import (
    ActionAnchorBinding,
    ActionGateway,
    ActionGatewayDecision,
    SpatialElementAnchor,
    SpatialUIMemoryGraph,
)
from fractalpus.ghost_hands.visual_delta_bridge import (
    DirtyRegion,
    DirtyTile,
    TileDeltaResult,
    VisualDeltaCache,
    VisualDeltaTelemetry,
)
from fractalpus.ghost_hands.watch_server import (
    WatchServer,
    validate_loopback_host,
)

__all__ = [
    "WIRED_ORGAN_IDS",
    "GhostHandsRuntime",
    "create_runtime",
]

WIRED_ORGAN_IDS: tuple[str, ...] = (
    "fractalpus.bloodshot_runtime",
    "fractalpus.ghost_hands.browser_farm",
    "fractalpus.ghost_hands.cerebellum_playbook_compiler",
    "fractalpus.ghost_hands.closed_loop_agent",
    "fractalpus.ghost_hands.continuous_purity_monitor",
    "fractalpus.ghost_hands.delta_verifier",
    "fractalpus.ghost_hands.fabric_four_axis_proof",
    "fractalpus.ghost_hands.live_fleet_scheduler",
    "fractalpus.ghost_hands.live_headroom_controller",
    "fractalpus.ghost_hands.menu_hotkey_discovery",
    "fractalpus.ghost_hands.mosaic_recorder",
    "fractalpus.ghost_hands.os_notifier",
    "fractalpus.ghost_hands.platform_matrix_ssrf_guard",
    "fractalpus.ghost_hands.prove_live",
    "fractalpus.ghost_hands.spatial_ui_memory",
    "fractalpus.ghost_hands.visual_delta_bridge",
    "fractalpus.ghost_hands.watch_server",
)

_ORGAN_ID = "fractalpus.ghost_hands.runtime"


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class _RuntimeSpatialMemoryAdapter:
    """Adapter exposing :class:`SpatialUIMemoryGraph` to the UX crucible."""

    def __init__(self, graph: SpatialUIMemoryGraph) -> None:
        self._graph = graph

    def observe_scene(self, scene: Any) -> None:
        elements = [
            {
                "semantic_object_id": w.semantic_object_id,
                "element_fingerprint": w.element_fingerprint,
                "roi_norm_milli": w.roi_norm_milli,
                "metadata": {"label": w.label, "kind": w.kind},
            }
            for w in scene.widgets
        ]
        self._graph.upsert_observation(
            observation_id=f"scene:{scene.scene_id}:{scene.layout_version}",
            window_id=scene.window_id,
            frame_hash=scene.frame_hash,
            layout_version=scene.layout_version,
            elements=elements,
            dpi_scale=scene.dpi_scale,
        )

    def resolve_target(
        self,
        scene: Any,
        semantic_object_id: str,
    ) -> tuple[tuple[int, int, int, int] | None, float]:
        res = self._graph.query_anchor(
            semantic_object_id,
            window_id=scene.window_id,
            expected_layout_version=scene.layout_version,
            expected_frame_hash=scene.frame_hash,
        )
        if not res.found or res.anchor is None:
            self.observe_scene(scene)
            res = self._graph.query_anchor(
                semantic_object_id,
                window_id=scene.window_id,
                expected_layout_version=scene.layout_version,
                expected_frame_hash=scene.frame_hash,
            )
        if not res.found or res.anchor is None:
            return (None, 0.0)
        return (res.anchor.roi_norm_milli, 0.55 if res.anchor.occluded else 0.96)


class _RuntimeActionGatewayAdapter:
    """Adapter exposing :class:`ActionGateway` to the UX crucible."""

    def __init__(self, gateway: ActionGateway) -> None:
        self._gateway = gateway

    def check_pre_action(
        self,
        scene: Any,
        widget: Any,
        *,
        expected_layout_version: int,
        expected_frame_hash: str,
    ) -> tuple[bool, str]:
        binding = ActionAnchorBinding(
            semantic_object_id=widget.semantic_object_id,
            window_id=scene.window_id,
            layout_version=expected_layout_version,
            frame_hash=expected_frame_hash,
            modality="still",
        )
        decision = self._gateway.authorize_actuation(
            "click",
            binding,
            ui_text=f"{widget.label} {widget.injected_text or ''}".strip(),
        )
        return (decision.allowed, decision.reason)


class GhostHandsRuntime:
    """Live runtime orchestrator connecting Ghost Hands and Bloodshot organs."""

    def __init__(
        self,
        repo_root: Path | str | None = None,
        *,
        spatial_memory: SpatialUIMemoryGraph | None = None,
        action_gateway: ActionGateway | None = None,
        delta_verifier: DeltaVerifier | None = None,
        menu_discovery: MenuHotkeyDiscovery | None = None,
        tab_controller: TabPauseController | None = None,
        handoff_queue: HandoffQueue | None = None,
        fleet_scheduler: LiveFleetScheduler | None = None,
        headroom_controller: LiveHeadroomController | None = None,
        purity_monitor: ContinuousPurityMonitor | None = None,
        browser_farm: BrowserFarm | None = None,
        mosaic_recorder: MosaicRecorder | None = None,
        outcomes_log_path: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
        self.spatial_memory = spatial_memory if spatial_memory is not None else SpatialUIMemoryGraph()
        self.action_gateway = (
            action_gateway
            if action_gateway is not None
            else ActionGateway(self.spatial_memory)
        )
        self.delta_verifier = delta_verifier if delta_verifier is not None else DeltaVerifier()
        self.menu_discovery = menu_discovery if menu_discovery is not None else MenuHotkeyDiscovery()
        self.tab_controller = tab_controller if tab_controller is not None else TabPauseController()
        self.handoff_queue = (
            handoff_queue if handoff_queue is not None else HandoffQueue(repo_root=self.repo_root)
        )
        self._fleet_scheduler = fleet_scheduler
        self._headroom_controller = headroom_controller
        self._purity_monitor = purity_monitor
        self._browser_farm = browser_farm
        self._mosaic_recorder = mosaic_recorder
        if outcomes_log_path is None:
            self.outcomes_log_path = self.repo_root / ".ops" / "ghost_hands_outcomes.jsonl"
        else:
            raw_out = Path(outcomes_log_path)
            self.outcomes_log_path = raw_out if raw_out.is_absolute() else self.repo_root / raw_out
        self._log_lock = threading.Lock()

    def _record_outcome(
        self,
        command: str,
        *,
        ok: bool,
        backend: str = "ghost_hands_runtime",
        latency_ms: float = 0.0,
        detail: Mapping[str, Any] | None = None,
        provenance: str = "live_execution",
    ) -> None:
        record: dict[str, Any] = {
            "timestamp_utc": _utc_now_iso(),
            "command": str(command),
            "backend": str(backend),
            "task_success": bool(ok),
            "ok": bool(ok),
            "action_latency_ms": round(float(latency_ms), 3),
            "provenance": provenance,
        }
        if detail:
            record["detail"] = dict(detail)
        with self._log_lock:
            try:
                self.outcomes_log_path.parent.mkdir(parents=True, exist_ok=True)
                with self.outcomes_log_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(record, ensure_ascii=False, default=str) + "\n")
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Platform matrix, SSRF, and hard-wall guards
    # ------------------------------------------------------------------

    def probe_platform(
        self,
        os_override: str | None = None,
        *,
        probe_overrides: Mapping[str, bool] | None = None,
    ) -> PlatformMatrixReport:
        """Probe honest cross-OS Ghost Hands backend availability."""
        return probe_platform_matrix(os_override, probe_overrides=probe_overrides)

    # ------------------------------------------------------------------
    # 64x64 Visual Delta Cache (Pure-Blood S0 + fail-closed fallback)
    # ------------------------------------------------------------------

    def get_visual_delta_cache(self) -> VisualDeltaCache:
        """Return the runtime's shared 64x64 visual delta cache."""
        cache = getattr(self, "_visual_delta_cache", None)
        if cache is None:
            cache = VisualDeltaCache()
            self._visual_delta_cache = cache
        return cache

    def diff_visual_frame(
        self,
        surface_id: str,
        frame_bytes: bytes,
        width: int,
        height: int,
        *,
        agent_id: str = "ghost_hands_runtime",
        channels: int = 4,
        now_ms: int | None = None,
        ttl_ms: int | None = None,
        vision_callback: Callable[[str, list[DirtyTile]], dict[tuple[int, int], str]] | None = None,
    ) -> TileDeltaResult:
        """Deduplicate 64x64 tiles for a desktop surface frame."""
        return self.get_visual_delta_cache().process_frame(
            surface_id,
            frame_bytes,
            width,
            height,
            agent_id=agent_id,
            channels=channels,
            now_ms=now_ms,
            ttl_ms=ttl_ms,
            vision_callback=vision_callback,
        )

    def invalidate_visual_regions(
        self,
        surface_id: str,
        regions: list[DirtyRegion],
        *,
        now_ms: int | None = None,
    ) -> list[tuple[int, int]]:
        """Invalidate localized dirty regions in the runtime visual delta cache."""
        return self.get_visual_delta_cache().invalidate_regions(
            surface_id, regions, now_ms=now_ms
        )

    def visual_delta_telemetry(self) -> VisualDeltaTelemetry:
        """Return visual delta cache hit/miss/savings telemetry."""
        return self.get_visual_delta_cache().telemetry()

    def check_target_url(
        self,
        url: str,
        *,
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Sequence[str]] | None = None,
        redirect_chain: Sequence[str] = (),
    ) -> SSRFDecision:
        """Validate a target URL through the S0 SSRF guard."""
        return check_ssrf_url(
            url,
            allow_loopback_hosts=allow_loopback_hosts,
            resolver=resolver,
            redirect_chain=redirect_chain,
        )

    def check_hard_walls(
        self,
        action_text: str,
        url: str = "",
        *,
        context: Mapping[str, Any] | None = None,
    ) -> HardWallVerdict:
        """Evaluate the 5 immutable standing hard walls against an action/context."""
        payload: dict[str, Any] = {
            "action": action_text,
            "url": url,
            "text": f"{action_text} {url}".strip(),
        }
        if context:
            payload["context"] = dict(context)
        return check_five_hard_walls(payload)

    # ------------------------------------------------------------------
    # Spatial UI memory & fail-closed action gateway
    # ------------------------------------------------------------------

    def record_spatial_observation(
        self,
        observation_id: str,
        window_id: str,
        frame_hash: str,
        layout_version: int,
        elements: Sequence[Mapping[str, Any]],
        *,
        dpi_scale: float = 1.0,
        modality: str = "still",
    ) -> list[SpatialElementAnchor]:
        """Record a UI observation into the runtime spatial memory graph."""
        return self.spatial_memory.upsert_observation(
            observation_id,
            window_id,
            frame_hash,
            layout_version,
            elements,
            dpi_scale=dpi_scale,
            modality=modality,
        )

    def authorize_spatial_action(
        self,
        action_kind: str,
        binding: ActionAnchorBinding,
        *,
        ui_text: str = "",
        context: Mapping[str, Any] | None = None,
        actuator: Callable[[], Any] | None = None,
        rollback_fn: Callable[[], Any] | None = None,
        now_ms: int | None = None,
    ) -> ActionGatewayDecision:
        """Authorize (and optionally execute) an action through the fail-closed gateway."""
        return self.action_gateway.authorize_actuation(
            action_kind,
            binding,
            ui_text=ui_text,
            context=context,
            actuator=actuator,
            rollback_fn=rollback_fn,
            now_ms=now_ms,
        )

    # ------------------------------------------------------------------
    # Menu/hotkey discovery, delta verification & closed-loop actuation
    # ------------------------------------------------------------------

    def extract_menu_snapshot(
        self,
        hwnd: int | None = None,
        *,
        window_title: str = "",
        uia_tree: Any = None,
        menu_provider: Callable[..., Any] | None = None,
    ) -> MenuTreeSnapshot:
        """Extract a live or injected window menu hierarchy snapshot."""
        return extract_menu_tree(
            hwnd,
            window_title=window_title,
            uia_tree=uia_tree,
            menu_provider=menu_provider,
        )

    def resolve_menu_intent(
        self,
        intent: str,
        target: MenuTreeSnapshot | Sequence[Any] | int | None = None,
        *,
        min_score: float | None = None,
        allow_command_palette: bool = True,
        uia_tree: Any = None,
    ) -> MenuDiscoveryMatch | None:
        """Resolve an action intent to a menu item or hotkey at zero cost."""
        return self.menu_discovery.resolve(
            intent,
            target,
            min_score=min_score,
            allow_command_palette=allow_command_palette,
            uia_tree=uia_tree,
        )

    def verify_action_delta(
        self,
        *,
        before_png: bytes | bytearray | str | Path | None = None,
        after_png: bytes | bytearray | str | Path | None = None,
        roi_bbox_px: tuple[int, int, int, int] | None = None,
        before_uia: Mapping[str, Any] | None = None,
        after_uia: Mapping[str, Any] | None = None,
        artifact_path: str | Path | None = None,
        use_jev_score: bool = False,
        sensitive_regions: Sequence[tuple[int, int, int, int]] | None = None,
    ) -> DeltaVerificationResult:
        """Verify an objective post-action behavioral delta."""
        return self.delta_verifier.verify(
            before_png=before_png,
            after_png=after_png,
            roi_bbox_px=roi_bbox_px,
            before_uia=before_uia,
            after_uia=after_uia,
            artifact_path=artifact_path,
            use_jev_score=use_jev_score,
            sensitive_regions=sensitive_regions,
        )

    def create_closed_loop_agent(
        self,
        *,
        element_store: Any = None,
        som_grounder: Any = None,
        visual_pyramid: Any = None,
        observer: Callable[[], ObservationFrame] | None = None,
        actuator: Callable[[InputActionSpec, dict[str, Any]], dict[str, Any]] | None = None,
        app_origin: str = "desktop://universal",
        route_pattern: str = "/",
        viewport_hash: str = "default",
        max_retries: int = 2,
    ) -> ClosedLoopAgent:
        """Build a :class:`ClosedLoopAgent` wired with runtime discovery and verifier."""
        return ClosedLoopAgent(
            element_store=element_store,
            menu_discovery=self.menu_discovery,
            som_grounder=som_grounder,
            visual_pyramid=visual_pyramid,
            delta_verifier=self.delta_verifier,
            observer=observer,
            actuator=actuator,
            app_origin=app_origin,
            route_pattern=route_pattern,
            viewport_hash=viewport_hash,
            max_retries=max_retries,
        )

    def run_closed_loop_step(
        self,
        action: InputActionSpec,
        *,
        observation: ObservationFrame | None = None,
        post_observation: ObservationFrame | None = None,
        agent: ClosedLoopAgent | None = None,
        record_outcome: bool = True,
    ) -> ClosedLoopStepResult:
        """Execute a single closed-loop step and optionally persist an outcome receipt."""
        t0 = time.perf_counter()
        active_agent = agent if agent is not None else self.create_closed_loop_agent()
        result = active_agent.step(
            action,
            observation=observation,
            post_observation=post_observation,
        )
        if record_outcome:
            self._record_outcome(
                "closed_loop_step",
                ok=result.success,
                backend="closed_loop_agent",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={
                    "grounding_source": result.grounding_source,
                    "paused": result.paused,
                    "wall_triggered": result.wall_triggered,
                },
            )
        return result

    # ------------------------------------------------------------------
    # Deterministic cerebellum playbook compiler & replayer
    # ------------------------------------------------------------------

    def compile_playbook(
        self,
        traces: Sequence[Mapping[str, Any]],
        *,
        playbook_id: str,
        min_repeats: int = 3,
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Any] | None = None,
    ) -> CerebellumPlaybookV1:
        """Compile repeated successful traces into a tamper-evident playbook."""
        return compile_playbook_from_traces(
            traces,
            playbook_id=playbook_id,
            min_repeats=min_repeats,
            allow_loopback_hosts=allow_loopback_hosts,
            resolver=resolver,
        )

    def replay_playbook(
        self,
        playbook: CerebellumPlaybookV1,
        *,
        params: Mapping[str, Any] | None = None,
        current_ui_state: Mapping[str, Any],
        tab_id: str = "tab_1",
        allow_loopback_hosts: Sequence[str] = (),
        resolver: Callable[[str], Any] | None = None,
        step_executor: Callable[[dict[str, Any]], Mapping[str, Any]] | None = None,
        record_outcome: bool = True,
    ) -> ReplayOutcome:
        """Replay a compiled playbook with SSRF checks and per-tab Tier-B isolation."""
        t0 = time.perf_counter()
        if self.tab_controller.get_tab(tab_id) is None:
            self.tab_controller.register_tab(tab_id)
        outcome = replay_compiled_playbook(
            playbook,
            params=params,
            current_ui_state=current_ui_state,
            tab_id=tab_id,
            tab_controller=self.tab_controller,
            allow_loopback_hosts=allow_loopback_hosts,
            resolver=resolver,
            step_executor=step_executor,
        )
        if record_outcome:
            self._record_outcome(
                "playbook_replay",
                ok=outcome.status == "replayed_zero_cost",
                backend="cerebellum_playbook_compiler",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                detail={
                    "playbook_id": outcome.playbook_id,
                    "status": outcome.status,
                    "steps_executed": outcome.steps_executed,
                },
            )
        return outcome

    # ------------------------------------------------------------------
    # Tier-B OS notifications & loopback Watch server
    # ------------------------------------------------------------------

    def notify_pause(
        self,
        surface_id: str,
        handoff_id: str,
        wall_reason: str,
        *,
        step_narration: str = "",
        platform_name: str | None = None,
        popen_fn: Any = None,
        which_fn: Any = None,
        stderr_stream: Any = None,
    ) -> NotificationReceipt:
        """Dispatch a non-blocking OS notification for a Tier-B pause."""
        return notify_tier_b_pause(
            surface_id,
            handoff_id,
            wall_reason,
            step_narration=step_narration,
            platform_name=platform_name,
            popen_fn=popen_fn,
            which_fn=which_fn,
            stderr_stream=stderr_stream,
        )

    def create_watch_server(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        target_fps: float = 4.0,
        token: str | None = None,
        notifier: Any = None,
    ) -> WatchServer:
        """Create an authenticated, loopback-only :class:`WatchServer`."""
        safe_host = validate_loopback_host(host)
        active_notifier = notifier if notifier is not None else self.notify_pause
        return WatchServer(
            host=safe_host,
            port=port,
            handoff_queue=self.handoff_queue,
            repo_root=self.repo_root,
            target_fps=target_fps,
            token=token,
            notifier=active_notifier,
        )

    # ------------------------------------------------------------------
    # Live zero-focus-theft proof harness
    # ------------------------------------------------------------------

    def snapshot_focus_and_cursor(self) -> dict[str, Any]:
        """Capture foreground window handle and cursor coordinates without mutating focus."""
        return {
            "foreground_hwnd": get_foreground_hwnd(),
            "cursor_pos": get_cursor_pos(),
        }

    def run_live_proof(
        self,
        *,
        output_dir: str | Path | None = None,
        timeout_sec: float = 60.0,
    ) -> dict[str, Any]:
        """Run the end-to-end zero-focus-theft native + browser live proof harness."""
        return run_prove_live(
            output_dir=output_dir,
            timeout_sec=timeout_sec,
            repo_root=self.repo_root,
        )

    # ------------------------------------------------------------------
    # UX Crucible & Bloodshot portable parity runtime
    # ------------------------------------------------------------------

    def query_bloodshot_parity(self, topic: str = "all") -> dict[str, Any]:
        """Query the portable Bloodshot WGSL/MetalRT parity catalog."""
        return bloodshot_query_parity(topic)

    def audit_bloodshot(
        self,
        target_path: str | Path,
        *,
        target_mode: str = "portable",
    ) -> dict[str, Any]:
        """Lint a ``.blood`` file or film directory for portable parity issues."""
        return bloodshot_audit_path(target_path, target_mode)

    def dispatch_bloodshot(self, argv: list[str]) -> int:
        """Dispatch a ``fractalpus bloodshot`` subcommand via the Python runtime."""
        return bloodshot_dispatch_python(argv)

    # ------------------------------------------------------------------
    # Fleet scheduler, headroom controller, purity monitor, 4-axis proof & showcase
    # ------------------------------------------------------------------

    def get_fleet_scheduler(self) -> LiveFleetScheduler:
        """Return the runtime's dynamic, cap-free live fleet scheduler."""
        if self._fleet_scheduler is None:
            self._fleet_scheduler = LiveFleetScheduler()
        return self._fleet_scheduler

    def probe_fleet_headroom(self) -> HostHeadroom:
        """Probe live host compute/memory headroom via the fleet scheduler."""
        return probe_host_headroom()

    def get_headroom_controller(self) -> LiveHeadroomController:
        """Return the runtime's AIMD live headroom & backpressure controller."""
        if self._headroom_controller is None:
            self._headroom_controller = LiveHeadroomController()
        return self._headroom_controller

    def sample_headroom_telemetry(
        self,
        *,
        prefer_gpu: bool = True,
        gpu_device_index: int | None = None,
        http_429_count: int = 0,
        retry_after_seconds: float | None = None,
    ) -> HostTelemetry:
        """Sample live host RAM, CPU, GPU, and API 429 telemetry."""
        return sample_live_telemetry(
            prefer_gpu=prefer_gpu,
            gpu_device_index=gpu_device_index,
            http_429_count=http_429_count,
            retry_after_seconds=retry_after_seconds,
        )

    def evaluate_headroom(
        self,
        telemetry: HostTelemetry | None = None,
        *,
        now: float | None = None,
    ) -> HeadroomDecision:
        """Evaluate an AIMD concurrency window decision from live or supplied telemetry."""
        ctrl = self.get_headroom_controller()
        if telemetry is None:
            telemetry = self.sample_headroom_telemetry()
        return ctrl.update(telemetry, now=now)

    def get_purity_monitor(self) -> ContinuousPurityMonitor:
        """Return the runtime's cross-session Canon Law 1 purity monitor."""
        if self._purity_monitor is None:
            self._purity_monitor = ContinuousPurityMonitor()
        return self._purity_monitor

    def purity_monitor_snapshot(self) -> MonitorSnapshot:
        """Return an immutable snapshot of the continuous purity monitor state."""
        return self.get_purity_monitor().snapshot()

    def run_fabric_four_axis_proof(self, **kwargs: Any) -> FourAxisProofResult:
        """Run the 4-axis compounding proof benchmark on SharedWorldStateFabric."""
        return run_four_axis_proof(**kwargs)

    # ------------------------------------------------------------------
    # Isolated browser farm & multi-seat mosaic recorder
    # ------------------------------------------------------------------

    def get_browser_farm(self) -> BrowserFarm:
        """Return the runtime's isolated, hardware-only browser farm."""
        if self._browser_farm is None:
            self._browser_farm = BrowserFarm(repo_root=self.repo_root)
        return self._browser_farm

    def probe_browser_farm_headroom(
        self,
        *,
        per_browser_ram_mb: float = 256.0,
    ) -> HeadroomSnapshot:
        """Probe live host RAM/CPU headroom for isolated browser farm seats."""
        return probe_browser_headroom(per_browser_ram_mb=per_browser_ram_mb)

    def dispatch_browser_farm(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a browser farm command through the runtime's farm instance."""
        return _dispatch_browser_farm(action, payload, farm=self.get_browser_farm())

    def get_mosaic_recorder(
        self,
        *,
        config: MosaicConfig | None = None,
    ) -> MosaicRecorder:
        """Return the runtime's fail-closed multi-seat mosaic recorder."""
        if self._mosaic_recorder is None:
            self._mosaic_recorder = MosaicRecorder(config=config, repo_root=self.repo_root)
        return self._mosaic_recorder

    def dispatch_mosaic_recorder(
        self,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Dispatch a mosaic recorder command through the runtime's recorder instance."""
        return _dispatch_mosaic_recorder(action, payload, recorder=self.get_mosaic_recorder())

    def status(self) -> dict[str, Any]:
        """Return a structured runtime status snapshot across wired organs."""
        platform_report = self.probe_platform()
        return {
            "organ_id": _ORGAN_ID,
            "repo_root": str(self.repo_root),
            "outcomes_log_path": str(self.outcomes_log_path),
            "wired_organs": list(WIRED_ORGAN_IDS),
            "detected_os": platform_report.detected_os,
            "active_backends": list(platform_report.active_backends),
            "spatial_event_count": len(self.spatial_memory.events),
            "tab_snapshot": self.tab_controller.snapshot(),
            "purity_monitor_initialized": self._purity_monitor is not None,
            "fleet_scheduler_initialized": self._fleet_scheduler is not None,
            "headroom_controller_initialized": self._headroom_controller is not None,
            "browser_farm_initialized": self._browser_farm is not None,
            "mosaic_recorder_initialized": self._mosaic_recorder is not None,
        }


def create_runtime(
    repo_root: Path | str | None = None,
    **kwargs: Any,
) -> GhostHandsRuntime:
    """Create a configured :class:`GhostHandsRuntime` instance."""
    return GhostHandsRuntime(repo_root=repo_root, **kwargs)
