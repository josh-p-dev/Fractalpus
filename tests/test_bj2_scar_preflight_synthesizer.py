"""Behavioral tests for recurring scar-to-preflight-check synthesis."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.rsi.scar_compiler import (
    compile_preflight_checks,
    evaluate_compiled_preflight_checks,
)
from fractalpus.rsi.scar_preflight_synthesizer import (
    PreflightCheckSpec,
    evaluate_preflight_checks,
    synthesize_preflight_checks,
)


def _parse_utc(value: str) -> datetime:
    assert value.endswith("Z")
    return datetime.fromisoformat(value[:-1] + "+00:00").astimezone(timezone.utc)


def test_clusters_recurring_scars_and_ignores_below_threshold() -> None:
    now = datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
    scars = [
        {
            "scar_id": "scar-1",
            "language": "python",
            "pattern": "os\\.system\\(",
            "title": "Avoid os.system",
            "severity": "medium",
        },
        {
            "scar_id": "scar-2",
            "language": "python",
            "pattern": "os\\.system\\(",
            "title": "Avoid os.system",
            "severity": "high",
        },
        {
            "scar_id": "scar-3",
            "language": "python",
            "pattern": "unique_one_off",
            "title": "Single occurrence",
            "severity": "low",
        },
    ]

    report = synthesize_preflight_checks(scars, min_occurrences=2, expiry_days=30, now=now)

    assert report.total_scars_seen == 3
    assert report.clusters_evaluated == 2
    assert len(report.specs) == 1

    spec = report.specs[0]
    assert spec.occurrences == 2
    assert spec.severity == "high"
    assert spec.sample_scar_ids == ("scar-1", "scar-2")
    assert spec.reason
    assert _parse_utc(spec.expiry_utc) == now + timedelta(days=30)
    assert _parse_utc(spec.created_at_utc) == now


def test_deduplicates_equivalent_recurring_scars() -> None:
    scars = [
        {
            "scar_id": "scar-a",
            "language": "Python",
            "pattern": "eval(  user_input )",
            "title": "Unsafe eval",
        },
        {
            "scar_id": "scar-b",
            "language": "python",
            "pattern": "eval( user_input )",
            "title": "Unsafe eval",
        },
        {
            "scar_id": "scar-b",
            "language": "python",
            "pattern": "eval( user_input )",
            "title": "Unsafe eval",
        },
    ]

    report = synthesize_preflight_checks(scars, min_occurrences=2)
    assert len(report.specs) == 1
    assert report.specs[0].occurrences == 3
    assert report.specs[0].sample_scar_ids == ("scar-a", "scar-b")


def test_atomic_persistence_roundtrip(tmp_path: Path) -> None:
    out_file = tmp_path / "rsi" / "preflight_checks.json"
    now = datetime(2027, 2, 1, 0, 0, 0, tzinfo=timezone.utc)
    scars = [
        {"scar_id": "s1", "language": "shell", "pattern": "rm -rf /"},
        {"scar_id": "s2", "language": "shell", "pattern": "rm -rf /"},
    ]

    report = synthesize_preflight_checks(
        scars,
        min_occurrences=2,
        expiry_days=14,
        output_path=out_file,
        now=now,
    )

    assert report.persisted_path == str(out_file)
    assert out_file.exists()

    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(payload["specs"]) == 1
    restored = PreflightCheckSpec.from_dict(payload["specs"][0])
    assert restored == report.specs[0]


def test_evaluate_preflight_checks_matches_and_skips_expired(tmp_path: Path) -> None:
    now = datetime(2027, 3, 1, 0, 0, 0, tzinfo=timezone.utc)
    scars = [
        {"scar_id": "s1", "language": "python", "pattern": "shell=True"},
        {"scar_id": "s2", "language": "python", "pattern": "shell=True"},
    ]
    report = synthesize_preflight_checks(scars, min_occurrences=2, expiry_days=7, now=now)

    target_file = tmp_path / "sample.py"
    target_file.write_text("subprocess.run(cmd, shell=True)\n", encoding="utf-8")

    hits = evaluate_preflight_checks(report.specs, target_file, now=now + timedelta(days=1))
    assert len(hits) == 1
    assert hits[0]["check_id"] == report.specs[0].check_id
    assert hits[0]["matched_pattern"] == "shell=True"
    assert hits[0]["reason"]
    assert hits[0]["expiry_utc"] == report.specs[0].expiry_utc

    expired_hits = evaluate_preflight_checks(
        report.specs, target_file, now=now + timedelta(days=10)
    )
    assert expired_hits == []


def test_scar_compiler_wiring(tmp_path: Path) -> None:
    out_file = tmp_path / "compiled_preflight.json"
    now = datetime(2027, 4, 1, 0, 0, 0, tzinfo=timezone.utc)
    scars = [
        {"scar_id": "c1", "language": "python", "pattern": "pickle\\.loads\\("},
        {"scar_id": "c2", "language": "python", "pattern": "pickle\\.loads\\("},
    ]

    report = compile_preflight_checks(scars, output_path=out_file, now=now)
    assert out_file.exists()
    assert len(report.specs) == 1

    hits = evaluate_compiled_preflight_checks(
        report.specs, "data = pickle.loads(blob)", now=now
    )
    assert len(hits) == 1
    assert hits[0]["check_id"] == report.specs[0].check_id
