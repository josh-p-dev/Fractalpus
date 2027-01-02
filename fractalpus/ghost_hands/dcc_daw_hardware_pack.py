"""4-Gear Real-Computer Studio Pack for DCC 3D Staging & DAW Audio Scoring.

Enforces Canon Law 1 (genuine OS hardware input only; hard-rejects software/DOM/CLI/IPC
bypasses) and the 5 Immutable Standing Human Authority Hard Walls across a 4-gear loop:

- **Gear S0 (Deterministic):** local pre-flight checks, hardware purity enforcement,
  step schema validation, target window/app checks, and deliverable path/privacy
  rails (``execution_kind="local_zero_cost"``, ``cost_usd=0.0``).
- **Gear S1 (Hosted ``jev-1.16.0`` Vision):** redacted screenshot verification/routing
  via an injectable callable (``execution_kind="hosted_api"``).
- **Gear S2 (DeepSeek ``:floor`` planner):** workflow planning/recovery via an
  injectable callable (``execution_kind="hosted_api"``).
- **Gear S2.5 (Harness Verification):** verifies real hardware action receipts and
  pixel/artifact delta before marking any step complete. Fails closed on blank or
  unverified deltas.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.closed_loop_agent import (
    CLOSED_LOOP_HARD_WALLS,
    CanonLawViolationError,
    InputActionSpec,
    ObservationFrame,
    check_canon_law_1,
    compute_pixel_delta_ratio,
    detect_hard_wall,
    redact_png_regions,
)

__all__ = [
    "ALLOWED_HARDWARE_ACTIONS",
    "DEFAULT_DEEPSEEK_PLANNER_MODEL",
    "FORBIDDEN_STUDIO_BYPASSES",
    "SUPPORTED_STUDIO_APPS",
    "GearReceipt",
    "StudioPackResult",
    "StudioStep",
    "StudioStepResult",
    "StudioWorkflowPack",
    "build_daw_audio_scoring_pack",
    "build_dcc_3d_staging_pack",
    "run_studio_hardware_pack",
    "validate_studio_deliverable_path",
    "validate_studio_step_purity",
]

ALLOWED_HARDWARE_ACTIONS: frozenset[str] = frozenset(
    {
        "mouse_move",
        "mouse_click",
        "mouse_double_click",
        "mouse_drag",
        "mouse_scroll",
        "key_press",
        "key_combo",
        "type_text",
        "focus_isolated_window",
    }
)

FORBIDDEN_STUDIO_BYPASSES: tuple[str, ...] = (
    "bpy",
    "--background",
    "-renderproject",
    "fluidsynth",
    "cdp_js",
    "runtime_evaluate",
    "wm_settext",
    "osc_bypass",
    "rpc_bypass",
    "cli_bypass",
)

SUPPORTED_STUDIO_APPS: frozenset[str] = frozenset({"dcc_3d", "daw_audio"})

DEFAULT_DEEPSEEK_PLANNER_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
_DEFAULT_JEV_VISION_COST_USD = 0.0004
_DEFAULT_PLANNER_COST_USD = 0.0020

_PRIVATE_PATH_MARKERS: tuple[str, ...] = (
    ".ssh",
    ".gnupg",
    "id_rsa",
    "id_ed25519",
    "credentials.json",
    "keystore",
)

VisionHook = Callable[["StudioStep", bytes], Mapping[str, Any]]
PlannerHook = Callable[["StudioStep", Mapping[str, Any]], Mapping[str, Any]]
HardwareExecutor = Callable[["StudioStep", ObservationFrame], Mapping[str, Any]]


@dataclass(frozen=True)
class StudioStep:
    """Single hardware-only studio workflow step for a DCC 3D or DAW audio app."""

    step_id: str
    app: str  # "dcc_3d" | "daw_audio"
    action_type: str
    intent: str
    text: str | None = None
    command: str = ""
    expected_window_substring: str = ""
    expected_artifact_path: str | None = None
    sensitive_regions: tuple[Any, ...] = ()
    wall_signals: tuple[str, ...] = ()
    require_pixel_delta: bool = True
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class StudioWorkflowPack:
    """Typed collection of hardware-only steps for a studio deliverable."""

    pack_id: str
    app: str
    title: str
    steps: tuple[StudioStep, ...]
    deliverable_path: str | None = None


@dataclass(frozen=True)
class GearReceipt:
    """Honest provenance & cost receipt for a single gear execution."""

    gear: str  # "S0" | "S1" | "S2" | "S2.5"
    status: str  # "ok" | "skipped" | "paused" | "failed"
    execution_kind: str  # "local_zero_cost" | "hosted_api"
    cost_usd: float
    duration_ms: float
    model: str | None = None
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "gear": self.gear,
            "status": self.status,
            "execution_kind": self.execution_kind,
            "cost_usd": float(self.cost_usd),
            "duration_ms": float(self.duration_ms),
            "model": self.model,
            "reason": self.reason,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class StudioStepResult:
    """Execution outcome for one :class:`StudioStep`."""

    step_id: str
    success: bool
    paused: bool
    wall_triggered: str | None
    dispatched: bool
    pixel_delta_ratio: float
    artifact_verified: bool
    execution_kind: str
    cost_usd: float
    reason: str
    redacted_region_count: int = 0
    gears: tuple[GearReceipt, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "success": bool(self.success),
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "dispatched": bool(self.dispatched),
            "pixel_delta_ratio": float(self.pixel_delta_ratio),
            "artifact_verified": bool(self.artifact_verified),
            "execution_kind": self.execution_kind,
            "cost_usd": float(self.cost_usd),
            "reason": self.reason,
            "redacted_region_count": int(self.redacted_region_count),
            "gears": [g.to_dict() for g in self.gears],
        }


@dataclass(frozen=True)
class StudioPackResult:
    """Aggregate result for a full :class:`StudioWorkflowPack` run."""

    pack_id: str
    app: str
    success: bool
    paused: bool
    wall_triggered: str | None
    total_cost_usd: float
    execution_kind: str
    step_results: tuple[StudioStepResult, ...]
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "pack_id": self.pack_id,
            "app": self.app,
            "success": bool(self.success),
            "paused": bool(self.paused),
            "wall_triggered": self.wall_triggered,
            "total_cost_usd": float(self.total_cost_usd),
            "execution_kind": self.execution_kind,
            "step_results": [r.to_dict() for r in self.step_results],
            "reason": self.reason,
        }


def validate_studio_deliverable_path(path: str | None) -> str | None:
    """Validate a deliverable path against obvious secret/keystore leakage.

    Returns an error reason string if blocked, or ``None`` if safe.
    """
    if not path:
        return None
    low = path.replace("\\", "/").lower()
    for marker in _PRIVATE_PATH_MARKERS:
        if marker in low:
            return f"privacy_rail_blocked_path:{marker}"
    return None


def _to_input_action(step: StudioStep) -> InputActionSpec:
    meta = dict(step.metadata)
    if step.command:
        meta.setdefault("command", step.command)
    return InputActionSpec(
        intent=step.intent,
        action_type=step.action_type,
        text=step.text,
        expected_artifact_path=step.expected_artifact_path,
        sensitive_regions=step.sensitive_regions,
        wall_signals=step.wall_signals,
        metadata=meta,
    )


def validate_studio_step_purity(step: StudioStep) -> None:
    """Enforce Canon Law 1 strictly on a :class:`StudioStep`.

    Raises :class:`CanonLawViolationError` if the action attempts any forbidden
    software/DOM/CLI/IPC bypass or uses a non-hardware action type.
    """
    if step.app.strip().lower() not in SUPPORTED_STUDIO_APPS:
        raise CanonLawViolationError(
            f"unsupported_studio_app:{step.app}",
            f"Unsupported studio app {step.app!r}; expected one of {sorted(SUPPORTED_STUDIO_APPS)}",
        )

    haystack_parts = [step.action_type, step.intent, step.command]
    for key in ("driver", "channel", "method", "bypass", "mode", "backend", "command"):
        val = step.metadata.get(key)
        if val is not None:
            haystack_parts.append(str(val))
    haystack = " ".join(haystack_parts).lower()

    for forbidden in FORBIDDEN_STUDIO_BYPASSES:
        if forbidden in haystack:
            raise CanonLawViolationError(
                forbidden,
                f"Canon Law 1 violation in step {step.step_id!r}: forbidden bypass {forbidden!r}",
            )

    action = _to_input_action(step)
    agent_hit = check_canon_law_1(action, step.metadata)
    if agent_hit is not None:
        raise CanonLawViolationError(
            agent_hit,
            f"Canon Law 1 violation in step {step.step_id!r}: forbidden bypass {agent_hit!r}",
        )

    if step.action_type not in ALLOWED_HARDWARE_ACTIONS:
        raise CanonLawViolationError(
            f"non_hardware_action:{step.action_type}",
            (
                f"Canon Law 1 violation in step {step.step_id!r}: "
                f"action_type {step.action_type!r} is not in ALLOWED_HARDWARE_ACTIONS"
            ),
        )

    from fractalpus.ghost_hands.dcc_daw_pack_canon_verifier import (
        scan_step_canon_bypasses,
    )

    findings = scan_step_canon_bypasses(step)
    if findings:
        first = findings[0]
        raise CanonLawViolationError(
            first.family,
            (
                f"Canon Law 1 violation in step {step.step_id!r}: "
                f"forbidden bypass {first.family!r} ({first.evidence!r}) in {first.field_name}"
            ),
        )


def _check_artifact_receipt(path: str | None) -> bool:
    if not path:
        return False
    p = Path(path)
    try:
        return p.is_file() and p.stat().st_size > 0
    except OSError:
        return False


def _run_step(
    step: StudioStep,
    before_obs: ObservationFrame,
    *,
    executor: HardwareExecutor,
    observer: Callable[[], ObservationFrame] | None = None,
    vision_hook: VisionHook | None = None,
    planner_hook: PlannerHook | None = None,
    vision_model: str = HOSTED_JEV_MODEL_ID,
    planner_model: str = DEFAULT_DEEPSEEK_PLANNER_MODEL,
    min_pixel_delta: float = 0.0001,
) -> StudioStepResult:
    gears: list[GearReceipt] = []
    total_cost = 0.0
    execution_kind = "local_zero_cost"
    redacted_count = 0

    # --- Gear S0: Deterministic Pre-Flight, Hard Walls, Canon Law 1 ---
    t0 = time.perf_counter()
    if not step.step_id or not step.intent:
        dur = (time.perf_counter() - t0) * 1000.0
        gears.append(
            GearReceipt(
                gear="S0",
                status="failed",
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                duration_ms=dur,
                reason="invalid_step_schema",
            )
        )
        return StudioStepResult(
            step_id=step.step_id,
            success=False,
            paused=False,
            wall_triggered=None,
            dispatched=False,
            pixel_delta_ratio=0.0,
            artifact_verified=False,
            execution_kind="local_zero_cost",
            cost_usd=0.0,
            reason="invalid_step_schema",
            gears=tuple(gears),
        )

    path_err = validate_studio_deliverable_path(step.expected_artifact_path)
    if path_err is not None:
        dur = (time.perf_counter() - t0) * 1000.0
        wall = "secret_keystore_or_private_key_access"
        gears.append(
            GearReceipt(
                gear="S0",
                status="paused",
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                duration_ms=dur,
                reason=path_err,
            )
        )
        return StudioStepResult(
            step_id=step.step_id,
            success=False,
            paused=True,
            wall_triggered=wall,
            dispatched=False,
            pixel_delta_ratio=0.0,
            artifact_verified=False,
            execution_kind="local_zero_cost",
            cost_usd=0.0,
            reason=path_err,
            gears=tuple(gears),
        )

    action = _to_input_action(step)
    wall = detect_hard_wall(action, before_obs)
    if wall is not None:
        dur = (time.perf_counter() - t0) * 1000.0
        gears.append(
            GearReceipt(
                gear="S0",
                status="paused",
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                duration_ms=dur,
                reason=f"hard_wall:{wall}",
                details={"hard_walls": list(CLOSED_LOOP_HARD_WALLS)},
            )
        )
        return StudioStepResult(
            step_id=step.step_id,
            success=False,
            paused=True,
            wall_triggered=wall,
            dispatched=False,
            pixel_delta_ratio=0.0,
            artifact_verified=False,
            execution_kind="local_zero_cost",
            cost_usd=0.0,
            reason=f"hard_wall:{wall}",
            gears=tuple(gears),
        )

    # Strict Canon Law 1 check (raises CanonLawViolationError on violation).
    validate_studio_step_purity(step)

    if (
        step.expected_window_substring
        and before_obs.window_title
        and step.expected_window_substring.lower() not in before_obs.window_title.lower()
    ):
            dur = (time.perf_counter() - t0) * 1000.0
            gears.append(
                GearReceipt(
                    gear="S0",
                    status="failed",
                    execution_kind="local_zero_cost",
                    cost_usd=0.0,
                    duration_ms=dur,
                    reason="target_window_mismatch",
                )
            )
            return StudioStepResult(
                step_id=step.step_id,
                success=False,
                paused=False,
                wall_triggered=None,
                dispatched=False,
                pixel_delta_ratio=0.0,
                artifact_verified=False,
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                reason="target_window_mismatch",
                gears=tuple(gears),
            )

    gears.append(
        GearReceipt(
            gear="S0",
            status="ok",
            execution_kind="local_zero_cost",
            cost_usd=0.0,
            duration_ms=(time.perf_counter() - t0) * 1000.0,
            reason="preflight_purity_and_walls_ok",
        )
    )

    # --- Gear S1: Hosted jev-1.16.0 Vision (redacted PNG, injectable hook) ---
    need_planner = False
    if vision_hook is not None and before_obs.frame_png:
        t1 = time.perf_counter()
        redacted_png, n_red = redact_png_regions(before_obs.frame_png, step.sensitive_regions)
        redacted_count += n_red
        vision_res = dict(vision_hook(step, redacted_png) or {})
        v_cost = float(vision_res.get("cost_usd", _DEFAULT_JEV_VISION_COST_USD))
        total_cost += v_cost
        execution_kind = "hosted_api"
        v_ok = bool(vision_res.get("ok", True))
        need_planner = not v_ok or bool(vision_res.get("escalate_to_s2", False))
        gears.append(
            GearReceipt(
                gear="S1",
                status="ok" if v_ok else "failed",
                execution_kind="hosted_api",
                cost_usd=v_cost,
                duration_ms=(time.perf_counter() - t1) * 1000.0,
                model=vision_model,
                reason=str(vision_res.get("reason") or ("vision_verified" if v_ok else "vision_escalate")),
                details={"redacted_region_count": n_red},
            )
        )
    else:
        gears.append(
            GearReceipt(
                gear="S1",
                status="skipped",
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                duration_ms=0.0,
                model=vision_model,
                reason="no_vision_hook_or_frame",
            )
        )

    # --- Gear S2: DeepSeek :floor Planner / Recovery (injectable hook) ---
    if need_planner and planner_hook is not None:
        t2 = time.perf_counter()
        plan_res = dict(planner_hook(step, {"window_title": before_obs.window_title}) or {})
        p_cost = float(plan_res.get("cost_usd", _DEFAULT_PLANNER_COST_USD))
        total_cost += p_cost
        execution_kind = "hosted_api"
        p_ok = bool(plan_res.get("ok", True))
        gears.append(
            GearReceipt(
                gear="S2",
                status="ok" if p_ok else "failed",
                execution_kind="hosted_api",
                cost_usd=p_cost,
                duration_ms=(time.perf_counter() - t2) * 1000.0,
                model=planner_model,
                reason=str(plan_res.get("reason") or ("planner_recovered" if p_ok else "planner_failed")),
            )
        )
        if not p_ok:
            return StudioStepResult(
                step_id=step.step_id,
                success=False,
                paused=False,
                wall_triggered=None,
                dispatched=False,
                pixel_delta_ratio=0.0,
                artifact_verified=False,
                execution_kind=execution_kind,
                cost_usd=total_cost,
                reason="planner_failed",
                redacted_region_count=redacted_count,
                gears=tuple(gears),
            )
    else:
        gears.append(
            GearReceipt(
                gear="S2",
                status="skipped",
                execution_kind="local_zero_cost",
                cost_usd=0.0,
                duration_ms=0.0,
                model=planner_model,
                reason="planner_not_needed" if not need_planner else "no_planner_hook",
            )
        )

    # --- Execute via Hardware Input ---
    exec_res = dict(executor(step, before_obs) or {})
    if not bool(exec_res.get("ok", False)):
        return StudioStepResult(
            step_id=step.step_id,
            success=False,
            paused=False,
            wall_triggered=None,
            dispatched=False,
            pixel_delta_ratio=0.0,
            artifact_verified=False,
            execution_kind=execution_kind,
            cost_usd=total_cost,
            reason=str(exec_res.get("reason") or "hardware_execution_failed"),
            redacted_region_count=redacted_count,
            gears=tuple(gears),
        )

    # --- Gear S2.5: Harness Verification (hardware receipt + pixel/artifact delta) ---
    t25 = time.perf_counter()
    after_obs = observer() if observer is not None else before_obs
    pixel_delta = 0.0
    if before_obs.frame_png and after_obs.frame_png:
        pixel_delta = compute_pixel_delta_ratio(before_obs.frame_png, after_obs.frame_png)
    artifact_ok = _check_artifact_receipt(step.expected_artifact_path)
    hardware_receipt_ok = bool(exec_res.get("hardware_write", True))

    verified = hardware_receipt_ok and (
        (pixel_delta >= min_pixel_delta) or artifact_ok
    )
    if not step.require_pixel_delta and hardware_receipt_ok:
        verified = True

    before_sha = hashlib.sha256(before_obs.frame_png).hexdigest()[:16] if before_obs.frame_png else None
    after_sha = hashlib.sha256(after_obs.frame_png).hexdigest()[:16] if after_obs.frame_png else None
    reason = "verified" if verified else "unverified_blank_delta"
    gears.append(
        GearReceipt(
            gear="S2.5",
            status="ok" if verified else "failed",
            execution_kind="local_zero_cost",
            cost_usd=0.0,
            duration_ms=(time.perf_counter() - t25) * 1000.0,
            reason=reason,
            details={
                "hardware_receipt_ok": hardware_receipt_ok,
                "pixel_delta_ratio": float(pixel_delta),
                "artifact_verified": artifact_ok,
                "before_sha": before_sha,
                "after_sha": after_sha,
            },
        )
    )

    return StudioStepResult(
        step_id=step.step_id,
        success=verified,
        paused=False,
        wall_triggered=None,
        dispatched=True,
        pixel_delta_ratio=float(pixel_delta),
        artifact_verified=artifact_ok,
        execution_kind=execution_kind,
        cost_usd=total_cost,
        reason=reason,
        redacted_region_count=redacted_count,
        gears=tuple(gears),
    )


def run_studio_hardware_pack(
    pack: StudioWorkflowPack,
    *,
    executor: HardwareExecutor,
    observer: Callable[[], ObservationFrame],
    vision_hook: VisionHook | None = None,
    planner_hook: PlannerHook | None = None,
    vision_model: str = HOSTED_JEV_MODEL_ID,
    planner_model: str = DEFAULT_DEEPSEEK_PLANNER_MODEL,
    min_pixel_delta: float = 0.0001,
    verify_manifest_sha384: str | None = None,
) -> StudioPackResult:
    """Execute a :class:`StudioWorkflowPack` through the 4-gear hardware loop."""
    if verify_manifest_sha384 is not None:
        from fractalpus.ghost_hands.dcc_daw_pack_canon_verifier import (
            enforce_studio_pack_canon,
        )

        enforce_studio_pack_canon(
            pack,
            expected_manifest_sha384=verify_manifest_sha384,
        )
    else:
        from fractalpus.ghost_hands.dcc_daw_pack_canon_verifier import (
            enforce_studio_pack_canon,
        )

        enforce_studio_pack_canon(pack)

    deliverable_err = validate_studio_deliverable_path(pack.deliverable_path)
    if deliverable_err is not None:
        return StudioPackResult(
            pack_id=pack.pack_id,
            app=pack.app,
            success=False,
            paused=True,
            wall_triggered="secret_keystore_or_private_key_access",
            total_cost_usd=0.0,
            execution_kind="local_zero_cost",
            step_results=(),
            reason=deliverable_err,
        )

    results: list[StudioStepResult] = []
    total_cost = 0.0
    execution_kind = "local_zero_cost"
    for step in pack.steps:
        before_obs = observer()
        res = _run_step(
            step,
            before_obs,
            executor=executor,
            observer=observer,
            vision_hook=vision_hook,
            planner_hook=planner_hook,
            vision_model=vision_model,
            planner_model=planner_model,
            min_pixel_delta=min_pixel_delta,
        )
        results.append(res)
        total_cost += res.cost_usd
        if res.execution_kind == "hosted_api":
            execution_kind = "hosted_api"
        if res.paused:
            return StudioPackResult(
                pack_id=pack.pack_id,
                app=pack.app,
                success=False,
                paused=True,
                wall_triggered=res.wall_triggered,
                total_cost_usd=total_cost,
                execution_kind=execution_kind,
                step_results=tuple(results),
                reason=res.reason,
            )
        if not res.success:
            return StudioPackResult(
                pack_id=pack.pack_id,
                app=pack.app,
                success=False,
                paused=False,
                wall_triggered=None,
                total_cost_usd=total_cost,
                execution_kind=execution_kind,
                step_results=tuple(results),
                reason=res.reason,
            )

    return StudioPackResult(
        pack_id=pack.pack_id,
        app=pack.app,
        success=True,
        paused=False,
        wall_triggered=None,
        total_cost_usd=total_cost,
        execution_kind=execution_kind,
        step_results=tuple(results),
        reason="all_steps_verified",
    )


def build_dcc_3d_staging_pack(
    scene_name: str,
    *,
    output_path: str | None = None,
    window_substring: str = "dcc_3d",
) -> StudioWorkflowPack:
    """Build a canonical hardware-only DCC 3D scene staging workflow pack."""
    steps = (
        StudioStep(
            step_id="dcc_3d_focus_window",
            app="dcc_3d",
            action_type="focus_isolated_window",
            intent=f"Focus isolated DCC 3D window for scene {scene_name}",
            expected_window_substring=window_substring,
            require_pixel_delta=False,
        ),
        StudioStep(
            step_id="dcc_3d_add_stage_key",
            app="dcc_3d",
            action_type="key_combo",
            intent="Open Add menu in DCC 3D viewport",
            text="Shift+A",
            expected_window_substring=window_substring,
        ),
        StudioStep(
            step_id="dcc_3d_place_object",
            app="dcc_3d",
            action_type="mouse_click",
            intent="Select mesh primitive via viewport menu click",
            expected_window_substring=window_substring,
        ),
        StudioStep(
            step_id="dcc_3d_save_scene",
            app="dcc_3d",
            action_type="key_combo",
            intent=f"Save DCC 3D scene {scene_name}",
            text="Ctrl+S",
            expected_window_substring=window_substring,
            expected_artifact_path=output_path,
        ),
    )
    return StudioWorkflowPack(
        pack_id=f"dcc-3d-staging-{scene_name}",
        app="dcc_3d",
        title=f"DCC 3D Staging: {scene_name}",
        steps=steps,
        deliverable_path=output_path,
    )


def build_daw_audio_scoring_pack(
    score_title: str,
    *,
    output_path: str | None = None,
    window_substring: str = "daw_audio",
) -> StudioWorkflowPack:
    """Build a canonical hardware-only DAW audio scoring workflow pack."""
    steps = (
        StudioStep(
            step_id="daw_audio_focus_window",
            app="daw_audio",
            action_type="focus_isolated_window",
            intent=f"Focus isolated DAW audio window for score {score_title}",
            expected_window_substring=window_substring,
            require_pixel_delta=False,
        ),
        StudioStep(
            step_id="daw_audio_insert_track",
            app="daw_audio",
            action_type="key_combo",
            intent="Insert new instrument track in DAW",
            text="Ctrl+T",
            expected_window_substring=window_substring,
        ),
        StudioStep(
            step_id="daw_audio_name_track",
            app="daw_audio",
            action_type="type_text",
            intent="Type track name for score stem",
            text=score_title,
            expected_window_substring=window_substring,
        ),
        StudioStep(
            step_id="daw_audio_save_project",
            app="daw_audio",
            action_type="key_combo",
            intent=f"Save DAW audio project {score_title}",
            text="Ctrl+S",
            expected_window_substring=window_substring,
            expected_artifact_path=output_path,
        ),
    )
    return StudioWorkflowPack(
        pack_id=f"daw-audio-scoring-{score_title}",
        app="daw_audio",
        title=f"DAW Audio Scoring: {score_title}",
        steps=steps,
        deliverable_path=output_path,
    )
