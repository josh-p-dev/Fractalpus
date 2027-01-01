"""OTLP Fleet Telemetry Exporter (PEP 420 cell, pure stdlib).

Builds OTLP/HTTP JSON ``resourceMetrics`` payloads from fleet metrics and
``ExecutiveSwarmDigestV1`` digests, exports deterministic NDJSON files
atomically via ``fractalpus.fs_atomic.atomic_write_text``, parses
``Retry-After`` headers (seconds or HTTP-date), and pushes over HTTP with
exponential backoff and durable NDJSON spooling on failure.

Pure Python 3.10+ stdlib plus internal ``fractalpus.fs_atomic``.
"""

from __future__ import annotations

import email.utils
import itertools
import json
import math
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.fs_atomic import atomic_write_text
from fractalpus.telemetry_cells.bus_starvation_monitor import (
    StarvationAlertReport,
    starvation_report_to_otlp_metrics,
)

__all__ = [
    "OtlpHttpPusher",
    "OtlpMetricPoint",
    "OtlpPushResult",
    "build_otlp_resource_metrics",
    "bus_starvation_to_otlp_metrics",
    "digest_to_otlp_metrics",
    "export_otlp_ndjson",
    "parse_retry_after",
]

_VALID_METRIC_TYPES: frozenset[str] = frozenset({"gauge", "sum"})
_RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 503})
_DEFAULT_SERVICE_NAME = "fractalpus-fleet"


@dataclass(frozen=True)
class OtlpMetricPoint:
    """Single OTLP gauge or sum metric data point."""

    name: str
    value: int | float
    metric_type: str = "gauge"
    unit: str = ""
    description: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)
    timestamp_ns: int | None = None
    aggregation_temporality: int = 2
    is_monotonic: bool = True


@dataclass(frozen=True)
class OtlpPushResult:
    """Outcome of pushing an OTLP payload over HTTP (or spooling on failure)."""

    ok: bool
    status_code: int | None
    attempts: int
    retry_after_s: float | None = None
    spooled_path: str | None = None
    error: str | None = None
    dropped: int = 0


def _encode_any_value(value: Any) -> dict[str, Any]:
    """Encode a Python scalar into an OTLP AnyValue dictionary."""
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _encode_attributes(attrs: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {"key": str(key), "value": _encode_any_value(val)}
        for key, val in attrs.items()
    ]


def _coerce_metric_point(item: OtlpMetricPoint | Mapping[str, Any]) -> OtlpMetricPoint:
    if isinstance(item, OtlpMetricPoint):
        return item
    if isinstance(item, Mapping):
        raw_attrs = item.get("attributes")
        attrs = dict(raw_attrs) if isinstance(raw_attrs, Mapping) else {}
        return OtlpMetricPoint(
            name=str(item["name"]),
            value=item["value"],
            metric_type=str(item.get("metric_type", "gauge")),
            unit=str(item.get("unit", "")),
            description=str(item.get("description", "")),
            attributes=attrs,
            timestamp_ns=item.get("timestamp_ns"),
            aggregation_temporality=int(item.get("aggregation_temporality", 2)),
            is_monotonic=bool(item.get("is_monotonic", True)),
        )
    raise TypeError(f"Expected OtlpMetricPoint or Mapping, got {type(item).__name__}")


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def build_otlp_resource_metrics(
    metrics: Sequence[OtlpMetricPoint | Mapping[str, Any]],
    *,
    resource_attributes: Mapping[str, Any] | None = None,
    scope_name: str = "fractalpus.fleet",
    scope_version: str = "1.0.0",
    timestamp_ns: int | None = None,
) -> dict[str, Any]:
    """Build an OTLP/HTTP JSON ``resourceMetrics`` envelope."""
    res_attrs: dict[str, Any] = (
        dict(resource_attributes) if resource_attributes is not None else {}
    )
    if "service.name" not in res_attrs:
        res_attrs["service.name"] = _DEFAULT_SERVICE_NAME

    default_ns = timestamp_ns if timestamp_ns is not None else time.time_ns()
    encoded_metrics: list[dict[str, Any]] = []

    for raw_item in metrics:
        point = _coerce_metric_point(raw_item)
        if point.metric_type not in _VALID_METRIC_TYPES:
            raise ValueError(
                f"Invalid metric_type {point.metric_type!r}; expected one of "
                f"{sorted(_VALID_METRIC_TYPES)}"
            )
        if isinstance(point.value, bool) or not isinstance(point.value, (int, float)):
            raise TypeError(
                f"Metric {point.name!r} value must be int or float (not bool), "
                f"got {type(point.value).__name__}"
            )

        ns = point.timestamp_ns if point.timestamp_ns is not None else default_ns
        data_point: dict[str, Any] = {
            "timeUnixNano": str(int(ns)),
            "attributes": _encode_attributes(point.attributes),
        }
        if isinstance(point.value, int):
            data_point["asInt"] = str(point.value)
        else:
            data_point["asDouble"] = float(point.value)

        metric_entry: dict[str, Any] = {"name": point.name}
        if point.description:
            metric_entry["description"] = point.description
        if point.unit:
            metric_entry["unit"] = point.unit

        if point.metric_type == "gauge":
            metric_entry["gauge"] = {"dataPoints": [data_point]}
        else:
            metric_entry["sum"] = {
                "aggregationTemporality": int(point.aggregation_temporality),
                "isMonotonic": bool(point.is_monotonic),
                "dataPoints": [data_point],
            }

        encoded_metrics.append(metric_entry)

    return {
        "resourceMetrics": [
            {
                "resource": {"attributes": _encode_attributes(res_attrs)},
                "scopeMetrics": [
                    {
                        "scope": {"name": scope_name, "version": scope_version},
                        "metrics": encoded_metrics,
                    }
                ],
            }
        ]
    }


