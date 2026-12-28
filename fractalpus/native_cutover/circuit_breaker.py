from __future__ import annotations

import contextvars
import json
import math
import os
import random
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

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
    ) -> tuple[TargetBreakerState, dict[str, Any]]:
        targets, _ = self._load_targets()
        now = self._now()
        state = targets.get(target, TargetBreakerState(target=target))
        previous_state = state.state
        prev_failures = state.failure_count
        normalized_category = str(error_category or "execution").strip().lower() or "execution"

        if normalized_category in NON_FATAL_ERROR_CATEGORIES:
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
                },
            }
            return state, emit_kwargs

        if not immediate_open and is_transient_lock_contention(reason):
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

        targets[target] = state
        self._persist(targets)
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
            },
        }
        return state, emit_kwargs

    def allow_native(self, target: str) -> bool:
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
                if state is None or state.state == CircuitState.CLOSED:
                    allowed = True
                else:
                    now = self._now()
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
                                },
                            }
                            allowed = True
                    elif state.state == CircuitState.HALF_OPEN:
                        if not state.probe_in_flight:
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
                                },
                            }
                            allowed = True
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
            state.state = CircuitState.CLOSED
            state.failure_count = 0
            state.opened_at_epoch = None
            state.immediate_open = False
            state.probe_in_flight = False
            state.last_success_epoch = now
            targets[target] = state
            self._persist(targets)
            before = f"{prev_state.value}:failures={prev_failures}"
            after = "CLOSED:failures=0"
            pending_emit = {
                "action": "record_success",
                "before": before,
                "after": after,
                "receipt_id": f"cb_success:{target}:{int(now)}",
                "effective": bool(before != after),
                "ops_dir": self.state_path.parent,
                "detail": {
                    "subject": target,
                    "previous_state": prev_state.value,
                    "new_state": "CLOSED",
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
            )
        finally:
            _release_breaker_lock(lock_path)
        if pending_emit is not None:
            _emit_circuit_breaker_decision_effect(**pending_emit)
        return state

    def trip_open(self, target: str, reason: str) -> TargetBreakerState:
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
                target, reason, immediate_open=True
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
                pending_emit = {
                    "action": "reset",
                    "before": "breaker_state",
                    "after": "reset:all",
                    "receipt_id": "cb_reset:all",
                    "effective": True,
                    "ops_dir": self.state_path.parent,
                    "detail": {"subject": "all"},
                }
            else:
                targets, corrupt = self._load_targets()
                if corrupt:
                    targets = {}
                targets[target] = TargetBreakerState(target=target)
                self._persist(targets)
                pending_emit = {
                    "action": "reset",
                    "before": "breaker_state",
                    "after": f"reset:{target}",
                    "receipt_id": f"cb_reset:{target}",
                    "effective": True,
                    "ops_dir": self.state_path.parent,
                    "detail": {"subject": target},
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
