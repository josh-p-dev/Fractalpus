from __future__ import annotations

import contextvars
import hashlib
import json
import math
import os
import random
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

SCHEMA_VERSION = "1.0"
_BREAKER_LOCK_TIMEOUT_S = 2.0
_BREAKER_LOCK_STALE_S = 15.0
FATAL_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {"execution", "timeout", "infra_error", "crash", "corrupt_output"}
)
NON_FATAL_ERROR_CATEGORIES: frozenset[str] = frozenset(
    {"validation", "gate_rejected", "user_cancelled", "policy_denied"}
)
_TRANSIENT_LOCK_TOKENS: tuple[str, ...] = (
    "breaker_lock_timeout",
    "lock_timeout",
    "lock_contention",
    "transient_lock",
)
_S0_DISABLE_TOKENS: frozenset[str] = frozenset({"0", "disabled", "off"})
_S0_BIN_REL_PATHS: tuple[tuple[str, ...], ...] = (
    ("fractalpus-native", "cutover_oracle_s0", "build", "cutover_oracle_s0"),
    ("fractalpus-native", "cutover_oracle_s0", "target", "release", "cutover_oracle_s0"),
    ("fractalpus-native", "cutover_oracle_s0", "cutover_oracle_s0"),
    ("fractalpus-native", "build", "cutover_oracle_s0"),
)


def discover_cutover_oracle_s0_binary(repo_root: Path | str | None = None) -> Path | None:
    """Locate the compiled Pure-Blood S0 ``cutover_oracle_s0`` binary if available.

    Returns ``None`` when disabled via ``FRACTALPUS_CUTOVER_ORACLE_S0_BIN``
    (``"0"``, ``"disabled"``, ``"off"``) or when no compiled binary is present.
    """
    env_raw = os.environ.get("FRACTALPUS_CUTOVER_ORACLE_S0_BIN", "").strip()
    if env_raw:
        if env_raw.lower() in _S0_DISABLE_TOKENS:
            return None
        cand = Path(env_raw).expanduser()
        try:
            return cand if cand.is_file() else None
        except OSError:
            return None

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
    suffixes = (".exe", "") if os.name == "nt" else ("", ".exe")
    for rel_parts in _S0_BIN_REL_PATHS:
        base = root.joinpath(*rel_parts)
        for suffix in suffixes:
            cand = Path(f"{base}{suffix}") if suffix else base
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
    return None


def _compute_breaker_receipt_sha256(
    action: str,
    target: str,
    state: TargetBreakerState,
    now_epoch: float,
) -> str:
    canonical = json.dumps(
        {
            "action": str(action),
            "target": str(target),
            "now_epoch": float(now_epoch),
            "state": state.to_dict(),
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def evaluate_breaker_transition_s0(
    *,
    action: str,
    target: str,
    now_epoch: float,
    failure_threshold: int,
    cooldown_seconds: float,
    state: TargetBreakerState | Mapping[str, Any],
    reason: str = "",
    immediate_open: bool = False,
    error_category: str = "execution",
    binary_path: Path | str | None = None,
    timeout_s: float = 2.0,
) -> dict[str, Any] | None:
    """Invoke ``cutover_oracle_s0 breaker-eval`` and return the parsed transition result.

    Returns ``None`` on any unavailability, timeout, non-zero exit, or invalid output
    so callers can seamlessly fall back to pure-Python evaluation.
    """
    if binary_path is not None:
        bin_path = Path(binary_path)
        try:
            if not bin_path.is_file():
                return None
        except OSError:
            return None
    else:
        bin_path = discover_cutover_oracle_s0_binary()
        if bin_path is None:
            return None

    state_dict = (
        state.to_dict() if isinstance(state, TargetBreakerState) else dict(state)
    )
    payload = {
        "action": str(action),
        "target": str(target),
        "now_epoch": float(now_epoch),
        "failure_threshold": int(failure_threshold),
        "cooldown_seconds": float(cooldown_seconds),
        "state": state_dict,
        "reason": str(reason),
        "immediate_open": bool(immediate_open),
        "error_category": str(error_category or "execution").strip().lower() or "execution",
    }
    try:
        proc = subprocess.run(
            [str(bin_path), "breaker-eval"],
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict) or not parsed.get("ok"):
        return None
    raw_state = parsed.get("state")
    if not isinstance(raw_state, Mapping):
        return None
    try:
        TargetBreakerState.from_dict(raw_state)
    except (TypeError, ValueError):
        return None
    return parsed


def is_transient_lock_contention(reason: str) -> bool:
    """Return True when *reason* indicates transient lock contention rather than binary failure."""
    if not isinstance(reason, str):
        return False
    normalized = reason.strip().lower()
    if not normalized:
        return False
    return any(token in normalized for token in _TRANSIENT_LOCK_TOKENS)
_ORGAN_ID = "fractalpus.native_cutover.circuit_breaker"
_SURFACE = "bus_pre_dispatch"
_EVENT = "native_cutover.circuit_breaker.state_transition"
_CONSUMER_ID = "native_cutover.dispatcher_breaker_consumer"
_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/dispatcher.py:NativeHotPathDispatcher.dispatch"
)
_LEDGER_DISABLE_TRUTHY = frozenset({"1", "true", "yes", "on"})
_SUPPRESS_LEDGER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "fractalpus_native_cutover_suppress_ledger", default=False
)


