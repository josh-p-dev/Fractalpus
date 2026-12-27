"""System-1 SmartScript store, guarded runtime executor, and receipt ledger.

Pure Python 3.10+ stdlib implementation providing:
- ``SmartScriptStore``: skill discovery, version resolution, manifest loading,
  and integrity-checked atomic rollback.
- ``SmartScriptExecutionReceipt``: typed execution receipt for every System-1
  hit, healed execution, or System-2 fallback.
- ``SmartScriptRuntime``: strict guarded execution pipeline (load ->
  enabled/rollback -> SHA-256 integrity -> typed input & regex validation ->
  preconditions -> template rendering & safe step execution with retries ->
  optional self-healing -> postconditions -> JSONL receipt append).

Decomposed via Strangler-Fig into cohesive cells under
``fractalpus.smartscripts.runtime_cells``. This module remains the thin
public and internal compatibility facade re-exporting 100% of original symbols.
"""

from __future__ import annotations

import logging
import os  # Preserved for compatibility with monkeypatch(runtime_module.os, ...)
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from fractalpus.smartscripts._primitives import (
    PIC_K_MAX,
    TRACE_MAX_ABORTS,
    PolymorphicInlineCache,
    TraceAbortTracker,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.runtime_cells import (
    COOLING_DURATION_SECONDS,
    DEFAULT_DEGRADE_AFTER,
    FAILURE_CLASS_EXECUTION,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    HALF_OPEN_PROBE_AFTER_SECONDS,
    QUARANTINE_FAILURE_THRESHOLD,
    STRUCTURAL_DEGRADE_THRESHOLD,
    TRANSIENT_DEGRADE_THRESHOLD,
    SmartScriptExecutionReceipt,
    SmartScriptStore,
    _FULL_PLACEHOLDER_RE,
    _PLACEHOLDER_RE,
    _POST_COMMIT_NONFATAL_MARKERS,
    _RUNNABLE_HEALTH_STATES,
    _STRUCTURAL_DRIFT_MARKERS,
    _TRANSIENT_EXIT_CODES,
    _TRANSIENT_MARKERS,
    _TRIVIAL_NOOP_COMMANDS,
    _VERSION_MANIFEST_RE,
    _SignedMissingStepIndexManifest,
    _append_rsi_deopt_event,
    _atomic_write_json,
    _discover_versions,
    _dispatch_state,
    _enqueue_canary_skill,
    _has_live_work,
    _has_non_skipped_live_step,
    _is_noop_command,
    _is_trivial_noop_step,
    _is_valid_measured_benefit,
    _normalize_legacy_manifest_dict,
    _parse_utc_iso,
    _resolve_placeholder,
    _resolve_repo_root,
    classify_execution_failure,
    emit_deopt_bailout,
    execute_step as _execute_step_impl,
    execute_step_once as _execute_step_once_impl,
    get_skill_status,
    get_stats as _get_stats_impl,
    is_half_open_probe_due,
    make_failure_receipt as _make_failure_receipt_impl,
    record_receipt as _record_receipt_impl,
    render_step_params as _render_step_params_impl,
    retire_skill,
    run_canary_recovery as _run_canary_recovery_impl,
    run_skill as _run_skill_impl,
    shadow_verify_skill,
    update_capability_index,
    update_health_on_failure as _update_health_on_failure_impl,
    update_health_on_success as _update_health_on_success_impl,
    validate_inputs as _validate_inputs_impl,
    verify_deterministic_replay as _verify_deterministic_replay_impl,
)

if TYPE_CHECKING:
    from fractalpus.smartscripts.healer import SelfHealingEngine

__all__ = [
    "DEFAULT_DEGRADE_AFTER",
    "STRUCTURAL_DEGRADE_THRESHOLD",
    "TRANSIENT_DEGRADE_THRESHOLD",
    "COOLING_DURATION_SECONDS",
    "HALF_OPEN_PROBE_AFTER_SECONDS",
    "FAILURE_CLASS_TRANSIENT",
    "FAILURE_CLASS_POST_COMMIT_NONFATAL",
    "FAILURE_CLASS_STRUCTURAL_DRIFT",
    "FAILURE_CLASS_EXECUTION",
    "classify_execution_failure",
    "is_half_open_probe_due",
    "SmartScriptStore",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
    "update_capability_index",
    "shadow_verify_skill",
    "retire_skill",
    "get_skill_status",
]

logger = logging.getLogger(__name__)


class SmartScriptRuntime:
    """Guarded System-1 executor for versioned SmartScripts."""

    def __init__(
        self,
        store_dir: Path | str = ".ops/smartscripts",
        callable_registry: dict[str, Callable[..., Any]] | None = None,
        cul_adapter: Callable[[SmartScriptStep, dict[str, Any]], dict[str, Any]] | None = None,
        healer: SelfHealingEngine | None = None,
        receipt_log_path: Path | str | None = None,
        ledger_path: Path | str | None = None,
    ) -> None:
        self.store = SmartScriptStore(store_dir)
        fleet_callables: dict[str, Callable[..., Any]] = {}
        try:
            from .fleet_ops import get_fleet_callable_registry

            fleet_callables = get_fleet_callable_registry()
        except ImportError:
            pass
        self.callable_registry: dict[str, Callable[..., Any]] = {
            **fleet_callables,
            **(callable_registry or {}),
        }
        self.cul_adapter = cul_adapter
        self.healer = healer
        self.receipt_log_path = (
            Path(receipt_log_path)
            if receipt_log_path is not None
            else self.store.store_dir / "exec_receipts.jsonl"
        )
        self.ledger_path = (
            Path(ledger_path)
            if ledger_path is not None
            else self.store.store_dir.parent / "capability_ledger.jsonl"
        )
        self.pic_cache = PolymorphicInlineCache(k_max=PIC_K_MAX)
        self.abort_tracker = TraceAbortTracker(max_aborts=TRACE_MAX_ABORTS)

    def render_step_params(
        self,
        params: Any,
        inputs: dict[str, Any],
        step_outputs: list[dict[str, Any]],
        *,
        defer_unresolved_steps: bool = False,
    ) -> Any:
        """Pure template substitution for ``{{key}}`` and ``{{steps.<idx>.outputs.<field>}}``."""
        return _render_step_params_impl(
            params,
            inputs,
            step_outputs,
            defer_unresolved_steps=defer_unresolved_steps,
        )

    def execute_step(
        self,
        step: SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
        *,
        health_target: tuple[Path, int | None] | None = None,
    ) -> dict[str, Any]:
        """Execute a single ``SmartScriptStep`` safely with bounded retries."""
        return _execute_step_impl(
            self,
            step,
            resolved_params,
            context,
            health_target=health_target,
        )

    def _execute_step_once(
        self,
        step: SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
    ) -> dict[str, Any]:
        return _execute_step_once_impl(self, step, resolved_params, context)

    def _validate_inputs(
        self,
        manifest: SmartScriptManifest,
        inputs: dict[str, Any],
    ) -> tuple[bool, dict[str, Any], str]:
        return _validate_inputs_impl(manifest, inputs)

    def _record_receipt(
        self,
        receipt: SmartScriptExecutionReceipt,
        *,
        execution_id: str | None = None,
        parent_event_id: str | None = None,
        provenance: str | None = None,
        ledger_path: Path | str | None = None,
    ) -> SmartScriptExecutionReceipt:
        return _record_receipt_impl(
            self,
            receipt,
            execution_id=execution_id,
            parent_event_id=parent_event_id,
            provenance=provenance,
            ledger_path=ledger_path,
        )

    def _update_health_on_failure(
        self,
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
        """Update `health.json`, `active.json`, and `manifest` on unhealed failure."""
        return _update_health_on_failure_impl(
            self,
            skill_id,
            version,
            reason,
            manifest=manifest,
            manifest_path=manifest_path,
            failure_class=failure_class,
            exit_code=exit_code,
            stderr=stderr,
            stdout=stdout,
            outputs=outputs,
            step_kind=step_kind,
            step_timeout_s=step_timeout_s,
        )

    def _update_health_on_success(
        self,
        skill_id: str,
        version: int,
        *,
        manifest: SmartScriptManifest | None = None,
        manifest_path: Path | None = None,
    ) -> bool:
        """Clear sticky ``degraded`` or ``cooling`` state on a verified non-null live success."""
        return _update_health_on_success_impl(
            self,
            skill_id,
            version,
            manifest=manifest,
            manifest_path=manifest_path,
        )

    def _emit_deopt_bailout(
        self,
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
    ) -> dict[str, Any]:
        """Build the frozen Cross-Organ DEOPT_BAILOUT / POST_COMMIT_DEOPT payload."""
        return emit_deopt_bailout(
            self,
            skill_id=skill_id,
            version=version,
            failed_step_index=failed_step_index,
            commit_point_index=commit_point_index,
            failed_assertion=failed_assertion,
            stdout_excerpt=stdout_excerpt,
            stderr_excerpt=stderr_excerpt,
            health_transition=health_transition,
            consecutive_failures=consecutive_failures,
            manifest=manifest,
            repo_root=repo_root,
            executed_steps=executed_steps,
        )

    def _make_failure_receipt(
        self,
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
        return _make_failure_receipt_impl(
            self,
            skill_id=skill_id,
            version=version,
            workflow_name=workflow_name,
            fallback_reason=fallback_reason,
            t_start=t_start,
            dry_run=dry_run,
            failed_step_index=failed_step_index,
            error_details=error_details,
            step_outputs=step_outputs,
            outputs=outputs,
            tokens_used=tokens_used,
            execution_id=execution_id,
            parent_event_id=parent_event_id,
            provenance=provenance,
            ledger_path=ledger_path,
            deopt_payload=deopt_payload,
        )

    def run(
        self,
        skill_id: str,
        inputs: dict[str, Any],
        *,
        version: int | None = None,
        auto_heal: bool = False,
        dry_run: bool = False,
        execution_id: str | None = None,
        provenance: str | None = None,
        ledger_path: Path | str | None = None,
        require_live_provenance: bool = True,
        repo_root: Path | str | None = None,
    ) -> SmartScriptExecutionReceipt:
        """Execute a compiled SmartScript through the full guarded pipeline."""
        return _run_skill_impl(
            self,
            skill_id,
            inputs,
            version=version,
            auto_heal=auto_heal,
            dry_run=dry_run,
            execution_id=execution_id,
            provenance=provenance,
            ledger_path=ledger_path,
            require_live_provenance=require_live_provenance,
            repo_root=repo_root,
        )

    def run_canary_recovery(
        self,
        *,
        repo_root: Path | str | None = None,
        heal: bool = True,
        skill_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Run deterministic SmartScriptCanary recovery against this runtime's store."""
        return _run_canary_recovery_impl(
            self,
            repo_root=repo_root,
            heal=heal,
            skill_ids=skill_ids,
        )

    def get_stats(self) -> dict[str, Any]:
        """Compute aggregate execution statistics from ``receipt_log_path``."""
        return _get_stats_impl(self.receipt_log_path)

    def verify_deterministic_replay(
        self,
        skill_id: str,
        inputs: dict[str, Any] | None = None,
        *,
        expected_outputs: dict[str, Any] | None = None,
        ledger_path: Path | str | None = None,
        provenance: str | None = None,
        require_live_provenance: bool = True,
    ) -> dict[str, Any]:
        """Run ``skill_id`` deterministically, verify outputs, and record ledger events."""
        return _verify_deterministic_replay_impl(
            self,
            skill_id,
            inputs,
            expected_outputs=expected_outputs,
            ledger_path=ledger_path,
            provenance=provenance,
            require_live_provenance=require_live_provenance,
        )
