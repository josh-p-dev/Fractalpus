"""Deterministic SmartScript Canary Auto-Healer.

Scans degraded SmartScripts in ``.ops/smartscripts/``, runs ``--dry-run`` and
CLI schema verification, applies deterministic repairs (CLI flag/positional-arg
drift and adaptive timeout bumps) via ``mint_patched_version()``, verifies that
the canary probe passes, resets ``health.json -> healthy``, and refreshes
``capability_index.json``.

Pure Python 3.10+ stdlib only; zero import-time side effects.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.smartscripts._primitives import _evaluate_condition, _utc_now_iso
from fractalpus.smartscripts.breakers import extract_cli_subcommands
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    mint_patched_version,
    validate_step_safety,
)
from fractalpus.smartscripts.drift_detector import detect_drift
from fractalpus.smartscripts.healer import (
    StepFailureContext,
    _health_lock,
    _health_snapshot,
    _read_state_file,
    propose_cli_flag_drift_repair,
    propose_deterministic_repair,
    sync_health_record_fields,
)
from fractalpus.smartscripts.pack_rollout_controller import (
    PackRolloutController,
    PackRolloutRecord,
    evaluate_pack_canary_rollout,
)
from fractalpus.smartscripts.runtime import (
    SmartScriptRuntime,
    SmartScriptStore,
    _atomic_write_json,
    update_capability_index,
)
from fractalpus.smartscripts.runtime_cells.store import (
    _get_store_queue_lock,
    _quarantine_corrupt_file,
)

__all__ = [
    "CanaryDriftReceipt",
    "CanarySkillReport",
    "PackRolloutController",
    "ShadowDiffReceipt",
    "SmartScriptCanary",
    "compare_shadow_vs_baseline",
    "emit_drift_receipt",
    "evaluate_pack_canary_rollout",
    "probe_runtime_drift",
    "quarantine_on_repeated_divergence",
    "run_smartscript_canary",
    "validate_canary_pass_gate",
]


def _is_finite_number(value: Any) -> bool:
    """Return True iff ``value`` is a non-bool int/float and finite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def validate_canary_pass_gate(
    metrics: Mapping[str, Any] | None,
    *,
    min_samples: int = 1,
    min_pass_rate: float = 1.0,
    max_error_rate: float = 0.0,
) -> tuple[bool, str]:
    """Fail-closed validation for canary pass-gate metrics.

    Rejects missing/empty metrics, ``bool``-as-number values, ``NaN``/``Inf``/``-Inf``,
    missing/empty samples, and out-of-range rates.
    """
    if isinstance(min_samples, bool) or not isinstance(min_samples, int) or min_samples < 1:
        return False, "invalid_min_samples"
    if not _is_finite_number(min_pass_rate) or not (0.0 <= float(min_pass_rate) <= 1.0):
        return False, "invalid_min_pass_rate_threshold"
    if not _is_finite_number(max_error_rate) or not (0.0 <= float(max_error_rate) <= 1.0):
        return False, "invalid_max_error_rate_threshold"
    if not isinstance(metrics, Mapping) or not metrics:
        return False, "missing_or_empty_metrics"

    for key, value in metrics.items():
        if isinstance(value, float) and not math.isfinite(value):
            return False, f"non_finite_metric:{key}"

    if "samples" in metrics:
        raw_samples = metrics["samples"]
        if isinstance(raw_samples, bool):
            return False, "bool_as_number:samples"
        if isinstance(raw_samples, int):
            sample_count = raw_samples
        elif isinstance(raw_samples, Sequence) and not isinstance(raw_samples, (str, bytes)):
            sample_count = len(raw_samples)
        else:
            return False, "invalid_samples_type"
    elif "sample_count" in metrics:
        raw_count = metrics["sample_count"]
        if isinstance(raw_count, bool) or not isinstance(raw_count, int):
            return False, "invalid_sample_count"
        sample_count = raw_count
    else:
        return False, "missing_samples"

    if sample_count < min_samples:
        return False, f"insufficient_samples:{sample_count}<{min_samples}"

    if "pass_rate" in metrics:
        pr = metrics["pass_rate"]
        if isinstance(pr, bool):
            return False, "bool_as_number:pass_rate"
        if not _is_finite_number(pr):
            return False, "non_finite_or_non_numeric:pass_rate"
        pr_f = float(pr)
        if not (0.0 <= pr_f <= 1.0):
            return False, "out_of_range:pass_rate"
        if pr_f < float(min_pass_rate):
            return False, f"pass_rate_below_threshold:{pr_f}<{float(min_pass_rate)}"

    if "error_rate" in metrics:
        er = metrics["error_rate"]
        if isinstance(er, bool):
            return False, "bool_as_number:error_rate"
        if not _is_finite_number(er):
            return False, "non_finite_or_non_numeric:error_rate"
        er_f = float(er)
        if not (0.0 <= er_f <= 1.0):
            return False, "out_of_range:error_rate"
        if er_f > float(max_error_rate):
            return False, f"error_rate_above_threshold:{er_f}>{float(max_error_rate)}"

    if (
        "pass_rate" in metrics
        and "error_rate" in metrics
        and float(metrics["pass_rate"]) + float(metrics["error_rate"]) > 1.0 + 1e-9
    ):
        return False, "inconsistent_rates:pass_rate+error_rate>1.0"

    return True, "ok"


def _step_index_or_default(step: Any, idx: int) -> int:
    raw = getattr(step, "step_index", None)
    if raw is None and isinstance(step, Mapping):
        raw = step.get("step_index")
    if isinstance(raw, int) and not isinstance(raw, bool):
        return raw
    return idx


def _load_fleet_skill_ids() -> frozenset[str]:
    try:
        from fractalpus.smartscripts.fleet_ops import FLEET_SKILL_IDS

        return frozenset(FLEET_SKILL_IDS)
    except Exception:  # noqa: BLE001
        return frozenset()


def _is_auto_enable_eligible_fleet_manifest(
    skill_id: str,
    manifest_data: Mapping[str, Any],
    health_state: str,
    *,
    health: Mapping[str, Any] | None = None,
    active: Mapping[str, Any] | None = None,
) -> bool:
    if skill_id not in _load_fleet_skill_ids():
        return False
    if health_state in ("retired", "quarantined", "invalid"):
        return False
    for record in (health or {}, active or {}):
        if record.get("retired") or record.get("quarantined"):
            return False
    if manifest_data.get("rollback_disabled") is True:
        return False
    return not str(manifest_data.get("rollback_reason") or "").strip()


