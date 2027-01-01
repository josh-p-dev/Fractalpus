"""Regression tests for ZH-3 #7771: degraded_organs.jsonl 'utc' timestamp parity and pytest guard."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from fractalpus.bus_cells import _deps
from fractalpus.commands.status_cmd import propose_scar_snipers
from fractalpus.feedback.deep_synthesizer import _synthesize_degraded_organs
from fractalpus.vitals import degraded_organs_drilldown as drilldown


def _write_jsonl(path: Path, rows: list[dict[str, object]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")


def test_record_degraded_organ_writes_utc_when_ops_dir_explicit(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    row = _deps.record_degraded_organ(
        "zh3_explicit_organ",
        "transient timeout",
        context="unit_test",
        ops_dir=ops_dir,
        emit_stderr=False,
    )
    assert isinstance(row.get("utc"), str) and row["utc"].endswith("Z")

    jsonl_path = ops_dir / "degraded_organs.jsonl"
    assert jsonl_path.is_file()
    written = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(written) == 1
    assert written[0]["organ"] == "zh3_explicit_organ"
    assert written[0]["utc"] == row["utc"]


def test_record_degraded_organ_skips_implicit_cwd_under_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_zh3_degraded_organs_utc_parity.py::fake")

    row = _deps.record_degraded_organ(
        "zh3_pytest_guard_organ",
        "should stay in memory",
        ops_dir=None,
        emit_stderr=False,
    )
    assert row["organ"] == "zh3_pytest_guard_organ"
    assert not (ops_dir / "degraded_organs.jsonl").exists()

    in_mem = _deps.get_degraded_organs(ops_dir=None)
    assert any(r.get("organ") == "zh3_pytest_guard_organ" for r in in_mem)


def test_record_degraded_organ_writes_implicit_cwd_when_not_pytest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    row = _deps.record_degraded_organ(
        "zh3_non_pytest_organ",
        "writes to cwd ops",
        ops_dir=None,
        emit_stderr=False,
    )
    jsonl_path = ops_dir / "degraded_organs.jsonl"
    assert jsonl_path.is_file()
    written = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert written[-1]["organ"] == "zh3_non_pytest_organ"
    assert written[-1]["utc"] == row["utc"]


def test_synthesize_degraded_organs_reads_utc_for_live_and_stale(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_utc = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_utc = (now - timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ")

    ops_dir = tmp_path / ".ops"
    _write_jsonl(
        ops_dir / "degraded_organs.jsonl",
        [
            {"organ": "recent_utc_organ", "error": "canary timeout", "utc": recent_utc},
            {"organ": "old_utc_organ", "error": "old timeout", "utc": old_utc},
        ],
    )

    result = _synthesize_degraded_organs(ops_dir, now=now)
    assert result["total_records"] == 2
    assert len(result["live"]) == 1
    assert result["live"][0]["organ"] == "recent_utc_organ"
    assert result["live"][0]["last_seen"] == recent_utc
    assert len(result["stale"]) == 1
    assert result["stale"][0]["organ"] == "old_utc_organ"
    assert result["stale"][0]["last_seen"] == old_utc


def test_propose_scar_snipers_reads_utc_timestamp(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_utc = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    old_utc = (now - timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ")

    _write_jsonl(
        tmp_path / ".ops" / "scars.jsonl",
        [
            {"id": "u1", "summary": "canary probe timeout", "occurrences": 2, "utc": recent_utc},
            {"id": "u2", "summary": "canary probe timeout", "occurrences": 1, "utc": old_utc},
        ],
    )

    proposals = propose_scar_snipers(tmp_path, limit=3)
    assert len(proposals) == 1
    assert proposals[0]["family"] == "canary_timeouts"
    assert proposals[0]["occurrences"] == 3
    assert proposals[0]["last_seen"] == recent_utc


def test_drilldown_observed_ts_fields_includes_utc() -> None:
    assert "utc" in drilldown._OBSERVED_TS_FIELDS
    assert drilldown._pick_first_str({"utc": "2026-01-01T00:00:00Z"}, drilldown._OBSERVED_TS_FIELDS) == (
        "2026-01-01T00:00:00Z"
    )


def test_drilldown_collect_degraded_organs_jsonl_surfaces_utc_rows(tmp_path: Path) -> None:
    now = datetime.now(timezone.utc)
    recent_utc = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    jsonl_path = tmp_path / "degraded_organs.jsonl"
    _write_jsonl(
        jsonl_path,
        [
            {"organ": "probe_utc", "error_type": "TimeoutError", "error": "timed out", "utc": recent_utc},
        ],
    )

    out: list[drilldown.DegradedOrganDiagnostic] = []
    drilldown._collect_degraded_organs_jsonl(
        jsonl_path,
        source_label="degraded_organs.jsonl",
        out=out,
    )
    assert len(out) == 1
    assert out[0].organ_name == "probe_utc"
    assert "TimeoutError: timed out" in out[0].root_cause
