"""Behavioral edge-case tests for arrival_tablets and capability_radar hardening."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from fractalpus.epistemic.arrival_tablets import (
    ArrivalTablet,
    FalsificationDiff,
    TabletSuiteReport,
    load_compiled_arrival_tablets,
    run_arrival_tablets,
    serialize_compiled_tablet,
)
from fractalpus.epistemic.capability_radar import (
    ActiveLaneContext,
    CapabilityBroadcastCard,
    CapabilityRadar,
    ConsequenceChainRecord,
    ConsequenceLedger,
    run_null_work_falsification_probe,
)


def _valid_compiled_spec(**overrides: object) -> dict[str, object]:
    spec: dict[str, object] = {
        "tablet_id": "T-EDGE-001",
        "title": "Edge test tablet",
        "severity": "BLOCKED_P0",
        "falsifies_assumption": "edge assumption holds",
        "expiry_utc": "2030-01-01T00:00:00Z",
        "language": "python",
        "kind": "regex",
        "pattern_or_ast_predicate": r"forbidden_token",
        "affected_globs": ["src/*.py"],
        "source_pr": "#6505",
        "rule_id": "R-EDGE-001",
    }
    spec.update(overrides)
    return spec


# ---------------------------------------------------------------------------
# arrival_tablets edge cases
# ---------------------------------------------------------------------------


def test_run_arrival_tablets_invalid_expiry_fails_closed(tmp_path: Path) -> None:
    bad_tablet = ArrivalTablet(
        tablet_id="T-BAD-EXPIRY",
        title="Bad expiry",
        severity="BLOCKED_P0",
        falsifies_assumption="expiry must parse",
        expiry_utc="not-a-timestamp",
        probe=lambda _r, _t: ("CONFIRMED", []),
    )
    report = run_arrival_tablets(
        tmp_path,
        tablets=[bad_tablet],
        include_compiled=False,
    )
    assert report.verdict == "BLOCKED_P0"
    assert report.expired == 1
    assert report.blocked_p0 == 1
    assert report.diffs[0].expired is True
    assert "Invalid tablet expiry_utc" in report.diffs[0].evidence[0]


def test_run_arrival_tablets_empty_expiry_fails_closed(tmp_path: Path) -> None:
    bad_tablet = ArrivalTablet(
        tablet_id="T-EMPTY-EXPIRY",
        title="Empty expiry",
        severity="BLOCKED_P0",
        falsifies_assumption="expiry must be non-empty",
        expiry_utc="   ",
        probe=lambda _r, _t: ("CONFIRMED", []),
    )
    report = run_arrival_tablets(
        tmp_path,
        tablets=[bad_tablet],
        include_compiled=False,
    )
    assert report.verdict == "BLOCKED_P0"
    assert report.expired == 1


def test_run_arrival_tablets_expired_tablet_blocks(tmp_path: Path) -> None:
    stale = ArrivalTablet(
        tablet_id="T-STALE",
        title="Stale tablet",
        severity="BLOCKED_P0",
        falsifies_assumption="stale tablets must not silently pass",
        expiry_utc="2020-01-01T00:00:00Z",
        probe=lambda _r, _t: ("CONFIRMED", []),
    )
    report = run_arrival_tablets(
        tmp_path,
        tablets=[stale],
        now_utc=datetime(2026, 1, 1, tzinfo=timezone.utc),
        include_compiled=False,
    )
    assert report.verdict == "BLOCKED_P0"
    assert report.expired == 1
    assert report.confirmed == 0


def test_serialize_compiled_tablet_rejects_bad_regex_and_wave_bounds() -> None:
    with pytest.raises(re.error):
        serialize_compiled_tablet(_valid_compiled_spec(pattern_or_ast_predicate="[unclosed"))

    with pytest.raises(ValueError, match="created_wave_index"):
        serialize_compiled_tablet(_valid_compiled_spec(created_wave_index=-1))

    with pytest.raises(ValueError, match="created_wave_index"):
        serialize_compiled_tablet(_valid_compiled_spec(created_wave_index=True))

    with pytest.raises(ValueError, match="expires_after_waves"):
        serialize_compiled_tablet(_valid_compiled_spec(expires_after_waves=0))

    with pytest.raises(ValueError, match="expires_after_waves"):
        serialize_compiled_tablet(_valid_compiled_spec(expires_after_waves=False))


def test_tablet_to_dict_sanitizes_non_finite_and_negative_elapsed() -> None:
    for bad in (float("nan"), float("inf"), float("-inf"), -1.5):
        diff = FalsificationDiff(
            tablet_id="T-NUM",
            verdict="CONFIRMED",
            falsifies_assumption="finite timing",
            evidence=[],
            elapsed_ms=bad,
            expiry_utc="2030-01-01T00:00:00Z",
            expired=False,
            firing_count=1,
            prevented_count=0,
        )
        out = diff.to_dict()
        assert math.isfinite(out["elapsed_ms"])
        assert out["elapsed_ms"] == 0.0

        rep = TabletSuiteReport(
            verdict="CONFIRMED",
            total_elapsed_ms=bad,
            checked=1,
            confirmed=1,
            falsified=0,
            blocked_p0=0,
            expired=0,
            diffs=[diff],
        )
        rep_out = rep.to_dict()
        assert math.isfinite(rep_out["total_elapsed_ms"])
        assert rep_out["total_elapsed_ms"] == 0.0


def test_load_compiled_arrival_tablets_fails_closed_on_corrupt_store(tmp_path: Path) -> None:
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    loaded = load_compiled_arrival_tablets(tmp_path, tablets_path=bad_json)
    assert len(loaded) == 1
    assert loaded[0].tablet_id == "T-ASTRA-STORE-INVALID"
    verdict, evidence = loaded[0].probe(tmp_path, None)
    assert verdict == "BLOCKED_P0"
    assert evidence

    empty_file = tmp_path / "empty.json"
    empty_file.write_text("   \n", encoding="utf-8")
    loaded_empty = load_compiled_arrival_tablets(tmp_path, tablets_path=empty_file)
    assert loaded_empty[0].tablet_id == "T-ASTRA-STORE-INVALID"

    non_dict = tmp_path / "nondict.json"
    non_dict.write_text(json.dumps(["not-an-object"]), encoding="utf-8")
    loaded_nd = load_compiled_arrival_tablets(tmp_path, tablets_path=non_dict)
    assert loaded_nd[0].tablet_id == "T-ASTRA-STORE-INVALID"


# ---------------------------------------------------------------------------
# capability_radar edge cases
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_latency", [float("nan"), float("inf"), float("-inf"), -0.1])
def test_broadcast_card_rejects_non_finite_or_negative_latency(bad_latency: float) -> None:
    with pytest.raises(ValueError, match="measured_latency_ms"):
        CapabilityBroadcastCard(
            capability_id="cap-bad-lat",
            measured_latency_ms=bad_latency,
            entry_command="echo ok",
            affected_domains=("gates",),
            supersedes=(),
        )


def test_broadcast_card_rejects_empty_capability_id() -> None:
    with pytest.raises(ValueError, match="capability_id"):
        CapabilityBroadcastCard(
            capability_id="   ",
            measured_latency_ms=0.5,
            entry_command="echo ok",
            affected_domains=("gates",),
            supersedes=(),
        )


@pytest.mark.parametrize("bad_sla", [float("nan"), float("inf"), float("-inf"), 0.0, -10.0])
def test_consequence_chain_and_ledger_reject_invalid_sla(tmp_path: Path, bad_sla: float) -> None:
    with pytest.raises(ValueError, match="sla_seconds"):
        ConsequenceChainRecord(
            chain_id="c-1",
            capability_id="cap-1",
            lane_id="lane-1",
            published_utc="2026-12-25T12:00:00Z",
            installed_utc="2026-12-25T12:00:10Z",
            eligible_exposure_utc="2026-12-25T12:00:20Z",
            decision_changed_utc="2026-12-25T12:00:30Z",
            independent_outcome_utc="2026-12-25T12:00:40Z",
            decision_changed=True,
            independent_outcome_verified=True,
            dry_run=False,
            net_benefit=1.0,
            sla_seconds=bad_sla,
        )

    with pytest.raises(ValueError, match="sla_seconds"):
        ConsequenceLedger(tmp_path / "ledger.jsonl", sla_seconds=bad_sla)


@pytest.mark.parametrize("bad_benefit", [float("nan"), float("inf"), float("-inf"), 0.0, -5.0])
def test_consequence_chain_rejects_non_finite_or_non_positive_net_benefit(bad_benefit: float) -> None:
    rec = ConsequenceChainRecord(
        chain_id="c-ben",
        capability_id="cap-1",
        lane_id="lane-1",
        published_utc="2026-12-25T12:00:00Z",
        installed_utc="2026-12-25T12:00:10Z",
        eligible_exposure_utc="2026-12-25T12:00:20Z",
        decision_changed_utc="2026-12-25T12:00:30Z",
        independent_outcome_utc="2026-12-25T12:00:40Z",
        decision_changed=True,
        independent_outcome_verified=True,
        dry_run=False,
        net_benefit=bad_benefit,
    )
    assert rec.effective is False
    assert rec.eligible_miss is True
    assert rec.miss_reason == "non_positive_net_benefit"


def test_ledger_reload_and_radar_sync_reject_non_dict_jsonl_lines(tmp_path: Path) -> None:
    ledger_path = tmp_path / "ledger.jsonl"
    ledger_path.write_text('["not","an","object"]\n', encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object"):
        ConsequenceLedger(ledger_path)

    radar_path = tmp_path / "radar.jsonl"
    radar_path.write_text("123\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Expected JSON object"):
        CapabilityRadar(radar_path)


@pytest.mark.parametrize("bad_ttl", [float("nan"), float("inf"), float("-inf"), 0.0, -30.0])
def test_match_lane_rejects_invalid_ping_ttl(tmp_path: Path, bad_ttl: float) -> None:
    radar = CapabilityRadar(tmp_path / "radar.jsonl")
    lane = ActiveLaneContext(lane_id="lane-ttl", open_domains=("gates",))
    with pytest.raises(ValueError, match="ping_ttl_seconds"):
        radar.match_lane(lane, ping_ttl_seconds=bad_ttl)


def test_null_work_falsification_probe_passes(tmp_path: Path) -> None:
    result = run_null_work_falsification_probe(tmp_path)
    assert result["passed"] is True
    assert result["effective_count"] == 0
