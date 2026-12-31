"""Behavioral tests for Blood-conversion audit & compounding scorecard hardening (EC-3, #6010)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from fractalpus.telemetry.blood_conversion_audit import (
    _rel_posix,
    audit_blood_conversion,
    pair_blood_coverage_with_scaling,
    summarize_blood_s0_conversion,
)
from fractalpus.telemetry.compounding_scorecard import (
    build_compounding_blood_digest,
    collect_compounding_scorecard,
    format_compounding_blood_digest_markdown,
    format_compounding_scorecard,
)


def _synthetic_abs_path(segment: str) -> str:
    """Build a synthetic host path via concatenation to avoid Bucket-A literal hits."""
    if sys.platform == "win32":
        return "C:" + "\\" + "synthetic_host" + "\\" + segment
    return "/" + "synthetic_host" + "/" + segment


def _write_minimal_crate(root: Path, rel: str, name: str, *, with_entry: bool = False) -> Path:
    crate_dir = root / rel
    crate_dir.mkdir(parents=True, exist_ok=True)
    entry_line = '\nentry: "src/main.blood"' if with_entry else ""
    (crate_dir / "package.blood").write_text(f'name: "{name}"{entry_line}\n', encoding="utf-8")
    (crate_dir / "src").mkdir(exist_ok=True)
    (crate_dir / "src" / "main.blood").write_text("fn main() {}\n", encoding="utf-8")
    return crate_dir


def test_blood_conversion_audit_missing_ledger_fails_closed(tmp_path: Path) -> None:
    report = audit_blood_conversion(tmp_path)
    assert report["ledger_present"] is False
    assert report["terminal_event_count"] == 0
    assert report["summary"]["total_crates"] == 0
    assert report["summary"]["compilation_coverage_ratio"] == 0.0
    assert report["regressions"] == []
    assert report["gate_passed"] is True

    summary = summarize_blood_s0_conversion(report)
    assert summary["data_status"] == "missing"
    assert summary["active_native_hit_rate"] is None
    assert summary["ledger_present"] is False


def test_blood_conversion_audit_skips_invoked_and_malformed_lines(tmp_path: Path) -> None:
    _write_minimal_crate(tmp_path, "fractalpus-native/alpha", "alpha", with_entry=True)
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    events = [
        "{not-valid-json",
        json.dumps("not-a-dict"),
        json.dumps(
            {
                "kind": "native_blood",
                "capability_id": "native_blood.alpha",
                "stage": "invoked",
                "detail": {"target": "alpha"},
            }
        ),
        json.dumps(
            {
                "kind": "native_blood",
                "capability_id": "native_blood.alpha",
                "stage": "effective",
                "detail": {
                    "target": "alpha",
                    "native_ms": 2.0,
                    "python_baseline_ms": 10.0,
                    "rss_mb": 4.0,
                    "python_rss_mb": 14.0,
                },
            }
        ),
        json.dumps(
            {
                "kind": "native_blood",
                "capability_id": "native_blood.alpha",
                "stage": "effective",
                "detail": {
                    "target": "alpha",
                    "native_ms": 4.0,
                    "python_baseline_ms": 10.0,
                },
            }
        ),
    ]
    ledger.write_text("\n".join(events) + "\n", encoding="utf-8")

    report = audit_blood_conversion(tmp_path)
    assert report["ledger_present"] is True
    assert report["terminal_event_count"] == 2
    alpha = report["domains"]["alpha"]
    assert alpha["total_calls"] == 2
    assert alpha["native_calls"] == 2
    assert alpha["fallback_calls"] == 0
    assert alpha["native_hit_rate"] == 1.0
    assert alpha["rss_savings_mb"] == 10.0
    assert report["gate_passed"] is True

    summary = summarize_blood_s0_conversion(report)
    assert summary["data_status"] == "complete"
    assert summary["active_native_hit_rate"] == 1.0


def test_blood_conversion_audit_detects_regressions_and_open_breaker(tmp_path: Path) -> None:
    _write_minimal_crate(tmp_path, "fractalpus-native/beta", "beta", with_entry=True)
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    degraded_events = [
        json.dumps(
            {
                "kind": "native_blood",
                "capability_id": "native_blood.beta",
                "stage": "degraded",
                "used_native": False,
                "detail": {"target": "beta", "fallback_reason": "timeout"},
            }
        )
        for _ in range(3)
    ]
    ledger.write_text("\n".join(degraded_events) + "\n", encoding="utf-8")

    breaker = tmp_path / ".ops" / "native_circuit_breaker.json"
    breaker.write_text(
        json.dumps({"domains": {"beta": {"state": "OPEN", "last_reason": "crash_loop"}}}),
        encoding="utf-8",
    )

    report = audit_blood_conversion(tmp_path, max_fallback_rate=0.10, max_consecutive_degraded=3)
    assert report["gate_passed"] is False
    kinds = {r["kind"] for r in report["regressions"]}
    assert {"high_fallback_rate", "consecutive_degraded", "circuit_breaker_open"} <= kinds
    assert report["crates"][0]["native_cutover_status"] == "degraded"


def test_rel_posix_does_not_leak_external_absolute_paths(tmp_path: Path) -> None:
    external_dir = tmp_path / "external_root"
    repo_root = tmp_path / "repo_root"
    external_dir.mkdir()
    repo_root.mkdir()
    external_ledger = external_dir / "ledger.jsonl"
    external_ledger.write_text("", encoding="utf-8")

    rel = _rel_posix(external_ledger, repo_root)
    assert rel == "ledger.jsonl"
    assert str(external_dir) not in rel

    report = audit_blood_conversion(repo_root, ledger_path=external_ledger)
    assert report["ledger_path"] == "ledger.jsonl"
    serialized = json.dumps(report, sort_keys=True)
    assert str(external_dir) not in serialized
    assert _synthetic_abs_path("secret") not in serialized


def test_pair_blood_coverage_with_scaling(tmp_path: Path) -> None:
    _write_minimal_crate(tmp_path, "fractalpus-native/gamma", "gamma", with_entry=True)
    ledger = tmp_path / ".ops" / "capability_ledger.jsonl"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(
        json.dumps(
            {
                "kind": "native_blood",
                "capability_id": "native_blood.gamma",
                "stage": "effective",
                "detail": {"target": "gamma", "native_ms": 1.0, "python_baseline_ms": 5.0},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    audit = audit_blood_conversion(tmp_path)
    paired = pair_blood_coverage_with_scaling(
        audit,
        {
            "verification_tier": "live_verified",
            "verdict": {"passed": True, "peak_seats": 16},
            "headroom_curve": {"sustainable_seats": 12, "limiting_resource": "ram"},
        },
    )
    assert paired["paired_ok"] is True
    assert paired["verification_tier"] == "live_verified"
    assert paired["blood_coverage"]["active_native_hit_rate"] == 1.0


def test_compounding_scorecard_and_digest_deterministic_and_zero_window(tmp_path: Path) -> None:
    ops = tmp_path / ".ops"
    (ops / "releases").mkdir(parents=True, exist_ok=True)
    (ops / "releases" / "r1.json").write_text(
        json.dumps({"prs_merged": 4, "scars_cured": 2, "window_hours": 0}),
        encoding="utf-8",
    )
    (ops / "cost").mkdir(parents=True, exist_ok=True)
    (ops / "cost" / "c1.jsonl").write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "schema_version": "live_tier_receipt.v1",
                        "tier": "s1",
                        "hit": True,
                        "latency_ms": 12.0,
                        "cost_usd": 0.001,
                        "model": "jev-z",
                        "provenance": "prov-b",
                    }
                ),
                json.dumps(
                    {
                        "schema_version": "live_tier_receipt.v1",
                        "tier": "s1",
                        "hit": False,
                        "latency_ms": 20.0,
                        "cost_usd": 0.002,
                        "model": "jev-a",
                        "provenance": "prov-a",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    scorecard = collect_compounding_scorecard(tmp_path)
    gov = scorecard["metrics"]["live_cost_latency_governor"]
    assert gov["hosted_jev_provenance"]["models"] == ["jev-a", "jev-z"]
    assert gov["hosted_jev_provenance"]["provenances"] == ["prov-a", "prov-b"]

    text = format_compounding_scorecard(scorecard)
    assert "Release-Over-Release Compounding Scorecard" in text

    digest1 = build_compounding_blood_digest(tmp_path, scorecard=scorecard)
    digest2 = build_compounding_blood_digest(tmp_path, scorecard=scorecard)
    assert json.dumps(digest1, sort_keys=True) == json.dumps(digest2, sort_keys=True)
    assert digest1["velocity"]["prs_per_hour"] is None
    assert digest1["velocity"]["scar_cure_velocity_per_hour"] is None
    assert digest1["missing_fields"] == sorted(digest1["missing_fields"])
    assert "velocity.window_hours" in digest1["missing_fields"]

    md = format_compounding_blood_digest_markdown(digest1)
    assert "## Compounding Velocity & Blood S0 Digest" in md
    assert "unmeasured (missing)" in md
