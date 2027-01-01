"""Global 429/Retry-After Adaptive Backpressure Broker (ET-3).

Persists per-provider backpressure state atomically to a shared BOM-less UTF-8
JSON file so sibling lanes and processes immediately share live cooldowns,
``Retry-After`` windows, HTTP ``403`` secondary rate-limit signals, and EWMA
latency-spike pacing delays.

All state is strictly isolated per normalized provider name. Healthy HTTP ``200``
responses smoothly decay pacing delay back to ``0.0`` ms with zero static floor
sleep.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.adaptive_concurrency_governor import (
    AdaptiveConcurrencyGovernor,
    ResourceTelemetry,
)
from fractalpus.scale_ops.adaptive_concurrency_governor import (
    recommended_parallelism as governor_recommended_parallelism,
)
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    DEFAULT_DUPLICATE_INJECTION_COUNT as _CRUCIBLE_DEFAULT_DUP_COUNT,
)
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    DEFAULT_ENVELOPE_COUNT as _CRUCIBLE_DEFAULT_ENVELOPE_COUNT,
)
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    DEFAULT_PROVIDER as _CRUCIBLE_DEFAULT_PROVIDER,
)
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    CooldownWave,
    DlqBackpressureCrucibleReceipt,
)
from fractalpus.scale_ops.dlq_backpressure_replay_crucible import (
    run_dlq_backpressure_replay_crucible as _run_dlq_backpressure_replay_crucible,
)
from fractalpus.scale_ops.github_quota_allocator import (
    GitHubQuotaSnapshot,
    QuotaAllocationDecision,
    QuotaLane,
)
from fractalpus.scale_ops.github_quota_allocator import (
    allocate_github_quota as _allocate_github_quota,
)

DEFAULT_STATE_FILENAME = "global_backpressure_state.json"
DEFAULT_BASE_COOLDOWN_S = 1.0
DEFAULT_MAX_COOLDOWN_S = 60.0
DEFAULT_EWMA_ALPHA = 0.3
DEFAULT_DECAY_FACTOR = 0.5
DEFAULT_ZERO_SNAP_MS = 1.0
DEFAULT_LATENCY_SPIKE_THRESHOLD_MS = 500.0
DEFAULT_LATENCY_PACING_FACTOR = 0.5

_SECONDARY_403_PHRASES: tuple[str, ...] = (
    "secondary rate limit",
    "abuse detection",
    "rate limit exceeded",
    "too many requests",
    "retry later",
)


def _normalize_provider(provider: str) -> str:
    return provider.strip().lower()


def _utc_iso(epoch_seconds: float) -> str:
    if epoch_seconds <= 0.0:
        return ""
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat()


def default_state_path() -> Path:
    """Return the default shared state file path for the broker."""
    env_path = os.environ.get("FRACTALPUS_BACKPRESSURE_STATE", "").strip()
    if env_path:
        return Path(env_path)
    return Path.cwd() / ".ops" / DEFAULT_STATE_FILENAME


def parse_retry_after_seconds(
    value: str | float | None,
    *,
    now_wall: float | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` value (delta-seconds or HTTP-date)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)
    if not isinstance(value, str):
        return None

    text = value.strip()
    if not text:
        return None

    try:
        seconds = float(text)
    except ValueError:
        pass
    else:
        if not math.isfinite(seconds):
            return None
        return max(0.0, seconds)

    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if dt is None:
        return None

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)

    reference = time.time() if now_wall is None else float(now_wall)
    ref_dt = datetime.fromtimestamp(reference, tz=timezone.utc)
    delta = (dt - ref_dt).total_seconds()
    if not math.isfinite(delta):
        return None
    return max(0.0, delta)


def is_secondary_rate_limit_403(
    status_code: int | None = None,
    *,
    headers: Mapping[str, Any] | None = None,
    body: str = "",
) -> bool:
    """Return True when an HTTP 403 indicates a secondary rate-limit signal."""
    if status_code != 403:
        return False

    if isinstance(headers, Mapping):
        lowered = {str(k).lower(): str(v).strip() for k, v in headers.items()}
        if lowered.get("retry-after"):
            return True
        if lowered.get("x-ratelimit-remaining") == "0":
            return True

    text = body.lower()
    return any(phrase in text for phrase in _SECONDARY_403_PHRASES)


@dataclass(frozen=True)
class ProviderBackpressureState:
    """Persisted backpressure snapshot for a single provider."""

    provider: str
    cooldown_until_utc: str = ""
    cooldown_until_epoch: float = 0.0
    retry_after_s: float = 0.0
    ewma_latency_ms: float = 0.0
    consecutive_429s: int = 0
    pacing_delay_ms: float = 0.0
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize state to a JSON-friendly dict."""
        return {
            "provider": self.provider,
            "cooldown_until_utc": self.cooldown_until_utc,
            "cooldown_until_epoch": round(self.cooldown_until_epoch, 6),
            "retry_after_s": round(self.retry_after_s, 6),
            "ewma_latency_ms": round(self.ewma_latency_ms, 3),
            "consecutive_429s": int(self.consecutive_429s),
            "pacing_delay_ms": round(self.pacing_delay_ms, 3),
            "updated_utc": self.updated_utc,
        }

    @classmethod
    def from_dict(cls, provider: str, data: Mapping[str, Any]) -> ProviderBackpressureState:
        """Deserialize a provider state record from JSON data."""
        return cls(
            provider=_normalize_provider(provider),
            cooldown_until_utc=str(data.get("cooldown_until_utc", "")),
            cooldown_until_epoch=max(0.0, float(data.get("cooldown_until_epoch", 0.0))),
            retry_after_s=max(0.0, float(data.get("retry_after_s", 0.0))),
            ewma_latency_ms=max(0.0, float(data.get("ewma_latency_ms", 0.0))),
            consecutive_429s=max(0, int(data.get("consecutive_429s", 0))),
            pacing_delay_ms=max(0.0, float(data.get("pacing_delay_ms", 0.0))),
            updated_utc=str(data.get("updated_utc", "")),
        )


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write BOM-less UTF-8 JSON to ``path`` via temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
            handle.flush()
        os.replace(tmp_name, path)
    except OSError:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _extract_retry_after_from_headers(headers: Mapping[str, Any] | None) -> str | None:
    if not isinstance(headers, Mapping):
        return None
    for key, val in headers.items():
        if isinstance(key, str) and key.lower() == "retry-after" and val is not None:
            return str(val)
    return None


