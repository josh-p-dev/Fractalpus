"""Unit tests for HZ-1 (#9406) organism HUD telemetry freshness & no-ETA verifier."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.rsi.organism_hud import (
    collect_organism_hud,
    render_organism_hud,
    verify_hud_snapshot,
)
from fractalpus.rsi.organism_hud_verifier import (
    DEFAULT_MAX_AGE_SECONDS,
    parse_utc_timestamp,
    scan_eta_tokens,
    verify_organism_hud_snapshot,
    verify_rendered_hud_text,
    verify_timestamp_freshness,
)


def _sample_snapshot(generated_utc: str | None, *, summary_override: dict[str, str] | None = None) -> dict:
    overrides = summary_override or {}
    return {
        "schema_version": "1.0",
        "generated_utc": generated_utc,
        "organ_activation_audit": {"status": "ok", "summary": overrides.get("organ_activation_audit", "active 5/5")},
        "orphan_sweep_audit": {"status": "ok", "summary": overrides.get("orphan_sweep_audit", "0 orphans")},
        "degraded_organs": {"status": "ok", "summary": overrides.get("degraded_organs", "none")},
        "compounding_scorecard": {"status": "ok", "summary": overrides.get("compounding_scorecard", "nominal")},
        "depot_parity": {"status": "ok", "summary": overrides.get("depot_parity", "synced")},
        "multiseat": {"status": "ok", "summary": overrides.get("multiseat", "idle")},
        "release_version": {"status": "ok", "summary": overrides.get("release_version", "v1.0.0")},
    }


def test_parse_utc_timestamp_variants() -> None:
    dt_z = parse_utc_timestamp("2027-01-01T12:00:00Z")
    assert dt_z == datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    dt_naive = parse_utc_timestamp("2027-01-01T12:00:00")
    assert dt_naive == datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    dt_offset = parse_utc_timestamp("2027-01-01T14:00:00+02:00")
    assert dt_offset == datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

    assert parse_utc_timestamp(None) is None
    assert parse_utc_timestamp("") is None
    assert parse_utc_timestamp("not-a-timestamp") is None


def test_fresh_snapshot_passes() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(seconds=30)).isoformat()
    report = verify_organism_hud_snapshot(_sample_snapshot(ts), now_utc=now)
    assert report.ok is True
    assert report.stale is False
    assert report.has_eta_tokens is False
    assert report.age_seconds == 30.0
    assert report.findings == ()
    assert report.eta_matches == ()
    assert report.to_dict()["ok"] is True


def test_stale_snapshot_flagged() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ts = (now - timedelta(seconds=DEFAULT_MAX_AGE_SECONDS + 10)).isoformat()
    report = verify_organism_hud_snapshot(_sample_snapshot(ts), now_utc=now)
    assert report.ok is False
    assert report.stale is True
    assert report.age_seconds == DEFAULT_MAX_AGE_SECONDS + 10
    assert any(f.code == "stale_telemetry" and f.severity == "error" for f in report.findings)


@pytest.mark.parametrize("bad_ts", [None, "", "garbage-ts"])
def test_missing_or_malformed_timestamp_flagged(bad_ts: str | None) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    report = verify_organism_hud_snapshot(_sample_snapshot(bad_ts), now_utc=now)
    assert report.ok is False
    assert report.stale is True
    assert report.age_seconds is None
    assert any(f.code == "missing_or_invalid_timestamp" and f.severity == "error" for f in report.findings)


def test_future_timestamp_warning_only() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    future_ts = (now + timedelta(seconds=120)).isoformat()
    stale, age, findings = verify_timestamp_freshness(future_ts, now_utc=now)
    assert stale is False
    assert age == -120.0
    assert len(findings) == 1
    assert findings[0].code == "future_timestamp"
    assert findings[0].severity == "warning"


def test_eta_tokens_detected_in_summary_and_rendered_text() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    ts = now.isoformat()
    snap = _sample_snapshot(
        ts,
        summary_override={
            "degraded_organs": "ETA 12m; est. completion soon",
        },
    )
    report = verify_organism_hud_snapshot(
        snap,
        now_utc=now,
        rendered_text="Time remaining: 5m, done in 3h, estimated duration unknown",
    )
    assert report.ok is False
    assert report.has_eta_tokens is True
    assert len(report.eta_matches) >= 4
    assert any(f.section == "degraded_organs" for f in report.findings)
    assert any(f.section == "rendered_text" for f in report.findings)


def test_clean_text_has_no_eta_tokens() -> None:
    assert scan_eta_tokens("Organ Activation [OK] 5/5 active | elapsed 12.3ms | 0 orphans") == []


def test_verify_rendered_hud_text_and_integration(tmp_path: Path) -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    snapshot = collect_organism_hud(tmp_path, now_utc=now)
    rendered = render_organism_hud(snapshot)

    via_helper = verify_hud_snapshot(snapshot, now_utc=now, rendered_text=rendered)
    assert via_helper.ok is True
    assert via_helper.stale is False
    assert via_helper.has_eta_tokens is False

    via_text = verify_rendered_hud_text(rendered, now_utc=now)
    assert via_text.ok is True
    assert via_text.stale is False
    assert via_text.has_eta_tokens is False


def test_negative_max_age_raises_value_error() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    with pytest.raises(ValueError, match="non-negative"):
        verify_timestamp_freshness(now.isoformat(), now_utc=now, max_age_seconds=-1.0)
