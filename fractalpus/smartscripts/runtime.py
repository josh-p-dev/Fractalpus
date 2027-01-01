"""Backward-compat facade for `SmartScriptRuntime` backed by `dag_executor` & `runtime_cells`.

# Reason: Preserves public/internal `fractalpus.smartscripts.runtime` surface during Wave 4A executor unification (#3805). Expiry: 2027-03-01
"""

from __future__ import annotations

import logging
import os  # noqa: F401 — Preserved for monkeypatch(runtime_module.os, ...) compatibility
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fractalpus.smartscripts._primitives import (
    PIC_K_MAX,
    TRACE_MAX_ABORTS,
    PolymorphicInlineCache,
    TraceAbortTracker,
)
from fractalpus.smartscripts.compiler import SmartScriptManifest, SmartScriptStep
from fractalpus.smartscripts.dag_executor import execute_step as _execute_step_impl
from fractalpus.smartscripts.dag_executor import (
    execute_step_once as _execute_step_once_impl,
)
from fractalpus.smartscripts.dag_executor import (
    get_skill_status,
    retire_skill,
    shadow_verify_skill,
    update_capability_index,
)
from fractalpus.smartscripts.dag_executor import get_stats as _get_stats_impl
from fractalpus.smartscripts.dag_executor import (
    render_step_params as _render_step_params_impl,
)
from fractalpus.smartscripts.dag_executor import (
    run_canary_recovery as _run_canary_recovery_impl,
)
from fractalpus.smartscripts.dag_executor import run_skill as _run_skill_impl
from fractalpus.smartscripts.dag_executor import (
    validate_inputs as _validate_inputs_impl,
)
from fractalpus.smartscripts.dag_executor import (
    verify_deterministic_replay as _verify_deterministic_replay_impl,
)
from fractalpus.smartscripts.pack_loader import (
    dispatch_replay_envelope,
    seal_pack_manifest,
    verify_pack_manifest,
)
from fractalpus.smartscripts.receipt_attribution_gate import (
    ReceiptAttributionError,
    ReceiptAttributionVerdict,
    audit_receipt_log,
    enforce_receipt_attribution,
    evaluate_receipt_attribution,
    resolve_canonical_skill_id,
)
from fractalpus.smartscripts.runtime_cells import (
    _FULL_PLACEHOLDER_RE,  # noqa: F401
    _PLACEHOLDER_RE,  # noqa: F401
    _POST_COMMIT_NONFATAL_MARKERS,  # noqa: F401
    _RUNNABLE_HEALTH_STATES,  # noqa: F401
    _STRUCTURAL_DRIFT_MARKERS,  # noqa: F401
    _TRANSIENT_EXIT_CODES,  # noqa: F401
    _TRANSIENT_MARKERS,  # noqa: F401
    _TRIVIAL_NOOP_COMMANDS,  # noqa: F401
    _VERSION_MANIFEST_RE,  # noqa: F401
    COOLING_DURATION_SECONDS,
    DEFAULT_DEGRADE_AFTER,
    FAILURE_CLASS_EXECUTION,
    FAILURE_CLASS_POST_COMMIT_NONFATAL,
    FAILURE_CLASS_STRUCTURAL_DRIFT,
    FAILURE_CLASS_TRANSIENT,
    HALF_OPEN_PROBE_AFTER_SECONDS,
    QUARANTINE_FAILURE_THRESHOLD,  # noqa: F401
    STRUCTURAL_DEGRADE_THRESHOLD,
    TRANSIENT_DEGRADE_THRESHOLD,
    SmartScriptExecutionReceipt,
    SmartScriptStore,
    _append_rsi_deopt_event,  # noqa: F401
    _atomic_write_json,  # noqa: F401
    _discover_versions,  # noqa: F401
    _dispatch_state,  # noqa: F401
    _enqueue_canary_skill,  # noqa: F401
    _has_live_work,  # noqa: F401
    _has_non_skipped_live_step,  # noqa: F401
    _is_noop_command,  # noqa: F401
    _is_trivial_noop_step,  # noqa: F401
    _is_valid_measured_benefit,  # noqa: F401
    _normalize_legacy_manifest_dict,  # noqa: F401
    _parse_utc_iso,  # noqa: F401
    _resolve_placeholder,  # noqa: F401
    _resolve_repo_root,  # noqa: F401
    _SignedMissingStepIndexManifest,  # noqa: F401
    classify_execution_failure,
    emit_deopt_bailout,
    is_half_open_probe_due,
)
from fractalpus.smartscripts.runtime_cells import (
    make_failure_receipt as _make_failure_receipt_impl,
)
from fractalpus.smartscripts.runtime_cells import record_receipt as _record_receipt_impl
from fractalpus.smartscripts.runtime_cells import (
    update_health_on_failure as _update_health_on_failure_impl,
)
from fractalpus.smartscripts.runtime_cells import (
    update_health_on_success as _update_health_on_success_impl,
)