def export_otlp_ndjson(
    payloads: Mapping[str, Any] | Sequence[Mapping[str, Any]],
    path: Path | str,
) -> Path:
    """Atomically write one or more OTLP payloads as deterministic NDJSON."""
    target = Path(path)
    items: Sequence[Mapping[str, Any]]
    if isinstance(payloads, Mapping):
        items = (payloads,)
    else:
        items = payloads

    if not items:
        atomic_write_text(target, "", encoding="utf-8")
        return target

    lines = [
        json.dumps(item, separators=(",", ":"), sort_keys=True, ensure_ascii=False)
        for item in items
    ]
    atomic_write_text(target, "\n".join(lines) + "\n", encoding="utf-8")
    return target


def parse_retry_after(
    value: str | float | None,
    *,
    now: datetime | None = None,
) -> float | None:
    """Parse an HTTP ``Retry-After`` value (delay seconds or HTTP-date)."""
    if value is None or isinstance(value, bool):
        return None

    if isinstance(value, (int, float)):
        float_val = float(value)
        if not math.isfinite(float_val):
            return None
        return max(0.0, float_val)

    text = str(value).strip()
    if not text:
        return None

    try:
        float_val = float(text)
    except ValueError:
        float_val = math.nan
    else:
        if not math.isfinite(float_val):
            return None
        return max(0.0, float_val)

    try:
        parsed_dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None

    if parsed_dt is None:
        return None

    if parsed_dt.tzinfo is None:
        parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)

    ref_now = now if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)

    return max(0.0, (parsed_dt - ref_now).total_seconds())


