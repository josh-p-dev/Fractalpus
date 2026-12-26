"""Default-on SHA-256-verified hot-path dispatcher for unified Blood-native domains.

Pure Python 3.10+ stdlib + internal ``fractalpus.native_cutover.*`` imports only.
Zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hmac
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.installer import NativeBinaryInstaller
from fractalpus.native_cutover.ledger import record_native_invocation
from fractalpus.native_cutover.manifest import (
    NATIVE_TARGETS,
    UNIFIED_BINARY_TARGET,
    UNIFIED_CRATE_DOMAINS,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    OracleCutoverGate,
)

_OPT_OUT_TRUTHY = frozenset({"1", "true", "yes", "on"})
_BENIGN_HOOK_CANARY_PAYLOAD = b'{"tool_name":"Read","tool_input":{"file_path":"README.md"}}\n'


def _reject_json_constant(value: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant rejected: {value!r}")


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_positive_int(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, int):
        return False
    return value > 0


@dataclass(frozen=True)
class DispatchResult:
    """Structured result returned by :meth:`NativeHotPathDispatcher.dispatch`."""

    value: Any
    used_native: bool
    domain: str
    reason: str
    elapsed_ms: float
    binary_path: str | None = None
    binary_sha256: str | None = None
    fallback_used: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Serialize this dispatch result to a JSON-compatible dictionary."""
        return {
            "value": self.value,
            "used_native": self.used_native,
            "domain": self.domain,
            "reason": self.reason,
            "elapsed_ms": round(self.elapsed_ms, 3),
            "binary_path": self.binary_path,
            "binary_sha256": self.binary_sha256,
            "fallback_used": self.fallback_used,
        }