def _read_active_manifest_raw(sdir: Path, active: Mapping[str, Any]) -> dict[str, Any]:
    raw_ver = active.get("active_version")
    manifest_path: Path | None = None
    if isinstance(raw_ver, int) and not isinstance(raw_ver, bool):
        cand = sdir / f"v{raw_ver}.manifest.json"
        if cand.is_file():
            manifest_path = cand
    if manifest_path is None:
        versions = sorted(sdir.glob("v*.manifest.json"))
        if versions:
            manifest_path = versions[-1]
    if manifest_path is None:
        return {}
    return _read_state_file(manifest_path)


@dataclass(frozen=True)
class CanaryDriftReceipt:
    """Structured drift receipt emitted by continuous canary probing."""

    skill_id: str
    drifted: bool
    drift_kind: str = "none"
    severity: str = "info"
    recommended_action: str = "none"
    breaker_state: str = "closed"
    reason: str = ""
    timestamp_utc: str = ""
    schema_version: str = "1.0"
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "drifted": self.drifted,
            "drift_kind": self.drift_kind,
            "severity": self.severity,
            "recommended_action": self.recommended_action,
            "breaker_state": self.breaker_state,
            "reason": self.reason,
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
            "details": copy.deepcopy(self.details),
        }


@dataclass(frozen=True)
class ShadowDiffReceipt:
    """Deterministic shadow-vs-baseline diff receipt."""

    skill_id: str
    matched: bool
    divergence_kind: str = "none"
    diffs: tuple[dict[str, Any], ...] = ()
    baseline_sha256: str = ""
    shadow_sha256: str = ""
    timestamp_utc: str = ""
    schema_version: str = "1.0"

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "matched": self.matched,
            "divergence_kind": self.divergence_kind,
            "diffs": [copy.deepcopy(d) for d in self.diffs],
            "baseline_sha256": self.baseline_sha256,
            "shadow_sha256": self.shadow_sha256,
            "timestamp_utc": self.timestamp_utc,
            "schema_version": self.schema_version,
        }


def _canonical_sha256(value: Any) -> str:
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(payload).hexdigest()


def _diff_values(baseline: Any, shadow: Any, path: str = "$") -> list[dict[str, Any]]:
    """Deterministically compare two JSON-like values and return sorted path-level diffs."""
    diffs: list[dict[str, Any]] = []
    # Guard bool vs int because isinstance(True, int) is True and True == 1 in Python.
    if isinstance(baseline, bool) != isinstance(shadow, bool):
        diffs.append(
            {
                "path": path,
                "kind": "type_mismatch",
                "baseline": baseline,
                "shadow": shadow,
            }
        )
        return diffs

    if isinstance(baseline, Mapping) and isinstance(shadow, Mapping):
        all_keys = sorted(set(baseline.keys()) | set(shadow.keys()), key=str)
        for key in all_keys:
            child_path = f"{path}.{key}"
            in_base = key in baseline
            in_shadow = key in shadow
            if in_base and not in_shadow:
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "missing_key",
                        "baseline": baseline[key],
                        "shadow": None,
                    }
                )
            elif in_shadow and not in_base:
                diffs.append(
                    {
                        "path": child_path,
                        "kind": "extra_key",
                        "baseline": None,
                        "shadow": shadow[key],
                    }
                )
            else:
                diffs.extend(_diff_values(baseline[key], shadow[key], child_path))
        return diffs

    if isinstance(baseline, list) and isinstance(shadow, list):
        if len(baseline) != len(shadow):
            diffs.append(
                {
                    "path": path,
                    "kind": "length_mismatch",
                    "baseline": len(baseline),
                    "shadow": len(shadow),
                }
            )
        for idx in range(min(len(baseline), len(shadow))):
            diffs.extend(_diff_values(baseline[idx], shadow[idx], f"{path}[{idx}]"))
        return diffs

    if type(baseline) is not type(shadow):
        diffs.append(
            {
                "path": path,
                "kind": "type_mismatch",
                "baseline": baseline,
                "shadow": shadow,
            }
        )
        return diffs

    if isinstance(baseline, float) and (not math.isfinite(baseline) or not math.isfinite(shadow)):
        diffs.append(
            {
                "path": path,
                "kind": "non_finite_value",
                "baseline": str(baseline),
                "shadow": str(shadow),
            }
        )
        return diffs

    if baseline != shadow:
        diffs.append(
            {
                "path": path,
                "kind": "value_mismatch",
                "baseline": baseline,
                "shadow": shadow,
            }
        )
    return diffs


def compare_shadow_vs_baseline(
    skill_id: str,
    baseline_output: Any,
    shadow_output: Any,
    *,
    required_keys: Sequence[str] | None = None,
) -> ShadowDiffReceipt:
    """Deterministically compare shadow output against baseline output and optional schema keys."""
    diffs: list[dict[str, Any]] = []
    schema_missing = False
    if required_keys:
        if not isinstance(shadow_output, Mapping):
            schema_missing = True
            diffs.append(
                {
                    "path": "$",
                    "kind": "schema_mismatch",
                    "baseline": sorted(str(k) for k in required_keys),
                    "shadow": type(shadow_output).__name__,
                }
            )
        else:
            for key in sorted(str(k) for k in required_keys):
                if key not in shadow_output:
                    schema_missing = True
                    diffs.append(
                        {
                            "path": f"$.{key}",
                            "kind": "schema_mismatch",
                            "baseline": "<required>",
                            "shadow": None,
                        }
                    )

    value_diffs = _diff_values(baseline_output, shadow_output)
    all_diffs = sorted(
        [*diffs, *value_diffs],
        key=lambda d: (str(d.get("path", "")), str(d.get("kind", ""))),
    )
    if not all_diffs:
        divergence_kind = "none"
    elif schema_missing:
        divergence_kind = "schema_mismatch"
    elif any(d.get("kind") == "type_mismatch" for d in all_diffs):
        divergence_kind = "type_mismatch"
    else:
        divergence_kind = "output_mismatch"

    return ShadowDiffReceipt(
        skill_id=skill_id,
        matched=len(all_diffs) == 0,
        divergence_kind=divergence_kind,
        diffs=tuple(all_diffs),
        baseline_sha256=_canonical_sha256(baseline_output),
        shadow_sha256=_canonical_sha256(shadow_output),
        timestamp_utc=_utc_now_iso(),
    )