def digest_to_otlp_metrics(digest: Any) -> list[OtlpMetricPoint]:
    """Convert an ``ExecutiveSwarmDigestV1``-like object or mapping to OTLP metrics."""
    to_dict_fn = getattr(digest, "to_dict", None)
    if callable(to_dict_fn):
        data = to_dict_fn()
    elif isinstance(digest, Mapping):
        data = digest
    else:
        raise TypeError(
            f"Expected digest mapping or object with to_dict(), got {type(digest).__name__}"
        )

    trains = data.get("trains")
    trains_count = len(trains) if isinstance(trains, Sequence) and not isinstance(trains, (str, bytes)) else 0

    raw_prs = data.get("total_prs_merged", 0)
    total_prs = int(raw_prs) if isinstance(raw_prs, int) and not isinstance(raw_prs, bool) else 0

    raw_epics = data.get("total_epics_closed", 0)
    total_epics = int(raw_epics) if isinstance(raw_epics, int) and not isinstance(raw_epics, bool) else 0

    releases = data.get("release_cadence")
    releases_count = (
        len(releases) if isinstance(releases, Sequence) and not isinstance(releases, (str, bytes)) else 0
    )

    points: list[OtlpMetricPoint] = [
        OtlpMetricPoint(
            name="fractalpus.fleet.trains.count",
            value=trains_count,
            metric_type="gauge",
            unit="1",
            description="Number of reported merge trains.",
        ),
        OtlpMetricPoint(
            name="fractalpus.fleet.prs.merged",
            value=total_prs,
            metric_type="sum",
            unit="1",
            description="Total pull requests merged across reported trains.",
            aggregation_temporality=2,
            is_monotonic=True,
        ),
        OtlpMetricPoint(
            name="fractalpus.fleet.epics.closed",
            value=total_epics,
            metric_type="sum",
            unit="1",
            description="Total closed epics recorded in the digest.",
            aggregation_temporality=2,
            is_monotonic=True,
        ),
        OtlpMetricPoint(
            name="fractalpus.fleet.releases.count",
            value=releases_count,
            metric_type="gauge",
            unit="1",
            description="Number of releases recorded in the cadence.",
        ),
    ]

    fleet_sla = data.get("fleet_sla")
    if isinstance(fleet_sla, Mapping):
        if _is_real_number(fleet_sla.get("fleet_p99_ms")):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.p99_ms",
                    value=fleet_sla["fleet_p99_ms"],
                    metric_type="gauge",
                    unit="ms",
                    description="Worst-case fleet P99 latency in milliseconds.",
                )
            )
        if _is_real_number(fleet_sla.get("p99_budget_ms")):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.p99_budget_ms",
                    value=fleet_sla["p99_budget_ms"],
                    metric_type="gauge",
                    unit="ms",
                    description="Fleet P99 latency budget in milliseconds.",
                )
            )
        if _is_real_number(fleet_sla.get("ci_first_pass_rate")):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.ci_first_pass_rate",
                    value=fleet_sla["ci_first_pass_rate"],
                    metric_type="gauge",
                    unit="1",
                    description="Fleet CI first-pass success rate.",
                )
            )
        if _is_real_number(fleet_sla.get("error_budget_remaining")):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.error_budget_remaining",
                    value=fleet_sla["error_budget_remaining"],
                    metric_type="gauge",
                    unit="1",
                    description="Remaining fleet error budget fraction.",
                )
            )

        repos = fleet_sla.get("repos")
        repo_count_raw = fleet_sla.get("repo_count")
        if isinstance(repos, Sequence) and not isinstance(repos, (str, bytes)):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.repo_count",
                    value=len(repos),
                    metric_type="gauge",
                    unit="1",
                    description="Number of repositories included in fleet SLA aggregation.",
                )
            )
        elif isinstance(repo_count_raw, int) and not isinstance(repo_count_raw, bool):
            points.append(
                OtlpMetricPoint(
                    name="fractalpus.fleet.sla.repo_count",
                    value=repo_count_raw,
                    metric_type="gauge",
                    unit="1",
                    description="Number of repositories included in fleet SLA aggregation.",
                )
            )

    return points


def bus_starvation_to_otlp_metrics(
    report: StarvationAlertReport,
) -> list[OtlpMetricPoint]:
    """Convert a ``StarvationAlertReport`` into ``OtlpMetricPoint`` entries."""
    return [
        _coerce_metric_point(item)
        for item in starvation_report_to_otlp_metrics(report)
    ]