def _is_ledger_suppressed() -> bool:
    if _SUPPRESS_LEDGER.get():
        return True
    return os.environ.get("FRACTALPUS_DISABLE_LEDGER", "").strip().lower() in _LEDGER_DISABLE_TRUTHY


@contextmanager
def suppress_native_cutover_ledger() -> Iterator[None]:
    """Thread-safe context manager suppressing native_cutover ledger telemetry."""
    token = _SUPPRESS_LEDGER.set(True)
    try:
        yield
    finally:
        _SUPPRESS_LEDGER.reset(token)


def _emit_circuit_breaker_decision_effect(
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
    if _is_ledger_suppressed():
        return None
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
        "provenance": "live_execution",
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
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail=merged_detail,
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _acquire_breaker_lock(
    breaker_path: Path,
    *,
    timeout_s: float = _BREAKER_LOCK_TIMEOUT_S,
    stale_s: float = _BREAKER_LOCK_STALE_S,
) -> Path | None:
    lock_path = Path(f"{breaker_path}.lock")
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    deadline = time.monotonic() + timeout_s
    token = f"{os.getpid()}:{time.time():.6f}\n".encode("utf-8")
    backoff_s = 0.002
    max_backoff_s = 0.025
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except (FileExistsError, PermissionError):
            try:
                st = lock_path.stat()
                if (time.time() - st.st_mtime) > stale_s:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            delay = min(backoff_s * random.uniform(0.75, 1.25), max_backoff_s, remaining)
            time.sleep(max(0.0005, delay))
            backoff_s = min(backoff_s * 1.6, max_backoff_s)
        except OSError:
            return None
        else:
            try:
                os.write(fd, token)
            finally:
                os.close(fd)
            return lock_path


def _release_breaker_lock(lock_path: Path | None) -> None:
    if lock_path is None:
        return
    try:
        lock_path.unlink(missing_ok=True)
    except OSError:
        pass


class CircuitState(str, Enum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"non-standard JSON constant: {token}")


def _coerce_optional_float(value: Any, field_name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field_name} must be a number or None")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{field_name} must be a finite number or None")
    return result


def _coerce_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field_name} must be an integer")
    return int(value)


def _coerce_bool(value: Any, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field_name} must be a boolean")
    return value