def quarantine_on_repeated_divergence(
    skill_id: str,
    receipt: ShadowDiffReceipt,
    *,
    store_dir: Path | str,
    divergence_threshold: int = 2,
) -> dict[str, Any]:
    """Track shadow-vs-baseline divergence and quarantine fail-closed on repeated mismatch."""
    if (
        isinstance(divergence_threshold, bool)
        or not isinstance(divergence_threshold, int)
        or divergence_threshold < 1
    ):
        raise ValueError("divergence_threshold must be a positive int")
    store_path = Path(store_dir)
    sdir = store_path / skill_id
    sdir.mkdir(parents=True, exist_ok=True)
    threshold = divergence_threshold
    now = _utc_now_iso()
    receipt_path: Path | None = None

    with _health_lock(sdir):
        health = _read_state_file(sdir / "health.json")
        if receipt.matched:
            health.update(
                {
                    "skill_id": skill_id,
                    "shadow_divergence_count": 0,
                    "last_shadow_match_utc": now,
                }
            )
            _atomic_write_json(sdir / "health.json", health)
            return {
                "quarantined": False,
                "divergence_count": 0,
                "receipt_path": None,
            }

        raw_prev = health.get("shadow_divergence_count")
        if raw_prev is None:
            prev_count = 0
        elif isinstance(raw_prev, bool) or not isinstance(raw_prev, int) or raw_prev < 0:
            raise ValueError(f"corrupt shadow_divergence_count in health.json: {raw_prev!r}")
        else:
            prev_count = raw_prev
        new_count = prev_count + 1
        should_quarantine = new_count >= threshold
        health.update(
            {
                "skill_id": skill_id,
                "shadow_divergence_count": new_count,
                "last_shadow_divergence_utc": now,
                "last_shadow_divergence_kind": receipt.divergence_kind,
            }
        )
        if should_quarantine:
            reason = f"shadow_divergence_threshold_reached({new_count})"
            sync_health_record_fields(health, "quarantined", skill_id=skill_id)
            health.update(
                {
                    "quarantine_reason": reason,
                    "quarantined_utc": now,
                }
            )
            active_path = sdir / "active.json"
            active = _read_state_file(active_path)
            sync_health_record_fields(active, "quarantined", skill_id=skill_id)
            active.update(
                {
                    "quarantine_reason": reason,
                    "quarantined_utc": now,
                }
            )
            _atomic_write_json(active_path, active)
        _atomic_write_json(sdir / "health.json", health)

    drift_receipt = CanaryDriftReceipt(
        skill_id=skill_id,
        drifted=True,
        drift_kind="shadow_divergence",
        severity="critical" if should_quarantine else "warning",
        recommended_action="quarantine" if should_quarantine else "deopt_fallback",
        breaker_state="demoted" if should_quarantine else "open",
        reason=f"shadow_vs_baseline_{receipt.divergence_kind} (count={new_count}/{threshold})",
        timestamp_utc=now,
        details=receipt.to_dict(),
    )
    receipt_path = emit_drift_receipt(drift_receipt, store_dir=store_path)
    return {
        "quarantined": should_quarantine,
        "divergence_count": new_count,
        "receipt_path": str(receipt_path) if receipt_path is not None else None,
    }


def emit_drift_receipt(
    receipt: CanaryDriftReceipt,
    *,
    store_dir: Path | str | None = None,
) -> Path | None:
    """Atomically persist a ``CanaryDriftReceipt`` under ``<store_dir>/drift_receipts/``."""
    if store_dir is None:
        return None
    safe_skill_id = (
        str(receipt.skill_id)
        .replace("/", "_")
        .replace("\\", "_")
        .replace("..", "_")
        .strip()
        or "unknown"
    )
    receipt_path = Path(store_dir) / "drift_receipts" / f"{safe_skill_id}.drift.json"
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(receipt_path, receipt.to_dict())
    return receipt_path


def probe_runtime_drift(
    skill_id: str,
    *,
    error: str = "",
    cli_schema_ok: bool = True,
    dry_run_ok: bool = True,
    breaker_state: str = "closed",
    store_dir: Path | str | None = None,
    details: Mapping[str, Any] | None = None,
) -> CanaryDriftReceipt:
    """Evaluate runtime drift signals and optionally emit a structured drift receipt."""
    err_text = str(error or "").strip()
    if breaker_state == "demoted":
        drifted = True
        drift_kind = "circuit_demoted"
        severity = "critical"
        recommended_action = "recompile"
    elif breaker_state == "open":
        drifted = True
        drift_kind = "circuit_open"
        severity = "warning"
        recommended_action = "recompile"
    elif not cli_schema_ok:
        drifted = True
        drift_kind = "cli_schema_drift"
        severity = "critical"
        recommended_action = "recompile"
    elif not dry_run_ok:
        drifted = True
        drift_kind = "dry_run_failure"
        severity = "warning"
        recommended_action = "recompile"
    elif breaker_state not in ("closed", "half_open"):
        drifted = True
        drift_kind = "invalid_breaker_state"
        severity = "critical"
        recommended_action = "recompile"
    elif err_text:
        drifted = True
        drift_kind = "runtime_degradation"
        severity = "warning"
        recommended_action = "recompile"
    else:
        drifted = False
        drift_kind = "none"
        severity = "info"
        recommended_action = "none"

    receipt_details = dict(details) if details is not None else {}
    if "drift_report" not in receipt_details:
        drift_report = detect_drift(
            skill_id,
            schema_errors=None if cli_schema_ok else [err_text or "cli_schema_drift"],
            dry_run_ok=dry_run_ok,
            dry_run_error="" if dry_run_ok else (err_text or "dry_run_failure"),
            breaker_state=breaker_state,
            error=err_text,
        )
        receipt_details["drift_report"] = drift_report.to_dict()

    receipt = CanaryDriftReceipt(
        skill_id=skill_id,
        drifted=drifted,
        drift_kind=drift_kind,
        severity=severity,
        recommended_action=recommended_action,
        breaker_state=breaker_state,
        reason=err_text if err_text else (drift_kind if drifted else ""),
        timestamp_utc=_utc_now_iso(),
        details=receipt_details,
    )
    if drifted and store_dir is not None:
        emit_drift_receipt(receipt, store_dir=store_dir)
    return receipt