if TYPE_CHECKING:
    from fractalpus.smartscripts.healer import SelfHealingEngine

__all__ = [
    "COOLING_DURATION_SECONDS",
    "DEFAULT_DEGRADE_AFTER",
    "FAILURE_CLASS_EXECUTION",
    "FAILURE_CLASS_POST_COMMIT_NONFATAL",
    "FAILURE_CLASS_STRUCTURAL_DRIFT",
    "FAILURE_CLASS_TRANSIENT",
    "HALF_OPEN_PROBE_AFTER_SECONDS",
    "STRUCTURAL_DEGRADE_THRESHOLD",
    "TRANSIENT_DEGRADE_THRESHOLD",
    "ReceiptAttributionError",
    "ReceiptAttributionVerdict",
    "SmartScriptExecutionReceipt",
    "SmartScriptRuntime",
    "SmartScriptStore",
    "audit_receipt_log",
    "classify_execution_failure",
    "dispatch_replay_envelope",
    "enforce_receipt_attribution",
    "evaluate_receipt_attribution",
    "get_skill_status",
    "is_half_open_probe_due",
    "resolve_canonical_skill_id",
    "retire_skill",
    "seal_pack_manifest",
    "shadow_verify_skill",
    "update_capability_index",
    "verify_pack_manifest",
]

logger = logging.getLogger(__name__)


