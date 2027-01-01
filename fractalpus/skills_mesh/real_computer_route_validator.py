"""Real-computer 4-gear route & Canon Law 1 validator for skill-mesh workflows."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

CANONICAL_GEARS: tuple[str, ...] = ("S0", "S1", "S2", "S2.5")
GEAR_ORDER: dict[str, int] = {gear: idx for idx, gear in enumerate(CANONICAL_GEARS)}

GEAR_MODEL_HINTS: dict[str, str] = {
    "S0": "deterministic-blood-or-python",
    "S1": "jev-1.16.0",
    "S2": "deepseek-v4.1-flash-1214:floor",
    "S2.5": "harness-agent-escalation",
}

# Canon Law 1: Hybrid Read / Hardware Write.
# Patterns that hollow out real-computer automation by bypassing genuine OS hardware input.
HOLLOWING_SHORTCUT_PATTERNS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "HOLLOWING_BLENDER_BPY",
        re.compile(r"\bblender\b[^\n]*--background\b|\bbpy\.ops\b|\bimport\s+bpy\b", re.IGNORECASE),
        "Blender headless/bpy bypass violates Canon Law 1 hardware-write requirement.",
    ),
    (
        "HOLLOWING_REAPER_RENDER",
        re.compile(r"\breaper\b[^\n]*-renderproject\b", re.IGNORECASE),
        "REAPER -renderproject bypass violates Canon Law 1 hardware-write requirement.",
    ),
    (
        "HOLLOWING_FLUIDSYNTH_CLI",
        re.compile(r"\bfluidsynth\b", re.IGNORECASE),
        "fluidsynth CLI bypass violates Canon Law 1 hardware-write requirement.",
    ),
    (
        "HOLLOWING_HTTP_DOWNLOAD",
        re.compile(r"\b(?:curl|wget|urllib\.request|urllib)\b", re.IGNORECASE),
        "Direct HTTP/CLI fetch replacing browser UI clicks violates Canon Law 1.",
    ),
    (
        "HOLLOWING_CDP_EVAL",
        re.compile(r"\bRuntime\.evaluate\b", re.IGNORECASE),
        "CDP Runtime.evaluate JS injection violates Canon Law 1 hardware-write requirement.",
    ),
    (
        "HOLLOWING_WM_SETTEXT",
        re.compile(r"\bWM_SETTEXT\b", re.IGNORECASE),
        "WM_SETTEXT message injection violates Canon Law 1 hardware-write requirement.",
    ),
    (
        "HOLLOWING_PRIVATE_RPC",
        re.compile(r"\b(?:osc_bypass|private_osc|private_rpc)\b", re.IGNORECASE),
        "Private OSC/RPC bypass violates Canon Law 1 hardware-write requirement.",
    ),
)

DESTRUCTIVE_OR_EXTERNAL_KEYWORDS: frozenset[str] = frozenset(
    {
        "captcha",
        "checkout",
        "delete_remote",
        "external_post",
        "login",
        "mfa",
        "payment",
        "post_external",
        "publish",
        "purchase",
        "schema_migration",
        "send_message",
    }
)


@dataclass(frozen=True)
class RouteFinding:
    """Single validation finding for a real-computer workflow route."""

    code: str
    severity: str
    message: str
    gear: str = ""
    step_id: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "gear": self.gear,
            "step_id": self.step_id,
            "source": self.source,
        }


@dataclass
class RealComputerRouteReport:
    """JSON-serializable validation report for a real-computer workflow."""

    workflow_id: str
    valid: bool
    gears_used: list[str] = field(default_factory=list)
    findings: list[RouteFinding] = field(default_factory=list)
    summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "valid": self.valid,
            "gears_used": list(self.gears_used),
            "findings": [f.to_dict() for f in self.findings],
            "summary": self.summary,
        }


def scan_text_for_hollowing_shortcuts(text: str) -> list[tuple[str, str]]:
    """Return ``(code, message)`` pairs for any Canon Law 1 hollowing shortcuts found in ``text``."""
    hits: list[tuple[str, str]] = []
    if not text:
        return hits
    for code, pattern, message in HOLLOWING_SHORTCUT_PATTERNS:
        if pattern.search(text):
            hits.append((code, message))
    return hits


def _requires_tier_b_pause(step: dict[str, Any]) -> bool:
    if bool(step.get("destructive")) or bool(step.get("external")):
        return True
    action = str(step.get("action") or "").lower()
    command = str(step.get("command") or "").lower()
    combined = f"{action} {command}"
    return any(keyword in combined for keyword in DESTRUCTIVE_OR_EXTERNAL_KEYWORDS)


def _has_tier_b_pause(step: dict[str, Any]) -> bool:
    return bool(step.get("tier_b_pause") or step.get("pause_boundary"))


def validate_real_computer_route(workflow: dict[str, Any]) -> RealComputerRouteReport:
    """Validate a single real-computer workflow dict across gears S0, S1, S2, and S2.5."""
    workflow_id = str(workflow.get("id") or workflow.get("name") or "unnamed-workflow")
    raw_steps = workflow.get("steps")
    steps: list[dict[str, Any]] = (
        [item for item in raw_steps if isinstance(item, dict)]
        if isinstance(raw_steps, list)
        else []
    )

    findings: list[RouteFinding] = []
    gears_used: list[str] = []

    if not steps:
        findings.append(
            RouteFinding(
                code="EMPTY_WORKFLOW_STEPS",
                severity="error",
                message=f"Workflow '{workflow_id}' defines no routable steps.",
            )
        )
        return RealComputerRouteReport(
            workflow_id=workflow_id,
            valid=False,
            gears_used=[],
            findings=findings,
            summary=f"Real-computer route '{workflow_id}' INVALID: 0 steps, 1 error.",
        )

    step_by_id: dict[str, dict[str, Any]] = {}
    for idx, step in enumerate(steps):
        step_id = str(step.get("id") or f"step-{idx + 1}")
        if step_id in step_by_id:
            findings.append(
                RouteFinding(
                    code="DUPLICATE_STEP_ID",
                    severity="error",
                    step_id=step_id,
                    message=f"Duplicate step id '{step_id}' in workflow '{workflow_id}'.",
                )
            )
        step_by_id[step_id] = step

    for idx, step in enumerate(steps):
        step_id = str(step.get("id") or f"step-{idx + 1}")
        gear = str(step.get("gear") or "").strip()
        if gear not in GEAR_ORDER:
            findings.append(
                RouteFinding(
                    code="INVALID_GEAR",
                    severity="error",
                    gear=gear,
                    step_id=step_id,
                    message=(
                        f"Step '{step_id}' specifies invalid gear '{gear}'. "
                        f"Expected one of {list(CANONICAL_GEARS)}."
                    ),
                )
            )
        else:
            if gear not in gears_used:
                gears_used.append(gear)

        # Canon Law 1 hollowing shortcut scan across command/action/script/notes fields.
        for field_name in ("command", "action", "script", "notes"):
            value = step.get(field_name)
            if isinstance(value, str) and value:
                for code, message in scan_text_for_hollowing_shortcuts(value):
                    findings.append(
                        RouteFinding(
                            code=code,
                            severity="error",
                            gear=gear,
                            step_id=step_id,
                            source=field_name,
                            message=f"Step '{step_id}' ({field_name}): {message}",
                        )
                    )

        # Tier B pause boundary check for destructive/external actions.
        if _requires_tier_b_pause(step) and not _has_tier_b_pause(step):
            findings.append(
                RouteFinding(
                    code="MISSING_TIER_B_PAUSE",
                    severity="error",
                    gear=gear,
                    step_id=step_id,
                    message=(
                        f"Step '{step_id}' performs a destructive/external action "
                        "without a Tier B pause boundary (tier_b_pause=True)."
                    ),
                )
            )

        # Validate target route handoff and escalation order.
        next_target = step.get("next_step")
        if next_target is not None and next_target != "":
            target_id = str(next_target)
            target_step = step_by_id.get(target_id)
            if target_step is None:
                findings.append(
                    RouteFinding(
                        code="MISSING_TARGET_ROUTE",
                        severity="error",
                        gear=gear,
                        step_id=step_id,
                        source="next_step",
                        message=f"Step '{step_id}' routes to missing target step '{target_id}'.",
                    )
                )
            else:
                target_gear = str(target_step.get("gear") or "").strip()
                allow_downshift = bool(step.get("allow_downshift"))
                if (
                    gear in GEAR_ORDER
                    and target_gear in GEAR_ORDER
                    and GEAR_ORDER[target_gear] < GEAR_ORDER[gear]
                    and not allow_downshift
                ):
                    findings.append(
                        RouteFinding(
                            code="INVALID_ESCALATION_ORDER",
                            severity="error",
                            gear=gear,
                            step_id=step_id,
                            source="next_step",
                            message=(
                                f"Step '{step_id}' ({gear}) hands off downward to "
                                f"'{target_id}' ({target_gear}) without allow_downshift=True."
                            ),
                        )
                    )

    error_count = sum(1 for f in findings if f.severity == "error")
    valid = error_count == 0
    summary = (
        f"Real-computer route '{workflow_id}' {'VALID' if valid else 'INVALID'}: "
        f"{len(steps)} steps, gears={gears_used}, {error_count} errors, "
        f"{len(findings) - error_count} warnings."
    )
    return RealComputerRouteReport(
        workflow_id=workflow_id,
        valid=valid,
        gears_used=gears_used,
        findings=findings,
        summary=summary,
    )


def validate_real_computer_routes(
    workflows: Sequence[dict[str, Any]],
) -> list[RealComputerRouteReport]:
    """Validate a sequence of real-computer workflow dicts."""
    return [validate_real_computer_route(workflow) for workflow in workflows]