@dataclass
class CanarySkillReport:
    """Structured outcome for a single skill evaluated by ``SmartScriptCanary``."""

    skill_id: str
    previous_state: str
    new_state: str
    previous_version: int | None = None
    new_version: int | None = None
    repaired: bool = False
    recovered: bool = False
    auto_enabled: bool = False
    dry_run_passed: bool = False
    cli_schema_passed: bool = False
    repair_reason: str = ""
    error: str = ""
    patch_diff: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "skill_id": self.skill_id,
            "previous_state": self.previous_state,
            "new_state": self.new_state,
            "previous_version": self.previous_version,
            "new_version": self.new_version,
            "repaired": self.repaired,
            "recovered": self.recovered,
            "auto_enabled": self.auto_enabled,
            "dry_run_passed": self.dry_run_passed,
            "cli_schema_passed": self.cli_schema_passed,
            "repair_reason": self.repair_reason,
            "error": self.error,
            "patch_diff": copy.deepcopy(self.patch_diff),
        }


def _default_probe_value(param_type: str, name: str, repo_root: Path) -> Any:
    if name == "repo_root":
        return str(repo_root)
    if name == "dry_run":
        return True
    if name in ("lane_id", "conversation_id"):
        return "00000000-0000-4000-8000-000000000000"
    if name == "old_shift_id":
        return "00000000-0000-4000-8000-000000000001"
    if name == "new_shift_id":
        return "00000000-0000-4000-8000-000000000002"
    ptype = str(param_type).strip().lower()
    if ptype == "bool":
        return False
    if ptype == "int":
        return 0
    if ptype == "float":
        return 0.0
    if ptype == "list":
        return []
    if ptype == "dict":
        return {}
    return "canary"


def _build_dry_run_inputs(manifest: SmartScriptManifest, repo_root: Path) -> dict[str, Any]:
    inputs: dict[str, Any] = {}
    for spec in manifest.input_schema:
        if spec.name == "repo_root":
            inputs[spec.name] = str(repo_root)
        elif spec.name == "dry_run":
            inputs[spec.name] = True
        elif spec.default is not None:
            inputs[spec.name] = copy.deepcopy(spec.default)
        elif spec.allowed_values:
            inputs[spec.name] = copy.deepcopy(spec.allowed_values[0])
        elif spec.required:
            inputs[spec.name] = _default_probe_value(spec.param_type, spec.name, repo_root)
    return inputs


def _check_step_cli_schema(
    step: SmartScriptStep,
    *,
    known_subcommands: set[str],
    repo_root: Path,
    step_index: int | None = None,
) -> tuple[bool, str]:
    """Validate CLI subcommand and flag/positional schema for a step."""
    ok, reason = validate_step_safety(step)
    if not ok:
        return False, f"unsafe_step: {reason}"
    if step.step_kind != "shell":
        return True, "ok"
    params = step.params if isinstance(step.params, dict) else {}
    argv = params.get("argv")
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
        return False, "invalid_shell_argv"

    # Detect known drifted CLI invocations that require repair before passing schema check.
    resolved_idx = _step_index_or_default(step, 0 if step_index is None else step_index)
    dummy_ctx = StepFailureContext(
        skill_id="canary-check",
        version=1,
        failed_step_index=resolved_idx,
        failed_step=step,
        resolved_params=params,
        inputs={},
        prior_step_outputs=[],
        jit_root=repo_root,
    )
    drift = propose_cli_flag_drift_repair(dummy_ctx, repo_root=repo_root)
    if drift is not None:
        return False, f"cli_drift_detected: {drift.reason}"

    if known_subcommands:
        for idx, tok in enumerate(argv):
            base = os.path.basename(str(tok).replace("\\", "/")).lower().removesuffix(".exe")
            if base == "fractalpus" and idx + 1 < len(argv):
                sub = str(argv[idx + 1])
                if not sub.startswith("-") and sub not in known_subcommands:
                    return False, f"unknown_fractalpus_subcommand: {sub}"
    return True, "ok"


def _manifest_supports_preview(manifest: SmartScriptManifest) -> bool:
    """Return True iff every step forwards a declared ``dry_run`` input to a preview handler."""
    declares_dry_run = any(
        getattr(spec, "name", None) == "dry_run" for spec in (manifest.input_schema or ())
    )
    if not declares_dry_run or not manifest.steps:
        return False
    for st in manifest.steps:
        serialized = json.dumps(st.params, default=str)
        if (
            "{{dry_run}}" not in serialized
            and "{{inputs.dry_run}}" not in serialized
            and "{dry_run}" not in serialized
            and "{inputs.dry_run}" not in serialized
        ):
            return False
    return True


def _validate_candidate_plan_in_memory(
    runtime: SmartScriptRuntime,
    manifest: SmartScriptManifest,
    probe_inputs: dict[str, Any],
) -> tuple[bool, str]:
    """Validate inputs, preconditions, and step template rendering without touching disk."""
    valid_inputs, effective_inputs, input_err = runtime._validate_inputs(manifest, probe_inputs)
    if not valid_inputs:
        return False, f"input_validation_failed: {input_err}"
    pre_ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}}
    for cond in manifest.preconditions:
        cond_ok, cond_reason = _evaluate_condition(cond, pre_ctx)
        if not cond_ok:
            return False, f"precondition_failed: {cond_reason}"
    for idx, step in enumerate(manifest.steps):
        step_idx = _step_index_or_default(step, idx)
        ctx: dict[str, Any] = {"inputs": effective_inputs, "outputs": {}, "steps": []}
        if step.when is not None:
            when_ok, _ = _evaluate_condition(step.when, ctx)
            if not when_ok:
                continue
        try:
            runtime.render_step_params(
                step.params,
                effective_inputs,
                [],
                defer_unresolved_steps=True,
            )
        except (KeyError, IndexError) as exc:
            return False, f"template_render_failed(step={step_idx}): {exc}"
    return True, "ok"


