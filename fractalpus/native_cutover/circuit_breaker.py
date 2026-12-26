from __future__ import annotations

import json
import math
import os
import random
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

SCHEMA_VERSION = "1.0"
_BREAKER_LOCK_TIMEOUT_S = 2.0
_BREAKER_LOCK_STALE_S = 15.0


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
            if time.monotonic() >= deadline:
                return None
            time.sleep(random.uniform(0.002, 0.010))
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
    ) -> TargetBreakerState:
        targets, _ = self._load_targets()
        now = self._now()
        state = targets.get(target, TargetBreakerState(target=target))
        previous_state = state.state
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
        return state

    def allow_native(self, target: str) -> bool:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return False
        try:
            targets, corrupt = self._load_targets()
            if corrupt:
                return False

            state = targets.get(target)
            if state is None or state.state == CircuitState.CLOSED:
                return True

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
                    return True
                return False

            if state.state == CircuitState.HALF_OPEN:
                if not state.probe_in_flight:
                    state.probe_in_flight = True
                    targets[target] = state
                    self._persist(targets)
                    return True
                return False

            return False
        finally:
            _release_breaker_lock(lock_path)

    def record_success(self, target: str) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return self.get_state(target)
        try:
            targets, _ = self._load_targets()
            now = self._now()
            state = targets.get(target, TargetBreakerState(target=target))
            state.state = CircuitState.CLOSED
            state.failure_count = 0
            state.opened_at_epoch = None
            state.immediate_open = False
            state.probe_in_flight = False
            state.last_success_epoch = now
            targets[target] = state
            self._persist(targets)
            return state
        finally:
            _release_breaker_lock(lock_path)

    def record_failure(
        self,
        target: str,
        reason: str = "",
        *,
        immediate_open: bool = False,
    ) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return TargetBreakerState(
                target=target,
                state=CircuitState.OPEN,
                last_failure_reason="breaker_lock_timeout",
                immediate_open=True,
            )
        try:
            return self._record_failure_unlocked(
                target, reason, immediate_open=immediate_open
            )
        finally:
            _release_breaker_lock(lock_path)

    def trip_open(self, target: str, reason: str) -> TargetBreakerState:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return TargetBreakerState(
                target=target,
                state=CircuitState.OPEN,
                last_failure_reason="breaker_lock_timeout",
                immediate_open=True,
            )
        try:
            return self._record_failure_unlocked(target, reason, immediate_open=True)
        finally:
            _release_breaker_lock(lock_path)

    def reset(self, target: str | None = None) -> None:
        lock_path = _acquire_breaker_lock(self.state_path)
        if lock_path is None:
            return
        try:
            if target is None:
                self._persist({})
                return

            targets, corrupt = self._load_targets()
            if corrupt:
                targets = {}
            targets[target] = TargetBreakerState(target=target)
            self._persist(targets)
        finally:
            _release_breaker_lock(lock_path)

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
