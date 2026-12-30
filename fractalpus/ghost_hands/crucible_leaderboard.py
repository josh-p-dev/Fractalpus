"""Append-only crucible regression leaderboard (stdlib-only, Python 3.10+).

Tracks crucible run metrics in a JSONL log with cross-process file locking,
strict verification-tier separation (``unit_verified`` vs ``live_verified``),
canonical SHA-256 entry hashes, and regression trend detection.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import statistics
import subprocess
import threading
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

VERIFICATION_TIER_UNIT = "unit_verified"
VERIFICATION_TIER_LIVE = "live_verified"
VALID_VERIFICATION_TIERS = frozenset({VERIFICATION_TIER_UNIT, VERIFICATION_TIER_LIVE})

_PROVENANCE_TO_TIER: dict[str, str] = {
    "native_live": VERIFICATION_TIER_LIVE,
    "synthetic": VERIFICATION_TIER_UNIT,
    "local_html_fixture": VERIFICATION_TIER_UNIT,
    "mock": VERIFICATION_TIER_UNIT,
}

_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[str, threading.Lock] = {}


def _get_thread_lock(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROCESS_LOCKS[key] = lock
        return lock


@contextmanager
def _exclusive_file_lock(target_path: Path) -> Iterator[None]:
    """Acquire an intra-process thread lock and cross-process OS file lock."""
    thread_lock = _get_thread_lock(target_path)
    lock_path = target_path.with_name(f"{target_path.name}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with thread_lock, lock_path.open("a+b") as lock_file:
        if msvcrt is not None:
            lock_file.seek(0)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        elif fcntl is not None:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        else:  # pragma: no cover - exotic platform fallback
            yield


def _validate_finite_float(value: Any, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number, got {value!r}")  # noqa: TRY004
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return out


def _validate_non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer, got {value!r}")  # noqa: TRY004
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value!r}")
    return value


def _validate_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string, got {value!r}")
    return value


def _validate_json_safe(value: Any, name: str = "metadata") -> None:
    try:
        json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be JSON-serializable without NaN/Infinity") from exc


def _canonical_entry_sha256(payload: Mapping[str, Any]) -> str:
    canonical_payload = {k: v for k, v in payload.items() if k != "entry_sha256"}
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def provenance_to_verification_tier(provenance: str) -> str:
    """Map an execution provenance string to a verification tier (fail-closed)."""
    if not isinstance(provenance, str):
        raise ValueError(f"Unknown execution provenance: {provenance!r}")  # noqa: TRY004
    tier = _PROVENANCE_TO_TIER.get(provenance.strip())
    if tier is None:
        raise ValueError(f"Unknown execution provenance: {provenance!r}")
    return tier


def _linear_percentile(sorted_values: list[float], pct: float) -> float:
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return sorted_values[0]
    rank = (pct / 100.0) * (n - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_values[low]
    weight = rank - low
    return sorted_values[low] + weight * (sorted_values[high] - sorted_values[low])


def compute_percentiles(latencies_ms: Sequence[float]) -> tuple[float, float]:
    """Compute ``(p50_ms, p95_ms)`` using linear interpolation."""
    if not latencies_ms:
        return (0.0, 0.0)
    cleaned: list[float] = []
    for idx, raw in enumerate(latencies_ms):
        val = _validate_finite_float(raw, f"latencies_ms[{idx}]")
        if val < 0.0:
            raise ValueError(f"latencies_ms[{idx}] must be >= 0.0, got {val!r}")
        cleaned.append(val)
    cleaned.sort()
    return (_linear_percentile(cleaned, 50.0), _linear_percentile(cleaned, 95.0))


def resolve_git_sha(repo_root: str | Path | None = None) -> str:
    """Best-effort ``git rev-parse HEAD``, returning ``'unknown'`` if unavailable."""
    cwd = str(Path(repo_root)) if repo_root is not None else None
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    if completed.returncode != 0:
        return "unknown"
    sha = completed.stdout.strip()
    return sha if sha else "unknown"


@dataclass(frozen=True)
class LeaderboardEntry:
    """Immutable append-only leaderboard record for a single crucible run."""

    run_id: str
    timestamp_utc: str
    app_fixture_id: str
    adapter_exercised: str
    pass_rate: float
    passed_steps: int
    total_steps: int
    p50_latency_ms: float
    p95_latency_ms: float
    git_sha: str
    verification_tier: str
    provenance: str
    metadata: dict[str, Any] = field(default_factory=dict)
    entry_sha256: str = ""

    def __post_init__(self) -> None:
        _validate_non_empty_str(self.run_id, "run_id")
        _validate_non_empty_str(self.timestamp_utc, "timestamp_utc")
        _validate_non_empty_str(self.app_fixture_id, "app_fixture_id")
        _validate_non_empty_str(self.adapter_exercised, "adapter_exercised")
        _validate_non_empty_str(self.git_sha, "git_sha")
        _validate_non_empty_str(self.provenance, "provenance")

        if self.verification_tier not in VALID_VERIFICATION_TIERS:
            raise ValueError(
                f"verification_tier must be one of {sorted(VALID_VERIFICATION_TIERS)}, "
                f"got {self.verification_tier!r}"
            )

        pass_rate = _validate_finite_float(self.pass_rate, "pass_rate")
        if pass_rate < 0.0 or pass_rate > 1.0:
            raise ValueError(f"pass_rate must be within [0.0, 1.0], got {pass_rate!r}")
        object.__setattr__(self, "pass_rate", pass_rate)

        passed_steps = _validate_non_negative_int(self.passed_steps, "passed_steps")
        total_steps = _validate_non_negative_int(self.total_steps, "total_steps")
        if passed_steps > total_steps:
            raise ValueError(
                f"passed_steps ({passed_steps}) must be <= total_steps ({total_steps})"
            )

        p50 = _validate_finite_float(self.p50_latency_ms, "p50_latency_ms")
        if p50 < 0.0:
            raise ValueError(f"p50_latency_ms must be >= 0.0, got {p50!r}")
        object.__setattr__(self, "p50_latency_ms", p50)

        p95 = _validate_finite_float(self.p95_latency_ms, "p95_latency_ms")
        if p95 < 0.0:
            raise ValueError(f"p95_latency_ms must be >= 0.0, got {p95!r}")
        object.__setattr__(self, "p95_latency_ms", p95)

        if not isinstance(self.metadata, Mapping):
            raise ValueError(f"metadata must be a mapping, got {type(self.metadata).__name__}")  # noqa: TRY004
        meta_copy = dict(self.metadata)
        _validate_json_safe(meta_copy, "metadata")
        object.__setattr__(self, "metadata", meta_copy)

        expected_sha = _canonical_entry_sha256(self._payload_without_hash())
        if not self.entry_sha256:
            object.__setattr__(self, "entry_sha256", expected_sha)
        elif not isinstance(self.entry_sha256, str) or self.entry_sha256 != expected_sha:
            raise ValueError(
                f"entry_sha256 mismatch: expected {expected_sha}, got {self.entry_sha256!r}"
            )

    def _payload_without_hash(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "timestamp_utc": self.timestamp_utc,
            "app_fixture_id": self.app_fixture_id,
            "adapter_exercised": self.adapter_exercised,
            "pass_rate": self.pass_rate,
            "passed_steps": self.passed_steps,
            "total_steps": self.total_steps,
            "p50_latency_ms": self.p50_latency_ms,
            "p95_latency_ms": self.p95_latency_ms,
            "git_sha": self.git_sha,
            "verification_tier": self.verification_tier,
            "provenance": self.provenance,
            "metadata": self.metadata,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self._payload_without_hash()
        payload["entry_sha256"] = self.entry_sha256
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LeaderboardEntry:
        if not isinstance(data, Mapping):
            raise ValueError(f"LeaderboardEntry data must be a mapping, got {type(data).__name__}")  # noqa: TRY004
        required = (
            "run_id",
            "timestamp_utc",
            "app_fixture_id",
            "adapter_exercised",
            "pass_rate",
            "passed_steps",
            "total_steps",
            "p50_latency_ms",
            "p95_latency_ms",
            "git_sha",
            "verification_tier",
            "provenance",
        )
        missing = [k for k in required if k not in data]
        if missing:
            raise ValueError(f"LeaderboardEntry missing required fields: {missing}")
        return cls(
            run_id=data["run_id"],
            timestamp_utc=data["timestamp_utc"],
            app_fixture_id=data["app_fixture_id"],
            adapter_exercised=data["adapter_exercised"],
            pass_rate=data["pass_rate"],
            passed_steps=data["passed_steps"],
            total_steps=data["total_steps"],
            p50_latency_ms=data["p50_latency_ms"],
            p95_latency_ms=data["p95_latency_ms"],
            git_sha=data["git_sha"],
            verification_tier=data["verification_tier"],
            provenance=data["provenance"],
            metadata=data.get("metadata", {}),
            entry_sha256=data.get("entry_sha256", ""),
        )


def entry_from_crucible_report(
    report: Any,
    *,
    app_fixture_id: str,
    adapter_exercised: str,
    git_sha: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    verification_tier: str | None = None,
) -> LeaderboardEntry:
    """Build a :class:`LeaderboardEntry` by duck-typing a ``CrucibleReport``."""
    scenarios = list(report.scenarios)
    total_steps = len(scenarios)
    passed_steps = sum(1 for scenario in scenarios if bool(scenario.ok))
    pass_rate = (passed_steps / total_steps) if total_steps > 0 else 0.0
    latencies = [float(scenario.duration_ms) for scenario in scenarios]
    p50_ms, p95_ms = compute_percentiles(latencies)

    provenance = str(report.execution_provenance)
    resolved_tier = (
        verification_tier
        if verification_tier is not None
        else provenance_to_verification_tier(provenance)
    )
    timestamp_utc = getattr(report, "timestamp_utc", None) or datetime.now(
        timezone.utc
    ).isoformat()
    run_id = str(getattr(report, "run_id", None) or uuid.uuid4().hex)
    resolved_git_sha = git_sha if git_sha is not None else resolve_git_sha()
    meta_dict = dict(metadata) if metadata is not None else {}

    return LeaderboardEntry(
        run_id=run_id,
        timestamp_utc=str(timestamp_utc),
        app_fixture_id=app_fixture_id,
        adapter_exercised=adapter_exercised,
        pass_rate=pass_rate,
        passed_steps=passed_steps,
        total_steps=total_steps,
        p50_latency_ms=p50_ms,
        p95_latency_ms=p95_ms,
        git_sha=resolved_git_sha,
        verification_tier=resolved_tier,
        provenance=provenance,
        metadata=meta_dict,
    )


@dataclass(frozen=True)
class RegressionAlert:
    """Single metric regression alert comparing latest vs baseline."""

    metric: str
    severity: str
    app_fixture_id: str
    adapter_exercised: str
    verification_tier: str
    baseline_value: float
    latest_value: float
    delta: float
    ratio: float
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "severity": self.severity,
            "app_fixture_id": self.app_fixture_id,
            "adapter_exercised": self.adapter_exercised,
            "verification_tier": self.verification_tier,
            "baseline_value": self.baseline_value,
            "latest_value": self.latest_value,
            "delta": self.delta,
            "ratio": self.ratio,
            "message": self.message,
        }


@dataclass(frozen=True)
class TrendSummary:
    """Trend summary for a single ``(app_fixture_id, adapter_exercised, verification_tier)`` cohort."""

    app_fixture_id: str
    adapter_exercised: str
    verification_tier: str
    run_count: int
    baseline_run_id: str
    latest_run_id: str
    baseline_pass_rate: float
    latest_pass_rate: float
    pass_rate_delta: float
    baseline_p50_ms: float
    latest_p50_ms: float
    p50_latency_delta_ms: float
    p50_latency_ratio: float
    baseline_p95_ms: float
    latest_p95_ms: float
    p95_latency_delta_ms: float
    p95_latency_ratio: float
    regression_detected: bool
    alerts: tuple[RegressionAlert, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "app_fixture_id": self.app_fixture_id,
            "adapter_exercised": self.adapter_exercised,
            "verification_tier": self.verification_tier,
            "run_count": self.run_count,
            "baseline_run_id": self.baseline_run_id,
            "latest_run_id": self.latest_run_id,
            "baseline_pass_rate": self.baseline_pass_rate,
            "latest_pass_rate": self.latest_pass_rate,
            "pass_rate_delta": self.pass_rate_delta,
            "baseline_p50_ms": self.baseline_p50_ms,
            "latest_p50_ms": self.latest_p50_ms,
            "p50_latency_delta_ms": self.p50_latency_delta_ms,
            "p50_latency_ratio": self.p50_latency_ratio,
            "baseline_p95_ms": self.baseline_p95_ms,
            "latest_p95_ms": self.latest_p95_ms,
            "p95_latency_delta_ms": self.p95_latency_delta_ms,
            "p95_latency_ratio": self.p95_latency_ratio,
            "regression_detected": self.regression_detected,
            "alerts": [alert.to_dict() for alert in self.alerts],
        }


def _safe_ratio(latest: float, baseline: float) -> float:
    if baseline > 0.0:
        return latest / baseline
    if latest > 0.0:
        return float("inf")
    return 1.0


class CrucibleLeaderboard:
    """Append-only JSONL leaderboard store for crucible regression tracking."""

    def __init__(
        self,
        path: str | Path | None = None,
        *,
        repo_root: str | Path | None = None,
    ) -> None:
        if path is None:
            root = Path(repo_root) if repo_root is not None else Path.cwd()
            self.path = root / ".ops" / "captures" / "crucible_leaderboard.jsonl"
        else:
            self.path = Path(path)

    def append(self, entry: LeaderboardEntry) -> LeaderboardEntry:
        """Atomically append a validated entry to the JSONL log (no retention caps)."""
        if not isinstance(entry, LeaderboardEntry):
            raise TypeError(f"Expected LeaderboardEntry, got {type(entry).__name__}")
        line = (
            json.dumps(
                entry.to_dict(),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
                ensure_ascii=True,
            )
            + "\n"
        )
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with (
            _exclusive_file_lock(self.path),
            self.path.open("a", encoding="utf-8", newline="\n") as handle,
        ):
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
        return entry

    def load_entries(
        self,
        *,
        app_fixture_id: str | None = None,
        adapter_exercised: str | None = None,
        verification_tier: str | None = None,
    ) -> list[LeaderboardEntry]:
        """Read all JSONL entries matching the optional cohort filters."""
        if verification_tier is not None and verification_tier not in VALID_VERIFICATION_TIERS:
            raise ValueError(
                f"verification_tier must be one of {sorted(VALID_VERIFICATION_TIERS)}, "
                f"got {verification_tier!r}"
            )
        if not self.path.exists():
            return []
        entries: list[LeaderboardEntry] = []
        with self.path.open("r", encoding="utf-8") as handle:
            for line_number, raw_line in enumerate(handle, start=1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    payload = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    raise ValueError(
                        f"Corrupt JSON at {self.path}:{line_number}: {exc.msg}"
                    ) from exc
                try:
                    entry = LeaderboardEntry.from_dict(payload)
                except ValueError as exc:
                    raise ValueError(
                        f"Invalid leaderboard entry at {self.path}:{line_number}: {exc}"
                    ) from exc
                if app_fixture_id is not None and entry.app_fixture_id != app_fixture_id:
                    continue
                if adapter_exercised is not None and entry.adapter_exercised != adapter_exercised:
                    continue
                if verification_tier is not None and entry.verification_tier != verification_tier:
                    continue
                entries.append(entry)
        return entries

    def compute_trend(
        self,
        *,
        app_fixture_id: str,
        adapter_exercised: str,
        verification_tier: str,
        pass_rate_drop_warn: float = 0.05,
        pass_rate_drop_critical: float = 0.15,
        latency_ratio_warn: float = 1.25,
        latency_ratio_critical: float = 1.50,
        latency_min_delta_ms: float = 1.0,
        baseline_window: int | None = None,
    ) -> TrendSummary:
        """Compute regression trend for a single strict verification-tier cohort."""
        if verification_tier not in VALID_VERIFICATION_TIERS:
            raise ValueError(
                f"verification_tier must be one of {sorted(VALID_VERIFICATION_TIERS)}, "
                f"got {verification_tier!r}"
            )
        if baseline_window is not None and baseline_window < 1:
            raise ValueError(f"baseline_window must be >= 1, got {baseline_window!r}")

        cohort = self.load_entries(
            app_fixture_id=app_fixture_id,
            adapter_exercised=adapter_exercised,
            verification_tier=verification_tier,
        )
        run_count = len(cohort)
        if run_count == 0:
            return TrendSummary(
                app_fixture_id=app_fixture_id,
                adapter_exercised=adapter_exercised,
                verification_tier=verification_tier,
                run_count=0,
                baseline_run_id="",
                latest_run_id="",
                baseline_pass_rate=0.0,
                latest_pass_rate=0.0,
                pass_rate_delta=0.0,
                baseline_p50_ms=0.0,
                latest_p50_ms=0.0,
                p50_latency_delta_ms=0.0,
                p50_latency_ratio=1.0,
                baseline_p95_ms=0.0,
                latest_p95_ms=0.0,
                p95_latency_delta_ms=0.0,
                p95_latency_ratio=1.0,
                regression_detected=False,
                alerts=(),
            )
        if run_count == 1:
            only = cohort[0]
            return TrendSummary(
                app_fixture_id=app_fixture_id,
                adapter_exercised=adapter_exercised,
                verification_tier=verification_tier,
                run_count=1,
                baseline_run_id=only.run_id,
                latest_run_id=only.run_id,
                baseline_pass_rate=only.pass_rate,
                latest_pass_rate=only.pass_rate,
                pass_rate_delta=0.0,
                baseline_p50_ms=only.p50_latency_ms,
                latest_p50_ms=only.p50_latency_ms,
                p50_latency_delta_ms=0.0,
                p50_latency_ratio=1.0,
                baseline_p95_ms=only.p95_latency_ms,
                latest_p95_ms=only.p95_latency_ms,
                p95_latency_delta_ms=0.0,
                p95_latency_ratio=1.0,
                regression_detected=False,
                alerts=(),
            )

        latest = cohort[-1]
        prior = cohort[:-1]
        if baseline_window is not None:
            window = prior[-baseline_window:]
            baseline_run_id = window[-1].run_id
            baseline_pass_rate = float(statistics.median(e.pass_rate for e in window))
            baseline_p50_ms = float(statistics.median(e.p50_latency_ms for e in window))
            baseline_p95_ms = float(statistics.median(e.p95_latency_ms for e in window))
        else:
            prev = prior[-1]
            baseline_run_id = prev.run_id
            baseline_pass_rate = prev.pass_rate
            baseline_p50_ms = prev.p50_latency_ms
            baseline_p95_ms = prev.p95_latency_ms

        pass_rate_delta = latest.pass_rate - baseline_pass_rate
        p50_delta = latest.p50_latency_ms - baseline_p50_ms
        p50_ratio = _safe_ratio(latest.p50_latency_ms, baseline_p50_ms)
        p95_delta = latest.p95_latency_ms - baseline_p95_ms
        p95_ratio = _safe_ratio(latest.p95_latency_ms, baseline_p95_ms)

        alerts: list[RegressionAlert] = []
        drop = baseline_pass_rate - latest.pass_rate
        if drop >= pass_rate_drop_critical:
            alerts.append(
                RegressionAlert(
                    metric="pass_rate",
                    severity="critical",
                    app_fixture_id=app_fixture_id,
                    adapter_exercised=adapter_exercised,
                    verification_tier=verification_tier,
                    baseline_value=baseline_pass_rate,
                    latest_value=latest.pass_rate,
                    delta=pass_rate_delta,
                    ratio=_safe_ratio(latest.pass_rate, baseline_pass_rate),
                    message=(
                        f"pass_rate dropped by {drop:.4f} "
                        f"({baseline_pass_rate:.4f} -> {latest.pass_rate:.4f})"
                    ),
                )
            )
        elif drop >= pass_rate_drop_warn:
            alerts.append(
                RegressionAlert(
                    metric="pass_rate",
                    severity="warning",
                    app_fixture_id=app_fixture_id,
                    adapter_exercised=adapter_exercised,
                    verification_tier=verification_tier,
                    baseline_value=baseline_pass_rate,
                    latest_value=latest.pass_rate,
                    delta=pass_rate_delta,
                    ratio=_safe_ratio(latest.pass_rate, baseline_pass_rate),
                    message=(
                        f"pass_rate dropped by {drop:.4f} "
                        f"({baseline_pass_rate:.4f} -> {latest.pass_rate:.4f})"
                    ),
                )
            )

        for metric_name, base_val, latest_val, delta, ratio in (
            ("p50_latency_ms", baseline_p50_ms, latest.p50_latency_ms, p50_delta, p50_ratio),
            ("p95_latency_ms", baseline_p95_ms, latest.p95_latency_ms, p95_delta, p95_ratio),
        ):
            if delta < latency_min_delta_ms:
                continue
            if ratio >= latency_ratio_critical:
                alerts.append(
                    RegressionAlert(
                        metric=metric_name,
                        severity="critical",
                        app_fixture_id=app_fixture_id,
                        adapter_exercised=adapter_exercised,
                        verification_tier=verification_tier,
                        baseline_value=base_val,
                        latest_value=latest_val,
                        delta=delta,
                        ratio=ratio,
                        message=(
                            f"{metric_name} regressed {ratio:.2f}x "
                            f"({base_val:.2f}ms -> {latest_val:.2f}ms, +{delta:.2f}ms)"
                        ),
                    )
                )
            elif ratio >= latency_ratio_warn:
                alerts.append(
                    RegressionAlert(
                        metric=metric_name,
                        severity="warning",
                        app_fixture_id=app_fixture_id,
                        adapter_exercised=adapter_exercised,
                        verification_tier=verification_tier,
                        baseline_value=base_val,
                        latest_value=latest_val,
                        delta=delta,
                        ratio=ratio,
                        message=(
                            f"{metric_name} regressed {ratio:.2f}x "
                            f"({base_val:.2f}ms -> {latest_val:.2f}ms, +{delta:.2f}ms)"
                        ),
                    )
                )

        return TrendSummary(
            app_fixture_id=app_fixture_id,
            adapter_exercised=adapter_exercised,
            verification_tier=verification_tier,
            run_count=run_count,
            baseline_run_id=baseline_run_id,
            latest_run_id=latest.run_id,
            baseline_pass_rate=baseline_pass_rate,
            latest_pass_rate=latest.pass_rate,
            pass_rate_delta=pass_rate_delta,
            baseline_p50_ms=baseline_p50_ms,
            latest_p50_ms=latest.p50_latency_ms,
            p50_latency_delta_ms=p50_delta,
            p50_latency_ratio=p50_ratio,
            baseline_p95_ms=baseline_p95_ms,
            latest_p95_ms=latest.p95_latency_ms,
            p95_latency_delta_ms=p95_delta,
            p95_latency_ratio=p95_ratio,
            regression_detected=bool(alerts),
            alerts=tuple(alerts),
        )

    def summarize_by_tier(self) -> dict[str, dict[str, Any]]:
        """Return strictly separated summaries for ``unit_verified`` and ``live_verified``."""
        all_entries = self.load_entries()
        result: dict[str, dict[str, Any]] = {}
        for tier in (VERIFICATION_TIER_UNIT, VERIFICATION_TIER_LIVE):
            tier_entries = [entry for entry in all_entries if entry.verification_tier == tier]
            cohort_keys = sorted(
                {(entry.app_fixture_id, entry.adapter_exercised) for entry in tier_entries}
            )
            cohorts = [
                self.compute_trend(
                    app_fixture_id=fixture_id,
                    adapter_exercised=adapter,
                    verification_tier=tier,
                )
                for fixture_id, adapter in cohort_keys
            ]
            result[tier] = {
                "run_count": len(tier_entries),
                "cohort_count": len(cohorts),
                "cohorts": cohorts,
            }
        return result


__all__ = [
    "VALID_VERIFICATION_TIERS",
    "VERIFICATION_TIER_LIVE",
    "VERIFICATION_TIER_UNIT",
    "CrucibleLeaderboard",
    "LeaderboardEntry",
    "RegressionAlert",
    "TrendSummary",
    "compute_percentiles",
    "entry_from_crucible_report",
    "provenance_to_verification_tier",
    "resolve_git_sha",
]