def _discover_cellular_cli_subcommands() -> set[str]:
    """Dynamically discover registered Fractalpus CLI subcommands from commands/cli_cells."""
    discovered: set[str] = set()
    try:
        import fractalpus.commands as cmds_pkg

        for name, spec in cmds_pkg.discover_commands().items():
            if name:
                discovered.add(str(name))
            for alias in getattr(spec, "aliases", ()) or ():
                if alias:
                    discovered.add(str(alias))
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        from fractalpus.commands.cli_cells import register_all_cli_cells

        dummy_parser = argparse.ArgumentParser(prog="fractalpus")
        sub = dummy_parser.add_subparsers(dest="command")
        register_all_cli_cells(sub, skip_cmds=set(discovered))
        choices = getattr(sub, "choices", None)
        if isinstance(choices, Mapping):
            discovered.update(str(k) for k in choices if k)
    except Exception:  # noqa: BLE001, S110
        pass

    try:
        from fractalpus.commands import domain_router

        for attr in ("DOMAIN_MAP", "DOMAINS", "DOMAIN_SUBCOMMANDS"):
            obj = getattr(domain_router, attr, None)
            if isinstance(obj, Mapping):
                discovered.update(str(k) for k in obj if k)
    except Exception:  # noqa: BLE001, S110
        pass

    return discovered


