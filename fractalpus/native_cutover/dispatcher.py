"""Default-on SHA-256-verified hot-path dispatcher for unified Blood-native domains.

Pure Python 3.10+ stdlib + internal ``fractalpus.native_cutover.*`` imports only.
Zero hardcoded usernames or machine-local paths.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import importlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
import uuid

from fractalpus.native_cutover.circuit_breaker import (
    CircuitState,
    NativeCircuitBreaker,
)
from fractalpus.native_cutover.installer import NativeBinaryInstaller
from fractalpus.native_cutover.ledger import DEFAULT_PYTHON_BASELINE_MS
from fractalpus.native_cutover.manifest import (
    MAIN_RELEASE_SHA256SUMS_FILENAME,
    NATIVE_TARGETS,
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    UNIFIED_CRATE_DOMAINS,
    UNIFIED_MANIFEST_FILENAME,
    BinaryVerificationResult,
    build_domain_argv,
    is_unified_native_binary,
    validate_oracle_target_report,
    verify_binary_sha256,
)
from fractalpus.native_cutover.oracle_gate import (
    DEFAULT_E_VALUE_THRESHOLD,
    OracleCutoverGate,
)
from fractalpus.native_cutover.policy import (
    NATIVE_BIN_ENV,
    classify_native_dispatch_effect,
    classify_native_process_outcome,
    compute_binary_sha256_safe,
    evaluate_native_dispatch_gate,
    is_native_blood_disabled,
    normalize_bus_route_stdin_payload,
    redact_bucket_a_stderr,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_PROVENANCE_LIVE = "live_execution"
_ORGAN_ID = "fractalpus.native_cutover.dispatcher"
_SURFACE = "bus_pre_dispatch"
_EVENT = "native_hot_path_dispatch_verified"
_CONSUMER_ID = "native_cutover.manager_dispatch_consumer"
_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.dispatch_hot_path"
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def _emit_dispatcher_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        eff_ops: Path | str | None = None
    elif ops_dir is not None and Path(ops_dir).is_dir():
        eff_ops = ops_dir
    else:
        return None
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": _ORGAN_ID,
        "identified_consumer": _CONSUMER_ID,
        "activation_mechanism": _ACTIVATION_MECHANISM,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": _ORGAN_ID,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": _PROVENANCE_LIVE,
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    merged_detail: dict[str, Any] = {
        "surface": _SURFACE,
        "event": _EVENT,
        "action": action,
        **(detail or {}),
    }
    merged_detail.pop("target", None)
    try:
        return record_organ_activation(
            _ORGAN_ID,
            phase=f"native_cutover:{action}",
            invoked=True,
            effective=bool(effective),
            provenance=_PROVENANCE_LIVE,
            decision_contract=contract,
            decision_effect=effect,
            detail=merged_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None
EXTENDED_NATIVE_DOMAINS: tuple[str, ...] = ("lifecycle", "sys-ffi")
SUPPORTED_DISPATCH_DOMAINS: tuple[str, ...] = (*UNIFIED_CRATE_DOMAINS, *EXTENDED_NATIVE_DOMAINS)
_DOMAIN_ALIASES: dict[str, str] = {
    "bus_comms": "bus-comms", "oracle_rsi": "oracle", "oracle-rsi": "oracle",
    "board_ship": "board", "board-ship": "board", "octopus_brain": "octopus-brain",
    "quality_gates": "quality-gates", "wire_mesh": "wire-mesh", "sys_ffi": "sys-ffi",
}
_PLUGIN_ROOT = Path(__file__).resolve().parents[2]
_BENIGN_HOOK_CANARY_PAYLOAD = b'{"tool_name":"Read","tool_input":{"file_path":"README.md"}}\n'


def _normalize_dispatch_domain(domain: str) -> str:
    key = domain.strip().lower() if isinstance(domain, str) else ""
    canonical = _DOMAIN_ALIASES.get(key, key)
    if canonical not in SUPPORTED_DISPATCH_DOMAINS:
        raise ValueError(f"Unsupported native domain {domain!r}; expected one of {SUPPORTED_DISPATCH_DOMAINS}")
    return canonical


def _is_deny_envelope(payload: Any) -> bool:
    if not isinstance(payload, Mapping):
        return False
    hso = payload.get("hookSpecificOutput")
    vals = [payload.get("decision")]
    if isinstance(hso, Mapping):
        vals.extend((hso.get("permissionDecision"), hso.get("decision")))
    return any(str(v or "").strip().lower() in ("deny", "block") for v in vals)


def _unified_binary_names() -> tuple[str, ...]:
    if os.name == "nt":
        return ("fractalpus-native.exe", "fractalpus-native", "fractalpus-native.cmd")
    return ("fractalpus-native", "fractalpus-native.exe")


def emit_native_dispatch_ledger(
    ledger_path: Path,
    *,
    domain: str,
    phase: str = "runtime",
    used_native: bool,
    elapsed_ms: float,
    python_baseline_ms: float | None = None,
    binary_sha256: str = "",
    fallback_reason: str = "",
    stderr_tail: str = "",
    execution_id: str | None = None,
    extra_details: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Append canonical `native_blood.<crate>` events with string provenance `live_execution`."""
    resolved = Path(ledger_path).expanduser().resolve()
    resolved.parent.mkdir(parents=True, exist_ok=True)
    is_native = bool(used_native)
    elapsed_val = float(elapsed_ms)
    norm_key = _NON_ALNUM_RE.sub("_", str(domain).strip().lower()).strip("_") or "native"
    baseline_ms = float(python_baseline_ms if python_baseline_ms is not None else DEFAULT_PYTHON_BASELINE_MS.get(norm_key, 60.0))
    saved_ms = round(max(0.0, baseline_ms - elapsed_val), 3) if is_native else 0.0
    exec_id = execution_id or uuid.uuid4().hex
    cap_id = f"native_blood.{norm_key}"
    now_iso = datetime.now(timezone.utc).isoformat()
    eff_fallback_reason = "" if is_native else (str(fallback_reason or "").strip() or "fallback_to_python")
    safe_stderr_tail = "" if is_native else redact_bucket_a_stderr(stderr_tail)
    base = {
        "target": domain,
        "crate": norm_key,
        "phase": phase,
        "used_native": is_native,
        "engine": "native" if is_native else "python_fallback",
        "execution_mode": "native" if is_native else "python_fallback",
        "fallback_used": not is_native,
        "fallback_reason": eff_fallback_reason,
        "degraded_reason": eff_fallback_reason,
        "stderr_tail": safe_stderr_tail,
        "binary_sha256": str(binary_sha256 or ""),
    }
    outcome = {**base, "python_baseline_ms": round(baseline_ms, 3), "saved_ms": saved_ms}
    if is_native:
        outcome["native_ms"] = round(elapsed_val, 3)
    else:
        outcome["elapsed_ms"] = round(elapsed_val, 3)
        outcome["fallback_reason"] = eff_fallback_reason
        outcome["degraded_reason"] = eff_fallback_reason
        outcome["stderr_tail"] = safe_stderr_tail
    if extra_details:
        outcome.update(dict(extra_details))
    outcome["used_native"] = is_native
    if not is_native:
        outcome["stderr_tail"] = redact_bucket_a_stderr(outcome.get("stderr_tail", safe_stderr_tail))

    def _rec(eid: str, pid: str | None, stg: str, det: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema_version": "1.0", "event_id": eid, "execution_id": exec_id, "parent_event_id": pid,
            "capability_id": cap_id, "kind": "native_blood", "stage": stg, "state": stg,
            "used_native": is_native, "provenance": _PROVENANCE_LIVE, "timestamp": now_iso,
            "timestamp_utc": now_iso, "detail": dict(det), "details": dict(det), "metadata": dict(det),
        }

    e1_id = f"evt_{uuid.uuid4().hex[:16]}"
    evt1 = _rec(e1_id, None, "invoked", base)
    evt2 = _rec(f"evt_{uuid.uuid4().hex[:16]}", e1_id, "effective" if is_native else "degraded", outcome)
    fd = os.open(str(resolved), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, (json.dumps(evt1, sort_keys=True) + "\n" + json.dumps(evt2, sort_keys=True) + "\n").encode("utf-8"))
    finally:
        os.close(fd)
    cap_mod = sys.modules.get("fractalpus.capability_discovery")
    if cap_mod is None:
        try:
            cap_mod = importlib.import_module("fractalpus.capability_discovery")
        except ImportError:
            cap_mod = None
    cache = getattr(cap_mod, "_LEDGER_CACHE", None) if cap_mod is not None else None
    if isinstance(cache, dict):
        cache.pop(str(resolved), None)
    return {"execution_id": exec_id, "capability_id": cap_id, "used_native": is_native, "ledger_path": str(resolved), "events": [evt1, evt2]}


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
    stderr_tail: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize this dispatch result to a JSON-compatible dictionary."""
        return {
            "value": self.value,
            "used_native": self.used_native,
            "execution_mode": "native" if self.used_native else "python_fallback",
            "domain": self.domain,
            "reason": self.reason,
            "fallback_reason": "" if self.used_native else self.reason,
            "stderr_tail": "" if self.used_native else self.stderr_tail,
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
        self.timeout_s = float(timeout_s)
        self.require_hook_canary = bool(require_hook_canary)
        self.search_path = (
            (not self._explicit_install_root) if search_path is None else bool(search_path)
        )
        self.require_verdict = bool(require_verdict)
        self.installer = NativeBinaryInstaller(install_root=self.install_root)
        self.breaker = NativeCircuitBreaker(self.breaker_path)
        self.gate = OracleCutoverGate(
            self.repo_root,
            e_value_threshold=self.e_value_threshold,
        )

    def is_env_opted_out(self) -> bool:
        return is_native_blood_disabled()

    def _has_unsupported_default_on_status_opts(self, subcommand_argv: Sequence[str]) -> bool:
        for idx, raw in enumerate(subcommand_argv):
            tok = str(raw).strip()
            if tok == "--shifts-dir" or tok.startswith("--shifts-dir="):
                return True
            if tok == "--repo" and idx + 1 < len(subcommand_argv):
                if Path(str(subcommand_argv[idx + 1])).resolve() != self.repo_root:
                    return True
            elif tok.startswith("--repo="):
                if Path(tok.split("=", 1)[1]).resolve() != self.repo_root:
                    return True
        return False

    def _verify_candidate_binary(self, candidate: Path) -> BinaryVerificationResult:
        parent = candidate.parent
        primary = parent / SHA256SUMS_FILENAME
        fallback = parent / MAIN_RELEASE_SHA256SUMS_FILENAME
        manifest_path = parent / UNIFIED_MANIFEST_FILENAME
        if not primary.is_file() and not fallback.is_file() and not manifest_path.is_file():
            return BinaryVerificationResult(
                verified=False, tampered=False, target=UNIFIED_BINARY_TARGET,
                platform=None, asset_name=candidate.name, binary_path=str(candidate),
                expected_sha256=None, actual_sha256=None, reason="sha256sums_missing",
            )
        return verify_binary_sha256(
            candidate,
            sha256sums_path=primary,
            fallback_sha256sums_path=fallback,
            manifest_path=manifest_path if manifest_path.is_file() else None,
            asset_name=candidate.name,
            target=UNIFIED_BINARY_TARGET,
        )

    def resolve_verified_unified_binary(
        self, *, version: str | None = None
    ) -> tuple[Path | None, BinaryVerificationResult, str]:
        """Resolve a SHA-256-verified unified binary from env override, install_root, staged dirs, or PATH."""
        if version is None:
            env_bin = os.environ.get(NATIVE_BIN_ENV, "").strip()
            if env_bin:
                env_path = Path(env_bin).expanduser()
                if env_path.is_file():
                    env_vr = self._verify_candidate_binary(env_path)
                    if env_vr.verified:
                        return env_path, env_vr, "env_override"
                    return None, env_vr, "env_override"
        exe, vr = self.installer.resolve_verified_binary(UNIFIED_BINARY_TARGET, version=version)
        if (exe is not None and vr.verified) or vr.tampered or version is not None:
            return exe, vr, "install_root"

        names = _unified_binary_names()
        candidates: list[tuple[Path, str]] = []
        staged_dirs = [
            (self.install_root, "install_root_direct"),
            (self.repo_root / ".ops" / "native_bin", "repo_staged"),
            (self.repo_root / ".ops" / "native", "repo_staged"),
        ]
        if self.search_path:
            staged_dirs.extend([
                (_PLUGIN_ROOT / ".ops" / "native_bin", "plugin_staged"),
                (_PLUGIN_ROOT / ".ops" / "native", "plugin_staged"),
                (_PLUGIN_ROOT / "bin", "plugin_staged"),
            ])
        for directory, source in staged_dirs:
            if directory.is_dir():
                candidates.extend((directory / name, source) for name in names)
        if self.search_path:
            for name in names:
                hit = shutil.which(name)
                if hit:
                    candidates.append((Path(hit).resolve(), "path"))

        seen: set[str] = set()
        last_vr = vr
        for cand, source in candidates:
            if not cand.is_file():
                continue
            key = str(cand.resolve())
            if key in seen:
                continue
            seen.add(key)
            cand_vr = self._verify_candidate_binary(cand)
            if cand_vr.verified or cand_vr.tampered:
                return cand, cand_vr, source
            last_vr = cand_vr
        return None, last_vr, "none"

    def _build_argv_for_domain(
        self,
        exe: Path,
        domain: str,
        subcommand_argv: Sequence[str],
    ) -> list[str]:
        is_unified = is_unified_native_binary(exe) or exe.name.lower().startswith("fractalpus-native")
        if domain in UNIFIED_CRATE_DOMAINS:
            if is_unified and not is_unified_native_binary(exe):
                argv = build_domain_argv(exe.with_name("fractalpus-native"), domain, subcommand_argv)
                return [str(exe), *argv[1:]]
            return build_domain_argv(exe, domain, subcommand_argv)
        args_list = [str(a) for a in subcommand_argv]
        if is_unified:
            if args_list and args_list[0].strip().lower() in (domain, domain.replace("-", "_")):
                return [str(exe), domain, *args_list[1:]]
            return [str(exe), domain, *args_list]
        return [str(exe), *args_list]

    def _validate_verdict_report(
        self,
        *,
        domain: str,
        resolved_target: str,
        actual_sha256: str,
        require_verdict: bool = False,
    ) -> tuple[bool, str, bool, bool]:
        """Verify receipt integrity and per-domain oracle report.

        Returns ``(ok, reason, trip_breaker, verdict_verified_parity)``.
        """
        if not self.verdict_path.is_file():
            if require_verdict or self.require_verdict:
                return False, "verdict_receipt_invalid:verdict_missing", False, False
            return True, "default_on_verified_binary", False, False

        receipt_check = self.gate.load_and_verify_verdict_receipt(self.verdict_path)
        if not receipt_check.get("ok"):
            reason = str(receipt_check.get("reason") or "receipt_invalid")
            trip = "hash_mismatch" in reason
            return False, f"verdict_receipt_invalid:{reason}", trip, False
        if receipt_check.get("promoted") is not True:
            return False, "oracle_verdict_not_promoted", False, False

        summary = receipt_check.get("summary")
        if not isinstance(summary, Mapping):
            return False, "verdict_summary_missing", False, False
        targets_map = summary.get("targets")
        if not isinstance(targets_map, Mapping) or not targets_map:
            return False, "oracle_targets_empty", False, False

        ok, reason, trip = validate_oracle_target_report(
            targets_map,
            domain=domain,
            actual_sha256=actual_sha256,
            e_value_threshold=self.e_value_threshold,
            resolved_target=resolved_target,
        )
        return ok, reason, trip, ok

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
                stage = record.get("stage") or record.get("state")
                if stage == "degraded":
                    has_degraded = True
                provenance = record.get("provenance")
                used_native = record.get("used_native") is True or any(
                    isinstance(m, Mapping) and m.get("used_native") is True
                    for m in (
                        record.get("detail"),
                        record.get("details"),
                        record.get("metadata"),
                        provenance,
                    )
                )
                if stage == "effective" and used_native:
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
        stderr_tail: str = "",
        python_baseline_ms: float | None = None,
        trip_breaker: bool = False,
        record_cb_failure: bool = False,
        probe_acquired: bool = False,
    ) -> DispatchResult:
        eff_sha = (binary_sha256 or "").strip().lower() or compute_binary_sha256_safe(
            binary_path
        )
        safe_stderr_tail = redact_bucket_a_stderr(stderr_tail)
        if trip_breaker:
            self.breaker.trip_open(
                domain, reason, artifact_fingerprint=eff_sha
            )
        elif record_cb_failure or probe_acquired:
            self.breaker.record_failure(
                domain, reason, artifact_fingerprint=eff_sha
            )

        value = fallback_fn()
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        emit_native_dispatch_ledger(
            self.ledger_path,
            domain=domain,
            phase="runtime",
            used_native=False,
            elapsed_ms=elapsed_ms,
            python_baseline_ms=python_baseline_ms,
            binary_sha256=eff_sha,
            fallback_reason=reason,
            stderr_tail=safe_stderr_tail,
        )
        fallback_action, fallback_effective = classify_native_dispatch_effect(
            used_native=False,
            verdict_verified_parity=False,
            reason=reason,
        )
        if reason == "env_opt_out":
            fallback_action = "dispatch_env_opt_out"
            fallback_effective = True
        fallback_detail: dict[str, Any] = {
            "domain": domain,
            "used_native": False,
            "engine": "python_fallback",
            "fallback_reason": reason,
            "binary_sha256": eff_sha,
            "stderr_tail": safe_stderr_tail,
        }
        if reason == "env_opt_out":
            fallback_detail["outcome"] = "noop"
        _emit_dispatcher_decision_effect(
            action=fallback_action,
            before=f"dispatch_pending:{domain}",
            after=f"fallback:{reason}",
            receipt_id=f"fallback:{domain}:{reason}",
            effective=fallback_effective,
            crashed=bool(
                reason.startswith("native_os_error") or reason == "native_timeout"
            ),
            ops_dir=self.ledger_path.parent,
            detail=fallback_detail,
        )
        return DispatchResult(
            value=value,
            used_native=False,
            domain=domain,
            reason=reason,
            elapsed_ms=elapsed_ms,
            binary_path=binary_path,
            binary_sha256=eff_sha or None,
            fallback_used=True,
            stderr_tail=safe_stderr_tail,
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
        require_verdict: bool | None = None,
        bucket_a_check_fn: Callable[[], Any] | None = None,
    ) -> DispatchResult:
        """Execute a hot-path call against verified native Blood with fail-closed fallback."""
        domain = _normalize_dispatch_domain(domain)

        t0 = time.perf_counter()
        effective_timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        effective_canary = (
            self.require_hook_canary
            if require_hook_canary is None
            else bool(require_hook_canary)
        )
        effective_require_verdict = (
            self.require_verdict if require_verdict is None else bool(require_verdict)
        )

        # Gate 1: explicit environment opt-out
        if self.is_env_opted_out():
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
            pre_resolved: tuple[Path | None, BinaryVerificationResult, str] | None = None
            if not breaker_allowed:
                breaker_state = self.breaker.get_state(domain)
                if breaker_state.state == CircuitState.OPEN:
                    probe_exe, probe_vr, probe_source = self.resolve_verified_unified_binary(
                        version=version
                    )
                    probe_fp = (probe_vr.actual_sha256 or "").strip().lower()
                    if (
                        probe_exe is not None
                        and probe_vr.verified
                        and not probe_vr.tampered
                        and probe_fp
                        and self.breaker.allow_native(domain, artifact_fingerprint=probe_fp)
                    ):
                        breaker_allowed = True
                        probe_acquired = True
                        pre_resolved = (probe_exe, probe_vr, probe_source)
                if not breaker_allowed:
                    breaker_state = self.breaker.get_state(domain)
                    cb_reason = (
                        "circuit_breaker_lock_contention"
                        if breaker_state.state == CircuitState.CLOSED
                        else f"circuit_breaker_{breaker_state.state.value.lower()}"
                    )
                    res = self._run_fallback(
                        domain=domain,
                        reason=cb_reason,
                        fallback_fn=fallback_fn,
                        t0=t0,
                        python_baseline_ms=python_baseline_ms,
                    )
                    probe_completed = True
                    return res
            else:
                probe_acquired = self.breaker.get_state(domain).state == CircuitState.HALF_OPEN

            # Gate 3: SHA-256-verified unified "native" binary (install_root -> staged -> PATH),
            # falling back to legacy M3 target if unified is absent.
            if pre_resolved is not None:
                exe, vr, _source = pre_resolved
            else:
                exe, vr, _source = self.resolve_verified_unified_binary(version=version)
            resolved_target = UNIFIED_BINARY_TARGET
            unified_gate = evaluate_native_dispatch_gate(
                verified=vr.verified,
                has_binary=exe is not None,
                tampered=vr.tampered,
                verification_reason=vr.reason,
            )
            if not unified_gate.allow_native:
                if unified_gate.tampered:
                    res = self._run_fallback(
                        domain=domain,
                        reason=f"tampered:{unified_gate.reason}",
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
                    legacy_gate = evaluate_native_dispatch_gate(
                        verified=vr.verified,
                        has_binary=exe is not None,
                        tampered=vr.tampered,
                        verification_reason=vr.reason,
                    )
                    if not legacy_gate.allow_native:
                        res = self._run_fallback(
                            domain=domain,
                            reason=(
                                f"tampered:{legacy_gate.reason}"
                                if legacy_gate.tampered
                                else f"binary_unavailable:{legacy_gate.reason}"
                            ),
                            fallback_fn=fallback_fn,
                            t0=t0,
                            binary_path=vr.binary_path,
                            binary_sha256=vr.actual_sha256 or "",
                            python_baseline_ms=python_baseline_ms,
                            trip_breaker=legacy_gate.tampered,
                            probe_acquired=probe_acquired,
                        )
                        probe_completed = True
                        return res
                else:
                    res = self._run_fallback(
                        domain=domain,
                        reason=f"binary_unavailable:{unified_gate.reason}",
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

            # Gate 4: Oracle verdict check (strict when receipt exists; default-ON for verified
            # binaries when absent, with mandatory Bucket-A deny-parity guard on hooks).
            (
                verdict_ok,
                verdict_reason,
                verdict_trip,
                verdict_verified_parity,
            ) = self._validate_verdict_report(
                domain=domain,
                resolved_target=resolved_target,
                actual_sha256=actual_sha256,
                require_verdict=effective_require_verdict,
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

            # Preserve Python status semantics when alternate --shifts-dir/--repo options are
            # supplied without an oracle-verified parity verdict.
            if (
                domain == "status"
                and not verdict_verified_parity
                and self._has_unsupported_default_on_status_opts(subcommand_argv)
            ):
                res = self._run_fallback(
                    domain=domain,
                    reason="unsupported_native_status_options",
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    python_baseline_ms=python_baseline_ms,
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
                argv = self._build_argv_for_domain(exe, domain, subcommand_argv)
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

            eff_stdin = normalize_bus_route_stdin_payload(
                domain,
                subcommand_argv,
                stdin_bytes,
            )
            proc: subprocess.CompletedProcess[bytes] | None = None
            timed_out = False
            timeout_stderr: str | bytes | None = None
            os_error_msg: str | None = None
            try:
                proc = subprocess.run(
                    argv,
                    input=eff_stdin,
                    capture_output=True,
                    timeout=effective_timeout,
                    check=False,
                    cwd=str(self.repo_root),
                    **windows_silent_subprocess_kwargs(),
                )
            except subprocess.TimeoutExpired as exc:
                timed_out = True
                timeout_stderr = exc.stderr
            except OSError as exc:
                os_error_msg = str(exc)

            proc_outcome = classify_native_process_outcome(
                returncode=proc.returncode if proc is not None else None,
                timed_out=timed_out,
                os_error=os_error_msg,
                fallback_on_nonzero=True,
                stderr=proc.stderr if proc is not None else timeout_stderr,
            )
            if proc_outcome.should_fallback or proc is None:
                res = self._run_fallback(
                    domain=domain,
                    reason=proc_outcome.reason,
                    fallback_fn=fallback_fn,
                    t0=t0,
                    binary_path=str(exe),
                    binary_sha256=actual_sha256,
                    stderr_tail=proc_outcome.stderr_tail,
                    python_baseline_ms=python_baseline_ms,
                    trip_breaker=proc_outcome.trip_breaker,
                    record_cb_failure=proc_outcome.record_cb_failure,
                    probe_acquired=probe_acquired,
                )
                probe_completed = True
                return res

            proc_stderr_tail_cache: str | None = None

            def _lazy_stderr_tail() -> str:
                nonlocal proc_stderr_tail_cache
                if proc_stderr_tail_cache is None:
                    proc_stderr_tail_cache = redact_bucket_a_stderr(proc.stderr)
                return proc_stderr_tail_cache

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
                    stderr_tail=_lazy_stderr_tail(),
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
                    stderr_tail=_lazy_stderr_tail(),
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
                        stderr_tail=_lazy_stderr_tail(),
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
                        stderr_tail=_lazy_stderr_tail(),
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
                        stderr_tail=_lazy_stderr_tail(),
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
                        stderr_tail=_lazy_stderr_tail(),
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
                        stderr_tail=_lazy_stderr_tail(),
                        python_baseline_ms=python_baseline_ms,
                        record_cb_failure=True,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res
            else:
                parsed_value = stdout_text

            # Bucket-A safety deny-parity guard: native ALLOW on hooks must NEVER bypass
            # Python Bucket-A safety checks unless full deny-parity is oracle-verified.
            if domain == "hooks" and not verdict_verified_parity:
                if not parse_json:
                    res = self._run_fallback(
                        domain=domain, reason="hooks_unparsed_bucket_a_guard",
                        fallback_fn=fallback_fn, t0=t0, binary_path=str(exe),
                        binary_sha256=actual_sha256, python_baseline_ms=python_baseline_ms,
                        probe_acquired=probe_acquired,
                    )
                    probe_completed = True
                    return res
                if not _is_deny_envelope(parsed_value):
                    verifier = bucket_a_check_fn if bucket_a_check_fn is not None else fallback_fn
                    override_reason: str | None = None
                    try:
                        py_checked = verifier()
                    except Exception as exc:
                        override_reason = "bucket_a_safety_check_error"
                        py_checked = {
                            "decision": "deny",
                            "reason": f"[NATIVE-DISPATCHER] FAIL-CLOSED: Bucket-A check error ({type(exc).__name__})",
                        }
                    else:
                        if _is_deny_envelope(py_checked):
                            override_reason = "bucket_a_deny_parity_violation"
                    if override_reason is not None:
                        self.breaker.record_failure(domain, override_reason)
                        probe_completed = True
                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        emit_native_dispatch_ledger(
                            self.ledger_path, domain=domain, phase="runtime", used_native=False,
                            elapsed_ms=elapsed_ms, python_baseline_ms=python_baseline_ms,
                            binary_sha256=actual_sha256, fallback_reason=override_reason,
                            extra_details={"bucket_a_safety_override": True},
                        )
                        _emit_dispatcher_decision_effect(
                            action="bucket_a_safety_override",
                            before=f"dispatch_pending:{domain}",
                            after=f"bucket_a_override:{override_reason}",
                            receipt_id=f"bucket_a:{domain}:{override_reason}",
                            effective=False,
                            ops_dir=self.ledger_path.parent,
                            detail={
                                "domain": domain,
                                "used_native": False,
                                "fallback_reason": override_reason,
                                "bucket_a_safety_override": True,
                            },
                        )
                        return DispatchResult(
                            value=py_checked, used_native=False, domain=domain,
                            reason=override_reason, elapsed_ms=elapsed_ms,
                            binary_path=str(exe), binary_sha256=actual_sha256, fallback_used=True,
                        )

            self.breaker.record_success(domain)
            probe_completed = True
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            emit_native_dispatch_ledger(
                self.ledger_path,
                domain=domain,
                phase="runtime",
                used_native=True,
                elapsed_ms=elapsed_ms,
                python_baseline_ms=python_baseline_ms,
                binary_sha256=actual_sha256,
                extra_details={"verdict_verified_parity": verdict_verified_parity},
            )
            effect_action, effect_effective = classify_native_dispatch_effect(
                used_native=True,
                verdict_verified_parity=verdict_verified_parity,
            )
            effect_after = (
                f"native_verified:{domain}"
                if verdict_verified_parity
                else f"native_unverified:{domain}"
            )
            success_detail: dict[str, Any] = {
                "domain": domain,
                "used_native": True,
                "engine": "native",
                "binary_sha256": actual_sha256,
                "verdict_verified_parity": verdict_verified_parity,
            }
            if not effect_effective:
                success_detail["outcome"] = "noop"
            _emit_dispatcher_decision_effect(
                action=effect_action,
                before=f"dispatch_pending:{domain}",
                after=effect_after,
                receipt_id=f"dispatch:{domain}:{actual_sha256[:12]}",
                effective=effect_effective,
                ops_dir=self.ledger_path.parent,
                detail=success_detail,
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


FRONT_DOOR_NATIVE_COMMANDS: dict[tuple[str, ...], str] = {
    ("bus", "status"): "bus-comms",
    ("bus", "directory"): "bus-comms",
    ("status",): "status",
    ("doctor",): "doctor",
    ("health",): "health",
    ("capabilities",): "capabilities",
    ("version",): "version",
    ("board",): "board",
}

_FRONT_DOOR_COUNTS: dict[str, int] = {"native": 0, "fallback": 0}


def reset_front_door_telemetry() -> None:
    """Reset in-process front-door CLI dispatch counters."""
    _FRONT_DOOR_COUNTS["native"] = 0
    _FRONT_DOOR_COUNTS["fallback"] = 0


def resolve_front_door_native_command(
    argv: Sequence[str],
) -> tuple[str, list[str]] | None:
    """Map a front-door CLI argv to ``(native_domain, normalized_argv)`` if ported."""
    tokens = [str(tok) for tok in argv]
    if not tokens:
        return None
    if len(tokens) >= 2:
        pair_key = (tokens[0].strip().lower(), tokens[1].strip().lower())
        pair_domain = FRONT_DOOR_NATIVE_COMMANDS.get(pair_key)
        if pair_domain is not None:
            return pair_domain, tokens
    single_key = (tokens[0].strip().lower(),)
    single_domain = FRONT_DOOR_NATIVE_COMMANDS.get(single_key)
    if single_domain is not None:
        return single_domain, tokens
    return None


def compute_python_fallback_ratio(
    ledger_path: Path | str | None = None,
    *,
    counts: Mapping[str, int] | None = None,
) -> dict[str, Any]:
    """Compute live Python fallback ratio from explicit counts, JSONL ledger, or in-process counters."""
    native_count = 0
    fallback_count = 0
    if counts is not None:
        native_count = max(0, int(counts.get("native", 0)))
        fallback_count = max(0, int(counts.get("fallback", 0)))
        source = "explicit_counts"
    elif ledger_path is not None:
        source = "ledger"
        path = Path(ledger_path)
        if path.is_file():
            try:
                for raw_line in path.read_text(encoding="utf-8").splitlines():
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(record, Mapping):
                        continue
                    if record.get("kind") != "native_blood":
                        continue
                    stage = str(record.get("stage") or record.get("state") or "").strip().lower()
                    if stage == "effective" and record.get("used_native") is True:
                        native_count += 1
                    elif stage == "degraded":
                        fallback_count += 1
            except OSError:
                pass
    else:
        native_count = _FRONT_DOOR_COUNTS["native"]
        fallback_count = _FRONT_DOOR_COUNTS["fallback"]
        source = "in_process"

    total = native_count + fallback_count
    fallback_ratio = round(fallback_count / total, 6) if total > 0 else 0.0
    native_ratio = round(native_count / total, 6) if total > 0 else 0.0
    return {
        "source": source,
        "native_count": native_count,
        "fallback_count": fallback_count,
        "total_count": total,
        "python_fallback_ratio": fallback_ratio,
        "native_ratio": native_ratio,
    }


def dispatch_front_door_cli(
    argv: Sequence[str],
    *,
    repo_root: Path | str | None = None,
    install_root: Path | str | None = None,
    ledger_path: Path | str | None = None,
    timeout_s: float = 5.0,
    fallback_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Dispatch a front-door CLI invocation native-first with fail-closed fallback and live telemetry."""
    t0 = time.perf_counter()
    eff_repo = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()
    eff_ledger = (
        Path(ledger_path)
        if ledger_path is not None
        else eff_repo / ".ops" / "capability_ledger.jsonl"
    )

    def _finish_fallback(
        domain: str,
        reason: str,
        *,
        binary_path: str | None = None,
        binary_sha256: str = "",
        returncode: int | None = None,
        stdout: str = "",
        stderr: str | bytes | None = "",
    ) -> dict[str, Any]:
        _FRONT_DOOR_COUNTS["fallback"] += 1
        eff_sha = (binary_sha256 or "").strip().lower() or compute_binary_sha256_safe(
            binary_path
        )
        safe_stderr_tail = redact_bucket_a_stderr(stderr)
        safe_stderr = redact_bucket_a_stderr(stderr, max_chars=0)
        value = fallback_fn() if callable(fallback_fn) else None
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        emit_native_dispatch_ledger(
            eff_ledger,
            domain=domain,
            phase="front_door",
            used_native=False,
            elapsed_ms=elapsed_ms,
            binary_sha256=eff_sha,
            fallback_reason=reason,
            stderr_tail=safe_stderr_tail,
        )
        return {
            "used_native": False,
            "fallback_used": True,
            "execution_mode": "python_fallback",
            "domain": domain,
            "reason": reason,
            "fallback_reason": reason,
            "returncode": returncode,
            "stdout": stdout,
            "stderr": safe_stderr,
            "stderr_tail": safe_stderr_tail,
            "value": value,
            "binary_path": binary_path,
            "binary_sha256": eff_sha or None,
            "elapsed_ms": round(elapsed_ms, 3),
            "telemetry": compute_python_fallback_ratio(eff_ledger),
        }

    # Gate 1: explicit environment opt-out
    resolved = resolve_front_door_native_command(argv)
    target_domain = resolved[0] if resolved is not None else "cli"
    if is_native_blood_disabled():
        return _finish_fallback(target_domain, "env_opt_out")

    # Gate 2: native eligibility
    if resolved is None:
        return _finish_fallback("cli", "unported_command")

    domain, cmd_args = resolved

    # Gate 3: SHA-256-verified unified binary
    dispatcher = NativeHotPathDispatcher(
        eff_repo,
        install_root=install_root,
        ledger_path=eff_ledger,
        timeout_s=timeout_s,
    )
    exe, vr, _source = dispatcher.resolve_verified_unified_binary()
    gate = evaluate_native_dispatch_gate(
        verified=vr.verified,
        has_binary=exe is not None,
        tampered=vr.tampered,
        verification_reason=vr.reason,
    )
    if not gate.allow_native or exe is None:
        reason = (
            f"tampered:{gate.reason}"
            if gate.tampered
            else f"binary_unavailable:{gate.reason}"
        )
        return _finish_fallback(
            domain,
            reason,
            binary_path=vr.binary_path,
            binary_sha256=vr.actual_sha256 or "",
        )

    sha = (vr.actual_sha256 or "").strip().lower()
    try:
        proc = subprocess.run(
            [str(exe), *cmd_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(timeout_s),
            check=False,
            cwd=str(eff_repo),
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired as exc:
        return _finish_fallback(
            domain,
            "native_timeout",
            binary_path=str(exe),
            binary_sha256=sha,
            stderr=exc.stderr,
        )
    except OSError as exc:
        return _finish_fallback(
            domain, f"native_os_error:{exc}", binary_path=str(exe), binary_sha256=sha
        )

    if proc.returncode != 0:
        return _finish_fallback(
            domain,
            f"native_nonzero_exit:{proc.returncode}",
            binary_path=str(exe),
            binary_sha256=sha,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
        )

    _FRONT_DOOR_COUNTS["native"] += 1
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    emit_native_dispatch_ledger(
        eff_ledger,
        domain=domain,
        phase="front_door",
        used_native=True,
        elapsed_ms=elapsed_ms,
        binary_sha256=sha,
    )
    return {
        "used_native": True,
        "fallback_used": False,
        "execution_mode": "native",
        "domain": domain,
        "reason": "ok",
        "fallback_reason": "",
        "returncode": 0,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
        "value": None,
        "binary_path": str(exe),
        "binary_sha256": sha or None,
        "elapsed_ms": round(elapsed_ms, 3),
        "telemetry": compute_python_fallback_ratio(eff_ledger),
    }