class GlobalBackpressureBroker:
    """Cross-lane adaptive backpressure broker backed by atomic JSON state."""

    def __init__(
        self,
        *,
        state_path: str | Path | None = None,
        wall_clock: Callable[[], float] | None = None,
        base_cooldown_s: float = DEFAULT_BASE_COOLDOWN_S,
        max_cooldown_s: float = DEFAULT_MAX_COOLDOWN_S,
        ewma_alpha: float = DEFAULT_EWMA_ALPHA,
        decay_factor: float = DEFAULT_DECAY_FACTOR,
        zero_snap_ms: float = DEFAULT_ZERO_SNAP_MS,
        latency_spike_threshold_ms: float = DEFAULT_LATENCY_SPIKE_THRESHOLD_MS,
        latency_pacing_factor: float = DEFAULT_LATENCY_PACING_FACTOR,
    ) -> None:
        self._state_path = Path(state_path) if state_path is not None else default_state_path()
        self._wall_clock: Callable[[], float] = wall_clock if wall_clock is not None else time.time
        self._base_cooldown_s = max(0.0, float(base_cooldown_s))
        self._max_cooldown_s = max(self._base_cooldown_s, float(max_cooldown_s))
        self._ewma_alpha = min(1.0, max(0.01, float(ewma_alpha)))
        self._decay_factor = min(0.99, max(0.0, float(decay_factor)))
        self._zero_snap_ms = max(0.0, float(zero_snap_ms))
        self._latency_spike_threshold_ms = max(0.0, float(latency_spike_threshold_ms))
        self._latency_pacing_factor = max(0.0, float(latency_pacing_factor))
        self._lock = threading.Lock()

    @property
    def state_path(self) -> Path:
        """Return the shared JSON state file path."""
        return self._state_path

    def _load_all_unlocked(self) -> dict[str, ProviderBackpressureState]:
        if not self._state_path.exists():
            return {}
        try:
            raw = self._state_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError, ValueError):
            return {}
        if not isinstance(parsed, Mapping):
            return {}
        providers_map = parsed.get("providers")
        if not isinstance(providers_map, Mapping):
            return {}
        result: dict[str, ProviderBackpressureState] = {}
        for name, record in providers_map.items():
            if isinstance(name, str) and isinstance(record, Mapping):
                key = _normalize_provider(name)
                result[key] = ProviderBackpressureState.from_dict(key, record)
        return result

    def _save_all_unlocked(self, states: Mapping[str, ProviderBackpressureState]) -> None:
        now = self._wall_clock()
        payload = {
            "schema_version": 1,
            "updated_utc": _utc_iso(now),
            "providers": {
                key: state.to_dict() for key, state in sorted(states.items())
            },
        }
        _atomic_write_json(self._state_path, payload)

    def get_state(self, provider: str) -> ProviderBackpressureState:
        """Read the latest persisted state for ``provider``."""
        key = _normalize_provider(provider)
        with self._lock:
            states = self._load_all_unlocked()
            return states.get(key, ProviderBackpressureState(provider=key))

    def _compute_latency_spike_ms(self, ewma_latency_ms: float) -> float:
        if ewma_latency_ms <= self._latency_spike_threshold_ms:
            return 0.0
        excess = ewma_latency_ms - self._latency_spike_threshold_ms
        return excess * self._latency_pacing_factor

    def record_rate_limit(
        self,
        provider: str,
        *,
        retry_after: str | float | None = None,
        status_code: int = 429,
        headers: Mapping[str, Any] | None = None,
        latency_ms: float | None = None,
    ) -> ProviderBackpressureState:
        """Record a 429 or secondary 403 rate-limit event and persist cooldown state."""
        key = _normalize_provider(provider)
        now = self._wall_clock()
        raw_retry_after = (
            retry_after if retry_after is not None else _extract_retry_after_from_headers(headers)
        )
        parsed_retry_after = parse_retry_after_seconds(raw_retry_after, now_wall=now)

        with self._lock:
            states = self._load_all_unlocked()
            prev = states.get(key, ProviderBackpressureState(provider=key))
            consecutive = prev.consecutive_429s + 1

            if parsed_retry_after is not None:
                cooldown_s = parsed_retry_after
            else:
                cooldown_s = min(
                    self._max_cooldown_s,
                    self._base_cooldown_s * (2.0 ** max(0, consecutive - 1)),
                )

            cooldown_until_epoch = max(prev.cooldown_until_epoch, now + cooldown_s)
            cooldown_until_utc = _utc_iso(cooldown_until_epoch)

            ewma_ms = prev.ewma_latency_ms
            if latency_ms is not None and math.isfinite(latency_ms) and latency_ms >= 0.0:
                if ewma_ms <= 0.0:
                    ewma_ms = float(latency_ms)
                else:
                    ewma_ms = self._ewma_alpha * float(latency_ms) + (1.0 - self._ewma_alpha) * ewma_ms

            pacing_ms = max(
                cooldown_s * 1000.0,
                self._compute_latency_spike_ms(ewma_ms),
            )
            if status_code == 403 and pacing_ms <= 0.0 and self._base_cooldown_s > 0.0:
                pacing_ms = self._base_cooldown_s * 1000.0

            updated = ProviderBackpressureState(
                provider=key,
                cooldown_until_utc=cooldown_until_utc,
                cooldown_until_epoch=cooldown_until_epoch,
                retry_after_s=cooldown_s,
                ewma_latency_ms=ewma_ms,
                consecutive_429s=consecutive,
                pacing_delay_ms=pacing_ms,
                updated_utc=_utc_iso(now),
            )
            states[key] = updated
            self._save_all_unlocked(states)
            return updated

    def record_success(
        self,
        provider: str,
        *,
        latency_ms: float | None = None,
    ) -> ProviderBackpressureState:
        """Record a healthy 200 response and smoothly decay pacing toward 0.0ms."""
        key = _normalize_provider(provider)
        now = self._wall_clock()

        with self._lock:
            states = self._load_all_unlocked()
            prev = states.get(key, ProviderBackpressureState(provider=key))

            ewma_ms = prev.ewma_latency_ms
            if latency_ms is not None and math.isfinite(latency_ms) and latency_ms >= 0.0:
                if ewma_ms <= 0.0:
                    ewma_ms = float(latency_ms)
                else:
                    ewma_ms = self._ewma_alpha * float(latency_ms) + (1.0 - self._ewma_alpha) * ewma_ms

            consecutive = max(0, prev.consecutive_429s - 1)
            decayed_pacing = prev.pacing_delay_ms * self._decay_factor
            latency_spike_ms = self._compute_latency_spike_ms(ewma_ms)
            pacing_ms = max(decayed_pacing, latency_spike_ms)
            if pacing_ms < self._zero_snap_ms:
                pacing_ms = 0.0

            updated = ProviderBackpressureState(
                provider=key,
                cooldown_until_utc="",
                cooldown_until_epoch=0.0,
                retry_after_s=0.0,
                ewma_latency_ms=ewma_ms,
                consecutive_429s=consecutive,
                pacing_delay_ms=pacing_ms,
                updated_utc=_utc_iso(now),
            )
            states[key] = updated
            self._save_all_unlocked(states)
            return updated

    def record_response(
        self,
        provider: str,
        status_code: int,
        *,
        headers: Mapping[str, Any] | None = None,
        body: str = "",
        latency_ms: float | None = None,
    ) -> ProviderBackpressureState:
        """Classify an HTTP response and update provider backpressure state."""
        if status_code == 429 or is_secondary_rate_limit_403(
            status_code,
            headers=headers,
            body=body,
        ):
            return self.record_rate_limit(
                provider,
                status_code=status_code,
                headers=headers,
                latency_ms=latency_ms,
            )
        if 200 <= status_code < 300:
            return self.record_success(provider, latency_ms=latency_ms)
        return self.get_state(provider)

    def recommended_delay_ms(self, provider: str) -> float:
        """Return recommended wait time in milliseconds (0.0 when clear)."""
        key = _normalize_provider(provider)
        now = self._wall_clock()
        state = self.get_state(key)
        cooldown_remaining_ms = max(0.0, (state.cooldown_until_epoch - now) * 1000.0)
        if state.cooldown_until_epoch > 0.0 and cooldown_remaining_ms <= 0.0:
            delay_ms = self._compute_latency_spike_ms(state.ewma_latency_ms)
        else:
            delay_ms = max(cooldown_remaining_ms, state.pacing_delay_ms)
        return 0.0 if delay_ms < self._zero_snap_ms else delay_ms

    def recommended_delay_seconds(self, provider: str) -> float:
        """Return recommended wait time in seconds (0.0 when clear)."""
        return self.recommended_delay_ms(provider) / 1000.0

    def recommended_parallelism(
        self,
        provider: str,
        *,
        telemetry: ResourceTelemetry | None = None,
        governor: AdaptiveConcurrencyGovernor | None = None,
    ) -> int:
        """Return resource-adaptive parallelism adjusted for provider 429 cooldown."""
        delay_s = self.recommended_delay_seconds(provider)
        state = self.get_state(provider)
        retry_after_s = state.retry_after_s if delay_s > 0.0 else 0.0
        active_governor = governor if governor is not None else AdaptiveConcurrencyGovernor()
        if telemetry is not None and governor is None:
            adjusted = ResourceTelemetry(
                free_ram_mb=telemetry.free_ram_mb,
                total_ram_mb=telemetry.total_ram_mb,
                cpu_util_pct=telemetry.cpu_util_pct,
                cpu_count=telemetry.cpu_count,
                free_disk_mb=telemetry.free_disk_mb,
                active_429_cooldown_s=max(telemetry.active_429_cooldown_s, delay_s),
                retry_after_s=max(telemetry.retry_after_s, retry_after_s),
                per_worker_ram_mb=telemetry.per_worker_ram_mb,
                per_worker_disk_mb=telemetry.per_worker_disk_mb,
                sampled_utc=telemetry.sampled_utc,
            )
            return governor_recommended_parallelism(adjusted)
        return active_governor.recommend(
            telemetry=telemetry,
            active_429_cooldown_s=delay_s,
            retry_after_s=retry_after_s,
        )

    def allocate_github_quota(
        self,
        snapshot_or_snapshots: (
            GitHubQuotaSnapshot
            | Sequence[GitHubQuotaSnapshot]
            | Mapping[str, GitHubQuotaSnapshot]
        ),
        lanes: Sequence[QuotaLane | Mapping[str, Any]],
        *,
        provider: str = "github",
        now_epoch: float | None = None,
    ) -> list[QuotaAllocationDecision]:
        """Allocate live GitHub REST/GraphQL quota using broker cooldown telemetry."""
        delay_s = self.recommended_delay_seconds(provider)
        state = self.get_state(provider)
        retry_after_s = max(delay_s, state.retry_after_s if delay_s > 0.0 else 0.0)
        secondary_throttled = retry_after_s > 0.0 and state.consecutive_429s > 0
        now = self._wall_clock() if now_epoch is None else float(now_epoch)
        return _allocate_github_quota(
            snapshot_or_snapshots,
            lanes,
            now_epoch=now,
            retry_after_override_seconds=retry_after_s,
            secondary_throttled=secondary_throttled,
        )

    def run_dlq_backpressure_replay_crucible(
        self,
        *,
        envelope_count: int = _CRUCIBLE_DEFAULT_ENVELOPE_COUNT,
        duplicate_injection_count: int = _CRUCIBLE_DEFAULT_DUP_COUNT,
        provider: str = _CRUCIBLE_DEFAULT_PROVIDER,
        cooldown_waves: Sequence[CooldownWave] | None = None,
        state_dir: str | Path | None = None,
    ) -> DlqBackpressureCrucibleReceipt:
        """Run the deterministic DLQ handoff replay under 429/Retry-After crucible."""
        return _run_dlq_backpressure_replay_crucible(
            envelope_count=envelope_count,
            duplicate_injection_count=duplicate_injection_count,
            provider=provider,
            cooldown_waves=cooldown_waves,
            state_dir=state_dir,
        )