class NativeHotPathDispatcher:
    """Fail-closed default-on dispatcher across all 14 ``UNIFIED_CRATE_DOMAINS``."""

    def __init__(
        self,
        repo_root: Path | str,
        *,
        install_root: Path | str | None = None,
        breaker_path: Path | str | None = None,
        verdict_path: Path | str | None = None,
        ledger_path: Path | str | None = None,
        e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
        timeout_s: float = 5.0,
        require_hook_canary: bool = False,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.ops_dir = self.repo_root / ".ops"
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
        self.timeout_s = float(timeout_s)
        self.require_hook_canary = bool(require_hook_canary)
        self.installer = NativeBinaryInstaller(install_root=self.install_root)
        self.breaker = NativeCircuitBreaker(self.breaker_path)
        self.gate = OracleCutoverGate(
            self.repo_root,
            e_value_threshold=self.e_value_threshold,
        )

    def _validate_verdict_report(
        self,
        *,
        domain: str,
        resolved_target: str,
        actual_sha256: str,
    ) -> tuple[bool, str, bool]:
        """Verify receipt integrity and per-domain oracle report.

        Returns ``(ok, reason, trip_breaker)``.
        """
        receipt_check = self.gate.load_and_verify_verdict_receipt(self.verdict_path)
        if not receipt_check.get("ok"):
            reason = str(receipt_check.get("reason") or "receipt_invalid")
            trip = "hash_mismatch" in reason
            return False, f"verdict_receipt_invalid:{reason}", trip
        if receipt_check.get("promoted") is not True:
            return False, "oracle_verdict_not_promoted", False

        summary = receipt_check.get("summary")
        if not isinstance(summary, Mapping):
            return False, "verdict_summary_missing", False
        targets_map = summary.get("targets")
        if not isinstance(targets_map, Mapping) or not targets_map:
            return False, "oracle_targets_empty", False

        report: Mapping[str, Any] | None = None
        for key in (domain, resolved_target, domain.replace("-", "_")):
            candidate = targets_map.get(key)
            if isinstance(candidate, Mapping):
                report = candidate
                break
        if report is None:
            return False, f"oracle_target_report_missing:{domain}", False

        if report.get("promoted") is not True:
            return False, f"oracle_target_not_promoted:{domain}", False

        raw_e_value = report.get("e_value")
        if not _is_finite_number(raw_e_value):
            return False, f"oracle_e_value_invalid:{domain}", False
        if float(raw_e_value) < self.e_value_threshold:
            return False, f"oracle_e_value_below_threshold:{domain}", False

        raw_parity = report.get("parity_rate")
        if not _is_finite_number(raw_parity) or float(raw_parity) != 1.0:
            return False, f"oracle_parity_not_exact:{domain}", False

        raw_vectors = (
            report.get("vectors_evaluated")
            if report.get("vectors_evaluated") is not None
            else report.get("parity_total")
        )
        if not _is_positive_int(raw_vectors):
            return False, f"oracle_zero_vectors:{domain}", False

        report_sha = str(report.get("binary_sha256") or "").strip().lower()
        if not report_sha:
            return False, f"oracle_binary_hash_missing:{domain}", True
        if not hmac.compare_digest(report_sha, actual_sha256.lower()):
            return False, f"oracle_binary_hash_mismatch:{domain}", True

        return True, "ok", False

    def _run_hook_canary(
        self,
        exe: Path,
        actual_sha256: str,
        *,
        timeout_s: float,
        canary_fn: Callable[[Path], Any] | None = None,
    ) -> tuple[bool, str]:
        if canary_fn is not None:
            try:
                ok = bool(canary_fn(exe))
            except Exception as exc:
                return False, f"hook_canary_error:{exc}"
            return (True, "ok") if ok else (False, "hook_canary_rejected")

        shim_path = self.repo_root / "hooks" / "native_hook_shim.py"
        if not shim_path.is_file():
            return False, "hook_canary_shim_missing"

        cmd = [
            sys.executable,
            "-I",
            "-S",
            "-B",
            str(shim_path),
            "safety",
            "--native-bin",
            str(exe),
            "--expected-sha256",
            actual_sha256,
            "--breaker-path",
            str(self.breaker_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=_BENIGN_HOOK_CANARY_PAYLOAD,
                capture_output=True,
                timeout=timeout_s,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return False, "hook_canary_timeout"
        except OSError as exc:
            return False, f"hook_canary_os_error:{exc}"

        if proc.returncode != 0:
            return False, f"hook_canary_nonzero_exit:{proc.returncode}"
        return True, "ok"

    def _run_fallback(
        self,
        *,
        domain: str,
        reason: str,
        fallback_fn: Callable[[], Any],
        t0: float,
        binary_path: str | None = None,
        binary_sha256: str = "",
        python_baseline_ms: float | None = None,
        trip_breaker: bool = False,
        record_cb_failure: bool = False,
        probe_acquired: bool = False,
    ) -> DispatchResult:
        if trip_breaker:
            self.breaker.trip_open(domain, reason)
        elif record_cb_failure or probe_acquired:
            self.breaker.record_failure(domain, reason)

        value = fallback_fn()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        record_native_invocation(
            self.repo_root,
            target=domain,
            phase="runtime",
            used_native=False,
            elapsed_ms=elapsed_ms,
            python_baseline_ms=python_baseline_ms,
            binary_sha256=binary_sha256,
            fallback_reason=reason,
            ledger_path=self.ledger_path,
        )
        return DispatchResult(
            value=value,
            used_native=False,
            domain=domain,
            reason=reason,
            elapsed_ms=elapsed_ms,
            binary_path=binary_path,
            binary_sha256=binary_sha256 or None,
            fallback_used=True,
        )

    def dispatch(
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
    ) -> DispatchResult:
        """Execute a hot-path call against verified native Blood with fail-closed fallback."""
        if not isinstance(domain, str) or domain not in UNIFIED_CRATE_DOMAINS:
            raise ValueError(
                f"Unsupported native domain {domain!r}; expected one of {UNIFIED_CRATE_DOMAINS}"
            )

        t0 = time.perf_counter()
        effective_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        effective_canary = (
            self.require_hook_canary
            if require_hook_canary is None
            else bool(require_hook_canary)
        )

        # Gate 1: explicit environment opt-out
        env_opt_out = os.environ.get("FRACTALPUS_DISABLE_NATIVE_BLOOD", "").strip().lower()
        if env_opt_out in _OPT_OUT_TRUTHY:
            return self._run_fallback(
                domain=domain,
                reason="env_opt_out",
                fallback_fn=fallback_fn,
                t0=t0,
                python_baseline_ms=python_baseline_ms,
            )

        # Gate 2: shared circuit breaker
        if not self.breaker.allow_native(domain):
            breaker_state = self.breaker.get_state(domain)
            return self._run_fallback(
                domain=domain,
                reason=f"circuit_breaker_{breaker_state.state.value.lower()}",
                fallback_fn=fallback_fn,
                t0=t0,
                python_baseline_ms=python_baseline_ms,
            )
        probe_acquired = self.breaker.get_state(domain).state == CircuitState.HALF_OPEN

        # Gate 3: SHA-256-verified unified "native" binary, falling back to legacy M3 target
        exe, vr = self.installer.resolve_verified_binary(
            UNIFIED_BINARY_TARGET,
            version=version,
        )
        resolved_target = UNIFIED_BINARY_TARGET
        if exe is None or not vr.verified:
            if vr.tampered:
                return self._run_fallback(
                    domain=domain,
                    reason=f"tampered:{vr.reason}",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=vr.binary_path,
                    binary_sha256=vr.actual_sha256 or "",
                    python_baseline_ms=python_baseline_ms,
                    trip_breaker=True,
                )
            legacy_target = domain.replace("-", "_")
            if legacy_target in NATIVE_TARGETS:
                exe, vr = self.installer.resolve_verified_binary(
                    legacy_target,
                    version=version,
                )
                resolved_target = legacy_target
                if exe is None or not vr.verified:
                    return self._run_fallback(
                        domain=domain,
                        reason=(
                            f"tampered:{vr.reason}"
                            if vr.tampered
                            else f"binary_unavailable:{vr.reason}"
                        ),
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=vr.binary_path,
                        binary_sha256=vr.actual_sha256 or "",
                        python_baseline_ms=python_baseline_ms,
                        trip_breaker=vr.tampered,
                        probe_acquired=probe_acquired,
                    )
            else:
                return self._run_fallback(
                    domain=domain,
                    reason=f"binary_unavailable:{vr.reason}",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=vr.binary_path,
                    binary_sha256=vr.actual_sha256 or "",
                    python_baseline_ms=python_baseline_ms,
                    probe_acquired=probe_acquired,
                )

        actual_sha256 = (vr.actual_sha256 or "").strip().lower()

        # Gate 4: NativeParetoOracle verdict receipt verification
        verdict_ok, verdict_reason, verdict_trip = self._validate_verdict_report(
            domain=domain,
            resolved_target=resolved_target,
            actual_sha256=actual_sha256,
        )
        if not verdict_ok:
            return self._run_fallback(
                domain=domain,
                reason=verdict_reason,
                fallback_fn=fallback_fn,
                t0=t0,
                binary_path=str(exe),
                binary_sha256=actual_sha256,
                python_baseline_ms=python_baseline_ms,
                trip_breaker=verdict_trip,
                probe_acquired=probe_acquired,
            )

        # Gate 5: optional benign hook canary
        if domain == "hooks" and effective_canary:
            canary_ok, canary_reason = self._run_hook_canary(
                exe,
                actual_sha256,
                timeout_s=effective_timeout,
                canary_fn=canary_fn,
            )
            if not canary_ok:
                return self._run_fallback(
                    domain=domain,
                    reason=canary_reason,
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    python_baseline_ms=python_baseline_ms,
                    record_cb_failure=True,
                    probe_acquired=probe_acquired,
                )

        # Execute verified native binary
        argv = [str(exe), *(str(arg) for arg in subcommand_argv)]
        try:
            proc = subprocess.run(
                argv,
                input=stdin_bytes,
                capture_output=True,
                timeout=effective_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return self._run_fallback(
                domain=domain,
                reason="native_timeout",
                fallback_fn=fallback_fn,
                t0=t0,
                binary_path=str(exe),
                binary_sha256=actual_sha256,
                python_baseline_ms=python_baseline_ms,
                record_cb_failure=True,
                probe_acquired=probe_acquired,
            )
        except OSError as exc:
            return self._run_fallback(
                domain=domain,
                reason=f"native_os_error:{exc}",
                fallback_fn=fallback_fn,
                t0=t0,
                binary_path=str(exe),
                binary_sha256=actual_sha256,
                python_baseline_ms=python_baseline_ms,
                record_cb_failure=True,
                probe_acquired=probe_acquired,
            )

        if proc.returncode != 0:
            return self._run_fallback(
                domain=domain,
                reason=f"native_nonzero_exit:{proc.returncode}",
                fallback_fn=fallback_fn,
                t0=t0,
                binary_path=str(exe),
                binary_sha256=actual_sha256,
                python_baseline_ms=python_baseline_ms,
                record_cb_failure=True,
                probe_acquired=probe_acquired,
            )

        try:
            stdout_text = proc.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            return self._run_fallback(
                domain=domain,
                reason=f"native_invalid_utf8:{exc}",
                fallback_fn=fallback_fn,
                t0=t0,
                binary_path=str(exe),
                binary_sha256=actual_sha256,
                python_baseline_ms=python_baseline_ms,
                record_cb_failure=True,
                probe_acquired=probe_acquired,
            )

        if parse_json and stdout_text.strip():
            try:
                parsed_value: Any = json.loads(
                    stdout_text,
                    parse_constant=_reject_json_constant,
                )
            except (json.JSONDecodeError, ValueError) as exc:
                return self._run_fallback(
                    domain=domain,
                    reason=f"native_invalid_json:{exc}",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    python_baseline_ms=python_baseline_ms,
                    record_cb_failure=True,
                    probe_acquired=probe_acquired,
                )
        else:
            parsed_value = stdout_text

        self.breaker.record_success(domain)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        record_native_invocation(
            self.repo_root,
            target=domain,
            phase="runtime",
            used_native=True,
            elapsed_ms=elapsed_ms,
            python_baseline_ms=python_baseline_ms,
            binary_sha256=actual_sha256,
            ledger_path=self.ledger_path,
        )
        return DispatchResult(
            value=parsed_value,
            used_native=True,
            domain=domain,
            reason="ok",
            elapsed_ms=elapsed_ms,
            binary_path=str(exe),
            binary_sha256=actual_sha256,
            fallback_used=False,
        )