class SmartScriptRuntime:
    """Guarded System-1 executor delegating step/run/shadow execution to `dag_executor`."""

    def __init__(
        self,
        store_dir: Path | str = ".ops/smartscripts",
        callable_registry: dict[str, Callable[..., Any]] | None = None,
        gh_adapter: Callable[[SmartScriptStep, dict[str, Any]], dict[str, Any]] | None = None,
        healer: SelfHealingEngine | None = None,
        receipt_log_path: Path | str | None = None,
        ledger_path: Path | str | None = None,
        prefer_native: bool = True,
        native_bin: Path | str | None = None,
    ) -> None:
        self.store = SmartScriptStore(store_dir)
        fleet_callables: dict[str, Callable[..., Any]] = {}
        try:
            from .fleet_ops import get_fleet_callable_registry

            fleet_callables = get_fleet_callable_registry()
        except ImportError as exc:
            logger.warning("fleet_ops callable registry unavailable: %s", exc)
        self.callable_registry: dict[str, Callable[..., Any]] = {
            **fleet_callables,
            **(callable_registry or {}),
        }
        self.gh_adapter = gh_adapter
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
        self.prefer_native = bool(prefer_native)
        self.native_bin = native_bin
        self._last_attribution_verdict: dict[str, Any] | None = None

    def execute_v2_dag(
        self,
        plan: Any,
        *,
        context: Mapping[str, Any] | None = None,
        prefer_native: bool | None = None,
        native_bin: Path | str | None = None,
        dry_run: bool = False,
        repo_root: Path | str | None = None,
    ) -> Any:
        """Execute a ``smartscript.v2`` DAG with default-ON native ``.blood`` fast-path."""
        from fractalpus.smartscripts.dag_executor import HybridDagExecutor

        executor = HybridDagExecutor(
            callables=self.callable_registry,
            dry_run=dry_run,
            repo_root=repo_root,
            prefer_native=self.prefer_native if prefer_native is None else bool(prefer_native),
            native_bin=self.native_bin if native_bin is None else native_bin,
        )
        return executor.execute(plan, context=context)

    def seal_pack(
        self,
        manifest: Mapping[str, Any],
        *,
        prefer_native: bool | None = None,
        native_bin: Path | str | None = None,
    ) -> dict[str, Any]:
        """Compute a deterministic SHA-256 seal for a SmartScript pack manifest."""
        return seal_pack_manifest(
            manifest,
            prefer_native=self.prefer_native if prefer_native is None else bool(prefer_native),
            native_bin=self.native_bin if native_bin is None else native_bin,
        )

    def verify_pack(
        self,
        manifest: Mapping[str, Any],
        expected_sha256: str | None = None,
        *,
        prefer_native: bool | None = None,
        native_bin: Path | str | None = None,
    ) -> dict[str, Any]:
        """Verify a SmartScript pack manifest against its expected SHA-256 seal."""
        return verify_pack_manifest(
            manifest,
            expected_sha256=expected_sha256,
            prefer_native=self.prefer_native if prefer_native is None else bool(prefer_native),
            native_bin=self.native_bin if native_bin is None else native_bin,
        )

    def dispatch_replay_envelope(
        self,
        manifest: Mapping[str, Any],
        expected_sha256: str | None = None,
        *,
        replay_nonce: str = "",
        prefer_native: bool | None = None,
        native_bin: Path | str | None = None,
    ) -> dict[str, Any]:
        """Verify a pack manifest and emit a deterministic replay envelope digest."""
        return dispatch_replay_envelope(
            manifest,
            expected_sha256=expected_sha256,
            replay_nonce=replay_nonce,
            prefer_native=self.prefer_native if prefer_native is None else bool(prefer_native),
            native_bin=self.native_bin if native_bin is None else native_bin,
        )

    def render_step_params(
        self,
        params: Any,
        inputs: dict[str, Any],
        step_outputs: list[dict[str, Any]],
        *,
        defer_unresolved_steps: bool = False,
    ) -> Any:
        return _render_step_params_impl(
            params, inputs, step_outputs, defer_unresolved_steps=defer_unresolved_steps
        )

    def execute_step(
        self,
        step: SmartScriptStep,
        resolved_params: dict[str, Any],
        context: dict[str, Any],
        *,
        health_target: tuple[Path, int | None] | None = None,
    ) -> dict[str, Any]:
        return _execute_step_impl(self, step, resolved_params, context, health_target=health_target)

    def _execute_step_once(
        self, step: SmartScriptStep, resolved_params: dict[str, Any], context: dict[str, Any]
    ) -> dict[str, Any]:
        return _execute_step_once_impl(self, step, resolved_params, context)

    def _validate_inputs(
        self, manifest: SmartScriptManifest, inputs: dict[str, Any]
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
        pre_verdict = enforce_receipt_attribution(receipt, strict=True)
        recorded = _record_receipt_impl(
            self, receipt, execution_id=execution_id, parent_event_id=parent_event_id,
            provenance=provenance, ledger_path=ledger_path,
        )
        post_verdict = enforce_receipt_attribution(recorded, strict=True)
        self._last_attribution_verdict = (
            post_verdict if post_verdict.is_live_effective else pre_verdict
        ).to_dict()
        return recorded

    def audit_receipt_attribution(
        self,
        receipt_log_path: Path | str | None = None,
        *,
        allow_estimate: bool = False,
    ) -> dict[str, Any]:
        target = Path(receipt_log_path) if receipt_log_path is not None else self.receipt_log_path
        return audit_receipt_log(target, allow_estimate=allow_estimate)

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
        return _update_health_on_failure_impl(
            self, skill_id, version, reason, manifest=manifest, manifest_path=manifest_path,
            failure_class=failure_class, exit_code=exit_code, stderr=stderr, stdout=stdout,
            outputs=outputs, step_kind=step_kind, step_timeout_s=step_timeout_s,
        )

    def _update_health_on_success(
        self,
        skill_id: str,
        version: int,
        *,
        manifest: SmartScriptManifest | None = None,
        manifest_path: Path | None = None,
    ) -> bool:
        return _update_health_on_success_impl(
            self, skill_id, version, manifest=manifest, manifest_path=manifest_path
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
        return emit_deopt_bailout(
            self, skill_id=skill_id, version=version, failed_step_index=failed_step_index,
            commit_point_index=commit_point_index, failed_assertion=failed_assertion,
            stdout_excerpt=stdout_excerpt, stderr_excerpt=stderr_excerpt,
            health_transition=health_transition, consecutive_failures=consecutive_failures,
            manifest=manifest, repo_root=repo_root, executed_steps=executed_steps,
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
            self, skill_id=skill_id, version=version, workflow_name=workflow_name,
            fallback_reason=fallback_reason, t_start=t_start, dry_run=dry_run,
            failed_step_index=failed_step_index, error_details=error_details,
            step_outputs=step_outputs, outputs=outputs, tokens_used=tokens_used,
            execution_id=execution_id, parent_event_id=parent_event_id,
            provenance=provenance, ledger_path=ledger_path, deopt_payload=deopt_payload,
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
        return _run_skill_impl(
            self, skill_id, inputs, version=version, auto_heal=auto_heal, dry_run=dry_run,
            execution_id=execution_id, provenance=provenance, ledger_path=ledger_path,
            require_live_provenance=require_live_provenance, repo_root=repo_root,
        )

    def run_canary_recovery(
        self, *, repo_root: Path | str | None = None, heal: bool = True, skill_ids: Sequence[str] | None = None
    ) -> dict[str, Any]:
        return _run_canary_recovery_impl(self, repo_root=repo_root, heal=heal, skill_ids=skill_ids)

    def get_stats(self) -> dict[str, Any]:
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
        return _verify_deterministic_replay_impl(
            self, skill_id, inputs, expected_outputs=expected_outputs, ledger_path=ledger_path,
            provenance=provenance, require_live_provenance=require_live_provenance,
        )
