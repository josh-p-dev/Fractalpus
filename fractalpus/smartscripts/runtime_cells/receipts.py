"""Execution receipt model, JSONL recording, health state transitions, and deopt bailouts."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    _utc_now_iso,
    build_non_replay_receipt,
    evaluate_deopt_disposition,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest
from fractalpus.smartscripts.healer import (
    _health_lock,
    _health_snapshot,
    bounded_redacted_tail,
    sync_health_record_fields,
)
from fractalpus.smartscripts.recorder import atomic_append_jsonl, emit_capability_ledger_event
from fractalpus.smartscripts.runtime_cells.failure_classifier import (
    COOLING_DURATION_SECONDS,
    DEFAULT_DEGRADE_AFTER,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    QUARANTINE_FAILURE_THRESHOLD,
    STRUCTURAL_DEGRADE_THRESHOLD,
    TRANSIENT_DEGRADE_THRESHOLD,
    _RUNNABLE_HEALTH_STATES,
    _has_live_work,
    _is_valid_measured_benefit,
    classify_execution_failure,
)
from fractalpus.smartscripts.runtime_cells.shadow_verifier import update_capability_index
from fractalpus.smartscripts.runtime_cells.store import (
    _append_rsi_deopt_event,
    _atomic_write_json,
    _enqueue_canary_skill,
)

logger = logging.getLogger("fractalpus.smartscripts.runtime")


@dataclass
class SmartScriptExecutionReceipt:
    """Typed receipt emitted for every SmartScript execution attempt."""

    receipt_id: str
    timestamp_utc: str
    skill_id: str
    version: int
    workflow_name: str
    execution_mode: str
    hit_or_miss: str
    success: bool
    healed: bool = False
    healed_to_version: int | None = None
    fallback_to_system2: bool = False
    fallback_reason: str | None = None
    failed_step_index: int | None = None
    error_details: dict[str, Any] | None = None
    step_outputs: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    latency_ms: float = 0.0
    tokens_used: int = 0
    baseline_tokens_saved: int = 0
    execution_id: str | None = None
    parent_event_id: str | None = None
    provenance: str | None = None
    ledger_path: str | None = None
    tokens_saved_est: int = 0
    tier: str = "S0"
    kind: str = "workflow"
    deopt_payload: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "receipt_id": self.receipt_id,
            "timestamp_utc": self.timestamp_utc,
            "skill_id": self.skill_id,
            "version": self.version,
            "workflow_name": self.workflow_name,
            "execution_mode": self.execution_mode,
            "hit_or_miss": self.hit_or_miss,
            "success": self.success,
            "healed": self.healed,
            "healed_to_version": self.healed_to_version,
            "fallback_to_system2": self.fallback_to_system2,
            "fallback_reason": self.fallback_reason,
            "failed_step_index": self.failed_step_index,
            "error_details": copy.deepcopy(self.error_details),
            "step_outputs": copy.deepcopy(self.step_outputs),
            "outputs": copy.deepcopy(self.outputs),
            "latency_ms": self.latency_ms,
            "tokens_used": self.tokens_used,
            "baseline_tokens_saved": self.baseline_tokens_saved,
            "execution_id": self.execution_id,
            "parent_event_id": self.parent_event_id,
            "provenance": self.provenance,
            "ledger_path": self.ledger_path,
            "tokens_saved_est": self.tokens_saved_est,
            "tier": self.tier,
            "kind": self.kind,
        }
        if self.deopt_payload is not None:
            payload["deopt_payload"] = copy.deepcopy(self.deopt_payload)
        return payload

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SmartScriptExecutionReceipt:
        return cls(
            receipt_id=str(data["receipt_id"]),
            timestamp_utc=str(data["timestamp_utc"]),
            skill_id=str(data["skill_id"]),
            version=int(data["version"]),
            workflow_name=str(data["workflow_name"]),
            execution_mode=str(data["execution_mode"]),
            hit_or_miss=str(data["hit_or_miss"]),
            success=bool(data["success"]),
            healed=bool(data.get("healed", False)),
            healed_to_version=(
                int(data["healed_to_version"])
                if data.get("healed_to_version") is not None
                else None
            ),
            fallback_to_system2=bool(data.get("fallback_to_system2", False)),
            fallback_reason=(
                str(data["fallback_reason"])
                if data.get("fallback_reason") is not None
                else None
            ),
            failed_step_index=(
                int(data["failed_step_index"])
                if data.get("failed_step_index") is not None
                else None
            ),
            error_details=(
                copy.deepcopy(data["error_details"])
                if data.get("error_details") is not None
                else None
            ),
            step_outputs=copy.deepcopy(list(data.get("step_outputs", []))),
            outputs=copy.deepcopy(dict(data.get("outputs", {}))),
            latency_ms=float(data.get("latency_ms", 0.0)),
            tokens_used=int(data.get("tokens_used", 0)),
            baseline_tokens_saved=int(data.get("baseline_tokens_saved", 0)),
            execution_id=data.get("execution_id"),
            parent_event_id=data.get("parent_event_id"),
            provenance=data.get("provenance"),
            ledger_path=data.get("ledger_path"),
            tokens_saved_est=int(data.get("tokens_saved_est", data.get("baseline_tokens_saved", 0))),
            tier=str(data.get("tier") or "S0"),
            kind=str(data.get("kind") or "workflow"),
            deopt_payload=(
                copy.deepcopy(data["deopt_payload"])
                if data.get("deopt_payload") is not None
                else None
            ),
        )


def record_receipt(
    runtime: Any,
    receipt: SmartScriptExecutionReceipt,
    *,
    execution_id: str | None = None,
    parent_event_id: str | None = None,
    provenance: str | None = None,
    ledger_path: Path | str | None = None,
) -> SmartScriptExecutionReceipt:
    target_ledger = Path(ledger_path) if ledger_path is not None else runtime.ledger_path
    if execution_id is not None:
        receipt.execution_id = execution_id
    if parent_event_id is not None:
        receipt.parent_event_id = parent_event_id
    if provenance is not None:
        receipt.provenance = provenance
    if receipt.ledger_path is None:
        receipt.ledger_path = str(target_ledger)
    is_live_effective = (
        receipt.execution_mode != "dry_run"
        and receipt.success
        and _has_live_work(receipt.step_outputs)
    )
    if not is_live_effective:
        baseline = 0
        receipt.baseline_tokens_saved = 0
        receipt.tokens_saved_est = 0
    else:
        baseline = sum(entry.get("baseline_tokens", 0) for entry in receipt.step_outputs)
        receipt.baseline_tokens_saved = max(0, baseline - receipt.tokens_used)
        receipt.tokens_saved_est = receipt.baseline_tokens_saved

    _TIER_RANK = {"S0": 0, "S1": 1, "S2": 2}
    resolved_tier = "S0"
    for entry in receipt.step_outputs:
        if not isinstance(entry, Mapping):
            continue
        for candidate in (entry.get("tier"), (entry.get("outputs") or {}).get("tier") if isinstance(entry.get("outputs"), Mapping) else None):
            c_up = str(candidate or "").strip().upper()
            if c_up in _TIER_RANK and _TIER_RANK[c_up] > _TIER_RANK[resolved_tier]:
                resolved_tier = c_up
    if isinstance(receipt.outputs, Mapping):
        out_tier = str(receipt.outputs.get("tier") or "").strip().upper()
        if out_tier in _TIER_RANK and _TIER_RANK[out_tier] > _TIER_RANK[resolved_tier]:
            resolved_tier = out_tier
    exec_mode_lower = str(receipt.execution_mode or "").lower()
    if resolved_tier == "S0":
        if "system2" in exec_mode_lower or "deepseek" in exec_mode_lower:
            resolved_tier = "S2"
        elif "jev" in exec_mode_lower or "system1_s1" in exec_mode_lower:
            resolved_tier = "S1"
    receipt.tier = resolved_tier
    receipt.kind = str(getattr(receipt, "kind", None) or "workflow")

    runtime.receipt_log_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_append_jsonl(runtime.receipt_log_path, receipt.to_dict())
    if is_live_effective:
        from fractalpus.smartscripts.ledger_bridge import (
            DEFAULT_BASELINE_LATENCY_MS,
            DEFAULT_USD_PER_1K_TOKENS,
        )

        executed_steps = sum(
            1 for entry in receipt.step_outputs
            if isinstance(entry, dict) and not entry.get("skipped")
        )
        baseline_ms = max(
            DEFAULT_BASELINE_LATENCY_MS,
            float(max(1, executed_steps)) * 1500.0,
        )
        gear = resolved_tier
        pareto_tok = (
            float(receipt.tokens_saved_est)
            if receipt.tokens_saved_est > 0
            else None
        )
        pareto_usd = (
            round((receipt.tokens_saved_est / 1000.0) * DEFAULT_USD_PER_1K_TOKENS, 6)
            if receipt.tokens_saved_est > 0
            else None
        )
        detail: dict[str, Any] = {
            "receipt_id": receipt.receipt_id,
            "execution_mode": receipt.execution_mode,
            "version": receipt.version,
            "gear": gear,
            "effective": 1,
            "executed_steps": executed_steps,
            "baseline_ms": baseline_ms,
            "tokens_saved_est": receipt.tokens_saved_est,
            "baseline_measured": baseline > 0,
        }
        if pareto_tok is not None:
            detail["pareto_token_uplift"] = pareto_tok
        if pareto_usd is not None:
            detail["pareto_usd_uplift"] = pareto_usd
        measured_benefit = (
            receipt.outputs.get("measured_benefit")
            if isinstance(receipt.outputs, Mapping)
            else None
        )
        if _is_valid_measured_benefit(measured_benefit):
            detail["measured_benefit"] = copy.deepcopy(dict(measured_benefit))
        kwargs: dict[str, Any] = {
            "capability_id": receipt.skill_id,
            "state": "effective",
            "kind": "smartscript",
            "detail": detail,
            "gear": gear,
            "baseline_ms": baseline_ms,
            "pareto_token_uplift": pareto_tok,
            "pareto_usd_uplift": pareto_usd,
        }
        if receipt.execution_id is not None:
            kwargs["execution_id"] = receipt.execution_id
        if receipt.parent_event_id is not None:
            kwargs["parent_event_id"] = receipt.parent_event_id
        if receipt.provenance is not None:
            kwargs["provenance"] = receipt.provenance
        ev = emit_capability_ledger_event(target_ledger, **kwargs)
        runtime._last_effective_event_id = ev.get("event_id")
    return receipt


def update_health_on_failure(
    runtime: Any,
    skill_id: str,
    version: int,
    reason: str,
    *,
    manifest: SmartScriptManifest | None = None,
    manifest_path: Path | None = None,
    failure_class: str | None = None,
    exit_code: int | None = None,
    stderr: str = "",
    stdout: str = "",
    outputs: Mapping[str, Any] | None = None,
    step_kind: str = "",
    step_timeout_s: float | None = None,
) -> tuple[str, int, bool]:
    """Update `health.json`, `active.json`, and `manifest` on unhealed failure.

    Classifies failures into ``POST_COMMIT_NONFATAL``, ``TRANSIENT``,
    ``STRUCTURAL_DRIFT``, or ``EXECUTION_FAILURE`` before mutating state so
    transient glitches enter ``cooling`` instead of permanently poisoning
    skills on ``fails=1``.

    Returns ``(health_transition, consecutive_failures, auto_rolled_back)``.
    """
    resolved_class = failure_class or classify_execution_failure(
        exit_code=exit_code,
        error_message=reason,
        stderr=stderr,
        stdout=stdout,
        outputs=outputs,
        step_kind=step_kind,
        skill_id=skill_id,
    )
    sdir = runtime.store.skill_dir(skill_id)
    if not sdir.is_dir():
        return "healthy->cooling" if resolved_class == FAILURE_CLASS_TRANSIENT else "healthy->degraded", 1, False

    with _health_lock(sdir):
        prev_state, health, active_data = _health_snapshot(sdir, version)
        if prev_state not in _RUNNABLE_HEALTH_STATES:
            return f"{prev_state}->{prev_state}", int(health.get("consecutive_failures", 0)), False

        if resolved_class == FAILURE_CLASS_POST_COMMIT_NONFATAL:
            return f"{prev_state}->{prev_state}", int(health.get("consecutive_failures", 0)), False

        active_path = sdir / "active.json"
        health_path = sdir / "health.json"
        now_dt = datetime.now(timezone.utc)
        now_iso = _utc_now_iso()
        consecutive = int(health.get("consecutive_failures", 0))
        transient_failures = int(health.get("transient_failures", 0))
        structural_failures = int(health.get("structural_failures", 0))
        cooling_until_utc = str(health.get("cooling_until_utc", ""))
        recommended_timeout_s = health.get("recommended_timeout_s")

        if resolved_class == FAILURE_CLASS_TRANSIENT:
            transient_failures += 1
            cooling_until_utc = (
                now_dt + timedelta(seconds=COOLING_DURATION_SECONDS)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            base_t = float(step_timeout_s or recommended_timeout_s or 120.0)
            recommended_timeout_s = min(600.0, max(180.0, round(base_t * 1.5, 1)))
            if transient_failures >= TRANSIENT_DEGRADE_THRESHOLD:
                new_state = "degraded"
            else:
                new_state = "cooling" if prev_state in ("healthy", "cooling") else prev_state
        elif resolved_class == FAILURE_CLASS_STRUCTURAL_DRIFT:
            structural_failures += 1
            consecutive += 1
            if prev_state == "degraded" and consecutive >= QUARANTINE_FAILURE_THRESHOLD:
                new_state = "quarantined"
            elif structural_failures >= STRUCTURAL_DEGRADE_THRESHOLD:
                new_state = "degraded"
            else:
                new_state = prev_state
            try:
                _enqueue_canary_skill(
                    runtime.store.store_dir,
                    skill_id,
                    reason=reason,
                    failure_class=resolved_class,
                )
            except OSError:
                pass
        else:
            consecutive += 1
            degrade_after = DEFAULT_DEGRADE_AFTER
            if manifest is not None and isinstance(manifest.deopt_policy, dict):
                raw_da = manifest.deopt_policy.get("degrade_after")
                if type(raw_da) is int and raw_da >= 1:
                    degrade_after = raw_da
            if prev_state in ("healthy", "cooling"):
                new_state = "degraded" if consecutive >= degrade_after else prev_state
            elif consecutive >= QUARANTINE_FAILURE_THRESHOLD:
                new_state = "quarantined"
            else:
                new_state = prev_state

        health_transition = f"{prev_state}->{new_state}"
        auto_rolled_back = False

        health_payload: dict[str, Any] = {
            **health,
            "skill_id": skill_id,
            "version": version,
            "consecutive_failures": consecutive,
            "transient_failures": transient_failures,
            "structural_failures": structural_failures,
            "last_failure_class": resolved_class,
            "last_failure_reason": bounded_redacted_tail(reason, limit=500),
            "last_failure_utc": now_iso,
            "last_stdout_tail": bounded_redacted_tail(stdout),
            "last_stderr_tail": bounded_redacted_tail(stderr),
        }
        if exit_code is not None:
            health_payload["last_exit_code"] = int(exit_code)
        sync_health_record_fields(health_payload, new_state, skill_id=skill_id)
        if cooling_until_utc:
            health_payload["cooling_until_utc"] = cooling_until_utc
        if recommended_timeout_s is not None:
            health_payload["recommended_timeout_s"] = recommended_timeout_s
        if prev_state == "degraded":
            health_payload["last_probe_utc"] = now_iso
        _atomic_write_json(health_path, health_payload)

        if manifest is not None and manifest_path is not None and manifest_path.is_file():
            try:
                manifest.degraded = new_state in ("degraded", "quarantined", "retired")
                if hasattr(manifest, "consecutive_failures"):
                    setattr(manifest, "consecutive_failures", consecutive)
                manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_raw["degraded"] = bool(manifest.degraded)
                manifest_raw["consecutive_failures"] = consecutive
                _atomic_write_json(manifest_path, manifest_raw)
            except (OSError, json.JSONDecodeError):
                pass

        if active_path.is_file():
            sync_health_record_fields(active_data, new_state, skill_id=skill_id)
            active_data["consecutive_failures"] = consecutive
            _atomic_write_json(active_path, active_data)

        if new_state == "quarantined":
            prev_version = active_data.get("previous_version")
            if prev_version is not None and int(prev_version) != int(version):
                try:
                    runtime.store.rollback(
                        skill_id,
                        int(prev_version),
                        reason=f"auto_quarantine_after_{consecutive}_failures",
                    )
                    auto_rolled_back = True
                except (FileNotFoundError, ValueError):
                    auto_rolled_back = False

        try:
            update_capability_index(runtime.store.store_dir)
        except Exception as exc:
            logger.warning(
                "Failed to update capability index at %s: %s",
                runtime.store.store_dir,
                exc,
            )

    return health_transition, consecutive, auto_rolled_back


def update_health_on_success(
    runtime: Any,
    skill_id: str,
    version: int,
    *,
    manifest: SmartScriptManifest | None = None,
    manifest_path: Path | None = None,
) -> bool:
    """Clear sticky ``degraded`` or ``cooling`` state on a verified non-null live success.

    Never clears ``quarantined`` or ``retired`` states. Returns ``True`` if
    recovery state was written.
    """
    sdir = runtime.store.skill_dir(skill_id)
    if not sdir.is_dir():
        return False

    with _health_lock(sdir):
        health_state, health, active_data = _health_snapshot(sdir, version)
        if health_state not in _RUNNABLE_HEALTH_STATES:
            return False

        active_path = sdir / "active.json"
        health_path = sdir / "health.json"
        consecutive = int(
            health.get("consecutive_failures", active_data.get("consecutive_failures", 0)) or 0
        )
        transient_failures = int(health.get("transient_failures", 0) or 0)
        structural_failures = int(health.get("structural_failures", 0) or 0)
        manifest_degraded = bool(getattr(manifest, "degraded", False)) if manifest is not None else False
        manifest_failures = (
            int(getattr(manifest, "consecutive_failures", 0) or 0) if manifest is not None else 0
        )
        needs_recovery = (
            health_state in ("degraded", "cooling")
            or bool(health.get("degraded"))
            or consecutive > 0
            or transient_failures > 0
            or structural_failures > 0
            or manifest_degraded
            or manifest_failures > 0
        )
        if not needs_recovery:
            return False

        health_payload: dict[str, Any] = {
            **health,
            "skill_id": skill_id,
            "version": version,
            "consecutive_failures": 0,
            "transient_failures": 0,
            "structural_failures": 0,
            "cooling_until_utc": "",
            "half_open_probe": False,
            "last_recovery_utc": _utc_now_iso(),
        }
        sync_health_record_fields(health_payload, "healthy", skill_id=skill_id)
        _atomic_write_json(health_path, health_payload)

        if active_path.is_file():
            sync_health_record_fields(active_data, "healthy", skill_id=skill_id)
            active_data["consecutive_failures"] = 0
            _atomic_write_json(active_path, active_data)

        if manifest is not None:
            manifest.degraded = False
            if hasattr(manifest, "consecutive_failures"):
                setattr(manifest, "consecutive_failures", 0)
        if manifest_path is not None and manifest_path.is_file():
            try:
                manifest_raw = json.loads(manifest_path.read_text(encoding="utf-8"))
                manifest_raw["degraded"] = False
                manifest_raw["consecutive_failures"] = 0
                _atomic_write_json(manifest_path, manifest_raw)
            except (OSError, json.JSONDecodeError):
                pass

        try:
            update_capability_index(runtime.store.store_dir)
        except Exception as exc:
            logger.warning(
                "Failed to update capability index at %s: %s",
                runtime.store.store_dir,
                exc,
            )

    return True


def emit_deopt_bailout(
    runtime: Any,
    *,
    skill_id: str,
    version: int,
    failed_step_index: int | None,
    commit_point_index: int | None,
    failed_assertion: str,
    stdout_excerpt: str,
    stderr_excerpt: str,
    health_transition: str,
    consecutive_failures: int,
    manifest: SmartScriptManifest | None = None,
    repo_root: Path | str | None = None,
    executed_steps: Sequence[Any] = (),
    post_commit_reconciled: bool = False,
) -> dict[str, Any]:
    """Build the frozen Cross-Organ DEOPT_BAILOUT / POST_COMMIT_DEOPT payload."""
    step_idx = int(failed_step_index) if failed_step_index is not None else 0
    deopt_code = evaluate_deopt_disposition(step_idx, commit_point_index)
    non_replay = deopt_code == "POST_COMMIT_DEOPT"
    reconciled = bool(post_commit_reconciled and non_replay)

    abort_tracking_error: str | None = None
    try:
        runtime.abort_tracker.record_abort(time.monotonic())
    except Exception as exc:
        abort_tracking_error = str(exc)
        logger.warning(
            "Failed to record abort for skill %s: %s",
            skill_id,
            exc,
        )

    missing_input_key: str | None = None
    for text in (failed_assertion, stderr_excerpt):
        if not text:
            continue
        lower = text.lower()
        for marker in ("missing required input", "missing input"):
            idx = lower.find(marker)
            if idx != -1:
                tail = text[idx + len(marker) :].lstrip(" :='\"")
                token = tail.split()[0].strip("'\",.:;()") if tail else ""
                if token:
                    missing_input_key = token
                    break
        if missing_input_key is not None:
            break

    payload: dict[str, Any] = {
        "event": "smartscript.deopt_bailout",
        "skill_id": skill_id,
        "version": version,
        "deopt_code": deopt_code,
        "failed_step_index": step_idx,
        "failed_assertion": failed_assertion,
        "diagnostic_reason": failed_assertion,
        "missing_input_key": missing_input_key,
        "stdout_excerpt": stdout_excerpt[:512],
        "stderr_excerpt": stderr_excerpt[:512],
        "health_transition": health_transition,
        "consecutive_failures": consecutive_failures,
        "system2_fallback": not reconciled,
        "fallback_triggered": not reconciled,
        "non_replay": non_replay,
        "commit_point_index": commit_point_index,
        "post_commit_reconciled": reconciled,
    }
    if reconciled:
        payload["reconcile_status"] = "reconciled_after_commit"
    if abort_tracking_error is not None:
        payload["abort_tracking_error"] = abort_tracking_error
    if non_replay:
        try:
            nr = build_non_replay_receipt(
                skill_id=skill_id,
                version=version,
                failed_step_index=step_idx,
                commit_point_index=commit_point_index,
                reason=failed_assertion,
                executed_steps=executed_steps,
            )
            if isinstance(nr, dict):
                payload["non_replay_receipt"] = nr
        except Exception as exc:
            logger.warning(
                "Failed to build non-replay receipt for skill %s: %s",
                skill_id,
                exc,
            )
            payload["non_replay_receipt_error"] = str(exc)

    falsifying_hash = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    _append_rsi_deopt_event(
        runtime.store.store_dir,
        skill_id=skill_id,
        deopt_code=deopt_code,
        failed_assertion=failed_assertion,
        stderr_excerpt=stderr_excerpt,
        falsifying_receipt=falsifying_hash,
        repo_root=repo_root,
    )
    return payload


def make_failure_receipt(
    runtime: Any,
    *,
    skill_id: str,
    version: int,
    workflow_name: str,
    fallback_reason: str,
    t_start: float,
    dry_run: bool = False,
    failed_step_index: int | None = None,
    error_details: dict[str, Any] | None = None,
    step_outputs: list[dict[str, Any]] | None = None,
    outputs: dict[str, Any] | None = None,
    tokens_used: int = 0,
    execution_id: str | None = None,
    parent_event_id: str | None = None,
    provenance: str | None = None,
    ledger_path: Path | str | None = None,
    deopt_payload: dict[str, Any] | None = None,
) -> SmartScriptExecutionReceipt:
    receipt = SmartScriptExecutionReceipt(
        receipt_id=uuid.uuid4().hex,
        timestamp_utc=_utc_now_iso(),
        skill_id=skill_id,
        version=version,
        workflow_name=workflow_name,
        execution_mode="dry_run" if dry_run else "system2_fallback",
        hit_or_miss="dry_run" if dry_run else "miss",
        success=False,
        healed=False,
        healed_to_version=None,
        fallback_to_system2=not dry_run,
        fallback_reason=fallback_reason,
        failed_step_index=failed_step_index,
        error_details=error_details,
        step_outputs=step_outputs or [],
        outputs=outputs or {},
        latency_ms=(time.perf_counter() - t_start) * 1000.0,
        tokens_used=tokens_used,
        baseline_tokens_saved=0,
        execution_id=execution_id,
        parent_event_id=parent_event_id,
        provenance=provenance,
        ledger_path=str(ledger_path) if ledger_path is not None else str(runtime.ledger_path),
        tokens_saved_est=0,
        deopt_payload=deopt_payload,
    )
    return runtime._record_receipt(
        receipt,
        execution_id=execution_id,
        parent_event_id=parent_event_id,
        provenance=provenance,
        ledger_path=ledger_path,
    )