@dataclass
class TargetBreakerState:
    target: str
    state: CircuitState = CircuitState.CLOSED
    failure_count: int = 0
    last_failure_epoch: float | None = None
    last_failure_reason: str = ""
    opened_at_epoch: float | None = None
    last_success_epoch: float | None = None
    immediate_open: bool = False
    probe_in_flight: bool = False
    tripped_fingerprint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "state": self.state.value,
            "failure_count": self.failure_count,
            "last_failure_epoch": self.last_failure_epoch,
            "last_failure_reason": self.last_failure_reason,
            "opened_at_epoch": self.opened_at_epoch,
            "last_success_epoch": self.last_success_epoch,
            "immediate_open": self.immediate_open,
            "probe_in_flight": self.probe_in_flight,
            "tripped_fingerprint": self.tripped_fingerprint,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TargetBreakerState:
        if not isinstance(data, Mapping):
            raise ValueError("TargetBreakerState data must be a mapping")

        raw_target = data.get("target")
        if not isinstance(raw_target, str) or not raw_target:
            raise ValueError("target must be a non-empty string")

        raw_state = data.get("state", CircuitState.CLOSED.value)
        if isinstance(raw_state, CircuitState):
            state = raw_state
        elif isinstance(raw_state, str):
            state = CircuitState(raw_state)
        else:
            raise ValueError("state must be a CircuitState or valid state string")

        failure_count = _coerce_int(data.get("failure_count", 0), "failure_count")
        if failure_count < 0:
            raise ValueError("failure_count must be >= 0")

        last_failure_epoch = _coerce_optional_float(
            data.get("last_failure_epoch"), "last_failure_epoch"
        )
        raw_reason = data.get("last_failure_reason", "")
        if not isinstance(raw_reason, str):
            raise ValueError("last_failure_reason must be a string")

        opened_at_epoch = _coerce_optional_float(
            data.get("opened_at_epoch"), "opened_at_epoch"
        )
        last_success_epoch = _coerce_optional_float(
            data.get("last_success_epoch"), "last_success_epoch"
        )
        immediate_open = _coerce_bool(
            data.get("immediate_open", False), "immediate_open"
        )
        probe_in_flight = _coerce_bool(
            data.get("probe_in_flight", False), "probe_in_flight"
        )
        raw_tripped_fp = data.get("tripped_fingerprint", "")
        if not isinstance(raw_tripped_fp, str):
            raise ValueError("tripped_fingerprint must be a string")

        return cls(
            target=raw_target,
            state=state,
            failure_count=failure_count,
            last_failure_epoch=last_failure_epoch,
            last_failure_reason=raw_reason,
            opened_at_epoch=opened_at_epoch,
            last_success_epoch=last_success_epoch,
            immediate_open=immediate_open,
            probe_in_flight=probe_in_flight,
            tripped_fingerprint=raw_tripped_fp,
        )


