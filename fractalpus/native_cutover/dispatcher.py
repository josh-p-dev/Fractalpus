"""Default-on SHA-256-verified hot-path dispatcher for unified Blood-native domains.

Pure Python 3.10+ stdlib + internal ``fractalpus.native_cutover.*`` imports only.
Zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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
    build_domain_argv,
    validate_oracle_target_report,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    OracleCutoverGate,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_OPT_OUT_TRUTHY = frozenset({"1", "true", "yes", "on"})
_BENIGN_HOOK_CANARY_PAYLOAD = b'{"tool_name":"Read","tool_input":{"file_path":"README.md"}}\n'
_CANARY_FALLBACK_MARKERS = (
    "fallback",
    "degraded",
    "circuit",
    "hash_mismatch",
    "sha256_mismatch",
    "tamper",
    "missing",
)


def _reject_json_constant(value: str) -> Any:
    """Reject non-standard JSON constants (NaN, Infinity, -Infinity)."""
    raise ValueError(f"Non-standard JSON constant rejected: {value!r}")


def _has_non_finite_float(value: Any) -> bool:
    """Return True if *value* contains any NaN or infinite float recursively."""
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, Mapping):
        return any(_has_non_finite_float(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite_float(item) for item in value)
    return False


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

        return validate_oracle_target_report(
            targets_map,
            domain=domain,
            actual_sha256=actual_sha256,
            e_value_threshold=self.e_value_threshold,
            resolved_target=resolved_target,
        )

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

        with tempfile.TemporaryDirectory() as tmpdir:
            canary_ledger_path = Path(tmpdir) / "canary_ledger.jsonl"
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
                "--ledger-path",
                str(canary_ledger_path),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    input=_BENIGN_HOOK_CANARY_PAYLOAD,
                    capture_output=True,
                    timeout=timeout_s,
                    check=False,
                    cwd=str(self.repo_root),
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired:
                return False, "hook_canary_timeout"
            except OSError as exc:
                return False, f"hook_canary_os_error:{exc}"

            if proc.returncode != 0:
                return False, f"hook_canary_nonzero_exit:{proc.returncode}"

            try:
                stdout_text = proc.stdout.decode("utf-8")
            except UnicodeDecodeError as exc:
                return False, f"hook_canary_invalid_utf8:{exc}"

            try:
                payload = json.loads(
                    stdout_text,
                    parse_constant=_reject_json_constant,
                )
            except (json.JSONDecodeError, ValueError) as exc:
                return False, f"hook_canary_invalid_json:{exc}"

            if not isinstance(payload, dict):
                return False, "hook_canary_non_object_json"

            top_decision = payload.get("decision")
            hso = payload.get("hookSpecificOutput")
            nested_decision = (
                hso.get("permissionDecision") if isinstance(hso, Mapping) else None
            )
            for dec in (top_decision, nested_decision):
                if isinstance(dec, str) and dec.strip().lower() in ("deny", "block"):
                    return False, f"hook_canary_denied:{dec.strip().lower()}"

            stderr_text = proc.stderr.decode("utf-8", errors="replace").lower()
            for marker in _CANARY_FALLBACK_MARKERS:
                if marker in stderr_text:
                    return False, f"hook_canary_fallback_marker:{marker}"

            if not canary_ledger_path.is_file():
                return False, "canary_fallback_to_python"

            has_effective_native = False
            has_degraded = False
            try:
                ledger_lines = canary_ledger_path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError):
                return False, "canary_fallback_to_python"

            for line in ledger_lines:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    record = json.loads(stripped, parse_constant=_reject_json_constant)
                except (json.JSONDecodeError, ValueError):
                    return False, "canary_fallback_to_python"
                if not isinstance(record, Mapping):
                    return False, "canary_fallback_to_python"
                stage = record.get("stage")
                if stage == "degraded":
                    has_degraded = True
                provenance = record.get("provenance")
                if (
                    stage == "effective"
                    and isinstance(provenance, Mapping)
                    and provenance.get("used_native") is True
                ):
                    has_effective_native = True

            if has_degraded or not has_effective_native:
                return False, "canary_fallback_to_python"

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
        breaker_allowed = False
        probe_acquired = False
        probe_completed = False

        try:
            breaker_allowed = self.breaker.allow_native(domain)
            if not breaker_allowed:
                breaker_state = self.breaker.get_state(domain)
                res = self._run_fallback(
                    domain=domain,
                    reason=f"circuit_breaker_{breaker_state.state.value.lower()}",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    python_baseline_ms=python_baseline_ms,
                )
                probe_completed = True
                return res
            probe_acquired = self.breaker.get_state(domain).state == CircuitState.HALF_OPEN

            # Gate 3: SHA-256-verified unified "native" binary, falling back to legacy M3 target
            exe, vr = self.installer.resolve_verified_binary(
                UNIFIED_BINARY_TARGET,
                version=version,
            )
            resolved_target = UNIFIED_BINARY_TARGET
            if exe is None or not vr.verified:
                if vr.tampered:
                    res = self._run_fallback(
                        domain=domain,
                        reason=f"tampered:{vr.reason}",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=vr.binary_path,
                        binary_sha256=vr.actual_sha256 or "",
                        python_baseline_ms=python_baseline_ms,
                        trip_breaker=True,
                    )
                    probe_completed = True
                    return res
                legacy_target = domain.replace("-", "_")
                if legacy_target in NATIVE_TARGETS:
                    exe, vr = self.installer.resolve_verified_binary(
                        legacy_target,
                        version=version,
                    )
                    resolved_target = legacy_target
                    if exe is None or not vr.verified:
                        res = self._run_fallback(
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
                        probe_completed = True
                        return res
                else:
                    res = self._run_fallback(
                        domain=domain,
                        reason=f"binary_unavailable:{vr.reason}",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=vr.binary_path,
                        binary_sha256=vr.actual_sha256 or "",
                        python_baseline_ms=python_baseline_ms,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res

            actual_sha256 = (vr.actual_sha256 or "").strip().lower()

            # Gate 4: NativeParetoOracle verdict receipt verification
            verdict_ok, verdict_reason, verdict_trip = self._validate_verdict_report(
                domain=domain,
                resolved_target=resolved_target,
                actual_sha256=actual_sha256,
            )
            if not verdict_ok:
                res = self._run_fallback(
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
                probe_completed = True
                return res

            # Gate 5: optional benign hook canary
            if domain == "hooks" and effective_canary:
                canary_ok, canary_reason = self._run_hook_canary(
                    exe,
                    actual_sha256,
                    timeout_s=effective_timeout,
                    canary_fn=canary_fn,
                )
                if not canary_ok:
                    res = self._run_fallback(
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
                    probe_completed = True
                    return res

            # Execute verified native binary
            try:
                argv = build_domain_argv(exe, domain, subcommand_argv)
            except ValueError as exc:
                res = self._run_fallback(
                    domain=domain,
                    reason=str(exc),
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    python_baseline_ms=python_baseline_ms,
                    record_cb_failure=False,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return res

            try:
                proc = subprocess.run(
                    argv,
                    input=stdin_bytes,
                    capture_output=True,
                    timeout=effective_timeout,
                    check=False,
                    cwd=str(self.repo_root),
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired:
                res = self._run_fallback(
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
                probe_completed = True
                return res
            except OSError as exc:
                res = self._run_fallback(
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
                probe_completed = True
                return res

            if proc.returncode != 0:
                res = self._run_fallback(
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
                probe_completed = True
                return res

            try:
                stdout_text = proc.stdout.decode("utf-8")
            except UnicodeDecodeError as exc:
                res = self._run_fallback(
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
                probe_completed = True
                return res

            if not stdout_text.strip():
                res = self._run_fallback(
                    domain=domain,
                    reason="native_empty_stdout",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    python_baseline_ms=python_baseline_ms,
                    record_cb_failure=True,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return res

            if parse_json:
                try:
                    parsed_value: Any = json.loads(
                        stdout_text,
                        parse_constant=_reject_json_constant,
                    )
                except (json.JSONDecodeError, ValueError) as exc:
                    res = self._run_fallback(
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
                    probe_completed = True
                    return res

                if not isinstance(parsed_value, dict):
                    res = self._run_fallback(
                        domain=domain,
                        reason="native_non_object_json",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=str(exe),
                        binary_sha256=actual_sha256,
                        python_baseline_ms=python_baseline_ms,
                        record_cb_failure=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res

                if _has_non_finite_float(parsed_value):
                    res = self._run_fallback(
                        domain=domain,
                        reason="native_non_finite_float",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=str(exe),
                        binary_sha256=actual_sha256,
                        python_baseline_ms=python_baseline_ms,
                        record_cb_failure=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res

                if not parsed_value and domain != "hooks":
                    res = self._run_fallback(
                        domain=domain,
                        reason="native_empty_json_object",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=str(exe),
                        binary_sha256=actual_sha256,
                        python_baseline_ms=python_baseline_ms,
                        record_cb_failure=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res

                if parsed_value.get("ok") is False or (
                    "error" in parsed_value and bool(parsed_value.get("error"))
                ):
                    res = self._run_fallback(
                        domain=domain,
                        reason="native_error_envelope",
                        fallback_fn=fallback_fn,
                        t0=t0,
                        binary_path=str(exe),
                        binary_sha256=actual_sha256,
                        python_baseline_ms=python_baseline_ms,
                        record_cb_failure=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res
            else:
                parsed_value = stdout_text

            self.breaker.record_success(domain)
            probe_completed = True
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
        finally:
            if (probe_acquired or breaker_allowed) and not probe_completed:
                try:
                    st = self.breaker.get_state(domain)
                    if st.state == CircuitState.HALF_OPEN and st.probe_in_flight:
                        self.breaker.record_failure(domain, "exception:incomplete_probe")
                except Exception:
                    pass
