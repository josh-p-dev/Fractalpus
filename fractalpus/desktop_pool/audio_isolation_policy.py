"""Per-seat virtual audio endpoint isolation and clip/silence verification policy.

Pure-stdlib policy layer backed by ``audio_route_s0`` and ``wasapi_meter_s0``
bridge validation. Read-only telemetry enforcement with fail-closed gate helper.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.desktop_pool.clipboard_focus_isolation_guard import (
    ClipboardFocusIsolationPolicy,
    evaluate_clipboard_focus_isolation,
)
from fractalpus.desktop_pool.native_audio_route_bridge import validate_audio_routes
from fractalpus.desktop_pool.native_wasapi_meter_bridge import (
    CLIPPING_THRESHOLD,
    validate_meters,
)

_ISOLATION_BREAKING_REASONS = frozenset(
    {
        "leak_to_primary",
        "endpoint_mismatch",
        "endpoint_collision",
        "meter_leak",
        "invalid_meter_sample",
    }
)


class AudioIsolationError(ValueError):
    """Raised when audio isolation policy verification fails closed."""

    def __init__(self, verdict: dict[str, Any], message: str | None = None) -> None:
        self.verdict = verdict
        codes = ", ".join(verdict.get("reason_codes", [])) or "unknown"
        count = len(verdict.get("violations", []))
        detail = message or (
            f"Audio isolation policy failed closed ({count} violation(s): {codes})"
        )
        super().__init__(detail)


@dataclass(frozen=True)
class AudioIsolationPolicy:
    """Configuration for per-seat virtual audio isolation checks."""

    clip_threshold: float = CLIPPING_THRESHOLD
    noise_floor: float = 0.005
    stale_after_ms: int = 1000
    expect_active_audio: bool = False
    disallow_shared_endpoints: bool = True
    force_python: bool = False


@dataclass(frozen=True)
class AudioIsolationVerdict:
    """Deterministic structured verdict returned by ``evaluate_audio_isolation``."""

    ok: bool
    isolated: bool
    violations: list[dict[str, Any]] = field(default_factory=list)
    seat_reports: list[dict[str, Any]] = field(default_factory=list)
    meter_summary: dict[str, Any] | None = None
    route_validation: dict[str, Any] = field(default_factory=dict)
    reason_codes: list[str] = field(default_factory=list)
    clipboard_focus_verdict: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize verdict to a plain JSON-compatible dictionary."""
        return {
            "ok": self.ok,
            "isolated": self.isolated,
            "violations": list(self.violations),
            "seat_reports": list(self.seat_reports),
            "meter_summary": dict(self.meter_summary) if self.meter_summary is not None else None,
            "route_validation": dict(self.route_validation),
            "reason_codes": list(self.reason_codes),
            "clipboard_focus_verdict": (
                dict(self.clipboard_focus_verdict)
                if self.clipboard_focus_verdict is not None
                else None
            ),
        }


