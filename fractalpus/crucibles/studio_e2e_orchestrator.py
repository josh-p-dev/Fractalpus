"""Live creative/dev studio E2E orchestrator driver.

Pure-stdlib orchestrator tying isolated desktop seats, 4-gear pack steps
(S0/S1/S2/S3), and structured Honesty Ladder receipts (strictly separating
``unit_verified`` from ``live_verified``) together.

Fail-closed invariants:
- Canon Law 1: rejects mock-only or hollowing shortcuts.
- Stage B (#5610) stays paused (``STAGE_B_PAUSED = True``).
- Sole-Founder Wall stays strict (``SOLE_FOUNDER_WALL_STRICT = True``).
- Zero invented concurrency caps.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fractalpus.crucibles.render_provenance_verifier import verify_render_provenance
from fractalpus.crucibles.studio_hardware_verifier import (
    StudioRunEvidence,
    verify_studio_run,
)

VALID_GEARS: tuple[str, ...] = ("S0", "S1", "S2", "S3")
VALID_HONESTY_TIERS: frozenset[str] = frozenset({"unit_verified", "live_verified"})

STAGE_B_PAUSED: bool = True
SOLE_FOUNDER_WALL_STRICT: bool = True

CANON_LAW_1_BANNED_SHORTCUTS: frozenset[str] = frozenset(
    {
        "blender_background_python",
        "bpy_bypass",
        "fluidsynth_cli",
        "reaper_renderproject",
        "curl_download_bypass",
        "urllib_bypass",
        "cdp_runtime_evaluate",
        "wm_settext",
        "osc_rpc_bypass",
        "mock_only_shortcut",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class StudioSeatSpec:
    """Specification for a single isolated studio desktop seat."""

    seat_id: str
    role: str
    app_name: str
    desktop_id: str
    isolated: bool = True


@dataclass(frozen=True)
class GearStep:
    """Single 4-gear pack execution step bound to a studio seat."""

    step_id: str
    gear: str
    seat_id: str
    action: str
    evidence_kind: str = "unit_verified"
    used_hardware_input: bool = True
    shortcut_tag: str = ""
    status: str = "pending"
    detail: str = ""


@dataclass(frozen=True)
class HonestyLadderReceipt:
    """Structured receipt for one executed studio E2E step."""

    step_id: str
    gear: str
    seat_id: str
    evidence_kind: str
    ok: bool
    detail: str
    timestamp_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "gear": self.gear,
            "seat_id": self.seat_id,
            "evidence_kind": self.evidence_kind,
            "ok": self.ok,
            "detail": self.detail,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True)
class StudioE2EResult:
    """Aggregate result emitted by a studio E2E orchestration run."""

    ok: bool
    session_id: str
    evidence_kind: str
    seat_count: int
    step_count: int
    receipts: tuple[HonestyLadderReceipt, ...]
    rejected_shortcuts: tuple[str, ...]
    stage_b_paused: bool
    completed_utc: str
    detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "session_id": self.session_id,
            "evidence_kind": self.evidence_kind,
            "seat_count": self.seat_count,
            "step_count": self.step_count,
            "receipts": [r.to_dict() for r in self.receipts],
            "rejected_shortcuts": list(self.rejected_shortcuts),
            "stage_b_paused": self.stage_b_paused,
            "completed_utc": self.completed_utc,
            "detail": self.detail,
        }


def detect_seat_collisions(seats: Sequence[StudioSeatSpec]) -> list[str]:
    """Detect duplicate seat IDs or desktop collisions across studio seats."""
    errors: list[str] = []
    seen_ids: set[str] = set()
    desktop_owners: dict[str, str] = {}
    for seat in seats:
        if not seat.seat_id.strip():
            errors.append("seat_id must be non-empty")
            continue
        if seat.seat_id in seen_ids:
            errors.append(f"duplicate seat_id: {seat.seat_id}")
        seen_ids.add(seat.seat_id)
        if not seat.isolated:
            errors.append(f"seat {seat.seat_id} must be isolated")
        owner = desktop_owners.get(seat.desktop_id)
        if owner is not None and owner != seat.seat_id:
            errors.append(
                f"desktop collision on {seat.desktop_id!r} between {owner} and {seat.seat_id}"
            )
        else:
            desktop_owners[seat.desktop_id] = seat.seat_id
    return errors


def validate_gear_step(step: GearStep) -> list[str]:
    """Validate a single 4-gear step fail-closed against Canon Law 1 and Honesty Ladder."""
    errors: list[str] = []
    if step.gear not in VALID_GEARS:
        errors.append(f"invalid gear {step.gear!r} for step {step.step_id}")
    if step.evidence_kind not in VALID_HONESTY_TIERS:
        errors.append(
            f"invalid evidence_kind {step.evidence_kind!r} for step {step.step_id}"
        )
    tag = step.shortcut_tag.strip().lower()
    if tag and (tag in CANON_LAW_1_BANNED_SHORTCUTS or "mock" in tag or "bypass" in tag):
        errors.append(f"canon_law_1_banned_shortcut:{tag}")
    if step.evidence_kind == "live_verified" and not step.used_hardware_input:
        errors.append(
            f"live_verified step {step.step_id} requires genuine hardware input"
        )
    return errors


def orchestrate_studio_e2e(
    seats: Sequence[StudioSeatSpec],
    steps: Sequence[GearStep],
    *,
    runner: Callable[[StudioSeatSpec, GearStep], Mapping[str, Any]] | None = None,
    session_id: str = "",
    require_live: bool = False,
    require_render_provenance: bool = False,
) -> StudioE2EResult:
    """Orchestrate a multi-seat studio E2E session with 4-gear steps and Honesty Ladder receipts."""
    eff_session_id = session_id.strip() or f"studio-e2e-{uuid.uuid4().hex[:12]}"
    if not seats or not steps:
        return StudioE2EResult(
            ok=False,
            session_id=eff_session_id,
            evidence_kind="unit_verified",
            seat_count=len(seats),
            step_count=len(steps),
            receipts=(),
            rejected_shortcuts=(),
            stage_b_paused=STAGE_B_PAUSED,
            completed_utc=_utc_now_iso(),
            detail="fail-closed: seats and steps must both be non-empty",
        )

    seat_errors = detect_seat_collisions(seats)
    if seat_errors:
        return StudioE2EResult(
            ok=False,
            session_id=eff_session_id,
            evidence_kind="unit_verified",
            seat_count=len(seats),
            step_count=len(steps),
            receipts=(),
            rejected_shortcuts=(),
            stage_b_paused=STAGE_B_PAUSED,
            completed_utc=_utc_now_iso(),
            detail="; ".join(seat_errors),
        )

    seat_map = {seat.seat_id: seat for seat in seats}
    receipts: list[HonestyLadderReceipt] = []
    rejected_shortcuts: list[str] = []
    all_ok = True
    all_live = True

    for step in steps:
        step_errors = validate_gear_step(step)
        if step.seat_id not in seat_map:
            step_errors.append(f"unknown seat_id {step.seat_id!r} for step {step.step_id}")

        if step_errors:
            all_ok = False
            all_live = False
            for err in step_errors:
                if err.startswith("canon_law_1_banned_shortcut:"):
                    rejected_shortcuts.append(err.split(":", 1)[1])
            receipts.append(
                HonestyLadderReceipt(
                    step_id=step.step_id,
                    gear=step.gear,
                    seat_id=step.seat_id,
                    evidence_kind="unit_verified",
                    ok=False,
                    detail="; ".join(step_errors),
                    timestamp_utc=_utc_now_iso(),
                )
            )
            continue

        seat = seat_map[step.seat_id]
        if runner is not None:
            raw = runner(seat, step)
            step_ok = bool(raw.get("ok", False))
            step_kind = str(raw.get("evidence_kind") or "unit_verified")
            step_detail = str(raw.get("detail") or "executed via runner")
            hw_used = bool(raw.get("used_hardware_input", step.used_hardware_input))
        else:
            raw = {}
            step_ok = True
            step_kind = "unit_verified"
            step_detail = "dry-run unit_verified (no live runner attached)"
            hw_used = step.used_hardware_input

        if runner is not None and "render_provenance" in raw:
            prov_result = verify_render_provenance(
                raw["render_provenance"],
                artifact_bytes=raw.get("artifact_bytes"),
                artifact_path=raw.get("artifact_path"),
                expected_session_id=eff_session_id,
                expected_seat_id=seat.seat_id,
                extra_banned_shortcuts=CANON_LAW_1_BANNED_SHORTCUTS,
            )
            if not prov_result.ok:
                step_ok = False
                step_kind = "unit_verified"
                rejected_shortcuts.extend(prov_result.rejected_shortcuts)
                step_detail = f"render_provenance_failed: {'; '.join(prov_result.reasons)}"
        elif require_render_provenance:
            step_ok = False
            step_kind = "unit_verified"
            step_detail = (
                "fail-closed: require_render_provenance=True but step omitted render_provenance"
            )

        if step_kind not in VALID_HONESTY_TIERS:
            step_ok = False
            step_kind = "unit_verified"
            step_detail = f"invalid runner evidence_kind rejected: {step_detail}"

        if step_kind == "live_verified" and not hw_used:
            step_ok = False
            step_kind = "unit_verified"
            step_detail = "downgraded: live_verified requires genuine hardware input"

        if not step_ok:
            all_ok = False
        if step_kind != "live_verified":
            all_live = False

        receipts.append(
            HonestyLadderReceipt(
                step_id=step.step_id,
                gear=step.gear,
                seat_id=step.seat_id,
                evidence_kind=step_kind,
                ok=step_ok,
                detail=step_detail,
                timestamp_utc=_utc_now_iso(),
            )
        )

    aggregate_kind = "live_verified" if (all_ok and all_live) else "unit_verified"
    detail = "all steps verified"
    if require_live and aggregate_kind != "live_verified":
        all_ok = False
        detail = "fail-closed: require_live=True but session is only unit_verified"
    elif rejected_shortcuts:
        detail = f"fail-closed: rejected banned shortcuts {sorted(set(rejected_shortcuts))}"
    elif not all_ok:
        detail = "one or more studio E2E steps failed"

    return StudioE2EResult(
        ok=all_ok,
        session_id=eff_session_id,
        evidence_kind=aggregate_kind,
        seat_count=len(seats),
        step_count=len(steps),
        receipts=tuple(receipts),
        rejected_shortcuts=tuple(rejected_shortcuts),
        stage_b_paused=STAGE_B_PAUSED,
        completed_utc=_utc_now_iso(),
        detail=detail,
    )


def build_studio_e2e_summary_hook(
    result: StudioE2EResult | None = None,
    hardware_evidence: StudioRunEvidence | None = None,
) -> dict[str, Any]:
    """Build a lightweight summary payload for RSI compounding proof integration."""
    hw_receipt = verify_studio_run(hardware_evidence) if hardware_evidence is not None else None
    if result is None:
        payload: dict[str, Any] = {
            "enabled": True,
            "stage_b_paused": STAGE_B_PAUSED,
            "sole_founder_wall_strict": SOLE_FOUNDER_WALL_STRICT,
            "status": "not_run",
        }
        if hw_receipt is not None:
            payload["hardware_verification"] = hw_receipt.to_dict()
        return payload
    payload = {
        "enabled": True,
        "stage_b_paused": result.stage_b_paused,
        "sole_founder_wall_strict": SOLE_FOUNDER_WALL_STRICT,
        "ok": result.ok,
        "session_id": result.session_id,
        "evidence_kind": result.evidence_kind,
        "seat_count": result.seat_count,
        "step_count": result.step_count,
        "rejected_shortcuts": list(result.rejected_shortcuts),
    }
    if hw_receipt is not None:
        payload["hardware_verification"] = hw_receipt.to_dict()
    return payload


__all__ = [
    "CANON_LAW_1_BANNED_SHORTCUTS",
    "SOLE_FOUNDER_WALL_STRICT",
    "STAGE_B_PAUSED",
    "VALID_GEARS",
    "VALID_HONESTY_TIERS",
    "GearStep",
    "HonestyLadderReceipt",
    "StudioE2EResult",
    "StudioSeatSpec",
    "build_studio_e2e_summary_hook",
    "detect_seat_collisions",
    "orchestrate_studio_e2e",
    "validate_gear_step",
]