def run_dlq_backpressure_replay_crucible(
    *,
    envelope_count: int = _CRUCIBLE_DEFAULT_ENVELOPE_COUNT,
    duplicate_injection_count: int = _CRUCIBLE_DEFAULT_DUP_COUNT,
    provider: str = _CRUCIBLE_DEFAULT_PROVIDER,
    cooldown_waves: Sequence[CooldownWave] | None = None,
    state_dir: str | Path | None = None,
) -> DlqBackpressureCrucibleReceipt:
    """Module-level helper delegating to ``dlq_backpressure_replay_crucible``."""
    return _run_dlq_backpressure_replay_crucible(
        envelope_count=envelope_count,
        duplicate_injection_count=duplicate_injection_count,
        provider=provider,
        cooldown_waves=cooldown_waves,
        state_dir=state_dir,
    )


__all__ = [
    "DEFAULT_BASE_COOLDOWN_S",
    "DEFAULT_DECAY_FACTOR",
    "DEFAULT_EWMA_ALPHA",
    "DEFAULT_LATENCY_PACING_FACTOR",
    "DEFAULT_LATENCY_SPIKE_THRESHOLD_MS",
    "DEFAULT_MAX_COOLDOWN_S",
    "DEFAULT_STATE_FILENAME",
    "DEFAULT_ZERO_SNAP_MS",
    "CooldownWave",
    "DlqBackpressureCrucibleReceipt",
    "GlobalBackpressureBroker",
    "ProviderBackpressureState",
    "default_state_path",
    "is_secondary_rate_limit_403",
    "parse_retry_after_seconds",
    "run_dlq_backpressure_replay_crucible",
]
