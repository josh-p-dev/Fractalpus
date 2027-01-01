"""Fail-closed lifecycle manager for Blood-native 3-OS default-on cutover.

Pure Python 3.10+ stdlib + internal ``fractalpus.native_cutover.*`` imports only.
Zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.dispatcher import (
    SUPPORTED_DISPATCH_DOMAINS,
    DispatchResult,
    NativeHotPathDispatcher,
    emit_native_dispatch_ledger,
)
from fractalpus.native_cutover.hooks_rewriter import (
    VALID_HOOK_MODES,
    detect_hooks_mode,
    rewrite_hooks_json,
)
from fractalpus.native_cutover.installer import (
    DEFAULT_GITHUB_REPO,
    InstallResult,
    NativeBinaryInstaller,
)
from fractalpus.native_cutover.ledger import (
    PROVENANCE_LIVE,
    summarize_native_ledger,
)
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    MANIFEST_FILENAME,
    NATIVE_TARGETS,
    SCHEMA_VERSION,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_MANIFEST_FILENAME,
    BinaryVerificationResult,
    check_host_abi_preflight,
    is_unified_native_binary,
    resolve_host_platform,
    sha256_file,
    validate_oracle_target_report,
    verify_binary_sha256,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    CutoverGateSummary,
    OracleCutoverGate,
)

_FALLBACK_MODES = frozenset({"native_shim", "python_fallback"})
_NATIVE_MODES = frozenset({"native_direct", "native_shim"})

_MANAGER_ORGAN_ID = "fractalpus.native_cutover.manager"
_MANAGER_SURFACE = "session_start"
_MANAGER_EVENT = "native_cutover.manager.session_start.default_on_cutover_verified"
_MANAGER_CONSUMER_ID = "native_cutover.cli_and_session_consumer"
_MANAGER_ACTIVATION_MECHANISM = "fractalpus/native_cutover/__main__.py:main"


class NativeCutoverManager:
    """Coordinate install, SHA-256/ABI verification, oracle gating, activation, and rollback."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        install_root: Path | str | None = None,
        breaker_path: Path | str | None = None,
        verdict_path: Path | str | None = None,
        ledger_path: Path | str | None = None,
        e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
        failure_threshold: int = 3,
        cooldown_seconds: float = 300.0,
        search_path: bool | None = None,
        require_verdict: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.ops_dir = self.repo_root / ".ops"
        self._explicit_install_root = install_root is not None
        self.install_root = NativeBinaryInstaller.default_bin_root(install_root)
        self.breaker_path = (
            Path(breaker_path)
            if breaker_path is not None
            else self.ops_dir / "native_circuit_breaker.json"
        )
        self.verdict_path = (
            Path(verdict_path)
            if verdict_path is not None
            else self.ops_dir / "native_cutover_verdict.json"
        )
        self.ledger_path = (
            Path(ledger_path)
            if ledger_path is not None
            else self.ops_dir / "capability_ledger.jsonl"
        )
        self.e_value_threshold = float(e_value_threshold)
        self.installer = NativeBinaryInstaller(install_root=self.install_root)
        self.breaker = NativeCircuitBreaker(
            self.breaker_path,
            failure_threshold=failure_threshold,
            cooldown_seconds=cooldown_seconds,
        )
        self.gate = OracleCutoverGate(
            self.repo_root,
            e_value_threshold=self.e_value_threshold,
        )
        self.dispatcher = NativeHotPathDispatcher(
            self.repo_root,
            install_root=install_root,
            breaker_path=self.breaker_path,
            verdict_path=self.verdict_path,
            ledger_path=self.ledger_path,
            e_value_threshold=self.e_value_threshold,
            search_path=search_path,
            require_verdict=require_verdict,
        )

    def _safe_host_platform(self) -> str:
        try:
            return resolve_host_platform()
        except ValueError as exc:
            return f"unsupported:{exc}"

    def _emit_manager_decision_effect(
        self,
        *,
        action: str,
        subject: str,
        effective: bool,
        before: str,
        after: str,
        receipt_id: str,
        crashed: bool = False,
        extra_detail: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry without 'target' in detail."""
        if os.environ.get("FRACTALPUS_OPS_DIR"):
            eff_ops: Path | None = None
        elif self.ledger_path.parent.is_dir():
            eff_ops = self.ledger_path.parent
        else:
            return None
        decision_contract = {
            "schema_version": "DecisionContractV1",
            "producer_id": _MANAGER_ORGAN_ID,
            "identified_consumer": _MANAGER_CONSUMER_ID,
            "activation_mechanism": _MANAGER_ACTIVATION_MECHANISM,
            "default_on": True,
        }
        decision_effect = {
            "schema_version": "DecisionEffectV1",
            "producer_id": _MANAGER_ORGAN_ID,
            "claimed_state": "EFFECTIVE" if effective else "INVOKED",
            "provenance": PROVENANCE_LIVE,
            "crash_count": 1 if crashed else 0,
            "behavioral_delta": {
                "changed": bool(effective),
                "before": str(before),
                "after": str(after),
                "receipt_id": str(receipt_id),
            },
        }
        detail: dict[str, Any] = {
            "surface": _MANAGER_SURFACE,
            "event": _MANAGER_EVENT,
            "action": action,
            "subject": subject,
        }
        if extra_detail:
            for k, v in extra_detail.items():
                if k != "target":
                    detail[k] = v
        try:
            from fractalpus.octopus_ledger.emitter import record_organ_activation

            return record_organ_activation(
                _MANAGER_ORGAN_ID,
                phase="session_start",
                invoked=True,
                effective=bool(effective),
                detail=detail,
                ops_dir=eff_ops,
                provenance=PROVENANCE_LIVE,
                decision_contract=decision_contract,
                decision_effect=decision_effect,
            )
        except Exception:
            return None

    def _rewrite_safe(
        self,
        hooks_json_path: Path | str,
        *,
        mode: str,
        native_hooks_exe: Path | str | None = None,
        expected_sha256: str | None = None,
        breaker_path: Path | str | None = None,
        python_exe: str = "python",
        backup_path: Path | str | None = None,
        template_path: Path | str | None = None,
    ) -> dict[str, Any] | None:
        target = Path(hooks_json_path)
        source = Path(template_path) if template_path is not None else target
        if not source.is_file():
            return None
        extra_kwargs: dict[str, Any] = {}
        if expected_sha256 is not None:
            extra_kwargs["expected_sha256"] = expected_sha256
        if breaker_path is not None:
            extra_kwargs["breaker_path"] = breaker_path
        res = rewrite_hooks_json(
            target,
            mode=mode,
            native_hooks_exe=native_hooks_exe,
            template_path=template_path,
            python_exe=python_exe,
            backup_path=backup_path,
            **extra_kwargs,
        )
        return res.to_dict()

    def _resolve_preferred_binary(
        self,
        target: str,
        version: str | None = None,
    ) -> tuple[Path | None, BinaryVerificationResult, str]:
        """Resolve unified binary first (install_root -> staged -> PATH, fail-closed on tamper), else legacy."""
        unified_path, unified_vr = self.installer.resolve_verified_binary(
            UNIFIED_BINARY_TARGET,
            version=version,
        )
        if unified_path is not None and unified_vr.verified:
            return unified_path, unified_vr, UNIFIED_BINARY_TARGET
        if unified_vr.tampered:
            return unified_path, unified_vr, UNIFIED_BINARY_TARGET
        if version is None:
            staged_path, staged_vr, _source = self.dispatcher.resolve_verified_unified_binary()
            if staged_path is not None and staged_vr.verified:
                return staged_path, staged_vr, UNIFIED_BINARY_TARGET
            if staged_vr.tampered:
                return staged_path, staged_vr, UNIFIED_BINARY_TARGET
        legacy_path, legacy_vr = self.installer.resolve_verified_binary(
            target,
            version=version,
        )
        return legacy_path, legacy_vr, target

    def _validate_target_oracle_report(
        self,
        target: str,
        targets_map: Mapping[str, Any] | None,
        actual_sha256: str,
        *,
        resolved_target: str | None = None,
    ) -> tuple[bool, str]:
        """Strictly validate per-target oracle report (fail-closed)."""
        ok, reason, _trip = validate_oracle_target_report(
            targets_map,
            domain=target,
            actual_sha256=actual_sha256,
            e_value_threshold=self.e_value_threshold,
            resolved_target=resolved_target,
        )
        return ok, reason

    def install_unified_release(
        self,
        *,
        version: str,
        repo: str = DEFAULT_GITHUB_REPO,
        platform_name: str | None = None,
        opener: Any = None,
        timeout: float = 30.0,
        smoke_test: bool = True,
        check_abi: bool = True,
    ) -> InstallResult:
        """Install and verify the unified Blood-native release binary from GitHub Releases."""
        return self.installer.install_unified_from_github_release(
            version,
            repo=repo,
            platform_name=platform_name,
            opener=opener,
            timeout=timeout,
            smoke_test=smoke_test,
            check_abi=check_abi,
        )

    def dispatch_hot_path(
        self,
        domain: str,
        subcommand_argv: Sequence[str],
        *,
        fallback_fn: Callable[[], Any],
        stdin_bytes: bytes | None = None,
        timeout_s: float | None = None,
        version: str | None = None,
        require_hook_canary: bool | None = None,
        canary_fn: Callable[[Path], Any] | None = None,
        python_baseline_ms: float | None = None,
        parse_json: bool = True,
        require_verdict: bool | None = None,
        bucket_a_check_fn: Callable[[], Any] | None = None,
    ) -> DispatchResult:
        """Dispatch a domain hot-path call through :attr:`dispatcher`."""
        return self.dispatcher.dispatch(
            domain,
            subcommand_argv,
            fallback_fn=fallback_fn,
            stdin_bytes=stdin_bytes,
            timeout_s=timeout_s,
            version=version,
            require_hook_canary=require_hook_canary,
            canary_fn=canary_fn,
            python_baseline_ms=python_baseline_ms,
            parse_json=parse_json,
            require_verdict=require_verdict,
            bucket_a_check_fn=bucket_a_check_fn,
        )

    def auto_dispatch_status(self, *, version: str | None = None) -> dict[str, Any]:
        """Report default-ON hot-path dispatch readiness across all unified domains."""
        if self.dispatcher.is_env_opted_out():
            self._emit_manager_decision_effect(
                action="auto_dispatch_status",
                subject="unified",
                effective=False,
                before="dispatch_readiness_unknown",
                after="ready:False:source=disabled",
                receipt_id="auto_dispatch:disabled:False",
                extra_detail={"reason": "env_opt_out", "default_on_enabled": False},
            )
            return {
                "default_on_enabled": False,
                "verified_binary_ready": False,
                "tampered": False,
                "source": "disabled",
                "binary_path": None,
                "binary_sha256": None,
                "reason": "env_opt_out",
                "domains": list(SUPPORTED_DISPATCH_DOMAINS),
            }
        exe, vr, source = self.dispatcher.resolve_verified_unified_binary(version=version)
        ready = bool(exe is not None and vr.verified)
        self._emit_manager_decision_effect(
            action="auto_dispatch_status",
            subject="unified",
            effective=ready,
            before="dispatch_readiness_unknown",
            after=f"ready:{ready}:source={source}",
            receipt_id=f"auto_dispatch:{source}:{ready}",
            extra_detail={
                "reason": vr.reason,
                "default_on_enabled": True,
                "tampered": bool(vr.tampered),
            },
        )
        return {
            "default_on_enabled": True,
            "verified_binary_ready": ready,
            "tampered": bool(vr.tampered),
            "source": source,
            "binary_path": str(exe) if exe is not None else vr.binary_path,
            "binary_sha256": vr.actual_sha256 if ready else None,
            "reason": vr.reason,
            "domains": list(SUPPORTED_DISPATCH_DOMAINS),
        }

    def install_and_verify(
        self,
        *,
        dist_dir: Path | str,
        version: str,
        platform_name: str | None = None,
        targets: Sequence[str] | None = None,
        smoke_test: bool = True,
        check_abi: bool = True,
    ) -> InstallResult:
        """Install native binaries from ``dist_dir`` and re-verify SHA-256 and host ABI."""
        result = self.installer.install_from_dist(
            dist_dir,
            version,
            platform_name=platform_name,
            targets=targets,
            smoke_test=smoke_test,
            check_abi=check_abi,
        )
        if not result.ok:
            self._emit_manager_decision_effect(
                action="install_and_verify",
                subject=result.binary_mode or "native",
                effective=False,
                before=f"install_requested:{version}",
                after=f"install_result:{result.reason}",
                receipt_id=f"mgr_install:{version}:{result.ok}",
                extra_detail={
                    "version": result.version,
                    "platform": result.platform,
                    "binary_mode": result.binary_mode,
                    "verified": bool(result.verified),
                },
            )
            return result

        selected_targets = (
            tuple(targets)
            if targets is not None
            else (tuple(result.installed_binaries) or tuple(NATIVE_TARGETS))
        )
        verifications = self.installer.verify_installed(
            version,
            platform_name=result.platform,
            targets=selected_targets,
        )
        for target_name, vr in verifications.items():
            if not vr.verified:
                final_result = InstallResult(
                    ok=False,
                    version=result.version,
                    platform=result.platform,
                    install_dir=result.install_dir,
                    installed_binaries=result.installed_binaries,
                    verified_hashes=result.verified_hashes,
                    sha256sums_path=result.sha256sums_path,
                    manifest_path=result.manifest_path,
                    smoke_results=result.smoke_results,
                    abi_preflight=result.abi_preflight,
                    reason=f"post_install_verify_failed:{target_name}:{vr.reason}",
                    rolled_back=False,
                    binary_mode=result.binary_mode,
                    verified=False,
                )
                self._emit_manager_decision_effect(
                    action="install_and_verify",
                    subject=target_name,
                    effective=False,
                    before=f"install_requested:{version}",
                    after=f"install_result:{final_result.reason}",
                    receipt_id=f"mgr_install:{version}:{final_result.ok}",
                    extra_detail={
                        "version": final_result.version,
                        "platform": final_result.platform,
                        "binary_mode": final_result.binary_mode,
                        "verified": False,
                    },
                )
                return final_result

        abi_details: dict[str, dict[str, Any]] = {}
        if check_abi:
            for target_name in selected_targets:
                bin_path_str = result.installed_binaries.get(target_name)
                if not bin_path_str:
                    final_result = InstallResult(
                        ok=False,
                        version=result.version,
                        platform=result.platform,
                        install_dir=result.install_dir,
                        installed_binaries=result.installed_binaries,
                        verified_hashes=result.verified_hashes,
                        sha256sums_path=result.sha256sums_path,
                        manifest_path=result.manifest_path,
                        smoke_results=result.smoke_results,
                        abi_preflight=result.abi_preflight,
                        reason=f"post_install_missing_binary:{target_name}",
                        rolled_back=False,
                        binary_mode=result.binary_mode,
                        verified=False,
                    )
                    self._emit_manager_decision_effect(
                        action="install_and_verify",
                        subject=target_name,
                        effective=False,
                        before=f"install_requested:{version}",
                        after=f"install_result:{final_result.reason}",
                        receipt_id=f"mgr_install:{version}:{final_result.ok}",
                        extra_detail={
                            "version": final_result.version,
                            "platform": final_result.platform,
                            "binary_mode": final_result.binary_mode,
                            "verified": False,
                        },
                    )
                    return final_result
                abi_res = check_host_abi_preflight(
                    Path(bin_path_str),
                    platform_name=result.platform,
                )
                abi_details[target_name] = abi_res.to_dict()
                if not abi_res.ok:
                    final_result = InstallResult(
                        ok=False,
                        version=result.version,
                        platform=result.platform,
                        install_dir=result.install_dir,
                        installed_binaries=result.installed_binaries,
                        verified_hashes=result.verified_hashes,
                        sha256sums_path=result.sha256sums_path,
                        manifest_path=result.manifest_path,
                        smoke_results=result.smoke_results,
                        abi_preflight={
                            "ok": False,
                            "platform": result.platform,
                            "targets": abi_details,
                        },
                        reason=f"post_install_abi_failed:{target_name}:{abi_res.reason}",
                        rolled_back=False,
                        binary_mode=result.binary_mode,
                        verified=False,
                    )
                    self._emit_manager_decision_effect(
                        action="install_and_verify",
                        subject=target_name,
                        effective=False,
                        before=f"install_requested:{version}",
                        after=f"install_result:{final_result.reason}",
                        receipt_id=f"mgr_install:{version}:{final_result.ok}",
                        extra_detail={
                            "version": final_result.version,
                            "platform": final_result.platform,
                            "binary_mode": final_result.binary_mode,
                            "verified": False,
                        },
                    )
                    return final_result

        final_result = InstallResult(
            ok=True,
            version=result.version,
            platform=result.platform,
            install_dir=result.install_dir,
            installed_binaries=result.installed_binaries,
            verified_hashes=result.verified_hashes,
            sha256sums_path=result.sha256sums_path,
            manifest_path=result.manifest_path,
            smoke_results=result.smoke_results,
            abi_preflight=(
                {
                    "ok": True,
                    "platform": result.platform,
                    "targets": abi_details,
                }
                if check_abi
                else result.abi_preflight
            ),
            reason="installed_and_verified",
            rolled_back=False,
            binary_mode=result.binary_mode,
            verified=True,
        )
        self._emit_manager_decision_effect(
            action="install_and_verify",
            subject=final_result.binary_mode or "native",
            effective=True,
            before=f"install_requested:{version}",
            after=f"install_result:{final_result.reason}",
            receipt_id=f"mgr_install:{version}:{final_result.ok}",
            extra_detail={
                "version": final_result.version,
                "platform": final_result.platform,
                "binary_mode": final_result.binary_mode,
                "verified": True,
            },
        )
        return final_result

    def evaluate_oracle(
        self,
        *,
        binaries: Mapping[str, Path | str],
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
        signing_key: bytes | str | None = None,
        warmup_runs: int | None = None,
        measured_runs: int | None = None,
        limit: int | None = None,
        check_formal_proofs: bool = True,
        receipt_path: Path | str | None = None,
    ) -> CutoverGateSummary:
        """Evaluate candidate binaries against ``OracleCutoverGate`` and persist receipt."""
        summary = self.gate.evaluate_all(
            binaries,
            release_tag=release_tag,
            commit_sha=commit_sha,
            signing_key=signing_key,
            warmup_runs=warmup_runs,
            measured_runs=measured_runs,
            limit=limit,
            check_formal_proofs=check_formal_proofs,
        )
        dest = Path(receipt_path) if receipt_path is not None else self.verdict_path
        self.gate.write_verdict_receipt(summary, dest)
        return summary

    def _fail_closed_activate(
        self,
        *,
        hooks_json_path: Path | str,
        fallback_mode: str,
        reason: str,
        target: str,
        binary_path: str | None,
        binary_sha256: str,
        checks: dict[str, Any],
        elapsed_ms: float,
        python_exe: str,
        backup_path: Path | str | None,
        template_path: Path | str | None,
        trip_breaker: bool = False,
        probe_acquired: bool = False,
    ) -> dict[str, Any]:
        if trip_breaker:
            self.breaker.trip_open(target, reason)
        elif probe_acquired:
            self.breaker.record_failure(target, reason)
        rewrite_dict = self._rewrite_safe(
            hooks_json_path,
            mode=fallback_mode,
            python_exe=python_exe,
            backup_path=backup_path,
            template_path=template_path,
        )
        emit_native_dispatch_ledger(
            self.ledger_path,
            domain=target,
            phase="activate",
            used_native=False,
            elapsed_ms=elapsed_ms,
            binary_sha256=binary_sha256,
            fallback_reason=reason,
        )
        self._emit_manager_decision_effect(
            action="fail_closed_activate",
            subject=target,
            effective=False,
            before="hooks_pre_activate",
            after=f"fail_closed:{reason}",
            receipt_id=f"fail_closed:{target}:{reason}",
            extra_detail={
                "fallback_mode": fallback_mode,
                "trip_breaker": bool(trip_breaker),
            },
        )
        return {
            "ok": False,
            "activated": False,
            "mode": fallback_mode,
            "fallback_used": True,
            "reason": reason,
            "target": target,
            "binary_path": binary_path,
            "binary_sha256": binary_sha256 or None,
            "rewrite": rewrite_dict,
            "checks": checks,
        }

    def activate_default_on(
        self,
        *,
        hooks_json_path: Path | str,
        binaries: Mapping[str, Path | str] | None = None,
        version: str | None = None,
        verdict_summary: CutoverGateSummary | None = None,
        receipt_path: Path | str | None = None,
        expected_binary_hashes: Mapping[str, str] | None = None,
        signing_key: bytes | str | None = None,
        mode: str = "native_shim",
        fallback_mode: str = "python_fallback",
        target: str = "hooks",
        python_exe: str = "python",
        backup_path: Path | str | None = None,
        template_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Fail-closed activation of native hooks in ``hooks_json_path``."""
        t0 = time.perf_counter()
        if fallback_mode not in _FALLBACK_MODES:
            raise ValueError(
                f"Invalid fallback_mode {fallback_mode!r}; expected one of {sorted(_FALLBACK_MODES)}"
            )

        checks: dict[str, Any] = {}

        if mode == "python_fallback":
            checks["mode"] = {"ok": True, "mode": mode}
            rewrite_dict = self._rewrite_safe(
                hooks_json_path,
                mode="python_fallback",
                python_exe=python_exe,
                backup_path=backup_path,
                template_path=template_path,
            )
            if rewrite_dict is None:
                fallback_ok = False
                fallback_reason = "hooks_json_missing"
            elif rewrite_dict.get("ok") is False:
                fallback_ok = False
                fallback_reason = str(rewrite_dict.get("reason") or "hooks_rewrite_failed")
            elif int(rewrite_dict.get("commands_rewritten", 0)) == 0:
                detected = detect_hooks_mode(hooks_json_path)
                checks["detected_hooks"] = detected
                if (
                    detected.get("mode") == "python_fallback"
                    and not detected.get("native_binary_paths")
                    and int(detected.get("legacy_direct_count", 0)) == 0
                    and int(detected.get("native_command_count", 0)) == 0
                ):
                    fallback_ok = True
                    fallback_reason = "explicit_python_fallback"
                else:
                    fallback_ok = False
                    fallback_reason = str(
                        rewrite_dict.get("reason") or "zero_hooks_rewritten"
                    )
            else:
                fallback_ok = True
                fallback_reason = "explicit_python_fallback"
            emit_native_dispatch_ledger(
                self.ledger_path,
                domain=target,
                phase="activate",
                used_native=False,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                fallback_reason=fallback_reason,
            )
            self._emit_manager_decision_effect(
                action="activate_default_on",
                subject=target,
                effective=bool(fallback_ok),
                before="hooks_pre_activate",
                after=(
                    "python_fallback_clean"
                    if fallback_ok
                    else f"python_fallback_failed:{fallback_reason}"
                ),
                receipt_id=f"python_fallback:{target}:{fallback_reason}",
                extra_detail={
                    "mode": "python_fallback",
                    "fallback_used": True,
                    "reason": fallback_reason,
                },
            )
            return {
                "ok": fallback_ok,
                "activated": False,
                "mode": "python_fallback",
                "fallback_used": True,
                "reason": fallback_reason,
                "target": target,
                "binary_path": None,
                "binary_sha256": None,
                "rewrite": rewrite_dict,
                "checks": checks,
            }

        if mode not in _NATIVE_MODES or mode not in VALID_HOOK_MODES:
            checks["mode"] = {"ok": False, "mode": mode}
            return self._fail_closed_activate(
                hooks_json_path=hooks_json_path,
                fallback_mode=fallback_mode,
                reason=f"invalid_mode:{mode}",
                target=target,
                binary_path=None,
                binary_sha256="",
                checks=checks,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                python_exe=python_exe,
                backup_path=backup_path,
                template_path=template_path,
            )
        checks["mode"] = {"ok": True, "mode": mode}

        breaker_allowed = self.breaker.allow_native(target)
        probe_acquired = False
        probe_completed = False
        try:
            breaker_state = self.breaker.get_state(target)
            probe_acquired = bool(breaker_allowed and breaker_state.state == CircuitState.HALF_OPEN)
            checks["circuit_breaker"] = {
                "ok": breaker_allowed,
                "state": breaker_state.state.value,
                "failure_count": breaker_state.failure_count,
                "last_failure_reason": breaker_state.last_failure_reason,
                "probe_acquired": probe_acquired,
            }
            if not breaker_allowed:
                return self._fail_closed_activate(
                    hooks_json_path=hooks_json_path,
                    fallback_mode=fallback_mode,
                    reason=f"circuit_breaker_{breaker_state.state.value.lower()}",
                    target=target,
                    binary_path=None,
                    binary_sha256="",
                    checks=checks,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    python_exe=python_exe,
                    backup_path=backup_path,
                    template_path=template_path,
                )

            # Resolve and SHA-256 verify binary (unified-first, fail-closed on tamper)
            hooks_exe: Path | None = None
            actual_sha256 = ""
            resolved_target = target
            resolved_bin_key: str | None = None
            if binaries is not None:
                if target in binaries:
                    resolved_bin_key = target
                elif UNIFIED_BINARY_TARGET in binaries:
                    resolved_bin_key = UNIFIED_BINARY_TARGET

            if binaries is not None and resolved_bin_key is not None:
                resolved_target = resolved_bin_key
                candidate = Path(binaries[resolved_bin_key])
                if not candidate.is_file():
                    checks["binary_verification"] = {
                        "ok": False,
                        "tampered": False,
                        "reason": "binary_absent",
                        "binary_path": str(candidate),
                    }
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason="binary_absent",
                        target=target,
                        binary_path=str(candidate),
                        binary_sha256="",
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result

                sibling_sums = candidate.parent / SHA256SUMS_FILENAME
                sibling_main_sums = candidate.parent / MAIN_RELEASE_SHA256SUMS_FILENAME
                sibling_unified_manifest = candidate.parent / UNIFIED_MANIFEST_FILENAME
                sibling_legacy_manifest = candidate.parent / MANIFEST_FILENAME
                prefer_unified = (
                    resolved_bin_key == UNIFIED_BINARY_TARGET
                    or is_unified_native_binary(candidate)
                )
                if prefer_unified and sibling_unified_manifest.is_file():
                    sibling_manifest: Path | None = sibling_unified_manifest
                elif sibling_legacy_manifest.is_file():
                    sibling_manifest = sibling_legacy_manifest
                elif sibling_unified_manifest.is_file():
                    sibling_manifest = sibling_unified_manifest
                else:
                    sibling_manifest = None
                exp_hash: str | None = None
                if expected_binary_hashes:
                    if target in expected_binary_hashes:
                        exp_hash = str(expected_binary_hashes[target]).strip().lower()
                    elif resolved_bin_key in expected_binary_hashes:
                        exp_hash = str(expected_binary_hashes[resolved_bin_key]).strip().lower()
                if (
                    sibling_sums.is_file()
                    or sibling_main_sums.is_file()
                    or sibling_manifest is not None
                    or exp_hash is not None
                ):
                    vr = verify_binary_sha256(
                        candidate,
                        expected_sha256=exp_hash,
                        sha256sums_path=sibling_sums if sibling_sums.is_file() else None,
                        fallback_sha256sums_path=(
                            sibling_main_sums if sibling_main_sums.is_file() else None
                        ),
                        manifest_path=sibling_manifest,
                        target=resolved_bin_key,
                    )
                    checks["binary_verification"] = vr.to_dict()
                    if not vr.verified:
                        result = self._fail_closed_activate(
                            hooks_json_path=hooks_json_path,
                            fallback_mode=fallback_mode,
                            reason=f"binary_verification_failed:{vr.reason}",
                            target=target,
                            binary_path=str(candidate),
                            binary_sha256=vr.actual_sha256 or "",
                            checks=checks,
                            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                            python_exe=python_exe,
                            backup_path=backup_path,
                            template_path=template_path,
                            trip_breaker=vr.tampered,
                            probe_acquired=probe_acquired,
                        )
                        probe_completed = True
                        return result
                    actual_sha256 = vr.actual_sha256 or ""
                else:
                    actual_sha256 = sha256_file(candidate)
                    checks["binary_verification"] = {
                        "verified": True,
                        "tampered": False,
                        "target": resolved_bin_key,
                        "binary_path": str(candidate),
                        "actual_sha256": actual_sha256,
                        "reason": "computed_for_verdict_check",
                    }
                hooks_exe = candidate
            else:
                resolved_path, vr, resolved_target = self._resolve_preferred_binary(
                    target,
                    version=version,
                )
                checks["binary_verification"] = vr.to_dict()
                if resolved_path is None or not vr.verified:
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason=f"binary_verification_failed:{vr.reason}",
                        target=target,
                        binary_path=vr.binary_path,
                        binary_sha256=vr.actual_sha256 or "",
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=vr.tampered,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                actual_sha256 = vr.actual_sha256 or ""
                exp_hash = None
                if expected_binary_hashes:
                    if target in expected_binary_hashes:
                        exp_hash = str(expected_binary_hashes[target]).strip().lower()
                    elif resolved_target in expected_binary_hashes:
                        exp_hash = str(expected_binary_hashes[resolved_target]).strip().lower()
                if exp_hash is not None and not hmac.compare_digest(actual_sha256.lower(), exp_hash):
                    checks["expected_hash_match"] = {
                        "ok": False,
                        "expected": exp_hash,
                        "actual": actual_sha256,
                    }
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason="expected_binary_hash_mismatch",
                        target=target,
                        binary_path=str(resolved_path),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                hooks_exe = resolved_path

            checks["binary_resolution"] = {
                "resolved_target": resolved_target,
                "binary_path": str(hooks_exe),
            }

            # Host ABI preflight
            abi_res = check_host_abi_preflight(hooks_exe)
            checks["abi_preflight"] = abi_res.to_dict()
            if not abi_res.ok:
                result = self._fail_closed_activate(
                    hooks_json_path=hooks_json_path,
                    fallback_mode=fallback_mode,
                    reason=f"abi_preflight_failed:{abi_res.reason}",
                    target=target,
                    binary_path=str(hooks_exe),
                    binary_sha256=actual_sha256,
                    checks=checks,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    python_exe=python_exe,
                    backup_path=backup_path,
                    template_path=template_path,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return result

            # Oracle verdict check
            if verdict_summary is not None:
                hash_ok = True
                hash_reason = "ok"
                verdict_hash_raw = verdict_summary.binary_hashes.get(target)
                if verdict_hash_raw is None and resolved_target == UNIFIED_BINARY_TARGET:
                    verdict_hash_raw = verdict_summary.binary_hashes.get(UNIFIED_BINARY_TARGET)
                if verdict_hash_raw is None:
                    hash_ok = False
                    hash_reason = f"verdict_binary_hash_missing:{target}"
                else:
                    verdict_hash = str(verdict_hash_raw).strip().lower()
                    if not hmac.compare_digest(verdict_hash, actual_sha256.lower()):
                        hash_ok = False
                        hash_reason = f"verdict_binary_hash_mismatch:{target}"
                report_ok, report_reason = self._validate_target_oracle_report(
                    target,
                    verdict_summary.targets,
                    actual_sha256,
                    resolved_target=resolved_target,
                )
                checks["oracle_verdict"] = {
                    "ok": bool(verdict_summary.promoted and hash_ok and report_ok),
                    "promoted": bool(verdict_summary.promoted),
                    "receipt_sha256": verdict_summary.receipt_sha256,
                    "reasons": list(verdict_summary.reasons),
                    "hash_match": hash_ok,
                    "report_ok": report_ok,
                    "reason": (
                        "ok"
                        if (verdict_summary.promoted and hash_ok and report_ok)
                        else (
                            hash_reason
                            if not hash_ok
                            else (
                                report_reason
                                if not report_ok
                                else "oracle_verdict_rejected"
                            )
                        )
                    ),
                }
                if not hash_ok:
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason=hash_reason,
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                if not verdict_summary.promoted:
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason="oracle_verdict_not_promoted",
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                if not report_ok:
                    trip = "hash_mismatch" in report_reason or "hash_missing" in report_reason
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason=report_reason,
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=trip,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
            else:
                rpath = Path(receipt_path) if receipt_path is not None else self.verdict_path
                exp_map = dict(expected_binary_hashes) if expected_binary_hashes else {}
                if target not in exp_map and actual_sha256:
                    exp_map[target] = actual_sha256
                receipt_check = self.gate.load_and_verify_verdict_receipt(
                    rpath,
                    expected_binary_hashes=exp_map or None,
                    signing_key=signing_key,
                )
                summary_obj = receipt_check.get("summary")
                targets_map = (
                    summary_obj.get("targets")
                    if isinstance(summary_obj, Mapping)
                    else None
                )
                report_ok = False
                report_reason = str(receipt_check.get("reason", ""))
                if receipt_check.get("ok") and receipt_check.get("promoted"):
                    report_ok, report_reason = self._validate_target_oracle_report(
                        target,
                        targets_map if isinstance(targets_map, Mapping) else None,
                        actual_sha256,
                        resolved_target=resolved_target,
                    )
                checks["oracle_verdict"] = {
                    "ok": bool(
                        receipt_check.get("ok")
                        and receipt_check.get("promoted")
                        and report_ok
                    ),
                    "receipt_ok": bool(receipt_check.get("ok")),
                    "promoted": bool(receipt_check.get("promoted")),
                    "report_ok": report_ok,
                    "receipt_sha256": receipt_check.get("receipt_sha256", ""),
                    "reason": report_reason,
                    "receipt_path": str(rpath),
                }
                if not receipt_check.get("ok"):
                    trip = "hash_mismatch" in str(receipt_check.get("reason", ""))
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason=f"verdict_receipt_invalid:{receipt_check.get('reason')}",
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=trip,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                if not receipt_check.get("promoted"):
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason="oracle_verdict_not_promoted",
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result
                if not report_ok:
                    trip = "hash_mismatch" in report_reason or "hash_missing" in report_reason
                    result = self._fail_closed_activate(
                        hooks_json_path=hooks_json_path,
                        fallback_mode=fallback_mode,
                        reason=report_reason,
                        target=target,
                        binary_path=str(hooks_exe),
                        binary_sha256=actual_sha256,
                        checks=checks,
                        elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                        python_exe=python_exe,
                        backup_path=backup_path,
                        template_path=template_path,
                        trip_breaker=trip,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return result

            # All fail-closed gates passed -> rewrite hooks.json and log config activation
            rewrite_dict = self._rewrite_safe(
                hooks_json_path,
                mode=mode,
                native_hooks_exe=hooks_exe,
                expected_sha256=actual_sha256 if mode == "native_shim" else None,
                breaker_path=self.breaker_path if mode == "native_shim" else None,
                python_exe=python_exe,
                backup_path=backup_path,
                template_path=template_path,
            )
            if rewrite_dict is None:
                result = self._fail_closed_activate(
                    hooks_json_path=hooks_json_path,
                    fallback_mode=fallback_mode,
                    reason="hooks_json_missing",
                    target=target,
                    binary_path=str(hooks_exe),
                    binary_sha256=actual_sha256,
                    checks=checks,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    python_exe=python_exe,
                    backup_path=backup_path,
                    template_path=template_path,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return result
            if (
                rewrite_dict.get("ok") is False
                or int(rewrite_dict.get("commands_rewritten", 0)) == 0
            ):
                fail_reason = (
                    "zero_hooks_rewritten"
                    if int(rewrite_dict.get("commands_rewritten", 0)) == 0
                    else str(rewrite_dict.get("reason") or "hooks_rewrite_failed")
                )
                result = self._fail_closed_activate(
                    hooks_json_path=hooks_json_path,
                    fallback_mode=fallback_mode,
                    reason=fail_reason,
                    target=target,
                    binary_path=str(hooks_exe),
                    binary_sha256=actual_sha256,
                    checks=checks,
                    elapsed_ms=(time.perf_counter() - t0) * 1000.0,
                    python_exe=python_exe,
                    backup_path=backup_path,
                    template_path=template_path,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return result

            self.breaker.record_success(target)
            probe_completed = True
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            emit_native_dispatch_ledger(
                self.ledger_path,
                domain=target,
                phase="activate",
                used_native=False,
                elapsed_ms=elapsed_ms,
                binary_sha256=actual_sha256,
                fallback_reason="config_rewrite_not_native_exec",
            )
            self._emit_manager_decision_effect(
                action="activate_default_on",
                subject=target,
                effective=True,
                before="hooks_pre_activate",
                after=f"activated:{mode}",
                receipt_id=f"activate:{target}:{actual_sha256[:12]}",
                extra_detail={
                    "mode": mode,
                    "fallback_used": False,
                    "binary_sha256": actual_sha256,
                },
            )
            return {
                "ok": True,
                "activated": True,
                "mode": mode,
                "fallback_used": False,
                "reason": "activated",
                "target": target,
                "binary_path": str(hooks_exe),
                "binary_sha256": actual_sha256,
                "rewrite": rewrite_dict,
                "checks": checks,
            }
        finally:
            if (probe_acquired or breaker_allowed) and not probe_completed:
                try:
                    st = self.breaker.get_state(target)
                    if st.state == CircuitState.HALF_OPEN and st.probe_in_flight:
                        self.breaker.record_failure(target, "exception:incomplete_probe")
                except Exception:
                    pass

    def rollback_to_python(
        self,
        *,
        hooks_json_path: Path | str,
        reason: str = "manual_rollback",
        target: str = "hooks",
        mode: str = "python_fallback",
        python_exe: str = "python",
        backup_path: Path | str | None = None,
        template_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Trip the circuit breaker OPEN and rewrite ``hooks_json_path`` back to Python/shim."""
        t0 = time.perf_counter()
        if mode not in _FALLBACK_MODES:
            raise ValueError(
                f"Invalid rollback mode {mode!r}; expected one of {sorted(_FALLBACK_MODES)}"
            )
        breaker_state = self.breaker.trip_open(target, reason)
        rewrite_dict = self._rewrite_safe(
            hooks_json_path,
            mode=mode,
            python_exe=python_exe,
            backup_path=backup_path,
            template_path=template_path,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        emit_native_dispatch_ledger(
            self.ledger_path,
            domain=target,
            phase="rollback",
            used_native=False,
            elapsed_ms=elapsed_ms,
            fallback_reason=reason,
        )
        if rewrite_dict is None:
            self._emit_manager_decision_effect(
                action="rollback_to_python",
                subject=target,
                effective=False,
                before="hooks_active",
                after=f"rollback:{mode}:hooks_json_missing",
                receipt_id=f"rollback:{target}:hooks_json_missing",
                extra_detail={"mode": mode, "rolled_back": False},
            )
            return {
                "ok": False,
                "rolled_back": False,
                "mode": mode,
                "target": target,
                "reason": "hooks_json_missing",
                "breaker_state": breaker_state.to_dict(),
                "rewrite": None,
            }
        if rewrite_dict.get("ok") is False:
            rb_reason = str(rewrite_dict.get("reason") or "rewrite_failed")
            self._emit_manager_decision_effect(
                action="rollback_to_python",
                subject=target,
                effective=False,
                before="hooks_active",
                after=f"rollback:{mode}:{rb_reason}",
                receipt_id=f"rollback:{target}:{rb_reason}",
                extra_detail={"mode": mode, "rolled_back": False},
            )
            return {
                "ok": False,
                "rolled_back": False,
                "mode": mode,
                "target": target,
                "reason": rb_reason,
                "breaker_state": breaker_state.to_dict(),
                "rewrite": rewrite_dict,
            }
        self._emit_manager_decision_effect(
            action="rollback_to_python",
            subject=target,
            effective=True,
            before="hooks_active",
            after=f"rollback:{mode}:{reason}",
            receipt_id=f"rollback:{target}:{reason}",
            extra_detail={"mode": mode, "rolled_back": True},
        )
        return {
            "ok": True,
            "rolled_back": True,
            "mode": mode,
            "target": target,
            "reason": reason,
            "breaker_state": breaker_state.to_dict(),
            "rewrite": rewrite_dict,
        }

    def status(
        self,
        *,
        hooks_json_path: Path | str | None = None,
        version: str | None = None,
    ) -> dict[str, Any]:
        """Return unified JSON-serializable status for the native cutover subsystem."""
        platform_name = self._safe_host_platform()
        selected_version = version or self.installer._discover_latest_version()
        installed_info: dict[str, Any] = {
            "version": selected_version,
            "verified": False,
            "binary_mode": "none",
            "unified": None,
            "targets": {},
        }
        if selected_version is not None and not platform_name.startswith("unsupported:"):
            _unified_path, unified_vr = self.installer.resolve_verified_binary(
                UNIFIED_BINARY_TARGET,
                version=selected_version,
            )
            unified_verified = bool(unified_vr.verified)
            if unified_vr.reason != "binary_absent":
                installed_info["unified"] = unified_vr.to_dict()

            checks = self.installer.verify_installed(
                selected_version,
                platform_name=platform_name,
                targets=NATIVE_TARGETS,
            )
            installed_info["targets"] = {k: v.to_dict() for k, v in checks.items()}
            legacy_verified = bool(checks) and all(v.verified for v in checks.values())

            if unified_vr.tampered:
                installed_info["verified"] = False
                installed_info["binary_mode"] = "unified"
            elif unified_verified:
                installed_info["verified"] = True
                installed_info["binary_mode"] = "unified"
            elif legacy_verified:
                installed_info["verified"] = True
                installed_info["binary_mode"] = "legacy"
            else:
                installed_info["verified"] = False
                installed_info["binary_mode"] = "none"

        verdict_info: dict[str, Any] | None = None
        if self.verdict_path.is_file():
            loaded = self.gate.load_and_verify_verdict_receipt(self.verdict_path)
            summary = loaded.get("summary") if isinstance(loaded.get("summary"), dict) else {}
            verdict_info = {
                "path": str(self.verdict_path),
                "ok": bool(loaded.get("ok")),
                "promoted": bool(loaded.get("promoted")),
                "reason": str(loaded.get("reason", "")),
                "receipt_sha256": str(loaded.get("receipt_sha256", "")),
                "release_tag": summary.get("release_tag"),
                "commit_sha": summary.get("commit_sha"),
                "evaluated_utc": summary.get("evaluated_utc"),
            }

        hooks_info = (
            detect_hooks_mode(hooks_json_path) if hooks_json_path is not None else None
        )

        dispatch_status = self.auto_dispatch_status(version=version)
        ledger_summary = summarize_native_ledger(self.repo_root, ledger_path=self.ledger_path)
        self._emit_manager_decision_effect(
            action="status",
            subject=platform_name,
            effective=bool(dispatch_status["verified_binary_ready"]),
            before="status_requested",
            after=(
                f"status_collected:mode={installed_info['binary_mode']}"
                f":ready={dispatch_status['verified_binary_ready']}"
            ),
            receipt_id=f"status:{platform_name}:{installed_info['binary_mode']}",
            extra_detail={
                "binary_mode": installed_info["binary_mode"],
                "installed_verified": bool(installed_info["verified"]),
                "verified_binary_ready": bool(dispatch_status["verified_binary_ready"]),
            },
        )

        return {
            "schema_version": SCHEMA_VERSION,
            "repo_root": str(self.repo_root),
            "platform": platform_name,
            "install_root": str(self.install_root),
            "installed": installed_info,
            "default_on_dispatch": dispatch_status,
            "breaker": self.breaker.snapshot(),
            "hooks": hooks_info,
            "verdict": verdict_info,
            "ledger": ledger_summary,
        }

    def detect_hooks_drift(
        self,
        hooks_json_path: Path | str,
        *,
        expected_mode: str = "native_direct",
        expected_events: Sequence[str] | None = None,
        target: str = "hooks",
    ) -> dict[str, Any]:
        """Detect drift away from *expected_mode* in ``hooks.json`` deterministically."""
        target_path = Path(hooks_json_path)
        drift_types: list[str] = []
        missing_events: list[str] = []
        hooks_info: dict[str, Any] | None = None
        actual_mode = "unknown"

        cb_state = self.breaker.get_state(target)
        if cb_state.state == CircuitState.OPEN:
            drift_types.append("stale_cutover_state")

        if not target_path.is_file():
            drift_types.append("missing_file")
            reason = "hooks_json_missing"
        else:
            try:
                raw_data = json.loads(target_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                raw_data = None
                drift_types.append("malformed_json")
                reason = "hooks_json_malformed"
            else:
                if not isinstance(raw_data, dict):
                    drift_types.append("malformed_json")
                    reason = "hooks_json_malformed"
                elif not isinstance(raw_data.get("hooks"), dict) and not any(
                    isinstance(v, dict) for v in raw_data.values()
                ):
                    drift_types.append("malformed_json")
                    reason = "hooks_json_malformed"
                else:
                    hooks_info = detect_hooks_mode(target_path)
                    actual_mode = str(hooks_info.get("mode") or "unknown")
                    if actual_mode != expected_mode:
                        if actual_mode in ("python_fallback", "legacy_direct") or int(
                            hooks_info.get("legacy_direct_count", 0)
                        ) > 0:
                            drift_types.append("reverted_command")
                        else:
                            drift_types.append("mode_drift")
                    if expected_events:
                        nested = raw_data.get("hooks")
                        present = nested if isinstance(nested, dict) else raw_data
                        for ev in expected_events:
                            ev_name = str(ev)
                            if ev_name not in present or not present.get(ev_name):
                                missing_events.append(ev_name)
                        if missing_events:
                            drift_types.append("missing_entries")
                    reason = "aligned" if not drift_types else ",".join(drift_types)

        drifted = bool(drift_types)
        receipt_body = {
            "expected_mode": expected_mode,
            "actual_mode": actual_mode,
            "drifted": drifted,
            "drift_types": drift_types,
            "missing_events": missing_events,
            "breaker_state": cb_state.state.value,
            "reason": reason,
        }
        receipt_sha256 = hashlib.sha256(
            json.dumps(receipt_body, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        return {
            "ok": not drifted,
            "drifted": drifted,
            "expected_mode": expected_mode,
            "actual_mode": actual_mode,
            "drift_types": drift_types,
            "missing_events": missing_events,
            "reason": reason,
            "hooks_info": hooks_info,
            "breaker_state": cb_state.state.value,
            "receipt_sha256": receipt_sha256,
        }

    def diagnose_hooks_drift_3gear(
        self,
        hooks_json_path: Path | str,
        *,
        expected_mode: str = "native_direct",
        expected_events: Sequence[str] | None = None,
        target: str = "hooks",
        s1_jev_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        s2_reasoner_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run 3-gear SmartScript drift diagnosis offline-safely.

        - Gear S0: deterministic drift diff + ``OracleCutoverGate.diagnose_drift_gate``.
        - Gear S1: Jev 1.16.0 calibrated gating interface (injected or offline skip).
        - Gear S2: DeepSeek V4.1-1214:floor reasoning/healing hook (injected or offline skip).
        """
        s0_drift = self.detect_hooks_drift(
            hooks_json_path,
            expected_mode=expected_mode,
            expected_events=expected_events,
            target=target,
        )
        cb_dict = self.breaker.get_state(target).to_dict()
        s0_gate = self.gate.diagnose_drift_gate(
            s0_drift, target=target, breaker_state=cb_dict
        )
        s0 = {"gear": "S0", "drift": s0_drift, "gate": s0_gate}

        if s1_jev_fn is not None:
            raw_s1 = dict(s1_jev_fn(s0))
            s1: dict[str, Any] = {
                "gear": "S1",
                "provider": str(raw_s1.get("provider") or "jev-1.16.0"),
                "status": str(raw_s1.get("status") or "evaluated"),
                "calibrated_decision": str(
                    raw_s1.get("decision") or s0_gate["decision"]
                ),
                "confidence": float(raw_s1.get("confidence", 0.0)),
                "reason": str(raw_s1.get("reason") or "ok"),
            }
        else:
            s1 = {
                "gear": "S1",
                "provider": "jev-1.16.0",
                "status": "skipped_offline",
                "calibrated_decision": s0_gate["decision"],
                "confidence": None,
                "reason": "hosted_jev_unavailable_offline",
            }

        if s0_drift["drifted"] and s2_reasoner_fn is not None:
            raw_s2 = dict(s2_reasoner_fn({"s0": s0, "s1": s1}))
            s2: dict[str, Any] = {
                "gear": "S2",
                "model": str(raw_s2.get("model") or "deepseek-v4.1-flash-1214:floor"),
                "status": str(raw_s2.get("status") or "evaluated"),
                "recommended_action": str(
                    raw_s2.get("recommended_action") or "self_heal_to_native_direct"
                ),
                "reason": str(raw_s2.get("reason") or "ok"),
            }
        else:
            s2 = {
                "gear": "S2",
                "model": "deepseek-v4.1-flash-1214:floor",
                "status": "skipped_offline" if s0_drift["drifted"] else "not_needed",
                "recommended_action": (
                    "self_heal_to_native_direct" if s0_drift["drifted"] else "noop"
                ),
                "reason": (
                    "reasoner_not_configured_offline"
                    if s0_drift["drifted"]
                    else "no_drift_detected"
                ),
            }

        if not s0_drift["drifted"]:
            overall_action = "noop_healthy"
        elif s0_gate["backpressure_active"]:
            overall_action = "defer_backpressure"
        elif s1["calibrated_decision"] == "escalate_malformed":
            overall_action = "escalate_malformed"
        else:
            overall_action = str(s2["recommended_action"] or "self_heal_to_native_direct")

        body = {
            "drifted": bool(s0_drift["drifted"]),
            "overall_action": overall_action,
            "s0_receipt_sha256": s0_drift["receipt_sha256"],
            "s0_gate_sha256": s0_gate["receipt_sha256"],
            "s1_status": s1["status"],
            "s2_status": s2["status"],
        }
        receipt_sha256 = hashlib.sha256(
            json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return {
            "drifted": bool(s0_drift["drifted"]),
            "overall_action": overall_action,
            "s0": s0,
            "s1": s1,
            "s2": s2,
            "receipt_sha256": receipt_sha256,
        }

    def self_heal_hooks_to_native_direct(
        self,
        hooks_json_path: Path | str,
        *,
        native_hooks_exe: Path | str | None = None,
        expected_events: Sequence[str] | None = None,
        template_path: Path | str | None = None,
        backup_path: Path | str | None = None,
        target: str = "hooks",
        s1_jev_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        s2_reasoner_fn: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Atomically self-heal drifted ``hooks.json`` back to ``native_direct``."""
        diagnosis = self.diagnose_hooks_drift_3gear(
            hooks_json_path,
            expected_mode="native_direct",
            expected_events=expected_events,
            target=target,
            s1_jev_fn=s1_jev_fn,
            s2_reasoner_fn=s2_reasoner_fn,
        )
        drift = diagnosis["s0"]["drift"]
        if not drift["drifted"]:
            return {
                "ok": True,
                "healed": False,
                "action": "noop_healthy",
                "mode": "native_direct",
                "backpressure_active": False,
                "drift": drift,
                "diagnosis": diagnosis,
                "rewrite": None,
                "breaker_transition": None,
                "receipt_sha256": diagnosis["receipt_sha256"],
            }

        cb_state = self.breaker.get_state(target)
        if cb_state.state == CircuitState.OPEN and not self.breaker.allow_native(target):
            return {
                "ok": False,
                "healed": False,
                "action": "deferred_breaker_open",
                "mode": drift["actual_mode"],
                "backpressure_active": True,
                "drift": drift,
                "diagnosis": diagnosis,
                "rewrite": None,
                "breaker_transition": {
                    "state": cb_state.state.value,
                    "failure_count": cb_state.failure_count,
                    "backpressure_active": True,
                },
                "receipt_sha256": diagnosis["receipt_sha256"],
            }

        rewrite_dict = self._rewrite_safe(
            hooks_json_path,
            mode="native_direct",
            native_hooks_exe=native_hooks_exe,
            template_path=template_path,
            backup_path=backup_path,
        )
        heal_ok = bool(rewrite_dict is not None and rewrite_dict.get("ok") is not False)
        heal_reason = (
            "self_healed_to_native_direct"
            if heal_ok
            else str(
                (rewrite_dict or {}).get("reason") or "self_heal_rewrite_failed"
            )
        )
        breaker_tx = self.breaker.record_drift_heal_transition(
            target, healed=heal_ok, reason=heal_reason
        )
        self._emit_manager_decision_effect(
            action="self_heal_hooks_to_native_direct",
            subject=target,
            effective=heal_ok,
            before=str(drift["actual_mode"]),
            after="native_direct" if heal_ok else f"heal_failed:{heal_reason}",
            receipt_id=str(diagnosis["receipt_sha256"])[:16],
            extra_detail={
                "reason": heal_reason,
                "backpressure_active": bool(breaker_tx.get("backpressure_active")),
            },
        )
        return {
            "ok": heal_ok,
            "healed": heal_ok,
            "action": "healed_to_native_direct" if heal_ok else "heal_failed",
            "mode": "native_direct" if heal_ok else drift["actual_mode"],
            "backpressure_active": bool(breaker_tx.get("backpressure_active")),
            "drift": drift,
            "diagnosis": diagnosis,
            "rewrite": rewrite_dict,
            "breaker_transition": breaker_tx,
            "receipt_sha256": diagnosis["receipt_sha256"],
        }