class NativeCircuitBreaker:
    def __init__(
        self,
        state_path: Path | str,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 300.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if isinstance(failure_threshold, bool) or failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if isinstance(cooldown_seconds, bool) or cooldown_seconds < 0.0:
            raise ValueError("cooldown_seconds must be >= 0.0")

        self.state_path = Path(state_path)
        self.failure_threshold = int(failure_threshold)
        self.cooldown_seconds = float(cooldown_seconds)
        self._clock: Callable[[], float] = clock if clock is not None else time.time
        self.corrupt_state_file: bool = False
        self.last_engine: str = "python_fallback"
        self.last_receipt_sha256: str = ""

    def _now(self) -> float:
        return float(self._clock())

    def _load_targets(self) -> tuple[dict[str, TargetBreakerState], bool]:
        try:
            exists = self.state_path.exists()
        except OSError:
            self.corrupt_state_file = True
            return {}, True
        if not exists:
            self.corrupt_state_file = False
            return {}, False

        try:
            if not self.state_path.is_file():
                self.corrupt_state_file = True
                return {}, True
            raw_text = self.state_path.read_text(encoding="utf-8")
            payload = json.loads(raw_text, parse_constant=_reject_json_constant)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            self.corrupt_state_file = True
            return {}, True

        if not isinstance(payload, dict):
            self.corrupt_state_file = True
            return {}, True

        raw_targets = payload.get("targets", {})
        if not isinstance(raw_targets, dict):
            self.corrupt_state_file = True
            return {}, True

        targets: dict[str, TargetBreakerState] = {}
        for key, value in raw_targets.items():
            if not isinstance(key, str) or not isinstance(value, Mapping):
                self.corrupt_state_file = True
                return {}, True
            entry = dict(value)
            entry.setdefault("target", key)
            try:
                parsed = TargetBreakerState.from_dict(entry)
            except (TypeError, ValueError):
                self.corrupt_state_file = True
                return {}, True
            targets[key] = parsed

        self.corrupt_state_file = False
        return targets, False

    def _persist(self, targets: dict[str, TargetBreakerState]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": SCHEMA_VERSION,
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "corrupt_state_file": False,
            "targets": {name: state.to_dict() for name, state in targets.items()},
        }
        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self.state_path.parent),
                prefix=".cb_",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = fh.name
                json.dump(payload, fh, sort_keys=True, indent=2)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            os.replace(tmp_path, self.state_path)
            tmp_path = None
            self.corrupt_state_file = False
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def _record_failure_unlocked(
        self,
        target: str,
        reason: str = "",
        *,
        immediate_open: bool = False,
        error_category: str = "execution",
        artifact_fingerprint: str = "",
    ) -> tuple[TargetBreakerState, dict[str, Any]]:
        targets, _ = self._load_targets()
        now = self._now()
        state = targets.get(target, TargetBreakerState(target=target))
        previous_state = state.state
        prev_failures = state.failure_count
        normalized_category = str(error_category or "execution").strip().lower() or "execution"
        norm_fp = str(artifact_fingerprint or "").strip().lower()

        s0_res = evaluate_breaker_transition_s0(
            action="record_failure",
            target=target,
            now_epoch=now,
            failure_threshold=self.failure_threshold,
            cooldown_seconds=self.cooldown_seconds,
            state=state,
            reason=str(reason),
            immediate_open=bool(immediate_open),
            error_category=normalized_category,
        )
        if s0_res is not None:
            engine = str(s0_res.get("engine") or "blood_s0")
            receipt_sha256 = str(s0_res.get("receipt_sha256") or "")
            self.last_engine = engine
            self.last_receipt_sha256 = receipt_sha256
            new_state = TargetBreakerState.from_dict(s0_res["state"])
            if new_state.state == CircuitState.OPEN:
                new_state.tripped_fingerprint = norm_fp or state.tripped_fingerprint
            fatal = bool(s0_res.get("fatal", True))
            ignored_reason = str(s0_res.get("ignored_reason") or "")
            changed = bool(s0_res.get("changed", False))

            if not fatal:
                state_snapshot = f"{previous_state.value}:failures={prev_failures}"
                emit_kwargs: dict[str, Any] = {
                    "action": "non_fatal_failure_ignored",
                    "before": state_snapshot,
                    "after": state_snapshot,
                    "receipt_id": f"cb_non_fatal:{target}:{normalized_category}:{prev_failures}",
                    "effective": False,
                    "crashed": False,
                    "ops_dir": self.state_path.parent,
                    "detail": {
                        "subject": target,
                        "previous_state": previous_state.value,
                        "new_state": previous_state.value,
                        "immediate_open": False,
                        "reason": str(reason),
                        "error_category": normalized_category,
                        "fatal": False,
                        "engine": engine,
                        "receipt_sha256": receipt_sha256,
                    },
                }
                return new_state, emit_kwargs

            if ignored_reason == "transient_lock_contention" or (
                not changed and not immediate_open and is_transient_lock_contention(reason)
            ):
                state_snapshot = f"{previous_state.value}:failures={prev_failures}"
                emit_kwargs = {
                    "action": "transient_lock_contention",
                    "before": state_snapshot,
                    "after": state_snapshot,
                    "receipt_id": f"cb_contention:{target}:{prev_failures}",
                    "effective": False,
                    "crashed": False,
                    "ops_dir": self.state_path.parent,
                    "detail": {
                        "subject": target,
                        "previous_state": previous_state.value,
                        "new_state": previous_state.value,
                        "immediate_open": False,
                        "reason": str(reason),
                        "error_category": normalized_category,
                        "engine": engine,
                        "receipt_sha256": receipt_sha256,
                    },
                }
                return new_state, emit_kwargs

            targets[target] = new_state
            self._persist(targets)
            before = f"{previous_state.value}:failures={prev_failures}"
            after = f"{new_state.state.value}:failures={new_state.failure_count}"
            emit_kwargs = {
                "action": "record_failure",
                "before": before,
                "after": after,
                "receipt_id": f"cb_failure:{target}:{new_state.failure_count}",
                "effective": bool(before != after),
                "ops_dir": self.state_path.parent,
                "detail": {
                    "subject": target,
                    "previous_state": previous_state.value,
                    "new_state": new_state.state.value,
                    "immediate_open": bool(immediate_open),
                    "reason": str(reason),
                    "error_category": normalized_category,
                    "fatal": True,
                    "engine": "python_fallback",
                    "breaker_eval_engine": engine,
                    "receipt_sha256": receipt_sha256,
                },
            }
            return new_state, emit_kwargs

        self.last_engine = "python_fallback"
        if normalized_category in NON_FATAL_ERROR_CATEGORIES:
            self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                "record_failure", target, state, now
            )
            state_snapshot = f"{previous_state.value}:failures={prev_failures}"
            emit_kwargs = {
                "action": "non_fatal_failure_ignored",
                "before": state_snapshot,
                "after": state_snapshot,
                "receipt_id": f"cb_non_fatal:{target}:{normalized_category}:{prev_failures}",
                "effective": False,
                "crashed": False,
                "ops_dir": self.state_path.parent,
                "detail": {
                    "subject": target,
                    "previous_state": previous_state.value,
                    "new_state": previous_state.value,
                    "immediate_open": False,
                    "reason": str(reason),
                    "error_category": normalized_category,
                    "fatal": False,
                    "engine": "python_fallback",
                },
            }
            return state, emit_kwargs

        if not immediate_open and is_transient_lock_contention(reason):
            self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                "record_failure", target, state, now
            )
            state_snapshot = f"{previous_state.value}:failures={prev_failures}"
            emit_kwargs = {
                "action": "transient_lock_contention",
                "before": state_snapshot,
                "after": state_snapshot,
                "receipt_id": f"cb_contention:{target}:{prev_failures}",
                "effective": False,
                "crashed": False,
                "ops_dir": self.state_path.parent,
                "detail": {
                    "subject": target,
                    "previous_state": previous_state.value,
                    "new_state": previous_state.value,
                    "immediate_open": False,
                    "reason": str(reason),
                    "error_category": normalized_category,
                    "engine": "python_fallback",
                },
            }
            return state, emit_kwargs

        state.failure_count += 1
        state.last_failure_epoch = now
        state.last_failure_reason = str(reason)

        if (
            immediate_open
            or previous_state == CircuitState.HALF_OPEN
            or state.failure_count >= self.failure_threshold
        ):
            state.state = CircuitState.OPEN
            state.opened_at_epoch = now
            state.immediate_open = bool(immediate_open)
            state.probe_in_flight = False
            if norm_fp:
                state.tripped_fingerprint = norm_fp

        targets[target] = state
        self._persist(targets)
        self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
            "record_failure", target, state, now
        )
        before = f"{previous_state.value}:failures={prev_failures}"
        after = f"{state.state.value}:failures={state.failure_count}"
        emit_kwargs = {
            "action": "record_failure",
            "before": before,
            "after": after,
            "receipt_id": f"cb_failure:{target}:{state.failure_count}",
            "effective": bool(before != after),
            "ops_dir": self.state_path.parent,
            "detail": {
                "subject": target,
                "previous_state": previous_state.value,
                "new_state": state.state.value,
                "immediate_open": bool(immediate_open),
                "reason": str(reason),
                "error_category": normalized_category,
                "fatal": True,
                "engine": "python_fallback",
            },
        }
        return state, emit_kwargs

    def allow_native(self, target: str, *, artifact_fingerprint: str = "") -> bool:
        norm_fp = str(artifact_fingerprint or "").strip().lower()
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            _emit_circuit_breaker_decision_effect(
                action="allow_native_lock_contention",
                before="allow_check",
                after="blocked:transient_lock_contention",
                receipt_id=f"cb_allow_lock_contention:{target}",
                effective=False,
                crashed=False,
                ops_dir=self.state_path.parent,
                detail={"subject": target, "reason": "breaker_lock_timeout"},
            )
            return False
        pending_emit: dict[str, Any] | None = None
        allowed = False
        try:
            targets, corrupt = self._load_targets()
            if corrupt:
                pending_emit = {
                    "action": "allow_native_corrupt_state",
                    "before": "allow_check",
                    "after": "blocked:corrupt_state_file",
                    "receipt_id": f"cb_allow_corrupt:{target}",
                    "effective": False,
                    "ops_dir": self.state_path.parent,
                    "detail": {"subject": target, "reason": "corrupt_state_file"},
                }
                allowed = False
            else:
                state = targets.get(target)
                current_state = (
                    state if state is not None else TargetBreakerState(target=target)
                )
                now = self._now()
                if (
                    state is not None
                    and state.state == CircuitState.OPEN
                    and not state.probe_in_flight
                    and norm_fp
                    and norm_fp != (state.tripped_fingerprint or "").strip().lower()
                ):
                    state.state = CircuitState.HALF_OPEN
                    state.probe_in_flight = True
                    targets[target] = state
                    self._persist(targets)
                    self.last_engine = "python_fallback"
                    self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                        "allow_native", target, state, now
                    )
                    pending_emit = {
                        "action": "open_to_half_open_fingerprint_changed",
                        "before": "OPEN",
                        "after": "HALF_OPEN:probe_in_flight=True",
                        "receipt_id": f"cb_half_open_fp:{target}:{int(now)}",
                        "effective": True,
                        "ops_dir": self.state_path.parent,
                        "detail": {
                            "subject": target,
                            "previous_state": "OPEN",
                            "new_state": "HALF_OPEN",
                            "probe_in_flight": True,
                            "artifact_fingerprint": norm_fp,
                            "tripped_fingerprint": state.tripped_fingerprint,
                            "engine": "python_fallback",
                        },
                    }
                    allowed = True
                    s0_res = None
                else:
                    s0_res = evaluate_breaker_transition_s0(
                        action="allow_native",
                        target=target,
                        now_epoch=now,
                        failure_threshold=self.failure_threshold,
                        cooldown_seconds=self.cooldown_seconds,
                        state=current_state,
                    )
                if allowed:
                    pass
                elif s0_res is not None:
                    engine = str(s0_res.get("engine") or "blood_s0")
                    receipt_sha256 = str(s0_res.get("receipt_sha256") or "")
                    self.last_engine = engine
                    self.last_receipt_sha256 = receipt_sha256
                    allowed = bool(s0_res.get("allowed", False))
                    changed = bool(s0_res.get("changed", False))
                    new_state = TargetBreakerState.from_dict(s0_res["state"])
                    if not changed and allowed and current_state.state == CircuitState.CLOSED:
                        pending_emit = {
                            "action": "allow_native_noop",
                            "before": "CLOSED",
                            "after": "CLOSED",
                            "receipt_id": f"cb_allow_noop:{target}:{int(now)}",
                            "effective": False,
                            "ops_dir": self.state_path.parent,
                            "detail": {
                                "subject": target,
                                "previous_state": "CLOSED",
                                "new_state": "CLOSED",
                                "outcome": "noop",
                                "engine": "native",
                                "breaker_eval_engine": engine,
                                "receipt_sha256": receipt_sha256,
                            },
                        }
                    elif changed:
                        targets[target] = new_state
                        self._persist(targets)
                        if (
                            current_state.state == CircuitState.OPEN
                            and new_state.state == CircuitState.HALF_OPEN
                        ):
                            pending_emit = {
                                "action": str(
                                    s0_res.get("transition_action") or "open_to_half_open"
                                ),
                                "before": "OPEN",
                                "after": "HALF_OPEN:probe_in_flight=True",
                                "receipt_id": f"cb_half_open:{target}:{int(now)}",
                                "effective": True,
                                "ops_dir": self.state_path.parent,
                                "detail": {
                                    "subject": target,
                                    "previous_state": "OPEN",
                                    "new_state": "HALF_OPEN",
                                    "probe_in_flight": True,
                                    "engine": engine,
                                    "receipt_sha256": receipt_sha256,
                                },
                            }
                        elif (
                            current_state.state == CircuitState.HALF_OPEN
                            and new_state.probe_in_flight
                        ):
                            pending_emit = {
                                "action": str(
                                    s0_res.get("transition_action")
                                    or "half_open_probe_acquired"
                                ),
                                "before": "HALF_OPEN:probe_in_flight=False",
                                "after": "HALF_OPEN:probe_in_flight=True",
                                "receipt_id": f"cb_probe:{target}:{int(now)}",
                                "effective": True,
                                "ops_dir": self.state_path.parent,
                                "detail": {
                                    "subject": target,
                                    "previous_state": "HALF_OPEN",
                                    "new_state": "HALF_OPEN",
                                    "probe_in_flight": True,
                                    "engine": engine,
                                    "receipt_sha256": receipt_sha256,
                                },
                            }
                else:
                    self.last_engine = "python_fallback"
                    if state is None or state.state == CircuitState.CLOSED:
                        allowed = True
                        self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                            "allow_native", target, current_state, now
                        )
                        pending_emit = {
                            "action": "allow_native_noop",
                            "before": "CLOSED",
                            "after": "CLOSED",
                            "receipt_id": f"cb_allow_noop:{target}:{int(now)}",
                            "effective": False,
                            "ops_dir": self.state_path.parent,
                            "detail": {
                                "subject": target,
                                "previous_state": "CLOSED",
                                "new_state": "CLOSED",
                                "outcome": "noop",
                                "engine": "native",
                                "breaker_eval_engine": "python_fallback",
                            },
                        }
                    else:
                        if state.state == CircuitState.OPEN:
                            if (
                                state.opened_at_epoch is not None
                                and (now - state.opened_at_epoch) >= self.cooldown_seconds
                                and not state.probe_in_flight
                            ):
                                state.state = CircuitState.HALF_OPEN
                                state.probe_in_flight = True
                                targets[target] = state
                                self._persist(targets)
                                pending_emit = {
                                    "action": "open_to_half_open",
                                    "before": "OPEN",
                                    "after": "HALF_OPEN:probe_in_flight=True",
                                    "receipt_id": f"cb_half_open:{target}:{int(now)}",
                                    "effective": True,
                                    "ops_dir": self.state_path.parent,
                                    "detail": {
                                        "subject": target,
                                        "previous_state": "OPEN",
                                        "new_state": "HALF_OPEN",
                                        "probe_in_flight": True,
                                        "engine": "python_fallback",
                                    },
                                }
                                allowed = True
                        elif (
                            state.state == CircuitState.HALF_OPEN
                            and not state.probe_in_flight
                        ):
                            state.probe_in_flight = True
                            targets[target] = state
                            self._persist(targets)
                            pending_emit = {
                                "action": "half_open_probe_acquired",
                                "before": "HALF_OPEN:probe_in_flight=False",
                                "after": "HALF_OPEN:probe_in_flight=True",
                                "receipt_id": f"cb_probe:{target}:{int(now)}",
                                "effective": True,
                                "ops_dir": self.state_path.parent,
                                "detail": {
                                    "subject": target,
                                    "previous_state": "HALF_OPEN",
                                    "new_state": "HALF_OPEN",
                                    "probe_in_flight": True,
                                    "engine": "python_fallback",
                                },
                            }
                            allowed = True
                        self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                            "allow_native", target, state, now
                        )
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)
        return allowed

    def record_success(self, target: str) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return self.get_state(target)
        pending_emit: dict[str, Any] | None = None
        try:
            targets, _ = self._load_targets()
            now = self._now()
            state = targets.get(target, TargetBreakerState(target=target))
            prev_state = state.state
            prev_failures = state.failure_count
            s0_res = evaluate_breaker_transition_s0(
                action="record_success",
                target=target,
                now_epoch=now,
                failure_threshold=self.failure_threshold,
                cooldown_seconds=self.cooldown_seconds,
                state=state,
            )
            if s0_res is not None:
                state = TargetBreakerState.from_dict(s0_res["state"])
                state.tripped_fingerprint = ""
                self.last_engine = str(s0_res.get("engine") or "blood_s0")
                self.last_receipt_sha256 = str(s0_res.get("receipt_sha256") or "")
            else:
                state.state = CircuitState.CLOSED
                state.failure_count = 0
                state.opened_at_epoch = None
                state.immediate_open = False
                state.probe_in_flight = False
                state.tripped_fingerprint = ""
                state.last_success_epoch = now
                self.last_engine = "python_fallback"
                self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                    "record_success", target, state, now
                )
            targets[target] = state
            self._persist(targets)
            before = f"{prev_state.value}:failures={prev_failures}"
            after = "CLOSED:failures=0"
            is_noop = before == after
            pending_emit = {
                "action": "record_success",
                "before": before,
                "after": after,
                "receipt_id": f"cb_success:{target}:{int(now)}",
                "effective": not is_noop,
                "ops_dir": self.state_path.parent,
                "detail": {
                    "subject": target,
                    "previous_state": prev_state.value,
                    "new_state": "CLOSED",
                    "engine": "native",
                    "breaker_eval_engine": self.last_engine,
                    **({"outcome": "noop"} if is_noop else {}),
                },
            }
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)
        return state

    def record_failure(
        self,
        target: str,
        reason: str = "",
        *,
        immediate_open: bool = False,
        error_category: str = "execution",
        artifact_fingerprint: str = "",
    ) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            _emit_circuit_breaker_decision_effect(
                action="record_failure_lock_contention",
                before="failure_pending",
                after="preserved:transient_lock_contention",
                receipt_id=f"cb_failure_lock_contention:{target}",
                effective=False,
                crashed=False,
                ops_dir=self.state_path.parent,
                detail={
                    "subject": target,
                    "reason": "breaker_lock_timeout",
                    "immediate_open": bool(immediate_open),
                    "error_category": str(error_category or "execution").strip().lower() or "execution",
                },
            )
            return self.get_state(target)
        pending_emit: dict[str, Any] | None = None
        try:
            state, pending_emit = self._record_failure_unlocked(
                target,
                reason,
                immediate_open=immediate_open,
                error_category=error_category,
                artifact_fingerprint=artifact_fingerprint,
            )
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)
        return state

    def trip_open(
        self,
        target: str,
        reason: str,
        *,
        artifact_fingerprint: str = "",
    ) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            _emit_circuit_breaker_decision_effect(
                action="trip_open_lock_contention",
                before="trip_open_pending",
                after="preserved:transient_lock_contention",
                receipt_id=f"cb_trip_lock_contention:{target}",
                effective=False,
                crashed=False,
                ops_dir=self.state_path.parent,
                detail={
                    "subject": target,
                    "reason": "breaker_lock_timeout",
                    "immediate_open": True,
                },
            )
            return self.get_state(target)
        pending_emit: dict[str, Any] | None = None
        try:
            state, pending_emit = self._record_failure_unlocked(
                target,
                reason,
                immediate_open=True,
                artifact_fingerprint=artifact_fingerprint,
            )
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)
        return state

    def reset(self, target: str | None = None) -> None:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return
        pending_emit: dict[str, Any] | None = None
        try:
            if target is None:
                self._persist({})
                self.last_engine = "python_fallback"
                self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                    "reset", "all", TargetBreakerState(target="all"), self._now()
                )
                pending_emit = {
                    "action": "reset",
                    "before": "breaker_state",
                    "after": "reset:all",
                    "receipt_id": "cb_reset:all",
                    "effective": True,
                    "ops_dir": self.state_path.parent,
                    "detail": {"subject": "all", "engine": self.last_engine},
                }
            else:
                targets, corrupt = self._load_targets()
                if corrupt:
                    targets = {}
                current_state = targets.get(target, TargetBreakerState(target=target))
                now = self._now()
                s0_res = evaluate_breaker_transition_s0(
                    action="reset",
                    target=target,
                    now_epoch=now,
                    failure_threshold=self.failure_threshold,
                    cooldown_seconds=self.cooldown_seconds,
                    state=current_state,
                )
                if s0_res is not None:
                    targets[target] = TargetBreakerState.from_dict(s0_res["state"])
                    self.last_engine = str(s0_res.get("engine") or "blood_s0")
                    self.last_receipt_sha256 = str(s0_res.get("receipt_sha256") or "")
                else:
                    targets[target] = TargetBreakerState(target=target)
                    self.last_engine = "python_fallback"
                    self.last_receipt_sha256 = _compute_breaker_receipt_sha256(
                        "reset", target, targets[target], now
                    )
                self._persist(targets)
                pending_emit = {
                    "action": "reset",
                    "before": "breaker_state",
                    "after": f"reset:{target}",
                    "receipt_id": f"cb_reset:{target}",
                    "effective": True,
                    "ops_dir": self.state_path.parent,
                    "detail": {"subject": target, "engine": self.last_engine},
                }
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)

    def get_state(self, target: str) -> TargetBreakerState:
        targets, corrupt = self._load_targets()
        if corrupt:
            return TargetBreakerState(
                target=target,
                state=CircuitState.OPEN,
                last_failure_reason="corrupt_state_file",
                immediate_open=True,
            )
        return targets.get(target, TargetBreakerState(target=target))

    def snapshot(self) -> dict[str, Any]:
        targets, corrupt = self._load_targets()
        return {
            "schema_version": SCHEMA_VERSION,
            "failure_threshold": self.failure_threshold,
            "cooldown_seconds": self.cooldown_seconds,
            "corrupt_state_file": corrupt,
            "targets": {name: state.to_dict() for name, state in targets.items()},
        }

    def record_drift_heal_transition(
        self,
        target: str,
        *,
        healed: bool,
        reason: str = "",
        error_category: str = "execution",
    ) -> dict[str, Any]:
        """Record a drift/self-heal transition with explicit backpressure semantics.

        - When ``healed=False``, records a failure against *target* so repeated
          failed heals trip the circuit breaker OPEN.
        - When ``healed=True`` while the breaker is already OPEN, preserves
          backpressure (does not silently clear OPEN) until reset or cooldown.
        - When ``healed=True`` and the breaker is CLOSED or HALF_OPEN, records
          success and returns ``reset_applied=True``.
        """
        current = self.get_state(target)
        if not healed:
            updated = self.record_failure(
                target,
                reason=reason or "drift_heal_failed",
                error_category=error_category,
            )
            return {
                "ok": False,
                "target": target,
                "healed": False,
                "state": updated.state.value,
                "failure_count": updated.failure_count,
                "backpressure_active": updated.state == CircuitState.OPEN,
                "reset_applied": False,
                "reason": reason or "drift_heal_failed",
                "receipt_sha256": self.last_receipt_sha256,
            }

        if current.state == CircuitState.OPEN:
            return {
                "ok": True,
                "target": target,
                "healed": True,
                "state": current.state.value,
                "failure_count": current.failure_count,
                "backpressure_active": True,
                "reset_applied": False,
                "reason": "breaker_open_backpressure",
                "receipt_sha256": self.last_receipt_sha256,
            }

        updated = self.record_success(target)
        return {
            "ok": True,
            "target": target,
            "healed": True,
            "state": updated.state.value,
            "failure_count": updated.failure_count,
            "backpressure_active": False,
            "reset_applied": True,
            "reason": reason or "drift_healed",
            "receipt_sha256": self.last_receipt_sha256,
        }