class OtlpHttpPusher:
    """Push OTLP JSON payloads to an HTTP(S) collector with retry and NDJSON spooling."""

    def __init__(
        self,
        endpoint: str,
        *,
        headers: Mapping[str, str] | None = None,
        timeout_s: float = 10.0,
        retry_attempts: int = 3,
        base_backoff_s: float = 0.5,
        spool_dir: Path | str | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        urlopen_fn: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if not endpoint.startswith(("http://", "https://")):
            raise ValueError(
                f"OTLP endpoint must start with http:// or https://, got {endpoint!r}"
            )
        self.endpoint = endpoint
        self.headers = dict(headers) if headers is not None else {}
        self.timeout_s = float(timeout_s)
        self.retry_attempts = int(retry_attempts)
        self.base_backoff_s = float(base_backoff_s)
        self.spool_dir = Path(spool_dir) if spool_dir is not None else None
        self.sleep_fn = sleep_fn
        self.urlopen_fn = urlopen_fn
        self._spool_seq = itertools.count(1)

    def _next_spool_path(self) -> Path:
        assert self.spool_dir is not None
        seq = next(self._spool_seq)
        return self.spool_dir / f"otlp_spool_{time.time_ns()}_{seq}.ndjson"

    def _handle_failure(
        self,
        payload: Mapping[str, Any],
        *,
        allow_spool: bool,
        status_code: int | None,
        attempts: int,
        retry_after_s: float | None,
        error: str | None,
    ) -> OtlpPushResult:
        if allow_spool and self.spool_dir is not None:
            spooled = export_otlp_ndjson(payload, self._next_spool_path())
            return OtlpPushResult(
                ok=False,
                status_code=status_code,
                attempts=attempts,
                retry_after_s=retry_after_s,
                spooled_path=str(spooled),
                error=error,
                dropped=0,
            )
        return OtlpPushResult(
            ok=False,
            status_code=status_code,
            attempts=attempts,
            retry_after_s=retry_after_s,
            spooled_path=None,
            error=error,
            dropped=1,
        )

    def _push_internal(
        self,
        payload: Mapping[str, Any],
        *,
        allow_spool: bool,
    ) -> OtlpPushResult:
        body = json.dumps(
            payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False
        ).encode("utf-8")
        req_headers = {"Content-Type": "application/json", **self.headers}

        max_attempts = max(0, self.retry_attempts) + 1
        last_status: int | None = None
        last_retry_after: float | None = None
        last_error: str | None = None
        attempts_made = 0

        for attempt in range(1, max_attempts + 1):
            attempts_made = attempt
            request = urllib.request.Request(
                self.endpoint,
                data=body,
                headers=req_headers,
                method="POST",
            )
            try:
                with self.urlopen_fn(request, timeout=self.timeout_s) as resp:
                    status = getattr(resp, "status", None)
                    if status is None:
                        getcode = getattr(resp, "getcode", None)
                        if callable(getcode):
                            status = getcode()
                    last_status = int(status) if status is not None else None
                    if last_status is not None and 200 <= last_status < 300:
                        return OtlpPushResult(
                            ok=True,
                            status_code=last_status,
                            attempts=attempt,
                            retry_after_s=last_retry_after,
                            spooled_path=None,
                            error=None,
                            dropped=0,
                        )
                    last_error = f"Unexpected HTTP status: {last_status}"
                    if last_status in _RETRYABLE_HTTP_CODES:
                        resp_headers = getattr(resp, "headers", None)
                        raw_retry = (
                            resp_headers.get("Retry-After")
                            if resp_headers is not None
                            else None
                        )
                        parsed = parse_retry_after(raw_retry)
                        last_retry_after = parsed
                        if attempt <= self.retry_attempts:
                            delay = (
                                parsed
                                if parsed is not None
                                else self.base_backoff_s * (2 ** (attempt - 1))
                            )
                            self.sleep_fn(delay)
                            continue
                    break
            except urllib.error.HTTPError as exc:
                last_status = int(exc.code)
                last_error = str(exc)
                if last_status in _RETRYABLE_HTTP_CODES:
                    raw_retry = (
                        exc.headers.get("Retry-After")
                        if exc.headers is not None
                        else None
                    )
                    parsed = parse_retry_after(raw_retry)
                    last_retry_after = parsed
                    if attempt <= self.retry_attempts:
                        delay = (
                            parsed
                            if parsed is not None
                            else self.base_backoff_s * (2 ** (attempt - 1))
                        )
                        self.sleep_fn(delay)
                        continue
                break
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                last_error = str(exc)
                if attempt <= self.retry_attempts:
                    delay = self.base_backoff_s * (2 ** (attempt - 1))
                    self.sleep_fn(delay)
                    continue
                break

        return self._handle_failure(
            payload,
            allow_spool=allow_spool,
            status_code=last_status,
            attempts=attempts_made,
            retry_after_s=last_retry_after,
            error=last_error,
        )

    def push(self, payload: Mapping[str, Any]) -> OtlpPushResult:
        """Push a single OTLP payload, spooling to disk if delivery fails."""
        return self._push_internal(payload, allow_spool=True)

    def flush_spool(self) -> list[OtlpPushResult]:
        """Attempt to deliver all spooled ``*.ndjson`` files without re-spooling."""
        if self.spool_dir is None or not self.spool_dir.exists():
            return []

        results: list[OtlpPushResult] = []
        for spool_file in sorted(self.spool_dir.glob("*.ndjson")):
            if not spool_file.is_file():
                continue
            raw_text = spool_file.read_text(encoding="utf-8")
            lines = [line for line in raw_text.splitlines() if line.strip()]
            file_ok = True
            for line in lines:
                try:
                    obj = json.loads(line)
                except ValueError as exc:
                    results.append(
                        OtlpPushResult(
                            ok=False,
                            status_code=None,
                            attempts=0,
                            error=str(exc),
                            dropped=1,
                        )
                    )
                    file_ok = False
                    continue
                res = self._push_internal(obj, allow_spool=False)
                results.append(res)
                if not res.ok:
                    file_ok = False
            if file_ok:
                spool_file.unlink()
        return results