def _finite_peak(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        peak = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(peak) or peak < 0.0 or peak > 1.0:
        return None
    return peak


def _collect_route_checks(
    route_validation: dict[str, Any],
    *,
    disallow_shared_endpoints: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    violations: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = [
        *list(route_validation.get("valid", [])),
        *list(route_validation.get("invalid", [])),
    ]

    endpoint_to_seats: dict[str, list[str]] = {}
    for entry in entries:
        endpoint_id = str(entry.get("endpoint_id", "")).strip()
        seat_id = str(entry.get("seat_id", "")).strip()
        if endpoint_id and seat_id:
            seats = endpoint_to_seats.setdefault(endpoint_id, [])
            if seat_id not in seats:
                seats.append(seat_id)

        reason = str(entry.get("reason", "ok"))
        status = str(entry.get("status", "valid"))
        if status != "valid":
            violations.append(
                {
                    "reason": reason,
                    "source": "route",
                    "pid": int(entry.get("pid", 0)),
                    "seat_id": seat_id,
                    "endpoint_id": endpoint_id,
                    "expected_endpoint_id": str(entry.get("expected_endpoint_id", "")),
                }
            )

    colliding_endpoints: set[str] = set()
    if disallow_shared_endpoints:
        for endpoint_id, seats in sorted(endpoint_to_seats.items()):
            if len(seats) > 1:
                colliding_endpoints.add(endpoint_id)
                violations.append(
                    {
                        "reason": "endpoint_collision",
                        "source": "route",
                        "endpoint_id": endpoint_id,
                        "seat_ids": sorted(seats),
                    }
                )

    seat_reports: list[dict[str, Any]] = []
    for entry in entries:
        endpoint_id = str(entry.get("endpoint_id", "")).strip()
        reason = str(entry.get("reason", "ok"))
        status = str(entry.get("status", "valid"))
        has_collision = endpoint_id in colliding_endpoints
        seat_ok = status == "valid" and not has_collision
        seat_reports.append(
            {
                "pid": int(entry.get("pid", 0)),
                "seat_id": str(entry.get("seat_id", "")),
                "endpoint_id": endpoint_id,
                "expected_endpoint_id": str(entry.get("expected_endpoint_id", "")),
                "status": "valid" if seat_ok else "invalid",
                "reason": "endpoint_collision" if (status == "valid" and has_collision) else reason,
                "muted": bool(entry.get("muted", False)),
                "isolated": seat_ok and reason not in _ISOLATION_BREAKING_REASONS,
            }
        )

    return violations, seat_reports


def _collect_meter_checks(
    meter_samples: list[dict[str, Any]],
    *,
    now_ms: int,
    target_pids: list[int],
    policy: AudioIsolationPolicy,
    meter_binary_path: str | Path | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    meter_summary = validate_meters(
        now_ms=int(now_ms),
        stale_after_ms=int(policy.stale_after_ms),
        noise_floor=float(policy.noise_floor),
        target_pids=target_pids,
        samples=meter_samples,
        binary_path=meter_binary_path,
        force_python=policy.force_python,
    )
    violations: list[dict[str, Any]] = []

    clipping_pids = list(meter_summary.get("clipping_pids", []))
    for sample in meter_samples:
        peak = _finite_peak(sample.get("peak"))
        if peak is not None and peak >= float(policy.clip_threshold):
            pid = int(sample.get("pid", 0))
            if pid not in clipping_pids:
                clipping_pids.append(pid)

    if clipping_pids:
        violations.append(
            {
                "reason": "audio_clipping",
                "source": "meter",
                "pids": clipping_pids,
                "clip_threshold": float(policy.clip_threshold),
            }
        )

    leak_pids = list(meter_summary.get("leak_pids", []))
    if leak_pids:
        violations.append(
            {
                "reason": "meter_leak",
                "source": "meter",
                "pids": leak_pids,
            }
        )

    invalid_pids = list(meter_summary.get("invalid_pids", []))
    if invalid_pids:
        violations.append(
            {
                "reason": "invalid_meter_sample",
                "source": "meter",
                "pids": invalid_pids,
            }
        )

    stale_count = int(meter_summary.get("stale_count", 0))
    if stale_count > 0:
        violations.append(
            {
                "reason": "stale_meter_sample",
                "source": "meter",
                "stale_count": stale_count,
            }
        )

    if policy.expect_active_audio:
        has_audible = any(
            str(sample.get("state", "")) == "active"
            and not bool(sample.get("muted", False))
            and (peak := _finite_peak(sample.get("peak"))) is not None
            and peak > float(policy.noise_floor)
            for sample in meter_samples
        )
        if not has_audible:
            violations.append(
                {
                    "reason": "unexpected_silence",
                    "source": "meter",
                    "noise_floor": float(policy.noise_floor),
                }
            )

    return meter_summary, violations


def evaluate_audio_isolation(
    routes: list[dict[str, Any]],
    *,
    meter_samples: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
    target_pids: list[int] | None = None,
    policy: AudioIsolationPolicy | None = None,
    audio_binary_path: str | Path | None = None,
    meter_binary_path: str | Path | None = None,
    clipboard_focus_snapshots: list[dict[str, Any]] | None = None,
    clipboard_focus_policy: ClipboardFocusIsolationPolicy | None = None,
) -> dict[str, Any]:
    """Evaluate per-seat virtual audio isolation across routes and optional meters."""
    pol = policy if policy is not None else AudioIsolationPolicy()
    route_validation = validate_audio_routes(
        list(routes),
        binary_path=audio_binary_path,
        force_python=pol.force_python,
    )
    violations, seat_reports = _collect_route_checks(
        route_validation,
        disallow_shared_endpoints=pol.disallow_shared_endpoints,
    )

    meter_summary: dict[str, Any] | None = None
    if meter_samples is not None:
        effective_now_ms = (
            int(now_ms)
            if now_ms is not None
            else max((int(s.get("timestamp_ms", 0)) for s in meter_samples), default=0)
        )
        effective_targets = (
            [int(pid) for pid in target_pids]
            if target_pids is not None
            else [int(r.get("pid", 0)) for r in routes if int(r.get("pid", 0)) > 0]
        )
        meter_summary, meter_violations = _collect_meter_checks(
            list(meter_samples),
            now_ms=effective_now_ms,
            target_pids=effective_targets,
            policy=pol,
            meter_binary_path=meter_binary_path,
        )
        violations.extend(meter_violations)

    clipboard_focus_verdict: dict[str, Any] | None = None
    if clipboard_focus_snapshots is not None:
        clipboard_focus_verdict = evaluate_clipboard_focus_isolation(
            clipboard_focus_snapshots,
            policy=clipboard_focus_policy,
        )
        violations.extend(clipboard_focus_verdict.get("violations", []))

    reason_codes = sorted({str(v.get("reason", "")) for v in violations if v.get("reason")})
    route_ok = bool(route_validation.get("ok", False))
    cf_ok = (
        True
        if clipboard_focus_verdict is None
        else (
            bool(clipboard_focus_verdict.get("ok", False))
            and bool(clipboard_focus_verdict.get("isolated", False))
        )
    )
    ok = route_ok and len(violations) == 0 and cf_ok
    isolated = cf_ok and not any(code in _ISOLATION_BREAKING_REASONS for code in reason_codes)

    verdict = AudioIsolationVerdict(
        ok=ok,
        isolated=isolated,
        violations=violations,
        seat_reports=seat_reports,
        meter_summary=meter_summary,
        route_validation=route_validation,
        reason_codes=reason_codes,
        clipboard_focus_verdict=clipboard_focus_verdict,
    )
    return verdict.to_dict()


def assert_audio_isolated(
    routes: list[dict[str, Any]],
    *,
    meter_samples: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
    target_pids: list[int] | None = None,
    policy: AudioIsolationPolicy | None = None,
    audio_binary_path: str | Path | None = None,
    meter_binary_path: str | Path | None = None,
    clipboard_focus_snapshots: list[dict[str, Any]] | None = None,
    clipboard_focus_policy: ClipboardFocusIsolationPolicy | None = None,
) -> dict[str, Any]:
    """Fail closed by raising ``AudioIsolationError`` when audio is not isolated."""
    verdict = evaluate_audio_isolation(
        routes,
        meter_samples=meter_samples,
        now_ms=now_ms,
        target_pids=target_pids,
        policy=policy,
        audio_binary_path=audio_binary_path,
        meter_binary_path=meter_binary_path,
        clipboard_focus_snapshots=clipboard_focus_snapshots,
        clipboard_focus_policy=clipboard_focus_policy,
    )
    if not verdict["ok"] or not verdict["isolated"]:
        raise AudioIsolationError(verdict)
    return verdict
