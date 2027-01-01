"""Behavioral and adversarial tests for EN-1 #8797 OTLP Fleet Exporter.

Pure pytest + Python 3.10+ stdlib (zero external deps, zero mock-tautologies).
Covers OTLP payload construction, canonical UTF-8 NDJSON export, Retry-After
parsing, HTTP 429 backoff/retry/spooling/flush, non-retryable HTTP errors,
PEP 420 namespace hygiene, anti-cap hygiene, Python 3.10 datetime hygiene, and
real wiring in ``executive_swarm_digest.export_executive_swarm_digest``.
"""

from __future__ import annotations

import email.message
import email.utils
import io
import json
import re
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from fractalpus.hud.executive_swarm_digest import (
    build_executive_swarm_digest,
    export_executive_swarm_digest,
)
from fractalpus.telemetry_cells.otlp_fleet_exporter import (
    OtlpHttpPusher,
    OtlpMetricPoint,
    OtlpPushResult,
    build_otlp_resource_metrics,
    digest_to_otlp_metrics,
    export_otlp_ndjson,
    parse_retry_after,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_EXPORTER_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "otlp_fleet_exporter.py"
_DIGEST_PATH = _REPO_ROOT / "fractalpus" / "hud" / "executive_swarm_digest.py"
_TEST_PATH = Path(__file__).resolve()
_NAMESPACE_INIT_PATH = _REPO_ROOT / "fractalpus" / "telemetry_cells" / "__init__.py"


class _FakeHttpResponse:
    """Minimal context-managed HTTP response for injected ``urlopen_fn``."""

    def __init__(self, status: int = 200, body: bytes = b"{}") -> None:
        self.status = status
        self._body = body

    def getcode(self) -> int:
        return self.status

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHttpResponse:  # noqa: PYI034
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return False


def _make_http_error(
    code: int,
    *,
    retry_after: str | None = None,
    url: str = "https://otlp.example.invalid/v1/metrics",
    msg: str = "HTTP error",
) -> urllib.error.HTTPError:
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError(
        url=url,
        code=code,
        msg=msg,
        hdrs=headers,
        fp=io.BytesIO(b""),
    )


def _find_attr(attrs: list[dict[str, Any]], key: str) -> dict[str, Any]:
    for item in attrs:
        if item.get("key") == key:
            return item["value"]
    raise AssertionError(f"Attribute {key!r} not found in {attrs!r}")


def test_build_otlp_resource_metrics_valid_structure_and_types() -> None:
    fixed_ts = 1_700_000_000_123_456_789
    point_ts = 1_700_000_001_000_000_000
    points = [
        OtlpMetricPoint(
            name="fractalpus.fleet.trains.count",
            value=3,
            metric_type="gauge",
            unit="1",
            description="Active merge trains",
            attributes={
                "env": "prod",
                "ok": True,
                "attempt": 2,
                "ratio": 0.75,
            },
        ),
        OtlpMetricPoint(
            name="fractalpus.fleet.prs.merged",
            value=12.5,
            metric_type="sum",
            unit="1",
            description="Merged pull requests",
            attributes={"repo": "example-repo"},
            timestamp_ns=point_ts,
            aggregation_temporality=2,
            is_monotonic=True,
        ),
    ]

    payload = build_otlp_resource_metrics(
        points,
        resource_attributes={"deployment.environment": "staging", "fleet.active": True},
        scope_name="fractalpus.fleet.test",
        scope_version="2.0.0",
        timestamp_ns=fixed_ts,
    )

    assert "resourceMetrics" in payload
    assert len(payload["resourceMetrics"]) == 1
    rm = payload["resourceMetrics"][0]

    resource_attrs = rm["resource"]["attributes"]
    assert _find_attr(resource_attrs, "service.name") == {"stringValue": "fractalpus-fleet"}
    assert _find_attr(resource_attrs, "deployment.environment") == {"stringValue": "staging"}
    assert _find_attr(resource_attrs, "fleet.active") == {"boolValue": True}

    assert len(rm["scopeMetrics"]) == 1
    sm = rm["scopeMetrics"][0]
    assert sm["scope"]["name"] == "fractalpus.fleet.test"
    assert sm["scope"]["version"] == "2.0.0"

    metrics_by_name = {m["name"]: m for m in sm["metrics"]}
    assert set(metrics_by_name) == {
        "fractalpus.fleet.trains.count",
        "fractalpus.fleet.prs.merged",
    }

    gauge_metric = metrics_by_name["fractalpus.fleet.trains.count"]
    assert gauge_metric["unit"] == "1"
    assert gauge_metric["description"] == "Active merge trains"
    assert "gauge" in gauge_metric
    gauge_dp = gauge_metric["gauge"]["dataPoints"][0]
    assert gauge_dp["asInt"] == str(3)
    assert isinstance(gauge_dp["asInt"], str)
    assert gauge_dp["timeUnixNano"] == str(fixed_ts)
    assert isinstance(gauge_dp["timeUnixNano"], str)
    assert _find_attr(gauge_dp["attributes"], "env") == {"stringValue": "prod"}
    assert _find_attr(gauge_dp["attributes"], "ok") == {"boolValue": True}
    assert _find_attr(gauge_dp["attributes"], "attempt") == {"intValue": "2"}
    assert _find_attr(gauge_dp["attributes"], "ratio") == {"doubleValue": 0.75}

    sum_metric = metrics_by_name["fractalpus.fleet.prs.merged"]
    assert "sum" in sum_metric
    assert sum_metric["sum"]["aggregationTemporality"] == 2
    assert sum_metric["sum"]["isMonotonic"] is True
    sum_dp = sum_metric["sum"]["dataPoints"][0]
    assert sum_dp["asDouble"] == 12.5
    assert isinstance(sum_dp["asDouble"], float)
    assert sum_dp["timeUnixNano"] == str(point_ts)
    assert _find_attr(sum_dp["attributes"], "repo") == {"stringValue": "example-repo"}


def test_build_otlp_resource_metrics_rejects_invalid_metric_type_and_bool_value() -> None:
    with pytest.raises(ValueError, match="metric_type|histogram"):
        build_otlp_resource_metrics(
            [OtlpMetricPoint(name="bad.type", value=1, metric_type="histogram")]
        )

    with pytest.raises((TypeError, ValueError)):
        build_otlp_resource_metrics([OtlpMetricPoint(name="bad.bool.true", value=True)])  # type: ignore[arg-type]

    with pytest.raises((TypeError, ValueError)):
        build_otlp_resource_metrics([OtlpMetricPoint(name="bad.bool.false", value=False)])  # type: ignore[arg-type]


def test_export_otlp_ndjson_canonical_utf8_no_bom(tmp_path: Path) -> None:
    p1 = build_otlp_resource_metrics([OtlpMetricPoint(name="m.one", value=1)], timestamp_ns=100)
    p2 = build_otlp_resource_metrics([OtlpMetricPoint(name="m.two", value=2.5)], timestamp_ns=200)

    single_path = tmp_path / "single.ndjson"
    returned_single = export_otlp_ndjson(p1, single_path)
    assert returned_single == single_path
    raw_single = single_path.read_bytes()
    assert not raw_single.startswith(b"\xef\xbb\xbf")
    assert raw_single.endswith(b"\n")
    single_lines = raw_single.decode("utf-8").splitlines()
    assert len(single_lines) == 1
    assert ": " not in single_lines[0]
    assert ", " not in single_lines[0]
    assert json.loads(single_lines[0]) == p1

    multi_path = tmp_path / "multi.ndjson"
    export_otlp_ndjson([p1, p2], multi_path)
    raw_multi = multi_path.read_bytes()
    assert not raw_multi.startswith(b"\xef\xbb\xbf")
    assert raw_multi.endswith(b"\n")
    multi_lines = raw_multi.decode("utf-8").splitlines()
    assert len(multi_lines) == 2
    assert json.loads(multi_lines[0]) == p1
    assert json.loads(multi_lines[1]) == p2

    empty_path = tmp_path / "empty.ndjson"
    export_otlp_ndjson([], empty_path)
    assert empty_path.exists()
    raw_empty = empty_path.read_bytes()
    assert not raw_empty.startswith(b"\xef\xbb\xbf")
    assert raw_empty == b""


def test_parse_retry_after_handles_numbers_http_dates_and_invalid_inputs() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    future_hdr = email.utils.format_datetime(now + timedelta(seconds=15), usegmt=True)
    past_hdr = email.utils.format_datetime(now - timedelta(seconds=30), usegmt=True)

    assert parse_retry_after(2) == 2.0
    assert parse_retry_after(1.5) == 1.5
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after(" 4.25 ") == 4.25
    assert parse_retry_after(-5) == 0.0
    assert parse_retry_after("-2.5") == 0.0
    assert parse_retry_after(future_hdr, now=now) == 15.0
    assert parse_retry_after(past_hdr, now=now) == 0.0

    for bad in (None, True, False, "", "not-a-date", "nan", "inf", "-inf", [], {}):
        assert parse_retry_after(bad, now=now) is None


def test_http_429_with_retry_after_honors_delay_and_spools_without_drop(tmp_path: Path) -> None:
    sleeps: list[float] = []
    calls: list[Any] = []
    spool_dir = tmp_path / "spool"

    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        calls.append(req)
        raise _make_http_error(429, retry_after="2", msg="Too Many Requests")

    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=3,
        base_backoff_s=0.5,
        spool_dir=spool_dir,
        sleep_fn=sleeps.append,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.test", value=7)])
    result = pusher.push(payload)

    assert isinstance(result, OtlpPushResult)
    assert result.ok is False
    assert result.status_code == 429
    assert result.attempts == 4
    assert result.retry_after_s == 2.0
    assert result.dropped == 0
    assert sleeps == [2.0, 2.0, 2.0]
    assert len(calls) == 4

    assert result.spooled_path is not None
    spooled_file = Path(result.spooled_path)
    assert spooled_file.exists()
    raw = spooled_file.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    parsed_lines = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    assert parsed_lines == [payload]


def test_http_429_without_retry_after_uses_exponential_backoff(tmp_path: Path) -> None:
    sleeps: list[float] = []

    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        raise _make_http_error(429, retry_after=None, msg="Too Many Requests")

    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=4,
        base_backoff_s=0.25,
        spool_dir=tmp_path / "spool",
        sleep_fn=sleeps.append,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.backoff", value=1)])
    result = pusher.push(payload)

    assert result.ok is False
    assert result.status_code == 429
    assert result.attempts == 5
    assert result.dropped == 0
    assert sleeps == [0.25, 0.5, 1.0, 2.0]


def test_http_429_then_200_succeeds_without_spooling(tmp_path: Path) -> None:
    sleeps: list[float] = []
    spool_dir = tmp_path / "spool"
    outcomes: list[Any] = [
        _make_http_error(429, retry_after="1", msg="Rate Limited"),
        _FakeHttpResponse(status=200),
    ]

    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=3,
        base_backoff_s=0.5,
        spool_dir=spool_dir,
        sleep_fn=sleeps.append,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.recover", value=42)])
    result = pusher.push(payload)

    assert result.ok is True
    assert result.status_code == 200
    assert result.attempts == 2
    assert result.spooled_path is None
    assert result.dropped == 0
    assert sleeps == [1.0]
    if spool_dir.exists():
        assert list(spool_dir.glob("*.ndjson")) == []


def test_failure_without_spool_dir_reports_dropped_one() -> None:
    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        raise _make_http_error(429, retry_after="0", msg="Rate Limited")

    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=2,
        base_backoff_s=0.1,
        spool_dir=None,
        sleep_fn=lambda _s: None,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.drop", value=1)])
    result = pusher.push(payload)

    assert result.ok is False
    assert result.status_code == 429
    assert result.spooled_path is None
    assert result.dropped == 1


def test_non_retryable_http_400_does_not_retry_and_spools(tmp_path: Path) -> None:
    sleeps: list[float] = []
    attempts = 0

    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        nonlocal attempts
        attempts += 1
        raise _make_http_error(400, msg="Bad Request")

    spool_dir = tmp_path / "spool"
    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=3,
        base_backoff_s=0.5,
        spool_dir=spool_dir,
        sleep_fn=sleeps.append,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.bad", value=1)])
    result = pusher.push(payload)

    assert result.ok is False
    assert result.status_code == 400
    assert result.attempts == 1
    assert attempts == 1
    assert sleeps == []
    assert result.dropped == 0
    assert result.spooled_path is not None
    assert Path(result.spooled_path).exists()


def test_flush_spool_keeps_on_failure_and_deletes_only_after_200(tmp_path: Path) -> None:
    spool_dir = tmp_path / "spool"
    should_succeed = False

    def fake_urlopen(req: Any, timeout: float = 10.0) -> Any:
        if should_succeed:
            return _FakeHttpResponse(status=200)
        raise _make_http_error(503, msg="Service Unavailable")

    pusher = OtlpHttpPusher(
        "https://otlp.example.invalid/v1/metrics",
        retry_attempts=1,
        base_backoff_s=0.0,
        spool_dir=spool_dir,
        sleep_fn=lambda _s: None,
        urlopen_fn=fake_urlopen,
    )
    payload = build_otlp_resource_metrics([OtlpMetricPoint(name="fleet.flush", value=9)])
    push_result = pusher.push(payload)
    assert push_result.ok is False
    assert push_result.spooled_path is not None
    spooled_file = Path(push_result.spooled_path)
    assert spooled_file.exists()

    fail_flush = pusher.flush_spool()
    assert len(fail_flush) == 1
    assert fail_flush[0].ok is False
    assert spooled_file.exists()

    should_succeed = True
    ok_flush = pusher.flush_spool()
    assert len(ok_flush) == 1
    assert ok_flush[0].ok is True
    assert ok_flush[0].status_code == 200
    assert not spooled_file.exists()
    assert list(spool_dir.glob("*.ndjson")) == []


def test_no_invented_cap_constants_in_exporter() -> None:
    source = _EXPORTER_PATH.read_text(encoding="utf-8")
    forbidden_patterns = (
        r"\bHARD_CAP_",
        r"\bMAX_WORKERS\b",
        r"\bMAX_TABS\b",
        r"\bclamp_.*_concurrency\b",
    )
    for pattern in forbidden_patterns:
        assert re.search(pattern, source) is None, f"Forbidden cap pattern matched: {pattern}"


def test_no_datetime_utc_import_in_owned_files() -> None:
    forbidden = "from datetime " + "import UTC"
    for path in (_EXPORTER_PATH, _DIGEST_PATH, _TEST_PATH):
        content = path.read_text(encoding="utf-8")
        assert forbidden not in content, f"Forbidden Python 3.11+ UTC import found in {path.name}"


def test_telemetry_cells_is_pep420_namespace_package() -> None:
    assert not _NAMESPACE_INIT_PATH.exists(), (
        "fractalpus/telemetry_cells/__init__.py must not exist (PEP 420 namespace package)"
    )


def test_executive_swarm_digest_wiring_exports_otlp_ndjson_with_fleet_sla(
    tmp_path: Path,
) -> None:
    digest = build_executive_swarm_digest(
        title="Weekly Fleet Digest",
        trains=[
            {
                "name": "train-alpha",
                "status": "green",
                "prs_merged": 5,
                "epics_closed": 1,
            }
        ],
        closed_epics=[
            {
                "title": "Observability Rollout",
                "status": "closed",
                "ref": "8797",
                "url": "https://github.com/example-org/example-repo/issues/8797",
            }
        ],
        releases=[
            {
                "tag": "v1.2.3",
                "status": "released",
                "sha": "abc1234",
            }
        ],
        repo_sla_snapshots=[
            {
                "repo": "example-org/example-repo",
                "p50_ms": 120.0,
                "p99_ms": 420.0,
                "sample_count": 25,
                "ci_first_pass_rate": 0.96,
                "degraded_organ_count": 0,
                "zero_tick_stall_count": 0,
            }
        ],
    )

    points = digest_to_otlp_metrics(digest)
    assert len(points) > 0
    point_names = {p.name for p in points}
    assert any("sla" in name or "p99" in name or "error_budget" in name for name in point_names)

    otlp_path = tmp_path / "digest.otlp.ndjson"
    written = export_executive_swarm_digest(digest, otlp_ndjson_path=otlp_path)
    assert "otlp_ndjson" in written
    assert Path(written["otlp_ndjson"]) == otlp_path
    assert otlp_path.exists()

    raw = otlp_path.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.endswith(b"\n")
    lines = raw.decode("utf-8").splitlines()
    assert len(lines) >= 1
    payload = json.loads(lines[0])
    assert "resourceMetrics" in payload
    exported_metrics = payload["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    exported_names = {m["name"] for m in exported_metrics}
    assert exported_names == point_names
    assert any(
        "sla" in name or "p99" in name or "error_budget" in name for name in exported_names
    )
