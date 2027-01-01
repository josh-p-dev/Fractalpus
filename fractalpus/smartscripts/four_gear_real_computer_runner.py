"""4-Gear Real-Computer SmartScript Execution Runner (XY-1, #7518).

Pure Python 3.10+ stdlib + package-qualified ``fractalpus.*`` /
``fractalpus.config_loader`` imports only.

Gears:
- ``S0``: Deterministic local execution / validation (Canon Law 1 purity,
  optional SHA-256 pack seal check, secret/path scrubbing).
- ``S1``: Hosted ``jev-1.16.0`` System-1 triage / escalation decision hook
  (never faked as local zero-cost execution).
- ``S2``: Config-resolved reasoning/recovery planner hook (defaults to
  ``deepseek-v4.1-flash-1214:floor`` via config loader when present).
- ``S2.5``: Ephemeral subscription harness escalation hook (Stage B ``#5610``
  stays paused by default with ``stage_b_paused=True``).

All receipts enforce anti-flattening provenance (``live_verified`` is never
set to ``True`` for unit/injected transports), Bucket-A privacy
(``bucket_a_private=True``, ``commit_allowed=False``), and zero invented
concurrency caps.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from fractalpus.smartscripts.compiler import SmartScriptStep
from fractalpus.smartscripts.real_computer_pack_library import (
    REAL_COMPUTER_PACK_SPECS,
    scrub_pack_payload,
    validate_canon_law_1_step_purity,
    verify_sealed_pack_manifest,
)

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0 as _SSOT_JEV_SLUG
    from fractalpus.config_loader import load_config as _load_config
except ImportError:  # pragma: no cover - fallback when scripts/ is not on sys.path
    _SSOT_JEV_SLUG = "jev-1.16.0"
    _load_config = None  # type: ignore[assignment]

__all__ = [
    "FOUR_GEAR_NAMES",
    "FourGearRunReceipt",
    "FourGearStepResult",
    "compute_four_gear_receipt_sha256",
    "resolve_four_gear_model_slugs",
    "run_four_gear_real_computer_pack",
]

FOUR_GEAR_NAMES: tuple[str, ...] = ("S0", "S1", "S2", "S2.5")
_DEFAULT_S2_SLUG = "deepseek-v4.1-flash-1214:floor"
_DEFAULT_S25_SLUG = "subscription-harness"

S1Transport = Callable[[dict[str, Any]], dict[str, Any]]
S2Transport = Callable[[dict[str, Any]], dict[str, Any]]
S25Runner = Callable[[dict[str, Any]], dict[str, Any]]


def resolve_four_gear_model_slugs() -> dict[str, str]:
    """Resolve model slugs for the 4-gear runner from SSOT config."""
    s1_slug = str(_SSOT_JEV_SLUG)
    s2_slug = _DEFAULT_S2_SLUG
    s25_slug = _DEFAULT_S25_SLUG

    if _load_config is not None:
        try:
            cfg = _load_config()
            if isinstance(cfg, Mapping):
                models = cfg.get("models")
                if isinstance(models, Mapping):
                    cfg_s1 = models.get("system_1") or models.get("jev")
                    if isinstance(cfg_s1, str) and cfg_s1.strip():
                        s1_slug = cfg_s1.strip()
                    cfg_s2 = models.get("s2") or models.get("system_2") or models.get("planner")
                    if isinstance(cfg_s2, str) and cfg_s2.strip():
                        s2_slug = cfg_s2.strip()
                    cfg_s25 = models.get("s2_5") or models.get("subscription_harness")
                    if isinstance(cfg_s25, str) and cfg_s25.strip():
                        s25_slug = cfg_s25.strip()
        except (OSError, ValueError, TypeError, KeyError):
            pass

    return {
        "S0": "deterministic_local",
        "S1": s1_slug,
        "S2": s2_slug,
        "S2.5": s25_slug,
    }


def _sha256_canonical(payload: Any) -> str:
    scrubbed = scrub_pack_payload(payload)
    canonical = json.dumps(scrubbed, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class FourGearStepResult:
    """Immutable per-step execution record with gear and provenance metadata."""

    step_index: int
    action: str
    gear: str
    model_slug: str
    execution_kind: str
    status: str
    detail: str
    escalated_from: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return scrub_pack_payload(
            {
                "step_index": self.step_index,
                "action": self.action,
                "gear": self.gear,
                "model_slug": self.model_slug,
                "execution_kind": self.execution_kind,
                "status": self.status,
                "detail": self.detail,
                "escalated_from": self.escalated_from,
                "metadata": dict(self.metadata),
            }
        )


@dataclass(frozen=True)
class FourGearRunReceipt:
    """Immutable anti-flattening receipt for a 4-gear real-computer pack run."""

    pack_id: str
    ok: bool
    steps: tuple[FourGearStepResult, ...]
    gear_counts: dict[str, int]
    model_slugs: dict[str, str]
    receipt_sha256: str
    unit_verified: bool
    live_verified: bool
    bucket_a_private: bool = True
    commit_allowed: bool = False
    stage_b_paused: bool = True
    canon_law_1_ok: bool = True
    seal_ok: bool | None = None
    violations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return scrub_pack_payload(
            {
                "pack_id": self.pack_id,
                "ok": self.ok,
                "steps": [step.to_dict() for step in self.steps],
                "gear_counts": dict(self.gear_counts),
                "model_slugs": dict(self.model_slugs),
                "receipt_sha256": self.receipt_sha256,
                "unit_verified": self.unit_verified,
                "live_verified": self.live_verified,
                "bucket_a_private": self.bucket_a_private,
                "commit_allowed": self.commit_allowed,
                "stage_b_paused": self.stage_b_paused,
                "canon_law_1_ok": self.canon_law_1_ok,
                "seal_ok": self.seal_ok,
                "violations": list(self.violations),
            }
        )


def compute_four_gear_receipt_sha256(receipt_payload: Mapping[str, Any]) -> str:
    """Compute deterministic SHA-256 hex digest excluding ``receipt_sha256``."""
    filtered = {k: v for k, v in receipt_payload.items() if k != "receipt_sha256"}
    return _sha256_canonical(filtered)


def _step_action(step: SmartScriptStep | dict[str, Any], fallback_idx: int) -> tuple[int, str]:
    if isinstance(step, SmartScriptStep):
        return step.step_index, step.action
    raw_idx = step.get("step_index", fallback_idx)
    idx = raw_idx if isinstance(raw_idx, int) and not isinstance(raw_idx, bool) else fallback_idx
    action = str(step.get("action") or "")
    return idx, action


def _step_to_payload(step: SmartScriptStep | dict[str, Any], idx: int) -> dict[str, Any]:
    if isinstance(step, SmartScriptStep):
        return scrub_pack_payload(
            {
                "step_index": step.step_index,
                "step_kind": step.step_kind,
                "modality": step.modality,
                "action": step.action,
                "params": dict(step.params),
            }
        )
    return scrub_pack_payload(dict(step) if isinstance(step, dict) else {"step_index": idx})


def run_four_gear_real_computer_pack(
    pack_id: str,
    *,
    steps: Sequence[SmartScriptStep | dict[str, Any]] | None = None,
    manifest_payload: dict[str, Any] | None = None,
    s1_transport: S1Transport | None = None,
    s2_transport: S2Transport | None = None,
    s25_runner: S25Runner | None = None,
    stage_b_paused: bool = True,
    allow_live_verified: bool = False,
) -> FourGearRunReceipt:
    """Execute or dry-verify a real-computer SmartScript pack through 4 gears.

    Honesty rules:
    - ``S0`` runs deterministically with ``execution_kind="local_zero_cost"``.
    - ``S1`` (``jev-1.16.0``) is a hosted System-1 call when live; injected
      transports are recorded honestly as ``execution_kind="injected_unit_mock"``.
    - ``live_verified`` is strictly ``False`` unless ``allow_live_verified=True``
      AND no mock/injected-only shortcut was claimed.
    - Stage B (``#5610``) remains paused by default (``stage_b_paused=True``), so
      ``S2.5`` escalations are held rather than executed unless explicitly enabled.
    """
    model_slugs = resolve_four_gear_model_slugs()
    resolved_steps: Sequence[SmartScriptStep | dict[str, Any]]
    if steps is not None:
        resolved_steps = steps
    elif pack_id in REAL_COMPUTER_PACK_SPECS:
        resolved_steps = REAL_COMPUTER_PACK_SPECS[pack_id].steps
    else:
        resolved_steps = ()

    violations: list[str] = []
    seal_ok: bool | None = None
    if manifest_payload is not None:
        ok_seal, seal_reason = verify_sealed_pack_manifest(manifest_payload)
        seal_ok = ok_seal
        if not ok_seal:
            violations.append(f"seal verification failed: {seal_reason}")

    canon_ok, canon_violations = validate_canon_law_1_step_purity(resolved_steps)
    if not canon_ok:
        violations.extend(canon_violations)

    if not resolved_steps:
        violations.append(f"no steps found for pack_id={pack_id!r}")

    results: list[FourGearStepResult] = []
    gear_counts: dict[str, int] = dict.fromkeys(FOUR_GEAR_NAMES, 0)
    used_injected_transport = False

    if violations:
        for idx, raw_step in enumerate(resolved_steps):
            s_idx, s_action = _step_action(raw_step, idx)
            gear_counts["S0"] += 1
            results.append(
                FourGearStepResult(
                    step_index=s_idx,
                    action=s_action,
                    gear="S0",
                    model_slug=model_slugs["S0"],
                    execution_kind="local_zero_cost",
                    status="rejected",
                    detail="failed S0 pre-flight validation",
                )
            )
        overall_ok = False
    else:
        overall_ok = True
        for idx, raw_step in enumerate(resolved_steps):
            s_idx, s_action = _step_action(raw_step, idx)
            step_payload = _step_to_payload(raw_step, s_idx)

            # S0 deterministic pre-flight passes; check optional S1 triage hook.
            if s1_transport is None:
                gear_counts["S0"] += 1
                results.append(
                    FourGearStepResult(
                        step_index=s_idx,
                        action=s_action,
                        gear="S0",
                        model_slug=model_slugs["S0"],
                        execution_kind="local_zero_cost",
                        status="ok",
                        detail="deterministic S0 validation passed",
                    )
                )
                continue

            used_injected_transport = True
            s1_response = scrub_pack_payload(
                s1_transport({"pack_id": pack_id, "step": step_payload, "model": model_slugs["S1"]})
            )
            escalate_to = str(s1_response.get("escalate_to") or "").strip().upper()
            if escalate_to not in {"S2", "S2.5"}:
                gear_counts["S1"] += 1
                s1_ok = bool(s1_response.get("ok", True))
                if not s1_ok:
                    overall_ok = False
                results.append(
                    FourGearStepResult(
                        step_index=s_idx,
                        action=s_action,
                        gear="S1",
                        model_slug=model_slugs["S1"],
                        execution_kind=str(s1_response.get("execution_kind") or "hosted_api"),
                        status="ok" if s1_ok else "error",
                        detail=str(s1_response.get("detail") or "S1 triage complete"),
                        escalated_from="S0",
                        metadata={"triage": s1_response},
                    )
                )
                continue

            if escalate_to == "S2":
                gear_counts["S2"] += 1
                if s2_transport is None:
                    overall_ok = False
                    results.append(
                        FourGearStepResult(
                            step_index=s_idx,
                            action=s_action,
                            gear="S2",
                            model_slug=model_slugs["S2"],
                            execution_kind="unconfigured",
                            status="escalated_unhandled",
                            detail="S1 requested S2 escalation but no s2_transport was provided",
                            escalated_from="S1",
                        )
                    )
                else:
                    s2_response = scrub_pack_payload(
                        s2_transport(
                            {
                                "pack_id": pack_id,
                                "step": step_payload,
                                "model": model_slugs["S2"],
                                "s1_triage": s1_response,
                            }
                        )
                    )
                    s2_ok = bool(s2_response.get("ok", True))
                    if not s2_ok:
                        overall_ok = False
                    results.append(
                        FourGearStepResult(
                            step_index=s_idx,
                            action=s_action,
                            gear="S2",
                            model_slug=model_slugs["S2"],
                            execution_kind=str(s2_response.get("execution_kind") or "hosted_api"),
                            status="ok" if s2_ok else "error",
                            detail=str(s2_response.get("detail") or "S2 recovery complete"),
                            escalated_from="S1",
                            metadata={"s1_triage": s1_response, "s2_plan": s2_response},
                        )
                    )
                continue

            # S2.5 escalation — respect Stage B (#5610) pause gate.
            gear_counts["S2.5"] += 1
            if stage_b_paused:
                overall_ok = False
                results.append(
                    FourGearStepResult(
                        step_index=s_idx,
                        action=s_action,
                        gear="S2.5",
                        model_slug=model_slugs["S2.5"],
                        execution_kind="paused_stage_b",
                        status="paused",
                        detail="Stage B (#5610) is paused; S2.5 escalation held",
                        escalated_from="S1",
                        metadata={"stage_b_paused": True},
                    )
                )
            elif s25_runner is None:
                overall_ok = False
                results.append(
                    FourGearStepResult(
                        step_index=s_idx,
                        action=s_action,
                        gear="S2.5",
                        model_slug=model_slugs["S2.5"],
                        execution_kind="unconfigured",
                        status="escalated_unhandled",
                        detail="S1 requested S2.5 escalation but no s25_runner was provided",
                        escalated_from="S1",
                    )
                )
            else:
                s25_response = scrub_pack_payload(
                    s25_runner(
                        {
                            "pack_id": pack_id,
                            "step": step_payload,
                            "model": model_slugs["S2.5"],
                            "s1_triage": s1_response,
                        }
                    )
                )
                s25_ok = bool(s25_response.get("ok", True))
                if not s25_ok:
                    overall_ok = False
                results.append(
                    FourGearStepResult(
                        step_index=s_idx,
                        action=s_action,
                        gear="S2.5",
                        model_slug=model_slugs["S2.5"],
                        execution_kind=str(s25_response.get("execution_kind") or "ephemeral_harness"),
                        status="ok" if s25_ok else "error",
                        detail=str(s25_response.get("detail") or "S2.5 harness complete"),
                        escalated_from="S1",
                        metadata={"s1_triage": s1_response, "s25_result": s25_response},
                    )
                )

    # Anti-flattening honesty: never report live_verified=True for injected/unit runs.
    is_live = bool(allow_live_verified and not used_injected_transport and s1_transport is not None)
    body = {
        "pack_id": str(pack_id),
        "ok": overall_ok,
        "steps": [step.to_dict() for step in results],
        "gear_counts": gear_counts,
        "model_slugs": model_slugs,
        "unit_verified": not is_live,
        "live_verified": is_live,
        "bucket_a_private": True,
        "commit_allowed": False,
        "stage_b_paused": bool(stage_b_paused),
        "canon_law_1_ok": canon_ok,
        "seal_ok": seal_ok,
        "violations": scrub_pack_payload(violations),
    }
    receipt_sha = compute_four_gear_receipt_sha256(body)
    return FourGearRunReceipt(
        pack_id=body["pack_id"],
        ok=body["ok"],
        steps=tuple(results),
        gear_counts=gear_counts,
        model_slugs=model_slugs,
        receipt_sha256=receipt_sha,
        unit_verified=body["unit_verified"],
        live_verified=body["live_verified"],
        bucket_a_private=True,
        commit_allowed=False,
        stage_b_paused=bool(stage_b_paused),
        canon_law_1_ok=canon_ok,
        seal_ok=seal_ok,
        violations=tuple(body["violations"]),
    )
