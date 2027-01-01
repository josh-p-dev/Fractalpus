"""Focused behavioral tests for the swarm timeline HTML + JSON exporter."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.hud.executive_swarm_digest import (
    ExecutiveSwarmDigestV1,
    export_executive_swarm_digest,
)
from fractalpus.hud.swarm_timeline_exporter import (
    TimelineEvent,
    build_swarm_timeline_payload,
    export_swarm_timeline,
    render_swarm_timeline_html,
)

_CDN_TAG_PATTERNS = (
    re.compile(r'<script[^>]+src=["\']https?://', re.IGNORECASE),
    re.compile(r'<link[^>]+href=["\']https?://', re.IGNORECASE),
    re.compile(r'<img[^>]+src=["\']https?://', re.IGNORECASE),
)


def test_chronological_sorting_of_events_and_mappings() -> None:
    events = [
        TimelineEvent(
            start_utc="2027-01-01T12:00:00Z",
            lane="beta",
            title="Third",
            status="done",
        ),
        {
            "start_utc": "2027-01-01T10:00:00+00:00",
            "lane": "alpha",
            "title": "First",
            "status": "running",
        },
        TimelineEvent(
            start_utc="2027-01-01T11:00:00Z",
            lane="alpha",
            title="Second",
            status="done",
        ),
    ]

    payload = build_swarm_timeline_payload(events, title="Sort Check")

    assert payload["schema_version"] == "SwarmTimelineV1"
    assert payload["event_count"] == 3
    assert payload["lane_count"] == 2
    assert [ev["title"] for ev in payload["events"]] == ["First", "Second", "Third"]


def test_lane_duration_math_and_total_span() -> None:
    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            end_utc="2027-01-01T10:01:30Z",
            lane="alpha",
            title="Derived duration",
            status="done",
        ),
        TimelineEvent(
            start_utc="2027-01-01T10:02:00Z",
            lane="alpha",
            title="Explicit duration",
            status="done",
            duration_s=45.0,
        ),
        TimelineEvent(
            start_utc="2027-01-01T10:01:00Z",
            end_utc="2027-01-01T10:05:00Z",
            lane="beta",
            title="Longer lane",
            status="done",
        ),
    ]

    payload = build_swarm_timeline_payload(events)
    lanes = {lane["lane"]: lane for lane in payload["lanes"]}

    assert lanes["alpha"]["event_count"] == 2
    assert lanes["alpha"]["duration_s"] == 135.0
    assert lanes["beta"]["event_count"] == 1
    assert lanes["beta"]["duration_s"] == 240.0
    # Overall wall-clock span: 10:00:00Z -> 10:05:00Z = 300s
    assert payload["total_duration_s"] == 300.0


def test_html_xss_escaping() -> None:
    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            lane='<img src=x onerror="alert(2)">',
            title="<script>alert(1)</script>",
            status="warn",
            notes='payload <script>alert(1)</script> onerror="alert(2)"',
        ),
    ]

    payload = build_swarm_timeline_payload(events, title="<script>alert(9)</script>")
    html_text = render_swarm_timeline_html(payload)

    assert "<script>alert" not in html_text
    assert 'onerror="alert(2)"' not in html_text
    assert "&lt;script&gt;" in html_text


def test_zero_external_cdn_tags() -> None:
    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            lane="alpha",
            title="Self-contained check",
            status="done",
            url="https://example.com/run/1",
        ),
    ]

    payload = build_swarm_timeline_payload(events)
    html_text = render_swarm_timeline_html(payload)

    for pattern in _CDN_TAG_PATTERNS:
        assert pattern.search(html_text) is None, f"Unexpected external tag matching {pattern.pattern}"


def test_atomic_json_and_html_export(tmp_path: Path) -> None:
    json_path = tmp_path / "timeline.json"
    html_path = tmp_path / "timeline.html"
    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            end_utc="2027-01-01T10:02:00Z",
            lane="build",
            title="Package",
            status="done",
            ref="PR-42",
        ),
    ]

    result = export_swarm_timeline(
        events,
        json_path=json_path,
        html_path=html_path,
        title="Release Timeline",
    )

    assert json_path.is_file()
    assert html_path.is_file()
    assert html_path.read_text(encoding="utf-8").strip() != ""

    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["schema_version"] == "SwarmTimelineV1"
    assert data["event_count"] == 1
    assert data["lane_count"] == 1

    result_dict = result.to_dict()
    assert result_dict["schema_version"] == "SwarmTimelineV1"
    assert result_dict["event_count"] == 1
    assert result_dict["lane_count"] == 1
    assert result_dict["total_duration_s"] == 120.0
    assert result_dict["written"]["json"] == str(json_path)
    assert result_dict["written"]["html"] == str(html_path)


def test_bucket_a_redaction_and_url_allowlist() -> None:
    win_path = "C:" + "\\Users\\alice\\secret.txt"
    posix_path = "/" + "home/alice/.ssh/id_rsa"
    fake_token = "ghp_" + "A1B2C3D4E5F6G7H8I9J0K1L2M3N4O5P6Q7R8"

    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            lane="sec",
            title=f"Leak {fake_token}",
            status="done",
            url="javascript:alert(1)",
            notes=f"paths {win_path} and {posix_path}",
        ),
        TimelineEvent(
            start_utc="2027-01-01T10:01:00Z",
            lane="sec",
            title="Allowed link",
            status="done",
            url="https://example.com/ok",
        ),
    ]

    payload = build_swarm_timeline_payload(events)
    serialized = json.dumps(payload)

    assert fake_token not in serialized
    assert win_path not in serialized
    assert posix_path not in serialized
    assert "javascript:alert(1)" not in serialized
    assert payload["events"][0]["url"] == ""
    assert payload["events"][1]["url"] == "https://example.com/ok"
    assert sum(payload["redaction_counts"].values()) > 0


def test_executive_swarm_digest_wiring_backward_compatible(tmp_path: Path) -> None:
    digest = ExecutiveSwarmDigestV1(headline="Weekly Swarm Summary")

    # Backward-compatible call without timeline args
    digest_json = tmp_path / "digest.json"
    written_base = export_executive_swarm_digest(digest, json_path=digest_json)
    assert "json" in written_base
    assert "timeline_json" not in written_base
    assert "timeline_html" not in written_base
    assert digest_json.is_file()

    # Wired call with timeline paths and events
    timeline_json = tmp_path / "tl.json"
    timeline_html = tmp_path / "tl.html"
    events = [
        TimelineEvent(
            start_utc="2027-01-01T10:00:00Z",
            end_utc="2027-01-01T10:01:00Z",
            lane="ci",
            title="Verify",
            status="done",
        ),
    ]
    written_wired = export_executive_swarm_digest(
        digest,
        json_path=digest_json,
        timeline_json_path=timeline_json,
        timeline_html_path=timeline_html,
        timeline_events=events,
    )
    assert written_wired["timeline_json"] == str(timeline_json)
    assert written_wired["timeline_html"] == str(timeline_html)
    assert timeline_json.is_file()
    assert timeline_html.is_file()

    tl_payload = json.loads(timeline_json.read_text(encoding="utf-8"))
    assert tl_payload["schema_version"] == "SwarmTimelineV1"
    assert tl_payload["title"] == "Weekly Swarm Summary"
