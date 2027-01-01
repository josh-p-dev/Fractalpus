"""Behavioral tests for multi-repo alert & incident timeline exporter (#8751)."""

from __future__ import annotations

import json
import re
from pathlib import Path

from fractalpus.hud.multi_repo_incident_timeline import (
    IncidentEvent,
    MultiRepoIncidentExportResult,
    build_multi_repo_incident_payload,
    export_multi_repo_incident_timeline,
    render_multi_repo_incident_html,
)
from fractalpus.hud.swarm_timeline_exporter import (
    export_multi_repo_incidents,
    to_timeline_events,
)


def _sample_streams() -> dict[str, list[IncidentEvent]]:
    return {
        "repo-alpha": [
            IncidentEvent(
                timestamp_utc="2027-01-01T10:00:00Z",
                repo="repo-alpha",
                incident_id="INC-101",
                event_kind="alert",
                title="Latency spike on ingress",
                severity="warning",
                notes="Initial alert raised",
                ref="#101",
            ),
            IncidentEvent(
                timestamp_utc="2027-01-01T10:05:00Z",
                repo="repo-alpha",
                incident_id="INC-101",
                event_kind="recovery",
                title="Ingress latency normalized",
                severity="info",
                notes="Traffic healthy",
                ref="#101",
            ),
        ],
        "repo-beta": [
            IncidentEvent(
                timestamp_utc="2027-01-01T10:01:00Z",
                repo="repo-beta",
                incident_id="INC-202",
                event_kind="krl_revocation",
                title="Revoked compromised signing key",
                severity="critical",
                notes="Rotated credential",
                ref="#202",
            ),
            IncidentEvent(
                timestamp_utc="2027-01-01T10:03:00Z",
                repo="repo-beta",
                incident_id="INC-202",
                event_kind="recovery",
                title="Replacement key active",
                severity="info",
                ref="#202",
            ),
        ],
        "repo-gamma": [
            IncidentEvent(
                timestamp_utc="2027-01-01T10:02:00Z",
                repo="repo-gamma",
                incident_id="INC-303",
                event_kind="breaker_trip",
                title="Circuit breaker tripped on worker pool",
                severity="critical",
                notes="Awaiting manual check",
                ref="#303",
            ),
        ],
    }


def test_chronological_merge_and_exact_mttr() -> None:
    payload = build_multi_repo_incident_payload(_sample_streams())
    assert payload["schema_version"] == "MultiRepoIncidentTimelineV1"
    assert payload["repo_count"] == 3
    assert payload["event_count"] == 5
    assert payload["incident_count"] == 3
    assert payload["resolved_count"] == 2
    assert payload["unresolved_count"] == 1

    timestamps = [ev["timestamp_utc"] for ev in payload["events"]]
    assert timestamps == [
        "2027-01-01T10:00:00Z",
        "2027-01-01T10:01:00Z",
        "2027-01-01T10:02:00Z",
        "2027-01-01T10:03:00Z",
        "2027-01-01T10:05:00Z",
    ]
    # INC-101: 300s, INC-202: 120s, INC-303: unresolved -> MTTR = (300 + 120) / 2 = 210.0
    assert payload["mttr_seconds"] == 210.0


def test_html_self_contained_no_cdn_no_eta() -> None:
    payload = build_multi_repo_incident_payload(_sample_streams())
    html_doc = render_multi_repo_incident_html(payload)

    assert re.search(r"<script[^>]+src=", html_doc, flags=re.IGNORECASE) is None
    assert re.search(r"<link[^>]+href=", html_doc, flags=re.IGNORECASE) is None
    assert "http://" not in html_doc.lower()
    assert "https://" not in html_doc.lower()
    # Zero ETA banners or estimates anywhere (#8277).
    assert re.search(r"\beta\b", html_doc, flags=re.IGNORECASE) is None


def test_xss_payloads_strictly_escaped() -> None:
    xss_events = [
        IncidentEvent(
            timestamp_utc="2027-01-01T11:00:00Z",
            repo='<script>alert(1)</script>',
            incident_id="INC-XSS",
            event_kind="alert",
            title='" onload="alert(1)',
            notes="<img src=x onerror=alert(1)>",
        )
    ]
    payload = build_multi_repo_incident_payload(xss_events)
    html_doc = render_multi_repo_incident_html(payload)

    assert "<script>alert(1)</script>" not in html_doc
    assert "<img src=x onerror=alert(1)>" not in html_doc
    assert '" onload="alert(1)' not in html_doc
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_doc


def test_unresolved_incidents_do_not_fabricate_recovery_or_skew_mttr() -> None:
    events = [
        IncidentEvent(
            timestamp_utc="2027-01-01T12:00:00Z",
            repo="repo-only",
            incident_id="INC-OPEN",
            event_kind="incident",
            title="Database replica lagging",
        )
    ]
    payload = build_multi_repo_incident_payload(events)
    assert payload["resolved_count"] == 0
    assert payload["unresolved_count"] == 1
    assert payload["mttr_seconds"] is None

    inc = payload["incidents"][0]
    assert inc["resolved"] is False
    assert inc["recovered_utc"] is None
    assert inc["duration_seconds"] is None
    assert "Still active" in inc["status_label"]

    html_doc = render_multi_repo_incident_html(payload)
    assert "No recoveries yet" in html_doc


def test_bucket_a_hygiene_redacts_secrets_ips_and_paths() -> None:
    fake_secret = "sk-" + "a1b2c3d4e5f6g7h8i9j0k1l2m3n4"
    fake_ip = "192" + "." + "168" + "." + "1" + "." + "42"
    fake_path = "C:" + "\\Users\\" + "someone" + "\\secret.txt"
    events = [
        IncidentEvent(
            timestamp_utc="2027-01-01T13:00:00Z",
            repo="repo-sec",
            incident_id="INC-SEC",
            event_kind="alert",
            title=f"Leak {fake_secret}",
            notes=f"Host {fake_ip} path {fake_path}",
        )
    ]
    payload = build_multi_repo_incident_payload(events, known_usernames=["someone"])
    dumped = json.dumps(payload)
    assert fake_secret not in dumped
    assert fake_ip not in dumped
    assert fake_path not in dumped

    html_doc = render_multi_repo_incident_html(payload)
    assert fake_secret not in html_doc
    assert fake_ip not in html_doc
    assert fake_path not in html_doc


def test_atomic_export_and_swarm_timeline_wiring(tmp_path: Path) -> None:
    json_out = tmp_path / "incidents.json"
    html_out = tmp_path / "incidents.html"
    result = export_multi_repo_incident_timeline(
        _sample_streams(),
        json_path=json_out,
        html_path=html_out,
    )
    assert isinstance(result, MultiRepoIncidentExportResult)
    assert result.event_count == 5
    assert result.incident_count == 3
    assert result.mttr_seconds == 210.0
    assert json_out.exists()
    assert html_out.exists()
    loaded = json.loads(json_out.read_text(encoding="utf-8"))
    assert loaded["schema_version"] == "MultiRepoIncidentTimelineV1"

    # Wired through swarm_timeline_exporter
    delegated = export_multi_repo_incidents(_sample_streams())
    assert delegated.event_count == 5
    bridged = to_timeline_events(_sample_streams())
    assert len(bridged) == delegated.event_count
    assert bridged[0].lane == "repo-alpha"