class SmartScriptCanary:
    """Scans degraded SmartScripts, applies deterministic repairs, and restores health."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        store_dir: Path | str | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.store_dir = (
            Path(store_dir).resolve()
            if store_dir is not None
            else (self.repo_root / ".ops" / "smartscripts")
        )
        self.store = SmartScriptStore(self.store_dir, include_builtin=False)

    def _discover_known_cli_subcommands(self) -> set[str]:
        found: set[str] = set()
        repo_candidates = (
            self.repo_root / "scripts" / "fractalpus_cli.py",
            self.repo_root / "fractalpus" / "cli.py",
        )
        for cli_path in repo_candidates:
            if cli_path.is_file():
                try:
                    found.update(extract_cli_subcommands(cli_path))
                except Exception:  # noqa: BLE001, S110
                    pass
        if found:
            return found

        pkg_root = Path(__file__).resolve().parents[2]
        for cli_path in (
            pkg_root / "scripts" / "fractalpus_cli.py",
            pkg_root / "fractalpus" / "cli.py",
        ):
            if cli_path.is_file():
                try:
                    found.update(extract_cli_subcommands(cli_path))
                except Exception:  # noqa: BLE001, S110
                    pass

        found.update(_discover_cellular_cli_subcommands())
        return found

    def _load_canary_queue(self) -> dict[str, Any]:
        queue_path = self.store_dir / "canary_queue.json"
        if not queue_path.is_file():
            return {}
        with _get_store_queue_lock(self.store_dir):
            if not queue_path.is_file():
                return {}
            try:
                data = json.loads(queue_path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("skills"), dict):
                    return dict(data["skills"])
                _quarantine_corrupt_file(queue_path, "canary_queue_invalid_schema")
            except (OSError, json.JSONDecodeError) as exc:
                _quarantine_corrupt_file(queue_path, f"canary_queue_read_error: {exc}")
            return {}

    def _dequeue_skill(self, skill_id: str, *, expected_enqueued_utc: str | None = None) -> None:
        """Remove only the target skill/incident entry under the shared store-wide queue lock."""
        queue_path = self.store_dir / "canary_queue.json"
        with _get_store_queue_lock(self.store_dir):
            if not queue_path.is_file():
                return
            try:
                data = json.loads(queue_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    _quarantine_corrupt_file(queue_path, "canary_queue_not_dict")
                    return
                skills = data.get("skills")
                if not isinstance(skills, dict):
                    _quarantine_corrupt_file(queue_path, "canary_queue_skills_not_dict")
                    return
                if skill_id not in skills:
                    return
                entry = skills.get(skill_id)
                if (
                    expected_enqueued_utc is not None
                    and isinstance(entry, dict)
                    and entry.get("enqueued_utc") != expected_enqueued_utc
                ):
                    return
                skills.pop(skill_id, None)
                data["updated_utc"] = _utc_now_iso()
                _atomic_write_json(queue_path, data)
            except (OSError, json.JSONDecodeError) as exc:
                _quarantine_corrupt_file(queue_path, f"canary_queue_read_error: {exc}")

    def _collect_degraded_skill_ids(
        self,
        skill_ids: Sequence[str] | None = None,
    ) -> list[str]:
        if not self.store_dir.is_dir():
            return []
        queued = self._load_canary_queue()
        candidates: list[str] = []
        if skill_ids is not None:
            raw_ids = [str(s) for s in skill_ids]
        else:
            disk_ids = [
                entry.name
                for entry in sorted(self.store_dir.iterdir(), key=lambda p: p.name)
                if entry.is_dir()
                and ((entry / "active.json").is_file() or any(entry.glob("v*.manifest.json")))
            ]
            raw_ids = list(dict.fromkeys([*disk_ids, *sorted(queued.keys())]))

        for sid in raw_ids:
            sdir = self.store_dir / sid
            if not sdir.is_dir():
                continue
            with _health_lock(sdir):
                state, health, active = _health_snapshot(sdir)
            if state in ("retired", "quarantined"):
                continue
            if (
                state in ("degraded", "cooling")
                or bool(health.get("degraded"))
                or bool(active.get("degraded"))
                or sid in queued
            ):
                candidates.append(sid)
                continue
            if sid in _load_fleet_skill_ids():
                try:
                    m_raw = _read_active_manifest_raw(sdir, active)
                except (OSError, ValueError):
                    m_raw = {}
                if (
                    m_raw.get("enabled") is False
                    and _is_auto_enable_eligible_fleet_manifest(
                        sid, m_raw, state, health=health, active=active
                    )
                ):
                    candidates.append(sid)
        return candidates

    def _propose_manifest_repair(
        self,
        manifest: SmartScriptManifest,
        health: Mapping[str, Any],
    ) -> tuple[list[SmartScriptStep] | None, str, dict[str, Any]]:
        """Attempt deterministic zero-token repair across manifest steps."""
        last_reason = str(health.get("last_failure_reason") or "")
        last_class = str(health.get("last_failure_class") or "")
        inferred_exit: int | None = None
        if "124" in last_reason:
            inferred_exit = 124
        elif "exit_code 2" in last_reason:
            inferred_exit = 2

        fleet_hints: dict[str, str] = {}
        try:
            from fractalpus.smartscripts.fleet_ops import get_fleet_catalog

            spec = get_fleet_catalog().get(manifest.skill_id)
            if spec is not None:
                fleet_hints = dict(spec.default_flag_hints)
        except Exception:  # noqa: BLE001
            fleet_hints = {}

        patched_steps = copy.deepcopy(manifest.steps)
        reasons: list[str] = []
        combined_diff: dict[str, Any] = {}
        any_changed = False

        for idx, step in enumerate(patched_steps):
            step_idx = _step_index_or_default(step, idx)
            ctx = StepFailureContext(
                skill_id=manifest.skill_id,
                version=manifest.version,
                failed_step_index=step_idx,
                failed_step=step,
                resolved_params=step.params if isinstance(step.params, dict) else {},
                inputs={},
                prior_step_outputs=[],
                exit_code=inferred_exit,
                stderr=last_reason,
                error_message=f"{last_class} {last_reason}".strip(),
                jit_root=self.repo_root,
            )
            proposal = propose_cli_flag_drift_repair(ctx, repo_root=self.repo_root)
            if proposal is None:
                proposal = propose_deterministic_repair(ctx, flag_hints=fleet_hints)
            if proposal is not None:
                ok_safe, _ = validate_step_safety(proposal.patched_step)
                if ok_safe:
                    patched_steps[idx] = proposal.patched_step
                    reasons.append(f"step[{step_idx}]: {proposal.reason}")
                    combined_diff[f"step_{step_idx}"] = proposal.patch_diff
                    any_changed = True

        if not any_changed:
            return None, "", {}
        return patched_steps, "; ".join(reasons), combined_diff

    def _write_healthy_state_locked(
        self,
        sdir: Path,
        skill_id: str,
        active_version: int,
        manifest_path: Path,
        *,
        repaired: bool,
        auto_enable_fleet: bool = False,
    ) -> bool:
        health = _read_state_file(sdir / "health.json")
        sync_health_record_fields(health, "healthy", skill_id=skill_id)
        health.update(
            {
                "version": active_version,
                "consecutive_failures": 0,
                "transient_failures": 0,
                "structural_failures": 0,
                "cooling_until_utc": "",
                "half_open_probe": False,
                "last_recovery_utc": _utc_now_iso(),
                "healed_by": "smartscript_canary",
                "canary_repaired": bool(repaired),
            }
        )
        _atomic_write_json(sdir / "health.json", health)

        active_path = sdir / "active.json"
        if active_path.is_file():
            try:
                active_data = json.loads(active_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                active_data = {"skill_id": skill_id}
            active_data["active_version"] = active_version
            sync_health_record_fields(active_data, "healthy", skill_id=skill_id)
            active_data["consecutive_failures"] = 0
            _atomic_write_json(active_path, active_data)

        did_enable = False
        manifest_targets: list[Path] = []
        if manifest_path.is_file():
            manifest_targets.append(manifest_path)
        v1_path = sdir / "v1.manifest.json"
        if v1_path.is_file() and v1_path != manifest_path:
            manifest_targets.append(v1_path)

        for target in manifest_targets:
            try:
                m_raw = json.loads(target.read_text(encoding="utf-8"))
                if not isinstance(m_raw, dict):
                    continue
                if m_raw.get("skill_id") and str(m_raw["skill_id"]) != skill_id:
                    continue
                # Only update mutable operational fields that sit outside manifest_sha256.
                changed = False
                if m_raw.get("degraded") is not False:
                    m_raw["degraded"] = False
                    changed = True
                if m_raw.get("consecutive_failures") != 0:
                    m_raw["consecutive_failures"] = 0
                    changed = True
                will_enable = False
                if (
                    auto_enable_fleet
                    and target == manifest_path
                    and m_raw.get("enabled") is False
                    and not m_raw.get("rollback_disabled")
                    and not str(m_raw.get("rollback_reason") or "").strip()
                ):
                    m_raw["enabled"] = True
                    will_enable = True
                    changed = True
                if changed:
                    _atomic_write_json(target, m_raw)
                    if will_enable:
                        did_enable = True
            except (OSError, ValueError, UnicodeDecodeError):
                pass

        try:
            update_capability_index(self.store_dir)
        except Exception:  # noqa: BLE001, S110
            pass
        return did_enable

    def _reset_skill_health(
        self,
        skill_id: str,
        active_version: int,
        manifest_path: Path,
        *,
        repaired: bool,
    ) -> None:
        sdir = self.store.skill_dir(skill_id)
        with _health_lock(sdir):
            self._write_healthy_state_locked(
                sdir,
                skill_id,
                active_version,
                manifest_path,
                repaired=repaired,
            )
        self._dequeue_skill(skill_id)

    def probe_skill_drift(
        self,
        skill_id: str,
        *,
        emit_receipt: bool = True,
        known_subcommands: set[str] | None = None,
        breaker_state: str = "closed",
    ) -> CanaryDriftReceipt:
        """Probe a skill for integrity, CLI schema, and in-memory dry-run drift."""
        try:
            manifest, _, script_path = self.store.load_manifest(skill_id)
        except (FileNotFoundError, ValueError, OSError) as exc:
            load_err = f"load_failed: {exc}"
            drift_report = detect_drift(
                skill_id,
                integrity_ok=False,
                integrity_error=load_err,
                breaker_state=breaker_state,
                error=load_err,
            )
            receipt = CanaryDriftReceipt(
                skill_id=skill_id,
                drifted=True,
                drift_kind="integrity_failure",
                severity="critical",
                recommended_action="recompile",
                breaker_state=breaker_state,
                reason=load_err,
                timestamp_utc=_utc_now_iso(),
                details={"drift_report": drift_report.to_dict()},
            )
            if emit_receipt:
                emit_drift_receipt(receipt, store_dir=self.store_dir)
            return receipt

        integrity_ok, integrity_err = manifest.verify_integrity(script_path)
        if not integrity_ok:
            int_err_msg = f"integrity_failed: {integrity_err}"
            drift_report = detect_drift(
                skill_id,
                integrity_ok=False,
                integrity_error=int_err_msg,
                breaker_state=breaker_state,
                error=int_err_msg,
            )
            receipt = CanaryDriftReceipt(
                skill_id=skill_id,
                drifted=True,
                drift_kind="integrity_failure",
                severity="critical",
                recommended_action="recompile",
                breaker_state=breaker_state,
                reason=int_err_msg,
                timestamp_utc=_utc_now_iso(),
                details={
                    "version": int(manifest.version),
                    "drift_report": drift_report.to_dict(),
                },
            )
            if emit_receipt:
                emit_drift_receipt(receipt, store_dir=self.store_dir)
            return receipt

        subcommands = (
            known_subcommands
            if known_subcommands is not None
            else self._discover_known_cli_subcommands()
        )
        schema_errors: list[str] = []
        for idx, step in enumerate(manifest.steps):
            step_idx = _step_index_or_default(step, idx)
            ok_schema, schema_msg = _check_step_cli_schema(
                step,
                known_subcommands=subcommands,
                repo_root=self.repo_root,
                step_index=step_idx,
            )
            if not ok_schema:
                schema_errors.append(f"step[{step_idx}]: {schema_msg}")
        cli_schema_ok = len(schema_errors) == 0

        probe_inputs = _build_dry_run_inputs(manifest, self.repo_root)
        runtime = SmartScriptRuntime(store_dir=self.store_dir)
        dry_run_ok, dry_run_err = _validate_candidate_plan_in_memory(
            runtime, manifest, probe_inputs
        )

        err_parts: list[str] = []
        if not cli_schema_ok:
            err_parts.append("; ".join(schema_errors))
        if not dry_run_ok:
            err_parts.append(f"dry_run_failed: {dry_run_err}")
        combined_err = "; ".join(err_parts)

        drift_report = detect_drift(
            skill_id,
            schema_errors=schema_errors,
            dry_run_ok=dry_run_ok,
            dry_run_error=dry_run_err,
            integrity_ok=True,
            integrity_error="",
            breaker_state=breaker_state,
            error=combined_err,
        )

        receipt = probe_runtime_drift(
            skill_id,
            error=combined_err,
            cli_schema_ok=cli_schema_ok,
            dry_run_ok=dry_run_ok,
            breaker_state=breaker_state,
            store_dir=self.store_dir if emit_receipt else None,
            details={
                "version": int(manifest.version),
                "cli_schema_ok": cli_schema_ok,
                "dry_run_ok": dry_run_ok,
                "schema_errors": schema_errors,
                "drift_report": drift_report.to_dict(),
            },
        )
        return receipt

    def probe_and_heal_skill(
        self,
        skill_id: str,
        *,
        heal: bool = True,
        known_subcommands: set[str] | None = None,
    ) -> CanarySkillReport:
        sdir = self.store.skill_dir(skill_id)
        with _health_lock(sdir):
            prev_state, health, active = _health_snapshot(sdir)
        if prev_state in ("retired", "quarantined", "invalid"):
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                error=f"skipped_{prev_state}_skill",
            )

        try:
            manifest, manifest_path, script_path = self.store.load_manifest(skill_id)
        except (FileNotFoundError, ValueError) as exc:
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                error=f"load_failed: {exc}",
            )

        prev_version = int(manifest.version)

        # 1. Verify original on-disk integrity BEFORE staging any repair in memory.
        orig_integrity_ok, orig_integrity_err = manifest.verify_integrity(script_path)
        if not orig_integrity_ok:
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state=prev_state,
                previous_version=prev_version,
                new_version=prev_version,
                repaired=False,
                recovered=False,
                error=f"integrity_failed: {orig_integrity_err}",
            )

        subcommands = (
            known_subcommands
            if known_subcommands is not None
            else self._discover_known_cli_subcommands()
        )

        # 2. Stage deterministic repair IN MEMORY only (do NOT mint or activate yet).
        staged_steps: list[SmartScriptStep] | None = None
        repair_reason = ""
        patch_diff: dict[str, Any] = {}
        if heal:
            staged_steps, r_reason, r_diff = self._propose_manifest_repair(manifest, health)
            if staged_steps is not None:
                repair_reason = r_reason
                patch_diff = r_diff

        repaired = staged_steps is not None
        candidate_steps = staged_steps if staged_steps is not None else manifest.steps
        candidate_manifest = copy.deepcopy(manifest)
        candidate_manifest.steps = copy.deepcopy(candidate_steps)
        if repaired:
            candidate_manifest.version = prev_version + 1

        # 3. Validate step safety & CLI schema on the staged candidate BEFORE acquiring lock.
        schema_errors: list[str] = []
        for idx, step in enumerate(candidate_manifest.steps):
            step_idx = _step_index_or_default(step, idx)
            ok_schema, schema_msg = _check_step_cli_schema(
                step,
                known_subcommands=subcommands,
                repo_root=self.repo_root,
                step_index=step_idx,
            )
            if not ok_schema:
                schema_errors.append(f"step[{step_idx}]: {schema_msg}")
        cli_schema_passed = len(schema_errors) == 0

        auto_enable_eligible = _is_auto_enable_eligible_fleet_manifest(
            skill_id, manifest.to_dict(), prev_state, health=health, active=active
        )
        needs_enable = auto_enable_eligible and (not bool(manifest.enabled))

        # 4. Run preview/dry-run validation & failure-specific recovery check BEFORE lock.
        probe_inputs = _build_dry_run_inputs(candidate_manifest, self.repo_root)
        runtime = SmartScriptRuntime(store_dir=self.store_dir)
        dry_run_error = ""
        live_preview_executed = False
        if repaired or (prev_state == "healthy" and needs_enable):
            dry_run_passed, plan_err = _validate_candidate_plan_in_memory(
                runtime, candidate_manifest, probe_inputs
            )
            if not dry_run_passed:
                dry_run_error = plan_err
        else:
            supports_preview = _manifest_supports_preview(manifest)
            try:
                probe_receipt = runtime.run(
                    skill_id,
                    probe_inputs,
                    version=prev_version,
                    dry_run=not supports_preview,
                    auto_heal=False,
                    repo_root=self.repo_root,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                dry_run_passed = False
                dry_run_error = f"{type(exc).__name__}: {exc}"
            else:
                dry_run_passed = bool(probe_receipt.success)
                if dry_run_passed and supports_preview:
                    live_preview_executed = True
                elif not dry_run_passed:
                    dry_run_error = str(probe_receipt.fallback_reason or "unknown")

        last_failure_class = str(health.get("last_failure_class") or "").strip().upper()
        transient_or_cooling = (
            last_failure_class == "TRANSIENT"
            or (
                prev_state == "cooling"
                and last_failure_class not in ("STRUCTURAL_DRIFT", "EXECUTION_FAILURE")
            )
        )
        if repaired or transient_or_cooling or live_preview_executed and last_failure_class != "STRUCTURAL_DRIFT" or prev_state == "healthy" and needs_enable and orig_integrity_ok:
            recovery_proven = cli_schema_passed and dry_run_passed
            recovery_error = ""
        else:
            recovery_proven = False
            recovery_error = (
                f"unproven_recovery_without_repair(last_failure_class={last_failure_class or 'UNKNOWN'})"
            )

        used_healthy_enable_only = prev_state == "healthy" and needs_enable
        if cli_schema_passed and dry_run_passed and recovery_proven and heal:
            # 5. Acquire `_health_lock`, recheck snapshot for concurrent retirement/quarantine/drift,
            #    and only THEN mint + atomically write healthy state.
            with _health_lock(sdir):
                cur_state, cur_health, cur_active = _health_snapshot(sdir, prev_version)
                abort_states = (
                    ("retired", "quarantined", "stale_version", "invalid", "degraded", "cooling")
                    if used_healthy_enable_only
                    else ("retired", "quarantined", "stale_version", "invalid")
                )
                if cur_state in abort_states:
                    return CanarySkillReport(
                        skill_id=skill_id,
                        previous_state=prev_state,
                        new_state=cur_state,
                        previous_version=prev_version,
                        new_version=prev_version,
                        repaired=False,
                        recovered=False,
                        dry_run_passed=dry_run_passed,
                        cli_schema_passed=cli_schema_passed,
                        repair_reason=repair_reason,
                        patch_diff=patch_diff,
                        error=f"aborted_concurrent_state_change: {cur_state}",
                    )
                if used_healthy_enable_only:
                    try:
                        locked_m, _, locked_sp = self.store.load_manifest(skill_id, prev_version)
                        locked_int_ok, locked_int_err = locked_m.verify_integrity(locked_sp)
                    except (OSError, ValueError, UnicodeDecodeError) as exc:
                        locked_int_ok, locked_int_err = False, str(exc)
                    if not locked_int_ok:
                        return CanarySkillReport(
                            skill_id=skill_id,
                            previous_state=prev_state,
                            new_state=cur_state,
                            previous_version=prev_version,
                            new_version=prev_version,
                            repaired=False,
                            recovered=False,
                            dry_run_passed=dry_run_passed,
                            cli_schema_passed=cli_schema_passed,
                            repair_reason=repair_reason,
                            patch_diff=patch_diff,
                            error=f"integrity_failed: {locked_int_err}",
                        )
                active_manifest = manifest
                active_manifest_path = manifest_path
                if repaired:
                    active_manifest, _, active_manifest_path = mint_patched_version(
                        manifest,
                        candidate_steps,
                        out_dir=self.store_dir,
                        heal_reason=repair_reason or "canary_deterministic_repair",
                        heal_patch=patch_diff,
                    )
                allow_enable = _is_auto_enable_eligible_fleet_manifest(
                    skill_id,
                    active_manifest.to_dict(),
                    cur_state,
                    health=cur_health,
                    active=cur_active,
                )
                did_enable = self._write_healthy_state_locked(
                    sdir,
                    skill_id,
                    int(active_manifest.version),
                    active_manifest_path,
                    repaired=repaired,
                    auto_enable_fleet=allow_enable,
                )
            self._dequeue_skill(skill_id)
            return CanarySkillReport(
                skill_id=skill_id,
                previous_state=prev_state,
                new_state="healthy",
                previous_version=prev_version,
                new_version=int(active_manifest.version),
                repaired=repaired,
                recovered=True,
                auto_enabled=did_enable,
                dry_run_passed=True,
                cli_schema_passed=True,
                repair_reason=repair_reason,
                patch_diff=patch_diff,
            )

        err_parts: list[str] = []
        if not cli_schema_passed:
            err_parts.append("; ".join(schema_errors))
        if not dry_run_passed:
            err_parts.append(f"dry_run_failed: {dry_run_error or 'unknown'}")
        if recovery_error:
            err_parts.append(recovery_error)
        return CanarySkillReport(
            skill_id=skill_id,
            previous_state=prev_state,
            new_state=prev_state,
            previous_version=prev_version,
            new_version=prev_version,
            repaired=False,
            recovered=False,
            dry_run_passed=dry_run_passed,
            cli_schema_passed=cli_schema_passed,
            repair_reason=repair_reason,
            patch_diff=patch_diff,
            error="; ".join(err_parts),
        )

    def evaluate_pack_rollout(
        self,
        lockfile_path: Path | str,
        pack_id: str,
        outcomes: Sequence[bool],
        *,
        state_dir: Path | str | None = None,
    ) -> PackRolloutRecord:
        """Evaluate a staged Depot pack canary rollout and roll back lockfile on failure spike."""
        return evaluate_pack_canary_rollout(
            lockfile_path=lockfile_path,
            pack_id=pack_id,
            outcomes=outcomes,
            state_dir=state_dir,
        )

    def run(
        self,
        *,
        heal: bool = True,
        skill_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        known_subcommands = self._discover_known_cli_subcommands()
        targets = self._collect_degraded_skill_ids(skill_ids)
        reports: list[CanarySkillReport] = []
        for sid in targets:
            reports.append(
                self.probe_and_heal_skill(
                    sid,
                    heal=heal,
                    known_subcommands=known_subcommands,
                )
            )

        index_data = update_capability_index(self.store_dir) if self.store_dir.is_dir() else {"skills": []}
        return {
            "repo_root": str(self.repo_root),
            "store_dir": str(self.store_dir),
            "heal": bool(heal),
            "scanned": len(targets),
            "healed": [r.skill_id for r in reports if r.repaired and r.recovered],
            "recovered": [r.skill_id for r in reports if r.recovered],
            "still_degraded": [r.skill_id for r in reports if not r.recovered],
            "reports": [r.to_dict() for r in reports],
            "capability_index_refreshed": self.store_dir.is_dir(),
            "healthy_skills_count": len(index_data.get("skills", [])),
        }


def run_smartscript_canary(
    repo_root: Path | str,
    *,
    store_dir: Path | str | None = None,
    heal: bool = True,
    skill_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Scan degraded SmartScripts, run deterministic repairs + probes, and refresh capability index."""
    canary = SmartScriptCanary(repo_root=repo_root, store_dir=store_dir)
    return canary.run(heal=heal, skill_ids=skill_ids)
