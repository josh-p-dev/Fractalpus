"""Executable contract verifier for 4-Gear SmartScript step provenance.

Validates provenance receipts across the four gears:
- ``S0``: Deterministic native/stdlib/shell execution
- ``S1``: Hosted System-1 triage/perception (``jev-1.16.0``)
- ``S2``: Hosted System-2 reasoning/planning (``deepseek-v4.1-flash-1214:floor``)
- ``S2.5``: Programmatic subscription harness

Enforces model identity metadata and rejects fake ``"$0"`` shell flattening
where hosted reasoning/triage gears are collapsed into unverified local shell
receipts. Pure Python stdlib, zero external dependencies.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

Gear = Literal["S0", "S1", "S2", "S2.5"]

VALID_GEARS: frozenset[str] = frozenset({"S0", "S1", "S2", "S2.5"})
REASONING_GEARS: frozenset[str] = frozenset({"S1", "S2"})

EXPECTED_GEAR_MODELS: dict[str, str] = {
    "S1": "jev-1.16.0",
    "S2": "deepseek-v4.1-flash-1214:floor",
}

_SHELL_RUNNERS: frozenset[str] = frozenset(
    {"shell", "local_shell", "bash", "sh", "zsh", "powershell", "pwsh", "cmd"}
)

_ZERO_COST_STRINGS: frozenset[str] = frozenset(
    {"$0", "$0.0", "$0.00", "0", "0.0", "0.00", "free", "zero"}
)


@dataclass(frozen=True)
class ContractViolation:
    """Structured violation receipt emitted by the 4-gear contract verifier."""

    code: str
    step_id: str
    gear: str
    message: str
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "step_id": self.step_id,
            "gear": self.gear,
            "message": self.message,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class FourGearContractReport:
    """Result envelope for a 4-gear provenance verification pass."""

    ok: bool
    workflow_id: str
    gears_seen: tuple[str, ...]
    step_count: int
    violations: tuple[ContractViolation, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "workflow_id": self.workflow_id,
            "gears_seen": list(self.gears_seen),
            "step_count": self.step_count,
            "violations": [v.to_dict() for v in self.violations],
        }


def _is_zero_cost_claim(step: dict[str, Any]) -> bool:
    if step.get("zero_cost") is True:
        return True
    for key in ("cost", "cost_usd", "reported_cost"):
        val = step.get(key)
        if val is None or isinstance(val, bool):
            continue
        if isinstance(val, (int, float)) and val == 0:
            return True
        if isinstance(val, str) and val.strip().lower() in _ZERO_COST_STRINGS:
            return True
    return False


def _is_shell_runner(step: dict[str, Any]) -> bool:
    for key in ("runner", "execution_mode", "kind"):
        val = step.get(key)
        if isinstance(val, str) and val.strip().lower() in _SHELL_RUNNERS:
            return True
    return False


def _has_hosted_provenance(step: dict[str, Any]) -> bool:
    if step.get("hosted") is True:
        return True
    for key in ("request_id", "api_receipt", "receipt_id", "provider", "response_id"):
        val = step.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _normalize_step_id(step: dict[str, Any], index: int) -> str:
    raw = step.get("step_id") or step.get("id") or step.get("name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return f"step-{index}"


def verify_four_gear_step(
    step: dict[str, Any],
    *,
    index: int = 0,
) -> list[ContractViolation]:
    """Validate provenance invariants for a single SmartScript step receipt."""
    violations: list[ContractViolation] = []
    if not isinstance(step, dict):
        return [
            ContractViolation(
                code="INVALID_STEP",
                step_id=f"step-{index}",
                gear="",
                message="Step receipt must be a dict.",
                details={"type": type(step).__name__},
            )
        ]

    step_id = _normalize_step_id(step, index)
    raw_gear = step.get("gear")
    if not isinstance(raw_gear, str) or raw_gear.strip() not in VALID_GEARS:
        violations.append(
            ContractViolation(
                code="INVALID_GEAR",
                step_id=step_id,
                gear=str(raw_gear or ""),
                message=f"Gear must be one of {sorted(VALID_GEARS)}.",
                details={"received_gear": raw_gear},
            )
        )
        return violations

    gear = raw_gear.strip()

    if gear in REASONING_GEARS:
        expected_model = EXPECTED_GEAR_MODELS[gear]
        raw_model = step.get("model")
        model = raw_model.strip() if isinstance(raw_model, str) else ""
        if not model:
            violations.append(
                ContractViolation(
                    code="MISSING_MODEL_IDENTITY",
                    step_id=step_id,
                    gear=gear,
                    message=f"Gear {gear} requires model identity {expected_model!r}.",
                    details={"expected_model": expected_model},
                )
            )
        elif model != expected_model:
            violations.append(
                ContractViolation(
                    code="WRONG_MODEL_IDENTITY",
                    step_id=step_id,
                    gear=gear,
                    message=(
                        f"Gear {gear} expects model {expected_model!r}, "
                        f"got {model!r}."
                    ),
                    details={
                        "expected_model": expected_model,
                        "actual_model": model,
                    },
                )
            )

        if _is_zero_cost_claim(step):
            violations.append(
                ContractViolation(
                    code="FAKE_ZERO_COST_FLATTENING",
                    step_id=step_id,
                    gear=gear,
                    message=(
                        f"Gear {gear} cannot claim fake $0 / zero-cost execution "
                        "without verified hosted billing provenance."
                    ),
                    details={
                        "cost": step.get("cost"),
                        "cost_usd": step.get("cost_usd"),
                        "zero_cost": step.get("zero_cost"),
                    },
                )
            )

        if _is_shell_runner(step) and not _has_hosted_provenance(step):
            violations.append(
                ContractViolation(
                    code="SHELL_FLATTENED_REASONING",
                    step_id=step_id,
                    gear=gear,
                    message=(
                        f"Gear {gear} cannot run as an unverified local shell step "
                        "without hosted/model provenance."
                    ),
                    details={
                        "runner": step.get("runner"),
                        "execution_mode": step.get("execution_mode"),
                        "kind": step.get("kind"),
                    },
                )
            )

    elif gear == "S2.5":
        harness_id = step.get("harness_id") or step.get("harness") or step.get("runner")
        if not isinstance(harness_id, str) or not harness_id.strip():
            violations.append(
                ContractViolation(
                    code="MISSING_HARNESS_PROVENANCE",
                    step_id=step_id,
                    gear=gear,
                    message="Gear S2.5 requires a non-empty harness_id or runner.",
                    details={},
                )
            )

    return violations


def verify_four_gear_provenance(
    steps: Sequence[dict[str, Any]],
    *,
    workflow_id: str = "",
    require_multi_gear: bool = False,
    declared_gears: Sequence[str] | None = None,
) -> FourGearContractReport:
    """Validate 4-gear step provenance and anti-flattening invariants."""
    all_violations: list[ContractViolation] = []
    gears_seen_order: list[str] = []

    for idx, step in enumerate(steps):
        if isinstance(step, dict):
            g = step.get("gear")
            if isinstance(g, str) and g.strip() in VALID_GEARS:
                gs = g.strip()
                if gs not in gears_seen_order:
                    gears_seen_order.append(gs)
        all_violations.extend(verify_four_gear_step(step, index=idx))

    gears_seen_set = set(gears_seen_order)
    declared_set = (
        {g.strip() for g in declared_gears if isinstance(g, str) and g.strip()}
        if declared_gears is not None
        else set()
    )

    missing_declared = sorted(declared_set - gears_seen_set)
    if missing_declared:
        all_violations.append(
            ContractViolation(
                code="COLLAPSED_MULTI_GEAR_WORKFLOW",
                step_id=workflow_id or "workflow",
                gear=",".join(missing_declared),
                message=(
                    "Declared multi-gear workflow is missing step provenance for "
                    f"gears: {missing_declared}."
                ),
                details={
                    "declared_gears": sorted(declared_set),
                    "gears_seen": sorted(gears_seen_set),
                    "missing_gears": missing_declared,
                },
            )
        )
    elif require_multi_gear and len(gears_seen_set) < 2:
        all_violations.append(
            ContractViolation(
                code="COLLAPSED_MULTI_GEAR_WORKFLOW",
                step_id=workflow_id or "workflow",
                gear=next(iter(gears_seen_set), ""),
                message=(
                    "Workflow requires multi-gear provenance (>= 2 distinct gears) "
                    f"but only saw {sorted(gears_seen_set)}."
                ),
                details={"gears_seen": sorted(gears_seen_set)},
            )
        )

    return FourGearContractReport(
        ok=len(all_violations) == 0,
        workflow_id=workflow_id,
        gears_seen=tuple(gears_seen_order),
        step_count=len(steps),
        violations=tuple(all_violations),
    )


__all__ = [
    "EXPECTED_GEAR_MODELS",
    "REASONING_GEARS",
    "VALID_GEARS",
    "ContractViolation",
    "FourGearContractReport",
    "Gear",
    "verify_four_gear_provenance",
    "verify_four_gear_step",
]
